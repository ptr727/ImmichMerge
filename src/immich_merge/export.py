"""The export of one user's stored answers, with the photos, people, and faces they name, as one JSON document.

The stored answers are read before the decision record, and each is written with its record, so the file has both.
"""

import json
from dataclasses import asdict, replace
from typing import Any

from immich_merge import get_version
from immich_merge.face_store import leftover_holding
from immich_merge.media import plan_crop
from immich_merge.orientation import SuspectReads
from immich_merge.state import (
    FACE_MOVE_KIND,
    MERGE_KIND,
    Opinion,
    RotationMark,
    UserState,
    accepted_turns,
    all_confirmations,
    all_dismissals,
    all_opinions,
    duplicate_answers,
    holding_ids,
    list_decisions,
    now,
    rotation_mark,
    suspects,
)
from immich_merge.workbench import ExportFace, Workbench

EXPORT_FORMAT = 1


def export_json(user: UserState, workbench: Workbench, reads: SuspectReads) -> str:
    """The export as JSON text, since FastAPI would copy every face before writing it.

    A read of Immich's database that fails raises `ReadFailedError` or psycopg's error.
    """
    dismissals = all_dismissals(user)
    confirmations = all_confirmations(user)
    queue = suspects(user)
    dismissed = [row.asset_id for row in queue if row.status == "dismissed"]
    accepted = accepted_turns(user)
    duplicates = duplicate_answers(user)
    mark = rotation_mark(user)
    opinions = all_opinions(user)
    decisions, _ = list_decisions(user, 0, -1)

    person_ids: set[str] = set()
    face_ids: set[str] = set()
    for anchor_id, kind, candidate_id in dismissals:
        person_ids.add(anchor_id)
        (person_ids if kind == "person" else face_ids).add(candidate_id)
    for person_id, face_id in confirmations:
        person_ids.add(person_id)
        face_ids.add(face_id)
    asset_ids: set[str] = set(dismissed)
    asset_ids.update(turn.asset_id for turn in accepted)
    asset_ids.update(asset_id for each in duplicates for asset_id in (each.pair.first, each.pair.second))
    last_dismissal: dict[str, dict[str, Any]] = {}
    for record in decisions:
        kind, detail = record["kind"], record["detail"]
        if kind == "person":
            person_ids.update(each for each in (detail.get("anchor_id"), detail.get("target_id")) if each)
            if detail.get("candidate_kind") == "person":
                person_ids.add(detail["candidate_id"])
            elif detail.get("candidate_kind") == "face":
                face_ids.add(detail["candidate_id"])
                if detail.get("candidate_asset_id"):
                    asset_ids.add(detail["candidate_asset_id"])
        elif kind == "turn":
            asset_ids.add(detail["asset_id"])
            if record["action"] == "dismiss":
                last_dismissal[detail["asset_id"]] = detail
        elif kind == "duplicate":
            asset_ids.update((detail["first"]["asset_id"], detail["second"]["asset_id"]))

    view = workbench.export_view(person_ids, face_ids)
    assembled = _assembled(decisions, view.faces)
    left = leftover_holding(view.people, lambda: holding_ids(user)) - _merged_into(decisions)
    faces = [
        replace(face, person_id=None) if face.person_id in left else face
        for face in view.faces
        if face.person_id not in left or face.id in face_ids
    ]
    asset_ids.update(view.edited_asset_ids)
    asset_ids.update(face.asset_id for face in faces)
    ordered = sorted(asset_ids)
    with reads.open() as session:
        photos = session.photos(ordered)
        edits = session.edits(ordered)
    scorable = {row.asset_id for row in queue}
    scorable.update(record["detail"]["asset_id"] for record in decisions if record["kind"] == "turn")

    dismissed_turns: list[dict[str, Any]] = []
    for asset_id in dismissed:
        detail = last_dismissal.get(asset_id, {})
        proposed: dict[str, Any] = detail.get("proposed") or {}
        fingerprint = detail.get("edits_fingerprint")
        stale = fingerprint and proposed.get("edits_fingerprint") not in (None, fingerprint)
        dismissed_turns.append(
            {
                "asset_id": asset_id,
                "answer": detail.get("answer"),
                "proposed_turn": None if stale else proposed.get("turn"),
                "edits_fingerprint": fingerprint,
            }
        )
    document = {
        "format": EXPORT_FORMAT,
        "exported_at": now(),
        "app_version": get_version(),
        "photos": [
            {
                "asset_id": asset_id,
                "sha1": photo.sha1,
                "exif_orientation": photo.exif_orientation,
                "original_width": photo.original_width,
                "original_height": photo.original_height,
                "edits": edits.get(asset_id, []),
            }
            for asset_id in ordered
            if (photo := photos.get(asset_id)) is not None
        ],
        "people": [
            {
                "person_id": person.id,
                "name": person.name,
                "is_hidden": person.is_hidden,
                "assembled": person.id in assembled,
            }
            for person in view.people
            if person.id not in left
        ],
        "faces": faces,
        "not_same": [
            {"anchor_id": anchor_id, "kind": kind, "id": candidate_id} for anchor_id, kind, candidate_id in dismissals
        ],
        "confirmed": [{"person_id": person_id, "face_id": face_id} for person_id, face_id in confirmations],
        "unassigned": [
            {"person_id": person_id, "face_id": face_id}
            for person_id, face_id in _returned(decisions, view.faces, dismissals, confirmations)
        ],
        "dismissed_turns": dismissed_turns,
        "accepted_turns": [
            {"asset_id": turn.asset_id, "turn": turn.turn, "edits_fingerprint": turn.edits_fingerprint}
            for turn in accepted
        ],
        "duplicates": [
            {"first": each.pair.first, "second": each.pair.second, "answer": each.answer} for each in duplicates
        ],
        "opinions": [
            {
                "asset_id": asset_id,
                "turn": opinion.turn,
                "confidence": opinion.confidence,
                "edits_fingerprint": opinion.edits_fingerprint,
                "detector": opinion.detail,
            }
            for asset_id, held in opinions.items()
            if asset_id in scorable
            for opinion in held
        ],
        "rotation_mark": None if mark is None else _rotation_mark(mark, opinions),
        "decisions": decisions,
    }
    return json.dumps(document, default=_face_json, separators=(",", ":"))


def _rotation_mark(mark: RotationMark, opinions: dict[str, list[Opinion]]) -> dict[str, Any]:
    """The mark, with the count of photos judged at or below it and of those above the threshold."""
    judged = [
        opinion
        for held in opinions.values()
        for opinion in held
        if opinion.detector == "rotation"
        and opinion.detail.get("revision") == mark.revision
        and opinion.detail["position"] <= mark.position
    ]
    above = sum(bool(opinion.detail["above_threshold"]) for opinion in judged)
    return {**asdict(mark), "judged": len(judged), "above_threshold": above}


def _standing(decisions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The live merge, move, and unassign records in order, but those of a run that a later live undo names."""
    live = [each for each in decisions if each["mode"] == "live"]
    undone = {each["detail"]["merge_id"] for each in live if each["action"] == "undo_merge"}
    undone |= {each["detail"]["move_id"] for each in live if each["action"] == "undo_move"}
    return [each for each in live if each["action"] in ("merge", "move", "unassign") and each["run_id"] not in undone]


def _not_landed(decisions: list[dict[str, Any]]) -> dict[int, set[tuple[str, str]]]:
    """The items that each ended live merge or face move did not land, by its run."""
    return {
        each["run_id"]: {(item["kind"], item["id"]) for item in each["detail"]["not_landed"]}
        for each in decisions
        if each["mode"] == "live"
        and each["action"] == "ended"
        and each["detail"]["run_kind"] in (MERGE_KIND, FACE_MOVE_KIND)
    }


def _merged_into(decisions: list[dict[str, Any]]) -> set[str]:
    """The target of each standing merge, once its end is recorded and at least one item of it landed."""
    not_landed = _not_landed(decisions)
    return {
        detail["anchor_id"]
        for record in _standing(decisions)
        if record["action"] == "merge"
        and record["run_id"] in not_landed
        and ((detail := record["detail"])["candidate_kind"], detail["candidate_id"]) not in not_landed[record["run_id"]]
    }


def _assembled(decisions: list[dict[str, Any]], faces: list[ExportFace]) -> set[str]:
    """The people the user put faces on: a standing merge's target, and whoever holds a face a standing move sent.

    A face still on the person a move took it from never left, so it says nothing about that person.
    A later standing unassign of a face drops what the moves before it said of that face.
    It keeps their word only where its end lists the face as not landed and the face is still on the person it was on.
    """
    not_landed = _not_landed(decisions)
    holders = {face.id: face.person_id for face in faces}
    found = _merged_into(decisions)
    sources: dict[str, set[str]] = {}
    for record in _standing(decisions):
        detail = record["detail"]
        if record["action"] == "move":
            sources.setdefault(detail["candidate_id"], set()).add(detail["anchor_id"])
        elif record["action"] == "unassign":
            face_id = detail["candidate_id"]
            stayed = ("face", face_id) in not_landed.get(record["run_id"], set())
            if not (stayed and holders.get(face_id) == detail["anchor_id"]):
                sources.pop(face_id, None)
    found.update(
        face.person_id
        for face in faces
        if face.person_id is not None and face.id in sources and sources[face.id] != {face.person_id}
    )
    return found


def _returned(
    decisions: list[dict[str, Any]],
    faces: list[ExportFace],
    dismissals: list[tuple[str, str, str]],
    confirmations: list[tuple[str, str]],
) -> list[tuple[str, str]]:
    """Each person and a face the user returned to unassigned from it, where that is still the answer.

    A later standing merge or move of the face is a newer answer, whether or not it landed.
    So is a confirmation of the pair, and clearing the dismissal that the unassign stored takes the answer back.
    A face that is on the person now is left out, as a replay puts it there.
    """
    taken_from: dict[str, set[str]] = {}
    for record in _standing(decisions):
        detail = record["detail"]
        if record["action"] == "unassign":
            taken_from.setdefault(detail["candidate_id"], set()).add(detail["anchor_id"])
        elif detail["candidate_kind"] == "face":
            taken_from.pop(detail["candidate_id"], None)
    holders = {face.id: face.person_id for face in faces}
    stored = {(anchor_id, face_id) for anchor_id, kind, face_id in dismissals if kind == "face"} - set(confirmations)
    return sorted(
        (person_id, face_id)
        for face_id, people in taken_from.items()
        for person_id in people
        if (person_id, face_id) in stored and holders.get(face_id) != person_id
    )


def _face_json(face: ExportFace) -> dict[str, Any]:
    """One face, made as it is written, so the document never holds a dict for every face at once."""
    return {
        "face_id": face.id,
        "asset_id": face.asset_id,
        "person_id": face.person_id,
        "box": face.box,
        "image_width": face.image_width,
        "image_height": face.image_height,
        "box_edited": plan_crop((face.image_width, face.image_height), face.edit).edited,
    }
