"""The CLIP detector's machine-learning calls and its smart_search read against a real Immich."""

from collections.abc import Iterator
from typing import Any

import numpy as np
import psycopg
import pytest
from tier2_support import Tier2

from immich_merge.clip_detector import median_cosine
from immich_merge.clip_scan import (
    MODEL_CHECK_FLOOR,
    MODEL_CHECK_MINIMUM,
    MODEL_CHECK_SAMPLE,
    encode_asset,
)
from immich_merge.face_settings import lookup
from immich_merge.immich_client import ImmichClient, MachineLearningClient
from immich_merge.orientation import PostgresEmbeddingReads


@pytest.fixture
def service(tier2: Tier2) -> Iterator[MachineLearningClient]:
    ml = MachineLearningClient(tier2.ml_url)
    yield ml
    ml.close()


@pytest.fixture
def reads(tier2: Tier2) -> PostgresEmbeddingReads:
    return PostgresEmbeddingReads(tier2.database_url, lambda: tier2.owner_id)


@pytest.fixture
def model(client: ImmichClient) -> str:
    name = lookup(client.admin_config(), ("machineLearning", "clip", "modelName"))
    assert isinstance(name, str)
    assert name
    return name


def stored_dimensions(db: psycopg.Connection[Any]) -> list[int]:
    with db.cursor() as cur:
        cur.execute("SELECT DISTINCT cardinality(embedding::real[]) FROM smart_search")
        return [int(row[0]) for row in cur.fetchall()]


def test_the_service_answers_ping(service: MachineLearningClient) -> None:
    service.ping()


def test_predict_answers_the_dimension_of_the_stored_embeddings(
    service: MachineLearningClient, client: ImmichClient, db: psycopg.Connection[Any], model: str, tier2: Tier2
) -> None:
    (stored,) = stored_dimensions(db)
    asset_id = next(iter(tier2.assets.values()))
    found = encode_asset(
        lambda asset: client.asset_image(asset, "preview").content,
        lambda image: service.encode(image, model),
        asset_id,
        as_fetched=True,
        turns=4,
    )
    assert found.as_fetched is not None
    assert len(found.turns) == 4
    for answer in (found.as_fetched, *found.turns):
        assert answer.shape == (stored,)
        assert np.isfinite(answer).all()


def test_the_real_array_read_streams_a_row_for_each_corpus_asset(
    reads: PostgresEmbeddingReads, db: psycopg.Connection[Any], tier2: Tier2
) -> None:
    (stored,) = stored_dimensions(db)
    seen: set[str] = set()
    for chunk in reads.stream(100):
        assert chunk.matrix.shape == (len(chunk.ids), stored)
        seen.update(chunk.ids)
    assert set(tier2.assets.values()) <= seen
    assert reads.count() >= len(tier2.assets)


def test_the_models_stored_and_fresh_embeddings_agree_above_the_model_check_floor(
    service: MachineLearningClient, client: ImmichClient, reads: PostgresEmbeddingReads, model: str
) -> None:
    ids = reads.sample(MODEL_CHECK_SAMPLE)
    assert len(ids) >= MODEL_CHECK_MINIMUM
    chunk = reads.read(ids)
    stored = dict(zip(chunk.ids, chunk.matrix, strict=True))
    assert len(stored) >= MODEL_CHECK_MINIMUM
    fresh: dict[str, Any] = {}
    for asset_id in stored:
        found = encode_asset(
            lambda asset: client.asset_image(asset, "preview", edited=True).content,
            lambda image: service.encode(image, model),
            asset_id,
            as_fetched=True,
            turns=0,
        )
        assert found.as_fetched is not None
        fresh[asset_id] = found.as_fetched
    assert len(fresh) >= MODEL_CHECK_MINIMUM
    median = median_cosine(np.stack([stored[i] for i in fresh]), np.stack(list(fresh.values())))
    assert median >= MODEL_CHECK_FLOOR
