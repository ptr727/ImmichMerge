"""Builders shared by the tests that run the app against a stub library."""

import io
import signal
import socket
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from PIL import Image
from stub_immich import KeyRecord, Library, StubImmich
from synthetic import Corpus

from immich_merge.api import Dependencies, create_app
from immich_merge.config import Environment, SettingsStore
from immich_merge.immich_client import ImageBytes, ImmichClient
from immich_merge.immich_schema import DatabaseStatus
from immich_merge.state import UNCLAIMED, UserState
from immich_merge.workbench import Workbench

URL = "http://immich-server.example.invalid:2283"
KEY = "user-key"
ALL_PERMISSIONS = ["person.read", "person.merge", "face.read", "face.update", "asset.view", "asset.download"]


def wait_for(
    condition: Callable[[], bool], seconds: float = 10.0, what: str = "the condition", interval: float = 0.01
) -> None:
    """Poll until the condition holds, failing the test, which names `what`, where it does not within `seconds`."""
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, f"{what} did not come true within {seconds:g}s"
        time.sleep(interval)


def run_end(read: Callable[[], dict[str, Any] | None], seconds: float = 30.0, interval: float = 0.02) -> dict[str, Any]:
    """Read a run's state document until it is done; one that never is fails the test with the last document."""
    deadline = time.monotonic() + seconds
    while True:
        document = read()
        assert document is not None
        if document["state"] == "done":
            return document
        assert time.monotonic() < deadline, f"the run did not end within {seconds:g}s: {document}"
        time.sleep(interval)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def default_signals() -> None:
    """Restore the default signals in a child, which an ignored disposition of pytest's own would pass on."""
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.SIG_DFL)


def isolated_environment(base: Mapping[str, str], tmp_path: Path) -> dict[str, str]:
    """A copy of base without the variables that configure the app, with its directories under tmp_path."""
    kept = {
        name: value for name, value in base.items() if not name.startswith(("IMMICH_", "DATABASE_URL", "IMMICHMERGE_"))
    }
    return {
        **kept,
        "IMMICHMERGE_CONFIG_DIR": str(tmp_path / "config"),
        "IMMICHMERGE_CACHE_DIR": str(tmp_path / "cache"),
    }


def library_stub(corpus: Corpus, permissions: list[str] | None = None) -> StubImmich:
    stub = StubImmich(library=Library.from_corpus(corpus))
    stub.keys[KEY] = KeyRecord(ALL_PERMISSIONS if permissions is None else permissions, admin=False)
    return stub


def make_env(tmp_path: Path, **overrides: object) -> Environment:
    values: dict[str, object] = {
        "immich_url": URL,
        "immich_external_url": None,
        "api_key": KEY,
        "admin_api_key": None,
        "database_url": None,
        "config_dir": tmp_path / "cfg",
        "cache_dir": tmp_path / "cache",
        "port": 8080,
        "static_dir": tmp_path / "static",
    }
    values.update(overrides)
    return Environment(**values)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


def make_app(
    tmp_path: Path,
    stub: StubImmich,
    workbench: Workbench | None = None,
    cache_max_bytes: int = 1024**3,
    created: list[ImmichClient] | None = None,
    clock: Callable[[], float] = time.monotonic,
    **env: object,
) -> tuple[TestClient, Workbench]:
    """An app over the stub. A workbench not given is loaded synchronously from the stub's face source."""
    environment = make_env(tmp_path, **env)
    if workbench is None:
        workbench = Workbench(stub.face_source())
        workbench.load()
    transport = stub.transport()

    def factory(url: str, key: str | None) -> ImmichClient:
        client = ImmichClient(url, key, transport=transport)
        if created is not None:
            created.append(client)
        return client

    deps = Dependencies(
        env=environment,
        settings=SettingsStore(environment.config_dir),
        client_factory=factory,
        database_check=lambda _url: DatabaseStatus(reachable=True, schema_ok=True),
        workbench=workbench,
        cache_max_bytes=cache_max_bytes,
        clock=clock,
    )
    return TestClient(create_app(deps)), workbench


def user_state(config_dir: Path) -> UserState:
    """The rows a test reads and writes: those of no resolved owner."""
    return UserState(config_dir, UNCLAIMED)


def answering[T](value: T) -> Callable[..., T]:
    """A stand-in that takes any arguments and answers the same value each time, for a patch or a callback."""

    def answer(*_args: object, **_named: object) -> T:
        return value

    return answer


def assert_timed(document: dict[str, Any]) -> None:
    """A run that ended holds when it started and when it ended, in that order."""
    started, ended = (datetime.fromisoformat(document[name]) for name in ("started_at", "ended_at"))
    assert started <= ended
    assert started.utcoffset() == ended.utcoffset() == timedelta(0)


def asset_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class FakeImages:
    """The Immich image route: each asset's preview bytes, with a failure or a hold to set per asset."""

    def __init__(self, previews: dict[str, bytes]) -> None:
        self.previews = previews
        self.failures: dict[str, Exception] = {}
        self.fetched: list[str] = []
        self.closed = 0
        self.on_fetch: Callable[[str], None] = lambda _asset: None

    def asset_image(self, asset_id: str, size: str, edited: bool = False) -> ImageBytes:
        assert (size, edited) == ("preview", True)
        self.fetched.append(asset_id)
        self.on_fetch(asset_id)
        if asset_id in self.failures:
            raise self.failures[asset_id]
        return ImageBytes(self.previews[asset_id], "image/png")

    def close(self) -> None:
        self.closed += 1


class HandoverGuard:
    """A lock that calls `hand_over` once, right after a release by the thread that made it.

    `ready` says which release that is, the first one unless given.
    """

    def __init__(self, hand_over: Callable[[], None], ready: Callable[[], bool] = lambda: True) -> None:
        self.hand_over = hand_over
        self.ready = ready
        self.lock = threading.Lock()
        self.owner = threading.get_ident()
        self.used = False

    def __enter__(self) -> None:
        self.lock.acquire()

    def __exit__(self, *_error: object) -> None:
        self.lock.release()
        if not self.used and threading.get_ident() == self.owner and self.ready():
            self.used = True
            self.hand_over()
