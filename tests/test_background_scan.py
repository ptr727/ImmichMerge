"""The lifecycle every background scan has, on a scan that does nothing but the hooks a test gives it."""

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from support import HandoverGuard

from immich_merge.background_scan import RUNNING, BackgroundScan, Progress, ScanHandle
from immich_merge.orientation import SuspectError

STEPS = 3


@dataclass
class _Plan:
    stop: threading.Event = field(default_factory=threading.Event)


class Scan(BackgroundScan[_Plan, Progress]):
    """`prepare` runs in the preflight and `step` before each of `STEPS` steps."""

    name = "test scan"
    thread_name = "test-scan"

    def __init__(self, unconfigured: str | None = None) -> None:
        super().__init__(Progress(), unconfigured or "")
        self.configured = unconfigured is None
        self.prepare: Callable[[], None] = lambda: None
        self.step: Callable[[int], None] = lambda _step: None
        self.steps = 0
        self.closed = 0
        self.close_fails = False

    def _configured(self) -> bool:
        return self.configured

    def _started(self, run: str) -> Progress:
        return Progress(run=run, state=RUNNING)

    def _prepare(self) -> _Plan:
        self.prepare()
        return _Plan()

    def _scan(self, plan: _Plan) -> None:
        for step in range(1, STEPS + 1):
            self._checkpoint(plan)
            self.step(step)
            self.steps += 1

    def _close(self, plan: _Plan) -> None:
        self.closed += 1
        if self.close_fails:
            raise RuntimeError("close failed")

    def run(self) -> dict[str, Any]:
        self.start()
        self.join(30)
        assert not self.running
        return self.document()


def refuse(scan: Scan, status: int, text: str) -> None:
    with pytest.raises(SuspectError) as error:
        scan.start()
    assert error.value.status == status
    assert text in error.value.detail
    assert not scan.running


def fail_preparing() -> None:
    raise SuspectError(503, "nothing to scan with")


def hold_first(release: threading.Event, reached: threading.Event) -> Callable[[int], None]:
    def hold(_step: int) -> None:
        reached.set()
        release.wait(10)

    return hold


def test_an_unconfigured_scan_answers_503_with_its_reason() -> None:
    refuse(Scan("No database URL is configured"), 503, "No database URL is configured")


def test_each_scan_gets_a_run_mark_of_its_own_and_a_refused_start_keeps_the_last() -> None:
    scan = Scan()
    first = scan.run()["run"]
    second = scan.run()["run"]
    assert first is not None and second is not None and first != second
    done = scan.document()
    scan.prepare = fail_preparing
    refuse(scan, 503, "nothing to scan with")
    assert scan.document() == done


def test_a_start_shows_a_running_document_while_it_checks() -> None:
    scan = Scan()
    seen: list[str] = []
    scan.prepare = lambda: seen.append(scan.document()["state"])
    assert scan.run()["state"] == "finished"
    assert seen == ["running"]


def test_a_stop_that_lands_during_the_preparation_is_honored() -> None:
    scan = Scan()
    scan.prepare = lambda: (scan.stop(), None)[1]
    assert scan.run()["state"] == "stopped"
    assert scan.steps == 0


def test_a_shutdown_that_lands_during_the_start_is_honored_and_later_starts_are_refused() -> None:
    scan = Scan()
    scan.prepare = scan.begin_shutdown
    assert scan.run()["state"] == "stopped"
    assert scan.steps == 0
    scan.prepare = lambda: None
    refuse(scan, 503, "shutting down")


def test_a_thread_that_will_not_start_releases_the_lock_and_closes_the_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    scan = Scan()
    before = scan.document()
    monkeypatch.setattr(threading.Thread, "start", fail)
    with pytest.raises(RuntimeError):
        scan.begin()
    monkeypatch.undo()
    assert scan.closed == 1
    assert scan.document() == before
    assert not scan.running
    scan.join(1)
    assert scan.run()["state"] == "finished"


def test_a_close_that_raises_does_not_leave_the_scan_running() -> None:
    scan = Scan()
    scan.close_fails = True
    assert scan.run()["state"] == "finished"
    assert scan.run()["state"] == "finished"


def test_join_waits_for_a_second_scan_begun_as_soon_as_the_first_ended(monkeypatch: pytest.MonkeyPatch) -> None:
    scan = Scan()
    original = threading.Thread.start
    release = threading.Event()
    second: list[ScanHandle] = []
    overlapping = threading.Event()
    began = threading.Event()

    def overlap(first: threading.Thread) -> None:
        first.join(30)
        scan.step = hold_first(release, threading.Event())
        second.append(scan.begin())
        began.set()

    def start_then_overlap(self: threading.Thread) -> None:
        original(self)
        if self.name == "test-scan" and not overlapping.is_set():
            overlapping.set()
            original(threading.Thread(target=overlap, args=(self,)))
            began.wait(2)

    monkeypatch.setattr(threading.Thread, "start", start_then_overlap)
    scan.begin()
    assert began.wait(30)
    monkeypatch.undo()
    joined = threading.Event()

    def join_then_set() -> None:
        scan.join(10)
        joined.set()

    waiter = threading.Thread(target=join_then_set)
    waiter.start()
    try:
        assert not joined.wait(0.5)
    finally:
        release.set()
    assert joined.wait(10)
    waiter.join(10)
    second[0].join(10)


def test_join_during_a_start_waits_for_the_thread_rather_than_failing(monkeypatch: pytest.MonkeyPatch) -> None:
    scan = Scan()
    original = threading.Thread.start
    failures: list[BaseException] = []
    after_join: list[tuple[bool, bool]] = []
    joiners: list[threading.Thread] = []

    def join(thread: threading.Thread) -> None:
        try:
            scan.join(10)
        except BaseException as error:
            failures.append(error)
        else:
            after_join.append((thread.ident is not None, thread.is_alive()))

    def join_while_starting(self: threading.Thread) -> None:
        if self.name == "test-scan":
            joiner = threading.Thread(target=join, args=(self,))
            joiners.append(joiner)
            original(joiner)
            joiner.join(0.2)
        original(self)

    monkeypatch.setattr(threading.Thread, "start", join_while_starting)
    scan.begin()
    monkeypatch.undo()
    scan.join(30)
    joiners[0].join(10)
    assert failures == []
    assert after_join == [(True, False)]
    assert scan.document()["state"] == "finished"


def test_an_ended_scans_handle_keeps_its_own_answer_while_the_next_one_runs() -> None:
    scan = Scan()
    handle = scan.begin()
    handle.join(30)
    release, reached = threading.Event(), threading.Event()
    scan.step = hold_first(release, reached)
    scan.start()
    assert reached.wait(10)
    try:
        assert handle.final is not None
        assert handle.final["state"] == "finished"
        assert scan.document()["state"] == "running"
    finally:
        release.set()
        scan.join(30)


def test_a_start_answers_for_its_own_scan_where_another_starts_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    scan = Scan()
    prepared = threading.Event()
    scan.prepare = prepared.set
    later: list[ScanHandle] = []

    def hand_over() -> None:
        scan.join(30)
        later.append(scan.begin())

    monkeypatch.setattr(scan, "_guard", HandoverGuard(hand_over, prepared.is_set))
    document = scan.start()
    scan.join(30)
    assert document["state"] == RUNNING
    assert [handle.begun["run"] for handle in later] == [scan.document()["run"]]
    assert document["run"] not in (None, scan.document()["run"])


def test_a_stop_reaches_only_the_scan_it_was_sent_to() -> None:
    scan = Scan()
    first = scan.begin()
    first.join(30)
    with pytest.raises(SuspectError) as error:
        scan.stop()
    assert error.value.status == 409
    release, reached = threading.Event(), threading.Event()
    scan.step = hold_first(release, reached)
    second = scan.begin()
    assert reached.wait(10)
    with pytest.raises(SuspectError, match="Another test scan"):
        scan.stop(first.final["run"] if first.final else None)
    assert not second.stop.is_set()
    scan.stop(scan.document()["run"])
    release.set()
    second.join(30)
    assert not first.stop.is_set()
    assert second.final is not None
    assert second.final["state"] == "stopped"
