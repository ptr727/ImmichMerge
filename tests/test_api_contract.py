"""The supported HTTP API: the committed `openapi.json`, its version, and the check that answers fit it."""

import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from answer_check import OPENAPI_FILE, AnswerCheck, is_array, is_object, operations
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from stub_immich import HeldSource
from support import run_end, wait_for
from synthetic import Corpus
from test_orientation_api import A, B, make_client, make_stub
from test_orientation_clip_api import ADMIN, HeldMachineLearning
from test_orientation_clip_api import make_client as make_clip_client
from test_orientation_clip_api import make_stub as make_clip_stub
from test_orientation_rotation_api import HeldModel
from test_orientation_rotation_api import make_client as make_rotation_client
from test_orientation_rotation_api import make_stub as make_rotation_stub

from immich_merge.api_models import API_VERSION, Cleared, answers
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.user_context import current_user
from immich_merge.workbench import Workbench

UPDATE = "UPDATE_OPENAPI=1 uv run pytest tests/test_api_contract.py --no-cov"
STALE = f"openapi.json does not match the app. Run `{UPDATE}` and commit the file."
UNRAISED = (
    "The supported HTTP API changed, and scripts may rely on what it was.\n"
    "If you did not mean to change it, restore the route or the model in src/immich_merge/api_models.py.\n"
    "If you did, raise API_VERSION there by one, run the command below, and commit openapi.json with the change.\n"
    "If only an upgrade of FastAPI or pydantic describes the same API in another way, delete openapi.json and run it.\n"
    f"    {UPDATE}"
)

SERVER_ROUTES = frozenset({"PUT /api/settings"})
"""The routes under /api and /img that act only on what the whole server shares."""
KEY_ROUTES = frozenset(
    {
        "GET /api/status",
        "POST /api/key/permissions",
        "GET /api/face-settings",
        "POST /api/face-settings/preview",
        "POST /api/face-settings/apply",
        "GET /api/face-settings/changes",
        "GET /api/merge/current",
    }
)
"""The routes that must be placed before sign-in.

The status and the face settings, their changes included, show the configured key or its user's preferences.
The active run is answered whoever started it.
The key grant changes the configured key, which everyone using the tool shares.
"""
SESSION_ROUTES = frozenset({"GET /api/session", "POST /api/session", "POST /api/session/end"})
"""The routes that sign a user in and out, which run before there is one."""


def contract(node: Any) -> Any:
    """An OpenAPI document without its version and its wording, which may change freely."""
    if is_object(node):
        return {
            key: contract(value)
            for key, value in node.items()
            if not (key in ("description", "summary", "title", "version") and isinstance(value, str))
        }
    return [contract(each) for each in node] if is_array(node) else node


def verdict(served: dict[str, Any], committed: dict[str, Any] | None) -> str | None:
    """Why the committed document may not stand as it is, or None when it matches."""
    if served == committed:
        return None
    if committed is None or contract(served) == contract(committed):
        return STALE
    return STALE if int(served["info"]["version"]) > int(committed["info"]["version"]) else UNRAISED


@pytest.fixture
def document(tmp_path: Path) -> dict[str, Any]:
    app = make_client(tmp_path, make_stub()).app
    assert isinstance(app, FastAPI)
    return app.openapi()


def test_the_committed_openapi_file_matches_the_app(document: dict[str, Any]) -> None:
    committed = json.loads(OPENAPI_FILE.read_text()) if OPENAPI_FILE.exists() else None
    problem = verdict(document, committed)
    if problem == STALE and os.environ.get("UPDATE_OPENAPI") == "1":
        OPENAPI_FILE.write_text(json.dumps(document, indent=4, sort_keys=True) + "\n")
    elif problem is not None:
        pytest.fail(problem, pytrace=False)


def test_a_changed_contract_needs_a_new_version_and_new_wording_does_not(document: dict[str, Any]) -> None:
    def changed(edit: Callable[[dict[str, Any]], object], version: int = API_VERSION) -> str | None:
        served = json.loads(json.dumps(document))
        edit(served["components"]["schemas"]["Person"])
        served["info"]["version"] = str(version)
        return verdict(served, document)

    assert changed(lambda person: None) is None
    assert changed(lambda person: person["properties"].pop("name")) == UNRAISED
    assert changed(lambda person: person["properties"].update(title={"type": "string"})) == UNRAISED
    assert changed(lambda person: person["required"].remove("name")) == UNRAISED
    assert changed(lambda person: person["properties"].pop("name"), API_VERSION + 1) == STALE
    assert changed(lambda person: person.update(description="Other words.")) == STALE


def test_only_the_supported_routes_are_described(document: dict[str, Any]) -> None:
    paths = document["paths"].keys()
    assert {"/api/status", "/api/candidates", "/api/merge/{run_id}/undo", "/api/orientation/apply"} <= paths
    internal = (
        "/healthz",
        "/img",
        "/api/analysis",
        "/api/duplicates",
        "/api/pipeline",
        "/api/face-settings",
        "/api/assets",
    )
    assert [path for path in paths if path.startswith(internal)] == []


def test_the_status_answers_the_version_of_the_api(tmp_path: Path, document: dict[str, Any]) -> None:
    client = make_client(tmp_path, make_stub())
    assert client.get("/api/status").json()["api_version"] == API_VERSION == int(document["info"]["version"])


def test_every_api_and_image_route_takes_the_user_or_is_listed(tmp_path: Path) -> None:
    app = make_client(tmp_path, make_stub()).app
    assert isinstance(app, FastAPI)
    without: set[str] = set()
    for route in iter_route_contexts(app.routes):
        path = route.path or ""
        dependant = getattr(route, "dependant", None)
        calls = [] if dependant is None else [each.call for each in dependant.dependencies]
        if path.startswith(("/api/", "/img/")) and current_user not in calls:
            without.update(f"{method} {path}" for method in route.methods or ())
    assert without == SERVER_ROUTES | KEY_ROUTES | SESSION_ROUTES


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        (JSONResponse({}), " 200: cleared: Field required"),
        (JSONResponse({"cleared": 1, "more": None}), " 200: more is not declared"),
        (JSONResponse({"cleared": "1"}), " 200: cleared: Input should be a valid integer"),
        (JSONResponse({"detail": "gone"}, 404), " 404, for which it declares no model"),
        (JSONResponse({"detail": 5}, 409), " 409: detail: Input should be a valid string"),
    ],
)
def test_an_answer_that_does_not_fit_is_reported_with_its_route_status_and_field(
    answer_check: AnswerCheck, answer: JSONResponse, problem: str
) -> None:
    app = FastAPI()
    app.add_api_route("/api/dismissals/clear-all", lambda: answer, methods=["POST"], **answers(Cleared, 409))
    TestClient(app).post("/api/dismissals/clear-all")
    assert answer_check.report() == [f"POST /api/dismissals/clear-all answered{problem}"]
    assert answer_check.answered == set()
    answer_check.problems.clear()


def test_a_supported_route_that_lost_its_model_is_reported(answer_check: AnswerCheck) -> None:
    app = FastAPI()
    app.add_api_route("/api/store", lambda: {"state": "ready"})
    TestClient(app).get("/api/store")
    assert answer_check.report() == ["GET /api/store answered 200, for which it declares no model"]
    answer_check.problems.clear()


def test_an_exemption_covers_its_route_alone_and_is_reported_once_it_excuses_nothing() -> None:
    app = FastAPI()
    app.add_api_route("/api/store", lambda: {"state": "ready"})
    app.add_api_route("/api/dismissals/clear-all", lambda: {"cleared": 1}, methods=["POST"], **answers(Cleared))
    names = ["GET /api/store", "POST /api/dismissals/clear-all", "GET /api/people"]
    check = AnswerCheck(names)
    outer = FastAPI.__call__
    with check.watching():
        assert FastAPI.__call__ is not outer
        client = TestClient(app)
        client.post("/api/dismissals/clear-all")
        check.check({"method": "GET", "route": app.routes[-2]}, 200, b"{}")
    assert check.report() == [f"{name} is exempt, and no answer of it needed that" for name in names[1:]]


def ok(client: TestClient, method: str, path: str, **kwargs: Any) -> Any:
    response = client.request(method, path, **kwargs)
    assert response.is_success, (method, path, response.text)
    return response.json()


def finish(client: TestClient, run: dict[str, Any]) -> dict[str, Any]:
    return run_end(lambda: ok(client, "GET", f"/api/merge/{run['run_id']}"))


def test_every_supported_route_answers_and_fits_its_model(
    tmp_path: Path, corpus: Corpus, answer_check: AnswerCheck
) -> None:
    """One pass over every route in one test, so that no route's model goes unchecked however the suite is split."""
    stub = make_stub(corpus)
    stub.smart_results = [B]
    release = threading.Event()
    source = HeldSource(stub.face_source(), release)
    workbench = Workbench(source)
    client = make_client(tmp_path / "app", stub, workbench)
    with source.holding():
        workbench.start()
        ok(client, "POST", "/api/store/cancel", json={})
    assert workbench.wait(10)
    with source.holding():
        ok(client, "POST", "/api/refresh", json={})
    assert workbench.wait(10)
    ok(client, "GET", "/api/status")
    ok(client, "GET", "/api/store")
    ok(client, "PUT", "/api/settings", json={"dry_run": False})

    anchor, *others = [person["id"] for person in ok(client, "GET", "/api/people")["people"]]
    ok(client, "GET", f"/api/people/{anchor}")
    ok(client, "GET", f"/api/people/{anchor}/faces")
    ok(client, "GET", "/api/candidates", params={"anchor": anchor, "cap": 1.0})
    outlier = ok(client, "GET", f"/api/people/{anchor}/outliers")["faces"][0]
    confirmation = {"person_id": anchor, "face_ids": [outlier["id"]]}
    ok(client, "POST", "/api/confirmations", json=confirmation)
    ok(client, "POST", "/api/confirmations/clear", json=confirmation)
    ok(client, "POST", "/api/groups", json={"cap": 0.5})
    ok(client, "POST", "/api/groups/stop", json={})
    wait_for(lambda: ok(client, "GET", "/api/groups/status")["state"] != "running")
    ok(client, "POST", "/api/groups", json={"cap": 0.5})
    wait_for(lambda: ok(client, "GET", "/api/groups/status")["state"] == "done")
    ok(client, "GET", "/api/groups", params={"cap": 0.5})
    pair = {"anchor_id": anchor, "kind": "person", "id": others[0]}
    ok(client, "POST", "/api/dismissals", json=pair)
    ok(client, "POST", "/api/dismissals/clear", json=pair)
    ok(client, "POST", "/api/dismissals/clear-all", json={"anchor_id": anchor})

    reached, go_on = threading.Event(), threading.Event()

    def hold(_call: int, phase: str) -> None:
        if phase == "before":
            reached.set()
            go_on.wait(10)

    stub.merge_hook = hold
    merge = ok(client, "POST", "/api/merge", json={"anchor_id": anchor, "person_ids": others[:1]})
    assert reached.wait(10)
    ok(client, "GET", "/api/merge/current")
    ok(client, "POST", f"/api/merge/{merge['run_id']}/stop", json={})
    go_on.set()
    finish(client, merge)
    finish(client, ok(client, "POST", f"/api/merge/{merge['run_id']}/undo", json={}))
    ok(client, "GET", "/api/merges")

    moved = ok(client, "GET", f"/api/people/{anchor}/faces")["faces"][0]["id"]
    for target in ({"target_id": others[1]}, {"new_person": {"name": "Someone Else"}}, {"unassign": True}):
        move = ok(client, "POST", "/api/face-moves", json={"person_id": anchor, "face_ids": [moved], **target})
        finish(client, move)
        finish(client, ok(client, "POST", f"/api/face-moves/{move['run_id']}/undo", json={}))
    ok(client, "GET", "/api/merges", params={"kind": "face_move"})
    ok(client, "GET", "/api/merges", params={"kind": "face_move_undo"})

    ok(client, "POST", "/api/orientation/scan", json={"source": "duplicates"})
    ok(client, "POST", "/api/orientation/search", json={"prompt": "a sideways photo", "limit": 5})
    ok(client, "POST", "/api/orientation/flags", json={"asset_id": A})
    ok(client, "POST", "/api/orientation/unpair", json={"asset_ids": [A]})
    ok(client, "POST", "/api/orientation/dismiss", json={"asset_ids": [A]})
    again = {"asset_id": A, "answer": "unclear", "edits_fingerprint": edits_fingerprint([])}
    ok(client, "POST", "/api/orientation/correct", json=again)
    ok(client, "POST", "/api/orientation/restore", json={"asset_ids": [A]})
    ok(client, "GET", "/api/orientation/suspects")
    turn = {"asset_id": A, "turn": 90, "edits_fingerprint": edits_fingerprint([])}
    ok(client, "POST", "/api/orientation/turns/bulk", json={"items": [turn]})
    ok(client, "POST", "/api/orientation/turns/remove", json={"asset_ids": [A]})
    ok(client, "POST", "/api/orientation/turns", json=turn)
    ok(client, "GET", "/api/orientation/turns")
    finish(client, ok(client, "POST", "/api/orientation/apply", json={"items": [turn]}))
    ok(client, "GET", "/api/orientation/fixed")
    ok(client, "POST", "/api/orientation/refresh-faces", json={"asset_ids": [A]})
    ok(client, "GET", "/api/orientation/detection")
    finish(client, ok(client, "POST", "/api/orientation/undo", json={"asset_ids": [A]}))
    ok(client, "GET", "/api/orientation/changes")
    assert ok(client, "GET", "/api/decisions")["decisions"]
    document = ok(client, "GET", "/api/export")
    assert document["faces"]
    assert ok(client, "POST", "/api/replay/plan", json={"export": document})["format"] == 1

    service = HeldMachineLearning()
    scans = make_clip_client(tmp_path / "clip", make_clip_stub(), service, admin_api_key=ADMIN)
    ok(scans, "GET", "/api/orientation/schedule")
    ok(scans, "POST", "/api/orientation/clip", json={})
    assert service.reached.wait(10)
    ok(scans, "POST", "/api/orientation/clip/stop", json={})
    service.release.set()
    wait_for(lambda: ok(scans, "GET", "/api/orientation/clip")["state"] != "running")
    ok(scans, "POST", "/api/orientation/schedule/run", json={})

    model = HeldModel()
    rotations = make_rotation_client(tmp_path / "rotation", make_rotation_stub(), model)
    ok(rotations, "POST", "/api/orientation/rotation", json={})
    ok(rotations, "POST", "/api/orientation/rotation/stop", json={})
    model.release.set()
    wait_for(lambda: ok(rotations, "GET", "/api/orientation/rotation")["state"] != "running")

    missed = operations(json.loads(OPENAPI_FILE.read_text())) - answer_check.answered
    assert sorted(missed) == [], "Add a request to this test for each supported route it does not call yet."
