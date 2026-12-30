"""The `/api/orientation` suspect routes and the asset proxy's queue rule, over HTTP against the stub."""

import threading
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from stub_immich import STUB_USER_ID, KeyRecord, Library, StubAsset, StubImmich, face_queues
from support import KEY, make_env, run_end, user_state
from synthetic import Corpus
from synthetic_images import render_scene

from immich_merge import api, orientation, state
from immich_merge.api import NO_DATABASE_URL, NO_IMMICH_URL, NO_OWNER_KEY, Dependencies, create_app
from immich_merge.api import default_app_dependencies as production
from immich_merge.config import SettingsStore
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.immich_client import ImmichClient
from immich_merge.immich_schema import DatabaseStatus
from immich_merge.orientation import NOT_ADMITTED, PostgresSuspectReads
from immich_merge.state import UserState, open_state
from immich_merge.workbench import StoreStatus, Workbench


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
        ("/api/orientation/schedule/run", {"extra": 1}),
        ("/api/orientation/flags", {}),
        ("/api/orientation/flags", {"asset_id": "not-a-uuid"}),
        ("/api/orientation/dismiss", {"asset_ids": []}),
        ("/api/orientation/restore", {"asset_ids": ["nope"]}),
        ("/api/orientation/correct", {"asset_id": A, "answer": 45, "edits_fingerprint": "f"}),
        ("/api/orientation/correct", {"asset_id": A, "answer": "dismissed", "edits_fingerprint": "f"}),
        ("/api/orientation/correct", {"asset_id": "nope", "answer": "upright", "edits_fingerprint": "f"}),
        ("/api/orientation/correct", {"asset_id": A, "answer": "upright"}),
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


def test_the_import_route_is_gone_and_the_import_source_still_lists(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub())
    assert client.post("/api/orientation/import", json={"csv": "asset_id,turn,confidence\n"}).status_code in (404, 405)
    state.add_suspects(
        user_state(tmp_path / "cfg"),
        [state.Proposal(A, "import", None, 90, 0.5)],
        set(),
        state.change_mark(user_state(tmp_path / "cfg")),
    )
    listed = client.get("/api/orientation/suspects", params={"source": "import"}).json()
    assert [row["asset_id"] for row in listed["suspects"]] == [A]
    assert listed["counts"]["source"]["import"] == 1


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
    assert missing.json() == {"detail": f"{B} is not in the face store, the orientation queue, or a duplicate pair"}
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
    return run_end(lambda: client.get(f"/api/merge/{document['run_id']}").json(), 5)


def live_client(tmp_path: Path, stub: StubImmich) -> TestClient:
    client = make_client(tmp_path, stub)
    assert client.put("/api/settings", json={"dry_run": False}).status_code == 200
    client.post("/api/orientation/flags", json={"asset_id": A})
    return client


def accept(client: TestClient, asset: str, turn: int = 90) -> dict[str, Any]:
    """Accept a turn against no edits, as a card shows it, and answer the apply body that sends it."""
    item = {"asset_id": asset, "turn": turn, "edits_fingerprint": edits_fingerprint([])}
    accepted = client.post("/api/orientation/turns", json=item)
    assert (accepted.status_code, accepted.json()) == (200, {"asset_id": asset, "turn": turn})
    return {"items": [item]}


def turns(client: TestClient) -> list[tuple[str, int, bool]]:
    listed = client.get("/api/orientation/turns")
    assert listed.status_code == 200
    return [(each["suspect"]["asset_id"], each["turn"], each["bulk"]) for each in listed.json()["turns"]]


def test_the_turns_routes_store_list_and_remove_what_a_second_browser_then_sees(tmp_path: Path) -> None:
    stub = make_stub()
    client = make_client(tmp_path, stub)
    assert client.get("/api/orientation/turns").json() == {"turns": []}
    client.post("/api/orientation/scan", json={"source": "duplicates"})
    accept(client, B, 270)
    accept(client, A)
    other = make_client(tmp_path, stub)
    assert turns(other) == [(B, 270, False), (A, 90, False)]
    listed = {row["asset_id"]: row for row in client.get("/api/orientation/suspects").json()["suspects"]}
    held = other.get("/api/orientation/turns").json()["turns"]
    assert {each["suspect"]["asset_id"]: each["suspect"] for each in held} == listed
    assert other.post("/api/orientation/turns/remove", json={"asset_ids": [B, C]}).json() == {"removed": 1}
    assert turns(client) == [(A, 90, False)]


def test_a_dismissed_suspect_lists_the_newest_answer_its_record_holds(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub())
    for asset in (A, B):
        client.post("/api/orientation/flags", json={"asset_id": asset})

    def answers() -> dict[str, str | None]:
        listing = client.get("/api/orientation/suspects").json()
        return {row["asset_id"]: row["dismiss_answer"] for row in listing["suspects"]}

    assert answers() == {A: None, B: None}
    client.post("/api/orientation/dismiss", json={"asset_ids": [A]})
    client.post("/api/orientation/dismiss", json={"asset_ids": [B], "answer": "unclear"})
    assert answers() == {A: "upright", B: "unclear"}
    client.post("/api/orientation/restore", json={"asset_ids": [A]})
    assert answers() == {A: None, B: "unclear"}
    client.post("/api/orientation/dismiss", json={"asset_ids": [A], "answer": "unclear"})
    assert answers() == {A: "unclear", B: "unclear"}
    # A suspect dismissed before the record existed has a record with no answer, or none at all.
    with closing(open_state(tmp_path / "cfg")) as conn, conn:
        conn.execute("UPDATE decisions SET detail_json = json_set(detail_json, '$.answer', NULL)")
    assert answers() == {A: None, B: None}


def test_a_cannot_tell_on_a_queued_photo_drops_its_turn_and_records_one_dismissal(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub())
    client.post("/api/orientation/flags", json={"asset_id": A})
    accept(client, A)
    before = client.get("/api/decisions").json()["newest"]
    client.post("/api/orientation/dismiss", json={"asset_ids": [A], "answer": "unclear"})
    assert turns(client) == []
    made = client.get("/api/decisions", params={"after": before}).json()["decisions"]
    assert [(each["action"], each["detail"]["answer"]) for each in made] == [("dismiss", "unclear")]


def test_a_turn_is_refused_with_409_where_its_card_is_out_of_date(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub())
    client.post("/api/orientation/flags", json={"asset_id": A})
    client.post("/api/orientation/flags", json={"asset_id": B})
    client.post("/api/orientation/dismiss", json={"asset_ids": [B]})
    for asset, fingerprint in ((A, "other-edits"), (B, edits_fingerprint([])), (C, edits_fingerprint([]))):
        refused = client.post(
            "/api/orientation/turns", json={"asset_id": asset, "turn": 90, "edits_fingerprint": fingerprint}
        )
        assert refused.status_code == 409
        assert "no longer shows pending" in refused.json()["detail"]
    assert turns(client) == []


def test_a_turn_accepted_again_while_a_read_finds_it_out_of_date_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = make_stub()
    client = make_client(tmp_path, stub)
    client.post("/api/orientation/flags", json={"asset_id": A})
    accept(client, A)
    stub.assets[A].edits = [{"action": "rotate", "parameters": {"angle": 180}}]
    drop = state.drop_turns

    def accepted_again_first(user: UserState, stale: list[state.AcceptedTurn]) -> None:
        stub.assets[A].edits = []
        accept(client, A)
        drop(user, stale)

    monkeypatch.setattr(state, "drop_turns", accepted_again_first)
    assert turns(client) == []
    monkeypatch.setattr(state, "drop_turns", drop)
    assert turns(client) == [(A, 90, False)]


def test_the_bulk_route_replaces_its_own_turns_and_answers_every_accepted_one(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub())
    for asset in (A, B):
        client.post("/api/orientation/flags", json={"asset_id": asset})
    both = [{"asset_id": asset, "turn": 180, "edits_fingerprint": edits_fingerprint([])} for asset in (A, B)]
    taken = client.post("/api/orientation/turns/bulk", json={"items": both})
    assert [(each["turn"], each["bulk"]) for each in taken.json()["turns"]] == [(180, True), (180, True)]
    assert client.post("/api/orientation/turns/bulk", json={"items": []}).json() == {"turns": []}


def test_the_apply_route_refuses_a_turn_another_browser_removed_and_a_landed_one_leaves(tmp_path: Path) -> None:
    client = live_client(tmp_path, make_stub())
    client.post("/api/orientation/flags", json={"asset_id": B})
    body = {"items": accept(client, A)["items"] + accept(client, B)["items"]}
    client.post("/api/orientation/turns/remove", json={"asset_ids": [A]})
    refused = client.post("/api/orientation/apply", json=body)
    assert refused.status_code == 422
    assert refused.json()["detail"] == "The accepted turns changed, so no run was started. No longer accepted: 1 of 2."
    assert client.get("/api/merges", params={"kind": "apply"}).json() == []
    done = finished(client, client.post("/api/orientation/apply", json={"items": body["items"][1:]}).json())
    assert done["outcome"] == "completed"
    assert state.accepted_turns(user_state(tmp_path / "cfg")) == []


def test_an_apply_and_its_undo_run_through_the_routes_and_list_apart_from_merges(tmp_path: Path) -> None:
    stub = make_stub()
    client = live_client(tmp_path, stub)
    started = client.post("/api/orientation/apply", json=accept(client, A))
    assert started.status_code == 202
    assert started.json()["kind"] == "apply"
    done = finished(client, started.json())
    assert (done["mode"], done["outcome"]) == ("live", "completed")
    assert client.get("/api/merges").json() == []
    assert [run["kind"] for run in client.get("/api/merges", params={"kind": "apply"}).json()] == ["apply"]
    listed = client.get("/api/orientation/suspects").json()["suspects"][0]
    assert listed["status"] == "fixed"
    assert listed["undo"] == {"change_id": done["items"][0]["change_id"]}
    undo = client.post("/api/orientation/undo", json={"asset_ids": [A]})
    assert undo.status_code == 202
    assert finished(client, undo.json())["items"][0]["outcome"] == "verified"
    changes = client.get("/api/orientation/changes", params={"asset_id": A}).json()
    assert [(change["outcome"], change["is_fix"], change["undo_of"] is None) for change in changes] == [
        ("verified", False, False),
        ("verified", False, True),
    ]
    assert stub.assets[A].edits == []


def test_a_live_apply_is_refused_with_403_on_an_untested_version_before_anything_is_journaled(tmp_path: Path) -> None:
    stub = make_stub()
    stub.version = (9, 0, 0)
    client = live_client(tmp_path, stub)
    refused = client.post("/api/orientation/apply", json=accept(client, A))
    assert refused.status_code == 403
    assert client.get("/api/merges", params={"kind": "apply"}).json() == []


def test_an_orientation_run_and_a_merge_run_exclude_each_other(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub = make_stub()
    release = threading.Event()
    handle = stub.handle

    def held(request: Any) -> Any:
        if request.method == "PUT":
            release.wait(5)
        return handle(request)

    monkeypatch.setattr(stub, "handle", held)
    client = live_client(tmp_path, stub)
    body = accept(client, A)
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
        ("/api/orientation/turns", {"asset_id": A, "turn": 0, "edits_fingerprint": "f"}),
        ("/api/orientation/turns", {"asset_id": "nope", "turn": 90, "edits_fingerprint": "f"}),
        ("/api/orientation/turns/bulk", {"items": [{"asset_id": A, "turn": 90, "edits_fingerprint": "f"}] * 2}),
        ("/api/orientation/turns/remove", {"asset_ids": []}),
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
    body = accept(client, A)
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

    def refresh() -> StoreStatus:
        refreshed.append(1)
        return original()

    monkeypatch.setattr(workbench, "refresh", refresh)
    client = make_client(tmp_path, stub, workbench, admin_api_key="admin-key")
    assert client.put("/api/settings", json={"dry_run": False}).status_code == 200
    client.post("/api/orientation/flags", json={"asset_id": A})
    with closing(open_state(tmp_path / "cfg")) as conn, conn:
        conn.execute(
            "INSERT INTO immich_job_requests (created_at, name, asset_ids_json, mode, outcome) "
            "VALUES ('2020-01-01T00:00:00+00:00', 'refresh-faces', ?, 'live', 'sent')",
            (f'["{A}"]',),
        )
    body = accept(client, A)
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
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = make_stub(corpus)
    reached, release = threading.Event(), threading.Event()
    handle = stub.handle

    def held(request: Any) -> Any:
        if request.url.path == "/api/assets/jobs":
            reached.set()
            release.wait(5)
        return handle(request)

    monkeypatch.setattr(stub, "handle", held)
    workbench = Workbench(stub.face_source())
    workbench.load()
    client = make_client(tmp_path, stub, workbench)
    assert client.put("/api/settings", json={"dry_run": False}).status_code == 200
    client.post("/api/orientation/flags", json={"asset_id": A})
    body = accept(client, A)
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
    assert row["held_id"] == current.json()["held_id"]
    assert client.get("/api/merge/current").status_code == 404
    assert client.get("/api/orientation/detection").json()["last_request_at"] == row["created_at"]


def decisions(client: TestClient, **params: int) -> dict[str, Any]:
    response = client.get("/api/decisions", params=params)
    assert response.status_code == 200
    document: dict[str, Any] = response.json()
    return document


def test_each_deciding_route_records_who_sent_it(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub())
    assert decisions(client) == {"decisions": [], "newest": 0}
    turn = {"asset_id": A, "turn": 90, "edits_fingerprint": edits_fingerprint([])}
    for route, body in (
        ("flags", {"asset_id": A}),
        ("turns", turn),
        ("turns/remove", {"asset_ids": [A]}),
        ("turns/bulk", {"items": [turn]}),
        ("dismiss", {"asset_ids": [A]}),
        ("restore", {"asset_ids": [A]}),
    ):
        sender = {"ImmichMerge-Client": "page"}
        assert client.post(f"/api/orientation/{route}", json=body, headers=sender).status_code == 200, route
    found = decisions(client)["decisions"]
    assert [(each["action"], each["client"], each["bulk"]) for each in found] == [
        ("flag", "page", False),
        ("accept", "page", False),
        ("take_back", "page", False),
        ("accept", "page", True),
        ("dismiss", "page", False),
        ("restore", "page", False),
    ]
    assert found[4]["detail"]["answer"] == "upright"


@pytest.mark.parametrize(("headers", "client_name"), [({}, "script"), ({"immichmerge-client": "replay"}, "replay")])
def test_a_request_with_no_client_header_is_a_script(tmp_path: Path, headers: dict[str, str], client_name: str) -> None:
    client = make_client(tmp_path, make_stub())
    assert client.post("/api/orientation/flags", json={"asset_id": A}, headers=headers).status_code == 200
    assert [each["client"] for each in decisions(client)["decisions"]] == [client_name]


@pytest.mark.parametrize("sender", ["journal", "browser", ""])
def test_another_client_header_or_answer_is_refused_and_records_nothing(tmp_path: Path, sender: str) -> None:
    client = make_client(tmp_path, make_stub())
    headers = {"ImmichMerge-Client": sender}
    refused = client.post("/api/orientation/flags", json={"asset_id": A}, headers=headers)
    assert refused.status_code == 422
    body = {"asset_ids": [A], "answer": "sideways"}
    assert client.post("/api/orientation/dismiss", json=body).status_code == 422
    assert decisions(client)["newest"] == 0


@pytest.mark.parametrize("params", [{"after": -1}, {"after": 2**63}, {"limit": 0}, {"limit": 1001}])
def test_the_record_refuses_a_page_out_of_range(tmp_path: Path, params: dict[str, int]) -> None:
    assert make_client(tmp_path, make_stub()).get("/api/decisions", params=params).status_code == 422


def test_the_record_pages_after_the_last_id_read(tmp_path: Path) -> None:
    client = make_client(tmp_path, make_stub())
    for _ in range(2):
        client.post("/api/orientation/flags", json={"asset_id": A})
        client.post("/api/orientation/dismiss", json={"asset_ids": [A]})
    first = decisions(client, limit=3)
    assert [each["id"] for each in first["decisions"]] == [1, 2, 3]
    assert first["newest"] == 4
    assert [each["id"] for each in decisions(client, after=3, limit=3)["decisions"]] == [4]


def answered_client(tmp_path: Path, stub: StubImmich, answer: str) -> TestClient:
    client = live_client(tmp_path, stub)
    assert client.post("/api/orientation/dismiss", json={"asset_ids": [A], "answer": answer}).status_code == 200
    return client


def correct(
    client: TestClient, answer: str | int, asset: str = A, fingerprint: str | None = None
) -> tuple[int, dict[str, Any]]:
    body = {"asset_id": asset, "answer": answer, "edits_fingerprint": fingerprint or edits_fingerprint([])}
    response = client.post("/api/orientation/correct", json=body, headers={"ImmichMerge-Client": "page"})
    return response.status_code, response.json()


def held(client: TestClient, asset: str = A) -> tuple[str, str | None, list[tuple[str, int, bool]]]:
    listed = {row["asset_id"]: row for row in client.get("/api/orientation/suspects").json()["suspects"]}
    return listed[asset]["status"], listed[asset]["dismiss_answer"], turns(client)


def made_since(client: TestClient, newest: int) -> list[tuple[str, Any, str, bool]]:
    made = decisions(client, after=newest)["decisions"]
    return [
        (each["action"], each["detail"].get("answer", each["detail"].get("turn")), each["client"], each["bulk"])
        for each in made
    ]


@pytest.mark.parametrize("new", ["upright", "unclear", 90, 180, 270])
@pytest.mark.parametrize("old", ["upright", "unclear"])
def test_a_correction_replaces_the_answer_and_records_a_restore_and_the_new_one(
    tmp_path: Path, old: str, new: str | int
) -> None:
    client = answered_client(tmp_path, make_stub(), old)
    newest = decisions(client)["newest"]
    assert correct(client, new) == (200, {"asset_id": A, "answer": new})
    if old == new:
        assert made_since(client, newest) == []
    else:
        action = "dismiss" if isinstance(new, str) else "accept"
        assert made_since(client, newest) == [("restore", None, "page", False), (action, new, "page", False)]
    want: tuple[str, str | None, list[tuple[str, int, bool]]] = (
        ("dismissed", new, []) if isinstance(new, str) else ("pending", None, [(A, new, False)])
    )
    assert held(client) == want


@pytest.mark.parametrize("new", ["unclear", 180])
def test_a_correction_sent_again_succeeds_and_records_nothing_more(tmp_path: Path, new: str | int) -> None:
    client = answered_client(tmp_path, make_stub(), "upright")
    assert correct(client, new)[0] == 200
    newest, before = decisions(client)["newest"], held(client)
    assert correct(client, new) == (200, {"asset_id": A, "answer": new})
    assert (decisions(client)["newest"], held(client)) == (newest, before)


@pytest.mark.parametrize(("turn", "new"), [(None, "upright"), (None, 90), (90, "upright"), (90, "unclear"), (90, 180)])
def test_a_correction_of_a_pending_photo_is_refused_with_409(tmp_path: Path, turn: int | None, new: str | int) -> None:
    client = live_client(tmp_path, make_stub())
    if turn is not None:
        accept(client, A, turn)
    newest, before = decisions(client)["newest"], held(client)
    status, body = correct(client, new)
    assert (status, body["detail"]) == (409, "The photo's answer was not changed, since the photo moved on.")
    assert (decisions(client)["newest"], held(client)) == (newest, before)


@pytest.mark.parametrize(("asset", "fingerprint"), [(A, "other-edits"), (B, None), (C, None)])
def test_a_refused_correction_keeps_the_old_answer(tmp_path: Path, asset: str, fingerprint: str | None) -> None:
    client = answered_client(tmp_path, make_stub(), "unclear")
    newest = decisions(client)["newest"]
    assert correct(client, 90, asset, fingerprint)[0] == 409
    assert (decisions(client)["newest"], held(client)) == (newest, ("dismissed", "unclear", []))


def test_a_correction_of_a_fixed_photo_or_of_its_pair_is_refused_with_409(tmp_path: Path) -> None:
    client = live_client(tmp_path, make_stub())
    client.post("/api/orientation/scan", json={"source": "duplicates"})
    client.post("/api/orientation/dismiss", json={"asset_ids": [B]})
    finished(client, client.post("/api/orientation/apply", json=accept(client, A)).json())
    newest = decisions(client)["newest"]
    listed = {row["asset_id"]: row["status"] for row in client.get("/api/orientation/suspects").json()["suspects"]}
    assert listed == {A: "fixed", B: "partner fixed"}
    for asset in (A, B):
        for new in ("upright", "unclear", 90):
            assert correct(client, new, asset)[0] == 409
    assert decisions(client)["newest"] == newest


@pytest.mark.parametrize(("new", "second_write"), [("unclear", "_set_status_on"), (90, "_accept_turn_on")])
def test_a_correction_whose_second_write_fails_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new: str | int, second_write: str
) -> None:
    client = answered_client(tmp_path, make_stub(), "upright")
    newest = decisions(client)["newest"]
    real = getattr(state, second_write)

    def fail(*args: Any) -> Any:
        if second_write == "_set_status_on" and args[3] == "pending":
            return real(*args)
        raise RuntimeError("the second write failed")

    monkeypatch.setattr(state, second_write, fail)
    with pytest.raises(RuntimeError, match="second write"):
        correct(client, new)
    monkeypatch.setattr(state, second_write, real)
    assert (decisions(client)["newest"], held(client)) == (newest, ("dismissed", "upright", []))
