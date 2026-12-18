"""The Orientation tab's apply and undo runs, their change journal, and readiness, against the stub."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from stub_immich import KeyRecord, StubAsset, StubImmich, face_queues
from support import run_end
from synthetic_images import render_scene

from immich_people_merge import state
from immich_people_merge.fingerprint import edits_fingerprint
from immich_people_merge.immich_client import ImmichClient, ImmichError
from immich_people_merge.merge import RunManager, RunRefused
from immich_people_merge.orientation import (
    APPLY,
    UNDO,
    AssetFace,
    Orientation,
    RunEnvironment,
    SuspectError,
    current_change,
    detection_running,
    edited_space_faces,
    fix_of,
    turned_edits,
)
from immich_people_merge.orientation import _write as write_edits  # pyright: ignore[reportPrivateUsage]
from immich_people_merge.state import EditChange, NewChange, Proposal
from immich_people_merge.workbench import NotReady

URL = "http://immich-server.example.invalid:2283"
EXTERNAL_URL = "https://photos.example.invalid"
KEY = "orientation-key"
ROTATE_90 = [{"action": "rotate", "parameters": {"angle": 90}}]
CROP = {"action": "crop", "parameters": {"x": 0, "y": 0, "width": 10, "height": 10}}
MIRROR = {"action": "mirror", "parameters": {"axis": "horizontal"}}
FACE = "0f0f0f0f-0f0f-4f0f-8f0f-0f0f0f0f0f0f"
START = datetime(2026, 1, 1, tzinfo=UTC)


def asset_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


A, B, C = asset_id(1), asset_id(2), asset_id(3)


def rotate(angle: int) -> dict[str, Any]:
    return {"action": "rotate", "parameters": {"angle": angle}}


class Clock:
    """A clock the test moves, starting now, since the journal stamps rows with the real time."""

    def __init__(self) -> None:
        self.offset = timedelta()

    def __call__(self) -> datetime:
        return datetime.now(UTC) + self.offset


def make_stub(*ids: str) -> StubImmich:
    stub = StubImmich()
    stub.keys[KEY] = KeyRecord(["all"], admin=False)
    for number, each in enumerate(ids or (A,), start=1):
        stub.assets[each] = StubAsset(size=(400, 300), picture=render_scene(number, 400, 300))
    return stub


class Harness:
    """An `Orientation` with its own run manager over the stub, and the settings each test changes.

    `store` is the face store's `NotReady` while a test says the store is not ready, or None while it is.
    """

    def __init__(self, tmp_path: Path, stub: StubImmich, transport: httpx.BaseTransport | None = None) -> None:
        self.stub = stub
        self.dry_run = False
        self.permissions: list[str] | None = ["all"]
        self.version: str | None = "3.4.2"
        self.allow_untested = False
        self.detection: bool | None = None
        self.after_runs = 0
        self.store: NotReady | None = None
        self.clock = Clock()
        self.config_dir = tmp_path
        self.runs = RunManager(tmp_path, [APPLY, UNDO])
        wire = transport or stub.transport()

        def after_run() -> None:
            self.after_runs += 1

        def require_store() -> None:
            if self.store is not None:
                raise self.store

        environment = RunEnvironment(
            self.runs,
            lambda: self.dry_run,
            lambda: self.permissions,
            lambda: self.version,
            self.allow_untested,
            EXTERNAL_URL,
            lambda: self.detection,
            after_run,
            require_store,
        )
        self.queue = Orientation(
            tmp_path, stub.suspect_reads(), lambda: ImmichClient(URL, KEY, transport=wire), environment, self.clock
        )

    def suspect(self, *ids: str, pair: str | None = None, turn: int | None = None) -> None:
        proposals = [Proposal(each, "import", pair, turn, None if turn is None else 0.5) for each in ids]
        state.add_suspects(self.config_dir, proposals, set(), state.change_mark(self.config_dir))

    def finish(self, document: dict[str, Any]) -> dict[str, Any]:
        """Wait at most five seconds for a run to end and answer its final document."""
        return run_end(lambda: self.runs.get(document["run_id"]), 5)

    def apply(self, asset: str, turn: int = 90, fingerprint: str | None = None) -> dict[str, Any]:
        live = self.stub.assets[asset].edits
        given = edits_fingerprint(live) if fingerprint is None else fingerprint
        return self.finish(self.queue.apply([(asset, turn, given)]))

    def undo(self, asset: str) -> dict[str, Any]:
        return self.finish(self.queue.undo([asset]))

    def changes(self, asset: str) -> list[EditChange]:
        return state.list_changes(self.config_dir, asset, 50)

    def writes(self) -> list[httpx.Request]:
        return [request for request in self.stub.requests if request.method in ("PUT", "DELETE")]


def only(document: dict[str, Any]) -> dict[str, Any]:
    (item,) = document["items"]
    return item


def test_a_turn_adds_a_rotate_edit_or_changes_the_one_there() -> None:
    assert turned_edits([], 90) == ROTATE_90
    assert turned_edits([CROP], 270) == [CROP, rotate(270)]
    assert turned_edits([CROP, rotate(90)], 90) == [CROP, rotate(180)]
    assert turned_edits([rotate(270)], 90) == []
    # One mirror after the rotate reverses the turn's direction, and a mirror before it does not count.
    assert turned_edits([rotate(90), MIRROR], 180) == [rotate(270), MIRROR]
    assert turned_edits([MIRROR, rotate(90)], 180) == [MIRROR, rotate(270)]
    assert turned_edits([rotate(90), MIRROR], 90) == [MIRROR]
    assert turned_edits([rotate(90), MIRROR, {"action": "mirror", "parameters": {"axis": "vertical"}}], 90)[0] == (
        rotate(180)
    )


def change(change_id: int, after: list[dict[str, Any]], outcome: str = "verified", **extra: Any) -> EditChange:
    values: dict[str, Any] = {
        "id": change_id,
        "run_id": 1,
        "created_at": START.isoformat(),
        "asset_id": A,
        "mode": "live",
        "before": [],
        "after": after,
        "baseline_sha256": "x",
        "ready_at": None,
        "face_ids": [],
        "outcome": outcome,
        "detail": None,
        "undo_of": None,
    }
    values.update(extra)
    return EditChange(**values)


def test_the_current_change_and_the_fix_are_the_newest_landed_match() -> None:
    undo = change(3, [], undo_of=2)
    fix = change(2, ROTATE_90)
    sent = change(4, ROTATE_90, outcome="sent")
    older = change(1, ROTATE_90, outcome="unknown")
    newest_first = [sent, undo, fix, older]
    assert current_change(newest_first, ROTATE_90) == fix
    assert current_change(newest_first, []) == undo
    assert fix_of(newest_first, []) is None
    assert fix_of(newest_first, ROTATE_90) == fix
    assert current_change(newest_first, [rotate(180)]) is None


def test_the_edited_space_rule_takes_the_journal_where_there_is_a_current_change() -> None:
    landscape, portrait = AssetFace("f1", 400, 300), AssetFace("f2", 300, 400)
    current = change(1, ROTATE_90, face_ids=["f1"])
    both, original = [landscape, portrait], (400, 300)
    # The asset's size after a quarter turn is portrait, so the size test places f2 in the edited space.
    assert edited_space_faces("3.4.2", ROTATE_90, (300, 400), original, both, None) == ["f2"]
    assert edited_space_faces("3.4.2", ROTATE_90, (300, 400), original, both, current) == ["f2"]
    assert edited_space_faces("3.4.2", ROTATE_90, (300, 400), original, [AssetFace("f3", 400, 300)], current) == ["f3"]
    drawn = AssetFace("f2", 300, 400, manual=True)
    assert edited_space_faces("3.4.2", ROTATE_90, (300, 400), original, [drawn], current) == []
    assert edited_space_faces("3.4.2", ROTATE_90, (300, 400), original, [drawn], None) == ["f2"]
    assert edited_space_faces(None, ROTATE_90, (300, 400), original, [portrait], None) == ["f2"]
    assert edited_space_faces("4.0.0", ROTATE_90, (300, 400), original, [portrait], None) == []
    assert edited_space_faces("3.4.2", [], (300, 400), original, [portrait], None) == []


CROP_SHAPE = {"action": "crop", "parameters": {"x": 100, "y": 50, "width": 200, "height": 100}}


def test_the_edited_space_rule_reads_the_whole_edit_list() -> None:
    """A crop and a rotate leave a portrait asset, and a crop alone moves the edited space too.

    The original size comes from the EXIF read, not from the turn.
    """
    before, after = AssetFace("f1", 400, 300), AssetFace("f2", 100, 200)
    faces, original = [before, after], (400, 300)
    assert edited_space_faces("3.4.2", [CROP_SHAPE, *ROTATE_90], (100, 200), original, faces, None) == ["f2"]
    assert edited_space_faces("3.4.2", [CROP_SHAPE, *ROTATE_90], (100, 200), original, [before], None) == []
    crop_after = AssetFace("f3", 200, 100)
    assert edited_space_faces("3.4.2", [CROP_SHAPE], (200, 100), original, [before, crop_after], None) == ["f3"]
    assert edited_space_faces("4.0.0", [CROP_SHAPE], (200, 100), original, [crop_after], None) == []


class FakeEdits:
    """An edit client whose write and re-read each answer, fail, or drop as a test sets."""

    def __init__(self, write: ImmichError | None, reread: list[dict[str, Any]] | ImmichError) -> None:
        self.write, self.reread = write, reread

    def replace_asset_edits(self, asset_id: str, edits: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self.write is not None:
            raise self.write
        return edits

    def delete_asset_edits(self, asset_id: str) -> None:
        if self.write is not None:
            raise self.write

    def asset_edits(self, asset_id: str) -> list[dict[str, Any]]:
        if isinstance(self.reread, ImmichError):
            raise self.reread
        return self.reread

    def asset_image(self, asset_id: str, size: str, edited: bool = False) -> Any:
        raise NotImplementedError

    def smart_search(self, query: str, size: int, search_filter: dict[str, Any] | None = None) -> list[str]:
        raise NotImplementedError

    def refresh_faces(self, asset_ids: list[str]) -> None:
        raise NotImplementedError

    def close(self) -> None:
        return None


@pytest.mark.parametrize(
    ("write", "reread", "outcome"),
    [
        (None, ROTATE_90, "verified"),
        (ImmichError("Immich answered HTTP 400: panorama", 400), [], "refused"),
        (ImmichError("Immich is unreachable: ReadTimeout"), ROTATE_90, "verified"),
        (ImmichError("Immich is unreachable: ReadTimeout"), [], "not applied"),
        (None, ImmichError("Immich is unreachable: ConnectError"), "unknown"),
        (None, [rotate(180)], "mismatch"),
        (ImmichError("Immich is unreachable: ReadTimeout"), [rotate(180)], "mismatch"),
    ],
)
def test_a_write_is_judged_as_a_settings_write_is(
    write: ImmichError | None, reread: list[dict[str, Any]] | ImmichError, outcome: str
) -> None:
    found, detail = write_edits(FakeEdits(write, reread), A, [], ROTATE_90)
    assert found == outcome
    assert (detail is None) == (outcome == "verified")


def test_a_stub_apply_journals_before_it_sends_and_verifies_by_re_reading(tmp_path: Path) -> None:
    stub = make_stub()
    stub.assets[A].face_sizes = {FACE: (400, 300)}
    seen: list[str | None] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            seen.extend(change.outcome for change in state.list_changes(tmp_path, A, 5))
        return stub.handle(request)

    harness = Harness(tmp_path, stub, httpx.MockTransport(handle))
    harness.suspect(A, turn=180)
    document = harness.apply(A)
    assert document["kind"] == "apply"
    assert document["outcome"] == "completed"
    assert only(document)["outcome"] == "verified"
    assert seen == ["sent"]
    (journaled,) = harness.changes(A)
    assert (journaled.before, journaled.after, journaled.face_ids) == ([], ROTATE_90, [FACE])
    assert journaled.outcome == "verified"
    assert journaled.undo_of is None
    assert journaled.baseline_sha256 is not None
    assert only(document)["change_id"] == journaled.id
    assert stub.assets[A].edits[0]["parameters"] == {"angle": 90}
    # The live apply cleared the suspect's proposal, so no stale turn stays on its card.
    assert state.suspects(tmp_path)[0].proposed_turn is None
    assert harness.after_runs == 1
    assert harness.queue.page(None, "fixed", "any", 10, 0)["suspects"][0]["undo"] == {
        "change_id": journaled.id,
        "refused": None,
    }


def test_an_asset_whose_edits_changed_since_its_card_is_skipped_unsent(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.suspect(A)
    document = harness.apply(A, fingerprint=edits_fingerprint(ROTATE_90))
    assert only(document)["outcome"] == "changed"
    assert document["outcome"] == "partial"
    assert harness.changes(A) == []
    assert harness.writes() == []


def test_an_undo_writes_the_fixs_before_list_back_exactly(tmp_path: Path) -> None:
    stub = make_stub()
    stub.assets[A].edits = [CROP | {"id": "e1"}]
    harness = Harness(tmp_path, stub)
    harness.suspect(A)
    applied = only(harness.apply(A, 270))
    assert stub.assets[A].edits[1]["parameters"] == {"angle": 270}
    undone = harness.undo(A)
    assert undone["kind"] == "undo"
    assert only(undone)["outcome"] == "verified"
    assert [{"action": edit["action"], "parameters": edit["parameters"]} for edit in stub.assets[A].edits] == [CROP]
    newest = harness.changes(A)[0]
    assert newest.undo_of == applied["change_id"]
    assert (newest.before, newest.after) == ([CROP, rotate(270)], [CROP])
    assert harness.queue.page(None, None, "any", 10, 0)["suspects"][0]["status"] == "pending"
    # With no fix left, a second undo is refused.
    assert only(harness.undo(A))["outcome"] == "no fix"


def test_an_undo_that_removes_the_only_edit_sends_a_delete(tmp_path: Path) -> None:
    stub = make_stub()
    harness = Harness(tmp_path, stub)
    harness.suspect(A)
    harness.apply(A)
    harness.undo(A)
    assert [request.method for request in harness.writes()] == ["PUT", "DELETE"]
    assert stub.assets[A].edits == []


def test_an_edit_made_later_in_immich_ends_the_fix_so_there_is_nothing_to_undo(tmp_path: Path) -> None:
    stub = make_stub()
    harness = Harness(tmp_path, stub)
    harness.suspect(A)
    harness.apply(A)
    stub.assets[A].edits = [{"id": "e2", **rotate(180)}]
    assert only(harness.undo(A))["outcome"] == "no fix"


def test_a_dry_run_journals_simulated_and_sends_nothing(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.dry_run = True
    harness.suspect(A, turn=90)
    document = harness.apply(A)
    assert (document["mode"], document["outcome"]) == ("dry_run", "simulated")
    assert document["dry_run_reason"] == "The dry run setting is on."
    assert harness.writes() == []
    (journaled,) = harness.changes(A)
    assert journaled.outcome == "simulated"
    assert state.suspects(tmp_path)[0].proposed_turn == 90
    assert harness.after_runs == 0


def test_a_key_lacking_an_edit_permission_makes_a_dry_run_that_reads_the_database(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.permissions = ["asset.edit.create", "asset.edit.delete", "asset.view"]
    harness.suspect(A)
    document = harness.apply(A)
    assert document["mode"] == "dry_run"
    assert document["dry_run_reason"] == "The API key lacks asset.edit.get."
    assert only(document)["outcome"] == "simulated"
    assert not any(request.url.path.endswith("/edits") for request in harness.stub.requests)


def test_a_live_run_is_refused_before_journaling_on_an_untested_version_or_unread_permissions(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.suspect(A)
    harness.version = "9.0.0"
    with pytest.raises(RunRefused) as untested:
        harness.queue.apply([(A, 90, edits_fingerprint([]))])
    assert untested.value.status == 403
    harness.version, harness.permissions = "3.4.2", None
    with pytest.raises(RunRefused) as unread:
        harness.queue.undo([A])
    assert unread.value.status == 403
    assert state.list_merges(tmp_path, 10, "apply") == []
    # A dry run is still allowed on any version.
    harness.version, harness.dry_run = "9.0.0", True
    assert harness.apply(A)["outcome"] == "simulated"


def test_a_run_is_refused_with_409_while_another_holds_the_slot(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.suspect(A)
    with harness.runs.hold("probe", "probe request", "live"), pytest.raises(RunRefused) as refused:
        harness.queue.apply([(A, 90, edits_fingerprint([]))])
    assert (refused.value.status, refused.value.detail) == (409, "A probe request is active")


@pytest.mark.parametrize("items", [[(A, 90, "f"), (A, 180, "f")], [("nope", 90, "f")]], ids=str)
def test_an_invalid_apply_is_refused_with_422(tmp_path: Path, items: list[tuple[str, int, str]]) -> None:
    with pytest.raises(SuspectError) as refused:
        Harness(tmp_path, make_stub()).queue.apply(items)
    assert refused.value.status == 422


def test_an_asset_outside_the_queue_is_refused_as_not_a_suspect(tmp_path: Path) -> None:
    stub = make_stub(A, B)
    stub.assets[B].kind = "VIDEO"
    harness = Harness(tmp_path, stub)
    harness.suspect(B)
    document = harness.finish(harness.queue.apply([(A, 90, edits_fingerprint([])), (B, 90, edits_fingerprint([]))]))
    assert [item["outcome"] for item in document["items"]] == ["not a suspect", "not a suspect"]
    assert harness.writes() == []


def test_a_failed_read_in_steps_two_to_four_skips_the_asset_with_nothing_journaled(tmp_path: Path) -> None:
    stub = make_stub()
    stub.assets[A].picture = None
    harness = Harness(tmp_path, stub)
    harness.suspect(A)
    item = only(harness.apply(A))
    assert item["outcome"] == "read failed"
    assert item["detail"].startswith("Fetching its edited preview")
    assert harness.changes(A) == []


def test_a_change_not_yet_redrawn_refuses_the_asset_as_pending_redraw_until_it_is_ready(tmp_path: Path) -> None:
    stub = make_stub()
    stub.hold_redraw = True
    harness = Harness(tmp_path, stub)
    harness.suspect(A)
    harness.apply(A)
    assert only(harness.undo(A))["outcome"] == "pending redraw"
    assert only(harness.apply(A))["outcome"] == "pending redraw"
    (journaled,) = harness.changes(A)
    assert journaled.ready_at is None
    stub.redraw(A)
    assert only(harness.undo(A))["outcome"] == "verified"
    first = harness.changes(A)[1]
    assert first.ready_at is not None
    # Readiness never moves back, and once set no check fetches the preview again.
    stub.assets[A].drawn = []
    fetched = len(stub.requests)
    assert harness.queue.ready(first, ImmichClient(URL, KEY, transport=stub.transport())) == (first.ready_at, False)
    assert len(stub.requests) == fetched
    assert state.set_ready(tmp_path, first.id) == (first.ready_at, False)


def test_a_redraw_not_seen_in_24_hours_expires_and_lifts_pending_redraw(tmp_path: Path) -> None:
    stub = make_stub()
    stub.hold_redraw = True
    harness = Harness(tmp_path, stub)
    harness.suspect(A)
    harness.apply(A)
    assert harness.queue.needs_revalidation(A)
    harness.clock.offset = timedelta(hours=25)
    assert not harness.queue.needs_revalidation(A)
    (journaled,) = harness.changes(A)
    assert journaled.ready_at is not None
    assert journaled.redraw_expired
    assert only(harness.undo(A))["outcome"] == "verified"


def test_the_proxy_revalidates_until_the_redraw_and_for_a_day_after(tmp_path: Path) -> None:
    stub = make_stub(A, B)
    stub.hold_redraw = True
    harness = Harness(tmp_path, stub)
    harness.suspect(A)
    assert not harness.queue.needs_revalidation(A)
    harness.apply(A)
    assert harness.queue.needs_revalidation(A)
    assert not harness.queue.needs_revalidation(B)
    stub.redraw(A)
    assert harness.queue.needs_revalidation(A)
    harness.clock.offset = timedelta(days=1, minutes=1)
    assert not harness.queue.needs_revalidation(A)
    # A read that fails answers no-cache, the side that never keeps a stale preview.
    stub.reads_fail = "the database is down"
    assert harness.queue.needs_revalidation(A)
    # A change still being written may already be in Immich, before its answer and before any redraw.
    stub.reads_fail = None
    state.journal_change(tmp_path, NewChange(None, B, "live", [], ROTATE_90, "x", [], "sent"), clear_proposal=False)
    assert harness.queue.needs_revalidation(B)


def test_partner_fixed_refuses_an_apply_never_an_undo_and_unpair_frees_the_partner(tmp_path: Path) -> None:
    stub = make_stub(A, B)
    harness = Harness(tmp_path, stub)
    harness.suspect(A, pair=B)
    harness.suspect(B, pair=A)
    document = harness.finish(harness.queue.apply([(A, 90, edits_fingerprint([])), (B, 270, edits_fingerprint([]))]))
    assert [item["outcome"] for item in document["items"]] == ["verified", "partner fixed"]
    # Unpairing is the way out where both copies are wrong: the partner is then an ordinary suspect.
    assert harness.queue.unpair([B]) == {"changed": [B], "skipped": []}
    assert harness.queue.unpair([B]) == {"changed": [], "skipped": [B]}
    assert {row.pair_asset_id for row in state.suspects(tmp_path)} == {None}
    assert only(harness.apply(B, 270))["outcome"] == "verified"
    state.add_suspects(
        tmp_path, [Proposal(B, "duplicates", A), Proposal(A, "duplicates", B)], set(), state.change_mark(tmp_path)
    )
    assert only(harness.undo(A))["outcome"] == "verified"
    # Both copies of one pair named in one request each had a link, so neither is skipped.
    assert harness.queue.unpair([A, B]) == {"changed": [A, B], "skipped": []}


def test_a_face_detected_on_an_edited_photo_refuses_its_change_below_4_0(tmp_path: Path) -> None:
    stub = make_stub()
    stub.assets[A].edits = [{"id": "e1", **rotate(90)}]
    stub.assets[A].size = (300, 400)
    stub.assets[A].face_sizes = {FACE: (300, 400)}
    harness = Harness(tmp_path, stub)
    harness.suspect(A)
    item = only(harness.apply(A))
    assert item["outcome"] == "edited-space faces"
    assert FACE in item["detail"]
    assert f"{EXTERNAL_URL}/photos/{A}" in item["detail"]
    # A dry run is allowed on a version it cannot read, and takes that version as below 4.0.0, the side that refuses.
    harness.version, harness.dry_run = None, True
    assert only(harness.apply(A))["outcome"] == "edited-space faces"
    harness.version, harness.dry_run = "4.0.0", False
    assert only(harness.apply(A))["outcome"] == "verified"


def test_a_face_detected_after_a_fix_refuses_its_undo_below_4_0_and_the_card_says_so(tmp_path: Path) -> None:
    stub = make_stub()
    harness = Harness(tmp_path, stub)
    harness.suspect(A)
    harness.apply(A)
    stub.assets[A].face_sizes = {FACE: (300, 400)}
    offer = harness.queue.page(None, "fixed", "any", 10, 0)["suspects"][0]["undo"]
    assert FACE in offer["refused"]
    assert "stored on the edited photo" in offer["refused"]
    assert "Immich detected" not in offer["refused"]
    assert f"{EXTERNAL_URL}/photos/{A}" in offer["refused"]
    assert only(harness.undo(A))["outcome"] == "edited-space faces"


def journal_request(config_dir: Path, asset: str, outcome: str, created: datetime) -> None:
    with closing(state.open_state(config_dir)) as conn, conn:
        conn.execute(
            "INSERT INTO immich_job_requests (created_at, name, asset_ids_json, mode, outcome) "
            "VALUES (?, 'refresh-faces', ?, 'live', ?)",
            (created.isoformat(timespec="seconds"), f'["{asset}"]', outcome),
        )


@pytest.mark.parametrize(
    ("running", "outcome", "hours", "expected"),
    [
        (None, "sent", 0, "detection pending"),
        (None, "sent", 2, "verified"),
        (True, "unknown", 2, "detection pending"),
        (False, "pending", 0, "verified"),
        (None, "refused", 0, "verified"),
    ],
)
def test_an_open_detection_request_refuses_the_asset_as_detection_pending(
    tmp_path: Path, running: bool | None, outcome: str, hours: int, expected: str
) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.suspect(A)
    harness.detection = running
    journal_request(tmp_path, A, outcome, datetime.now(UTC))
    harness.clock.offset = timedelta(hours=hours)
    assert only(harness.apply(A))["outcome"] == expected


def test_the_startup_sweep_marks_a_sent_change_interrupted(tmp_path: Path) -> None:
    journal_id, _ = state.start_merge(
        tmp_path,
        None,
        {"items": []},
        "live",
        {
            "items": [
                {"asset_id": A, "outcome": "sent"},
                {"asset_id": B, "outcome": None},
                {"asset_id": C, "outcome": None},
            ]
        },
        "apply",
    )
    change_id = state.journal_change(
        tmp_path, NewChange(journal_id, A, "live", [], ROTATE_90, "x", [], "sent"), clear_proposal=True
    )
    # The results are saved only now and then, so B's change landed after the last save and only the journal has it.
    verified = state.journal_change(
        tmp_path, NewChange(journal_id, B, "live", [], ROTATE_90, "x", [], "verified"), clear_proposal=True
    )
    RunManager(tmp_path, [APPLY, UNDO])
    assert state.list_changes(tmp_path, A, 1)[0].outcome == "interrupted"
    document = RunManager(tmp_path, [APPLY, UNDO]).get(str(journal_id))
    assert document is not None
    assert document["outcome"] == "interrupted"
    assert [item["outcome"] for item in document["items"]] == ["interrupted", "verified", "not attempted"]
    assert [item.get("change_id") for item in document["items"]] == [change_id, verified, None]
    # An interrupted change has landed, so a write that may have reached Immich is still tracked.
    assert state.asset_changes(tmp_path, [A])[A][0].id == change_id


def test_the_changes_listing_names_the_assets_fix(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.suspect(A)
    harness.apply(A)
    harness.undo(A)
    harness.apply(A)
    listed = harness.queue.changes(A, 10)
    assert [entry["is_fix"] for entry in listed] == [True, False, False]
    assert [entry["undo_of"] is not None for entry in listed] == [False, True, False]
    with pytest.raises(SuspectError):
        harness.queue.changes("nope", 10)


def test_a_stop_leaves_the_rest_not_attempted(tmp_path: Path) -> None:
    stub = make_stub(A, B)
    runs: list[RunManager] = []

    def stopping(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            current = runs[0].current()
            assert current is not None
            runs[0].stop(current["run_id"])
        return stub.handle(request)

    harness = Harness(tmp_path, stub, httpx.MockTransport(stopping))
    runs.append(harness.runs)
    harness.suspect(A, B)
    document = harness.finish(harness.queue.apply([(A, 90, edits_fingerprint([])), (B, 90, edits_fingerprint([]))]))
    assert document["outcome"] == "stopped"
    assert [item["outcome"] for item in document["items"]] == ["verified", "not attempted"]


def test_a_failure_mid_write_records_the_sent_change_as_unknown(tmp_path: Path) -> None:
    stub = make_stub(A, B)

    def crash(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            raise RuntimeError("the transport broke")
        return stub.handle(request)

    harness = Harness(tmp_path, stub, httpx.MockTransport(crash))
    harness.suspect(A, B)
    document = harness.finish(harness.queue.apply([(A, 90, edits_fingerprint([])), (B, 90, edits_fingerprint([]))]))
    assert document["outcome"] == "failed"
    assert [item["outcome"] for item in document["items"]] == ["unknown", "not attempted"]
    (journaled,) = harness.changes(A)
    assert journaled.outcome == "unknown"
    assert "the transport broke" in (journaled.detail or "")


def test_a_dry_run_whose_permissions_cannot_be_read_still_runs_from_the_database(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.dry_run = True

    def unread() -> list[str] | None:
        raise RunRefused(502, "Reading the API key's permissions: unreachable")

    harness.queue = Orientation(
        tmp_path,
        harness.stub.suspect_reads(),
        lambda: ImmichClient(URL, KEY, transport=harness.stub.transport()),
        RunEnvironment(harness.runs, lambda: True, unread, lambda: "3.4.2", False),
    )
    harness.suspect(A)
    assert only(harness.apply(A))["outcome"] == "simulated"
    assert not any(request.url.path.endswith("/edits") for request in harness.stub.requests)


def test_without_a_run_environment_a_run_is_refused_with_503(tmp_path: Path) -> None:
    stub = make_stub()
    queue = Orientation(tmp_path, stub.suspect_reads(), lambda: ImmichClient(URL, KEY, transport=stub.transport()))
    with pytest.raises(SuspectError) as refused:
        queue.undo([A])
    assert refused.value.status == 503


def test_the_queue_status_shows_detection_running_while_any_is_active_or_waiting() -> None:
    assert detection_running(face_queues(detection_active=1))
    assert not detection_running(face_queues(recognition_waiting=4))
    assert detection_running([{"name": "faceDetection", "statistics": {"waiting": 2}}])
    assert not detection_running([{"name": "faceDetection", "statistics": None}])
