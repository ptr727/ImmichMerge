"""The Orientation tab's face phase: the fixed list and the gated face detection request, against the stub."""

import threading
from collections.abc import Callable
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from stub_immich import StubImmich
from test_orientation_runs import A, B, C, Harness, asset_id, make_stub, only

from immich_people_merge import orientation, state
from immich_people_merge.fingerprint import edits_fingerprint
from immich_people_merge.merge import RunManager, RunRefused
from immich_people_merge.orientation import APPLY, UNDO, SuspectError
from immich_people_merge.workbench import NotReady

FACE_1 = "0f0f0f0f-0f0f-4f0f-8f0f-000000000001"
FACE_2 = "0f0f0f0f-0f0f-4f0f-8f0f-000000000002"
FACE_3 = "0f0f0f0f-0f0f-4f0f-8f0f-000000000003"
JOBS = "/api/assets/jobs"


class Wire:
    """The stub's transport, with a hook called before each asset job request is answered."""

    def __init__(self, stub: StubImmich) -> None:
        self.stub = stub
        self.on_job: Callable[[], None] | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == JOBS and self.on_job is not None:
            self.on_job()
        return self.stub.handle(request)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)


def fixed(tmp_path: Path, *ids: str, wire: Wire | None = None) -> Harness:
    """A harness whose assets are each fixed by a live apply, and whose redraw Immich has drawn."""
    stub = make_stub(*ids) if wire is None else wire.stub
    harness = Harness(tmp_path, stub, None if wire is None else wire.transport())
    harness.suspect(*ids)
    document = harness.finish(harness.queue.apply([(each, 90, edits_fingerprint([])) for each in ids]))
    assert {item["outcome"] for item in document["items"]} == {"verified"}
    return harness


def jobs(stub: StubImmich) -> list[list[str]]:
    return [job["assetIds"] for job in stub.asset_jobs if job["name"] == "refresh-faces"]


def test_the_fixed_list_shows_each_fix_with_its_faces_counts_and_readiness(tmp_path: Path) -> None:
    """A face detected after the fix is listed and counted, but is not one the fix journaled."""
    stub = make_stub(A, B, C)
    stub.assets[A].face_sizes = {FACE_1: (400, 300), FACE_2: (400, 300)}
    stub.assets[A].named_faces = {FACE_2}
    harness = fixed(tmp_path, A, wire=Wire(stub))
    harness.suspect(B)
    stub.assets[A].face_sizes[FACE_3] = (300, 400)
    stub.assets[A].named_faces.add(FACE_3)
    listing = harness.queue.fixed(10, 0)
    assert listing["total"] == 1
    (entry,) = listing["assets"]
    (fix,) = harness.changes(A)
    assert {key: entry[key] for key in ("asset_id", "width", "height", "change_id", "current_change_id")} == {
        "asset_id": A,
        "width": 400,
        "height": 300,
        "change_id": fix.id,
        "current_change_id": fix.id,
    }
    assert entry["edits_fingerprint"] == edits_fingerprint(stub.assets[A].edits)
    assert entry["edited"] is True
    assert entry["rotated"] is True
    assert entry["ready"] is True and entry["redraw_expired"] is False and entry["ready_at"] is not None
    assert entry["faces"] == [
        {"face_id": FACE_1, "named": False, "journaled": True},
        {"face_id": FACE_2, "named": True, "journaled": True},
        {"face_id": FACE_3, "named": True, "journaled": False},
    ]
    assert (entry["face_count"], entry["named_face_count"], entry["journaled_face_count"]) == (3, 2, 2)


def test_a_fix_that_cancels_the_only_rotate_edit_lists_the_asset_as_not_edited(tmp_path: Path) -> None:
    stub = make_stub()
    stub.assets[A].edits = [{"action": "rotate", "parameters": {"angle": 90}, "id": "e1"}]
    harness = Harness(tmp_path, stub)
    harness.suspect(A)
    document = harness.finish(harness.queue.apply([(A, 270, edits_fingerprint(stub.assets[A].edits))]))
    assert {item["outcome"] for item in document["items"]} == {"verified"}
    assert stub.assets[A].edits == []
    (entry,) = harness.queue.fixed(10, 0)["assets"]
    assert entry["edited"] is False
    assert entry["rotated"] is False


def test_the_fixed_list_says_a_remaining_crop_edit_is_edited_but_not_rotated(tmp_path: Path) -> None:
    stub = make_stub()
    crop = {"action": "crop", "parameters": {"x": 0, "y": 0, "width": 100, "height": 100}, "id": "e0"}
    stub.assets[A].edits = [crop, {"action": "rotate", "parameters": {"angle": 90}, "id": "e1"}]
    harness = Harness(tmp_path, stub)
    harness.suspect(A)
    document = harness.finish(harness.queue.apply([(A, 270, edits_fingerprint(stub.assets[A].edits))]))
    assert {item["outcome"] for item in document["items"]} == {"verified"}
    assert [edit["action"] for edit in stub.assets[A].edits] == ["crop"]
    (entry,) = harness.queue.fixed(10, 0)["assets"]
    assert (entry["edited"], entry["rotated"]) == (True, False)


def test_the_fixed_list_pages_newest_fix_first_and_drops_an_undone_or_trashed_asset(tmp_path: Path) -> None:
    harness = fixed(tmp_path, A, B, C)
    page = harness.queue.fixed(2, 0)
    assert page["total"] == 3
    assert [entry["asset_id"] for entry in page["assets"]] == [C, B]
    assert [entry["asset_id"] for entry in harness.queue.fixed(2, 2)["assets"]] == [A]
    assert only(harness.undo(B))["outcome"] == "verified"
    harness.stub.assets[C].trashed = True
    listing = harness.queue.fixed(10, 0)
    assert (listing["total"], [entry["asset_id"] for entry in listing["assets"]]) == (1, [A])


def test_the_fixed_list_is_empty_with_no_change_and_answers_not_ready_until_the_store_is(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    assert harness.queue.fixed(10, 0) == {"total": 0, "assets": []}
    harness.store = NotReady("loading", None)
    with pytest.raises(NotReady):
        harness.queue.fixed(10, 0)


def test_the_fixed_list_checks_the_readiness_of_a_change_not_yet_ready(tmp_path: Path) -> None:
    stub = make_stub()
    stub.hold_redraw = True
    harness = fixed(tmp_path, A, wire=Wire(stub))
    entry = harness.queue.fixed(10, 0)["assets"][0]
    assert (entry["ready"], entry["ready_at"]) == (False, None)
    stub.redraw(A)
    entry = harness.queue.fixed(10, 0)["assets"][0]
    assert entry["ready"] is True
    assert harness.changes(A)[0].ready_at == entry["ready_at"]


def test_a_live_request_is_journaled_pending_then_sent_with_the_version(tmp_path: Path) -> None:
    wire = Wire(make_stub(A, B))
    harness = fixed(tmp_path, A, B, wire=wire)
    harness.queue.fixed(10, 0)
    seen: list[tuple[str, ...]] = []

    def during() -> None:
        with closing(state.open_state(tmp_path)) as conn:
            seen.extend(row[0] for row in conn.execute("SELECT outcome FROM immich_job_requests").fetchall())

    wire.on_job = during
    (row,) = harness.queue.refresh_faces([B, A])
    assert seen == ["pending"]
    assert jobs(wire.stub) == [[B, A]]
    assert {key: row[key] for key in ("name", "asset_ids", "mode", "immich_version", "outcome", "detail")} == {
        "name": "refresh-faces",
        "asset_ids": [B, A],
        "mode": "live",
        "immich_version": "3.4.2",
        "outcome": "sent",
        "detail": None,
    }
    assert isinstance(row["id"], int) and row["created_at"]


def test_a_request_is_sent_in_chunks_each_with_its_own_journal_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [asset_id(n) for n in range(1, 6)]
    harness = fixed(tmp_path, *ids)
    harness.queue.fixed(10, 0)
    monkeypatch.setattr(orientation, "DETECTION_CHUNK", 2)
    rows = harness.queue.refresh_faces(ids)
    assert [row["asset_ids"] for row in rows] == [ids[:2], ids[2:4], ids[4:]]
    assert jobs(harness.stub) == [ids[:2], ids[2:4], ids[4:]]
    assert {row["outcome"] for row in rows} == {"sent"}


def test_a_chunk_immich_refuses_is_refused_and_one_with_no_answer_is_unknown(tmp_path: Path) -> None:
    harness = fixed(tmp_path, A)
    harness.queue.fixed(10, 0)
    harness.stub.fail_routes.add(JOBS)
    harness.stub.fail_status = 400
    (refused,) = harness.queue.refresh_faces([A])
    assert refused["outcome"] == "refused"
    assert "400" in refused["detail"]
    harness.stub.fail_routes.clear()
    harness.stub.unreachable = True
    (unknown,) = harness.queue.refresh_faces([A])
    assert unknown["outcome"] == "unknown"
    assert "unreachable" in unknown["detail"]


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (400, "refused"),
        (403, "refused"),
        (499, "refused"),
        (399, "unknown"),
        (200, "unknown"),
        (202, "unknown"),
        (500, "unknown"),
        (502, "unknown"),
        (504, "unknown"),
    ],
)
def test_a_chunk_is_refused_only_for_a_4xx_answer(tmp_path: Path, status: int, outcome: str) -> None:
    harness = fixed(tmp_path, A)
    harness.queue.fixed(10, 0)
    harness.stub.fail_routes.add(JOBS)
    harness.stub.fail_status = status
    (row,) = harness.queue.refresh_faces([A])
    assert row["outcome"] == outcome
    assert str(status) in row["detail"]


def test_a_5xx_chunk_holds_its_asset_as_detection_pending_and_ends_the_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [asset_id(n) for n in range(1, 4)]
    harness = fixed(tmp_path, *ids)
    harness.queue.fixed(10, 0)
    monkeypatch.setattr(orientation, "DETECTION_CHUNK", 2)
    harness.stub.fail_routes.add(JOBS)
    harness.stub.fail_status = 502
    rows = harness.queue.refresh_faces(ids)
    assert [(row["asset_ids"], row["outcome"]) for row in rows] == [(ids[:2], "unknown")]
    assert only(harness.undo(ids[0]))["outcome"] == "detection pending"
    assert harness.queue.detection_warning()["last_request_at"] is not None


def test_a_refused_chunk_leaves_the_rest_sent_and_one_with_no_answer_ends_the_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [asset_id(n) for n in range(1, 6)]
    wire = Wire(make_stub(*ids))
    harness = fixed(tmp_path, *ids, wire=wire)
    harness.queue.fixed(10, 0)
    monkeypatch.setattr(orientation, "DETECTION_CHUNK", 2)
    wire.stub.fail_status = 400
    answers = iter([lambda: wire.stub.fail_routes.add(JOBS), wire.stub.fail_routes.clear, None])

    def during() -> None:
        step = next(answers)
        if step is not None:
            step()

    wire.on_job = during
    assert [row["outcome"] for row in harness.queue.refresh_faces(ids)] == ["refused", "sent", "sent"]
    wire.on_job = None
    wire.stub.unreachable = True
    rows = harness.queue.refresh_faces(ids)
    assert [(row["asset_ids"], row["outcome"]) for row in rows] == [(ids[:2], "unknown")]


def test_the_request_refuses_an_asset_that_is_not_a_ready_fix_and_sends_nothing(tmp_path: Path) -> None:
    """A redraw still not seen after 24 hours expires the change, which detection still refuses."""
    stub = make_stub(A, B, C)
    stub.hold_redraw = True
    harness = fixed(tmp_path, A, B, wire=Wire(stub))
    stub.redraw(A)
    harness.queue.fixed(10, 0)
    harness.suspect(C)
    with pytest.raises(RunRefused) as refused:
        harness.queue.refresh_faces([A, B, C])
    assert refused.value.status == 409
    assert refused.value.detail.endswith(f"these are not: {B} (pending redraw), {C} (not a fix)")
    harness.clock.offset = timedelta(hours=25)
    with pytest.raises(RunRefused) as expired:
        harness.queue.refresh_faces([B])
    assert expired.value.detail.endswith(f"these are not: {B} (redraw expired)")
    assert harness.changes(B)[0].redraw_expired
    with closing(state.open_state(tmp_path)) as conn:
        assert conn.execute("SELECT count(*) FROM immich_job_requests").fetchone() == (0,)
    assert jobs(stub) == []


def test_a_refusal_names_twenty_assets_and_counts_the_rest(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    ids = [asset_id(n) for n in range(1, 24)]
    with pytest.raises(RunRefused) as refused:
        harness.queue.refresh_faces(ids)
    assert refused.value.detail.endswith(f"{ids[19]} (not a fix), and 3 more")
    assert ids[20] not in refused.value.detail


@pytest.mark.parametrize(
    ("permissions", "version", "reason"),
    [
        (None, "3.4.2", "permissions could not be read"),
        (["asset.edit.get", "asset.edit.create", "asset.edit.delete", "asset.update"], "3.4.2", "lacks job.create"),
        (["job.create"], "9.0.0", "Immich 9.0.0 is outside"),
        (["job.create"], None, "could not be read"),
    ],
)
def test_a_live_request_is_refused_with_403_before_anything_is_journaled(
    tmp_path: Path, permissions: list[str] | None, version: str | None, reason: str
) -> None:
    harness = fixed(tmp_path, A)
    harness.queue.fixed(10, 0)
    harness.permissions, harness.version = permissions, version
    with pytest.raises(RunRefused) as refused:
        harness.queue.refresh_faces([A])
    assert refused.value.status == 403
    assert reason in refused.value.detail
    assert state.job_requests(tmp_path, range(100)) == []
    assert harness.runs.current() is None


def test_the_job_create_permission_alone_lets_a_live_request_through(tmp_path: Path) -> None:
    harness = fixed(tmp_path, A)
    harness.queue.fixed(10, 0)
    harness.permissions = ["job.create"]
    assert only({"items": harness.queue.refresh_faces([A])})["outcome"] == "sent"


@pytest.mark.parametrize("version", ["9.0.0", None])
def test_a_dry_run_is_allowed_on_any_version_and_sends_nothing(tmp_path: Path, version: str | None) -> None:
    """A simulated request is journaled but never holds an asset as detection pending."""
    harness = fixed(tmp_path, A)
    harness.queue.fixed(10, 0)
    harness.dry_run, harness.permissions, harness.version = True, None, version
    (row,) = harness.queue.refresh_faces([A])
    assert (row["mode"], row["outcome"], row["immich_version"]) == ("dry_run", "simulated", version)
    assert jobs(harness.stub) == []
    harness.dry_run, harness.permissions, harness.version = False, ["all"], "3.4.2"
    assert only(harness.undo(A))["outcome"] == "verified"


def test_the_request_holds_the_run_slot_while_it_sends(tmp_path: Path) -> None:
    wire = Wire(make_stub(A, B))
    harness = fixed(tmp_path, A, wire=wire)
    harness.queue.fixed(10, 0)
    harness.suspect(B)
    held: list[dict[str, Any] | None] = []
    refusals: list[str] = []

    def during() -> None:
        held.append(harness.runs.current())
        try:
            harness.queue.apply([(B, 90, edits_fingerprint([]))])
        except RunRefused as error:
            refusals.append(f"{error.status} {error.detail}")

    wire.on_job = during
    harness.queue.refresh_faces([A])
    assert refusals == ["409 A face detection request is active"]
    (document,) = held
    assert document is not None
    assert {key: document[key] for key in ("run_id", "journal_id", "kind", "state", "mode", "work")} == {
        "run_id": None,
        "journal_id": None,
        "kind": "detection",
        "state": "running",
        "mode": "live",
        "work": "face detection request",
    }
    assert harness.runs.current() is None


def test_the_request_is_refused_with_409_while_a_run_is_active(tmp_path: Path) -> None:
    stub = make_stub(A, B)
    gate = threading.Event()
    reached = threading.Event()

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            reached.set()
            assert gate.wait(20)
        return stub.handle(request)

    harness = Harness(tmp_path, stub)
    harness.suspect(A)
    harness.finish(harness.queue.apply([(A, 90, edits_fingerprint([]))]))
    blocked = Harness(tmp_path, stub, httpx.MockTransport(handle))
    blocked.suspect(B)
    started = blocked.queue.apply([(B, 90, edits_fingerprint([]))])
    try:
        assert reached.wait(20)
        with pytest.raises(RunRefused) as refused:
            blocked.queue.refresh_faces([A])
        assert (refused.value.status, refused.value.detail) == (409, "An apply run is active")
    finally:
        gate.set()
    blocked.finish(started)
    assert jobs(stub) == []


def test_a_request_left_pending_becomes_unknown_at_startup(tmp_path: Path) -> None:
    pending = state.journal_job_request(tmp_path, "refresh-faces", [A], "live", "3.4.2", "pending")
    sent = state.journal_job_request(tmp_path, "refresh-faces", [B], "live", "3.4.2", "sent")
    RunManager(tmp_path, [APPLY, UNDO])
    first, second = state.job_requests(tmp_path, [pending, sent])
    assert (first.outcome, first.detail) == ("unknown", "interrupted before Immich answered")
    assert (second.outcome, second.detail) == ("sent", None)


def test_a_sent_request_holds_the_asset_as_detection_pending_for_an_undo(tmp_path: Path) -> None:
    harness = fixed(tmp_path, A)
    harness.queue.fixed(10, 0)
    harness.queue.refresh_faces([A])
    assert only(harness.undo(A))["outcome"] == "detection pending"
    harness.clock.offset = timedelta(hours=2)
    assert only(harness.undo(A))["outcome"] == "verified"


@pytest.mark.parametrize(
    ("running", "hours", "warn"),
    [(True, 5, True), (False, 0, False), (None, 0, True), (None, 2, False)],
)
def test_the_merge_warning_follows_the_queue_status_or_the_last_request(
    tmp_path: Path, running: bool | None, hours: int, warn: bool
) -> None:
    harness = fixed(tmp_path, A)
    harness.queue.fixed(10, 0)
    assert harness.queue.detection_warning() == {"running": None, "last_request_at": None, "warn": False}
    harness.dry_run = True
    harness.queue.refresh_faces([A])
    assert harness.queue.detection_warning()["last_request_at"] is None
    harness.dry_run = False
    (row,) = harness.queue.refresh_faces([A])
    harness.detection = running
    harness.clock.offset = timedelta(hours=hours)
    assert harness.queue.detection_warning() == {"running": running, "last_request_at": row["created_at"], "warn": warn}


def test_a_request_with_a_repeated_or_invalid_id_is_refused_with_422(tmp_path: Path) -> None:
    harness = Harness(tmp_path, make_stub())
    for ids in ([A, A], ["nope"]):
        with pytest.raises(SuspectError) as refused:
            harness.queue.refresh_faces(ids)
        assert refused.value.status == 422
