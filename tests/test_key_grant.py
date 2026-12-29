"""Granting the API key its missing permissions through a sign-in of the account that owns it."""

import json
import logging
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient
from stub_immich import KeyRecord, StubAccount, StubImmich
from support import KEY, make_app

from immich_merge.workbench import Workbench

ROUTE = "/api/key/permissions"
OWNER = {"email": "owner@example.invalid", "password": "constructed-owner-password"}
OTHER = {"email": "other@example.invalid", "password": "constructed-other-password"}
HELD = ["user.read", "asset.view", "tag.asset"]
OTHER_ID = "0d0d0d0d-0d0d-4d0d-8d0d-0d0d0d0d0d0d"


@pytest.fixture
def stub() -> StubImmich:
    immich = StubImmich()
    immich.keys[KEY] = KeyRecord(list(HELD), admin=False)
    immich.keys["constructed-other-key"] = KeyRecord(["asset.view"], owner=OTHER_ID)
    immich.accounts[OWNER["email"]] = StubAccount(OWNER["password"], "Constructed Owner", admin=False)
    immich.accounts[OTHER["email"]] = StubAccount(OTHER["password"], "Constructed Other", user_id=OTHER_ID)
    return immich


@pytest.fixture
def client(tmp_path: Path, stub: StubImmich) -> TestClient:
    return make_app(tmp_path, stub, Workbench())[0]


def grant(client: TestClient, *permissions: str, account: dict[str, str] = OWNER) -> httpx2.Response:
    return client.post(ROUTE, json={**account, "permissions": list(permissions)})


def calls(stub: StubImmich) -> list[str]:
    return [f"{each.method} {each.url.path}" for each in stub.requests]


def patches(stub: StubImmich) -> list[list[str]]:
    return [json.loads(each.content)["permissions"] for each in stub.requests if each.method == "PATCH"]


def test_a_grant_adds_to_what_the_key_holds_and_ends_its_session(client: TestClient, stub: StubImmich) -> None:
    answer = grant(client, "person.merge", "asset.view", "job.create", "person.merge")
    expected = [*HELD, "person.merge", "job.create"]
    assert (answer.status_code, answer.json()) == (200, {"permissions": expected})
    assert patches(stub) == [expected]
    key_id = stub.keys[KEY].id
    assert calls(stub) == [
        "GET /api/api-keys/me",
        "POST /api/auth/login",
        "GET /api/api-keys",
        f"PATCH /api/api-keys/{key_id}",
        "GET /api/api-keys/me",
        "POST /api/auth/logout",
    ]
    assert stub.open_sessions == set()


def test_the_people_preferences_permissions_can_be_granted(client: TestClient, stub: StubImmich) -> None:
    answer = grant(client, "userPreference.read", "userPreference.update")
    assert answer.json() == {"permissions": [*HELD, "userPreference.read", "userPreference.update"]}


def test_the_union_is_with_what_the_key_holds_in_the_session(client: TestClient, stub: StubImmich) -> None:
    def edit_in_immich(request: httpx.Request) -> None:
        if request.url.path == "/api/auth/login":
            stub.keys[KEY].permissions.append("face.update")

    stub.before = edit_in_immich
    assert grant(client, "person.merge").status_code == 200
    assert patches(stub) == [[*HELD, "face.update", "person.merge"]]


@pytest.mark.parametrize("held", [["all"], [*HELD, "person.merge"]])
def test_a_key_that_holds_what_was_chosen_is_not_written(client: TestClient, stub: StubImmich, held: list[str]) -> None:
    stub.keys[KEY].permissions = list(held)
    answer = grant(client, "person.merge")
    assert (answer.status_code, answer.json()) == (200, {"permissions": held})
    assert patches(stub) == []
    assert stub.open_sessions == set()


def test_a_key_without_user_read_is_still_matched_to_its_owner(client: TestClient, stub: StubImmich) -> None:
    stub.keys[KEY].permissions = ["asset.view"]
    assert grant(client, "user.read").json() == {"permissions": ["asset.view", "user.read"]}
    assert "GET /api/users/me" not in calls(stub)


@pytest.mark.parametrize(
    "body",
    [
        {**OWNER, "permissions": []},
        {**OWNER, "permissions": ["asset.delete"]},
        {**OWNER, "permissions": ["person.merge", "all"]},
        {**OWNER, "permissions": "person.merge"},
        {**OWNER},
        {**OWNER, "permissions": ["person.merge"], "extra": True},
        {"email": OWNER["email"], "password": [OWNER["password"]], "permissions": ["person.merge"]},
        None,
    ],
)
def test_a_body_that_does_not_fit_sends_nothing_and_does_not_repeat_the_password(
    client: TestClient, stub: StubImmich, body: Any
) -> None:
    answer = client.post(ROUTE, json=body)
    assert answer.status_code == 422
    assert OWNER["password"] not in answer.text
    assert stub.requests == []


def test_a_form_post_from_another_site_sends_nothing(client: TestClient, stub: StubImmich) -> None:
    body = json.dumps({**OWNER, "permissions": ["person.merge"]})
    answer = client.post(ROUTE, content=body, headers={"Content-Type": "text/plain"})
    assert answer.status_code == 422
    assert OWNER["password"] not in answer.text
    assert stub.requests == []


def test_a_wrong_password_is_refused_with_immichs_reason(client: TestClient, stub: StubImmich) -> None:
    answer = grant(client, "person.merge", account={**OWNER, "password": "wrong-password"})
    assert answer.status_code == 401
    assert "Incorrect email or password" in answer.json()["detail"]
    assert patches(stub) == []


def test_another_users_key_is_refused_and_the_owner_is_not_named(client: TestClient, stub: StubImmich) -> None:
    answer = grant(client, "person.merge", account=OTHER)
    assert answer.status_code == 403
    assert "does not own this tool's API key" in answer.json()["detail"]
    assert OWNER["email"] not in answer.text
    assert "Constructed" not in answer.text
    assert patches(stub) == []
    assert stub.open_sessions == set()


def test_no_password_is_sent_while_the_key_cannot_be_read(client: TestClient, stub: StubImmich) -> None:
    stub.report_permissions = False
    assert grant(client, "person.merge").status_code == 502
    stub.report_permissions = True
    stub.fail_routes.add("/api/api-keys/me")
    assert grant(client, "person.merge").status_code == 502
    assert "POST /api/auth/login" not in calls(stub)


def test_no_key_configured_is_refused(tmp_path: Path, stub: StubImmich) -> None:
    client = make_app(tmp_path, stub, Workbench(), api_key=None)[0]
    assert grant(client, "person.merge").json() == {"detail": "No API key is configured"}
    assert stub.requests == []


def test_a_key_list_that_cannot_be_read_changes_nothing_and_logs_out(client: TestClient, stub: StubImmich) -> None:
    stub.fail_routes.add("/api/api-keys")
    answer = grant(client, "person.merge")
    assert answer.status_code == 502
    assert "nothing was changed" in answer.json()["detail"]
    assert patches(stub) == []
    assert stub.open_sessions == set()


def answer_patch(stub: StubImmich, status: int, *, applied: bool) -> None:
    """Answer the key's PATCH with `status`, having made the change where `applied`."""

    def before(request: httpx.Request) -> httpx.Response | None:
        if request.method != "PATCH":
            return None
        if applied:
            stub.keys[KEY].permissions = json.loads(request.content)["permissions"]
        return httpx.Response(status, json={"message": "constructed reason"})

    stub.before = before


@pytest.mark.parametrize(
    ("status", "said"), [(400, "constructed reason"), (500, "does not hold: person.merge"), (200, "accepted")]
)
def test_a_change_that_did_not_take_is_reported_and_the_session_still_ended(
    client: TestClient, stub: StubImmich, status: int, said: str
) -> None:
    answer_patch(stub, status, applied=False)
    answer = grant(client, "person.merge")
    assert answer.status_code == 502
    assert said in answer.json()["detail"]
    assert stub.open_sessions == set()


def test_a_server_error_after_the_change_was_made_is_read_as_made(client: TestClient, stub: StubImmich) -> None:
    answer_patch(stub, 500, applied=True)
    assert grant(client, "person.merge").json() == {"permissions": [*HELD, "person.merge"]}


def test_an_accepted_change_that_cannot_be_read_back_is_unconfirmed(client: TestClient, stub: StubImmich) -> None:
    def lose_the_key_read(request: httpx.Request, _response: httpx.Response) -> None:
        if request.method == "PATCH":
            stub.fail_routes.add("/api/api-keys/me")

    stub.after = lose_the_key_read
    answer = grant(client, "person.merge")
    assert answer.status_code == 502
    assert answer.json()["detail"].startswith("The change was sent to Immich and could not be confirmed: ")


def test_a_failed_logout_does_not_fail_the_grant_and_no_secret_is_logged_or_answered(
    client: TestClient, stub: StubImmich, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    stub.fail_routes.add("/api/auth/logout")
    answers = [
        grant(client, "person.merge"),
        grant(client, "face.update", account=OTHER),
        grant(client, "face.update", account={**OWNER, "password": "wrong-password"}),
    ]
    assert [each.status_code for each in answers] == [200, 403, 401]
    stub.unreachable = True
    answers.append(grant(client, "face.update"))
    said = caplog.text + "".join(f"{each.text}{each.headers}" for each in answers)
    assert "Ending the Immich session of a permission grant failed" in caplog.text
    for secret in (OWNER["password"], OTHER["password"], "wrong-password", *stub.issued_tokens):
        assert secret not in said


def test_with_sign_in_on_the_route_takes_a_sign_in_from_this_site(tmp_path: Path, stub: StubImmich) -> None:
    client = make_app(tmp_path, stub, Workbench(), sign_in=True)[0]
    assert grant(client, "person.merge").status_code == 401
    assert stub.requests == []
    stub.accounts[OWNER["email"]].admin = True
    assert client.post("/api/session", json=OWNER).status_code == 200
    body = {**OWNER, "permissions": ["person.merge"]}
    assert client.post(ROUTE, json=body, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert patches(stub) == []
    assert client.post(ROUTE, json=body, headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200


def test_a_refused_immich_password_leaves_the_sign_in_to_the_tool(tmp_path: Path, stub: StubImmich) -> None:
    client = make_app(tmp_path, stub, Workbench(), sign_in=True)[0]
    stub.accounts[OWNER["email"]].admin = True
    assert client.post("/api/session", json=OWNER).status_code == 200
    refused = grant(client, "person.merge", account={**OWNER, "password": "wrong-password"})
    assert refused.status_code == 401
    assert "set-cookie" not in refused.headers
    assert client.get("/api/session").json()["signed_in"] is True
    assert client.get("/api/status").status_code == 200
