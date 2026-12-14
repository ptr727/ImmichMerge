"""The Orientation tab's scheduled scans (docs/DESIGN.md section 14, Suspects).

One daemon thread runs a tick after startup and then one interval after each tick finished.
A tick skips itself while Immich's queue status shows it busy, and otherwise runs each step of `ScanSchedule` in order.
It never uses the run slot, so a merge or an apply run goes on beside it.
The schedule's run state is held in memory, and only the watermark is stored, in `state.db`.
`STEPS` lists the tick's steps in order, and a later source, the CLIP scan, joins by appending its own.
"""

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from immich_people_merge import state
from immich_people_merge.clip_scan import STOP_JOIN_SECONDS, ClipScan
from immich_people_merge.immich_client import ImmichError
from immich_people_merge.orientation import (
    SEARCH_PRESET_LIMIT,
    SEARCH_PRESETS,
    Orientation,
    ReadFailedError,
    SuspectError,
    busy_queues,
    utc_now,
)

FIRST_TICK_DELAY = timedelta(minutes=5)
CLIP_NOT_CONFIGURED = "The CLIP scan is not configured"
TickStep = Callable[["TickContext"], tuple[str, Any]]


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _reason(error: Exception) -> str:
    """Why a tick failed, in the words of the error that stopped it."""
    if isinstance(error, SuspectError):
        return error.detail
    return str(error) or type(error).__name__


def watermark_text(moment: datetime) -> str:
    """The watermark as Immich's `createdAfter` takes it: UTC, to the millisecond, which never rounds it up."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class TickContext:
    """What the steps of one tick share: its queue, the filter for its searches, and the watermark it may store."""

    def __init__(
        self,
        queue: Orientation,
        search_filter: dict[str, Any] | None,
        newest: str | None,
        clip: ClipScan | None = None,
    ) -> None:
        self.queue = queue
        self.clip = clip
        self.search_filter = search_filter
        self.newest = newest
        self.partial: dict[str, Any] = {}


def duplicates_step(context: TickContext) -> tuple[str, Any]:
    """The duplicate scan, recorded as skipped where a manual scan holds its lock."""
    try:
        return "duplicates", context.queue.scan_duplicates()
    except SuspectError as error:
        if error.status != 409:
            raise
        return "duplicates", {"skipped": error.detail}


def search_step(context: TickContext) -> tuple[str, Any]:
    """Each smart search preset, limited to the assets newer than the watermark where there is one."""
    results: list[dict[str, Any]] = []
    context.partial["search"] = results
    for prompt in SEARCH_PRESETS:
        results.append({"prompt": prompt, **context.queue.search(prompt, SEARCH_PRESET_LIMIT, context.search_filter)})
    return "search", results


def clip_step(context: TickContext) -> tuple[str, Any]:
    """One CLIP scan, run to its end, with the scan's state document as its answer.

    A scan that cannot start for a 409 or a 503 is recorded as skipped with its reason.
    That covers a missing key, grant, or setting, a service that does not answer, a shutdown, and a running scan.
    A 502 from the start fails the tick, as a failed read does in the duplicate step.
    A scan that ends failed fails the tick too, and the tick keeps the scan's document as this step's answer.
    A scan that finished, with or without an error such as nothing to score, or that was stopped, does not.
    """
    scan = context.clip
    if scan is None:
        return "clip", {"skipped": CLIP_NOT_CONFIGURED}
    try:
        handle = scan.begin()
    except SuspectError as error:
        if error.status not in (409, 503):
            raise
        return "clip", {"skipped": error.detail}
    handle.join()
    answer = handle.final or scan.document()
    if answer["state"] == "failed":
        context.partial["clip"] = answer
        raise SuspectError(502, f"The CLIP scan failed: {answer['error']}")
    return "clip", answer


STEPS: list[TickStep] = [duplicates_step, search_step, clip_step]


class ScanSchedule:
    """The scheduled scans: the interval, the thread that waits for it, and the last tick's document.

    `queue` is None while the tab is unconfigured, and `unconfigured` then says why, which a tick records as skipped.
    `queues` reads Immich's queue status with the admin key, None where it cannot be read.
    """

    def __init__(
        self,
        config_dir: Path,
        interval_hours: int,
        queue: Orientation | None,
        unconfigured: str,
        queues: Callable[[], list[dict[str, Any]] | None],
        steps: list[TickStep] | None = None,
        clock: Callable[[], datetime] = utc_now,
        first_delay: timedelta = FIRST_TICK_DELAY,
        clip: ClipScan | None = None,
    ) -> None:
        self._config_dir = config_dir
        self._interval = timedelta(hours=interval_hours)
        self._queue = queue
        self._unconfigured = unconfigured
        self._queues = queues
        self._steps = STEPS if steps is None else steps
        self._clock = clock
        self._first_delay = first_delay
        self._clip = clip
        self._stopped = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._manual: threading.Thread | None = None
        self._tick_lock = threading.Lock()
        self._guard = threading.Lock()
        self._next_run_at: datetime | None = None
        self._last: dict[str, Any] | None = None

    @property
    def interval_hours(self) -> int:
        """The interval in whole hours, 0 where the schedule is off."""
        return int(self._interval.total_seconds() // 3600)

    def start(self) -> None:
        """Start the thread that waits for each tick, unless the schedule is off or already started."""
        if not self._interval or self._thread is not None:
            return
        self._stopped.clear()
        self._wake.clear()
        with self._guard:
            self._next_run_at = self._clock() + self._first_delay
        self._thread = threading.Thread(target=self._loop, name="orientation-schedule", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = STOP_JOIN_SECONDS) -> None:
        """Wake the waiting thread at once, and wait up to `timeout` seconds in all for each tick in progress.

        That covers the loop's own tick and a Scan now tick alike.
        """
        self._stopped.set()
        self._wake.set()
        with self._guard:
            threads = [self._thread, self._manual]
            self._thread = self._manual = None
        deadline = time.monotonic() + timeout
        for thread in threads:
            if thread is not None:
                thread.join(max(0.0, deadline - time.monotonic()))

    def _loop(self) -> None:
        """Wait until the current next run time, re-reading it whenever a tick or shutdown wakes this thread."""
        while not self._stopped.is_set():
            self._wake.clear()
            with self._guard:
                due = self._next_run_at
            remaining = 0.0 if due is None else (due - self._clock()).total_seconds()
            if remaining > 0:
                self._wake.wait(remaining)
            elif self._tick_lock.acquire(blocking=False):
                self._tick_held()
            else:
                self._wake.wait()

    def document(self) -> dict[str, Any]:
        """The schedule's interval, its next scheduled tick, whether a tick runs, and the last tick."""
        with self._guard:
            next_run = self._next_run_at if self._interval else None
            return {
                "interval_hours": self.interval_hours,
                "next_run_at": None if next_run is None else _iso(next_run),
                "running": self._tick_lock.locked(),
                "last": self._last,
            }

    def run_now(self) -> dict[str, Any]:
        """Start one tick in the background, which is refused with 409 while another runs."""
        if not self._tick_lock.acquire(blocking=False):
            raise SuspectError(409, "A scheduled scan is already running")
        thread = threading.Thread(target=self._tick_held, name="orientation-scan-now", daemon=True)
        with self._guard:
            self._manual = thread
        thread.start()
        return self.document()

    def _tick_held(self) -> dict[str, Any]:
        """Run one tick while holding the tick lock, which this releases, and record its document.

        Any tick, scheduled or Scan now, sets the next run to one interval after it finished and wakes the loop.
        It does so before it releases the lock, so a read never sees no tick running beside a stale time.
        With the schedule off, the next run stays unset.
        """
        started = self._clock()
        busy_check: list[bool | None] = [None]
        try:
            outcome, reason, steps = self._tick(busy_check)
        except Exception as error:
            outcome, reason, steps = "failed", _reason(error), {}
        finished = self._clock()
        last = {
            "started_at": _iso(started),
            "finished_at": _iso(finished),
            "outcome": outcome,
            "reason": reason,
            "busy_check": busy_check[0],
            "steps": steps,
        }
        with self._guard:
            self._last = last
            if self._interval:
                self._next_run_at = finished + self._interval
        self._wake.set()
        self._tick_lock.release()
        return last

    def _tick(self, busy_check: list[bool | None]) -> tuple[str, str | None, dict[str, Any]]:
        """Run the busy check and then each step; the outcome, its reason, and the steps' answers.

        The busy check's result goes into `busy_check`, so it survives a later failure.
        The watermark is read on Immich's clock after the busy check, and stored only once no step failed.
        """
        if self._queue is None:
            return "skipped", self._unconfigured, {}
        queues = self._queues()
        if queues is not None:
            busy = busy_queues(queues)
            busy_check[0] = bool(busy)
            if busy:
                return "skipped", f"Immich is busy: {', '.join(busy)}", {}
        newest = self._queue.newest_created_at()
        stored = state.schedule_watermark(self._config_dir)
        context = TickContext(
            self._queue,
            None if stored is None else {"createdAfter": stored},
            None if newest is None else watermark_text(newest),
            self._clip,
        )
        steps: dict[str, Any] = {}
        try:
            for step in self._steps:
                key, value = step(context)
                steps[key] = value
        except (SuspectError, ReadFailedError, ImmichError) as error:
            return "failed", _reason(error), {**steps, **context.partial}
        if context.newest is not None:
            state.set_schedule_watermark(self._config_dir, context.newest)
        return "ran", None, steps
