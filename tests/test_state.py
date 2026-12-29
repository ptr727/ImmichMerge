import itertools
import json
import multiprocessing
import shutil
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Barrier
from pathlib import Path
from typing import Any

import pytest
from support import user_state

from immich_merge import state
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.state import (
    MIGRATIONS,
    UNCLAIMED,
    ChangeMark,
    EditChange,
    NewChange,
    Proposal,
    TurnItem,
    accept_turn,
    accepted_turns,
    add_suspects,
    asset_changes,
    change_mark,
    clip_checked_ids,
    clip_classifier,
    finish_merge,
    flag_suspect,
    get_merge,
    interrupt_open_merges,
    is_queued,
    latest_clip_classifier,
    list_merges,
    open_state,
    record_clip_check,
    record_upright_opinions,
    remove_turns,
    replace_bulk_turns,
    save_merge_results,
    schedule_watermark,
    set_schedule_watermark,
    set_suspect_status,
    start_merge,
    store_clip_classifier,
    suspects,
)


def columns_of(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def at_version(conn: sqlite3.Connection, newest: int) -> None:
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    for version, script in enumerate(MIGRATIONS[:newest], start=1):
        conn.executescript(f"BEGIN;{script}INSERT INTO schema_version (version) VALUES ({version});COMMIT;")


def test_migration_is_idempotent(tmp_path: Path) -> None:
    open_state(tmp_path).close()
    conn = open_state(tmp_path)
    versions = [row[0] for row in conn.execute("SELECT version FROM schema_version")]
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    conn.close()
    assert versions == list(range(1, len(MIGRATIONS) + 1))
    assert {
        "merge_journal",
        "immich_config_changes",
        "settings_audit",
        "orientation_suspects",
        "asset_edit_changes",
        "immich_job_requests",
        "orientation_schedule",
        "clip_classifiers",
        "clip_checks",
    } <= tables


def test_migration_two_adds_the_journal_columns(tmp_path: Path) -> None:
    with closing(open_state(tmp_path)) as conn:
        columns = columns_of(conn, "merge_journal")
    assert columns[:8] == [
        "id",
        "created_at",
        "anchor_person_id",
        "payload_json",
        "outcome",
        "mode",
        "finished_at",
        "results_json",
    ]


def test_migration_two_upgrades_a_version_one_database(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "state.db")
    at_version(conn, 1)
    conn.execute("INSERT INTO merge_journal (anchor_person_id, payload_json) VALUES ('a', '{}')")
    conn.commit()
    conn.close()
    with closing(open_state(tmp_path)) as upgraded:
        row = upgraded.execute(
            "SELECT anchor_person_id, payload_json, mode, finished_at, results_json FROM merge_journal"
        ).fetchone()
    assert row == ("a", "{}", None, None, None)


def test_journal_lifecycle(tmp_path: Path) -> None:
    journal_id, created = start_merge(user_state(tmp_path), "anchor", {"before": 1}, "live", {"done": 0})
    row = get_merge(user_state(tmp_path), journal_id)
    assert row is not None
    assert (row["outcome"], row["mode"], row["created_at"], row["results"]) == (None, "live", created, {"done": 0})
    save_merge_results(user_state(tmp_path), journal_id, {"done": 2})
    finished = finish_merge(user_state(tmp_path), journal_id, "completed", {"done": 3})
    row = get_merge(user_state(tmp_path), journal_id)
    assert row is not None
    assert (row["outcome"], row["finished_at"], row["results"]) == ("completed", finished, {"done": 3})
    assert "payload" not in row
    assert [item["journal_id"] for item in list_merges(user_state(tmp_path))] == [journal_id]


def test_interrupt_sweep_marks_only_open_rows(tmp_path: Path) -> None:
    open_id, _ = start_merge(user_state(tmp_path), "a", {}, "live", {})
    done_id, _ = start_merge(user_state(tmp_path), "b", {}, "dry_run", {})
    finish_merge(user_state(tmp_path), done_id, "simulated", {})
    assert interrupt_open_merges(tmp_path) == 1
    outcomes = {item["journal_id"]: item["outcome"] for item in list_merges(user_state(tmp_path))}
    assert outcomes == {open_id: "interrupted", done_id: "simulated"}
    assert interrupt_open_merges(tmp_path) == 0


def test_interrupt_sweep_lists_the_faces_and_people_never_sent(tmp_path: Path) -> None:
    payload = {"people": [{"id": "p1"}, {"id": "p2"}, {"id": "p3"}], "faces": [{"id": "f1"}, {"id": "f2"}]}
    results = {"merged": [{"id": "p1", "kind": "person"}], "in_flight": [{"id": "p2", "kind": "person"}]}
    journal_id, _ = start_merge(user_state(tmp_path), "a", payload, "live", results)
    assert interrupt_open_merges(tmp_path) == 1
    row = get_merge(user_state(tmp_path), journal_id)
    assert row is not None
    assert row["results"]["in_flight"] == [{"id": "p2", "kind": "person"}]
    assert row["results"]["unsent"] == [
        {"id": "p3", "kind": "person"},
        {"id": "f1", "kind": "face"},
        {"id": "f2", "kind": "face"},
    ]


def test_interrupt_sweep_leaves_a_missing_database_uncreated(tmp_path: Path) -> None:
    assert interrupt_open_merges(tmp_path / "none") == 0
    assert state.unknown_pending_job_requests(tmp_path / "none") == 0
    assert not (tmp_path / "none").exists()


def test_the_job_request_sweep_sets_only_pending_requests_unknown_after_any_detail(tmp_path: Path) -> None:
    pending = state.journal_job_request(user_state(tmp_path), state.DETECTION_JOB, ["a"], "live", None, "pending")
    simulated = state.journal_job_request(
        user_state(tmp_path), state.DETECTION_JOB, ["b"], "dry_run", "4.0.0", "simulated"
    )
    with closing(open_state(tmp_path)) as conn, conn:
        conn.execute("UPDATE immich_job_requests SET detail = 'earlier' WHERE id = ?", (pending,))
    assert state.unknown_pending_job_requests(tmp_path) == 1
    assert state.unknown_pending_job_requests(tmp_path) == 0
    first, second = state.job_requests(user_state(tmp_path), [simulated, pending])
    assert (first.outcome, first.detail, first.immich_version) == (
        "unknown",
        "earlier; interrupted before Immich answered",
        None,
    )
    assert (second.outcome, second.detail, second.asset_ids) == ("simulated", None, ["b"])


def test_migration_three_adds_the_orientation_tables_and_the_run_kind(tmp_path: Path) -> None:
    with closing(open_state(tmp_path)) as conn:
        assert columns_of(conn, "merge_journal")[-2:] == ["kind", "owner_id"]
        assert columns_of(conn, "orientation_suspects") == [
            "owner_id",
            "asset_id",
            "source",
            "pair_asset_id",
            "proposed_turn",
            "confidence",
            "status",
            "created_at",
            "updated_at",
            "proposal_fingerprint",
            "detector_json",
        ]
        assert columns_of(conn, "asset_edit_changes") == [
            "id",
            "run_id",
            "created_at",
            "asset_id",
            "mode",
            "before_json",
            "after_json",
            "baseline_sha256",
            "ready_at",
            "face_ids_json",
            "outcome",
            "detail",
            "undo_of",
            "owner_id",
        ]
        assert columns_of(conn, "immich_job_requests") == [
            "id",
            "created_at",
            "name",
            "asset_ids_json",
            "mode",
            "immich_version",
            "outcome",
            "detail",
            "owner_id",
        ]


def test_migration_three_makes_every_existing_journal_row_a_merge(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "state.db")
    at_version(conn, 2)
    conn.execute("INSERT INTO merge_journal (anchor_person_id, payload_json, outcome) VALUES ('a', '{}', 'completed')")
    conn.execute("INSERT INTO merge_journal (anchor_person_id, payload_json) VALUES ('b', '{}')")
    conn.commit()
    conn.close()
    with closing(open_state(tmp_path)) as upgraded:
        rows = upgraded.execute("SELECT anchor_person_id, outcome, kind FROM merge_journal ORDER BY id").fetchall()
        versions = [row[0] for row in upgraded.execute("SELECT version FROM schema_version")]
    assert rows == [("a", "completed", "merge"), ("b", None, "merge")]
    assert versions == list(range(1, len(MIGRATIONS) + 1))


def test_the_schedule_watermark_is_none_until_stored_and_then_replaced(tmp_path: Path) -> None:
    assert schedule_watermark(user_state(tmp_path)) is None
    set_schedule_watermark(user_state(tmp_path), "2025-01-01T00:00:00.000Z")
    assert schedule_watermark(user_state(tmp_path)) == "2025-01-01T00:00:00.000Z"
    set_schedule_watermark(user_state(tmp_path), "2025-02-01T00:00:00.000Z")
    assert schedule_watermark(user_state(tmp_path)) == "2025-02-01T00:00:00.000Z"
    with closing(open_state(tmp_path)) as conn:
        assert conn.execute("SELECT count(*) FROM orientation_schedule").fetchone() == (1,)


def test_a_merge_started_after_migration_three_is_a_merge(tmp_path: Path) -> None:
    journal_id, _ = start_merge(user_state(tmp_path), "anchor", {}, "live", {})
    with closing(open_state(tmp_path)) as conn:
        assert conn.execute("SELECT kind FROM merge_journal WHERE id = ?", (journal_id,)).fetchone() == ("merge",)


def test_a_run_of_another_kind_is_journaled_and_listed_by_its_kind(tmp_path: Path) -> None:
    merge_id, _ = start_merge(user_state(tmp_path), "anchor", {}, "live", {})
    other_id, _ = start_merge(user_state(tmp_path), None, {"items": 1}, "dry_run", {"done": 0}, kind="other")
    other = get_merge(user_state(tmp_path), other_id)
    assert other is not None
    assert (other["kind"], other["anchor_id"], other["mode"]) == ("other", None, "dry_run")
    assert [row["journal_id"] for row in list_merges(user_state(tmp_path))] == [merge_id]
    assert [row["journal_id"] for row in list_merges(user_state(tmp_path), kind="other")] == [other_id]
    assert list_merges(user_state(tmp_path), kind="none") == []


def test_the_interrupt_sweep_closes_every_kind_by_its_own_hook(tmp_path: Path) -> None:
    payload = {"people": [{"id": "p1"}], "faces": []}
    merge_id, _ = start_merge(user_state(tmp_path), "a", payload, "live", {})
    hooked_id, _ = start_merge(user_state(tmp_path), None, {"items": ["x"]}, "live", {"done": 1}, kind="hooked")
    plain_id, _ = start_merge(user_state(tmp_path), None, {}, "live", {"done": 2}, kind="plain")
    seen: list[tuple[int, dict[str, object], dict[str, object]]] = []

    def hook(
        conn: sqlite3.Connection, owner: str, journal_id: int, payload: dict[str, object], results: dict[str, object]
    ) -> dict[str, object]:
        assert owner == UNCLAIMED
        seen.append((journal_id, payload, results))
        conn.execute("INSERT INTO settings_audit (created_at, before_json, after_json) VALUES ('t', '{}', '{}')")
        return {**results, "swept": True}

    assert interrupt_open_merges(tmp_path, {"merge": state.sweep_merge, "hooked": hook}) == 3
    assert seen == [(hooked_id, {"items": ["x"]}, {"done": 1})]
    rows = {
        row["journal_id"]: row
        for kind in ("merge", "hooked", "plain")
        for row in list_merges(user_state(tmp_path), kind=kind)
    }
    assert {journal_id: row["outcome"] for journal_id, row in rows.items()} == dict.fromkeys(
        (merge_id, hooked_id, plain_id), "interrupted"
    )
    assert rows[merge_id]["results"]["unsent"] == [{"id": "p1", "kind": "person"}]
    assert rows[hooked_id]["results"] == {"done": 1, "swept": True}
    assert rows[plain_id]["results"] == {"done": 2}
    with closing(open_state(tmp_path)) as conn:
        assert conn.execute("SELECT count(*) FROM settings_audit").fetchone() == (1,)


def test_the_default_interrupt_sweep_closes_another_kind_without_a_hook(tmp_path: Path) -> None:
    journal_id, _ = start_merge(
        user_state(tmp_path), None, {"people": [{"id": "p1"}]}, "live", {"done": 3}, kind="other"
    )
    assert interrupt_open_merges(tmp_path) == 1
    row = get_merge(user_state(tmp_path), journal_id)
    assert row is not None
    assert (row["outcome"], row["results"]) == ("interrupted", {"done": 3})


def test_the_suspect_queue_stores_only_a_pending_or_dismissed_status_and_a_quarter_turn(tmp_path: Path) -> None:
    insert = (
        "INSERT INTO orientation_suspects (owner_id, asset_id, source, proposed_turn, status, created_at, updated_at) "
        "VALUES ('', ?, 'flag', ?, ?, 't', 't')"
    )
    with closing(open_state(tmp_path)) as conn, conn:
        conn.execute(insert, ("a", 90, "pending"))
        conn.execute(insert, ("b", None, "dismissed"))
        for asset_id, turn, status in (("c", 90, "fixed"), ("d", 45, "pending"), ("e", 0, "pending")):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(insert, (asset_id, turn, status))


ASSET_A = "a0000000-0000-4000-8000-000000000001"
ASSET_B = "b0000000-0000-4000-8000-000000000002"
ASSET_C = "c0000000-0000-4000-8000-000000000003"
ROTATE_90 = [{"action": "rotate", "parameters": {"angle": 90}}]


def journal_change(
    config_dir: Path, asset_id: str, outcome: str, after: object = ROTATE_90, undo_of: int | None = None
) -> int:
    """A change row as the apply and undo runs journal it, which a later phase writes."""
    with closing(open_state(config_dir)) as conn, conn:
        cursor = conn.execute(
            "INSERT INTO asset_edit_changes (asset_id, after_json, outcome, undo_of) VALUES (?, ?, ?, ?)",
            (asset_id, json.dumps(after), outcome, undo_of),
        )
        return int(cursor.lastrowid or 0)


def no_changes() -> ChangeMark:
    return ChangeMark(0, frozenset())


def test_a_new_proposal_adds_a_pending_row(tmp_path: Path) -> None:
    counts = add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "import", None, 90, 0.5)], set(), no_changes())
    assert (counts.added, counts.updated, counts.kept) == (1, 0, 0)
    (row,) = suspects(user_state(tmp_path))
    assert (row.asset_id, row.source, row.proposed_turn, row.confidence, row.status) == (
        ASSET_A,
        "import",
        90,
        0.5,
        "pending",
    )
    assert is_queued(user_state(tmp_path), ASSET_A)
    assert not is_queued(user_state(tmp_path), ASSET_B)


def test_a_pending_row_takes_a_turn_only_where_it_has_none_and_with_it_the_source(tmp_path: Path) -> None:
    add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "search")], set(), no_changes())
    counts = add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "import", None, 180, 0.7)], set(), no_changes())
    assert counts.updated == 1
    (row,) = suspects(user_state(tmp_path))
    assert (row.source, row.proposed_turn, row.confidence) == ("import", 180, 0.7)
    counts = add_suspects(
        user_state(tmp_path), [Proposal(ASSET_A, "duplicates", ASSET_B, 270, 0.9)], set(), no_changes()
    )
    assert counts.updated == 1
    (row,) = suspects(user_state(tmp_path))
    assert (row.source, row.proposed_turn, row.confidence, row.pair_asset_id) == ("import", 180, 0.7, ASSET_B)
    counts = add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "search")], set(), no_changes())
    assert (counts.added, counts.updated, counts.kept) == (0, 0, 1)


def fingerprints(config_dir: Path) -> dict[str, str | None]:
    return {row.asset_id: row.proposal_fingerprint for row in suspects(user_state(config_dir))}


def test_a_turn_brings_its_edit_fingerprint_and_a_later_proposal_replaces_neither(tmp_path: Path) -> None:
    add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "search", edits_fingerprint="unused")], set(), no_changes())
    assert fingerprints(tmp_path) == {ASSET_A: None}
    add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "clip", None, 90, 0.9, "first")], set(), no_changes())
    assert fingerprints(tmp_path) == {ASSET_A: "first"}
    add_suspects(
        user_state(tmp_path), [Proposal(ASSET_A, "duplicates", ASSET_B, 270, 0.9, "second")], set(), no_changes()
    )
    assert fingerprints(tmp_path) == {ASSET_A: "first"}


def test_a_flag_and_a_live_change_clear_the_fingerprint_with_the_proposal(tmp_path: Path) -> None:
    proposals = [Proposal(each, "clip", None, 90, 0.9, "made-against") for each in (ASSET_A, ASSET_B)]
    add_suspects(user_state(tmp_path), proposals, set(), no_changes())
    flag_suspect(user_state(tmp_path), ASSET_A, "flag")
    change = NewChange(None, ASSET_B, "live", [], ROTATE_90, "baseline", [], "sent")
    state.journal_change(user_state(tmp_path), change, clear_proposal=True)
    assert fingerprints(tmp_path) == {ASSET_A: None, ASSET_B: None}


def test_migration_six_takes_an_earlier_clip_turn_as_made_against_no_edits(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        at_version(conn, 5)
        conn.executemany(
            "INSERT INTO orientation_suspects (asset_id, source, proposed_turn, status, created_at, updated_at) "
            "VALUES (?, ?, ?, 'pending', 'then', 'then')",
            [("a", "clip", 90), ("b", "clip", None), ("c", "duplicates", 90)],
        )
        conn.commit()
    assert fingerprints(tmp_path) == {"a": edits_fingerprint([]), "b": None, "c": None}


def test_a_source_never_changes_a_dismissed_or_fixed_row(tmp_path: Path) -> None:
    add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "search"), Proposal(ASSET_B, "search")], set(), no_changes())
    assert set_suspect_status(user_state(tmp_path), [ASSET_A], "dismissed", set(), {}, no_changes()) == [ASSET_A]
    counts = add_suspects(
        user_state(tmp_path),
        [Proposal(ASSET_A, "import", None, 90, 1.0), Proposal(ASSET_B, "import", None, 90, 1.0)],
        {ASSET_B},
        no_changes(),
    )
    assert (counts.added, counts.updated, counts.kept) == (0, 0, 2)
    assert [row.proposed_turn for row in suspects(user_state(tmp_path))] == [None, None]


def test_a_source_keeps_a_row_that_a_change_journaled_since_its_mark_is_for(tmp_path: Path) -> None:
    """An apply journaled between a source's read of the edits and its write may land, so the write keeps the row."""
    add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "search"), Proposal(ASSET_B, "search")], set(), no_changes())
    mark = change_mark(user_state(tmp_path))
    journal_change(tmp_path, ASSET_A, "verified")
    journal_change(tmp_path, ASSET_B, "simulated")
    counts = add_suspects(
        user_state(tmp_path),
        [Proposal(ASSET_A, "import", None, 90, 1.0), Proposal(ASSET_B, "import", None, 90, 1.0)],
        set(),
        mark,
    )
    assert (counts.updated, counts.kept) == (1, 1)
    assert {row.asset_id: row.proposed_turn for row in suspects(user_state(tmp_path))} == {ASSET_A: None, ASSET_B: 90}


def test_a_change_still_sent_at_the_mark_keeps_its_row_after_it_finishes(tmp_path: Path) -> None:
    add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "search")], set(), no_changes())
    change = journal_change(tmp_path, ASSET_A, "sent")
    mark = change_mark(user_state(tmp_path))
    assert mark == ChangeMark(change, frozenset({ASSET_A}))
    with closing(open_state(tmp_path)) as conn, conn:
        conn.execute("UPDATE asset_edit_changes SET outcome = 'not applied' WHERE id = ?", (change,))
    counts = add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "import", None, 90, 1.0)], set(), mark)
    assert counts.kept == 1


def test_a_change_that_finishes_while_the_mark_is_read_cannot_slip_past_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    change = journal_change(tmp_path, ASSET_A, "sent")
    finished: list[bool] = []
    real_open = state.open_state

    def finish_between_the_reads(statement: str) -> None:
        if "outcome = 'sent'" not in statement or finished:
            return
        with closing(sqlite3.connect(tmp_path / "state.db", timeout=0)) as other:
            try:
                with other:
                    other.execute("UPDATE asset_edit_changes SET outcome = 'not applied' WHERE id = ?", (change,))
                finished.append(True)
            except sqlite3.OperationalError:
                finished.append(False)

    def traced(config_dir: Path) -> sqlite3.Connection:
        conn = real_open(config_dir)
        conn.set_trace_callback(finish_between_the_reads)
        return conn

    monkeypatch.setattr(state, "open_state", traced)
    mark = change_mark(user_state(tmp_path))
    assert finished == [False]
    assert mark == ChangeMark(change, frozenset({ASSET_A}))


def test_a_failed_write_rolls_the_whole_source_back(tmp_path: Path) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        add_suspects(
            user_state(tmp_path),
            [Proposal(ASSET_A, "search"), Proposal(ASSET_B, "import", None, 45, 1.0)],
            set(),
            no_changes(),
        )
    assert suspects(user_state(tmp_path)) == []
    add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "search"), Proposal(ASSET_B, "search")], set(), no_changes())
    with pytest.raises(sqlite3.IntegrityError):
        set_suspect_status(user_state(tmp_path), [ASSET_A, ASSET_B], "gone", set(), {}, no_changes())
    assert {row.status for row in suspects(user_state(tmp_path))} == {"pending"}


def test_a_flag_adds_a_row_or_returns_one_to_pending_without_its_proposal(tmp_path: Path) -> None:
    assert flag_suspect(user_state(tmp_path), ASSET_A, "flag")
    add_suspects(user_state(tmp_path), [Proposal(ASSET_B, "import", None, 90, 0.4)], set(), no_changes())
    set_suspect_status(user_state(tmp_path), [ASSET_B], "dismissed", set(), {}, no_changes())
    assert not flag_suspect(user_state(tmp_path), ASSET_B, "flag")
    rows = {row.asset_id: row for row in suspects(user_state(tmp_path))}
    assert (rows[ASSET_A].source, rows[ASSET_A].status, rows[ASSET_A].proposed_turn) == ("flag", "pending", None)
    assert (rows[ASSET_B].source, rows[ASSET_B].status, rows[ASSET_B].proposed_turn, rows[ASSET_B].confidence) == (
        "import",
        "pending",
        None,
        None,
    )


def test_a_status_change_skips_a_blocked_asset_and_one_whose_partner_changed_since_the_mark(tmp_path: Path) -> None:
    add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "search"), Proposal(ASSET_B, "search")], set(), no_changes())
    assert set_suspect_status(user_state(tmp_path), [ASSET_A, ASSET_B], "dismissed", {ASSET_A}, {}, no_changes()) == [
        ASSET_B
    ]
    assert set_suspect_status(user_state(tmp_path), [ASSET_B], "dismissed", set(), {}, no_changes()) == []
    mark = change_mark(user_state(tmp_path))
    journal_change(tmp_path, ASSET_A, "sent")
    assert set_suspect_status(user_state(tmp_path), [ASSET_B], "pending", set(), {ASSET_B: {ASSET_A}}, mark) == []
    assert set_suspect_status(user_state(tmp_path), [ASSET_B], "pending", set(), {}, mark) == [ASSET_B]


def held_turns(config_dir: Path) -> list[tuple[str, int, bool]]:
    return [(each.asset_id, each.turn, each.bulk) for each in accepted_turns(user_state(config_dir))]


def test_accepted_turns_keep_their_order_and_a_new_turn_moves_its_asset_last(tmp_path: Path) -> None:
    add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "search"), Proposal(ASSET_B, "search")], set(), no_changes())
    assert accept_turn(user_state(tmp_path), TurnItem(ASSET_A, 90, "f"))
    assert accept_turn(user_state(tmp_path), TurnItem(ASSET_B, 180, "f"))
    assert accept_turn(user_state(tmp_path), TurnItem(ASSET_A, 90, "f"))
    assert held_turns(tmp_path) == [(ASSET_A, 90, False), (ASSET_B, 180, False)]
    first = accepted_turns(user_state(tmp_path))[0]
    assert accept_turn(user_state(tmp_path), TurnItem(ASSET_A, 270, "f"))
    assert held_turns(tmp_path) == [(ASSET_B, 180, False), (ASSET_A, 270, False)]
    state.drop_turns(user_state(tmp_path), [first])
    assert held_turns(tmp_path) == [(ASSET_B, 180, False), (ASSET_A, 270, False)]
    assert remove_turns(user_state(tmp_path), [ASSET_A, ASSET_B]) == 2
    assert accept_turn(user_state(tmp_path), TurnItem(ASSET_A, 90, "f"))
    assert accepted_turns(user_state(tmp_path))[0].id > first.id + 2


@pytest.mark.parametrize(("bulk", "bulk_again"), [(False, False), (True, False), (False, True)])
def test_a_turn_accepted_again_since_a_read_outlives_that_reads_drop(
    tmp_path: Path, bulk: bool, bulk_again: bool
) -> None:
    add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "search"), Proposal(ASSET_B, "search")], set(), no_changes())
    if bulk:
        replace_bulk_turns(user_state(tmp_path), [TurnItem(ASSET_A, 90, "f"), TurnItem(ASSET_B, 90, "f")])
    else:
        assert accept_turn(user_state(tmp_path), TurnItem(ASSET_A, 90, "f"))
        assert accept_turn(user_state(tmp_path), TurnItem(ASSET_B, 90, "f"))
    read = accepted_turns(user_state(tmp_path))
    if bulk_again:
        replace_bulk_turns(user_state(tmp_path), [TurnItem(ASSET_A, 90, "f")])
    else:
        assert accept_turn(user_state(tmp_path), TurnItem(ASSET_A, 90, "f"))
    state.drop_turns(user_state(tmp_path), read)
    assert held_turns(tmp_path) == [(ASSET_A, 90, False)]
    assert accepted_turns(user_state(tmp_path))[0].id == read[0].id
    state.drop_turns(user_state(tmp_path), accepted_turns(user_state(tmp_path)))
    assert held_turns(tmp_path) == []


def test_migration_ten_keeps_each_accepted_turn_and_counts_it_once(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        at_version(conn, 9)
        conn.execute(
            "INSERT INTO accepted_turns (asset_id, turn, edits_fingerprint, bulk, accepted_at) "
            "VALUES (?, 90, 'f', 1, 'then')",
            (ASSET_A,),
        )
        conn.commit()
    assert accepted_turns(user_state(tmp_path)) == [state.AcceptedTurn(ASSET_A, 90, "f", 1, True, 1)]


def test_a_turn_needs_a_pending_row_and_a_dismissal_takes_it_away(tmp_path: Path) -> None:
    assert not accept_turn(user_state(tmp_path), TurnItem(ASSET_A, 90, "f"))
    add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "search")], set(), no_changes())
    assert accept_turn(user_state(tmp_path), TurnItem(ASSET_A, 90, "f"))
    set_suspect_status(user_state(tmp_path), [ASSET_A], "dismissed", set(), {}, no_changes())
    assert not accept_turn(user_state(tmp_path), TurnItem(ASSET_A, 90, "f"))
    replace_bulk_turns(user_state(tmp_path), [TurnItem(ASSET_A, 90, "f")])
    set_suspect_status(user_state(tmp_path), [ASSET_A], "pending", set(), {}, no_changes())
    assert held_turns(tmp_path) == []


def test_a_bulk_accept_replaces_only_the_turns_an_earlier_one_took(tmp_path: Path) -> None:
    add_suspects(
        user_state(tmp_path), [Proposal(each, "clip") for each in (ASSET_A, ASSET_B, "c")], set(), no_changes()
    )
    accept_turn(user_state(tmp_path), TurnItem(ASSET_A, 270, "f"))
    replace_bulk_turns(user_state(tmp_path), [TurnItem(each, 90, "f") for each in (ASSET_A, ASSET_B, "c")])
    assert held_turns(tmp_path) == [(ASSET_A, 270, False), (ASSET_B, 90, True), ("c", 90, True)]
    accept_turn(user_state(tmp_path), TurnItem(ASSET_B, 90, "f"))
    replace_bulk_turns(user_state(tmp_path), [])
    assert held_turns(tmp_path) == [(ASSET_A, 270, False), (ASSET_B, 90, False)]


@pytest.mark.parametrize(
    ("outcome", "spent"),
    [("verified", True), ("unknown", True), ("refused", False), ("not applied", False), ("mismatch", False)],
)
def test_only_a_landed_outcome_spends_the_turn_it_applied(tmp_path: Path, outcome: str, spent: bool) -> None:
    add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "search"), Proposal(ASSET_B, "search")], set(), no_changes())
    accept_turn(user_state(tmp_path), TurnItem(ASSET_A, 90, "f"))
    accept_turn(user_state(tmp_path), TurnItem(ASSET_B, 90, "f"))
    change = journal_change(tmp_path, ASSET_A, "sent")
    state.set_change_outcome(user_state(tmp_path), change, outcome, None, TurnItem(ASSET_A, 180, "f"))
    assert len(held_turns(tmp_path)) == 2
    state.set_change_outcome(user_state(tmp_path), change, outcome, None, TurnItem(ASSET_A, 90, "f"))
    assert held_turns(tmp_path) == ([] if spent else [(ASSET_A, 90, False)]) + [(ASSET_B, 90, False)]


def test_the_reverse_person_pair_lookup_reads_the_dismissals_through_an_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run: list[str] = []

    def traced(config_dir: Path) -> sqlite3.Connection:
        conn = open_state(config_dir)
        conn.set_trace_callback(run.append)
        return conn

    monkeypatch.setattr(state, "open_state", traced)
    state.dismissed_for(user_state(tmp_path), "x")
    (statement,) = [each for each in run if "FROM dismissals" in each]
    with closing(open_state(tmp_path)) as conn:
        plan = [str(row[3]) for row in conn.execute(f"EXPLAIN QUERY PLAN {statement}")]
    assert any("dismissals_candidate" in step for step in plan), plan


def test_the_opinions_of_named_photos_are_found_by_the_primary_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run: list[str] = []

    def traced(config_dir: Path) -> sqlite3.Connection:
        conn = open_state(config_dir)
        conn.set_trace_callback(run.append)
        return conn

    monkeypatch.setattr(state, "open_state", traced)
    state.turn_opinions(user_state(tmp_path), [ASSET_A])
    (statement,) = [each for each in run if "FROM turn_opinions" in each]
    with closing(open_state(tmp_path)) as conn:
        plan = [str(row[3]) for row in conn.execute(f"EXPLAIN QUERY PLAN {statement}")]
    assert any("sqlite_autoindex_turn_opinions_1 (owner_id=? AND asset_id=?)" in step for step in plan), plan


def test_landed_changes_are_those_that_may_have_reached_immich_newest_first(tmp_path: Path) -> None:
    first = journal_change(tmp_path, ASSET_A, "verified")
    journal_change(tmp_path, ASSET_A, "refused")
    journal_change(tmp_path, ASSET_A, "simulated")
    journal_change(tmp_path, ASSET_A, "sent")
    undo = journal_change(tmp_path, ASSET_A, "verified", [], undo_of=first)
    second = journal_change(tmp_path, ASSET_A, "unknown", [{"action": "rotate", "parameters": {"angle": 270}}])
    third = journal_change(tmp_path, ASSET_B, "interrupted")

    def summary(found: dict[str, list[EditChange]]) -> dict[str, list[tuple[int, int | None]]]:
        return {asset: [(change.id, change.undo_of) for change in changes] for asset, changes in found.items()}

    assert summary(asset_changes(user_state(tmp_path))) == {
        ASSET_A: [(second, None), (undo, first), (first, None)],
        ASSET_B: [(third, None)],
    }
    assert summary(asset_changes(user_state(tmp_path), [ASSET_B])) == {ASSET_B: [(third, None)]}
    assert asset_changes(user_state(tmp_path), []) == {}


def test_migration_five_adds_the_clip_tables(tmp_path: Path) -> None:
    with closing(open_state(tmp_path)) as conn:
        classifiers = columns_of(conn, "clip_classifiers")
        checks = columns_of(conn, "clip_checks")
    assert classifiers == [
        "id",
        "model_name",
        "immich_version",
        "dimension",
        "weights",
        "reference_json",
        "sample_count",
        "holdout_accuracy",
        "trained_at",
        "owner_id",
    ]
    assert checks == ["asset_id", "classifier_id", "best_turn", "confidence", "checked_at"]


def store(config_dir: Path, version: str = "4.0.0", accuracy: float = 0.7) -> int:
    return store_clip_classifier(user_state(config_dir), "model-a", version, 4, b"w", "{}", 100, accuracy)


def opinion(
    asset_id: str, turn: int, confidence: float | None = None, fingerprint: str = "print", detector: str = "clip"
) -> state.Opinion:
    return state.Opinion(asset_id, detector, turn, confidence, fingerprint, {"name": detector})


def check(
    config_dir: Path,
    classifier: int,
    asset_id: str,
    turn: int,
    proposal: Proposal | None,
    fixed: set[str],
    mark: ChangeMark,
) -> str | None:
    judged = opinion(asset_id, turn, None if proposal is None else proposal.confidence)
    return record_clip_check(user_state(config_dir), classifier, judged, proposal, fixed, mark)


def held_opinions(config_dir: Path, *asset_ids: str) -> dict[str, list[tuple[str, int, float | None]]]:
    found = state.turn_opinions(user_state(config_dir), asset_ids)
    return {asset: [(each.detector, each.turn, each.confidence) for each in held] for asset, held in found.items()}


def test_a_new_classifier_replaces_the_old_one_of_its_key_with_its_checks(tmp_path: Path) -> None:
    assert clip_classifier(user_state(tmp_path), "model-a", "4.0.0") is None
    first = store(tmp_path)
    other = store(tmp_path, "4.1.0")
    mark = change_mark(user_state(tmp_path))
    check(tmp_path, first, ASSET_A, 0, None, set(), mark)
    check(tmp_path, other, ASSET_A, 0, None, set(), mark)
    second = store(tmp_path, accuracy=0.8)
    found = clip_classifier(user_state(tmp_path), "model-a", "4.0.0")
    assert found is not None
    assert (found.id, found.holdout_accuracy, found.weights) == (second, 0.8, b"w")
    assert clip_checked_ids(user_state(tmp_path), first) == set()
    assert clip_checked_ids(user_state(tmp_path), other) == {ASSET_A}
    latest = latest_clip_classifier(user_state(tmp_path))
    assert latest is not None
    assert latest.id == second


def test_a_check_and_its_proposal_land_together_and_a_kept_proposal_leaves_no_check(tmp_path: Path) -> None:
    classifier = store(tmp_path)
    mark = change_mark(user_state(tmp_path))
    proposal = Proposal(ASSET_A, "clip", None, 90, 0.9)
    assert check(tmp_path, classifier, ASSET_A, 90, proposal, set(), mark) == "added"
    assert [(row.asset_id, row.source, row.proposed_turn) for row in suspects(user_state(tmp_path))] == [
        (ASSET_A, "clip", 90)
    ]
    assert clip_checked_ids(user_state(tmp_path), classifier) == {ASSET_A}
    fixed = Proposal(ASSET_B, "clip", None, 180, 0.9)
    assert check(tmp_path, classifier, ASSET_B, 180, fixed, {ASSET_B}, mark) == "kept"
    assert clip_checked_ids(user_state(tmp_path), classifier) == {ASSET_A}
    assert held_opinions(tmp_path, ASSET_B) == {}
    assert check(tmp_path, classifier, ASSET_B, 0, None, set(), mark) is None
    assert clip_checked_ids(user_state(tmp_path), classifier) == {ASSET_A, ASSET_B}
    other = Proposal("00000000-0000-4000-8000-0000000000c4", "clip", None, 270, 0.5)
    journal_change(tmp_path, other.asset_id, "verified")
    assert check(tmp_path, classifier, other.asset_id, 270, other, set(), mark) == "kept"
    assert other.asset_id not in clip_checked_ids(user_state(tmp_path), classifier)
    assert held_opinions(tmp_path, other.asset_id) == {}


def test_a_row_that_has_a_turn_keeps_it_and_takes_the_check_and_the_opinion(tmp_path: Path) -> None:
    classifier = store(tmp_path)
    add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "import", None, 90, 0.5)], set(), no_changes())
    (before,) = suspects(user_state(tmp_path))
    proposal = Proposal(ASSET_A, "clip", None, 180, 0.9)

    assert check(tmp_path, classifier, ASSET_A, 180, proposal, set(), no_changes()) == "kept"

    assert suspects(user_state(tmp_path)) == [before]
    assert clip_checked_ids(user_state(tmp_path), classifier) == {ASSET_A}
    assert held_opinions(tmp_path, ASSET_A) == {ASSET_A: [("clip", 180, 0.9)]}


def test_a_dismissed_row_takes_no_check_and_no_opinion_of_a_turn(tmp_path: Path) -> None:
    classifier = store(tmp_path)
    add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "import", None, 90, 0.5)], set(), no_changes())
    set_suspect_status(user_state(tmp_path), [ASSET_A], "dismissed", set(), {}, no_changes())
    proposal = Proposal(ASSET_A, "clip", None, 180, 0.9)

    assert check(tmp_path, classifier, ASSET_A, 180, proposal, set(), no_changes()) == "kept"

    assert clip_checked_ids(user_state(tmp_path), classifier) == set()
    assert held_opinions(tmp_path, ASSET_A) == {}


def test_a_newer_opinion_replaces_the_same_detectors_older_one(tmp_path: Path) -> None:
    classifier = store(tmp_path)
    for turn, detector in ((90, "clip"), (180, "other"), (0, "clip")):
        judged = opinion(ASSET_A, turn, detector=detector)
        record_clip_check(user_state(tmp_path), classifier, judged, None, set(), no_changes())
    assert held_opinions(tmp_path, ASSET_A) == {ASSET_A: [("clip", 0, None), ("other", 180, None)]}


def test_a_check_whose_opinion_fails_to_write_leaves_neither(tmp_path: Path) -> None:
    classifier = store(tmp_path)
    judged = state.Opinion(ASSET_A, "clip", 0, None, "print", {"name": object()})
    with pytest.raises(TypeError):
        record_clip_check(user_state(tmp_path), classifier, judged, None, set(), no_changes())
    assert clip_checked_ids(user_state(tmp_path), classifier) == set()
    assert held_opinions(tmp_path, ASSET_A) == {}


def test_an_upright_opinion_is_stored_only_for_a_pending_row_left_unfixed_and_unchanged(tmp_path: Path) -> None:
    unqueued, pending, dismissed, fixed, changed = (f"00000000-0000-4000-8000-0000000000d{n}" for n in range(5))
    queued = [Proposal(asset, "search") for asset in (pending, dismissed, fixed, changed)]
    add_suspects(user_state(tmp_path), queued, set(), no_changes())
    set_suspect_status(user_state(tmp_path), [dismissed], "dismissed", set(), {}, no_changes())
    mark = change_mark(user_state(tmp_path))
    journal_change(tmp_path, changed, "verified")
    every = [unqueued, pending, dismissed, fixed, changed]

    record_upright_opinions(user_state(tmp_path), [opinion(asset, 0) for asset in every], {fixed}, mark)

    assert held_opinions(tmp_path, *every) == {pending: [("clip", 0, None)]}


def shown_opinions(config_dir: Path, fingerprint: str | None) -> list[tuple[str, list[Any]]]:
    user = user_state(config_dir)
    seen = state.Seen(edits_fingerprint=fingerprint)
    add_suspects(user, [Proposal(ASSET_A, "search")], set(), no_changes())
    accept_turn(user, TurnItem(ASSET_A, 90, "print"), seen={ASSET_A: seen})
    set_suspect_status(user, [ASSET_A], "dismissed", set(), {}, no_changes(), seen={ASSET_A: seen})
    flag_suspect(user, ASSET_A, "flag", seen=seen)
    found = state.list_decisions(user, 0, 10)[0]
    return [(each["action"], each["detail"]["opinions"]) for each in found]


@pytest.mark.parametrize("fingerprint", ["print", "another", None])
def test_each_decision_about_a_shown_photo_holds_the_opinions_of_its_edits(
    tmp_path: Path, fingerprint: str | None
) -> None:
    classifier = store(tmp_path)
    for judged in (
        opinion(ASSET_A, 180, detector="zeta"),
        opinion(ASSET_A, 90, 0.9),
        opinion(ASSET_A, 270, 0.4, "stale", "older"),
    ):
        record_clip_check(user_state(tmp_path), classifier, judged, None, set(), no_changes())
    current = [
        {"turn": 90, "confidence": 0.9, "edits_fingerprint": "print", "detector": {"name": "clip"}},
        {"turn": 180, "confidence": None, "edits_fingerprint": "print", "detector": {"name": "zeta"}},
    ]
    expected = current if fingerprint == "print" else []

    assert shown_opinions(tmp_path, fingerprint) == [(each, expected) for each in ("accept", "dismiss", "flag")]


def test_the_opinion_migration_takes_in_each_owners_newest_check_of_a_photo(tmp_path: Path) -> None:
    before = next(number for number, script in enumerate(MIGRATIONS) if "CREATE TABLE turn_opinions" in script)
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        at_version(conn, before)
        with conn:
            for number, owner in ((1, "a"), (2, "a"), (3, "b")):
                conn.execute(
                    "INSERT INTO clip_classifiers (id, model_name, immich_version, dimension, weights, "
                    "reference_json, sample_count, holdout_accuracy, trained_at, owner_id) "
                    "VALUES (?, 'm', ?, 4, x'00', '{}', 100, 0.9, 't', ?)",
                    (number, f"v{number}", owner),
                )
            conn.executemany(
                "INSERT INTO clip_checks (asset_id, classifier_id, best_turn, confidence, checked_at) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    ("x", 1, 90, 0.5, "2030-01-02"),
                    ("x", 2, 0, None, "2030-01-01"),
                    ("y", 1, 180, 0.6, "2030-01-01"),
                    ("y", 2, 0, None, "2030-01-02"),
                    ("x", 3, 270, 0.7, "2030-01-03"),
                ],
            )
    with closing(open_state(tmp_path)) as conn:
        rows = conn.execute(
            "SELECT owner_id, asset_id, detector, turn, confidence, edits_fingerprint, detector_json, judged_at "
            "FROM turn_opinions ORDER BY owner_id, asset_id"
        ).fetchall()
    assert [(*row[:5], row[7]) for row in rows] == [
        ("a", "x", "clip", 90, 0.5, "2030-01-02"),
        ("a", "y", "clip", 0, None, "2030-01-02"),
        ("b", "x", "clip", 270, 0.7, "2030-01-03"),
    ]
    assert {row[5] for row in rows} == {edits_fingerprint([])}
    assert [json.loads(row[6]) for row in rows] == [
        {
            "name": "clip",
            "classifier_id": number,
            "model": "m",
            "version": f"v{number}",
            "holdout_accuracy": 0.9,
            "stage": 2,
        }
        for number in (1, 2, 3)
    ]


def test_a_check_that_fails_to_write_rolls_its_proposal_back(tmp_path: Path) -> None:
    classifier = store(tmp_path)
    mark = change_mark(user_state(tmp_path))
    with pytest.raises(sqlite3.IntegrityError):
        check(tmp_path, classifier, ASSET_A, 45, Proposal(ASSET_A, "clip", None, 90, 0.9), set(), mark)
    assert suspects(user_state(tmp_path)) == []
    assert clip_checked_ids(user_state(tmp_path), classifier) == set()


def test_an_asset_with_a_change_journaled_since_the_mark_gets_no_check_even_for_turn_zero(tmp_path: Path) -> None:
    classifier = store(tmp_path)
    mark = change_mark(user_state(tmp_path))
    journal_change(tmp_path, ASSET_A, "verified")
    assert check(tmp_path, classifier, ASSET_A, 0, None, set(), mark) is None
    assert check(tmp_path, classifier, ASSET_B, 0, None, set(), mark) is None
    assert held_opinions(tmp_path, ASSET_A, ASSET_B) == {ASSET_B: [("clip", 0, None)]}
    assert clip_checked_ids(user_state(tmp_path), classifier) == {ASSET_B}


def test_the_record_pages_by_id_and_names_its_newest(tmp_path: Path) -> None:
    add_suspects(user_state(tmp_path), [Proposal(ASSET_A, "search")], set(), no_changes())
    assert state.list_decisions(user_state(tmp_path), 0, 10) == ([], 0)
    for turn in (90, 180, 270):
        assert accept_turn(user_state(tmp_path), TurnItem(ASSET_A, turn, "f"))
    found, newest = state.list_decisions(user_state(tmp_path), 0, 2)
    assert [each["detail"]["turn"] for each in found] == [90, 180]
    assert newest == 3
    rest, _ = state.list_decisions(user_state(tmp_path), found[-1]["id"], 2)
    assert [each["detail"]["turn"] for each in rest] == [270]
    assert state.list_decisions(user_state(tmp_path), newest, 2) == ([], 3)


def test_the_newest_dismissal_of_each_photo_gives_its_answer_in_one_read(tmp_path: Path) -> None:
    def dismissal(asset_id: str, answer: str | None, action: state.DecisionAction = "dismiss") -> state.Decision:
        return state.Decision("turn", action, {"asset_id": asset_id, "answer": answer}, "page")

    with state._writing(tmp_path) as conn:  # pyright: ignore[reportPrivateUsage]
        state.record_decisions(
            conn,
            UNCLAIMED,
            [
                dismissal(ASSET_A, "upright"),
                dismissal(ASSET_A, None, "restore"),
                dismissal(ASSET_A, "unclear"),
                dismissal(ASSET_B, "upright"),
                dismissal(ASSET_B, None, "restore"),
                dismissal(ASSET_C, None),
            ],
        )

    found = state.dismiss_answers(user_state(tmp_path), [ASSET_A, ASSET_B, ASSET_C, ASSET_A])

    assert found == {ASSET_A: "unclear", ASSET_B: "upright"}
    assert state.dismiss_answers(user_state(tmp_path), []) == {}


def at_version_ten(conn: sqlite3.Connection) -> None:
    at_version(conn, 10)


def test_the_record_migration_takes_in_the_turns_made_before_it(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        at_version_ten(conn)
        rotate = json.dumps(ROTATE_90)
        with conn:
            conn.execute(
                "INSERT INTO clip_classifiers VALUES "
                "(1, 'm', '4.0.0', 2, x'00', '{}', 2000, 0.8, '2026-01-01T00:00:00+00:00')"
            )
            conn.execute("INSERT INTO clip_checks VALUES (?, 1, 90, 0.99, '2026-01-01T01:00:00+00:00')", (ASSET_A,))
            conn.execute("INSERT INTO clip_checks VALUES (?, 1, 180, 0.4, '2026-01-01T01:00:00+00:00')", (ASSET_B,))
            for asset, source, turn, status in (
                (ASSET_A, "clip", None, "pending"),
                (ASSET_B, "clip", 180, "dismissed"),
                (ASSET_C, "flag", None, "pending"),
            ):
                conn.execute(
                    "INSERT INTO orientation_suspects "
                    "(asset_id, source, proposed_turn, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, '2026-01-01T01:00:00+00:00', '2026-01-05T00:00:00+00:00')",
                    (asset, source, turn, status),
                )
            conn.execute(
                "INSERT INTO accepted_turns (asset_id, turn, edits_fingerprint, bulk, accepted_at) "
                "VALUES (?, 90, 'f', 1, '2026-01-04T00:00:00+00:00')",
                (ASSET_C,),
            )
            payload = json.dumps({"items": [{"asset_id": ASSET_A, "turn": 90, "edits_fingerprint": "x"}]})
            conn.execute(
                "INSERT INTO merge_journal (id, payload_json, outcome, mode, results_json, kind) "
                "VALUES (1, ?, 'completed', 'live', '{}', 'apply')",
                (payload,),
            )
            conn.execute(
                "INSERT INTO merge_journal (id, payload_json, outcome, mode, results_json, kind) "
                "VALUES (2, '{}', 'completed', 'live', '{}', 'undo')"
            )
            insert = (
                "INSERT INTO asset_edit_changes (id, run_id, created_at, asset_id, mode, before_json, after_json, "
                "outcome, undo_of) VALUES (?, ?, ?, ?, 'live', ?, ?, ?, ?)"
            )
            conn.execute(insert, (1, 1, "2026-01-02T00:00:00+00:00", ASSET_A, "[]", rotate, "verified", None))
            conn.execute(insert, (2, 2, "2026-01-03T00:00:00+00:00", ASSET_A, rotate, "[]", "verified", 1))

    open_state(tmp_path).close()
    found, _ = state.list_decisions(user_state(tmp_path), 0, 100)

    assert [(each["action"], each["detail"]["asset_id"], each["bulk"], each["mode"]) for each in found] == [
        ("accept", ASSET_A, None, None),
        ("applied", ASSET_A, None, "live"),
        ("undone", ASSET_A, None, "live"),
        ("accept", ASSET_C, True, None),
        ("dismiss", ASSET_B, None, None),
    ]
    assert {(each["client"], each["kind"], each["app_version"]) for each in found} == {("journal", "turn", None)}
    journaled, applied, _, waiting, dismissed = [each["detail"] for each in found]
    assert (journaled["turn"], journaled["sha1"], journaled["edits"]) == (90, None, [])
    assert journaled["proposed"]["detector"]["classifier_id"] == 1
    assert applied["after"] == ROTATE_90
    assert (waiting["turn"], waiting["edits"], waiting["edits_fingerprint"], waiting["proposed"]) == (
        90,
        None,
        "f",
        None,
    )
    # The same bulk accept sent again after the upgrade is the same answer.
    replace_bulk_turns(user_state(tmp_path), [TurnItem(ASSET_C, 90, "f")])
    assert state.list_decisions(user_state(tmp_path), 0, 100)[0] == found
    assert (dismissed["answer"], dismissed["proposed"]["turn"]) == (None, 180)
    assert dismissed["proposed"]["detector"]["holdout_accuracy"] == 0.8
    with closing(open_state(tmp_path)) as conn:
        detectors = dict(conn.execute("SELECT asset_id, detector_json FROM orientation_suspects").fetchall())
    assert detectors[ASSET_A] is None
    assert json.loads(detectors[ASSET_B])["model"] == "m"
    assert detectors[ASSET_C] is None


def test_the_record_migration_takes_in_failed_and_simulated_changes_and_a_deleted_classifier(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        at_version_ten(conn)
        with conn:
            # Retraining deleted classifier 1, which these checks and the suspect's proposal came from.
            conn.execute("INSERT INTO clip_checks VALUES (?, 1, 90, 0.9, '2026-01-01T00:00:00+00:00')", (ASSET_A,))
            conn.execute(
                "INSERT INTO orientation_suspects (asset_id, source, proposed_turn, confidence, status, created_at, "
                "updated_at) VALUES (?, 'clip', 90, 0.9, 'dismissed', '2026-01-01T00:00:00+00:00', "
                "'2026-01-09T00:00:00+00:00')",
                (ASSET_A,),
            )
            payload = json.dumps({"items": [{"asset_id": ASSET_A, "turn": 90}, {"asset_id": ASSET_B, "turn": 180}]})
            for run, mode in ((1, "live"), (2, "dry_run")):
                conn.execute(
                    "INSERT INTO merge_journal (id, payload_json, outcome, mode, results_json, kind) "
                    "VALUES (?, ?, 'partial', ?, '{}', 'apply')",
                    (run, payload, mode),
                )
            insert = (
                "INSERT INTO asset_edit_changes (run_id, created_at, asset_id, mode, before_json, after_json, outcome) "
                "VALUES (?, ?, ?, ?, '[]', '[]', ?)"
            )
            conn.execute(insert, (1, "2026-01-02T00:00:00+00:00", ASSET_A, "live", "verified"))
            conn.execute(insert, (1, "2026-01-02T00:00:00+00:00", ASSET_B, "live", "refused"))
            conn.execute(insert, (2, "2026-01-03T00:00:00+00:00", ASSET_A, "dry_run", "simulated"))

    found, _ = state.list_decisions(user_state(tmp_path), 0, 100)

    assert [(each["action"], each["mode"], each["detail"].get("outcome")) for each in found] == [
        ("accept", None, None),
        ("applied", "live", "verified"),
        ("applied", "live", "refused"),
        ("applied", "dry_run", "simulated"),
        ("dismiss", None, None),
    ]
    assert (found[0]["detail"]["turn"], found[0]["detail"]["proposed"]) == (90, None)
    assert found[-1]["detail"]["proposed"]["detector"] is None


@pytest.mark.parametrize(
    ("changed_at", "outcome", "shown"),
    [
        ("2026-01-02T00:00:00+00:00", "verified", False),
        ("2026-01-01T00:00:00+00:00", "interrupted", False),
        ("2025-12-31T00:00:00+00:00", "verified", True),
        ("2026-01-02T00:00:00+00:00", "refused", True),
    ],
)
def test_the_record_migration_credits_no_proposal_a_landed_change_had_cleared(
    tmp_path: Path, changed_at: str, outcome: str, shown: bool
) -> None:
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        at_version_ten(conn)
        with conn:
            conn.execute(
                "INSERT INTO clip_classifiers VALUES "
                "(1, 'm', '4.0.0', 2, x'00', '{}', 2000, 0.8, '2026-01-01T00:00:00+00:00')"
            )
            conn.execute("INSERT INTO clip_checks VALUES (?, 1, 90, 0.9, '2026-01-01T00:00:00+00:00')", (ASSET_A,))
            payload = json.dumps({"items": [{"asset_id": ASSET_A, "turn": 90}]})
            for run in (1, 2):
                conn.execute(
                    "INSERT INTO merge_journal (id, payload_json, outcome, mode, results_json, kind) "
                    "VALUES (?, ?, 'completed', 'live', '{}', 'apply')",
                    (run, payload),
                )
            insert = (
                "INSERT INTO asset_edit_changes (run_id, created_at, asset_id, mode, before_json, after_json, outcome) "
                "VALUES (?, ?, ?, 'live', '[]', '[]', ?)"
            )
            conn.execute(insert, (1, changed_at, ASSET_A, outcome))
            conn.execute(insert, (2, "2026-01-05T00:00:00+00:00", ASSET_A, "verified"))

    found, _ = state.list_decisions(user_state(tmp_path), 0, 100)

    later = [each for each in found if each["action"] == "accept"][-1]
    assert (later["detail"]["proposed"] is not None) is shown


def at_version_eleven(conn: sqlite3.Connection) -> None:
    at_version(conn, 11)


def test_the_people_migration_takes_in_the_decisions_made_before_it(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        at_version_eleven(conn)
        insert = (
            "INSERT INTO merge_journal (id, created_at, finished_at, anchor_person_id, payload_json, outcome, mode, "
            "results_json, kind) VALUES (?, ?, ?, 'a', ?, ?, ?, ?, ?)"
        )
        two = {
            "people": [{"id": "p", "name": "Sam Example"}],
            "faces": [{"id": "f", "asset_id": "photo"}],
            "not_attempted": [],
        }
        skipped = {"id": "gone", "kind": "person", "reason": "gone"}
        one_of_two = {"people": [{"id": "q", "name": None}], "faces": [], "not_attempted": [skipped]}
        missed = {
            "failed": [
                {"id": "p", "kind": "person", "error": "unverified: timed out"},
                {"id": "x", "kind": "face", "error": "refused"},
            ],
            "not_attempted": [{"id": "f", "kind": "face", "name": "Sam Example", "reason": "stopped"}],
        }
        with conn:
            conn.execute(insert, (1, "t1", "t2", json.dumps(two), "partial", "live", json.dumps(missed), "merge"))
            conn.execute(insert, (2, "t3", None, json.dumps(one_of_two), None, None, "{}", "merge"))
            undo = json.dumps({"merge_id": 1})
            conn.execute(insert, (3, "t4", "t5", undo, "simulated", "dry_run", "{}", "merge_undo"))
            conn.execute(insert, (4, "t4", "t5", "{}", "completed", "live", "{}", "undo"))
            conn.execute(
                "INSERT INTO dismissals (created_at, anchor_person_id, candidate_kind, candidate_id) "
                "VALUES ('t6', 'a', 'person', 'b')"
            )

    found, _ = state.list_decisions(user_state(tmp_path), 0, 100)

    fields = ("decided_at", "action", "client", "bulk", "mode", "run_id")
    assert [tuple(each[field] for field in fields) for each in found] == [
        ("t1", "merge", "journal", True, "live", 1),
        ("t1", "merge", "journal", True, "live", 1),
        ("t2", "ended", "journal", None, "live", 1),
        ("t3", "merge", "journal", True, None, 2),
        ("t4", "undo_merge", "journal", False, "dry_run", 3),
        ("t5", "ended", "journal", None, "dry_run", 3),
        ("t6", "not_same", "journal", False, None, None),
    ]
    assert {(each["kind"], each["app_version"]) for each in found} == {("person", None)}
    assert [each["detail"] for each in found[:3]] == [
        {"anchor_id": "a", "candidate_kind": "person", "candidate_id": "p", "proposed": None},
        {
            "anchor_id": "a",
            "candidate_kind": "face",
            "candidate_id": "f",
            "candidate_asset_id": "photo",
            "proposed": None,
        },
        {
            "run_kind": "merge",
            "outcome": "partial",
            "not_landed": [
                {"id": "p", "kind": "person", "why": "unverified", "reason": None},
                {"id": "x", "kind": "face", "why": "failed", "reason": None},
                {"id": "f", "kind": "face", "why": "not_attempted", "reason": "stopped"},
            ],
        },
    ]
    assert found[4]["detail"] == {"anchor_id": "a", "merge_id": 1}
    assert found[6]["detail"] == {"anchor_id": "a", "candidate_kind": "person", "candidate_id": "b", "proposed": None}
    with closing(open_state(tmp_path)) as conn:
        assert conn.execute("SELECT name FROM temp.sqlite_master").fetchall() == []


def test_the_people_migration_takes_in_a_pair_stored_both_ways_once(tmp_path: Path) -> None:
    rows = [
        ("t2", "a", "person", "b"),
        ("t1", "b", "person", "a"),
        ("t3", "c", "person", "d"),
        ("t3", "d", "person", "c"),
        ("t4", "a", "face", "b"),
        ("t5", "b", "face", "a"),
    ]
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        at_version_eleven(conn)
        with conn:
            conn.executemany(
                "INSERT INTO dismissals (created_at, anchor_person_id, candidate_kind, candidate_id) "
                "VALUES (?, ?, ?, ?)",
                rows,
            )

    found, _ = state.list_decisions(user_state(tmp_path), 0, 100)

    details = [(each["decided_at"], each["detail"]) for each in found]
    taken = [(at, each["anchor_id"], each["candidate_kind"], each["candidate_id"]) for at, each in details]
    assert taken == [rows[1], rows[2], rows[4], rows[5]]


def test_a_run_records_its_decisions_and_its_end_with_its_mode_and_id(tmp_path: Path) -> None:
    chosen = [state.Decision("person", "merge", state.pair_detail("a", "person", "p"), "page", bulk=False)]
    journal_id, _ = start_merge(user_state(tmp_path), "a", {}, "dry_run", {}, decisions=chosen)
    finish_merge(
        user_state(tmp_path),
        journal_id,
        "simulated",
        {"unsent": [{"id": "p", "kind": "person", "name": "Sam Example"}]},
    )

    found, _ = state.list_decisions(user_state(tmp_path), 0, 100)

    assert [(each["action"], each["client"], each["mode"], each["run_id"]) for each in found] == [
        ("merge", "page", "dry_run", journal_id),
        ("ended", None, "dry_run", journal_id),
    ]
    missed = [{"id": "p", "kind": "person", "why": "unsent", "reason": None}]
    assert found[1]["detail"] == {"run_kind": "merge", "outcome": "simulated", "not_landed": missed}


@pytest.fixture
def ticking(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clock that never gives the same time twice."""
    ticks = itertools.count()
    monkeypatch.setattr(state, "now", lambda: f"t{next(ticks):03}")


def times_of(config_dir: Path, query: str) -> tuple[list[str], list[str]]:
    """The times the query reads, and those of the decision record, each in order."""
    with closing(open_state(config_dir)) as conn:
        stored = [str(row[0]) for row in conn.execute(query)]
        recorded = [str(row[0]) for row in conn.execute("SELECT decided_at FROM decisions ORDER BY id")]
    return stored, recorded


@pytest.mark.usefixtures("ticking")
@pytest.mark.parametrize("swept", [False, True])
def test_a_run_and_its_records_hold_the_same_start_and_end(tmp_path: Path, swept: bool) -> None:
    chosen = [state.Decision("person", "merge", state.pair_detail("a", "person", "p"), "page", bulk=False)]
    journal_id, _ = start_merge(user_state(tmp_path), "a", {}, "live", {}, decisions=chosen)
    if swept:
        interrupt_open_merges(tmp_path)
    else:
        finish_merge(user_state(tmp_path), journal_id, "completed", {})

    query = "SELECT created_at FROM merge_journal UNION ALL SELECT finished_at FROM merge_journal"
    stored, recorded = times_of(tmp_path, query)

    assert len(set(stored)) == 2
    assert recorded == stored


def flag(user: state.UserState) -> None:
    flag_suspect(user, ASSET_A, "flag")


def dismiss(user: state.UserState) -> None:
    add_suspects(user, [Proposal(ASSET_A, "search")], set(), no_changes())
    set_suspect_status(user, [ASSET_A], "dismissed", set(), {}, no_changes())


def accept(user: state.UserState) -> None:
    add_suspects(user, [Proposal(ASSET_A, "search")], set(), no_changes())
    accept_turn(user, TurnItem(ASSET_A, 90, "print"))


def accept_in_bulk(user: state.UserState) -> None:
    add_suspects(user, [Proposal(ASSET_A, "search")], set(), no_changes())
    replace_bulk_turns(user, [TurnItem(ASSET_A, 90, "print")])


def simulate(user: state.UserState) -> None:
    change = NewChange(None, ASSET_A, "dry_run", [], ROTATE_90, "baseline", [], "simulated")
    state.journal_change(user, change, clear_proposal=False)


def confirm(user: state.UserState) -> None:
    state.add_confirmations(user, "a", {"f": {}, "g": {}})


def answer(user: state.UserState) -> None:
    state.store_duplicate_pair(user, state.DuplicatePair("a", "b", "clip", 0.9, (1, 1), (1, 1), "{}", "key"))
    state.answer_duplicate_pair(user, "a", "b", "same")


def deciding(call: Callable[[state.UserState], object]) -> Callable[[state.UserState], object]:
    """Type a lambda's argument, and keep the lambda, whose name the test id carries."""
    return call


@pytest.mark.usefixtures("ticking")
@pytest.mark.parametrize(
    ("decide", "query"),
    [
        (flag, "SELECT updated_at FROM orientation_suspects"),
        (dismiss, "SELECT updated_at FROM orientation_suspects"),
        (accept, "SELECT accepted_at FROM accepted_turns"),
        (accept_in_bulk, "SELECT accepted_at FROM accepted_turns"),
        (simulate, "SELECT created_at FROM asset_edit_changes"),
        (deciding(lambda user: state.add_dismissal(user, "a", "person", "p")), "SELECT created_at FROM dismissals"),
        (confirm, "SELECT created_at FROM confirmations"),
        (answer, "SELECT answered_at FROM duplicate_answers"),
    ],
    ids=["flag", "dismiss", "accept", "accept_in_bulk", "simulate", "not_same", "confirm", "duplicate"],
)
def test_an_answer_and_its_record_hold_one_time(
    tmp_path: Path, decide: Callable[[state.UserState], None], query: str
) -> None:
    decide(user_state(tmp_path))

    stored, recorded = times_of(tmp_path, query)

    assert recorded
    assert recorded == stored


def test_only_a_merge_and_its_undo_record_their_end(tmp_path: Path) -> None:
    for kind in ("merge", "merge_undo", "apply"):
        start_merge(user_state(tmp_path), "a", {}, "live", {}, kind)
    journal_id, _ = start_merge(user_state(tmp_path), None, {}, "live", {}, "undo")
    finish_merge(user_state(tmp_path), journal_id, "completed", {})
    interrupt_open_merges(tmp_path)

    found, _ = state.list_decisions(user_state(tmp_path), 0, 100)

    assert [(each["detail"]["run_kind"], each["detail"]["outcome"]) for each in found] == [
        ("merge", "interrupted"),
        ("merge_undo", "interrupted"),
    ]


def test_a_decision_that_cannot_be_recorded_leaves_no_journal_row(tmp_path: Path) -> None:
    broken = state.Decision("person", "merge", {"distance": object()}, "page", bulk=False)
    with pytest.raises(TypeError):
        start_merge(user_state(tmp_path), "a", {}, "live", {}, decisions=[broken])
    assert list_merges(user_state(tmp_path), 10) == []


def test_the_duplicate_migration_takes_in_each_stored_answer_once(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        at_version(conn, 12)
        insert = (
            "INSERT INTO duplicate_answers (first, second, answer, answered_at, source, clip_score, first_width, "
            "first_height, second_width, second_height, verdicts_json, engine_key, revised) "
            "VALUES (?, ?, ?, ?, 'clip', 0.97, 40, 30, 20, 10, ?, 'key', ?)"
        )
        verdicts = {"signature": {"outcome": "same", "turn": None}}
        conn.execute(insert, ("c", "d", "skip", "2026-01-02T00:00:00+00:00", "not json", 1))
        conn.execute(insert, ("a", "b", "same", "2026-01-01T00:00:00+00:00", json.dumps(verdicts), 0))
        conn.commit()

    open_state(tmp_path).close()
    open_state(tmp_path).close()
    found, _ = state.list_decisions(user_state(tmp_path), 0, 100)

    assert [(each["decided_at"], each["kind"], each["action"], each["client"]) for each in found] == [
        ("2026-01-01T00:00:00+00:00", "duplicate", "same", "journal"),
        ("2026-01-02T00:00:00+00:00", "duplicate", "skip", "journal"),
    ]
    assert [(each["bulk"], each["mode"], each["run_id"], each["app_version"]) for each in found] == [
        (False, None, None, None)
    ] * 2
    assert found[0]["detail"] == {
        "first": {"asset_id": "a", "sha1": None, "width": 40, "height": 30},
        "second": {"asset_id": "b", "sha1": None, "width": 20, "height": 10},
        "blind": True,
        "proposed": {"source": "clip", "clip_score": 0.97, "engine_key": "key", "verdicts": verdicts},
    }
    assert (found[1]["detail"]["blind"], found[1]["detail"]["proposed"]["verdicts"]) == (False, "not json")


def write_old_state(path: Path, version: int) -> None:
    """A state.db at an older version. At 12 it holds one answer, which migration 13 takes into the record."""
    with closing(sqlite3.connect(path)) as conn:
        at_version(conn, version)
        if version == 12:
            conn.execute(
                "INSERT INTO duplicate_answers VALUES ('a', 'b', 'same', '2026-01-01T00:00:00+00:00', 'clip', "
                "0.97, 40, 30, 20, 10, '{}', 'key', 0)"
            )
        conn.commit()


def assert_migrated_once(path: Path, version: int) -> None:
    with closing(sqlite3.connect(path)) as conn:
        applied = [row[0] for row in conn.execute("SELECT version FROM schema_version ORDER BY rowid")]
        assert applied == list(range(1, len(MIGRATIONS) + 1))
        stored = conn.execute("SELECT count(*) FROM decisions WHERE kind = 'duplicate'").fetchone()[0]
        assert stored == (1 if version == 12 else 0)


@pytest.mark.parametrize("version", [1, 12])
def test_a_migration_another_process_commits_during_the_wait_is_not_applied_again(tmp_path: Path, version: int) -> None:
    write_old_state(tmp_path / "state.db", version)
    with closing(sqlite3.connect(tmp_path / "state.db", autocommit=True, check_same_thread=False)) as other:
        other.execute("BEGIN IMMEDIATE")
        other.executescript(MIGRATIONS[version])
        other.execute("INSERT INTO schema_version (version) VALUES (?)", (version + 1,))
        commit = threading.Timer(0.5, other.execute, ["COMMIT"])
        commit.start()
        try:
            open_state(tmp_path).close()
        finally:
            commit.join()

    assert_migrated_once(tmp_path / "state.db", version)


RACE_ROUNDS = 200
RACE_TIMEOUT = 120
"""Bounds each wait of the race test, so a process that hangs fails the test."""


def open_beside_another(config_dirs: list[Path], barrier: Barrier, failures: Queue[list[str]]) -> None:
    """One of two processes, which opens each directory's state at the moment the other one does.

    Its connections sync nothing, so the disk's speed decides neither a lock wait nor how long the rounds take.
    """
    connect = sqlite3.connect

    def unsynced(*args: Any, **options: Any) -> sqlite3.Connection:
        conn: sqlite3.Connection = connect(*args, **options)
        conn.execute("PRAGMA synchronous = OFF")
        return conn

    found: list[str] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sqlite3, "connect", unsynced)
        for config_dir in config_dirs:
            barrier.wait(RACE_TIMEOUT)
            try:
                open_state(config_dir).close()
            except sqlite3.Error as error:
                found.append(f"{config_dir.name}: {error}")
    failures.put(found)


@pytest.mark.parametrize("version", [0, 1, 12])
def test_two_processes_starting_at_once_apply_each_migration_once(tmp_path: Path, version: int) -> None:
    """The empty directory, version 0, is a test of chance: code that has the race can still pass it."""
    old = tmp_path / "old.db"
    if version:
        write_old_state(old, version)
    config_dirs = [tmp_path / str(each) for each in range(RACE_ROUNDS)]
    for config_dir in config_dirs:
        config_dir.mkdir()
        if version:
            shutil.copy(old, config_dir / "state.db")
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    failures: Queue[list[str]] = context.Queue()
    processes = [context.Process(target=open_beside_another, args=(config_dirs, barrier, failures)) for _ in range(2)]
    try:
        for process in processes:
            process.start()
        found = [failure for _ in processes for failure in failures.get(timeout=RACE_TIMEOUT)]
    finally:
        for process in processes:
            if process.pid is not None:
                process.join(RACE_TIMEOUT)
                if process.is_alive():
                    process.kill()
                    process.join()

    assert found == []
    assert [process.exitcode for process in processes] == [0, 0]
    for config_dir in config_dirs:
        assert_migrated_once(config_dir / "state.db", version)


def test_a_current_database_opens_while_another_holds_the_write_lock(tmp_path: Path) -> None:
    open_state(tmp_path).close()
    with closing(sqlite3.connect(tmp_path / "state.db", autocommit=True)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO settings_audit (created_at) VALUES ('t')")
        open_state(tmp_path).close()


def test_a_migration_that_fails_leaves_the_version_before_it_and_no_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The raised error's traceback keeps open_state's frame, so only a closed connection has let go of the lock."""
    broken = "CREATE TABLE half_done (x); INSERT INTO no_such_table VALUES (1);"
    monkeypatch.setattr(state, "MIGRATIONS", [*MIGRATIONS, broken])

    with pytest.raises(sqlite3.OperationalError, match="no_such_table") as raised:
        open_state(tmp_path)

    assert raised.value.__traceback__ is not None
    with closing(sqlite3.connect(tmp_path / "state.db", timeout=0, autocommit=True)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == len(MIGRATIONS)
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'half_done'").fetchone() is None
        conn.execute("ROLLBACK")
