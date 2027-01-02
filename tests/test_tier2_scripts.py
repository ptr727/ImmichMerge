import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any, cast

import httpx
import numpy as np
import psycopg
import pytest
import replay
import tier2
import tier2_corpus
import tier2_support
from PIL import Image, ImageOps
from support import answering, default_signals, wait_for

Connect = Callable[[], psycopg.Connection[Any]]
ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="a test cannot send SIGINT or SIGTERM there")

CORPUS_DRIVER = """
import hashlib, sys, time
from pathlib import Path
sys.path.insert(0, {scripts!r})
import tier2_corpus
from immich_merge import interrupt

content = b"file bytes"
pinned = ("https://example.invalid/a.onnx", hashlib.sha256(content).hexdigest())
tier2_corpus._download = lambda _url: content
directory = Path(sys.argv[1])

def block(_self, _target):
    print("ready", flush=True)
    for _ in range(1200):
        time.sleep(0.05)

Path.replace = block
entry = lambda: (tier2_corpus.fetch_verified(*pinned, directory / "a", "a"), 0)[1]
sys.exit(interrupt.run_interruptible(entry, "fetch"))
"""

TIER2_DRIVER = """
import signal, sys, time
from pathlib import Path
sys.path.insert(0, {scripts!r})
import tier2, tier2_corpus
from immich_merge import interrupt

marker = Path(sys.argv[1])

def block(seconds):
    print("ready", flush=True)
    for _ in range(int(seconds * 20)):
        time.sleep(0.05)

def up(_self):
    {up}

def down(_self):
    {down}

tier2.Stack.up = up
tier2.Stack.down = down
tier2_corpus.load_manifest = lambda *_args: tier2_corpus.Corpus({{}}, ())
tier2_corpus.photo_files = lambda *_args: {{}}
version = next(iter(tier2.load_versions()))
entry = lambda: tier2.main(["--min-faces", "1", "--version", version])
sys.exit(interrupt.run_interruptible(entry, "tier2", (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)))
"""
SIGNAL_IN_RUN = TIER2_DRIVER.format(scripts=str(SCRIPTS), up="block(60)", down='marker.write_text("down")')
SIGNAL_IN_TEARDOWN = TIER2_DRIVER.format(
    scripts=str(SCRIPTS), up='raise tier2.HarnessError("stopped early")', down="block(1.5)"
)


def signal_driver(code: str, argument: Path, sent: signal.Signals) -> tuple[int, str, str]:
    """Run the driver with default signal dispositions, wait for it to say ready, signal it, and return its end.

    The drivers sleep in short steps after `ready`. Python only notes a signal that lands just before a sleep starts,
    so one long sleep would run on past the timeout here.
    """
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(argument)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        preexec_fn=default_signals,
    )
    try:
        assert process.stdout is not None
        seen: list[str] = []
        while (line := process.stdout.readline().strip()) != "ready":
            assert line or process.poll() is None, (seen, process.communicate())
            seen.append(line)
        process.send_signal(sent)
        output, errors = process.communicate(timeout=30)
        return process.returncode, errors, "\n".join(seen) + "\n" + output
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


@pytest.mark.parametrize("sent", [signal.SIGINT, signal.SIGTERM])
def test_a_fetch_leaves_no_partial_file_when_signalled(sent: signal.Signals, tmp_path: Path) -> None:
    status, errors, _ = signal_driver(CORPUS_DRIVER.format(scripts=str(SCRIPTS)), tmp_path, sent)
    assert status == -sent
    assert f"fetch: interrupted by {sent.name}" in errors
    assert "Traceback" not in errors
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("sent", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_tier2_tears_the_stack_down_when_signalled(sent: signal.Signals, tmp_path: Path) -> None:
    marker = tmp_path / "down"
    status, errors, _ = signal_driver(SIGNAL_IN_RUN, marker, sent)
    assert status == -sent
    assert f"tier2: interrupted by {sent.name}" in errors
    assert "Traceback" not in errors
    assert marker.read_text() == "down"


@pytest.mark.parametrize("sent", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_in_teardown_keeps_the_finished_run_in_the_summary(sent: signal.Signals, tmp_path: Path) -> None:
    status, errors, output = signal_driver(SIGNAL_IN_TEARDOWN, tmp_path / "unused", sent)
    assert status == -sent
    assert "Traceback" not in errors
    assert "FAIL" in output
    assert "stopped early" in output


def test_a_signal_during_teardown_is_held_and_raised_afterwards(monkeypatch: pytest.MonkeyPatch) -> None:
    from immich_merge import interrupt

    monkeypatch.setattr(interrupt, "received", [])
    finished: list[bool] = []
    with pytest.raises(KeyboardInterrupt), tier2_support.signal_guard():
        os.kill(os.getpid(), signal.SIGTERM)
        finished.append(True)
    assert finished == [True]
    assert interrupt.received == [signal.SIGTERM]


def test_a_signal_already_recorded_is_not_raised_again(monkeypatch: pytest.MonkeyPatch) -> None:
    from immich_merge import interrupt

    monkeypatch.setattr(interrupt, "received", [signal.SIGINT])
    with tier2_support.signal_guard():
        os.kill(os.getpid(), signal.SIGTERM)
    assert interrupt.received == [signal.SIGINT]


STOPPABLE_CHILD = """
import os, signal, subprocess, sys, time
from pathlib import Path

folder, mode = Path(sys.argv[1]), sys.argv[2]
signal.signal(signal.SIGINT, signal.SIG_IGN if mode == "ignore" else signal.default_int_handler)
grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
(folder / "pids").write_text(f"{os.getpid()} {grandchild.pid}")
try:
    if mode == "interrupt":
        os.kill(os.getppid(), signal.SIGINT)
    time.sleep(60)
finally:
    if mode == "signal-in-cleanup":
        os.kill(os.getppid(), signal.SIGTERM)
        time.sleep(0.5)
    grandchild.kill()
    grandchild.wait()
    (folder / "cleaned").write_text("cleaned")
"""


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def run_stoppable_child(folder: Path, mode: str, timeout: float = 3, grace: float = 10) -> None:
    command = [sys.executable, "-c", STOPPABLE_CHILD, str(folder), mode]
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        tier2.run_child(command, cwd=folder, env=dict(os.environ), timeout=timeout, grace=grace)
    finally:
        signal.signal(signal.SIGINT, previous)


def assert_none_survive(folder: Path) -> None:
    pids = [int(pid) for pid in (folder / "pids").read_text().split()]
    # An orphan stays visible until init reaps it.
    for _ in range(100):
        if not any(alive(pid) for pid in pids):
            break
        time.sleep(0.05)
    assert [pid for pid in pids if alive(pid)] == []


@pytest.mark.parametrize(
    ("mode", "timeout", "raised"),
    [("sleep", 3, subprocess.TimeoutExpired), ("interrupt", 30, KeyboardInterrupt)],
)
def test_a_stopped_child_cleans_up_and_leaves_nothing(
    mode: str, timeout: float, raised: type[BaseException], tmp_path: Path
) -> None:
    with pytest.raises(raised):
        run_stoppable_child(tmp_path, mode, timeout=timeout)
    assert (tmp_path / "cleaned").exists()
    assert_none_survive(tmp_path)


def test_a_child_that_ignores_sigint_is_killed_with_its_grandchild(tmp_path: Path) -> None:
    with pytest.raises(subprocess.TimeoutExpired):
        run_stoppable_child(tmp_path, "ignore", grace=0.5)
    assert not (tmp_path / "cleaned").exists()
    assert_none_survive(tmp_path)


def test_a_signal_during_the_cleanup_of_a_child_is_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from immich_merge import interrupt

    monkeypatch.setattr(interrupt, "received", [])
    with pytest.raises(KeyboardInterrupt):
        run_stoppable_child(tmp_path, "signal-in-cleanup")
    assert interrupt.received == [signal.SIGTERM]
    assert (tmp_path / "cleaned").exists()
    assert_none_survive(tmp_path)


STAND_IN_TOOL = """
import os, signal, sys, time
from pathlib import Path

folder, mode = Path(sys.argv[1]), sys.argv[2]

def stop(*_):
    if mode == "stopping":
        os.kill(os.getppid(), signal.SIGINT)
        time.sleep(0.5)
        (folder / "cleaned").write_text("cleaned")
    sys.exit(0)

signal.signal(signal.SIGTERM, stop)
(folder / "ready").write_text("ready")
time.sleep(30)
"""


@pytest.mark.parametrize("mode", ["starting", "stopping"])
def test_a_signal_while_the_tool_starts_or_stops_leaves_none_behind(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from immich_merge import interrupt

    monkeypatch.setattr(interrupt, "received", [])
    popen = subprocess.Popen
    started: list[subprocess.Popen[bytes]] = []

    def launch(_command: list[str], **options: Any) -> subprocess.Popen[bytes]:
        command = [sys.executable, "-c", STAND_IN_TOOL, str(tmp_path), mode]
        process = cast("subprocess.Popen[bytes]", popen(command, **options))
        started.append(process)
        if mode == "starting":
            os.kill(os.getpid(), signal.SIGINT)
        return process

    def ready(_what: str, _condition: Callable[[], bool]) -> None:
        wait_for((tmp_path / "ready").exists, 10, "the stand-in tool", 0.05)

    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(tier2_support, "settled", ready)
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt), tier2_support.running_tool("url", "key", "database", tmp_path):
            pass
        assert [process.poll() is not None for process in started] == [True]
        assert (tmp_path / "cleaned").exists() == (mode == "stopping")
    finally:
        signal.signal(signal.SIGINT, previous)
        for process in started:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)


def queue(name: str, **counts: int) -> dict[str, object]:
    return {"name": name, "statistics": {"active": 0, "waiting": 0, "delayed": 0, "failed": 0, **counts}}


def test_prepare_config_leaves_clip_on_and_turns_the_slow_jobs_off() -> None:
    config = {
        "machineLearning": {
            "facialRecognition": {"maxDistance": 0.5, "minFaces": 3},
            "clip": {"enabled": True},
            "ocr": {"enabled": True},
            "duplicateDetection": {"enabled": True},
        }
    }
    updated = tier2.prepare_config(config, 1)["machineLearning"]
    assert updated["clip"] == {"enabled": True}
    assert updated["ocr"] == {"enabled": False}
    assert updated["duplicateDetection"] == {"enabled": False}
    assert updated["facialRecognition"] == {"maxDistance": tier2.MAX_DISTANCE, "minFaces": 1}
    assert config["machineLearning"]["ocr"] == {"enabled": True}


def test_a_waiting_or_delayed_smart_search_job_keeps_the_drain_busy() -> None:
    assert tier2.queue_load([queue("smartSearch"), queue("faceDetection")]) == 0
    assert tier2.queue_load([queue("smartSearch", waiting=2), queue("faceDetection")]) == 2
    assert tier2.queue_load([queue("smartSearch", delayed=1), queue("faceDetection", delayed=3)]) == 4
    assert tier2.queue_load([queue("backgroundTask", delayed=5), queue("smartSearch", active=1)]) == 1


def test_a_queue_answer_of_an_unknown_shape_fails_the_check() -> None:
    with pytest.raises(tier2.CheckFailed):
        tier2.queue_load([{"name": "smartSearch"}])
    with pytest.raises(tier2.CheckFailed):
        tier2.queue_load([])
    with pytest.raises(tier2.CheckFailed):
        tier2.queue_load([{"name": "smartSearch", "statistics": {"active": 0, "waiting": 0, "delayed": 0}}])
    with pytest.raises(tier2.CheckFailed):
        tier2.queue_load(
            [{"name": "smartSearch", "statistics": {"active": 0, "waiting": 0, "delayed": 0, "failed": None}}]
        )
    with pytest.raises(tier2.CheckFailed):
        tier2.queue_load([{"statistics": queue("smartSearch")["statistics"]}])


@pytest.mark.parametrize("name", ["smartSearch", "faceDetection", "facialRecognition", "metadataExtraction"])
def test_a_failed_job_in_any_queue_fails_the_drain_check_at_once(name: str) -> None:
    with pytest.raises(tier2.CheckFailed, match=f"'{name}': 2"):
        tier2.queue_load([queue("backgroundTask"), queue(name, failed=2)])


class FakeStack:
    def __init__(self, counts: tuple[int, int, int], busy: int = 0) -> None:
        self.counts = counts
        self.busy = busy

    def get(self, _path: str) -> list[dict[str, object]]:
        return [queue("smartSearch", active=self.busy)]

    @contextlib.contextmanager
    def connect(self) -> Generator[FakeStack]:
        yield self

    def cursor(self) -> FakeStack:
        return self

    def __enter__(self) -> FakeStack:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, sql: str) -> None:
        self.last = sql

    def fetchone(self) -> tuple[int]:
        detected, faces, embedded = self.counts
        if "asset_job_status" in self.last:
            return (detected,)
        return (faces,) if "asset_face" in self.last else (embedded,)


def test_the_drain_passes_once_idle_queues_hold_complete_counts() -> None:
    stack = FakeStack((3, 5, 3))
    drain = tier2.Drain(cast("tier2.Immich", stack), cast("Connect", stack.connect), 3)
    assert [drain() for _ in range(tier2.IDLE_POLLS + 1)] == [False] * tier2.IDLE_POLLS + [True]


def test_idle_queues_with_a_short_count_fail_the_drain_once_it_stalls() -> None:
    stack = FakeStack((3, 5, 2))
    drain = tier2.Drain(cast("tier2.Immich", stack), cast("Connect", stack.connect), 3)
    for _ in range(tier2.STALLED_POLLS):
        assert not drain()
    with pytest.raises(tier2.CheckFailed, match="only 3 of 3 assets are recognized and 2 are embedded"):
        drain()


def test_a_busy_queue_never_counts_as_stalled() -> None:
    stack = FakeStack((3, 5, 2), busy=1)
    drain = tier2.Drain(cast("tier2.Immich", stack), cast("Connect", stack.connect), 3)
    for _ in range(tier2.STALLED_POLLS * 2):
        assert not drain()


@pytest.mark.parametrize("body", ['"pong"', "pong"])
def test_the_machine_learning_wait_holds_once_the_service_answers_pong(body: str) -> None:
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, text=body)

    assert tier2.ml_ready("http://ml.example.invalid:3003", httpx.MockTransport(answer))
    assert seen == ["/ping"]


@pytest.mark.parametrize(
    ("answered", "reason"),
    [(httpx.Response(200, text="nope"), "HTTP 200 to its ping"), (None, "unreachable: ConnectError")],
)
def test_the_machine_learning_wait_names_why_it_does_not_hold(answered: httpx.Response | None, reason: str) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if answered is None:
            raise httpx.ConnectError("refused", request=request)
        return answered

    with pytest.raises(tier2.MachineLearningNotReady, match=reason):
        tier2.ml_ready("http://ml.example.invalid:3003", httpx.MockTransport(answer))


def test_a_machine_learning_wait_that_times_out_names_the_services_reason() -> None:
    calls: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if len(calls) == 1:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(503, text="")

    transport = httpx.MockTransport(answer)
    with pytest.raises(tier2.HarnessError, match=r"timed out.*answered HTTP 503 to its ping"):
        tier2.wait_until("the service", lambda: tier2.ml_ready("http://ml.example.invalid:3003", transport), 0.05, 0.01)
    assert len(calls) >= 2


def test_each_exif_photo_is_stored_turned_and_reads_upright_by_its_orientation(tmp_path: Path) -> None:
    corpus = tier2_corpus.load_manifest()
    orientations = {image.key: image.exif_orientation for image in corpus.images if image.exif_orientation}
    assert sorted(orientations.values()) == [3, 6, 8]
    upright = Image.new("L", (160, 240), 0)
    upright.paste(255, (0, 0, 80, 60))
    source = tmp_path / "upright.png"
    upright.save(source)
    written = tier2.store_exif_photos(corpus, dict.fromkeys(orientations, source), tmp_path)
    assert set(written) == set(orientations)
    for key, path in written.items():
        with Image.open(path) as stored:
            assert stored.getexif()[0x0112] == orientations[key]
            assert np.asarray(stored)[10, 10] < 128
            shown = np.asarray(ImageOps.exif_transpose(stored))
        assert shown.shape == (240, 160)
        corners = [bool(shown[y, x] > 128) for x, y in ((20, 20), (140, 20), (20, 220), (140, 220))]
        assert corners == [True, False, False, False]


class FakeFaces(FakeStack):
    """Answers the face query with a person's faces, and records each write."""

    def __init__(self, faces: list[str]) -> None:
        super().__init__((0, 0, 0))
        self.faces = faces
        self.writes: list[tuple[str, object]] = []

    def execute(self, sql: str, params: tuple[object, ...] = ()) -> None:
        self.last, self.params = sql, params

    def fetchall(self) -> list[tuple[str]]:
        return [(face,) for face in self.faces]

    def post(self, path: str, body: object) -> dict[str, str]:
        self.writes.append((path, body))
        return {"id": "new-person"}

    def put(self, path: str, body: object) -> None:
        self.writes.append((path, body))


def split_library() -> tier2.Library:
    """Two identities, where `b` has the named person holding the most portrait faces."""
    library = tier2.Library(tier2.VersionSpec("", "", "", "", ""), 3, "", "", "")
    library.assets = {"a1": "asset-a1", "b1": "asset-b1", "b2": "asset-b2", "group": "asset-group"}
    library.portraits = {"a1": "a", "b1": "b", "b2": "b"}
    library.identities = {"a": {"person_id": "person-a", "faces": 1}, "b": {"person_id": "person-b", "faces": 5}}
    return library


def test_half_the_portrait_faces_of_the_largest_identity_move_to_a_new_person() -> None:
    immich = FakeFaces(["f1", "f2", "f3", "f4", "f5"])
    library = split_library()
    tier2.split_identity(cast("Connect", immich.connect), cast("tier2.Immich", immich), library)
    assert immich.params == ("person-b", ["asset-b1", "asset-b2"])
    assert immich.writes == [
        ("/api/people", {}),
        ("/api/faces/new-person", {"id": "f1"}),
        ("/api/faces/new-person", {"id": "f2"}),
    ]
    assert library.identities["b"] == {"person_id": "person-b", "faces": 3}


def test_a_library_with_no_identity_to_split_fails_before_any_write() -> None:
    immich = FakeFaces(["f1"])
    with pytest.raises(tier2.HarnessError, match="none can be split"):
        tier2.split_identity(cast("Connect", immich.connect), cast("tier2.Immich", immich), split_library())
    assert immich.writes == []


def test_a_retagged_file_has_the_same_picture_and_tag_and_another_checksum(tmp_path: Path) -> None:
    exif = Image.Exif()
    exif[0x0112] = 6
    source = tmp_path / "turned.jpg"
    Image.linear_gradient("L").save(source, "JPEG", exif=exif)
    content = source.read_bytes()
    retagged = tier2.retagged(content)
    assert retagged != content
    other = tmp_path / "retagged.jpg"
    other.write_bytes(retagged)
    with Image.open(source) as first, Image.open(other) as second:
        assert second.getexif()[0x0112] == 6
        assert second.info["comment"] == b"tier2 replay"
        assert np.array_equal(np.asarray(first), np.asarray(second))
    with pytest.raises(tier2.HarnessError, match="only a JPEG"):
        tier2.retagged(b"\x89PNG")


def test_the_second_library_retags_the_chosen_files_and_leaves_the_missing_one_out(tmp_path: Path) -> None:
    corpus = tier2_corpus.load_manifest()
    keys = [image.key for image in corpus.images[:4]]
    corpus = tier2_corpus.Corpus(corpus.identities, corpus.images[:4])
    files = {key: tmp_path / f"{key}.jpg" for key in keys}
    for path in files.values():
        Image.new("L", (8, 8)).save(path, "JPEG")
    answers = {"rewritten": keys[:2], "missing": keys[3]}
    (tmp_path / "answers.json").write_text(json.dumps(answers), encoding="utf-8")

    second, written = tier2.second_library(corpus, files, tmp_path, tmp_path)

    assert [image.key for image in second.images] == keys[:3]
    assert [written[key] != files[key] for key in keys] == [True, True, False, False]
    assert written[keys[0]].read_bytes() == tier2.retagged(files[keys[0]].read_bytes())

    sha1s = {key: f"{number:040x}" for number, key in enumerate(keys)}
    tier2.write_table(tmp_path / "keys.csv", second, sha1s)
    assert replay.read_table(tmp_path / "keys.csv") == {sha1s[image.key]: image.sha256 for image in second.images}


@pytest.mark.parametrize(("code", "written"), [(0, True), (1, False), (0, False)])
def test_a_proof_step_that_passed_has_written_its_result(
    code: int, written: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[list[str], str]] = []

    def pytest_run(arguments: list[str], env: dict[str, str], _timeout: float) -> int:
        seen.append((arguments[:1], env["STEP_VARIABLE"]))
        if written:
            (tmp_path / "result").write_text("", encoding="utf-8")
        return code

    monkeypatch.setattr(tier2, "run_pytest", pytest_run)
    library = tier2.Library(tier2.load_versions()["4.0.1"], 1, "", "", "")
    step = ("tests/step.py", "STEP_VARIABLE", "result", library, tmp_path, tmp_path / "state.json", 1.0)
    if code == 0 and not written:
        with pytest.raises(tier2.HarnessError, match="did not run"):
            tier2.run_proof_step(*step)
    else:
        assert tier2.run_proof_step(*step) == code
    assert seen == [(["tests/step.py"], str(tmp_path))]


@pytest.mark.parametrize(
    ("arguments", "exported", "runs"),
    [
        ([], True, [(1, False, True), (1, True, True), (3, False, False)]),
        ([], False, [(1, False, True), (3, False, False)]),
        (["--min-faces", "3"], True, [(3, False, False)]),
    ],
)
def test_the_replay_proof_follows_the_run_that_wrote_an_export(
    arguments: list[str],
    exported: bool,
    runs: list[tuple[int, bool, bool]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[tuple[int, bool, bool]] = []
    folders: list[Path] = []

    def one_run(spec: Any, min_faces: int, *given: Any, second: bool = False) -> Any:
        proof: Path | None = given[4] if len(given) > 4 else None
        seen.append((min_faces, second, proof is not None))
        if proof is not None:
            folders.append(proof)
            if exported:
                (proof / "export.json").write_text("{}", encoding="utf-8")
        return tier2.RunResult(spec.name, "run", 0.0, 0)

    monkeypatch.setattr(tier2, "one_run", one_run)
    monkeypatch.setattr(tier2_corpus, "photo_files", answering(dict[str, Path]()))

    assert tier2.main(["--version", "4.0.1", *arguments]) == 0

    assert seen == runs
    assert not any(folder.exists() for folder in folders)
    output = capsys.readouterr().out
    assert ("it needs the run with minimum recognized faces 1" in output) == (arguments != [])
    assert ("the answers step wrote no export" in output) == (not exported)


def test_every_manifest_photo_is_committed_and_no_other_file_is() -> None:
    manifests = (tier2_corpus.load_manifest(), tier2.load_screenshots().corpus)
    files = [path for corpus in manifests for path in tier2_corpus.photo_files(corpus).values()]
    assert set(files) == set(tier2_corpus.PHOTOS.iterdir())


def test_a_missing_or_changed_photo_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    corpus = tier2_corpus.load_manifest()
    good, changed, missing = corpus.images[:3]
    for image in (good, changed):
        (tmp_path / image.filename).write_bytes((tier2_corpus.PHOTOS / image.filename).read_bytes())
    with (tmp_path / changed.filename).open("ab") as handle:
        handle.write(b"\0")
    monkeypatch.setattr(tier2_corpus, "PHOTOS", tmp_path)
    with pytest.raises(ValueError, match="not the pinned file") as refused:
        tier2_corpus.photo_files(tier2_corpus.Corpus(corpus.identities, (good, changed, missing)))
    assert str([changed.key, missing.key]) in str(refused.value)


def test_screenshot_manifest_names_a_turned_and_a_copied_place_and_neutral_people() -> None:
    shots = tier2.load_screenshots()
    by_key = {image.key: image for image in shots.corpus.images}
    assert {by_key[shots.turned].kind, by_key[shots.copied].kind} == {"place"}
    assert shots.turned != shots.copied
    assert list(shots.corpus.identities.values()) == [f"Person {letter}" for letter in "ABCD"]
    portraits = Counter(image.identities[0] for image in shots.corpus.images if image.is_portrait)
    assert set(portraits) == set(shots.corpus.identities)
    assert min(portraits.values()) >= 3
    known = {image.sha256 for image in tier2_corpus.load_manifest().images}
    assert all(image.sha256 in known for image in shots.corpus.images if image.is_portrait)


def test_screenshot_uploads_are_turned_copied_and_neutrally_named(tmp_path: Path) -> None:
    shots = tier2.load_screenshots()
    source = tmp_path / "source.jpg"
    Image.new("RGB", (200, 100), (200, 200, 200)).save(source)
    paths = {image.key: source for image in shots.corpus.images}
    corpus, files, names = tier2.stage_screenshots(shots, paths, tmp_path)
    assert list(names.values()) == [f"photo-{number:02d}.jpg" for number in range(1, len(corpus.images) + 1)]
    assert len(corpus.images) == len(shots.corpus.images) + 1
    with Image.open(files[shots.turned]) as turned:
        assert turned.size == (100, 200)
    with Image.open(files[shots.copy_key]) as copy:
        assert copy.width < 200 and copy.height < 100
        assert cast("tuple[int, int, int]", copy.getpixel((10, 10)))[0] < 180


def test_screenshots_take_the_highest_version_and_not_its_database_twin() -> None:
    versions = tier2.load_versions()
    twin = tier2.highest_version(versions)
    assert twin.name == twin.reported
    assert all(
        tuple(map(int, twin.reported.split("."))) >= tuple(map(int, v.reported.split("."))) for v in versions.values()
    )


def test_screenshots_without_a_built_frontend_start_no_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(tier2, "FRONTEND", tmp_path)

    def up(_self: tier2.Stack) -> None:
        pytest.fail("a container was started")

    monkeypatch.setattr(tier2.Stack, "up", up)
    assert tier2.main(["--screenshots", str(tmp_path / "out")]) == 2
    assert "frontend/dist is missing" in capsys.readouterr().err


def test_screenshots_refuse_the_suite_options(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as refused:
        tier2.main(["--screenshots", str(tmp_path), "--min-faces", "3"])
    assert refused.value.code == 2
