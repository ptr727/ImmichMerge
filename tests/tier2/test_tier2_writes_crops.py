"""Crop, rotate, and mirror edits on a real photo: the boxes the verify views draw, and faces detected after the edit.

This test edits a photo and runs face detection on it, so like the merges it runs after the read-only ones.
It restores the photo's edits before it ends, and detects its faces again.
Below 4.0.0 the detection after the edit finds the face in a new place, so Immich deletes the original face.
That takes the face's person assignment with it.
The detection that follows the restore adds a new face with no person, so the photo's face and person do not come back.
The photo is one the orientation test cannot pick, and no later test reads its face or person.
"""

import io
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from conftest import WAIT_INTERVAL, WAIT_SECONDS, Tier2
from fastapi.testclient import TestClient
from PIL import Image
from support import make_env, wait_for

from immich_people_merge.api import Dependencies, create_app
from immich_people_merge.config import SettingsStore
from immich_people_merge.immich_client import ImmichClient
from immich_people_merge.orientation import TURNS
from immich_people_merge.postgres_source import PostgresSource, exif_oriented_size
from immich_people_merge.tested_versions import stores_pre_edit
from immich_people_merge.workbench import Workbench

CLIP_TOLERANCE = 2
ASPECT_TOLERANCE = 0.02
MIN_ASPECT_CHANGE = 0.15
OVERLAP = 0.5
MAX_OVERLAP = 0.3
EDITS_AFTER_CROP: list[dict[str, Any]] = [
    {"action": "rotate", "parameters": {"angle": 90}},
    {"action": "mirror", "parameters": {"axis": "horizontal"}},
]
Box = tuple[float, float, float, float]


def settled(what: str, condition: Callable[[], bool]) -> None:
    """Wait for something Immich does in the background."""
    wait_for(condition, WAIT_SECONDS, what, WAIT_INTERVAL)


def overlap(first: Box, second: Box) -> float:
    """The intersection over union of two boxes."""
    width = min(first[2], second[2]) - max(first[0], second[0])
    height = min(first[3], second[3]) - max(first[1], second[1])
    if width <= 0 or height <= 0:
        return 0.0
    inside = width * height
    area = (first[2] - first[0]) * (first[3] - first[1]) + (second[2] - second[0]) * (second[3] - second[1])
    return inside / (area - inside)


def view_fraction(face: dict[str, Any]) -> Box:
    """A face's view box as fractions of the image it is drawn on, so boxes on previews of two sizes compare."""
    x1, y1, x2, y2 = face["view_box"]
    width, height = face["view_width"], face["view_height"]
    return (x1 / width, y1 / height, x2 / width, y2 / height)


def single_face_asset(db: psycopg.Connection[Any], tier2: Tier2) -> str:
    """The last portrait, by key, that is oblong with one face and no edit, and no photo the orientation test turns.

    A photo with an edit is skipped, since the test ends by deleting its edits and so restores only an unedited photo.

    That test turns the first oblong photos by key, one for each of its turns, and runs after this one.
    """
    with db.cursor() as cur:
        cur.execute("SELECT id::text FROM asset WHERE width <> height")
        oblong = {str(row[0]) for row in cur.fetchall()}
    reserved = [each for _, each in sorted(tier2.assets.items()) if each in oblong][: len(TURNS)]
    for key in sorted(tier2.portraits, reverse=True):
        asset_id = tier2.assets[key]
        if asset_id in reserved:
            continue
        with db.cursor() as cur:
            cur.execute(
                'SELECT (SELECT count(*) FROM asset_face WHERE "assetId" = asset.id AND "deletedAt" IS NULL), '
                "asset.width <> asset.height "
                'AND NOT EXISTS (SELECT 1 FROM asset_edit WHERE asset_edit."assetId" = asset.id) '
                "FROM asset WHERE id = %s::uuid",
                (asset_id,),
            )
            row = cur.fetchone()
        if row is not None and row[0] == 1 and row[1]:
            return asset_id
    pytest.skip("no portrait is oblong with exactly one face")


def original_size(db: psycopg.Connection[Any], asset_id: str) -> tuple[int, int]:
    """The original image's size after its EXIF orientation, the space a crop is measured in."""
    with db.cursor() as cur:
        cur.execute(
            'SELECT "exifImageWidth", "exifImageHeight", orientation FROM asset_exif WHERE "assetId" = %s::uuid',
            (asset_id,),
        )
        row = cur.fetchone()
    assert row is not None, "the asset has no EXIF row"
    size = exif_oriented_size(int(row[0] or 0), int(row[1] or 0), row[2])
    assert min(size) > 0, "Immich recorded no original size"
    return size


def stored_face(db: psycopg.Connection[Any], asset_id: str) -> tuple[Box, tuple[int, int]]:
    """The asset's one face as a box and the image size that box is stored in."""
    with db.cursor() as cur:
        cur.execute(
            'SELECT "boundingBoxX1", "boundingBoxY1", "boundingBoxX2", "boundingBoxY2", "imageWidth", "imageHeight" '
            'FROM asset_face WHERE "assetId" = %s::uuid AND "deletedAt" IS NULL',
            (asset_id,),
        )
        row = cur.fetchone()
    assert row is not None
    return (row[0], row[1], row[2], row[3]), (row[4], row[5])


def crop_holding(face: Box, stored: tuple[int, int], original: tuple[int, int]) -> dict[str, Any]:
    """A crop edit that holds the face off its diagonal and moves it away from where it stood, so detection adds a face.

    Below 4.0.0 detection after an edit keeps an old face whose normalized box overlaps a new one by over 0.5.
    The edits turn the crop's normalized point (u, v) into (v, u), so a face on the diagonal could stay in place.
    The crop puts the face's centre near (0.8, 0.2) of the crop, and the test checks the boxes overlap by under 0.3.
    """
    width, height = original
    left, top = face[0] * width / stored[0], face[1] * height / stored[1]
    right, bottom = face[2] * width / stored[0], face[3] * height / stored[1]
    before = (face[0] / stored[0], face[1] / stored[1], face[2] / stored[0], face[3] / stored[1])
    for u, v in ((0.8, 0.2), (0.2, 0.8), (0.7, 0.3), (0.3, 0.7)):
        for wide in (0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3):
            for high in (0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3):
                crop_width, crop_height = round(width * wide), round(height * high)
                x = round((left + right) / 2 - u * crop_width)
                y = round((top + bottom) / 2 - v * crop_height)
                inside = x >= 1 and x + crop_width <= width - 1 and y >= 1 and y + crop_height <= height - 1
                holds = x <= left and right <= x + crop_width and y <= top and bottom <= y + crop_height
                if not (inside and holds):
                    continue
                if abs(math.log(crop_height / crop_width) - math.log(width / height)) <= MIN_ASPECT_CHANGE:
                    continue
                u1, v1 = (left - x) / crop_width, (top - y) / crop_height
                u2, v2 = (right - x) / crop_width, (bottom - y) / crop_height
                if overlap((v1, u1, v2, u2), before) < MAX_OVERLAP:
                    parameters = {"x": x, "y": y, "width": crop_width, "height": crop_height}
                    return {"action": "crop", "parameters": parameters}
    pytest.fail(f"no crop holds the face {face} of size {stored} clear of its place in the original {original}")


def stored_size(db: psycopg.Connection[Any], asset_id: str) -> tuple[int, int]:
    with db.cursor() as cur:
        cur.execute("SELECT width, height FROM asset WHERE id = %s::uuid", (asset_id,))
        row = cur.fetchone()
    assert row is not None
    return int(row[0]), int(row[1])


def preview_aspect_is(client: ImmichClient, asset_id: str, expected: tuple[int, int]) -> bool:
    """Whether Immich's edited preview has the aspect of the given size."""
    with Image.open(io.BytesIO(client.asset_image(asset_id, "preview", edited=True).content)) as image:
        return abs(math.log(image.width / image.height) - math.log(expected[0] / expected[1])) < ASPECT_TOLERANCE


def app_over(tier2: Tier2, tmp_path: Path) -> TestClient:
    """The app over a Workbench loaded now, so it sees the edits and the faces Immich holds now."""
    workbench = Workbench(PostgresSource(tier2.database_url, tier2.owner_id))
    assert workbench.load().state == "ready"
    environment = make_env(tmp_path, immich_url=tier2.url, api_key=tier2.api_key)
    return TestClient(create_app(Dependencies(environment, SettingsStore(environment.config_dir), workbench=workbench)))


def view_faces(app: TestClient, asset_id: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    body = app.get(f"/api/assets/{asset_id}/faces").json()
    return body, {face["id"]: face for face in body["faces"]}


def immich_faces(tier2: Tier2, asset_id: str) -> list[dict[str, Any]]:
    """Immich's own faces of an asset, each box mapped into the edited space as Immich's viewers draw it."""
    answer = httpx.get(f"{tier2.url}/api/faces", params={"id": asset_id}, headers={"x-api-key": tier2.api_key})
    answer.raise_for_status()
    return list(answer.json())


def faces_recognized_at(db: psycopg.Connection[Any], asset_id: str) -> Any:
    """When Immich last finished face detection for the asset, or None."""
    with db.cursor() as cur:
        cur.execute('SELECT "facesRecognizedAt" FROM asset_job_status WHERE "assetId" = %s::uuid', (asset_id,))
        row = cur.fetchone()
    return None if row is None else row[0]


def detect_again(client: ImmichClient, db: psycopg.Connection[Any], asset_id: str) -> None:
    """Queue face detection for the asset and wait until Immich records that it finished the asset."""
    before = faces_recognized_at(db, asset_id)
    client.refresh_faces([asset_id])

    def done() -> bool:
        after = faces_recognized_at(db, asset_id)
        return after is not None and (before is None or after > before)

    settled("face detection to finish", done)


def current_faces(db: psycopg.Connection[Any], asset_id: str) -> set[str]:
    with db.cursor() as cur:
        cur.execute('SELECT id::text FROM asset_face WHERE "assetId" = %s::uuid AND "deletedAt" IS NULL', (asset_id,))
        return {str(row[0]) for row in cur.fetchall()}


def test_the_view_boxes_follow_a_crop_a_quarter_turn_and_a_mirror_and_detection_after_the_edit_lands_in_its_space(
    tier2: Tier2, client: ImmichClient, db: psycopg.Connection[Any], tmp_path: Path
) -> None:
    asset_id = single_face_asset(db, tier2)
    original = original_size(db, asset_id)
    face_box, stored = stored_face(db, asset_id)
    crop = crop_holding(face_box, stored, original)
    crop_size = (crop["parameters"]["width"], crop["parameters"]["height"])
    edited_size = (crop_size[1], crop_size[0])
    unedited_size = stored_size(db, asset_id)
    try:
        client.replace_asset_edits(asset_id, [crop, *EDITS_AFTER_CROP])
        settled(f"the stored size becoming {edited_size}", lambda: stored_size(db, asset_id) == edited_size)
        settled("the redraw of the edited preview", lambda: preview_aspect_is(client, asset_id, edited_size))
        app = app_over(tier2, tmp_path)

        body, ours = view_faces(app, asset_id)
        assert (body["edited"], len(ours)) == (True, 1)
        theirs = immich_faces(tier2, asset_id)
        assert [face["id"] for face in theirs] == list(ours)
        for face in theirs:
            shown = ours[face["id"]]
            assert (shown["view_width"], shown["view_height"]) == pytest.approx(
                (face["imageWidth"], face["imageHeight"]), abs=CLIP_TOLERANCE
            )
            wanted = (
                max(face["boundingBoxX1"], 0),
                max(face["boundingBoxY1"], 0),
                min(face["boundingBoxX2"], face["imageWidth"]),
                min(face["boundingBoxY2"], face["imageHeight"]),
            )
            if wanted[0] >= wanted[2] or wanted[1] >= wanted[3]:
                assert shown["view_box"] is None
            else:
                assert shown["view_box"] == pytest.approx(wanted, abs=CLIP_TOLERANCE), shown
        before = {face["id"]: view_fraction(face) for face in ours.values() if face["view_box"] is not None}
        assert before, "the crop holds the face, so its box is on the edited preview"

        detect_again(client, db, asset_id)
        _, after = view_faces(app_over(tier2, tmp_path), asset_id)
        assert after, "detection found no face on the edited preview"
        below_4 = stores_pre_edit(tier2.version) is False
        for face_id, face in after.items():
            assert face["box_edited"] is (below_4 and face_id not in before), (tier2.version, face)
            assert face["view_box"] is not None, face
            assert max(overlap(view_fraction(face), box) for box in before.values()) > OVERLAP, face
        if below_4:
            assert set(after) - set(before), "detection after an edit adds a face in the edited space below 4.0.0"
    finally:
        if client.asset_edits(asset_id):
            client.delete_asset_edits(asset_id)
        settled(f"the stored size becoming {unedited_size}", lambda: stored_size(db, asset_id) == unedited_size)
        settled("the redraw of the restored preview", lambda: preview_aspect_is(client, asset_id, unedited_size))
        detect_again(client, db, asset_id)
        assert current_faces(db, asset_id)
