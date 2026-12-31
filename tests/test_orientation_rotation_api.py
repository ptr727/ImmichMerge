"""The `/api/orientation/rotation` routes: start, read, and stop, with their status codes."""

import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from stub_immich import KeyRecord, StubAsset, StubImmich
from support import KEY, make_env, wait_for

from immich_merge import user_context
from immich_merge.api import NO_DATABASE_URL, Dependencies, create_app
from immich_merge.config import SettingsStore
from immich_merge.immich_client import ImmichClient
from immich_merge.immich_schema import DatabaseStatus
from immich_merge.rotation_model import Judgment
from immich_merge.user_context import UserContext
from immich_merge.workbench import Workbench


class HeldModel:
    """A model whose first answer waits for `release`, and which turns every picture."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.reached = threading.Event()

    def judge(self, image_bytes: bytes) -> Judgment:
        del image_bytes
        self.reached.set()
        self.release.wait(10)
        return Judgment(90, 0.9)


def make_stub() -> StubImmich:
    ids = [f"00000000-0000-4000-8000-{n:012d}" for n in range(1, 4)]
    stub = StubImmich(assets={identifier: StubAsset(picture=Image.new("RGB", (8, 6))) for identifier in ids})
    stub.keys[KEY] = KeyRecord(["all"], admin=False)
    return stub


def make_client(
    tmp_path: Path, stub: StubImmich, model: HeldModel, *, configured: bool = True, **env: Any
) -> TestClient:
    tmp_path.mkdir(exist_ok=True)
    model_file = tmp_path / "model.onnx"
    model_file.write_bytes(b"stub")
    env.setdefault("rotation_model", model_file)
    environment = make_env(tmp_path, **env)
    transport = stub.transport()
    deps = Dependencies(
        env=environment,
        settings=SettingsStore(environment.config_dir),
        client_factory=lambda url, key: ImmichClient(url, key, transport=transport),
        database_check=lambda _url: DatabaseStatus(reachable=True, schema_ok=True),
        workbench=Workbench(None, unconfigured_reason=NO_DATABASE_URL),
        orientation_reads=stub.suspect_reads() if configured else None,
        load_rotation_model=lambda _path: model,
    )
    return TestClient(create_app(deps))


def test_the_routes_start_read_and_stop_a_scan(tmp_path: Path) -> None:
    model = HeldModel()
    client = make_client(tmp_path, make_stub(), model)
    idle = client.get("/api/orientation/rotation").json()
    assert idle == {
        "run": None,
        "state": "idle",
        "phase": None,
        "done": 0,
        "total": 0,
        "added": 0,
        "updated": 0,
        "kept": 0,
        "unscored": 0,
        "error": None,
        "note": None,
        "started_at": None,
        "ended_at": None,
        "started_by": None,
        "unavailable": None,
    }
    assert client.post("/api/orientation/rotation/stop", json={}).status_code == 409
    started = client.post("/api/orientation/rotation", json={})
    assert started.status_code == 202
    assert started.json()["state"] == "running"
    assert client.post("/api/orientation/rotation", json={}).status_code == 409
    other = client.post("/api/orientation/rotation/stop", json={"run": "0" * 32})
    assert (other.status_code, other.json()["detail"]) == (409, "Another rotation model scan is running")
    stopped = client.post("/api/orientation/rotation/stop", json={"run": started.json()["run"]})
    assert stopped.status_code == 200
    assert stopped.json()["run"] == started.json()["run"] is not None
    model.release.set()
    wait_for(lambda: client.get("/api/orientation/rotation").json()["state"] != "running")
    assert client.get("/api/orientation/rotation").json()["state"] == "stopped"


def test_the_body_must_be_json(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub(), HeldModel())
    assert client.post("/api/orientation/rotation", data={"a": "b"}).status_code == 422
    assert client.post("/api/orientation/rotation/stop", data={"a": "b"}).status_code == 422
    assert client.post("/api/orientation/rotation", json={"extra": 1}).status_code == 422


def test_a_model_path_that_is_not_set_answers_503_and_the_document_says_so(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub(), HeldModel(), rotation_model=None)
    response = client.post("/api/orientation/rotation", json={})
    assert response.status_code == 503
    assert "IMMICHMERGE_ROTATION_MODEL" in response.json()["detail"]
    assert "IMMICHMERGE_ROTATION_MODEL" in client.get("/api/orientation/rotation").json()["unavailable"]


def test_the_routes_answer_503_while_the_tab_is_unconfigured(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub(), HeldModel(), configured=False)
    assert client.get("/api/orientation/rotation").status_code == 503
    assert client.post("/api/orientation/rotation", json={}).status_code == 503


def test_the_shutdown_waits_one_shared_deadline_for_the_tick_and_the_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(user_context, "STOP_JOIN_SECONDS", 1.0)
    model = HeldModel()
    client = make_client(tmp_path, make_stub(), model)
    started = 0.0
    try:
        with client:
            assert client.post("/api/orientation/schedule/run", json={}).status_code == 200
            assert model.reached.wait(10)
            started = time.monotonic()
        elapsed = time.monotonic() - started
    finally:
        model.release.set()
    assert elapsed < 1.7


def test_the_apps_shutdown_stops_a_running_scan(tmp_path: Path) -> None:
    model = HeldModel()
    with make_client(tmp_path, make_stub(), model) as client:
        client.post("/api/orientation/rotation", json={})
        assert model.reached.wait(10)
        app = client.app
        assert isinstance(app, FastAPI)
        threading.Timer(0.2, model.release.set).start()
    user: UserContext = app.state.user
    scan = user.rotation
    assert not scan.running
    assert scan.document()["state"] == "stopped"
