import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from stub_immich import DEFAULT_CONFIG, KeyRecord, StubImmich, face_queues

from immich_merge.api import Dependencies, create_app
from immich_merge.config import Environment, Settings, SettingsStore, write_settings
from immich_merge.face_settings import (
    SPEC_BY_KEY,
    SPECS,
    WriteRefused,
    coerce,
    diff,
    flatten,
    with_value,
)
from immich_merge.immich_client import ImmichClient, has_permission
from immich_merge.immich_schema import DatabaseStatus
from immich_merge.state import config_changes

ADMIN = ["adminConfig.read", "adminConfig.update", "queue.read"]
USER = ["userPreference.read", "userPreference.update", "person.read"]
MAX_DISTANCE = "machineLearning.facialRecognition.maxDistance"


def make_stub(version: tuple[int, int, int] = (4, 0, 0), admin: list[str] | None = None) -> StubImmich:
    stub = StubImmich(version=version, queues=face_queues())
    stub.keys["admin-key"] = KeyRecord(ADMIN if admin is None else admin)
    stub.keys["user-key"] = KeyRecord(USER, admin=False)
    return stub


def make_app(tmp_path: Path, stub: StubImmich, writes: bool = True, **env: Any) -> tuple[TestClient, Path]:
    values: dict[str, Any] = {
        "immich_url": "http://immich-server.example.invalid:2283",
        "immich_external_url": "https://photos.example.invalid",
        "api_key": "user-key",
        "admin_api_key": "admin-key",
        "database_url": None,
        "config_dir": tmp_path / "cfg",
        "cache_dir": tmp_path / "cache",
        "port": 8080,
        "static_dir": tmp_path / "static",
    }
    values.update(env)
    environment = Environment(**values)
    store = SettingsStore(environment.config_dir)
    write_settings(store.path, Settings(allow_immich_config_writes=writes))
    transport = stub.transport()

    def factory(url: str, key: str | None) -> ImmichClient:
        return ImmichClient(url, key, transport=transport)

    ok = DatabaseStatus(reachable=True, schema_ok=True)
    deps = Dependencies(env=environment, settings=store, client_factory=factory, database_check=lambda _url: ok)
    return TestClient(create_app(deps)), environment.config_dir


def setting(document: dict[str, Any], key: str) -> dict[str, Any]:
    found: dict[str, Any] = next(item for item in document["settings"] if item["key"] == key)
    return found


def batch(*pairs: tuple[str, object]) -> dict[str, Any]:
    return {"changes": [{"key": key, "value": value} for key, value in pairs]}


def preview_of(client: TestClient, *pairs: tuple[str, object]) -> Any:
    return client.post("/api/face-settings/preview", json=batch(*pairs))


def apply_of(client: TestClient, *pairs: tuple[str, object], fingerprints: dict[str, str] | None = None) -> Any:
    """Apply a batch with the fingerprints its own preview returned, unless some are given."""
    if fingerprints is None:
        fingerprints = preview_of(client, *pairs).json()["fingerprints"]
    return client.post("/api/face-settings/apply", json={**batch(*pairs), "fingerprints": fingerprints})


def only(response: Any) -> dict[str, Any]:
    """The single result of a one-change apply that was processed, whatever its outcome."""
    assert response.status_code == 200
    results: list[dict[str, Any]] = response.json()["results"]
    [result] = results
    return result


def journal(config_dir: Path) -> list[tuple[str, str]]:
    return [(row["path"], row["outcome"]) for row in reversed(config_changes(config_dir))]


def test_every_covered_setting_is_described() -> None:
    assert [spec.key for spec in SPECS] == [
        "machineLearning.enabled",
        "machineLearning.facialRecognition.enabled",
        "machineLearning.facialRecognition.modelName",
        "machineLearning.facialRecognition.minScore",
        MAX_DISTANCE,
        "machineLearning.facialRecognition.minFaces",
        "people.enabled",
        "people.minimumFaces",
    ]
    for spec in SPECS:
        assert spec.meaning and spec.effect and spec.follow_up
        assert ".".join(spec.path) == spec.key


def test_document_reports_values_defaults_and_queues(tmp_path: Path) -> None:
    stub = make_stub()
    stub.config["machineLearning"]["facialRecognition"]["maxDistance"] = 0.3
    body = make_app(tmp_path, stub)[0].get("/api/face-settings").json()
    assert body["errors"] == []
    row = setting(body, MAX_DISTANCE)
    assert (row["value"], row["default"], row["source"]) == (0.3, 0.5, "database")
    assert row["writable"] is True
    prefs = setting(body, "people.minimumFaces")
    assert (prefs["value"], prefs["default"], prefs["source"]) == (3, 3, "user preference")
    assert body["queues"] == [
        {"name": "faceDetection", "active": 0, "waiting": 0, "paused": False, "running": False},
        {"name": "facialRecognition", "active": 0, "waiting": 0, "paused": False, "running": False},
    ]
    assert body["recognition_running"] is False
    assert body["links"]["queues"] == "https://photos.example.invalid/admin/queues"
    assert "admin-key" not in str(body)


def test_document_reports_sources_and_locks(tmp_path: Path) -> None:
    stub = make_stub()
    stub.config["machineLearning"]["facialRecognition"]["minFaces"] = 2
    stub.locked = {"machineLearning.facialRecognition.minScore"}
    body = make_app(tmp_path, stub)[0].get("/api/face-settings").json()
    assert setting(body, "machineLearning.facialRecognition.minFaces")["source"] == "database"
    assert setting(body, MAX_DISTANCE)["source"] == "default"
    locked = setting(body, "machineLearning.facialRecognition.minScore")
    assert locked["source"] == "file"
    assert locked["writable"] is False
    assert "config file" in locked["write_block"]


def test_running_queue_is_flagged(tmp_path: Path) -> None:
    stub = make_stub()
    stub.queues = face_queues(recognition_waiting=40)
    body = make_app(tmp_path, stub)[0].get("/api/face-settings").json()
    assert body["recognition_running"] is True


def test_gates_report_their_reason(tmp_path: Path) -> None:
    read_only = make_stub(admin=["adminConfig.read"])
    body = make_app(tmp_path, read_only)[0].get("/api/face-settings").json()
    assert setting(body, MAX_DISTANCE)["write_block"] == "The admin key lacks adminConfig.update."
    assert "queue.read" in body["errors"][0]
    toggled_off = make_app(tmp_path / "off", make_stub(), writes=False)[0].get("/api/face-settings").json()
    assert "turned off" in setting(toggled_off, MAX_DISTANCE)["write_block"]
    assert "turned off" in setting(toggled_off, "people.enabled")["write_block"]
    no_prefs = make_stub()
    no_prefs.keys["user-key"] = KeyRecord(["userPreference.read"], admin=False)
    body = make_app(tmp_path / "prefs", no_prefs)[0].get("/api/face-settings").json()
    assert "userPreference.update" in setting(body, "people.enabled")["write_block"]


def test_full_access_key_reads_all() -> None:
    assert has_permission(["all"], "adminConfig.update")
    assert has_permission(["person.merge"], "person.merge")
    assert not has_permission(["person.read"], "person.merge")
    assert not has_permission(None, "person.read")


def test_missing_keys_and_url_are_reported(tmp_path: Path) -> None:
    body = make_app(tmp_path, make_stub(), admin_api_key=None)[0].get("/api/face-settings").json()
    assert "No admin API key" in body["errors"][0]
    assert setting(body, MAX_DISTANCE)["readable"] is False
    assert setting(body, "people.enabled")["value"] is True
    body = make_app(tmp_path / "u", make_stub(), immich_url=None, immich_external_url=None)[0]
    document = body.get("/api/face-settings").json()
    assert document["errors"][0] == "IMMICH_URL is not set"
    assert document["links"] is None


def test_unreachable_immich_is_reported(tmp_path: Path) -> None:
    stub = make_stub()
    stub.unreachable = True
    body = make_app(tmp_path, stub)[0].get("/api/face-settings").json()
    assert any("unreachable" in error for error in body["errors"])
    assert any(error.startswith("Reading the admin key's permissions: ") for error in body["errors"])
    assert any(error.startswith("Reading the API key's permissions: ") for error in body["errors"])
    assert body["queues"] is None
    assert all(item["writable"] is False for item in body["settings"])


def test_preview_shows_one_change(tmp_path: Path) -> None:
    client = make_app(tmp_path, make_stub())[0]
    response = preview_of(client, (MAX_DISTANCE, 0.35))
    assert response.status_code == 200
    body = response.json()
    [change] = body["changes"]
    assert (change["key"], change["path"], change["before"], change["after"]) == (MAX_DISTANCE, MAX_DISTANCE, 0.5, 0.35)
    assert "Missing" in change["follow_up"]
    assert change["destructive_follow_up"] is False
    assert list(body["fingerprints"]) == ["admin"]
    assert len(body["fingerprints"]["admin"]) == 64


@pytest.mark.parametrize(
    ("key", "value", "status"),
    [
        (MAX_DISTANCE, 0.5, 409),
        (MAX_DISTANCE, 5, 422),
        (MAX_DISTANCE, "far", 422),
        ("machineLearning.facialRecognition.minFaces", 1.5, 422),
        ("machineLearning.facialRecognition.minFaces", 0, 422),
        ("machineLearning.enabled", 1, 422),
        ("machineLearning.facialRecognition.modelName", " ", 422),
        ("machineLearning.clip.enabled", False, 404),
    ],
)
def test_preview_refusals(tmp_path: Path, key: str, value: object, status: int) -> None:
    client = make_app(tmp_path, make_stub())[0]
    assert preview_of(client, (key, value)).status_code == status


def test_preview_refuses_an_empty_batch_and_a_repeated_key(tmp_path: Path) -> None:
    client = make_app(tmp_path, make_stub())[0]
    assert preview_of(client).status_code == 422
    repeated = preview_of(client, (MAX_DISTANCE, 0.35), (MAX_DISTANCE, 0.4))
    assert repeated.status_code == 422
    assert MAX_DISTANCE in repeated.json()["detail"]
    assert client.post("/api/face-settings/preview", json={"key": MAX_DISTANCE, "value": 0.35}).status_code == 422


def test_apply_writes_verifies_and_journals(tmp_path: Path) -> None:
    stub = make_stub()
    client, config_dir = make_app(tmp_path, stub)
    result = only(apply_of(client, (MAX_DISTANCE, 0.35)))
    assert (result["status"], result["after"]) == ("verified", 0.35)
    assert "Missing" in result["follow_up"]
    assert stub.config["machineLearning"]["facialRecognition"]["maxDistance"] == 0.35
    # Every other field went back unchanged in the full-object PUT.
    rest = {k: v for k, v in flatten(stub.config).items() if k != MAX_DISTANCE}
    assert rest == {k: v for k, v in flatten(DEFAULT_CONFIG).items() if k != MAX_DISTANCE}
    assert journal(config_dir) == [(MAX_DISTANCE, "verified")]
    changes = client.get("/api/face-settings/changes").json()
    assert changes[0]["before"] == 0.5
    assert changes[0]["after"] == 0.35


def test_apply_user_preference(tmp_path: Path) -> None:
    stub = make_stub()
    client, config_dir = make_app(tmp_path, stub)
    key = "people.minimumFaces"
    response = apply_of(client, (key, 1))
    assert only(response)["status"] == "verified"
    assert stub.keys["user-key"].preferences["people"]["minimumFaces"] == 1
    put = next(request for request in stub.requests if request.method == "PUT")
    assert put.content == b'{"people":{"minimumFaces":1}}'
    assert journal(config_dir) == [(key, "verified")]


def test_apply_refuses_a_change_since_the_preview(tmp_path: Path) -> None:
    stub = make_stub()
    client, config_dir = make_app(tmp_path, stub)
    fingerprints = preview_of(client, (MAX_DISTANCE, 0.35)).json()["fingerprints"]
    stub.config["machineLearning"]["facialRecognition"]["minFaces"] = 4
    response = apply_of(client, (MAX_DISTANCE, 0.35), fingerprints=fingerprints)
    assert response.status_code == 409
    assert "changed since the preview" in response.json()["detail"]
    assert journal(config_dir) == []
    assert stub.config["machineLearning"]["facialRecognition"]["maxDistance"] == 0.5


def test_apply_needs_a_fingerprint(tmp_path: Path) -> None:
    client = make_app(tmp_path, make_stub())[0]
    assert client.post("/api/face-settings/apply", json=batch((MAX_DISTANCE, 0.35))).status_code == 422
    assert apply_of(client, (MAX_DISTANCE, 0.35), (USER_KEY, 1), fingerprints={"admin": "0" * 64}).status_code == 422


def test_apply_reports_an_unexpected_reread(tmp_path: Path) -> None:
    stub = make_stub()
    stub.drift_on_put = ("machineLearning.facialRecognition.minFaces", 9)
    client, config_dir = make_app(tmp_path, stub)
    result = only(apply_of(client, (MAX_DISTANCE, 0.35)))
    assert result["status"] == "unverified"
    [(path, outcome)] = journal(config_dir)
    assert path == MAX_DISTANCE
    assert outcome.startswith("mismatch:")
    assert "minFaces" in outcome


def test_apply_reports_a_refusal(tmp_path: Path) -> None:
    stub = make_stub()
    client, config_dir = make_app(tmp_path, stub)
    fingerprints = preview_of(client, (MAX_DISTANCE, 0.35)).json()["fingerprints"]
    stub.refuse_put = "Validation failed"
    result = only(apply_of(client, (MAX_DISTANCE, 0.35), fingerprints=fingerprints))
    assert result["status"] == "failed"
    assert "Validation failed" in result["error"]
    [(_path, outcome)] = journal(config_dir)
    assert outcome.startswith("refused:")


def test_gates_are_rechecked_at_write_time(tmp_path: Path) -> None:
    stub = make_stub((4, 0, 0))
    stub.locked = {MAX_DISTANCE}
    client = make_app(tmp_path, stub)[0]
    response = preview_of(client, (MAX_DISTANCE, 0.35))
    assert response.status_code == 409
    assert "config file" in response.json()["detail"]
    assert response.json()["detail"].startswith(MAX_DISTANCE)
    off = make_app(tmp_path / "off", make_stub(), writes=False)[0]
    assert preview_of(off, (MAX_DISTANCE, 0.35)).status_code == 409


def test_one_blocked_change_refuses_the_whole_batch(tmp_path: Path) -> None:
    stub = make_stub()
    stub.locked = {MAX_DISTANCE}
    client, config_dir = make_app(tmp_path, stub)
    other = "machineLearning.facialRecognition.minScore"
    for send in (preview_of, apply_of):
        kwargs = {} if send is preview_of else {"fingerprints": {"admin": "0" * 64}}
        response = send(client, (other, 0.8), (MAX_DISTANCE, 0.35), **kwargs)
        assert response.status_code == 409
        assert response.json()["detail"].startswith(MAX_DISTANCE)
    assert all(request.method != "PUT" for request in stub.requests)
    assert journal(config_dir) == []


USER_KEY = "people.minimumFaces"


def assert_no_settings_write(client: TestClient, stub: StubImmich, config_dir: Path, needle: str) -> None:
    """Both scopes refuse at preview and at apply with the version refusal, and nothing reaches Immich."""
    for key, value in ((MAX_DISTANCE, 0.35), (USER_KEY, 1)):
        preview = preview_of(client, (key, value))
        assert preview.status_code == 409
        assert needle in preview.json()["detail"]
        assert "IMMICHMERGE_ALLOW_UNTESTED_VERSION=true" in preview.json()["detail"]
        apply = apply_of(client, (key, value), fingerprints={"admin": "0" * 64, "user": "0" * 64})
        assert apply.status_code == 409
        assert needle in apply.json()["detail"]
    assert all(request.method != "PUT" for request in stub.requests)
    assert journal(config_dir) == []


def test_an_untested_version_refuses_settings_writes(tmp_path: Path) -> None:
    stub = make_stub((4, 1, 0))
    client, config_dir = make_app(tmp_path, stub)
    body = client.get("/api/face-settings").json()
    for key in (MAX_DISTANCE, USER_KEY):
        row = setting(body, key)
        assert row["writable"] is False
        assert "Immich 4.1.0 is outside the range this release was tested on (4.0.0 to 4.0.1)" in row["write_block"]
        assert "IMMICHMERGE_ALLOW_UNTESTED_VERSION=true" in row["write_block"]
    assert client.get("/api/status").json()["modes"]["settings_writable"] is False
    assert_no_settings_write(client, stub, config_dir, "Immich 4.1.0 is outside")


def test_an_unreadable_version_refuses_settings_writes(tmp_path: Path) -> None:
    stub = make_stub()
    stub.fail_routes = {"/api/server/version"}
    client, config_dir = make_app(tmp_path, stub)
    body = client.get("/api/face-settings").json()
    assert "could not be read" in setting(body, MAX_DISTANCE)["write_block"]
    assert_no_settings_write(client, stub, config_dir, "The Immich version could not be read")


def test_the_override_lifts_the_settings_gate(tmp_path: Path) -> None:
    stub = make_stub((4, 1, 0))
    client, config_dir = make_app(tmp_path, stub, allow_untested_version=True)
    body = client.get("/api/face-settings").json()
    assert setting(body, MAX_DISTANCE)["write_block"] is None
    for key, value in ((MAX_DISTANCE, 0.35), (USER_KEY, 1)):
        assert only(apply_of(client, (key, value)))["status"] == "verified"
    assert journal(config_dir) == [(MAX_DISTANCE, "verified"), (USER_KEY, "verified")]
    assert all(request.url.path != "/api/server/version" for request in stub.requests)
    assert client.get("/api/status").json()["modes"]["settings_writable"] is True


def test_the_version_gate_yields_to_the_writes_toggle(tmp_path: Path) -> None:
    body = make_app(tmp_path, make_stub((4, 1, 0)), writes=False)[0].get("/api/face-settings").json()
    assert "turned off" in setting(body, MAX_DISTANCE)["write_block"]


def test_unconfigured_key_and_unreachable_write(tmp_path: Path) -> None:
    client = make_app(tmp_path, make_stub(), admin_api_key=None)[0]
    assert preview_of(client, (MAX_DISTANCE, 0.35)).status_code == 409
    stub = make_stub()
    stub.unreachable = True
    down = make_app(tmp_path / "down", stub)[0]
    response = preview_of(down, (MAX_DISTANCE, 0.35))
    assert response.status_code == 409
    assert response.json()["detail"] == f"{MAX_DISTANCE}: The admin key's permissions could not be read."
    stub = make_stub()
    stub.fail_routes = {"/api/admin/config"}
    failing = make_app(tmp_path / "failing", stub)[0]
    response = preview_of(failing, (MAX_DISTANCE, 0.35))
    assert response.status_code == 502
    assert response.json()["detail"].startswith("Reading Immich failed")


def test_tool_settings_update_is_audited(tmp_path: Path) -> None:
    client, config_dir = make_app(tmp_path, make_stub(), writes=False)
    response = client.put("/api/settings", json={"allow_immich_config_writes": True, "schema_version": 7})
    assert response.status_code == 200
    assert response.json()["allow_immich_config_writes"] is True
    assert response.json()["schema_version"] == 1
    assert client.put("/api/settings", json={"merge_chunk_size": 0}).status_code == 422
    assert client.put("/api/settings", json={"unknown": 1}).status_code == 409
    assert client.put("/api/settings", json={"allow_immich_config_writes": True}).status_code == 200
    conn = sqlite3.connect(config_dir / "state.db")
    try:
        rows = conn.execute("SELECT before_json, after_json FROM settings_audit").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert '"allow_immich_config_writes": false' in rows[0][0]


def test_helpers() -> None:
    assert flatten({"a": {"b": 1, "c": []}, "d": {}}) == {"a.b": 1, "a.c": [], "d": {}}
    assert diff({"a": {"b": 1}}, {"a": {"b": 2, "c": 3}}) == [
        {"path": "a.b", "before": 1, "after": 2},
        {"path": "a.c", "before": None, "after": 3},
    ]
    with pytest.raises(WriteRefused):
        with_value({"a": 1}, ("a", "b"), 2)
    assert coerce(SPEC_BY_KEY["machineLearning.facialRecognition.minFaces"], 2.0) == 2
    assert coerce(SPEC_BY_KEY["machineLearning.facialRecognition.modelName"], " antelopev2 ") == "antelopev2"
    with pytest.raises(WriteRefused):
        coerce(SPEC_BY_KEY[MAX_DISTANCE], float("nan"))
    with pytest.raises(WriteRefused):
        coerce(SPEC_BY_KEY[MAX_DISTANCE], 0.05)


def test_lookup_admin_lock_and_source_edges(tmp_path: Path) -> None:
    from immich_merge.face_settings import LockState, admin_lock, lookup

    assert lookup({"a": 1}, ("a", "b")) is None
    assert coerce(SPEC_BY_KEY["machineLearning.enabled"], False) is False
    assert admin_lock(LockState(fields=[]), MAX_DISTANCE) == "Immich did not report this field's source."
    stub = make_stub((4, 0, 0))
    del stub.config["machineLearning"]["facialRecognition"]["maxDistance"]
    body = make_app(tmp_path, stub)[0].get("/api/face-settings").json()
    row = setting(body, MAX_DISTANCE)
    assert (row["source"], row["writable"]) == ("unknown", False)


def test_apply_refuses_the_current_value(tmp_path: Path) -> None:
    from immich_merge.fingerprint import fingerprint

    stub = make_stub()
    client = make_app(tmp_path, stub)[0]
    response = apply_of(client, (MAX_DISTANCE, 0.5), fingerprints={"admin": fingerprint(stub.config)})
    assert response.status_code == 409


def test_default_client_is_the_real_one() -> None:
    from immich_merge.api import _default_client  # pyright: ignore[reportPrivateUsage]

    client = _default_client("http://immich-server.example.invalid:2283", None)
    assert isinstance(client, ImmichClient)
    client.close()


def apply_once(client: TestClient, key: str, value: object) -> dict[str, Any]:
    return only(apply_of(client, (key, value)))


def test_unanswered_put_that_landed_is_verified(tmp_path: Path) -> None:
    stub = make_stub()
    stub.drop_put_answer = True
    client, config_dir = make_app(tmp_path, stub)
    assert apply_once(client, MAX_DISTANCE, 0.35)["status"] == "verified"
    assert journal(config_dir) == [(MAX_DISTANCE, "verified")]


def test_unanswered_put_that_never_landed_is_not_called_refused(tmp_path: Path) -> None:
    stub = make_stub()
    stub.drop_put_answer = True
    stub.apply_puts = False
    client, config_dir = make_app(tmp_path, stub)
    result = apply_once(client, MAX_DISTANCE, 0.35)
    assert result["status"] == "failed"
    assert "not applied" in result["error"]
    [(_path, outcome)] = journal(config_dir)
    assert outcome.startswith("not applied: Immich is unreachable: ReadTimeout")


@pytest.mark.parametrize(("key", "value"), [(MAX_DISTANCE, 0.35), (USER_KEY, 1)])
def test_a_put_answered_with_a_5xx_that_landed_is_verified(tmp_path: Path, key: str, value: object) -> None:
    stub = make_stub()
    stub.fail_put_answer = 500
    client, config_dir = make_app(tmp_path, stub)
    assert apply_once(client, key, value)["status"] == "verified"
    assert journal(config_dir) == [(key, "verified")]


@pytest.mark.parametrize(("key", "value"), [(MAX_DISTANCE, 0.35), (USER_KEY, 1)])
def test_a_put_answered_with_a_5xx_that_never_landed_is_not_called_refused(
    tmp_path: Path, key: str, value: object
) -> None:
    stub = make_stub()
    stub.fail_put_answer = 500
    stub.apply_puts = False
    client, config_dir = make_app(tmp_path, stub)
    result = apply_once(client, key, value)
    assert result["status"] == "failed"
    assert "did not confirm the change, and it is not applied" in result["error"]
    [(_path, outcome)] = journal(config_dir)
    assert outcome.startswith("not applied: ")
    assert "500" in outcome


def test_failed_reread_after_a_write_is_recorded_as_unknown(tmp_path: Path) -> None:
    stub = make_stub()
    stub.unreachable_after_put = True
    client, config_dir = make_app(tmp_path, stub)
    result = apply_once(client, MAX_DISTANCE, 0.35)
    assert result["status"] == "unverified"
    assert "was sent" in result["error"]
    [(_path, outcome)] = journal(config_dir)
    assert outcome.startswith("unknown: the re-read failed")
    assert stub.config["machineLearning"]["facialRecognition"]["maxDistance"] == 0.35


def test_mismatch_records_other_paths_without_their_values(tmp_path: Path) -> None:
    stub = make_stub()
    stub.drift_on_put = ("machineLearning.clip.modelName", "secret-value")
    client, config_dir = make_app(tmp_path, stub)
    assert apply_once(client, MAX_DISTANCE, 0.35)["status"] == "unverified"
    [(_path, outcome)] = journal(config_dir)
    assert outcome == f"mismatch: {MAX_DISTANCE} reads 0.35; also changed: machineLearning.clip.modelName"
    assert "secret-value" not in str(client.get("/api/face-settings/changes").json())


def test_overlapping_applies_cannot_undo_each_other(tmp_path: Path) -> None:
    import threading

    stub = make_stub()
    stub.put_delay = 0.2
    client, config_dir = make_app(tmp_path, stub)
    min_score = "machineLearning.facialRecognition.minScore"
    first = preview_of(client, (MAX_DISTANCE, 0.35)).json()
    second = preview_of(client, (min_score, 0.8)).json()
    assert first["fingerprints"] == second["fingerprints"]
    results: dict[str, int] = {}

    def run(key: str, value: float, preview: dict[str, Any]) -> None:
        results[key] = apply_of(client, (key, value), fingerprints=preview["fingerprints"]).status_code

    threads = [
        threading.Thread(target=run, args=(MAX_DISTANCE, 0.35, first)),
        threading.Thread(target=run, args=(min_score, 0.8, second)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert sorted(results.values()) == [200, 409]
    recognition = stub.config["machineLearning"]["facialRecognition"]
    assert (recognition["maxDistance"], recognition["minScore"]) in ((0.35, 0.7), (0.5, 0.8))
    assert [outcome for _path, outcome in journal(config_dir)] == ["verified"]


def test_permission_read_failure_is_reported(tmp_path: Path) -> None:
    stub = make_stub()
    stub.fail_routes = {"/api/api-keys/me"}
    body = make_app(tmp_path, stub)[0].get("/api/face-settings").json()
    assert any("Reading the admin key's permissions" in error for error in body["errors"])
    assert any("Reading the API key's permissions" in error for error in body["errors"])
    assert setting(body, MAX_DISTANCE)["write_block"] == "The admin key's permissions could not be read."
    assert setting(body, "people.enabled")["write_block"] == "The API key's permissions could not be read."


def test_failed_sources_read_blocks_admin_writes(tmp_path: Path) -> None:
    stub = make_stub()
    stub.fail_routes = {"/api/admin/config/fields"}
    client = make_app(tmp_path, stub)[0]
    body = client.get("/api/face-settings").json()
    row = setting(body, MAX_DISTANCE)
    assert (row["source"], row["writable"]) == ("unknown", False)
    assert "could not be read" in row["write_block"]
    assert any("setting sources" in error for error in body["errors"])
    assert preview_of(client, (MAX_DISTANCE, 0.35)).status_code == 409


def test_unreadable_settings_file_is_never_overwritten(tmp_path: Path) -> None:
    import os

    client, config_dir = make_app(tmp_path, make_stub())
    path = config_dir / "settings.json"
    path.write_text('{"merge_chunk_size": "many"}', encoding="utf-8")
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    status = client.get("/api/status").json()
    assert "could not be read" in status["tool"]["settings_error"]
    response = client.put("/api/settings", json={"allow_immich_config_writes": False})
    assert response.status_code == 409
    assert path.read_text(encoding="utf-8") == '{"merge_chunk_size": "many"}'


def test_older_settings_file_with_extra_keys_still_loads(tmp_path: Path) -> None:
    client, config_dir = make_app(tmp_path, make_stub())
    path = config_dir / "settings.json"
    # The store has not read the file yet, so its first read is this content.
    path.write_text('{"merge_chunk_size": 1000, "retired": 1}', encoding="utf-8")
    status = client.get("/api/status").json()
    assert status["tool"]["settings_error"] is None
    assert status["settings"]["merge_chunk_size"] == 1000


MIN_SCORE = "machineLearning.facialRecognition.minScore"


def test_two_admin_changes_are_one_write_and_both_verified(tmp_path: Path) -> None:
    stub = make_stub()
    client, config_dir = make_app(tmp_path, stub)
    preview = preview_of(client, (MAX_DISTANCE, 0.35), (MIN_SCORE, 0.8)).json()
    assert [(c["key"], c["before"], c["after"]) for c in preview["changes"]] == [
        (MAX_DISTANCE, 0.5, 0.35),
        (MIN_SCORE, 0.7, 0.8),
    ]
    response = apply_of(client, (MAX_DISTANCE, 0.35), (MIN_SCORE, 0.8), fingerprints=preview["fingerprints"])
    assert response.status_code == 200
    assert [(r["key"], r["status"]) for r in response.json()["results"]] == [
        (MAX_DISTANCE, "verified"),
        (MIN_SCORE, "verified"),
    ]
    recognition = stub.config["machineLearning"]["facialRecognition"]
    assert (recognition["maxDistance"], recognition["minScore"]) == (0.35, 0.8)
    assert len([request for request in stub.requests if request.method == "PUT"]) == 1
    assert journal(config_dir) == [(MAX_DISTANCE, "verified"), (MIN_SCORE, "verified")]


def test_an_admin_and_a_user_change_are_each_written_once(tmp_path: Path) -> None:
    stub = make_stub()
    client, config_dir = make_app(tmp_path, stub)
    pairs = ((MAX_DISTANCE, 0.35), (USER_KEY, 1), ("people.enabled", False))
    preview = preview_of(client, *pairs).json()
    assert sorted(preview["fingerprints"]) == ["admin", "user"]
    response = apply_of(client, *pairs, fingerprints=preview["fingerprints"])
    assert [r["status"] for r in response.json()["results"]] == ["verified"] * 3
    puts = [request for request in stub.requests if request.method == "PUT"]
    assert len(puts) == 2
    assert puts[1].content == b'{"people":{"minimumFaces":1,"enabled":false}}'
    assert stub.keys["user-key"].preferences["people"]["minimumFaces"] == 1
    assert journal(config_dir) == [(MAX_DISTANCE, "verified"), (USER_KEY, "verified"), ("people.enabled", "verified")]


def test_a_stale_scope_writes_nothing_in_either_scope(tmp_path: Path) -> None:
    stub = make_stub()
    client, config_dir = make_app(tmp_path, stub)
    pairs = ((MAX_DISTANCE, 0.35), (USER_KEY, 1))
    fingerprints = preview_of(client, *pairs).json()["fingerprints"]
    stub.keys["user-key"].preferences["people"]["enabled"] = False
    response = apply_of(client, *pairs, fingerprints=fingerprints)
    assert response.status_code == 409
    assert "changed since the preview" in response.json()["detail"]
    assert all(request.method != "PUT" for request in stub.requests)
    assert journal(config_dir) == []
    assert stub.config["machineLearning"]["facialRecognition"]["maxDistance"] == 0.5


def test_an_admin_failure_leaves_the_user_changes_unattempted(tmp_path: Path) -> None:
    stub = make_stub()
    client, config_dir = make_app(tmp_path, stub)
    pairs = ((MAX_DISTANCE, 0.35), (USER_KEY, 1))
    fingerprints = preview_of(client, *pairs).json()["fingerprints"]
    stub.refuse_put = "Validation failed"
    response = apply_of(client, *pairs, fingerprints=fingerprints)
    assert response.status_code == 200
    admin, user = response.json()["results"]
    assert (admin["status"], user["status"]) == ("failed", "not_attempted")
    assert "Validation failed" in admin["error"]
    assert user["change_id"] is None
    [(path, outcome)] = journal(config_dir)
    assert path == MAX_DISTANCE
    assert outcome.startswith("refused:")
    assert stub.keys["user-key"].preferences["people"]["minimumFaces"] != 1


def test_a_reread_with_an_extra_changed_path_fails_every_change_in_the_scope(tmp_path: Path) -> None:
    stub = make_stub()
    stub.drift_on_put = ("machineLearning.clip.modelName", "secret-value")
    client, config_dir = make_app(tmp_path, stub)
    response = apply_of(client, (MAX_DISTANCE, 0.35), (MIN_SCORE, 0.8))
    assert [r["status"] for r in response.json()["results"]] == ["unverified", "unverified"]
    outcomes = [outcome for _path, outcome in journal(config_dir)]
    assert outcomes == [
        f"mismatch: {MAX_DISTANCE} reads 0.35; also changed: machineLearning.clip.modelName",
        f"mismatch: {MIN_SCORE} reads 0.8; also changed: machineLearning.clip.modelName",
    ]
    assert "secret-value" not in str(response.json())


def test_a_change_immich_silently_kept_is_failed_while_the_applied_one_is_unverified(tmp_path: Path) -> None:
    stub = make_stub()
    stub.drift_on_put = (MIN_SCORE, 0.7)
    client, config_dir = make_app(tmp_path, stub)
    response = apply_of(client, (MAX_DISTANCE, 0.35), (MIN_SCORE, 0.8))
    applied, kept = response.json()["results"]
    assert (applied["status"], kept["status"]) == ("unverified", "failed")
    assert "kept the old value" in kept["error"]
    assert journal(config_dir) == [
        (MAX_DISTANCE, f"mismatch: {MAX_DISTANCE} reads 0.35; also changed: none"),
        (MIN_SCORE, f"not applied: {MIN_SCORE} still reads 0.7; also changed: none"),
    ]


def test_user_changes_say_they_were_not_attempted_when_the_admin_ones_were_not_verified(tmp_path: Path) -> None:
    stub = make_stub()
    stub.refuse_put = "Validation failed"
    client, _config_dir = make_app(tmp_path, stub)
    response = apply_of(client, (MAX_DISTANCE, 0.35), (USER_KEY, 1))
    user = response.json()["results"][1]
    assert user["status"] == "not_attempted"
    assert "not all verified" in user["error"]
