"""The Orientation tab's suspect queue and its four sources (ARCHITECTURE.md section 14, Suspects).

The queue lives in `state.db`, and every source admits only images an owner-scoped database read confirms.
A suspect's `fixed` and `partner fixed` statuses are read from the asset's live edits and the edit change journal.
The apply and undo runs (section 14, Apply) are run kinds of `merge`'s run machinery.
They journal each change in `asset_edit_changes` before they send it, and readiness follows each asset's current change.
The fixed list and the face detection request (section 14, Then Faces) follow a fix once it is ready.
The request holds the run slot while it sends, and journals each chunk in `immich_job_requests` before it is sent.
"""

import copy
import hashlib
import io
import json
import sqlite3
import threading
import time
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, Literal, Protocol, cast

import numpy as np
import psycopg
from numpy.typing import NDArray
from PIL import Image

from immich_merge import state
from immich_merge.face_settings import queue_rows
from immich_merge.fingerprint import edit_actions, edits_fingerprint
from immich_merge.immich_client import ImageBytes, ImmichError, check_uuid, has_permission
from immich_merge.immich_schema import (
    ASSET_FACE_COUNTS_SQL,
    ASSET_FACES_SQL,
    DUPLICATE_IMAGES_SQL,
    ORIENTATION_ASSETS_SQL,
    ORIENTATION_IDS_SQL,
    ORIENTATION_NEWEST_SQL,
    PHOTOS_BY_SHA1_SQL,
    PHOTOS_SQL,
    PREVIEW_VERSIONS_SQL,
    check_smart_search,
    connect_read_only,
)
from immich_merge.media import CLOCKWISE
from immich_merge.merge import EARLIER_FAILURE, Mode, Run, RunKind, RunManager, RunRefused
from immich_merge.postgres_source import (
    EmbeddingChunk,
    OwnerLookupError,
    SmartSearchReads,
    read_edit_lists,
)
from immich_merge.state import (
    Client,
    DismissAnswer,
    EditChange,
    NewChange,
    Opinion,
    Photo,
    Proposal,
    Seen,
    Suspect,
    TurnItem,
    UserState,
)
from immich_merge.tested_versions import write_refusal

Source = Literal["duplicates", "clip", "rotation", "import", "search", "flag"]
Status = Literal["pending", "dismissed", "fixed", "partner fixed"]
FaceFilter = Literal["any", "at-most-one", "none"]

SOURCES: tuple[Source, ...] = ("duplicates", "clip", "rotation", "import", "search", "flag")
STATUSES: tuple[Status, ...] = ("pending", "dismissed", "fixed", "partner fixed")
TURNS = (90, 180, 270)
ASSET_IDS_MAX = 100_000
BUSY_QUEUES = ("thumbnailGeneration", "metadataExtraction", "smartSearch", "faceDetection", "duplicateDetection")
SEARCH_PRESETS = ("a photo rotated sideways", "an upside-down photo")
SEARCH_PRESET_LIMIT = 200
COMPARE_EDGE = 32
NOT_ADMITTED = (
    "not an image the Orientation tab can turn: it must be the key owner's image, on the timeline, not trashed, "
    "with recorded dimensions, and not a live photo, a GIF, or an SVG"
)

Edits = list[dict[str, Any]]

APPLY_KIND = "apply"
UNDO_KIND = "undo"
# Readiness compares Immich's edited preview, the size the grid shows and the asset proxy relays by default.
# The baseline and every later check fetch that one size, so no check compares two sizes.
READINESS_SIZE = "preview"
# A change whose new edited preview is not seen in this time is taken as ready, recorded as expired.
REDRAW_WAIT = timedelta(hours=24)
# How long after a change turns ready the asset proxy still asks the browser to revalidate, its own cache lifetime.
# So a preview served while an early signal set `ready_at` is not kept past the real redraw.
REVALIDATE_AFTER_READY = timedelta(days=1)
# How often a running apply or undo saves its results to its journal row, which every save rewrites whole.
RESULTS_SAVE_SECONDS = 2.0
# Where the admin key cannot read queues, how long a detection request holds an asset as `detection pending`.
DETECTION_FALLBACK = timedelta(hours=1)
EDIT_PERMISSIONS = ("asset.edit.get", "asset.edit.create", "asset.edit.delete")
DETECTION_PERMISSION = "job.create"
DETECTION_KIND = "detection"
DETECTION_WORK = "face detection request"
DETECTION_CHUNK = 100
REFUSALS_NAMED = 20
# Why step 1 refuses an asset, why steps 2 to 4 skip it, and why a stopped run never reached it.
PENDING_REDRAW = "pending redraw"
NOT_A_SUSPECT = "not a suspect"
NO_FIX = "no fix"
PARTNER_FIXED = "partner fixed"
DETECTION_PENDING = "detection pending"
CHANGED = "changed"
READ_FAILED = "read failed"
NOT_ATTEMPTED = "not attempted"
TAKEN_BACK = "taken back"
NOT_A_FIX = "not a fix"
REDRAW_EXPIRED = "redraw expired"


@dataclass(frozen=True)
class AssetFace:
    """One face on an asset that is not deleted.

    `named` says whether it sits on a person with a name.
    """

    face_id: str
    named: bool = False


@dataclass(frozen=True)
class DuplicateImage:
    """One image in an Immich duplicate group, with its recorded size after orientation and edits."""

    asset_id: str
    width: int
    height: int
    duplicate_id: str


def photo_identity(sha1: str | None, orientation: str | None, width: int | None, height: int | None) -> Photo:
    """The identity a record holds, from the columns of `PHOTOS_SQL`.

    The EXIF orientation is 1 to 8, and a missing tag is 1, since both display alike.
    It is None for any other value, and for a photo with no size.
    """
    width, height = width if width and width > 0 else None, height if height and height > 0 else None
    turned: int | None = None
    if width is not None and height is not None:
        if not orientation:
            turned = 1
        elif orientation in ("1", "2", "3", "4", "5", "6", "7", "8"):
            turned = int(orientation)
    return Photo(sha1, turned, width, height)


class SuspectSession(Protocol):
    """The owner-scoped reads of one database session."""

    def admitted(self, asset_ids: Sequence[str]) -> dict[str, tuple[int, int]]:
        """The images among the ids a source may queue, each with its width and height."""
        ...

    def newest_created_at(self) -> datetime | None:
        """The newest creation time among the owner's admitted images, on Immich's clock, None where there is none."""
        ...

    def image_ids(self) -> list[str]:
        """The id of every image a source may queue."""
        ...

    def preview_versions(self) -> dict[str, str]:
        """Every image the photo analysis reads, each with the version of its preview."""
        ...

    def duplicate_images(self) -> list[DuplicateImage]:
        """Every image a source may queue that sits in a duplicate group, by group."""
        ...

    def edits(self, asset_ids: Sequence[str]) -> dict[str, Edits]:
        """Each asset's edits that has any, as action and parameters, in Immich's sequence order."""
        ...

    def face_counts(self, asset_ids: Sequence[str]) -> dict[str, int]:
        """How many faces that are not deleted each asset holds."""
        ...

    def faces(self, asset_ids: Sequence[str]) -> dict[str, list[AssetFace]]:
        """The faces that are not deleted of each asset that has any, with their stored image sizes."""
        ...

    def photos(self, asset_ids: Sequence[str]) -> dict[str, Photo]:
        """What identifies each asset's original file."""
        ...

    def photos_by_sha1(self, sha1s: Sequence[str]) -> dict[str, Photo]:
        """The assets outside the trash whose original file has one of the SHA-1s, given in lowercase hex."""
        ...


class SuspectReads(Protocol):
    """Opens a session of owner-scoped reads; a failure to read raises `ReadFailedError`."""

    def open(self) -> AbstractContextManager[SuspectSession]:
        """Open one session, whose reads all see one snapshot."""
        ...


class ReadFailedError(Exception):
    """Immich's database, or the key's owner, could not be read."""


class OrientationClient(Protocol):
    """The Immich calls the sources make."""

    def smart_search(self, query: str, size: int, search_filter: dict[str, Any] | None = None) -> list[str]:
        """The ids a smart search ranks first."""
        ...

    def asset_image(self, asset_id: str, size: str, edited: bool = False) -> ImageBytes:
        """Fetch an asset image, the edited one when `edited`."""
        ...

    def asset_edits(self, asset_id: str) -> list[dict[str, Any]]:
        """An asset's edits, each with its id, action, and parameters, in Immich's sequence order."""
        ...

    def replace_asset_edits(self, asset_id: str, edits: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Replace an asset's whole edit list, which must not be empty."""
        ...

    def delete_asset_edits(self, asset_id: str) -> None:
        """Remove every edit of an asset."""
        ...

    def refresh_faces(self, asset_ids: list[str]) -> None:
        """Queue face detection again for each asset."""
        ...

    def close(self) -> None:
        """Release resources."""
        ...


class SuspectError(Exception):
    """A request the queue refuses, with the HTTP status that says why."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class _PostgresSession:
    def __init__(self, conn: psycopg.Connection, owner: str) -> None:
        self._conn = conn
        self._owner = owner

    def admitted(self, asset_ids: Sequence[str]) -> dict[str, tuple[int, int]]:
        rows = self._conn.execute(ORIENTATION_ASSETS_SQL, (self._owner, list(asset_ids))).fetchall()
        return {str(row[0]): (int(row[1]), int(row[2])) for row in rows}

    def newest_created_at(self) -> datetime | None:
        row = self._conn.execute(ORIENTATION_NEWEST_SQL, (self._owner,)).fetchone()
        return None if row is None or row[0] is None else cast("datetime", row[0])

    def image_ids(self) -> list[str]:
        rows = self._conn.execute(ORIENTATION_IDS_SQL, (self._owner,)).fetchall()
        return [str(row[0]) for row in rows]

    def preview_versions(self) -> dict[str, str]:
        rows = self._conn.execute(PREVIEW_VERSIONS_SQL, (self._owner,)).fetchall()
        return {str(row[0]): str(row[1]) for row in rows}

    def duplicate_images(self) -> list[DuplicateImage]:
        rows = self._conn.execute(DUPLICATE_IMAGES_SQL, (self._owner,)).fetchall()
        return [DuplicateImage(str(row[0]), int(row[1]), int(row[2]), str(row[3])) for row in rows]

    def edits(self, asset_ids: Sequence[str]) -> dict[str, Edits]:
        return read_edit_lists(self._conn, self._owner, asset_ids)

    def face_counts(self, asset_ids: Sequence[str]) -> dict[str, int]:
        rows = self._conn.execute(ASSET_FACE_COUNTS_SQL, (self._owner, list(asset_ids))).fetchall()
        return {str(row[0]): int(row[1]) for row in rows}

    def faces(self, asset_ids: Sequence[str]) -> dict[str, list[AssetFace]]:
        found: dict[str, list[AssetFace]] = {}
        for asset_id, face_id, named in self._conn.execute(ASSET_FACES_SQL, (self._owner, list(asset_ids))).fetchall():
            found.setdefault(str(asset_id), []).append(AssetFace(str(face_id), bool(named)))
        return found

    def photos(self, asset_ids: Sequence[str]) -> dict[str, Photo]:
        rows = self._conn.execute(PHOTOS_SQL, (self._owner, list(asset_ids))).fetchall()
        return {str(row[0]): photo_identity(row[1], row[2], row[3], row[4]) for row in rows}

    def photos_by_sha1(self, sha1s: Sequence[str]) -> dict[str, Photo]:
        hashes = [bytes.fromhex(sha1) for sha1 in sha1s]
        rows = self._conn.execute(PHOTOS_BY_SHA1_SQL, (self._owner, hashes)).fetchall()
        return {str(row[0]): photo_identity(row[1], row[2], row[3], row[4]) for row in rows}


def resolve_owner_id(resolve: Callable[[], str]) -> str:
    """The key's owner id, or a `ReadFailedError` saying why it could not be looked up."""
    try:
        return check_uuid(resolve(), "the owner id")
    except (OwnerLookupError, ValueError) as error:
        raise ReadFailedError(str(error)) from error


def database_failure(error: psycopg.Error) -> ReadFailedError:
    """The one read failure a database outage becomes, so every read of Immich's database words it alike."""
    return ReadFailedError(f"Reading Immich's database failed: {type(error).__name__}")


class PostgresSuspectReads:
    """The production reads, over a read-only session for the key's owner.

    The app shares one resolver, which keeps the owner once found, between this and the face store.
    A lookup that fails answers at once rather than retrying, since a request is waiting on it.
    """

    def __init__(self, url: str, resolve_owner: Callable[[], str]) -> None:
        self._url = url
        self._resolve = resolve_owner

    @contextmanager
    def open(self) -> Generator[SuspectSession]:
        owner = resolve_owner_id(self._resolve)
        try:
            with connect_read_only(self._url) as conn:
                yield _PostgresSession(conn, owner)
        except psycopg.Error as error:
            raise database_failure(error) from error


class PostgresEmbeddingReads:
    """The production `EmbeddingReads`, which resolve the key's owner on each call and map a failure to
    `ReadFailedError`.
    """

    def __init__(self, url: str, resolve_owner: Callable[[], str]) -> None:
        self._url = url
        self._resolve = resolve_owner

    def _reads(self) -> SmartSearchReads:
        return SmartSearchReads(self._url, resolve_owner_id(self._resolve))

    def smart_search_state(self) -> str:
        """Read the table's presence and grant."""
        try:
            with connect_read_only(self._url) as conn, conn.cursor() as cur:
                return check_smart_search(cur)
        except psycopg.Error as error:
            raise database_failure(error) from error

    def count(self) -> int:
        """Count the assets a scan can score."""
        return self._guarded(lambda reads: reads.count())

    def edited(self, asset_ids: Sequence[str]) -> set[str]:
        """Find the named assets that carry an edit."""
        with PostgresSuspectReads(self._url, self._resolve).open() as session:
            return set(session.edits(list(asset_ids)))

    def sample(self, size: int, seed: int | str = 0) -> list[str]:
        """Sample their ids."""
        return self._guarded(lambda reads: reads.sample(size, seed))

    def read(self, asset_ids: Sequence[str]) -> EmbeddingChunk:
        """Read the named assets' embeddings."""
        return self._guarded(lambda reads: reads.read(asset_ids))

    def stream(self, rows: int) -> Generator[EmbeddingChunk]:
        """Stream every embedding, mapping a database failure to `ReadFailedError`."""
        try:
            yield from self._reads().stream(rows)
        except psycopg.Error as error:
            raise database_failure(error) from error

    def _guarded[T](self, work: Callable[[SmartSearchReads], T]) -> T:
        reads = self._reads()
        try:
            return work(reads)
        except psycopg.Error as error:
            raise database_failure(error) from error


def fixed_assets(changes: Mapping[str, Sequence[EditChange]], edits: Mapping[str, Edits]) -> set[str]:
    """The assets in `changes` that have a fix, by `fix_of`.

    `edits` holds the live edits of every asset in `changes` that has any, and an asset it lacks has none.
    """
    return {asset_id for asset_id, mine in changes.items() if fix_of(mine, edits.get(asset_id, [])) is not None}


def pair_partners(rows: Sequence[Suspect]) -> dict[str, set[str]]:
    """Each asset's pair partners, read from either row's link, so a link written on one side holds for both."""
    partners: dict[str, set[str]] = {}
    for row in rows:
        if row.pair_asset_id is not None:
            partners.setdefault(row.asset_id, set()).add(row.pair_asset_id)
            partners.setdefault(row.pair_asset_id, set()).add(row.asset_id)
    return partners


def shown_status(row: Suspect, fixed: set[str], partners: Mapping[str, set[str]]) -> Status:
    """The status a suspect shows: `fixed` first, then `partner fixed`, then its stored one."""
    if row.asset_id in fixed:
        return "fixed"
    if not fixed.isdisjoint(partners.get(row.asset_id, ())):
        return "partner fixed"
    return "dismissed" if row.status == "dismissed" else "pending"


def turned_edits(edits: Sequence[Mapping[str, Any]], turn: int) -> Edits:
    """The edit list that turns the asset's edited preview clockwise by `turn` (section 14, Review).

    With no rotate edit, a rotate edit of the turn is added last.
    With one, the mirror edits after it decide the direction, since a mirror reverses a turn applied after it.
    With none or two its angle gains the turn, and with one it loses it.
    An angle that comes out at 0 removes the rotate edit, and every other edit keeps Immich's own values.
    """
    result = edit_actions(edits)
    index = next((position for position, edit in enumerate(result) if edit["action"] == "rotate"), None)
    if index is None:
        result.append({"action": "rotate", "parameters": {"angle": turn % 360}})
        return result
    mirrors = sum(1 for edit in result[index + 1 :] if edit["action"] == "mirror")
    current = int(result[index]["parameters"]["angle"])
    angle = (current - turn if mirrors == 1 else current + turn) % 360
    if angle == 0:
        del result[index]
    else:
        result[index]["parameters"]["angle"] = angle
    return result


def current_change(changes: Sequence[EditChange], live: Edits) -> EditChange | None:
    """The asset's current change: the newest landed change, an apply or an undo, whose after list equals its edits.

    `changes` is the asset's changes newest first, and an asset whose edits match none has no current change.
    """
    fingerprint = edits_fingerprint(live)
    return next(
        (change for change in changes if change.landed and edits_fingerprint(change.after) == fingerprint), None
    )


def fix_of(changes: Sequence[EditChange], live: Edits) -> EditChange | None:
    """The asset's fix: its newest landed apply whose after list equals its edits, or None where it is not fixed."""
    return current_change([change for change in changes if change.undo_of is None], live)


def detection_running(queues: list[dict[str, Any]]) -> bool:
    """Whether Immich's queue status shows face detection running, active or waiting."""
    return any(row["running"] for row in queue_rows(queues) if row["name"] == "faceDetection")


def busy_queues(queues: list[dict[str, Any]], names: Collection[str] = BUSY_QUEUES) -> list[str]:
    """The queues in `names` with active, waiting, or paused work. The default is those a scheduled scan waits for."""
    held: set[object] = set()
    for queue in queues:
        stats = cast("dict[str, Any]", queue.get("statistics") or {})
        if stats.get("paused"):
            held.add(queue.get("name"))
    return [row["name"] for row in queue_rows(queues, names) if row["running"] or row["name"] in held]


def gray_square(image: Image.Image) -> NDArray[np.float32]:
    return np.asarray(image.convert("L").resize((COMPARE_EDGE, COMPARE_EDGE), Image.Resampling.BOX), dtype=np.float32)


def duplicate_turn(copy: Image.Image, other: Image.Image) -> tuple[int, float] | None:
    """The clockwise quarter turn, 90 or 270, under which `copy` best matches `other`, and its confidence.

    Both images are reduced to small gray squares and compared by mean absolute difference.
    The confidence is the worse turn's difference minus the better one's, over the worse one's, from 0 to 1.
    Where both turns differ equally, both zero included as for two uniform images, neither is better.
    That proposes no turn, rather than dividing by zero or guessing.
    """
    target = gray_square(other)
    differences = {
        turn: float(np.mean(np.abs(gray_square(copy.transpose(CLOCKWISE[turn])) - target))) for turn in (90, 270)
    }
    better, worse = sorted(differences, key=lambda turn: differences[turn])
    if differences[worse] == differences[better]:
        return None
    return better, (differences[worse] - differences[better]) / differences[worse]


def _decode(image: ImageBytes) -> Image.Image:
    decoded = Image.open(io.BytesIO(image.content))
    decoded.load()
    return decoded


def swapped_pairs(images: Sequence[DuplicateImage]) -> list[tuple[DuplicateImage, DuplicateImage]]:
    """The duplicate groups of exactly two images whose recorded sizes are swapped, neither square.

    The group is counted among the images a source may queue.
    So a video or a trashed copy beside two images still leaves a pair whose link is unambiguous.
    A larger group adds nothing.
    """
    groups: dict[str, list[DuplicateImage]] = {}
    for image in images:
        groups.setdefault(image.duplicate_id, []).append(image)
    pairs: list[tuple[DuplicateImage, DuplicateImage]] = []
    for members in groups.values():
        if len(members) != 2:
            continue
        first, second = members
        if first.width != first.height and (first.width, first.height) == (second.height, second.width):
            pairs.append((first, second))
    return pairs


def _sort_key(row: Suspect) -> tuple[int, int, float, str, str]:
    """By source in `SOURCES` order, then confidence descending with none last, then age.

    So a page is the same on every request.
    """
    confidence = row.confidence
    return (
        SOURCES.index(cast("Source", row.source)),
        confidence is None,
        -(confidence or 0.0),
        row.created_at,
        row.asset_id,
    )


def _face_filter_admits(count: int, faces: FaceFilter) -> bool:
    """Whether a face count passes a filter other than `any`."""
    return count == 0 if faces == "none" else count <= 1


def _check_ids(asset_ids: Sequence[str]) -> list[str]:
    try:
        return [check_uuid(asset_id, f"asset id {asset_id!r}") for asset_id in asset_ids]
    except ValueError as error:
        raise SuspectError(422, str(error)) from error


def utc_now() -> datetime:
    return datetime.now(UTC)


def _unknown() -> bool | None:
    return None


def _nothing() -> None:
    return None


@dataclass(frozen=True)
class RunEnvironment:
    """What the apply and undo runs need from the app.

    `dry_run` is the tool's setting, and `permissions` the key's as Immich reports them now, None where it does not.
    `server_version` is read at the start of each run, None where it cannot be read.
    `detection_running` says whether the queue status shows face detection running, None where the admin key cannot
    read queues.
    `after_run` reads the store's assignments where the store is ready, after a live run.
    `require_store` raises the workbench's `NotReady` while the face store is not ready, which the fixed list needs.
    """

    runs: RunManager
    dry_run: Callable[[], bool]
    permissions: Callable[[], list[str] | None]
    server_version: Callable[[], str | None]
    allow_untested_version: bool
    detection_running: Callable[[], bool | None] = _unknown
    after_run: Callable[[], None] = _nothing
    require_store: Callable[[], None] = _nothing


@dataclass(frozen=True)
class _Admitted:
    """An asset step 1 admits: its live edits from `asset_edit`, and its fix, None where it has none."""

    live: Edits
    fix: EditChange | None


@dataclass
class EditWork:
    """What one apply or undo run holds while it takes its steps: its client, mode, and whether it may read edits."""

    kind: str
    journal_id: int
    mode: Mode
    can_get: bool
    client: OrientationClient
    # Whether an item is sent only while its turn is still stored as accepted.
    accepted_only: bool = False
    # The queue status, read once a run first needs it; empty until then.
    detection: list[bool | None] = field(default_factory=lambda: [])


@dataclass(frozen=True)
class _JudgedTurns:
    """The stored turns as one read judges them.

    `held` answers each current one, `stale` lists those out of date, and `admits` says whether the read admits the
    photo of any.
    """

    held: list[dict[str, Any]]
    stale: list[state.AcceptedTurn]
    admits: bool


class Orientation:
    """The tab's routes' work: the listing, the four sources, dismiss and restore, the runs, and the face phase."""

    def __init__(
        self,
        user: UserState,
        reads: SuspectReads,
        client: Callable[[], OrientationClient],
        environment: RunEnvironment | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._user = user
        self._reads = reads
        self._client = client
        self._environment = environment
        self._clock = clock
        self._scan_lock = threading.Lock()

    def bound(self, user: UserState) -> Orientation:
        """This tab's work under one handle, for work that outlives the request that began it."""
        other = copy.copy(self)
        other._user = user
        return other

    def _fixed(self, session: SuspectSession, asset_ids: set[str]) -> set[str]:
        changes = state.asset_changes(self._user, asset_ids)
        if not changes:
            return set()
        return fixed_assets(changes, session.edits(sorted(changes)))

    def is_queued_image(self, asset_id: str) -> bool:
        """Whether the asset is in the queue and still an image the owner-scoped read admits, for the asset proxy."""
        try:
            canonical = check_uuid(asset_id, "asset id")
        except ValueError:
            return False
        if not state.is_queued(self._user, canonical):
            return False
        with self._reads.open() as session:
            return canonical in session.admitted([canonical])

    def _shown(
        self, session: SuspectSession, rows: Sequence[Suspect], partners: Mapping[str, set[str]]
    ) -> tuple[dict[str, tuple[int, int]], dict[str, Status]]:
        """The size and the shown status of each row's asset that the owner-scoped read still admits."""
        admitted = session.admitted([row.asset_id for row in rows]) if rows else {}
        rows = [row for row in rows if row.asset_id in admitted]
        linked = {row.asset_id for row in rows} | {p for row in rows for p in partners.get(row.asset_id, ())}
        fixed = self._fixed(session, linked)
        return admitted, {row.asset_id: shown_status(row, fixed, partners) for row in rows}

    def page(
        self,
        source: Source | None,
        status: Status | None,
        faces: FaceFilter,
        limit: int,
        offset: int,
        compared: bool = False,
    ) -> dict[str, Any]:
        """`{total, counts, suspects}` for the queue's rows whose asset the owner-scoped read still admits."""
        rows = state.suspects(self._user)
        partners = pair_partners(rows)
        with self._reads.open() as session:
            admitted, shown = self._shown(session, rows, partners)
            rows = [row for row in rows if row.asset_id in admitted]
            counts: dict[str, Any] = {
                "source": {name: 0 for name in SOURCES},
                "status": {name: 0 for name in STATUSES},
            }
            for row in rows:
                counts["source"][row.source] += 1
                counts["status"][shown[row.asset_id]] += 1
            chosen = [
                row
                for row in rows
                if (source is None or row.source == source) and (status is None or shown[row.asset_id] == status)
            ]
            face_counts: dict[str, int] = {}
            if faces != "any" and chosen:
                face_counts = session.face_counts([row.asset_id for row in chosen])
                chosen = [row for row in chosen if _face_filter_admits(face_counts.get(row.asset_id, 0), faces)]
            comparable = self._compared(session, chosen, shown)
            counts["compared"] = len(comparable)
            if compared:
                chosen = comparable
            chosen.sort(key=_sort_key)
            window = chosen[offset : offset + limit]
            ids = [row.asset_id for row in window]
            edits = session.edits(ids) if ids else {}
            if faces == "any" and ids:
                face_counts = session.face_counts(ids)
            undo = self._undo_offers([asset_id for asset_id in ids if shown[asset_id] == "fixed"], edits)
            dismissed = [asset_id for asset_id in ids if shown[asset_id] == "dismissed"]
            answered = state.dismiss_answers(self._user, dismissed)
        opinions = state.turn_opinions(self._user, ids)
        return {
            "total": len(chosen),
            "counts": counts,
            "suspects": [
                {
                    **_suspect_json(
                        row, admitted[row.asset_id], edits.get(row.asset_id, []), face_counts, shown, opinions
                    ),
                    "paired": row.asset_id in partners,
                    "undo": undo.get(row.asset_id),
                    "dismiss_answer": answered.get(row.asset_id),
                }
                for row in window
            ],
        }

    def _compared(self, session: SuspectSession, rows: Sequence[Suspect], shown: Mapping[str, Status]) -> list[Suspect]:
        """The pending rows the rotation comparison takes, less each whose photo has edits now.

        It lists what to answer: an answer given while a photo is edited counts nothing in `scripts/rotation_score.py`.
        """
        judged = state.compared_suspects(self._user) if rows else set[str]()
        rows = [row for row in rows if row.asset_id in judged and shown[row.asset_id] == "pending"]
        edited = session.edits([row.asset_id for row in rows]) if rows else {}
        return [row for row in rows if row.asset_id not in edited]

    def turns(self) -> dict[str, Any]:
        """The accepted turns in the order they were accepted, each with its suspect as a listing answers it.

        A turn whose suspect no longer shows pending, or whose photo has other edits now, is deleted rather than
        answered. The turns are read before the photos, and one accepted since, the same turn again included, is never
        deleted by this read.
        Where the read admits none of their photos, it answers none and deletes none.
        Another API key or a restored database is likelier than every photo leaving at once.
        """
        judged = self._judge()
        if judged.admits and judged.stale:
            state.drop_turns(self._user, judged.stale)
        return {"turns": judged.held}

    def _judge(self) -> _JudgedTurns:
        """Read the stored turns and judge each as current or out of date, deleting none."""
        stored = state.accepted_turns(self._user)
        if not stored:
            return _JudgedTurns([], [], False)
        wanted = {turn.asset_id for turn in stored}
        rows = state.suspects(self._user)
        partners = pair_partners(rows)
        by_id = {row.asset_id: row for row in rows if row.asset_id in wanted}
        with self._reads.open() as session:
            admitted, shown = self._shown(session, list(by_id.values()), partners)
            if not admitted:
                return _JudgedTurns([], stored, False)
            ids = sorted(admitted)
            edits = session.edits(ids)
            face_counts = session.face_counts(ids)
        opinions = state.turn_opinions(self._user, ids)
        held: list[dict[str, Any]] = []
        stale: list[state.AcceptedTurn] = []
        for turn in stored:
            live = edits.get(turn.asset_id, [])
            if shown.get(turn.asset_id) != "pending" or edits_fingerprint(live) != turn.edits_fingerprint:
                stale.append(turn)
                continue
            row = by_id[turn.asset_id]
            suspect = {
                **_suspect_json(row, admitted[row.asset_id], live, face_counts, shown, opinions),
                "paired": row.asset_id in partners,
                "undo": None,
                "dismiss_answer": None,
            }
            held.append({"turn": turn.turn, "bulk": turn.bulk, "suspect": suspect})
        return _JudgedTurns(held, stale, True)

    def accept(self, asset_id: str, turn: int, fingerprint: str, client: Client = "script") -> dict[str, Any]:
        """Store the turn the user accepted, unless its suspect or its edits moved on since the card showed them."""
        (canonical,) = _check_ids([asset_id])
        item = TurnItem(canonical, turn, fingerprint)
        taken, seen = self._open_items([item], state.pair_rows(self._user, canonical))
        if not taken or not state.accept_turn(self._user, item, client, seen):
            raise SuspectError(
                409, "The photo no longer shows pending with the edits its card showed. Refresh to see it as it is."
            )
        return {"asset_id": canonical, "turn": turn}

    def correct(
        self, asset_id: str, answer: DismissAnswer | int, fingerprint: str, client: Client = "script"
    ) -> dict[str, Any]:
        """Replace a dismissed photo's answer with another, or change nothing and refuse.

        A turn is held against the edits the card showed, as `accept` holds it.
        """
        (canonical,) = _check_ids([asset_id])
        mark = state.change_mark(self._user)
        rows = state.pair_rows(self._user, canonical)
        partners = pair_partners(rows).get(canonical, set())
        with self._reads.open() as session:
            fixed = self._fixed(session, {canonical, *partners})
            admitted = session.admitted([canonical])
            seen = _seen(session, [canonical])
        current = canonical in admitted and canonical in seen and seen[canonical].edits_fingerprint == fingerprint
        refused = not fixed.isdisjoint({canonical, *partners}) or (not isinstance(answer, str) and not current)
        if refused or not state.correct_answer(
            self._user, canonical, answer, fingerprint, partners, mark, client, seen
        ):
            raise SuspectError(409, "The photo's answer was not changed, since the photo moved on.")
        return {"asset_id": canonical, "answer": answer}

    def accept_bulk(self, items: Sequence[tuple[str, int, str]], client: Client = "script") -> dict[str, Any]:
        """Replace the turns an earlier bulk accept took with these, and answer every accepted turn.

        It passes over an asset the user accepted a turn on, and one whose suspect or edits moved on meanwhile.
        With none to store, it keeps the earlier ones where `turns` would keep them, the read admitting no photo.
        """
        turns = _turn_items(items)
        taken, seen = self._open_items(turns, state.suspects(self._user)) if turns else ([], {})
        judged = self._judge()
        if taken or judged.admits:
            state.replace_bulk_turns(self._user, taken, client, seen, turns, judged.stale)
        return self.turns()

    def _open_items(self, items: Sequence[TurnItem], rows: Sequence[Suspect]) -> tuple[list[TurnItem], dict[str, Seen]]:
        """The items whose suspect shows pending and whose photo has the edits the item names, and their photos."""
        wanted = {item.asset_id for item in items}
        with self._reads.open() as session:
            _, shown = self._shown(session, [row for row in rows if row.asset_id in wanted], pair_partners(rows))
            ids = sorted(asset_id for asset_id, status in shown.items() if status == "pending")
            seen = _seen(session, ids)
        taken = [
            item
            for item in items
            if item.asset_id in seen and seen[item.asset_id].edits_fingerprint == item.edits_fingerprint
        ]
        return taken, seen

    def remove_turns(self, asset_ids: Sequence[str], client: Client = "script") -> dict[str, int]:
        """Delete each asset's accepted turn."""
        return {"removed": state.remove_turns(self._user, _check_ids(asset_ids), client)}

    def _undo_offers(self, fixed: list[str], edits: Mapping[str, Edits]) -> dict[str, dict[str, Any]]:
        """Each fixed asset's fix, which the card offers to undo."""
        if not fixed:
            return {}
        changes = state.asset_changes(self._user, fixed)
        offers: dict[str, dict[str, Any]] = {}
        for asset_id in fixed:
            live, mine = edits.get(asset_id, []), changes.get(asset_id, [])
            fix = fix_of(mine, live)
            if fix is None:
                continue
            offers[asset_id] = {"change_id": fix.id}
        return offers

    def unpair(self, asset_ids: Sequence[str]) -> dict[str, Any]:
        """Clear the pair link on both rows of each asset's pair, so a partner-fixed copy shows pending again."""
        ids = list(dict.fromkeys(_check_ids(asset_ids)))
        changed = state.unpair(self._user, ids)
        moved = set(changed)
        return {"changed": changed, "skipped": [asset_id for asset_id in ids if asset_id not in moved]}

    def changes(self, asset_id: str | None, limit: int) -> list[dict[str, Any]]:
        """The change journal newest first, each change with whether it is its asset's fix, read from live edits."""
        canonical = None if asset_id is None else _check_ids([asset_id])[0]
        rows = state.list_changes(self._user, canonical, limit)
        ids = sorted({change.asset_id for change in rows})
        if not ids:
            return []
        with self._reads.open() as session:
            edits = session.edits(ids)
        landed = state.asset_changes(self._user, ids)
        fixes: dict[str, int] = {}
        for each in ids:
            fix = fix_of(landed.get(each, []), edits.get(each, []))
            if fix is not None:
                fixes[each] = fix.id
        return [_change_json(change, fixes.get(change.asset_id) == change.id) for change in rows]

    def ready(self, change: EditChange, client: OrientationClient) -> tuple[str | None, bool]:
        """A change's `ready_at`, checked now while it has none, and whether it expired rather than was seen.

        Ready means the edited preview Immich serves now differs from the change's baseline.
        Readiness only moves from not ready to ready, so once `ready_at` is set no check fetches the preview again.
        A change still not ready `REDRAW_WAIT` after it was journaled is recorded ready, as expired.
        A fetch that fails is not a redraw, so it leaves the change not ready until it expires.
        """
        if change.ready_at is not None:
            return change.ready_at, change.redraw_expired
        try:
            drawn: str | None = _sha256(client.asset_image(change.asset_id, READINESS_SIZE, edited=True))
        except ImmichError:
            drawn = None
        if drawn is not None and drawn != change.baseline_sha256:
            return state.set_ready(self._user, change.id)
        if self._clock() >= datetime.fromisoformat(change.created_at) + REDRAW_WAIT:
            return state.set_ready(self._user, change.id, expired=True)
        return None, False

    def needs_revalidation(self, asset_id: str) -> bool:
        """Whether the asset proxy serves the asset with `no-cache`, for its current change's redraw.

        That holds while the current change, an apply or an undo, is not ready.
        It holds for `REVALIDATE_AFTER_READY` after it turned ready too, so a preview served early is not kept.
        An expired change ends it, and a change still being written, `sent`, starts it before Immich answers.
        The journal is read first, so an asset with no landed change costs no database read.
        Its edits are read from `asset_edit`, never the store, so the rule holds while the store loads or lags.
        A failed read answers `no-cache`, the side that never keeps a stale preview.
        """
        try:
            canonical = check_uuid(asset_id, "asset id")
        except ValueError:
            return False
        outcomes = (*state.LANDED_OUTCOMES, "sent")
        changes = state.asset_changes(self._user, [canonical], outcomes).get(canonical, [])
        if not changes:
            return False
        if any(change.outcome == "sent" for change in changes):
            return True
        try:
            with self._reads.open() as session:
                live = session.edits([canonical]).get(canonical, [])
        except ReadFailedError:
            return True
        current = current_change(changes, live)
        if current is None:
            return False
        client = self._client()
        try:
            ready_at, expired = self.ready(current, client)
        finally:
            client.close()
        if ready_at is None:
            return True
        return not expired and self._clock() < datetime.fromisoformat(ready_at) + REVALIDATE_AFTER_READY

    def apply(self, items: Sequence[tuple[str, int, str]], *, accepted_only: bool = False) -> dict[str, Any]:
        """Start an apply run of each asset's turn, checked against the edit fingerprint its card showed.

        With `accepted_only`, as the route asks, it refuses the run where any of the turns is no longer accepted.
        The run then skips each photo whose turn is taken back before its change is journaled.
        """
        environment = self._run_environment()
        turns = _turn_items(items)

        def begin() -> EditRun:
            bound = self.bound(self._user.fixed())
            if accepted_only:
                bound._require_accepted(turns)
            return bound._begin(APPLY_KIND, [asdict(turn) for turn in turns], accepted_only)

        return environment.runs.launch(begin)

    def _require_accepted(self, turns: Sequence[TurnItem]) -> None:
        """Refuse turns another browser removed, changed, or applied since this one read them."""
        stored = state.stored_turns(self._user, turns)
        gone = sum(turn not in stored for turn in turns)
        if gone:
            raise SuspectError(
                422, f"The accepted turns changed, so no run was started. No longer accepted: {gone} of {len(turns)}."
            )

    def undo(self, asset_ids: Sequence[str]) -> dict[str, Any]:
        """Start an undo run of each asset's fix."""
        environment = self._run_environment()
        work = [{"asset_id": asset_id} for asset_id in _unique_ids(asset_ids)]
        return environment.runs.launch(lambda: self.bound(self._user.fixed())._begin(UNDO_KIND, work))

    def _run_environment(self) -> RunEnvironment:
        if self._environment is None:
            raise SuspectError(503, "The apply and undo runs are not configured")
        return self._environment

    def _begin(self, kind: str, work: list[dict[str, Any]], accepted_only: bool = False) -> EditRun:
        """Decide the mode, read the version, and journal the run, under the run manager's lock.

        A live run is refused before anything is journaled where the key's permissions are unreported or the version
        is untested. A key lacking an edit permission makes the run a dry run, named in `dry_run_reason`.
        """
        environment = self._run_environment()
        dry_run = environment.dry_run()
        try:
            permissions = environment.permissions()
        except RunRefused:
            if not dry_run:
                raise
            permissions = None
        mode: Mode = "live"
        reason: str | None = None
        if dry_run:
            mode, reason = "dry_run", "The dry run setting is on."
        elif permissions is None:
            raise RunRefused(
                403,
                "The API key's permissions could not be read, so whether it holds "
                f"{', '.join(EDIT_PERMISSIONS)} is unknown",
            )
        else:
            missing = [name for name in EDIT_PERMISSIONS if not has_permission(permissions, name)]
            if missing:
                mode, reason = "dry_run", f"The API key lacks {', '.join(missing)}."
        version = environment.server_version()
        if mode == "live":
            refusal = write_refusal(lambda: version, environment.allow_untested_version)
            if refusal is not None:
                raise RunRefused(403, refusal)
        items = [{**entry, "outcome": None, "detail": None, "change_id": None} for entry in work]
        payload = {"time": state.now(), "mode": mode, "dry_run_reason": reason, "version": version, "items": work}
        client = self._client()
        try:
            journal_id, created = state.start_merge(
                self._user, None, payload, mode, edit_results(items, reason, None), kind
            )
        except BaseException:
            client.close()
            raise
        run_type = ApplyRun if kind == APPLY_KIND else UndoRun
        return run_type(
            journal_id=journal_id,
            started_at=created,
            mode=mode,
            user=self._user,
            orientation=self,
            work=EditWork(kind, journal_id, mode, has_permission(permissions, "asset.edit.get"), client, accepted_only),
            items=items,
            dry_run_reason=reason,
            after_run=environment.after_run,
        )

    def edit_one(
        self, work: EditWork, item: Mapping[str, Any], sent: Callable[[int], None]
    ) -> tuple[str, str | None, int | None]:
        """Take one asset's steps 1 to 8 (section 14, Apply) and answer its outcome, detail, and journaled change.

        Steps 1 to 4 send nothing, so a failed call in them skips the asset as `read failed` with nothing journaled.
        A turn taken back since the run began is looked for last, so a photo that moved on is named for that instead.
        """
        asset_id: str = item["asset_id"]
        checked = self._refusal(work, asset_id)
        if not isinstance(checked, _Admitted):
            return (*checked, None)
        live, fix = checked.live, checked.fix
        undo = work.kind == UNDO_KIND
        if work.can_get:
            try:
                before = edit_actions(work.client.asset_edits(asset_id))
            except ImmichError as error:
                return READ_FAILED, f"Reading its edits: {error}", None
        else:
            before = live
        expected = edits_fingerprint(fix.after) if undo and fix is not None else item.get("edits_fingerprint")
        if edits_fingerprint(before) != expected:
            what = "its fix left" if undo else "its card showed"
            return CHANGED, f"Its edits are no longer the ones {what}", None
        after = edit_actions(fix.before) if undo and fix is not None else turned_edits(before, int(item["turn"]))
        try:
            baseline = _sha256(work.client.asset_image(asset_id, READINESS_SIZE, edited=True))
        except ImmichError as error:
            return READ_FAILED, f"Fetching its edited preview: {error}", None
        try:
            with self._reads.open() as session:
                face_ids = [face.face_id for face in session.faces([asset_id]).get(asset_id, [])]
        except ReadFailedError as error:
            return READ_FAILED, f"Reading its faces: {error}", None
        turn = _applied_turn(item)
        if work.accepted_only and turn is not None and not state.stored_turns(self._user, [turn]):
            what = "You took this turn back, changed it, or dismissed the photo while the run was going"
            return TAKEN_BACK, f"{what}, so nothing was sent", None
        live_run = work.mode == "live"
        change_id = state.journal_change(
            self._user,
            NewChange(
                work.journal_id,
                asset_id,
                work.mode,
                before,
                after,
                baseline,
                face_ids,
                "sent" if live_run else "simulated",
                fix.id if undo and fix is not None else None,
            ),
            clear_proposal=live_run,
        )
        if not live_run:
            return "simulated", None, change_id
        sent(change_id)
        outcome, detail = _write(work.client, asset_id, before, after)
        state.set_change_outcome(self._user, change_id, outcome, detail, turn)
        return outcome, detail, change_id

    def _refusal(self, work: EditWork, asset_id: str) -> tuple[str, str] | _Admitted:
        """Step 1: the asset's refusal and its reason, or its live edits and its fix where none applies."""
        rows = {row.asset_id: row for row in state.pair_rows(self._user, asset_id)}
        partners = sorted(pair_partners(list(rows.values())).get(asset_id, set()))
        try:
            with self._reads.open() as session:
                admitted = session.admitted([asset_id])
                edits = session.edits([asset_id, *partners])
        except ReadFailedError as error:
            return READ_FAILED, f"Reading the asset: {error}"
        live = edits.get(asset_id, [])
        changes = state.asset_changes(self._user, [asset_id, *partners])
        mine = changes.get(asset_id, [])
        current = current_change(mine, live)
        if current is not None and self.ready(current, work.client)[0] is None:
            return PENDING_REDRAW, f"Immich has not yet drawn the edited preview of change {current.id}"
        if asset_id not in rows or asset_id not in admitted:
            return NOT_A_SUSPECT, f"It is not in the queue, or it is {NOT_ADMITTED}"
        fix = fix_of(mine, live)
        if work.kind == UNDO_KIND and fix is None:
            return NO_FIX, "It has no fix to undo"
        if work.kind == APPLY_KIND:
            fixed = fixed_assets({partner: changes.get(partner, []) for partner in partners}, edits)
            if fixed:
                return PARTNER_FIXED, f"Its pair partner {', '.join(sorted(fixed))} has a fix"
        if self._detection_pending(work, asset_id, current):
            return DETECTION_PENDING, "A face detection request for it may still be running in Immich"
        return _Admitted(live, fix)

    def _detection_pending(self, work: EditWork, asset_id: str, current: EditChange | None) -> bool:
        """Whether a detection request for the asset, journaled after its current change, may still be running.

        It is while the queue status shows face detection running, or for an hour after the request where the admin key
        cannot read queues.
        """
        opened = state.open_detection_requests(self._user, asset_id, None if current is None else current.created_at)
        if not opened:
            return False
        if not work.detection:
            work.detection.append(None if self._environment is None else self._environment.detection_running())
        return _detection_may_run(work.detection[0], opened, self._clock())

    def fixed(self, limit: int, offset: int) -> dict[str, Any]:
        """`{total, assets}`, the fixed assets newest fix first, each with its faces and its current change's readiness.

        Only assets the owner-scoped read still admits are listed.
        Faces and their counts are read from `asset_face`, since the store can lag, but the crops need the store.
        So the list answers the store's `NotReady` until it is ready.
        """
        if self._environment is not None:
            self._environment.require_store()
        changes = state.asset_changes(self._user)
        if not changes:
            return {"total": 0, "assets": []}
        with self._reads.open() as session:
            ids = sorted(changes)
            admitted = session.admitted(ids)
            edits = session.edits(ids)
            fixes: dict[str, tuple[EditChange, EditChange]] = {}
            for asset_id in ids:
                live = edits.get(asset_id, [])
                fix = fix_of(changes[asset_id], live) if asset_id in admitted else None
                if fix is not None:
                    fixes[asset_id] = (fix, current_change(changes[asset_id], live) or fix)
            ordered = sorted(fixes, key=lambda asset_id: fixes[asset_id][0].id, reverse=True)
            window = ordered[offset : offset + limit]
            faces = session.faces(window) if window else {}
        readiness = self._readiness([fixes[asset_id][1] for asset_id in window])
        return {
            "total": len(ordered),
            "assets": [
                _fixed_json(
                    asset_id,
                    admitted[asset_id],
                    edits.get(asset_id, []),
                    fixes[asset_id],
                    readiness[asset_id],
                    faces.get(asset_id, []),
                )
                for asset_id in window
            ],
        }

    def _readiness(self, changes: Sequence[EditChange]) -> dict[str, tuple[str | None, bool]]:
        """Each change's `ready_at` and whether it expired, by its asset, checking only a change not yet ready."""
        found = {change.asset_id: (change.ready_at, change.redraw_expired) for change in changes}
        waiting = [change for change in changes if change.ready_at is None]
        if not waiting:
            return found
        client = self._client()
        try:
            for change in waiting:
                found[change.asset_id] = self.ready(change, client)
        finally:
            client.close()
        return found

    def refresh_faces(self, asset_ids: Sequence[str]) -> list[dict[str, Any]]:
        """Send the face detection request, gated and journaled, and answer the rows of the chunks it reached.

        A live request is refused with 403 where the key's permissions are unread or lack `job.create`, or the version
        is untested. A dry run is allowed on any version, and journals each chunk as `simulated` with nothing sent.
        It holds the run slot while it checks and sends, so it is refused with 409 while any run is active.
        Meanwhile `GET /api/merge/current` answers the held document of kind `DETECTION_KIND`, and a start is refused
        naming `DETECTION_WORK`. Each row carries that document's `held_id`, so a client knows its own request there.
        It is refused with 409 too unless every asset is a fix whose current change is ready, and not expired.
        """
        environment = self._run_environment()
        ids = _unique_ids(asset_ids)
        mode: Mode = "dry_run" if environment.dry_run() else "live"
        if mode == "live":
            permissions = environment.permissions()
            if permissions is None:
                raise RunRefused(
                    403,
                    "The API key's permissions could not be read, "
                    f"so whether it holds {DETECTION_PERMISSION} is unknown",
                )
            if not has_permission(permissions, DETECTION_PERMISSION):
                raise RunRefused(
                    403,
                    f"The API key lacks {DETECTION_PERMISSION}, which the face detection request needs. "
                    "Each photo's menu in Immich holds the same action",
                )
        version = environment.server_version()
        if mode == "live":
            refusal = write_refusal(lambda: version, environment.allow_untested_version)
            if refusal is not None:
                raise RunRefused(403, refusal)
        with environment.runs.hold(DETECTION_KIND, DETECTION_WORK, mode) as held_id:
            client = self._client()
            try:
                refused = self._detection_refusals(ids, client)
                if refused:
                    raise RunRefused(409, _detection_refusal(refused))
                journaled = self._send_detection(ids, mode, version, client)
            finally:
                client.close()
        return [{**asdict(request), "held_id": held_id} for request in state.job_requests(self._user, journaled)]

    def _detection_refusals(self, asset_ids: Sequence[str], client: OrientationClient) -> list[tuple[str, str]]:
        """Each asset the face detection request refuses, with the reason, in the order given.

        An asset is refused unless the owner-scoped read admits it, it has a fix, and its current change is ready.
        A change whose redraw was not seen before it expired is refused too, since detection on the old preview finds
        the same faces again.
        The reasons are `NOT_A_FIX`, `PENDING_REDRAW`, and `REDRAW_EXPIRED`.
        """
        with self._reads.open() as session:
            admitted = session.admitted(asset_ids)
            edits = session.edits(asset_ids)
        changes = state.asset_changes(self._user, asset_ids)
        refused: list[tuple[str, str]] = []
        for asset_id in asset_ids:
            live, mine = edits.get(asset_id, []), changes.get(asset_id, [])
            fix = fix_of(mine, live) if asset_id in admitted else None
            if fix is None:
                refused.append((asset_id, NOT_A_FIX))
                continue
            ready_at, expired = self.ready(current_change(mine, live) or fix, client)
            if ready_at is None:
                refused.append((asset_id, PENDING_REDRAW))
            elif expired:
                refused.append((asset_id, REDRAW_EXPIRED))
        return refused

    def _send_detection(
        self, asset_ids: Sequence[str], mode: Mode, version: str | None, client: OrientationClient
    ) -> list[int]:
        """Journal and send the request in chunks of `DETECTION_CHUNK`, and answer the journal rows' ids.

        Each live chunk is journaled `pending` before it is sent, and then has its outcome.
        An error Immich answered from 400 to 499 is `refused`, and the chunks after it are still sent.
        A chunk with no answer, or an answer other than 204 and 400 to 499, is `unknown`.
        Immich may have queued it.
        It ends the request, so the chunks after it are neither journaled nor sent, and no slow Immich holds the slot
        for every chunk's timeout.
        """
        journaled: list[int] = []
        for start in range(0, len(asset_ids), DETECTION_CHUNK):
            chunk = list(asset_ids[start : start + DETECTION_CHUNK])
            if mode == "dry_run":
                journaled.append(
                    state.journal_job_request(self._user, state.DETECTION_JOB, chunk, mode, version, "simulated")
                )
                continue
            request_id = state.journal_job_request(self._user, state.DETECTION_JOB, chunk, mode, version, "pending")
            journaled.append(request_id)
            try:
                client.refresh_faces(chunk)
            except ImmichError as error:
                outcome = "refused" if error.refused else "unknown"
                state.set_job_request_outcome(self._user, request_id, outcome, str(error)[:500])
                if outcome == "unknown":
                    break
            else:
                state.set_job_request_outcome(self._user, request_id, "sent", None)
        return journaled

    def detection_warning(self) -> dict[str, Any]:
        """Whether a merge confirmation warns that a face detection Immich runs may still be deleting faces.

        It warns while the queue status shows face detection running.
        Where the admin key cannot read queues, it warns for `DETECTION_FALLBACK` after the newest live request that
        may have reached Immich.
        """
        running = None if self._environment is None else self._environment.detection_running()
        last = state.last_detection_request(self._user)
        warn = _detection_may_run(running, [] if last is None else [last], self._clock())
        return {"running": running, "last_request_at": last, "warn": warn}

    def newest_created_at(self) -> datetime | None:
        """The newest creation time among the owner's admitted images, on Immich's clock, for the scan watermark."""
        with self._reads.open() as session:
            return session.newest_created_at()

    def scan_duplicates(self) -> dict[str, Any]:
        """Queue both copies of each duplicate pair with swapped sizes, linked, each with the turn that matches."""
        if not self._scan_lock.acquire(blocking=False):
            raise SuspectError(409, "A duplicate scan is already running")
        try:
            return self._scan()
        finally:
            self._scan_lock.release()

    def _scan(self) -> dict[str, Any]:
        mark = state.change_mark(self._user)
        with self._reads.open() as session:
            pairs = swapped_pairs(session.duplicate_images())
            fixed = self._fixed(session, {image.asset_id for pair in pairs for image in pair})
        rows = {row.asset_id: row for row in state.suspects(self._user)}
        proposals: list[Proposal] = []
        unscored = 0
        error: str | None = None
        client = self._client()
        try:
            for first, second in pairs:
                scored: tuple[int, float] | None = None
                if _takes_turn(rows.get(first.asset_id), first.asset_id, fixed) or _takes_turn(
                    rows.get(second.asset_id), second.asset_id, fixed
                ):
                    try:
                        scored = duplicate_turn(
                            _decode(client.asset_image(first.asset_id, "thumbnail", edited=True)),
                            _decode(client.asset_image(second.asset_id, "thumbnail", edited=True)),
                        )
                    except (ImmichError, OSError, ValueError, Image.DecompressionBombError) as failure:
                        unscored += 1
                        error = error or f"{first.asset_id} and {second.asset_id}: {failure}"
                proposals.extend(_pair_proposals(first.asset_id, second.asset_id, scored))
        finally:
            client.close()
        counts = state.add_suspects(self._user, proposals, fixed, mark)
        return {
            "pairs": len(pairs),
            "added": counts.added,
            "updated": counts.updated,
            "kept": counts.kept,
            "unscored": unscored,
            "error": error,
        }

    def confirmable(self, asset_ids: Sequence[str]) -> tuple[dict[str, str], set[str]]:
        """The ids the CLIP scan confirms, and the live set of fixed assets among all of them.

        An id with no row or a pending row is confirmed, a row that already has a turn included, unless it is fixed.
        Those with a row come first, since the user may answer them soon, and each group keeps the order given.
        Each id comes with the fingerprint of its edits now, which its opinion and proposal are stored with.
        """
        rows = {row.asset_id: row for row in state.suspects(self._user)}
        with self._reads.open() as session:
            fixed = self._fixed(session, set(asset_ids))
            found = [
                asset_id
                for asset_id in asset_ids
                if asset_id not in fixed and ((row := rows.get(asset_id)) is None or row.status == "pending")
            ]
            found.sort(key=lambda asset_id: asset_id not in rows)
            edits = session.edits(found) if found else {}
        return {asset_id: edits_fingerprint(edits.get(asset_id, [])) for asset_id in found}, fixed

    def image_ids(self) -> list[str]:
        """Every admitted image, which the rotation scan judges from."""
        with self._reads.open() as session:
            return session.image_ids()

    def proposable(self, asset_ids: Sequence[str]) -> tuple[set[str], set[str], set[str]]:
        """The ids still admitted, those of them with no edit and no fix, and the live set of fixed assets among all.

        An undo can leave a fixed photo with no edit, so the edits alone do not say.
        """
        with self._reads.open() as session:
            admitted = set(session.admitted(list(asset_ids)))
            fixed = self._fixed(session, set(asset_ids))
            edited = session.edits(sorted(admitted))
        return admitted, admitted - fixed - set(edited), fixed

    def proposals(self, source: Source) -> list[Suspect]:
        """The pending rows of the source that hold a proposed turn, whatever status the tab shows."""
        return [
            row
            for row in state.suspects(self._user)
            if row.source == source and row.status == "pending" and row.proposed_turn is not None
        ]

    def waiting(self, source: Source) -> int:
        """How many proposals of the source wait for an answer, each on a suspect the tab shows pending.

        A photo with a turn accepted against the edits it has now is answered, applied or not.
        """
        wanted = self.proposals(source)
        if not wanted:
            return 0
        partners = pair_partners(state.suspects(self._user))
        accepted = {turn.asset_id: turn.edits_fingerprint for turn in state.accepted_turns(self._user)}
        with self._reads.open() as session:
            _, shown = self._shown(session, wanted, partners)
            held = [asset_id for asset_id in shown if asset_id in accepted]
            edits = session.edits(held) if held else {}
        answered = {each for each in held if accepted[each] == edits_fingerprint(edits.get(each, []))}
        return sum(status == "pending" and asset_id not in answered for asset_id, status in shown.items())

    def fixed_among(self, asset_ids: Sequence[str]) -> set[str]:
        """The named assets that have a fix, read live."""
        with self._reads.open() as session:
            return self._fixed(session, set(asset_ids))

    def search(self, prompt: str, limit: int, search_filter: dict[str, Any] | None = None) -> dict[str, Any]:
        """Queue the images a smart search ranks first, with no proposed turn.

        `search_filter` is Immich's smart search filter, which the scheduled scans use to limit it to new assets.
        """
        mark = state.change_mark(self._user)
        client = self._client()
        try:
            found = client.smart_search(prompt, limit, search_filter)
        except ImmichError as error:
            raise SuspectError(502, f"Smart search failed: {error}") from error
        finally:
            client.close()
        ranked: dict[str, None] = {}
        for asset_id in found:
            try:
                ranked[check_uuid(asset_id, "asset id")] = None
            except ValueError:
                continue
        ids = list(ranked)
        with self._reads.open() as session:
            admitted = session.admitted(ids) if ids else {}
            fixed = self._fixed(session, set(admitted))
        # A prompt can hold a person's name, so the record keeps only a built-in one.
        detector = {"name": "search", "prompt": prompt if prompt in SEARCH_PRESETS else "custom"}
        proposals = [Proposal(asset_id, "search", detector=detector) for asset_id in ids if asset_id in admitted]
        counts = state.add_suspects(self._user, proposals, fixed, mark)
        return {
            "results": len(found),
            "rejected": len(found) - len(proposals),
            "added": counts.added,
            "updated": counts.updated,
            "kept": counts.kept,
        }

    def flag(self, asset_id: str, client: Client = "script") -> dict[str, Any]:
        """Queue the asset as the user flagged it from the workbench, with no proposed turn."""
        (canonical,) = _check_ids([asset_id])
        with self._reads.open() as session:
            admitted = session.admitted([canonical])
            seen = _seen(session, [canonical] if canonical in admitted else [])
        if canonical not in admitted:
            raise SuspectError(422, f"{canonical} is {NOT_ADMITTED}")
        added = state.flag_suspect(self._user, canonical, "flag", client, seen.get(canonical))
        return {"asset_id": canonical, "added": added}

    def dismiss(
        self, asset_ids: Sequence[str], answer: DismissAnswer = "upright", client: Client = "script"
    ) -> dict[str, Any]:
        """Dismiss each suspect showing `pending`, recording what the user says of the photo."""
        return self._set_status(asset_ids, "dismissed", client, answer)

    def restore(self, asset_ids: Sequence[str], client: Client = "script") -> dict[str, Any]:
        """Return each suspect showing `dismissed` to `pending`.

        Dismiss and restore act only on a suspect showing either, never on one showing `fixed` or `partner fixed`.
        """
        return self._set_status(asset_ids, "pending", client)

    def _set_status(
        self,
        asset_ids: Sequence[str],
        target: Literal["pending", "dismissed"],
        client: Client,
        answer: DismissAnswer = "upright",
    ) -> dict[str, Any]:
        ids = list(dict.fromkeys(_check_ids(asset_ids)))
        mark = state.change_mark(self._user)
        rows = state.suspects(self._user)
        partners = pair_partners(rows)
        by_id = {row.asset_id: row for row in rows}
        wanted = {asset_id for asset_id in ids if asset_id in by_id}
        with self._reads.open() as session:
            fixed = self._fixed(session, wanted | {p for asset_id in wanted for p in partners.get(asset_id, ())})
            seen = _seen(session, sorted(wanted)) if target == "dismissed" else {}
        shown = {asset_id: shown_status(by_id[asset_id], fixed, partners) for asset_id in wanted}
        blocked = {asset_id for asset_id, status in shown.items() if status not in ("pending", "dismissed")}
        changed = state.set_suspect_status(
            self._user,
            [asset_id for asset_id in ids if asset_id in wanted],
            target,
            blocked,
            partners,
            mark,
            client,
            seen,
            answer,
            len(ids) > 1,
        )
        moved = set(changed)
        return {
            "changed": changed,
            "skipped": [
                {"asset_id": asset_id, "status": shown.get(asset_id)} for asset_id in ids if asset_id not in moved
            ],
        }


def _seen(session: SuspectSession, asset_ids: Sequence[str]) -> dict[str, Seen]:
    """The identity and live edits of each asset the read finds, as a record of a decision about it holds them."""
    if not asset_ids:
        return {}
    edits = session.edits(asset_ids)
    photos = session.photos(asset_ids)
    return {
        asset_id: Seen(photos[asset_id], edits.get(asset_id, []), edits_fingerprint(edits.get(asset_id, [])))
        for asset_id in asset_ids
        if asset_id in photos
    }


def _takes_turn(row: Suspect | None, asset_id: str, fixed: set[str]) -> bool:
    """Whether a source's proposed turn could land on this asset's row, so scoring it is worth an Immich call."""
    if asset_id in fixed:
        return False
    return row is None or (row.status == "pending" and row.proposed_turn is None)


def _pair_proposals(first: str, second: str, scored: tuple[int, float] | None) -> list[Proposal]:
    """Both copies, linked, each with its turn.

    Turning both thumbnails together changes no difference, so the second copy's turn is the first's opposite with
    the same confidence.
    """
    detector = {"name": "duplicates"}
    if scored is None:
        return [
            Proposal(first, "duplicates", second, detector=detector),
            Proposal(second, "duplicates", first, detector=detector),
        ]
    turn, confidence = scored
    return [
        Proposal(first, "duplicates", second, turn, confidence, detector=detector),
        Proposal(second, "duplicates", first, 360 - turn, confidence, detector=detector),
    ]


def _below_threshold(opinion: Opinion) -> bool:
    """Whether the opinion names a turn below its detector's threshold, which the tab treats as no other turn."""
    return opinion.turn != 0 and opinion.detail.get("above_threshold") is False


def _suspect_json(
    row: Suspect,
    size: tuple[int, int],
    edits: Edits,
    face_counts: Mapping[str, int],
    shown: Mapping[str, Status],
    opinions: Mapping[str, Sequence[Opinion]],
) -> dict[str, Any]:
    live = edits_fingerprint(edits)
    return {
        "asset_id": row.asset_id,
        "width": size[0],
        "height": size[1],
        "edits": edits,
        "edits_fingerprint": live,
        "face_count": face_counts.get(row.asset_id, 0),
        "source": row.source,
        "pair_asset_id": row.pair_asset_id,
        "proposed_turn": row.proposed_turn,
        # False too for a proposal stored with no fingerprint, so bulk accept skips what it cannot check.
        "proposal_current": row.proposed_turn is not None and row.proposal_fingerprint == live,
        "confidence": row.confidence,
        "opinions": [
            {"detector": opinion.detector, "turn": opinion.turn, "confidence": opinion.confidence}
            for opinion in opinions.get(row.asset_id, [])
            if opinion.edits_fingerprint == live and not _below_threshold(opinion)
        ],
        "status": shown[row.asset_id],
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _turn_items(items: Sequence[tuple[str, int, str]]) -> list[TurnItem]:
    ids = _unique_ids([asset_id for asset_id, _, _ in items])
    return [TurnItem(asset_id, turn, fingerprint) for asset_id, (_, turn, fingerprint) in zip(ids, items, strict=True)]


def _applied_turn(item: Mapping[str, Any]) -> TurnItem | None:
    """The turn an apply run's item sends, or None for an undo's item."""
    if "turn" not in item:
        return None
    return TurnItem(item["asset_id"], item["turn"], item["edits_fingerprint"])


def _unique_ids(asset_ids: Sequence[str]) -> list[str]:
    ids = _check_ids(asset_ids)
    if len(set(ids)) != len(ids):
        raise SuspectError(422, "An asset appears more than once")
    return ids


def _sha256(image: ImageBytes) -> str:
    return hashlib.sha256(image.content).hexdigest()


def _write(client: OrientationClient, asset_id: str, before: Edits, after: Edits) -> tuple[str, str | None]:
    """Steps 6 to 8: send the after list, re-read the edits, and judge the outcome as a settings write does.

    A 4xx answer is `refused` with its reason.
    A write with no answer or a 5xx is judged by the re-read, since Immich may have applied it.
    It is `verified` where it did, and `not applied` where the edits are still the before list.
    A re-read that fails is `unknown`, and one that shows any other list is `mismatch`.
    """
    unconfirmed: str | None = None
    try:
        if after:
            client.replace_asset_edits(asset_id, after)
        else:
            client.delete_asset_edits(asset_id)
    except ImmichError as error:
        if error.refused:
            return "refused", str(error)
        unconfirmed = str(error)
    try:
        reread = edit_actions(client.asset_edits(asset_id))
    except ImmichError as error:
        prefix = "" if unconfirmed is None else f"{unconfirmed}, then "
        return "unknown", f"{prefix}re-reading its edits failed: {error}"
    found = edits_fingerprint(reread)
    if found == edits_fingerprint(after):
        return "verified", None
    if unconfirmed is not None and found == edits_fingerprint(before):
        return "not applied", unconfirmed
    return "mismatch", f"Immich holds {json.dumps(reread)[:300]}"


def _change_json(change: EditChange, is_fix: bool) -> dict[str, Any]:
    return {
        "id": change.id,
        "run_id": change.run_id,
        "created_at": change.created_at,
        "asset_id": change.asset_id,
        "mode": change.mode,
        "before": change.before,
        "after": change.after,
        "face_ids": change.face_ids,
        "outcome": change.outcome,
        "detail": change.detail,
        "undo_of": change.undo_of,
        "ready_at": change.ready_at,
        "redraw_expired": change.redraw_expired,
        "is_fix": is_fix,
    }


def _fixed_json(
    asset_id: str,
    size: tuple[int, int],
    live: Edits,
    changes: tuple[EditChange, EditChange],
    readiness: tuple[str | None, bool],
    faces: Sequence[AssetFace],
) -> dict[str, Any]:
    """One fixed asset: its fix, its current change's readiness, and its faces, each named and journaled or not.

    `ready` says whether the face detection request would take it: its current change is ready and did not expire.
    """
    fix, current = changes
    ready_at, expired = readiness
    journaled = set(fix.face_ids)
    shown = [{"face_id": face.face_id, "named": face.named, "journaled": face.face_id in journaled} for face in faces]
    return {
        "asset_id": asset_id,
        "width": size[0],
        "height": size[1],
        "edits_fingerprint": edits_fingerprint(live),
        "edited": bool(live),
        "change_id": fix.id,
        "current_change_id": current.id,
        "ready_at": ready_at,
        "redraw_expired": expired,
        "ready": ready_at is not None and not expired,
        "faces": shown,
        "face_count": len(shown),
        "named_face_count": sum(1 for face in shown if face["named"]),
        "journaled_face_count": sum(1 for face in shown if face["journaled"]),
    }


def _detection_refusal(refused: Sequence[tuple[str, str]]) -> str:
    """The 409 a face detection request answers, naming at most `REFUSALS_NAMED` assets and counting the rest."""
    named = ", ".join(f"{asset_id} ({reason})" for asset_id, reason in refused[:REFUSALS_NAMED])
    rest = len(refused) - REFUSALS_NAMED
    more = f", and {rest} more" if rest > 0 else ""
    return (
        "Face detection is sent only for fixed photos whose new edited preview Immich has drawn, "
        f"and these are not: {named}{more}"
    )


def _detection_may_run(running: bool | None, requested: Sequence[str], now: datetime) -> bool:
    """Whether face detection may be running in Immich: as the queue status says, else within the fallback window.

    `running` is None where the admin key cannot read queues.
    Then it is while `DETECTION_FALLBACK` has not passed since any of the `requested` creation times.
    """
    if running is not None:
        return running
    return any(now < datetime.fromisoformat(created) + DETECTION_FALLBACK for created in requested)


def edit_results(items: list[dict[str, Any]], dry_run_reason: str | None, error: str | None) -> dict[str, Any]:
    """An apply or undo run's results, which its journal row stores and its state document carries.

    Each item names its asset, its outcome, None until it has one, the outcome's detail, and its journaled change.
    """
    return {
        "totals": {"assets": len(items)},
        "done": sum(1 for item in items if item["outcome"] not in (None, "sent")),
        "items": items,
        "dry_run_reason": dry_run_reason,
        "error": error,
    }


class EditRun(Run):
    """One apply or undo run executing on a background thread, one asset at a time in the order given."""

    def __init__(
        self,
        *,
        journal_id: int,
        started_at: str,
        mode: Mode,
        user: UserState,
        orientation: Orientation,
        work: EditWork,
        items: list[dict[str, Any]],
        dry_run_reason: str | None,
        after_run: Callable[[], None],
    ) -> None:
        super().__init__(journal_id=journal_id, started_at=started_at, mode=mode, user=user)
        self._orientation = orientation
        self._work = work
        self._items = items
        self._reason = dry_run_reason
        self._after_run = after_run
        self._saved = time.monotonic()

    def results(self) -> dict[str, Any]:
        with self._lock:
            return edit_results([dict(item) for item in self._items], self._reason, self._error)

    def _fields(self) -> dict[str, Any]:
        return self.results()

    def _set(self, index: int, outcome: str, detail: str | None, change_id: int | None) -> None:
        """Record an item's outcome, and save the results at most every `RESULTS_SAVE_SECONDS`.

        The change journal holds each change before it is sent, so the startup sweep rebuilds what a save missed.
        """
        with self._lock:
            self._items[index].update(outcome=outcome, detail=detail, change_id=change_id)
            due = time.monotonic() >= self._saved + RESULTS_SAVE_SECONDS
            if due:
                self._saved = time.monotonic()
        if due:
            state.save_merge_results(self._user, self.journal_id, self.results())

    def _execute(self) -> None:
        for index, item in enumerate(self._items):
            self.check_stop()

            def sent(change_id: int, index: int = index) -> None:
                self._set(index, "sent", None, change_id)

            outcome, detail, change_id = self._orientation.edit_one(self._work, item, sent)
            self._set(index, outcome, detail, change_id)

    def _ended(self) -> str:
        """The outcome over the items the user did not take back, since skipping one of those is no failure."""
        with self._lock:
            outcomes = {item["outcome"] for item in self._items} - {TAKEN_BACK}
        if self._mode == "dry_run":
            return "simulated" if outcomes <= {"simulated"} else "partial"
        return "completed" if outcomes <= {"verified"} else "partial"

    def _halted(self, reason: str) -> None:
        self._skip_rest(reason)

    def _crashed(self, error: Exception) -> None:
        """A change left `sent` may have reached Immich, so it is recorded `unknown`."""
        with self._lock:
            in_flight = [(index, dict(item)) for index, item in enumerate(self._items) if item["outcome"] == "sent"]
        for index, item in in_flight:
            change_id: int = item["change_id"]
            detail = f"unverified: {type(error).__name__}: {error}"[:500]
            state.set_change_outcome(self._user, change_id, "unknown", detail, _applied_turn(item))
            self._set(index, "unknown", detail, change_id)
        self._skip_rest(EARLIER_FAILURE)

    def _skip_rest(self, reason: str) -> None:
        with self._lock:
            for item in self._items:
                if item["outcome"] is None:
                    item.update(outcome=NOT_ATTEMPTED, detail=reason)

    def _close(self) -> None:
        """Read the store's assignments after a live run that may have landed a change, then release the client."""
        try:
            with self._lock:
                landed = any(item["outcome"] in state.LANDED_OUTCOMES for item in self._items)
            if self._mode == "live" and landed:
                self._after_run()
        finally:
            self._work.client.close()


class ApplyRun(EditRun):
    """An apply run, which turns each asset by its accepted turn."""

    kind: ClassVar[str] = APPLY_KIND


class UndoRun(EditRun):
    """An undo run, which writes each asset's fix's before list back."""

    kind: ClassVar[str] = UNDO_KIND


def sweep_edit_run(
    conn: sqlite3.Connection, owner_id: str, journal_id: int, _payload: dict[str, Any], results: dict[str, Any]
) -> dict[str, Any]:
    """Close an apply or undo row the process did not finish, in the startup sweep's transaction.

    Each change it left `sent` becomes `interrupted`, in the journal and in the row's results, since it may have
    reached Immich. The results are saved only now and then, so an item's change in the journal decides its outcome.
    An item with no change and no saved outcome is `not attempted`.
    The accepted turn of an interrupted apply is spent, as that of any other landed one is.
    """
    journaled = state.interrupt_sent_changes(conn, owner_id, journal_id)
    items: list[dict[str, Any]] = []
    for item in cast("list[dict[str, Any]]", results.get("items", [])):
        change = journaled.get(str(item.get("asset_id")))
        if change is not None:
            change_id, outcome, detail = change
            applied = _applied_turn(item)
            if applied is not None and outcome in state.LANDED_OUTCOMES:
                state.spend_turn(conn, owner_id, applied)
            items.append({**item, "outcome": outcome, "detail": detail, "change_id": change_id})
        elif item.get("outcome") in (None, "sent"):
            items.append({**item, "outcome": NOT_ATTEMPTED, "detail": "interrupted"})
        else:
            items.append(item)
    return edit_results(items, results.get("dry_run_reason"), results.get("error"))


def _edit_document(_user: UserState, row: dict[str, Any], _detail: bool) -> dict[str, Any]:
    """An apply or undo row's own fields of its state document, from its stored results."""
    results: dict[str, Any] = row["results"]
    items = cast("list[dict[str, Any]]", results.get("items", []))
    return edit_results(items, results.get("dry_run_reason"), results.get("error"))


APPLY = RunKind(APPLY_KIND, _edit_document, sweep_edit_run)
UNDO = RunKind(UNDO_KIND, _edit_document, sweep_edit_run)
