"""`scripts/replay.py`: what it sends to a tool, what it stops at, and what it reads."""

import importlib
import json
import signal
import subprocess
import sys
import threading
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar

import httpx
import pytest
from support import default_signals
from test_replay import (
    ROTATE,
    Pair,
    _check_replayed,
    by_id,
    document,
    linked,
    ok,
    on,
    pair,  # noqa: F401 - the fixture used here
    state_rows,
    uid,
    world,
)

from immich_merge.api_models import API_VERSION

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "replay.py"
SHA1 = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    module = importlib.import_module("replay")
    monkeypatch.setattr(module, "POLL_SECONDS", 0.01)
    return module


@pytest.fixture
def export_file(tmp_path: Path) -> Path:
    path = tmp_path / "export.json"
    path.write_text(json.dumps({"format": 1, "decisions": [{"id": 1}]}), encoding="utf-8")
    return path


def arguments(export: Path, *extra: str) -> list[str]:
    return ["--url", "http://tool.invalid", "--export", str(export), *extra]


def plan(*requests: tuple[str, bool], waiting: int = 0, unmatched: list[Any] | None = None) -> dict[str, Any]:
    return {
        "requests": [{"step": "people", "path": path, "body": {}, "run": run} for path, run in requests],
        "waiting": waiting,
        "unmatched": unmatched or [],
    }


def run_document(**changes: Any) -> dict[str, Any]:
    return {"state": "done", "mode": "live", "outcome": "completed", "error": None, **changes}


MERGE = ("/api/merge", True)
DONE = plan()


class Tool:
    """A tool that answers each route from a list, repeating the last answer, and records what it was sent."""

    def __init__(self, **answers: list[Any]) -> None:
        self.answers: dict[str, list[Any]] = {
            "status": [{"api_version": API_VERSION, "settings": {"dry_run": False}}],
            "store": [{"state": "ready", "error": None}],
            "plan": [plan(MERGE), DONE],
            "write": [{"run_id": "r1"}],
            "run": [run_document()],
            **answers,
        }
        self.sent: list[httpx.Request] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        path = request.url.path
        named = {"/api/status": "status", "/api/store": "store", "/api/replay/plan": "plan"}.get(path)
        if named is None:
            named = "run" if request.method == "GET" else "write"
        queue = self.answers[named]
        found = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(found, BaseException):
            raise found
        return found if isinstance(found, httpx.Response) else httpx.Response(200, json=found)

    def client(self) -> httpx.Client:
        return httpx.Client(base_url="http://tool.invalid", transport=httpx.MockTransport(self.answer))

    def writes(self) -> list[str]:
        return [r.url.path for r in self.sent if r.method != "GET" and r.url.path != "/api/replay/plan"]


def test_a_live_replay_sends_the_plans_until_one_holds_no_request(
    script: ModuleType, export_file: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    last = plan(unmatched=[{"kind": "face", "reason": "no_face", "ids": [["a"], ["b"]]}])
    tool = Tool(plan=[plan(MERGE, ("/api/dismissals", False), waiting=1), last])
    key = tmp_path / "key"
    key.write_text("admin-key\n", encoding="utf-8")
    report = tmp_path / "report.json"

    with tool.client() as client:
        extra = ("--live", "--api-key-file", str(key), "--report", str(report))
        assert script.main(arguments(export_file, *extra), client) == 0

    assert tool.writes() == ["/api/merge", "/api/dismissals"]
    assert {(r.headers["ImmichMerge-Client"], r.headers["x-api-key"]) for r in tool.sent} == {("replay", "admin-key")}
    asked = [json.loads(r.content) for r in tool.sent if r.url.path == "/api/replay/plan"]
    assert asked == [{"export": {"format": 1}}] * 2
    output = capsys.readouterr().out
    assert "plan 1: 2 requests, 1 waiting" in output
    assert "requests sent: 2" in output
    assert "  face  no_face  2" in output
    assert json.loads(report.read_text(encoding="utf-8")) == last["unmatched"]


def test_a_dry_run_sends_only_the_plan_request(
    script: ModuleType, export_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status = {"api_version": API_VERSION, "settings": {"dry_run": True}}
    tool = Tool(status=[status], plan=[plan(MERGE, MERGE)])

    with tool.client() as client:
        assert script.main(arguments(export_file), client) == 0

    assert [r.url.path for r in tool.sent if r.method != "GET"] == ["/api/replay/plan"]
    output = capsys.readouterr().out
    assert "  people  POST /api/merge  2" in output
    assert "dry run: nothing was changed" in output


def test_a_live_replay_stops_before_the_plan_where_dry_run_is_on(
    script: ModuleType, export_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tool = Tool(status=[{"api_version": API_VERSION, "settings": {"dry_run": True}}])

    with tool.client() as client:
        assert script.main(arguments(export_file, "--live"), client) == 1

    assert [r.url.path for r in tool.sent] == ["/api/status"]
    assert "dry run setting is on" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        ({"status": [{"api_version": API_VERSION + 1}]}, f"written for {API_VERSION}"),
        ({"store": [{"state": "error", "error": "no database"}]}, "the face store is error: no database"),
        ({"store": [{"state": "loading", "error": None}]}, "the face store was still loading after 0.05 seconds"),
        ({"plan": [httpx.Response(422, json={"detail": "not an export"})]}, "plan answered 422: not an export"),
        ({"plan": [httpx.Response(500, text="broken")]}, "plan answered 500: broken"),
        ({"plan": [httpx.Response(200, text="<html>")]}, "failed: JSONDecodeError"),
        ({"plan": [httpx.ConnectError("refused")]}, "failed: ConnectError"),
    ],
)
def test_a_replay_that_cannot_start_sends_no_write(
    script: ModuleType, export_file: Path, capsys: pytest.CaptureFixture[str], answers: dict[str, Any], message: str
) -> None:
    tool = Tool(**answers)

    with tool.client() as client:
        assert script.main(arguments(export_file, "--live", "--timeout", "0.05"), client) == 1

    assert tool.writes() == []
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("answers", "sent", "message"),
    [
        ({"write": [httpx.Response(409, json={"detail": "a run is active"})]}, 0, "answered 409: a run is active"),
        ({"write": [httpx.Response(502, text="bad gateway")]}, 1, "bad gateway. The tool may have acted"),
        ({"write": [httpx.ReadTimeout("slow")]}, 1, "ReadTimeout: slow. The tool may have acted"),
        ({"write": [httpx.Response(200, text="<html>")]}, 1, "The tool may have acted"),
        ({"run": [run_document(outcome="partial")]}, 1, "run r1 of /api/merge ended partial"),
        ({"run": [run_document(outcome="failed", error="gone")]}, 1, "ended failed: gone"),
        ({"run": [run_document(mode="dry_run", outcome="simulated")]}, 1, "was a dry run"),
        ({"run": [run_document(state="running")]}, 1, "run r1 was still running after 0.05 seconds"),
        ({"plan": [plan(MERGE)]}, 1, "would not end"),
    ],
)
def test_a_replay_stops_and_says_what_it_had_sent(
    script: ModuleType,
    export_file: Path,
    capsys: pytest.CaptureFixture[str],
    answers: dict[str, Any],
    sent: int,
    message: str,
) -> None:
    tool = Tool(**{"plan": [plan(MERGE, MERGE), DONE], **answers})

    with tool.client() as client:
        assert script.main(arguments(export_file, "--live", "--timeout", "0.05"), client) == 1

    assert tool.writes() == ["/api/merge"]
    captured = capsys.readouterr()
    assert message in captured.err
    assert f"requests sent: {sent}\n" in captured.out


def test_an_interrupt_while_a_request_is_sent_says_the_tool_may_have_acted(
    script: ModuleType, export_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tool = Tool(write=[KeyboardInterrupt()])

    with tool.client() as client, pytest.raises(KeyboardInterrupt):
        script.main(arguments(export_file, "--live"), client)

    captured = capsys.readouterr()
    assert "the tool may have acted on POST /api/merge" in captured.err
    assert "requests sent: 1\n" in captured.out


def test_a_replay_waits_for_the_store_and_for_each_run(script: ModuleType, export_file: Path) -> None:
    tool = Tool(
        store=[{"state": "loading", "error": None}, {"state": "ready", "error": None}],
        run=[run_document(state="running", outcome=None), run_document()],
    )

    with tool.client() as client:
        assert script.main(arguments(export_file, "--live"), client) == 0

    assert [r.url.path for r in tool.sent] == [
        "/api/status",
        "/api/store",
        "/api/store",
        "/api/replay/plan",
        "/api/merge",
        "/api/merge/r1",
        "/api/merge/r1",
        "/api/replay/plan",
    ]


def test_plans_that_never_run_out_stop_at_the_bound(
    script: ModuleType, export_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(script, "MAX_PLANS", 2)
    other = plan(("/api/dismissals", False))
    tool = Tool(plan=[plan(MERGE), other, plan(MERGE)])

    with tool.client() as client:
        assert script.main(arguments(export_file, "--live"), client) == 1

    assert tool.writes() == ["/api/merge", "/api/dismissals"]
    assert "after 2 plans" in capsys.readouterr().err


def test_key_tables_are_read_without_their_empty_keys(script: ModuleType, tmp_path: Path) -> None:
    """A second row of one file may repeat its key."""
    other = "f" * 40
    table = tmp_path / "table.csv"
    table.write_text(f'\ufeff{SHA1.upper()},"a, key"\r\n\r\n{other},\r\n{SHA1},"a, key"\r\n', encoding="utf-8")

    assert script.read_table(table) == {SHA1: "a, key"}


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("sha1,key\n", "line 1 is not"),
        (f"{SHA1}\n", "line 1 is not"),
        (f"{SHA1},a,b\n", "line 1 is not"),
        (f"{SHA1},a\n{SHA1},b\n", "a second key"),
    ],
)
def test_a_table_that_is_not_one_is_refused(
    script: ModuleType,
    export_file: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    content: str,
    message: str,
) -> None:
    table = tmp_path / "table.csv"
    table.write_text(content, encoding="utf-8")
    tool = Tool()

    with tool.client() as client:
        assert script.main(arguments(export_file, "--export-keys", str(table)), client) == 1

    assert tool.sent == []
    assert message in capsys.readouterr().err


def test_the_tables_go_with_the_plan_request_each_alone_or_both(
    script: ModuleType, export_file: Path, tmp_path: Path
) -> None:
    table = tmp_path / "table.csv"
    table.write_text(f"{SHA1},one\n", encoding="utf-8")
    tool = Tool(plan=[DONE])

    with tool.client() as client:
        assert script.main(arguments(export_file, "--import-keys", str(table)), client) == 0

    (asked,) = [json.loads(r.content) for r in tool.sent if r.url.path == "/api/replay/plan"]
    assert asked == {"export": {"format": 1}, "import_keys": {SHA1: "one"}}


@pytest.mark.parametrize("content", ["{", "[]"])
def test_a_file_that_is_no_export_is_refused(script: ModuleType, tmp_path: Path, content: str) -> None:
    export = tmp_path / "export.json"
    export.write_text(content, encoding="utf-8")

    assert script.main(arguments(export)) == 1


def test_help_and_an_unknown_argument() -> None:
    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60)

    assert "--live" in run("--help").stdout
    refused = run("--url", "u", "--export", "e", "--nope")
    assert refused.returncode == 2
    assert "--nope" in refused.stderr


def test_the_script_brings_another_library_to_an_exports_answers(
    script: ModuleType,
    pair: Pair,  # noqa: F811
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    export = tmp_path / "export.json"
    export.write_text(json.dumps(pair.export), encoding="utf-8")
    sent: list[httpx.Request] = []
    pair.client.event_hooks = {"request": [sent.append]}
    before = state_rows(pair.config_dir)

    assert script.main(arguments(export), pair.client) == 0

    assert [r.url.path for r in sent if r.method != "GET"] == ["/api/replay/plan"]
    assert state_rows(pair.config_dir) == before
    assert not [r for r in pair.stub.requests if r.method != "GET"]

    assert script.main(arguments(export, "--live"), pair.client) == 0

    _check_replayed(pair)
    record = ok(pair.client, "GET", "/api/decisions", params={"limit": 1000})["decisions"]
    assert {each["client"] for each in record if each["client"] is not None} == {"replay"}
    capsys.readouterr()
    sent.clear()
    assert script.main(arguments(export, "--live"), pair.client) == 0
    assert [r.url.path for r in sent if r.method != "GET"] == ["/api/replay/plan"]
    assert "requests sent: 0" in capsys.readouterr().out


def test_a_linked_pair_to_be_turned_does_not_stop_the_people_requests(
    script: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lower, higher = by_id("p", "q")
    faces = {"a": ("one", "X", 0), "b": ("two", "Y", 0)}
    client, stub = world(tmp_path, {"X": None, "Y": None}, faces, [lower, higher])
    linked(tmp_path, (lower, higher))
    export = tmp_path / "export.json"
    content = document(
        {"ann": ("Ann", False)},
        {label: (photo, "ann", slot) for label, (photo, _, slot) in faces.items()},
        edits={lower: ROTATE, higher: ROTATE},
    )
    export.write_text(json.dumps(content), encoding="utf-8")
    sent: list[httpx.Request] = []
    client.event_hooks = {"request": [sent.append]}

    assert script.main(arguments(export, "--live"), client) == 0

    assert "/api/merge" in {each.url.path for each in sent}
    assert on(stub, "a") == on(stub, "b")
    assert stub.assets[uid(f"here {lower}")].edits and not stub.assets[uid(f"here {higher}")].edits
    capsys.readouterr()
    sent.clear()
    assert script.main(arguments(export, "--live"), client) == 0
    assert [r.url.path for r in sent if r.method != "GET"] == ["/api/replay/plan"]
    assert "requests sent: 0" in capsys.readouterr().out


class _Running(BaseHTTPRequestHandler):
    """A tool whose one run never ends."""

    ANSWERS: ClassVar[dict[str, Any]] = {
        "/api/status": {"api_version": API_VERSION, "settings": {"dry_run": False}},
        "/api/store": {"state": "ready", "error": None},
        "/api/replay/plan": plan(MERGE),
        "/api/merge": {"run_id": "r1"},
        "/api/merge/r1": run_document(state="running"),
    }

    def do_GET(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = json.dumps(self.ANSWERS[self.path]).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        self.do_GET()

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def running() -> Generator[str]:
    with ThreadingHTTPServer(("127.0.0.1", 0), _Running) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.skipif(sys.platform == "win32", reason="a test cannot send SIGINT or SIGTERM there")
@pytest.mark.parametrize("sent", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_ends_the_wait_and_says_the_run_goes_on(running: str, export_file: Path, sent: signal.Signals) -> None:
    command = [sys.executable, str(SCRIPT), "--url", running, "--export", str(export_file), "--live"]
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, preexec_fn=default_signals
    )
    try:
        assert process.stdout is not None
        while "waiting for run r1" not in (line := process.stdout.readline()):
            assert line, process.communicate(timeout=30)
        process.send_signal(sent)
        output, errors = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)

    assert process.returncode == -sent
    assert f"replay: interrupted by {sent.name}" in errors
    assert "goes on there" in errors
    assert "Traceback" not in errors
    assert "requests sent: 1" in output
