"""The replay proof's second step: `scripts/replay.py` brings a library that never saw the first to its answers.

Before that, `scripts/replay_score.py` grades the library's own proposals against those answers, and writes nothing.

This library holds the same photos, with three files rewritten and one left out, and nobody in it is named.
What the replay did is read from Immich's database and API, and the stored answers from the tool's `state.db`.
A rewritten file has the same pixels, so each of its faces has to be detected where it was.
It is skipped unless `scripts/tier2.py` names the folder of the first step, and writes `proved` there when it passes.
"""

import csv
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from replay_proof import counterpart, edited, faces, scaled
from tier2_support import TIER2, Tier2, call, settled

from immich_merge import state
from immich_merge.postgres_source import PostgresSource

FOLDER = "IMMICHMERGE_TEST_REPLAY_PROOF"
SCRIPT = TIER2.parent.parent / "scripts" / "replay.py"
SCORE_SCRIPT = SCRIPT.with_name("replay_score.py")
SCRIPT_SECONDS = 600

pytestmark = pytest.mark.skipif(not os.environ.get(FOLDER), reason=f"the replay proof sets {FOLDER}")


def replay(tool_client: httpx.Client, export: Path, report: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(SCRIPT), "--url", str(tool_client.base_url), "--export", str(export)]
    command += ["--report", str(report), "--timeout", "120", *extra]
    ended = subprocess.run(command, capture_output=True, text=True, timeout=SCRIPT_SECONDS, check=False)
    print(ended.stdout, ended.stderr)
    return ended


def listed(report: Path) -> dict[tuple[str, str], list[list[str]]]:
    return {(each["kind"], each["reason"]): each["ids"] for each in json.loads(report.read_text(encoding="utf-8"))}


def check_the_score(
    tool_client: httpx.Client,
    tier2: Tier2,
    db: psycopg.Connection[Any],
    folder: Path,
    report: Path,
) -> None:
    """Grade the library as it is, and check what has to hold however Immich grouped its faces."""
    export = json.loads((folder / "export.json").read_text(encoding="utf-8"))
    chosen = json.loads((folder / "answers.json").read_text(encoding="utf-8"))
    there = chosen["assets"]
    keys = ("export_keys", "import_keys")
    command = [sys.executable, str(SCORE_SCRIPT), "--url", str(tool_client.base_url), "--report", str(report)]
    command += ["--export", str(folder / "export.json"), "--timeout", "120", "--cap", "1"]
    command += ["--export-keys", str(folder / "export_keys.csv"), "--import-keys", str(folder / "import_keys.csv")]
    ended = subprocess.run(command, capture_output=True, text=True, timeout=SCRIPT_SECONDS, check=False)
    print(ended.stdout, ended.stderr)
    assert ended.returncode == 0
    score = json.loads(report.read_text(encoding="utf-8"))
    people, turns = score["people"], score["turns"]
    for section, rows in ((people, people["candidates"]), (turns, turns["photos"])):
        assert section["counts"] == {name: Counter(row["outcome"] for row in rows)[name] for name in section["counts"]}

    assert sorted((row["asset_id"], row["answer"], row["outcome"]) for row in turns["photos"]) == sorted(
        (there[key], turn, "missed") for key, turn in chosen["turned"].items()
    )

    body: dict[str, Any] = {"export": export, "matches": True}
    body |= {name: dict(csv.reader((folder / f"{name}.csv").read_text("utf-8").splitlines())) for name in keys}
    plan = call(tool_client, "POST", "/api/replay/plan", json=body)
    here = faces(db, tier2.owner_id)
    found = {each["face_id"]: [face["face_id"] for face in each["here"]] for each in plan["matches"]["faces"]}
    for person in plan["people"]:
        person_id, target = person["person_id"], person["target_id"]
        if target is None:
            continue
        away = {
            face["face_id"]
            for face in export["faces"]
            if face["person_id"] == person_id
            and any(here[each].person_id != target for each in found.get(face["face_id"], []))
        }
        shown = {face for row in people["candidates"] if row["person_id"] == person_id for face in row["faces"]}
        assert away <= shown | set(people["never_proposed"]), person_id

    label_of = {face: label for label, held in chosen["faces"].items() for face in held}
    identity = {each["person_id"]: chosen["names"][each["name"]] for each in export["people"] if each["name"]}
    for row in people["candidates"]:
        if (label := identity.get(row["person_id"])) is None:
            continue
        labels = {label_of[face] for face in row["faces"] if face in label_of}
        if row["outcome"] == "right":
            assert labels <= {label}, row
        elif row["outcome"] == "wrong":
            assert label not in labels, row


def put_on_its_person(
    tool_client: httpx.Client, tier2: Tier2, db: psycopg.Connection[Any], folder: Path, export: dict[str, Any]
) -> str:
    """Put the face the file has as returned on the person here it was returned from, and answer the face here.

    Immich grouped the faces by itself here, so nothing else says that the face starts on that person.
    """
    ((person_id, file_face),) = [(each["person_id"], each["face_id"]) for each in export["unassigned"]]
    body: dict[str, Any] = {"export": export, "matches": True}
    body |= {
        name: dict(csv.reader((folder / f"{name}.csv").read_text("utf-8").splitlines()))
        for name in ("export_keys", "import_keys")
    }
    settled("the store being ready", lambda: call(tool_client, "GET", "/api/store")["state"] == "ready")
    plan = call(tool_client, "POST", "/api/replay/plan", json=body)
    (target,) = [each["target_id"] for each in plan["people"] if each["person_id"] == person_id]
    (matched,) = [each["here"] for each in plan["matches"]["faces"] if each["face_id"] == file_face]
    (face,) = matched
    if face["person_id"] != target:
        with httpx.Client(base_url=tier2.url, headers={"x-api-key": tier2.api_key}, timeout=60) as immich:
            call(immich, "PUT", f"/api/faces/{target}", json={"id": face["face_id"]})
    assert faces(db, tier2.owner_id)[face["face_id"]].person_id == target
    return str(face["face_id"])


def names(tier2: Tier2) -> set[str]:
    return {
        person.name
        for person in PostgresSource(tier2.database_url, tier2.owner_id).load_assignments().people
        if person.name
    }


def test_the_script_brings_a_second_library_to_the_answers_of_the_first(
    tool: httpx.Client,
    tier2: Tier2,
    db: psycopg.Connection[Any],
    tmp_path: Path,
) -> None:
    folder = Path(os.environ[FOLDER])
    export_file = folder / "export.json"
    export = json.loads(export_file.read_text(encoding="utf-8"))
    chosen = json.loads((folder / "answers.json").read_text(encoding="utf-8"))
    there = chosen["assets"]
    key_of = {asset_id: key for key, asset_id in there.items()}
    missing = there[chosen["missing"]]
    report = tmp_path / "report.json"
    user = state.UserState(tmp_path / "config", tier2.owner_id)
    returned = put_on_its_person(tool, tier2, db, folder, export)
    before = faces(db, tier2.owner_id)
    assert not names(tier2) and not edited(db)

    check_the_score(tool, tier2, db, folder, tmp_path / "score.json")
    assert state.list_decisions(user, 0, -1)[0] == []
    assert not state.suspects(user) and not state.all_dismissals(user)
    assert faces(db, tier2.owner_id) == before and not names(tier2) and not edited(db)

    assert replay(tool, export_file, report).returncode == 0
    unmatched_files = sorted([there[key]] for key in [*chosen["rewritten"], chosen["missing"]])
    assert {key: ids for key, ids in listed(report).items() if key[0] == "photo"} == {
        ("photo", "not_in_library"): unmatched_files
    }
    tables = ("--export-keys", str(folder / "export_keys.csv"), "--import-keys", str(folder / "import_keys.csv"))
    refused = replay(tool, export_file, report, "--live", *tables)
    assert refused.returncode == 1 and "dry run setting is on" in refused.stderr
    assert state.list_decisions(user, 0, -1)[0] == []
    assert faces(db, tier2.owner_id) == before and not names(tier2) and not edited(db)

    assert call(tool, "PUT", "/api/settings", json={"dry_run": False})["dry_run"] is False
    assert replay(tool, export_file, report, "--live", *tables).returncode == 0
    after = faces(db, tier2.owner_id)
    assert after.keys() == before.keys()

    assert edited(db) == {tier2.assets[key] for key in chosen["turned"]}
    with httpx.Client(base_url=tier2.url, headers={"x-api-key": tier2.api_key}, timeout=60) as immich:
        for key, turn in chosen["turned"].items():
            listing = call(immich, "GET", f"/api/assets/{tier2.assets[key]}/edits")["edits"]
            assert [(edit["action"], edit["parameters"]) for edit in listing] == [("rotate", {"angle": turn})]

        found: dict[str, str] = {}
        unfound: list[str] = []
        for face in export["faces"]:
            assert not face["box_edited"], face
            if face["asset_id"] == missing:
                continue
            box = scaled(face["box"], face["image_width"], face["image_height"])
            here = counterpart(box, tier2.assets[key_of[face["asset_id"]]], after)
            if here is None:
                unfound.append(face["face_id"])
            else:
                found[face["face_id"]] = here
        rewritten = {there[key] for key in chosen["rewritten"]}
        assert not [each for each in export["faces"] if each["asset_id"] in rewritten and each["face_id"] in unfound]

        people = {each["person_id"]: each for each in export["people"]}
        answers = {each for each, person in people.items() if person["name"] or person["assembled"]}
        faces_of = {
            person_id: [
                found[face["face_id"]]
                for face in export["faces"]
                if face["person_id"] == person_id and face["face_id"] in found
            ]
            for person_id in answers
        }
        assert all(faces_of[each] for each in answers if people[each]["name"]), faces_of
        target: dict[str, str] = {}
        for person_id, held in faces_of.items():
            if held:
                holders = {after[each].person_id for each in held}
                holder = holders.pop()
                assert holder is not None and not holders, (people[person_id], holder, holders)
                target[person_id] = holder
        assert len(set(target.values())) == len(target), target
        for person_id, here in target.items():
            person = call(immich, "GET", f"/api/people/{here}")
            assert person["name"] == (people[person_id]["name"] or ""), person

    answered = {each for held in faces_of.values() for each in held}
    moved = {each for each in before if each not in answered and after[each].person_id != before[each].person_id}
    assert moved == {returned} and after[returned].person_id is None

    (not_same,) = [each for each in export["not_same"] if each["kind"] == "person"]
    (unassigned,) = export["unassigned"]
    stored = state.all_dismissals(user)
    assert [each for each in stored if each[1] == "face"] == [(target[unassigned["person_id"]], "face", returned)]
    ((anchor, _, other),) = [each for each in stored if each[1] == "person"]
    assert {anchor, other} == {target[not_same["anchor_id"]], target[not_same["id"]]}
    (confirmed,) = export["confirmed"]
    assert state.all_confirmations(user) == [(target[confirmed["person_id"]], found[confirmed["face_id"]])]
    dismissed = tier2.assets[chosen["dismissed"]]
    assert [each.asset_id for each in state.suspects(user) if each.status == "dismissed"] == [dismissed]
    record = state.list_decisions(user, 0, -1)[0]
    assert [each["detail"]["answer"] for each in record if (each["kind"], each["action"]) == ("turn", "dismiss")] == [
        "unclear"
    ]
    assert {each["client"] for each in record if each["client"] is not None} == {"replay"}

    lost = [each for each in export["faces"] if each["asset_id"] == missing]
    expected = {
        ("photo", "not_in_library"): [[missing]],
        ("face", "photo_unmatched"): sorted([each["face_id"]] for each in lost),
        ("face", "no_face"): sorted([each] for each in unfound),
        ("person", "no_matched_face"): sorted([each] for each in answers if not faces_of[each]),
    }
    assert listed(report) == {key: ids for key, ids in expected.items() if ids}

    settled("the store being ready", lambda: call(tool, "GET", "/api/store")["state"] == "ready")
    again = replay(tool, export_file, report, "--live", *tables)
    assert again.returncode == 0 and "requests sent: 0" in again.stdout
    assert state.list_decisions(user, 0, -1)[0] == record
    assert faces(db, tier2.owner_id) == after
    (folder / "proved").write_text("", encoding="utf-8")
