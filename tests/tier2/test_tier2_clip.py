"""The CLIP detector's machine-learning calls and its smart_search read against a real Immich."""

from collections.abc import Iterator
from typing import Any

import numpy as np
import psycopg
import pytest
from conftest import Tier2

from immich_people_merge.clip_detector import cosine_rows
from immich_people_merge.clip_scan import MODEL_CHECK_FLOOR, PostgresClipReads, encode_asset
from immich_people_merge.face_settings import lookup
from immich_people_merge.immich_client import ImmichClient, MachineLearningClient

CHECKED_ASSETS = 5


@pytest.fixture
def service(tier2: Tier2) -> Iterator[MachineLearningClient]:
    ml = MachineLearningClient(tier2.ml_url)
    yield ml
    ml.close()


@pytest.fixture
def reads(tier2: Tier2) -> PostgresClipReads:
    return PostgresClipReads(tier2.database_url, lambda: tier2.owner_id)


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
        turns=0,
    )
    assert found.as_fetched is not None
    assert found.as_fetched.shape == (stored,)
    assert np.isfinite(found.as_fetched).all()


def test_the_real_array_read_streams_a_row_for_each_corpus_asset(
    reads: PostgresClipReads, db: psycopg.Connection[Any], tier2: Tier2
) -> None:
    (stored,) = stored_dimensions(db)
    seen: set[str] = set()
    for chunk in reads.stream(100):
        assert chunk.matrix.shape == (len(chunk.ids), stored)
        seen.update(chunk.ids)
    assert set(tier2.assets.values()) <= seen
    assert reads.count() >= len(tier2.assets)


def test_the_models_stored_and_fresh_embeddings_agree_above_the_model_check_floor(
    service: MachineLearningClient, client: ImmichClient, reads: PostgresClipReads, model: str, tier2: Tier2
) -> None:
    ids = list(tier2.assets.values())[:CHECKED_ASSETS]
    chunk = reads.read(ids)
    assert sorted(chunk.ids) == sorted(ids)
    fresh: list[Any] = []
    for asset_id in chunk.ids:
        found = encode_asset(
            lambda asset: client.asset_image(asset, "preview").content,
            lambda image: service.encode(image, model),
            asset_id,
            as_fetched=True,
            turns=0,
        )
        assert found.as_fetched is not None
        fresh.append(found.as_fetched)
    cosines = cosine_rows(chunk.matrix, np.stack(fresh))
    assert float(np.median(cosines)) >= MODEL_CHECK_FLOOR
