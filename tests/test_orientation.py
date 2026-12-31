"""The Orientation tab's queue and its four sources, against the stub's assets and database reads."""

import io
import json
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from stub_immich import KeyRecord, StubAsset, StubImmich
from support import answering, user_state
from synthetic_images import render_scene

from immich_merge import orientation, state
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.immich_client import ImmichClient
from immich_merge.orientation import (
    DuplicateImage,
    Orientation,
    ReadFailedError,
    SuspectError,
    duplicate_turn,
    fixed_assets,
    pair_partners,
    shown_status,
    swapped_pairs,
)
from immich_merge.state import (
    EditChange,
    NewChange,
    Photo,
    Proposal,
    Suspect,
    add_suspects,
    change_mark,
    open_state,
    suspects,
)

URL = "http://immich-server.example.invalid:2283"
KEY = "orientation-key"
ROTATE_90 = [{"action": "rotate", "parameters": {"angle": 90}}]


def asset_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


A, B, C, D, E = (asset_id(n) for n in range(1, 6))


def make_stub(assets: dict[str, StubAsset] | None = None) -> StubImmich:
    stub = StubImmich(assets=assets or {})
    stub.keys[KEY] = KeyRecord(["all"], admin=False)
    return stub


def make_queue(tmp_path: Path, stub: StubImmich) -> Orientation:
    transport = stub.transport()
    return Orientation(user_state(tmp_path), stub.suspect_reads(), lambda: ImmichClient(URL, KEY, transport=transport))


def journal_change(
    config_dir: Path, asset: str, outcome: str, after: list[dict[str, Any]], undo_of: int | None = None
) -> int:
    """A change row as the apply and undo runs journal it, with no run behind it."""
    return state.journal_change(
        user_state(config_dir),
        NewChange(None, asset, "live", [], after, "baseline", [], outcome, undo_of),
        clear_proposal=False,
    )


def rows(config_dir: Path) -> dict[str, Suspect]:
    return {row.asset_id: row for row in suspects(user_state(config_dir))}


def rotated_pair(seed: int = 1) -> tuple[Image.Image, Image.Image]:
    """An upright landscape photo and its copy stored a quarter turn counterclockwise, which a 90 turn makes upright."""
    upright = render_scene(seed, 400, 300)
    return upright, upright.transpose(Image.Transpose.ROTATE_90)


def test_the_duplicate_turn_is_right_on_a_synthetic_rotated_pair() -> None:
    upright, sideways = rotated_pair()
    turn, confidence = duplicate_turn(sideways, upright) or (0, 0.0)
    assert turn == 90
    assert 0.3 < confidence <= 1
    back = duplicate_turn(upright, sideways)
    assert back is not None
    assert back[0] == 270
    assert back[1] == pytest.approx(confidence, abs=0.02)
    flipped = upright.transpose(Image.Transpose.ROTATE_270)
    assert (duplicate_turn(flipped, upright) or (0, 0.0))[0] == 270


def test_two_uniform_copies_propose_no_turn_rather_than_divide_by_zero() -> None:
    """Both quarter turns match exactly, so neither is better and the confidence would divide by zero."""
    gray = Image.new("RGB", (40, 30), (128, 128, 128))
    assert duplicate_turn(gray.transpose(Image.Transpose.ROTATE_90), gray) is None


def test_only_a_group_of_exactly_two_images_with_swapped_sizes_is_a_pair() -> None:
    images = [
        DuplicateImage(A, 400, 300, "g1"),
        DuplicateImage(B, 300, 400, "g1"),
        DuplicateImage(C, 300, 300, "g2"),
        DuplicateImage(D, 300, 300, "g2"),
        DuplicateImage(E, 400, 300, "g3"),
        DuplicateImage(asset_id(6), 300, 400, "g3"),
        DuplicateImage(asset_id(7), 300, 400, "g3"),
        DuplicateImage(asset_id(8), 400, 300, "g4"),
        DuplicateImage(asset_id(9), 400, 300, "g4"),
        DuplicateImage(asset_id(10), 400, 300, "g5"),
    ]
    assert swapped_pairs(images) == [(images[0], images[1])]


def test_a_fix_is_an_asset_whose_live_edits_equal_a_landed_applys_after_list() -> None:
    def apply(change_id: int, asset: str, after: list[dict[str, Any]], undo_of: int | None = None) -> EditChange:
        return EditChange(change_id, 1, "t", asset, "live", [], after, None, None, [], "verified", None, undo_of)

    changes = {A: [apply(2, A, ROTATE_90)], B: [apply(3, B, ROTATE_90)], C: [apply(4, C, [])], D: [apply(5, D, [], 1)]}
    live = {
        A: [{"action": "rotate", "parameters": {"angle": 90}}],
        B: [{"action": "rotate", "parameters": {"angle": 180}}],
    }
    assert fixed_assets(changes, live) == {A, C}


def test_a_status_read_wins_over_the_stored_one_fixed_first() -> None:
    def row(asset: str, status: str, pair: str | None = None) -> Suspect:
        return Suspect(asset, "duplicates", pair, None, None, status, "t", "t")

    queue = [row(A, "pending", B), row(B, "dismissed"), row(C, "dismissed"), row(D, "pending")]
    partners = pair_partners(queue)
    assert partners == {A: {B}, B: {A}}
    assert [shown_status(entry, {B}, partners) for entry in queue] == ["partner fixed", "fixed", "dismissed", "pending"]
    assert shown_status(queue[0], {A, B}, partners) == "fixed"


def pair_stub(seed: int = 1) -> StubImmich:
    upright, sideways = rotated_pair(seed)
    return make_stub(
        {
            A: StubAsset(size=(300, 400), duplicate_id="g1", picture=sideways),
            B: StubAsset(size=(400, 300), duplicate_id="g1", picture=upright),
        }
    )


def test_the_scan_queues_both_copies_linked_each_with_its_turn(tmp_path: Path) -> None:
    stub = pair_stub()
    answer = make_queue(tmp_path, stub).scan_duplicates()
    assert answer == {"pairs": 1, "added": 2, "updated": 0, "kept": 0, "unscored": 0, "error": None}
    queued = rows(tmp_path)
    assert (queued[A].proposed_turn, queued[A].pair_asset_id, queued[A].source) == (90, B, "duplicates")
    assert (queued[B].proposed_turn, queued[B].pair_asset_id) == (270, A)
    confidence = queued[A].confidence
    assert confidence is not None
    assert 0 < confidence <= 1
    assert queued[B].confidence == confidence


def test_a_scan_scores_the_edited_thumbnails(tmp_path: Path) -> None:
    """A copy whose rotate edit already makes it upright matches the other copy unturned, which no quarter turn does."""
    stub = pair_stub()
    stub.assets[A].edits = [{"id": "e1", "action": "rotate", "parameters": {"angle": 90}}]
    make_queue(tmp_path, stub).scan_duplicates()
    thumbnails = [request for request in stub.requests if request.url.path.endswith("/thumbnail")]
    assert len(thumbnails) == 2
    assert all(request.url.params["edited"] == "true" for request in thumbnails)


def test_a_scan_adds_nothing_for_an_asset_the_owner_scoped_read_rejects(tmp_path: Path) -> None:
    stub = pair_stub()
    stub.assets[B].owned = False
    answer = make_queue(tmp_path, stub).scan_duplicates()
    assert answer["pairs"] == 0
    assert suspects(user_state(tmp_path)) == []


def test_a_scan_leaves_a_dismissed_or_fixed_copy_alone_and_skips_scoring_when_neither_takes_a_turn(
    tmp_path: Path,
) -> None:
    stub = pair_stub()
    add_suspects(
        user_state(tmp_path),
        [Proposal(A, "search"), Proposal(B, "import", None, 90, 0.5)],
        set(),
        change_mark(user_state(tmp_path)),
    )
    with closing(open_state(tmp_path)) as conn, conn:
        conn.execute("UPDATE orientation_suspects SET status = 'dismissed' WHERE asset_id = ?", (A,))
    answer = make_queue(tmp_path, stub).scan_duplicates()
    assert (answer["added"], answer["updated"], answer["kept"]) == (0, 1, 1)
    assert not [request for request in stub.requests if request.url.path.endswith("/thumbnail")]
    queued = rows(tmp_path)
    assert (queued[A].status, queued[A].pair_asset_id) == ("dismissed", None)
    assert (queued[B].source, queued[B].proposed_turn, queued[B].pair_asset_id) == ("import", 90, A)


def test_a_scan_that_cannot_fetch_a_thumbnail_still_links_the_pair(tmp_path: Path) -> None:
    stub = pair_stub()
    stub.fail_routes.add(f"/api/assets/{B}/thumbnail")
    answer = make_queue(tmp_path, stub).scan_duplicates()
    assert (answer["added"], answer["unscored"]) == (2, 1)
    assert "HTTP 500" in answer["error"]
    assert {row.proposed_turn for row in suspects(user_state(tmp_path))} == {None}
    assert rows(tmp_path)[A].pair_asset_id == B


def test_only_one_scan_runs_at_a_time(tmp_path: Path) -> None:
    queue = make_queue(tmp_path, pair_stub())
    lock: threading.Lock = queue._scan_lock  # pyright: ignore[reportPrivateUsage]
    with lock, pytest.raises(SuspectError) as refused:
        queue.scan_duplicates()
    assert refused.value.status == 409


def test_a_fixed_copy_takes_no_proposal_and_its_partner_shows_partner_fixed(tmp_path: Path) -> None:
    stub = pair_stub()
    stub.assets[A].edits = [{"id": "e1", "action": "rotate", "parameters": {"angle": 90}}]
    journal_change(tmp_path, A, "verified", ROTATE_90)
    queue = make_queue(tmp_path, stub)
    answer = queue.scan_duplicates()
    assert (answer["added"], answer["kept"]) == (1, 1)
    assert set(rows(tmp_path)) == {B}
    page = queue.page(None, None, "any", 10, 0)
    assert [(entry["asset_id"], entry["status"]) for entry in page["suspects"]] == [(B, "partner fixed")]
    stub.assets[A].edits = []
    assert queue.page(None, None, "any", 10, 0)["suspects"][0]["status"] == "pending"


def test_a_search_queues_only_admitted_images_with_no_turn(tmp_path: Path) -> None:
    stub = make_stub(
        {
            A: StubAsset(),
            B: StubAsset(owned=False, shared=True),
            C: StubAsset(kind="VIDEO"),
            D: StubAsset(live_photo=True),
            E: StubAsset(file_name="anim.GIF"),
        }
    )
    stub.smart_results = [A, B, C, D, E, "not-a-uuid", A.upper()]
    answer = make_queue(tmp_path, stub).search("a photo rotated sideways", 50)
    assert answer == {"results": 7, "rejected": 6, "added": 1, "updated": 0, "kept": 0}
    (row,) = suspects(user_state(tmp_path))
    assert (row.asset_id, row.source, row.proposed_turn) == (A, "search", None)
    body = json.loads(stub.requests[0].content)
    assert body == {"query": "a photo rotated sideways", "size": 50, "filter": {}}


@pytest.mark.parametrize(
    "asset",
    [
        StubAsset(visibility="archive"),
        StubAsset(trashed=True),
        StubAsset(size=None),
        StubAsset(size=(0, 0)),
        StubAsset(file_name="drawing.svg"),
    ],
)
def test_every_source_admits_only_the_owners_editable_image_on_the_timeline(tmp_path: Path, asset: StubAsset) -> None:
    stub = make_stub({A: asset})
    stub.smart_results = [A]
    assert make_queue(tmp_path, stub).search("x", 1)["added"] == 0


def test_a_search_immich_refuses_answers_502_with_its_reason(tmp_path: Path) -> None:
    stub = make_stub()
    stub.smart_search_enabled = False
    with pytest.raises(SuspectError) as refused:
        make_queue(tmp_path, stub).search("x", 10)
    assert refused.value.status == 502
    assert "Smart search is not enabled" in refused.value.detail


def test_a_search_passes_its_filter_to_immich(tmp_path: Path) -> None:
    stub = make_stub({A: StubAsset(), B: StubAsset(created_at=datetime(2025, 1, 1, tzinfo=UTC))})
    stub.smart_results = [A, B]
    queue = make_queue(tmp_path, stub)
    answer = queue.search("x", 10, {"createdAt": {"gte": "2024-06-01T00:00:00.000Z"}})
    assert answer["results"] == 1
    assert list(rows(tmp_path)) == [B]


def test_a_flag_queues_an_admitted_image_and_refuses_any_other_asset(tmp_path: Path) -> None:
    stub = make_stub({A: StubAsset(), B: StubAsset(kind="VIDEO"), C: StubAsset(live_photo=True)})
    queue = make_queue(tmp_path, stub)
    assert queue.flag(A) == {"asset_id": A, "added": True}
    assert queue.flag(A.upper()) == {"asset_id": A, "added": False}
    for rejected in (B, C, D):
        with pytest.raises(SuspectError) as refused:
            queue.flag(rejected)
        assert refused.value.status == 422
        assert refused.value.detail == f"{rejected} is {orientation.NOT_ADMITTED}"
    with pytest.raises(SuspectError) as invalid:
        queue.flag("not-a-uuid")
    assert invalid.value.status == 422
    assert set(rows(tmp_path)) == {A}


def test_dismiss_and_restore_act_only_on_a_suspect_showing_pending_or_dismissed(tmp_path: Path) -> None:
    stub = make_stub(
        {
            A: StubAsset(edits=[{"id": "e", "action": "rotate", "parameters": {"angle": 90}}]),
            B: StubAsset(),
            C: StubAsset(),
        }
    )
    add_suspects(
        user_state(tmp_path),
        [Proposal(A, "duplicates", B), Proposal(B, "duplicates"), Proposal(C, "search")],
        set(),
        change_mark(user_state(tmp_path)),
    )
    journal_change(tmp_path, A, "verified", ROTATE_90)
    queue = make_queue(tmp_path, stub)
    answer = queue.dismiss([A, B, C, C, D])
    assert answer == {
        "changed": [C],
        "skipped": [
            {"asset_id": A, "status": "fixed"},
            {"asset_id": B, "status": "partner fixed"},
            {"asset_id": D, "status": None},
        ],
    }
    assert queue.dismiss([C])["skipped"] == [{"asset_id": C, "status": "dismissed"}]
    assert queue.restore([C]) == {"changed": [C], "skipped": []}
    assert rows(tmp_path)[C].status == "pending"
    with pytest.raises(SuspectError):
        queue.restore(["nope"])


def listing_stub() -> StubImmich:
    return make_stub(
        {
            A: StubAsset(size=(400, 300), faces=0),
            B: StubAsset(
                size=(300, 400), faces=1, edits=[{"id": "e", "action": "rotate", "parameters": {"angle": 90}}]
            ),
            C: StubAsset(size=(400, 300), faces=3),
            D: StubAsset(size=(400, 300), faces=0),
            E: StubAsset(size=(400, 300), faces=0),
        }
    )


def test_the_listing_puts_rotation_proposals_first_and_their_180s_last_across_pages(tmp_path: Path) -> None:
    ids = (A, B, C, D, E)
    stub = make_stub({each: StubAsset(size=(400, 300)) for each in ids})
    add_suspects(
        user_state(tmp_path),
        [
            Proposal(A, "duplicates", None, 90, 1.0),
            Proposal(B, "rotation", None, 180, 0.99),
            Proposal(C, "rotation", None, 90, 0.4),
            Proposal(D, "rotation", None, 270, 0.8),
            Proposal(E, "rotation", None, 180, 0.5),
        ],
        set(),
        change_mark(user_state(tmp_path)),
    )
    queue = make_queue(tmp_path, stub)
    pages = [queue.page(None, None, "any", 2, offset)["suspects"] for offset in (0, 2, 4)]
    assert [entry["asset_id"] for page in pages for entry in page] == [D, C, B, E, A]


def test_the_listing_sorts_by_confidence_within_a_source_and_counts_every_source_and_status(tmp_path: Path) -> None:
    stub = listing_stub()
    mark = change_mark(user_state(tmp_path))
    add_suspects(
        user_state(tmp_path),
        [
            Proposal(A, "search"),
            Proposal(B, "import", None, 90, 0.2),
            Proposal(C, "import", None, 180, 0.9),
            Proposal(D, "import", None, 270),
            Proposal(E, "duplicates"),
        ],
        set(),
        mark,
    )
    page = make_queue(tmp_path, stub).page(None, None, "any", 10, 0)
    assert [entry["asset_id"] for entry in page["suspects"]] == [E, C, B, D, A]
    assert page["total"] == 5
    assert page["counts"] == {
        "source": {"duplicates": 1, "clip": 0, "rotation": 0, "import": 3, "search": 1, "flag": 0},
        "status": {"pending": 5, "dismissed": 0, "fixed": 0, "partner fixed": 0},
        "compared": 0,
    }
    entry = page["suspects"][2]
    assert entry == {
        "asset_id": B,
        "width": 300,
        "height": 400,
        "edits": ROTATE_90,
        "edits_fingerprint": edits_fingerprint(ROTATE_90),
        "face_count": 1,
        "source": "import",
        "pair_asset_id": None,
        "proposed_turn": 90,
        "proposal_current": False,
        "confidence": 0.2,
        "opinions": [],
        "status": "pending",
        "created_at": entry["created_at"],
        "updated_at": entry["updated_at"],
        "paired": False,
        "undo": None,
        "dismiss_answer": None,
    }


def test_a_proposal_is_current_only_while_the_edits_are_those_it_was_made_against(tmp_path: Path) -> None:
    stub = listing_stub()
    queue = make_queue(tmp_path, stub)
    proposals = [
        Proposal(B, "clip", None, 90, 0.9, edits_fingerprint(ROTATE_90)),
        Proposal(C, "clip", None, 90, 0.8, edits_fingerprint([])),
        Proposal(D, "import", None, 90, 0.7),
        Proposal(E, "search"),
    ]
    add_suspects(user_state(tmp_path), proposals, set(), change_mark(user_state(tmp_path)))

    def current() -> dict[str, bool]:
        return {
            entry["asset_id"]: entry["proposal_current"] for entry in queue.page(None, None, "any", 10, 0)["suspects"]
        }

    assert current() == {B: True, C: True, D: False, E: False}
    stub.assets[B].edits = [{"id": "e9", "action": "rotate", "parameters": {"angle": 180}}]
    stub.assets[C].edits = [{"id": "e8", "action": "mirror", "parameters": {"axis": "horizontal"}}]
    assert current() == {B: False, C: False, D: False, E: False}


def test_a_copy_counts_as_paired_where_only_the_other_rows_link_names_it(tmp_path: Path) -> None:
    proposals = [Proposal(A, "duplicates", B, 90, 0.5), Proposal(B, "clip", None, 90, 0.9), Proposal(C, "search")]
    add_suspects(user_state(tmp_path), proposals, set(), change_mark(user_state(tmp_path)))
    queue = make_queue(tmp_path, listing_stub())

    def paired() -> dict[str, bool]:
        return {entry["asset_id"]: entry["paired"] for entry in queue.page(None, None, "any", 10, 0)["suspects"]}

    assert paired() == {A: True, B: True, C: False}
    queue.unpair([B])
    assert paired() == {A: False, B: False, C: False}


def test_unpair_drops_the_turn_the_duplicate_scan_proposed_and_keeps_any_other(tmp_path: Path) -> None:
    proposals = [Proposal(A, "duplicates", B, 90, 0.5), Proposal(B, "clip", A, 270, 0.9, edits_fingerprint([]))]
    add_suspects(user_state(tmp_path), proposals, set(), change_mark(user_state(tmp_path)))
    make_queue(tmp_path, listing_stub()).unpair([A])
    queued = rows(tmp_path)
    assert (queued[A].proposed_turn, queued[A].confidence) == (None, None)
    assert (queued[B].proposed_turn, queued[B].confidence) == (270, 0.9)
    assert queued[B].proposal_fingerprint == edits_fingerprint([])


def test_the_listing_filters_and_pages(tmp_path: Path) -> None:
    stub = listing_stub()
    add_suspects(
        user_state(tmp_path),
        [Proposal(asset, "import", None, 90, 0.1 * n) for n, asset in enumerate((A, B, C, D, E))],
        set(),
        change_mark(user_state(tmp_path)),
    )
    queue = make_queue(tmp_path, stub)
    assert [entry["asset_id"] for entry in queue.page("import", None, "none", 10, 0)["suspects"]] == [E, D, A]
    assert [entry["asset_id"] for entry in queue.page(None, None, "at-most-one", 2, 1)["suspects"]] == [D, B]
    assert queue.page(None, None, "at-most-one", 2, 1)["total"] == 4
    assert queue.page("flag", None, "any", 10, 0) == {
        "total": 0,
        "counts": queue.page(None, None, "any", 1, 0)["counts"],
        "suspects": [],
    }
    queue.dismiss([A])
    assert [entry["asset_id"] for entry in queue.page(None, "dismissed", "any", 10, 0)["suspects"]] == [A]


def test_the_listing_drops_a_row_whose_asset_the_read_no_longer_admits(tmp_path: Path) -> None:
    stub = listing_stub()
    add_suspects(
        user_state(tmp_path), [Proposal(A, "search"), Proposal(B, "search")], set(), change_mark(user_state(tmp_path))
    )
    stub.assets[A].trashed = True
    page = make_queue(tmp_path, stub).page(None, None, "any", 10, 0)
    assert [entry["asset_id"] for entry in page["suspects"]] == [B]
    assert page["counts"]["source"]["search"] == 1


def test_an_empty_queue_reads_nothing_but_the_journal(tmp_path: Path) -> None:
    stub = listing_stub()
    page = make_queue(tmp_path, stub).page(None, None, "none", 10, 0)
    assert page["total"] == 0
    assert stub.read_calls == []


def test_a_fix_shows_whatever_its_outcome_said_and_an_undone_one_shows_pending_again(tmp_path: Path) -> None:
    stub = listing_stub()
    add_suspects(user_state(tmp_path), [Proposal(B, "import", None, 90, 0.5)], set(), change_mark(user_state(tmp_path)))
    queue = make_queue(tmp_path, stub)
    journal_change(tmp_path, B, "unknown", ROTATE_90)
    assert queue.page(None, None, "any", 10, 0)["suspects"][0]["status"] == "fixed"
    stub.assets[B].edits = []
    assert queue.page(None, None, "any", 10, 0)["suspects"][0]["status"] == "pending"


def test_a_queued_image_is_served_only_while_the_read_admits_it(tmp_path: Path) -> None:
    stub = listing_stub()
    add_suspects(user_state(tmp_path), [Proposal(A, "search")], set(), change_mark(user_state(tmp_path)))
    queue = make_queue(tmp_path, stub)
    assert queue.is_queued_image(A)
    assert not queue.is_queued_image(B)
    assert not queue.is_queued_image("../etc")
    stub.assets[A].visibility = "hidden"
    assert not queue.is_queued_image(A)


def test_a_failed_read_raises_read_failed(tmp_path: Path) -> None:
    stub = listing_stub()
    stub.reads_fail = "Reading Immich's database failed: OperationalError"
    with pytest.raises(ReadFailedError):
        make_queue(tmp_path, stub).flag(A)


class FakeConnection:
    """A psycopg connection that answers each query with the rows given for it."""

    def __init__(self, answers: dict[str, list[tuple[Any, ...]]]) -> None:
        self.answers = answers
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def __enter__(self) -> FakeConnection:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...]) -> FakeConnection:
        self.executed.append((sql, params))
        self.last = self.answers[sql]
        return self

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.last

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.last[0] if self.last else None


OWNER = "0c0c0c0c-0c0c-4c0c-8c0c-0c0c0c0c0c0c"


def test_the_postgres_reads_scope_each_query_to_the_resolved_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    from immich_merge import immich_schema

    conn = FakeConnection(
        {
            immich_schema.ORIENTATION_ASSETS_SQL: [(A, 400, 300)],
            immich_schema.DUPLICATE_IMAGES_SQL: [(A, 400, 300, "g1")],
            immich_schema.ORIENTATION_NEWEST_SQL: [(datetime(2025, 1, 2, tzinfo=UTC),)],
            immich_schema.ASSET_EDITS_SQL: [(A, "crop", {"x": 0}), (A, "rotate", {"angle": 90})],
            immich_schema.ASSET_FACE_COUNTS_SQL: [(A, 2)],
            immich_schema.ASSET_FACES_SQL: [(A, B, True), (A, C, None)],
            immich_schema.PHOTOS_BY_SHA1_SQL: [(A, "ab" * 20, "6", 400, 300)],
        }
    )
    monkeypatch.setattr(orientation, "connect_read_only", answering(conn))
    calls: list[int] = []

    def resolve() -> str:
        calls.append(1)
        return OWNER

    reads = orientation.PostgresSuspectReads("postgresql://example.invalid/db", resolve)
    with reads.open() as session:
        assert session.admitted([A]) == {A: (400, 300)}
        assert session.newest_created_at() == datetime(2025, 1, 2, tzinfo=UTC)
        assert session.duplicate_images() == [DuplicateImage(A, 400, 300, "g1")]
        assert session.edits([A]) == {
            A: [{"action": "crop", "parameters": {"x": 0}}, {"action": "rotate", "parameters": {"angle": 90}}]
        }
    with reads.open() as session:
        assert session.face_counts([A]) == {A: 2}
        assert session.faces([A]) == {A: [orientation.AssetFace(B, named=True), orientation.AssetFace(C)]}
        assert session.photos_by_sha1(["ab" * 20]) == {A: Photo("ab" * 20, 6, 400, 300)}
    assert calls == [1, 1]
    assert conn.executed[-1][1] == (OWNER, [bytes.fromhex("ab" * 20)])
    assert all(params[0] == OWNER for _sql, params in conn.executed)


def test_the_postgres_reads_name_a_failed_owner_lookup_or_database(monkeypatch: pytest.MonkeyPatch) -> None:
    import psycopg

    from immich_merge.postgres_source import OwnerLookupError

    def lookup_fails() -> str:
        raise OwnerLookupError("The API key's user could not be looked up", retryable=True)

    with (
        pytest.raises(ReadFailedError, match="could not be looked up"),
        orientation.PostgresSuspectReads("u", lookup_fails).open(),
    ):
        pass
    with (
        pytest.raises(ReadFailedError, match="not a UUID"),
        orientation.PostgresSuspectReads("u", lambda: "nobody").open(),
    ):
        pass

    def refuse(_url: str) -> FakeConnection:
        raise psycopg.OperationalError("down")

    monkeypatch.setattr(orientation, "connect_read_only", refuse)
    with (
        pytest.raises(ReadFailedError, match="OperationalError"),
        orientation.PostgresSuspectReads("u", lambda: OWNER).open(),
    ):
        pass


def test_a_thumbnail_that_is_not_an_image_leaves_its_pair_unscored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = pair_stub()

    def undecodable(_image: object) -> Image.Image:
        return Image.open(io.BytesIO(b"not an image"))

    monkeypatch.setattr(orientation, "_decode", undecodable)
    answer = make_queue(tmp_path, stub).scan_duplicates()
    assert answer["unscored"] == 1


def test_the_queue_table_rejects_a_turn_that_is_not_a_quarter_turn(tmp_path: Path) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        add_suspects(
            user_state(tmp_path), [Proposal(A, "import", None, 0, 0.5)], set(), change_mark(user_state(tmp_path))
        )


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ((None, "6", 4000, 3000), (None, 6, 4000, 3000)),
        (("ab", None, 4000, 3000), ("ab", 1, 4000, 3000)),
        (("ab", "", 4000, 3000), ("ab", 1, 4000, 3000)),
        (("ab", "9", 4000, 3000), ("ab", None, 4000, 3000)),
        (("ab", "Horizontal", 4000, 3000), ("ab", None, 4000, 3000)),
        (("ab", "6", None, None), ("ab", None, None, None)),
        (("ab", None, 0, 3000), ("ab", None, None, 3000)),
    ],
)
def test_a_photos_identity_keeps_only_an_orientation_and_a_size_it_can_trust(
    given: tuple[str | None, str | None, int | None, int | None],
    kept: tuple[str | None, int | None, int | None, int | None],
) -> None:
    assert orientation.photo_identity(*given) == state.Photo(*kept)


@pytest.mark.parametrize(
    ("prompt", "stored"),
    [(orientation.SEARCH_PRESETS[0], orientation.SEARCH_PRESETS[0]), ("a person at a lake", "custom")],
)
def test_a_search_result_names_only_a_built_in_prompt_as_its_detector(tmp_path: Path, prompt: str, stored: str) -> None:
    stub = make_stub({A: StubAsset()})
    stub.smart_results = [A]
    queue = make_queue(tmp_path, stub)
    queue.search(prompt, 5)
    queue.dismiss([A])
    (record,), _ = state.list_decisions(user_state(tmp_path), 0, 10)
    assert record["detail"]["proposed"] == {
        "source": "search",
        "turn": None,
        "confidence": None,
        "edits_fingerprint": None,
        "detector": {"name": "search", "prompt": stored},
    }


def test_a_row_takes_the_detector_of_the_turn_it_takes_and_a_live_change_clears_it(tmp_path: Path) -> None:
    def detector() -> Any:
        stored = rows(tmp_path)[A].detector_json
        return None if stored is None else json.loads(stored)["name"]

    def add(proposal: Proposal) -> None:
        add_suspects(user_state(tmp_path), [proposal], set(), change_mark(user_state(tmp_path)))

    add(Proposal(A, "search", detector={"name": "search"}))
    add(Proposal(A, "duplicates", B, detector={"name": "duplicates"}))
    assert detector() == "search"
    add(Proposal(A, "clip", None, 90, 0.9, "f", {"name": "clip"}))
    assert detector() == "clip"
    state.journal_change(
        user_state(tmp_path), NewChange(None, A, "live", [], ROTATE_90, "x", [], "sent"), clear_proposal=True
    )
    assert detector() is None


UNEDITED = edits_fingerprint([])
EDITED = edits_fingerprint(ROTATE_90)


def judge(
    user: state.UserState,
    asset: str,
    *,
    revision: str = "r1",
    place: float = 0.5,
    model: str | None = UNEDITED,
    clip: str | None = UNEDITED,
    source: str = "rotation",
) -> None:
    """A queued photo with the opinions of both detectors, `None` leaving a detector's out."""
    add_suspects(user, [Proposal(asset, source, None, 90, 0.9)], set(), change_mark(user))
    detail = {"name": "rotation", "revision": revision, "position": place, "above_threshold": True}
    opinions = [
        state.Opinion(asset, name, 90, 0.9, fingerprint, own)
        for name, fingerprint, own in (("rotation", model, detail), ("clip", clip, {"name": "clip"}))
        if fingerprint is not None
    ]
    state.record_upright_opinions(user, opinions, set(), change_mark(user))


def compared(queue: Orientation, *filters: Any) -> tuple[list[str], int, int]:
    """The listed ids, the total, and the compared count of a page that takes only the compared suspects."""
    source, status, faces, limit, offset = filters or (None, None, "any", 10, 0)
    page = queue.page(source, status, faces, limit, offset, compared=True)
    return [entry["asset_id"] for entry in page["suspects"]], page["total"], page["counts"]["compared"]


@pytest.mark.parametrize(
    "failing",
    [{"revision": "r0"}, {"place": 0.6}, {"model": EDITED}, {"model": None}, {"clip": EDITED}, {"clip": None}],
)
def test_a_suspect_is_compared_only_where_every_condition_holds(tmp_path: Path, failing: dict[str, Any]) -> None:
    user = user_state(tmp_path)
    judge(user, A)
    judge(user, D, **failing)
    state.advance_rotation_mark(user, "r1", 0.5)
    assert compared(make_queue(tmp_path, listing_stub())) == ([A], 1, 1)


def test_nothing_is_compared_without_a_rotation_mark_or_an_opinion(tmp_path: Path) -> None:
    user = user_state(tmp_path)
    judge(user, A)
    add_suspects(user, [Proposal(D, "search")], set(), change_mark(user))
    queue = make_queue(tmp_path, listing_stub())
    assert compared(queue) == ([], 0, 0)
    state.advance_rotation_mark(user, "r1", 0.1)
    assert compared(queue) == ([], 0, 0)
    assert queue.page(None, None, "any", 10, 0)["total"] == 2


def test_a_pending_suspect_edited_since_both_judged_it_is_not_compared(tmp_path: Path) -> None:
    user = user_state(tmp_path)
    judge(user, A)
    judge(user, B)
    state.advance_rotation_mark(user, "r1", 0.5)
    queue = make_queue(tmp_path, listing_stub())
    assert compared(queue) == ([A], 1, 1)
    queue.dismiss([B])
    assert compared(queue) == ([A], 1, 1)
    queue.dismiss([A])
    assert compared(queue) == ([], 0, 0)


def test_the_compared_filter_combines_with_the_others_and_pages(tmp_path: Path) -> None:
    user = user_state(tmp_path)
    judge(user, A, source="clip")
    judge(user, C)
    judge(user, D)
    judge(user, E, clip=None)
    state.advance_rotation_mark(user, "r1", 0.5)
    queue = make_queue(tmp_path, listing_stub())
    queue.dismiss([D])
    assert compared(queue) == ([C, A], 2, 2)
    assert compared(queue, None, None, "any", 1, 1) == ([A], 2, 2)
    assert compared(queue, "rotation", None, "any", 10, 0) == ([C], 1, 1)
    assert compared(queue, None, "pending", "any", 10, 0) == ([C, A], 2, 2)
    assert compared(queue, None, "dismissed", "any", 10, 0) == ([], 0, 0)
    assert compared(queue, None, None, "none", 10, 0) == ([A], 1, 1)
    unfiltered = queue.page("rotation", "pending", "any", 10, 0)
    assert (unfiltered["total"], unfiltered["counts"]["compared"]) == (2, 1)


def test_another_owners_opinions_never_make_a_suspect_compared(tmp_path: Path) -> None:
    mine, theirs = user_state(tmp_path), state.UserState(tmp_path, "another-owner")
    judge(mine, A, model=None, clip=None)
    judge(mine, D, clip=None)
    judge(theirs, A)
    judge(theirs, D)
    state.advance_rotation_mark(mine, "r1", 0.5)
    state.advance_rotation_mark(theirs, "r1", 0.5)
    assert compared(make_queue(tmp_path, listing_stub())) == ([], 0, 0)
