"""The Orientation tab's rotate edits on real photos, through the app's own apply and undo runs.

These tests edit photos, so like the merges they run after the read-only ones (pytest orders the files by name).
Each undoes its edit through the app before it ends.
"""

import hashlib
import io
import json
import sqlite3
from collections.abc import Generator
from contextlib import closing, contextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

import psycopg
import pytest
from PIL import ExifTags, Image
from support import user_state
from tier2_support import WAIT_SECONDS, Tier2, finished, settled, turn_errors

from immich_merge import rotation_model, state
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.immich_client import ImmichClient
from immich_merge.merge import RunManager
from immich_merge.orientation import APPLY, TURNS, UNDO, Orientation, PostgresSuspectReads, RunEnvironment
from immich_merge.photo_analysis import AnalysisEnvironment, PhotoAnalysis
from immich_merge.rotation_model import Judgment
from immich_merge.rotation_scan import RotationEnvironment, RotationScan, position


def picture(client: ImmichClient, asset_id: str, size: str, *, edited: bool) -> Image.Image:
    with Image.open(io.BytesIO(client.asset_image(asset_id, size, edited=edited).content)) as image:
        return image.convert("L")


def preview(client: ImmichClient, asset_id: str, *, edited: bool) -> Image.Image:
    return picture(client, asset_id, "preview", edited=edited)


@contextmanager
def no_edits_left(client: ImmichClient, asset_id: str) -> Generator[None]:
    """Delete any edit of the photo on the way out, so a failed test leaves it as uploaded."""
    try:
        yield
    finally:
        if client.asset_edits(asset_id):
            client.delete_asset_edits(asset_id)


class StubModel:
    """Stands for the model, whose file CI lacks. It keeps each picture, and turns only those named."""

    def __init__(self, turned: set[bytes]) -> None:
        self._turned = turned
        self.seen: list[bytes] = []

    def judge(self, image_bytes: bytes) -> Judgment:
        self.seen.append(image_bytes)
        return Judgment(90, 0.9) if image_bytes in self._turned else Judgment(0, None)


@pytest.fixture
def runs(tmp_path: Path) -> RunManager:
    return RunManager(tmp_path, [APPLY, UNDO])


@pytest.fixture
def orientation(tier2: Tier2, client: ImmichClient, tmp_path: Path, runs: RunManager) -> Orientation:
    return Orientation(
        user_state(tmp_path),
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


def verified(runs: RunManager, config_dir: Path, started: dict[str, Any]) -> None:
    """Wait for a run of one photo to end, and check that it went live and Immich stored its edits."""
    document = finished(partial(runs.get, user_state(config_dir)), started["run_id"])
    assert (document["mode"], document["outcome"]) == ("live", "completed"), document
    assert [item["outcome"] for item in document["items"]] == ["verified"], document


def test_a_decision_records_the_uploaded_files_sha1_orientation_and_size(
    orientation: Orientation, tier2: Tier2, tmp_path: Path
) -> None:
    """A flag changes nothing in Immich, and records what identifies the photo's original file."""
    manifest = json.loads((Path(__file__).parent / "corpus.json").read_text(encoding="utf-8"))
    sha256 = {image["key"]: image["sha256"] for image in manifest["images"]}
    plain = next(key for key in sorted(tier2.assets) if key not in tier2.exif_photos)
    turned = sorted(tier2.exif_photos)[0]
    # The driver keeps each corpus file under its SHA-256, and uploads a plain one as it is.
    (uploaded,) = Path(tier2.exif_photos[turned]["upright"]).parent.glob(f"{sha256[plain]}.*")
    with Image.open(uploaded) as image:
        plain_size, plain_orientation = image.size, image.getexif().get(ExifTags.Base.Orientation, 1)
    with Image.open(tier2.exif_photos[turned]["upright"]) as image:
        upright_size = image.size

    for key in (plain, turned):
        orientation.flag(tier2.assets[key])
    of_plain, of_turned = [each["detail"] for each in state.list_decisions(user_state(tmp_path), 0, 10)[0]]

    assert of_plain["sha1"] == hashlib.sha1(uploaded.read_bytes()).hexdigest()
    assert of_plain["exif_orientation"] == plain_orientation
    assert (of_plain["original_width"], of_plain["original_height"]) == plain_size
    # The turned copy is made at upload, so its bytes are not kept, and only its tag and size can be checked.
    assert len(of_turned["sha1"]) == 40
    tag = tier2.exif_photos[turned]["orientation"]
    assert of_turned["exif_orientation"] == tag
    stored_size = upright_size[::-1] if tag >= 5 else upright_size
    assert (of_turned["original_width"], of_turned["original_height"]) == stored_size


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
        ready_at, expired = orientation.ready(state.list_changes(user_state(tmp_path), asset_id, 1)[0], client)
        assert not expired
        return ready_at is not None

    with db.cursor() as cur:
        cur.execute("SELECT id::text FROM asset WHERE width <> height")
        oblong = {str(row[0]) for row in cur.fetchall()}
    asset_id = [each for _, each in sorted(tier2.assets.items()) if each in oblong][TURNS.index(turn)]
    width, height = size()
    unedited = preview(client, asset_id, edited=False)
    unedited_thumbnail = picture(client, asset_id, "thumbnail", edited=False)

    with no_edits_left(client, asset_id):
        orientation.flag(asset_id)
        verified(runs, tmp_path, orientation.apply([(asset_id, turn, edits_fingerprint([]))]))
        edits = [(edit["action"], edit["parameters"]) for edit in client.asset_edits(asset_id)]
        assert edits == [("rotate", {"angle": turn})]
        settled("the redraw of the turned preview", redrawn)
        expected = (width, height) if turn == 180 else (height, width)
        settled(f"the stored size becoming {expected}", lambda: size() == expected)

        edited = preview(client, asset_id, edited=True)
        assert (edited.width > edited.height) == (expected[0] > expected[1])
        errors = turn_errors(unedited, edited)
        best = min(errors, key=errors.__getitem__)
        assert best == turn, f"Immich drew a clockwise turn of {best} for an angle of {turn}: {errors}"
        others = min(error for other, error in errors.items() if other != turn)
        assert errors[turn] * 3 < others, f"the match is too weak to tell the turns apart: {errors}"
        assert turn_errors(unedited, preview(client, asset_id, edited=False))[0] == 0.0
        turned_thumbnail = turn_errors(unedited_thumbnail, picture(client, asset_id, "thumbnail", edited=True))
        assert min(turned_thumbnail, key=turned_thumbnail.__getitem__) == turn, turned_thumbnail
        assert turn_errors(unedited_thumbnail, picture(client, asset_id, "thumbnail", edited=False))[0] == 0.0

        verified(runs, tmp_path, orientation.undo([asset_id]))
        assert client.asset_edits(asset_id) == []
        settled("the redraw of the restored preview", redrawn)
        settled("the stored size being restored", lambda: size() == (width, height))
        restored = turn_errors(unedited, preview(client, asset_id, edited=True))
        assert min(restored, key=restored.__getitem__) == 0, restored


def test_the_rotation_scan_judges_each_admitted_image_from_its_unedited_thumbnail(
    orientation: Orientation,
    runs: RunManager,
    client: ImmichClient,
    db: psycopg.Connection[Any],
    tier2: Tier2,
    tmp_path: Path,
) -> None:
    """The stub model answers the turned photo with a turn too, so only its edit and its fix keep a proposal from it."""

    def thumbnail(asset_id: str, *, edited: bool) -> bytes:
        return client.asset_image(asset_id, "thumbnail", edited=edited).content

    def redrawn() -> bool:
        ready_at, expired = orientation.ready(state.list_changes(user, turned, 1)[0], client)
        assert not expired
        return ready_at is not None

    with db.cursor() as cur:
        cur.execute(
            "SELECT id::text, width <> height FROM asset WHERE \"ownerId\" = %s::uuid AND type = 'IMAGE' "
            "AND visibility = 'timeline' AND \"deletedAt\" IS NULL",
            (tier2.owner_id,),
        )
        oblong = {str(row[0]): bool(row[1]) for row in cur.fetchall()}
    images = set(oblong)
    turned, known = sorted(each for each in images & set(tier2.assets.values()) if oblong[each])[-2:]
    user = user_state(tmp_path)
    with no_edits_left(client, turned):
        orientation.flag(turned)
        verified(runs, tmp_path, orientation.apply([(turned, 90, edits_fingerprint([]))]))
        settled("the redraw of the turned photo", redrawn)
        unedited, edited = thumbnail(turned, edited=False), thumbnail(turned, edited=True)
        assert unedited != edited
        model = StubModel({unedited, thumbnail(known, edited=False)})
        model_file = tmp_path / "model.onnx"
        model_file.write_bytes(b"stub")
        scan = RotationScan(
            user,
            orientation,
            RotationEnvironment(model_file, lambda: ImmichClient(tier2.url, tier2.api_key), lambda _path: model),
            "not configured",
        )

        scan.start()
        scan.join(WAIT_SECONDS)

        document = scan.document()
        assert (document["state"], document["unscored"], document["error"]) == ("finished", 0, None), document
        assert state.judged_ids(user, "rotation", rotation_model.REVISION) == images
        assert unedited in model.seen
        assert edited not in model.seen
        assert [row.asset_id for row in state.suspects(user) if row.source == "rotation"] == [known]
        mark = state.rotation_mark(user)
        assert mark is not None
        assert mark.position == max(position(each) for each in images)

        verified(runs, tmp_path, orientation.undo([turned]))
        assert client.asset_edits(turned) == []
        settled("the redraw of the restored photo", redrawn)


def test_a_drawn_turn_gives_the_photo_a_newer_preview_version_and_the_analysis_takes_it_again(
    orientation: Orientation,
    runs: RunManager,
    client: ImmichClient,
    db: psycopg.Connection[Any],
    tier2: Tier2,
    tmp_path: Path,
) -> None:
    reads = PostgresSuspectReads(tier2.database_url, lambda: tier2.owner_id)
    user = user_state(tmp_path)
    analysis = PhotoAnalysis(
        user,
        AnalysisEnvironment(reads, lambda: ImmichClient(tier2.url, tier2.api_key), lambda: None),
        "not configured",
    )

    def analyzed() -> dict[str, Any]:
        analysis.start()
        analysis.join(WAIT_SECONDS)
        document = analysis.read()
        assert (document["state"], document["skipped"]) == ("finished", 0), document
        return document

    def row(asset_id: str) -> tuple[str, bytes]:
        with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
            found = conn.execute(
                "SELECT preview_version, gray FROM photo_features WHERE asset_id = ?", (asset_id,)
            ).fetchone()
        return str(found[0]), bytes(found[1])

    def version(asset_id: str) -> datetime:
        with reads.open() as session:
            return datetime.fromisoformat(session.preview_versions()[asset_id])

    def redrawn() -> bool:
        ready_at, expired = orientation.ready(state.list_changes(user, turned, 1)[0], client)
        assert not expired
        return ready_at is not None

    with db.cursor() as cur:
        cur.execute(
            "SELECT id::text, width <> height FROM asset WHERE \"ownerId\" = %s::uuid AND type = 'IMAGE' "
            "AND visibility = 'timeline' AND \"deletedAt\" IS NULL AND width > 0 AND height > 0",
            (tier2.owner_id,),
        )
        oblong = {str(each[0]): bool(each[1]) for each in cur.fetchall()}
    turned = sorted(each for each in set(oblong) & set(tier2.assets.values()) if oblong[each])[0]

    first = analyzed()
    assert (first["done"], first["total"]) == (len(oblong), len(oblong))
    stored, gray = row(turned)
    before = version(turned)
    assert datetime.fromisoformat(stored) == before
    with no_edits_left(client, turned):
        orientation.flag(turned)
        verified(runs, tmp_path, orientation.apply([(turned, 90, edits_fingerprint([]))]))
        settled("the redraw of the turned photo", redrawn)
        assert version(turned) > before
        analyzed()
        stored, turned_gray = row(turned)
        assert datetime.fromisoformat(stored) > before
        assert turned_gray != gray

        verified(runs, tmp_path, orientation.undo([turned]))
        settled("the redraw of the restored photo", redrawn)
