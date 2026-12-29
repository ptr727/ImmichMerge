import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import stub_server
from support import default_signals, free_port

from immich_merge.workbench import Workbench

TESTS = Path(__file__).parent
SCRIPT = TESTS / "stub_server.py"


def fetch(url: str, key: str | None = None) -> tuple[int, bytes, str]:
    request = urllib.request.Request(url, headers={"x-api-key": key} if key else {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read(), response.headers.get("content-type", "")
    except urllib.error.HTTPError as error:
        return error.code, error.read(), error.headers.get("content-type", "")


def post(url: str, key: str, body: object, method: str = "POST") -> tuple[int, bytes]:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method=method,
        headers={"x-api-key": key, "content-type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, response.read()


def run_script(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60, check=False)


def test_help_exits_zero() -> None:
    result = run_script("--help")
    assert result.returncode == 0
    options = ("--host", "--stub-port", "--app-port", "--corpus", "--seed", "--static-dir")
    for option in (*options, "--merge-delay", "--merge-fail-positions", "--live"):
        assert option in result.stdout


def test_unknown_argument_exits_two() -> None:
    result = run_script("--bogus")
    assert result.returncode == 2
    assert "--bogus" in result.stderr


def test_bad_corpus_choice_exits_two() -> None:
    assert run_script("--corpus", "huge").returncode == 2


def start(stub_port: int, app_port: int, tmpdir: Path | None = None) -> subprocess.Popen[str]:
    env = {**os.environ, "TMPDIR": str(tmpdir)} if tmpdir else None
    return subprocess.Popen(
        [sys.executable, str(SCRIPT), "--stub-port", str(stub_port), "--app-port", str(app_port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        preexec_fn=default_signals,
        env=env,
    )


def wait_ready(app_port: int, process: subprocess.Popen[str]) -> dict[str, object]:
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        assert process.poll() is None, process.communicate()
        try:
            status, body, _ = fetch(f"http://127.0.0.1:{app_port}/api/store")
        except OSError:
            time.sleep(0.2)
            continue
        if status == 200 and json.loads(body)["state"] == "ready":
            answer: dict[str, object] = json.loads(body)
            return answer
        time.sleep(0.2)
    raise AssertionError("the app never became ready")


@pytest.mark.skipif(sys.platform == "win32", reason="a test cannot send SIGINT or SIGTERM to a process there")
@pytest.mark.parametrize("sent", [signal.SIGTERM, signal.SIGINT])
def test_smoke_run_serves_both_and_stops_on_a_signal(sent: signal.Signals, tmp_path: Path) -> None:
    stub_port, app_port = free_port(), free_port()
    process = start(stub_port, app_port, tmp_path)
    try:
        status = wait_ready(app_port, process)
        assert status["faces"] == 584
        people = json.loads(fetch(f"http://127.0.0.1:{app_port}/api/people?limit=1")[1])
        face = people["people"][0]["thumbnail_face_id"]
        code_ok, body, content_type = fetch(f"http://127.0.0.1:{app_port}/img/face/{face}")
        assert (code_ok, content_type) == (200, "image/jpeg")
        assert body[:2] == b"\xff\xd8"
        everyone = json.loads(fetch(f"http://127.0.0.1:{app_port}/api/people?limit=500")[1])["people"]
        merge_status, merged = post(
            f"http://127.0.0.1:{stub_port}/api/people/merge",
            stub_server.MAIN_KEY,
            {"ids": [everyone[-1]["id"], everyone[-2]["id"]]},
        )
        assert merge_status == 200
        assert [row["success"] for row in json.loads(merged)] == [True, True]
        refreshed = json.loads(post(f"http://127.0.0.1:{app_port}/api/refresh", "", {})[1])
        assert refreshed["assignment_generation"] == 1
        version = json.loads(fetch(f"http://127.0.0.1:{stub_port}/api/server/version", stub_server.MAIN_KEY)[1])
        assert version["major"] == 4
        assert fetch(f"http://127.0.0.1:{stub_port}/api/server/version")[0] == 401
        assert list(tmp_path.glob("stub-server-*"))
        process.send_signal(sent)
        assert process.wait(timeout=20) == -sent
        assert process.stderr is not None
        errors = process.stderr.read()
        assert f"interrupted by {sent.name}" in errors
        assert "Traceback" not in errors
        assert list(tmp_path.glob("stub-server-*")) == []
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()


def test_build_stub_has_both_keys_and_a_library() -> None:
    stub = stub_server.build_stub("small", 0)
    assert stub.library is not None
    assert set(stub.keys) == {stub_server.MAIN_KEY, stub_server.ADMIN_KEY}
    assert "person.merge" in stub.keys[stub_server.MAIN_KEY].permissions


def occupied_port() -> tuple[socket.socket, int]:
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen()
    return holder, int(holder.getsockname()[1])


def test_a_taken_app_port_exits_nonzero_naming_the_port() -> None:
    holder, taken = occupied_port()
    try:
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--stub-port", str(free_port()), "--app-port", str(taken)],
            capture_output=True,
            text=True,
            timeout=40,
            check=False,
        )
        assert result.returncode == 1
        assert str(taken) in result.stderr
        assert time.monotonic() - started < 30
    finally:
        holder.close()


def test_a_taken_stub_port_exits_nonzero_naming_the_port() -> None:
    holder, taken = occupied_port()
    try:
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--stub-port", str(taken), "--app-port", str(free_port())],
            capture_output=True,
            text=True,
            timeout=40,
            check=False,
        )
        assert result.returncode == 1
        assert str(taken) in result.stderr
    finally:
        holder.close()


def test_host_option_is_parsed_and_defaults_to_loopback() -> None:
    assert stub_server.build_parser().parse_args([]).host == "127.0.0.1"
    assert stub_server.build_parser().parse_args(["--host", "0.0.0.0"]).host == "0.0.0.0"


def test_merge_options_are_parsed() -> None:
    args = stub_server.build_parser().parse_args(["--merge-delay", "0.25", "--merge-fail-positions", "2,5", "--live"])
    assert (args.merge_delay, args.merge_fail_positions, args.live) == (0.25, [2, 5], True)
    defaults = stub_server.build_parser().parse_args([])
    assert (defaults.merge_delay, defaults.merge_fail_positions, defaults.live) == (0.0, [], False)


@pytest.mark.parametrize("value", ["0", "1,-2", "a", "", "1,,2"])
def test_bad_merge_fail_positions_exit_two(value: str) -> None:
    assert run_script("--merge-fail-positions", value).returncode == 2


def test_seed_merge_failures_picks_the_positions_of_the_first_anchors_people() -> None:
    stub = stub_server.build_stub("small", 0)
    workbench = Workbench(stub.face_source())
    workbench.load()
    anchor, seeded = stub_server.seed_merge_failures(stub, workbench, [1, 3], 0.6)
    assert anchor == workbench.people(limit=1).people[0].id
    people = [c.id for c in workbench.search(anchor, 0.6).result.candidates if c.kind == "person"]
    assert seeded == [people[0], people[2]]
    assert stub.merge_fail_ids == set(seeded)
    with pytest.raises(ValueError, match="out of range"):
        stub_server.seed_merge_failures(stub, workbench, [len(people) + 1], 0.6)


def test_an_out_of_range_position_exits_one_naming_the_option() -> None:
    result = run_script("--merge-fail-positions", "9999")
    assert result.returncode == 1
    assert "--merge-fail-positions" in result.stderr


def test_a_live_run_with_seeded_failures_reports_a_partial_merge_over_http() -> None:
    stub_port, app_port = free_port(), free_port()
    process = subprocess.Popen(
        [
            sys.executable,
            str(SCRIPT),
            "--stub-port",
            str(stub_port),
            "--app-port",
            str(app_port),
            "--live",
            "--merge-delay",
            "0.05",
            "--merge-fail-positions",
            "2",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    base = f"http://127.0.0.1:{app_port}"
    try:
        wait_ready(app_port, process)
        anchor = json.loads(fetch(f"{base}/api/people?limit=1")[1])["people"][0]["id"]
        candidates = json.loads(fetch(f"{base}/api/candidates?anchor={anchor}")[1])["candidates"]
        people = [candidate["id"] for candidate in candidates if candidate["kind"] == "person"][:3]
        status, body = post(f"{base}/api/merge", "", {"anchor_id": anchor, "person_ids": people})
        assert status == 202
        run_id = json.loads(body)["run_id"]
        document: dict[str, Any] = {}
        deadline = time.monotonic() + 30
        while document.get("state") != "done" and time.monotonic() < deadline:
            time.sleep(0.1)
            document = json.loads(fetch(f"{base}/api/merge/{run_id}")[1])
        assert document["mode"] == "live"
        assert document["outcome"] == "partial"
        assert [item["id"] for item in document["failed"]] == [people[1]]
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=20) == -signal.SIGTERM
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()
