"""Undoing a merge: a run that replays a live merge's journal entry in reverse.

An undo run is its own kind of `merge_journal` row, whose payload names the merge it undoes and the plan it classified.
Every write is preceded by a journal row and followed by a re-read of Immich's assignments from the database.
A face is sent only when the re-read shows it on the anchor at that moment, so a face moved since is never touched.
Immich can move a face only to a person.
So the merge's loose faces return to unassigned by way of a holding person that the run creates, moves them to, and
deletes.
"""

import uuid
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Protocol

from immich_people_merge import state
from immich_people_merge.immich_client import ImmichError, has_permission
from immich_people_merge.merge import (
    ANCHOR_GONE,
    EARLIER_FAILURE,
    FACE_GROUP,
    GONE,
    Halt,
    MergeEnvironment,
    Mode,
    Run,
    RunKind,
    RunManager,
    RunRefused,
)
from immich_people_merge.tested_versions import write_refusal
from immich_people_merge.workbench import MergeFace, MergeView, Workbench

UNDO_KIND = state.MERGE_UNDO_KIND
UNDO_PAYLOAD_VERSION = 1
HOLDING_NAME = "ImmichPeopleMerge undo holding"
UNDO_PERMISSIONS = ("person.create", "person.update", "face.update", "person.delete")
NOT_MERGED = "not_merged"
MOVED_SINCE = "moved_since"
UNVERIFIABLE = "unverifiable"
NOTHING_TO_RESTORE = "nothing_to_restore"
V1_LIMITS = ("birth_date", "is_favorite", "color", "feature_face", "anchor_name", "anchor_birth_date")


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


class DryRunUndoExecutor:
    """Answers success for every write and returns synthetic ids for created people, and calls nothing."""

    def create_person(self, fields: dict[str, Any]) -> str:
        return str(uuid.uuid4())

    def update_person(self, person_id: str, fields: dict[str, Any]) -> None:
        return None

    def reassign_face(self, person_id: str, face_id: str) -> None:
        return None

    def delete_person(self, person_id: str) -> None:
        return None

    def close(self) -> None:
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
    """What the anchor held before the merge, which a version 1 journal did not record.

    `copied_names` and `copied_birth_dates` are those of the merged people, which a merge copies onto an anchor that
    had none.
    """

    recorded: bool
    name: str | None
    birth_date: str | None
    feature_face_id: str | None
    feature_face_asset_id: str | None
    copied_names: tuple[str, ...]
    copied_birth_dates: tuple[str, ...]

    def as_json(self) -> dict[str, Any]:
        return {
            "recorded": self.recorded,
            "name": self.name,
            "birth_date": self.birth_date,
            "feature_face_id": self.feature_face_id,
            "feature_face_asset_id": self.feature_face_asset_id,
            "copied_names": list(self.copied_names),
            "copied_birth_dates": list(self.copied_birth_dates),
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


def classify(merge_id: int, payload: dict[str, Any], workbench: ViewReader, anchor_id: str) -> UndoPlan:
    """Classify a merge payload against a fresh re-read of Immich's assignments.

    A recorded person whose id still exists was never merged. Of the faces of a person that is gone, a face is restored
    only when the re-read shows it on the anchor now. Every other face is skipped with the reason the re-read gives.
    A face the re-read cannot place is never restored.
    Raises `RunRefused` where the anchor no longer exists.
    """
    recorded_people: list[dict[str, Any]] = payload.get("people", [])
    recorded_faces: list[dict[str, Any]] = payload.get("faces", [])
    version = int(payload.get("payload_version", 1))
    person_ids = [person["id"] for person in recorded_people]
    face_ids = [face for person in recorded_people for face in person.get("face_ids", [])]
    face_ids += [face["id"] for face in recorded_faces]
    view = workbench.merge_view([anchor_id, *person_ids], face_ids, every_face_of=[anchor_id])
    anchor = view.people.get(anchor_id)
    if anchor is None:
        raise RunRefused(409, "The anchor person no longer exists in Immich, so nothing can be moved back from it")
    on_anchor = set(anchor.face_ids)

    def skip_reason(face_id: str, *, loose: bool) -> str:
        known: MergeFace | None = view.faces.get(face_id)
        if known is None:
            return GONE if loose else UNVERIFIABLE
        if loose and known.person_id is None:
            return NOT_MERGED
        return MOVED_SINCE

    people: list[PersonPlan] = []
    skipped_people: list[tuple[str, str | None, str]] = []
    skipped_faces: list[tuple[str, str, str]] = []
    merged_names: list[str] = []
    merged_dates: list[str] = []
    for person in recorded_people:
        old_id: str = person["id"]
        name: str | None = person.get("name") or None
        if old_id in view.people:
            skipped_people.append((old_id, name, NOT_MERGED))
            continue
        if name and not merged_names:
            merged_names.append(name)
        if person.get("birth_date") and not merged_dates:
            merged_dates.append(person["birth_date"])
        restore = tuple(face for face in person.get("face_ids", []) if face in on_anchor)
        skipped = tuple(
            (face, skip_reason(face, loose=False)) for face in person.get("face_ids", []) if face not in on_anchor
        )
        skipped_faces += [(face, old_id, reason) for face, reason in skipped]
        if not restore:
            skipped_people.append((old_id, name, NOTHING_TO_RESTORE))
            continue
        people.append(_plan_of(person, restore, skipped, version))
    loose = tuple(LooseFace(face["id"], face["asset_id"]) for face in recorded_faces if face["id"] in on_anchor)
    loose_skipped = tuple(
        (face["id"], skip_reason(face["id"], loose=True)) for face in recorded_faces if face["id"] not in on_anchor
    )
    recorded_anchor: dict[str, Any] | None = payload.get("anchor")
    anchor_plan = AnchorPlan(
        recorded_anchor is not None,
        None if recorded_anchor is None else recorded_anchor.get("name") or None,
        None if recorded_anchor is None else recorded_anchor.get("birth_date") or None,
        None if recorded_anchor is None else recorded_anchor.get("feature_face_id"),
        None if recorded_anchor is None else recorded_anchor.get("feature_face_asset_id"),
        tuple(merged_names),
        tuple(merged_dates),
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
        anchor_plan,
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
        {"feature_face": "pending", "name": "pending", "birth_date": "pending"},
        {"id": None, "faces": 0, "deleted": None},
        None,
    )
    return {**document, "in_flight": []}


class UndoRun(Run):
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
        super().__init__(journal_id=journal_id, started_at=started_at, mode=mode, config_dir=config_dir)
        self._plan = plan
        self._executor = executor
        self._workbench = workbench
        self._done = {"people_restored": 0, "faces_restored": 0, "loose_faces_released": 0}
        self._restored: list[dict[str, Any]] = []
        self._skipped = _skipped_entries(plan)
        self._failed: list[dict[str, str]] = []
        self._not_attempted: list[dict[str, str]] = []
        self._anchor = {"feature_face": "pending", "name": "pending", "birth_date": "pending"}
        self._holding: dict[str, Any] = {"id": None, "faces": 0, "deleted": None}
        self._in_flight: list[dict[str, str]] = []
        self._settled: set[str] = set()
        self._holding_faces: list[str] = []

    def results(self) -> dict[str, Any]:
        """The part of the state document that the journal also stores."""
        with self._lock:
            return _results_document(
                self._plan,
                dict(self._done),
                [dict(entry) for entry in self._restored],
                list(self._skipped),
                list(self._failed),
                list(self._not_attempted),
                dict(self._anchor),
                dict(self._holding),
                self._error,
            )

    def _fields(self) -> dict[str, Any]:
        with self._lock:
            in_flight = list(self._in_flight)
        return {**self.results(), "in_flight": in_flight}

    def _save(self, flight: list[dict[str, str]] | None = None) -> None:
        """Write the results with the given in-flight ids, or the current ones."""
        with self._lock:
            flight = list(self._in_flight) if flight is None else flight
        state.save_merge_results(self._config_dir, self.journal_id, {**self.results(), "in_flight": flight})

    def _begin_write(self, items: list[dict[str, str]]) -> None:
        """Journal the ids about to be sent as in flight, and only then hold them in memory as in flight."""
        self._save(items)
        with self._lock:
            self._in_flight = items

    def _land(self) -> None:
        """Clear the in-flight ids once each is settled, and journal that."""
        with self._lock:
            self._in_flight = []
        self._save()

    def _fail(self, item_id: str, kind: str, error: str) -> None:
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

    def _ended(self) -> str:
        with self._lock:
            partial = bool(
                self._failed
                or self._not_attempted
                or any(entry["kind"] == "face" and entry["reason"] != NOT_MERGED for entry in self._skipped)
                or self._holding["deleted"] is False
            )
        return "partial" if partial else ("simulated" if self._mode == "dry_run" else "completed")

    def _halted(self, reason: str) -> None:
        self._skip_rest(reason)
        self._land()

    def _crashed(self, error: Exception) -> None:
        with self._lock:
            flight, self._in_flight = self._in_flight, []
        for item in flight:
            with self._lock:
                skip = item["id"] in self._settled
            if not skip:
                self._fail(item["id"], item["kind"], f"unverified: {error}")
        self._skip_rest(EARLIER_FAILURE)
        self._land()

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

    def _require_anchor(self, faces: Sequence[str]) -> tuple[set[str], dict[str, Any]]:
        """Read the anchor's faces and the given faces in one step; the run ends where the anchor is gone."""
        view = self._workbench.merge_view([self._plan.anchor_id], faces, every_face_of=[self._plan.anchor_id])
        anchor = view.people.get(self._plan.anchor_id)
        if anchor is None:
            raise Halt("failed", ANCHOR_GONE, "The anchor person no longer exists in Immich")
        return set(anchor.face_ids), dict(view.faces)

    def _execute(self) -> None:
        for person in self._plan.people:
            self.check_stop()
            self._restore_person(person)
        self._release_loose()
        self._restore_anchor()

    def _restore_person(self, person: PersonPlan) -> None:
        self._begin_write([{"id": person.old_id, "kind": "person"}])
        try:
            new_id = self._executor.create_person(person.create_fields())
        except ImmichError as error:
            self._fail(person.old_id, "person", str(error) if error.status else f"unverified: {error}")
            self._land()
            raise Halt("failed", EARLIER_FAILURE, str(error)) from error
        entry: dict[str, Any] = {
            "old_id": person.old_id,
            "new_id": new_id,
            "name": person.name,
            "faces_restored": 0,
            "feature_face": "pending",
        }
        with self._lock:
            self._restored.append(entry)
            self._settled.add(person.old_id)
            self._done["people_restored"] += 1
        self._land()
        landed = self._move_faces(new_id, list(person.faces), entry, person.old_id)
        self._restore_feature_face(person, new_id, entry, landed)

    def _move_faces(
        self, target_id: str, faces: list[str], entry: dict[str, Any] | None, owner: str | None
    ) -> set[str]:
        """Move faces from the anchor onto a person in groups, and answer the faces that verified there."""
        landed: set[str] = set()
        for start in range(0, len(faces), FACE_GROUP):
            if start:
                self.check_stop()
            group = faces[start : start + FACE_GROUP]
            on_anchor, current = self._require_anchor(group)
            sendable: list[str] = []
            for face in group:
                if face in on_anchor:
                    sendable.append(face)
                else:
                    known = current.get(face)
                    reason = UNVERIFIABLE if known is None else MOVED_SINCE
                    self._skip(face, owner, reason)
            landed |= self._send_group(target_id, sendable, entry)
        return landed

    def _send_group(self, target_id: str, sendable: list[str], entry: dict[str, Any] | None) -> set[str]:
        self._begin_write([{"id": face, "kind": "face"} for face in sendable])
        sent: list[str] = []
        send_error: str | None = None
        for face in sendable:
            try:
                self._executor.reassign_face(target_id, face)
            except ImmichError as error:
                send_error = str(error)
                if error.status is None:
                    sent.append(face)
                else:
                    self._fail(face, "face", send_error)
                break
            sent.append(face)
        landed: set[str] = set()
        hard = send_error is not None
        if self._mode == "dry_run":
            landed = set(sent)
        elif sent:
            view = self._workbench.merge_view([target_id], sent, every_face_of=[target_id])
            target = view.people.get(target_id)
            held: set[str] = set(target.face_ids) if target is not None else set()
            for face in sent:
                if face in held:
                    landed.add(face)
                elif face not in view.faces:
                    self._fail(face, "face", "verification failed: the face no longer exists")
                else:
                    hard = True
                    send_error = send_error or "a face is not on the restored person after the call"
                    self._fail(face, "face", "verification failed: the face is not on the restored person")
        with self._lock:
            for face in landed:
                self._settled.add(face)
            if entry is not None:
                entry["faces_restored"] += len(landed)
                self._done["faces_restored"] += len(landed)
            elif landed:
                self._holding["faces"] += len(landed)
        if entry is None:
            self._holding_faces += sorted(landed)
        self._land()
        if hard:
            raise Halt("failed", EARLIER_FAILURE, send_error)
        return landed

    def _restore_feature_face(self, person: PersonPlan, new_id: str, entry: dict[str, Any], landed: set[str]) -> None:
        if person.feature_face_id is None or person.feature_face_id not in landed:
            with self._lock:
                entry["feature_face"] = "not_restored"
            self._land()
            return
        if person.feature_face_asset_id is None:
            with self._lock:
                entry["feature_face"] = "not_recorded"
            self._land()
            return
        status = self._set_feature_face(new_id, person.feature_face_id, person.feature_face_asset_id)
        with self._lock:
            entry["feature_face"] = status
        self._land()

    def _set_feature_face(self, person_id: str, face_id: str, asset_id: str) -> str:
        """Set a person's feature face and verify it; the status is `restored` or `failed`, the failure recorded."""
        self._begin_write([{"id": person_id, "kind": "feature_face"}])
        try:
            self._executor.update_person(person_id, {"featureFaceAssetId": asset_id})
        except ImmichError as error:
            self._fail(person_id, "feature_face", str(error) if error.status else f"unverified: {error}")
            return "failed"
        if self._mode == "live":
            view = self._workbench.merge_view([person_id], [])
            person = view.people.get(person_id)
            if person is None or person.feature_face_id != face_id:
                self._fail(person_id, "feature_face", "verification failed: the feature face is not the recorded one")
                return "failed"
        return "restored"

    def _release_loose(self) -> None:
        faces = [face.id for face in self._plan.loose]
        if not faces:
            return
        self.check_stop()
        self._begin_write([{"id": "holding", "kind": "holding"}])
        try:
            holding_id = self._executor.create_person({"name": HOLDING_NAME, "isHidden": True})
        except ImmichError as error:
            self._fail("holding", "holding", str(error) if error.status else f"unverified: {error}")
            self._land()
            raise Halt("failed", EARLIER_FAILURE, str(error)) from error
        with self._lock:
            self._holding["id"] = holding_id
        self._land()
        try:
            self._move_faces(holding_id, faces, None, None)
        except Exception:
            self._delete_holding(holding_id)
            raise
        self._delete_holding(holding_id)

    def _delete_holding(self, holding_id: str) -> None:
        """Delete the holding person and verify its faces are unassigned and still exist; a failure is recorded."""
        self._begin_write([{"id": holding_id, "kind": "holding"}])
        try:
            self._executor.delete_person(holding_id)
        except ImmichError as error:
            self._fail(holding_id, "holding", f"The holding person was not deleted: {error}")
            with self._lock:
                self._holding["deleted"] = False
            self._land()
            return
        released = list(self._holding_faces)
        if self._mode == "dry_run":
            with self._lock:
                self._holding["deleted"] = True
                self._done["loose_faces_released"] += len(released)
            self._land()
            return
        view = self._workbench.merge_view([holding_id], released)
        gone = holding_id not in view.people
        with self._lock:
            self._holding["deleted"] = gone
        if not gone:
            self._fail(holding_id, "holding", "verification failed: the holding person still exists")
        for face in released:
            now = view.faces.get(face)
            if now is None:
                self._fail(face, "face", "verification failed: the face no longer exists after the holding person")
            elif now.person_id is not None:
                self._fail(face, "face", "verification failed: the face is still assigned after the holding person")
            else:
                with self._lock:
                    self._done["loose_faces_released"] += 1
        self._land()

    def _restore_anchor(self) -> None:
        plan = self._plan.anchor
        if not plan.recorded:
            with self._lock:
                self._anchor = {"feature_face": "not_recorded", "name": "not_recorded", "birth_date": "not_recorded"}
            self._land()
            return
        view = self._workbench.merge_view([self._plan.anchor_id], [], every_face_of=[self._plan.anchor_id])
        anchor = view.people.get(self._plan.anchor_id)
        if anchor is None:
            raise Halt("failed", ANCHOR_GONE, "The anchor person no longer exists in Immich")
        feature = "unchanged"
        if plan.feature_face_id is not None and anchor.feature_face_id != plan.feature_face_id:
            if plan.feature_face_asset_id is None:
                feature = "not_recorded"
            elif plan.feature_face_id not in anchor.face_ids:
                feature = "moved_since"
            else:
                feature = self._set_feature_face(self._plan.anchor_id, plan.feature_face_id, plan.feature_face_asset_id)
        fresh = self._workbench.merge_view([self._plan.anchor_id], []).people.get(self._plan.anchor_id)
        if fresh is None:
            raise Halt("failed", ANCHOR_GONE, "The anchor person no longer exists in Immich")
        changes: dict[str, Any] = {}
        name = _clear_status(plan.name, fresh.name, plan.copied_names)
        date = _clear_status(plan.birth_date, fresh.birth_date, plan.copied_birth_dates)
        if name == "restored":
            changes["name"] = ""
        if date == "restored":
            changes["birthDate"] = None
        if changes:
            name, date = self._clear_fields(changes, name, date)
        with self._lock:
            self._anchor = {"feature_face": feature, "name": name, "birth_date": date}
        self._land()

    def _clear_fields(self, changes: dict[str, Any], name: str, date: str) -> tuple[str, str]:
        """Clear the anchor's name or birth date that the merge copied, in one write, and verify it by a re-read."""
        self._begin_write([{"id": self._plan.anchor_id, "kind": "anchor"}])
        try:
            self._executor.update_person(self._plan.anchor_id, changes)
        except ImmichError as error:
            self._fail(self._plan.anchor_id, "anchor", str(error) if error.status else f"unverified: {error}")
            return ("failed" if "name" in changes else name), ("failed" if "birthDate" in changes else date)
        if self._mode == "live":
            anchor = self._workbench.merge_view([self._plan.anchor_id], []).people.get(self._plan.anchor_id)
            if anchor is None:
                raise Halt("failed", ANCHOR_GONE, "The anchor person no longer exists in Immich")
            if "name" in changes and anchor.name:
                name = "failed"
                self._fail(self._plan.anchor_id, "anchor", "verification failed: the name was not cleared")
            if "birthDate" in changes and anchor.birth_date:
                date = "failed"
                self._fail(self._plan.anchor_id, "anchor", "verification failed: the birth date was not cleared")
        return name, date


def _clear_status(recorded: str | None, current: str | None, copied: Sequence[str]) -> str:
    """Whether a name or birth date on the anchor is one the merge copied, so that undoing the merge clears it.

    The status is `restored` where the anchor had none before and holds a merged person's now.
    It is `kept` where the anchor had its own, and `unchanged` where it has none.
    It is `changed_since` where the anchor holds a value that no merged person had.
    """
    if recorded:
        return "kept"
    if not current:
        return "unchanged"
    return "restored" if current in copied else "changed_since"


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
        "holding": results.get("holding", {"id": None, "faces": 0, "deleted": None}),
        "limits": results.get("limits", []),
        "error": results.get("error"),
        "in_flight": results.get("in_flight", []),
    }


UNDO = RunKind(UndoRun.kind, _undo_document)


class UndoManager:
    """Validates, classifies, and journals the undo of a merge, and starts it as a run of the given `RunManager`."""

    def __init__(
        self,
        workbench: Workbench,
        environment: MergeEnvironment,
        runs: RunManager,
        live_executor: Callable[[], UndoExecutor],
    ) -> None:
        self._workbench = workbench
        self._env = environment
        self._runs = runs
        self._live_executor = live_executor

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
        mode: Mode = "dry_run" if dry_run else "live"
        if mode == "live":
            permissions = self._env.permissions()
            if permissions is None:
                raise RunRefused(
                    403, "The API key's permissions could not be read, so whether it can undo a merge is unknown"
                )
            missing = [name for name in UNDO_PERMISSIONS if not has_permission(permissions, name)]
            if missing:
                raise RunRefused(403, f"The API key lacks {', '.join(missing)}, which undoing a merge needs")
            refusal = write_refusal(self._env.server_version, self._env.allow_untested_version)
            if refusal is not None:
                raise RunRefused(403, refusal)
        payload = state.get_merge_payload(config_dir, merge_id)
        if payload is None or not row["anchor_id"]:
            raise RunRefused(409, f"Merge {merge_id} has no readable journal entry")
        plan = classify(merge_id, payload, self._workbench, row["anchor_id"])
        started = state.now()
        executor: UndoExecutor = self._live_executor() if mode == "live" else DryRunUndoExecutor()
        try:
            journal_id, created = state.start_merge(
                config_dir, plan.anchor_id, plan.payload(mode, started), mode, _initial_results(plan), UNDO_KIND
            )
        except BaseException:
            executor.close()
            raise
        return UndoRun(
            journal_id=journal_id,
            started_at=created,
            mode=mode,
            plan=plan,
            executor=executor,
            workbench=self._workbench,
            config_dir=config_dir,
        )
