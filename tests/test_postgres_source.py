"""The binary COPY reader on constructed bytes, and `PostgresSource` against a scratch schema when a database is set."""

import os
import struct
import uuid
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from typing import Any

import numpy as np
import psycopg
import pytest
from psycopg import conninfo, sql

from immich_merge import orientation, postgres_source
from immich_merge.face_store import AssetEdit, AssignmentSnapshot, CropRect, EditStep, FaceStore
from immich_merge.immich_schema import check_database, connect_read_only
from immich_merge.postgres_source import (
    BinaryCopyReader,
    CopyFormatError,
    FaceFields,
    OwnerLookupError,
    PostgresSource,
    asset_edits_from_rows,
    embedding_chunks,
    exif_oriented_size,
    float4_array_values,
    parse_embedding_row,
    parse_face_row,
    read_faces,
    spare_capacity,
)

HEADER = postgres_source.COPY_SIGNATURE + struct.pack(">ii", 0, 0)
TRAILER = struct.pack(">h", -1)
ASSET_A = "11111111-1111-4111-8111-111111111111"
ASSET_B = "22222222-2222-4222-8222-222222222222"


def field(payload: bytes | None) -> bytes:
    return struct.pack(">i", -1) if payload is None else struct.pack(">i", len(payload)) + payload


def real_array(values: Sequence[float]) -> bytes:
    body = b"".join(struct.pack(">i", 4) + struct.pack(">f", value) for value in values)
    return struct.pack(">iii", 1, 0, 700) + struct.pack(">ii", len(values), 1) + body


def face_fields(face_id: str, asset_id: str, embedding: Sequence[float], micros: int = 0) -> list[bytes | None]:
    box = struct.pack(">4i", 1, 2, 3, 4)
    return [
        face_id.encode(),
        asset_id.encode(),
        *(box[i : i + 4] for i in range(0, 16, 4)),
        struct.pack(">i", 640),
        struct.pack(">i", 480),
        struct.pack(">q", micros),
        real_array(embedding),
    ]


def tuple_bytes(fields: Sequence[bytes | None]) -> bytes:
    return struct.pack(">h", len(fields)) + b"".join(field(payload) for payload in fields)


def stream(rows: Sequence[Sequence[bytes | None]], trailer: bool = True) -> bytes:
    return HEADER + b"".join(tuple_bytes(row) for row in rows) + (TRAILER if trailer else b"")


def embedding_row(asset: str, values: Sequence[float]) -> list[bytes | None]:
    return [asset.encode(), real_array(values)]


def face_id(n: int) -> str:
    return str(uuid.UUID(int=n))


def test_reader_returns_each_row_whatever_the_chunking() -> None:
    data = stream([face_fields(face_id(1), ASSET_A, [3.0, 4.0]), face_fields(face_id(2), ASSET_B, [1.0, 0.0])])
    whole = BinaryCopyReader().feed(data)
    reader = BinaryCopyReader()
    pieces = [row for i in range(len(data)) for row in reader.feed(data[i : i + 1])]
    assert len(whole) == 2
    assert pieces == whole
    assert reader.finished


def test_reader_skips_a_header_extension_and_reads_nulls() -> None:
    data = postgres_source.COPY_SIGNATURE + struct.pack(">ii", 0, 3) + b"xyz" + tuple_bytes([b"a", None]) + TRAILER
    assert BinaryCopyReader().feed(data) == [[b"a", None]]


def test_reader_rejects_a_stream_without_the_signature() -> None:
    with pytest.raises(CopyFormatError, match="signature"):
        BinaryCopyReader().feed(b"not a copy stream at all")


def test_reader_waits_for_a_complete_header() -> None:
    reader = BinaryCopyReader()
    assert reader.feed(HEADER[:5]) == []
    assert reader.feed(HEADER[5:]) == []
    extended = BinaryCopyReader()
    assert extended.feed(postgres_source.COPY_SIGNATURE + struct.pack(">ii", 0, 9) + b"x") == []


def test_float4_array_values_and_rejections() -> None:
    assert float4_array_values(real_array([1.5, -2.0]))["value"].tolist() == [1.5, -2.0]
    with pytest.raises(CopyFormatError, match="too short"):
        float4_array_values(b"abc")
    with pytest.raises(CopyFormatError, match="too short"):
        float4_array_values(struct.pack(">iii", 1, 0, 700))
    with pytest.raises(CopyFormatError, match="one-dimensional"):
        float4_array_values(struct.pack(">iii", 2, 0, 700) + bytes(16))
    with pytest.raises(CopyFormatError, match="one-dimensional"):
        float4_array_values(struct.pack(">iii", 1, 1, 700) + struct.pack(">ii", 1, 1) + bytes(8))
    with pytest.raises(CopyFormatError, match="one-dimensional"):
        float4_array_values(struct.pack(">iii", 1, 0, 701) + struct.pack(">ii", 1, 1) + bytes(8))
    with pytest.raises(CopyFormatError, match="does not match"):
        float4_array_values(real_array([1.0, 2.0])[:-1])
    with pytest.raises(CopyFormatError, match="does not match"):
        float4_array_values(struct.pack(">iii", 1, 0, 700) + struct.pack(">ii", 0, 1))
    null_element = struct.pack(">iii", 1, 0, 700) + struct.pack(">ii", 1, 1) + struct.pack(">i", -1) + bytes(4)
    with pytest.raises(CopyFormatError, match="null element"):
        float4_array_values(null_element)


def test_parse_face_row_decodes_every_field() -> None:
    parsed = parse_face_row(face_fields(face_id(7), ASSET_A, [1.0, 2.0], micros=86_400_000_000 + 5))
    assert parsed.face_id == face_id(7)
    assert parsed.asset_id == ASSET_A
    assert parsed.box == (1, 2, 3, 4)
    assert parsed.image_size == (640, 480)
    assert parsed.local_datetime == datetime(2000, 1, 2, 0, 0, 0, 5)
    assert float4_array_values(parsed.embedding).shape == (2,)


@pytest.mark.parametrize("fields", [[b"x"] * 9, [*face_fields(face_id(1), ASSET_A, [1.0])[:9], None]])
def test_parse_face_row_rejects_a_short_or_null_row(fields: list[bytes | None]) -> None:
    with pytest.raises(CopyFormatError, match="non-null"):
        parse_face_row(fields)


def test_read_faces_fills_one_matrix_with_spare_rows_and_dedups_assets() -> None:
    data = stream(
        [
            face_fields(face_id(1), ASSET_A, [3.0, 4.0], micros=1),
            face_fields(face_id(2), ASSET_A, [1.0, 0.0], micros=999),
            face_fields(face_id(3), ASSET_B, [0.0, 2.0], micros=2),
        ]
    )
    snapshot = read_faces([data[:40], data[40:]], capacity=6, checkpoint=lambda: None)
    assert list(snapshot.face_ids) == [face_id(1), face_id(2), face_id(3)]
    assert snapshot.embeddings.shape == (6, 2)
    assert snapshot.embeddings.dtype == np.float32
    assert snapshot.embeddings[:3].tolist() == [[3.0, 4.0], [1.0, 0.0], [0.0, 2.0]]
    assert not snapshot.embeddings[3:].any()
    assert [asset.id for asset in snapshot.assets] == [ASSET_A, ASSET_B]
    assert snapshot.assets[0].local_datetime == datetime(2000, 1, 1, 0, 0, 0, 1)
    assert snapshot.face_asset.tolist() == [0, 0, 1]
    assert snapshot.boxes.shape == (3, 4)
    assert snapshot.image_sizes.tolist() == [[640, 480]] * 3
    store = FaceStore(snapshot, postgres_assignments([face_id(1), face_id(2), face_id(3)]))
    assert store.spare_rows == 3
    assert store.embeddings.base is snapshot.embeddings


def postgres_assignments(face_ids: Sequence[str]) -> AssignmentSnapshot:
    return AssignmentSnapshot([], dict.fromkeys(face_ids))


def test_read_faces_names_the_dimensions_when_they_differ() -> None:
    data = stream([face_fields(face_id(1), ASSET_A, [1.0, 2.0]), face_fields(face_id(2), ASSET_A, [1.0, 2.0, 3.0])])
    with pytest.raises(ValueError, match=r"do not share one dimension: found 2 and 3"):
        read_faces([data], 4, lambda: None)


def test_read_faces_needs_the_trailer_and_allows_no_rows() -> None:
    with pytest.raises(CopyFormatError, match="trailer"):
        read_faces([stream([face_fields(face_id(1), ASSET_A, [1.0])], trailer=False)], 2, lambda: None)
    empty = read_faces([stream([])], 1024, lambda: None)
    assert list(empty.face_ids) == []
    assert empty.embeddings.shape == (1024, 0)


def test_read_faces_calls_the_checkpoint_every_few_thousand_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(postgres_source, "CHECKPOINT_ROWS", 2)
    calls: list[int] = []
    rows = [face_fields(face_id(n), ASSET_A, [1.0]) for n in range(5)]
    reader_chunks = [tuple_bytes(row) for row in rows]
    chunks = [HEADER, *reader_chunks, TRAILER]
    read_faces(chunks, 5, lambda: calls.append(1))
    assert len(calls) == 3


def test_a_checkpoint_that_raises_stops_the_read() -> None:
    class StopLoadError(Exception):
        pass

    def checkpoint() -> None:
        raise StopLoadError

    with pytest.raises(StopLoadError):
        read_faces([stream([face_fields(face_id(1), ASSET_A, [1.0])])], 2, checkpoint)


def test_spare_capacity_is_a_percent_with_a_floor() -> None:
    assert spare_capacity(0) == 1024
    assert spare_capacity(10_000) == 1024
    assert spare_capacity(350_000) == 3500


def test_the_owner_must_be_a_uuid() -> None:
    with pytest.raises(ValueError, match="owner id"):
        PostgresSource("postgresql://unused", "not-a-uuid")


def test_face_fields_is_a_value() -> None:
    assert FaceFields(face_id(1), ASSET_A, (0, 0, 1, 1), (1, 1), datetime(2000, 1, 1), b"") == FaceFields(
        face_id(1), ASSET_A, (0, 0, 1, 1), (1, 1), datetime(2000, 1, 1), b""
    )


DATABASE_URL = os.environ.get("IMMICHMERGE_TEST_DATABASE_URL")
needs_database = pytest.mark.skipif(DATABASE_URL is None, reason="IMMICHMERGE_TEST_DATABASE_URL is not set")

SCHEMA_SQL = sql.SQL(
    """
CREATE SCHEMA {schema};
CREATE TABLE {schema}.asset (id uuid PRIMARY KEY, "ownerId" uuid, "localDateTime" timestamptz,
    "deletedAt" timestamptz, visibility text, width integer, height integer, type text, "livePhotoVideoId" uuid,
    "originalFileName" text, "duplicateId" uuid, "createdAt" timestamptz NOT NULL DEFAULT now(),
    checksum bytea, "checksumAlgorithm" text, "updatedAt" timestamptz NOT NULL DEFAULT now());
CREATE TABLE {schema}.asset_edit (id serial PRIMARY KEY, "assetId" uuid, action text, parameters jsonb,
    sequence integer);
CREATE TABLE {schema}.asset_exif ("assetId" uuid PRIMARY KEY, "exifImageWidth" integer, "exifImageHeight" integer,
    orientation text);
CREATE TABLE {schema}.asset_face (id uuid PRIMARY KEY, "assetId" uuid, "personGroupId" uuid, "ownerId" uuid,
    "imageWidth" integer, "imageHeight" integer, "boundingBoxX1" integer, "boundingBoxY1" integer,
    "boundingBoxX2" integer, "boundingBoxY2" integer, "deletedAt" timestamptz, "isVisible" boolean,
    "sourceType" text NOT NULL DEFAULT 'machine-learning');
CREATE TABLE {schema}.person ("ownerId" uuid, "personGroupId" uuid, name text, "faceAssetId" uuid,
    "isHidden" boolean, "birthDate" date, "isFavorite" boolean NOT NULL DEFAULT false, color text,
    "createdAt" timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY ("ownerId", "personGroupId"));
CREATE TABLE {schema}.face_search ("faceId" uuid PRIMARY KEY, embedding real[]);
"""
)
DROP_SQL = sql.SQL("DROP SCHEMA {schema} CASCADE")
INSERT_ASSET = sql.SQL(
    "INSERT INTO {schema}.asset VALUES (%s, %s, '2020-05-06 07:08:09+00', NULL, 'timeline') ON CONFLICT DO NOTHING"
)
INSERT_FACE = sql.SQL("INSERT INTO {schema}.asset_face VALUES (%s, %s, %s, %s, 640, 480, 1, 2, 3, 4, NULL, true)")
INSERT_EMBEDDING = sql.SQL("INSERT INTO {schema}.face_search VALUES (%s, %s::real[])")
INSERT_PERSON = sql.SQL("INSERT INTO {schema}.person VALUES (%s, %s, %s, %s, false)")
ARCHIVE_ASSET = sql.SQL("UPDATE {schema}.asset SET visibility = 'archive' WHERE id = %s")
SIZE_ASSET = sql.SQL("UPDATE {schema}.asset SET width = %s, height = %s WHERE id = %s")
DELETE_ASSET = sql.SQL('UPDATE {schema}.asset SET "deletedAt" = now() WHERE id = %s')
HIDE_FACE = sql.SQL('UPDATE {schema}.asset_face SET "isVisible" = false WHERE id = %s')
DELETE_FACE = sql.SQL('UPDATE {schema}.asset_face SET "deletedAt" = now() WHERE id = %s')
INSERT_EXIF = sql.SQL(
    'INSERT INTO {schema}.asset_exif ("assetId", "exifImageWidth", "exifImageHeight", orientation) '
    "VALUES (%s, %s, %s, %s)"
)
INSERT_EDIT = sql.SQL(
    'INSERT INTO {schema}.asset_edit ("assetId", action, parameters, sequence) VALUES (%s, %s, %s::jsonb, %s)'
)

MINE, OTHER = face_id(900), face_id(901)
SHARED_GROUP = face_id(800)


class Scratch:
    """A scratch schema holding a small library of two owners, read through sources that search only that schema."""

    def __init__(self, url: str) -> None:
        self.schema = f"immichmerge_test_{uuid.uuid4().hex[:12]}"
        self.url = url
        self.options = conninfo.make_conninfo(url, options=f"-c search_path={self.schema}")

    def run(self, template: sql.SQL, params: Sequence[object] | None = None) -> None:
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute(template.format(schema=sql.Identifier(self.schema)), params)

    def add_face(
        self, n: int, owner: str, group: str | None, asset: str, embedding: Sequence[float] | None = (3.0, 4.0)
    ) -> None:
        self.run(INSERT_ASSET, (asset, owner))
        self.run(INSERT_FACE, (face_id(n), asset, group, owner))
        if embedding is not None:
            self.run(INSERT_EMBEDDING, (face_id(n), list(embedding)))

    def add_person(self, owner: str, group: str, name: str, feature: str | None = None) -> None:
        self.run(INSERT_PERSON, (owner, group, name, feature))


@pytest.fixture
def scratch() -> Iterator[Scratch]:
    assert DATABASE_URL is not None
    lab = Scratch(DATABASE_URL)
    lab.run(SCHEMA_SQL)
    try:
        yield lab
    finally:
        lab.run(DROP_SQL)


@needs_database
def test_another_owners_faces_and_people_never_enter_the_store(scratch: Scratch) -> None:
    # Owner MINE has a person on SHARED_GROUP.
    # Owner OTHER has a different person on the same group id.
    scratch.add_person(MINE, SHARED_GROUP, "Mine", face_id(1))
    scratch.add_person(OTHER, SHARED_GROUP, "Theirs", face_id(3))
    scratch.add_face(1, MINE, SHARED_GROUP, ASSET_A)
    scratch.add_face(2, MINE, None, ASSET_A, (1.0, 0.0))
    scratch.add_face(3, OTHER, SHARED_GROUP, ASSET_B, (0.0, 1.0))
    scratch.add_face(4, OTHER, None, ASSET_B, (0.0, 2.0))
    source = PostgresSource(scratch.options, MINE)
    faces = source.load_faces(lambda: None)
    assert sorted(faces.face_ids) == [face_id(1), face_id(2)]
    assert [asset.id for asset in faces.assets] == [ASSET_A]
    assignments = source.load_assignments()
    assert assignments.face_person == {face_id(1): SHARED_GROUP, face_id(2): None}
    assert [(person.id, person.name) for person in assignments.people] == [(SHARED_GROUP, "Mine")]
    assert sorted(source.load_faces_by_id([face_id(1), face_id(3), face_id(4)]).face_ids) == [face_id(1)]
    # Every face of OTHER is invisible to MINE, and the reverse holds for the other owner.
    theirs = PostgresSource(scratch.options, OTHER)
    assert sorted(theirs.load_faces(lambda: None).face_ids) == [face_id(3), face_id(4)]
    assert [person.name for person in theirs.load_assignments().people] == ["Theirs"]


@needs_database
def test_a_person_is_read_with_every_field_an_undo_needs(scratch: Scratch) -> None:
    plain_group = face_id(801)
    scratch.add_face(1, MINE, SHARED_GROUP, ASSET_A)
    scratch.add_face(2, MINE, plain_group, ASSET_B)
    scratch.add_person(MINE, SHARED_GROUP, "Mine", face_id(1))
    scratch.add_person(MINE, plain_group, "", None)
    scratch.run(
        sql.SQL(
            'UPDATE {schema}.person SET "birthDate" = %s, "isFavorite" = true, color = %s, "createdAt" = %s '
            'WHERE "personGroupId" = %s'
        ),
        ("1985-06-07", "#123abc", "2021-03-04 05:06:07+00", SHARED_GROUP),
    )
    people = {person.id: person for person in PostgresSource(scratch.options, MINE).load_assignments().people}
    full, plain = people[SHARED_GROUP], people[plain_group]
    assert (full.birth_date, full.is_favorite, full.color) == ("1985-06-07", True, "#123abc")
    assert (full.feature_face_id, full.feature_face_asset_id) == (face_id(1), ASSET_A)
    assert full.created_at == datetime(2021, 3, 4, 5, 6, 7, tzinfo=UTC)
    assert plain.created_at is not None
    assert (plain.birth_date, plain.is_favorite, plain.color) == (None, False, None)
    assert (plain.feature_face_id, plain.feature_face_asset_id) == (None, None)


@needs_database
def test_a_face_without_an_embedding_or_a_visible_asset_is_not_in_the_store(scratch: Scratch) -> None:
    scratch.add_face(1, MINE, None, ASSET_A)
    scratch.add_face(2, MINE, None, ASSET_A, embedding=None)
    scratch.add_face(3, MINE, None, ASSET_B)
    scratch.run(ARCHIVE_ASSET, (ASSET_B,))
    source = PostgresSource(scratch.options, MINE)
    assert list(source.load_faces(lambda: None).face_ids) == [face_id(1)]
    assert list(source.load_assignments().face_person) == [face_id(1)]


@needs_database
def test_load_faces_reports_the_owners_store_face_count_before_reading(scratch: Scratch) -> None:
    """Only the owner's faces with an embedding count, as only those are read."""
    scratch.add_face(1, MINE, None, ASSET_A)
    scratch.add_face(2, MINE, None, ASSET_A, embedding=None)
    scratch.add_face(3, MINE, None, ASSET_A, (0.0, 1.0))
    scratch.add_face(4, OTHER, None, ASSET_B)
    scratch.add_face(5, OTHER, None, ASSET_B, (0.0, 2.0))
    events: list[object] = []
    faces = PostgresSource(scratch.options, MINE).load_faces(lambda: events.append("checkpoint"), events.append)
    assert events[0] == 2
    assert len(events) > 1
    assert events[1:] == ["checkpoint"] * (len(events) - 1)
    assert sorted(faces.face_ids) == [face_id(1), face_id(3)]


@needs_database
def test_person_faces_hold_the_faces_the_store_leaves_out_but_not_a_deleted_one(scratch: Scratch) -> None:
    """Faces 1 to 5 are a store face, an EXIF face, a hidden face, and faces on an archived and a trashed asset."""
    trashed, theirs, empty = face_id(700), face_id(701), face_id(802)
    scratch.add_person(MINE, SHARED_GROUP, "Mine")
    scratch.add_person(MINE, empty, "Nobody")
    scratch.add_face(1, MINE, SHARED_GROUP, ASSET_A)
    scratch.add_face(2, MINE, SHARED_GROUP, ASSET_A, embedding=None)
    scratch.add_face(3, MINE, SHARED_GROUP, ASSET_A)
    scratch.run(HIDE_FACE, (face_id(3),))
    scratch.add_face(4, MINE, SHARED_GROUP, ASSET_B)
    scratch.run(ARCHIVE_ASSET, (ASSET_B,))
    scratch.add_face(5, MINE, SHARED_GROUP, trashed)
    scratch.run(DELETE_ASSET, (trashed,))
    scratch.add_face(6, MINE, SHARED_GROUP, ASSET_A)
    scratch.run(DELETE_FACE, (face_id(6),))
    scratch.add_face(7, OTHER, SHARED_GROUP, theirs)
    scratch.add_face(8, MINE, None, ASSET_A)
    source = PostgresSource(scratch.options, MINE)
    assert sorted(source.load_faces(lambda: None).face_ids) == [face_id(1), face_id(8)]
    every = source.load_person_faces([SHARED_GROUP, empty])
    assert every == {SHARED_GROUP: [face_id(n) for n in range(1, 6)], empty: []}
    assert source.load_person_faces([]) == {}


@needs_database
def test_a_person_row_of_another_owner_does_not_name_my_face(scratch: Scratch) -> None:
    scratch.add_person(OTHER, SHARED_GROUP, "Theirs")
    scratch.add_face(1, MINE, SHARED_GROUP, ASSET_A)
    assignments = PostgresSource(scratch.options, MINE).load_assignments()
    assert assignments.face_person == {face_id(1): None}
    assert assignments.people == []


@needs_database
def test_edit_lists_are_read_with_the_assignments_for_the_owner_only(scratch: Scratch) -> None:
    asset_c, asset_d = face_id(700), face_id(701)
    scratch.add_face(1, MINE, None, ASSET_A)
    scratch.add_face(2, OTHER, None, ASSET_B)
    scratch.add_face(3, MINE, None, asset_c)
    scratch.add_face(4, MINE, None, asset_d)
    scratch.run(SIZE_ASSET, (480, 640, ASSET_A))
    scratch.run(INSERT_EDIT, (ASSET_A, "crop", '{"x": 0, "y": 0, "width": 640, "height": 480}', 0))
    scratch.run(INSERT_EDIT, (ASSET_A, "rotate", '{"angle": 90}', 1))
    scratch.run(INSERT_EDIT, (ASSET_A, "mirror", '{"axis": "horizontal"}', 2))
    scratch.run(INSERT_EDIT, (ASSET_B, "rotate", '{"angle": 270}', 0))
    scratch.run(INSERT_EDIT, (asset_c, "rotate", '{"angle": 180}', 0))
    scratch.run(INSERT_EDIT, (asset_d, "rotate", '{"angle": 90}', 0))
    scratch.run(DELETE_ASSET, (asset_d,))
    scratch.run(INSERT_EXIF, (ASSET_A, 640, 480, "1"))
    scratch.run(INSERT_EXIF, (ASSET_B, 640, 480, "6"))
    edits = PostgresSource(scratch.options, MINE).load_assignments().asset_edits
    assert edits == {
        ASSET_A: AssetEdit(
            CropRect(0, 0, 640, 480),
            (EditStep("rotate", angle=90), EditStep("mirror", axis="horizontal")),
            480,
            640,
            640,
            480,
        ),
        asset_c: AssetEdit(None, (EditStep("rotate", angle=180),)),
    }
    other = PostgresSource(scratch.options, OTHER).load_assignments().asset_edits
    assert other == {ASSET_B: AssetEdit(None, (EditStep("rotate", angle=270),), 0, 0, 480, 640)}


@needs_database
def test_load_faces_sizes_the_matrix_with_spare_rows_and_checks_the_dimension(scratch: Scratch) -> None:
    for n in range(1, 4):
        scratch.add_face(n, MINE, None, ASSET_A, (float(n), 1.0, 0.0))
    source = PostgresSource(scratch.options, MINE)
    faces = source.load_faces(lambda: None)
    assert faces.embeddings.shape == (3 + 1024, 3)
    assert faces.embeddings.dtype == np.float32
    assert sorted(faces.embeddings[:3, 0].tolist()) == [1.0, 2.0, 3.0]
    assert faces.assets[0].local_datetime == datetime(2020, 5, 6, 7, 8, 9)
    scratch.add_face(4, MINE, None, ASSET_A, (1.0, 1.0))
    with pytest.raises(ValueError, match="do not share one dimension"):
        source.load_faces(lambda: None)


@needs_database
def test_the_session_is_read_only_and_utc(scratch: Scratch) -> None:
    with connect_read_only(scratch.options) as conn:
        assert conn.execute("SHOW transaction_read_only").fetchone() == ("on",)
        assert conn.execute("SHOW TimeZone").fetchone() == ("UTC",)


@needs_database
def test_the_schema_the_queries_run_on_passes_the_schema_check(scratch: Scratch) -> None:
    status = check_database(scratch.options)
    assert status.error is None
    assert status.missing == []
    assert status.schema_ok


def test_an_embedding_row_is_the_asset_id_and_a_real_array() -> None:
    asset, vector = parse_embedding_row(embedding_row(ASSET_A, [0.5, -2.0, 3.0]))
    assert asset == ASSET_A
    assert vector.dtype == np.float32
    assert vector.tolist() == [0.5, -2.0, 3.0]
    for bad in ([ASSET_A.encode()], [ASSET_A.encode(), None], [None, real_array([1.0])]):
        with pytest.raises(CopyFormatError, match="non-null"):
            parse_embedding_row(bad)


def test_embedding_chunks_group_rows_whatever_the_stream_chunking() -> None:
    rows = [embedding_row(face_id(n), [float(n), float(n) + 0.5]) for n in range(5)]
    data = stream(rows)
    pieces = [data[i : i + 7] for i in range(0, len(data), 7)]
    chunks = list(embedding_chunks(pieces, rows=2))
    assert [len(chunk.ids) for chunk in chunks] == [2, 2, 1]
    assert [chunk_id for chunk in chunks for chunk_id in chunk.ids] == [face_id(n) for n in range(5)]
    assert chunks[2].matrix.tolist() == [[4.0, 4.5]]
    assert chunks[0].matrix.shape == (2, 2)


def test_embedding_chunks_take_the_dimension_from_the_data() -> None:
    wide = stream([embedding_row(ASSET_A, [1.0] * 768)])
    assert next(iter(embedding_chunks([wide]))).matrix.shape == (1, 768)


def test_embedding_chunks_need_the_trailer_and_allow_no_rows() -> None:
    assert list(embedding_chunks([stream([])])) == []
    with pytest.raises(CopyFormatError, match="trailer"):
        list(embedding_chunks([stream([embedding_row(ASSET_A, [1.0])], trailer=False)]))


def edit_row(
    asset: str, action: str, parameters: dict[str, Any], *, size: tuple[int, int] = (480, 640)
) -> tuple[Any, ...]:
    return (asset, action, parameters, *size, 640, 480, "1")


def test_edit_rows_become_one_edit_list_per_asset_in_order() -> None:
    rows = [
        edit_row(ASSET_A, "crop", {"x": 10, "y": 20, "width": 300, "height": 200}),
        edit_row(ASSET_A, "rotate", {"angle": 90}),
        edit_row(ASSET_A, "mirror", {"axis": "vertical"}),
        edit_row(ASSET_B, "mirror", {"axis": "sideways"}),
        edit_row(ASSET_B, "unknown", {}),
    ]
    assert asset_edits_from_rows(rows) == {
        ASSET_A: AssetEdit(
            CropRect(10, 20, 300, 200),
            (EditStep("rotate", angle=90), EditStep("mirror", axis="vertical")),
            480,
            640,
            640,
            480,
        )
    }


@pytest.mark.parametrize(
    ("width", "height", "orientation", "expected"),
    [
        (640, 480, "1", (640, 480)),
        (640, 480, None, (640, 480)),
        (640, 480, "6", (480, 640)),
        (640, 480, "-90", (480, 640)),
        (640, 480, "3", (640, 480)),
        (640, 480, "unreadable", (640, 480)),
        (0, 480, "6", (0, 0)),
    ],
)
def test_the_original_size_follows_the_exif_orientation(
    width: int, height: int, orientation: str | None, expected: tuple[int, int]
) -> None:
    assert exif_oriented_size(width, height, orientation) == expected


URL = "postgresql://role@db.example.invalid/immich"


def failing_connect(_url: str) -> object:
    raise psycopg.OperationalError("down")


def test_the_postgres_reads_map_each_failure_to_a_read_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def owner_lookup() -> str:
        raise OwnerLookupError("the key cannot read its user", retryable=False)

    call: Callable[[], object]
    for resolver in (owner_lookup, lambda: "not-a-uuid"):
        reads = orientation.PostgresEmbeddingReads(URL, resolver)
        for call in (
            reads.count,
            lambda reads=reads: reads.sample(1),
            lambda reads=reads: reads.read([ASSET_A]),
            lambda reads=reads: reads.edited([ASSET_A]),
            lambda reads=reads: list(reads.stream(10)),
        ):
            with pytest.raises(orientation.ReadFailedError):
                call()
    monkeypatch.setattr(postgres_source, "connect_read_only", failing_connect)
    monkeypatch.setattr(orientation, "connect_read_only", failing_connect)
    reads = orientation.PostgresEmbeddingReads(URL, lambda: ASSET_B)
    for call in (
        reads.count,
        lambda: reads.sample(1),
        lambda: reads.read([ASSET_A]),
        lambda: reads.edited([ASSET_A]),
        lambda: list(reads.stream(10)),
        reads.smart_search_state,
    ):
        with pytest.raises(orientation.ReadFailedError, match="OperationalError"):
            call()
