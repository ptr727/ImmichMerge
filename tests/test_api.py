from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient
from stub_immich import KeyRecord, StubImmich

from immich_merge.api import Dependencies, create_app
from immich_merge.config import Environment, Settings, SettingsStore, write_settings
from immich_merge.immich_client import ImmichClient
from immich_merge.immich_schema import DatabaseStatus


def make_env(tmp_path: Path, **overrides: Any) -> Environment:
    values: dict[str, Any] = {
        "immich_url": "http://immich-server.example.invalid:2283",
        "immich_external_url": None,
        "api_key": "user-key",
        "admin_api_key": None,
        "database_url": "postgresql://example.invalid/db",
        "config_dir": tmp_path / "cfg",
        "cache_dir": tmp_path / "cache",
        "port": 8080,
        "static_dir": tmp_path / "static",
    }
    values.update(overrides)
    return Environment(**values)


def make_client(
    tmp_path: Path,
    user_perms: list[str] | None = None,
    admin_perms: list[str] | None = None,
    settings: Settings | None = None,
    fail: bool = False,
    stub: StubImmich | None = None,
    **env: Any,
) -> TestClient:
    environment = make_env(tmp_path, **env)
    store = SettingsStore(environment.config_dir)
    if settings is not None:
        write_settings(store.path, settings)
    if stub is None:
        stub = StubImmich(unreachable=fail, report_permissions=user_perms is not None or admin_perms is not None)
        stub.keys["user-key"] = KeyRecord(user_perms or [], admin=False)
        stub.keys["admin-key"] = KeyRecord(admin_perms or [])
    transport = stub.transport()

    def factory(url: str, key: str | None) -> ImmichClient:
        return ImmichClient(url, key, transport=transport)

    ok = DatabaseStatus(reachable=True, schema_ok=True, counts={"faces": 1200}, smart_search="not_granted")
    deps = Dependencies(env=environment, settings=store, client_factory=factory, database_check=lambda _url: ok)
    return TestClient(create_app(deps))


def test_healthz_makes_no_external_calls(tmp_path: Path) -> None:
    client = make_client(tmp_path, fail=True)
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_status_shape(tmp_path: Path) -> None:
    body = make_client(tmp_path, ["person.merge"]).get("/api/status").json()
    assert body["immich"]["reachable"] is True
    assert body["immich"]["version"] == "4.0.0"
    assert body["key"] == {"present": True, "permissions": ["person.merge"], "error": None}
    assert body["database"]["counts"] == {"faces": 1200}
    assert body["database"]["smart_search"] == "not_granted"
    assert "user-key" not in str(body)


def test_dry_run_disables_merge(tmp_path: Path) -> None:
    body = make_client(tmp_path, ["person.merge"]).get("/api/status").json()
    assert body["modes"]["merge_enabled"] is False


def test_merge_enabled_when_permitted_and_not_dry_run(tmp_path: Path) -> None:
    body = make_client(tmp_path, ["person.merge"], settings=Settings(dry_run=False)).get("/api/status").json()
    assert body["modes"]["merge_enabled"] is True


def test_key_without_merge_permission(tmp_path: Path) -> None:
    body = make_client(tmp_path, ["person.read"], settings=Settings(dry_run=False)).get("/api/status").json()
    assert body["modes"]["merge_enabled"] is False


def test_admin_key_absent_means_settings_unavailable(tmp_path: Path) -> None:
    body = make_client(tmp_path, ["person.read"]).get("/api/status").json()
    assert body["admin_key"]["present"] is False
    assert body["modes"]["settings_readable"] is False
    assert body["modes"]["settings_writable"] is False


def test_admin_permissions_and_write_gate(tmp_path: Path) -> None:
    perms = ["adminConfig.read", "adminConfig.update"]
    read_write = make_client(tmp_path, [], perms, Settings(allow_immich_config_writes=True), admin_api_key="admin-key")
    modes = read_write.get("/api/status").json()["modes"]
    assert modes == {"merge_enabled": False, "settings_readable": True, "settings_writable": True}
    gated = make_client(tmp_path / "other", [], perms, admin_api_key="admin-key")
    assert gated.get("/api/status").json()["modes"]["settings_writable"] is False


def test_unreachable_immich_is_reported(tmp_path: Path) -> None:
    body = make_client(tmp_path, ["person.merge"], fail=True).get("/api/status").json()
    assert body["immich"]["reachable"] is False
    assert "unreachable" in body["immich"]["error"]
    assert "unreachable" in body["key"]["error"]


def test_missing_permissions_field_reported(tmp_path: Path) -> None:
    body = make_client(tmp_path, None).get("/api/status").json()
    assert body["key"]["permissions"] is None
    assert "did not report" in body["key"]["error"]


def test_missing_url_reported(tmp_path: Path) -> None:
    body = make_client(tmp_path, [], immich_url=None).get("/api/status").json()
    assert body["immich"]["error"] == "IMMICH_URL is not set"


def test_static_serving_with_fallback(tmp_path: Path) -> None:
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("<html>index</html>", encoding="utf-8")
    (static / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    (static / "favicon.txt").write_text("icon", encoding="utf-8")
    client = make_client(tmp_path, [])
    assert client.get("/").text == "<html>index</html>"
    assert client.get("/some/route").text == "<html>index</html>"
    assert client.get("/favicon.txt").text == "icon"
    assert client.get("/assets/app.js").status_code == 200


def test_the_favicon_needs_no_sign_in_and_is_served_as_svg(tmp_path: Path) -> None:
    frontend = Path(__file__).resolve().parent.parent / "frontend"
    assert '<link rel="icon" type="image/svg+xml" href="/icon.svg" />' in (frontend / "index.html").read_text()
    icon = (frontend / "public" / "icon.svg").read_bytes()
    ElementTree.fromstring(icon)
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<html>index</html>", encoding="utf-8")
    (static / "icon.svg").write_bytes(icon)
    client = make_client(tmp_path, [], sign_in=True)
    assert client.get("/api/status").status_code == 401
    answer = client.get("/icon.svg")
    assert (answer.status_code, answer.headers["content-type"], answer.content) == (200, "image/svg+xml", icon)


def test_static_serving_refuses_traversal_outside_static_dir(tmp_path: Path) -> None:
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<html>index</html>", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")
    client = make_client(tmp_path, [])
    response = client.get("/%2e%2e/secret.txt")
    assert response.text == "<html>index</html>"
    assert "secret" not in response.text


@pytest.mark.parametrize(
    "path",
    [
        "/assets/%2e%2e/%2e%2e/secret.txt",
        "/assets/..%2f..%2fsecret.txt",
        "/assets/%2F{secret}",
        "/assets/link.txt",
        "/%2F{secret}",
        "/link.txt",
    ],
)
def test_no_path_leaves_the_static_dir(tmp_path: Path, path: str) -> None:
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("<html>index</html>", encoding="utf-8")
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    (static / "link.txt").symlink_to(secret)
    (static / "assets" / "link.txt").symlink_to(secret)
    response = make_client(tmp_path, []).get(path.format(secret=str(secret).lstrip("/")))
    assert "secret" not in response.text


@pytest.mark.parametrize(
    ("path", "cache_control"),
    [
        ("/", "no-cache"),
        ("/index.html", "no-cache"),
        ("/some/client/path", "no-cache"),
        ("/icon.svg", "no-cache"),
        ("/assets/plain.js", "no-cache"),
        ("/assets/index-d7tCEUNX.js", "public, max-age=31536000, immutable"),
        ("/assets/index-a_-4Bc9Z.js.map", "public, max-age=31536000, immutable"),
    ],
)
def test_static_files_say_how_long_to_keep_them(tmp_path: Path, path: str, cache_control: str) -> None:
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    for name in (
        "index.html",
        "icon.svg",
        "assets/plain.js",
        "assets/index-d7tCEUNX.js",
        "assets/index-a_-4Bc9Z.js.map",
    ):
        (static / name).write_text(name, encoding="utf-8")
    response = make_client(tmp_path, []).get(path)
    assert (response.status_code, response.headers["cache-control"]) == (200, cache_control)


@pytest.mark.parametrize("path", ["/assets", "/assets/", "/assets/index-00000000.js"])
@pytest.mark.parametrize("built", [True, False])
def test_a_missing_asset_is_not_answered_with_the_page(tmp_path: Path, path: str, built: bool) -> None:
    static = tmp_path / "static"
    static.mkdir()
    if built:
        (static / "assets").mkdir()
    (static / "index.html").write_text("<html>index</html>", encoding="utf-8")
    response = make_client(tmp_path, []).get(path)
    assert response.status_code == 404
    assert "immutable" not in response.headers.get("cache-control", "")


@pytest.mark.parametrize(
    ("path", "status", "cache_control"),
    [
        ("/", 200, "no-cache"),
        ("/assets/index-d7tCEUNX.js", 200, "public, max-age=31536000, immutable"),
        ("/assets/index-00000000.js", 404, None),
        ("/healthz-x", 200, "no-cache"),
    ],
)
def test_head_answers_as_get_without_the_body(
    tmp_path: Path, path: str, status: int, cache_control: str | None
) -> None:
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("<html>index</html>", encoding="utf-8")
    (static / "assets" / "index-d7tCEUNX.js").write_text("script", encoding="utf-8")
    client = make_client(tmp_path, [])
    got, head = client.get(path), client.head(path)
    for response in (got, head):
        assert (response.status_code, response.headers.get("cache-control")) == (status, cache_control)
    assert head.headers["content-length"] == got.headers["content-length"]
    assert head.content == b""


@pytest.mark.parametrize(
    ("path", "get_status"),
    [("/api/nothing", 200), ("/img/nothing", 200), ("/api/status", 200), ("/healthz", 200)],
)
def test_head_outside_the_page_is_refused(tmp_path: Path, path: str, get_status: int) -> None:
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<html>index</html>", encoding="utf-8")
    client = make_client(tmp_path, [])
    assert client.get(path).status_code == get_status
    head = client.head(path)
    assert (head.status_code, head.headers["allow"]) == (405, "GET")


@pytest.mark.parametrize("path", ["/healthz", "/api/status"])
def test_no_static_dir_still_serves_api(tmp_path: Path, path: str) -> None:
    assert make_client(tmp_path, []).get(path).status_code == 200


def test_default_dependencies_wiring(tmp_path: Path) -> None:
    from immich_merge.api import default_app_dependencies

    deps = default_app_dependencies(make_env(tmp_path))
    assert deps.settings.path == tmp_path / "cfg" / "settings.json"
