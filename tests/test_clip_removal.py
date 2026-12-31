"""The migration that removes the CLIP scan's data, over a state.db of the version before it."""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from support import asset_id
from test_rotation_scan import Library
from test_state import at_version

from immich_merge import rotation_model, state
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.state import MIGRATIONS, UNCLAIMED, open_state

BEFORE = next(number for number, script in enumerate(MIGRATIONS) if "DROP TABLE clip_checks" in script)
OWNERS = (UNCLAIMED, "another-user")
UNEDITED = edits_fingerprint([])
ROTATE = [{"action": "rotate", "parameters": {"angle": 90}}]
CLIP = '{"name": "clip"}'
STAMP = "2026-01-01T00:00:00+00:00"
CHANGED = {"schema_version", "orientation_suspects", "turn_opinions", "clip_classifiers", "clip_checks"}
"""The tables the migration writes. It has to leave every other one alone."""


@dataclass(frozen=True)
class Kind:
    """One kind of queue row, and what the migration does to it.

    It is kept, gone, cleared to the duplicate scan, or left flagged, both of which take its turn away.
    """

    number: int
    fate: str
    source: str = "clip"
    status: str = "pending"
    turn: int | None = 90
    pair: int | None = None
    accepted: bool = False
    changes: tuple[tuple[str, str, bool], ...] = ()
    """Each journaled change as its mode, its outcome, and whether it is an undo."""
    records: tuple[str, ...] = ()
    """The actions the decision record holds of the photo, oldest first."""


KINDS = {
    "unanswered": Kind(1, "gone"),
    "unanswered upside down": Kind(2, "gone", turn=180),
    "paired with another": Kind(3, "cleared", pair=4),
    "the partner it names": Kind(4, "kept", source="duplicates"),
    "named as a partner": Kind(5, "cleared"),
    "the row that names it": Kind(6, "kept", source="duplicates", pair=5),
    "accepted": Kind(7, "kept", accepted=True),
    "accepted and paired": Kind(8, "kept", accepted=True, pair=4),
    "dismissed": Kind(9, "kept", status="dismissed"),
    "applied": Kind(10, "kept", turn=None, changes=(("live", "verified", False),)),
    "undone": Kind(11, "kept", turn=None, changes=(("live", "verified", False), ("live", "verified", True))),
    "proposed since its undo": Kind(12, "kept", changes=(("live", "verified", False), ("live", "verified", True))),
    "applied with no confirmation": Kind(13, "kept", changes=(("live", "unknown", False),)),
    "applied when the app stopped": Kind(14, "kept", changes=(("live", "interrupted", False),)),
    "in flight when the app was killed": Kind(15, "kept", changes=(("live", "sent", False),)),
    "applied in dry run": Kind(16, "gone", changes=(("dry_run", "simulated", False),)),
    "refused by immich": Kind(17, "gone", changes=(("live", "refused", False),)),
    "without a turn": Kind(18, "kept", turn=None),
    "from the rotation model": Kind(19, "kept", source="rotation"),
    "from a text search": Kind(20, "kept", source="search", turn=None),
    "flagged": Kind(21, "kept", source="flag", turn=None),
    "imported": Kind(22, "kept", source="import"),
    "flagged and proposed since": Kind(23, "flagged", records=("flag",)),
    "flagged since its turn": Kind(24, "flagged", turn=None, records=("flag",)),
    "flagged and paired": Kind(25, "flagged", pair=26, records=("flag",)),
    "the flagged one's partner": Kind(26, "kept", source="duplicates"),
    "flagged and named as a partner": Kind(27, "flagged", records=("flag",)),
    "the row that names the flagged one": Kind(28, "kept", source="duplicates", pair=27),
    "flagged and accepted": Kind(29, "kept", accepted=True, records=("flag", "accept")),
    "flagged, then a turn taken back": Kind(30, "flagged", records=("flag", "accept", "take_back")),
    "flagged, then dismissed": Kind(31, "kept", status="dismissed", records=("flag", "dismiss")),
    "dismissed, with a flag as its last record": Kind(35, "kept", status="dismissed", records=("flag",)),
    "a flag taken back": Kind(32, "gone", records=("flag", "dismiss", "restore")),
    "flagged again after that": Kind(33, "flagged", records=("flag", "dismiss", "flag")),
    "flagged and undone since": Kind(
        34, "flagged", changes=(("live", "verified", False), ("live", "verified", True)), records=("flag",)
    ),
}


def insert(conn: sqlite3.Connection, table: str, **values: Any) -> None:
    marks = ", ".join("?" * len(values))
    conn.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({marks})", tuple(values.values()))


def insert_opinion(conn: sqlite3.Connection, owner: str, asset: str, detector: str, turn: int) -> None:
    detail = {**rotation_model.detector(), "position": 0.5} if detector == "rotation" else {"name": detector}
    insert(
        conn,
        "turn_opinions",
        owner_id=owner,
        asset_id=asset,
        detector=detector,
        turn=turn,
        confidence=0.9 if turn else None,
        edits_fingerprint=UNEDITED,
        detector_json=json.dumps(detail),
        judged_at=STAMP,
    )


def insert_kind(conn: sqlite3.Connection, owner: str, kind: Kind) -> None:
    asset = asset_id(kind.number)
    proposed = kind.turn is not None
    insert(
        conn,
        "orientation_suspects",
        owner_id=owner,
        asset_id=asset,
        source=kind.source,
        pair_asset_id=None if kind.pair is None else asset_id(kind.pair),
        proposed_turn=kind.turn,
        confidence=0.8 if proposed else None,
        status=kind.status,
        created_at=STAMP,
        updated_at=STAMP,
        proposal_fingerprint=UNEDITED if proposed else None,
        detector_json=CLIP if proposed else None,
    )
    if kind.accepted:
        insert(
            conn,
            "accepted_turns",
            owner_id=owner,
            asset_id=asset,
            turn=90,
            edits_fingerprint=UNEDITED,
            bulk=1,
            accepted_at=STAMP,
        )
    for action in kind.records:
        record = {"kind": "turn", "action": action, "detail_json": json.dumps({"asset_id": asset})}
        insert(conn, "decisions", owner_id=owner, decided_at=STAMP, **record)
    for mode, outcome, undo in kind.changes:
        insert(
            conn,
            "asset_edit_changes",
            owner_id=owner,
            asset_id=asset,
            created_at=STAMP,
            mode=mode,
            outcome=outcome,
            before_json=json.dumps(ROTATE if undo else []),
            after_json=json.dumps([] if undo else ROTATE),
            face_ids_json="[]",
            undo_of=1 if undo else None,
        )


def insert_untouched(conn: sqlite3.Connection, owner: str) -> None:
    """One row in each table the migration leaves alone and no kind of queue row fills."""
    pair = {"owner_id": owner, "first": asset_id(1), "second": asset_id(2), "source": "immich", "clip_score": 0.9}
    pair |= {"first_width": 4, "first_height": 3, "second_width": 4, "second_height": 3}
    pair |= {"verdicts_json": "{}", "engine_key": "engine"}
    seeded: dict[str, dict[str, Any]] = {
        "merge_journal": {"owner_id": owner, "created_at": STAMP, "finished_at": STAMP, "mode": "live"},
        "immich_config_changes": {"created_at": STAMP, "path": "machineLearning", "outcome": "verified"},
        "settings_audit": {"created_at": STAMP, "before_json": "{}", "after_json": "{}"},
        "immich_job_requests": {"owner_id": owner, "created_at": STAMP, "asset_ids_json": "[]", "outcome": "accepted"},
        "decisions": {
            "owner_id": owner,
            "decided_at": STAMP,
            "kind": "turn",
            "action": "flag",
            "detail_json": "{}",
        },
        "dismissals": {
            "owner_id": owner,
            "created_at": STAMP,
            "anchor_person_id": "anchor",
            "candidate_kind": "person",
            "candidate_id": "candidate",
        },
        "confirmations": {"owner_id": owner, "person_id": "person", "face_id": "face", "created_at": STAMP},
        "duplicate_pairs": {**pair, "scored_at": STAMP},
        "duplicate_answers": {**pair, "answer": "same", "answered_at": STAMP},
        "orientation_schedule": {"owner_id": owner, "watermark": STAMP, "updated_at": STAMP},
        "duplicate_seed": {"owner_id": owner, "next_seed": 7},
        "key_owners": {"key_sha256": f"key of {owner}", "owner_id": owner, "resolved_at": STAMP},
        "rotation_marks": {"owner_id": owner, "revision": "r", "position": 0.5, "updated_at": STAMP},
        "photo_features": {
            "owner_id": owner,
            "asset_id": asset_id(1),
            "preview_version": "p",
            "features_version": 1,
            "analyzed_at": STAMP,
            "color": b"c",
            "gray": b"g",
        },
    }
    for table, values in seeded.items():
        insert(conn, table, **values)


def write_before(config_dir: Path, owners: tuple[str, ...] = OWNERS) -> None:
    """A state.db of the version before, with every kind of row for each owner, and the CLIP scan's own tables."""
    config_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(config_dir / "state.db")) as conn:
        at_version(conn, BEFORE)
        with conn:
            for number, owner in enumerate(owners, start=1):
                for kind in KINDS.values():
                    insert_kind(conn, owner, kind)
                    for detector in ("clip", "rotation"):
                        insert_opinion(conn, owner, asset_id(kind.number), detector, 90)
                insert(
                    conn,
                    "clip_classifiers",
                    id=number,
                    owner_id=owner,
                    model_name="m",
                    immich_version="v",
                    dimension=1,
                    weights=b"w",
                    reference_json="{}",
                    sample_count=100,
                    holdout_accuracy=0.9,
                    trained_at=STAMP,
                )
                insert(conn, "clip_checks", asset_id=asset_id(1), classifier_id=number, best_turn=90, checked_at=STAMP)
                insert_untouched(conn, owner)


def rows(config_dir: Path, table: str) -> list[dict[str, Any]]:
    with closing(sqlite3.connect(config_dir / "state.db")) as conn:
        conn.row_factory = sqlite3.Row
        return sorted((dict(row) for row in conn.execute(f"SELECT * FROM {table}")), key=repr)


def version(config_dir: Path) -> int:
    with closing(sqlite3.connect(config_dir / "state.db")) as conn:
        return int(conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0])


def everything(config_dir: Path) -> dict[str, list[dict[str, Any]]]:
    with closing(sqlite3.connect(config_dir / "state.db")) as conn:
        query = "SELECT name FROM sqlite_master WHERE type = 'table'"
        tables = [str(row[0]) for row in conn.execute(query)]
    return {table: rows(config_dir, table) for table in tables}


def queue(config_dir: Path) -> dict[tuple[str, str], dict[str, Any]]:
    return {(row["owner_id"], row["asset_id"]): row for row in rows(config_dir, "orientation_suspects")}


def test_the_migration_takes_only_the_unanswered_cards_and_the_clip_data(tmp_path: Path) -> None:
    write_before(tmp_path)
    before = queue(tmp_path)
    untouched = {table: held for table, held in everything(tmp_path).items() if table not in CHANGED}
    assert [table for table, held in untouched.items() if not held] == []
    rotation = [row for row in rows(tmp_path, "turn_opinions") if row["detector"] == "rotation"]

    open_state(tmp_path).close()

    after = queue(tmp_path)
    cleared = {
        "source": "duplicates",
        "proposed_turn": None,
        "confidence": None,
        "proposal_fingerprint": None,
        "detector_json": None,
    }
    for owner in OWNERS:
        for name, kind in KINDS.items():
            key = (owner, asset_id(kind.number))
            fates = {"gone": None, "kept": before.get(key), "cleared": before[key] | cleared}
            fates["flagged"] = before[key] | cleared | {"source": "flag"}
            expected = fates[kind.fate]
            assert after.get(key) == expected, f"{name} of {owner!r}"
    assert {table: held for table, held in everything(tmp_path).items() if table not in CHANGED} == untouched
    assert rows(tmp_path, "turn_opinions") == rotation
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        names = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master")}
    assert not {name for name in names if name.startswith("clip_")}
    assert "unanswered_clip" not in names


def test_what_one_owner_holds_keeps_no_card_of_another(tmp_path: Path) -> None:
    write_before(tmp_path, (UNCLAIMED,))
    photo = asset_id(1)
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn, conn:
        other = "another-user"
        insert_kind(conn, other, Kind(1, "kept", accepted=True, changes=(("live", "verified", False),)))
        insert_kind(conn, other, Kind(99, "kept", source="duplicates", pair=1))

    open_state(tmp_path).close()

    assert (UNCLAIMED, photo) not in queue(tmp_path)
    assert queue(tmp_path)[("another-user", photo)]["source"] == "clip"


def test_one_owners_flag_and_dismissal_leave_anothers_alone(tmp_path: Path) -> None:
    write_before(tmp_path, (UNCLAIMED,))
    flagged, unflagged = KINDS["flagged and proposed since"], KINDS["unanswered"]
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn, conn:
        for kind, action in ((flagged, "dismiss"), (unflagged, "flag")):
            record = {"kind": "turn", "action": action, "detail_json": json.dumps({"asset_id": asset_id(kind.number)})}
            insert(conn, "decisions", owner_id="another-user", decided_at=STAMP, **record)

    open_state(tmp_path).close()

    after = queue(tmp_path)
    assert after[(UNCLAIMED, asset_id(flagged.number))]["source"] == "flag"
    assert (UNCLAIMED, asset_id(unflagged.number)) not in after


def test_a_second_start_changes_nothing(tmp_path: Path) -> None:
    write_before(tmp_path)
    open_state(tmp_path).close()
    after = everything(tmp_path)

    open_state(tmp_path).close()

    assert everything(tmp_path) == after


@pytest.mark.parametrize(
    "after_statement", ["CREATE TEMP TABLE unanswered_clip", "DROP TABLE unanswered_clip;", "DROP TABLE clip_checks;"]
)
def test_a_migration_that_fails_halfway_leaves_the_version_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_statement: str
) -> None:
    write_before(tmp_path)
    before = everything(tmp_path)
    script = MIGRATIONS[BEFORE]
    end = script.index(";", script.index(after_statement)) + 1
    broken = f"{script[:end]} INSERT INTO no_such_table VALUES (1); {script[end:]}"
    monkeypatch.setattr(state, "MIGRATIONS", [*MIGRATIONS[:BEFORE], broken])

    with pytest.raises(sqlite3.OperationalError, match="no_such_table"):
        open_state(tmp_path)

    assert version(tmp_path) == BEFORE
    assert everything(tmp_path) == before


def test_the_next_rotation_scan_proposes_only_where_a_card_went(tmp_path: Path) -> None:
    library = Library(tmp_path, count=max(kind.number for kind in KINDS.values()))
    write_before(tmp_path, (UNCLAIMED,))
    library.stub.assets[asset_id(KINDS["applied"].number)].edits = ROTATE
    open_state(tmp_path).close()
    kept = queue(tmp_path)

    document = library.run()

    assert document["state"] == "finished"
    after = queue(tmp_path)
    went = {asset_id(kind.number) for kind in KINDS.values() if kind.fate == "gone"}
    assert {asset for _, asset in after.keys() - kept.keys()} == went
    for asset in went:
        row = after[(UNCLAIMED, asset)]
        assert (row["source"], row["proposed_turn"], row["status"]) == ("rotation", 90, "pending")
    assert {key: after[key] for key in kept} == kept
    assert library.images.fetched == []
