"""Undoing a merge: a run that replays a live merge's journal entry in reverse.

An undo run is its own kind of `merge_journal` row, whose payload names the merge it undoes and the plan it classified.
Every write is preceded by a journal row and followed by a re-read of Immich's assignments from the database.
A face is sent only if the re-read just before its group, of at most 50 faces, showed it on the anchor.
Immich can move a face only to a person.
So the merge's loose faces return to unassigned by way of a holding person that the run creates, moves them to, and
deletes.
"""

import sqlite3
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Protocol

from immich_people_merge import state
from immich_people_merge.immich_client import ImmichError
from immich_people_merge.merge import (
    ANCHOR_GONE,
    EARLIER_FAILURE,
    FACE_GROUP,
    GONE,
    DryRunExecutor,
    Halt,
    JournaledRun,
    MergeEnvironment,
    Mode,
    RunKind,
    RunManager,
    RunRefused,
    UndoExecutor,
    start_journal,
)
from immich_people_merge.workbench import MergeFace, MergePerson, MergeView, Workbench

UNDO_KIND = state.MERGE_UNDO_KIND
UNDO_PAYLOAD_VERSION = 1
HOLDING_NAME = "ImmichPeopleMerge undo holding"
UNDO_PERMISSIONS = ("person.create", "person.update", "face.update", "person.delete")
NOT_MERGED = "not_merged"
MOVED_SINCE = "moved_since"
UNVERIFIABLE = "unverifiable"
NOTHING_TO_RESTORE = "nothing_to_restore"
RUN_ENDED = "run_ended"
NOT_APPLIED = ("failed", "not_attempted", "unchanged")
V1_LIMITS = ("birth_date", "is_favorite", "color", "feature_face", "anchor_birth_date")


class DryRunUndoExecutor(DryRunExecutor):
    """Answers success for every write and returns synthetic ids for created people, and calls nothing."""

    def create_person(self, fields: dict[str, Any]) -> str:
        return str(uuid.uuid4())

    def update_person(self, person_id: str, fields: dict[str, Any]) -> None:
        return None

    def delete_person(self, person_id: str) -> None:
        return None


@dataclass(frozen=True)
class PersonPlan:
    """One merged person to recreate: the fields to restore and the faces to move back, with those skipped."""

    old_id: str
    name: str | None
    birth_date: str | None
    is_hidden: bool
    is_favorite: bool
    color: str | None
    feature_face_id: str | None
    feature_face_asset_id: str | None
    faces: tuple[str, ...]
    skipped: tuple[tuple[str, str], ...]
    extended: bool

    def create_fields(self) -> dict[str, Any]:
        """The body of the create: a version 1 journal holds the name and the hidden flag alone."""
        fields: dict[str, Any] = {"isHidden": self.is_hidden}
        if self.name:
            fields["name"] = self.name
        if self.extended:
            fields["isFavorite"] = self.is_favorite
            if self.birth_date:
                fields["birthDate"] = self.birth_date
            if self.color:
                fields["color"] = self.color
        return fields

    def as_json(self) -> dict[str, Any]:
        return {
            "id": self.old_id,
            "name": self.name,
            "birth_date": self.birth_date,
            "is_hidden": self.is_hidden,
            "is_favorite": self.is_favorite,
            "color": self.color,
            "feature_face_id": self.feature_face_id,
            "feature_face_asset_id": self.feature_face_asset_id,
            "face_ids": list(self.faces),
            "skipped_faces": [{"id": face, "reason": reason} for face, reason in self.skipped],
        }


@dataclass(frozen=True)
class AnchorPlan:
    """What the anchor held before the merge, and its cover when the undo began.

    A version 1 journal records the anchor's name but not its other fields, so `recorded` is False for it.
    `name_known` says the name was recorded.
    `start_feature_face_id` and its asset are the anchor's cover as the undo found it, before any face moved.
    `copied_name` and `copied_birth_date` hold what Immich copied onto an anchor that had none.
    That is the first merged person's, and `_from` names that person's old id.
    The copy counts only where this undo restores a face of that person.
    `set_name` and `set_hidden` are what the merge run itself set on the anchor afterwards, from its `anchor_update`.
    They are None and False for a merge that asked for neither, and for an update that never took effect.
    """

    recorded: bool
    name_known: bool
    name: str | None
    birth_date: str | None
    feature_face_id: str | None
    feature_face_asset_id: str | None
    start_feature_face_id: str | None
    start_feature_face_asset_id: str | None
    copied_name: str | None
    copied_name_from: str | None
    copied_birth_date: str | None
    copied_birth_date_from: str | None
    set_name: str | None = None
    set_hidden: bool = False

    def as_json(self) -> dict[str, Any]:
        return {
            "recorded": self.recorded,
            "name_known": self.name_known,
            "name": self.name,
            "birth_date": self.birth_date,
            "feature_face_id": self.feature_face_id,
            "feature_face_asset_id": self.feature_face_asset_id,
            "start_feature_face_id": self.start_feature_face_id,
            "start_feature_face_asset_id": self.start_feature_face_asset_id,
            "copied_name": self.copied_name,
            "copied_name_from": self.copied_name_from,
            "copied_birth_date": self.copied_birth_date,
            "copied_birth_date_from": self.copied_birth_date_from,
            "set_name": self.set_name,
            "set_hidden": self.set_hidden,
        }


@dataclass(frozen=True)
class LooseFace:
    """A loose face the merge assigned to the anchor, which the undo returns to unassigned."""

    id: str
    asset_id: str


@dataclass(frozen=True)
class UndoPlan:
    """A merge's journal entry classified against Immich as it is now."""

    merge_id: int
    merge_payload_version: int
    anchor_id: str
    people: tuple[PersonPlan, ...]
    skipped_people: tuple[tuple[str, str | None, str], ...]
    skipped_faces: tuple[tuple[str, str, str], ...]
    loose: tuple[LooseFace, ...]
    loose_skipped: tuple[tuple[str, str], ...]
    anchor: AnchorPlan

    @property
    def limits(self) -> list[str]:
        """What a version 1 merge's journal could not record, so that this undo cannot restore it."""
        if self.merge_payload_version >= 2:
            return []
        return list(V1_LIMITS)

    def unsent_source(self) -> dict[str, Any]:
        """The planned people, their faces, and the loose faces, in the shape of the journal payload."""
        return {
            "people": [{"id": person.old_id, "face_ids": list(person.faces)} for person in self.people],
            "loose_faces": [{"id": face.id} for face in self.loose],
        }

    def payload(self, mode: Mode, started: str) -> dict[str, Any]:
        return {
            "time": started,
            "payload_version": UNDO_PAYLOAD_VERSION,
            "merge_id": self.merge_id,
            "merge_payload_version": self.merge_payload_version,
            "anchor_id": self.anchor_id,
            "mode": mode,
            "people": [person.as_json() for person in self.people],
            "skipped_people": [
                {"id": person, "name": name, "reason": reason} for person, name, reason in self.skipped_people
            ],
            "skipped_faces": [
                {"id": face, "person_id": person, "reason": reason} for face, person, reason in self.skipped_faces
            ],
            "loose_faces": [{"id": face.id, "asset_id": face.asset_id} for face in self.loose],
            "loose_skipped": [{"id": face, "reason": reason} for face, reason in self.loose_skipped],
            "anchor": self.anchor.as_json(),
        }


class ViewReader(Protocol):
    """What a classification reads: the workbench's re-read view."""

    def merge_view(
        self, person_ids: Sequence[str], face_ids: Sequence[str], *, every_face_of: Collection[str] = ()
    ) -> MergeView:
        """Re-read assignments, then report the requested people and faces that still exist."""
        ...


def classify(
    merge_id: int, payload: dict[str, Any], results: dict[str, Any], workbench: ViewReader, anchor_id: str
) -> UndoPlan:
    """Classify what a merge did against a fresh re-read of Immich's assignments.

    Only the people and loose faces the merge's results record as merged are planned.
    So are those in flight when it was interrupted, every failed person, and a face whose write failed unverified.
    The re-read decides them: a failed person whose id still exists was never merged.
    A loose face not recorded as merged, and unassigned now, was never assigned by the merge, so it is `not_merged`.
    Everything else in the payload is skipped as `not_merged`.
    A planned person whose id still exists was never merged.
    Of the faces of a person that is gone, a face is restored only when the re-read shows it on the anchor now.
    Every other face is skipped with the reason the re-read gives.
    A face the re-read cannot place is never restored.
    Raises `RunRefused` where the anchor no longer exists.
    """
    recorded_people: list[dict[str, Any]] = payload.get("people", [])
    recorded_faces: list[dict[str, Any]] = payload.get("faces", [])
    version = state.payload_version(payload)
    done = {entry["id"] for bucket in ("merged", "in_flight") for entry in results.get(bucket, [])}
    merged = {entry["id"] for entry in results.get("merged", [])}
    done |= {
        entry["id"]
        for entry in results.get("failed", [])
        if entry.get("kind") == "person" or state.is_unverified(entry)
    }
    person_ids = [person["id"] for person in recorded_people if person["id"] in done]
    face_ids = [face for person in recorded_people if person["id"] in done for face in person.get("face_ids", [])]
    face_ids += [face["id"] for face in recorded_faces if face["id"] in done]
    view = workbench.merge_view([anchor_id, *person_ids], face_ids, every_face_of=[anchor_id])
    anchor = view.people.get(anchor_id)
    if anchor is None:
        raise RunRefused(409, "The anchor person no longer exists in Immich, so nothing can be moved back from it")
    on_anchor = set(anchor.face_ids)

    def skip_reason(face_id: str, *, loose: bool) -> str:
        known: MergeFace | None = view.faces.get(face_id)
        if known is None:
            return GONE if loose else UNVERIFIABLE
        return MOVED_SINCE

    people: list[PersonPlan] = []
    skipped_people: list[tuple[str, str | None, str]] = []
    skipped_faces: list[tuple[str, str, str]] = []
    first_name: tuple[str, str] | None = None
    first_date: tuple[str, str] | None = None
    for person in recorded_people:
        old_id: str = person["id"]
        name: str | None = person.get("name") or None
        if old_id not in done or old_id in view.people:
            skipped_people.append((old_id, name, NOT_MERGED))
            continue
        if name and first_name is None:
            first_name = (old_id, name)
        if person.get("birth_date") and first_date is None:
            first_date = (old_id, person["birth_date"])
        restore = tuple(face for face in person.get("face_ids", []) if face in on_anchor)
        skipped = tuple(
            (face, skip_reason(face, loose=False)) for face in person.get("face_ids", []) if face not in on_anchor
        )
        skipped_faces += [(face, old_id, reason) for face, reason in skipped]
        if not restore:
            skipped_people.append((old_id, name, NOTHING_TO_RESTORE))
            continue
        people.append(_plan_of(person, restore, skipped, version))
    loose = tuple(
        LooseFace(face["id"], face["asset_id"])
        for face in recorded_faces
        if face["id"] in done and face["id"] in on_anchor
    )

    def loose_reason(face_id: str) -> str:
        known = view.faces.get(face_id)
        if face_id not in done or (face_id not in merged and known is not None and known.person_id is None):
            return NOT_MERGED
        return skip_reason(face_id, loose=True)

    loose_skipped = tuple(
        (face["id"], loose_reason(face["id"]))
        for face in recorded_faces
        if face["id"] not in done or face["id"] not in on_anchor
    )
    return UndoPlan(
        merge_id,
        version,
        anchor_id,
        tuple(people),
        tuple(skipped_people),
        tuple(skipped_faces),
        loose,
        loose_skipped,
        _anchor_plan(payload, results, anchor, first_name, first_date),
    )


def _set_by_run(results: dict[str, Any]) -> tuple[str | None, bool]:
    """The name and the hidden flag the merge run itself sent to the anchor, which its journal records.

    A run that asked for neither, or whose update Immich refused, dropped, or never sent, set nothing.
    A `pending` update counts only where the results list the anchor in flight, since only then did it go out.
    An update that Immich accepted but the re-read did not confirm counts as set.
    The current values decide then.
    """
    outcome: dict[str, Any] | None = results.get("anchor_update")
    if outcome is None or outcome.get("status") in NOT_APPLIED:
        return None, False
    if outcome.get("status") == "pending" and not any(
        item.get("kind") == "anchor" for item in results.get("in_flight", [])
    ):
        return None, False
    sent: dict[str, Any] = outcome.get("sent") or {}
    return (sent.get("name") or None), bool(sent.get("hide"))


def _anchor_plan(
    payload: dict[str, Any],
    results: dict[str, Any],
    anchor: MergePerson,
    first_name: tuple[str, str] | None,
    first_date: tuple[str, str] | None,
) -> AnchorPlan:
    recorded: dict[str, Any] | None = payload.get("anchor")
    known = recorded is not None
    set_name, set_hidden = _set_by_run(results)
    return AnchorPlan(
        known,
        known or "anchor_name" in payload,
        (recorded.get("name") if recorded is not None else payload.get("anchor_name")) or None,
        None if recorded is None else recorded.get("birth_date") or None,
        None if recorded is None else recorded.get("feature_face_id"),
        None if recorded is None else recorded.get("feature_face_asset_id"),
        anchor.feature_face_id,
        anchor.feature_face_asset_id,
        None if first_name is None else first_name[1],
        None if first_name is None else first_name[0],
        None if first_date is None else first_date[1],
        None if first_date is None else first_date[0],
        set_name,
        set_hidden,
    )


def _plan_of(
    person: dict[str, Any], restore: tuple[str, ...], skipped: tuple[tuple[str, str], ...], version: int
) -> PersonPlan:
    return PersonPlan(
        person["id"],
        person.get("name") or None,
        person.get("birth_date") or None,
        bool(person.get("is_hidden", False)),
        bool(person.get("is_favorite", False)),
        person.get("color") or None,
        person.get("feature_face_id"),
        person.get("feature_face_asset_id"),
        restore,
        skipped,
        version >= 2,
    )


def _results_document(
    plan: UndoPlan,
    done: dict[str, int],
    restored: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    failed: list[dict[str, str]],
    not_attempted: list[dict[str, str]],
    anchor: dict[str, str],
    holding: dict[str, Any],
    error: str | None,
) -> dict[str, Any]:
    """The part of the state document that the journal also stores, which has no in-flight ids."""
    return {
        "merge_id": plan.merge_id,
        "anchor_id": plan.anchor_id,
        "totals": {
            "people": len(plan.people),
            "faces": sum(len(person.faces) for person in plan.people),
            "loose_faces": len(plan.loose),
        },
        "done": done,
        "restored": restored,
        "skipped": skipped,
        "failed": failed,
        "not_attempted": not_attempted,
        "anchor": anchor,
        "holding": holding,
        "limits": plan.limits,
        "error": error,
    }


def _skipped_entries(plan: UndoPlan) -> list[dict[str, Any]]:
    """Every person and face the classification left out, with the plain reason."""
    entries: list[dict[str, Any]] = [
        {"id": person, "kind": "person", "name": name, "reason": reason} for person, name, reason in plan.skipped_people
    ]
    entries += [
        {"id": face, "kind": "face", "person_id": person, "reason": reason}
        for face, person, reason in plan.skipped_faces
    ]
    entries += [
        {"id": face, "kind": "face", "person_id": None, "reason": reason} for face, reason in plan.loose_skipped
    ]
    return entries


def _initial_results(plan: UndoPlan) -> dict[str, Any]:
    """The results of a run that has sent nothing yet."""
    document = _results_document(
        plan,
        {"people_restored": 0, "faces_restored": 0, "loose_faces_released": 0},
        [],
        _skipped_entries(plan),
        [],
        [],
        {"feature_face": "pending", "name": "pending", "birth_date": "pending", "hidden": "pending"},
        _no_holding(),
        None,
    )
    return {**document, "in_flight": []}


def _failure_text(error: ImmichError) -> str:
    """How a failed write reads: Immich's own refusal, or `unverified` where the call may still have landed."""
    return str(error) if error.refused else f"unverified: {error}"


def _may_exist(error: ImmichError, label: str) -> str:
    """The failure text of a create, which says where a 5xx or a transport error may have left a person Immich holds."""
    text = _failure_text(error)
    return text if error.refused else f"{text}. {label} may have been created in Immich; delete it there if it exists"


class UndoRun(JournaledRun):
    """One undo of a merge executing on a background thread."""

    kind: ClassVar[str] = UNDO_KIND

    def __init__(
        self,
        *,
        journal_id: int,
        started_at: str,
        mode: Mode,
        plan: UndoPlan,
        executor: UndoExecutor,
        workbench: Workbench,
        config_dir: Path,
    ) -> None:
        super().__init__(
            journal_id=journal_id,
            started_at=started_at,
            mode=mode,
            config_dir=config_dir,
            anchor_id=plan.anchor_id,
            workbench=workbench,
        )
        self._plan = plan
        self._executor = executor
        self._done = {"people_restored": 0, "faces_restored": 0, "loose_faces_released": 0}
        self._restored: list[dict[str, Any]] = []
        self._skipped = _skipped_entries(plan)
        self._failed: list[dict[str, str]] = []
        self._not_attempted: list[dict[str, str]] = []
        self._anchor = {"feature_face": "pending", "name": "pending", "birth_date": "pending", "hidden": "pending"}
        self._holding: dict[str, Any] = _no_holding()
        self._moved: set[str] = set()

    def results(self) -> dict[str, Any]:
        """The part of the state document that the journal also stores."""
        with self._lock:
            return _results_document(
                self._plan,
                dict(self._done),
                [{**entry, "face_ids": list(entry["face_ids"])} for entry in self._restored],
                list(self._skipped),
                list(self._failed),
                list(self._not_attempted),
                dict(self._anchor),
                {**self._holding, "face_ids": list(self._holding["face_ids"])},
                self._error,
            )

    def _fields(self) -> dict[str, Any]:
        in_flight = self._flight()
        with self._lock:
            held = {item["id"] for item in in_flight} | self._settled
        return {
            **self.results(),
            "in_flight": in_flight,
            "unsent": state.unsent_ids(
                self._plan.unsent_source(), {}, (), held, person_faces="face_ids", faces_key="loose_faces"
            ),
        }

    def _failed_with(self, item_id: str, kind: str, error: str) -> None:
        with self._lock:
            self._failed.append({"id": item_id, "kind": kind, "error": error})
            self._settled.add(item_id)

    def _not_sent(self, item_id: str, kind: str, reason: str) -> None:
        with self._lock:
            self._not_attempted.append({"id": item_id, "kind": kind, "reason": reason})
            self._settled.add(item_id)

    def _skip(self, item_id: str, person_id: str | None, reason: str) -> None:
        with self._lock:
            self._skipped.append({"id": item_id, "kind": "face", "person_id": person_id, "reason": reason})
            self._settled.add(item_id)

    def _skip_person(self, person: PersonPlan, reason: str, removed_id: str | None = None) -> None:
        entry: dict[str, Any] = {"id": person.old_id, "kind": "person", "name": person.name, "reason": reason}
        if removed_id is not None:
            entry["removed_id"] = removed_id
        with self._lock:
            self._skipped.append(entry)
            self._settled.add(person.old_id)

    def _ended(self) -> str:
        with self._lock:
            partial = bool(
                self._failed
                or self._not_attempted
                or any(entry["kind"] == "face" and entry["reason"] != NOT_MERGED for entry in self._skipped)
                or self._holding["deleted"] is False
            )
        return "partial" if partial else ("simulated" if self._mode == "dry_run" else "completed")

    def _close(self) -> None:
        self._executor.close()

    def _skip_rest(self, reason: str) -> None:
        for person in self._plan.people:
            with self._lock:
                unsettled = person.old_id not in self._settled
            if unsettled:
                self._not_sent(person.old_id, "person", reason)
            for face in person.faces:
                with self._lock:
                    unsettled = face not in self._settled
                if unsettled:
                    self._not_sent(face, "face", reason)
        for loose in self._plan.loose:
            with self._lock:
                unsettled = loose.id not in self._settled
            if unsettled:
                self._not_sent(loose.id, "face", reason)

    def _execute(self) -> None:
        try:
            for person in self._plan.people:
                self.check_stop()
                self._restore_person(person)
            self._release_loose()
        except Halt as halt:
            if halt.reason != ANCHOR_GONE:
                self._restore_anchor_after_halt(halt)
            raise
        self._restore_anchor()

    def _restore_anchor_after_halt(self, halt: Halt) -> None:
        """Still restore the anchor where people were recreated, so the run does not leave a name on two people.

        It runs only where a face landed, and it gives up where the anchor no longer exists.
        After an unexpected exception it does not run, so the report shows the anchor as not reached.
        The halt that ended the run stays what propagates, with its outcome and reason.
        A failure of this step is carried beside its error, so a stopped run still ends stopped.
        """
        with self._lock:
            landed = bool(self._moved)
        if not landed:
            return
        try:
            self._restore_anchor()
        except Exception as error:
            if not isinstance(error, Halt):
                self._settle_in_flight(error)
            text = str(error.error or error.reason) if isinstance(error, Halt) else f"{type(error).__name__}: {error}"
            after = f"The anchor restore after the halt failed: {text}"
            raise Halt(halt.outcome, halt.reason, halt.error, after=after) from error

    def _copied(self, value: str | None, source_id: str | None) -> str | None:
        """The value the merge copied, only where the person it came from has a face this run restored."""
        with self._lock:
            landed = {entry["old_id"] for entry in self._restored if entry["face_ids"]}
        return value if source_id in landed else None

    def _restore_person(self, person: PersonPlan) -> None:
        view = self._read_anchor(person.faces, every_face=True)
        on_anchor = set(view.people[self._anchor_id].face_ids)
        if not any(face in on_anchor for face in person.faces):
            for face in person.faces:
                self._skip(face, person.old_id, UNVERIFIABLE if view.faces.get(face) is None else MOVED_SINCE)
            self._skip_person(person, NOTHING_TO_RESTORE)
            self._land_saved()
            return
        flight = {
            "id": person.old_id,
            "kind": "person",
            "action": "create",
            **({"name": person.name} if person.name else {}),
        }
        label = f"A person named {person.name}" if person.name else "An unnamed person"
        try:
            new_id = self._write_once(flight, lambda: self._executor.create_person(person.create_fields()))
        except ImmichError as error:
            self._failed_with(person.old_id, "person", _may_exist(error, label))
            self._land_saved()
            raise Halt("failed", EARLIER_FAILURE, str(error)) from error
        entry: dict[str, Any] = {
            "old_id": person.old_id,
            "new_id": new_id,
            "name": person.name,
            "faces_restored": 0,
            "face_ids": [],
            "feature_face": "pending",
        }
        with self._lock:
            self._restored.append(entry)
            self._settled.add(person.old_id)
            self._done["people_restored"] += 1
        self._land_saved()
        try:
            landed = self._move_faces(new_id, list(person.faces), entry, person.old_id)
        except Exception:
            self._remove_if_empty(person, entry, RUN_ENDED)
            raise
        if not landed:
            self._remove_if_empty(person, entry, NOTHING_TO_RESTORE)
            return
        self._restore_feature_face(person, new_id, entry, landed)

    def _remove_if_empty(self, person: PersonPlan, entry: dict[str, Any], reason: str) -> None:
        """Delete a recreated person that no face landed on, where nothing is in flight that may have landed one.

        The report names the person as created and removed with `reason`, or, where the delete fails, names its new id.
        """
        with self._lock:
            empty = not entry["face_ids"]
        if not empty or self._flight():
            return
        new_id = entry["new_id"]
        item = {"id": new_id, "kind": "person", "action": "delete", **({"name": person.name} if person.name else {})}
        removed = True
        try:
            self._write_once(item, lambda: self._executor.delete_person(new_id))
        except ImmichError as error:
            removed = not error.refused and new_id not in self._workbench.merge_view([new_id], []).people
            if not removed:
                self._failed_with(
                    new_id, "person", f"The person was created empty and not removed: {_failure_text(error)}"
                )
        if removed:
            with self._lock:
                self._restored.remove(entry)
                self._done["people_restored"] -= 1
            self._skip_person(person, reason, removed_id=new_id)
        self._land_saved()

    def _move_faces(
        self, target_id: str, faces: list[str], entry: dict[str, Any] | None, owner: str | None
    ) -> set[str]:
        """Move faces from the anchor onto a person in groups, and answer the faces that verified there."""
        landed: set[str] = set()
        for start in range(0, len(faces), FACE_GROUP):
            if start:
                self.check_stop()
            landed |= self._move_group(target_id, faces[start : start + FACE_GROUP], entry, owner)
        return landed

    def _move_group(
        self, target_id: str, group: list[str], entry: dict[str, Any] | None, owner: str | None
    ) -> set[str]:
        """Send the faces of a group that a re-read shows on the anchor now, and verify each landed on the person.

        A 5xx or a transport error on a face does not end the run when the re-read shows it landed.
        The faces after it then follow.
        A face that is elsewhere after its call is a mismatch that ends the run.
        A face that no longer exists is recorded as failed, as in a merge, and the run goes on.
        """
        view = self._read_anchor(group, every_face=True)
        on_anchor = set(view.people[self._anchor_id].face_ids)
        sendable: list[str] = []
        for face in group:
            if face in on_anchor:
                sendable.append(face)
            else:
                self._skip(face, owner, UNVERIFIABLE if view.faces.get(face) is None else MOVED_SINCE)
        if not sendable:
            self._land_saved()
            return set()
        outcome = self._send_faces(target_id, sendable, self._executor.reassign_face)
        hard, send_error = outcome.hard, outcome.error
        landed: set[str] = set()
        if self._mode == "dry_run":
            landed = set(outcome.sent)
        elif outcome.sent:
            after = self._workbench.merge_view(
                [target_id, self._anchor_id], outcome.sent, every_face_of=[target_id, self._anchor_id]
            )
            target = after.people.get(target_id)
            held: set[str] = set(target.face_ids) if target is not None else set()
            anchor = after.people.get(self._anchor_id)
            kept: set[str] = set(anchor.face_ids) if anchor is not None else set()
            for face in outcome.sent:
                if face in held:
                    landed.add(face)
                elif face in after.faces or face in kept:
                    hard = True
                    send_error = send_error or "a face is not on the restored person after the call"
                    self._failed_with(face, "face", "verification failed: the face is not on the restored person")
                else:
                    self._failed_with(face, "face", "verification failed: the face no longer exists")
        with self._lock:
            self._settled |= landed
            self._moved |= landed
            if entry is not None:
                entry["faces_restored"] += len(landed)
                entry["face_ids"] += sorted(landed)
                self._done["faces_restored"] += len(landed)
            else:
                self._holding["faces"] += len(landed)
                self._holding["face_ids"] += sorted(landed)
        self._land_saved()
        if hard:
            raise Halt("failed", EARLIER_FAILURE, send_error)
        rest = sendable[len(outcome.sent) :]
        if rest:
            landed |= self._move_group(target_id, rest, entry, owner)
        return landed

    def _restore_feature_face(self, person: PersonPlan, new_id: str, entry: dict[str, Any], landed: set[str]) -> None:
        if person.feature_face_id is None or person.feature_face_id not in landed:
            status = "not_restored"
        elif person.feature_face_asset_id is None:
            status = "not_recorded"
        else:
            status = self._set_feature_face(new_id, person.feature_face_id, person.feature_face_asset_id)
        with self._lock:
            entry["feature_face"] = status
        self._land_saved()

    def _set_feature_face(self, person_id: str, face_id: str, asset_id: str) -> str:
        """Set a person's cover and verify it, and settle the write at once; the status is `restored` or `failed`.

        A 5xx or a transport error leaves the re-read to decide.
        """
        item = {"id": person_id, "kind": "feature_face", "action": "update"}
        refused = False
        lead = "verification failed"
        try:
            self._write_once(item, lambda: self._executor.update_person(person_id, {"featureFaceAssetId": asset_id}))
        except ImmichError as error:
            refused = error.refused
            lead = _failure_text(error)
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

    def _release_loose(self) -> None:
        faces = [face.id for face in self._plan.loose]
        if not faces:
            return
        self.check_stop()
        item = {"id": "holding", "kind": "holding", "action": "create", "name": HOLDING_NAME}
        label = f"A hidden person named '{HOLDING_NAME}'"
        try:
            holding_id = self._write_once(
                item, lambda: self._executor.create_person({"name": HOLDING_NAME, "isHidden": True})
            )
        except ImmichError as error:
            self._failed_with("holding", "holding", _may_exist(error, label))
            self._land_saved()
            raise Halt("failed", EARLIER_FAILURE, str(error)) from error
        with self._lock:
            self._holding["id"] = holding_id
        self._land_saved()
        try:
            self._move_faces(holding_id, faces, None, None)
        except Exception as error:
            self._settle_in_flight(error)
            self._delete_holding(holding_id)
            raise
        self._delete_holding(holding_id)

    def _delete_holding(self, holding_id: str) -> None:
        """Delete the holding person and verify its faces are unassigned; a failure is recorded.

        A 5xx or a transport error on the delete leaves the re-read to decide whether the person is gone.
        A re-read that fails after the delete was sent leaves `deleted` unknown, with `delete_sent` set.
        A face the store leaves out cannot be checked, and counts as released only once the person is confirmed gone.
        While the person still exists its faces still sit on it, so none counts.
        """
        item = {"id": holding_id, "kind": "holding", "action": "delete", "name": HOLDING_NAME}
        with self._lock:
            self._holding["delete_sent"] = True
        lead = "verification failed"
        try:
            self._write_once(item, lambda: self._executor.delete_person(holding_id))
        except ImmichError as error:
            lead = _failure_text(error)
            if error.refused:
                self._failed_with(holding_id, "holding", f"The holding person was not deleted: {error}")
                with self._lock:
                    self._holding["deleted"] = False
                    self._holding["delete_sent"] = False
                self._land_saved()
                return
        with self._lock:
            released = list(self._holding["face_ids"])
        if self._mode == "dry_run":
            with self._lock:
                self._holding["deleted"] = True
                self._done["loose_faces_released"] += len(released)
            self._land_saved()
            return
        try:
            view = self._workbench.merge_view([holding_id], released)
        except Exception as error:
            self._failed_with(holding_id, "holding", f"unverified: the delete was sent and its check failed: {error}")
            raise
        gone = holding_id not in view.people
        with self._lock:
            self._holding["deleted"] = gone
        if not gone:
            self._failed_with(holding_id, "holding", f"{lead}: the holding person still exists")
        for face in released:
            now = view.faces.get(face)
            if now is not None and now.person_id is not None:
                self._failed_with(
                    face, "face", "verification failed: the face is still assigned after the holding person"
                )
            elif gone:
                with self._lock:
                    self._done["loose_faces_released"] += 1
        self._land_saved()

    def _restore_anchor(self) -> None:
        plan = self._plan.anchor
        anchor = self._read_anchor(every_face=True).people[self._anchor_id]
        feature = self._restore_cover(anchor)
        with self._lock:
            self._anchor["feature_face"] = feature
        self._land_saved()
        fresh = self._read_anchor().people[self._anchor_id]
        if plan.set_name is not None:
            name = _clear_status(None, fresh.name, plan.set_name)
        elif plan.name_known:
            name = _clear_status(plan.name, fresh.name, self._copied(plan.copied_name, plan.copied_name_from))
        else:
            name = "not_recorded"
        date = (
            _clear_status(
                plan.birth_date, fresh.birth_date, self._copied(plan.copied_birth_date, plan.copied_birth_date_from)
            )
            if plan.recorded
            else "not_recorded"
        )
        hidden = "restored" if plan.set_hidden and fresh.is_hidden else "unchanged"
        changes: dict[str, Any] = {}
        if name == "restored":
            changes["name"] = ""
        if date == "restored":
            changes["birthDate"] = None
        if hidden == "restored":
            changes["isHidden"] = False
        if changes:
            name, date, hidden = self._clear_fields(changes, {"name": name, "birthDate": date, "isHidden": hidden})
        with self._lock:
            self._anchor = {"feature_face": feature, "name": name, "birth_date": date, "hidden": hidden}
        self._land_saved()

    def _restore_cover(self, anchor: MergePerson) -> str:
        """Put the anchor's cover back to the one the merge recorded, only where this undo moved the cover face away.

        Immich picks a random replacement when a cover face moves away.
        A cover this undo did not move is left alone, as it is the user's.
        The recorded cover is set only where its face is still on the anchor.
        """
        plan = self._plan.anchor
        with self._lock:
            moved = plan.start_feature_face_id in self._moved
        if self._mode == "dry_run" or not moved:
            return "unchanged"
        face, asset = plan.feature_face_id, plan.feature_face_asset_id
        if face is None or asset is None or face not in set(anchor.face_ids):
            return "not_restored"
        if face == anchor.feature_face_id:
            return "unchanged"
        return self._set_feature_face(self._anchor_id, face, asset)

    def _clear_fields(self, changes: dict[str, Any], statuses: dict[str, str]) -> tuple[str, str, str]:
        """Clear the anchor's name or birth date and unhide it, in one write, and verify it by a re-read.

        `statuses` holds each field's status by its key in `changes`; the answer gives the name, birth date, and hidden.
        """
        item = {"id": self._anchor_id, "kind": "anchor", "action": "update"}
        unknown: str | None = None
        try:
            self._write_once(item, lambda: self._executor.update_person(self._anchor_id, changes))
        except ImmichError as error:
            if error.refused:
                self._failed_with(self._anchor_id, "anchor", _failure_text(error))
                return _changed(changes, statuses, "failed")
            unknown = f"unverified: {error}"
        if self._mode == "live":
            try:
                anchor = self._read_anchor().people[self._anchor_id]
            except Exception as error:
                self._failed_with(
                    self._anchor_id, "anchor", f"unverified: the clear was sent and its check failed: {error}"
                )
                name, date, hidden = _changed(changes, statuses, "failed")
                with self._lock:
                    self._anchor = {**self._anchor, "name": name, "birth_date": date, "hidden": hidden}
                raise
            lead = unknown or "verification failed"
            if "name" in changes and anchor.name:
                statuses = {**statuses, "name": "failed"}
                self._failed_with(self._anchor_id, "anchor", f"{lead}: the name was not cleared")
            if "birthDate" in changes and anchor.birth_date:
                statuses = {**statuses, "birthDate": "failed"}
                self._failed_with(self._anchor_id, "anchor", f"{lead}: the birth date was not cleared")
            if "isHidden" in changes and anchor.is_hidden:
                statuses = {**statuses, "isHidden": "failed"}
                self._failed_with(self._anchor_id, "anchor", f"{lead}: the person was not unhidden")
        return statuses["name"], statuses["birthDate"], statuses["isHidden"]


def _changed(changes: dict[str, Any], statuses: dict[str, str], status: str) -> tuple[str, str, str]:
    """The three field statuses with every field that `changes` covers set to `status`."""
    merged = {key: (status if key in changes else value) for key, value in statuses.items()}
    return merged["name"], merged["birthDate"], merged["isHidden"]


def _clear_status(recorded: str | None, current: str | None, copied: str | None) -> str:
    """Whether a name or birth date on the anchor is one the merge copied, so that undoing the merge clears it.

    The status is `restored` where the anchor had none before and holds the value Immich copied now.
    It is `kept` where the anchor had its own, and `unchanged` where it has none.
    It is `changed_since` where the anchor holds another value, or none was copied from a person this undo recreates.
    """
    if recorded:
        return "kept"
    if not current:
        return "unchanged"
    return "restored" if current == copied else "changed_since"


def _no_holding() -> dict[str, Any]:
    return {"id": None, "faces": 0, "deleted": None, "delete_sent": False, "face_ids": []}


def sweep_undo(
    _conn: sqlite3.Connection, _journal_id: int, payload: dict[str, Any], results: dict[str, Any]
) -> dict[str, Any]:
    """An undo row keeps its `in_flight` ids, which may have reached Immich, and gains the ids never sent.

    Those are the planned people and faces that no results bucket accounts for.
    """
    extra: set[str] = set(results.get("holding", {}).get("face_ids", []))
    for restored in results.get("restored", []):
        extra.add(restored["old_id"])
        extra.update(restored.get("face_ids", []))
    buckets = ("failed", "not_attempted", "in_flight", "skipped")
    unsent = state.unsent_ids(payload, results, buckets, extra, person_faces="face_ids", faces_key="loose_faces")
    return {**results, "unsent": unsent}


def _undo_document(_config_dir: Path, row: dict[str, Any], _detail: bool) -> dict[str, Any]:
    """An undo row's own fields, which its results hold whole."""
    results: dict[str, Any] = row["results"]
    return {
        "merge_id": results.get("merge_id"),
        "anchor_id": row["anchor_id"],
        "totals": results.get("totals", {"people": 0, "faces": 0, "loose_faces": 0}),
        "done": results.get("done", {"people_restored": 0, "faces_restored": 0, "loose_faces_released": 0}),
        "restored": results.get("restored", []),
        "skipped": results.get("skipped", []),
        "failed": results.get("failed", []),
        "not_attempted": results.get("not_attempted", []),
        "anchor": results.get("anchor", {}),
        "holding": results.get("holding", _no_holding()),
        "limits": results.get("limits", []),
        "error": results.get("error"),
        "in_flight": results.get("in_flight", []),
        "unsent": results.get("unsent", []),
    }


UNDO = RunKind(UndoRun.kind, _undo_document, sweep_undo)


class UndoManager:
    """Validates, classifies, and journals the undo of a merge, and starts it as a run of the given `RunManager`."""

    def __init__(self, workbench: Workbench, environment: MergeEnvironment, runs: RunManager) -> None:
        self._workbench = workbench
        self._env = environment
        self._runs = runs

    def start(self, merge_id: str) -> dict[str, Any]:
        """Check the merge, the key, and the version, classify, journal, and start a run; or raise RunRefused."""
        if not merge_id.isdecimal():
            raise RunRefused(404, f"{merge_id} is not a merge")
        return self._runs.launch(lambda: self._begin(int(merge_id)))

    def _begin(self, merge_id: int) -> UndoRun:
        """Decide the mode and classify and journal an undo, under the run manager's lock; answer the unstarted run."""
        config_dir = self._env.config_dir
        row = state.get_merge(config_dir, merge_id)
        if row is None or row["kind"] != state.MERGE_KIND:
            raise RunRefused(404, f"{merge_id} is not a merge")
        if row["mode"] != "live":
            raise RunRefused(422, f"Merge {merge_id} was a dry run, so it moved nothing to undo")
        if row["outcome"] is None:
            raise RunRefused(409, f"Merge {merge_id} is still running")
        earlier = state.undo_run_for_merge(config_dir, merge_id, UNDO_KIND)
        if earlier is not None:
            raise RunRefused(409, f"Merge {merge_id} was already undone by run {earlier}")
        dry_run, _chunk = self._env.settings()
        mode = self._env.gate(
            dry_run=dry_run,
            needs=UNDO_PERMISSIONS,
            downgrades=[],
            subject="can undo a merge",
            purpose="undoing a merge",
        )
        payload = state.get_merge_payload(config_dir, merge_id)
        assert payload is not None
        plan = classify(merge_id, payload, row["results"], self._workbench, row["anchor_id"])
        started = state.now()
        executor: UndoExecutor = self._env.live_executor() if mode == "live" else DryRunUndoExecutor()
        journal_id, created = start_journal(
            config_dir, executor, plan.anchor_id, plan.payload(mode, started), mode, _initial_results(plan), UNDO_KIND
        )
        return UndoRun(
            journal_id=journal_id,
            started_at=created,
            mode=mode,
            plan=plan,
            executor=executor,
            workbench=self._workbench,
            config_dir=config_dir,
        )
