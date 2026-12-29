"""The run machinery every run kind shares, and the merge flow built on it.

A run of any kind is one `merge_journal` row and executes on one background thread.
Only one run of any kind is active at a time.
`Run`, `RunKind`, and `RunManager` hold what the kinds share: the thread, Stop, the state document, the run reads, and
the startup sweep.
A merge run is one anchor, some people to merge into it, and some loose faces to assign to it.
With neither, it only names or hides the anchor.
Its every write is preceded by a journal row and followed by a re-read of Immich's assignments from the database.
"""

import threading
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, ClassVar, Literal, Protocol, TypeVar

from immich_merge import state
from immich_merge.immich_client import BulkIdResult, ImmichError, check_uuid, has_permission
from immich_merge.state import UserState
from immich_merge.tested_versions import write_refusal
from immich_merge.workbench import FaceRow, MergeFace, MergePerson, MergeView, OutlierFace, Workbench

Mode = Literal["live", "dry_run"]
_T = TypeVar("_T")
FACE_GROUP = 50
PAYLOAD_VERSION = 2
# Reasons a requested id was not sent.
GONE = "gone"
ASSIGNED_SINCE = "assigned_since"
STOPPED = "stopped"
ANCHOR_GONE = "anchor_gone"
EARLIER_FAILURE = "earlier_failure"


class RunRefused(Exception):  # noqa: N818 - the name is the API's vocabulary for a refused request
    """A run request of any kind that cannot start; status is the HTTP status the API answers with."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class MergeExecutor(Protocol):
    """The writes a merge makes; `ImmichClient` is the live one."""

    def merge_people(self, ids: list[str]) -> list[BulkIdResult]:
        """Merge every id after the first into the first and answer each id."""
        ...

    def reassign_face(self, person_id: str, face_id: str) -> object:
        """Put one face on a person; the answer is not read."""
        ...

    def update_person(self, person_id: str, fields: dict[str, Any]) -> object:
        """Change fields of a person; the answer is not read."""
        ...

    def close(self) -> None:
        """Release resources."""
        ...


class UndoExecutor(Protocol):
    """The writes an undo makes; `ImmichClient` is the live one."""

    def create_person(self, fields: dict[str, Any]) -> str:
        """Create a person and answer its id."""
        ...

    def update_person(self, person_id: str, fields: dict[str, Any]) -> object:
        """Change fields of a person; the answer is not read."""
        ...

    def reassign_face(self, person_id: str, face_id: str) -> object:
        """Put one face on a person; the answer is not read."""
        ...

    def delete_person(self, person_id: str) -> None:
        """Delete a person, which leaves its faces unassigned."""
        ...

    def close(self) -> None:
        """Release resources."""
        ...


class LiveExecutor(MergeExecutor, UndoExecutor, Protocol):
    """The writes of a merge and of its undo, so that one factory serves both."""


class DryRunExecutor:
    """Answers success for every id and face and calls nothing."""

    def merge_people(self, ids: list[str]) -> list[BulkIdResult]:
        return [BulkIdResult(item, True) for item in ids]

    def reassign_face(self, person_id: str, face_id: str) -> None:
        return None

    def update_person(self, person_id: str, fields: dict[str, Any]) -> None:
        return None

    def close(self) -> None:
        return None


class Halt(Exception):  # noqa: N818 - control flow inside a run, which `Run` catches
    """Ends a run early with an outcome and the reason the remaining items were not attempted."""

    def __init__(self, outcome: str, reason: str, error: str | None = None, *, after: str | None = None) -> None:
        super().__init__(error or reason)
        self.outcome = outcome
        self.reason = reason
        self.error = error
        self.after = after


def _state_document(
    journal_id: int,
    kind: str,
    mode: str | None,
    outcome: str | None,
    fields: dict[str, Any],
    times: tuple[str | None, str | None],
) -> dict[str, Any]:
    """A state document: the fields every kind shares around the kind's own, with its start and finish times."""
    return {
        "run_id": str(journal_id),
        "journal_id": journal_id,
        "kind": kind,
        "state": "running" if outcome is None else "done",
        "mode": mode,
        "outcome": outcome,
        **fields,
        "started_at": times[0],
        "finished_at": times[1],
    }


class Run(ABC):
    """One run of some kind executing on a background thread, with the machinery every kind shares.

    A kind subclasses it, names itself in `kind`, and supplies its per-item steps in `_execute`.
    It also supplies the outcome of a run that reached its end in `_ended`, and the results its journal row stores in
    `results`.
    `_fields` gives the fields its state document adds to the shared ones.
    `_halted` and `_crashed` say what a halt or an unexpected failure leaves of the items not yet settled.
    The steps call `check_stop` between items and raise `Halt` to end the run early.
    The run then sets its row's outcome.
    A process that ends mid-run never sets it, so the startup sweep closes that row instead.
    """

    kind: ClassVar[str]
    noun: ClassVar[str] = ""

    def __init__(self, *, journal_id: int, started_at: str, mode: Mode, user: UserState) -> None:
        self.journal_id = journal_id
        self._started_at = started_at
        self._finished_at: str | None = None
        self._mode: Mode = mode
        self._user = user
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._finished = threading.Event()
        self._outcome: str | None = None
        self._error: str | None = None

    @property
    def running(self) -> bool:
        return not self._finished.is_set()

    @property
    def owner_id(self) -> str:
        return self._user.owner_id

    def start(self) -> None:
        """Begin executing on a background thread."""
        self._thread = threading.Thread(target=self._run, name=f"{self.kind}-{self.journal_id}", daemon=True)
        self._thread.start()

    def request_stop(self) -> None:
        """Ask the run to end at its next `check_stop`."""
        self._stop.set()

    def check_stop(self) -> None:
        """End the run with outcome `stopped` where a stop was requested."""
        if self._stop.is_set():
            raise Halt("stopped", STOPPED)

    def snapshot(self) -> dict[str, Any]:
        """The state document: the fields every kind shares around the kind's own."""
        with self._lock:
            outcome, finished = self._outcome, self._finished_at
        fields = self._fields()
        return _state_document(self.journal_id, self.kind, self._mode, outcome, fields, (self._started_at, finished))

    @abstractmethod
    def results(self) -> dict[str, Any]:
        """The part of the state document that the journal also stores."""

    @abstractmethod
    def _fields(self) -> dict[str, Any]:
        """The kind's own fields of the state document."""

    @abstractmethod
    def _execute(self) -> None:
        """Take every item's steps, raising `Halt` to end early."""

    @abstractmethod
    def _ended(self) -> str:
        """The outcome of a run whose steps all ran."""

    @abstractmethod
    def _halted(self, reason: str) -> None:
        """Settle what a `Halt` left unsettled, giving `reason` for each item not attempted."""

    @abstractmethod
    def _crashed(self, error: Exception) -> None:
        """Settle what an unexpected failure left unsettled."""

    @abstractmethod
    def _close(self) -> None:
        """Release what the run held, before its outcome is journaled."""

    def _run(self) -> None:
        """Take the steps, release what the run held, journal the outcome, and only then free the slot.

        Every failure is added to the error after any recorded before it, so the run's first cause is kept.
        Where it raised before the outcome was decided, the run ends as `failed`, journaled and freeing the slot.
        The outcome and the freed slot are set together under the lock, so a reader that sees one sees the other.
        """
        try:
            outcome = self._steps()
        except Exception as error:
            outcome = "failed"
            self._add_error(f"{type(error).__name__}: {error}")
        try:
            self._close()
        except Exception as error:
            self._add_error(f"Releasing the run failed: {type(error).__name__}: {error}")
        try:
            finished = state.finish_merge(self._user, self.journal_id, outcome, self.results())
        except Exception as error:  # the journal is the record, so a failure to write it is reported in the document
            finished = state.now()
            self._add_error(f"The journal could not be written: {error}")
        with self._lock:
            self._outcome, self._finished_at = outcome, finished
            self._finished.set()

    def _steps(self) -> str:
        """Take the kind's steps and settle what a halt or a failure left, and answer the outcome."""
        try:
            self._execute()
            return self._ended()
        except Halt as halt:
            if halt.error is not None:
                self._add_error(halt.error)
            if halt.after is not None:
                self._add_error(halt.after)
            self._halted(halt.reason)
            return halt.outcome
        except Exception as error:  # any other failure ends the run with the cause recorded
            self._add_error(f"{type(error).__name__}: {error}")
            self._crashed(error)
            return "failed"

    def _add_error(self, text: str) -> None:
        """Add a failure, capped at 500 characters, after any recorded before it."""
        with self._lock:
            text = text[:500]
            self._error = text if self._error is None else f"{self._error}; then {text}"


class Closable(Protocol):
    """What a run's executor gives the journal start."""

    def close(self) -> None:
        """Release resources."""
        ...


@dataclass(frozen=True)
class FaceSend:
    """What sending a group of faces left: the faces whose write was sent, the failure that ended it, and its kind."""

    sent: list[str]
    error: str | None
    hard: bool

    @property
    def unanswered(self) -> str | None:
        """The face whose own call ended in a 5xx or a transport error, so its write may still land."""
        return self.sent[-1] if self.error is not None and not self.hard and self.sent else None


@dataclass(frozen=True)
class FaceMove:
    """A verified move of faces from one person to another, and where its run records each step.

    `source_id` is None where the faces are on no person.
    `holding_id` then names a hidden holding person, whose faces count as on no person too.
    `read` re-reads before a group and ends the run where the move cannot go on.
    `skip` takes a face that is not on the source, and whether the store holds it.
    `target_label` names the target where a face is found elsewhere after its call.
    `sent`, `checked`, and `landed` are called with the run's lock held.
    `checked` takes the target and the source as the verifying re-read shows them.
    """

    source_id: str | None
    target_id: str
    target_label: str
    reassign: Callable[[str, str], object]
    read: Callable[[list[str]], MergeView]
    skip: Callable[[str, bool], None]
    sent: Callable[[list[str]], None]
    checked: Callable[[MergePerson | None, MergePerson | None], None]
    landed: Callable[[set[str]], None]
    holding_id: str | None = None

    @property
    def origin_id(self) -> str | None:
        """The person to re-read for the faces not yet sent: the source, or else the holding person."""
        return self.source_id or self.holding_id

    def still_there(self, view: MergeView) -> set[str]:
        """The faces a re-read shows where the move takes them from."""
        person = None if self.origin_id is None else view.people.get(self.origin_id)
        found: set[str] = set() if person is None else set(person.face_ids)
        if self.source_id is None:
            found |= {face for face, known in view.faces.items() if known.person_id is None}
        return found


class JournaledRun(Run):
    """A run whose every write is journaled as in flight before it is sent, which a crash then reads back.

    It holds the ids being sent, those of them not yet sent, and every id the run has settled.
    A kind gives the failure record and the remainder of an interrupted run in `_failed_with` and `_skip_rest`.
    """

    def __init__(
        self,
        *,
        journal_id: int,
        started_at: str,
        mode: Mode,
        user: UserState,
        anchor_id: str,
        workbench: Workbench,
        settled: Collection[str] = (),
    ) -> None:
        super().__init__(journal_id=journal_id, started_at=started_at, mode=mode, user=user)
        self._anchor_id = anchor_id
        self._workbench = workbench
        self._in_flight: list[dict[str, str]] = []
        self._unsent: set[str] = set()
        self._settled: set[str] = set(settled)

    @abstractmethod
    def _failed_with(self, item_id: str, kind: str, error: str) -> None:
        """Record a failure for an item and settle it."""

    @abstractmethod
    def _skip_rest(self, reason: str) -> None:
        """Record every item not yet settled as not attempted, with the reason."""

    def _flight(self) -> list[dict[str, str]]:
        """The ids whose write may have reached Immich: those in flight that were sent."""
        with self._lock:
            return [item for item in self._in_flight if item["id"] not in self._unsent]

    def _save(self, flight: list[dict[str, str]] | None = None) -> None:
        """Write the results with the given in-flight ids, or the current ones."""
        with self._lock:
            flight = list(self._in_flight) if flight is None else flight
        state.save_merge_results(self._user, self.journal_id, {**self.results(), "in_flight": flight})

    def _begin_write(self, items: list[dict[str, str]]) -> None:
        """Journal the ids about to be sent as in flight, and only then hold them in memory as in flight and unsent.

        A face group journals its faces before its first request, so it costs one write, not one per face.
        A crash may then list a face never sent as in flight, but never lists a face that was sent as unsent.
        """
        self._save(items)
        with self._lock:
            self._in_flight = items
            self._unsent = {item["id"] for item in items}

    def _mark_sent_all(self) -> None:
        with self._lock:
            self._unsent = set()

    def _mark_sent(self, item_id: str) -> None:
        """Count one id as sent; the journal already lists it as in flight."""
        with self._lock:
            self._unsent.discard(item_id)

    def _land(self) -> None:
        """Clear the in-flight ids once each is settled, so the final results list none."""
        with self._lock:
            self._in_flight = []
            self._unsent = set()

    def _land_saved(self) -> None:
        """Clear the in-flight ids once each is settled, and journal that."""
        self._land()
        self._save()

    def _read_anchor(self, faces: Sequence[str] = (), *, every_face: bool = False) -> MergeView:
        """Re-read the anchor and the given faces in one step; the run ends where the anchor no longer exists.

        Immich makes the first id that passes its access check the target, so a missing anchor is never sent.
        `every_face` reads each face of the anchor too, including those the store leaves out.
        """
        view = self._workbench.merge_view(
            [self._anchor_id], faces, every_face_of=[self._anchor_id] if every_face else ()
        )
        if self._anchor_id not in view.people:
            raise Halt("failed", ANCHOR_GONE, "The anchor person no longer exists in Immich")
        return view

    def _write_once(self, item: dict[str, str], send: Callable[[], _T]) -> _T:
        """Journal one write as in flight, mark it sent, and send it.

        The call's own error propagates for the caller to record.
        """
        self._begin_write([item])
        self._mark_sent_all()
        return send()

    def _settle_in_flight(self, error: Exception) -> None:
        """Fail the ids in flight that were sent and are not settled, as unverified, and clear the in-flight ids."""
        with self._lock:
            flight, self._in_flight = self._in_flight, []
            unsent = self._unsent
        for item in flight:
            with self._lock:
                skip = item["id"] in self._settled or item["id"] in unsent
            if not skip:
                self._failed_with(item["id"], item["kind"], f"unverified: {error}")

    def _halted(self, reason: str) -> None:
        self._skip_rest(reason)
        self._land()

    def _crashed(self, error: Exception) -> None:
        self._settle_in_flight(error)
        self._skip_rest(EARLIER_FAILURE)
        self._land()

    def _send_faces(self, target_id: str, faces: list[str], reassign: Callable[[str, str], object]) -> FaceSend:
        """Journal a group of faces as in flight and put each on the person, one at a time, in order.

        A refusal ends the group as a hard failure and records the face as failed.
        A 5xx or a transport error may follow a move that landed, so that face counts as sent.
        The caller's re-read then decides.
        """
        self._begin_write([{"id": face, "kind": "face"} for face in faces])
        sent: list[str] = []
        send_error: str | None = None
        hard = False
        for face in faces:
            self._mark_sent(face)
            try:
                reassign(target_id, face)
            except ImmichError as error:
                send_error = str(error)
                if error.refused:
                    hard = True
                    self._failed_with(face, "face", send_error)
                else:
                    sent.append(face)
                break
            sent.append(face)
        return FaceSend(sent, send_error, hard)

    def _set_feature_face(
        self, update: Callable[[str, dict[str, Any]], object], person_id: str, face_id: str, asset_id: str
    ) -> str:
        """Set a person's cover and verify it, and settle the write at once; the status is `restored` or `failed`.

        A 5xx or a transport error leaves the re-read to decide.
        """
        item = {"id": person_id, "kind": "feature_face", "action": "update"}
        refused = False
        lead = "verification failed"
        try:
            self._write_once(item, lambda: update(person_id, {"featureFaceAssetId": asset_id}))
        except ImmichError as error:
            refused = error.refused
            lead = failure_text(error)
        status = "restored"
        if refused:
            self._failed_with(person_id, "feature_face", lead)
            status = "failed"
        elif self._mode == "live":
            person = self._workbench.merge_view([person_id], []).people.get(person_id)
            if person is None or person.feature_face_id != face_id:
                self._failed_with(person_id, "feature_face", f"{lead}: the feature face is not the recorded one")
                status = "failed"
        self._land_saved()
        return status

    def _move_verified(self, move: FaceMove, group: list[str]) -> set[str]:
        """Send the faces of a group that a re-read shows on the source now, and verify each landed on the target.

        It answers the faces that verified there.
        A 5xx or a transport error on a face does not end the run when the re-read shows it landed.
        The faces after it then follow.
        A face that is elsewhere after its call is a mismatch that ends the run.
        A face that no longer exists is recorded as failed, as in a merge, and the run goes on.
        """
        view = move.read(group)
        on_source = move.still_there(view)
        sendable: list[str] = []
        for face in group:
            if face in on_source:
                sendable.append(face)
            else:
                move.skip(face, face in view.faces)
        if not sendable:
            self._land_saved()
            return set()
        outcome = self._send_faces(move.target_id, sendable, move.reassign)
        with self._lock:
            move.sent(outcome.sent)
        hard, send_error = outcome.hard, outcome.error
        landed: set[str] = set()
        if self._mode == "dry_run":
            landed = set(outcome.sent)
        elif outcome.sent:
            both = [person for person in (move.target_id, move.origin_id) if person is not None]
            after = self._workbench.merge_view(both, outcome.sent, every_face_of=both)
            target = after.people.get(move.target_id)
            held: set[str] = set(target.face_ids) if target is not None else set()
            source = None if move.source_id is None else after.people.get(move.source_id)
            kept = move.still_there(after)
            with self._lock:
                move.checked(target, source)
            for face in outcome.sent:
                if face in held:
                    landed.add(face)
                elif face in after.faces or face in kept:
                    hard = True
                    send_error = send_error or f"a face is not on {move.target_label} after the call"
                    error = f"verification failed: the face is not on {move.target_label}"
                    if face == outcome.unanswered and face in kept:
                        error = f"unverified: {outcome.error}"
                    self._failed_with(face, "face", error)
                else:
                    self._failed_with(face, "face", "verification failed: the face no longer exists")
        with self._lock:
            self._settled |= landed
            move.landed(landed)
        self._land_saved()
        if hard:
            raise Halt("failed", EARLIER_FAILURE, send_error)
        rest = sendable[len(outcome.sent) :]
        if rest:
            landed |= self._move_verified(move, rest)
        return landed


def failure_text(error: ImmichError) -> str:
    """How a failed write reads: Immich's own refusal, or `unverified` where the call may still have landed."""
    return str(error) if error.refused else f"unverified: {error}"


def landed_by_order(groups: Iterable[Sequence[str]], there: Collection[str]) -> set[str]:
    """The faces of the groups in flight that must have landed, since one sent after them in the same group did.

    A group is sent one face at a time, and a face follows only once the one before it was answered.
    `there` holds the faces found where their group was sent.
    A face of one group proves nothing about another, since each went out in a run of its own.
    """
    landed: set[str] = set()
    for sent in groups:
        landed.update(sent[: max((index for index, face in enumerate(sent) if face in there), default=0)])
    return landed


def held_document(held_id: str, kind: str, work: str, mode: Mode, started_at: str) -> dict[str, Any]:
    """What `RunManager.current` answers while work that is not a journaled run holds the slot.

    It has the shared fields of a state document, with `run_id` and `journal_id` None, since no journal row backs it.
    So a reader tells it from a run, which it cannot read by id, and from a slot that is free, which answers nothing.
    `held_id` tells one holding of the slot from the next, and `work` names it in the words the 409 refusal uses.
    """
    return {
        "run_id": None,
        "journal_id": None,
        "held_id": held_id,
        "kind": kind,
        "state": "running",
        "mode": mode,
        "outcome": None,
        "work": work,
        "started_at": started_at,
        "finished_at": None,
    }


def _article(noun: str) -> str:
    """The indefinite article for a noun of the run vocabulary, by its first letter."""
    return "An" if noun[:1].lower() in "aeiou" else "A"


def _chunk_count(people: int, chunk_size: int) -> int:
    return -(-people // chunk_size)


def _results_document(
    totals: tuple[int, int],
    done: dict[str, int],
    chunk: dict[str, int],
    merged: list[dict[str, str]],
    failed: list[dict[str, str]],
    not_attempted: list[dict[str, str]],
    error: str | None,
    anchor_update: dict[str, Any] | None,
) -> dict[str, Any]:
    """The part of the state document that the journal also stores, which has no in-flight ids."""
    return {
        "totals": {"people": totals[0], "faces": totals[1]},
        "done": done,
        "chunk": chunk,
        "merged": merged,
        "failed": failed,
        "not_attempted": not_attempted,
        "error": error,
        "anchor_update": anchor_update,
    }


@dataclass(frozen=True)
class AnchorUpdate:
    """What a merge request asks for on its target after the merge: a name, and whether to hide it in Immich."""

    name: str | None
    hide: bool

    def as_json(self) -> dict[str, Any]:
        return {"name": self.name, "hide": self.hide}


def _initial_update(update: AnchorUpdate | None) -> dict[str, Any] | None:
    """The outcome of the update before it runs.

    `sent` holds the fields the update carried, and `dropped` each requested field left out with its reason.
    """
    if update is None:
        return None
    return {**update.as_json(), "status": "pending", "sent": None, "dropped": []}


def _initial_results(
    people: int,
    faces: int,
    chunk_size: int,
    not_attempted: list[dict[str, str]],
    anchor_update: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The results of a run that has sent nothing yet."""
    document = _results_document(
        (people, faces),
        {"people_merged": 0, "faces_assigned": 0},
        {"index": 0, "count": _chunk_count(people, chunk_size)},
        [],
        [],
        not_attempted,
        None,
        anchor_update,
    )
    return {**document, "kept": [], "in_flight": []}


class MergeRun(JournaledRun):
    """One merge request executing on a background thread."""

    kind: ClassVar[str] = state.MERGE_KIND

    def __init__(
        self,
        *,
        journal_id: int,
        started_at: str,
        mode: Mode,
        anchor_id: str,
        people: Sequence[MergePerson],
        faces: Sequence[MergeFace],
        not_attempted: list[dict[str, str]],
        chunk_size: int,
        executor: MergeExecutor,
        workbench: Workbench,
        user: UserState,
        anchor_update: AnchorUpdate | None = None,
        anchor_hidden: bool = False,
    ) -> None:
        super().__init__(
            journal_id=journal_id,
            started_at=started_at,
            mode=mode,
            user=user,
            anchor_id=anchor_id,
            workbench=workbench,
            settled={item["id"] for item in not_attempted},
        )
        self._update = anchor_update
        self._anchor_hidden = anchor_hidden
        self._update_outcome = _initial_update(anchor_update)
        self._people = list(people)
        self._faces = list(faces)
        self._chunk_size = chunk_size
        self._executor = executor
        self._done = {"people_merged": 0, "faces_assigned": 0}
        self._chunk = {"index": 0, "count": _chunk_count(len(self._people), chunk_size)}
        self._merged: list[dict[str, str]] = []
        self._failed: list[dict[str, str]] = []
        self._kept: list[str] = []
        self._not_attempted: list[dict[str, str]] = list(not_attempted)

    def results(self) -> dict[str, Any]:
        """The part of the state document that the journal also stores, and the `kept` people, which only it holds."""
        with self._lock:
            document = _results_document(
                (len(self._people), len(self._faces)),
                dict(self._done),
                dict(self._chunk),
                list(self._merged),
                list(self._failed),
                list(self._not_attempted),
                self._error,
                None if self._update_outcome is None else dict(self._update_outcome),
            )
            return {**document, "kept": list(self._kept)}

    def _fields(self) -> dict[str, Any]:
        in_flight = self._flight()
        with self._lock:
            held = {item["id"] for item in in_flight} | self._settled
            unsent = [
                {"id": item.id, "kind": kind}
                for items, kind in ((self._people, "person"), (self._faces, "face"))
                for item in items
                if item.id not in held
            ]
        results = self.results()
        del results["kept"]
        return {
            "anchor_id": self._anchor_id,
            **results,
            "in_flight": in_flight,
            "unsent": unsent,
            "people": _people_summary(self._people),
            "payload_version": PAYLOAD_VERSION,
            **self._undo_state().as_json(),
        }

    def _undo_state(self) -> state.UndoState:
        """How far this merge is undone, which only a finished merge can be."""
        with self._lock:
            finished = self._outcome is not None
        if not finished:
            return state.UndoState(None, None)
        return state.undo_state(self._user, self.journal_id)

    def _record(self, bucket: list[dict[str, str]], item_id: str, kind: str, key: str, value: str | None) -> None:
        entry = {"id": item_id, "kind": kind}
        if key:
            entry[key] = value or ""
        with self._lock:
            bucket.append(entry)
            self._settled.add(item_id)

    def _merged_ok(self, item_id: str, kind: str) -> None:
        self._record(self._merged, item_id, kind, "", None)
        with self._lock:
            self._done["people_merged" if kind == "person" else "faces_assigned"] += 1

    def _person_failed(self, person: MergePerson, error: str, view: MergeView | None, *, answered: bool) -> None:
        """Record a failed person, and that it was `kept` where Immich answered and it still holds a face it had."""
        self._failed_with(person.id, "person", error)
        kept = view is not None and any(
            (face := view.faces.get(item)) is not None and face.person_id == person.id for item in person.face_ids
        )
        if answered and kept:
            with self._lock:
                self._kept.append(person.id)

    def _failed_with(self, item_id: str, kind: str, error: str) -> None:
        self._record(self._failed, item_id, kind, "error", error)
        if kind == "anchor":
            self._set_update_status("unverified" if error.startswith("unverified") else "failed")

    def _set_update_status(self, status: str) -> None:
        with self._lock:
            if self._update_outcome is not None:
                self._update_outcome["status"] = status

    def _ended(self) -> str:
        with self._lock:
            partial = bool(self._failed or self._not_attempted)
        return "partial" if partial else ("simulated" if self._mode == "dry_run" else "completed")

    def _close(self) -> None:
        self._executor.close()

    def _skip_rest(self, reason: str) -> None:
        for person in self._people:
            if person.id not in self._settled:
                self._record(self._not_attempted, person.id, "person", "reason", reason)
        for face in self._faces:
            if face.id not in self._settled:
                self._record(self._not_attempted, face.id, "face", "reason", reason)
        with self._lock:
            pending = self._update_outcome is not None and self._update_outcome["status"] == "pending"
        if pending:
            self._set_update_status("not_attempted")

    def _require_anchor(self, faces: list[str] | None = None) -> dict[str, MergeFace]:
        return self._read_anchor(faces or []).faces

    def _execute(self) -> None:
        size = self._chunk_size
        chunks = [self._people[start : start + size] for start in range(0, len(self._people), size)]
        for index, chunk in enumerate(chunks, start=1):
            self.check_stop()
            self._require_anchor()
            with self._lock:
                self._chunk["index"] = index
            self._merge_chunk(chunk)
        groups = [self._faces[start : start + FACE_GROUP] for start in range(0, len(self._faces), FACE_GROUP)]
        for group in groups:
            self.check_stop()
            current = self._require_anchor([face.id for face in group])
            self._assign_group(group, current)
        self._update_anchor()

    def _update_anchor(self) -> None:
        """Name and hide the target in one update, once everything else has run and nothing stopped or halted it.

        The update is journaled as in flight before it is sent, as every write is.
        A refusal ends it as failed, and a 5xx or a transport error leaves the re-read to decide.
        A live update is verified by a re-read, which also brings the workbench's store up to date.
        """
        with self._lock:
            pending = self._update_outcome is not None and self._update_outcome["status"] == "pending"
        if not pending or self._update is None:
            return
        self.check_stop()
        current = self._read_anchor().people[self._anchor_id]
        fields, sent, dropped = self._plan_update(self._update, current)
        if fields:
            self.check_stop()
        with self._lock:
            assert self._update_outcome is not None
            self._update_outcome["dropped"] = dropped
            self._update_outcome["sent"] = sent or None
        if not fields:
            self._set_update_status("unchanged")
            self._save()
            return
        item = {"id": self._anchor_id, "kind": "anchor"}
        refused: str | None = None
        unknown: str | None = None
        try:
            self._write_once(item, lambda: self._executor.update_person(self._anchor_id, fields))
        except ImmichError as error:
            if error.refused:
                refused = str(error)
            else:
                unknown = f"unverified: {error}"
        if refused is not None:
            self._failed_with(self._anchor_id, "anchor", refused)
        elif self._mode == "dry_run":
            self._set_update_status("would_send")
        else:
            problems = self._update_problem(fields)
            if not problems:
                self._set_update_status("sent")
            else:
                if unknown is None:
                    with self._lock:
                        assert self._update_outcome is not None
                        kept = {key: value for key, value in sent.items() if key not in problems}
                        self._update_outcome["sent"] = kept or None
                text = unknown or f"unverified: Immich accepted the update, but {' and '.join(problems.values())}"
                self._failed_with(self._anchor_id, "anchor", text)
        self._land_saved()

    def _plan_update(
        self, update: AnchorUpdate, current: MergePerson
    ) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, str]]]:
        """The body to send, the fields it holds, and each requested field dropped with its reason.

        It is built from the anchor as just re-read, so a name or a hidden flag set before that read is kept.
        Immich has no conditional update, so an edit made between that read and the write is overwritten.
        """
        fields: dict[str, Any] = {}
        sent: dict[str, Any] = {}
        dropped: list[dict[str, str]] = []
        if update.name:
            if current.name:
                dropped.append({"field": "name", "reason": "named_since"})
            else:
                fields["name"] = sent["name"] = update.name
        if update.hide:
            if current.is_hidden:
                reason = "already_hidden" if self._anchor_hidden else "hidden_since"
                dropped.append({"field": "hide", "reason": reason})
            else:
                fields["isHidden"] = True
                sent["hide"] = True
        return fields, sent, dropped

    def _update_problem(self, fields: dict[str, Any]) -> dict[str, str]:
        """Each field the target does not hold now, by its key in `sent`, with why; empty where it holds them all."""
        try:
            anchor = self._read_anchor().people[self._anchor_id]
        except Halt:
            self._failed_with(self._anchor_id, "anchor", "unverified: the anchor no longer exists")
            raise
        problems: dict[str, str] = {}
        if "name" in fields and anchor.name != fields["name"]:
            problems["name"] = "the name is not the requested one"
        if "isHidden" in fields and not anchor.is_hidden:
            problems["hide"] = "the person is not hidden"
        return problems

    def _merge_chunk(self, chunk: list[MergePerson]) -> None:
        ids = [person.id for person in chunk]
        self._begin_write([{"id": item, "kind": "person"} for item in ids])
        self._mark_sent_all()
        answers: list[BulkIdResult] | None = None
        send_error: str | None = None
        answered = True
        try:
            answers = self._executor.merge_people([self._anchor_id, *ids])
        except ImmichError as error:
            send_error = str(error)
            answered = error.refused
        by_id = {answer.id: answer for answer in answers or []}
        if answers is not None:
            anchor_answer = by_id.get(self._anchor_id)
            problem = (
                "the anchor's own result is missing"
                if anchor_answer is None
                else None
                if anchor_answer.success
                else f"the anchor's own result failed: {anchor_answer.error or 'unknown'}"
            )
            if problem is not None:
                for item in ids:
                    self._failed_with(item, "person", f"unverified: {problem}")
                raise Halt("failed", EARLIER_FAILURE, f"Stopped, {problem}")
        hard = send_error is not None
        view = (
            None
            if self._mode == "dry_run"
            else self._workbench.merge_view(
                [self._anchor_id, *ids], [face for person in chunk for face in person.face_ids]
            )
        )
        if view is not None and self._anchor_id not in view.people:
            for item in ids:
                self._failed_with(item, "person", "unverified: the anchor no longer exists")
            raise Halt("failed", ANCHOR_GONE, "The anchor person no longer exists in Immich")
        for person in chunk:
            answer = by_id.get(person.id)
            if answers is not None and answer is None:
                self._person_failed(person, "missing from Immich's answer", view, answered=answered)
                continue
            if answer is not None and not answer.success:
                self._person_failed(person, answer.error or "unknown", view, answered=answered)
                continue
            problem = None if view is None else _unmerged(person, view.people, view.faces, self._anchor_id)
            if problem is None:
                self._merged_ok(person.id, "person")
            else:
                hard = True
                self._person_failed(person, send_error or f"verification failed: {problem}", view, answered=answered)
        self._land()
        self._save()
        with self._lock:
            failures = any(item["kind"] == "person" for item in self._failed)
        if failures:
            raise Halt("failed" if hard else "partial", EARLIER_FAILURE, send_error)

    def _assign_group(self, group: list[MergeFace], current: dict[str, MergeFace]) -> None:
        loose: list[MergeFace] = []
        for face in group:
            if face.id not in current:
                self._record(self._not_attempted, face.id, "face", "reason", GONE)
            elif current[face.id].person_id is not None:
                self._record(self._not_attempted, face.id, "face", "reason", ASSIGNED_SINCE)
            else:
                loose.append(face)
        outcome = self._send_faces(self._anchor_id, [face.id for face in loose], self._executor.reassign_face)
        sent = loose[: len(outcome.sent)]
        send_error, hard = outcome.error, outcome.hard
        if self._mode == "dry_run":
            for face in sent:
                self._merged_ok(face.id, "face")
        else:
            view = self._workbench.merge_view([self._anchor_id], [face.id for face in sent])
            if self._anchor_id not in view.people:
                for face in sent:
                    self._failed_with(face.id, "face", "unverified: the anchor no longer exists")
                raise Halt("failed", ANCHOR_GONE, "The anchor person no longer exists in Immich")
            for face in sent:
                now = view.faces.get(face.id)
                if now is None:
                    # A face deleted in Immich meanwhile was not assigned, but it says nothing wrong about the run.
                    self._failed_with(face.id, "face", "verification failed: the face no longer exists")
                elif now.person_id != self._anchor_id:
                    hard = True
                    send_error = send_error or "a face is not on the anchor after the call"
                    self._failed_with(face.id, "face", "verification failed: the face is not on the anchor")
                else:
                    self._merged_ok(face.id, "face")
        self._land()
        self._save()
        if hard:
            raise Halt("failed", EARLIER_FAILURE, send_error)
        rest = loose[len(sent) :]
        if rest:
            # A failed call that the re-read shows applied does not halt, so the unsent faces follow.
            self._assign_group(rest, self._require_anchor([face.id for face in rest]))


def _unmerged(
    person: MergePerson, people: dict[str, MergePerson], faces: dict[str, MergeFace], anchor_id: str
) -> str | None:
    """Why a person that Immich reported merged is not, or None when it is gone and its store faces are on the anchor.

    Only the faces the re-read holds are checked, so the count names those, not every face the journal recorded.
    """
    if person.id in people:
        return "the person still exists"
    checked = [face for face in person.face_ids if face in faces]
    off = [face for face in checked if faces[face].person_id != anchor_id]
    if off:
        return f"{len(off)} of its {len(checked)} store faces are not on the anchor"
    return None


@dataclass(frozen=True)
class MergeEnvironment:
    """What the manager needs from the app: live settings, the key's permissions, an executor factory, and the version.

    The server version is read as Immich reports it now, and is None when it cannot be read.
    """

    user: UserState
    settings: Callable[[], tuple[bool, int]]
    permissions: Callable[[], list[str] | None]
    live_executor: Callable[[], LiveExecutor]
    server_version: Callable[[], str | None]
    allow_untested_version: bool

    def gate(
        self, *, dry_run: bool, needs: Sequence[str], downgrades: Sequence[str], subject: str, purpose: str
    ) -> Mode:
        """Decide whether a request runs live, or raise `RunRefused` before anything is journaled.

        The `dry_run` setting makes it a dry run.
        Otherwise unreadable permissions refuse with 403, as does a key lacking a permission of `needs`.
        A key lacking one of `downgrades` makes it a dry run instead, which no version refuses.
        A live run is then refused on a version outside the tested range, unless that is allowed.
        `subject` and `purpose` word the refusals.
        """
        if dry_run:
            return "dry_run"
        permissions = self.permissions()
        if permissions is None:
            raise RunRefused(403, f"The API key's permissions could not be read, so whether it {subject} is unknown")
        if any(not has_permission(permissions, name) for name in downgrades):
            return "dry_run"
        missing = [name for name in needs if not has_permission(permissions, name)]
        if missing:
            raise RunRefused(403, f"The API key lacks {', '.join(missing)}, which {purpose} needs")
        refusal = write_refusal(self.server_version, self.allow_untested_version)
        if refusal is not None:
            raise RunRefused(403, refusal)
        return "live"


FoundBy = Mapping[str, Any]
"""Where a request says its candidates came from: its `source`, `candidates` or `groups`, and the `cap` shown."""


@dataclass(frozen=True)
class ProposalReader:
    """Reads what the tool had proposed for the people and faces a decision names, as its record holds it.

    A merge destroys this, so it is read before the first write to Immich.
    `photos` identifies the original file of each asset, and `model` names the face model, None where it is unknown.
    `holdings` answers the ids of the holding persons on record.
    A read that fails raises, so that the decision is refused rather than recorded without its evidence.
    """

    workbench: Workbench
    photos: Callable[[Sequence[str]], Mapping[str, state.Photo]]
    model: Callable[[], str | None]
    default_cap: Callable[[], float]
    holdings: Callable[[], Collection[str]]

    def shown(self, k: int, faces: Mapping[str, OutlierFace]) -> dict[str, dict[str, Any]]:
        """What the outlier ranking showed of each face, by face id, as the record of a confirmation holds it."""
        rows = [
            row
            for each in faces.values()
            for row in (each.face, each.closest_own_face, each.other.face if each.other else None)
            if row is not None
        ]
        photos = self.photos(sorted({row.asset_id for row in rows}))
        model = self.model()
        return {
            face_id: {
                "own_distance": each.own_distance,
                "k": k,
                "model": model,
                "face": _face_record(each.face, photos),
                "own_face": None if each.closest_own_face is None else _face_record(each.closest_own_face, photos),
                "other": None
                if each.other is None
                else {
                    "person_id": each.other.person_id,
                    "distance": each.other.distance,
                    "typical_distance": each.other.typical_distance,
                    "face": _face_record(each.other.face, photos),
                },
            }
            for face_id, each in faces.items()
        }

    def read(
        self, anchor_id: str, person_ids: Sequence[str], face_ids: Sequence[str], found_by: FoundBy | None
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """The proposal of each person and face, by kind and id, without those the face store cannot compare."""
        closest = self.workbench.closest_faces(anchor_id, person_ids, face_ids, self.holdings)
        if not closest:
            return {}
        assets = {
            face.asset_id
            for each in closest.values()
            for face in (each.face, each.anchor_face, each.other.face if each.other else None)
            if face is not None
        }
        photos = self.photos(sorted(assets))
        shared = {"model": self.model(), "default_distance_cap": self.default_cap(), "found_by": found_by}
        return {
            key: {
                "distance": each.distance,
                **shared,
                "face": _face_record(each.face, photos),
                "anchor_face": _face_record(each.anchor_face, photos),
                "other": None
                if each.other is None
                else {
                    "person_id": each.other.person_id,
                    "distance": each.other.distance,
                    "face": _face_record(each.other.face, photos),
                },
            }
            for key, each in closest.items()
        }


def _face_record(face: FaceRow, photos: Mapping[str, state.Photo]) -> dict[str, Any]:
    """A face as a record holds it: its photo's identity, and its box in the image size it was measured on."""
    return {
        "face_id": face.id,
        "asset_id": face.asset_id,
        **asdict(photos.get(face.asset_id, state.Photo())),
        "box": list(face.box),
        "image_width": face.image_width,
        "image_height": face.image_height,
    }


def start_journal(
    user: UserState,
    executor: Closable,
    anchor_id: str,
    payload: dict[str, Any],
    mode: Mode,
    results: dict[str, Any],
    kind: str,
    decisions: Sequence[state.Decision],
    unconfirmed: Sequence[str] = (),
    dismissed: Sequence[str] = (),
    released_run: int | None = None,
) -> tuple[int, str]:
    """Journal a run and the decisions that started it, and close its executor where they cannot be written."""
    try:
        return state.start_merge(
            user, anchor_id, payload, mode, results, kind, decisions, unconfirmed, dismissed, released_run
        )
    except BaseException:
        executor.close()
        raise


@dataclass(frozen=True)
class RunKind:
    """What the manager knows of one kind of run beyond the `Run` it starts: how its journal rows read and close.

    `document` answers a journal row's own fields of the kind's state document, given the user's handle and the
    row as `state.get_merge` reads it.
    Its last argument is False for a history listing, which reads no payload.
    `sweep` amends an open row's results as the startup sweep sets the row `interrupted`, or is None to keep them.
    """

    name: str
    document: Callable[[UserState, dict[str, Any], bool], dict[str, Any]]
    sweep: state.SweepHook | None = None


class RunManager:
    """Runs of every kind it is given, one at a time.

    It starts runs, keeps the ones started since the process began, and answers for older ones from the journal.
    It sweeps every kind's open rows at its construction, so every kind is given then.
    One serves every user, and a run read answers only for the owner of the handle it is given.
    Work that is not a journaled run can hold the same slot through `hold`.
    The one such work is the face detection request, whose rows in `immich_job_requests` it sweeps then too.
    """

    def __init__(self, config_dir: Path, kinds: Sequence[RunKind]) -> None:
        self._kinds = {kind.name: kind for kind in kinds}
        self._lock = threading.Lock()
        self._runs: dict[int, Run] = {}
        self._current: Run | None = None
        self._held: dict[str, Any] | None = None
        state.interrupt_open_merges(config_dir, {kind.name: kind.sweep for kind in kinds if kind.sweep is not None})
        state.unknown_pending_job_requests(config_dir)

    def knows(self, kind: str) -> bool:
        """Whether runs of the kind are run here."""
        return kind in self._kinds

    def launch(self, begin: Callable[[], Run]) -> dict[str, Any]:
        """Start the run that `begin` checks, journals, and builds, and answer its state document.

        `begin` runs under the manager's lock, once no run of any kind is active, so two requests never both start.
        It raises `RunRefused` to refuse the run, before it journals anything, and builds a run of a kind given here.
        """
        with self._lock:
            self._refuse_while_busy()
            run = begin()
            self._runs[run.journal_id] = run
            self._current = run
            run.start()
            return run.snapshot()

    @contextmanager
    def hold(self, kind: str, work: str, mode: Mode) -> Generator[str]:
        """Hold the slot for work that is not a journaled run, such as a request sent in chunks, until it ends.

        It refuses with 409 while a run of any kind is active or the slot is held.
        A start meanwhile is refused the same way, naming `work`.
        While it holds the slot, `current` answers the held document, of the given kind and mode.
        It yields that document's `held_id`.
        """
        with self._lock:
            self._refuse_while_busy()
            held_id = uuid.uuid4().hex
            self._held = held_document(held_id, kind, work, mode, state.now())
        try:
            yield held_id
        finally:
            with self._lock:
                self._held = None

    def _refuse_while_busy(self) -> None:
        """Refuse with 409 while a run is active or the slot is held; the caller holds the lock."""
        active = self._current
        if active is not None and active.running:
            noun = active.noun or active.kind
            raise RunRefused(409, f"{_article(noun)} {noun} run is active")
        if self._held is not None:
            work = self._held["work"]
            raise RunRefused(409, f"{_article(work)} {work} is active")

    def current(self) -> dict[str, Any] | None:
        """The active run's state document, whatever its kind, the held document while work holds the slot, or None."""
        with self._lock:
            run, held = self._current, self._held
        if run is not None and run.running:
            return run.snapshot()
        return None if held is None else dict(held)

    def get(self, user: UserState, run_id: str) -> dict[str, Any] | None:
        """A run's state document from memory or the journal, or None for an id the user has no run of."""
        if not run_id.isdecimal():
            return None
        journal_id = int(run_id)
        run = self._started(user, journal_id)
        if run is not None:
            return run.snapshot()
        row = state.get_merge(user, journal_id)
        return None if row is None else self._journal_document(user, row, detail=True)

    def stop(self, user: UserState, run_id: str) -> dict[str, Any] | None:
        """Ask a running run to stop after its current item; answer its document, or None as `get` does."""
        document = self.get(user, run_id)
        if document is None:
            return None
        run = self._started(user, int(run_id))
        if run is not None:
            run.request_stop()
            return run.snapshot()
        return document

    def history(self, user: UserState, limit: int, kind: str) -> list[dict[str, Any]]:
        """The user's journal rows of one kind newest first, each as a state document without its payload."""
        rows = state.list_merges(user, limit, kind)
        return [self._journal_document(user, row, detail=False) for row in rows]

    def _started(self, user: UserState, journal_id: int) -> Run | None:
        """The user's run of this id among those started since the process began."""
        with self._lock:
            run = self._runs.get(journal_id)
        return run if run is not None and run.owner_id == user.owner_id else None

    def _journal_document(self, user: UserState, row: dict[str, Any], *, detail: bool) -> dict[str, Any]:
        """A journal row as a state document; a row of a kind not run here has only the shared fields."""
        kind = self._kinds.get(row["kind"])
        fields = {} if kind is None else kind.document(user, row, detail)
        times = (row["created_at"], row["finished_at"])
        return _state_document(row["journal_id"], row["kind"], row["mode"], row["outcome"], fields, times)


def _merge_document(user: UserState, row: dict[str, Any], detail: bool) -> dict[str, Any]:
    """A merge row's own fields; a history listing leaves out `people`, which only the payload holds."""
    results: dict[str, Any] = row["results"]
    return {
        "anchor_id": row["anchor_id"],
        "totals": results.get("totals", {"people": 0, "faces": 0}),
        "done": results.get("done", {"people_merged": 0, "faces_assigned": 0}),
        "chunk": results.get("chunk", {"index": 0, "count": 0}),
        "merged": results.get("merged", []),
        "failed": results.get("failed", []),
        "not_attempted": results.get("not_attempted", []),
        "error": results.get("error"),
        "anchor_update": results.get("anchor_update"),
        "in_flight": results.get("in_flight", []),
        "unsent": results.get("unsent", []),
        **state.undo_state(user, row["journal_id"]).as_json(),
        **_payload_fields(user, row["journal_id"], detail=detail),
    }


def _payload_fields(user: UserState, journal_id: int, *, detail: bool) -> dict[str, Any]:
    """The fields only a journal payload holds, which a history listing leaves out."""
    if not detail:
        return {}
    payload = state.get_merge_payload(user, journal_id)
    return {"people": state.payload_people(payload), "payload_version": state.payload_version(payload)}


MERGE = RunKind(MergeRun.kind, _merge_document, state.sweep_merge)


class MergeManager:
    """Validates, classifies, and journals a merge, and starts it as a run of the `RunManager` it is given.

    One built without a `RunManager` makes its own, which runs merges alone.
    The run reads are the `RunManager`'s, which serve every kind it runs.
    One built without a `ProposalReader` records each merge with no proposal.
    """

    def __init__(
        self,
        workbench: Workbench,
        environment: MergeEnvironment,
        runs: RunManager | None = None,
        proposals: ProposalReader | None = None,
    ) -> None:
        self._workbench = workbench
        self._env = environment
        self._proposals = proposals
        self.runs = RunManager(environment.user.config_dir, [MERGE]) if runs is None else runs

    def start(
        self,
        anchor_id: str,
        person_ids: Sequence[str],
        face_ids: Sequence[str],
        name: str | None = None,
        *,
        hide: bool = False,
        client: state.Client = "script",
        found_by: FoundBy | None = None,
    ) -> dict[str, Any]:
        """Validate, classify, journal, and start a run; answer its state document or raise RunRefused.

        A `name` or `hide` asks for the target to be named, hidden in Immich, or both, once everything else has run.
        `client` and `found_by` are for the decision record alone.
        """
        anchor, people, faces = _validate(anchor_id, person_ids, face_ids)
        update = _anchor_update(name, hide)
        if not people and not faces and update is None:
            raise RunRefused(422, "Nothing to merge: give at least one person or face id, a name, or hide")
        return self.runs.launch(lambda: self._begin(anchor, people, faces, update, client, found_by))

    def get(self, run_id: str) -> dict[str, Any] | None:
        """A run's state document, whatever its kind, for a caller holding this manager alone; see `RunManager.get`."""
        return self.runs.get(self._env.user, run_id)

    def _begin(
        self,
        anchor: str,
        people: list[str],
        faces: list[str],
        update: AnchorUpdate | None,
        client: state.Client,
        found_by: FoundBy | None,
    ) -> MergeRun:
        """Decide the mode, classify, and journal a merge, under the run manager's lock; answer the unstarted run.

        A live run reads the version at its start, never cached, so a restart of the stack costs nothing.
        """
        dry_run, chunk_size = self._env.settings()
        needs = ["face.update"] if faces else []
        purposes = ["assigning faces"] if faces else []
        if update is not None:
            needs.append("person.update")
            purposes.append("naming or hiding the person")
        absorbs = bool(people or faces)
        mode = self._env.gate(
            dry_run=dry_run,
            needs=needs,
            downgrades=["person.merge"] if absorbs else [],
            subject="holds person.merge" if absorbs else "holds person.update",
            purpose=" and ".join(purposes) or "assigning faces",
        )
        view = self._workbench.merge_view([anchor, *people], faces, every_face_of=people)
        if anchor not in view.people:
            raise RunRefused(404, f"{anchor} is not in the face store")
        eligible_people = [view.people[item] for item in people if item in view.people]
        eligible_faces = [
            view.faces[item] for item in faces if item in view.faces and view.faces[item].person_id is None
        ]
        skipped: list[dict[str, str]] = [
            {"id": item, "kind": "person", "reason": GONE} for item in people if item not in view.people
        ]
        for item in faces:
            known = view.faces.get(item)
            if known is None:
                skipped.append({"id": item, "kind": "face", "reason": GONE})
            elif known.person_id is not None:
                skipped.append({"id": item, "kind": "face", "reason": ASSIGNED_SINCE})
        anchor_person = view.people[anchor]
        if update is not None and update.name and anchor_person.name:
            raise RunRefused(422, f"The person is already named {anchor_person.name}, so it cannot be named again")
        if update is not None and update.name and any(person.name for person in eligible_people):
            raise RunRefused(
                422,
                "A person being merged is named, and merging gives the target that name, so a name cannot also be set",
            )
        started = state.now()
        payload: dict[str, Any] = {
            "time": started,
            "anchor_id": anchor,
            "anchor_name": anchor_person.name,
            "payload_version": PAYLOAD_VERSION,
            "anchor": person_record(anchor_person),
            "assignment_generation": view.assignment_generation,
            "mode": mode,
            "people": [{**person_record(person), "face_ids": list(person.face_ids)} for person in eligible_people],
            "faces": [{"id": face.id, "asset_id": face.asset_id} for face in eligible_faces],
            "not_attempted": skipped,
            **({} if update is None else {"anchor_update": update.as_json()}),
        }
        chosen = [("person", person.id) for person in eligible_people] + [("face", face.id) for face in eligible_faces]
        proposed: dict[tuple[str, str], dict[str, Any]] = {}
        if self._proposals is not None:
            proposed = self._proposals.read(
                anchor, [person.id for person in eligible_people], [face.id for face in eligible_faces], found_by
            )
        bulk = len(people) + len(faces) > 1
        decisions = [
            state.Decision(
                "person",
                "merge",
                {**state.pair_detail(anchor, kind, item), "proposed": proposed.get((kind, item))},
                client,
                bulk,
            )
            for kind, item in chosen
        ]
        executor: MergeExecutor = self._env.live_executor() if mode == "live" else DryRunExecutor()
        user = self._env.user.fixed()
        journal_id, created = start_journal(
            user,
            executor,
            anchor,
            payload,
            mode,
            _initial_results(
                len(eligible_people),
                len(eligible_faces),
                chunk_size,
                skipped,
                _initial_update(update),
            ),
            MergeRun.kind,
            decisions,
        )
        return MergeRun(
            journal_id=journal_id,
            started_at=created,
            mode=mode,
            anchor_id=anchor,
            people=eligible_people,
            faces=eligible_faces,
            not_attempted=skipped,
            chunk_size=chunk_size,
            executor=executor,
            workbench=self._workbench,
            user=user,
            anchor_update=update,
            anchor_hidden=anchor_person.is_hidden,
        )


def _anchor_update(name: str | None, hide: bool) -> AnchorUpdate | None:
    """The update a request asks for, or None for none; a name that is empty once stripped is refused with 422."""
    cleaned = None if name is None else name.strip()
    if name is not None and not cleaned:
        raise RunRefused(422, "The name is empty")
    return AnchorUpdate(cleaned, hide) if cleaned or hide else None


def person_record(person: MergePerson) -> dict[str, Any]:
    """The fields of a person that a journal records, which an undo needs to recreate the person."""
    return {
        "id": person.id,
        "name": person.name,
        "birth_date": person.birth_date,
        "is_hidden": person.is_hidden,
        "is_favorite": person.is_favorite,
        "color": person.color,
        "feature_face_id": person.feature_face_id,
        "feature_face_asset_id": person.feature_face_asset_id,
    }


def _people_summary(people: Sequence[MergePerson]) -> list[dict[str, Any]]:
    """The name and feature face of each person in a run, which a report reads once the person has merged away."""
    return [state.person_summary(person.id, person.name, person.feature_face_id) for person in people]


def _validate(anchor_id: str, person_ids: Sequence[str], face_ids: Sequence[str]) -> tuple[str, list[str], list[str]]:
    """Check every id is a UUID and the request is free of duplicates; return the canonical ids."""
    try:
        anchor = check_uuid(anchor_id, "anchor_id")
        people = [check_uuid(item, "person id") for item in person_ids]
        faces = [check_uuid(item, "face id") for item in face_ids]
    except ValueError as error:
        raise RunRefused(422, str(error)) from error
    if len(set(people)) != len(people) or len(set(faces)) != len(faces):
        raise RunRefused(422, "An id appears more than once")
    if anchor in people:
        raise RunRefused(422, "The anchor cannot be one of the people to merge")
    return anchor, people, faces
