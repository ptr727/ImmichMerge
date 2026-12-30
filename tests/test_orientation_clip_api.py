"""The `/api/orientation/clip` routes: start, read, and stop, with their status codes."""

import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fake_reads import FakeReads
from fastapi.testclient import TestClient
from numpy.typing import NDArray
from stub_immich import KeyRecord, StubAsset, StubImmich
from support import KEY, answering, make_env, wait_for
from test_clip_scan import asset_id, embedding_of, photo, png

from immich_merge import clip_scan, user_context
from immich_merge.api import NO_DATABASE_URL, Dependencies, create_app
from immich_merge.clip_scan import MachineLearningApi
from immich_merge.config import SettingsStore
from immich_merge.immich_client import ImmichClient
from immich_merge.immich_schema import SMART_SEARCH_MISSING, DatabaseStatus
from immich_merge.workbench import Workbench

ADMIN = "admin-key"
URLS = ["http://ml.example.invalid:3003"]


class HeldMachineLearning:
    """A service whose first answer waits for `release` and is not the stored one, so a scan ends as a mismatch."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.reached = threading.Event()

    def encode(self, image_bytes: bytes, model_name: str) -> NDArray[np.float32]:
        del image_bytes, model_name
        self.reached.set()
        self.release.wait(10)
        return np.zeros(64, dtype=np.float32)

    def close(self) -> None:
        return None


def make_stub() -> StubImmich:
    stub = StubImmich(assets={asset_id(n): StubAsset(picture=photo(n)) for n in range(1, 11)})
    stub.keys[KEY] = KeyRecord(["all"], admin=False)
    stub.keys[ADMIN] = KeyRecord(["all"], admin=True)
    stub.keys["plain"] = KeyRecord(["all"], admin=False)
    return stub


def make_client(
    tmp_path: Path,
    stub: StubImmich,
    service: HeldMachineLearning | None = None,
    *,
    table: str | None = None,
    configured: bool = True,
    connect: bool = True,
    **env: Any,
) -> TestClient:
    environment = make_env(tmp_path, **env)
    transport = stub.transport()
    stored = {asset_id(n): embedding_of(png(photo(n))) for n in range(1, 11)}
    reads = FakeReads(stored) if table is None else FakeReads(stored, table)

    def connector(_urls: Sequence[str]) -> MachineLearningApi:
        assert service is not None
        return service

    deps = Dependencies(
        env=environment,
        settings=SettingsStore(environment.config_dir),
        client_factory=lambda url, key: ImmichClient(url, key, transport=transport),
        database_check=lambda _url: DatabaseStatus(reachable=True, schema_ok=True),
        workbench=Workbench(None, unconfigured_reason=NO_DATABASE_URL),
        orientation_reads=stub.suspect_reads() if configured else None,
        clip_reads=reads if configured else None,
        machine_learning=connector if connect else None,
    )
    return TestClient(create_app(deps))


def test_the_routes_start_read_and_stop_a_scan(tmp_path: Path) -> None:
    service = HeldMachineLearning()
    client = make_client(tmp_path, make_stub(), service, admin_api_key=ADMIN)
    idle = client.get("/api/orientation/clip").json()
    assert idle["state"] == "idle"
    assert idle["run"] is None
    assert set(idle) == {
        "run",
        "state",
        "phase",
        "done",
        "total",
        "added",
        "updated",
        "kept",
        "unscored",
        "error",
        "note",
        "started_at",
        "ended_at",
        "started_by",
        "classifier",
        "model_check",
    }
    assert client.post("/api/orientation/clip/stop", json={}).status_code == 409
    started = client.post("/api/orientation/clip", json={})
    assert started.status_code == 202
    assert started.json()["state"] == "running"
    assert service.reached.wait(10)
    assert client.get("/api/orientation/clip").json()["phase"] == "checking"
    assert client.post("/api/orientation/clip", json={}).status_code == 409
    other = client.post("/api/orientation/clip/stop", json={"run": "0" * 32})
    assert (other.status_code, other.json()["detail"]) == (409, "Another CLIP scan is running")
    assert client.get("/api/orientation/clip").json()["state"] == "running"
    stopped = client.post("/api/orientation/clip/stop", json={"run": started.json()["run"]})
    assert stopped.status_code == 200
    assert stopped.json()["state"] == "running"
    assert stopped.json()["run"] == started.json()["run"] is not None
    service.release.set()
    wait_for(lambda: client.get("/api/orientation/clip").json()["state"] != "running")
    assert client.get("/api/orientation/clip").json()["state"] == "stopped"
    assert client.post("/api/orientation/clip/stop", json={}).status_code == 409


def test_a_scan_that_ends_in_a_mismatch_reads_failed_with_its_check(tmp_path: Path) -> None:
    service = HeldMachineLearning()
    service.release.set()
    client = make_client(tmp_path, make_stub(), service, admin_api_key=ADMIN)
    assert client.post("/api/orientation/clip", json={}).status_code == 202
    wait_for(lambda: client.get("/api/orientation/clip").json()["state"] != "running")
    document = client.get("/api/orientation/clip").json()
    assert document["state"] == "failed"
    assert "Model mismatch" in document["error"]
    assert document["model_check"]["median_cosine"] == 0.0


def test_the_body_must_be_json(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub(), HeldMachineLearning(), admin_api_key=ADMIN)
    assert client.post("/api/orientation/clip", data={"a": "b"}).status_code == 422
    assert client.post("/api/orientation/clip/stop", data={"a": "b"}).status_code == 422
    assert client.post("/api/orientation/clip", json={"extra": 1}).status_code == 422


def test_a_missing_admin_key_answers_503_naming_it(tmp_path: Path) -> None:
    response = make_client(tmp_path, make_stub(), HeldMachineLearning()).post("/api/orientation/clip", json={})
    assert response.status_code == 503
    assert "admin API key" in response.json()["detail"]


def test_a_key_that_cannot_read_the_config_answers_503_naming_the_permission(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub(), HeldMachineLearning(), admin_api_key="plain")
    response = client.post("/api/orientation/clip", json={})
    assert response.status_code == 503
    assert "adminConfig.read" in response.json()["detail"]


def test_a_missing_smart_search_table_answers_503(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub(), HeldMachineLearning(), table=SMART_SEARCH_MISSING, admin_api_key=ADMIN)
    response = client.post("/api/orientation/clip", json={})
    assert response.status_code == 503
    assert "smart_search" in response.json()["detail"]


def test_a_clip_setting_that_is_off_answers_503_naming_it(tmp_path: Path) -> None:
    stub = make_stub()
    stub.config["machineLearning"]["clip"]["enabled"] = False
    response = make_client(tmp_path, stub, HeldMachineLearning(), admin_api_key=ADMIN).post(
        "/api/orientation/clip", json={}
    )
    assert response.status_code == 503
    assert "machineLearning.clip.enabled" in response.json()["detail"]


def test_an_unconfigured_tab_answers_503_on_every_clip_route(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub(), None, configured=False)
    read = client.get("/api/orientation/clip")
    assert (read.status_code, read.json()["detail"]) == (503, NO_DATABASE_URL)
    stop = client.post("/api/orientation/clip/stop", json={})
    assert (stop.status_code, stop.json()["detail"]) == (503, NO_DATABASE_URL)
    response = client.post("/api/orientation/clip", json={})
    assert response.status_code == 503
    assert response.json()["detail"] == NO_DATABASE_URL


def test_the_lifespan_exit_stops_a_running_scan_and_joins_its_thread(tmp_path: Path) -> None:
    service = HeldMachineLearning()
    client = make_client(tmp_path, make_stub(), service, admin_api_key=ADMIN)
    with client:
        assert client.post("/api/orientation/clip", json={}).status_code == 202
        assert service.reached.wait(10)
        threading.Timer(0.3, service.release.set).start()
    assert not any(thread.name == "clip-scan" for thread in threading.enumerate())
    assert client.get("/api/orientation/clip").json()["state"] == "stopped"


def test_the_machine_learning_url_override_reaches_the_connector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[list[str], str | None]] = []
    service = HeldMachineLearning()
    service.release.set()

    def choose(urls: Sequence[str], override: str | None = None, transport: object = None) -> str:
        del transport
        seen.append((list(urls), override))
        return "http://chosen.example.invalid:3003"

    monkeypatch.setattr(clip_scan, "choose_ml_url", choose)
    monkeypatch.setattr(clip_scan, "MachineLearningClient", answering(service))
    stub = make_stub()
    stub.config["machineLearning"]["urls"] = ["http://configured.example.invalid:3003"]
    client = make_client(
        tmp_path, stub, None, connect=False, admin_api_key=ADMIN, ml_url="http://override.example.invalid:9"
    )
    assert client.post("/api/orientation/clip", json={}).status_code == 202
    wait_for(lambda: client.get("/api/orientation/clip").json()["state"] != "running")
    assert seen == [(["http://configured.example.invalid:3003"], "http://override.example.invalid:9")]


def test_the_shutdown_waits_one_shared_deadline_for_the_tick_and_the_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(user_context, "STOP_JOIN_SECONDS", 1.0)
    service = HeldMachineLearning()
    client = make_client(tmp_path, make_stub(), service, admin_api_key=ADMIN)
    started = 0.0
    try:
        with client:
            assert client.post("/api/orientation/schedule/run", json={}).status_code == 200
            assert service.reached.wait(10)
            started = time.monotonic()
        elapsed = time.monotonic() - started
    finally:
        service.release.set()
    assert elapsed < 1.7


def test_a_malformed_service_url_in_immichs_config_answers_503_not_500(tmp_path: Path) -> None:
    stub = make_stub()
    stub.config["machineLearning"]["urls"] = ["http://ml:30o3"]
    client = make_client(tmp_path, stub, None, connect=False, admin_api_key=ADMIN)
    response = client.post("/api/orientation/clip", json={})
    assert response.status_code == 503
    assert "http://ml:30o3" in response.json()["detail"]
