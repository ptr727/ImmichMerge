"""The reads of Immich's stored smart_search embeddings against a real Immich."""

from typing import Any

import numpy as np
import psycopg
import pytest
from tier2_support import Tier2

from immich_merge.orientation import PostgresEmbeddingReads


@pytest.fixture
def reads(tier2: Tier2) -> PostgresEmbeddingReads:
    return PostgresEmbeddingReads(tier2.database_url, lambda: tier2.owner_id)


def stored_dimensions(db: psycopg.Connection[Any]) -> list[int]:
    with db.cursor() as cur:
        cur.execute("SELECT DISTINCT cardinality(embedding::real[]) FROM smart_search")
        return [int(row[0]) for row in cur.fetchall()]


def test_the_real_array_read_streams_a_row_for_each_corpus_asset(
    reads: PostgresEmbeddingReads, db: psycopg.Connection[Any], tier2: Tier2
) -> None:
    (stored,) = stored_dimensions(db)
    seen: set[str] = set()
    for chunk in reads.stream(100):
        assert chunk.matrix.shape == (len(chunk.ids), stored)
        seen.update(chunk.ids)
    assert set(tier2.assets.values()) <= seen


def test_a_sample_is_read_back_by_id(reads: PostgresEmbeddingReads, db: psycopg.Connection[Any]) -> None:
    (stored,) = stored_dimensions(db)
    ids = reads.sample(10)
    assert ids
    chunk = reads.read(ids)
    assert sorted(chunk.ids) == sorted(ids)
    assert chunk.matrix.shape == (len(ids), stored)
    assert np.isfinite(chunk.matrix).all()
