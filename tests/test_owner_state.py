"""Each user's rows of state.db: the migration that gave them an owner, the key's owner, and their isolation."""

import hashlib
import inspect
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support import KEY, URL, library_stub, make_env
from synthetic import Corpus

from immich_merge import state
from immich_merge.api import Dependencies, create_app
from immich_merge.config import SettingsStore
from immich_merge.immich_client import ImmichClient
from immich_merge.immich_schema import DatabaseStatus
from immich_merge.key_owner import KeyOwner
from immich_merge.orientation import APPLY_KIND, sweep_edit_run
from immich_merge.postgres_source import OwnerLookupError
from immich_merge.state import (
    UNCLAIMED,
    ChangeMark,
    DuplicatePair,
    NewChange,
    Proposal,
    TurnItem,
    UserState,
    open_state,
)
from immich_merge.workbench import Workbench

OWNER_A = "a1111111-1111-4111-8111-111111111111"
OWNER_B = "b2222222-2222-4222-8222-222222222222"
ASSET_1, ASSET_2, ASSET_3, ASSET_4, ASSET_5 = (f"c0000000-0000-4000-8000-00000000000{number}" for number in range(1, 6))
PERSON_1, PERSON_2, PERSON_3 = (f"d0000000-0000-4000-8000-00000000000{number}" for number in range(1, 4))
FACE_1 = "e0000000-0000-4000-8000-000000000001"
ROTATE = [{"action": "rotate", "parameters": {"angle": 90}}]
NO_MARK = ChangeMark(0, frozenset())
MODEL, VERSION, ENGINE = "model-a", "4.0.0", "engine-a"
OWNED = state._OWNED_TABLES  # pyright: ignore[reportPrivateUsage]
VOLATILE = frozenset(
    {"id", "run_id", "created_at", "updated_at", "decided_at", "finished_at", "answered_at", "scored_at"}
    | {"trained_at", "accepted_at", "judged_at", "analyzed_at"}
)


def dump(config_dir: Path, owner: str, drop: frozenset[str] = frozenset()) -> dict[str, list[dict[str, Any]]]:
    """Every row of one owner, the checks of the owner's classifiers included, without the columns in `drop`."""
    queries = {table: f"SELECT * FROM {table} WHERE owner_id = ? ORDER BY rowid" for table in OWNED}
    queries["clip_checks"] = (
        "SELECT k.* FROM clip_checks k JOIN clip_classifiers c ON c.id = k.classifier_id "
        "WHERE c.owner_id = ? ORDER BY k.rowid"
    )
    found: dict[str, list[dict[str, Any]]] = {}
    with closing(open_state(config_dir)) as conn:
        conn.row_factory = sqlite3.Row
        for table, query in queries.items():
            found[table] = [
                {name: row[name] for name in row.keys() if name not in drop}  # noqa: SIM118
                for row in conn.execute(query, (owner,)).fetchall()
            ]
    return found


@dataclass(frozen=True)
class World:
    """The ids and objects of one owner's rows."""

    merge: int
    move: int
    open_run: int
    change: int
    ready: int
    request: int
    classifier: int
    turn: TurnItem
    turns: list[state.AcceptedTurn]
    pair: DuplicatePair


def seed(user: UserState, tag: str = "b") -> World:
    """Give the owner a row of every kind, the same keys for every owner.

    `tag` is the edit fingerprint of the owner's flag, which tells one owner's answer from another's.
    """
    live: dict[str, Any] = {"merged": [{"id": PERSON_2, "kind": "person"}]}
    merge, _ = state.start_merge(
        user, PERSON_1, {"people": [{"id": PERSON_2}]}, "live", {}, decisions=[_decision(PERSON_2)]
    )
    state.finish_merge(user, merge, "completed", live)
    undo, _ = state.start_merge(
        user,
        PERSON_1,
        {"merge_id": merge, "people": []},
        "live",
        {},
        kind=state.MERGE_UNDO_KIND,
    )
    state.finish_merge(user, undo, "completed", {"restored": [{"old_id": PERSON_2, "new_id": PERSON_3}]})
    move, _ = state.start_merge(user, PERSON_1, {}, "live", {}, kind=state.FACE_MOVE_KIND, dismissed=[FACE_1])
    state.finish_merge(
        user,
        move,
        "completed",
        {"target_id": PERSON_3, "target_created": True, "moved": [], "holding": {"id": PERSON_2}},
    )
    move_undo, _ = state.start_merge(
        user, PERSON_1, {"move_id": move, "person_id": PERSON_3}, "live", {}, kind=state.FACE_MOVE_UNDO_KIND
    )
    state.finish_merge(user, move_undo, "completed", {"returned": [{"id": FACE_1}], "remaining": 1})
    open_run, _ = state.start_merge(user, PERSON_1, {}, "live", {})

    proposals = [
        Proposal(ASSET_1, "clip", ASSET_2, 90, 0.9, "print"),
        Proposal(ASSET_2, "duplicates", ASSET_1, 180, 0.8),
        Proposal(ASSET_3, "search"),
    ]
    state.add_suspects(user, proposals, set(), NO_MARK)
    state.set_suspect_status(user, [ASSET_3], "dismissed", set(), {}, NO_MARK)
    turn = TurnItem(ASSET_1, 90, "print")
    assert state.accept_turn(user, turn)
    change = state.journal_change(
        user, NewChange(open_run, ASSET_4, "live", [], ROTATE, "sha", [], "sent"), clear_proposal=False
    )
    request = state.journal_job_request(user, state.DETECTION_JOB, [ASSET_1], "live", VERSION, "pending")
    ready = state.journal_change(
        user, NewChange(open_run, ASSET_5, "live", [], ROTATE, "sha", [], "verified"), clear_proposal=False
    )
    state.set_ready(user, ready)
    state.flag_suspect(user, ASSET_5, "flag", seen=state.Seen(edits_fingerprint=tag))
    state.replace_bulk_turns(user, [TurnItem(ASSET_2, 180, "print")])
    state.add_dismissal(user, PERSON_1, "person", PERSON_3)
    state.set_schedule_watermark(user, "2030-01-01T00:00:00Z")
    state.add_dismissal(user, PERSON_1, "person", PERSON_2)
    state.add_confirmations(user, PERSON_1, {FACE_1: {}})
    classifier = state.store_clip_classifier(user, MODEL, VERSION, 4, b"w", "{}", 100, 0.9)
    state.record_clip_check(user, classifier, _opinion(ASSET_2, 0), None, set(), state.change_mark(user))
    pair = DuplicatePair(ASSET_1, ASSET_2, "clip", 0.99, (4, 3), (4, 3), "{}", ENGINE)
    state.store_duplicate_pair(user, pair)
    state.answer_duplicate_pair(user, ASSET_1, ASSET_2, "same")
    state.take_duplicate_seed(user)
    state.advance_rotation_mark(user, "revision", 0.25)
    state.store_features(user, [_features(ASSET_1), _features(ASSET_2, "broken")])
    return World(merge, move, open_run, change, ready, request, classifier, turn, state.accepted_turns(user), pair)


def diverge(user: UserState) -> None:
    """Give the owner a newer answer of a pair than the one another owner holds."""
    state.clear_dismissal(user, PERSON_1, "person", PERSON_3)


def _decision(candidate: str) -> state.Decision:
    return state.Decision("person", "merge", state.pair_detail(PERSON_1, "person", candidate), "page")


def _opinion(asset_id: str, turn: int) -> state.Opinion:
    return state.Opinion(asset_id, "clip", turn, None, "print", {"name": "clip"})


def _rotation_opinion(asset_id: str, turn: int) -> state.Opinion:
    return state.Opinion(asset_id, "rotation", turn, None, "print", {"name": "rotation", "revision": "revision"})


def _features(asset_id: str, failure: str | None = None) -> state.PhotoFeatures:
    return state.PhotoFeatures(asset_id, "version", 1, failure, b"color", b"gray")


def quiet(_result: object) -> None:
    """For a call whose answer is a new id or a time, which no two runs share."""


Call = Callable[[UserState, World], object]

CALLS: dict[str, list[Call]] = {
    "accept_turn": [lambda u, w: state.accept_turn(u, w.turn)],
    "accepted_turns": [lambda u, w: state.accepted_turns(u)],
    "add_confirmations": [lambda u, w: state.add_confirmations(u, PERSON_1, {FACE_1: {}})],
    "add_dismissal": [
        lambda u, w: state.add_dismissal(u, PERSON_1, "person", PERSON_2),
        lambda u, w: state.add_dismissal(u, PERSON_1, "person", PERSON_3),
        lambda u, w: state.add_dismissal(u, PERSON_1, "face", FACE_1),
    ],
    "add_suspects": [
        lambda u, w: state.add_suspects(u, [Proposal(ASSET_4, "search")], set(), NO_MARK),
        lambda u, w: state.add_suspects(u, [Proposal(ASSET_2, "clip", ASSET_4)], set(), NO_MARK),
    ],
    "all_confirmations": [lambda u, w: state.all_confirmations(u)],
    "all_dismissals": [lambda u, w: state.all_dismissals(u)],
    "answer_duplicate_pair": [lambda u, w: state.answer_duplicate_pair(u, ASSET_1, ASSET_2, "different")],
    "asset_changes": [
        lambda u, w: state.asset_changes(u, outcomes=("sent",)),
        lambda u, w: state.asset_changes(u, [ASSET_4], ("sent",)),
    ],
    "change_mark": [lambda u, w: state.change_mark(u)],
    "clear_confirmations": [lambda u, w: state.clear_confirmations(u, PERSON_1, [FACE_1])],
    "clear_dismissal": [lambda u, w: state.clear_dismissal(u, PERSON_2, "person", PERSON_1)],
    "clear_dismissals": [lambda u, w: state.clear_dismissals(u, PERSON_1)],
    "clip_checked_ids": [lambda u, w: state.clip_checked_ids(u, w.classifier)],
    "clip_classifier": [lambda u, w: state.clip_classifier(u, MODEL, VERSION)],
    "confirmed_faces": [lambda u, w: state.confirmed_faces(u, PERSON_1)],
    "dismiss_answers": [lambda u, w: state.dismiss_answers(u, [ASSET_3])],
    "dismissed_for": [
        lambda u, w: state.dismissed_for(u, PERSON_1),
        lambda u, w: state.dismissed_for(u, PERSON_2),
    ],
    "drop_stale_duplicate_pairs": [lambda u, w: state.drop_stale_duplicate_pairs(u, "engine-b")],
    "drop_turns": [lambda u, w: state.drop_turns(u, w.turns)],
    "duplicate_answers": [lambda u, w: state.duplicate_answers(u)],
    "duplicate_pairs": [lambda u, w: state.duplicate_pairs(u, ENGINE)],
    "finish_merge": [lambda u, w: quiet(state.finish_merge(u, w.open_run, "completed", {}))],
    "flag_suspect": [
        lambda u, w: state.flag_suspect(u, ASSET_1, "flag"),
        lambda u, w: state.flag_suspect(u, ASSET_5, "flag", seen=state.Seen(edits_fingerprint="b")),
    ],
    "get_merge": [lambda u, w: state.get_merge(u, w.merge)],
    "get_merge_payload": [lambda u, w: state.get_merge_payload(u, w.merge)],
    "is_duplicate_asset": [lambda u, w: state.is_duplicate_asset(u, ASSET_1)],
    "is_queued": [lambda u, w: state.is_queued(u, ASSET_1)],
    "job_requests": [lambda u, w: state.job_requests(u, [w.request])],
    "journal_change": [
        lambda u, w: quiet(
            state.journal_change(
                u, NewChange(w.open_run, ASSET_1, "live", [], ROTATE, "sha", [], "sent"), clear_proposal=True
            )
        )
    ],
    "journal_job_request": [
        lambda u, w: quiet(state.journal_job_request(u, state.DETECTION_JOB, [ASSET_2], "live", None, "pending"))
    ],
    "known_duplicate_pairs": [lambda u, w: state.known_duplicate_pairs(u)],
    "last_detection_request": [lambda u, w: state.last_detection_request(u)],
    "later_merges": [lambda u, w: state.later_merges(u, 0, PERSON_1)],
    "later_moves": [lambda u, w: state.later_moves(u, 0)],
    "holding_ids": [lambda u, w: state.holding_ids(u)],
    "holding_sources": [lambda u, w: state.holding_sources(u)],
    "latest_clip_classifier": [lambda u, w: state.latest_clip_classifier(u)],
    "list_changes": [
        lambda u, w: state.list_changes(u, None, 10),
        lambda u, w: state.list_changes(u, ASSET_4, 10),
    ],
    "list_decisions": [lambda u, w: state.list_decisions(u, 0, 100)],
    "list_merges": [lambda u, w: state.list_merges(u)],
    "live_undo_rows": [lambda u, w: state.live_undo_rows(u, w.merge)],
    "move_created": [lambda u, w: state.move_created(u)],
    "move_undo_rows": [lambda u, w: state.move_undo_rows(u, w.move)],
    "move_undo_state": [lambda u, w: state.move_undo_state(u, w.move)],
    "open_detection_requests": [lambda u, w: state.open_detection_requests(u, ASSET_1, None)],
    "pair_rows": [lambda u, w: state.pair_rows(u, ASSET_1)],
    "record_clip_check": [
        lambda u, w: state.record_clip_check(u, w.classifier, _opinion(ASSET_4, 0), None, set(), NO_MARK),
        lambda u, w: state.record_clip_check(
            u, w.classifier, _opinion(ASSET_4, 90), Proposal(ASSET_4, "clip", None, 90, 0.9), set(), NO_MARK
        ),
    ],
    "all_opinions": [lambda u, w: state.all_opinions(u)],
    "advance_rotation_mark": [lambda u, w: state.advance_rotation_mark(u, "revision", 0.5)],
    "judged_ids": [lambda u, w: state.judged_ids(u, "rotation", "revision")],
    "unqueued_opinions": [lambda u, w: state.unqueued_opinions(u, "rotation", "revision")],
    "compared_suspects": [lambda u, w: state.compared_suspects(u)],
    "record_rotation_look": [
        lambda u, w: state.record_rotation_look(u, _rotation_opinion(ASSET_4, 0), None, set(), NO_MARK),
        lambda u, w: state.record_rotation_look(
            u, _rotation_opinion(ASSET_4, 90), Proposal(ASSET_4, "rotation", None, 90, 0.9), set(), NO_MARK
        ),
    ],
    "rotation_mark": [lambda u, w: state.rotation_mark(u)],
    "record_upright_opinions": [
        lambda u, w: state.record_upright_opinions(u, [_opinion(ASSET_1, 0), _opinion(ASSET_2, 0)], set(), NO_MARK)
    ],
    "remove_turns": [lambda u, w: state.remove_turns(u, [ASSET_1])],
    "replace_bulk_turns": [lambda u, w: state.replace_bulk_turns(u, [w.turn])],
    "save_merge_results": [lambda u, w: state.save_merge_results(u, w.open_run, {"changed": True})],
    "schedule_watermark": [lambda u, w: state.schedule_watermark(u)],
    "set_change_outcome": [lambda u, w: state.set_change_outcome(u, w.change, "unknown", "detail", w.turn)],
    "set_job_request_outcome": [lambda u, w: state.set_job_request_outcome(u, w.request, "refused", "detail")],
    "set_ready": [
        lambda u, w: state.set_ready(u, w.change, expired=True),
        lambda u, w: state.set_ready(u, w.ready),
    ],
    "set_schedule_watermark": [lambda u, w: state.set_schedule_watermark(u, "2031-01-01T00:00:00Z")],
    "correct_answer": [
        lambda u, w: state.correct_answer(u, ASSET_3, "unclear", "b", set(), NO_MARK, "page", {}),
        lambda u, w: state.correct_answer(u, ASSET_3, 90, "b", set(), NO_MARK, "page", {}),
    ],
    "set_suspect_status": [
        lambda u, w: state.set_suspect_status(u, [ASSET_1], "dismissed", set(), {}, NO_MARK),
        lambda u, w: state.set_suspect_status(u, [ASSET_3], "pending", set(), {}, NO_MARK),
    ],
    "start_merge": [
        lambda u, w: quiet(state.start_merge(u, PERSON_1, {}, "live", {}, unconfirmed=[FACE_1])),
        lambda u, w: quiet(state.start_merge(u, PERSON_1, {}, "live", {}, released_run=w.move)),
        lambda u, w: quiet(state.start_merge(u, PERSON_1, {}, "live", {}, dismissed=[FACE_1])),
    ],
    "store_clip_classifier": [
        lambda u, w: quiet(state.store_clip_classifier(u, MODEL, VERSION, 4, b"x", "{}", 100, 0.8))
    ],
    "store_duplicate_pair": [lambda u, w: state.store_duplicate_pair(u, w.pair)],
    "stored_turns": [lambda u, w: state.stored_turns(u, [w.turn])],
    "suspects": [lambda u, w: state.suspects(u)],
    "take_duplicate_seed": [lambda u, w: state.take_duplicate_seed(u)],
    "turn_opinions": [lambda u, w: state.turn_opinions(u, [ASSET_2, ASSET_4])],
    "undo_created": [lambda u, w: state.undo_created(u)],
    "undo_state": [lambda u, w: state.undo_state(u, w.merge)],
    "undos_of_older_runs": [lambda u, w: state.undos_of_older_runs(u, w.merge)],
    "unpair": [lambda u, w: state.unpair(u, [ASSET_1])],
    "held_features": [lambda u, w: state.held_features(u)],
    "store_features": [lambda u, w: state.store_features(u, [_features(ASSET_1, "again"), _features(ASSET_4)])],
    "drop_missing_features": [lambda u, w: state.drop_missing_features(u, [ASSET_2])],
}


def takes_a_user() -> set[str]:
    return {
        name
        for name, value in vars(state).items()
        if inspect.isfunction(value)
        and value.__module__ == state.__name__
        and not name.startswith("_")
        and any(each.annotation is UserState for each in inspect.signature(value).parameters.values())
    }


def test_every_table_with_an_owner_column_is_claimed_with_the_owned_ones(tmp_path: Path) -> None:
    query = (
        "SELECT t.name FROM sqlite_master t JOIN pragma_table_info(t.name) c "
        "WHERE t.type = 'table' AND c.name = 'owner_id'"
    )
    with closing(open_state(tmp_path)) as conn:
        found = {str(row[0]) for row in conn.execute(query)}
    assert found - {"key_owners"} == set(OWNED)


def test_every_function_that_takes_a_user_is_checked_for_isolation() -> None:
    assert takes_a_user() == set(CALLS)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Set the time every stored row is stamped with, so two databases can be compared."""
    stamp = [""]
    monkeypatch.setattr(state, "now", lambda: stamp[0])

    def to(day: str) -> None:
        stamp[0] = f"2030-01-{day}T00:00:00+00:00"

    return to


@pytest.mark.parametrize("seeded", [False, True], ids=["b-empty", "b-seeded"])
@pytest.mark.parametrize("name", sorted(CALLS))
def test_one_owner_never_sees_or_changes_anothers_rows(
    tmp_path: Path, clock: Callable[[str], None], name: str, seeded: bool
) -> None:
    """A call by B answers and stores what it would with no A, and leaves A's rows alone.

    B with no rows is given A's ids.
    B with rows of its own is seeded first, so its ids are those of a database of its own.
    A's answers are then the newer ones.
    """
    shared, alone = tmp_path / "shared", tmp_path / "alone"
    open_state(alone).close()
    clock("01")
    own = None
    if seeded:
        seed(UserState(shared, OWNER_B))
        own = seed(UserState(alone, OWNER_B))
    clock("02")
    theirs = seed(UserState(shared, OWNER_A), tag="a")
    diverge(UserState(shared, OWNER_A))
    world = theirs if own is None else own
    before = dump(shared, OWNER_A)
    clock("03")
    for call in CALLS[name]:
        assert call(UserState(shared, OWNER_B), world) == call(UserState(alone, OWNER_B), world)
    assert dump(shared, OWNER_A) == before
    assert dump(shared, OWNER_B, VOLATILE) == dump(alone, OWNER_B, VOLATILE)


def test_the_startup_sweep_closes_each_owners_changes_under_its_own_run(tmp_path: Path) -> None:
    """B also holds a change filed under A's run id, which no run writes, to show the sweep reads by owner."""
    a, b = UserState(tmp_path, OWNER_A), UserState(tmp_path, OWNER_B)

    def sent(user: UserState, run_id: int) -> int:
        change = NewChange(run_id, ASSET_1, "live", [], ROTATE, "sha", [], "sent")
        return state.journal_change(user, change, clear_proposal=False)

    runs: dict[str, int] = {}
    merges: dict[str, int] = {}
    changes: dict[str, int] = {}
    for user in (a, b):
        item = {"asset_id": ASSET_1, "turn": 90, "edits_fingerprint": "print", "outcome": "sent"}
        runs[user.owner_id], _ = state.start_merge(user, None, {}, "live", {"items": [item]}, kind=APPLY_KIND)
        changes[user.owner_id] = sent(user, runs[user.owner_id])
        merges[user.owner_id], _ = state.start_merge(user, PERSON_1, {}, "live", {})
    stray = sent(b, runs[OWNER_A])

    def swept(user: UserState) -> dict[int, str | None]:
        return {change.id: change.outcome for change in state.list_changes(user, None, 10)}

    def recorded(user: UserState) -> list[tuple[str, int | None]]:
        return [(each["action"], each["run_id"]) for each in state.list_decisions(user, 0, 100)[0]]

    assert state.interrupt_open_merges(tmp_path, {APPLY_KIND: sweep_edit_run, state.MERGE_KIND: state.sweep_merge}) == 4
    assert swept(a) == {changes[OWNER_A]: "interrupted"}
    assert swept(b) == {changes[OWNER_B]: "interrupted", stray: "sent"}
    for user in (a, b):
        row = state.get_merge(user, runs[user.owner_id])
        assert row is not None
        assert [each["change_id"] for each in row["results"]["items"]] == [changes[user.owner_id]]
        assert recorded(user) == [("applied", runs[user.owner_id]), ("ended", merges[user.owner_id])]


def test_two_owners_with_the_same_keys_do_not_touch_each_other(tmp_path: Path, clock: Callable[[str], None]) -> None:
    clock("01")
    seed(UserState(tmp_path, OWNER_A))
    first = dump(tmp_path, OWNER_A)
    seed(UserState(tmp_path, OWNER_B))
    assert dump(tmp_path, OWNER_A) == first
    differs = VOLATILE | {"owner_id", "classifier_id", "detail_json", "payload_json"}
    for table, rows in dump(tmp_path, OWNER_B, differs).items():
        assert rows, table
        assert rows == [{name: row[name] for name in row if name not in differs} for row in first[table]], table


def test_one_owners_answer_leaves_anothers_pair_waiting(tmp_path: Path) -> None:
    pair = DuplicatePair(ASSET_1, ASSET_2, "clip", 0.99, (4, 3), (4, 3), "{}", ENGINE)
    a, b = UserState(tmp_path, OWNER_A), UserState(tmp_path, OWNER_B)
    for user in (a, b):
        state.store_duplicate_pair(user, pair)
    state.answer_duplicate_pair(b, ASSET_1, ASSET_2, "same")
    assert state.duplicate_pairs(a, ENGINE) == [(pair, None)]
    assert state.duplicate_pairs(b, ENGINE) == [(pair, "same")]


V14_ROWS = {
    "merge_journal": "(id, created_at, anchor_person_id, payload_json, outcome, mode, results_json, kind) "
    "VALUES (7, '2026-01-01T00:00:00+00:00', 'p', '{}', 'completed', 'live', '{}', 'merge')",
    "asset_edit_changes": "(id, run_id, asset_id, outcome) VALUES (8, 7, 'a', 'verified')",
    "immich_job_requests": "(id, name, outcome) VALUES (9, 'refresh-faces', 'sent')",
    "decisions": "(id, decided_at, kind, action, detail_json) VALUES (10, 't', 'turn', 'flag', '{}')",
    "clip_classifiers": "VALUES (11, 'm', 'v', 4, x'00', '{}', 100, 0.9, 't')",
    "clip_checks": "VALUES ('a', 11, 90, 0.5, 't')",
    "orientation_suspects": "VALUES ('a', 'clip', 'b', 90, 0.5, 'pending', 't', 'u', 'f', '{}')",
    "dismissals": "VALUES (12, 't', 'p', 'face', 'f')",
    "confirmations": "VALUES ('p', 'f', 't')",
    "duplicate_pairs": "VALUES ('a', 'b', 'clip', 0.9, 1, 2, 3, 4, '{}', 'k', 't')",
    "duplicate_answers": "VALUES ('a', 'b', 'same', 't', 'clip', 0.9, 1, 2, 3, 4, '{}', 'k', 1)",
    "accepted_turns": "VALUES (13, 'a', 90, 'f', 1, 't', 2)",
    "orientation_schedule": "VALUES (1, 'w', 't')",
    "duplicate_seed": "VALUES (1, 5)",
}


def version_fourteen(config_dir: Path) -> None:
    """A state.db as the release before owners left it, with a row in every table that now has one."""
    config_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(config_dir / "state.db")) as conn:
        conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        for version, script in enumerate(state.MIGRATIONS[:14], start=1):
            conn.executescript(f"BEGIN;{script}INSERT INTO schema_version (version) VALUES ({version});COMMIT;")
        with conn:
            for table, values in V14_ROWS.items():
                conn.execute(f"INSERT INTO {table} {values}")
            conn.execute("UPDATE sqlite_sequence SET seq = 40 WHERE name = 'accepted_turns'")


def rows_of(config_dir: Path) -> dict[str, list[dict[str, Any]]]:
    with closing(sqlite3.connect(config_dir / "state.db")) as conn:
        conn.row_factory = sqlite3.Row
        return {table: [dict(row) for row in conn.execute(f"SELECT * FROM {table}").fetchall()] for table in V14_ROWS}


def indexes(conn: sqlite3.Connection) -> set[str]:
    query = "SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL"
    return {row[0] for row in conn.execute(query)}


def test_the_owner_migration_keeps_every_row_unclaimed(tmp_path: Path) -> None:
    version_fourteen(tmp_path)
    before = rows_of(tmp_path)
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        earlier = indexes(conn)
    with closing(open_state(tmp_path)) as conn:
        assert indexes(conn) == earlier | {"decisions_owner", "photo_features_versions"}
        assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'accepted_turns'").fetchone()[0] == 40
        for unique in conn.execute("SELECT name FROM pragma_index_list('accepted_turns') WHERE \"unique\""):
            columns = [row[2] for row in conn.execute(f"PRAGMA index_info({unique[0]})")]
            assert columns == ["owner_id", "asset_id"]
        for insert in (
            "INSERT INTO orientation_suspects VALUES ('', 'z', 'flag', NULL, 45, NULL, 'pending', 't', 't', "
            "NULL, NULL)",
            "INSERT INTO dismissals VALUES ('', 99, 't', 'p', 'asset', 'f', NULL)",
            "INSERT INTO duplicate_pairs VALUES ('', 'b', 'a', 'clip', 0.9, 1, 2, 3, 4, '{}', 'k', 't')",
            "INSERT INTO duplicate_answers VALUES ('', 'a', 'c', 'no', 't', 'clip', 0.9, 1, 2, 3, 4, '{}', 'k', 0)",
            "INSERT INTO accepted_turns VALUES ('', 99, 'z', 45, 'f', 0, 't', 1)",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                conn.execute(insert)
    after = rows_of(tmp_path)
    for table, rows in before.items():
        expected = [{name: value for name, value in row.items() if name != "id"} for row in rows]
        added = ("id", "owner_id", "run_id") if table == "dismissals" else ("id", "owner_id")
        kept = [{name: value for name, value in row.items() if name not in added} for row in after[table]]
        assert kept == expected, table
        assert [row.get("owner_id", UNCLAIMED) for row in after[table]] == [UNCLAIMED] * len(rows), table
        if table not in ("orientation_schedule", "duplicate_seed"):
            assert [row.get("id") for row in after[table]] == [row.get("id") for row in rows], table


def key_owner(config_dir: Path, owner: str = OWNER_A, key: str = KEY) -> KeyOwner:
    return KeyOwner(config_dir, key, lambda: owner)


def down() -> str:
    raise OwnerLookupError("Immich is down", retryable=True)


def test_an_old_database_is_served_while_immich_is_down_and_claimed_at_the_first_lookup(tmp_path: Path) -> None:
    """Every owned table holds a claimed row, but those of tables that nothing in a version 14 file fills."""
    version_fourteen(tmp_path)
    answers: list[Callable[[], str]] = [down, lambda: OWNER_A]
    owner = KeyOwner(tmp_path, KEY, lambda: answers.pop(0)())
    user = UserState(tmp_path, owner.known)
    held = user.fixed()
    with pytest.raises(OwnerLookupError):
        owner.resolve()
    assert (user.owner_id, state.confirmed_faces(user, "p")) == (UNCLAIMED, {"f"})
    assert owner.resolve() == OWNER_A
    assert (user.owner_id, held.owner_id) == (OWNER_A, OWNER_A)
    assert state.confirmed_faces(held, "p") == {"f"}
    claimed = dump(tmp_path, OWNER_A)
    assert [table for table, rows in claimed.items() if not rows] == ["rotation_marks", "photo_features"]
    assert not any(dump(tmp_path, UNCLAIMED).values())
    with closing(open_state(tmp_path)) as conn:
        stored = conn.execute("SELECT key_sha256, owner_id FROM key_owners").fetchall()
    assert stored == [(hashlib.sha256(KEY.encode()).hexdigest(), OWNER_A)]


def test_an_unclaimed_row_replaces_the_owners_older_one(tmp_path: Path) -> None:
    mine, unclaimed = UserState(tmp_path, OWNER_A), UserState(tmp_path, UNCLAIMED)
    state.set_schedule_watermark(mine, "old")
    state.set_schedule_watermark(unclaimed, "new")
    for user, fingerprint in ((mine, "old"), (unclaimed, "new")):
        state.add_suspects(user, [Proposal(ASSET_1, "search")], set(), NO_MARK)
        assert state.accept_turn(user, TurnItem(ASSET_1, 90, fingerprint))
    key_owner(tmp_path).resolve()
    assert state.schedule_watermark(mine) == "new"
    assert [turn.edits_fingerprint for turn in state.accepted_turns(mine)] == ["new"]
    assert len(state.suspects(mine)) == 1


def test_the_owner_is_remembered_while_immich_is_down(tmp_path: Path) -> None:
    assert key_owner(tmp_path).resolve() == OWNER_A
    restarted = KeyOwner(tmp_path, KEY, down)
    assert restarted.known() == OWNER_A
    assert UserState(tmp_path, restarted.known).fixed().owner_id == OWNER_A


def test_another_users_key_sees_only_that_users_rows(tmp_path: Path) -> None:
    key_owner(tmp_path).resolve()
    state.add_confirmations(UserState(tmp_path, OWNER_A), PERSON_1, {FACE_1: {}})
    other = key_owner(tmp_path, OWNER_B, "other-key")
    assert other.known() == UNCLAIMED
    assert other.resolve() == OWNER_B
    assert state.confirmed_faces(UserState(tmp_path, other.known), PERSON_1) == set()
    assert state.confirmed_faces(UserState(tmp_path, OWNER_A), PERSON_1) == {FACE_1}


def test_a_failed_claim_keeps_nothing_and_the_next_lookup_tries_again(tmp_path: Path) -> None:
    version_fourteen(tmp_path)
    with closing(open_state(tmp_path)) as conn, conn:
        conn.execute("CREATE TRIGGER fail BEFORE UPDATE ON duplicate_seed BEGIN SELECT RAISE(ABORT, 'full'); END")
    before = dump(tmp_path, UNCLAIMED)
    owner = key_owner(tmp_path)
    with pytest.raises(OwnerLookupError) as failed:
        owner.resolve()
    assert failed.value.retryable
    assert KEY not in str(failed.value)
    assert (owner.known(), dump(tmp_path, UNCLAIMED)) == (UNCLAIMED, before)
    with closing(open_state(tmp_path)) as conn, conn:
        assert conn.execute("SELECT COUNT(*) FROM key_owners").fetchone()[0] == 0
        conn.execute("DROP TRIGGER fail")
    assert owner.resolve() == OWNER_A
    assert owner.known() == OWNER_A


def test_two_threads_resolving_at_once_look_the_owner_up_once(tmp_path: Path) -> None:
    looking, release = threading.Event(), threading.Event()
    lookups: list[str] = []

    def lookup() -> str:
        lookups.append(OWNER_A)
        looking.set()
        assert release.wait(5)
        return OWNER_A

    owner = KeyOwner(tmp_path, KEY, lookup)
    found: list[str] = []
    threads = [threading.Thread(target=lambda: found.append(owner.resolve())) for _ in range(2)]
    for thread in threads:
        thread.start()
    assert looking.wait(5)
    assert owner.known() == UNCLAIMED
    release.set()
    for thread in threads:
        thread.join(5)
    assert (found, lookups) == ([OWNER_A, OWNER_A], [OWNER_A])


def test_with_no_key_the_owner_is_the_unclaimed_one(tmp_path: Path) -> None:
    assert KeyOwner().known() == UNCLAIMED
    owner = KeyOwner(tmp_path, None, None)
    assert owner.known() == UNCLAIMED
    with pytest.raises(OwnerLookupError):
        owner.resolve()
    assert not (tmp_path / "state.db").exists()


def test_an_old_database_is_still_served_once_its_owner_is_resolved(tmp_path: Path, corpus: Corpus) -> None:
    anchor, other = corpus.largest_person[0], corpus.largest_person[1]
    environment = make_env(tmp_path)
    version_fourteen(environment.config_dir)
    with closing(sqlite3.connect(environment.config_dir / "state.db")) as conn, conn:
        conn.execute("DELETE FROM decisions")
        conn.execute(
            "INSERT INTO dismissals (created_at, anchor_person_id, candidate_kind, candidate_id) "
            "VALUES ('t', ?, 'person', ?)",
            (anchor, other),
        )
        conn.execute("INSERT INTO confirmations VALUES (?, 'face-1', 't')", (anchor,))
        conn.execute("UPDATE orientation_suspects SET asset_id = ?, pair_asset_id = NULL", (ASSET_1,))
        conn.execute("UPDATE accepted_turns SET asset_id = ?", (ASSET_1,))
    stub = library_stub(corpus)
    workbench = Workbench(stub.face_source())
    workbench.load()
    transport = stub.transport()
    owner = key_owner(environment.config_dir)
    client = TestClient(
        create_app(
            Dependencies(
                env=environment,
                settings=SettingsStore(environment.config_dir),
                client_factory=lambda url, key: ImmichClient(url or URL, key, transport=transport),
                database_check=lambda _url: DatabaseStatus(reachable=True, schema_ok=True),
                workbench=workbench,
                key_owner=owner,
            )
        )
    )

    def served() -> list[object]:
        user = UserState(environment.config_dir, owner.known)
        candidates = client.get("/api/candidates", params={"anchor": anchor, "cap": 0.6}).json()
        return [
            [each["journal_id"] for each in client.get("/api/merges").json()],
            candidates["dismissed"],
            state.confirmed_faces(user, anchor),
            [row.asset_id for row in state.suspects(user)],
            [turn.asset_id for turn in state.accepted_turns(user)],
            client.get("/api/duplicates").json()["same"],
        ]

    expected = [[7], [{"kind": "person", "id": other}], {"face-1"}, [ASSET_1], [ASSET_1], 1]
    assert served() == expected
    owner.resolve()
    assert served() == expected
    assert not any(dump(environment.config_dir, UNCLAIMED).values())
