"""The SQL of immich_schema against a real Immich schema."""

from typing import Any, LiteralString

import psycopg
from tier2_support import Tier2

from immich_merge import immich_schema


def scalar(db: psycopg.Connection[Any], sql: LiteralString) -> int:
    with db.cursor() as cur:
        cur.execute(sql)
        row = cur.fetchone()
    assert row is not None
    return int(row[0])


def test_the_schema_check_passes(database_url: str) -> None:
    status = immich_schema.check_database(database_url)
    assert status.error is None
    assert status.reachable
    assert status.missing == []
    assert status.schema_ok


def test_counts_match_an_independent_count(database_url: str, db: psycopg.Connection[Any], tier2: Tier2) -> None:
    status = immich_schema.check_database(database_url)
    assert status.counts["faces"] > 0
    independent_faces = scalar(
        db,
        'SELECT count(*) FROM asset_face WHERE "deletedAt" IS NULL AND "isVisible" '
        'AND "assetId" IN (SELECT id FROM asset WHERE visibility = \'timeline\' AND "deletedAt" IS NULL)',
    )
    assert status.counts["faces"] == independent_faces
    assert status.counts["people"] == scalar(db, "SELECT count(*) FROM person")
    named = sum(1 for identity in tier2.identities.values() if identity["person_id"] is not None)
    assert status.counts["named_people"] == named
    loose = scalar(
        db,
        'SELECT count(*) FROM asset_face WHERE "deletedAt" IS NULL AND "isVisible" AND "personGroupId" IS NULL '
        'AND "assetId" IN (SELECT id FROM asset WHERE visibility = \'timeline\' AND "deletedAt" IS NULL)',
    )
    assert status.counts["loose_faces"] == loose


def test_minimum_faces_shapes_the_library(database_url: str, tier2: Tier2) -> None:
    """At 1 every face has a person, so there are single-face people and no loose faces; above 1 loose faces occur."""
    counts = immich_schema.check_database(database_url).counts
    if tier2.min_faces == 1:
        assert counts["loose_faces"] == 0
    else:
        assert counts["loose_faces"] > 0


def test_single_face_people_exist_when_one_face_is_enough(db: psycopg.Connection[Any], tier2: Tier2) -> None:
    if tier2.min_faces != 1:
        return
    single = scalar(
        db,
        'SELECT count(*) FROM (SELECT "personGroupId" FROM asset_face WHERE "personGroupId" IS NOT NULL '
        'AND "deletedAt" IS NULL GROUP BY "personGroupId" HAVING count(*) = 1) one',
    )
    assert single > 0


def test_embeddings_cast_to_a_real_array_of_one_dimension(db: psycopg.Connection[Any]) -> None:
    with db.cursor() as cur:
        cur.execute("SELECT DISTINCT cardinality(embedding::real[]) FROM face_search")
        dimensions = [row[0] for row in cur.fetchall()]
    assert dimensions == [512]


def test_every_face_has_an_embedding_row(db: psycopg.Connection[Any]) -> None:
    missing = scalar(
        db,
        'SELECT count(*) FROM asset_face f WHERE f."deletedAt" IS NULL '
        'AND NOT EXISTS (SELECT 1 FROM face_search s WHERE s."faceId" = f.id)',
    )
    assert missing == 0
