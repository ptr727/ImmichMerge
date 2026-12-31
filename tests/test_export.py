"""`GET /api/export`, over HTTP against the stub."""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from stub_immich import StubAsset, StubImmich
from support import KEY, library_stub, make_app, run_end, user_state
from synthetic import Corpus
from test_orientation_api import asset_id, make_client

from immich_merge import get_version, state
from immich_merge.face_store import HOLDING_NAME, AssetEdit
from immich_merge.state import Decision, DuplicatePair, Proposal, TurnItem, UserState
from immich_merge.workbench import Workbench

NO_MARK = state.ChangeMark(0, frozenset())
BARE, TURNED, DISMISSED, OLD, ACCEPTED, FIRST, SECOND, GONE = (asset_id(n) for n in range(101, 109))
GONE_PERSON = "d0000000-0000-4000-8000-00000000dead"
ROTATE = [{"action": "rotate", "parameters": {"angle": 90}}]


@dataclass
class Library:
    """The stub with an asset for every photo of the corpus, and the ids the tests answer about."""

    stub: StubImmich
    client: TestClient
    user: UserState
    named: list[str]
    unnamed: list[str]
    faces_of: dict[str, list[str]]
    loose: list[str]
    asset_of: dict[str, str]
    size_of: dict[str, list[int]]
    box_of: dict[str, list[int]]

    def export(self) -> dict[str, Any]:
        response = self.client.get("/api/export")
        assert response.status_code == 200, response.text
        body: dict[str, Any] = response.json()
        return body


def build_library(tmp_path: Path, corpus: Corpus) -> Library:
    stub = library_stub(corpus)
    faces = corpus.faces
    for number, asset in enumerate(faces.assets):
        stub.assets[asset.id] = StubAsset(size=(4000, 3000), sha1=f"{number:040x}")
    for extra in (BARE, TURNED, DISMISSED, OLD, ACCEPTED, FIRST, SECOND):
        stub.assets[extra] = StubAsset(size=(4000, 3000), sha1=extra[-4:] * 10)
    workbench = Workbench(stub.face_source())
    workbench.load()
    client = make_client(tmp_path, stub, workbench)
    faces_of: dict[str, list[str]] = {person.id: [] for person in corpus.assignments.people}
    loose: list[str] = []
    for face_id in faces.face_ids:
        person_id = corpus.assignments.face_person[face_id]
        (loose if person_id is None else faces_of[person_id]).append(face_id)
    return Library(
        stub,
        client,
        user_state(tmp_path / "cfg"),
        [person.id for person in corpus.assignments.people if person.name is not None],
        [person.id for person in corpus.assignments.people if person.name is None and faces_of[person.id]],
        faces_of,
        loose,
        {face: faces.assets[int(row)].id for face, row in zip(faces.face_ids, faces.face_asset, strict=True)},
        {face: size.tolist() for face, size in zip(faces.face_ids, faces.image_sizes, strict=True)},
        {face: box.tolist() for face, box in zip(faces.face_ids, faces.boxes, strict=True)},
    )


@pytest.fixture
def library(tmp_path: Path, corpus: Corpus) -> Library:
    return build_library(tmp_path, corpus)


def people_ids(document: dict[str, Any]) -> set[str]:
    return {person["person_id"] for person in document["people"]}


def by_id(rows: list[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
    found = {row[key]: row for row in rows}
    assert len(found) == len(rows)
    return found


def queue(user: UserState, *assets: str, turn: int | None = None) -> None:
    proposals = [Proposal(each, "clip", None, turn, None if turn is None else 0.9) for each in assets]
    state.add_suspects(user, proposals, set(), NO_MARK)


def dismiss(user: UserState, asset: str, answer: state.DismissAnswer, fingerprint: str) -> None:
    seen = {asset: state.Seen(edits_fingerprint=fingerprint)}
    state.set_suspect_status(user, [asset], "dismissed", set(), {}, NO_MARK, seen=seen, answer=answer)


def test_an_empty_record_exports_the_named_people_and_their_faces(library: Library) -> None:
    response = library.client.get("/api/export")
    assert response.headers["content-disposition"] == 'attachment; filename="immichmerge-export.json"'
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"] == "application/json"
    document = response.json()
    assert (document["format"], document["app_version"]) == (1, get_version())
    assert people_ids(document) == set(library.named)
    listed = by_id(document["faces"], "face_id")
    assert set(listed) == {face for person in library.named for face in library.faces_of[person]}
    face = library.faces_of[library.named[0]][0]
    assert listed[face] == {
        "face_id": face,
        "asset_id": library.asset_of[face],
        "person_id": library.named[0],
        "box": library.box_of[face],
        "image_width": library.size_of[face][0],
        "image_height": library.size_of[face][1],
        "box_edited": False,
    }
    photos = by_id(document["photos"], "asset_id")
    assert set(photos) == {each["asset_id"] for each in listed.values()}
    asset = library.asset_of[face]
    assert photos[asset] == {
        "asset_id": asset,
        "sha1": library.stub.assets[asset].sha1,
        "exif_orientation": 1,
        "original_width": 4000,
        "original_height": 3000,
        "edits": [],
    }
    lists = ("not_same", "confirmed", "unassigned", "dismissed_turns", "accepted_turns", "duplicates", "decisions")
    for empty in lists:
        assert document[empty] == []


def test_each_stored_answer_brings_the_people_faces_and_photos_it_names(library: Library) -> None:
    user = library.user
    anchor = library.named[0]
    other, third, confirmed = library.unnamed[:3]
    face = library.faces_of[library.unnamed[3]][0]
    loose = library.loose[0]
    state.add_dismissal(user, other, "person", third)
    state.add_dismissal(user, anchor, "face", face)
    state.add_dismissal(user, anchor, "face", loose)
    state.add_confirmations(user, confirmed, {library.faces_of[confirmed][0]: {}})
    queue(user, DISMISSED, ACCEPTED, turn=90)
    dismiss(user, DISMISSED, "unclear", "seen")
    assert state.accept_turn(user, TurnItem(ACCEPTED, 90, "print"))
    pair = DuplicatePair(FIRST, SECOND, "clip", 0.99, (4, 3), (4, 3), "{}", "engine")
    state.store_duplicate_pair(user, pair)
    state.answer_duplicate_pair(user, FIRST, SECOND, "same")

    document = library.export()

    listed = people_ids(document)
    assert listed == {*library.named, other, third, confirmed, library.unnamed[3]}
    assert by_id(document["people"], "person_id")[other] == {
        "person_id": other,
        "name": None,
        "is_hidden": False,
        "assembled": False,
    }
    faces = by_id(document["faces"], "face_id")
    assert set(faces) == {loose, *(each for person in listed for each in library.faces_of[person])}
    assert faces[loose]["person_id"] is None
    assert faces[face]["person_id"] == library.unnamed[3]
    assert sorted(document["not_same"], key=str) == sorted(
        [
            {"anchor_id": other, "kind": "person", "id": third},
            {"anchor_id": anchor, "kind": "face", "id": face},
            {"anchor_id": anchor, "kind": "face", "id": loose},
        ],
        key=str,
    )
    assert document["confirmed"] == [{"person_id": confirmed, "face_id": library.faces_of[confirmed][0]}]
    assert document["dismissed_turns"] == [
        {"asset_id": DISMISSED, "answer": "unclear", "proposed_turn": 90, "edits_fingerprint": "seen"}
    ]
    assert document["accepted_turns"] == [{"asset_id": ACCEPTED, "turn": 90, "edits_fingerprint": "print"}]
    assert document["duplicates"] == [{"first": FIRST, "second": SECOND, "answer": "same"}]
    assert {DISMISSED, ACCEPTED, FIRST, SECOND} <= set(by_id(document["photos"], "asset_id"))
    record = library.client.get("/api/decisions", params={"limit": 1000}).json()["decisions"]
    assert document["decisions"] == record


def test_the_record_alone_brings_its_people_and_the_subjects_of_its_photo_decisions(library: Library) -> None:
    user = library.user
    anchor, target, candidate, owner = library.unnamed[:4]
    face = library.faces_of[owner][0]
    state.add_dismissal(user, anchor, "person", candidate)
    state.clear_dismissal(user, anchor, "person", candidate)
    loose = library.loose[0]
    state.add_dismissal(user, anchor, "face", loose)
    state.clear_dismissal(user, anchor, "face", loose)
    taken_in = {**state.pair_detail(anchor, "face", "no-such-face"), "candidate_asset_id": BARE}
    move = Decision("person", "move", {**state.pair_detail(anchor, "face", face), "target_id": target})
    with closing(state.open_state(user.config_dir)) as conn, conn:
        state.record_decisions(conn, user.owner_id, [move, Decision("person", "merge", taken_in)])
    state.flag_suspect(user, TURNED, "flag")
    state.set_suspect_status(user, [TURNED], "dismissed", set(), {}, NO_MARK)
    state.set_suspect_status(user, [TURNED], "pending", set(), {}, NO_MARK)

    document = library.export()

    faces = by_id(document["faces"], "face_id")
    assert people_ids(document) == {*library.named, anchor, target, candidate, owner}
    assert faces[face]["person_id"] == owner
    assert faces[loose]["person_id"] is None
    assert BARE in by_id(document["photos"], "asset_id")
    assert document["not_same"] == []
    assert document["dismissed_turns"] == []
    assert TURNED in by_id(document["photos"], "asset_id")


def test_a_gone_person_face_and_photo_are_left_out_while_the_answers_stay(library: Library) -> None:
    user = library.user
    state.add_dismissal(user, library.named[0], "person", GONE_PERSON)
    state.add_dismissal(user, library.named[0], "face", "no-such-face")
    queue(user, GONE, turn=90)
    dismiss(user, GONE, "upright", "seen")

    document = library.export()

    assert people_ids(document) == set(library.named)
    assert "no-such-face" not in by_id(document["faces"], "face_id")
    assert GONE not in by_id(document["photos"], "asset_id")
    assert {each["id"] for each in document["not_same"]} == {GONE_PERSON, "no-such-face"}
    assert [each["asset_id"] for each in document["dismissed_turns"]] == [GONE]


def test_edited_photos_are_listed_and_a_box_in_the_edited_space_is_marked(library: Library) -> None:
    person = library.named[0]
    faces = [each for each in library.faces_of[person] if len(set(library.size_of[each])) == 2]
    first = faces[0]
    second = next(each for each in faces if library.asset_of[each] != library.asset_of[first])
    assert library.stub.library is not None
    for face, angle_fits_box in ((first, False), (second, True)):
        width, height = library.size_of[face]
        after = (width, height) if angle_fits_box else (height, width)
        library.stub.library.asset_edits[library.asset_of[face]] = AssetEdit.rotated(90, *after)
        library.stub.assets[library.asset_of[face]].edits = list(ROTATE)
    library.stub.library.asset_edits[BARE] = AssetEdit.rotated(90, 3000, 4000)
    library.stub.assets[BARE].edits = list(ROTATE)

    document = library.export()

    listed = by_id(document["faces"], "face_id")
    assert (listed[first]["box_edited"], listed[second]["box_edited"]) == (False, True)
    assert listed[second]["box"] == library.box_of[second]
    shown = library.client.get(f"/api/assets/{library.asset_of[second]}/faces").json()["faces"]
    assert [each["box_edited"] for each in shown if each["id"] == second] == [True]
    photos = by_id(document["photos"], "asset_id")
    assert photos[BARE]["edits"] == ROTATE
    assert photos[library.asset_of[first]]["edits"] == ROTATE


def test_a_dismissed_turn_answers_its_last_dismissal(library: Library) -> None:
    queue(library.user, DISMISSED, turn=90)
    dismiss(library.user, DISMISSED, "unclear", "before")
    state.set_suspect_status(library.user, [DISMISSED], "pending", set(), {}, NO_MARK)
    dismiss(library.user, DISMISSED, "upright", "after")
    assert library.export()["dismissed_turns"] == [
        {"asset_id": DISMISSED, "answer": "upright", "proposed_turn": 90, "edits_fingerprint": "after"}
    ]


@pytest.mark.parametrize(
    ("proposed_for", "answered"), [("seen", 90), ("other", None), (None, 90)], ids=["same", "differs", "unknown"]
)
def test_a_proposed_turn_is_left_out_where_it_was_proposed_for_other_edits(
    library: Library, proposed_for: str | None, answered: int | None
) -> None:
    proposal = Proposal(DISMISSED, "clip", None, 90, 0.9, proposed_for)
    state.add_suspects(library.user, [proposal], set(), NO_MARK)
    dismiss(library.user, DISMISSED, "upright", "seen")
    assert library.export()["dismissed_turns"] == [
        {"asset_id": DISMISSED, "answer": "upright", "proposed_turn": answered, "edits_fingerprint": "seen"}
    ]


def test_the_rows_the_migrations_took_in_are_exported_with_what_they_name(library: Library) -> None:
    anchor, candidate, stored = library.unnamed[:3]
    face = library.faces_of[library.unnamed[3]][0]
    loose = library.loose[0]
    old = library.user.config_dir / "state.db"
    old.unlink(missing_ok=True)
    old.parent.mkdir(parents=True, exist_ok=True)
    before = next(number for number, script in enumerate(state.MIGRATIONS) if "CREATE TABLE decisions" in script)
    payload = {"people": [{"id": candidate}], "faces": [{"id": face, "asset_id": BARE}]}
    with closing(sqlite3.connect(old)) as conn:
        conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        for version, script in enumerate(state.MIGRATIONS[:before], start=1):
            conn.executescript(f"BEGIN;{script}INSERT INTO schema_version (version) VALUES ({version});COMMIT;")
        with conn:
            conn.execute(
                "INSERT INTO orientation_suspects "
                "(asset_id, source, proposed_turn, confidence, status, created_at, updated_at, proposal_fingerprint) "
                "VALUES (?, 'clip', 90, 0.9, 'dismissed', 't1', 't2', 'print')",
                (DISMISSED,),
            )
            conn.execute(
                "INSERT INTO merge_journal (created_at, anchor_person_id, payload_json, mode, kind) "
                "VALUES ('t3', ?, ?, 'live', 'merge')",
                (anchor, json.dumps(payload)),
            )
            conn.execute(
                "INSERT INTO dismissals (created_at, anchor_person_id, candidate_kind, candidate_id) "
                "VALUES ('t4', ?, 'face', ?)",
                (stored, loose),
            )
            conn.execute(
                "INSERT INTO duplicate_answers (first, second, answer, answered_at, source, clip_score, "
                "first_width, first_height, second_width, second_height, verdicts_json, engine_key) "
                "VALUES (?, ?, 'same', 't5', 'clip', 0.99, 4, 3, 4, 3, '{}', 'engine')",
                (FIRST, SECOND),
            )

    document = library.export()

    assert [(each["kind"], each["action"]) for each in document["decisions"]] == [
        ("turn", "dismiss"),
        ("person", "merge"),
        ("person", "merge"),
        ("person", "not_same"),
        ("duplicate", "same"),
    ]
    assert document["dismissed_turns"] == [
        {"asset_id": DISMISSED, "answer": None, "proposed_turn": 90, "edits_fingerprint": None}
    ]
    assert people_ids(document) == {*library.named, anchor, candidate, stored, library.unnamed[3]}
    assert {face, loose} <= set(by_id(document["faces"], "face_id"))
    assert {DISMISSED, BARE, FIRST, SECOND} <= set(by_id(document["photos"], "asset_id"))


def test_every_record_is_exported_however_many_pages_the_record_is(library: Library) -> None:
    records = [Decision("turn", "restore", {"asset_id": BARE}) for _ in range(1001)]
    with closing(state.open_state(library.user.config_dir)) as conn, conn:
        state.record_decisions(conn, library.user.owner_id, records)
    ids = [each["id"] for each in library.export()["decisions"]]
    assert ids == list(range(1, 1002))


def test_another_users_rows_are_not_exported(library: Library) -> None:
    other = UserState(library.user.config_dir, "b2222222-2222-4222-8222-222222222222")
    first, second = library.unnamed[:2]
    state.add_dismissal(other, first, "person", second)
    state.add_confirmations(other, first, {library.faces_of[first][0]: {}})
    queue(other, DISMISSED, ACCEPTED, turn=90)
    dismiss(other, DISMISSED, "upright", "seen")
    assert state.accept_turn(other, TurnItem(ACCEPTED, 90, "print"))
    pair = DuplicatePair(FIRST, SECOND, "clip", 0.99, (4, 3), (4, 3), "{}", "engine")
    state.store_duplicate_pair(other, pair)
    state.answer_duplicate_pair(other, FIRST, SECOND, "same")

    document = library.export()

    assert people_ids(document) == set(library.named)
    lists = ("not_same", "confirmed", "unassigned", "dismissed_turns", "accepted_turns", "duplicates", "decisions")
    for empty in lists:
        assert document[empty] == []


def test_the_export_waits_for_the_store(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    response = make_client(tmp_path, stub, Workbench(stub.face_source())).get("/api/export")
    assert response.status_code == 503
    assert response.json()["detail"]["state"] == "unconfigured"


def test_the_export_needs_the_photo_reads(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    response = client.get("/api/export")
    assert response.status_code == 503
    assert isinstance(response.json()["detail"], str)


def test_a_failed_photo_read_answers_502(library: Library) -> None:
    library.stub.reads_fail = "Reading Immich's database failed: OperationalError"
    response = library.client.get("/api/export")
    assert response.status_code == 502
    assert response.json() == {"detail": library.stub.reads_fail}


def test_a_failed_assignment_read_answers_502(library: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    workbench: Workbench = cast("FastAPI", library.client.app).state.user.workbench

    def fail() -> None:
        raise psycopg.OperationalError("gone")

    monkeypatch.setattr(workbench._source, "load_assignments", fail)  # pyright: ignore[reportPrivateUsage]
    assert library.client.get("/api/export").status_code == 502


def test_a_person_is_assembled_where_a_live_merge_or_move_that_still_stands_put_faces_on_it(library: Library) -> None:
    merged, undone, dry, taken, taken_back, left, target = library.unnamed[:7]
    sent = {taken: library.faces_of[target][0], taken_back: library.faces_of[undone][0]}

    def run(action: state.DecisionAction, detail: dict[str, Any], run_id: int, mode: str = "live") -> Decision:
        return Decision("person", action, detail, mode=mode, run_id=run_id)

    def merge(anchor: str, run_id: int, mode: str = "live") -> Decision:
        return run("merge", state.pair_detail(anchor, "face", "no-such-face"), run_id, mode)

    def move(source: str, face: str, run_id: int) -> Decision:
        return run("move", {**state.pair_detail(source, "face", face), "target_id": None}, run_id)

    def ended(run_id: int, mode: str = "live") -> Decision:
        return run("ended", {"run_kind": "merge", "outcome": "completed", "not_landed": []}, run_id, mode)

    records = [
        merge(merged, 1),
        ended(1),
        merge(undone, 2),
        ended(2),
        run("undo_merge", {"anchor_id": undone, "merge_id": 2}, 3),
        merge(dry, 4, "dry_run"),
        ended(4, "dry_run"),
        move(merged, sent[taken], 5),
        move(merged, sent[taken_back], 6),
        run("undo_move", {"anchor_id": merged, "move_id": 6}, 7),
        move(left, library.faces_of[left][0], 8),
    ]
    with closing(state.open_state(library.user.config_dir)) as conn, conn:
        state.record_decisions(conn, library.user.owner_id, records)

    found = {each["person_id"]: each["assembled"] for each in library.export()["people"]}

    assert {person for person, assembled in found.items() if assembled} == {merged, target}
    assert not found[undone] and not found[left]


FIRST_ITEM = ("person", "first")
SECOND_ITEM = ("face", "second")


@pytest.mark.parametrize(
    ("after", "assembled"),
    [
        (["unassign"], False),
        (["unassign", "undo"], True),
        (["unassign", "move"], True),
        (["dry_unassign"], True),
    ],
)
def test_an_unassign_drops_what_earlier_moves_said_of_a_face(
    library: Library, after: list[str], assembled: bool
) -> None:
    source, target = library.unnamed[:2]
    face = library.faces_of[target][0]
    pair = state.pair_detail(source, "face", face)
    records = [Decision("person", "move", {**pair, "target_id": None}, mode="live", run_id=1)]
    for number, step in enumerate(after, 2):
        if step == "undo":
            detail = {"anchor_id": source, "move_id": number - 1}
            records.append(Decision("person", "undo_move", detail, mode="live", run_id=number))
        elif step == "move":
            records.append(Decision("person", "move", {**pair, "target_id": None}, mode="live", run_id=number))
        else:
            mode = "dry_run" if step == "dry_unassign" else "live"
            records.append(Decision("person", "unassign", pair, mode=mode, run_id=number))
    with closing(state.open_state(library.user.config_dir)) as conn, conn:
        state.record_decisions(conn, library.user.owner_id, records)

    found = by_id(library.export()["people"], "person_id")

    assert found[target]["assembled"] is assembled


@pytest.mark.parametrize(
    ("on_anchor", "listed", "assembled"),
    [(True, True, True), (True, False, False), (False, True, False)],
    ids=["did_not_land", "landed", "left_the_anchor"],
)
def test_an_unassign_keeps_the_word_of_earlier_moves_only_where_the_face_stayed(
    library: Library, on_anchor: bool, listed: bool, assembled: bool
) -> None:
    source, target, other = library.unnamed[:3]
    face = library.faces_of[target][0]
    moved = {**state.pair_detail(source, "face", face), "target_id": None}
    unassigned = state.pair_detail(target if on_anchor else other, "face", face)
    missed = [{"id": face, "kind": "face", "why": "not_attempted", "reason": "stopped"}] if listed else []
    ended = {"run_kind": "face_move", "outcome": "stopped", "not_landed": missed}
    records = [
        Decision("person", "move", moved, mode="live", run_id=1),
        Decision("person", "unassign", unassigned, mode="live", run_id=2),
        Decision("person", "ended", ended, mode="live", run_id=2),
    ]
    with closing(state.open_state(library.user.config_dir)) as conn, conn:
        state.record_decisions(conn, library.user.owner_id, records)

    found = by_id(library.export()["people"], "person_id")

    assert found[target]["assembled"] is assembled


@pytest.mark.parametrize(
    ("steps", "on_source", "listed"),
    [
        (["unassign"], False, True),
        (["unassign"], True, False),
        (["dry_run unassign"], False, False),
        (["unassign", "undo"], False, False),
        (["unassign", "dry_run undo"], False, True),
        (["unassign", "move"], False, False),
        (["unassign", "dry_run move"], False, True),
        (["unassign", "move", "undo"], False, True),
        (["move", "unassign"], False, True),
        (["unassign", "merge"], False, False),
        (["unassign", "merge", "undo_merge"], False, True),
        (["unassign", "restore"], False, False),
        (["unassign", "confirm"], False, False),
        (["unassign", "unassign_other"], False, True),
        ([], False, False),
    ],
)
def test_a_returned_face_is_listed_while_that_is_the_last_answer_and_it_is_off_the_person(
    library: Library, steps: list[str], on_source: bool, listed: bool
) -> None:
    source, other = library.unnamed[:2]
    face = library.faces_of[source][0] if on_source else library.loose[0]
    pair = state.pair_detail(source, "face", face)
    state.add_dismissal(library.user, source, "face", face)
    records: list[Decision] = []
    for number, step in enumerate(steps, 1):
        mode, _, action = step.rpartition(" ")
        run: tuple[state.DecisionAction, dict[str, Any]] = "unassign", pair
        if step == "restore":
            state.clear_dismissal(library.user, source, "face", face)
            continue
        if step == "confirm":
            state.add_confirmations(library.user, source, {face: {}})
            continue
        if action == "undo":
            run = "undo_move", {"anchor_id": source, "move_id": number - 1}
        elif action == "undo_merge":
            run = "undo_merge", {"anchor_id": other, "merge_id": number - 1}
        elif action == "merge":
            run = "merge", state.pair_detail(other, "face", face)
        elif action == "move":
            run = "move", {**pair, "target_id": other}
        elif step == "unassign_other":
            state.add_dismissal(library.user, other, "face", face)
            run = "unassign", state.pair_detail(other, "face", face)
        name, detail = run
        records.append(Decision("person", name, detail, mode=mode or "live", run_id=number))
    with closing(state.open_state(library.user.config_dir)) as conn, conn:
        state.record_decisions(conn, library.user.owner_id, records)

    document = library.export()

    also = [{"person_id": other, "face_id": face}] if "unassign_other" in steps else []
    expected = [*([{"person_id": source, "face_id": face}] if listed else []), *also]
    assert document["unassigned"] == sorted(expected, key=lambda each: each["person_id"])
    if listed:
        assert face in by_id(document["faces"], "face_id") and source in people_ids(document)


@pytest.mark.parametrize(
    ("not_landed", "assembled"),
    [
        ([], True),
        ([FIRST_ITEM], True),
        ([("face", "first"), SECOND_ITEM], True),
        ([FIRST_ITEM, SECOND_ITEM], False),
        (None, False),
    ],
    ids=["all_landed", "some_landed", "same_id_of_another_kind", "none_landed", "no_ended_record"],
)
def test_a_live_merge_counts_where_its_end_shows_an_item_that_landed(
    library: Library, not_landed: list[tuple[str, str]] | None, assembled: bool
) -> None:
    anchor = library.unnamed[0]
    records = [
        Decision("person", "merge", state.pair_detail(anchor, kind, item), mode="live", run_id=1)
        for kind, item in (FIRST_ITEM, SECOND_ITEM)
    ]
    if not_landed is not None:
        missed = [{"kind": kind, "id": item, "why": "unverified", "reason": None} for kind, item in not_landed]
        detail = {"run_kind": "merge", "outcome": "partial", "not_landed": missed}
        records.append(Decision("person", "ended", detail, mode="live", run_id=1))
    with closing(state.open_state(library.user.config_dir)) as conn, conn:
        state.record_decisions(conn, library.user.owner_id, records)

    found = by_id(library.export()["people"], "person_id")

    assert found[anchor]["assembled"] is assembled


def test_a_merge_that_immich_refused_does_not_make_its_target_assembled(library: Library) -> None:
    anchor, source = library.unnamed[:2]
    library.stub.merge_fail_ids = {source}
    assert library.client.put("/api/settings", json={"dry_run": False}).status_code == 200
    body = {"anchor_id": anchor, "person_ids": [source], "face_ids": []}
    started = library.client.post("/api/merge", json=body)
    assert started.is_success, started.text
    done = run_end(lambda: library.client.get(f"/api/merge/{started.json()['run_id']}").json())
    assert done["outcome"] != "completed", done

    document = library.export()

    assert [each["action"] for each in document["decisions"]] == ["merge", "ended"]
    assert by_id(document["people"], "person_id")[anchor]["assembled"] is False


@pytest.mark.parametrize("since", ["nothing", "renamed", "merged into"])
def test_a_leftover_holding_person_is_no_person_of_the_file_until_the_user_makes_it_one(
    library: Library, since: str
) -> None:
    held = library.stub.library
    assert held is not None
    source, namesake = library.named[0], library.unnamed[0]
    face, other = library.faces_of[source][0], library.faces_of[library.unnamed[1]][0]
    held.people[namesake].name = HOLDING_NAME
    library.stub.keys[KEY].permissions = ["all"]
    library.stub.person_fail_methods = {"DELETE"}
    assert library.client.put("/api/settings", json={"dry_run": False}).status_code == 200
    body = {"person_id": source, "face_ids": [face], "unassign": True}
    started = library.client.post("/api/face-moves", json=body)
    assert started.is_success, started.text
    done = run_end(lambda: library.client.get(f"/api/merge/{started.json()['run_id']}").json())
    leftover = held.face_person[face]
    assert (done["outcome"], leftover) == ("partial", done["holding"]["id"])
    assert leftover is not None
    held.face_person[other] = leftover
    if since == "renamed":
        held.people[leftover].name = "Ann"
    elif since == "merged into":
        merge = {"anchor_id": leftover, "person_ids": [], "face_ids": library.loose[:1]}
        started = library.client.post("/api/merge", json=merge)
        assert started.is_success, started.text
        merged = run_end(lambda: library.client.get(f"/api/merge/{started.json()['run_id']}").json())
        assert merged["outcome"] == "completed", merged

    document = library.export()

    kept = since != "nothing"
    faces = by_id(document["faces"], "face_id")
    assert namesake in people_ids(document)
    assert (leftover in people_ids(document)) is kept
    assert faces[face]["person_id"] == (leftover if kept else None)
    assert (other in faces) is kept
    assert document["unassigned"] == [{"person_id": source, "face_id": face}]


def test_a_leftover_holding_person_that_only_a_move_vouches_for_is_no_person_of_the_file(library: Library) -> None:
    held = library.stub.library
    assert held is not None
    source, emptied, anchor = library.named[0], library.unnamed[0], library.unnamed[1]
    face = library.faces_of[source][0]
    library.stub.keys[KEY].permissions = ["all"]
    assert library.client.put("/api/settings", json={"dry_run": False}).status_code == 200

    def run(path: str, body: dict[str, Any]) -> dict[str, Any]:
        started = library.client.post(path, json=body)
        assert started.is_success, started.text
        return run_end(lambda: library.client.get(f"/api/merge/{started.json()['run_id']}").json())

    assert run("/api/face-moves", {"person_id": source, "face_ids": [face], "target_id": emptied})["moved"]
    for each in [each for each, person in held.face_person.items() if person == emptied]:
        held.face_person[each] = None
    del held.people[emptied]
    assert library.client.post("/api/refresh", json={}).is_success
    merged = run("/api/merge", {"anchor_id": anchor, "person_ids": [], "face_ids": [face]})
    assert merged["outcome"] == "completed", merged
    library.stub.person_fail_methods = {"DELETE"}
    undone = run(f"/api/merge/{merged['run_id']}/undo", {})
    leftover = held.face_person[face]
    assert (undone["holding"]["deleted"], leftover) == (False, undone["holding"]["id"])

    document = library.export()

    assert leftover not in people_ids(document)
    assert by_id(document["faces"], "face_id")[face]["person_id"] is None


def look(user: UserState, asset: str, position: float, above: bool, revision: str = "a-revision") -> None:
    detail = {"name": "rotation", "revision": revision, "position": position, "above_threshold": above}
    opinion = state.Opinion(asset, "rotation", 90, 0.9, "print", detail)
    state.record_rotation_look(user, opinion, None, set(), NO_MARK)


def test_the_rotation_scans_mark_is_exported_with_what_it_judged_at_or_below_it(library: Library) -> None:
    assert library.client.get("/api/export").json()["rotation_mark"] is None
    for n, (position, above) in enumerate([(0.1, True), (0.25, False), (0.26, True)]):
        look(library.user, asset_id(n), position, above)
    look(library.user, asset_id(3), 0.1, True, "an-older-revision")
    state.advance_rotation_mark(library.user, "a-revision", 0.25)
    assert library.client.get("/api/export").json()["rotation_mark"] == {
        "revision": "a-revision",
        "position": 0.25,
        "judged": 2,
        "above_threshold": 1,
    }


def test_an_opinion_alone_adds_no_photo_to_the_file(library: Library) -> None:
    edited, trashed, plain = asset_id(1), asset_id(2), asset_id(3)
    rotate = [{"action": "rotate", "parameters": {"angle": 90}}]
    library.stub.assets[edited] = StubAsset(edits=rotate)
    library.stub.assets[trashed] = StubAsset(edits=rotate, trashed=True)
    library.stub.assets[plain] = StubAsset()

    def photo_ids() -> set[str]:
        return {photo["asset_id"] for photo in library.client.get("/api/export").json()["photos"]}

    before = photo_ids()
    for each in (edited, trashed, plain):
        look(library.user, each, 0.5, True)
    assert photo_ids() == before
    assert not before & {edited, trashed, plain}
    assert library.client.get("/api/export").json()["opinions"] == []


def test_opinions_are_exported_only_for_photos_with_a_turn_record_or_a_queue_row(library: Library) -> None:
    named = library.asset_of[library.faces_of[library.named[0]][0]]
    queued_named = library.asset_of[library.faces_of[library.named[1]][0]]
    queued_alone, answered = asset_id(1), asset_id(2)
    library.stub.assets[queued_alone] = StubAsset()
    library.stub.assets[answered] = StubAsset()
    queue(library.user, queued_named, queued_alone)
    state.add_suspects(library.user, [Proposal(answered, "search")], set(), NO_MARK)
    dismiss(library.user, answered, "upright", "print")
    for each in (named, queued_named, queued_alone, answered):
        look(library.user, each, 0.5, True)
    exported = library.client.get("/api/export").json()["opinions"]
    assert {each["asset_id"] for each in exported} == {queued_named, queued_alone, answered}


def test_a_queued_photo_nothing_else_names_has_its_opinion_and_no_photo(library: Library) -> None:
    waiting = asset_id(1)
    library.stub.assets[waiting] = StubAsset()
    queue(library.user, waiting)
    look(library.user, waiting, 0.5, True)
    document = library.client.get("/api/export").json()
    assert [each["asset_id"] for each in document["opinions"]] == [waiting]
    assert waiting not in {photo["asset_id"] for photo in document["photos"]}


def test_the_opinions_of_every_detector_are_exported_as_stored(library: Library) -> None:
    named = library.asset_of[library.faces_of[library.named[0]][0]]
    look(library.user, named, 0.5, True)
    upright = state.Opinion(named, "earlier", 0, None, "print", {"name": "earlier", "stage": 1})
    queue(library.user, named)
    state.record_rotation_look(library.user, upright, None, set(), NO_MARK)
    assert library.client.get("/api/export").json()["opinions"] == [
        {
            "asset_id": named,
            "turn": 0,
            "confidence": None,
            "edits_fingerprint": "print",
            "detector": {"name": "earlier", "stage": 1},
        },
        {
            "asset_id": named,
            "turn": 90,
            "confidence": 0.9,
            "edits_fingerprint": "print",
            "detector": {"name": "rotation", "revision": "a-revision", "position": 0.5, "above_threshold": True},
        },
    ]
