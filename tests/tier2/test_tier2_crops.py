"""The face crops the app draws, on photos whose EXIF orientation turns their stored pixels upright.

scripts/tier2.py uploads a few portraits that way, as a phone stores a photo it took turned.
"""

import io
from pathlib import Path
from typing import Any

import psycopg
import pytest
from conftest import Tier2, turn_errors
from fastapi.testclient import TestClient
from PIL import Image
from support import make_env

from immich_people_merge.api import Dependencies, create_app
from immich_people_merge.config import SettingsStore
from immich_people_merge.media import CROP_PADDING
from immich_people_merge.postgres_source import PostgresSource
from immich_people_merge.workbench import Workbench

FACE_CENTERS = {
    "neil-armstrong-portrait-of-neil-armstrong": (0.63, 0.27),
    "neil-armstrong-neil-armstrong-1964-portrait": (0.57, 0.34),
    "buzz-aldrin-portrait-aldrin-edwin-e-jr-astronaut-s63-20056": (0.42, 0.36),
}
"""Where the face is in each upright photo, as shares of its width and height, read off the photo by eye.

Each lies away from the middle, so a box in the pixels as stored would put it somewhere else.
"""
CENTER_TOLERANCE = 0.06


@pytest.fixture(scope="module")
def workbench(tier2: Tier2) -> Workbench:
    loaded = Workbench(PostgresSource(tier2.database_url, tier2.owner_id))
    assert loaded.load().state == "ready"
    return loaded


@pytest.fixture
def app(tier2: Tier2, tmp_path: Path, workbench: Workbench) -> TestClient:
    environment = make_env(tmp_path, immich_url=tier2.url, api_key=tier2.api_key)
    return TestClient(create_app(Dependencies(environment, SettingsStore(environment.config_dir), workbench=workbench)))


def test_every_photo_uploaded_with_an_exif_orientation_is_checked(tier2: Tier2) -> None:
    assert set(FACE_CENTERS) == set(tier2.exif_photos)


@pytest.mark.parametrize("key", FACE_CENTERS)
def test_the_crop_shows_the_boxed_face_upright_on_a_photo_with_an_exif_orientation(
    key: str, app: TestClient, workbench: Workbench, db: psycopg.Connection[Any], tier2: Tier2
) -> None:
    asset_id, photo = tier2.assets[key], tier2.exif_photos[key]
    with db.cursor() as cur:
        cur.execute('SELECT orientation FROM asset_exif WHERE "assetId" = %s::uuid', (asset_id,))
        assert cur.fetchone() == (str(photo["orientation"]),)
        cur.execute(
            'SELECT id::text FROM asset_face WHERE "assetId" = %s::uuid AND "deletedAt" IS NULL '
            'ORDER BY ("boundingBoxX2" - "boundingBoxX1") * ("boundingBoxY2" - "boundingBoxY1") DESC LIMIT 1',
            (asset_id,),
        )
        row = cur.fetchone()
    assert row is not None
    face = workbench.face(row[0])
    with Image.open(photo["upright"]) as opened:
        upright = opened.convert("L")

    assert face.image_width / face.image_height == pytest.approx(upright.width / upright.height, rel=0.02)
    left, top, right, bottom = face.box
    center = ((left + right) / 2 / face.image_width, (top + bottom) / 2 / face.image_height)
    assert center == pytest.approx(FACE_CENTERS[key], abs=CENTER_TOLERANCE)

    scale = upright.width / face.image_width
    half = CROP_PADDING * max(right - left, bottom - top) * scale / 2
    x, y = center[0] * upright.width, center[1] * upright.height
    expected = upright.crop((round(x - half), round(y - half), round(x + half), round(y + half)))
    answer = app.get(f"/img/face/{face.id}", params={"s": 320})
    assert answer.status_code == 200, answer.text
    with Image.open(io.BytesIO(answer.content)) as opened:
        errors = turn_errors(expected, opened.convert("L"))
    assert errors[0] * 3 < min(error for turn, error in errors.items() if turn), errors
