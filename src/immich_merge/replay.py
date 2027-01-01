"""The plan of requests that moves this library towards the answers of another library's export, and what cannot.

Planning only reads. The caller sends the requests and asks again until a plan holds none.
So each plan need only be right for the library as it is, and whatever cannot be sent in one go is put off.
ARCHITECTURE.md section 5, Replay, holds the rules.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from immich_merge.export import EXPORT_FORMAT
from immich_merge.face_store import AssetEdit
from immich_merge.fingerprint import edit_actions, edits_fingerprint
from immich_merge.media import compose_orientation, plan_crop, unedited_box
from immich_merge.moves import MAX_FACES
from immich_merge.orientation import (
    ASSET_IDS_MAX,
    SuspectReads,
    fixed_assets,
    pair_partners,
    turned_edits,
)
from immich_merge.postgres_source import asset_edits_from_rows
from immich_merge.state import (
    DismissRecord,
    Photo,
    UserState,
    all_confirmations,
    all_dismissals,
    asset_changes,
    dismiss_answers,
    suspects,
)
from immich_merge.workbench import ReplayView, Workbench

PLAN_FORMAT = 1
EXPORT_LISTS = (
    "photos",
    "people",
    "faces",
    "not_same",
    "confirmed",
    "unassigned",
    "dismissed_turns",
    "accepted_turns",
    "duplicates",
)
"""The lists of an export that a plan reads, each of which the file must hold."""
MIN_OVERLAP = 0.5
CONFIRMATIONS_MAX = 500
_SHA1 = re.compile("[0-9a-f]{40}")

Step = Literal["turns", "people", "answers"]
UnmatchedKind = Literal[
    "photo", "face", "person", "not_same", "confirmed", "unassigned", "accepted_turn", "dismissed_turn", "duplicate"
]
Reason = Literal[
    "no_identity",
    "not_in_library",
    "photo_unmatched",
    "unplaceable_box",
    "no_face",
    "conflicting_people",
    "no_matched_face",
    "all_loose",
    "named_otherwise",
    "conflicting_edits",
    "conflicting_answers",
    "edits_differ",
    "cannot_turn",
    "dismissed_here",
    "answer_unknown",
    "no_target",
    "same_person",
    "not_supported",
]

Group = tuple[str, int]
"""A photo's key and EXIF orientation, which matching photos share."""
Box = tuple[float, float, float, float]
"""A face box in the unedited picture, each side scaled to 0..1 of it."""


class ReplayRefused(Exception):  # noqa: N818 - the name is the API's vocabulary for a refused request
    """An export this plan cannot read."""


class _Plan:
    """The requests of each step, what is listed as unmatched, and what is put off to the next plan."""

    def __init__(self) -> None:
        self.requests: dict[Step, list[dict[str, Any]]] = {"turns": [], "people": [], "answers": []}
        self.listed: defaultdict[tuple[UnmatchedKind, Reason], set[tuple[str, ...]]] = defaultdict(set)
        self.waiting_faces: set[str] = set()
        self.waiting_answers: set[tuple[str, ...]] = set()

    def ask(self, step: Step, path: str, body: Mapping[str, Any], *, run: bool = False) -> None:
        self.requests[step].append({"step": step, "path": path, "body": dict(body), "run": run})

    def unmatched(self, kind: UnmatchedKind, reason: Reason, *ids: str) -> None:
        self.listed[kind, reason].add(ids)


@dataclass(frozen=True)
class _Library:
    """What this library holds of the file's photos, and the answers stored here."""

    photos: dict[str, Photo]
    edits: dict[str, list[dict[str, Any]]]
    admitted: set[str]
    view: ReplayView
    queued: dict[str, str]
    """The status of each photo in the Orientation tab's queue."""
    fixed: set[str]
    """The photos the tab shows fixed, or whose pair partner it shows fixed, which it takes no turn or dismissal of."""
    partners: Mapping[str, set[str]]
    """Each photo's pair partners in the Orientation tab's queue."""
    dismiss_answers: Mapping[str, DismissRecord]
    dismissals: set[tuple[str, str, str]]
    confirmations: set[tuple[str, str]]


def replay_plan(
    user: UserState,
    workbench: Workbench,
    reads: SuspectReads,
    export: Mapping[str, Any],
    export_keys: Mapping[str, str] | None,
    import_keys: Mapping[str, str] | None,
    matches: bool = False,
) -> dict[str, Any]:
    """The plan for one export. It writes nothing, in Immich or in state.db.

    `matches` asks for what of the file was found here as what, which is otherwise None.
    A read of Immich's database that fails raises `ReadFailedError` or psycopg's error.
    """
    if export.get("format") != EXPORT_FORMAT:
        raise ReplayRefused(f"Not an export this version reads: `format` must be {EXPORT_FORMAT}")
    if missing := [name for name in EXPORT_LISTS if not isinstance(export.get(name), list)]:
        raise ReplayRefused(f"Not an export this version reads: no list `{'`, `'.join(missing)}`")
    file_table = _table(export_keys)
    here_table = _table(import_keys)
    plan = _Plan()

    file_groups: dict[Group, list[str]] = defaultdict(list)
    for photo in export["photos"]:
        identity = Photo(photo["sha1"], photo["exif_orientation"], photo["original_width"], photo["original_height"])
        group = _group(identity, file_table)
        if group is None:
            plan.unmatched("photo", "no_identity", photo["asset_id"])
        else:
            file_groups[group].append(photo["asset_id"])
    keys = {group[0] for group in file_groups}
    wanted = keys if here_table is None else {sha1 for sha1, key in here_table.items() if key in keys}
    library = _read(user, workbench, reads, sorted(sha1 for sha1 in wanted if _SHA1.fullmatch(sha1)))

    here_groups: dict[Group, list[str]] = defaultdict(list)
    for asset_id, photo in library.photos.items():
        if (group := _group(photo, here_table)) is not None:
            here_groups[group].append(asset_id)
    groups: list[tuple[list[str], list[str]]] = []
    for group, file_ids in sorted(file_groups.items()):
        here_ids = sorted(here_groups.get(group, []))
        if here_ids:
            groups.append((sorted(file_ids), here_ids))
        else:
            for asset_id in file_ids:
                plan.unmatched("photo", "not_in_library", asset_id)

    paired = _pair_faces(plan, export, groups, library.view)
    items = _plan_turns(plan, export, groups, library)
    _list_accepted_turns(plan, export, groups)
    _plan_dismissed_turns(plan, export, groups, library, {item["asset_id"] for item in items})
    for start in range(0, len(items), ASSET_IDS_MAX):
        plan.ask("turns", "/api/orientation/apply", {"items": items[start : start + ASSET_IDS_MAX]}, run=True)
    people = _PeoplePlan(plan, export, paired, library.view)
    people.run()
    people.unassign(library.dismissals)
    _plan_answers(plan, export, people, library)
    for each in export["duplicates"]:
        plan.unmatched("duplicate", "not_supported", each["first"], each["second"])

    return {
        "format": PLAN_FORMAT,
        "requests": [*plan.requests["turns"], *plan.requests["people"], *plan.requests["answers"]],
        "waiting": len(plan.waiting_faces) + len(plan.waiting_answers),
        "matched": {
            "photos": sum(len(file_ids) for file_ids, _ in groups),
            "faces": sum(1 for found in paired.values() if found),
            "people": len(people.target),
        },
        "people": people.summary(),
        "matches": _matches(groups, paired, people.owner) if matches else None,
        "unmatched": [
            {"kind": kind, "reason": reason, "ids": [list(each) for each in sorted(ids)]}
            for (kind, reason), ids in sorted(plan.listed.items())
        ],
    }


def _matches(
    groups: Sequence[tuple[list[str], list[str]]],
    paired: Mapping[str, set[str]],
    owner: Mapping[str, str | None],
) -> dict[str, Any]:
    """The matched photos, and each matched face of the file with the faces here that it is."""
    return {
        "photos": [{"file": file_ids, "here": here_ids} for file_ids, here_ids in groups],
        "faces": [
            {"face_id": face_id, "here": [{"face_id": each, "person_id": owner[each]} for each in sorted(found)]}
            for face_id, found in sorted(paired.items())
            if found
        ],
    }


def _table(table: Mapping[str, str] | None) -> dict[str, str] | None:
    return None if table is None else {sha1.lower(): key for sha1, key in table.items()}


def _group(photo: Photo, table: Mapping[str, str] | None) -> Group | None:
    """The group a photo matches in, None where it lacks a key or an orientation.

    The original size is no part of it, since Immich versions read another one for some files.
    """
    if photo.sha1 is None:
        return None
    key = photo.sha1.lower() if table is None else table.get(photo.sha1.lower())
    if key is None or photo.exif_orientation is None:
        return None
    return key, photo.exif_orientation


def _read(user: UserState, workbench: Workbench, reads: SuspectReads, sha1s: Sequence[str]) -> _Library:
    rows = suspects(user)
    partners = pair_partners(rows)
    with reads.open() as session:
        photos = session.photos_by_sha1(sha1s)
        ids = sorted(photos)
        related = sorted({*ids, *(partner for asset_id in ids for partner in partners.get(asset_id, ()))})
        edits = session.edits(related)
        admitted = set(session.admitted(ids))
    view = workbench.replay_view(ids)
    fixed = fixed_assets(asset_changes(user, related), edits)
    return _Library(
        photos,
        edits,
        admitted,
        view,
        {row.asset_id: row.status for row in rows},
        {each for each in ids if each in fixed or not fixed.isdisjoint(partners.get(each, ()))},
        partners,
        dismiss_answers(user, ids),
        set(all_dismissals(user)),
        set(all_confirmations(user)),
    )


def overlap(first: Box, second: Box) -> float:
    """Intersection over union."""
    width = min(first[2], second[2]) - max(first[0], second[0])
    height = min(first[3], second[3]) - max(first[1], second[1])
    if width <= 0 or height <= 0:
        return 0.0
    shared = width * height
    areas = (first[2] - first[0]) * (first[3] - first[1]) + (second[2] - second[0]) * (second[3] - second[1])
    return shared / (areas - shared)


def _placed(box: Sequence[int], size: tuple[int, int], edit: AssetEdit | None, edited: bool) -> Box | None:
    """The box in the unedited picture, scaled to 0..1 of it, None where it cannot be placed there."""
    found: Sequence[float] = box
    width, height = size
    if edited:
        mapped = None if edit is None else unedited_box((box[0], box[1], box[2], box[3]), size, edit)
        if mapped is None:
            return None
        found, (width, height) = mapped
    if width <= 0 or height <= 0:
        return None
    return found[0] / width, found[1] / height, found[2] / width, found[3] / height


def _pair(first: Mapping[str, Box], second: Mapping[str, Box]) -> list[tuple[str, str]]:
    """The faces of one photo pair matched one to one, best overlap first."""
    scored = sorted(
        (-shared, a, b)
        for a, box in first.items()
        for b, other in second.items()
        if (shared := overlap(box, other)) >= MIN_OVERLAP
    )
    taken_first: set[str] = set()
    taken_second: set[str] = set()
    found: list[tuple[str, str]] = []
    for _, a, b in scored:
        if a not in taken_first and b not in taken_second:
            taken_first.add(a)
            taken_second.add(b)
            found.append((a, b))
    return found


def _pair_faces(
    plan: _Plan, export: Mapping[str, Any], groups: Sequence[tuple[list[str], list[str]]], view: ReplayView
) -> dict[str, set[str]]:
    """The faces here that each face of the file is, by file face id, listing each face of the file that is none."""
    rows = [
        (photo["asset_id"], edit["action"], edit["parameters"], 0, 0, width, height, photo["exif_orientation"])
        for photo in export["photos"]
        if (width := photo["original_width"]) and (height := photo["original_height"])
        for edit in photo["edits"]
    ]
    file_edits = asset_edits_from_rows(rows)
    matched = {asset_id for file_ids, _ in groups for asset_id in file_ids}
    file_boxes: dict[str, dict[str, Box]] = defaultdict(dict)
    unplaceable: set[str] = set()
    for face in export["faces"]:
        asset_id = face["asset_id"]
        if asset_id not in matched:
            continue
        size = (face["image_width"], face["image_height"])
        box = _placed(face["box"], size, file_edits.get(asset_id), face["box_edited"])
        if box is None:
            unplaceable.add(face["face_id"])
        else:
            file_boxes[asset_id][face["face_id"]] = box
    here_boxes: dict[str, dict[str, Box]] = defaultdict(dict)
    for face in view.faces:
        size = (face.image_width, face.image_height)
        box = _placed(face.box, size, face.edit, plan_crop(size, face.edit).edited)
        if box is not None:
            here_boxes[face.asset_id][face.id] = box

    paired: dict[str, set[str]] = defaultdict(set)
    claims: dict[str, set[str]] = defaultdict(set)
    for file_ids, here_ids in groups:
        for file_id in file_ids:
            for here_id in here_ids:
                for file_face, here_face in _pair(file_boxes.get(file_id, {}), here_boxes.get(here_id, {})):
                    paired[file_face].add(here_face)
                    claims[here_face].add(file_face)
    person_of = {face["face_id"]: face["person_id"] for face in export["faces"]}
    conflicted = {
        here_face
        for here_face, claimed_by in claims.items()
        if len({person_of[each] for each in claimed_by} - {None}) > 1
    }

    usable: dict[str, set[str]] = {}
    for face in export["faces"]:
        face_id = face["face_id"]
        usable[face_id] = paired.get(face_id, set()) - conflicted
        if usable[face_id]:
            continue
        if face["asset_id"] not in matched:
            reason: Reason = "photo_unmatched"
        elif face_id in unplaceable:
            reason = "unplaceable_box"
        else:
            reason = "conflicting_people" if face_id in paired else "no_face"
        plan.unmatched("face", reason, face_id)
    return usable


def _edit(edits: Sequence[Mapping[str, Any]]) -> AssetEdit:
    """An edit list's crop and steps, with no sizes."""
    rows = [("", edit["action"], edit["parameters"], 0, 0, 0, 0, None) for edit in edits]
    return asset_edits_from_rows(rows).get("", AssetEdit())


def shape(edits: Sequence[Mapping[str, Any]]) -> tuple[str, int, bool]:
    """What two edit lists share where they show the same picture.

    Without a crop that is the turn and mirror they compose to. A list with a crop is equal only to itself.
    """
    parsed = _edit(edits)
    if parsed.crop is not None:
        return edits_fingerprint(edits), 0, False
    return "", *compose_orientation(parsed.steps)


def file_wants(export: Mapping[str, Any]) -> dict[str, tuple[list[dict[str, Any]], bool]]:
    """Each file photo's wanted edits, with whether it asks for them, having edits or an accepted turn."""
    accepted = {each["asset_id"]: each for each in export["accepted_turns"]}
    found: dict[str, tuple[list[dict[str, Any]], bool]] = {}
    for photo in export["photos"]:
        edits = edit_actions(photo["edits"])
        turn = accepted.get(photo["asset_id"])
        if turn is not None and turn["edits_fingerprint"] == edits_fingerprint(edits):
            found[photo["asset_id"]] = turned_edits(edits, turn["turn"]), True
        else:
            found[photo["asset_id"]] = edits, bool(edits)
    return found


def _conflicting(wants: Mapping[str, tuple[list[dict[str, Any]], bool]], file_ids: Sequence[str]) -> bool:
    return len({shape(wants[each][0]) for each in file_ids}) > 1


def _plan_turns(
    plan: _Plan, export: Mapping[str, Any], groups: Sequence[tuple[list[str], list[str]]], library: _Library
) -> list[dict[str, Any]]:
    """Ask for each turn that brings a photo here to the file's edits, and return the turns an apply run sends."""
    wants = file_wants(export)
    wanting: dict[str, tuple[int, list[str]]] = {}
    for file_ids, here_ids in groups:
        asking = [each for each in file_ids if wants[each][1]]
        if not asking:
            continue
        if _conflicting(wants, file_ids):
            for each in file_ids:
                plan.unmatched("photo", "conflicting_edits", each)
            continue
        wanted = wants[asking[0]][0]
        aim = shape(wanted)
        for here_id in here_ids:
            live = library.edits.get(here_id, [])
            if shape(live) == aim:
                continue
            cropped, quarters, mirrored = aim
            reason: Reason | None = None
            if live or cropped or mirrored or not quarters:
                reason = "edits_differ"
            elif here_id in library.fixed or here_id not in library.admitted:
                reason = "cannot_turn"
            elif library.queued.get(here_id) == "dismissed":
                reason = "dismissed_here"
            if reason is None:
                wanting[here_id] = quarters * 90, asking
            else:
                for each in asking:
                    plan.unmatched("photo", reason, each)
    turns: dict[str, int] = {}
    for asset_id, (turn, asking) in sorted(wanting.items()):
        if turns.keys().isdisjoint(library.partners.get(asset_id, ())):
            turns[asset_id] = turn
        else:
            for each in asking:
                plan.unmatched("photo", "cannot_turn", each)
    for asset_id in sorted(turns):
        if asset_id not in library.queued:
            plan.ask("turns", "/api/orientation/flags", {"asset_id": asset_id})
    items = [
        {"asset_id": asset_id, "turn": turns[asset_id], "edits_fingerprint": edits_fingerprint([])}
        for asset_id in sorted(turns)
    ]
    for item in items:
        plan.ask("turns", "/api/orientation/turns", item)
    return items


def _list_accepted_turns(plan: _Plan, export: Mapping[str, Any], groups: Sequence[tuple[list[str], list[str]]]) -> None:
    """List each accepted turn that no photo's wanted edits hold, since its photo is not matched or has other edits."""
    matched = {asset_id for file_ids, _ in groups for asset_id in file_ids}
    edits = {photo["asset_id"]: edit_actions(photo["edits"]) for photo in export["photos"]}
    for turn in export["accepted_turns"]:
        asset_id = turn["asset_id"]
        if asset_id not in matched:
            plan.unmatched("accepted_turn", "photo_unmatched", asset_id)
        elif turn["edits_fingerprint"] != edits_fingerprint(edits[asset_id]):
            plan.unmatched("accepted_turn", "edits_differ", asset_id)


def _plan_dismissed_turns(
    plan: _Plan,
    export: Mapping[str, Any],
    groups: Sequence[tuple[list[str], list[str]]],
    library: _Library,
    turned: set[str],
) -> None:
    """Ask for each dismissal the file holds of a photo that here has the edits it was said of."""
    entries = {each["asset_id"]: each for each in export["dismissed_turns"]}
    wants = file_wants(export)
    flags: set[str] = set()
    dismiss: dict[str, dict[str, str]] = defaultdict(dict)
    matched: set[str] = set()
    for file_ids, here_ids in groups:
        matched.update(file_ids)
        said = [each for each in file_ids if each in entries]
        if not said:
            continue
        if _conflicting(wants, file_ids):
            for each in said:
                plan.unmatched("dismissed_turn", "conflicting_edits", each)
            continue
        current: list[str] = []
        for each in said:
            if entries[each]["answer"] is None:
                plan.unmatched("dismissed_turn", "answer_unknown", each)
            elif entries[each]["edits_fingerprint"] != edits_fingerprint(wants[each][0]):
                # The photo was turned after the dismissal, so the turn is the answer.
                plan.unmatched("dismissed_turn", "edits_differ", each)
            else:
                current.append(each)
        said = current
        answers = {entries[each]["answer"] for each in said}
        if len(answers) > 1:
            for each in said:
                plan.unmatched("dismissed_turn", "conflicting_answers", each)
        if len(answers) != 1:
            continue
        (answer,) = answers
        fingerprints = {entries[each]["edits_fingerprint"] for each in said}
        for here_id in here_ids:
            status = library.queued.get(here_id)
            here = edits_fingerprint(library.edits.get(here_id, []))
            reason: Reason | None = None
            if status == "dismissed":
                stored = library.dismiss_answers.get(here_id)
                if stored is None or stored.answer != answer:
                    reason = "dismissed_here"
                elif {here, stored.edits_fingerprint or here} - fingerprints:
                    # The same answer, said of another picture than the file's, as it was stored here or as it is now.
                    # A photo dismissed here is never asked to turn, so no turn will bring it there.
                    reason = "edits_differ"
            elif here not in fingerprints:
                if here_id in turned:
                    plan.waiting_answers.update((each,) for each in said)
                else:
                    reason = "edits_differ"
            elif here_id in library.fixed or (status is None and here_id not in library.admitted):
                reason = "cannot_turn"
            else:
                if status is None:
                    flags.add(here_id)
                dismiss[answer][here_id] = here
            if reason is not None:
                for each in said:
                    plan.unmatched("dismissed_turn", reason, each)
    for asset_id in entries.keys() - matched:
        plan.unmatched("dismissed_turn", "photo_unmatched", asset_id)
    for asset_id in sorted(flags):
        plan.ask("turns", "/api/orientation/flags", {"asset_id": asset_id})
    for answer, compared in sorted(dismiss.items()):
        ordered = [{"asset_id": asset_id, "edits_fingerprint": compared[asset_id]} for asset_id in sorted(compared)]
        for start in range(0, len(ordered), ASSET_IDS_MAX):
            body = {"items": ordered[start : start + ASSET_IDS_MAX], "answer": answer}
            plan.ask("turns", "/api/orientation/dismiss", body)


class _PeoplePlan:
    """The merges, moves, names, and hides that put the faces of each answered person of the file on one person here.

    Then the moves that take the faces the user returned to unassigned off the people here they were returned from.
    """

    def __init__(
        self, plan: _Plan, export: Mapping[str, Any], paired: Mapping[str, set[str]], view: ReplayView
    ) -> None:
        self.plan = plan
        self.paired = paired
        self.view = view
        self.people: dict[str, Mapping[str, Any]] = {
            each["person_id"]: {**each, "name": (each["name"] or "").strip() or None} for each in export["people"]
        }
        self.answers = sorted(each for each, person in self.people.items() if person["name"] or person["assembled"])
        self.file_faces: dict[str, list[str]] = defaultdict(list)
        for face in export["faces"]:
            if face["person_id"] is not None:
                self.file_faces[face["person_id"]].append(face["face_id"])
        self.returned: dict[str, list[str]] = defaultdict(list)
        for each in export["unassigned"]:
            self.returned[each["person_id"]].append(each["face_id"])
        self.owner = {face.id: face.person_id for face in view.faces}
        self.faces_of = {person_id: set(faces) for person_id, faces in view.faces_of.items()}
        self.faces = {each: self.faces_here(each) for each in self.answers}
        self.target: dict[str, str] = {}
        self.pending: set[str] = set()
        self.busy_people: set[str] = set()
        self.busy_faces: set[str] = set()

    def faces_here(self, person_id: str) -> set[str]:
        return {face for each in self.file_faces.get(person_id, []) for face in self.paired[each]}

    def name_of(self, person_id: str) -> str | None:
        name = self.view.people[person_id].name
        return name.strip() if name else None

    def named_otherwise(self, person_id: str, here_id: str) -> bool:
        name = self.name_of(here_id)
        return name is not None and name != self.people[person_id]["name"]

    def movable(self, person_id: str, here_id: str, claimant: Mapping[str, str]) -> bool:
        """Whether an answer's faces may be moved off a person here.

        A person that another answer took and names as the file does is right by its name, so only the face is not.
        """
        if not self.named_otherwise(person_id, here_id):
            return True
        other = claimant.get(here_id)
        return other is not None and not self.named_otherwise(other, here_id)

    def run(self) -> None:
        held: dict[str, Counter[str]] = {
            each: Counter(owner for face in self.faces[each] if (owner := self.owner[face]) is not None)
            for each in self.answers
        }
        claimant = self._claim(held)
        moves: list[tuple[str, str, list[str]]] = []
        merges: list[tuple[str, list[str], list[str]]] = []
        for person_id in self.answers:
            faces = self.faces[person_id]
            if not faces:
                self.plan.unmatched("person", "no_matched_face", person_id)
            elif (target := self.target.get(person_id)) is None:
                if held[person_id]:
                    self._plan_new_person(person_id, held[person_id], claimant)
                else:
                    self.plan.unmatched("person", "all_loose", person_id)
            elif self.named_otherwise(person_id, target):
                self.plan.unmatched("person", "named_otherwise", person_id)
            else:
                merged: list[str] = []
                for other in sorted(held[person_id].keys() - {target}):
                    on = faces & self.faces_of[other]
                    if not self.movable(person_id, other, claimant):
                        self._list_faces(person_id, on)
                    elif other not in claimant and self.faces_of[other] <= faces:
                        merged.append(other)
                    else:
                        moves.append((person_id, other, sorted(on)))
                loose = sorted(face for face in faces if self.owner[face] is None)
                merges.append((person_id, merged, loose))
        self._send_moves(moves, claimant)
        for person_id, merged, loose in merges:
            self._send_merge(person_id, merged, loose)

    def _claim(self, held: Mapping[str, Counter[str]]) -> dict[str, str]:
        """Give each person here to one answer, taking the pairs with its name first, then the most faces held."""
        order = sorted(
            (
                (name := self.people[person_id]["name"]) is None or name != self.name_of(here_id),
                -count,
                -len(self.faces_of[here_id]),
                here_id,
                -len(self.faces[person_id]),
                person_id,
            )
            for person_id, counts in held.items()
            for here_id, count in counts.items()
        )
        claimant: dict[str, str] = {}
        for *_, here_id, _size, person_id in order:
            if person_id not in self.target and here_id not in claimant:
                self.target[person_id] = here_id
                claimant[here_id] = person_id
        return claimant

    def _list_faces(self, person_id: str, faces: set[str]) -> None:
        for each in self.file_faces[person_id]:
            if not faces.isdisjoint(self.paired[each]):
                self.plan.unmatched("face", "named_otherwise", each)

    def _wait(self, person_id: str, faces: Iterable[str]) -> None:
        faces = set(faces)
        if faces:
            self.pending.add(person_id)
            self.busy_faces |= faces
            self.plan.waiting_faces |= faces

    def _ask_move(self, person_id: str, source: str, faces: Sequence[str], to: Mapping[str, Any]) -> None:
        self.pending.add(person_id)
        self.busy_people.add(source)
        self.busy_faces.update(faces)
        self.plan.ask("people", "/api/face-moves", {"person_id": source, "face_ids": list(faces), **to}, run=True)

    def _plan_new_person(self, person_id: str, held: Counter[str], claimant: Mapping[str, str]) -> None:
        """Every person here holding the answer's faces went to another, so move some off to a new person."""
        name = self.people[person_id]["name"]
        movable = [each for each in held if self.movable(person_id, each, claimant)]
        if not movable:
            self.plan.unmatched("person", "named_otherwise", person_id)
            return
        source = min(movable, key=lambda each: (-held[each], -len(self.faces_of[each]), each))
        sent = sorted(self.faces[person_id] & self.faces_of[source])[:MAX_FACES]
        self._ask_move(person_id, source, sent, {"new_person": {"name": name}})
        stuck = {face for each in held.keys() - set(movable) for face in self.faces[person_id] & self.faces_of[each]}
        self._list_faces(person_id, stuck)
        self._wait(person_id, self.faces[person_id] - stuck - set(sent))

    def _send_moves(self, moves: list[tuple[str, str, list[str]]], claimant: Mapping[str, str]) -> None:
        by_source: dict[str, list[tuple[str, list[str]]]] = defaultdict(list)
        for person_id, source, faces in moves:
            by_source[source].append((person_id, faces))
        for source, parts in sorted(by_source.items()):
            # A move may not empty a person, so where the parts are all it holds the largest stays for now.
            if (
                source not in claimant
                and len(parts) > 1
                and sum(len(faces) for _, faces in parts) == len(self.faces_of[source])
            ):
                parts.sort(key=lambda part: (-len(part[1]), part[0]))
                self._wait(*parts.pop(0))
            for person_id, faces in parts:
                target = self.target[person_id]
                self.busy_people.add(target)
                for start in range(0, len(faces), MAX_FACES):
                    self._ask_move(person_id, source, faces[start : start + MAX_FACES], {"target_id": target})

    def _send_merge(self, person_id: str, merged: list[str], loose: list[str]) -> None:
        person, target = self.people[person_id], self.target[person_id]
        here = self.view.people[target]
        body: dict[str, Any] = {"anchor_id": target, "person_ids": merged, "face_ids": loose}
        # A merged person's name comes over with the merge, and the route refuses a name beside one.
        if person["name"] and self.name_of(target) is None and all(self.name_of(each) is None for each in merged):
            body["name"] = person["name"]
        if person["is_hidden"] and not here.is_hidden:
            body["hide"] = True
        if merged or loose or "name" in body or "hide" in body:
            self.pending.add(person_id)
            self.busy_people.update((target, *merged))
            self.busy_faces.update(loose)
            self.plan.ask("people", "/api/merge", body, run=True)

    def unassign(self, dismissals: Collection[tuple[str, str, str]]) -> None:
        """Take each returned face off the person here that stands for the one it was returned from.

        Taking it off stores a dismissal here, so a face that recognition put back is listed and not asked for again.
        """
        asked: dict[str, tuple[str, set[str]]] = {}
        for person_id, returned in sorted(self.returned.items()):
            own, sides = self.faces_here(person_id), self.sides(person_id)
            for each in returned:
                here = self.paired.get(each, set())
                if not here:
                    self.plan.unmatched("unassigned", "no_target", person_id, each)
                for face in here:
                    holder = self.owner[face]
                    reason: Reason | None = None
                    if face in own:
                        reason = "conflicting_answers"
                    elif holder is None:
                        continue
                    elif sides is None or holder in self.busy_people or face in self.busy_faces:
                        self.plan.waiting_faces.add(face)
                    elif not sides:
                        reason = "no_target"
                    elif holder not in sides:
                        continue
                    elif self.named_otherwise(person_id, holder):
                        reason = "named_otherwise"
                    elif (holder, "face", face) in dismissals:
                        reason = "dismissed_here"
                    elif asked.setdefault(holder, (person_id, set()))[0] == person_id:
                        asked[holder][1].add(face)
                    else:
                        self.plan.waiting_faces.add(face)
                    if reason is not None:
                        self.plan.unmatched("unassigned", reason, person_id, each)
        for source, (person_id, sent) in sorted(asked.items()):
            faces = sorted(sent)
            for start in range(0, len(faces), MAX_FACES):
                self._ask_move(person_id, source, faces[start : start + MAX_FACES], {"unassign": True})

    def summary(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for person_id in self.answers:
            target = self.target.get(person_id)
            faces = self.file_faces.get(person_id, [])
            found.append(
                {
                    "person_id": person_id,
                    "target_id": target,
                    "faces": len(faces),
                    "matched": sum(1 for each in faces if self.paired[each]),
                    "extra": 0 if target is None else len(self.faces_of[target] - self.faces[person_id]),
                }
            )
        return found

    def sides(self, person_id: str) -> list[str] | None:
        """The people here that a person of the file stands for, None while they still need a request.

        One that is no answer stands for whoever holds some of its faces, and else only faces returned from it.
        """
        if person_id in self.answers:
            if person_id in self.pending:
                return None
            target = self.target.get(person_id)
            return [] if target is None or self.named_otherwise(person_id, target) else [target]
        faces = self.faces_here(person_id)
        holders = {owner for face in faces if (owner := self.owner[face]) is not None}
        if not holders.isdisjoint(self.busy_people):
            return None
        known = faces.union(*(self.paired.get(each, set()) for each in self.returned.get(person_id, [])))
        return sorted(each for each in holders - set(self.target.values()) if self.faces_of[each] <= known)


def _plan_answers(plan: _Plan, export: Mapping[str, Any], people: _PeoplePlan, library: _Library) -> None:
    """Ask for each pair marked not the same and each confirmed face, once the people it names need nothing."""
    dismiss: set[tuple[str, str, str]] = set()
    confirm: dict[str, set[str]] = defaultdict(set)
    for entry in export["not_same"]:
        anchor_id, kind, other_id = entry["anchor_id"], entry["kind"], entry["id"]
        named = (anchor_id, other_id)
        anchors = people.sides(anchor_id)
        if kind == "person":
            others = people.sides(other_id)
            waits = others is None
        else:
            others = sorted(people.paired.get(other_id, ()))
            waits = not people.busy_faces.isdisjoint(others)
        if anchors is None or others is None or waits:
            plan.waiting_answers.add(named)
            continue
        pairs = [(a, b) for a in anchors for b in others if a != b]
        if not pairs:
            plan.unmatched("not_same", "same_person" if anchors and others else "no_target", *named)
            continue
        stored = [
            (a, b)
            for a, b in pairs
            if (a, kind, b) in library.dismissals or (kind == "person" and (b, kind, a) in library.dismissals)
        ]
        ask = [(a, kind, b) for a, b in pairs if (a, b) not in stored and (kind == "person" or people.owner[b] is None)]
        dismiss.update(ask)
        if not ask and not stored:
            plan.unmatched("not_same", "no_target", *named)
    for entry in export["confirmed"]:
        person_id, face_id = entry["person_id"], entry["face_id"]
        named = (person_id, face_id)
        anchors = people.sides(person_id)
        faces = sorted(people.paired.get(face_id, ()))
        if anchors is None or not people.busy_faces.isdisjoint(faces):
            plan.waiting_answers.add(named)
            continue
        on = [(a, face) for a in anchors for face in faces if people.owner[face] == a]
        for a, face in on:
            if (a, face) not in library.confirmations:
                confirm[a].add(face)
        if not on:
            plan.unmatched("confirmed", "no_target", *named)

    # A pair of people is one answer either way round.
    asked: set[tuple[str, str, str]] = set()
    for anchor_id, kind, other_id in sorted(dismiss):
        if kind == "person" and (other_id, kind, anchor_id) in asked:
            continue
        asked.add((anchor_id, kind, other_id))
        plan.ask("answers", "/api/dismissals", {"anchor_id": anchor_id, "kind": kind, "id": other_id})
    for person_id, on_person in sorted(confirm.items()):
        ordered = sorted(on_person)
        for start in range(0, len(ordered), CONFIRMATIONS_MAX):
            body = {"person_id": person_id, "face_ids": ordered[start : start + CONFIRMATIONS_MAX]}
            plan.ask("answers", "/api/confirmations", body)
