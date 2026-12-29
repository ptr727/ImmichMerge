"""The Orientation tab's apply and undo runs, their change journal, and readiness, against the stub."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from stub_immich import KeyRecord, StubAsset, StubImmich, face_queues
from support import run_end, user_state
from synthetic_images import render_scene

from immich_merge import state
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.immich_client import ImmichClient, ImmichError
from immich_merge.merge import RunManager, RunRefused
from immich_merge.orientation import (
    APPLY,
    UNDO,
    Orientation,
    ReadFailedError,
    RunEnvironment,
    SuspectError,
    current_change,
    detection_running,
    fix_of,
    turned_edits,
)
from immich_merge.orientation import _write as write_edits  # pyright: ignore[reportPrivateUsage]
from immich_merge.state import EditChange, NewChange, Proposal
from immich_merge.workbench import NotReady

URL = "http://immich-server.example.invalid:2283"
KEY = "orientation-key"
ROTATE_90 = [{"action": "rotate", "parameters": {"angle": 90}}]
CROP = {"action": "crop", "parameters": {"x": 0, "y": 0, "width": 10, "height": 10}}
MIRROR = {"action": "mirror", "parameters": {"axis": "horizontal"}}
FACE = "0f0f0f0f-0f0f-4f0f-8f0f-0f0f0f0f0f0f"
START = datetime(2026, 1, 1, tzinfo=UTC)


def asset_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


A, B, C, D, E = (asset_id(n) for n in range(1, 6))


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
        self.version: str | None = "4.0.0"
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
            lambda: self.detection,
            after_run,
            require_store,
        )
        self.queue = Orientation(
            user_state(tmp_path),
            stub.suspect_reads(),
            lambda: ImmichClient(URL, KEY, transport=wire),
            environment,
            self.clock,
        )

    def suspect(self, *ids: str, pair: str | None = None, turn: int | None = None) -> None:
        proposals = [Proposal(each, "import", pair, turn, None if turn is None else 0.5) for each in ids]
        state.add_suspects(
            user_state(self.config_dir), proposals, set(), state.change_mark(user_state(self.config_dir))
        )

    def finish(self, document: dict[str, Any]) -> dict[str, Any]:
        """Wait at most five seconds for a run to end and answer its final document."""
        return run_end(lambda: self.runs.get(user_state(self.config_dir), document["run_id"]), 5)

    def apply(self, asset: str, turn: int = 90, fingerprint: str | None = None) -> dict[str, Any]:
        live = self.stub.assets[asset].edits
        given = edits_fingerprint(live) if fingerprint is None else fingerprint
        return self.finish(self.queue.apply([(asset, turn, given)]))

    def undo(self, asset: str) -> dict[str, Any]:
        return self.finish(self.queue.undo([asset]))

    def changes(self, asset: str) -> list[EditChange]:
        return state.list_changes(user_state(self.config_dir), asset, 50)

    def writes(self) -> list[httpx.Request]:
        return [request for request in self.stub.requests if request.method in ("PUT", "DELETE")]


def only(document: dict[str, Any]) -> dict[str, Any]:
    items: list[dict[str, Any]] = document["items"]
    (item,) = items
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
        (ImmichError("Immich answered HTTP 499: closed", 499), ROTATE_90, "refused"),
        (ImmichError("Immich answered HTTP 500: error", 500), ROTATE_90, "verified"),
        (ImmichError("Immich answered HTTP 502: error", 502), [], "not applied"),
        (ImmichError("Immich answered HTTP 504: error", 504), [rotate(180)], "mismatch"),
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


def test_an_apply_and_undo_that_land_behind_a_5xx_are_verified(tmp_path: Path) -> None:
    stub = make_stub()

    def handle(request: httpx.Request) -> httpx.Response:
        response = stub.handle(request)
        return httpx.Response(500, json={"message": "error"}) if request.method in ("PUT", "DELETE") else response

    harness = Harness(tmp_path, stub, httpx.MockTransport(handle))
    harness.suspect(A, turn=180)
    assert only(harness.apply(A))["outcome"] == "verified"
    assert only(harness.undo(A))["outcome"] == "verified"
    assert stub.assets[A].edits == []
    assert [change.outcome for change in harness.changes(A)] == ["verified", "verified"]


@pytest.mark.parametrize("action", ["apply", "undo"])
def test_an_edit_write_answered_with_a_5xx_that_never_landed_is_not_applied(tmp_path: Path, action: str) -> None:
    stub = make_stub()
    failing = False

    def handle(request: httpx.Request) -> httpx.Response:
        if failing and request.method in ("PUT", "DELETE"):
            return httpx.Response(500, json={"message": "error"})
        return stub.handle(request)

    harness = Harness(tmp_path, stub, httpx.MockTransport(handle))
    harness.suspect(A, turn=180)
    if action == "undo":
        harness.apply(A)
    failing = True
    item = only(harness.apply(A) if action == "apply" else harness.undo(A))
    assert item["outcome"] == "not applied"


def test_a_stub_apply_journals_before_it_sends_and_verifies_by_re_reading(tmp_path: Path) -> None:
    stub = make_stub()
    stub.assets[A].face_ids = {FACE}
    seen: list[str | None] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            seen.extend(change.outcome for change in state.list_changes(user_state(tmp_path), A, 5))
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
    assert state.suspects(user_state(tmp_path))[0].proposed_turn is None
    assert harness.after_runs == 1
    assert harness.queue.page(None, "fixed", "any", 10, 0)["suspects"][0]["undo"] == {"change_id": journaled.id}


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
    assert state.suspects(user_state(tmp_path))[0].proposed_turn == 90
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
    harness.version, harness.permissions = "4.0.0", None
    with pytest.raises(RunRefused) as unread:
        harness.queue.undo([A])
    assert unread.value.status == 403
    assert state.list_merges(user_state(tmp_path), 10, "apply") == []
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
    assert state.set_ready(user_state(tmp_path), first.id) == (first.ready_at, False)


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
    state.journal_change(
        user_state(tmp_path), NewChange(None, B, "live", [], ROTATE_90, "x", [], "sent"), clear_proposal=False
    )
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
    assert {row.pair_asset_id for row in state.suspects(user_state(tmp_path))} == {None}
    assert only(harness.apply(B, 270))["outcome"] == "verified"
    state.add_suspects(
        user_state(tmp_path),
        [Proposal(B, "duplicates", A), Proposal(A, "duplicates", B)],
        set(),
        state.change_mark(user_state(tmp_path)),
    )
    assert only(harness.undo(A))["outcome"] == "verified"
    # Both copies of one pair named in one request each had a link, so neither is skipped.
    assert harness.queue.unpair([A, B]) == {"changed": [A, B], "skipped": []}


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
        user_state(tmp_path),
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
        user_state(tmp_path), NewChange(journal_id, A, "live", [], ROTATE_90, "x", [], "sent"), clear_proposal=True
    )
    # The results are saved only now and then, so B's change landed after the last save and only the journal has it.
    verified = state.journal_change(
        user_state(tmp_path), NewChange(journal_id, B, "live", [], ROTATE_90, "x", [], "verified"), clear_proposal=True
    )
    RunManager(tmp_path, [APPLY, UNDO])
    assert state.list_changes(user_state(tmp_path), A, 1)[0].outcome == "interrupted"
    document = RunManager(tmp_path, [APPLY, UNDO]).get(user_state(tmp_path), str(journal_id))
    assert document is not None
    assert document["outcome"] == "interrupted"
    assert [item["outcome"] for item in document["items"]] == ["interrupted", "verified", "not attempted"]
    assert [item.get("change_id") for item in document["items"]] == [change_id, verified, None]
    # An interrupted change has landed, so a write that may have reached Immich is still tracked.
    assert state.asset_changes(user_state(tmp_path), [A])[A][0].id == change_id


def accept(harness: Harness, *turns: tuple[str, int]) -> list[tuple[str, int, str]]:
    """Accept each turn against its photo's live edits, and answer the items that apply them."""
    items = [(asset, turn, edits_fingerprint(harness.stub.assets[asset].edits)) for asset, turn in turns]
    for item in items:
        harness.queue.accept(*item)
    return items


def held(harness: Harness) -> list[tuple[str, int]]:
    return [(each["suspect"]["asset_id"], each["turn"]) for each in harness.queue.turns()["turns"]]


def test_a_read_drops_a_turn_whose_suspect_or_edits_moved_on_and_keeps_the_rest_in_order(tmp_path: Path) -> None:
    stub = make_stub(A, B, C, D, E)
    harness = Harness(tmp_path, stub)
    harness.suspect(A, B, C, D, E)
    accept(harness, (E, 180), (A, 90), (B, 90), (C, 90), (D, 270))
    harness.queue.dismiss([A])
    stub.assets[B].edits = [*ROTATE_90]
    del stub.assets[C]
    assert held(harness) == [(E, 180), (D, 270)]
    stub.assets[B].edits = []
    harness.queue.restore([A])
    assert held(harness) == [(E, 180), (D, 270)]


def test_a_partner_fixed_copy_loses_its_turn(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub(A, B))
    harness.suspect(A, pair=B)
    harness.suspect(B, pair=A)
    items = accept(harness, (A, 90), (B, 270))
    document = harness.finish(harness.queue.apply(items, accepted_only=True))
    assert [item["outcome"] for item in document["items"]] == ["verified", "partner fixed"]
    assert held(harness) == []


def test_a_failed_read_drops_no_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.suspect(A)
    accept(harness, (A, 90))
    with monkeypatch.context() as patch:

        def fail(*_args: object) -> None:
            raise ReadFailedError("the database is away")

        patch.setattr(harness.queue, "_shown", fail)
        with pytest.raises(ReadFailedError):
            harness.queue.turns()
    assert held(harness) == [(A, 90)]


def test_a_read_that_admits_none_of_the_photos_keeps_every_turn_and_shows_and_applies_none(tmp_path: Path) -> None:
    stub = make_stub(A, B, C)
    harness = Harness(tmp_path, stub)
    harness.suspect(A, B, C)
    items = accept(harness, (B, 270))
    harness.queue.accept_bulk([(A, 90, edits_fingerprint([]))])
    away = {asset: stub.assets.pop(asset) for asset in (A, B)}
    assert held(harness) == []
    assert harness.queue.accept_bulk([]) == {"turns": []}
    document = harness.finish(harness.queue.apply(items, accepted_only=True))
    assert [item["outcome"] for item in document["items"]] == ["not a suspect"]
    assert harness.writes() == []
    stub.assets.update(away)
    assert held(harness) == [(B, 270), (A, 90)]
    # With one of them admitted the read tells the photos apart, so the other's turn is dropped.
    del stub.assets[A]
    assert held(harness) == [(B, 270)]
    stub.assets.update(away)
    assert held(harness) == [(B, 270)]


class Interrupting(httpx.BaseTransport):
    """The stub's transport, which runs `act` once, just after it answers the first request `when` matches."""

    def __init__(self, stub: StubImmich, when: Callable[[httpx.Request], bool], act: Callable[[], object]) -> None:
        self.stub, self.when, self.act = stub, when, act
        self.fired = False

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        answer = self.stub.handle(request)
        if not self.fired and self.when(request):
            self.fired = True
            self.act()
        return answer


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_run_skips_each_turn_taken_back_changed_or_dismissed_while_it_goes(tmp_path: Path, dry_run: bool) -> None:
    stub = make_stub(A, B, C, D, E)
    harnesses: list[Harness] = []

    def act() -> None:
        queue = harnesses[0].queue
        queue.remove_turns([B])
        queue.accept(C, 180, edits_fingerprint([]))
        queue.dismiss([D])

    def previews_a(request: httpx.Request) -> bool:
        return A in request.url.path and request.url.path.endswith("/thumbnail")

    harness = Harness(tmp_path, stub, Interrupting(stub, previews_a, act))
    harnesses.append(harness)
    harness.dry_run = dry_run
    harness.suspect(A, B, C, D, E)
    items = accept(harness, *((each, 90) for each in (A, B, C, D, E)))
    document = harness.finish(harness.queue.apply(items, accepted_only=True))
    done = "simulated" if dry_run else "verified"
    assert [item["outcome"] for item in document["items"]] == [done, "taken back", "taken back", "taken back", done]
    assert document["outcome"] == ("simulated" if dry_run else "completed")
    assert "while the run was going, so nothing was sent" in document["items"][1]["detail"]
    assert [asset for asset in (B, C, D) if harness.changes(asset)] == []
    assert [asset for asset in (B, C, D) if stub.assets[asset].edits] == []
    assert held(harness) == ([(A, 90), (E, 90), (C, 180)] if dry_run else [(C, 180)])


@pytest.mark.parametrize(("dry_run", "ended"), [(False, "completed"), (True, "simulated")])
def test_a_run_whose_every_turn_is_taken_back_sends_nothing_and_is_no_failure(
    tmp_path: Path, dry_run: bool, ended: str
) -> None:
    stub = make_stub(A, B)
    harnesses: list[Harness] = []
    transport = Interrupting(
        stub, lambda request: request.url.path.endswith("/thumbnail"), lambda: harnesses[0].queue.remove_turns([A, B])
    )
    harness = Harness(tmp_path, stub, transport)
    harnesses.append(harness)
    harness.dry_run = dry_run
    harness.suspect(A, B)
    document = harness.finish(harness.queue.apply(accept(harness, (A, 90), (B, 90)), accepted_only=True))
    # The first is taken back while its own photo is checked, and the second before the run reaches it.
    assert [item["outcome"] for item in document["items"]] == ["taken back", "taken back"]
    assert (document["outcome"], document["done"], document["error"]) == (ended, 2, None)
    assert (harness.writes(), harness.changes(A), harness.changes(B)) == ([], [], [])


def test_a_photo_that_moved_on_is_named_for_that_though_a_read_dropped_its_turn(tmp_path: Path) -> None:
    stub = make_stub(A, B)
    harnesses: list[Harness] = []

    def act() -> None:
        stub.assets[B].edits = [{"id": "e1", **rotate(90)}]
        assert held(harnesses[0]) == [(A, 90)]

    harness = Harness(tmp_path, stub, Interrupting(stub, lambda request: "/thumbnail" in request.url.path, act))
    harnesses.append(harness)
    harness.suspect(A, B)
    document = harness.finish(harness.queue.apply(accept(harness, (A, 90), (B, 90)), accepted_only=True))
    assert [item["outcome"] for item in document["items"]] == ["verified", "changed"]


def test_a_dry_run_keeps_every_turn_and_a_live_run_spends_only_what_landed(tmp_path: Path) -> None:
    stub = make_stub(A, B, C)

    def refusing(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and B in request.url.path:
            return httpx.Response(400, json={"message": "no"})
        return stub.handle(request)

    harness = Harness(tmp_path, stub, httpx.MockTransport(refusing))
    harness.suspect(A, B, C)
    items = accept(harness, (A, 90), (B, 90), (C, 180))
    harness.dry_run = True
    assert harness.finish(harness.queue.apply(items, accepted_only=True))["outcome"] == "simulated"
    assert held(harness) == [(A, 90), (B, 90), (C, 180)]
    harness.dry_run = False
    document = harness.finish(harness.queue.apply(items[:2], accepted_only=True))
    assert [item["outcome"] for item in document["items"]] == ["verified", "refused"]
    assert held(harness) == [(B, 90), (C, 180)]
    with pytest.raises(SuspectError, match="No longer accepted: 1 of 2"):
        harness.queue.apply(items[:2], accepted_only=True)


def test_an_undo_spends_no_turn(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub(A, B))
    harness.suspect(A, B)
    items = accept(harness, (A, 90), (B, 90))
    harness.finish(harness.queue.apply(items[:1], accepted_only=True))
    harness.undo(A)
    assert held(harness) == [(B, 90)]


def test_a_bulk_accept_passes_over_the_users_own_turn_and_a_photo_whose_edits_moved_on(tmp_path: Path) -> None:
    stub = make_stub(A, B, C)
    harness = Harness(tmp_path, stub)
    harness.suspect(A, B, C)
    accept(harness, (A, 270))
    items = [(each, 90, edits_fingerprint([])) for each in (A, B, C)]
    stub.assets[C].edits = [*ROTATE_90]
    answer = harness.queue.accept_bulk(items)
    assert [(each["suspect"]["asset_id"], each["turn"], each["bulk"]) for each in answer["turns"]] == [
        (A, 270, False),
        (B, 90, True),
    ]


def test_the_startup_sweep_spends_the_turn_of_an_interrupted_apply(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub(A, B))
    harness.suspect(A, B)
    items = [
        {"asset_id": asset, "turn": turn, "edits_fingerprint": fingerprint, "outcome": None}
        for asset, turn, fingerprint in accept(harness, (A, 90), (B, 90))
    ]
    journal_id, _ = state.start_merge(user_state(tmp_path), None, {"items": items}, "live", {"items": items}, "apply")
    change = NewChange(journal_id, A, "live", [], ROTATE_90, "x", [], "sent")
    state.journal_change(user_state(tmp_path), change, clear_proposal=True)
    RunManager(tmp_path, [APPLY, UNDO])
    assert [turn.asset_id for turn in state.accepted_turns(user_state(tmp_path))] == [B]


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
            runs[0].stop(user_state(tmp_path), current["run_id"])
        return stub.handle(request)

    harness = Harness(tmp_path, stub, httpx.MockTransport(stopping))
    runs.append(harness.runs)
    harness.suspect(A, B)
    document = harness.finish(harness.queue.apply(accept(harness, (A, 90), (B, 90)), accepted_only=True))
    assert document["outcome"] == "stopped"
    assert [item["outcome"] for item in document["items"]] == ["verified", "not attempted"]
    assert held(harness) == [(B, 90)]


def test_a_failure_mid_write_records_the_sent_change_as_unknown(tmp_path: Path) -> None:
    stub = make_stub(A, B)

    def crash(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            raise RuntimeError("the transport broke")
        return stub.handle(request)

    harness = Harness(tmp_path, stub, httpx.MockTransport(crash))
    harness.suspect(A, B)
    document = harness.finish(harness.queue.apply(accept(harness, (A, 90), (B, 90)), accepted_only=True))
    assert document["outcome"] == "failed"
    assert [item["outcome"] for item in document["items"]] == ["unknown", "not attempted"]
    assert held(harness) == [(B, 90)]
    (journaled,) = harness.changes(A)
    assert journaled.outcome == "unknown"
    assert "the transport broke" in (journaled.detail or "")


def test_a_dry_run_whose_permissions_cannot_be_read_still_runs_from_the_database(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.dry_run = True

    def unread() -> list[str] | None:
        raise RunRefused(502, "Reading the API key's permissions: unreachable")

    harness.queue = Orientation(
        user_state(tmp_path),
        harness.stub.suspect_reads(),
        lambda: ImmichClient(URL, KEY, transport=harness.stub.transport()),
        RunEnvironment(harness.runs, lambda: True, unread, lambda: "4.0.0", False),
    )
    harness.suspect(A)
    assert only(harness.apply(A))["outcome"] == "simulated"
    assert not any(request.url.path.endswith("/edits") for request in harness.stub.requests)


def test_without_a_run_environment_a_run_is_refused_with_503(tmp_path: Path) -> None:
    stub = make_stub()
    queue = Orientation(
        user_state(tmp_path), stub.suspect_reads(), lambda: ImmichClient(URL, KEY, transport=stub.transport())
    )
    with pytest.raises(SuspectError) as refused:
        queue.undo([A])
    assert refused.value.status == 503


def test_the_queue_status_shows_detection_running_while_any_is_active_or_waiting() -> None:
    assert detection_running(face_queues(detection_active=1))
    assert not detection_running(face_queues(recognition_waiting=4))
    assert detection_running([{"name": "faceDetection", "statistics": {"waiting": 2}}])
    assert not detection_running([{"name": "faceDetection", "statistics": None}])


def records(harness: Harness, after: int = 0) -> list[dict[str, Any]]:
    return state.list_decisions(user_state(harness.config_dir), after, 1000)[0]


def actions(harness: Harness, after: int = 0) -> list[tuple[str, str, str | None, bool | None, str | None]]:
    """Each record's action, asset, client, bulk, and mode, in the order they were added."""
    return [
        (each["action"], each["detail"]["asset_id"], each["client"], each["bulk"], each["mode"])
        for each in records(harness, after)
    ]


def test_each_answer_is_recorded_once_with_the_photo_and_what_was_proposed(tmp_path: Path) -> None:
    stub = make_stub(A)
    stub.assets[A].sha1 = "ab" * 20
    stub.assets[A].exif_orientation = "6"
    stub.assets[A].original_size = (300, 400)
    harness = Harness(tmp_path, stub)
    state.add_suspects(
        user_state(tmp_path),
        [Proposal(A, "import", None, 270, 0.75, "seen", {"name": "made"})],
        set(),
        state.change_mark(user_state(tmp_path)),
    )
    harness.queue.accept(A, 90, edits_fingerprint([]), "page")
    harness.queue.accept(A, 90, edits_fingerprint([]), "page")
    harness.queue.remove_turns([A], "replay")
    harness.queue.remove_turns([A])
    harness.queue.dismiss([A], "unclear", "page")
    harness.queue.dismiss([A], "upright", "page")
    harness.queue.restore([A])
    assert actions(harness) == [
        ("accept", A, "page", False, None),
        ("take_back", A, "replay", False, None),
        ("dismiss", A, "page", False, None),
        ("restore", A, "script", False, None),
    ]
    accepted, taken_back, dismissed, restored = records(harness)
    photo = {
        "asset_id": A,
        "sha1": "ab" * 20,
        "exif_orientation": 6,
        "original_width": 300,
        "original_height": 400,
    }
    shown: dict[str, Any] = {
        "edits": [],
        "edits_fingerprint": edits_fingerprint([]),
        "proposed": {
            "source": "import",
            "turn": 270,
            "confidence": 0.75,
            "edits_fingerprint": "seen",
            "detector": {"name": "made"},
        },
        "opinions": [],
    }
    assert accepted["detail"] == {**photo, "turn": 90, **shown}
    assert dismissed["detail"] == {**photo, "answer": "unclear", **shown}
    assert taken_back["detail"] == {"asset_id": A, "turn": 90}
    assert restored["detail"] == {"asset_id": A}
    assert {each["kind"] for each in records(harness)} == {"turn"}
    assert all(each["run_id"] is None and each["app_version"] and each["decided_at"] for each in records(harness))


def test_a_flag_records_the_proposal_it_replaces_and_a_standing_flag_records_nothing(tmp_path: Path) -> None:
    stub = make_stub(A, B)
    harness = Harness(tmp_path, stub)
    harness.suspect(B, turn=180)
    harness.queue.flag(A, "page")
    harness.queue.flag(A, "page")
    harness.queue.flag(B)
    assert actions(harness) == [("flag", A, "page", False, None), ("flag", B, "script", False, None)]
    new, over = records(harness)
    assert new["detail"]["proposed"] is None
    assert over["detail"]["proposed"]["turn"] == 180
    assert {row.proposed_turn for row in state.suspects(user_state(tmp_path))} == {None}
    harness.queue.dismiss([A])
    harness.queue.flag(A)
    assert [each["action"] for each in records(harness)][-2:] == ["dismiss", "flag"]


def test_a_bulk_accept_records_what_it_adds_and_what_it_drops(tmp_path: Path) -> None:
    stub = make_stub(A, B, C)
    harness = Harness(tmp_path, stub)
    harness.suspect(A, B, C, turn=90)
    unedited = edits_fingerprint([])
    harness.queue.accept(C, 90, unedited)
    harness.queue.accept_bulk([(A, 90, unedited), (B, 90, unedited), (C, 180, unedited)], "page")
    first = records(harness)[-1]["id"]
    assert actions(harness)[1:] == [("accept", A, "page", True, None), ("accept", B, "page", True, None)]
    harness.queue.accept_bulk([(A, 90, unedited), (B, 90, unedited)])
    assert records(harness, first) == []
    harness.queue.accept_bulk([(A, 180, unedited)])
    assert actions(harness, first) == [
        ("take_back", A, "script", True, None),
        ("take_back", B, "script", True, None),
        ("accept", A, "script", True, None),
    ]
    later = records(harness)[-1]["id"]
    harness.queue.accept(A, 180, unedited, "page")
    assert actions(harness, later) == [("accept", A, "page", False, None)]


def test_a_refused_accept_or_an_unreadable_database_records_nothing(tmp_path: Path) -> None:
    stub = make_stub()
    harness = Harness(tmp_path, stub)
    harness.suspect(A)
    with pytest.raises(SuspectError):
        harness.queue.accept(A, 90, "stale")
    stub.reads_fail = "the database is down"
    decisions: tuple[Callable[[], object], ...] = (
        lambda: harness.queue.accept(A, 90, edits_fingerprint([])),
        lambda: harness.queue.dismiss([A]),
    )
    for decide in decisions:
        with pytest.raises(ReadFailedError):
            decide()
    assert records(harness) == []
    assert state.accepted_turns(user_state(tmp_path)) == []


def test_an_apply_and_its_undo_record_their_outcomes_and_no_take_back(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.suspect(A, turn=90)
    items = accept(harness, (A, 90))
    applied = harness.finish(harness.queue.apply(items, accepted_only=True))
    undone = harness.undo(A)
    assert actions(harness)[1:] == [("applied", A, None, None, "live"), ("undone", A, None, None, "live")]
    _, first, second = records(harness)
    change, undo = (only(applied)["change_id"], only(undone)["change_id"])
    assert first["run_id"] == int(applied["run_id"])
    assert first["detail"] == {
        "asset_id": A,
        "change_id": change,
        "undoes_change_id": None,
        "before": [],
        "after": ROTATE_90,
        "outcome": "verified",
    }
    assert second["detail"] == {
        "asset_id": A,
        "change_id": undo,
        "undoes_change_id": change,
        "before": ROTATE_90,
        "after": [],
        "outcome": "verified",
    }


def test_a_rehearsal_records_its_outcome_as_a_dry_run(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    harness.suspect(A)
    harness.dry_run = True
    harness.apply(A)
    assert actions(harness) == [("applied", A, None, None, "dry_run")]
    assert records(harness)[0]["detail"]["outcome"] == "simulated"


def test_a_failed_write_records_its_outcome(tmp_path: Path) -> None:
    stub = make_stub()

    def refuse(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(400, json={"message": "no"})
        return stub.handle(request)

    harness = Harness(tmp_path, stub, httpx.MockTransport(refuse))
    harness.suspect(A)
    harness.apply(A)
    assert [(each["action"], each["detail"]["outcome"]) for each in records(harness)] == [("applied", "refused")]


def test_the_startup_sweep_records_each_change_it_closes_once(tmp_path: Path) -> None:
    items = {"items": [{"asset_id": A, "outcome": "sent"}]}
    journal_id, _ = state.start_merge(user_state(tmp_path), None, items, "live", items, "apply")
    change = NewChange(journal_id, A, "live", [], ROTATE_90, "x", [], "sent")
    change_id = state.journal_change(user_state(tmp_path), change, clear_proposal=True)
    assert state.list_decisions(user_state(tmp_path), 0, 10) == ([], 0)
    RunManager(tmp_path, [APPLY, UNDO])
    RunManager(tmp_path, [APPLY, UNDO])
    (record,), newest = state.list_decisions(user_state(tmp_path), 0, 10)
    assert newest == record["id"]
    assert (record["action"], record["mode"], record["run_id"]) == ("applied", "live", journal_id)
    assert (record["detail"]["change_id"], record["detail"]["outcome"]) == (change_id, "interrupted")


def test_a_bulk_accept_takes_back_only_a_turn_it_no_longer_names(tmp_path: Path) -> None:
    stub = make_stub(A, B, C)
    harness = Harness(tmp_path, stub)
    harness.suspect(A, B, C, turn=90)
    unedited = edits_fingerprint([])
    everything = [(A, 90, unedited), (B, 90, unedited), (C, 90, unedited)]
    harness.queue.accept_bulk(everything)
    first = records(harness)[-1]["id"]
    # A's edits moved on and B was trashed, so both are still named and the server finds them stale.
    stub.assets[A].edits = [*ROTATE_90]
    stub.assets[B].trashed = True
    harness.queue.accept_bulk(everything)
    assert records(harness, first) == []
    harness.queue.accept_bulk([(A, 90, unedited)])
    assert actions(harness, first) == [("take_back", C, "script", True, None)]


@pytest.mark.parametrize("still_current", [True, False])
def test_a_bulk_accept_takes_back_no_turn_that_was_out_of_date(tmp_path: Path, still_current: bool) -> None:
    stub = make_stub(A, B, C, D)
    harness = Harness(tmp_path, stub)
    harness.suspect(A, B, C, D, turn=90)
    unedited = edits_fingerprint([])
    harness.queue.accept_bulk([(A, 90, unedited), (B, 90, unedited), *([(D, 90, unedited)] if still_current else [])])
    first = records(harness)[-1]["id"]
    stub.assets[A].edits = [*ROTATE_90]
    stub.assets[B].trashed = True
    # The page leaves a card that went stale out of its request, so neither A nor B is named.
    harness.queue.accept_bulk([(C, 90, unedited)])
    taken_back = [("take_back", D, "script", True, None)] if still_current else []
    assert actions(harness, first) == [*taken_back, ("accept", C, "script", True, None)]
    assert held(harness) == [(C, 90)]


@pytest.mark.parametrize("bulk", [False, True])
def test_an_accept_of_a_held_turn_is_recorded_again_after_another_answer(tmp_path: Path, bulk: bool) -> None:
    harness = Harness(tmp_path, make_stub(A))
    harness.suspect(A)
    unedited = edits_fingerprint([])

    def decide() -> None:
        if bulk:
            harness.queue.accept_bulk([(A, 90, unedited)])
        else:
            harness.queue.accept(A, 90, unedited)

    decide()
    harness.queue.flag(A)
    decide()
    decide()
    assert [each["action"] for each in records(harness)] == ["accept", "flag", "accept"]
    assert [turn.turn for turn in state.accepted_turns(user_state(tmp_path))] == [90]


def test_bulk_follows_how_many_photos_the_request_named(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub(A, B))
    harness.suspect(A, turn=90)
    harness.queue.accept(A, 90, edits_fingerprint([]))
    harness.queue.remove_turns([A, B])
    harness.queue.dismiss([A, B])
    harness.queue.restore([A, B])
    harness.queue.dismiss([A, A])
    harness.queue.restore([A])
    assert [(each["action"], each["bulk"]) for each in records(harness)] == [
        ("accept", False),
        ("take_back", True),
        ("dismiss", True),
        ("restore", True),
        ("dismiss", False),
        ("restore", False),
    ]


def test_a_photo_the_read_does_not_find_is_recorded_with_no_edits(tmp_path: Path) -> None:
    stub = make_stub(A)
    harness = Harness(tmp_path, stub)
    harness.suspect(A)
    del stub.assets[A]
    harness.queue.dismiss([A])
    (record,) = records(harness)
    assert record["detail"] == {
        "asset_id": A,
        "sha1": None,
        "exif_orientation": None,
        "original_width": None,
        "original_height": None,
        "answer": "upright",
        "edits": None,
        "edits_fingerprint": None,
        "proposed": None,
        "opinions": [],
    }


@pytest.mark.parametrize("change", ["accept", "dismiss", "live", "outcome", "sweep"])
def test_a_record_that_cannot_be_added_rolls_its_decision_back(tmp_path: Path, change: str) -> None:
    harness = Harness(tmp_path, make_stub(A))
    harness.suspect(A, turn=90)
    items = {"items": [{"asset_id": A, "outcome": "sent"}]}
    journal_id, _ = state.start_merge(user_state(tmp_path), None, items, "live", items, "apply")
    sent = NewChange(journal_id, A, "live", [], ROTATE_90, "x", [], "sent")
    change_id = (
        state.journal_change(user_state(tmp_path), sent, clear_proposal=False) if change in ("outcome", "sweep") else 0
    )
    with closing(state.open_state(tmp_path)) as conn, conn:
        conn.execute("CREATE TRIGGER full BEFORE INSERT ON decisions BEGIN SELECT RAISE(ABORT, 'full'); END")

    def decide() -> None:
        if change == "accept":
            harness.queue.accept(A, 90, edits_fingerprint([]))
        elif change == "dismiss":
            harness.queue.dismiss([A])
        elif change == "live":
            state.journal_change(
                user_state(tmp_path),
                NewChange(journal_id, A, "live", [], ROTATE_90, "x", [], "simulated"),
                clear_proposal=True,
            )
        elif change == "outcome":
            state.set_change_outcome(user_state(tmp_path), change_id, "verified", None)
        else:
            RunManager(tmp_path, [APPLY, UNDO])

    with pytest.raises(sqlite3.IntegrityError, match="full"):
        decide()
    assert state.accepted_turns(user_state(tmp_path)) == []
    assert [(row.status, row.proposed_turn) for row in state.suspects(user_state(tmp_path))] == [("pending", 90)]
    kept = ["sent"] if change in ("outcome", "sweep") else []
    assert [each.outcome for each in harness.changes(A)] == kept
