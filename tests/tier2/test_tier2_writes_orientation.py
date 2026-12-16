"""The Orientation tab's rotate edits on real photos, through the app's own apply and undo runs.

These tests edit photos, so like the merges they run after the read-only ones (pytest orders the files by name).
Each undoes its edit through the app before it ends.
"""

import io
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
import pytest
from conftest import Tier2
from numpy.typing import NDArray
from PIL import Image

from immich_people_merge import state
from immich_people_merge.fingerprint import edits_fingerprint
from immich_people_merge.immich_client import ImmichClient
from immich_people_merge.merge import RunManager
from immich_people_merge.orientation import APPLY, TURNS, UNDO, Orientation, PostgresSuspectReads, RunEnvironment

WAIT_SECONDS = 120.0
COMPARE_EDGE = 64


def wait_for(what: str, check: Callable[[], bool]) -> None:
    """Poll, bounded, until a check holds; one that never does fails the test and names it."""
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.5)
    pytest.fail(f"{what} did not happen within {WAIT_SECONDS:.0f}s")


def preview(client: ImmichClient, asset_id: str, *, edited: bool) -> Image.Image:
    with Image.open(io.BytesIO(client.asset_image(asset_id, "preview", edited=edited).content)) as image:
        return image.convert("L")


def pixels(image: Image.Image) -> NDArray[np.float64]:
    return np.asarray(image.resize((COMPARE_EDGE, COMPARE_EDGE), Image.Resampling.BOX), dtype=np.float64)


def turn_errors(unedited: Image.Image, edited: Image.Image) -> dict[int, float]:
    """The mean pixel error of each clockwise turn of the unedited picture against the edited one.

    numpy's `rot90` with a negative count turns clockwise.
    It stands apart from the app's own transposes, so an error in those cannot hide one in the direction.
    """
    before, after = pixels(unedited), pixels(edited)
    return {turn: float(np.abs(np.rot90(before, -turn // 90) - after).mean()) for turn in (0, *TURNS)}


@pytest.fixture
def runs(tmp_path: Path) -> RunManager:
    return RunManager(tmp_path, [APPLY, UNDO])


@pytest.fixture
def orientation(tier2: Tier2, client: ImmichClient, tmp_path: Path, runs: RunManager) -> Orientation:
    return Orientation(
        tmp_path,
        PostgresSuspectReads(tier2.database_url, lambda: tier2.owner_id),
        lambda: ImmichClient(tier2.url, tier2.api_key),
        RunEnvironment(
            runs=runs,
            dry_run=lambda: False,
            permissions=lambda: tier2.key_permissions,
            server_version=client.server_version_or_none,
            allow_untested_version=False,
        ),
    )


def verified(runs: RunManager, started: dict[str, Any]) -> None:
    """Wait for a run of one photo to end, and check that it went live and Immich stored its edits."""
    document: dict[str, Any] = {}

    def done() -> bool:
        nonlocal document
        document = runs.get(started["run_id"]) or {}
        return document.get("state") == "done"

    wait_for("the end of the run", done)
    assert (document["mode"], document["outcome"]) == ("live", "completed"), document
    assert [item["outcome"] for item in document["items"]] == ["verified"], document


@pytest.mark.parametrize("turn", TURNS)
def test_immich_turns_a_photo_clockwise_by_the_applied_turn_and_undo_restores_it(
    turn: int,
    orientation: Orientation,
    runs: RunManager,
    client: ImmichClient,
    db: psycopg.Connection[Any],
    tier2: Tier2,
    tmp_path: Path,
) -> None:
    def size() -> tuple[int, int]:
        with db.cursor() as cur:
            cur.execute("SELECT width, height FROM asset WHERE id = %s::uuid", (asset_id,))
            row = cur.fetchone()
        assert row is not None
        return int(row[0]), int(row[1])

    def redrawn() -> bool:
        """Whether the app sees Immich's new preview of the newest change, the signal its own runs wait on."""
        ready_at, expired = orientation.ready(state.list_changes(tmp_path, asset_id, 1)[0], client)
        assert not expired
        return ready_at is not None

    with db.cursor() as cur:
        cur.execute(
            "SELECT id::text FROM asset WHERE id = ANY(%s::uuid[]) AND width <> height "
            'AND NOT EXISTS (SELECT 1 FROM asset_edit WHERE asset_edit."assetId" = asset.id) ORDER BY id',
            (list(tier2.assets.values()),),
        )
        ids = [str(row[0]) for row in cur.fetchall()]
    asset_id = ids[TURNS.index(turn)]
    width, height = size()
    unedited = preview(client, asset_id, edited=False)

    orientation.flag(asset_id)
    verified(runs, orientation.apply([(asset_id, turn, edits_fingerprint([]))]))
    edits = [(edit["action"], edit["parameters"]) for edit in client.asset_edits(asset_id)]
    assert edits == [("rotate", {"angle": turn})]
    wait_for("the redraw of the turned preview", redrawn)
    expected = (width, height) if turn == 180 else (height, width)
    wait_for(f"the stored size becoming {expected}", lambda: size() == expected)

    edited = preview(client, asset_id, edited=True)
    assert (edited.width > edited.height) == (expected[0] > expected[1])
    errors = turn_errors(unedited, edited)
    best = min(errors, key=errors.__getitem__)
    assert best == turn, f"Immich drew a clockwise turn of {best} for an angle of {turn}: {errors}"
    others = min(error for other, error in errors.items() if other != turn)
    assert errors[turn] * 3 < others, f"the match is too weak to tell the turns apart: {errors}"
    assert turn_errors(unedited, preview(client, asset_id, edited=False))[0] == 0.0

    verified(runs, orientation.undo([asset_id]))
    assert client.asset_edits(asset_id) == []
    wait_for("the redraw of the restored preview", redrawn)
    wait_for("the stored size being restored", lambda: size() == (width, height))
    restored = turn_errors(unedited, preview(client, asset_id, edited=True))
    assert min(restored, key=restored.__getitem__) == 0, restored
