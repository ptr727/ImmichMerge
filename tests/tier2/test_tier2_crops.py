"""The face crops the app draws, on photos whose EXIF orientation turns their stored pixels upright.

scripts/tier2.py uploads the images the manifest gives an `exif_orientation` that way, as a phone stores a photo.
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
from immich_people_merge.workbench import Workbench

CENTER_TOLERANCE = 0.06


def largest_face(db: psycopg.Connection[Any], asset_id: str, orientation: int) -> str:
    """The id of the asset's largest face, once Immich is seen to have read the photo's EXIF orientation."""
    with db.cursor() as cur:
        cur.execute('SELECT orientation FROM asset_exif WHERE "assetId" = %s::uuid', (asset_id,))
        assert cur.fetchone() == (str(orientation),)
        cur.execute(
            'SELECT id::text FROM asset_face WHERE "assetId" = %s::uuid AND "deletedAt" IS NULL '
            'ORDER BY ("boundingBoxX2" - "boundingBoxX1") * ("boundingBoxY2" - "boundingBoxY1") DESC LIMIT 1',
            (asset_id,),
        )
        row = cur.fetchone()
    assert row is not None, "Immich found no face"
    return str(row[0])


def test_the_crop_shows_the_boxed_face_upright_on_photos_with_an_exif_orientation(
    tmp_path: Path, workbench: Workbench, db: psycopg.Connection[Any], tier2: Tier2
) -> None:
    """Each face lies away from the middle, so a box in the pixels as stored would be somewhere else."""
    if not tier2.exif_photos:
        pytest.skip("the manifest gives no image an exif_orientation")
    environment = make_env(tmp_path, immich_url=tier2.url, api_key=tier2.api_key)
    app = TestClient(create_app(Dependencies(environment, SettingsStore(environment.config_dir), workbench=workbench)))
    for key, photo in tier2.exif_photos.items():
        face = workbench.face(largest_face(db, tier2.assets[key], photo["orientation"]))
        with Image.open(photo["upright"]) as opened:
            upright = opened.convert("L")

        shape = face.image_width / face.image_height
        assert shape == pytest.approx(upright.width / upright.height, rel=0.02), key
        left, top, right, bottom = face.box
        center = ((left + right) / 2 / face.image_width, (top + bottom) / 2 / face.image_height)
        assert center == pytest.approx(tuple(photo["face_center"]), abs=CENTER_TOLERANCE), key

        half = CROP_PADDING * max(right - left, bottom - top) * upright.width / face.image_width / 2
        x, y = center[0] * upright.width, center[1] * upright.height
        expected = upright.crop((round(x - half), round(y - half), round(x + half), round(y + half)))
        answer = app.get(f"/img/face/{face.id}", params={"s": 320})
        assert answer.status_code == 200, (key, answer.text)
        with Image.open(io.BytesIO(answer.content)) as opened:
            errors = turn_errors(expected, opened.convert("L"))
        assert errors[0] * 3 < min(error for turn, error in errors.items() if turn), (key, errors)
