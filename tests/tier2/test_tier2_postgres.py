"""The Postgres source, the store, and the candidate engine against a real Immich library."""

from typing import Any

import psycopg
import pytest
from tier2_support import Tier2, portrait_people

from immich_merge.candidates import CandidateEngine
from immich_merge.face_store import FaceStore
from immich_merge.postgres_source import PostgresSource

CAP = 0.6


@pytest.fixture(scope="module")
def store(tier2: Tier2) -> FaceStore:
    return FaceStore.from_source(PostgresSource(tier2.database_url, tier2.owner_id))


def test_the_store_holds_every_face_that_has_an_embedding(
    store: FaceStore, db: psycopg.Connection[Any], tier2: Tier2
) -> None:
    with db.cursor() as cur:
        cur.execute(
            'SELECT count(*) FROM asset_face f JOIN face_search s ON s."faceId" = f.id '
            'JOIN asset a ON a.id = f."assetId" '
            'WHERE f."deletedAt" IS NULL AND f."isVisible" AND a.visibility = \'timeline\' '
            'AND a."deletedAt" IS NULL AND a."ownerId" = %s::uuid',
            (tier2.owner_id,),
        )
        row = cur.fetchone()
    assert row is not None
    assert len(store.face_ids) == int(row[0]) > 0
    assert store.dimension == 512


def test_a_named_person_ranks_its_own_identity_above_every_other_identity(
    store: FaceStore, db: psycopg.Connection[Any], tier2: Tier2
) -> None:
    """Measure recall and precision per identity at the default cap, and assert the ordering the data supports."""
    engine = CandidateEngine(store)
    pure = portrait_people(db, tier2)
    belongs = {person: identity for identity, people in pure.items() for person in people}
    recalls: list[float] = []
    precisions: list[float] = []
    inversions: list[str] = []
    for label, named in tier2.identities.items():
        anchor = named["person_id"]
        if anchor is None:
            continue
        own = pure.get(label, set()) - {anchor}
        if not own:
            continue
        found = [c for c in engine.search(anchor, CAP).candidates if c.kind == "person" and c.person_id in belongs]
        in_identity = [c for c in found if belongs[str(c.person_id)] == label]
        recalls.append(len(in_identity) / len(own))
        precisions.append(len(in_identity) / len(found) if found else 1.0)
        # Candidates come ranked by distance, so an inversion is an other-identity person ahead of an own person.
        seen_other = False
        for candidate in found:
            if belongs[str(candidate.person_id)] != label:
                seen_other = True
            elif seen_other:
                inversions.append(label)
                break
    assert recalls, "no identity had a second pure person to find"
    recall = sum(recalls) / len(recalls)
    precision = sum(precisions) / len(precisions)
    print(
        f"ranking at cap {CAP}: recall {recall:.3f}, precision {precision:.3f}, "
        f"identities {len(recalls)}, inversions {inversions}"
    )
    assert not inversions, f"other-identity people ranked ahead of an own-identity person: {inversions}"
    assert recall > 0.5
    assert precision > 0.5
