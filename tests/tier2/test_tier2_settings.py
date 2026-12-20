"""The gated settings write flow of face_settings against a real config."""

from pathlib import Path

import pytest
from conftest import Tier2

from immich_people_merge import face_settings, state
from immich_people_merge.immich_client import ImmichClient

KEY = "machineLearning.facialRecognition.minFaces"
USER_KEY = "people.minimumFaces"


def spec() -> face_settings.SettingSpec:
    return next(item for item in face_settings.SPECS if item.key == KEY)


def test_the_gates_open_for_the_tool_key_and_close_without_the_permission(client: ImmichClient, tier2: Tier2) -> None:
    permissions = client.api_key_info().permissions
    lock = face_settings.admin_lock(face_settings.read_lock_state(client), KEY)
    assert lock is None
    open_gates = face_settings.Gates(permissions, permissions, writes_allowed=True)
    assert face_settings.write_block(spec(), open_gates, lock) is None
    without = [item for item in tier2.key_permissions if item != "adminConfig.update"]
    closed = face_settings.Gates(without, without, writes_allowed=True)
    assert face_settings.write_block(spec(), closed, lock) == "The admin key lacks adminConfig.update."
    off = face_settings.Gates(permissions, permissions, writes_allowed=False)
    assert face_settings.write_block(spec(), off, lock) is not None


def test_the_document_reports_the_setting_writable_with_its_value(client: ImmichClient, tier2: Tier2) -> None:
    permissions = client.api_key_info().permissions
    gates = face_settings.Gates(permissions, permissions, writes_allowed=True)
    document = face_settings.build_document(client, client, gates, None)
    assert document["errors"] == []
    row = next(item for item in document["settings"] if item["key"] == KEY)
    assert (row["value"], row["writable"]) == (tier2.min_faces, True)
    assert document["queues"] is not None


def test_a_write_is_previewed_applied_verified_journaled_and_put_back(
    client: ImmichClient, tier2: Tier2, tmp_path: Path
) -> None:
    original = tier2.min_faces
    changed = original + 1
    clients: dict[face_settings.Scope, face_settings.SettingsClient] = {"admin": client, "user": client}
    preview = face_settings.preview(clients, [(spec(), changed)])
    assert [(c["path"], c["before"], c["after"]) for c in preview["changes"]] == [(KEY, original, changed)]
    try:
        [result] = face_settings.apply(clients, [(spec(), changed)], preview["fingerprints"], tmp_path)["results"]
        assert (result["status"], result["before"], result["after"]) == ("verified", original, changed)
        assert client.admin_config()["machineLearning"]["facialRecognition"]["minFaces"] == changed
        rows = state.config_changes(tmp_path)
        assert [(row["path"], row["before"], row["after"], row["outcome"]) for row in rows] == [
            (KEY, original, changed, "verified")
        ]
        with pytest.raises(face_settings.WriteRefused) as stale:
            face_settings.apply(clients, [(spec(), original)], preview["fingerprints"], tmp_path)
        assert stale.value.status == 409
    finally:
        current = face_settings.preview(clients, [(spec(), original)])
        face_settings.apply(clients, [(spec(), original)], current["fingerprints"], tmp_path)
    assert client.admin_config()["machineLearning"]["facialRecognition"]["minFaces"] == original
    assert state.config_changes(tmp_path)[0]["outcome"] == "verified"


def test_a_partial_preferences_write_changes_no_other_preference(client: ImmichClient, tmp_path: Path) -> None:
    """Two others leave their defaults first, since a write that reset them all would leave a default as it was."""
    user_spec = face_settings.SPEC_BY_KEY[USER_KEY]
    chosen = {"people": {"enabled": False}, "memories": {"enabled": False}}
    client.update_my_preferences(chosen)
    before = client.my_preferences()
    assert (before["people"]["enabled"], before["memories"]["enabled"]) == (False, False)
    original = face_settings.lookup(before, user_spec.path)
    changed = 7
    assert original != changed
    clients: dict[face_settings.Scope, face_settings.SettingsClient] = {"admin": client, "user": client}
    preview = face_settings.preview(clients, [(user_spec, changed)])
    [result] = face_settings.apply(clients, [(user_spec, changed)], preview["fingerprints"], tmp_path)["results"]
    assert (result["before"], result["after"]) == (original, changed)
    after = client.my_preferences()
    assert after == face_settings.with_value(before, user_spec.path, changed), "the write changed another preference"
    (row,) = state.config_changes(tmp_path)
    assert (row["path"], row["before"], row["after"], row["outcome"]) == (USER_KEY, original, changed, "verified")
