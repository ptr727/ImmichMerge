"""The production `FaceSource`: faces and assignments read from Immich's Postgres, read-only, for one owner.

The SQL lives in `immich_schema`. This module owns the binary COPY wire format and the matrix the faces land in.
Embeddings are selected as `real[]`, so the payload is a core Postgres array. Each one is copied into the matrix
with numpy, never one Python float per value.
"""

import struct
import threading
import time
from collections.abc import Callable, Collection, Generator, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import numpy as np
import psycopg
from numpy.typing import NDArray

from immich_people_merge.face_store import (
    CHECKPOINT_ROWS,
    AssetEdit,
    AssetRecord,
    AssignmentPrefetch,
    AssignmentSnapshot,
    CropRect,
    EditStep,
    FaceSnapshot,
    PersonRecord,
)
from immich_people_merge.fingerprint import edits_fingerprint
from immich_people_merge.immich_client import check_uuid
from immich_people_merge.immich_schema import (
    ASSET_EDITS_SQL,
    ASSIGNMENTS_SQL,
    EDIT_LISTS_SQL,
    FACES_BY_ID_COPY_SQL,
    FACES_COPY_SQL,
    FACES_COUNT_SQL,
    MANUAL_FACES_SQL,
    PEOPLE_SQL,
    PERSON_FACES_SQL,
    SMART_SEARCH_BY_ID_COPY_SQL,
    SMART_SEARCH_COPY_SQL,
    SMART_SEARCH_COUNT_SQL,
    SMART_SEARCH_SAMPLE_SQL,
    connect_read_only,
)

COPY_SIGNATURE = b"PGCOPY\n\xff\r\n\x00"
FLOAT4_OID = 700
# Postgres counts timestamps in microseconds from 2000-01-01.
PG_EPOCH = datetime(2000, 1, 1)
# One element of a one-dimensional `real[]`: a 4 byte length (4, or -1 for null) and the big-endian float.
_ELEMENT = np.dtype([("length", ">i4"), ("value", ">f4")])
_ARRAY_HEADER = struct.Struct(">iii")
_DIMENSION = struct.Struct(">ii")
FACE_FIELD_COUNT = 10
EMBEDDING_FIELD_COUNT = 2
EMBEDDING_CHUNK_ROWS = 2000


def spare_capacity(count: int) -> int:
    """Rows kept free after the faces for ones that appear later."""
    return max(1024, count // 100)


class CopyFormatError(ValueError):
    """The COPY payload is not the binary format this reader expects."""


class BinaryCopyReader:
    """Incremental reader of a `COPY ... (FORMAT BINARY)` stream, whatever the chunk boundaries are.

    `feed` returns the rows completed by the chunk, each a list of field payloads, with None for a null field.
    """

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._started = False
        self.finished = False

    def feed(self, chunk: bytes | bytearray | memoryview) -> list[list[bytes | None]]:
        self._buffer += chunk
        buffer = self._buffer
        position = 0
        rows: list[list[bytes | None]] = []
        if not self._started:
            if len(buffer) < 19:
                return rows
            if bytes(buffer[:11]) != COPY_SIGNATURE:
                raise CopyFormatError("the stream does not start with the binary COPY signature")
            (extension,) = struct.unpack_from(">i", buffer, 15)
            if len(buffer) < 19 + extension:
                return rows
            position = 19 + extension
            self._started = True
        while not self.finished and len(buffer) - position >= 2:
            (count,) = struct.unpack_from(">h", buffer, position)
            if count == -1:
                self.finished = True
                position += 2
                break
            row = self._row(buffer, position + 2, count)
            if row is None:
                break
            fields, position = row
            rows.append(fields)
        del buffer[:position]
        return rows

    @staticmethod
    def _row(buffer: bytearray, position: int, count: int) -> tuple[list[bytes | None], int] | None:
        fields: list[bytes | None] = []
        for _ in range(count):
            if len(buffer) - position < 4:
                return None
            (length,) = struct.unpack_from(">i", buffer, position)
            position += 4
            if length < 0:
                fields.append(None)
                continue
            if len(buffer) - position < length:
                return None
            fields.append(bytes(buffer[position : position + length]))
            position += length
        return fields, position


def float4_array_values(payload: bytes) -> NDArray[np.void]:
    """The elements of a binary one-dimensional `real[]`, as records whose `value` field is the big-endian float."""
    if len(payload) < _ARRAY_HEADER.size:
        raise CopyFormatError("an embedding is too short to be an array")
    dimensions, has_null, element_type = _ARRAY_HEADER.unpack_from(payload)
    if dimensions != 1 or has_null or element_type != FLOAT4_OID:
        raise CopyFormatError("an embedding is not a one-dimensional real[] without nulls")
    offset = _ARRAY_HEADER.size + _DIMENSION.size
    if len(payload) < offset:
        raise CopyFormatError("an embedding is too short to be an array")
    (size, _lower) = _DIMENSION.unpack_from(payload, _ARRAY_HEADER.size)
    if size < 1 or len(payload) != offset + size * _ELEMENT.itemsize:
        raise CopyFormatError("an embedding's length does not match its dimension")
    values = np.frombuffer(payload, dtype=_ELEMENT, count=size, offset=offset)
    if not (values["length"] == 4).all():
        raise CopyFormatError("an embedding holds a null element")
    return values


@dataclass(frozen=True)
class FaceFields:
    """One face row as the faces COPY returns it, with the embedding still in its wire form."""

    face_id: str
    asset_id: str
    box: tuple[int, int, int, int]
    image_size: tuple[int, int]
    local_datetime: datetime
    embedding: bytes


def parse_face_row(fields: Sequence[bytes | None]) -> FaceFields:
    """Decode the ten fields of `FACES_COPY_SQL`, in its order."""
    if len(fields) != FACE_FIELD_COUNT or any(field is None for field in fields):
        raise CopyFormatError(f"a face row needs {FACE_FIELD_COUNT} non-null fields")
    values = [field for field in fields if field is not None]
    ints = struct.unpack(">6i", b"".join(values[2:8]))
    (microseconds,) = struct.unpack(">q", values[8])
    return FaceFields(
        face_id=values[0].decode("ascii"),
        asset_id=values[1].decode("ascii"),
        box=(ints[0], ints[1], ints[2], ints[3]),
        image_size=(ints[4], ints[5]),
        local_datetime=PG_EPOCH + timedelta(microseconds=microseconds),
        embedding=values[9],
    )


class FaceMatrixBuilder:
    """Collects parsed face rows into a preallocated float32 matrix with `capacity` rows."""

    def __init__(self, capacity: int) -> None:
        self._capacity = capacity
        self._matrix: NDArray[np.float32] | None = None
        self._boxes = np.zeros((capacity, 4), dtype=np.int32)
        self._sizes = np.zeros((capacity, 2), dtype=np.int32)
        self._asset_of_face = np.zeros(capacity, dtype=np.int32)
        self._face_ids: list[str] = []
        self._assets: list[AssetRecord] = []
        self._asset_row: dict[str, int] = {}

    @property
    def rows(self) -> int:
        return len(self._face_ids)

    def add(self, fields: FaceFields) -> None:
        row = len(self._face_ids)
        values = float4_array_values(fields.embedding)
        dimension = int(values.shape[0])
        if self._matrix is None:
            # Zero pages cost no memory until a row lands on them, so the spare rows are free until used.
            self._matrix = np.zeros((self._capacity, dimension), dtype=np.float32)
        elif dimension != self._matrix.shape[1]:
            raise ValueError(f"Embeddings do not share one dimension: found {self._matrix.shape[1]} and {dimension}")
        self._matrix[row] = values["value"]
        self._boxes[row] = fields.box
        self._sizes[row] = fields.image_size
        asset = self._asset_row.get(fields.asset_id)
        if asset is None:
            asset = self._asset_row[fields.asset_id] = len(self._assets)
            self._assets.append(AssetRecord(fields.asset_id, fields.local_datetime))
        self._asset_of_face[row] = asset
        self._face_ids.append(fields.face_id)

    def build(self) -> FaceSnapshot:
        count = self.rows
        matrix = self._matrix if self._matrix is not None else np.zeros((self._capacity, 0), dtype=np.float32)
        return FaceSnapshot(
            face_ids=self._face_ids,
            embeddings=matrix,
            face_asset=self._asset_of_face[:count],
            boxes=self._boxes[:count],
            image_sizes=self._sizes[:count],
            assets=self._assets,
        )


def read_faces(
    chunks: Iterable[bytes | bytearray | memoryview], capacity: int, checkpoint: Callable[[], None]
) -> FaceSnapshot:
    """Build a snapshot from the chunks of a faces COPY, calling `checkpoint` every few thousand rows."""
    reader = BinaryCopyReader()
    builder = FaceMatrixBuilder(capacity)
    next_checkpoint = CHECKPOINT_ROWS
    for chunk in chunks:
        for fields in reader.feed(chunk):
            builder.add(parse_face_row(fields))
        if builder.rows >= next_checkpoint:
            checkpoint()
            next_checkpoint = builder.rows + CHECKPOINT_ROWS
    checkpoint()
    if not reader.finished:
        raise CopyFormatError("the COPY stream ended before its trailer")
    return builder.build()


# The owner lookup retries a connection error, a timeout, or a 5xx for this long in total.
# It backs off from the first delay and doubles to the cap.
# Compose starts the tool when the Immich container starts, not when it is healthy.
OWNER_LOOKUP_BOUND = 180.0
OWNER_LOOKUP_FIRST_DELAY = 2.0
OWNER_LOOKUP_MAX_DELAY = 30.0
# A backoff sleeps in slices this long, so a cancel is noticed within one slice.
OWNER_LOOKUP_SLICE = 0.5


FLIPPED_ORIENTATIONS = frozenset({5, 6, 7, 8, -90, 90})


def exif_oriented_size(width: int, height: int, orientation: str | None) -> tuple[int, int]:
    """The original image's size after its EXIF orientation, as Immich reads it, 0 by 0 where either side is missing."""
    if width <= 0 or height <= 0:
        return 0, 0
    try:
        flipped = int(orientation or "") in FLIPPED_ORIENTATIONS
    except ValueError:
        flipped = False
    return (height, width) if flipped else (width, height)


def asset_edits_from_rows(rows: Iterable[Sequence[Any]]) -> dict[str, AssetEdit]:
    """The edit lists `EDIT_LISTS_SQL` read, one `AssetEdit` per asset, from rows in sequence order per asset.

    An action Immich does not define is skipped, and an asset left with no edit has no entry.
    """
    crops: dict[str, CropRect] = {}
    steps: dict[str, list[EditStep]] = {}
    sizes: dict[str, tuple[int, int, int, int]] = {}
    for asset, action, parameters, width, height, exif_width, exif_height, orientation in rows:
        key = str(asset)
        original = exif_oriented_size(
            int(exif_width), int(exif_height), None if orientation is None else str(orientation)
        )
        sizes[key] = (int(width), int(height), *original)
        steps.setdefault(key, [])
        if action == "crop":
            crops[key] = CropRect(
                int(parameters["x"]), int(parameters["y"]), int(parameters["width"]), int(parameters["height"])
            )
        elif action == "rotate":
            steps[key].append(EditStep("rotate", angle=int(parameters["angle"]) % 360))
        elif action == "mirror" and parameters["axis"] in ("horizontal", "vertical"):
            steps[key].append(EditStep("mirror", axis=parameters["axis"]))
    return {
        asset: AssetEdit(crops.get(asset), tuple(steps[asset]), *sizes[asset])
        for asset in sizes
        if asset in crops or steps[asset]
    }


def read_edit_lists(conn: psycopg.Connection, owner: str, asset_ids: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
    """The edit list of each of the owner's given assets that has any, each edit as its action and parameters.

    The lists are in Immich's sequence order, the order `edits_fingerprint` reads them in.
    """
    found: dict[str, list[dict[str, Any]]] = {}
    for asset_id, action, parameters in conn.execute(ASSET_EDITS_SQL, (owner, list(asset_ids))).fetchall():
        found.setdefault(str(asset_id), []).append({"action": str(action), "parameters": parameters})
    return found


class OwnerLookupError(Exception):
    """The owner could not be resolved. `retryable` is true for a failure that a later attempt may not repeat."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


class PostgresSource:
    """Reads the faces, people, and assignments of one owner from Immich's database over a read-only session.

    The owner is a UUID, or a resolver that returns it. A resolver runs at the start of the first read, retrying a
    retryable `OwnerLookupError` with backoff, and its answer is kept for every later read.

    `journaled` names the assets the Orientation tab's journal holds a landed change for. Where it names any, an
    assignments read also fingerprints their edit lists and reads the Immich version through `server_version`.
    Both hooks can be slow, so `prefetch_assignments` runs them ahead of the read.
    So does the owner lookup, which can retry for minutes before the first read has resolved it.
    A caller that holds a lock runs it before taking the lock, and passes its answer to `load_assignments`.
    """

    def __init__(
        self,
        url: str,
        owner: str | Callable[[], str],
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        journaled: Callable[[], Collection[str]] = frozenset,
        server_version: Callable[[], str | None] = lambda: None,
    ) -> None:
        self._url = url
        self._journaled = journaled
        self._server_version = server_version
        self._sequence_lock = threading.Lock()
        self._sequence = 0
        self._owner: str | None = None
        self._resolver: Callable[[], str] | None = None
        if callable(owner):
            self._resolver = owner
        else:
            self._owner = check_uuid(owner, "the owner id")
        self._sleep = sleep
        self._clock = clock

    def _owner_id(self, checkpoint: Callable[[], None]) -> str:
        """The owner, resolved on first use. `checkpoint` runs between attempts, and a cancel raised there ends it."""
        if self._owner is not None:
            return self._owner
        assert self._resolver is not None
        started = self._clock()
        delay = OWNER_LOOKUP_FIRST_DELAY
        attempts = 0
        while True:
            attempts += 1
            try:
                owner = check_uuid(self._resolver(), "the owner id")
            except ValueError as error:
                raise OwnerLookupError(
                    f"The API key cannot read its user (the key needs user.read): {error}", retryable=False
                ) from error
            except OwnerLookupError as error:
                if not error.retryable:
                    raise
                if self._clock() - started + delay > OWNER_LOOKUP_BOUND:
                    raise OwnerLookupError(
                        f"The API key's user could not be looked up after {attempts} attempts: {error}",
                        retryable=True,
                    ) from error
                self._back_off(delay, checkpoint)
                delay = min(delay * 2, OWNER_LOOKUP_MAX_DELAY)
                continue
            self._owner = owner
            return owner

    def _resolved_owner(self) -> str:
        """The owner a read that may run under a lock uses. It never looks the owner up, so it cannot retry."""
        if self._owner is None:
            raise RuntimeError("The owner is resolved by the faces read or the prefetch, before a locked read")
        return self._owner

    def _back_off(self, seconds: float, checkpoint: Callable[[], None]) -> None:
        checkpoint()
        end = self._clock() + seconds
        while (remaining := end - self._clock()) > 0:
            self._sleep(min(OWNER_LOOKUP_SLICE, remaining))
            checkpoint()

    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        """Every store face, in a matrix with spare rows after them. `expect` gets the owner's store face count."""
        return self._read_faces(self._owner_id(checkpoint), checkpoint, expect)

    def _read_faces(
        self, owner: str, checkpoint: Callable[[], None], expect: Callable[[int], None] | None
    ) -> FaceSnapshot:
        with connect_read_only(self._url) as conn:
            row = conn.execute(FACES_COUNT_SQL, (owner,)).fetchone()
            count = int(row[0]) if row else 0
            if expect is not None:
                expect(count)
            with conn.cursor() as cur, cur.copy(FACES_COPY_SQL, (owner,)) as copy:
                return read_faces(copy, count + spare_capacity(count), checkpoint)

    def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
        """The named faces that are still store faces, with no spare rows."""
        ids = list(face_ids)
        owner = self._resolved_owner()
        with (
            connect_read_only(self._url) as conn,
            conn.cursor() as cur,
            cur.copy(FACES_BY_ID_COPY_SQL, (owner, ids)) as copy,
        ):
            return read_faces(copy, len(ids), lambda: None)

    def load_person_faces(self, person_ids: Sequence[str]) -> dict[str, list[str]]:
        """Every face of each named person that Immich has not deleted, whether or not it is a store face.

        A hidden face, a face on an archived or trashed asset, and a face with no embedding are all included.
        """
        ids = list(person_ids)
        owner = self._resolved_owner()
        faces: dict[str, list[str]] = {person_id: [] for person_id in ids}
        with connect_read_only(self._url) as conn:
            for group, face in conn.execute(PERSON_FACES_SQL, (owner, ids)).fetchall():
                faces[str(group)].append(str(face))
        return faces

    def prefetch_assignments(self) -> AssignmentPrefetch:
        """The owner, the journaled assets, and the Immich version where any is journaled. It reads no Postgres."""
        owner = self._owner_id(lambda: None)
        with self._sequence_lock:
            journaled = sorted(self._journaled())
            self._sequence += 1
            sequence = self._sequence
        return AssignmentPrefetch(journaled, self._server_version() if journaled else None, sequence, owner)

    def load_assignments(self, prefetched: AssignmentPrefetch | None = None) -> AssignmentSnapshot:
        """The owner's people, the person of every store face, None for a loose one, and the edited assets.

        It also holds the edit fingerprint of each journaled asset, and the Immich version where any is journaled.
        Where `prefetched` is given it supplies the owner and both, and the read looks nothing up outside Postgres.
        """
        if prefetched is None:
            prefetched = self.prefetch_assignments()
        owner = prefetched.owner
        if owner is None:
            raise ValueError("The assignments read needs the prefetch of a Postgres source, which names the owner")
        journaled = list(prefetched.journaled)
        with connect_read_only(self._url) as conn:
            people = [
                PersonRecord(str(group), name or None, bool(hidden), None if feature is None else str(feature))
                for group, name, hidden, feature in conn.execute(PEOPLE_SQL, (owner,)).fetchall()
            ]
            face_person = {
                str(face): None if group is None else str(group)
                for face, group in conn.execute(ASSIGNMENTS_SQL, (owner,)).fetchall()
            }
            manual_faces = frozenset(str(row[0]) for row in conn.execute(MANUAL_FACES_SQL, (owner,)).fetchall())
            asset_edits = asset_edits_from_rows(conn.execute(EDIT_LISTS_SQL, (owner,)).fetchall())
            edits = read_edit_lists(conn, owner, journaled) if journaled else {}
        return AssignmentSnapshot(
            people=people,
            face_person=face_person,
            asset_edits=asset_edits,
            edit_fingerprints={asset: edits_fingerprint(edits.get(asset, [])) for asset in journaled},
            immich_version=prefetched.immich_version if journaled else None,
            manual_faces=manual_faces,
        )


@dataclass(frozen=True)
class EmbeddingChunk:
    """Some assets' stored embeddings: `ids[i]` owns `matrix[i]`, a float32 row of the one dimension in the data."""

    ids: list[str]
    matrix: NDArray[np.float32]


def parse_embedding_row(fields: Sequence[bytes | None]) -> tuple[str, NDArray[np.float32]]:
    """Decode the two fields of the smart search COPY: the asset id and its embedding."""
    if len(fields) != EMBEDDING_FIELD_COUNT or fields[0] is None or fields[1] is None:
        raise CopyFormatError(f"an embedding row needs {EMBEDDING_FIELD_COUNT} non-null fields")
    return fields[0].decode("ascii"), np.asarray(float4_array_values(fields[1])["value"], dtype=np.float32)


def embedding_chunks(
    chunks: Iterable[bytes | bytearray | memoryview], rows: int = EMBEDDING_CHUNK_ROWS
) -> Generator[EmbeddingChunk]:
    """Group the rows of a smart search COPY into chunks of at most `rows`, never holding the whole stream.

    The column's type fixes one dimension for every row, which the data supplies.
    """
    reader = BinaryCopyReader()
    ids: list[str] = []
    vectors: list[NDArray[np.float32]] = []
    for chunk in chunks:
        for fields in reader.feed(chunk):
            asset_id, vector = parse_embedding_row(fields)
            ids.append(asset_id)
            vectors.append(vector)
            if len(ids) >= rows:
                yield EmbeddingChunk(ids, np.stack(vectors))
                ids, vectors = [], []
    if not reader.finished:
        raise CopyFormatError("the COPY stream ended before its trailer")
    if ids:
        yield EmbeddingChunk(ids, np.stack(vectors))


class SmartSearchReads:
    """The owner's CLIP embeddings from `smart_search`, over a read-only session for each call.

    Every read admits the assets the Orientation queue admits that have a row and no edit.
    """

    def __init__(self, url: str, owner: str) -> None:
        self._url = url
        self._owner = check_uuid(owner, "the owner id")

    def count(self) -> int:
        """How many admitted assets with no edit have a `smart_search` row."""
        with connect_read_only(self._url) as conn:
            row = conn.execute(SMART_SEARCH_COUNT_SQL, (self._owner,)).fetchone()
        return int(row[0]) if row else 0

    def sample(self, size: int, seed: int | str = 0) -> list[str]:
        """Up to `size` of those assets' ids, chosen by a hash of each id and the seed, so one seed repeats."""
        with connect_read_only(self._url) as conn:
            rows = conn.execute(SMART_SEARCH_SAMPLE_SQL, (self._owner, str(seed), size)).fetchall()
        return [str(row[0]) for row in rows]

    def read(self, asset_ids: Sequence[str]) -> EmbeddingChunk:
        """The embeddings of the named assets that are still admitted. An asset that is not is left out."""
        ids = [check_uuid(asset_id, "an asset id") for asset_id in asset_ids]
        with (
            connect_read_only(self._url) as conn,
            conn.cursor() as cur,
            cur.copy(SMART_SEARCH_BY_ID_COPY_SQL, (self._owner, ids)) as copy,
        ):
            chunks = list(embedding_chunks(copy, max(len(ids), 1)))
        if not chunks:
            return EmbeddingChunk([], np.zeros((0, 0), dtype=np.float32))
        return chunks[0]

    def stream(self, rows: int = EMBEDDING_CHUNK_ROWS) -> Generator[EmbeddingChunk]:
        """Every such asset's embedding in chunks of at most `rows`, all from one snapshot."""
        with (
            connect_read_only(self._url) as conn,
            conn.cursor() as cur,
            cur.copy(SMART_SEARCH_COPY_SQL, (self._owner,)) as copy,
        ):
            yield from embedding_chunks(copy, rows)
