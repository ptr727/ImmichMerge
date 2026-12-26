"""The Orientation tab's owner-scoped reads against a scratch schema, when `IMMICHMERGE_TEST_DATABASE_URL` is set."""

import os
import uuid
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime

import psycopg
import pytest
from psycopg import conninfo, sql

from immich_merge.orientation import AssetFace, DuplicateImage, PostgresSuspectReads
from immich_merge.postgres_source import SmartSearchReads
from immich_merge.state import Photo

DATABASE_URL = os.environ.get("IMMICHMERGE_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(DATABASE_URL is None, reason="IMMICHMERGE_TEST_DATABASE_URL is not set")

SCHEMA_SQL = sql.SQL(
    """
CREATE SCHEMA {schema};
CREATE TABLE {schema}.asset (id uuid PRIMARY KEY, "ownerId" uuid, "localDateTime" timestamptz,
    "deletedAt" timestamptz, visibility text, width integer, height integer, type text, "livePhotoVideoId" uuid,
    "originalFileName" text, "duplicateId" uuid, "createdAt" timestamptz NOT NULL DEFAULT now(), checksum bytea,
    "checksumAlgorithm" text);
CREATE TABLE {schema}.asset_exif ("assetId" uuid PRIMARY KEY, orientation text, "exifImageWidth" integer,
    "exifImageHeight" integer);
CREATE TABLE {schema}.asset_edit (id serial PRIMARY KEY, "assetId" uuid, action text, parameters jsonb,
    sequence integer);
CREATE TABLE {schema}.asset_face (id uuid PRIMARY KEY, "assetId" uuid, "deletedAt" timestamptz,
    "imageWidth" integer, "imageHeight" integer, "personGroupId" uuid, "ownerId" uuid,
    "sourceType" text NOT NULL DEFAULT 'machine-learning');
CREATE TABLE {schema}.person ("personGroupId" uuid, "ownerId" uuid, name text);
CREATE TABLE {schema}.smart_search ("assetId" uuid PRIMARY KEY, embedding real[]);
"""
)
DROP_SQL = sql.SQL("DROP SCHEMA {schema} CASCADE")
INSERT_ASSET = sql.SQL(
    'INSERT INTO {schema}.asset (id, "ownerId", visibility, width, height, type, "originalFileName", '
    '"duplicateId") VALUES (%s, %s, %s, %s, %s, %s, %s, %s)'
)
INSERT_EDIT = sql.SQL(
    'INSERT INTO {schema}.asset_edit ("assetId", action, parameters, sequence) VALUES (%s, %s, %s::jsonb, %s)'
)
INSERT_FACE = sql.SQL(
    'INSERT INTO {schema}.asset_face (id, "assetId", "deletedAt", "imageWidth", "imageHeight", "personGroupId", '
    '"ownerId") VALUES (%s, %s, %s, 400, 300, %s, %s)'
)
INSERT_PERSON = sql.SQL('INSERT INTO {schema}.person ("personGroupId", "ownerId", name) VALUES (%s, %s, %s)')
INSERT_EMBEDDING = sql.SQL('INSERT INTO {schema}.smart_search ("assetId", embedding) VALUES (%s, %s::real[])')
UPDATE_ASSET = sql.SQL("UPDATE {schema}.asset SET {column} = %s WHERE id = %s")


def asset_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


MINE = "0c0c0c0c-0c0c-4c0c-8c0c-0c0c0c0c0c0c"
OTHER = "0d0d0d0d-0d0d-4d0d-8d0d-0d0d0d0d0d0d"
GROUP = "0e0e0e0e-0e0e-4e0e-8e0e-0e0e0e0e0e0e"
NAMED = "0a0a0a0a-0a0a-4a0a-8a0a-0a0a0a0a0a0a"
UNNAMED = "0b0b0b0b-0b0b-4b0b-8b0b-0b0b0b0b0b0b"


class Scratch:
    """A scratch schema read through `PostgresSuspectReads` with a search path naming only it."""

    def __init__(self, url: str) -> None:
        self.schema = f"immichmerge_orientation_{uuid.uuid4().hex[:12]}"
        self.url = url
        self.options = conninfo.make_conninfo(url, options=f"-c search_path={self.schema}")

    def run(self, template: sql.SQL, params: Sequence[object] | None = None, **names: str) -> None:
        identifiers = {key: sql.Identifier(value) for key, value in names.items()}
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute(template.format(schema=sql.Identifier(self.schema), **identifiers), params)

    def add(
        self,
        n: int,
        owner: str = MINE,
        size: tuple[int, int] = (400, 300),
        kind: str = "IMAGE",
        name: str = "photo.jpg",
        group: str | None = None,
    ) -> str:
        self.run(INSERT_ASSET, (asset_id(n), owner, "timeline", size[0], size[1], kind, name, group))
        return asset_id(n)

    def reads(self, owner: str = MINE) -> PostgresSuspectReads:
        return PostgresSuspectReads(self.options, lambda: owner)


@pytest.fixture
def scratch() -> Iterator[Scratch]:
    assert DATABASE_URL is not None
    lab = Scratch(DATABASE_URL)
    lab.run(SCHEMA_SQL)
    try:
        yield lab
    finally:
        lab.run(DROP_SQL)


def test_only_the_owners_editable_images_on_the_timeline_are_admitted(scratch: Scratch) -> None:
    image = scratch.add(1)
    others = [
        scratch.add(2, owner=OTHER),
        scratch.add(3, kind="VIDEO"),
        scratch.add(4, name="clip.GIF"),
        scratch.add(5, name="logo.svg"),
        scratch.add(6, size=(0, 0)),
        scratch.add(7),
        scratch.add(8),
        scratch.add(9),
    ]
    scratch.run(UPDATE_ASSET, ("archive", others[5]), column="visibility")
    scratch.run(UPDATE_ASSET, ("2024-01-01", others[6]), column="deletedAt")
    scratch.run(UPDATE_ASSET, (asset_id(3), others[7]), column="livePhotoVideoId")
    with scratch.reads().open() as session:
        assert session.admitted([image, *others]) == {image: (400, 300)}


def test_the_duplicate_images_edits_and_face_counts_are_the_owners_only(scratch: Scratch) -> None:
    """Another owner's named person sharing a group id never names the owner's face."""
    first = scratch.add(1, size=(400, 300), group=GROUP)
    second = scratch.add(2, size=(300, 400), group=GROUP)
    scratch.add(3, owner=OTHER, group=GROUP)
    scratch.add(4, kind="VIDEO", group=GROUP)
    theirs = scratch.add(5, owner=OTHER)
    scratch.run(INSERT_EDIT, (first, "rotate", '{"angle": 90}', 1))
    scratch.run(INSERT_EDIT, (first, "crop", '{"x": 0, "y": 0, "width": 10, "height": 10}', 0))
    scratch.run(INSERT_EDIT, (theirs, "rotate", '{"angle": 180}', 0))
    scratch.run(INSERT_PERSON, (NAMED, MINE, "Synthetic Person"))
    scratch.run(INSERT_PERSON, (UNNAMED, MINE, ""))
    scratch.run(INSERT_PERSON, (UNNAMED, OTHER, "Someone Else"))
    scratch.run(INSERT_FACE, (asset_id(101), first, None, None, MINE))
    scratch.run(INSERT_FACE, (asset_id(102), first, None, NAMED, MINE))
    scratch.run(INSERT_FACE, (asset_id(103), first, "2024-01-01", NAMED, MINE))
    scratch.run(INSERT_FACE, (asset_id(104), theirs, None, None, OTHER))
    scratch.run(INSERT_FACE, (asset_id(105), second, None, UNNAMED, MINE))
    with scratch.reads().open() as session:
        assert session.duplicate_images() == [
            DuplicateImage(first, 400, 300, GROUP),
            DuplicateImage(second, 300, 400, GROUP),
        ]
        assert session.edits([first, second, theirs]) == {
            first: [
                {"action": "crop", "parameters": {"x": 0, "y": 0, "width": 10, "height": 10}},
                {"action": "rotate", "parameters": {"angle": 90}},
            ]
        }
        assert session.face_counts([first, second, theirs]) == {first: 2, second: 1}
        assert session.faces([first, second, theirs]) == {
            first: [AssetFace(asset_id(101)), AssetFace(asset_id(102), named=True)],
            second: [AssetFace(asset_id(105))],
        }


def test_the_newest_creation_time_is_the_owners_admitted_images_only(scratch: Scratch) -> None:
    with scratch.reads().open() as session:
        assert session.newest_created_at() is None
    older = scratch.add(1)
    newer = scratch.add(2)
    theirs = scratch.add(3, owner=OTHER)
    video = scratch.add(4, kind="VIDEO")
    for asset, stamp in ((older, "2024-01-01T00:00:00Z"), (newer, "2024-02-01T00:00:00Z")):
        scratch.run(UPDATE_ASSET, (stamp, asset), column="createdAt")
    for asset in (theirs, video):
        scratch.run(UPDATE_ASSET, ("2025-01-01T00:00:00Z", asset), column="createdAt")
    with scratch.reads().open() as session:
        assert session.newest_created_at() == datetime(2024, 2, 1, tzinfo=UTC)


def test_smart_search_reads_admit_the_owners_editable_unedited_images_with_a_row(scratch: Scratch) -> None:
    kept = [scratch.add(n) for n in (1, 2, 3)]
    edited = scratch.add(4)
    no_row = scratch.add(5)
    theirs = scratch.add(6, owner=OTHER)
    video = scratch.add(7, kind="VIDEO")
    for n, asset in enumerate([*kept, edited, theirs, video]):
        scratch.run(INSERT_EMBEDDING, (asset, [float(n), 1.0, 2.0]))
    scratch.run(INSERT_EDIT, (edited, "rotate", '{"angle": 90}', 0))
    reads = SmartSearchReads(scratch.options, MINE)
    assert reads.count() == 3
    assert sorted(reads.sample(10, seed=1)) == sorted(kept)
    assert len(reads.sample(2, seed=1)) == 2
    assert reads.sample(2, seed=1) == reads.sample(2, seed=1)
    assert no_row not in reads.sample(10)


def test_smart_search_embeddings_are_read_by_id_and_streamed_in_chunks(scratch: Scratch) -> None:
    assets = [scratch.add(n) for n in (1, 2, 3)]
    theirs = scratch.add(4, owner=OTHER)
    for n, asset in enumerate([*assets, theirs]):
        scratch.run(INSERT_EMBEDDING, (asset, [float(n), 0.5, 0.25, 1.0]))
    reads = SmartSearchReads(scratch.options, MINE)
    chunk = reads.read([assets[2], assets[0], theirs])
    assert sorted(chunk.ids) == sorted([assets[0], assets[2]])
    assert chunk.matrix.shape == (2, 4)
    assert reads.read([theirs]).ids == []
    streamed = list(reads.stream(rows=2))
    assert [len(part.ids) for part in streamed] == [2, 1]
    assert sorted(i for part in streamed for i in part.ids) == sorted(assets)
    assert streamed[0].matrix.dtype == "float32"


def test_the_photos_of_a_sha1_are_the_owners_outside_the_trash(scratch: Scratch) -> None:
    mine, theirs, trashed, external = (
        scratch.add(1),
        scratch.add(2, owner=OTHER),
        scratch.add(3),
        scratch.add(4),
    )
    for asset, algorithm in ((mine, "sha1"), (theirs, "sha1"), (trashed, "sha1"), (external, "sha1-path")):
        scratch.run(UPDATE_ASSET, (b"\x0a" * 20, asset), column="checksum")
        scratch.run(UPDATE_ASSET, (algorithm, asset), column="checksumAlgorithm")
    scratch.run(UPDATE_ASSET, ("2024-01-01", trashed), column="deletedAt")
    with scratch.reads().open() as session:
        assert session.photos_by_sha1(["0a" * 20, "0b" * 20]) == {mine: Photo("0a" * 20)}
