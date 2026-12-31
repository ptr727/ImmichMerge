"""The lifecycle a background run over the pictures has: one at a time, in the background, with a state document.

`begin` takes the scan's lock and starts a thread, `stop` asks it to end, and the document says how it went.
A subclass says what the scan needs, what it does, and what it releases.
"""

import contextlib
import dataclasses
import threading
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

import psycopg

from immich_merge import state
from immich_merge.immich_client import ImageBytes
from immich_merge.orientation import ReadFailedError, SuspectError

IDLE = "idle"
RUNNING = "running"
FINISHED = "finished"
STOPPED = "stopped"
FAILED = "failed"
SKIP_RUN_LIMIT = 10
STOP_JOIN_SECONDS = 5.0


class ImageClient(Protocol):
    """The one Immich call a scan makes."""

    def asset_image(self, asset_id: str, size: str, edited: bool = False) -> ImageBytes:
        """Fetch an asset image, the edited one when `edited`."""
        ...

    def close(self) -> None:
        """Release resources."""
        ...


class ScanEndedError(Exception):
    """The run cannot go on, since Immich or the service is failing rather than one asset."""


class ScanHandle:
    """The scan one `begin` started: its thread, its own stop event, and its final state document once it ended."""

    def __init__(self) -> None:
        self.thread: threading.Thread | None = None
        self.final: dict[str, Any] | None = None
        self.stop = threading.Event()
        self.ended = False

    def join(self, timeout: float | None = None) -> None:
        """Wait for this scan's thread, never another scan's."""
        if self.thread is not None:
            self.thread.join(timeout)


class EndedError(Exception):
    """A scan's end before its last step: `outcome` is finished or failed, with the message the tab shows."""

    def __init__(self, outcome: str, message: str) -> None:
        super().__init__(message)
        self.outcome = outcome
        self.message = message


class StoppedError(Exception):
    """The user stopped the scan, which is noticed between two requests."""


class Plan(Protocol):
    """What the preflight found, which the thread then uses. The lifecycle gives it the scan's stop event."""

    stop: threading.Event


@dataclass
class Progress:
    """The state document's moving parts, guarded by the scan's guard."""

    run: str | None = None
    state: str = IDLE
    done: int = 0
    total: int = 0
    error: str | None = None
    started_at: str | None = None
    ended_at: str | None = None

    def end(self, outcome: str, message: str | None) -> None:
        """Record how the run ended, and why."""
        self.state = outcome
        self.error = message
        self.ended_at = state.now()


@dataclass
class ProposalProgress(Progress):
    """What a detector's document adds: its phase, and what became of its proposals."""

    phase: str | None = None
    added: int = 0
    updated: int = 0
    kept: int = 0
    unscored: int = 0
    note: str | None = None

    def end(self, outcome: str, message: str | None) -> None:
        """A run that ended as planned says why in `note`, so `error` holds only a failure."""
        failed = outcome == FAILED
        super().end(outcome, message if failed else None)
        self.note = None if failed else message


class BackgroundScan[P: Plan, S: Progress]:
    """One scan at a time, in the background. `name` is how a message names the scan."""

    name: str
    thread_name: str

    def __init__(self, idle: S, unconfigured: str) -> None:
        self._unconfigured = unconfigured
        self._lock = threading.Lock()
        self._guard = threading.Lock()
        self._current: ScanHandle | None = None
        self._closed = False
        self._thread: threading.Thread | None = None
        self._progress: S = idle

    @property
    def running(self) -> bool:
        """Whether a scan holds the lock."""
        return self._lock.locked()

    def _configured(self) -> bool:
        raise NotImplementedError

    def _started(self, run: str) -> S:
        """The progress of a scan as it starts."""
        raise NotImplementedError

    def _prepare(self) -> P:
        """Check what the scan needs, raising `SuspectError` where it cannot start."""
        raise NotImplementedError

    def _scan(self, plan: P) -> None:
        raise NotImplementedError

    def _close(self, plan: P) -> None:
        """Release what the plan holds."""
        raise NotImplementedError

    def document(self) -> dict[str, Any]:
        """The state document.

        `run` is a random mark each scan gets as it starts, so a reader can tell one scan from the next.
        """
        with self._guard:
            return self._snapshot()

    def _final(self) -> dict[str, Any]:
        """The document of a scan that just ended, read while it still holds the lock."""
        return self.document()

    def _snapshot(self) -> dict[str, Any]:
        """The progress as the state document holds it, read under the guard the caller holds."""
        return dataclasses.asdict(self._progress)

    def start(self) -> dict[str, Any]:
        """Start a scan in the background and answer its state document, with the refusals of `begin`."""
        self.begin()
        return self.document()

    def begin(self, **started: Any) -> ScanHandle:
        """Check what the scan needs and start it in the background, handing back the scan it started.

        `started` sets the fields of the new run's document that only the caller knows.
        It raises `SuspectError` with 409 while a scan runs, 503 naming what is missing, and 502 for a failed read.
        """
        if not self._configured():
            raise SuspectError(503, self._unconfigured)
        if not self._lock.acquire(blocking=False):
            raise SuspectError(409, f"A {self.name} is already running")
        handle = ScanHandle()
        plan: P | None = None
        with self._guard:
            previous = self._progress
            previous_thread = self._thread
            closed = self._closed
            if not closed:
                run = self._started(uuid.uuid4().hex)
                self._progress = dataclasses.replace(run, started_at=state.now(), **started)
                self._current = handle
        if closed:
            self._lock.release()
            raise SuspectError(503, f"The app is shutting down, so no {self.name} starts")
        try:
            plan = self._prepare()
            plan.stop = handle.stop
            thread = threading.Thread(target=self._run, args=(plan, handle), name=self.thread_name, daemon=True)
            with self._guard:
                handle.thread = thread
                self._thread = thread
                thread.start()
        except BaseException:
            if plan is not None:
                with contextlib.suppress(Exception):
                    self._close(plan)
            with self._guard:
                handle.ended = True
                handle.thread = None
                self._thread = previous_thread
                self._progress = previous
            self._lock.release()
            raise
        return handle

    def stop(self, run: str | None = None) -> dict[str, Any]:
        """Ask the scan to stop after its current request. It raises `SuspectError` with 409 where none runs.

        A `run` that is given names the scan to stop, and another one that runs meanwhile is refused with 409 too.
        The answer is read before the guard is released, so it is always of the scan asked to stop.
        """
        with self._guard:
            handle = self._current
            if handle is None or handle.ended:
                raise SuspectError(409, f"No {self.name} is running")
            if run is not None and run != self._progress.run:
                raise SuspectError(409, f"Another {self.name} is running")
            handle.stop.set()
            return self._snapshot()

    def join(self, timeout: float | None = None) -> None:
        """Wait for the latest scan's thread, which the app's shutdown does within its deadline."""
        with self._guard:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def begin_shutdown(self) -> None:
        """Refuse every later start and ask a running scan to stop, which also frees a tick waiting on it."""
        with self._guard:
            self._closed = True
            handle = self._current
            if handle is not None and not handle.ended:
                handle.stop.set()

    def _run(self, plan: P, handle: ScanHandle) -> None:
        outcome: str | None = FAILED
        message: str | None = f"The {self.name} ended unexpectedly"
        try:
            try:
                self._scan(plan)
                outcome, message = FINISHED, None
            except EndedError as ended:
                outcome, message = ended.outcome, ended.message
            except StoppedError:
                outcome, message = STOPPED, None
            except ScanEndedError as error:
                outcome, message = FAILED, str(error)
            except (ReadFailedError, psycopg.Error, OSError, ValueError) as error:
                outcome, message = FAILED, str(error) or type(error).__name__
            except Exception as error:
                outcome, message = FAILED, f"The {self.name} crashed: {type(error).__name__}"
        finally:
            with contextlib.suppress(Exception):
                self._close(plan)
            with self._guard:
                self._progress.end(outcome or FAILED, message)
                handle.ended = True
            try:
                handle.final = self._final()
            finally:
                self._lock.release()

    def _set(self, **changes: Any) -> None:
        with self._guard:
            for name, value in changes.items():
                setattr(self._progress, name, value)

    def _add(self, **amounts: int) -> None:
        with self._guard:
            for name, amount in amounts.items():
                setattr(self._progress, name, getattr(self._progress, name) + amount)

    @staticmethod
    def _checkpoint(plan: Plan) -> None:
        if plan.stop.is_set():
            raise StoppedError
