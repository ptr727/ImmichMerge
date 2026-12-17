"""The REST calls of immich_client against a real Immich."""

import io
from typing import Any

import psycopg
import pytest
from conftest import Tier2
from PIL import Image, ImageOps

from immich_people_merge.immich_client import ImmichClient, ImmichError, has_permission

MAX_DISTANCE = 0.3


def test_server_version_is_the_one_under_test(client: ImmichClient, tier2: Tier2) -> None:
    assert client.server_version() == tier2.version


def test_key_permissions_are_the_granted_list(client: ImmichClient, tier2: Tier2) -> None:
    info = client.api_key_info()
    assert info.permissions is not None
    assert sorted(info.permissions) == sorted(tier2.key_permissions)
    assert has_permission(info.permissions, "person.merge")
    assert not has_permission(info.permissions, "asset.delete")


def test_my_user_is_the_admin(client: ImmichClient) -> None:
    user = client.my_user()
    assert user["isAdmin"] is True


def test_admin_config_holds_the_recognition_settings_the_driver_set(client: ImmichClient, tier2: Tier2) -> None:
    recognition = client.admin_config()["machineLearning"]["facialRecognition"]
    assert recognition["maxDistance"] == MAX_DISTANCE
    assert recognition["minFaces"] == tier2.min_faces


def test_admin_config_defaults_are_immichs_own(client: ImmichClient) -> None:
    recognition = client.admin_config_defaults()["machineLearning"]["facialRecognition"]
    assert recognition["maxDistance"] == 0.5
    assert recognition["minFaces"] == 3


def test_setting_sources_come_from_the_route_or_the_feature_flag(client: ImmichClient, tier2: Tier2) -> None:
    fields = client.admin_config_fields()
    if int(tier2.version.split(".")[0]) >= 4:
        assert fields is not None
        by_key = {field["key"]: field for field in fields}
        assert by_key["machineLearning.facialRecognition.maxDistance"]["isEditable"] is True
        assert client.server_features().get("configFile") in (None, False)
    else:
        assert fields is None
        assert client.server_features()["configFile"] is False


def test_queues_report_the_face_queues(client: ImmichClient) -> None:
    queues = {queue["name"]: queue for queue in client.queues()}
    for name in ("faceDetection", "facialRecognition"):
        statistics: dict[str, Any] = queues[name]["statistics"]
        assert {"active", "waiting", "failed", "delayed"} <= set(statistics)
        assert statistics["failed"] == 0


def test_user_preferences_read(client: ImmichClient) -> None:
    assert isinstance(client.my_preferences(), dict)


def test_an_unknown_key_is_refused_with_401(tier2: Tier2) -> None:
    other = ImmichClient(tier2.url, "not-a-key")
    try:
        with pytest.raises(ImmichError) as refused:
            other.my_user()
        assert refused.value.status == 401
    finally:
        other.close()


def test_asset_images_decode_and_match_the_stored_face_geometry(
    client: ImmichClient, db: psycopg.Connection[Any], tier2: Tier2
) -> None:
    """A stored box is in the preview's pixels, scaled by its stored size, so every size keeps the asset's shape.

    The full size can be the original file, so its EXIF orientation is applied here, as a browser applies it.
    """
    with_exif = next(key for key in tier2.assets if key in tier2.exif_photos)
    without = next(key for key in tier2.assets if key not in tier2.exif_photos)
    for key in (with_exif, without):
        asset_id = tier2.assets[key]
        with db.cursor() as cur:
            cur.execute("SELECT width, height FROM asset WHERE id = %s", (asset_id,))
            row = cur.fetchone()
        assert row is not None
        width, height = int(row[0]), int(row[1])
        for size in ("thumbnail", "preview", "fullsize"):
            image = client.asset_image(asset_id, size)
            assert image.content_type.startswith("image/")
            with Image.open(io.BytesIO(image.content)) as decoded:
                shown = ImageOps.exif_transpose(decoded)
            assert shown.width / shown.height == pytest.approx(width / height, rel=0.02), (key, size)
