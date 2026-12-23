"""One full pass over the supported HTTP API, as a script would make it: turn a photo, merge a person, undo both.

The tool runs as its own process, and the test speaks HTTP to it and to Immich and imports nothing of the package.
This test changes the library, so like the other write tests it runs after the read-only ones.
Before it ends it takes back the turn, and returns the face it gave a person of its own to the person that held it.
"""

import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import WAIT_INTERVAL, WAIT_SECONDS, Tier2
from support import free_port, isolated_environment

STOP_SECONDS = 30


def call(client: httpx.Client, method: str, path: str, **kwargs: Any) -> Any:
    response = client.request(method, path, **kwargs)
    assert response.is_success, f"{method} {path} answered {response.status_code}: {response.text}"
    return response.json() if response.content else None


def wait(read: Callable[[], Any], ended: Callable[[Any], bool]) -> Any:
    """Read an answer until it has ended, and return the last one."""
    deadline = time.monotonic() + WAIT_SECONDS
    while not ended(answer := read()):
        assert time.monotonic() < deadline, f"no end within {WAIT_SECONDS:g}s: {answer}"
        time.sleep(WAIT_INTERVAL)
    return answer


def run(tool: httpx.Client, path: str, body: dict[str, Any]) -> dict[str, Any]:
    """Start a run, wait for its end, and return its last state document."""
    started = call(tool, "POST", path, json=body)
    return wait(lambda: call(tool, "GET", f"/api/merge/{started['run_id']}"), lambda each: each["state"] == "done")


def every(tool: httpx.Client, path: str, key: str, **params: Any) -> list[dict[str, Any]]:
    """Every row of a paged list."""
    rows: list[dict[str, Any]] = []
    while True:
        page = call(tool, "GET", path, params={**params, "limit": 2, "offset": len(rows)})
        rows += page[key]
        if len(rows) >= page["total"] or not page[key]:
            return rows


def turn_and_undo(tool: httpx.Client, immich: httpx.Client, photo: str) -> None:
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
    applied = run(tool, "/api/orientation/apply", {"items": [turn]})
    assert (applied["kind"], applied["mode"], applied["outcome"]) == ("apply", "live", "completed"), applied
    assert [item["outcome"] for item in applied["items"]] == ["verified"], applied
    assert edits() == [("rotate", {"angle": 90})]
    assert call(tool, "GET", "/api/orientation/turns")["turns"] == []
    wait(
        lambda: every(tool, "/api/orientation/fixed", "assets"),
        lambda fixed: any(each["asset_id"] == photo and each["ready"] for each in fixed),
    )
    undone = run(tool, "/api/orientation/undo", {"asset_ids": [photo]})
    assert (undone["kind"], undone["outcome"]) == ("undo", "completed"), undone
    assert edits() == []


def merge_and_undo(tool: httpx.Client, immich: httpx.Client) -> None:
    """Merge a person into the one with the most faces, and undo it.

    The library may hold no unnamed person near the anchor, so the test makes one out of a face of the anchor.
    Immich gives a person it creates a new id, so the undo names the one that stands for the merged person.
    """

    def person(person_id: str) -> httpx.Response:
        return tool.get(f"/api/people/{person_id}")

    def refresh() -> None:
        call(tool, "POST", "/api/refresh", json={})

    refresh()
    anchor = call(tool, "GET", "/api/people", params={"sort": "faces", "limit": 1})["people"][0]
    faces = call(tool, "GET", f"/api/people/{anchor['id']}/faces")["faces"]
    moved = next(face["id"] for face in faces if face["id"] != anchor["thumbnail_face_id"])
    source = call(immich, "POST", "/api/people", json={})["id"]
    call(immich, "PUT", f"/api/faces/{source}", json={"id": moved})
    refresh()
    assert person(source).json()["face_count"] == 1
    held = anchor["face_count"] - 1
    assert person(anchor["id"]).json()["face_count"] == held

    found = call(tool, "GET", "/api/candidates", params={"anchor": anchor["id"], "cap": 1.0})["candidates"]
    assert source in [each["id"] for each in found if each["kind"] == "person"]
    merged = run(tool, "/api/merge", {"anchor_id": anchor["id"], "person_ids": [source]})
    assert (merged["kind"], merged["mode"], merged["outcome"]) == ("merge", "live", "completed"), merged
    refresh()
    assert person(source).status_code == 404
    assert person(anchor["id"]).json()["face_count"] == held + 1

    undone = run(tool, f"/api/merge/{merged['run_id']}/undo", {})
    assert (undone["kind"], undone["outcome"], undone["failed"]) == ("merge_undo", "completed", []), undone
    refresh()
    ((old, new),) = [(each["old_id"], each["new_id"]) for each in undone["restored"]]
    assert (old, person(new).json()["face_count"]) == (source, 1)
    assert [face["id"] for face in call(tool, "GET", f"/api/people/{new}/faces")["faces"]] == [moved]
    assert person(anchor["id"]).json()["face_count"] == held
    listed = call(tool, "GET", "/api/merges")
    assert [(each["run_id"], each["undo_run_id"]) for each in listed] == [(merged["run_id"], undone["journal_id"])]

    call(immich, "PUT", f"/api/faces/{anchor['id']}", json={"id": moved})
    if immich.get(f"/api/people/{new}").is_success:
        call(immich, "DELETE", f"/api/people/{new}")


def full_pass(tool: httpx.Client, immich: httpx.Client, photo: str) -> None:
    """Everything the README's Scripts section does, with both undone, against a tool that starts in dry run."""
    assert isinstance(call(tool, "GET", "/api/status")["api_version"], int)
    store = wait(lambda: call(tool, "GET", "/api/store"), lambda each: each["state"] != "loading")
    assert store["state"] == "ready", store
    assert call(tool, "PUT", "/api/settings", json={"dry_run": False})["dry_run"] is False
    turn_and_undo(tool, immich, photo)
    merge_and_undo(tool, immich)


@pytest.fixture
def tool(tier2: Tier2, tmp_path: Path) -> Iterator[httpx.Client]:
    """The tool as its own process, configured as a deployment is, with its scheduled scans off."""
    port = free_port()
    environment = {
        **isolated_environment(os.environ, tmp_path),
        "IMMICH_URL": tier2.url,
        "IMMICH_API_KEY": tier2.api_key,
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

            wait(answers, bool)
            yield client
    finally:
        process.terminate()
        try:
            process.wait(STOP_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        print(log.read_text())


def test_a_script_turns_a_photo_and_merges_a_person_over_http_and_undoes_both(tool: httpx.Client, tier2: Tier2) -> None:
    """The photo is the last portrait, which the crop test may have edited before it put the edits back."""
    photo = tier2.assets[max(tier2.portraits)]
    with httpx.Client(base_url=tier2.url, headers={"x-api-key": tier2.api_key}, timeout=60) as immich:
        full_pass(tool, immich, photo)
