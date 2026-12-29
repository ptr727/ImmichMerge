"""The optional sign-in: who gets to the routes under /api and /img, and how a user signs in and out."""

import asyncio
import logging
import re
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from fastapi import FastAPI
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from stub_immich import KeyRecord, StubAccount, StubImmich
from support import KEY, make_app

from immich_merge.config import load_environment
from immich_merge.immich_client import ImmichClient, ImmichError
from immich_merge.sign_in import COOKIE, KEY_SECONDS, SESSION_PATHS, SESSION_SECONDS
from immich_merge.workbench import Workbench

ADMIN = {"email": "admin@example.invalid", "password": "constructed-admin-password"}
OTHER = {"email": "other@example.invalid", "password": "constructed-other-password"}
ADMIN_SCRIPT_KEY = "constructed-admin-script-key"
USER_SCRIPT_KEY = "constructed-user-script-key"
SIGNED_OUT = {"required": True, "signed_in": False, "name": None}
SIGNED_IN = {"required": True, "signed_in": True, "name": "Constructed Admin"}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def stub() -> StubImmich:
    immich = StubImmich()
    immich.keys[KEY] = KeyRecord(["all"], admin=False)
    immich.keys[ADMIN_SCRIPT_KEY] = KeyRecord(["user.read"], admin=True)
    immich.keys[USER_SCRIPT_KEY] = KeyRecord(["user.read"], admin=False)
    immich.accounts[ADMIN["email"]] = StubAccount(ADMIN["password"], "Constructed Admin")
    immich.accounts[OTHER["email"]] = StubAccount(OTHER["password"], "Constructed Other", admin=False)
    return immich


@pytest.fixture
def clock() -> Clock:
    return Clock()


def build(tmp_path: Path, stub: StubImmich, clock: Clock, *, sign_in: bool = True) -> TestClient:
    client, _workbench = make_app(tmp_path, stub, Workbench(), sign_in=sign_in, clock=clock)
    return client


@pytest.fixture
def client(tmp_path: Path, stub: StubImmich, clock: Clock) -> TestClient:
    return build(tmp_path, stub, clock)


def sign_in(client: TestClient, account: dict[str, str] = ADMIN, **kwargs: Any) -> httpx2.Response:
    return client.post("/api/session", json=account, **kwargs)


def user_reads(stub: StubImmich, key: str) -> int:
    return sum(1 for each in stub.requests if each.url.path == "/api/users/me" and each.headers.get("x-api-key") == key)


@pytest.mark.parametrize(("value", "on"), [("true", True), (" TRUE ", True), ("1", False), ("", False)])
def test_the_setting_is_read_from_the_environment(value: str, on: bool) -> None:
    assert load_environment({"IMMICHMERGE_SIGN_IN": value}).sign_in is on
    assert load_environment({}).sign_in is False


def test_with_the_setting_off_nothing_asks_for_a_sign_in(tmp_path: Path, stub: StubImmich, clock: Clock) -> None:
    client = build(tmp_path, stub, clock, sign_in=False)
    assert client.get("/api/session").json() == {"required": False, "signed_in": False, "name": None}
    assert client.get("/api/status").status_code == 200
    changed = client.put("/api/settings", json={"dry_run": False}, headers={"Sec-Fetch-Site": "cross-site"})
    assert changed.status_code == 200
    refused = sign_in(client)
    assert (refused.status_code, refused.json()) == (409, {"detail": "Sign-in is not turned on"})
    assert stub.issued_tokens == []
    ended = client.post("/api/session/end", json={})
    assert (ended.status_code, ended.json()["required"]) == (200, False)


def test_every_api_and_image_route_but_the_session_ones_refuses_a_request_with_no_credential(
    client: TestClient, stub: StubImmich
) -> None:
    app = client.app
    assert isinstance(app, FastAPI)
    walked: set[str] = set()
    for route in iter_route_contexts(app.routes):
        path = route.path or ""
        if not path.startswith(("/api/", "/img/")) or path in SESSION_PATHS:
            continue
        assert route.methods, f"{path} is not an HTTP route, which the gate does not cover"
        for method in route.methods:
            answer = client.request(method, re.sub(r"\{[^}]+\}", "x", path))
            assert (method, path, answer.status_code) == (method, path, 401)
            walked.add(path)
    assert {"/api/status", "/api/settings", "/api/duplicates", "/img/face/{face_id}"} <= walked
    assert stub.requests == []


def test_a_refused_image_request_is_still_marked_nosniff(client: TestClient) -> None:
    assert client.get("/img/face/x").headers["x-content-type-options"] == "nosniff"


def test_what_is_not_under_api_or_img_stays_open(tmp_path: Path, stub: StubImmich, clock: Clock) -> None:
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("<p>the page</p>")
    (static / "assets" / "app.js").write_text("// the script")
    client = build(tmp_path, stub, clock)
    for path in ("/", "/healthz", "/openapi.json", "/assets/app.js"):
        assert client.get(path).status_code == 200, path


@pytest.mark.parametrize(
    "path",
    [
        "//api/status",
        "/api//status",
        "/API/status",
        "/Api/Status",
        "/api%2Fstatus",
        "/%61pi/status",
        "/api/status/",
        "/api",
        "/api/session/",
        "/api/session%2F..%2Fstatus",
        "/healthz%2F..%2Fapi%2Fstatus",
    ],
)
def test_an_odd_spelling_of_a_path_reaches_no_protected_route(
    tmp_path: Path, stub: StubImmich, clock: Clock, path: str
) -> None:
    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "index.html").write_text("<p>the page</p>")
    client = build(tmp_path, stub, clock)
    answer = client.get(f"http://testserver{path}", follow_redirects=True)
    assert answer.status_code in (401, 404) or answer.text == "<p>the page</p>", answer.text
    assert stub.requests == []


def test_an_admin_signs_in_and_out(client: TestClient, stub: StubImmich) -> None:
    assert client.get("/api/session").json() == SIGNED_OUT
    answer = sign_in(client)
    assert (answer.status_code, answer.json()) == (200, SIGNED_IN)
    cookie = answer.headers["set-cookie"].lower()
    assert cookie.startswith(f"{COOKIE}=")
    for attribute in ("httponly", "samesite=strict", "path=/", f"max-age={SESSION_SECONDS}"):
        assert attribute in cookie
    assert "secure" not in cookie
    assert client.get("/api/session").json() == SIGNED_IN
    assert client.get("/api/status").status_code == 200
    assert client.put("/api/settings", json={"dry_run": False}).status_code == 200

    token = client.cookies[COOKIE]
    ended = client.post("/api/session/end", json={})
    assert (ended.status_code, ended.json()) == (200, SIGNED_OUT)
    assert f'{COOKIE}=""' in ended.headers["set-cookie"]
    assert client.get("/api/status").status_code == 401
    client.cookies.set(COOKIE, token)
    assert client.get("/api/status").status_code == 401


def test_ending_a_session_that_is_not_there_answers_200(client: TestClient) -> None:
    assert client.post("/api/session/end", json={}).status_code == 200
    assert client.post("/api/session/end", content="x", headers={"content-type": "text/plain"}).status_code == 422


def test_a_made_up_cookie_signs_nobody_in(client: TestClient) -> None:
    sign_in(client)
    client.cookies.clear()
    client.cookies.set(COOKIE, "made-up")
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/session").json() == SIGNED_OUT


@pytest.mark.parametrize(("origin", "secure"), [("https://testserver", True), ("http://testserver", False)])
def test_the_cookie_is_secure_where_the_page_came_over_https(client: TestClient, origin: str, secure: bool) -> None:
    answer = sign_in(client, headers={"Origin": origin})
    assert ("secure" in answer.headers["set-cookie"].lower()) is secure


def test_a_sign_in_ends_after_seven_days(client: TestClient, clock: Clock) -> None:
    sign_in(client)
    clock.now += SESSION_SECONDS - 1
    assert client.get("/api/status").status_code == 200
    clock.now += 1
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/session").json() == SIGNED_OUT


def test_a_restart_signs_everyone_out(tmp_path: Path, stub: StubImmich, clock: Clock) -> None:
    first = build(tmp_path, stub, clock)
    sign_in(first)
    second = build(tmp_path, stub, clock)
    second.cookies.set(COOKIE, first.cookies[COOKIE])
    assert second.get("/api/status").status_code == 401


@pytest.mark.parametrize(("account", "status"), [(ADMIN, 200), (OTHER, 403)])
def test_the_immich_session_is_ended_before_the_answer(
    client: TestClient, stub: StubImmich, account: dict[str, str], status: int
) -> None:
    assert sign_in(client, account).status_code == status
    assert len(stub.issued_tokens) == 1
    assert stub.open_sessions == set()
    assert [each.headers.get("x-api-key") for each in stub.requests] == [None, None]


def test_a_user_who_is_no_admin_gets_no_cookie(client: TestClient) -> None:
    answer = sign_in(client, OTHER)
    assert (answer.status_code, answer.json()) == (403, {"detail": "Only an Immich admin can sign in"})
    assert "set-cookie" not in answer.headers


def test_a_failed_immich_logout_does_not_fail_the_sign_in(client: TestClient, stub: StubImmich) -> None:
    stub.fail_routes.add("/api/auth/logout")
    assert sign_in(client).status_code == 200
    assert client.get("/api/status").status_code == 200
    assert [each.url.path for each in stub.requests if each.url.path == "/api/auth/logout"] == ["/api/auth/logout"]


@pytest.mark.parametrize(
    ("password_login", "password", "words"),
    [(True, "wrong", "Incorrect email or password"), (False, ADMIN["password"], "Password login has been disabled")],
)
def test_immichs_refusal_is_passed_on(
    client: TestClient, stub: StubImmich, password_login: bool, password: str, words: str
) -> None:
    stub.password_login = password_login
    answer = sign_in(client, {"email": ADMIN["email"], "password": password})
    assert answer.status_code == 401
    assert words in answer.json()["detail"]
    assert "set-cookie" not in answer.headers


@pytest.mark.parametrize("fault", ["unreachable", "server error"])
def test_an_immich_that_cannot_answer_a_sign_in_is_a_502(client: TestClient, stub: StubImmich, fault: str) -> None:
    if fault == "unreachable":
        stub.unreachable = True
    else:
        stub.fail_routes.add("/api/auth/login")
    assert sign_in(client).status_code == 502


def test_a_sign_in_without_an_immich_url_is_a_502(tmp_path: Path, stub: StubImmich) -> None:
    client, _workbench = make_app(tmp_path, stub, Workbench(), sign_in=True, immich_url=None)
    assert sign_in(client).status_code == 502
    assert client.get("/api/status", headers={"x-api-key": ADMIN_SCRIPT_KEY}).status_code == 502


@pytest.mark.parametrize(
    "request_body",
    [
        {"json": {"password": ADMIN["password"]}},
        {"json": {**ADMIN, "more": ADMIN["password"]}},
        {"json": {"email": ADMIN["email"], "password": [ADMIN["password"]]}},
        {"json": [ADMIN["password"]]},
        {"content": ADMIN["password"], "headers": {"content-type": "text/plain"}},
        {"content": f'{{"password": "{ADMIN["password"]}"', "headers": {"content-type": "application/json"}},
        {
            "content": f'{{"email": "a", "password": "{ADMIN["password"]}\\ud800"}}',
            "headers": {"content-type": "application/json"},
        },
    ],
)
def test_a_body_that_does_not_fit_is_refused_without_repeating_it(
    client: TestClient, stub: StubImmich, request_body: dict[str, Any]
) -> None:
    answer = client.post("/api/session", **request_body)
    assert answer.status_code == 422
    assert ADMIN["password"] not in answer.text
    assert stub.requests == []


@pytest.mark.parametrize("change", [{"email": "admin"}, {"password": ""}])
def test_credentials_immich_calls_malformed_are_a_422(client: TestClient, change: dict[str, str]) -> None:
    answer = sign_in(client, {**ADMIN, **change})
    assert answer.status_code == 422
    assert answer.json() == {"detail": "Signing in takes an email address and a password"}


def test_no_answer_or_log_holds_the_password_or_a_token(
    client: TestClient, stub: StubImmich, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    stub.fail_routes.add("/api/auth/logout")
    answers = [sign_in(client), sign_in(client, OTHER), sign_in(client, {**ADMIN, "password": "wrong-password"})]
    stub.fail_routes.add("/api/auth/login")
    answers.append(sign_in(client))
    stub.unreachable = True
    answers.append(sign_in(client))
    said = caplog.text + "".join(f"{each.text}{each.headers}" for each in answers)
    assert "Ending the Immich session of a sign-in failed" in caplog.text
    assert len(stub.issued_tokens) == 2
    for secret in (ADMIN["password"], OTHER["password"], "wrong-password", *stub.issued_tokens):
        assert secret not in said


@pytest.mark.parametrize(
    ("headers", "allowed"),
    [
        ({}, True),
        ({"Sec-Fetch-Site": "same-origin"}, True),
        ({"Sec-Fetch-Site": "none"}, True),
        ({"Sec-Fetch-Site": "same-site"}, False),
        ({"Sec-Fetch-Site": "cross-site"}, False),
        ({"Sec-Fetch-Site": "same-origin", "Origin": "http://elsewhere.example.invalid"}, True),
        ({"Sec-Fetch-Site": "cross-site", "Origin": "http://testserver"}, False),
        ({"Origin": "http://testserver"}, True),
        ({"Origin": "https://testserver"}, True),
        ({"Origin": "http://testserver:9000"}, False),
        ({"Origin": "http://elsewhere.example.invalid"}, False),
        ({"Origin": "null"}, False),
    ],
)
def test_a_change_made_with_the_cookie_must_come_from_the_tools_own_page(
    client: TestClient, stub: StubImmich, headers: dict[str, str], allowed: bool
) -> None:
    expected = 200 if allowed else 403
    assert sign_in(client, headers=headers).status_code == expected
    assert bool(stub.requests) is allowed
    client.cookies.clear()
    assert sign_in(client).status_code == 200
    assert client.put("/api/settings", json={"dry_run": False}, headers=headers).status_code == expected
    assert client.get("/api/status", headers=headers).status_code == 200
    assert client.post("/api/session/end", json={}, headers=headers).status_code == expected
    assert client.get("/api/status").status_code == (401 if allowed else 200)


def test_an_admins_api_key_lets_a_script_in(client: TestClient) -> None:
    headers = {"x-api-key": ADMIN_SCRIPT_KEY}
    assert client.get("/api/status", headers=headers).status_code == 200
    changed = client.put("/api/settings", json={"dry_run": False}, headers={**headers, "Sec-Fetch-Site": "cross-site"})
    assert changed.status_code == 200
    assert client.get("/api/session", headers=headers).json() == SIGNED_OUT


@pytest.mark.parametrize(
    ("key", "status"),
    [(USER_SCRIPT_KEY, 403), ("not-a-key", 401), ("", 401), (b"caf\xe9", 401)],
)
def test_any_other_api_key_is_refused(client: TestClient, key: str | bytes, status: int) -> None:
    answer = client.get("/api/status", headers=[(b"x-api-key", key.encode() if isinstance(key, str) else key)])
    assert answer.status_code == status
    assert answer.json()["detail"]


@pytest.mark.parametrize(("fault", "status"), [(403, 403), (500, 502), (None, 502)])
def test_an_api_key_whose_user_cannot_be_read_is_refused(
    client: TestClient, stub: StubImmich, fault: int | None, status: int
) -> None:
    if fault is None:
        stub.unreachable = True
    else:
        stub.fail_routes.add("/api/users/me")
        stub.fail_status = fault
    assert client.get("/api/status", headers={"x-api-key": ADMIN_SCRIPT_KEY}).status_code == status


def test_an_accepted_key_is_not_asked_about_for_a_minute(client: TestClient, stub: StubImmich, clock: Clock) -> None:
    headers = {"x-api-key": ADMIN_SCRIPT_KEY}
    assert client.get("/api/store", headers=headers).status_code == 200
    stub.keys[ADMIN_SCRIPT_KEY].admin = False
    clock.now += KEY_SECONDS - 1
    assert client.get("/api/store", headers=headers).status_code == 200
    assert user_reads(stub, ADMIN_SCRIPT_KEY) == 1
    clock.now += 1
    assert client.get("/api/store", headers=headers).status_code == 403
    assert user_reads(stub, ADMIN_SCRIPT_KEY) == 2


def test_a_refused_key_is_asked_about_every_time(client: TestClient, stub: StubImmich) -> None:
    headers = {"x-api-key": USER_SCRIPT_KEY}
    assert client.get("/api/store", headers=headers).status_code == 403
    stub.keys[USER_SCRIPT_KEY].admin = True
    assert client.get("/api/store", headers=headers).status_code == 200
    assert user_reads(stub, USER_SCRIPT_KEY) == 2


def test_a_key_is_checked_off_the_event_loop(client: TestClient, stub: StubImmich) -> None:
    on_loop: list[bool] = []

    def watch(_request: httpx.Request) -> None:
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)

    stub.before = watch
    assert client.get("/api/store", headers={"x-api-key": ADMIN_SCRIPT_KEY}).status_code == 200
    assert on_loop == [False]


def test_the_client_signs_in_and_out_as_immich_expects(stub: StubImmich) -> None:
    client = ImmichClient("http://immich-server.example.invalid:2283", None, transport=stub.transport())
    login = client.login(ADMIN["email"], ADMIN["password"])
    assert (login.name, login.is_admin) == ("Constructed Admin", True)
    assert login.token not in repr(login)
    client.logout(login.token)
    assert stub.requests[-1].headers["authorization"] == f"Bearer {login.token}"
    assert stub.open_sessions == set()
    with pytest.raises(ImmichError) as refused:
        client.logout(login.token)
    assert login.token not in str(refused.value)


def test_the_client_sends_a_sign_in_once(stub: StubImmich) -> None:
    sent: list[str] = []

    def drop(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        raise httpx.RemoteProtocolError("dropped", request=request)

    client = ImmichClient("http://immich-server.example.invalid:2283", None, transport=httpx.MockTransport(drop))
    with pytest.raises(ImmichError) as failed:
        client.login(ADMIN["email"], ADMIN["password"])
    assert sent == ["/api/auth/login"]
    assert ADMIN["password"] not in str(failed.value)


@pytest.mark.parametrize("answer", [httpx.Response(201, text="nope"), httpx.Response(201, json={"isAdmin": True})])
def test_the_client_refuses_a_sign_in_answer_with_no_token(answer: httpx.Response) -> None:
    client = ImmichClient(
        "http://immich-server.example.invalid:2283", None, transport=httpx.MockTransport(lambda _request: answer)
    )
    with pytest.raises(ImmichError):
        client.login(ADMIN["email"], ADMIN["password"])
