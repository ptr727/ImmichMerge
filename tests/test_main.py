import os
import select
import signal
import sqlite3
import subprocess
import sys
import time
import types
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from support import default_signals, free_port, isolated_environment

from immich_merge import __main__ as entry
from immich_merge.__main__ import build_parser, main
from immich_merge.state import MIGRATIONS, open_state


def test_help_names_program(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])
    assert exit_info.value.code == 0
    assert "usage: immich_merge" in capsys.readouterr().out


def test_unknown_argument_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--bogus"])
    assert exit_info.value.code != 0
    assert "--bogus" in capsys.readouterr().err


def test_parser_has_version() -> None:
    assert build_parser().prog == "immich_merge"


def test_main_runs_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(os, "environ", isolated_environment(os.environ, tmp_path))
    monkeypatch.setenv("IMMICHMERGE_PORT", "9999")
    monkeypatch.setattr(entry, "serve", lambda _app, **kwargs: calls.append(kwargs))  # pyright: ignore[reportUnknownLambdaType]
    assert main([]) == 0
    assert calls[0]["port"] == 9999
    assert (tmp_path / "config" / "state.db").exists()


def test_main_refuses_a_state_db_from_a_newer_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    newer = len(MIGRATIONS) + 1
    database = tmp_path / "config" / "state.db"
    with closing(open_state(database.parent)) as conn, conn:
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (newer,))
    before = database.read_bytes()
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(os, "environ", isolated_environment(os.environ, tmp_path))
    monkeypatch.setenv("IMMICHMERGE_VERSION", "1.2.3")
    monkeypatch.setattr(entry, "serve", lambda _app, **kwargs: calls.append(kwargs))  # pyright: ignore[reportUnknownLambdaType]
    assert main([]) == 1
    assert calls == []
    assert database.read_bytes() == before
    message = capsys.readouterr().err
    assert message.startswith(f"immich_merge: {database} is at schema version {newer}, ")
    assert f"version 1.2.3 reads up to {len(MIGRATIONS)}." in message
    assert "Use a newer image, or restore" in message


def test_main_upgrades_a_state_db_from_an_older_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = tmp_path / "config"
    monkeypatch.setattr("immich_merge.state.MIGRATIONS", MIGRATIONS[:-1])
    open_state(config).close()
    monkeypatch.setattr("immich_merge.state.MIGRATIONS", MIGRATIONS)
    monkeypatch.setattr(os, "environ", isolated_environment(os.environ, tmp_path))
    monkeypatch.setattr(entry, "serve", lambda _app, **_kwargs: None)  # pyright: ignore[reportUnknownLambdaType]
    assert main([]) == 0
    with closing(sqlite3.connect(config / "state.db")) as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == len(MIGRATIONS)


def test_interrupt_propagates_to_the_entry_point(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def interrupt(_app: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "environ", isolated_environment(os.environ, tmp_path))
    monkeypatch.setattr(entry, "serve", interrupt)
    with pytest.raises(KeyboardInterrupt):
        main([])


def test_the_server_records_the_first_signal_it_captures(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI

    from immich_merge import interrupt

    received: list[int] = []
    monkeypatch.setattr(interrupt, "received", received)
    server = entry.RecordingServer(uvicorn.Config(FastAPI()))
    server.handle_exit(signal.SIGINT, None)
    server.handle_exit(signal.SIGTERM, None)
    assert received == [signal.SIGINT]


def test_a_signal_run_inside_the_first_one_does_not_force_the_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI

    from immich_merge import interrupt

    codes = {
        entry.RecordingServer.handle_exit.__code__,
        uvicorn.Server.handle_exit.__code__,
        interrupt.inside_handler.__code__,
    }

    def run(point: int) -> tuple[entry.RecordingServer, list[int], int]:
        """Handle SIGINT, running a SIGTERM handler at the point-th profile event of the handler's frames."""
        server = entry.RecordingServer(uvicorn.Config(FastAPI()))
        received: list[int] = []
        monkeypatch.setattr(interrupt, "received", received)
        events: list[str] = []

        def profile(frame: types.FrameType, event: str, _arg: object) -> None:
            if frame.f_code in codes and len(events) <= point:
                events.append(event)
                if len(events) == point + 1:
                    server.handle_exit(signal.SIGTERM, frame)

        sys.setprofile(profile)
        try:
            server.handle_exit(signal.SIGINT, None)
        finally:
            sys.setprofile(None)
        return server, received, len(events)

    points = run(1_000)[2]
    assert points >= 4
    for point in range(points):
        server, received, _ = run(point)
        assert received == [signal.SIGINT], point
        assert server.should_exit, point
        assert not server.force_exit, point


def read_until(process: subprocess.Popen[str], marker: str, timeout: float) -> str:
    """Read the child's stderr until marker appears, from its descriptor, which communicate goes on reading.

    A later signal waits for the first to be handled. Sent microseconds apart, the two can reach the handlers in either
    order, and the process then takes the later one first.
    """
    assert process.stderr is not None
    descriptor = process.stderr.fileno()
    seen = b""
    deadline = time.monotonic() + timeout
    while marker.encode() not in seen:
        remaining = deadline - time.monotonic()
        assert remaining > 0, seen.decode(errors="replace")
        if select.select([descriptor], [], [], remaining)[0]:
            chunk = os.read(descriptor, 4096)
            assert chunk, seen.decode(errors="replace")
            seen += chunk
    return seen.decode()


@pytest.mark.skipif(sys.platform == "win32", reason="a test cannot send SIGINT or SIGTERM to a process there")
@pytest.mark.parametrize("sent", [(signal.SIGINT,), (signal.SIGTERM,), (signal.SIGINT, signal.SIGTERM)])
def test_a_signal_ends_the_server_by_the_first_signal(sent: tuple[signal.Signals, ...], tmp_path: Path) -> None:
    port = free_port()
    env = {**isolated_environment(os.environ, tmp_path), "IMMICHMERGE_PORT": str(port)}
    process = subprocess.Popen(
        [sys.executable, "-m", "immich_merge"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        preexec_fn=default_signals,
    )
    try:
        deadline = time.monotonic() + 40
        while True:
            assert process.poll() is None, process.communicate()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2):
                    break
            except OSError:
                assert time.monotonic() < deadline, "the server never answered"
                time.sleep(0.2)
        first, *later = sent
        process.send_signal(first)
        shutting_down = read_until(process, "Shutting down", 30) if later else ""
        for number in later:
            process.send_signal(number)
        _, rest = process.communicate(timeout=30)
        errors = shutting_down + rest
        assert process.returncode == -first
        assert f"interrupted by {first.name}" in errors
        assert "Traceback" not in errors
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        if process.stderr is not None:
            process.stderr.close()


def test_main_starts_the_workbench(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    apps: list[FastAPI] = []
    monkeypatch.setattr(os, "environ", isolated_environment(os.environ, tmp_path))
    monkeypatch.setattr(entry, "serve", lambda app, **_kwargs: apps.append(app))  # pyright: ignore[reportUnknownLambdaType]
    started: list[bool] = []
    from immich_merge.workbench import Workbench

    original = Workbench.start
    monkeypatch.setattr(Workbench, "start", lambda self: (started.append(True), original(self))[1])
    assert main([]) == 0
    assert started == [True]
    body = TestClient(apps[0]).get("/api/store").json()
    assert body["state"] == "unconfigured"
