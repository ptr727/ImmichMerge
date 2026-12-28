"""Undoing a merge: a run that replays a live merge's journal entry in reverse.

An undo run is its own kind of `merge_journal` row, whose payload names the merge it undoes and the plan it classified.
Every write is preceded by a journal row and followed by a re-read of Immich's assignments from the database.
A face is sent only if the re-read just before its group, of at most 50 faces, showed it on the anchor.
A stopped, failed, or interrupted undo is resumed by another run, which reads the earlier runs' rows first.
So a person an earlier run recreated takes the rest of its faces, and is never created twice.
Immich can move a face only to a person.
So the merge's loose faces return to unassigned by way of a holding person that the run creates, moves them to, and
deletes.
A face move that unassigns faces does the same, and both runs share `HoldingRun` for it.
"""

import sqlite3
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, ClassVar, Protocol

from immich_merge import state
from immich_merge.face_store import PersonRecord
from immich_merge.immich_client import ImmichError
from immich_merge.merge import (
    ANCHOR_GONE,
    EARLIER_FAILURE,
    FACE_GROUP,
    GONE,
    DryRunExecutor,
    FaceMove,
    Halt,
    JournaledRun,
    MergeEnvironment,
    Mode,
    RunKind,
    RunManager,
    RunRefused,
    UndoExecutor,
    failure_text,
    landed_by_order,
    start_journal,
)
from immich_merge.state import UserState
from immich_merge.workbench import MergeFace, MergePerson, MergeView, Workbench

UNDO_KIND = state.MERGE_UNDO_KIND
UNDO_PAYLOAD_VERSION = 1
HOLDING_NAME = "ImmichMerge holding"
UNDO_PERMISSIONS = ("person.create", "person.update", "face.update", "person.delete")
NOT_MERGED = state.NOT_MERGED
MOVED_SINCE = "moved_since"
MAYBE_RETURNED = state.MAYBE_RETURNED
UNVERIFIABLE = "unverifiable"
NOTHING_TO_RESTORE = "nothing_to_restore"
RUN_ENDED = "run_ended"
ALREADY_RESTORED = state.ALREADY_RESTORED
RESTORED_PERSON_GONE = "restored_person_gone"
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
    """One merged person to restore: its fields and the faces to move back, with those skipped.

    `new_id` is the person to move the faces to, or None where one is to be created.
    That is the person an earlier undo recreated it as, or the merged person itself where Immich did not delete it.
    `cover_seen` is the cover that person last showed the earlier undo, and `cover_settled` says its cover step ran.
    `unreached` says that no face can have reached that person, so where it is gone by its turn it is created again.
    """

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
    new_id: str | None = None
    cover_seen: str | None = None
    cover_settled: bool = False
    unreached: bool = False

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

    def cover_left(self, person: MergePerson) -> bool:
        """Whether an earlier undo restored the recorded cover's face to its person and never set the cover.

        The cover must still be the one that undo last saw, since any other is the user's.
        """
        return (
            not self.cover_settled
            and self.feature_face_asset_id is not None
            and self.feature_face_id in person.face_ids
            and person.feature_face_id not in (None, self.feature_face_id)
            and person.feature_face_id == self.cover_seen
        )

    def matches(self, person: MergePerson) -> bool:
        """Whether a person holds every field the create sends."""
        if (person.name, person.is_hidden) != (self.name, self.is_hidden):
            return False
        return not self.extended or (person.is_favorite, person.birth_date, person.color) == (
            self.is_favorite,
            self.birth_date,
            self.color,
        )

    def as_json(self) -> dict[str, Any]:
        return {
            "id": self.old_id,
            "new_id": self.new_id,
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
    `settled` names the fields known to be empty at some moment since the merge, so a value there now is not its own.
    An earlier undo cleared one or found it empty, or a later merge found it empty.
    `hidden_later` says that a later merge, not undone since, hid the anchor too or found it hidden as asked.
    `restored_before` holds the old ids of the people whose restored person already holds a face of theirs.
    `cover_due` says that an earlier undo moved the cover away, never put it back, and left the cover the anchor has.
    `cover_left` is the status of a cover that one moved away and that shows another cover than it left, or None.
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
    settled: frozenset[str] = frozenset()
    hidden_later: bool = False
    restored_before: frozenset[str] = frozenset()
    cover_due: bool = False
    cover_left: str | None = None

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
            "settled": sorted(self.settled),
            "hidden_later": self.hidden_later,
            "restored_before": sorted(self.restored_before),
            "cover_due": self.cover_due,
            "cover_left": self.cover_left,
        }


@dataclass(frozen=True)
class LooseFace:
    """A loose face the merge assigned to the anchor, which the undo returns to unassigned."""

    id: str
    asset_id: str


@dataclass(frozen=True)
class UndoPlan:
    """A merge's journal entry classified against Immich as it is now.

    `resumes` holds the earlier undo runs this one continues.
    `holding_id` is a holding person one of them left behind, and `held` the loose faces it holds already.
    `resent` holds the faces to send that were in flight when an earlier run ended, which may have landed then.
    `newest_person` is when Immich made its newest person, read before this run creates any.
    """

    merge_id: int
    merge_payload_version: int
    anchor_id: str
    people: tuple[PersonPlan, ...]
    skipped_people: tuple[tuple[str, str | None, str], ...]
    skipped_faces: tuple[tuple[str, str, str], ...]
    loose: tuple[LooseFace, ...]
    loose_skipped: tuple[tuple[str, str], ...]
    anchor: AnchorPlan
    resumes: tuple[int, ...] = ()
    holding_id: str | None = None
    held: frozenset[str] = frozenset()
    resent: frozenset[str] = frozenset()
    newest_person: str | None = None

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
            "resumes": list(self.resumes),
            "newest_person": self.newest_person,
            "holding_id": self.holding_id,
            "held_faces": sorted(self.held),
            "resent_faces": sorted(self.resent),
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


@dataclass(frozen=True)
class EarlierPerson:
    """The person that takes a merged person's faces: the one an earlier undo recreated, or the merged person itself.

    `landed` holds the faces a re-read showed on it.
    `unsure` holds those in flight when a run ended, as one group for each such run, in the order they were sent.
    `cover` is the cover the runs last saw on it, None where none did, and `cover_settled` says its cover step ran.
    """

    new_id: str
    landed: frozenset[str] = frozenset()
    unsure: tuple[tuple[str, ...], ...] = ()
    cover: str | None = None
    cover_settled: bool = False


@dataclass(frozen=True)
class LostCreate:
    """A create that went out and was never answered: the run that sent it, and that run's `newest_person`."""

    run: int
    newest_person: str | None


@dataclass(frozen=True)
class Earlier:
    """What the earlier live undo runs of a merge did, read from their journal rows alone.

    `people` maps a merged person's old id to the one person that takes its faces.
    `lost` maps an old id to its create that may have landed unanswered.
    `holdings` holds the holding persons not known to be deleted.
    `released` holds the loose faces that reached one, and `loose_unsure` the groups in flight when a run ended.
    `recorded` holds only the loose faces a run recorded on a holding person, without those a later merge lists.
    `loose_run` is the newest run that had loose faces in flight when it ended, and 0 for none.
    `settled` names the anchor's fields that a run cleared or found empty.
    `cover_moved` is the anchor's cover that a run moved away without putting the recorded one back.
    `anchor_cover` is the cover the anchor last showed after that.
    """

    runs: tuple[int, ...] = ()
    people: Mapping[str, EarlierPerson] = field(default_factory=lambda: {})
    lost: Mapping[str, LostCreate] = field(default_factory=lambda: {})
    holdings: tuple[str, ...] = ()
    released: frozenset[str] = frozenset()
    loose_unsure: tuple[tuple[str, ...], ...] = ()
    settled: frozenset[str] = frozenset()
    cover_moved: str | None = None
    anchor_cover: str | None = None
    recorded: frozenset[str] = frozenset()
    loose_run: int = 0


def read_earlier(rows: Iterable[state.UndoRow], later: Sequence[state.LaterMerge] = ()) -> Earlier:
    """Fold the earlier live undo runs of a merge, oldest first, into what they left.

    A merge lists only faces that are off its anchor.
    So a face in flight that a merge begun after that run lists counts as returned.
    """
    earlier = Earlier()
    for row in rows:
        anchor_id: str = row.payload["anchor_id"]
        since = (merge for merge in later if merge.journal_id > row.journal_id)
        listed = set[str]().union(*(_faces_of(merge.payload, anchor_id) for merge in since))
        earlier = _after_run(earlier, row, listed)
    return earlier


def _faces_of(payload: dict[str, Any], anchor_id: str, ids: Collection[str] | None = None) -> set[str]:
    """The faces a merge lists, of its people and loose, or only of the people and loose faces named in `ids`.

    A merge of the anchor itself into another person lists faces that are on the anchor, so that entry is left out.
    """
    faces = {face["id"] for face in payload.get("faces", []) if ids is None or face["id"] in ids}
    for person in payload.get("people", []):
        if person["id"] != anchor_id and (ids is None or person["id"] in ids):
            faces.update(person.get("face_ids", []))
    return faces


def _after_run(earlier: Earlier, row: state.UndoRow, listed: Collection[str]) -> Earlier:
    """Add one run to what the runs before it left.

    A run that ended in a person's first face group never saw its cover.
    Immich gives a person with no cover the first face that moves to it, so that face stands for the cover then.
    A merged person that Immich did not delete kept its cover, so no face stands for that.
    A loose face the run found on the holding person was not sent by it, so it stays in its group as proof.
    """
    payload, results = row.payload, row.results
    owner = {face: person["id"] for person in payload["people"] for face in person["face_ids"]}
    unverified = [entry for entry in results.get("failed", []) if state.is_unverified(entry)]
    uncertain: list[dict[str, Any]] = [*results.get("in_flight", []), *unverified]
    unsure = [entry["id"] for entry in uncertain if entry["kind"] == "face"]
    people, lost = dict(earlier.people), dict(earlier.lost)
    for entry in results["restored"]:
        old_id: str = entry["old_id"]
        before = people.get(old_id)
        if before is None or before.new_id != entry["new_id"]:
            before = EarlierPerson(entry["new_id"])
        landed = before.landed | set(entry["face_ids"])
        flying = tuple(face for face in unsure if owner.get(face) == old_id)
        left = still_unsure(before.unsure, entry["face_ids"], flying)
        landed |= set(flying).intersection(listed)
        first = flying[0] if flying and entry["new_id"] != old_id else None
        cover = entry.get("cover") or before.cover or first
        settled = before.cover_settled or entry["feature_face"] not in ("pending", "failed")
        people[old_id] = EarlierPerson(entry["new_id"], landed, left, cover, settled)
        lost.pop(old_id, None)
    restored = {entry["old_id"] for entry in results["restored"]}
    planned = {person["id"] for person in payload["people"]}
    for entry in uncertain:
        if entry["kind"] == "person" and entry["id"] in planned - restored:
            lost[entry["id"]] = LostCreate(row.journal_id, payload.get("newest_person"))
    holding: dict[str, Any] = results["holding"]
    holdings = [held for held in earlier.holdings if held != holding["id"]]
    if holding["id"] is not None and holding["deleted"] is not True:
        holdings.append(holding["id"])
    released = set(holding["face_ids"])
    loose = tuple(face for face in unsure if face not in owner)
    anchor: dict[str, str] = results["anchor"]
    settled_fields = {key for key in ("name", "birth_date", "hidden") if anchor.get(key) in ("restored", "unchanged")}
    cover_moved, anchor_cover = earlier.cover_moved, earlier.anchor_cover
    start: str | None = payload["anchor"]["start_feature_face_id"]
    if anchor["feature_face"] not in ("pending", "failed"):
        cover_moved = anchor_cover = None
    elif start in released or start in unsure or any(start in entry["face_ids"] for entry in results["restored"]):
        cover_moved, anchor_cover = start, results.get("anchor_cover")
    return Earlier(
        (*earlier.runs, row.journal_id),
        people,
        lost,
        tuple(holdings),
        earlier.released | released | set(loose).intersection(listed),
        still_unsure(earlier.loose_unsure, released - set(payload["held_faces"]), loose),
        earlier.settled | settled_fields,
        cover_moved,
        anchor_cover,
        earlier.recorded | released,
        row.journal_id if loose else earlier.loose_run,
    )


def still_unsure(
    before: tuple[tuple[str, ...], ...], landed: Collection[str], flying: tuple[str, ...]
) -> tuple[tuple[str, ...], ...]:
    """The groups in flight before this run, without the faces it recorded or sent again, then its own group."""
    known = {*landed, *flying}
    groups = (*(tuple(face for face in group if face not in known) for group in before), flying)
    return tuple(group for group in groups if group)


def older_undo_claims(user: UserState, run_id: int, destination: str, *, on_no_person: Collection[str]) -> set[str]:
    """The faces that undo runs begun after a run, of runs before it, claim against its undo.

    Such an undo is a newer decision of the user than the run.
    A face it returned, found back, or restored is claimed, wherever it went.
    One whose write it cannot vouch for is claimed only where it was to go to `destination`, where the run put it.
    A run that unassigned faces put them on no person, which is where a merge's undo sends its loose faces.
    It sends them by way of its holding person, and no undo of a move sends a face to no person.
    So such a loose face is claimed too, only while it is in `on_no_person`, since only there would that undo take it.
    `on_no_person` is empty for a run that did not unassign.
    """
    merges, moves = state.undos_of_older_runs(user, run_id)
    claimed: set[str] = set()
    for row in moves:
        claimed |= state.returned_faces([row])
        if row.payload["person_id"] == destination:
            claimed |= state.move_faces(row.results)[1]
    for row in merges:
        claimed.update(*(entry["face_ids"] for entry in row.results.get("restored", [])))
        claimed.update(row.results.get("holding", {}).get("face_ids", []))
        sent_to = {entry["old_id"] for entry in row.results.get("restored", []) if entry["new_id"] == destination}
        owned = {face for person in row.payload["people"] if person["id"] in sent_to for face in person["face_ids"]}
        owned |= {face["id"] for face in row.payload["loose_faces"] if face["id"] in on_no_person}
        claimed |= owned & state.move_faces(row.results)[1]
    return claimed


def claimed_after(
    user: UserState, move_id: int, target_id: str, owners: Mapping[str, str | None], *, unassign: bool = False
) -> set[str]:
    """The faces that live runs begun after a move claim against its undo.

    A face a later run recorded as moved is claimed, wherever it went.
    One whose write a later move cannot vouch for is claimed where it was to go to this move's target.
    It is claimed too where `owners` shows it on that later move's own target, since the write landed.
    A move that unassigns faces sends them to no person, so for two such moves that is one target.
    A face on no person is on its target too, since its holding person may be deleted by now.
    Elsewhere it did not land, or this undo does not take it.
    That claim is not made where an undo of an older run holds the face against the later move.
    The later move's undo cannot take it then, and neither undo could finish.
    A claim ends once the later run's own undo returned the face, or, for a merge, once its undo ended.
    Later undos of runs before the move claim too (`older_undo_claims`).
    """
    loose = {face for face, owner in owners.items() if owner is None}
    claimed = older_undo_claims(user, move_id, target_id, on_no_person=loose if unassign else ())
    for move in state.later_moves(user, move_id):
        moved, uncertain = state.move_faces(move.results)
        if uncertain and move.target_id is not None:
            to_target = move.target_id == target_id or bool(unassign and move.results.get("unassign"))
            on_no_person = loose if move.results.get("unassign") else set[str]()
            reached = {
                face for face in uncertain if to_target or face in on_no_person or owners.get(face) == move.target_id
            }
            moved |= reached - older_undo_claims(user, move.journal_id, move.target_id, on_no_person=on_no_person)
        claimed |= moved - move.returned
    for merge in state.later_merges(user, move_id, ""):
        if state.undo_state(user, merge.journal_id).finished is not None:
            continue
        merged = {entry["id"] for entry in merge.results.get("merged", [])}
        ids = merged | _reached(merge.results) if merge.anchor_id == target_id else merged
        returned: set[str] = set()
        for row in state.live_undo_rows(user, merge.journal_id):
            returned.update(*(entry["face_ids"] for entry in row.results.get("restored", [])))
            returned.update(row.results.get("holding", {}).get("face_ids", []))
        claimed |= _faces_of(merge.payload, merge.anchor_id, ids) - returned
    return claimed


def newest_person(people: Iterable[PersonRecord]) -> str | None:
    """When Immich made its newest person, by its database's clock, or None where no person has a date."""
    newest = max((person.created_at for person in people if person.created_at is not None), default=None)
    return None if newest is None else newest.isoformat()


def _made_after(person: PersonRecord, moment: str | None) -> bool:
    return person.created_at is not None and (moment is None or person.created_at > datetime.fromisoformat(moment))


def resolve_lost(
    earlier: Earlier,
    payload: dict[str, Any],
    anchor_id: str,
    people: Sequence[PersonRecord],
    workbench: ViewReader,
    created: Collection[str] = (),
    listed: Collection[str] = (),
) -> Earlier:
    """Decide from a fresh read whether each create that went unanswered landed.

    A person it left holds no face, since faces follow only an answered create.
    Immich also made it after the run read its newest person.
    None in `created` or `listed` is taken for it.
    `created` holds the people that face moves created and the undo runs of every merge restored.
    No run of this merge learned the id of such a person.
    `listed` holds the people a later merge lists with a face.
    Such a person can be it, given a face since, or can be somebody else, and nothing tells the two apart.
    The undo of that later merge restores the person under its own id, so it can be in `created` as well.
    A second person of one name can be merged by hand, but the mixed faces of two people are hard to separate.
    With no such person that has every field the create sent, the create never landed.
    Of several matches for lost creates with equal fields, each takes the oldest left, so none is taken twice.
    A newer run's create matches only what was made after that run began, so an older create must not take that.
    Raises `RunRefused` where more match than there are such lost creates, since one of them is then not a run's.
    It also raises it where a new person of that name already holds a face of the merged one, moved there by hand.
    """
    recorded: list[dict[str, Any]] = payload.get("people", [])
    version = state.payload_version(payload)
    plans = {person["id"]: _plan_of(person, (), (), version) for person in recorded if person["id"] in earlier.lost}
    unmatched = [plan.create_fields() for plan in plans.values()]
    known = set(created)
    found = dict(earlier.people)
    for person in recorded:
        lost = earlier.lost.get(person["id"])
        if lost is None:
            continue
        plan = plans[person["id"]]
        named = [
            item
            for item in people
            if item.id not in known and item.name == plan.name and _made_after(item, lost.newest_person)
        ]
        named.sort(key=lambda item: item.created_at or datetime.max)
        ids = [item.id for item in named]
        view = workbench.merge_view([anchor_id, *ids], [], every_face_of=[anchor_id, *ids])
        faces = set(person.get("face_ids", []))
        anchor = view.people.get(anchor_id)
        if anchor is None or faces.isdisjoint(anchor.face_ids):
            continue
        now = [view.people[item] for item in ids if item in view.people]
        label = f"a person named {plan.name}" if plan.name else "an unnamed person"
        begun = f"Undo run {lost.run} may have created {label} in Immich before it ended"
        taken = [item.id for item in now if not faces.isdisjoint(item.face_ids)]
        if taken:
            raise RunRefused(
                409,
                f"{begun}, and {', '.join(taken)} already holds some of that person's faces. "
                "In Immich, move those faces back to the person the merge kept, then resume the undo",
            )
        matches = [item.id for item in now if not item.face_ids and item.id not in listed and plan.matches(item)]
        if len(matches) > unmatched.count(plan.create_fields()):
            raise RunRefused(
                409,
                f"{begun}, and {', '.join(matches)} all fit. "
                "They hold no faces. Open each in Immich at /people/ and its id and delete it, then resume the undo",
            )
        if matches:
            found[person["id"]] = EarlierPerson(matches[0])
            known.add(matches[0])
            unmatched.remove(plan.create_fields())
    return replace(earlier, people=found)


def _reached(results: dict[str, Any]) -> set[str]:
    """The ids a merge's results record as merged, or that its writes may have reached.

    Those are the merged, those in flight when it was interrupted, every failed person, and a face failed unverified.
    """
    done = {entry["id"] for bucket in ("merged", "in_flight") for entry in results.get(bucket, [])}
    return done | {
        entry["id"]
        for entry in results.get("failed", [])
        if (entry.get("kind") == "person" and entry["id"] not in results.get("kept", [])) or state.is_unverified(entry)
    }


def _reach_of(anchor_id: str, merge: state.LaterMerge) -> set[str]:
    """The people and faces a merge reached, a person counting only where the merge found a face on it."""
    reached = _reached(merge.results)
    held = {person["id"] for person in merge.payload.get("people", []) if person.get("face_ids")}
    return _faces_of(merge.payload, anchor_id, reached) | (held & reached)


def _standing(payload: dict[str, Any], people: Mapping[str, MergePerson], on_anchor: Collection[str]) -> set[str]:
    """The people that still exist and that a merge cannot have emptied.

    Immich moves all of a person's faces in one step, and can then fail to delete the person.
    So a person that a merge emptied holds none of the faces the merge lists, and some of those are on the anchor now.
    `people` must hold every face of each of them, since one that the store leaves out shows that nothing moved.
    """
    emptied: set[str] = set()
    for person in payload.get("people", []):
        now = people.get(person["id"])
        faces = set(person.get("face_ids", []))
        if now is not None and faces.isdisjoint(now.face_ids) and faces.intersection(on_anchor):
            emptied.add(now.id)
    return people.keys() - emptied


def _took(results: dict[str, Any], reached_since: Collection[str], standing: Collection[str]) -> set[str]:
    """The ids of the people and loose faces that a merge took, which only its undo may return.

    A person in `standing` was not taken (`_standing`).
    Otherwise the merge took what it recorded as merged.
    What it only may have reached it took unless it is in `reached_since`, which newer merges reached, into any person.
    """
    merged = {entry["id"] for entry in results.get("merged", [])}
    return (merged | (_reached(results) - set(reached_since))) - set(standing)


def _still_taken(moves: Iterable[state.LaterMove]) -> set[str]:
    """The faces that the face moves took, or may have, and have not returned."""
    taken: set[str] = set()
    for move in moves:
        moved, uncertain = state.move_faces(move.results)
        taken |= (moved | uncertain) - move.returned
    return taken


def _moved_onto(anchor_id: str, moves: Iterable[state.LaterMove], after: int = 0) -> set[str]:
    """The faces that face moves begun after the run `after` put on the anchor, and have not returned."""
    return _still_taken(move for move in moves if move.journal_id > after and move.target_id == anchor_id)


def _claimed(
    anchor: MergePerson,
    later: Sequence[state.LaterMerge],
    people: Mapping[str, MergePerson],
    moves: Sequence[state.LaterMove] = (),
    older: Collection[str] = (),
) -> set[str]:
    """The faces that newer merges and face moves put on the anchor and still claim, which are theirs to return.

    A claim ends with that run's undo, and it says nothing about what the older merge took or already returned.
    `older` holds the faces that later undos of older runs claim (`older_undo_claims`).
    """
    faces = _moved_onto(anchor.id, moves) | set(older)
    reached_since: set[str] = set()
    for merge in reversed(later):
        if merge.anchor_id == anchor.id and not merge.undone:
            standing = _standing(merge.payload, people, anchor.face_ids)
            since = reached_since | _moved_onto(anchor.id, moves, merge.journal_id)
            took = _took(merge.results, since, standing) | merge.returned
            faces |= _faces_of(merge.payload, anchor.id, took)
        reached_since |= _reach_of(anchor.id, merge)
    return faces


def emptied_later(merges: Iterable[state.LaterMerge]) -> frozenset[str]:
    """The anchor's fields that later merges found empty, so a value there now was set after the merge being undone.

    A merge records the anchor as it starts, and it hides only an anchor that it reads as not hidden.
    """
    fields: set[str] = set()
    for merge in merges:
        anchor: dict[str, Any] | None = merge.payload.get("anchor")
        if anchor is not None:
            fields.update(key for key in ("name", "birth_date") if not anchor.get(key))
            if not anchor.get("is_hidden"):
                fields.add("hidden")
        elif "anchor_name" in merge.payload and not merge.payload["anchor_name"]:
            fields.add("name")
        if _set_by_run(merge.results)[1]:
            fields.add("hidden")
    return frozenset(fields)


def _hidden_later(merges: Iterable[state.LaterMerge]) -> bool:
    """Whether a later merge that still stands hid the anchor, or was asked to and found it hidden already."""
    for merge in merges:
        update: dict[str, Any] = merge.results.get("anchor_update") or {}
        dropped: list[dict[str, str]] = update.get("dropped", [])
        if not merge.undone and (_set_by_run(merge.results)[1] or any(item["field"] == "hide" for item in dropped)):
            return True
    return False


def classify(
    merge_id: int,
    payload: dict[str, Any],
    results: dict[str, Any],
    workbench: ViewReader,
    anchor_id: str,
    earlier: Earlier | None = None,
    later: Sequence[state.LaterMerge] = (),
    moves: Sequence[state.LaterMove] = (),
    older: Collection[str] = (),
) -> UndoPlan:
    """Classify what a merge did against a fresh re-read of Immich's assignments.

    A person or a face is returned only where the answer to each of three questions is yes.
    Did this merge take it (`_took`)? Everything it did not take is skipped as `not_merged`.
    Is it still to be returned, the `earlier` runs of this undo not having done so (`read_earlier`)?
    Is it free of any claim of a newer merge or face move onto the anchor (`_claimed`)?
    A loose face not recorded as merged, and unassigned now, was never assigned by the merge, so it is `not_merged`.
    Of the faces of a person that was taken, a face is restored only when the re-read shows it on the anchor now.
    Every other face is skipped with the reason the re-read gives.
    A face the re-read cannot place is never restored.
    The anchor's fields that one of the `later` merges into it found empty or hid are not this undo's to clear.
    Where `earlier` undo runs exist, the plan holds only what they left.
    A person they recreated is reused, whatever its name is now.
    So is a merged person that still exists, since the merge emptied it and Immich did not delete it (`_standing`).
    One that is gone, and that a face reached or may have, is not recreated, since the user deleted or merged it.
    Immich deletes a person with no faces by itself each night, so one that no face reached is created again.
    That is one with no face known to have reached it, whose faces in flight are all on the anchor.
    A face they restored that is on the anchor again was put back there since, so it is left.
    A face on the anchor that only the order of the sends shows as returned is left too, as `maybe_returned`.
    It may never have moved back, so such a skip keeps the undo open (`state.undo_ended`).
    A loose face that no run recorded as released, and that the store no longer holds, is no proof for the others.
    A face on no person is no proof where a later face move unassigned it, and has not returned it.
    That is a move begun after the newest run with loose faces in flight.
    Raises `RunRefused` where the anchor no longer exists.
    """
    earlier = earlier or Earlier()
    recorded_people: list[dict[str, Any]] = payload.get("people", [])
    recorded_faces: list[dict[str, Any]] = payload.get("faces", [])
    version = state.payload_version(payload)
    done = _reached(results)
    here = [merge for merge in later if merge.anchor_id == anchor_id]
    merged = {entry["id"] for entry in results.get("merged", [])}
    person_ids = [person["id"] for person in recorded_people if person["id"] in done]
    face_ids = [face for person in recorded_people if person["id"] in done for face in person.get("face_ids", [])]
    face_ids += [face["id"] for face in recorded_faces if face["id"] in done]
    whole = [anchor_id, *(person.new_id for person in earlier.people.values()), *earlier.holdings]
    person_ids += [person["id"] for merge in here for person in merge.payload.get("people", [])]
    view = workbench.merge_view([*whole, *person_ids], face_ids, every_face_of=[*whole, *person_ids])
    anchor = view.people.get(anchor_id)
    if anchor is None:
        raise RunRefused(409, "The anchor person no longer exists in Immich, so nothing can be moved back from it")
    on_anchor = set(anchor.face_ids)
    claimed = _claimed(anchor, later, view.people, moves, older)
    reached_since = _moved_onto(anchor_id, moves).union(*(_reach_of(anchor_id, merge) for merge in later))
    took = _took(results, reached_since, _standing(payload, view.people, on_anchor))
    took |= {old_id for old_id, prior in earlier.people.items() if prior.landed or old_id in view.people}

    doubted: set[str] = set()

    def skip_reason(face_id: str, *, loose: bool) -> str:
        if face_id in on_anchor:
            return MAYBE_RETURNED if face_id in doubted else MOVED_SINCE
        known: MergeFace | None = view.faces.get(face_id)
        if known is None:
            return GONE if loose else UNVERIFIABLE
        return MOVED_SINCE

    people: list[PersonPlan] = []
    skipped_people: list[tuple[str, str | None, str]] = []
    skipped_faces: list[tuple[str, str, str]] = []
    restored_before: set[str] = set()
    resent: set[str] = set()
    first_name: tuple[str, str] | None = None
    first_date: tuple[str, str] | None = None
    for person in recorded_people:
        old_id: str = person["id"]
        name: str | None = person.get("name") or None
        if old_id not in took:
            skipped_people.append((old_id, name, NOT_MERGED))
            continue
        if name and first_name is None:
            first_name = (old_id, name)
        if person.get("birth_date") and first_date is None:
            first_date = (old_id, person["birth_date"])
        faces: list[str] = person.get("face_ids", [])
        prior = earlier.people.get(old_id) or (EarlierPerson(old_id) if old_id in view.people else None)
        target = None if prior is None else view.people.get(prior.new_id)
        there = set[str]() if target is None else set(target.face_ids)
        unsure = set[str]() if prior is None else {face for group in prior.unsure for face in group}
        unreached = prior is not None and not prior.landed and not there and unsure <= on_anchor
        gone = prior is not None and target is None and not unreached
        # A face that a newer face move put on the restored person is no proof of what this undo landed.
        proof = there if prior is None else there - _moved_onto(prior.new_id, moves)
        inferred = set[str]() if prior is None else landed_by_order(prior.unsure, proof) - prior.landed
        returned = set[str]() if prior is None else prior.landed | inferred
        doubted |= inferred - claimed
        withheld = claimed | returned
        if not there.isdisjoint(faces):
            restored_before.add(old_id)
        left = tuple(face for face in faces if face in on_anchor and face not in withheld)
        restore = () if gone else left
        skipped = [(face, RESTORED_PERSON_GONE) for face in left] if gone else []
        skipped += [
            (face, skip_reason(face, loose=False))
            for face in faces
            if face not in there and (face not in on_anchor or face in withheld)
        ]
        skipped_faces += [(face, old_id, reason) for face, reason in skipped]
        plan = _plan_of(person, restore, tuple(skipped), version)
        resent |= unsure & set(restore)
        if prior is not None and target is not None:
            plan = replace(
                plan,
                new_id=target.id,
                cover_seen=prior.cover,
                cover_settled=prior.cover_settled,
                unreached=unreached,
            )
        if restore or (target is not None and plan.cover_left(target)):
            people.append(plan)
        elif gone:
            skipped_people.append((old_id, name, RESTORED_PERSON_GONE))
        else:
            skipped_people.append((old_id, name, ALREADY_RESTORED if old_id in restored_before else NOTHING_TO_RESTORE))
    holding = _left_holding(earlier.holdings, view, {face["id"] for face in recorded_faces if face["id"] in done})
    loose_ids = {face["id"] for face in recorded_faces if face["id"] in took}
    held = frozenset[str]() if holding is None else frozenset(holding.face_ids)
    loose_unsure = {face for group in earlier.loose_unsure for face in group}
    released = {
        face
        for face in earlier.released | loose_unsure
        if face not in on_anchor and ((known := view.faces.get(face)) is None or known.person_id is None)
    }
    unassigned = {face for face in released if face in view.faces}
    taken_off = _still_taken(
        move for move in moves if move.journal_id > earlier.loose_run and move.results.get("unassign")
    )
    inferred_loose = landed_by_order(earlier.loose_unsure, held | earlier.recorded | (unassigned - taken_off))
    doubted |= inferred_loose - earlier.released - claimed
    withheld_loose = claimed | earlier.released | inferred_loose
    loose = tuple(
        LooseFace(face["id"], face["asset_id"])
        for face in recorded_faces
        if face["id"] in held or (face["id"] in loose_ids & on_anchor and face["id"] not in withheld_loose)
    )
    planned = {face.id for face in loose}
    resent |= loose_unsure & planned - held

    def loose_reason(face_id: str) -> str:
        known = view.faces.get(face_id)
        if face_id not in took or (face_id not in merged and known is not None and known.person_id is None):
            return NOT_MERGED
        return skip_reason(face_id, loose=True)

    loose_skipped = tuple(
        (face["id"], loose_reason(face["id"]))
        for face in recorded_faces
        if face["id"] not in planned and face["id"] not in released
    )
    anchor_plan = _anchor_plan(payload, results, anchor, first_name, first_date)
    cover_left = _cover_left(earlier, anchor)
    return UndoPlan(
        merge_id,
        version,
        anchor_id,
        tuple(people),
        tuple(skipped_people),
        tuple(skipped_faces),
        loose,
        loose_skipped,
        replace(
            anchor_plan,
            settled=earlier.settled | emptied_later(here),
            hidden_later=_hidden_later(here),
            restored_before=frozenset(restored_before),
            cover_due=cover_left == "pending",
            cover_left=None if cover_left == "pending" else cover_left,
        ),
        earlier.runs,
        None if holding is None else holding.id,
        held,
        frozenset(resent),
    )


def _cover_left(earlier: Earlier, anchor: MergePerson) -> str | None:
    """What an earlier undo left to do about the anchor's cover: a status, or None where it did not move the cover.

    It is `pending` where the anchor shows the cover that undo last saw, which this one then puts back.
    It is `changed_since` where that cover is still a face of the anchor, since only a user changes it then.
    It is `maybe_moved` where it is not, since a run cut off within a group leaves Immich's new cover unseen.
    """
    if earlier.cover_moved is None or earlier.cover_moved in anchor.face_ids:
        return None
    if anchor.feature_face_id == earlier.anchor_cover:
        return "pending"
    return "changed_since" if earlier.anchor_cover in anchor.face_ids else "maybe_moved"


def _left_holding(holdings: Sequence[str], view: MergeView, loose: Collection[str]) -> MergePerson | None:
    """A holding person an earlier undo left that is still only that, or None.

    One that was renamed, or that holds a face the merge did not assign, is the user's now, and is never deleted.
    """
    left = [view.people[item] for item in holdings if item in view.people]
    return next((person for person in left if _is_holding(person, loose)), None)


def _is_holding(person: MergePerson, loose: Collection[str]) -> bool:
    return person.name == HOLDING_NAME and set(person.face_ids) <= set(loose)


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
    anchor_cover: str | None = None,
    resent: int = 0,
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
        "resumes": list(plan.resumes),
        "anchor_cover": anchor_cover,
        "faces_resent": resent,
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
        no_holding(),
        None,
    )
    return {**document, "in_flight": []}


def _may_exist(error: ImmichError, label: str) -> str:
    """The failure text of a create, which says where a 5xx or a transport error may have left a person Immich holds."""
    text = failure_text(error)
    return text if error.refused else f"{text}. {label} may have been created in Immich; delete it there if it exists"


class HoldingRun(JournaledRun):
    """A run that takes faces off every person by way of a hidden holding person, which it creates and deletes.

    Immich can move a face only to a person, and deleting a person leaves its faces unassigned.
    `holding` mirrors the faces that landed on the holding person, which a kind records as they verify.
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
        executor: UndoExecutor,
        settled: Collection[str] = (),
    ) -> None:
        super().__init__(
            journal_id=journal_id,
            started_at=started_at,
            mode=mode,
            user=user,
            anchor_id=anchor_id,
            workbench=workbench,
            settled=settled,
        )
        self._executor = executor
        self._holding: dict[str, Any] = no_holding()

    def _holding_made(self, holding_id: str) -> None:
        """Note the id of a holding person just created, with the lock held and before it is journaled."""

    def _count_released(self, faces: int) -> None:
        """Count faces released by the delete of the holding person, with the lock held."""

    def _create_holding(self) -> str:
        """Create the holding person, journaled as in flight before it is sent, and journal its id once it is known."""
        item = {"id": "holding", "kind": "holding", "action": "create", "name": HOLDING_NAME}
        try:
            holding_id = self._write_once(
                item, lambda: self._executor.create_person({"name": HOLDING_NAME, "isHidden": True})
            )
        except ImmichError as error:
            self._failed_with("holding", "holding", _may_exist(error, f"A hidden person named '{HOLDING_NAME}'"))
            self._land_saved()
            raise Halt("failed", EARLIER_FAILURE, str(error)) from error
        with self._lock:
            self._holding["id"] = holding_id
            self._holding_made(holding_id)
        self._land_saved()
        return holding_id

    def _fill_holding(self, holding_id: str, send: Callable[[], object]) -> None:
        """Send faces to the holding person, and delete it even where a send ends the run."""
        try:
            send()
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
            lead = failure_text(error)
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
                self._count_released(len(released))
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
                    self._count_released(1)
        self._land_saved()


class UndoRun(HoldingRun):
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
        user: UserState,
    ) -> None:
        super().__init__(
            journal_id=journal_id,
            started_at=started_at,
            mode=mode,
            user=user,
            anchor_id=plan.anchor_id,
            workbench=workbench,
            executor=executor,
        )
        self._plan = plan
        self._done = {"people_restored": 0, "faces_restored": 0, "loose_faces_released": 0}
        self._restored: list[dict[str, Any]] = []
        self._skipped = _skipped_entries(plan)
        self._failed: list[dict[str, str]] = []
        self._not_attempted: list[dict[str, str]] = []
        self._anchor = {"feature_face": "pending", "name": "pending", "birth_date": "pending", "hidden": "pending"}
        self._moved: set[str] = set()
        self._anchor_cover: str | None = None
        self._resent = 0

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
                self._anchor_cover,
                self._resent,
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

    def _count_released(self, faces: int) -> None:
        self._done["loose_faces_released"] += faces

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
        """Still restore the anchor where people were restored, so the run does not leave a name on two people.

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
        """The value the merge copied, only where the person it came from has a face an undo of the merge restored."""
        with self._lock:
            landed = {entry["old_id"] for entry in self._restored if entry["face_ids"]}
        landed |= self._plan.anchor.restored_before
        return value if source_id in landed else None

    def _restore_person(self, person: PersonPlan) -> None:
        if person.new_id is not None:
            self._resume_person(person, person.new_id)
            return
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
        entry = self._add_restored(person.old_id, new_id, person.name, resumed=False)
        try:
            landed = self._move_faces(new_id, list(person.faces), entry, person.old_id)
        except Exception:
            self._remove_if_empty(person, entry, RUN_ENDED)
            raise
        if not landed:
            self._remove_if_empty(person, entry, NOTHING_TO_RESTORE)
            return
        self._restore_feature_face(person, new_id, entry, landed)

    def _add_restored(
        self, old_id: str, new_id: str, name: str | None, *, resumed: bool, cover: str = "pending"
    ) -> dict[str, Any]:
        """List a person as restored and journal its new id, before any face moves to it."""
        entry: dict[str, Any] = {
            "old_id": old_id,
            "new_id": new_id,
            "name": name,
            "resumed": resumed,
            "faces_restored": 0,
            "face_ids": [],
            "cover": None,
            "feature_face": cover,
        }
        with self._lock:
            self._restored.append(entry)
            self._settled.add(old_id)
            self._done["people_restored"] += 1
        self._land_saved()
        return entry

    def _resume_person(self, person: PersonPlan, new_id: str) -> None:
        """Move a person's faces to the one an earlier undo recreated it as, or to itself, and create nothing.

        It is read again first, and where it is gone by now, its faces stay on the anchor.
        One that no face reached is created again instead, since Immich deletes a person with no faces by itself.
        It is never removed, since it is not this run's.
        A cover the user picked on it since is journaled as kept before any move, so that no later resume sets it.
        """
        target = self._workbench.merge_view([new_id], [], every_face_of=[new_id]).people.get(new_id)
        if target is None and person.unreached:
            self._restore_person(replace(person, new_id=None))
            return
        if target is None:
            for face in person.faces:
                self._skip(face, person.old_id, RESTORED_PERSON_GONE)
            self._skip_person(person, RESTORED_PERSON_GONE)
            self._land_saved()
            return
        picked = target.feature_face_id not in (None, person.cover_seen, person.feature_face_id)
        cover = "changed_since" if picked and not person.cover_settled else "pending"
        entry = self._add_restored(person.old_id, new_id, target.name, resumed=new_id != person.old_id, cover=cover)
        landed = self._move_faces(new_id, list(person.faces), entry, person.old_id)
        if cover == "pending":
            status = self._resumed_cover(person, target, entry, landed)
            with self._lock:
                entry["feature_face"] = status
        self._land_saved()

    def _resumed_cover(self, person: PersonPlan, before: MergePerson, entry: dict[str, Any], landed: set[str]) -> str:
        """Set the recorded cover on a person this run did not create, unless the user has picked one meanwhile."""
        if person.cover_settled:
            return "unchanged"
        if person.feature_face_id is None or person.feature_face_id not in landed | set(before.face_ids):
            return "not_restored"
        if person.feature_face_asset_id is None:
            return "not_recorded"
        now = self._workbench.merge_view([before.id], []).people.get(before.id)
        cover = None if now is None else now.feature_face_id
        if cover == person.feature_face_id:
            return "unchanged"
        if cover != (before.feature_face_id or entry["cover"]):
            return "changed_since"
        return self._set_feature_face(
            self._executor.update_person, before.id, person.feature_face_id, person.feature_face_asset_id
        )

    def _remove_if_empty(self, person: PersonPlan, entry: dict[str, Any], reason: str) -> None:
        """Delete a recreated person that no face landed on, where nothing is in flight that may have landed one.

        One that a face failed `unverified` against is kept too, since Immich can still apply that write.
        It stays listed as restored with no faces, and a resume uses it.
        The report names the person as created and removed with `reason`, or, where the delete fails, names its new id.
        """
        with self._lock:
            empty = not entry["face_ids"]
            unanswered = any(item["id"] in person.faces and state.is_unverified(item) for item in self._failed)
        if not empty or unanswered or self._flight():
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
                    new_id, "person", f"The person was created empty and not removed: {failure_text(error)}"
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
        """Move a group from the anchor onto a restored person, or onto the holding person where `entry` is None."""

        def skip(face: str, found: bool) -> None:
            self._skip(face, owner, MOVED_SINCE if found else UNVERIFIABLE)

        def sent(faces: list[str]) -> None:
            self._resent += len(self._plan.resent.intersection(faces))

        def checked(target: MergePerson | None, anchor: MergePerson | None) -> None:
            self._anchor_cover = None if anchor is None else anchor.feature_face_id
            if entry is not None and target is not None:
                entry["cover"] = target.feature_face_id

        def landed(faces: set[str]) -> None:
            self._moved |= faces
            if entry is not None:
                entry["faces_restored"] += len(faces)
                entry["face_ids"] += sorted(faces)
                self._done["faces_restored"] += len(faces)
            else:
                self._holding["faces"] += len(faces)
                self._holding["face_ids"] += sorted(faces)

        move = FaceMove(
            self._anchor_id,
            target_id,
            "the restored person",
            self._executor.reassign_face,
            lambda faces: self._read_anchor(faces, every_face=True),
            skip,
            sent,
            checked,
            landed,
        )
        return self._move_verified(move, group)

    def _restore_feature_face(self, person: PersonPlan, new_id: str, entry: dict[str, Any], landed: set[str]) -> None:
        if person.feature_face_id is None or person.feature_face_id not in landed:
            status = "not_restored"
        elif person.feature_face_asset_id is None:
            status = "not_recorded"
        else:
            status = self._set_feature_face(
                self._executor.update_person, new_id, person.feature_face_id, person.feature_face_asset_id
            )
        with self._lock:
            entry["feature_face"] = status
        self._land_saved()

    def _release_loose(self) -> None:
        if not self._plan.loose and self._plan.holding_id is None:
            return
        self.check_stop()
        faces = [face.id for face in self._plan.loose if face.id not in self._plan.held]
        holding_id = self._reuse_holding()
        if holding_id is None:
            if not faces:
                return
            holding_id = self._create_holding()
        self._fill_holding(holding_id, lambda: self._move_faces(holding_id, faces, None, None))

    def _reuse_holding(self) -> str | None:
        """Take over the holding person an earlier undo left, with the faces on it, and answer its id.

        It is read again first, and one that is gone or no longer only a holding person is left alone.
        The faces it held are then where someone put them since.
        """
        holding_id = self._plan.holding_id
        if holding_id is None:
            return None
        view = self._workbench.merge_view([holding_id], [], every_face_of=[holding_id])
        person = view.people.get(holding_id)
        if person is None or not _is_holding(person, {face.id for face in self._plan.loose}):
            for face in sorted(self._plan.held):
                self._skip(face, None, MOVED_SINCE)
            self._land_saved()
            return None
        with self._lock:
            self._holding["id"] = holding_id
            self._holding["faces"] = len(person.face_ids)
            self._holding["face_ids"] = sorted(person.face_ids)
            self._settled |= set(person.face_ids)
        for face in sorted(self._plan.held.difference(person.face_ids)):
            self._skip(face, None, MOVED_SINCE)
        self._land_saved()
        return holding_id

    def _restore_anchor(self) -> None:
        plan = self._plan.anchor
        anchor = self._read_anchor(every_face=True).people[self._anchor_id]
        feature = self._restore_cover(anchor)
        with self._lock:
            self._anchor["feature_face"] = feature
        self._land_saved()
        fresh = self._read_anchor().people[self._anchor_id]
        if plan.set_name is not None:
            name = _clear_status(None, fresh.name, plan.set_name, settled="name" in plan.settled)
        elif plan.name_known:
            copied = self._copied(plan.copied_name, plan.copied_name_from)
            name = _clear_status(plan.name, fresh.name, copied, settled="name" in plan.settled)
        else:
            name = "not_recorded"
        date = (
            _clear_status(
                plan.birth_date,
                fresh.birth_date,
                self._copied(plan.copied_birth_date, plan.copied_birth_date_from),
                settled="birth_date" in plan.settled,
            )
            if plan.recorded
            else "not_recorded"
        )
        hidden = "unchanged"
        if plan.set_hidden and fresh.is_hidden and plan.hidden_later:
            hidden = "later_merge"
        elif plan.set_hidden and fresh.is_hidden and "hidden" not in plan.settled:
            hidden = "restored"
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
        One an earlier undo moved away and never put back is this run's to put back, while the anchor shows no other.
        Where it shows another, that is left too, and the status is the plan's `cover_left`.
        The recorded cover is set only where its face is still on the anchor.
        """
        plan = self._plan.anchor
        face, asset = plan.feature_face_id, plan.feature_face_asset_id
        with self._lock:
            moved = plan.start_feature_face_id in self._moved
        left = plan.cover_left
        if plan.cover_due and anchor.feature_face_id != plan.start_feature_face_id:
            left = "changed_since"
        if not moved and left is not None:
            return "unchanged" if face is not None and face == anchor.feature_face_id else left
        if self._mode == "dry_run" or not (moved or plan.cover_due):
            return "unchanged"
        if face is None or asset is None or face not in set(anchor.face_ids):
            return "not_restored"
        if face == anchor.feature_face_id:
            return "unchanged"
        return self._set_feature_face(self._executor.update_person, self._anchor_id, face, asset)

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
                self._failed_with(self._anchor_id, "anchor", failure_text(error))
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


def _clear_status(recorded: str | None, current: str | None, copied: str | None, *, settled: bool) -> str:
    """Whether a name or birth date on the anchor is one the merge copied, so that undoing the merge clears it.

    The status is `restored` where the anchor had none before and holds the value Immich copied now.
    It is `kept` where the anchor had its own, and `unchanged` where it has none.
    It is `changed_since` where the anchor holds another value, or none was copied from a person this undo restores.
    It is that too where the field is `settled`, so the value was put there since, whatever it is.
    """
    if recorded:
        return "kept"
    if not current:
        return "unchanged"
    return "restored" if current == copied and not settled else "changed_since"


def no_holding() -> dict[str, Any]:
    return {"id": None, "faces": 0, "deleted": None, "delete_sent": False, "face_ids": []}


def sweep_undo(
    _conn: sqlite3.Connection, _owner_id: str, _journal_id: int, payload: dict[str, Any], results: dict[str, Any]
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


def _undo_document(_user: UserState, row: dict[str, Any], _detail: bool) -> dict[str, Any]:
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
        "holding": results.get("holding", no_holding()),
        "limits": results.get("limits", []),
        "error": results.get("error"),
        "resumes": results.get("resumes", []),
        "faces_resent": results.get("faces_resent", 0),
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

    def start(self, merge_id: str, client: state.Client = "script") -> dict[str, Any]:
        """Check the merge, the key, and the version, classify, journal, and start a run; or raise RunRefused.

        `client` is for the decision record alone.
        """
        if not merge_id.isdecimal():
            raise RunRefused(404, f"{merge_id} is not a merge")
        return self._runs.launch(lambda: self._begin(int(merge_id), client))

    def _begin(self, merge_id: int, client: state.Client) -> UndoRun:
        """Decide the mode and classify and journal an undo, under the run manager's lock; answer the unstarted run."""
        user = self._env.user.fixed()
        row = state.get_merge(user, merge_id)
        if row is None or row["kind"] != state.MERGE_KIND:
            raise RunRefused(404, f"{merge_id} is not a merge")
        if row["mode"] != "live":
            raise RunRefused(422, f"Merge {merge_id} was a dry run, so it moved nothing to undo")
        if row["outcome"] is None:
            raise RunRefused(409, f"Merge {merge_id} is still running")
        finished = state.undo_state(user, merge_id).finished
        if finished is not None:
            raise RunRefused(409, f"Merge {merge_id} was already undone by run {finished}")
        dry_run, _chunk = self._env.settings()
        mode = self._env.gate(
            dry_run=dry_run,
            needs=UNDO_PERMISSIONS,
            downgrades=[],
            subject="can undo a merge",
            purpose="undoing a merge",
        )
        payload = state.get_merge_payload(user, merge_id)
        assert payload is not None
        anchor_id: str = row["anchor_id"]
        people = self._workbench.every_person()
        later = state.later_merges(user, merge_id, anchor_id)
        earlier = read_earlier(state.live_undo_rows(user, merge_id), later)
        created = state.undo_created(user) | state.move_created(user)
        listed = {
            person["id"] for merge in later for person in merge.payload.get("people", []) if person.get("face_ids")
        }
        earlier = resolve_lost(earlier, payload, anchor_id, people, self._workbench, created, listed)
        moves = state.later_moves(user, merge_id)
        older = older_undo_claims(user, merge_id, anchor_id, on_no_person=())
        plan = classify(merge_id, payload, row["results"], self._workbench, anchor_id, earlier, later, moves, older)
        plan = replace(plan, newest_person=newest_person(people))
        started = state.now()
        executor: UndoExecutor = self._env.live_executor() if mode == "live" else DryRunUndoExecutor()
        undone = {"anchor_id": plan.anchor_id, "merge_id": merge_id}
        journal_id, started_at = start_journal(
            user,
            executor,
            plan.anchor_id,
            plan.payload(mode, started),
            mode,
            _initial_results(plan),
            UNDO_KIND,
            [state.Decision("person", "undo_merge", undone, client, bulk=False)],
        )
        return UndoRun(
            journal_id=journal_id,
            started_at=started_at,
            mode=mode,
            plan=plan,
            executor=executor,
            workbench=self._workbench,
            user=user,
        )
