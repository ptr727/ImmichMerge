"""Moving some of a person's faces to another person, and undoing that.

A move is a run of kind `face_move`, and its undo one of kind `face_move_undo`, each a `merge_journal` row.
The person the faces leave is the row's anchor.
Both send faces through the verified move that every run shares (`JournaledRun`).
A move that unassigns faces sends them to a holding person and deletes it (`HoldingRun`), since Immich moves a face
only to a person.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

from immich_merge import state
from immich_merge.face_store import leftover_holding
from immich_merge.immich_client import ImmichError, check_uuid
from immich_merge.merge import (
    ANCHOR_GONE,
    EARLIER_FAILURE,
    FACE_GROUP,
    GONE,
    FaceMove,
    Halt,
    JournaledRun,
    MergeEnvironment,
    Mode,
    ProposalReader,
    RunKind,
    RunManager,
    RunRefused,
    UndoExecutor,
    failure_text,
    landed_by_order,
    person_record,
    start_journal,
)
from immich_merge.state import UserState
from immich_merge.undo import (
    MOVED_SINCE,
    UNVERIFIABLE,
    DryRunUndoExecutor,
    HoldingRun,
    claimed_after,
    no_holding,
    still_unsure,
)
from immich_merge.workbench import MergePerson, MergeView, NotOnPerson, Workbench

MOVE_PAYLOAD_VERSION = 1
MAX_FACES = 500
TARGET_GONE = "target_gone"
LAST_FACE = "last_face"
CHANGED_SINCE = "changed_since"
MAYBE_MOVED = "maybe_moved"
NEW_PERSON = "new_person"
"""The id and kind under which the create of a move's new person is journaled, before it has an id of its own."""
_MAY_EXIST = "A person with no faces may have been created in Immich, and Immich removes such a person at night"


@dataclass(frozen=True)
class NewPerson:
    """A request for the faces to go to a person the move creates, named or not."""

    name: str | None


class MoveRun(HoldingRun):
    """One move of faces off a person, to another person, existing or new, or to none, on a background thread."""

    kind: ClassVar[str] = state.FACE_MOVE_KIND
    noun: ClassVar[str] = "face move"

    def __init__(
        self,
        *,
        journal_id: int,
        started_at: str,
        mode: Mode,
        source: MergePerson,
        target: MergePerson | None,
        new_person: NewPerson | None,
        faces: Sequence[str],
        not_attempted: list[dict[str, str]],
        executor: UndoExecutor,
        workbench: Workbench,
        user: UserState,
        unassign: bool = False,
    ) -> None:
        super().__init__(
            journal_id=journal_id,
            started_at=started_at,
            mode=mode,
            user=user,
            anchor_id=source.id,
            workbench=workbench,
            executor=executor,
            settled={item["id"] for item in not_attempted},
        )
        self._unassign = unassign
        self._source = source
        self._target = target
        self._new = new_person
        self._target_id = None if target is None else target.id
        self._created = False
        self._faces = list(faces)
        self._moved: list[str] = []
        self._cover_left: str | None = None
        self._failed: list[dict[str, str]] = []
        self._not_attempted = list(not_attempted)

    def results(self) -> dict[str, Any]:
        """The part of the state document that the journal also stores."""
        with self._lock:
            return _move_results(
                self._target_id,
                self._created,
                len(self._faces),
                list(self._moved),
                list(self._failed),
                list(self._not_attempted),
                self._cover_left,
                self._error,
                {**self._holding, "face_ids": list(self._holding["face_ids"])} if self._unassign else None,
            )

    def _fields(self) -> dict[str, Any]:
        in_flight = self._flight()
        with self._lock:
            held = {item["id"] for item in in_flight} | self._settled
        return {
            "person_id": self._anchor_id,
            **_move_people(self._source, self._target, self._new),
            **self.results(),
            "in_flight": in_flight,
            "unsent": [{"id": face, "kind": "face"} for face in self._faces if face not in held],
            **self._undo_state().as_json(),
        }

    def _undo_state(self) -> state.UndoState:
        with self._lock:
            finished = self._outcome is not None
        if not finished:
            return state.UndoState(None, None)
        return state.move_undo_state(self._user, self.journal_id)

    def _failed_with(self, item_id: str, kind: str, error: str) -> None:
        with self._lock:
            self._failed.append({"id": item_id, "kind": kind, "error": error})
            self._settled.add(item_id)

    def _not_sent(self, face_id: str, reason: str) -> None:
        with self._lock:
            self._not_attempted.append({"id": face_id, "kind": "face", "reason": reason})
            self._settled.add(face_id)

    def _skip_rest(self, reason: str) -> None:
        for face in self._faces:
            with self._lock:
                unsettled = face not in self._settled
            if unsettled:
                self._not_sent(face, reason)

    def _ended(self) -> str:
        with self._lock:
            partial = bool(self._failed or self._not_attempted)
        return "partial" if partial else ("simulated" if self._mode == "dry_run" else "completed")

    def _close(self) -> None:
        self._executor.close()

    def _execute(self) -> None:
        self.check_stop()
        if self._new is not None or self._unassign:
            # Checked before the create, so that no person is made only to stay empty.
            first = self._faces[:FACE_GROUP]
            view = self._workbench.merge_view([self._anchor_id], first, every_face_of=[self._anchor_id])
            self._keeps_a_face(view, first)
        if self._unassign:
            holding_id = self._create_holding()
            self._fill_holding(holding_id, lambda: self._send_to(holding_id))
            return
        target_id = self._create(self._new) if self._new is not None else self._target_id
        assert target_id is not None
        self._send_to(target_id)

    def _holding_made(self, holding_id: str) -> None:
        self._target_id, self._created = holding_id, True

    def _send_to(self, target_id: str) -> None:
        move = self._face_move(target_id)
        # No stop is checked before the first group, so a new person is never left without a face for a stop.
        for start in range(0, len(self._faces), FACE_GROUP):
            if start:
                self.check_stop()
            self._move_verified(move, self._faces[start : start + FACE_GROUP])

    def _keeps_a_face(self, view: MergeView, group: list[str]) -> None:
        """End the run where the source is gone, or where sending the group would leave it with no face."""
        source = view.people.get(self._anchor_id)
        if source is None:
            raise Halt("failed", ANCHOR_GONE, "The person the faces are on no longer exists in Immich")
        if source.face_ids and set(source.face_ids) <= set(group):
            raise Halt(
                "failed",
                LAST_FACE,
                "Sending these faces would leave the person with no face, since others have left it "
                "since the move started. Immich deletes such a person at night",
            )

    def _create(self, new_person: NewPerson) -> str:
        """Create the person, journaled as in flight before it is sent, and journal its id as soon as it is known."""
        name = new_person.name
        item = {"id": NEW_PERSON, "kind": NEW_PERSON, "action": "create"}
        try:
            target_id = self._write_once(item, lambda: self._executor.create_person({"name": name} if name else {}))
        except ImmichError as error:
            text = failure_text(error)
            if not error.refused:
                text += f". {_MAY_EXIST}"
            self._failed_with(NEW_PERSON, NEW_PERSON, text)
            self._land_saved()
            raise Halt("failed", EARLIER_FAILURE, str(error)) from error
        with self._lock:
            self._target_id, self._created = target_id, True
        self._land_saved()
        return target_id

    def _face_move(self, target_id: str) -> FaceMove:
        def read(faces: list[str]) -> MergeView:
            view = self._workbench.merge_view([self._anchor_id, target_id], faces, every_face_of=[self._anchor_id])
            self._keeps_a_face(view, faces)
            # A dry run creates nothing, so its new person is in no read.
            creates = self._new is not None or self._unassign
            if target_id not in view.people and not (self._mode == "dry_run" and creates):
                raise Halt("failed", TARGET_GONE, "The person the faces go to no longer exists in Immich")
            return view

        def skip(face: str, found: bool) -> None:
            self._not_sent(face, MOVED_SINCE if found else UNVERIFIABLE)

        def checked(target: MergePerson | None, source: MergePerson | None) -> None:
            self._cover_left = None if source is None else source.feature_face_id

        def landed(faces: set[str]) -> None:
            self._moved += sorted(faces)
            if self._unassign:
                self._holding["faces"] += len(faces)
                self._holding["face_ids"] += sorted(faces)

        return FaceMove(
            self._anchor_id,
            target_id,
            "the person it was sent to",
            self._executor.reassign_face,
            read,
            skip,
            lambda faces: None,
            checked,
            landed,
        )


def _move_results(
    target_id: str | None,
    created: bool,
    total: int,
    moved: list[str],
    failed: list[dict[str, str]],
    not_attempted: list[dict[str, str]],
    cover_left: str | None,
    error: str | None,
    holding: dict[str, Any] | None,
) -> dict[str, Any]:
    """The results of a move as the journal stores them, which have no in-flight ids.

    `cover_left` is the cover the source showed at the last re-read that verified a group.
    `holding` is the holding person of a move that unassigns faces, and None for a move to a person.
    """
    return {
        "unassign": holding is not None,
        "holding": holding,
        "cover_left": cover_left,
        "target_id": target_id,
        "target_created": created,
        "totals": {"faces": total},
        "done": {"faces_moved": len(moved)},
        "moved": [{"id": face, "kind": "face"} for face in moved],
        "failed": failed,
        "not_attempted": not_attempted,
        "error": error,
    }


def _move_people(source: MergePerson, target: MergePerson | None, new_person: NewPerson | None) -> dict[str, Any]:
    """The people of a move as its report names them, with `target` null where the move creates one."""
    return {
        "person": state.person_summary(source.id, source.name, source.feature_face_id),
        "target": None if target is None else state.person_summary(target.id, target.name, target.feature_face_id),
        "new_person": None if new_person is None else {"name": new_person.name},
    }


def _move_document(user: UserState, row: dict[str, Any], detail: bool) -> dict[str, Any]:
    """A move row's own fields; a history listing leaves out the people, which only the payload holds."""
    results: dict[str, Any] = row["results"]
    people: dict[str, Any] = {}
    if detail:
        payload = state.get_merge_payload(user, row["journal_id"])
        assert payload is not None
        source, target = payload["source"], payload["target"]
        people = {
            "person": state.person_summary(source["id"], source["name"], source["feature_face_id"]),
            "target": None
            if target is None
            else state.person_summary(target["id"], target["name"], target["feature_face_id"]),
            "new_person": payload["new_person"],
        }
    return {
        "person_id": row["anchor_id"],
        **people,
        **results,
        "in_flight": results.get("in_flight", []),
        "unsent": results.get("unsent", []),
        **state.move_undo_state(user, row["journal_id"]).as_json(),
    }


MOVE = RunKind(MoveRun.kind, _move_document, state.sweep_move)


@dataclass(frozen=True)
class MoveUndoPlan:
    """A move's journal entry classified against Immich as it is now.

    `faces` are the ones to move back.
    `taken` also holds those the move took that no undo has returned and that this one skips, as a later one may not.
    `returned` holds the faces earlier undo runs returned, and `settled` those this one finds back on the source.
    `cover` is the cover the source had before the move, and `cover_due` says this run may have to put it back.
    `cover_left` is the cover the source showed at the move's last verified read, and None where it had none.
    `cover_unsure` says a later write of the move may have changed the cover, as one of its faces is uncertain.
    `unassign` says the move left the faces on no person, and `target_id` is then its holding person.
    `held` holds the faces to return that are still on that person, which was not deleted.
    """

    move_id: int
    source_id: str
    target_id: str
    faces: tuple[tuple[str, str], ...]
    skipped: tuple[tuple[str, str], ...]
    taken: frozenset[str]
    returned: frozenset[str]
    settled: tuple[str, ...]
    cover_face_id: str | None
    cover_asset_id: str | None
    cover_settled: bool
    cover_due: bool
    cover_left: str | None
    cover_unsure: bool
    resumes: tuple[int, ...]
    unassign: bool = False
    held: frozenset[str] = frozenset()

    def payload(self, mode: Mode, started: str) -> dict[str, Any]:
        return {
            "time": started,
            "payload_version": MOVE_PAYLOAD_VERSION,
            "mode": mode,
            "move_id": self.move_id,
            "person_id": self.source_id,
            "target_id": self.target_id,
            "unassign": self.unassign,
            "held": sorted(self.held),
            "faces": [{"id": face, "asset_id": asset} for face, asset in self.faces],
            "skipped": [{"id": face, "reason": reason} for face, reason in self.skipped],
            "returned_before": list(self.settled),
            "cover": {
                "face_id": self.cover_face_id,
                "asset_id": self.cover_asset_id,
                "settled": self.cover_settled,
                "due": self.cover_due,
                "left": self.cover_left,
                "unsure": self.cover_unsure,
            },
            "resumes": list(self.resumes),
        }


def classify_move_undo(user: UserState, move_id: int, workbench: Workbench) -> MoveUndoPlan:
    """Classify what a move did against a fresh re-read of Immich's assignments.

    A face is returned only where the move took it, it is on the target now, and no later run claims it.
    For a move that unassigns faces, on the target means on its holding person or on no person.
    A face it moved that is back on the source is then settled as returned, since Immich's recognition may put it
    there by itself.
    The move took a face it recorded as moved.
    It may have taken one it cannot vouch for, which counts only where that face is on the target.
    A face that an earlier undo run returned is never taken again.
    Nor is one that was in flight when a run ended and is found back on the source.
    Raises `RunRefused` where the source no longer exists, or where the move took nothing.
    """
    payload = state.get_merge_payload(user, move_id)
    row = state.get_merge(user, move_id)
    assert payload is not None
    assert row is not None
    results: dict[str, Any] = row["results"]
    source_id: str = payload["anchor_id"]
    target_id: str | None = results.get("target_id")
    moved, uncertain = state.move_faces(results)
    unassign = bool(results.get("unassign"))
    if target_id is None or not moved | uncertain:
        raise RunRefused(409, f"Move {move_id} moved no face, so there is nothing to undo")
    rows = state.move_undo_rows(user, move_id)
    returned = state.returned_faces(rows)
    groups: tuple[tuple[str, ...], ...] = ()
    for run in rows:
        flying = [*run.results.get("in_flight", []), *filter(state.is_unverified, run.results.get("failed", []))]
        sent = tuple(entry["id"] for entry in flying if entry["kind"] == "face")
        # A face found back was not sent by that run, so it stays in its group as proof for the ones before it.
        returned_then = [entry["id"] for entry in run.results.get("returned", [])]
        groups = still_unsure(groups, returned_then, sent)
    resent = {face for group in groups for face in group}
    assets = {face["id"]: face["asset_id"] for face in payload["faces"]}
    view = workbench.merge_view([source_id, target_id], list(assets), every_face_of=[source_id, target_id])
    source = view.people.get(source_id)
    if source is None:
        raise RunRefused(409, "The person the faces came from no longer exists in Immich, and is not recreated")
    target = view.people.get(target_id)
    on_target = set[str]() if target is None else set(target.face_ids)
    on_holding = on_target if unassign else set[str]()
    on_source = set(source.face_ids)
    owners = {face: known.person_id for face, known in view.faces.items()}
    if unassign:
        on_target = on_holding | {face for face, owner in owners.items() if owner is None}
    claimed = claimed_after(user, move_id, target_id, owners, unassign=unassign)
    # An undo that was cut off returned each face it sent before one that is back.
    # Such a face counts as returned wherever it is now, unless it is on the target.
    # There the user may have put it back by hand, so it is neither taken nor called returned.
    # A face that a newer run claims is no proof, since that run may be what put it there.
    landed = landed_by_order(groups, on_source - claimed) - claimed

    faces: list[tuple[str, str]] = []
    skipped: list[tuple[str, str]] = []
    taken: set[str] = set()
    settled: list[str] = []
    for face, asset in assets.items():
        if face in returned:
            skipped.append((face, state.ALREADY_RESTORED))
        elif face in landed and face in on_target:
            skipped.append((face, MOVED_SINCE))
            taken.add(face)
        elif face in landed:
            skipped.append((face, state.ALREADY_RESTORED))
            settled.append(face)
        elif face not in moved | uncertain:
            skipped.append((face, state.NOT_MOVED))
        elif face in claimed:
            skipped.append((face, MOVED_SINCE))
            taken.add(face)
        elif face in on_target:
            faces.append((face, asset))
            taken.add(face)
        elif face in on_source and (unassign or face in uncertain | resent):
            returned_already = face in resent or (unassign and face in moved)
            skipped.append((face, state.ALREADY_RESTORED if returned_already else state.NOT_MOVED))
            settled.append(face)
        elif face not in moved | resent:
            skipped.append((face, state.NOT_MOVED))
        else:
            taken.add(face)
            if target is None and not unassign:
                skipped.append((face, TARGET_GONE))
            else:
                skipped.append((face, MOVED_SINCE if face in view.faces else UNVERIFIABLE))

    record = payload["source"]
    cover: str | None = record["feature_face_id"]
    cover_settled = cover in returned and any(run.results.get("cover") in ("restored", "unchanged") for run in rows)
    planned = {face for face, _ in faces}
    back = returned | set(settled)
    cover_left: str | None = results.get("cover_left")
    due = (
        not cover_settled
        and cover is not None
        and cover in moved | uncertain
        and cover_left is not None
        and source.feature_face_id == cover_left
        and (cover in planned or (cover in back and cover in on_source and cover_left != cover))
    )
    return MoveUndoPlan(
        move_id,
        source_id,
        target_id,
        tuple(faces),
        tuple(skipped),
        frozenset(taken),
        returned,
        tuple(settled),
        cover,
        record["feature_face_asset_id"],
        cover_settled,
        due,
        cover_left,
        bool(uncertain),
        tuple(run.journal_id for run in rows),
        unassign,
        frozenset(planned & on_holding),
    )


class MoveUndoRun(JournaledRun):
    """One undo of a face move executing on a background thread."""

    kind: ClassVar[str] = state.FACE_MOVE_UNDO_KIND
    noun: ClassVar[str] = "face move undo"

    def __init__(
        self,
        *,
        journal_id: int,
        started_at: str,
        mode: Mode,
        plan: MoveUndoPlan,
        executor: UndoExecutor,
        workbench: Workbench,
        user: UserState,
    ) -> None:
        super().__init__(
            journal_id=journal_id,
            started_at=started_at,
            mode=mode,
            user=user,
            anchor_id=plan.source_id,
            workbench=workbench,
        )
        self._plan = plan
        self._executor = executor
        self._returned: list[str] = []
        self._skipped = [{"id": face, "kind": "face", "reason": reason} for face, reason in plan.skipped]
        self._failed: list[dict[str, str]] = []
        self._not_attempted: list[dict[str, str]] = []
        self._cover = "pending"
        self._emptied = False

    def results(self) -> dict[str, Any]:
        """The part of the state document that the journal also stores."""
        with self._lock:
            return _undo_results(
                self._plan,
                list(self._returned),
                list(self._skipped),
                list(self._failed),
                list(self._not_attempted),
                self._cover,
                self._emptied,
                self._error,
            )

    def _fields(self) -> dict[str, Any]:
        in_flight = self._flight()
        with self._lock:
            held = {item["id"] for item in in_flight} | self._settled
        return {
            **self.results(),
            "in_flight": in_flight,
            "unsent": [{"id": face, "kind": "face"} for face, _ in self._plan.faces if face not in held],
        }

    def _failed_with(self, item_id: str, kind: str, error: str) -> None:
        with self._lock:
            self._failed.append({"id": item_id, "kind": kind, "error": error})
            self._settled.add(item_id)

    def _skip_rest(self, reason: str) -> None:
        with self._lock:
            for face, _ in self._plan.faces:
                if face not in self._settled:
                    self._not_attempted.append({"id": face, "kind": "face", "reason": reason})
                    self._settled.add(face)

    def _ended(self) -> str:
        nothing_left = (state.NOT_MOVED, state.ALREADY_RESTORED)
        with self._lock:
            partial = bool(
                self._failed or self._not_attempted or any(item["reason"] not in nothing_left for item in self._skipped)
            )
        return "partial" if partial else ("simulated" if self._mode == "dry_run" else "completed")

    def _close(self) -> None:
        self._executor.close()

    def _execute(self) -> None:
        faces = [face for face, _ in self._plan.faces]
        held = [face for face in faces if face in self._plan.held]
        others = [face for face in faces if face not in self._plan.held]
        move = self._face_move()
        for part in (held, others):
            for start in range(0, len(part), FACE_GROUP):
                self.check_stop()
                self._move_verified(move, part[start : start + FACE_GROUP])
        self._restore_cover()
        self._check_target()

    def _face_move(self) -> FaceMove:
        source_id, target_id = self._plan.source_id, self._plan.target_id
        unassign = self._plan.unassign

        def read(faces: list[str]) -> MergeView:
            view = self._workbench.merge_view([target_id, source_id], faces, every_face_of=[target_id])
            if source_id not in view.people:
                raise Halt("failed", ANCHOR_GONE, "The person the faces came from no longer exists in Immich")
            if target_id not in view.people and not unassign:
                raise Halt("failed", TARGET_GONE, "The person the faces went to no longer exists in Immich")
            return view

        def skip(face: str, found: bool) -> None:
            with self._lock:
                self._skipped.append({"id": face, "kind": "face", "reason": MOVED_SINCE if found else UNVERIFIABLE})
                self._settled.add(face)

        def landed(faces: set[str]) -> None:
            self._returned += sorted(faces)

        return FaceMove(
            None if unassign else target_id,
            source_id,
            "the person it came from",
            self._executor.reassign_face,
            read,
            skip,
            lambda faces: None,
            lambda source, target: None,
            landed,
            target_id if unassign else None,
        )

    def _restore_cover(self) -> None:
        """Put the source's cover back where the move took its face away, it is back, and the move's cover shows.

        Immich picks a random replacement when a cover face moves away, and the move records which one.
        Another cover is the user's, or a later run's, and is left with `changed_since`.
        Where a face of the move is uncertain, that other cover may be the move's own, and the status is `maybe_moved`.
        """
        plan = self._plan
        face, asset = plan.cover_face_id, plan.cover_asset_id
        with self._lock:
            back = face in plan.returned or face in plan.settled or face in self._returned
        status = "unchanged"
        moved_away = face in plan.taken | plan.returned | set(plan.settled)
        if self._mode == "live" and not plan.cover_settled and face is not None and moved_away:
            source = self._read_anchor(every_face=True).people[self._anchor_id]
            if not back or face not in source.face_ids:
                status = "not_restored"
            elif source.feature_face_id != face:
                if asset is None:
                    status = "not_recorded"
                elif source.feature_face_id != plan.cover_left:
                    status = MAYBE_MOVED if plan.cover_unsure else CHANGED_SINCE
                elif plan.cover_due:
                    status = self._set_feature_face(self._executor.update_person, self._anchor_id, face, asset)
        with self._lock:
            self._cover = status
        self._land_saved()

    def _check_target(self) -> None:
        """Note a target that holds no face now, which Immich removes at night."""
        if self._mode == "dry_run":
            return
        target_id = self._plan.target_id
        target = self._workbench.merge_view([target_id], [], every_face_of=[target_id]).people.get(target_id)
        with self._lock:
            self._emptied = target is not None and not target.face_ids
        self._land_saved()


def _undo_results(
    plan: MoveUndoPlan,
    returned: list[str],
    skipped: list[dict[str, str]],
    failed: list[dict[str, str]],
    not_attempted: list[dict[str, str]],
    cover: str,
    emptied: bool,
    error: str | None,
) -> dict[str, Any]:
    """The results of an undo of a move as the journal stores them, which have no in-flight ids.

    `remaining` counts the faces the move took that no undo has returned.
    """
    return {
        "move_id": plan.move_id,
        "unassign": plan.unassign,
        "person_id": plan.source_id,
        "target_id": plan.target_id,
        "totals": {"faces": len(plan.faces)},
        "done": {"faces_returned": len(returned)},
        "returned": [{"id": face, "kind": "face"} for face in returned],
        "returned_before": list(plan.settled),
        "skipped": skipped,
        "failed": failed,
        "not_attempted": not_attempted,
        "cover": cover,
        "remaining": len(plan.taken - set(returned)),
        "target_emptied": emptied,
        "error": error,
        "resumes": list(plan.resumes),
    }


def _undo_document(_user: UserState, row: dict[str, Any], _detail: bool) -> dict[str, Any]:
    """An undo row's own fields, which its results hold whole."""
    results: dict[str, Any] = row["results"]
    return {**results, "in_flight": results.get("in_flight", []), "unsent": results.get("unsent", [])}


MOVE_UNDO = RunKind(MoveUndoRun.kind, _undo_document, state.sweep_move)


class MoveManager:
    """Validates, classifies, and journals a face move or its undo, and starts it as a run of the `RunManager`.

    One built without a `ProposalReader` records each move with no proposal.
    """

    def __init__(
        self,
        workbench: Workbench,
        environment: MergeEnvironment,
        runs: RunManager,
        proposals: ProposalReader | None = None,
    ) -> None:
        self._workbench = workbench
        self._env = environment
        self._runs = runs
        self._proposals = proposals

    def start(
        self,
        person_id: str,
        face_ids: Sequence[str],
        target_id: str | None = None,
        new_person: NewPerson | None = None,
        client: state.Client = "script",
        unassign: bool = False,
    ) -> dict[str, Any]:
        """Validate, journal, and start a move; answer its state document or raise RunRefused."""
        source, faces, target, new = _validate(person_id, face_ids, target_id, new_person, unassign)
        return self._runs.launch(lambda: self._begin(source, faces, target, new, client, unassign))

    def undo(self, move_id: str, client: state.Client = "script") -> dict[str, Any]:
        """Check the move, the key, and the version, classify, journal, and start its undo; or raise RunRefused."""
        if not move_id.isdecimal():
            raise RunRefused(404, f"{move_id} is not a face move")
        return self._runs.launch(lambda: self._begin_undo(int(move_id), client))

    def _gate(self, needs: Sequence[str], purpose: str) -> Mode:
        dry_run, _chunk = self._env.settings()
        return self._env.gate(dry_run=dry_run, needs=needs, downgrades=[], subject="can move faces", purpose=purpose)

    def _begin(
        self,
        source_id: str,
        face_ids: list[str],
        target_id: str | None,
        new: NewPerson | None,
        client: state.Client,
        unassign: bool,
    ) -> MoveRun:
        """Decide the mode, classify, and journal a move, under the run manager's lock; answer the unstarted run."""
        needs = ["face.update"]
        if new is not None or unassign:
            needs.append("person.create")
        if unassign:
            needs.append("person.delete")
        mode = self._gate(needs, "moving faces")
        wanted = [source_id, *([target_id] if target_id else [])]
        view = self._workbench.merge_view(wanted, face_ids, every_face_of=[source_id])
        for person_id in wanted:
            if person_id not in view.people:
                raise RunRefused(404, f"{person_id} is not in the face store")

        def holdings() -> frozenset[str]:
            return state.holding_ids(self._env.user.fixed())

        if target_id is not None and leftover_holding([view.people[target_id]], holdings):
            raise RunRefused(
                422,
                "This is a holding person that an earlier run left behind, so no face can be moved to it. "
                "Undoing the move that made it, or deleting it in Immich, releases its faces",
            )
        source = view.people[source_id]
        eligible: list[str] = []
        skipped: list[dict[str, str]] = []
        for face in face_ids:
            known = view.faces.get(face)
            if known is not None and known.person_id == source_id:
                eligible.append(face)
                continue
            # A face the store leaves out cannot be shown or compared, so it is never sent.
            reason = MOVED_SINCE if known is not None else UNVERIFIABLE if face in source.face_ids else GONE
            skipped.append({"id": face, "kind": "face", "reason": reason})
        if not eligible:
            raise RunRefused(409, "None of these faces is on the person now")
        if not set(source.face_ids) - set(eligible):
            why = "" if unassign else "Moving every face is a merge, and "
            raise RunRefused(
                422, f"This would leave the person with no face. {why}Immich deletes a person with no faces at night"
            )
        proposed: dict[str, dict[str, Any]] = {}
        if self._proposals is not None:
            try:
                k, shown = self._workbench.shown_faces(source_id, eligible, holdings)
            except NotOnPerson as error:
                raise RunRefused(409, "The faces changed while they were being read. Try again") from error
            proposed = self._proposals.shown(k, shown)
        target = None if target_id is None else view.people[target_id]
        started = state.now()
        payload: dict[str, Any] = {
            "time": started,
            "payload_version": MOVE_PAYLOAD_VERSION,
            "mode": mode,
            "anchor_id": source_id,
            "assignment_generation": view.assignment_generation,
            "source": person_record(source),
            "target": None if target is None else person_record(target),
            "new_person": None if new is None else {"name": new.name},
            "unassign": unassign,
            "faces": [{"id": face, "asset_id": view.faces[face].asset_id} for face in eligible],
            "not_attempted": skipped,
        }
        went: dict[str, Any] = {} if unassign else {"target_id": target_id, "target_created": new is not None}
        decisions = [
            state.Decision(
                "person",
                "unassign" if unassign else "move",
                {**state.pair_detail(source_id, "face", face), **went, "proposed": proposed.get(face)},
                client,
                bulk=len(face_ids) > 1,
            )
            for face in eligible
        ]
        executor: UndoExecutor = self._env.live_executor() if mode == "live" else DryRunUndoExecutor()
        user = self._env.user.fixed()
        journal_id, created = start_journal(
            user,
            executor,
            source_id,
            payload,
            mode,
            {
                **_move_results(
                    target_id, False, len(eligible), [], [], skipped, None, None, no_holding() if unassign else None
                ),
                "in_flight": [],
            },
            MoveRun.kind,
            decisions,
            eligible if mode == "live" else (),
            eligible if mode == "live" and unassign else (),
        )
        return MoveRun(
            journal_id=journal_id,
            started_at=created,
            mode=mode,
            source=source,
            target=target,
            new_person=new,
            faces=eligible,
            not_attempted=skipped,
            executor=executor,
            workbench=self._workbench,
            user=user,
            unassign=unassign,
        )

    def _begin_undo(self, move_id: int, client: state.Client) -> MoveUndoRun:
        """Classify and journal the undo of a move, under the run manager's lock; answer the unstarted run."""
        user = self._env.user.fixed()
        row = state.get_merge(user, move_id)
        if row is None or row["kind"] != state.FACE_MOVE_KIND:
            raise RunRefused(404, f"{move_id} is not a face move")
        if row["mode"] != "live":
            raise RunRefused(422, f"Move {move_id} was a dry run, so it moved nothing to undo")
        if row["outcome"] is None:
            raise RunRefused(409, f"Move {move_id} is still running")
        finished = state.move_undo_state(user, move_id).finished
        if finished is not None:
            raise RunRefused(409, f"Move {move_id} was already undone by run {finished}")
        plan = classify_move_undo(user, move_id, self._workbench)
        needs = ["face.update", *(["person.update"] if plan.cover_due else [])]
        mode = self._gate(needs, "undoing a face move")
        started = state.now()
        executor: UndoExecutor = self._env.live_executor() if mode == "live" else DryRunUndoExecutor()
        undone = {"anchor_id": plan.source_id, "move_id": move_id}
        journal_id, started_at = start_journal(
            user,
            executor,
            plan.source_id,
            plan.payload(mode, started),
            mode,
            {
                **_undo_results(
                    plan,
                    [],
                    [{"id": face, "kind": "face", "reason": reason} for face, reason in plan.skipped],
                    [],
                    [],
                    "pending",
                    False,
                    None,
                ),
                "in_flight": [],
            },
            MoveUndoRun.kind,
            [state.Decision("person", "undo_move", undone, client, bulk=False)],
            released_run=move_id if mode == "live" else None,
        )
        return MoveUndoRun(
            journal_id=journal_id,
            started_at=started_at,
            mode=mode,
            plan=plan,
            executor=executor,
            workbench=self._workbench,
            user=user,
        )


def _validate(
    person_id: str, face_ids: Sequence[str], target_id: str | None, new_person: NewPerson | None, unassign: bool
) -> tuple[str, list[str], str | None, NewPerson | None]:
    """Check the ids and that exactly one target is given; answer them canonical, with the new name stripped."""
    if (target_id is not None) + (new_person is not None) + unassign != 1:
        raise RunRefused(422, "Give exactly one of a person to move the faces to, a new person, or unassign")
    try:
        source = check_uuid(person_id, "person_id")
        faces = [check_uuid(item, "face id") for item in face_ids]
        target = None if target_id is None else check_uuid(target_id, "target_id")
    except ValueError as error:
        raise RunRefused(422, str(error)) from error
    if not 0 < len(faces) <= MAX_FACES:
        raise RunRefused(422, f"Give 1 to {MAX_FACES} faces")
    if len(set(faces)) != len(faces):
        raise RunRefused(422, "An id appears more than once")
    if target == source:
        raise RunRefused(422, "The faces are on that person already")
    if new_person is not None and new_person.name is not None:
        new_person = NewPerson(new_person.name.strip())
        if not new_person.name:
            raise RunRefused(422, "The name is empty")
    return source, faces, target, new_person
