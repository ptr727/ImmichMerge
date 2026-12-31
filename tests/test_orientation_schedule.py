"""The Orientation tab's scheduled scans: the busy check, a tick's steps, the watermark, and the schedule routes."""

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from stub_immich import KeyRecord, StubAsset, StubImmich
from support import KEY, assert_timed, asset_id, make_env, user_state, wait_for
from test_orientation_rotation_api import HeldModel
from test_orientation_rotation_api import make_client as make_rotation_client
from test_orientation_rotation_api import make_stub as make_rotation_stub
from test_rotation_scan import SIDEWAYS
from test_rotation_scan import Library as RotationLibrary

from immich_merge import state
from immich_merge.api import NO_DATABASE_URL, Dependencies, create_app
from immich_merge.background_scan import STOP_JOIN_SECONDS
from immich_merge.config import SettingsStore
from immich_merge.immich_client import ImmichClient, ImmichError
from immich_merge.immich_schema import DatabaseStatus
from immich_merge.orientation import (
    BUSY_QUEUES,
    SEARCH_PRESET_LIMIT,
    SEARCH_PRESETS,
    Orientation,
    SuspectError,
    busy_queues,
)
from immich_merge.orientation_schedule import (
    FIRST_TICK_DELAY,
    ROTATION_NOT_CONFIGURED,
    ScanSchedule,
    TickContext,
    rotation_step,
    watermark_text,
)
from immich_merge.rotation_scan import UNSET, RotationEnvironment, RotationScan
from immich_merge.user_context import UserContext
from immich_merge.workbench import Workbench

URL = "http://immich-server.example.invalid:2283"


A, B, C = asset_id(1), asset_id(2), asset_id(3)
OLD = datetime(2024, 1, 1, tzinfo=UTC)
NEW = datetime(2025, 3, 4, 5, 6, 7, 891000, tzinfo=UTC)
NEW_TEXT = "2025-03-04T05:06:07.891Z"


def queue_status(**running: int) -> list[dict[str, Any]]:
    """Queue rows as GET /api/queues returns them, each of the five busy-check queues idle unless `running` sets it."""
    return [
        {
            "name": name,
            "isPaused": False,
            "statistics": {"active": running.get(name, 0), "waiting": 0, "completed": 0, "failed": 0},
        }
        for name in BUSY_QUEUES
    ]


def make_stub() -> StubImmich:
    stub = StubImmich(
        assets={
            A: StubAsset(created_at=OLD),
            B: StubAsset(created_at=NEW),
            C: StubAsset(created_at=OLD, size=(400, 300), duplicate_id="g"),
        }
    )
    stub.keys[KEY] = KeyRecord(["all"], admin=False)
    stub.smart_results = [A, B]
    return stub


class Harness:
    """A schedule over a stub, with the queue status a test sets and a clock it moves."""

    def __init__(self, tmp_path: Path, stub: StubImmich, interval: int = 6) -> None:
        self.stub = stub
        self.config_dir = tmp_path
        self.status: list[dict[str, Any]] | None = queue_status()
        self.reads: list[int] = []
        transport = stub.transport()
        self.queue = Orientation(
            user_state(tmp_path), stub.suspect_reads(), lambda: ImmichClient(URL, KEY, transport=transport)
        )
        self.schedule = ScanSchedule(user_state(tmp_path), interval, self.queue, "not configured", self.read_status)

    def read_status(self) -> list[dict[str, Any]] | None:
        self.reads.append(1)
        return self.status

    def searches(self) -> list[dict[str, Any]]:
        return [
            json.loads(request.content) for request in self.stub.requests if request.url.path == "/api/search/smart"
        ]


def test_the_busy_check_names_each_running_queue_by_active_or_waiting_work() -> None:
    for name in BUSY_QUEUES:
        rows = queue_status()
        row = next(each for each in rows if each["name"] == name)
        row["statistics"]["waiting"] = 3
        assert busy_queues(rows) == [name]
    assert busy_queues(queue_status()) == []
    assert busy_queues(queue_status(smartSearch=1, thumbnailGeneration=2)) == ["thumbnailGeneration", "smartSearch"]
    paused = queue_status()
    paused[2]["isPaused"] = True
    paused[2]["statistics"]["paused"] = 4
    assert busy_queues(paused) == [BUSY_QUEUES[2]]
    other = [{"name": "backgroundTask", "statistics": {"active": 5, "waiting": 0}}]
    assert busy_queues(other) == []


def test_a_busy_immich_skips_the_tick_and_runs_nothing(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.status = queue_status(metadataExtraction=1, duplicateDetection=2)
    last = tick(harness.schedule)
    assert last["outcome"] == "skipped"
    assert last["reason"] == "Immich is busy: metadataExtraction, duplicateDetection"
    assert last["busy_check"] is True
    assert last["steps"] == {}
    assert harness.stub.read_calls == []
    assert harness.searches() == []
    assert state.schedule_watermark(user_state(tmp_path)) is None


def test_an_unreadable_queue_status_still_runs_the_tick_and_records_no_check(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.status = None
    last = tick(harness.schedule)
    assert (last["outcome"], last["busy_check"]) == ("ran", None)


def test_an_idle_immich_runs_the_duplicate_scan_then_each_preset_in_order(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    last = tick(harness.schedule)
    assert (last["outcome"], last["reason"], last["busy_check"]) == ("ran", None, False)
    assert list(last["steps"]) == ["duplicates", "search", "rotation"]
    assert last["steps"]["duplicates"]["pairs"] == 0
    assert [entry["prompt"] for entry in last["steps"]["search"]] == list(SEARCH_PRESETS)
    assert last["steps"]["search"][0] == {
        "prompt": SEARCH_PRESETS[0],
        "results": 2,
        "rejected": 0,
        "added": 2,
        "updated": 0,
        "kept": 0,
    }
    assert last["steps"]["search"][1]["kept"] == 2
    assert [body["size"] for body in harness.searches()] == [SEARCH_PRESET_LIMIT] * 2
    assert {row.asset_id: row.source for row in state.suspects(user_state(tmp_path))} == {A: "search", B: "search"}


def test_the_first_run_searches_the_whole_library_then_only_what_is_newer_than_the_watermark(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    tick(harness.schedule)
    assert [body["filter"] for body in harness.searches()] == [{}, {}]
    assert state.schedule_watermark(user_state(tmp_path)) == NEW_TEXT
    harness.stub.assets[C] = StubAsset(created_at=NEW + timedelta(hours=1))
    harness.stub.smart_results = [A, B, C]
    last = tick(harness.schedule)
    assert (last["outcome"], last["reason"]) == ("ran", None)
    assert list(last["steps"]) == ["duplicates", "search", "rotation"]
    assert [body["filter"] for body in harness.searches()[2:]] == [{"createdAt": {"gte": NEW_TEXT}}] * 2
    assert [entry["results"] for entry in last["steps"]["search"]] == [2, 2]
    assert state.schedule_watermark(user_state(tmp_path)) == watermark_text(NEW + timedelta(hours=1))


def test_the_watermark_stays_where_it_was_when_a_preset_fails(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    state.set_schedule_watermark(user_state(tmp_path), "2024-06-01T00:00:00.000Z")
    harness.stub.smart_search_enabled = False
    last = tick(harness.schedule)
    assert last["outcome"] == "failed"
    assert "Smart search is not enabled" in last["reason"]
    assert list(last["steps"]) == ["duplicates", "search"]
    assert last["steps"]["search"] == []
    assert state.schedule_watermark(user_state(tmp_path)) == "2024-06-01T00:00:00.000Z"


def test_a_failed_tick_keeps_the_presets_that_finished_before_the_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = Harness(tmp_path, make_stub())
    real = harness.queue.search
    calls: list[str] = []

    def second_fails(prompt: str, limit: int, search_filter: dict[str, Any] | None = None) -> dict[str, Any]:
        calls.append(prompt)
        if len(calls) == 2:
            raise SuspectError(502, "Smart search failed: stopped")
        return real(prompt, limit, search_filter)

    monkeypatch.setattr(harness.queue, "search", second_fails)
    last = tick(harness.schedule)
    assert last["outcome"] == "failed"
    assert [entry["prompt"] for entry in last["steps"]["search"]] == [SEARCH_PRESETS[0]]
    assert state.schedule_watermark(user_state(tmp_path)) is None


def test_a_failed_first_tick_stores_no_watermark(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.stub.smart_search_enabled = False
    assert tick(harness.schedule)["outcome"] == "failed"
    assert state.schedule_watermark(user_state(tmp_path)) is None


def test_a_held_duplicate_scan_lock_records_that_step_as_skipped_and_the_tick_goes_on(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    assert harness.queue._scan_lock.acquire(blocking=False)  # pyright: ignore[reportPrivateUsage]
    try:
        last = tick(harness.schedule)
    finally:
        harness.queue._scan_lock.release()  # pyright: ignore[reportPrivateUsage]
    assert last["outcome"] == "ran"
    assert last["steps"]["duplicates"] == {"skipped": "A duplicate scan is already running"}
    assert len(last["steps"]["search"]) == 2


def test_the_steps_are_a_list_a_later_scan_joins(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    order: list[str] = []

    def first(_context: TickContext) -> tuple[str, Any]:
        order.append("first")
        return "first", 1

    def second(context: TickContext) -> tuple[str, Any]:
        order.append("second")
        assert context.newest == NEW_TEXT
        return "second", 2

    schedule = ScanSchedule(user_state(tmp_path), 6, harness.queue, "", harness.read_status, steps=[first, second])
    assert tick(schedule)["steps"] == {"first": 1, "second": 2}
    assert order == ["first", "second"]


def test_an_unconfigured_tab_records_the_skip_with_its_reason(tmp_path: Path) -> None:
    schedule = ScanSchedule(user_state(tmp_path), 6, None, NO_DATABASE_URL, lambda: queue_status())
    last = tick(schedule)
    assert (last["outcome"], last["reason"], last["busy_check"], last["steps"]) == (
        "skipped",
        NO_DATABASE_URL,
        None,
        {},
    )


def test_a_failed_database_read_is_recorded_as_a_failed_tick(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.stub.reads_fail = "Reading Immich's database failed: OperationalError"
    last = tick(harness.schedule)
    assert (last["outcome"], last["reason"], last["busy_check"]) == (
        "failed",
        "Reading Immich's database failed: OperationalError",
        False,
    )


def test_the_document_shows_the_interval_the_next_tick_and_the_last_one(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    harness = Harness(tmp_path, make_stub())
    schedule = ScanSchedule(
        user_state(tmp_path),
        6,
        harness.queue,
        "",
        harness.read_status,
        clock=lambda: now,
        first_delay=timedelta(minutes=5),
    )
    assert schedule.document() == {"interval_hours": 6, "next_run_at": None, "running": False, "last": None}
    schedule.start()
    try:
        assert schedule.document()["next_run_at"] == "2026-01-01T12:05:00+00:00"
        last = tick(schedule)
        document = schedule.document()
    finally:
        schedule.stop()
    assert document["last"] == last
    assert last["outcome"] == "ran"
    assert (last["started_at"], last["finished_at"]) == ("2026-01-01T12:00:00+00:00",) * 2
    assert last["busy_check"] is False
    assert list(last["steps"]) == ["duplicates", "search", "rotation"]
    assert document["next_run_at"] == "2026-01-01T18:00:00+00:00"
    off = ScanSchedule(user_state(tmp_path), 0, harness.queue, "", harness.read_status)
    off.start()
    assert off.document()["interval_hours"] == 0
    assert tick(off)["outcome"] == "ran"
    assert off.document()["next_run_at"] is None


def test_a_loop_that_wakes_during_a_scan_now_tick_waits_for_it_and_then_for_a_full_interval(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    entered = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def held(_context: TickContext) -> tuple[str, Any]:
        calls.append(1)
        entered.set()
        release.wait(5)
        return "held", 1

    schedule = ScanSchedule(
        user_state(tmp_path),
        1,
        harness.queue,
        "",
        harness.read_status,
        steps=[held],
        first_delay=timedelta(milliseconds=20),
    )
    schedule.run_now()
    assert entered.wait(5)
    schedule.start()
    try:
        time.sleep(0.3)
        assert calls == [1]
        release.set()
        wait_for(lambda: not schedule.document()["running"])
        time.sleep(0.2)
        next_run = datetime.fromisoformat(schedule.document()["next_run_at"])
        assert next_run > datetime.now(UTC) + timedelta(minutes=59)
        assert calls == [1]
    finally:
        release.set()
        schedule.stop()


def tick(schedule: ScanSchedule) -> dict[str, Any]:
    """Run one tick through the real Scan now path and return its document once it ended."""
    schedule.run_now()
    wait_for(lambda: not schedule.document()["running"])
    last: dict[str, Any] | None = schedule.document()["last"]
    assert last is not None
    return last


def test_a_scheduled_tick_sets_the_next_run_before_it_releases_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = Harness(tmp_path, make_stub())
    moments = iter(datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=n) for n in range(1000))
    schedule = ScanSchedule(
        user_state(tmp_path),
        1,
        harness.queue,
        "",
        harness.read_status,
        clock=lambda: next(moments),
        first_delay=timedelta(0),
    )
    seen: list[str | None] = []

    class Spy:
        def __init__(self, inner: threading.Lock) -> None:
            self.inner = inner

        def acquire(self, *, blocking: bool) -> bool:
            return self.inner.acquire(blocking=blocking)

        def locked(self) -> bool:
            return self.inner.locked()

        def release(self) -> None:
            seen.append(schedule.document()["next_run_at"])
            self.inner.release()

    monkeypatch.setattr(schedule, "_tick_lock", Spy(schedule._tick_lock))  # pyright: ignore[reportPrivateUsage]
    schedule.start()
    try:
        wait_for(lambda: bool(seen))
    finally:
        schedule.stop()
    initial = "2026-01-01T00:00:00+00:00"
    assert seen[0] is not None
    assert seen[0] > initial


def test_the_thread_runs_its_first_tick_after_the_delay_and_stops_cleanly(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    delay = timedelta(milliseconds=300)
    schedule = ScanSchedule(user_state(tmp_path), 1, harness.queue, "", harness.read_status, first_delay=delay)
    begun = time.monotonic()
    schedule.start()
    assert schedule.document()["last"] is None
    wait_for(lambda: schedule.document()["last"] is not None)
    elapsed = time.monotonic() - begun
    schedule.stop()
    last = schedule.document()["last"]
    assert elapsed >= delay.total_seconds()
    assert last["outcome"] == "ran"
    assert not any(thread.name == "orientation-schedule" for thread in threading.enumerate())


def schedule_client(tmp_path: Path, stub: StubImmich, **env: Any) -> TestClient:
    environment = make_env(tmp_path, **env)
    transport = stub.transport()
    deps = Dependencies(
        env=environment,
        settings=SettingsStore(environment.config_dir),
        client_factory=lambda url, key: ImmichClient(url, key, transport=transport),
        database_check=lambda _url: DatabaseStatus(reachable=True, schema_ok=True),
        workbench=Workbench(None, unconfigured_reason=NO_DATABASE_URL),
        orientation_reads=stub.suspect_reads(),
    )
    return TestClient(create_app(deps))


def finished(client: TestClient) -> dict[str, Any]:
    wait_for(lambda: not client.get("/api/orientation/schedule").json()["running"])
    document: dict[str, Any] = client.get("/api/orientation/schedule").json()
    return document


def test_the_schedule_route_answers_before_any_tick(tmp_path: Path) -> None:
    client = schedule_client(tmp_path, make_stub())
    assert client.get("/api/orientation/schedule").json() == {
        "interval_hours": 6,
        "next_run_at": None,
        "running": False,
        "last": None,
    }


def test_scan_now_runs_a_tick_in_the_background_even_when_the_interval_is_off(tmp_path: Path) -> None:
    client = schedule_client(tmp_path, make_stub(), scan_interval_hours=0)
    answer = client.post("/api/orientation/schedule/run", json={})
    assert answer.status_code == 200
    assert set(answer.json()) == {"interval_hours", "next_run_at", "running", "last"}
    assert answer.json()["interval_hours"] == 0
    document = finished(client)
    assert document["next_run_at"] is None
    assert document["last"]["outcome"] == "ran"
    assert document["last"]["busy_check"] is None
    assert document["last"]["started_at"].endswith("+00:00")


def test_scan_now_uses_the_admin_keys_queue_status_for_the_busy_check(tmp_path: Path) -> None:
    stub = make_stub()
    stub.keys["admin-key"] = KeyRecord(["all"], admin=True)
    stub.queues = queue_status(smartSearch=4)
    client = schedule_client(tmp_path, stub, admin_api_key="admin-key")
    client.post("/api/orientation/schedule/run", json={})
    last = finished(client)["last"]
    assert (last["outcome"], last["reason"], last["busy_check"]) == ("skipped", "Immich is busy: smartSearch", True)
    stub.queues = queue_status()
    client.post("/api/orientation/schedule/run", json={})
    assert finished(client)["last"]["busy_check"] is False


def test_scan_now_answers_409_while_a_tick_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = schedule_client(tmp_path, make_stub())
    entered = threading.Event()
    release = threading.Event()
    real = Orientation.scan_duplicates

    def slow(self: Orientation) -> dict[str, Any]:
        entered.set()
        release.wait(5)
        return real(self)

    monkeypatch.setattr(Orientation, "scan_duplicates", slow)
    try:
        assert client.post("/api/orientation/schedule/run", json={}).status_code == 200
        assert entered.wait(5)
        assert client.get("/api/orientation/schedule").json()["running"] is True
        assert client.post("/api/orientation/schedule/run", json={}).status_code == 409
    finally:
        release.set()
    assert finished(client)["last"]["outcome"] == "ran"


def test_an_unconfigured_app_records_a_skipped_tick(tmp_path: Path) -> None:
    environment = make_env(tmp_path)
    deps = Dependencies(
        env=environment,
        settings=SettingsStore(environment.config_dir),
        database_check=lambda _url: DatabaseStatus(reachable=True, schema_ok=True),
        workbench=Workbench(None, unconfigured_reason=NO_DATABASE_URL),
    )
    client = TestClient(create_app(deps))
    client.post("/api/orientation/schedule/run", json={})
    last = finished(client)["last"]
    assert (last["outcome"], last["reason"]) == ("skipped", NO_DATABASE_URL)


def test_the_app_starts_and_stops_the_schedule_with_its_lifespan(tmp_path: Path) -> None:
    client = schedule_client(tmp_path, make_stub())
    with client:
        assert any(thread.name == "orientation-schedule" for thread in threading.enumerate())
    assert not any(thread.name == "orientation-schedule" for thread in threading.enumerate())


def rotation_schedule(library: RotationLibrary, **kwargs: Any) -> ScanSchedule:
    """A schedule whose ticks run the rotation step alone, over the library's scan."""
    return ScanSchedule(
        user_state(library.config_dir),
        6,
        library.queue,
        "",
        lambda: None,
        steps=[rotation_step],
        rotation=library.scan,
        **kwargs,
    )


def test_a_tick_without_a_rotation_scan_records_the_step_as_skipped(tmp_path: Path) -> None:
    last = tick(Harness(tmp_path, make_stub()).schedule)
    assert last["outcome"] == "ran"
    assert last["steps"]["rotation"] == {"skipped": ROTATION_NOT_CONFIGURED}


def test_a_tick_runs_one_rotation_scan_and_reports_its_answer(tmp_path: Path) -> None:
    library = RotationLibrary(tmp_path)
    library.model.answers = {each: SIDEWAYS for each in library.ids[:3]}
    last = tick(rotation_schedule(library))
    assert last["outcome"] == "ran"
    answer = last["steps"]["rotation"]
    assert (answer["state"], answer["error"], answer["added"], answer["done"]) == ("finished", None, 3, 8)
    assert set(library.rows()) == set(library.ids[:3])


def test_a_rotation_scan_with_no_model_file_is_a_skipped_step_not_a_failed_tick(tmp_path: Path) -> None:
    library = RotationLibrary(tmp_path)
    library.scan = RotationScan(
        user_state(tmp_path), library.queue, RotationEnvironment(None, lambda: library.images), ""
    )
    last = tick(rotation_schedule(library))
    assert last["outcome"] == "ran"
    assert last["steps"] == {"rotation": {"skipped": UNSET}}
    assert state.schedule_watermark(user_state(tmp_path)) is not None


def test_a_rotation_scan_that_ends_failed_is_recorded_and_does_not_stall_the_watermark(tmp_path: Path) -> None:
    library = RotationLibrary(tmp_path, 12)
    library.images.failures = {each: ImmichError("broken", 500) for each in library.ids}
    last = tick(rotation_schedule(library))
    assert last["outcome"] == "ran"
    assert last["steps"]["rotation"]["state"] == "failed"
    assert "10 photos in a row" in last["steps"]["rotation"]["error"]
    assert state.schedule_watermark(user_state(tmp_path)) is not None


def test_a_rotation_scan_with_nothing_left_to_judge_does_not_fail_the_tick(tmp_path: Path) -> None:
    library = RotationLibrary(tmp_path)
    library.run()
    answer = tick(rotation_schedule(library))["steps"]["rotation"]
    assert (answer["state"], answer["error"], answer["total"]) == ("finished", None, 0)


def test_a_rotation_scan_already_running_is_a_skipped_step_and_takes_no_second_start(tmp_path: Path) -> None:
    library = RotationLibrary(tmp_path)
    reached, release = threading.Event(), threading.Event()

    def hold(_asset: str) -> None:
        reached.set()
        release.wait(10)

    library.model.hook = hold
    library.scan.start()
    assert reached.wait(10)
    context = TickContext(library.queue, None, None, library.scan)
    try:
        assert rotation_step(context) == ("rotation", {"skipped": "A rotation model scan is already running"})
    finally:
        release.set()
        library.scan.join(30)


def test_a_started_rotation_scan_is_refused_while_the_schedules_scan_runs(tmp_path: Path) -> None:
    library = RotationLibrary(tmp_path)
    reached, release = threading.Event(), threading.Event()

    def hold(_asset: str) -> None:
        reached.set()
        release.wait(10)

    library.model.hook = hold
    schedule = rotation_schedule(library)
    schedule.run_now()
    try:
        assert reached.wait(10)
        with pytest.raises(SuspectError, match="already running") as refused:
            library.scan.start()
        assert refused.value.status == 409
    finally:
        release.set()
    wait_for(lambda: not schedule.document()["running"])


def test_a_rotation_scan_whose_start_raises_any_error_is_a_skipped_step_and_the_watermark_advances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = RotationLibrary(tmp_path)

    def refuse(**_started: str) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(library.scan, "begin", refuse)
    last = tick(rotation_schedule(library))
    assert last["outcome"] == "ran"
    assert last["steps"]["rotation"] == {"skipped": "can't start new thread"}
    assert state.schedule_watermark(user_state(tmp_path)) is not None


@pytest.mark.parametrize("by_schedule", [True, False])
def test_the_rotation_scans_document_says_whether_the_schedule_started_it(tmp_path: Path, by_schedule: bool) -> None:
    library = RotationLibrary(tmp_path)
    schedule = rotation_schedule(library, first_delay=timedelta(0) if by_schedule else FIRST_TICK_DELAY)
    if by_schedule:
        schedule.start()
        try:
            wait_for(lambda: schedule.document()["last"] is not None and not schedule.document()["running"])
        finally:
            schedule.stop()
        answer = schedule.document()["last"]["steps"]["rotation"]
    else:
        answer = tick(schedule)["steps"]["rotation"]
    assert answer["started_by"] == ("schedule" if by_schedule else "person")
    assert library.scan.document()["started_by"] == answer["started_by"]
    assert_timed(answer)


def test_the_apps_scan_now_runs_the_rotation_scan_and_no_clip_scan(tmp_path: Path) -> None:
    model = HeldModel()
    model.release.set()
    client = make_rotation_client(tmp_path, make_rotation_stub(), model)
    client.post("/api/orientation/schedule/run", json={})
    steps = finished(client)["last"]["steps"]
    assert list(steps) == ["duplicates", "search", "rotation"]
    assert (steps["rotation"]["state"], steps["rotation"]["added"]) == ("finished", 3)
    assert client.get("/api/orientation/clip").json()["state"] == "idle"


def test_the_apps_shutdown_ends_a_scheduled_rotation_scan_in_time(tmp_path: Path) -> None:
    model = HeldModel()
    with make_rotation_client(tmp_path, make_rotation_stub(), model) as client:
        client.post("/api/orientation/schedule/run", json={})
        assert model.reached.wait(10)
        app = client.app
        assert isinstance(app, FastAPI)
        threading.Timer(0.2, model.release.set).start()
        begun = time.monotonic()
    assert time.monotonic() - begun < STOP_JOIN_SECONDS
    user: UserContext = app.state.user
    assert not user.rotation.running
    assert user.schedule.document()["running"] is False
    assert user.schedule.document()["last"]["steps"]["rotation"]["state"] == "stopped"
