"""The `/api/orientation` suspect routes and the asset proxy's queue rule, over HTTP against the stub."""

import threading
import time
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from stub_immich import STUB_USER_ID, KeyRecord, Library, StubAsset, StubImmich, face_queues
from support import KEY, make_env
from synthetic import Corpus
from synthetic_images import render_scene

from immich_people_merge import api, orientation
from immich_people_merge.api import NO_DATABASE_URL, NO_IMMICH_URL, NO_OWNER_KEY, Dependencies, create_app
from immich_people_merge.api import default_app_dependencies as production
from immich_people_merge.config import SettingsStore
from immich_people_merge.fingerprint import edits_fingerprint
from immich_people_merge.immich_client import ImmichClient
from immich_people_merge.immich_schema import DatabaseStatus
from immich_people_merge.orientation import NOT_ADMITTED, PostgresSuspectReads
from immich_people_merge.state import open_state
from immich_people_merge.workbench import Workbench


def asset_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


A, B, C = asset_id(1), asset_id(2), asset_id(3)


def make_stub(corpus: Corpus | None = None) -> StubImmich:
    stub = StubImmich(library=None if corpus is None else Library.from_corpus(corpus))
    stub.keys[KEY] = KeyRecord(["all"], admin=False)
    upright = render_scene(1, 400, 300)
    stub.assets[A] = StubAsset(size=(300, 400), duplicate_id="g1", picture=upright.rotate(90, expand=True))
    stub.assets[B] = StubAsset(size=(400, 300), duplicate_id="g1", picture=upright)
    stub.assets[C] = StubAsset(kind="VIDEO", picture=upright)
    return stub


def make_client(
    tmp_path: Path, stub: StubImmich, workbench: Workbench | None = None, *, configured: bool = True, **env: Any
) -> TestClient:
    environment = make_env(tmp_path, **env)
    transport = stub.transport()

    def factory(url: str, key: str | None) -> ImmichClient:
        return ImmichClient(url, key, transport=transport)

    deps = Dependencies(
        env=environment,
        settings=SettingsStore(environment.config_dir),
        client_factory=factory,
        database_check=lambda _url: DatabaseStatus(reachable=True, schema_ok=True),
        workbench=workbench or Workbench(None, unconfigured_reason=NO_DATABASE_URL),
        orientation_reads=stub.suspect_reads() if configured else None,
    )
    return TestClient(create_app(deps))


def test_the_routes_queue_list_dismiss_and_restore_while_the_store_is_not_ready(tmp_path: Path) -> None:
    stub = make_stub()
    client = make_client(tmp_path, stub)
    scanned = client.post("/api/orientation/scan", json={"source": "duplicates"})
    assert scanned.status_code == 200
    assert scanned.json()["added"] == 2
    listing = client.get("/api/orientation/suspects", params={"source": "duplicates", "status": "pending"}).json()
    assert listing["total"] == 2
    assert {(entry["asset_id"], entry["proposed_turn"]) for entry in listing["suspects"]} == {(A, 90), (B, 270)}
    assert client.post("/api/orientation/dismiss", json={"asset_ids": [A]}).json() == {"changed": [A], "skipped": []}
    assert client.get("/api/orientation/suspects", params={"status": "dismissed"}).json()["total"] == 1
    assert client.post("/api/orientation/restore", json={"asset_ids": [A]}).json() == {"changed": [A], "skipped": []}
    status = client.get("/api/orientation/suspects", params={"status": "partner fixed", "faces": "none"})
    assert status.json()["total"] == 0


@pytest.mark.parametrize(
    "params",
    [
        {"status": "fixed-ish"},
        {"source": "camera"},
        {"faces": "two"},
        {"limit": 0},
        {"limit": 501},
        {"offset": -1},
    ],
)
def test_the_listing_refuses_an_unknown_filter(tmp_path: Path, params: dict[str, Any]) -> None:
    assert make_client(tmp_path, make_stub()).get("/api/orientation/suspects", params=params).status_code == 422


@pytest.mark.parametrize(
    ("route", "body"),
    [
        ("/api/orientation/scan", {"source": "search"}),
        ("/api/orientation/scan", {}),
        ("/api/orientation/search", {"prompt": "   ", "limit": 10}),
        ("/api/orientation/search", {"prompt": "x", "limit": 1001}),
        ("/api/orientation/search", {"prompt": "x"}),
        ("/api/orientation/import", {"csv": "x", "extra": 1}),
        ("/api/orientation/flags", {}),
        ("/api/orientation/flags", {"asset_id": "not-a-uuid"}),
        ("/api/orientation/dismiss", {"asset_ids": []}),
        ("/api/orientation/restore", {"asset_ids": ["nope"]}),
    ],
)
def test_an_invalid_body_is_refused_with_422(tmp_path: Path, route: str, body: dict[str, Any]) -> None:
    assert make_client(tmp_path, make_stub()).post(route, json=body).status_code == 422


@pytest.mark.parametrize("route", ["/api/orientation/scan", "/api/orientation/flags", "/api/orientation/dismiss"])
def test_a_cross_site_form_post_is_refused(tmp_path: Path, route: str) -> None:
    response = make_client(tmp_path, make_stub()).post(route, data={"source": "duplicates", "asset_id": A})
    assert response.status_code == 422


def test_a_search_queues_its_results_and_a_refused_search_answers_502(tmp_path: Path) -> None:
    stub = make_stub()
    stub.smart_results = [B, C]
    client = make_client(tmp_path, stub)
    answer = client.post("/api/orientation/search", json={"prompt": " an upside-down photo ", "limit": 5}).json()
    assert answer == {"results": 2, "rejected": 1, "added": 1, "updated": 0, "kept": 0}
    stub.smart_search_enabled = False
    refused = client.post("/api/orientation/search", json={"prompt": "x", "limit": 5})
    assert refused.status_code == 502
    assert "Smart search is not enabled" in refused.json()["detail"]


def test_an_import_names_each_rejected_row(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub())
    answer = client.post(
        "/api/orientation/import", json={"csv": f"asset_id,turn,confidence\n{A},180,0.5\n{C},90,\nnope,90,\n"}
    ).json()
    assert answer == {
        "added": 1,
        "updated": 0,
        "kept": 0,
        "rejected": [
            {"line": 3, "asset_id": C, "reason": NOT_ADMITTED},
            {"line": 4, "asset_id": "nope", "reason": "asset_id is not a UUID"},
        ],
    }
    assert client.post("/api/orientation/import", json={"csv": "a,b\n"}).status_code == 422


def test_a_flag_answers_422_with_the_reason_for_an_asset_the_read_rejects(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub())
    assert client.post("/api/orientation/flags", json={"asset_id": A}).json() == {"asset_id": A, "added": True}
    refused = client.post("/api/orientation/flags", json={"asset_id": C})
    assert refused.status_code == 422
    assert refused.json() == {"detail": f"{C} is {NOT_ADMITTED}"}


@pytest.mark.parametrize(
    ("env", "reason"),
    [
        ({"database_url": None}, NO_DATABASE_URL),
        ({"database_url": "postgresql://example.invalid/db", "immich_url": None}, NO_IMMICH_URL),
        ({"database_url": "postgresql://example.invalid/db", "api_key": None}, NO_OWNER_KEY),
        (
            {"database_url": "postgresql://example.invalid/db"},
            "The Orientation tab's database reads are not configured",
        ),
    ],
)
def test_an_unconfigured_tab_answers_503_naming_what_is_missing(
    tmp_path: Path, env: dict[str, Any], reason: str
) -> None:
    client = make_client(tmp_path, make_stub(), configured=False, **env)
    response = client.get("/api/orientation/suspects")
    assert response.status_code == 503
    assert response.json() == {"detail": reason}


def test_a_failed_database_read_answers_502(tmp_path: Path) -> None:
    stub = make_stub()
    stub.reads_fail = "Reading Immich's database failed: OperationalError"
    response = make_client(tmp_path, stub).get("/api/orientation/suspects")
    assert response.status_code == 502
    assert response.json() == {"detail": stub.reads_fail}


def test_the_production_wiring_reads_postgres_only_when_configured(tmp_path: Path) -> None:
    configured = make_env(tmp_path, database_url="postgresql://example.invalid/db")
    assert isinstance(production(configured).orientation_reads, PostgresSuspectReads)
    assert production(make_env(tmp_path)).orientation_reads is None


def test_the_store_and_the_tab_share_one_owner_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub = make_stub()
    transport = stub.transport()
    sources: list[Callable[[], str]] = []

    def source(_url: str, owner: Callable[[], str], **_hooks: object) -> object:
        sources.append(owner)
        return object()

    @contextmanager
    def connect(_url: str) -> Generator[object]:
        yield object()

    monkeypatch.setattr(api, "PostgresSource", source)
    monkeypatch.setattr(orientation, "connect_read_only", connect)
    deps = production(
        make_env(tmp_path, database_url="postgresql://example.invalid/db"),
        lambda url, key: ImmichClient(url, key, transport=transport),
    )
    reads = deps.orientation_reads
    assert reads is not None
    with reads.open():
        pass
    assert sources[0]() == STUB_USER_ID
    assert [request.url.path for request in stub.requests].count("/api/users/me") == 1


def test_the_proxy_serves_a_queued_image_while_the_store_is_not_ready(tmp_path: Path) -> None:
    stub = make_stub()
    client = make_client(tmp_path, stub)
    client.post("/api/orientation/flags", json={"asset_id": A})
    response = client.get(f"/img/asset/{A}", params={"size": "preview", "edited": "true"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert client.get(f"/img/asset/{B}").status_code == 503


def test_the_proxy_answers_404_for_an_asset_in_neither_the_store_nor_the_queue(tmp_path: Path, corpus: Corpus) -> None:
    stub = make_stub(corpus)
    workbench = Workbench(stub.face_source())
    workbench.load()
    client = make_client(tmp_path, stub, workbench)
    client.post("/api/orientation/flags", json={"asset_id": A})
    assert client.get(f"/img/asset/{A}").status_code == 200
    assert client.get(f"/img/asset/{corpus.faces.assets[0].id}").status_code == 200
    missing = client.get(f"/img/asset/{B}")
    assert missing.status_code == 404
    assert missing.json() == {"detail": f"{B} is not in the face store or the orientation queue"}
    stub.assets[A].trashed = True
    assert client.get(f"/img/asset/{A}").status_code == 404


def test_the_proxys_queue_rule_answers_502_when_the_database_cannot_be_read(tmp_path: Path) -> None:
    stub = make_stub()
    client = make_client(tmp_path, stub)
    client.post("/api/orientation/flags", json={"asset_id": A})
    stub.reads_fail = "Reading Immich's database failed: OperationalError"
    response = client.get(f"/img/asset/{A}")
    assert response.status_code == 502


def test_without_the_tabs_reads_the_proxy_serves_only_the_store(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub(), configured=False)
    assert client.get(f"/img/asset/{A}").status_code == 503


def finished(client: TestClient, document: dict[str, Any]) -> dict[str, Any]:
    """Wait at most five seconds for a run to end, read through the merge run routes."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        current = client.get(f"/api/merge/{document['run_id']}").json()
        if current["state"] == "done":
            return current
        time.sleep(0.01)
    raise AssertionError("the run did not end within five seconds")


def live_client(tmp_path: Path, stub: StubImmich) -> TestClient:
    client = make_client(tmp_path, stub)
    assert client.put("/api/settings", json={"dry_run": False}).status_code == 200
    client.post("/api/orientation/flags", json={"asset_id": A})
    return client


def test_an_apply_and_its_undo_run_through_the_routes_and_list_apart_from_merges(tmp_path: Path) -> None:
    stub = make_stub()
    client = live_client(tmp_path, stub)
    started = client.post(
        "/api/orientation/apply",
        json={"items": [{"asset_id": A, "turn": 90, "edits_fingerprint": edits_fingerprint([])}]},
    )
    assert started.status_code == 202
    assert started.json()["kind"] == "apply"
    done = finished(client, started.json())
    assert (done["mode"], done["outcome"]) == ("live", "completed")
    assert client.get("/api/merges").json() == []
    assert [run["kind"] for run in client.get("/api/merges", params={"kind": "apply"}).json()] == ["apply"]
    listed = client.get("/api/orientation/suspects").json()["suspects"][0]
    assert listed["status"] == "fixed"
    assert listed["undo"] == {"change_id": done["items"][0]["change_id"], "refused": None}
    undo = client.post("/api/orientation/undo", json={"asset_ids": [A]})
    assert undo.status_code == 202
    assert finished(client, undo.json())["items"][0]["outcome"] == "verified"
    changes = client.get("/api/orientation/changes", params={"asset_id": A}).json()
    assert [(change["outcome"], change["is_fix"], change["undo_of"] is None) for change in changes] == [
        ("verified", False, False),
        ("verified", False, True),
    ]
    assert stub.assets[A].edits == []


def test_an_edited_space_refusal_links_to_immich_at_its_external_address(tmp_path: Path) -> None:
    stub = make_stub()
    face = "0f0f0f0f-0f0f-4f0f-8f0f-0f0f0f0f0f0f"
    stub.assets[A].edits = [{"id": "e1", "action": "rotate", "parameters": {"angle": 90}}]
    stub.assets[A].face_sizes = {face: (300, 400)}
    client = make_client(tmp_path, stub, immich_external_url="https://photos.example.invalid")
    assert client.put("/api/settings", json={"dry_run": False}).status_code == 200
    client.post("/api/orientation/flags", json={"asset_id": A})
    started = client.post(
        "/api/orientation/apply",
        json={"items": [{"asset_id": A, "turn": 90, "edits_fingerprint": edits_fingerprint(stub.assets[A].edits)}]},
    )
    item = finished(client, started.json())["items"][0]
    assert item["outcome"] == "edited-space faces"
    assert f"https://photos.example.invalid/photos/{A}" in item["detail"]


def test_a_live_apply_is_refused_with_403_on_an_untested_version_before_anything_is_journaled(tmp_path: Path) -> None:
    stub = make_stub()
    stub.version = (9, 0, 0)
    client = live_client(tmp_path, stub)
    refused = client.post(
        "/api/orientation/apply", json={"items": [{"asset_id": A, "turn": 90, "edits_fingerprint": "f"}]}
    )
    assert refused.status_code == 403
    assert client.get("/api/merges", params={"kind": "apply"}).json() == []


def test_an_orientation_run_and_a_merge_run_exclude_each_other(tmp_path: Path) -> None:
    stub = make_stub()
    release = threading.Event()
    handle = stub.handle

    def held(request: Any) -> Any:
        if request.method == "PUT":
            release.wait(5)
        return handle(request)

    stub.handle = held  # type: ignore[method-assign]
    client = live_client(tmp_path, stub)
    body = {"items": [{"asset_id": A, "turn": 90, "edits_fingerprint": edits_fingerprint([])}]}
    started = client.post("/api/orientation/apply", json=body).json()
    try:
        assert client.get("/api/merge/current").json()["kind"] == "apply"
        assert client.post("/api/orientation/undo", json={"asset_ids": [A]}).status_code == 409
        merge = client.post("/api/merge", json={"anchor_id": B, "person_ids": [C]})
        assert merge.status_code == 409
    finally:
        release.set()
    assert finished(client, started)["outcome"] == "completed"


def test_unpair_clears_the_link_on_both_rows(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub())
    client.post("/api/orientation/scan", json={"source": "duplicates"})
    assert client.post("/api/orientation/unpair", json={"asset_ids": [A]}).json() == {"changed": [A], "skipped": []}
    assert {entry["pair_asset_id"] for entry in client.get("/api/orientation/suspects").json()["suspects"]} == {None}


@pytest.mark.parametrize(
    ("route", "body"),
    [
        ("/api/orientation/apply", {"items": []}),
        ("/api/orientation/apply", {"items": [{"asset_id": A, "turn": 45, "edits_fingerprint": "f"}]}),
        ("/api/orientation/apply", {"items": [{"asset_id": A, "turn": 90}]}),
        ("/api/orientation/apply", {"items": [{"asset_id": "nope", "turn": 90, "edits_fingerprint": "f"}]}),
        ("/api/orientation/undo", {"asset_ids": []}),
        ("/api/orientation/unpair", {"asset_ids": ["nope"]}),
    ],
)
def test_an_invalid_run_or_unpair_body_is_refused_with_422(tmp_path: Path, route: str, body: dict[str, Any]) -> None:
    assert make_client(tmp_path, make_stub()).post(route, json=body).status_code == 422


def test_the_changes_route_refuses_an_asset_id_that_is_not_a_uuid(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub())
    assert client.get("/api/orientation/changes", params={"asset_id": "nope"}).status_code == 422
    assert client.get("/api/orientation/changes").json() == []


def test_the_proxy_serves_an_asset_awaiting_its_redraw_with_no_cache(tmp_path: Path) -> None:
    stub = make_stub()
    stub.hold_redraw = True
    client = live_client(tmp_path, stub)
    assert client.get(f"/img/asset/{A}").headers["cache-control"] == "private, max-age=86400"
    body = {"items": [{"asset_id": A, "turn": 90, "edits_fingerprint": edits_fingerprint([])}]}
    finished(client, client.post("/api/orientation/apply", json=body).json())
    assert client.get(f"/img/asset/{A}", params={"edited": "true"}).headers["cache-control"] == "no-cache"
    # An undo is tracked as an apply is, so its redraw is revalidated too.
    stub.redraw(A)
    finished(client, client.post("/api/orientation/undo", json={"asset_ids": [A]}).json())
    assert client.get(f"/img/asset/{A}").headers["cache-control"] == "no-cache"


def test_a_live_run_asks_the_admin_key_for_the_queue_status_and_reads_the_ready_store_after(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = make_stub(corpus)
    stub.keys["admin-key"] = KeyRecord(["all"], admin=True)
    stub.queues = face_queues(detection_active=1)
    workbench = Workbench(stub.face_source())
    workbench.load()
    refreshed: list[int] = []
    original = workbench.refresh
    monkeypatch.setattr(workbench, "refresh", lambda: refreshed.append(1) or original())
    client = make_client(tmp_path, stub, workbench, admin_api_key="admin-key")
    assert client.put("/api/settings", json={"dry_run": False}).status_code == 200
    client.post("/api/orientation/flags", json={"asset_id": A})
    with closing(open_state(tmp_path / "cfg")) as conn, conn:
        conn.execute(
            "INSERT INTO immich_job_requests (created_at, name, asset_ids_json, mode, outcome) "
            "VALUES ('2020-01-01T00:00:00+00:00', 'refresh-faces', ?, 'live', 'sent')",
            (f'["{A}"]',),
        )
    body = {"items": [{"asset_id": A, "turn": 90, "edits_fingerprint": edits_fingerprint([])}]}
    pending = finished(client, client.post("/api/orientation/apply", json=body).json())
    assert pending["items"][0]["outcome"] == "detection pending"
    assert refreshed == []
    stub.queues = face_queues()
    assert finished(client, client.post("/api/orientation/apply", json=body).json())["outcome"] == "completed"
    assert refreshed == [1]


def test_the_fixed_list_answers_503_until_the_store_is_ready_while_the_other_routes_answer(tmp_path: Path) -> None:
    client = live_client(tmp_path, make_stub())
    assert client.get("/api/orientation/fixed").status_code == 503
    assert client.get("/api/orientation/suspects").status_code == 200
    assert client.get("/api/orientation/detection").json() == {"running": None, "last_request_at": None, "warn": False}


def test_a_detection_request_holds_the_run_slot_which_the_current_run_route_answers(
    tmp_path: Path, corpus: Corpus
) -> None:
    stub = make_stub(corpus)
    reached, release = threading.Event(), threading.Event()
    handle = stub.handle

    def held(request: Any) -> Any:
        if request.url.path == "/api/assets/jobs":
            reached.set()
            release.wait(5)
        return handle(request)

    stub.handle = held  # type: ignore[method-assign]
    workbench = Workbench(stub.face_source())
    workbench.load()
    client = make_client(tmp_path, stub, workbench)
    assert client.put("/api/settings", json={"dry_run": False}).status_code == 200
    client.post("/api/orientation/flags", json={"asset_id": A})
    body = {"items": [{"asset_id": A, "turn": 90, "edits_fingerprint": edits_fingerprint([])}]}
    assert finished(client, client.post("/api/orientation/apply", json=body).json())["outcome"] == "completed"
    listing = client.get("/api/orientation/fixed").json()
    assert (listing["total"], listing["assets"][0]["asset_id"], listing["assets"][0]["ready"]) == (1, A, True)
    answers: list[Any] = []
    sender = threading.Thread(
        target=lambda: answers.append(client.post("/api/orientation/refresh-faces", json={"asset_ids": [A]}))
    )
    sender.start()
    try:
        assert reached.wait(5)
        current = client.get("/api/merge/current")
        assert current.status_code == 200
        assert {key: current.json()[key] for key in ("run_id", "journal_id", "kind", "state", "mode", "work")} == {
            "run_id": None,
            "journal_id": None,
            "kind": "detection",
            "state": "running",
            "mode": "live",
            "work": "face detection request",
        }
        refused = client.post("/api/orientation/undo", json={"asset_ids": [A]})
        assert (refused.status_code, refused.json()["detail"]) == (409, "A face detection request is active")
    finally:
        release.set()
        sender.join(5)
    (answer,) = answers
    assert answer.status_code == 200
    (row,) = answer.json()
    assert (row["asset_ids"], row["mode"], row["outcome"]) == ([A], "live", "sent")
    assert client.get("/api/merge/current").status_code == 404
    assert client.get("/api/orientation/detection").json()["last_request_at"] == row["created_at"]
