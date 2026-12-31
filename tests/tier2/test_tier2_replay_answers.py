"""The replay proof's first step: give answers through the tool on the first library, and export them.

It runs after the ordinary suite, on the library that suite changed.
So it first takes back every edit, name, and hiding.
An identity's faces are those of its portraits that hold one face, so no bystander is taken for it.
The answers are given on photos that no EXIF turn was made for.
It writes `answers.json` to the folder `scripts/tier2.py` names, and `export.json` last.
The driver takes the export as the sign that this step is done.
The test is skipped without a folder.
"""

import json
import os
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from replay_proof import Face, edited, faces
from tier2_support import Tier2, call, run, settled

from immich_merge.fingerprint import edits_fingerprint
from immich_merge.postgres_source import PostgresSource

FOLDER = "IMMICHMERGE_TEST_REPLAY_ANSWERS"
UNTURNED = edits_fingerprint([])

pytestmark = pytest.mark.skipif(not os.environ.get(FOLDER), reason=f"the replay proof sets {FOLDER}")


def reset(immich: httpx.Client, db: psycopg.Connection[Any], tier2: Tier2) -> None:
    """Take back what earlier tests may have left that would show in the export: edits, names, and hiding."""
    for asset_id in edited(db):
        call(immich, "DELETE", f"/api/assets/{asset_id}/edits")
    for person in PostgresSource(tier2.database_url, tier2.owner_id).load_assignments().people:
        if person.name or person.is_hidden:
            call(immich, "PUT", f"/api/people/{person.id}", json={"name": "", "isHidden": False})


def done(tool_client: httpx.Client, path: str, body: dict[str, Any]) -> None:
    ended = run(tool_client, path, body)
    assert (ended["mode"], ended["outcome"]) == ("live", "completed"), ended


def put_together(
    tool_client: httpx.Client,
    library: dict[str, Face],
    label: str,
    mine: dict[str, set[str]],
    taken: set[str],
    name: str,
) -> str | None:
    """Put one identity's faces on one person with its name, and answer that person, None where none can be it."""
    owner = {face_id: face.person_id for face_id, face in library.items()}
    held = Counter(person for each in mine[label] if (person := owner[each]) is not None and person not in taken)
    if not held:
        return None
    target = min(held, key=lambda person: (-held[person], person))
    others = set[str]().union(*(found for other, found in mine.items() if other != label))
    foreign = sorted(each for each in others if owner[each] == target)
    if foreign:
        done(tool_client, "/api/face-moves", {"person_id": target, "face_ids": foreign, "new_person": {}})
    merged: list[str] = []
    holders = {person for each in mine[label] if (person := owner[each]) is not None and person != target}
    for person in sorted(holders):
        on = {each for each, holder in owner.items() if holder == person}
        if on & others:
            move = {"person_id": person, "face_ids": sorted(on & mine[label]), "target_id": target}
            done(tool_client, "/api/face-moves", move)
        else:
            merged.append(person)
    loose = sorted(each for each in mine[label] if owner[each] is None)
    done(tool_client, "/api/merge", {"anchor_id": target, "person_ids": merged, "face_ids": loose, "name": name})
    return target


def test_answers_are_given_through_the_tool_and_exported(
    tool: httpx.Client,
    tier2: Tier2,
    db: psycopg.Connection[Any],
) -> None:
    folder = Path(os.environ[FOLDER])
    with httpx.Client(base_url=tier2.url, headers={"x-api-key": tier2.api_key}, timeout=60) as immich:
        reset(immich, db, tier2)
    assert call(tool, "PUT", "/api/settings", json={"dry_run": False})["dry_run"] is False
    settled("the store being loaded", lambda: call(tool, "GET", "/api/store")["state"] != "loading")

    library = faces(db, tier2.owner_id)
    on_asset = Counter(face.asset_id for face in library.values())
    key_of = {asset_id: key for key, asset_id in tier2.assets.items()}
    mine: dict[str, set[str]] = {label: set() for label in tier2.identities}
    for face_id, face in library.items():
        label = tier2.portraits.get(key_of[face.asset_id])
        if label is not None and on_asset[face.asset_id] == 1:
            mine[label].add(face_id)

    target: dict[str, str] = {}
    for label in sorted(mine):
        name = tier2.identities[label]["name"]
        person = put_together(tool, faces(db, tier2.owner_id), label, mine, set(target.values()), name)
        if person is not None:
            target[label] = person

    photos = {
        label: sorted(key for each in mine[label] if (key := key_of[library[each].asset_id]) not in tier2.exif_photos)
        for label in target
    }
    order = sorted((label for label in target if photos[label]), key=lambda label: (-len(photos[label]), label))
    assert len(order) >= 5 and len(photos[order[0]]) >= 4, photos
    first, second, third, fourth, fifth = order[:5]
    (returned,) = [each for each in mine[first] if key_of[library[each].asset_id] == photos[first][1]]
    mine[first].discard(returned)
    turned = {photos[first][0]: 90, photos[second][0]: 180}
    dismissed = photos[third][0]
    confirmed = photos[fourth][0]
    chosen: dict[str, Any] = {
        "turned": turned,
        "dismissed": dismissed,
        "rewritten": [photos[first][0], confirmed, photos[fifth][0]],
        "missing": photos[first][-1],
        "assets": tier2.assets,
        "names": {tier2.identities[label]["name"]: label for label in target},
        "faces": {label: sorted(mine[label]) for label in target},
    }

    for key in [*turned, dismissed]:
        call(tool, "POST", "/api/orientation/flags", json={"asset_id": tier2.assets[key]})
    items = [
        {"asset_id": tier2.assets[key], "turn": turn, "edits_fingerprint": UNTURNED} for key, turn in turned.items()
    ]
    for item in items:
        call(tool, "POST", "/api/orientation/turns", json=item)
    done(tool, "/api/orientation/apply", {"items": items})
    item = {"asset_id": tier2.assets[dismissed], "edits_fingerprint": UNTURNED}
    body = {"items": [item], "answer": "unclear"}
    assert call(tool, "POST", "/api/orientation/dismiss", json=body)["skipped"] == []

    call(tool, "POST", "/api/refresh", json={})
    pair = {"anchor_id": target[first], "kind": "person", "id": target[second]}
    call(tool, "POST", "/api/dismissals", json=pair)
    (face_id,) = [each for each in mine[fourth] if key_of[library[each].asset_id] == confirmed]
    call(tool, "POST", "/api/confirmations", json={"person_id": target[fourth], "face_ids": [face_id]})
    done(tool, "/api/face-moves", {"person_id": target[first], "face_ids": [returned], "unassign": True})

    response = tool.get("/api/export")
    assert response.is_success, response.text
    export = response.json()
    named = {each["person_id"] for each in export["people"] if each["name"]}
    assert named == set(target.values())
    counts = {"not_same": 2, "confirmed": 1, "dismissed_turns": 1, "accepted_turns": 0}
    assert {each: len(export[each]) for each in counts} == counts
    assert export["unassigned"] == [{"person_id": target[first], "face_id": returned}]
    exported = {each["asset_id"] for each in export["photos"]}
    assert exported >= {tier2.assets[key] for key in [*chosen["rewritten"], chosen["missing"]]}
    (folder / "answers.json").write_text(json.dumps(chosen), encoding="utf-8")
    (folder / "export.json").write_bytes(response.content)
