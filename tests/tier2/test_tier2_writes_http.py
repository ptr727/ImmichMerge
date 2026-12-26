"""One full pass over the supported HTTP API, as a script would make it: turn a photo, merge a person, undo both.

The tool runs as its own process, and the test speaks HTTP to it and to Immich and imports nothing of the package.
This test changes the library, so like the other write tests it runs after the read-only ones.
Whether it passes or fails, it leaves the photo with no edits and the face it borrowed with the person that held it.
"""

import hashlib
import io
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from conftest import HERE, Tier2, finished, settled
from PIL import ExifTags, Image
from support import free_port, isolated_environment

STOP_SECONDS = 30


def call(client: httpx.Client, method: str, path: str, **kwargs: Any) -> Any:
    response = client.request(method, path, **kwargs)
    assert response.is_success, f"{method} {path} answered {response.status_code}: {response.text}"
    return response.json() if response.content else None


def run(tool: httpx.Client, path: str, body: dict[str, Any]) -> dict[str, Any]:
    """Start a run, wait for its end, and return its last state document."""
    started = call(tool, "POST", path, json=body)
    return finished(lambda run_id: call(tool, "GET", f"/api/merge/{run_id}"), started["run_id"])


def every(tool: httpx.Client, path: str, key: str, **params: Any) -> list[dict[str, Any]]:
    """Every row of a paged list."""
    rows: list[dict[str, Any]] = []
    while True:
        page = call(tool, "GET", path, params={**params, "limit": 2, "offset": len(rows)})
        rows += page[key]
        if len(rows) >= page["total"] or not page[key]:
            return rows


def check_own_plan(tool: httpx.Client) -> None:
    """The replay plan of the library's own export: every photo and face is found, and nothing is asked for.

    A named or assembled person with no faces is the one thing listed, as none of its faces can be found.
    """
    document = call(tool, "GET", "/api/export")
    plan = call(tool, "POST", "/api/replay/plan", json={"export": document})
    held = {face["person_id"] for face in document["faces"]}
    faceless = [
        [person["person_id"]]
        for person in document["people"]
        if (person["name"] or person["assembled"]) and person["person_id"] not in held
    ]
    expected = [{"kind": "person", "reason": "no_matched_face", "ids": sorted(faceless)}] if faceless else []
    assert (plan["requests"], plan["waiting"], plan["unmatched"]) == ([], 0, expected), plan
    assert plan["matched"]["photos"] == len(document["photos"])
    assert plan["matched"]["faces"] == len(document["faces"])


def turn_and_undo(tool: httpx.Client, immich: httpx.Client, tier2: Tier2, photo: str) -> None:
    def edits() -> list[Any]:
        listed = call(immich, "GET", f"/api/assets/{photo}/edits")["edits"]
        return [(edit["action"], edit["parameters"]) for edit in listed]

    assert edits() == []
    call(tool, "POST", "/api/orientation/scan", json={"source": "duplicates"})
    call(tool, "POST", "/api/orientation/flags", json={"asset_id": photo})
    suspects = every(tool, "/api/orientation/suspects", "suspects", status="pending")
    (suspect,) = [each for each in suspects if each["asset_id"] == photo]
    turn = {"asset_id": photo, "turn": 90, "edits_fingerprint": suspect["edits_fingerprint"]}
    call(tool, "POST", "/api/orientation/turns", json=turn)
    accepted = call(tool, "GET", "/api/orientation/turns")["turns"]
    assert [(each["suspect"]["asset_id"], each["turn"]) for each in accepted] == [(photo, 90)]

    def ready() -> bool:
        fixed = every(tool, "/api/orientation/fixed", "assets")
        return any(each["asset_id"] == photo and each["ready"] for each in fixed)

    try:
        applied = run(tool, "/api/orientation/apply", {"items": [turn]})
        assert (applied["kind"], applied["mode"], applied["outcome"]) == ("apply", "live", "completed"), applied
        assert [item["outcome"] for item in applied["items"]] == ["verified"], applied
        assert edits() == [("rotate", {"angle": 90})]
        assert call(tool, "GET", "/api/orientation/turns")["turns"] == []
        settled("the turned photo becoming ready", ready)
        (turned,) = [each for each in call(tool, "GET", "/api/export")["photos"] if each["asset_id"] == photo]
        assert turned["edits"] == [{"action": "rotate", "parameters": {"angle": 90}}]
        assert turned["sha1"] == hashlib.sha1(uploaded_file(immich, tier2, photo)).hexdigest()
        check_own_plan(tool)
        undone = run(tool, "/api/orientation/undo", {"asset_ids": [photo]})
        assert (undone["kind"], undone["outcome"]) == ("undo", "completed"), undone
        assert edits() == []
    finally:
        if edits():
            call(immich, "DELETE", f"/api/assets/{photo}/edits")


def decisions(tool: httpx.Client, run: dict[str, Any]) -> list[dict[str, Any]]:
    """What the decision record holds for one run, oldest first."""
    listed = call(tool, "GET", "/api/decisions", params={"after": 0})["decisions"]
    return [each for each in listed if each["run_id"] == run["journal_id"]]


def uploaded_file(immich: httpx.Client, tier2: Tier2, asset_id: str) -> bytes:
    """The file uploaded as an asset, as Immich keeps it, checked against the corpus file where that went up as it is.

    The driver turns the pixels of some photos at upload and keeps no copy of those.
    """
    response = immich.get(f"/api/assets/{asset_id}/original")
    assert response.is_success, response.text
    (key,) = [each for each, asset in tier2.assets.items() if asset == asset_id]
    if key not in tier2.exif_photos:
        manifest = json.loads((HERE / "corpus.json").read_text(encoding="utf-8"))
        (sha256,) = [image["sha256"] for image in manifest["images"] if image["key"] == key]
        assert hashlib.sha256(response.content).hexdigest() == sha256
    return response.content


def check_face(immich: httpx.Client, tier2: Tier2, recorded: dict[str, Any]) -> None:
    """A recorded face against the uploaded file's own bytes and the box Immich answers for the face."""
    uploaded = uploaded_file(immich, tier2, recorded["asset_id"])
    with Image.open(io.BytesIO(uploaded)) as image:
        size, orientation = image.size, image.getexif().get(ExifTags.Base.Orientation, 1)
    assert recorded["sha1"] == hashlib.sha1(uploaded).hexdigest()
    assert recorded["exif_orientation"] == orientation
    assert (recorded["original_width"], recorded["original_height"]) == size
    listed = call(immich, "GET", "/api/faces", params={"id": recorded["asset_id"]})
    (face,) = [each for each in listed if each["id"] == recorded["face_id"]]
    assert recorded["box"] == [face[f"boundingBox{edge}"] for edge in ("X1", "Y1", "X2", "Y2")]
    assert (recorded["image_width"], recorded["image_height"]) == (face["imageWidth"], face["imageHeight"])


def check_merge_record(
    tool: httpx.Client, immich: httpx.Client, tier2: Tier2, merged: dict[str, Any], shown: dict[str, Any], cap: float
) -> None:
    """The records of a merge of one person, against the candidate the tool had shown for it."""
    record, ended = decisions(tool, merged)
    assert [(each["kind"], each["action"], each["mode"]) for each in (record, ended)] == [
        ("person", "merge", "live"),
        ("person", "ended", "live"),
    ]
    assert (record["client"], record["bulk"]) == ("script", False)
    detail = record["detail"]
    named = (detail["anchor_id"], detail["candidate_kind"], detail["candidate_id"])
    assert named == (merged["anchor_id"], "person", shown["id"])
    proposed = detail["proposed"]
    assert proposed["distance"] == pytest.approx(shown["best_distance"], abs=1e-6)
    config = call(immich, "GET", "/api/admin/config")
    assert proposed["model"] == config["machineLearning"]["facialRecognition"]["modelName"]
    assert proposed["found_by"] == {"source": "candidates", "cap": cap}
    assert proposed["face"]["face_id"] == shown["best_face"]["id"]
    assert proposed["anchor_face"]["face_id"] == shown["anchor_face_id"]
    for face in (proposed["face"], proposed["anchor_face"]):
        check_face(immich, tier2, face)
    assert ended["detail"] == {"run_kind": "merge", "outcome": "completed", "not_landed": []}


STORE_FACES_OF_PERSON = (
    'SELECT face.id::text, face."assetId"::text, face."boundingBoxX1", face."boundingBoxY1", '
    'face."boundingBoxX2", face."boundingBoxY2", face."imageWidth", face."imageHeight" '
    'FROM asset_face face JOIN asset ON asset.id = face."assetId" '
    'JOIN face_search ON face_search."faceId" = face.id '
    'WHERE face."deletedAt" IS NULL AND face."isVisible" IS TRUE '
    "AND asset.visibility = 'timeline' AND asset.\"deletedAt\" IS NULL "
    'AND face."personGroupId" = %s AND face."ownerId" = %s'
)


def check_export(
    tool: httpx.Client, immich: httpx.Client, tier2: Tier2, db: psycopg.Connection[Any], anchor_id: str
) -> None:
    """The export's photos against the uploaded files, and each named person's faces against Immich's database."""
    document = call(tool, "GET", "/api/export")
    for photo in document["photos"]:
        uploaded = uploaded_file(immich, tier2, photo["asset_id"])
        assert photo["sha1"] == hashlib.sha1(uploaded).hexdigest()
    named = {each["person_id"] for each in document["people"] if each["name"]}
    assert named
    for person_id in named | {anchor_id}:
        exported = {
            (face["face_id"], face["asset_id"], *face["box"], face["image_width"], face["image_height"])
            for face in document["faces"]
            if face["person_id"] == person_id
        }
        held = set(db.execute(STORE_FACES_OF_PERSON, (person_id, tier2.owner_id)).fetchall())
        assert exported == held
        assert held or person_id != anchor_id


def merge_and_undo(tool: httpx.Client, immich: httpx.Client, tier2: Tier2, db: psycopg.Connection[Any]) -> None:
    """Merge a person into the one with the most faces, and undo it.

    The library may hold no unnamed person near the anchor, so the test makes one out of a face of the anchor.
    Immich gives a person it creates a new id, so the undo names the one that stands for the merged person.
    At the end the face goes back to the anchor, and every person the library did not hold before is deleted.
    """

    def person(person_id: str) -> httpx.Response:
        return tool.get(f"/api/people/{person_id}")

    def refresh() -> None:
        call(tool, "POST", "/api/refresh", json={})

    def people() -> set[str]:
        return {each["id"] for each in every(tool, "/api/people", "people")}

    refresh()
    before = people()
    anchor = call(tool, "GET", "/api/people", params={"sort": "faces", "limit": 1})["people"][0]
    faces = call(tool, "GET", f"/api/people/{anchor['id']}/faces")["faces"]
    moved = next(face["id"] for face in faces if face["id"] != anchor["thumbnail_face_id"])
    source = call(immich, "POST", "/api/people", json={})["id"]
    made = {source}
    try:
        call(immich, "PUT", f"/api/faces/{source}", json={"id": moved})
        refresh()
        assert person(source).json()["face_count"] == 1
        held = anchor["face_count"] - 1
        assert person(anchor["id"]).json()["face_count"] == held

        cap = 1.0
        found = call(tool, "GET", "/api/candidates", params={"anchor": anchor["id"], "cap": cap})["candidates"]
        (shown,) = [each for each in found if (each["kind"], each["id"]) == ("person", source)]
        found_by = {"source": "candidates", "cap": cap}
        merged = run(tool, "/api/merge", {"anchor_id": anchor["id"], "person_ids": [source], "found_by": found_by})
        assert (merged["kind"], merged["mode"], merged["outcome"]) == ("merge", "live", "completed"), merged
        refresh()
        assert person(source).status_code == 404
        assert person(anchor["id"]).json()["face_count"] == held + 1
        check_merge_record(tool, immich, tier2, merged, shown, cap)
        check_export(tool, immich, tier2, db, anchor["id"])
        check_own_plan(tool)

        undone = run(tool, f"/api/merge/{merged['run_id']}/undo", {})
        assert (undone["kind"], undone["outcome"], undone["failed"]) == ("merge_undo", "completed", []), undone
        assert [(each["kind"], each["action"], each["client"], each["detail"]) for each in decisions(tool, undone)] == [
            ("person", "undo_merge", "script", {"anchor_id": anchor["id"], "merge_id": merged["journal_id"]}),
            ("person", "ended", None, {"run_kind": "merge_undo", "outcome": "completed", "not_landed": []}),
        ]
        refresh()
        ((old, new),) = [(each["old_id"], each["new_id"]) for each in undone["restored"]]
        assert (old, person(new).json()["face_count"]) == (source, 1)
        assert [face["id"] for face in call(tool, "GET", f"/api/people/{new}/faces")["faces"]] == [moved]
        assert person(anchor["id"]).json()["face_count"] == held
        listed = call(tool, "GET", "/api/merges")
        assert [(each["run_id"], each["undo_run_id"]) for each in listed] == [(merged["run_id"], undone["journal_id"])]
    finally:
        try:
            refresh()
            made |= people() - before
        finally:
            call(immich, "PUT", f"/api/faces/{anchor['id']}", json={"id": moved})
            for each in made:
                if immich.get(f"/api/people/{each}").is_success:
                    call(immich, "DELETE", f"/api/people/{each}")


def full_pass(tool: httpx.Client, immich: httpx.Client, tier2: Tier2, db: psycopg.Connection[Any], photo: str) -> None:
    """Everything the README's Scripts section does, with both undone, against a tool that starts in dry run."""
    assert isinstance(call(tool, "GET", "/api/status")["api_version"], int)
    settled("the store being loaded", lambda: call(tool, "GET", "/api/store")["state"] != "loading")
    store = call(tool, "GET", "/api/store")
    assert store["state"] == "ready", store
    assert call(tool, "PUT", "/api/settings", json={"dry_run": False})["dry_run"] is False
    turn_and_undo(tool, immich, tier2, photo)
    merge_and_undo(tool, immich, tier2, db)


@pytest.fixture
def tool(tier2: Tier2, tmp_path: Path) -> Iterator[httpx.Client]:
    """The tool as its own process, configured as a deployment is, with its scheduled scans off."""
    port = free_port()
    environment = {
        **isolated_environment(os.environ, tmp_path),
        "IMMICH_URL": tier2.url,
        "IMMICH_API_KEY": tier2.api_key,
        "IMMICH_ADMIN_API_KEY": tier2.api_key,
        "DATABASE_URL": tier2.database_url,
        "IMMICHMERGE_PORT": str(port),
        "IMMICHMERGE_SCAN_INTERVAL": "0",
    }
    log = tmp_path / "tool.log"
    with log.open("wb") as output:
        process = subprocess.Popen(
            [sys.executable, "-m", "immich_merge"], env=environment, stdout=output, stderr=subprocess.STDOUT
        )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60) as client:

            def answers() -> bool:
                assert process.poll() is None, log.read_text()
                try:
                    return client.get("/healthz").is_success
                except httpx.TransportError:
                    return False

            settled("the tool answering", answers)
            yield client
    finally:
        process.terminate()
        try:
            process.wait(STOP_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        print(log.read_text())


def test_a_script_turns_a_photo_and_merges_a_person_over_http_and_undoes_both(
    tool: httpx.Client, tier2: Tier2, db: psycopg.Connection[Any]
) -> None:
    """The photo is the last portrait, which the crop test may have edited before it put the edits back."""
    photo = tier2.assets[max(tier2.portraits)]
    with httpx.Client(base_url=tier2.url, headers={"x-api-key": tier2.api_key}, timeout=60) as immich:
        full_pass(tool, immich, tier2, db, photo)
