"""Undoing a merge end to end against the stub: classification, writes, verification, failures, and the journal."""

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from stub_immich import Library
from support import ALL_PERMISSIONS, answering, make_app, user_state
from synthetic import Corpus
from test_merge import Live, Pause, answer_of, wait_done

from immich_merge import state
from immich_merge.face_store import HOLDING_NAME
from immich_merge.immich_client import ImmichClient, ImmichError
from immich_merge.merge import ANCHOR_GONE, EARLIER_FAILURE, MERGE, Halt, MergeRun, RunManager, RunRefused
from immich_merge.state import UserState
from immich_merge.undo import (
    MAYBE_RETURNED,
    UNDO,
    DryRunUndoExecutor,
    Earlier,
    EarlierPerson,
    PersonPlan,
    UndoRun,
    classify,
    emptied_later,
    read_earlier,
    sweep_undo,
)
from immich_merge.undo import UNDO_KIND as MERGE_UNDO_KIND
from immich_merge.workbench import MergeFace, MergePerson, MergeView

pytestmark = pytest.mark.filterwarnings(
    "error::pytest.PytestUnhandledThreadExceptionWarning",
    r"ignore:(?s)Exception in thread merge_undo.*\nSystemExit\n:pytest.PytestUnhandledThreadExceptionWarning",
)

Doc = dict[str, Any]
UNDO_KEYS = [*ALL_PERMISSIONS, "person.create", "person.update", "person.delete"]


class Undoer(Live):
    """A live merge harness whose key may also undo, with the helpers an undo test reads Immich through."""

    def __init__(self, tmp_path: Path, corpus: Corpus, **options: Any) -> None:
        options.setdefault("permissions", UNDO_KEYS)
        super().__init__(tmp_path, corpus, **options)
        library = self.stub.library
        assert library is not None
        self.library: Library = library
        self.faces = {person: self.faces_of(person) for person in self.people}

    def faces_of(self, person: str) -> list[str]:
        return [face for face, owner in self.library.face_person.items() if owner == person]

    def rich_sources(self, count: int) -> list[str]:
        """The first sources that hold at least two faces."""
        found = [person for person in self.sources if len(self.faces[person]) >= 2][:count]
        assert len(found) == count
        return found

    def post_undo(self, merge: Doc | str | int) -> httpx2.Response:
        merge_id = merge if isinstance(merge, str | int) else merge["run_id"]
        return self.client.post(f"/api/merge/{merge_id}/undo", json={})

    def undo(self, merge: Doc | str | int) -> Doc:
        response = self.post_undo(merge)
        assert response.status_code == 202, response.text
        return wait_done(self.client, response.json()["run_id"])

    def created(self) -> list[httpx.Request]:
        return [r for r in self.stub.requests if (r.method, r.url.path) == ("POST", "/api/people")]

    def writes_of(self, *methods: str) -> list[httpx.Request]:
        return [request for request in self.stub.requests if request.method in methods]

    def rows(self) -> list[tuple[int, str, str | None, str]]:
        with closing(sqlite3.connect(self.tmp_path / "cfg" / "state.db")) as conn:
            return conn.execute("SELECT id, kind, outcome, mode FROM merge_journal ORDER BY id").fetchall()

    def merged(self, count: int = 2, loose: int = 2) -> tuple[Doc, list[str]]:
        sources = self.rich_sources(count)
        return self.run(sources, self.loose[:loose]), sources


@pytest.fixture
def undoer(tmp_path: Path, corpus: Corpus) -> Undoer:
    return Undoer(tmp_path, corpus)


def entry(items: list[dict[str, Any]], key: str, value: str) -> dict[str, Any]:
    return next(item for item in items if item[key] == value)


def test_an_undo_restores_each_person_its_fields_and_its_faces(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(2)
    first = library.people[sources[0]]
    first.name, first.birth_date, first.is_favorite, first.color, first.is_hidden = (
        "First",
        "1990-01-02",
        True,
        "#112233",
        True,
    )
    second = library.people[sources[1]]
    second.name, second.birth_date, second.is_favorite, second.color = None, None, False, None
    anchor_faces = undoer.faces[undoer.anchor]
    loose = undoer.loose[:2]
    first_feature = first.feature_face_id
    merge = undoer.run(sources, loose)
    assert set(undoer.faces_of(undoer.anchor)) == set(
        anchor_faces + undoer.faces[sources[0]] + undoer.faces[sources[1]] + loose
    )
    document = undoer.undo(merge)
    assert (document["kind"], document["outcome"], document["mode"]) == (MERGE_UNDO_KIND, "completed", "live")
    assert document["merge_id"] == merge["journal_id"]
    assert document["totals"] == {
        "people": 2,
        "faces": len(undoer.faces[sources[0]]) + len(undoer.faces[sources[1]]),
        "loose_faces": 2,
    }
    assert document["done"] == {
        "people_restored": 2,
        "faces_restored": document["totals"]["faces"],
        "loose_faces_released": 2,
    }
    assert document["failed"] == document["not_attempted"] == document["skipped"] == []
    restored = {item["old_id"]: item for item in document["restored"]}
    assert set(restored) == set(sources)
    for source in sources:
        new_id = restored[source]["new_id"]
        assert new_id != source
        assert set(undoer.faces_of(new_id)) == set(undoer.faces[source])
        assert restored[source]["faces_restored"] == len(undoer.faces[source])
    new_first = library.people[restored[sources[0]]["new_id"]]
    assert (new_first.name, new_first.birth_date, new_first.is_favorite, new_first.color, new_first.is_hidden) == (
        "First",
        "1990-01-02",
        True,
        "#112233",
        True,
    )
    assert new_first.feature_face_id == first_feature
    assert restored[sources[0]]["feature_face"] == "restored"
    assert set(undoer.faces_of(undoer.anchor)) == set(anchor_faces)
    assert all(library.face_person[face] is None for face in loose)
    assert document["holding"]["deleted"] is True
    assert document["holding"]["id"] not in library.people
    assert not [person for person in library.people.values() if person.name == HOLDING_NAME]


def test_the_merge_document_names_its_undo_and_history_lists_the_kind(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 0)
    assert undoer.client.get(f"/api/merge/{merge['run_id']}").json()["undo_run_id"] is None
    undo = undoer.undo(merge)
    again = undoer.client.get(f"/api/merge/{merge['run_id']}").json()
    assert again["undo_run_id"] == undo["journal_id"]
    listed = undoer.client.get("/api/merges").json()
    assert [item["undo_run_id"] for item in listed] == [undo["journal_id"]]
    undos = undoer.client.get(f"/api/merges?kind={MERGE_UNDO_KIND}").json()
    assert [item["run_id"] for item in undos] == [undo["run_id"]]
    assert undos[0]["merge_id"] == merge["journal_id"]
    assert undoer.client.get(f"/api/merge/{undo['run_id']}").json()["merge_id"] == merge["journal_id"]


def test_a_merge_document_states_its_payload_version(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 0)
    assert merge["payload_version"] == 2
    assert undoer.client.get(f"/api/merge/{merge['run_id']}").json()["payload_version"] == 2
    config_dir = undoer.tmp_path / "cfg"
    payload = state.get_merge_payload(user_state(config_dir), int(merge["journal_id"]))
    assert payload is not None
    payload.pop("payload_version")
    with closing(sqlite3.connect(config_dir / "state.db")) as conn, conn:
        conn.execute(
            "UPDATE merge_journal SET payload_json = ? WHERE id = ?", (json.dumps(payload), merge["journal_id"])
        )
    stored = state.get_merge_payload(user_state(config_dir), int(merge["journal_id"]))
    assert stored is not None
    assert state.payload_version(stored) == 1


def test_a_just_finished_merge_run_names_its_undo(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 0)
    assert merge["undo_run_id"] is None
    undo = undoer.undo(merge)
    assert undoer.client.get(f"/api/merge/{merge['run_id']}").json()["undo_run_id"] == undo["journal_id"]


def test_the_journal_row_exists_and_names_the_merge_before_the_first_write(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 1)
    seen: list[list[tuple[int, str, str | None, str]]] = []

    def watch(request: httpx.Request) -> None:
        if request.method in ("POST", "PATCH", "DELETE") and request.url.path.startswith("/api/people"):
            seen.append(undoer.rows())

    undoer.stub.before = lambda request: watch(request)
    undoer.undo(merge)
    assert seen
    first = seen[0]
    assert first[-1][1:] == (MERGE_UNDO_KIND, None, "live")
    payload = state.get_merge_payload(user_state(undoer.tmp_path / "cfg"), first[-1][0])
    assert payload is not None
    assert (payload["payload_version"], payload["merge_id"], payload["merge_payload_version"]) == (
        1,
        merge["journal_id"],
        2,
    )
    assert payload["anchor_id"] == undoer.anchor
    assert [person["id"] for person in payload["people"]] == [merge["people"][0]["id"]]


def test_a_face_moved_since_is_skipped_and_never_sent(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(2, 0)
    moved = undoer.faces[sources[0]][0]
    other = undoer.people[3]
    library.face_person[moved] = other
    document = undoer.undo(merge)
    assert document["outcome"] == "partial"
    assert {"id": moved, "kind": "face", "person_id": sources[0], "reason": "moved_since"} in document["skipped"]
    assert library.face_person[moved] == other
    assert all(json.loads(request.content).get("id") != moved for request in undoer.writes_of("PUT"))
    restored = entry(document["restored"], "old_id", sources[0])
    assert restored["faces_restored"] == len(undoer.faces[sources[0]]) - 1


def test_a_person_with_every_face_moved_is_not_recreated(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(2, 0)
    other = undoer.people[3]
    for face in undoer.faces[sources[0]]:
        library.face_person[face] = other
    before = len(library.people)
    document = undoer.undo(merge)
    assert [item["old_id"] for item in document["restored"]] == [sources[1]]
    assert len(library.people) == before + 1
    reasons = {item["reason"] for item in document["skipped"] if item["id"] == sources[0]}
    assert reasons == {"nothing_to_restore"}
    assert document["outcome"] == "partial"


def test_a_person_that_still_exists_was_never_merged(undoer: Undoer) -> None:
    sources = undoer.rich_sources(2)
    undoer.stub.merge_fail_ids = {sources[0]}
    merge = undoer.run(sources)
    assert merge["outcome"] in ("partial", "failed")
    document = undoer.undo(merge)
    assert [item["old_id"] for item in document["restored"]] == [sources[1]]
    skipped = [item for item in document["skipped"] if item["id"] == sources[0]]
    assert [item["reason"] for item in skipped] == ["not_merged"]
    assert document["outcome"] == "completed"


def test_loose_faces_not_on_the_anchor_are_skipped(undoer: Undoer) -> None:
    library = undoer.library
    merge, _ = undoer.merged(1, 2)
    kept, moved = undoer.loose[0], undoer.loose[1]
    library.face_person[moved] = undoer.people[3]
    document = undoer.undo(merge)
    assert {"id": moved, "kind": "face", "person_id": None, "reason": "moved_since"} in document["skipped"]
    assert document["done"]["loose_faces_released"] == 1
    assert library.face_person[kept] is None
    assert library.face_person[moved] == undoer.people[3]
    assert document["outcome"] == "partial"


def test_loose_faces_the_merge_never_assigned_are_not_merged(undoer: Undoer) -> None:
    undoer.stub.reassign_fail_ids = {undoer.loose[0]}
    merge = undoer.run([], undoer.loose[:1])
    assert merge["outcome"] == "failed"
    document = undoer.undo(merge)
    assert document["skipped"] == [{"id": undoer.loose[0], "kind": "face", "person_id": None, "reason": "not_merged"}]
    assert document["outcome"] == "completed"
    assert document["holding"]["id"] is None
    assert not undoer.created()


def test_a_merge_of_loose_faces_only_creates_no_person_but_the_holding_one(undoer: Undoer) -> None:
    merge = undoer.run([], undoer.loose[:3])
    undoer.stub.requests.clear()
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert document["restored"] == []
    assert [request.method for request in undoer.writes_of("POST", "PATCH", "DELETE")] == ["POST", "DELETE"]
    created = json.loads(undoer.created()[0].content)
    assert created == {"name": HOLDING_NAME, "isHidden": True}
    assert all(undoer.library.face_person[face] is None for face in undoer.loose[:3])


def test_the_anchors_feature_face_is_restored_last(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    anchor = library.people[undoer.anchor]
    original = anchor.feature_face_id
    assert original is not None
    library.face_person[original] = library.face_person.pop(original)
    anchor.feature_face_id = undoer.faces[sources[0]][0]
    document = undoer.undo(merge)
    assert anchor.feature_face_id == original
    assert document["anchor"]["feature_face"] == "restored"
    methods = [(request.method, request.url.path) for request in undoer.stub.requests if request.method == "PATCH"]
    assert methods[-1] == ("PATCH", f"/api/people/{undoer.anchor}")


def test_a_cover_the_user_picked_before_the_undo_is_left_alone(undoer: Undoer) -> None:
    library = undoer.library
    merge, _ = undoer.merged(1, 0)
    anchor = library.people[undoer.anchor]
    picked = next(face for face in undoer.faces[undoer.anchor] if face != anchor.feature_face_id)
    anchor.feature_face_id = picked
    document = undoer.undo(merge)
    assert anchor.feature_face_id == picked
    assert document["anchor"]["feature_face"] == "unchanged"
    assert all(request.url.path != f"/api/people/{undoer.anchor}" for request in undoer.writes_of("PATCH"))


def test_the_anchors_feature_face_is_left_where_it_already_is(undoer: Undoer) -> None:
    sources = undoer.rich_sources(1)
    undoer.library.people[undoer.anchor].name = undoer.library.people[undoer.anchor].birth_date = None
    undoer.library.people[sources[0]].name = undoer.library.people[sources[0]].birth_date = None
    merge = undoer.run(sources)
    document = undoer.undo(merge)
    assert document["anchor"] == {
        "feature_face": "unchanged",
        "name": "unchanged",
        "birth_date": "unchanged",
        "hidden": "unchanged",
    }
    assert all(request.url.path != f"/api/people/{undoer.anchor}" for request in undoer.writes_of("PATCH"))


def test_a_feature_face_that_moved_away_is_not_restored(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    anchor = library.people[undoer.anchor]
    recorded = anchor.feature_face_id
    assert recorded is not None
    library.face_person[recorded] = undoer.people[3]
    anchor.feature_face_id = undoer.faces[sources[0]][0]
    document = undoer.undo(merge)
    assert document["anchor"]["feature_face"] == "not_restored"


def test_the_name_and_birth_date_a_merge_copied_are_cleared(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(1)
    anchor = library.people[undoer.anchor]
    anchor.name = anchor.birth_date = None
    source = library.people[sources[0]]
    source.name, source.birth_date = "Copied Name", "1988-08-08"

    def fields() -> tuple[str | None, str | None]:
        return anchor.name, anchor.birth_date

    merge = undoer.run(sources)
    assert fields() == ("Copied Name", "1988-08-08")
    document = undoer.undo(merge)
    assert fields() == (None, None)
    assert document["anchor"] == {
        "feature_face": "unchanged",
        "name": "restored",
        "birth_date": "restored",
        "hidden": "unchanged",
    }
    patch = json.loads(undoer.writes_of("PATCH")[-1].content)
    assert patch == {"name": "", "birthDate": None}


def test_a_name_whose_person_was_not_restored_is_not_cleared(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(2)
    anchor = library.people[undoer.anchor]
    anchor.name = None
    library.people[sources[0]].name = None
    library.people[sources[1]].name = "Copied Name"
    merge = undoer.run(sources)
    assert anchor.name == "Copied Name"
    other = other_person(undoer, *sources)
    shuffled: list[bool] = []

    def shuffle(request: httpx.Request, response: httpx.Response) -> None:
        if (request.method, request.url.path) == ("POST", "/api/people") and not shuffled:
            shuffled.append(True)
            for face in undoer.faces[sources[1]]:
                library.face_person[face] = other

    undoer.stub.after = shuffle
    document = undoer.undo(merge)
    assert anchor.name == "Copied Name"
    assert document["anchor"]["name"] == "changed_since"


def test_a_halt_does_not_restore_an_anchor_that_vanished(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    failing = undoer.faces[sources[0]][1]
    undoer.stub.reassign_fail_ids = {failing}

    def vanish(request: httpx.Request, _response: httpx.Response) -> None:
        if request.method == "PUT" and json.loads(request.content).get("id") == failing:
            for face in undoer.faces_of(undoer.anchor):
                library.face_person[face] = None
            library.people.pop(undoer.anchor)

    undoer.stub.after = vanish
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert document["anchor"]["name"] == "pending"


def test_a_stop_between_people_still_restores_the_anchor(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(2)
    anchor = library.people[undoer.anchor]
    anchor.name = None
    library.people[sources[0]].name = "Copied Name"
    merge = undoer.run(sources)
    gate = threading.Event()
    reached = threading.Event()

    def hold(request: httpx.Request) -> None:
        if request.method == "POST" and request.url.path == "/api/people":
            reached.set()
            assert gate.wait(20)

    undoer.stub.before = hold
    run_id = undoer.post_undo(merge).json()["run_id"]
    assert reached.wait(20)
    undoer.client.post(f"/api/merge/{run_id}/stop", json={})
    gate.set()
    document = wait_done(undoer.client, run_id)
    assert document["outcome"] == "stopped"
    assert anchor.name is None
    assert document["anchor"]["name"] == "restored"


@pytest.mark.parametrize(
    ("failure", "text"),
    [
        (RuntimeError("the database is away"), "RuntimeError: the database is away"),
        (Halt("failed", ANCHOR_GONE, "gone"), "gone"),
    ],
)
def test_a_stop_stays_stopped_when_the_anchor_restore_after_it_fails(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, failure: Exception, text: str
) -> None:
    merge, sources = undoer.merged(2, 0)
    gate = threading.Event()
    reached = threading.Event()

    def hold(request: httpx.Request) -> None:
        if request.method == "POST" and request.url.path == "/api/people":
            reached.set()
            assert gate.wait(20)

    def broken(_self: UndoRun) -> None:
        raise failure

    undoer.stub.before = hold
    monkeypatch.setattr(UndoRun, "_restore_anchor", broken)
    run_id = undoer.post_undo(merge).json()["run_id"]
    assert reached.wait(20)
    undoer.client.post(f"/api/merge/{run_id}/stop", json={})
    gate.set()
    document = wait_done(undoer.client, run_id)
    assert document["outcome"] == "stopped"
    assert document["error"] == f"The anchor restore after the halt failed: {text}"
    assert {item["reason"] for item in document["not_attempted"]} == {"stopped"}
    assert {item["id"] for item in document["not_attempted"] if item["kind"] == "person"} == {sources[1]}


def test_a_failed_run_stays_failed_with_its_own_error_first_when_the_anchor_restore_fails(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge, _sources = undoer.merged(1, 0)
    undoer.stub.reassign_fail_ids = {undoer.faces[_sources[0]][1]}

    def broken(_self: UndoRun) -> None:
        raise RuntimeError("the database is away")

    monkeypatch.setattr(UndoRun, "_restore_anchor", broken)
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    first, _, second = document["error"].partition("; then The anchor restore after the halt failed: ")
    assert first
    assert "the database is away" not in first
    assert second == "RuntimeError: the database is away"


def test_a_long_halt_error_does_not_cut_the_anchor_failure_that_follows_it(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge, _sources = undoer.merged(1, 1)
    long_error = "x" * 450

    def halt(_self: UndoRun) -> None:
        raise Halt("failed", EARLIER_FAILURE, long_error)

    def broken(_self: UndoRun) -> None:
        raise RuntimeError("the database is away")

    monkeypatch.setattr(UndoRun, "_release_loose", halt)
    monkeypatch.setattr(UndoRun, "_restore_anchor", broken)
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert document["error"] == (
        f"{long_error}; then The anchor restore after the halt failed: RuntimeError: the database is away"
    )


def test_a_halt_before_any_face_lands_removes_the_person_with_the_run_ended_reason(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    undoer.stub.reassign_fail_ids = {undoer.faces[sources[0]][0]}
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    skipped = entry(document["skipped"], "id", sources[0])
    assert skipped["reason"] == "run_ended"
    assert skipped["removed_id"]


def test_a_name_changed_since_is_kept_and_an_own_name_is_never_cleared(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(1)
    anchor = library.people[undoer.anchor]
    anchor.name, anchor.birth_date = None, "1970-01-01"
    library.people[sources[0]].name = "Copied Name"
    merge = undoer.run(sources)
    anchor.name = "Renamed By The User"
    document = undoer.undo(merge)
    assert anchor.name == "Renamed By The User"
    assert document["anchor"]["name"] == "changed_since"
    assert document["anchor"]["birth_date"] == "kept"


def test_a_failed_clear_is_reported_and_the_run_is_partial(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(1)
    library.people[undoer.anchor].name = None
    library.people[sources[0]].name = "Copied Name"
    merge = undoer.run(sources)

    def refuse(request: httpx.Request) -> httpx.Response | None:
        if request.method == "PATCH" and request.url.path == f"/api/people/{undoer.anchor}":
            return httpx.Response(400, json={"message": "no"})
        return None

    undoer.stub.before = refuse
    document = undoer.undo(merge)
    assert document["anchor"]["name"] == "failed"
    assert document["outcome"] == "partial"
    assert entry(document["failed"], "kind", "anchor")["id"] == undoer.anchor


def test_a_version_1_journal_restores_only_the_name_and_the_hidden_flag(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(1)
    library.people[undoer.anchor].name = None
    person = library.people[sources[0]]
    person.name, person.is_hidden, person.is_favorite, person.color, person.birth_date = (
        "Old",
        True,
        True,
        "#445566",
        "1999-09-09",
    )
    merge = undoer.run(sources)
    config_dir = undoer.tmp_path / "cfg"
    payload = state.get_merge_payload(user_state(config_dir), int(merge["journal_id"]))
    assert payload is not None
    payload["payload_version"] = 1
    payload.pop("anchor")
    for recorded in payload["people"]:
        for key in ("birth_date", "is_favorite", "color", "feature_face_asset_id"):
            recorded.pop(key)
    with closing(sqlite3.connect(config_dir / "state.db")) as conn, conn:
        conn.execute(
            "UPDATE merge_journal SET payload_json = ? WHERE id = ?", (json.dumps(payload), merge["journal_id"])
        )
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    created = json.loads(undoer.created()[0].content)
    assert created == {"name": "Old", "isHidden": True}
    assert set(document["limits"]) >= {"birth_date", "is_favorite", "color", "feature_face"}
    assert "anchor_name" not in document["limits"]
    assert document["anchor"] == {
        "feature_face": "unchanged",
        "name": "restored",
        "birth_date": "not_recorded",
        "hidden": "unchanged",
    }
    assert entry(document["restored"], "old_id", sources[0])["feature_face"] == "not_recorded"
    assert [json.loads(request.content) for request in undoer.writes_of("PATCH")] == [{"name": ""}]
    assert library.people[undoer.anchor].name is None


def test_a_version_2_journal_lists_no_limits(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 0)
    assert undoer.undo(merge)["limits"] == []


def test_one_undo_per_merge(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 0)
    first = undoer.undo(merge)
    second = undoer.post_undo(merge)
    assert second.status_code == 409
    assert str(first["journal_id"]) in second.json()["detail"]
    assert len(undoer.rows()) == 2


def test_a_dry_run_merge_is_not_undoable(tmp_path: Path, corpus: Corpus) -> None:
    undoer = Undoer(tmp_path, corpus)
    assert undoer.client.put("/api/settings", json={"dry_run": True}).status_code == 200
    merge = undoer.run(undoer.rich_sources(1))
    assert merge["mode"] == "dry_run"
    response = undoer.post_undo(merge)
    assert response.status_code == 422
    assert len(undoer.rows()) == 1


def test_an_unknown_or_non_merge_id_answers_404(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 0)
    undo = undoer.undo(merge)
    assert undoer.post_undo("999").status_code == 404
    assert undoer.post_undo("abc").status_code == 404
    assert undoer.post_undo(undo["run_id"]).status_code == 404
    assert len(undoer.rows()) == 2


def test_a_missing_permission_is_refused_naming_it_before_the_journal(tmp_path: Path, corpus: Corpus) -> None:
    undoer = Undoer(tmp_path, corpus, permissions=[*ALL_PERMISSIONS, "person.create"])
    merge, _ = undoer.merged(1, 0)
    response = undoer.post_undo(merge)
    assert response.status_code == 403
    assert "person.update" in response.json()["detail"]
    assert "person.delete" in response.json()["detail"]
    assert "person.create" not in response.json()["detail"]
    assert len(undoer.rows()) == 1


def test_a_key_with_all_permission_may_undo(tmp_path: Path, corpus: Corpus) -> None:
    undoer = Undoer(tmp_path, corpus, permissions=["all"])
    merge, _ = undoer.merged(1, 0)
    assert undoer.undo(merge)["outcome"] == "completed"


def test_unreadable_permissions_are_refused_before_the_journal(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 0)
    undoer.stub.report_permissions = False
    response = undoer.post_undo(merge)
    assert response.status_code == 403
    assert "could not be read" in response.json()["detail"]
    assert len(undoer.rows()) == 1


def test_a_failed_permission_read_is_refused_with_502_before_the_journal(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 0)
    undoer.stub.fail_routes = {"/api/api-keys/me"}
    response = undoer.post_undo(merge)
    assert response.status_code == 502
    assert len(undoer.rows()) == 1


def test_an_untested_version_is_refused_unless_allowed(tmp_path: Path, corpus: Corpus) -> None:
    undoer = Undoer(tmp_path, corpus)
    merge, _ = undoer.merged(1, 0)
    undoer.stub.version = (3, 9, 0)
    response = undoer.post_undo(merge)
    assert response.status_code == 403
    assert len(undoer.rows()) == 1


def test_an_untested_version_is_undone_where_the_override_allows_it(tmp_path: Path, corpus: Corpus) -> None:
    undoer = Undoer(tmp_path, corpus, allow_untested_version=True)
    merge, _ = undoer.merged(1, 0)
    undoer.stub.version = (3, 9, 0)
    assert undoer.undo(merge)["outcome"] == "completed"


def test_an_unreadable_version_is_refused(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 0)
    undoer.stub.fail_routes = {"/api/server/version"}
    assert undoer.post_undo(merge).status_code == 403
    assert len(undoer.rows()) == 1


def test_a_vanished_anchor_is_refused_before_the_journal(undoer: Undoer) -> None:
    library = undoer.library
    merge, _ = undoer.merged(1, 0)
    for face in undoer.faces_of(undoer.anchor):
        library.face_person[face] = None
    del library.people[undoer.anchor]
    response = undoer.post_undo(merge)
    assert response.status_code == 409
    assert len(undoer.rows()) == 1


def test_a_second_run_while_one_is_active_answers_409(undoer: Undoer) -> None:
    merge, _ = undoer.merged(2, 0)
    other = undoer.rich_sources(3)[2]
    pause = Pause(undoer.stub, call=2)
    started = undoer.start([other])
    assert started.status_code == 202
    assert pause.reached.wait(20)
    assert undoer.post_undo(merge).status_code == 409
    pause.release.set()
    wait_done(undoer.client, started.json()["run_id"])
    assert undoer.post_undo(merge).status_code == 202


def test_a_dry_run_undo_writes_nothing_and_does_not_count_as_the_undo(tmp_path: Path, corpus: Corpus) -> None:
    undoer = Undoer(tmp_path, corpus)
    merge, sources = undoer.merged(2, 2)
    assert undoer.client.put("/api/settings", json={"dry_run": True}).status_code == 200
    undoer.stub.requests.clear()
    undoer.stub.version = (3, 9, 0)
    document = undoer.undo(merge)
    assert (document["outcome"], document["mode"]) == ("simulated", "dry_run")
    assert not undoer.writes_of("POST", "PATCH", "DELETE")
    assert not undoer.writes_of("PUT")
    assert [item["old_id"] for item in document["restored"]] == sources
    assert all(item["new_id"] not in undoer.library.people for item in document["restored"])
    assert document["holding"]["deleted"] is True
    assert undoer.client.get(f"/api/merge/{merge['run_id']}").json()["undo_run_id"] is None
    assert undoer.client.put("/api/settings", json={"dry_run": False}).status_code == 200
    undoer.stub.version = (4, 0, 0)
    assert undoer.undo(merge)["outcome"] == "completed"


def test_a_refused_create_stops_the_run_and_attempts_nothing_more(undoer: Undoer) -> None:
    merge, sources = undoer.merged(2, 1)
    undoer.stub.person_fail_methods = {"POST"}
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert entry(document["failed"], "id", sources[0])["kind"] == "person"
    attempted = {item["id"] for item in document["not_attempted"]}
    assert set(undoer.faces[sources[0]]) | {sources[1]} | set(undoer.faces[sources[1]]) <= attempted
    assert {item["reason"] for item in document["not_attempted"]} == {"earlier_failure"}


def test_a_refused_face_move_stops_the_run(undoer: Undoer) -> None:
    merge, sources = undoer.merged(2, 0)
    undoer.stub.reassign_fail_ids = {undoer.faces[sources[0]][1]}
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert entry(document["failed"], "id", undoer.faces[sources[0]][1])["kind"] == "face"
    assert document["done"]["faces_restored"] == 1
    assert sources[1] in {item["id"] for item in document["not_attempted"]}


def test_a_move_that_does_not_land_fails_the_verification(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    undoer.stub.reassign_noop = True
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert {item["error"] for item in document["failed"] if item["kind"] == "face"} == {
        "verification failed: the face is not on the restored person"
    }
    assert document["done"]["faces_restored"] == 0
    assert document["restored"] == []
    assert document["done"]["people_restored"] == 0
    skipped = entry(document["skipped"], "id", sources[0])
    assert skipped["reason"] == "run_ended"
    assert skipped["removed_id"]
    assert undoer.library.people.get(skipped["removed_id"]) is None


def test_a_transport_error_on_a_face_is_decided_by_the_re_read(undoer: Undoer, monkeypatch: pytest.MonkeyPatch) -> None:
    merge, sources = undoer.merged(1, 0)
    target = undoer.faces[sources[0]][0]
    original = ImmichClient.reassign_face

    def lost(self: ImmichClient, person_id: str, face_id: str) -> dict[str, Any]:
        answer = original(self, person_id, face_id)
        if face_id == target:
            raise ImmichError("Immich is unreachable: ReadTimeout")
        return answer

    monkeypatch.setattr(ImmichClient, "reassign_face", lost)
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    restored = entry(document["restored"], "old_id", sources[0])
    assert set(undoer.faces_of(restored["new_id"])) == set(undoer.faces[sources[0]])
    assert restored["faces_restored"] == len(undoer.faces[sources[0]])
    assert document["error"] is None


def test_a_transport_error_on_a_face_that_did_not_land_ends_the_run(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge, sources = undoer.merged(1, 0)
    target = undoer.faces[sources[0]][0]
    original = ImmichClient.reassign_face

    def dropped(self: ImmichClient, person_id: str, face_id: str) -> dict[str, Any]:
        if face_id == target:
            raise ImmichError("Immich is unreachable: ReadTimeout")
        return original(self, person_id, face_id)

    monkeypatch.setattr(ImmichClient, "reassign_face", dropped)
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert entry(document["failed"], "id", target)["error"].startswith("unverified")
    assert "Immich is unreachable" in document["error"]


def test_a_face_deleted_after_its_call_is_failed_without_halting(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    victim = undoer.faces[sources[0]][0]

    def delete(request: httpx.Request, _response: httpx.Response) -> None:
        if request.method == "PUT" and json.loads(request.content).get("id") == victim:
            library.face_person.pop(victim)

    undoer.stub.after = delete
    document = undoer.undo(merge)
    assert entry(document["failed"], "id", victim)["error"] == "verification failed: the face no longer exists"
    assert document["outcome"] == "partial"
    assert document["error"] is None
    assert document["done"]["faces_restored"] == len(undoer.faces[sources[0]]) - 1


def test_a_feature_face_write_that_is_refused_is_failed_and_the_run_goes_on(undoer: Undoer) -> None:
    merge, sources = undoer.merged(2, 0)
    undoer.stub.person_fail_methods = {"PATCH"}
    document = undoer.undo(merge)
    assert document["outcome"] == "partial"
    assert {item["kind"] for item in document["failed"]} == {"feature_face"}
    assert {item["old_id"] for item in document["restored"]} == set(sources)
    assert {item["feature_face"] for item in document["restored"]} == {"failed"}


def test_a_feature_face_that_did_not_take_is_failed(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 0)
    library = undoer.library

    def forget(request: httpx.Request, _response: httpx.Response) -> None:
        if request.method == "PATCH":
            library.people[request.url.path.rsplit("/", 1)[1]].feature_face_id = None

    undoer.stub.after = forget
    document = undoer.undo(merge)
    assert document["outcome"] == "partial"
    assert "verification failed" in entry(document["failed"], "kind", "feature_face")["error"]


def test_a_holding_person_that_cannot_be_deleted_is_named_for_the_admin(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 2)
    undoer.stub.person_fail_methods = {"DELETE"}
    document = undoer.undo(merge)
    assert document["outcome"] == "partial"
    holding = document["holding"]
    assert holding["deleted"] is False
    assert holding["id"] in undoer.library.people
    assert holding["id"] in {item["id"] for item in document["failed"] if item["kind"] == "holding"}


def test_a_delete_that_changes_nothing_fails_the_verification(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 2)

    def keep(request: httpx.Request, response: httpx.Response) -> None:
        if request.method == "POST" and json.loads(request.content).get("name") == HOLDING_NAME:
            undoer.stub.delete_noop_ids.add(response.json()["id"])

    undoer.stub.after = keep
    document = undoer.undo(merge)
    assert document["outcome"] == "partial"
    assert document["holding"]["deleted"] is False
    errors = {item["error"] for item in document["failed"]}
    assert "verification failed: the holding person still exists" in errors
    assert any("still assigned" in error for error in errors)


def test_a_face_the_store_leaves_out_is_not_released_while_the_holding_person_exists(undoer: Undoer) -> None:
    library = undoer.library
    merge, _ = undoer.merged(1, 2)
    victim = undoer.loose[0]

    def keep_and_lose(request: httpx.Request, response: httpx.Response) -> None:
        if request.method == "POST" and json.loads(request.content).get("name") == HOLDING_NAME:
            undoer.stub.delete_noop_ids.add(response.json()["id"])
        if request.method == "DELETE":
            library.face_person.pop(victim)

    undoer.stub.after = keep_and_lose
    document = undoer.undo(merge)
    assert document["outcome"] == "partial"
    assert document["holding"]["deleted"] is False
    assert document["done"]["loose_faces_released"] == 0


def test_a_refused_holding_create_ends_the_run_and_still_restores_the_anchor(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 2)

    def refuse(request: httpx.Request) -> httpx.Response | None:
        if request.method == "POST" and json.loads(request.content).get("name") == HOLDING_NAME:
            return httpx.Response(400, json={"message": "no"})
        return None

    undoer.stub.before = refuse
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert entry(document["failed"], "id", "holding")["kind"] == "holding"
    assert {item["id"] for item in document["not_attempted"]} == set(undoer.loose[:2])
    assert document["anchor"]["feature_face"] != "pending"
    assert document["anchor"]["name"] != "pending"


def test_a_refused_loose_move_still_deletes_the_holding_person(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 2)
    undoer.stub.reassign_fail_ids = {undoer.loose[1]}
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert document["holding"]["deleted"] is True
    assert undoer.library.face_person[undoer.loose[0]] is None


def test_stop_ends_the_undo_between_people_and_leaves_the_rest_unattempted(undoer: Undoer) -> None:
    merge, sources = undoer.merged(3, 0)
    gate = threading.Event()
    reached = threading.Event()

    def hold(request: httpx.Request) -> None:
        if request.method == "POST" and request.url.path == "/api/people":
            reached.set()
            assert gate.wait(20)

    undoer.stub.before = hold
    started = undoer.post_undo(merge)
    assert started.status_code == 202
    run_id = started.json()["run_id"]
    assert reached.wait(20)
    assert undoer.client.post(f"/api/merge/{run_id}/stop", json={}).status_code == 200
    gate.set()
    document = wait_done(undoer.client, run_id)
    assert document["outcome"] == "stopped"
    assert [item["old_id"] for item in document["restored"]] == [sources[0]]
    assert {item["id"] for item in document["not_attempted"] if item["kind"] == "person"} == set(sources[1:])
    assert {item["reason"] for item in document["not_attempted"]} == {"stopped"}


def test_stop_during_the_loose_phase_still_releases_the_moved_faces(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("immich_merge.undo.FACE_GROUP", 1)
    merge, _ = undoer.merged(1, 3)
    gate = threading.Event()
    reached = threading.Event()

    def hold(request: httpx.Request) -> None:
        if request.method == "POST" and json.loads(request.content).get("name") == HOLDING_NAME:
            reached.set()
            assert gate.wait(20)

    undoer.stub.before = hold
    run_id = undoer.post_undo(merge).json()["run_id"]
    assert reached.wait(20)
    undoer.client.post(f"/api/merge/{run_id}/stop", json={})
    gate.set()
    document = wait_done(undoer.client, run_id)
    assert document["outcome"] == "stopped"
    assert document["holding"]["deleted"] is True
    assert document["done"]["loose_faces_released"] == 1
    assert {item["id"] for item in document["not_attempted"]} == set(undoer.loose[1:3])


def test_an_unexpected_failure_ends_the_run_with_the_write_unverified(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge, sources = undoer.merged(2, 0)

    def explode(self: ImmichClient, fields: dict[str, Any]) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(ImmichClient, "create_person", explode)
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert "RuntimeError: boom" in document["error"]
    assert entry(document["failed"], "id", sources[0])["error"] == "unverified: boom"
    assert {item["reason"] for item in document["not_attempted"]} == {"earlier_failure"}


def test_a_create_lost_to_a_transport_error_is_unverified(undoer: Undoer, monkeypatch: pytest.MonkeyPatch) -> None:
    merge, sources = undoer.merged(1, 0)

    def lost(self: ImmichClient, fields: dict[str, Any]) -> str:
        raise ImmichError("Immich is unreachable: ReadTimeout")

    monkeypatch.setattr(ImmichClient, "create_person", lost)
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert entry(document["failed"], "id", sources[0])["error"].startswith("unverified: ")


def test_the_anchor_vanishing_mid_run_ends_it(undoer: Undoer) -> None:
    library = undoer.library
    merge, _ = undoer.merged(2, 0)

    def vanish(request: httpx.Request, _response: httpx.Response) -> None:
        if request.method == "POST" and request.url.path == "/api/people":
            for face in undoer.faces_of(undoer.anchor):
                library.face_person[face] = None
            library.people.pop(undoer.anchor, None)

    undoer.stub.after = vanish
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert "anchor" in document["error"]


def test_a_sweep_marks_an_open_undo_interrupted_and_keeps_its_results(tmp_path: Path) -> None:
    config_dir = tmp_path / "cfg"
    results = {"restored": [{"old_id": "a", "new_id": "b"}], "in_flight": [{"id": "x", "kind": "face"}]}
    journal_id, _ = state.start_merge(user_state(config_dir), None, {"merge_id": 1}, "live", results, MERGE_UNDO_KIND)
    runs = RunManager(config_dir, [MERGE, UNDO])
    row = state.get_merge(user_state(config_dir), journal_id)
    assert row is not None
    assert row["outcome"] == "interrupted"
    assert row["results"] == {**results, "unsent": []}
    document = runs.get(user_state(config_dir), str(journal_id))
    assert document is not None
    assert (document["kind"], document["outcome"], document["merge_id"]) == (MERGE_UNDO_KIND, "interrupted", None)
    assert document["in_flight"] == results["in_flight"]


def test_a_face_group_is_journaled_in_flight_before_its_first_call(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    flights: list[list[str]] = []
    original = state.save_merge_results

    def recording(user: UserState, journal_id: int, results: dict[str, Any]) -> None:
        flights.append([item["id"] for item in results["in_flight"]])
        original(user, journal_id, results)

    stored: list[tuple[dict[str, Any] | None, list[str]]] = []

    def at_put(request: httpx.Request) -> None:
        if request.method == "PUT" and not stored:
            config_dir = undoer.tmp_path / "cfg"
            journal_id = undoer.rows()[-1][0]
            row = state.get_merge(user_state(config_dir), journal_id)
            assert row is not None
            stored.append(
                (
                    state.get_merge_payload(user_state(config_dir), journal_id),
                    [i["id"] for i in row["results"]["in_flight"]],
                )
            )

    undoer.stub.before = at_put
    state.save_merge_results = recording
    try:
        undoer.undo(merge)
    finally:
        state.save_merge_results = original
    payload, in_flight = stored[0]
    assert payload is not None
    assert [person["id"] for person in payload["people"]] == sources
    assert set(undoer.faces[sources[0]]) <= set(in_flight)
    assert sources[0] in flights[0]
    assert set(undoer.faces[sources[0]]) <= {face for flight in flights for face in flight}


def test_the_journal_write_failing_before_the_first_write_ends_the_run_failed(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge, _ = undoer.merged(1, 0)

    def refuse(*_args: object) -> None:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr("immich_merge.state.save_merge_results", refuse)
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert not undoer.created()


def test_the_executor_is_released_when_the_journal_cannot_be_started(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge, _ = undoer.merged(1, 0)

    def refuse(*_args: object) -> None:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr("immich_merge.state.start_merge", refuse)
    closed: list[bool] = []

    def counting_close(self: ImmichClient) -> None:
        closed.append(True)

    monkeypatch.setattr(ImmichClient, "close", counting_close)
    with pytest.raises(sqlite3.OperationalError):
        undoer.client.post(f"/api/merge/{merge['run_id']}/undo", json={})
    assert closed


def test_an_open_merge_row_is_refused(undoer: Undoer) -> None:
    journal_id, _ = state.start_merge(
        user_state(undoer.tmp_path / "cfg"), undoer.anchor, {}, "live", {}, state.MERGE_KIND
    )
    response = undoer.post_undo(journal_id)
    assert response.status_code == 409


def test_a_person_plan_sends_only_what_its_journal_recorded() -> None:
    older = PersonPlan("a", "N", None, False, False, None, None, None, ("f",), (), extended=False)
    assert older.create_fields() == {"isHidden": False, "name": "N"}
    newer = PersonPlan("a", None, "2000-01-01", True, True, "#000000", None, None, ("f",), (), extended=True)
    assert newer.create_fields() == {
        "isHidden": True,
        "isFavorite": True,
        "birthDate": "2000-01-01",
        "color": "#000000",
    }


def test_the_dry_run_executor_answers_distinct_ids_and_calls_nothing() -> None:
    executor = DryRunUndoExecutor()
    first, second = executor.create_person({}), executor.create_person({})
    assert first != second
    assert answer_of(executor.update_person, first, {}) is None
    assert answer_of(executor.reassign_face, first, "f") is None
    assert answer_of(executor.delete_person, first) is None
    assert answer_of(executor.close) is None


class FakeBench:
    """A workbench stand-in that answers one fixed view, for the cases the stub cannot reach."""

    def __init__(self, view: MergeView) -> None:
        self.view = view

    def merge_view(self, *_args: object, **_kwargs: object) -> MergeView:
        return self.view


def test_a_loose_face_that_is_gone_and_a_face_that_cannot_be_placed_are_told_apart() -> None:
    anchor = MergePerson("anchor", None, False, None, ("on",))
    view = MergeView(0, {"anchor": anchor}, {"elsewhere": MergeFace("elsewhere", "asset", "other")})
    payload = {
        "payload_version": 2,
        "people": [{"id": "src", "name": "S", "is_hidden": False, "face_ids": ["on", "elsewhere", "unplaced"]}],
        "faces": [{"id": "lost", "asset_id": "asset"}],
    }
    results = {"merged": [{"id": "src", "kind": "person"}, {"id": "lost", "kind": "face"}]}
    plan = classify(1, payload, results, FakeBench(view), "anchor")
    assert [person.faces for person in plan.people] == [("on",)]
    assert dict((face, reason) for face, _, reason in plan.skipped_faces) == {
        "elsewhere": "moved_since",
        "unplaced": "unverifiable",
    }
    assert plan.loose_skipped == (("lost", "gone"),)


def test_classify_refuses_a_missing_anchor() -> None:
    with pytest.raises(RunRefused) as refused:
        classify(1, {"people": [], "faces": []}, {}, FakeBench(MergeView(0, {}, {})), "anchor")
    assert refused.value.status == 409


def test_a_face_moved_after_the_classification_is_skipped_at_its_group(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    moved, lost = undoer.faces[sources[0]][:2]
    other = undoer.people[3]

    def shuffle(request: httpx.Request, _response: httpx.Response) -> None:
        if (request.method, request.url.path) == ("POST", "/api/people"):
            library.face_person[moved] = other
            library.face_person.pop(lost)

    undoer.stub.after = shuffle
    document = undoer.undo(merge)
    reasons = {item["id"]: item["reason"] for item in document["skipped"]}
    assert (reasons[moved], reasons[lost]) == ("moved_since", "unverifiable")
    assert document["outcome"] == "partial"
    assert library.face_person[moved] == other


def test_a_loose_face_unassigned_with_the_holding_person_counts_as_released(undoer: Undoer) -> None:
    library = undoer.library
    merge, _ = undoer.merged(1, 2)
    victim = undoer.loose[0]

    def lose(request: httpx.Request, _response: httpx.Response) -> None:
        if request.method == "DELETE":
            library.face_person.pop(victim)

    undoer.stub.after = lose
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert document["done"]["loose_faces_released"] == 2


def test_the_anchor_vanishing_after_the_holding_person_ends_the_run(undoer: Undoer) -> None:
    library = undoer.library
    merge, _ = undoer.merged(1, 1)

    def vanish(request: httpx.Request, _response: httpx.Response) -> None:
        if request.method == "DELETE":
            for face in undoer.faces_of(undoer.anchor):
                library.face_person[face] = None
            library.people.pop(undoer.anchor)

    undoer.stub.after = vanish
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert "anchor" in document["error"]
    assert document["holding"]["deleted"] is True


def clear_check_raises(undoer: Undoer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every re-read fail once the anchor's name clear has reached Immich."""
    cleared = threading.Event()
    original = undoer.workbench.merge_view

    def sent(request: httpx.Request, _response: httpx.Response) -> None:
        if request.method == "PATCH" and "name" in json.loads(request.content):
            cleared.set()

    def failing(person_ids: Any, face_ids: Any, **options: Any) -> MergeView:
        if cleared.is_set():
            raise RuntimeError("the database is away")
        return original(person_ids, face_ids, **options)

    undoer.stub.after = sent
    monkeypatch.setattr(undoer.workbench, "merge_view", failing)


def unverified_clears(document: Doc) -> list[str]:
    return [
        item["error"]
        for item in document["failed"]
        if item["kind"] == "anchor" and item["error"].startswith("unverified: the clear was sent and its check failed")
    ]


def test_a_failed_cover_check_then_a_failed_clear_check_reports_the_clear_once(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = undoer.library
    sources = undoer.rich_sources(1)
    anchor = library.people[undoer.anchor]
    anchor.name = None
    library.people[sources[0]].name = "Copied"
    merge = undoer.run(sources)
    original = anchor.feature_face_id
    assert original is not None
    library.face_person[original] = library.face_person.pop(original)
    anchor.feature_face_id = undoer.faces[sources[0]][0]

    def keep_cover(request: httpx.Request) -> httpx.Response | None:
        if request.method == "PATCH" and "featureFaceAssetId" in json.loads(request.content):
            return httpx.Response(200, json={"id": undoer.anchor})
        return None

    undoer.stub.before = keep_cover
    clear_check_raises(undoer, monkeypatch)
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert any(item["kind"] == "feature_face" for item in document["failed"])
    assert document["anchor"]["name"] == "failed"
    assert document["anchor"]["feature_face"] == "failed"
    assert len(unverified_clears(document)) == 1
    assert "the database is away" in unverified_clears(document)[0]


def test_a_failed_clear_check_alone_reports_the_clear_once(undoer: Undoer, monkeypatch: pytest.MonkeyPatch) -> None:
    library = undoer.library
    sources = undoer.rich_sources(1)
    library.people[undoer.anchor].name = None
    library.people[sources[0]].name = "Copied"
    merge = undoer.run(sources)
    clear_check_raises(undoer, monkeypatch)
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert len(unverified_clears(document)) == 1
    assert not [item for item in document["failed"] if item["kind"] == "feature_face"]
    assert document["anchor"]["name"] == "failed"
    assert document["anchor"]["birth_date"] != "pending"


def test_a_feature_face_without_a_recorded_asset_is_not_restored(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    config_dir = undoer.tmp_path / "cfg"
    payload = state.get_merge_payload(user_state(config_dir), int(merge["journal_id"]))
    assert payload is not None
    payload["anchor"]["feature_face_asset_id"] = None
    with closing(sqlite3.connect(config_dir / "state.db")) as conn, conn:
        conn.execute(
            "UPDATE merge_journal SET payload_json = ? WHERE id = ?", (json.dumps(payload), merge["journal_id"])
        )
    anchor = library.people[undoer.anchor]
    library.face_person[anchor.feature_face_id or ""] = library.face_person.pop(anchor.feature_face_id or "")
    anchor.feature_face_id = undoer.faces[sources[0]][0]
    assert undoer.undo(merge)["anchor"]["feature_face"] == "not_restored"


def test_a_clear_that_did_not_take_is_failed_for_each_field(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(1)
    anchor = library.people[undoer.anchor]
    anchor.name = anchor.birth_date = None
    library.people[sources[0]].name, library.people[sources[0]].birth_date = "Copied", "1980-02-03"
    merge = undoer.run(sources)
    undoer.stub.before = lambda request: (
        httpx.Response(200, json={"id": "x"}) if request.url.path == f"/api/people/{undoer.anchor}" else None
    )
    document = undoer.undo(merge)
    assert document["anchor"]["name"] == document["anchor"]["birth_date"] == "failed"
    errors = {item["error"] for item in document["failed"]}
    assert errors == {
        "verification failed: the name was not cleared",
        "verification failed: the birth date was not cleared",
    }


def test_a_name_the_merge_did_not_copy_is_not_cleared(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(2)
    anchor = library.people[undoer.anchor]
    anchor.name = None
    library.people[sources[0]].name = "First Name"
    library.people[sources[1]].name = "Second Name"
    merge = undoer.run(sources)
    assert anchor.name == "First Name"
    anchor.name = "Second Name"
    document = undoer.undo(merge)
    assert anchor.name == "Second Name"
    assert document["anchor"]["name"] == "changed_since"


def test_a_rename_during_the_feature_face_write_is_not_cleared(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(1)
    anchor = library.people[undoer.anchor]
    anchor.name = None
    library.people[sources[0]].name = "Copied"
    merge = undoer.run(sources)
    original = anchor.feature_face_id
    assert original is not None
    library.face_person[original] = library.face_person.pop(original)
    anchor.feature_face_id = undoer.faces[sources[0]][0]

    def rename(request: httpx.Request, _response: httpx.Response) -> None:
        if request.method == "PATCH" and request.url.path == f"/api/people/{undoer.anchor}":
            anchor.name = "Renamed By The User"

    undoer.stub.after = rename
    document = undoer.undo(merge)
    assert anchor.name == "Renamed By The User"
    assert document["anchor"]["name"] == "changed_since"


def test_the_anchor_vanishing_during_the_feature_face_write_ends_the_run(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    anchor = library.people[undoer.anchor]
    original = anchor.feature_face_id
    assert original is not None
    library.face_person[original] = library.face_person.pop(original)
    anchor.feature_face_id = undoer.faces[sources[0]][0]

    def vanish(request: httpx.Request, _response: httpx.Response) -> None:
        if request.method == "PATCH" and request.url.path == f"/api/people/{undoer.anchor}":
            for face in undoer.faces_of(undoer.anchor):
                library.face_person[face] = None
            library.people.pop(undoer.anchor)

    undoer.stub.after = vanish
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert "anchor" in document["error"]
    assert document["anchor"]["feature_face"] != "pending"
    assert not document.get("in_flight")
    stored = state.get_merge(user_state(undoer.tmp_path / "cfg"), int(document["journal_id"]))
    assert stored is not None
    assert not stored["results"].get("in_flight")
    assert not any(item["kind"] == "feature_face" and "unverified" in item["error"] for item in document["failed"])


def test_the_anchor_vanishing_during_the_clear_ends_the_run(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(1)
    library.people[undoer.anchor].name = None
    library.people[sources[0]].name = "Copied"
    merge = undoer.run(sources)

    def vanish(request: httpx.Request, _response: httpx.Response) -> None:
        if request.method == "PATCH" and request.url.path == f"/api/people/{undoer.anchor}":
            for face in undoer.faces_of(undoer.anchor):
                library.face_person[face] = None
            library.people.pop(undoer.anchor)

    undoer.stub.after = vanish
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert "anchor" in document["error"]


def other_person(undoer: Undoer, *taken: str) -> str:
    return next(person for person in undoer.people if person != undoer.anchor and person not in taken)


def rewrite_merge_results(undoer: Undoer, merge: Doc, **changes: Any) -> None:
    config_dir = undoer.tmp_path / "cfg"
    row = state.get_merge(user_state(config_dir), int(merge["journal_id"]))
    assert row is not None
    results = {**row["results"], **changes}
    with closing(sqlite3.connect(config_dir / "state.db")) as conn, conn:
        conn.execute(
            "UPDATE merge_journal SET results_json = ? WHERE id = ?", (json.dumps(results), merge["journal_id"])
        )


def forget_kept(undoer: Undoer, merge: Doc) -> None:
    """Make a merge's journal one that has no `kept` list at all."""
    config_dir = undoer.tmp_path / "cfg"
    row = state.get_merge(user_state(config_dir), int(merge["journal_id"]))
    assert row is not None
    results = {key: value for key, value in row["results"].items() if key != "kept"}
    state.save_merge_results(user_state(config_dir), int(merge["journal_id"]), results)


def holding_id(undoer: Undoer) -> str:
    return next(person for person, record in undoer.library.people.items() if record.name == HOLDING_NAME)


def test_a_person_whose_faces_all_left_before_its_create_is_never_created(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(2, 0)
    other = other_person(undoer, *sources)
    created: list[bool] = []

    def shuffle(request: httpx.Request, _response: httpx.Response) -> None:
        if (request.method, request.url.path) == ("POST", "/api/people") and not created:
            created.append(True)
            for face in undoer.faces[sources[1]]:
                library.face_person[face] = other

    undoer.stub.after = shuffle
    document = undoer.undo(merge)
    assert len(undoer.created()) == 1
    assert [item["old_id"] for item in document["restored"]] == [sources[0]]
    assert entry(document["skipped"], "id", sources[1])["reason"] == "nothing_to_restore"
    assert {item["reason"] for item in document["skipped"] if item["id"] in undoer.faces[sources[1]]} == {"moved_since"}
    assert document["outcome"] == "partial"


def test_a_failure_while_moving_loose_faces_still_deletes_the_holding_person(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = undoer.library
    merge, _ = undoer.merged(1, 2)
    original = undoer.workbench.merge_view

    def failing(person_ids: Any, face_ids: Any, **options: Any) -> MergeView:
        held = [person for person, record in library.people.items() if record.name == HOLDING_NAME]
        if held and held[0] in list(person_ids) and options.get("every_face_of"):
            raise RuntimeError("the database is away")
        return original(person_ids, face_ids, **options)

    monkeypatch.setattr(undoer.workbench, "merge_view", failing)
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert {item["id"] for item in document["failed"]} == set(undoer.loose[:2])
    assert all(item["error"].startswith("unverified") for item in document["failed"])
    assert not [item for item in document["not_attempted"] if item["id"] in undoer.loose]
    assert document["holding"]["deleted"] is True
    assert undoer.writes_of("DELETE")


def test_a_failed_check_after_the_holding_delete_leaves_it_unknown(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = undoer.library
    merge, _ = undoer.merged(1, 2)
    original = undoer.workbench.merge_view
    deleted: list[bool] = []

    def failing(person_ids: Any, face_ids: Any, **options: Any) -> MergeView:
        if undoer.writes_of("DELETE") and not deleted:
            deleted.append(True)
            raise RuntimeError("the database is away")
        return original(person_ids, face_ids, **options)

    monkeypatch.setattr(undoer.workbench, "merge_view", failing)
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert document["holding"]["delete_sent"] is True
    assert document["holding"]["deleted"] is None
    failure = entry(document["failed"], "kind", "holding")
    assert failure["error"].startswith("unverified: the delete was sent")
    assert not any(record.name == HOLDING_NAME for record in library.people.values())


def test_a_transport_error_on_the_holding_delete_is_decided_by_the_re_read(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge, _ = undoer.merged(1, 2)
    original = ImmichClient.delete_person

    def lost(self: ImmichClient, person_id: str) -> None:
        original(self, person_id)
        raise ImmichError("Immich is unreachable: ReadTimeout")

    monkeypatch.setattr(ImmichClient, "delete_person", lost)
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert document["holding"]["deleted"] is True
    assert document["done"]["loose_faces_released"] == 2


def test_a_name_is_not_cleared_when_the_person_it_came_from_is_not_recreated(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(2)
    anchor = library.people[undoer.anchor]
    anchor.name = None
    library.people[sources[0]].name = "First Name"
    library.people[sources[1]].name = "Second Name"
    merge = undoer.run(sources)
    assert anchor.name == "First Name"
    other = other_person(undoer, *sources)
    for face in undoer.faces[sources[0]]:
        library.face_person[face] = other
    document = undoer.undo(merge)
    assert entry(document["skipped"], "id", sources[0])["reason"] == "nothing_to_restore"
    assert anchor.name == "First Name"
    assert document["anchor"]["name"] == "changed_since"


def test_a_create_is_journaled_as_in_flight_with_the_person_name(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(1)
    library.people[sources[0]].name = "Named Source"
    merge = undoer.run(sources)
    config_dir = undoer.tmp_path / "cfg"
    seen: list[list[dict[str, str]]] = []

    def peek(request: httpx.Request) -> None:
        if (request.method, request.url.path) == ("POST", "/api/people"):
            rows = state.list_merges(user_state(config_dir), 1, MERGE_UNDO_KIND)
            seen.append(rows[0]["results"]["in_flight"])

    undoer.stub.before = peek
    undoer.undo(merge)
    assert seen[0] == [{"id": sources[0], "kind": "person", "action": "create", "name": "Named Source"}]


def test_a_sweep_lists_what_an_interrupted_undo_never_sent() -> None:
    payload = {
        "people": [{"id": "a", "face_ids": ["f1", "f2"]}, {"id": "b", "face_ids": ["f3"]}],
        "loose_faces": [{"id": "l1"}, {"id": "l2"}],
    }
    results = {
        "restored": [{"old_id": "a", "new_id": "x", "face_ids": ["f1"]}],
        "in_flight": [{"id": "f2", "kind": "face"}],
        "holding": {"face_ids": ["l1"]},
    }
    with closing(sqlite3.connect(":memory:")) as conn:
        swept = sweep_undo(conn, "", 1, payload, results)
    assert swept["unsent"] == [
        {"id": "b", "kind": "person"},
        {"id": "f3", "kind": "face"},
        {"id": "l2", "kind": "face"},
    ]
    assert swept["in_flight"] == results["in_flight"]


def test_an_undo_that_wrote_nothing_leaves_the_merge_undoable(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 0)
    undoer.stub.person_fail_methods = {"POST"}
    refused = undoer.undo(merge)
    assert refused["outcome"] == "failed"
    assert not refused["restored"]
    assert undoer.client.get(f"/api/merge/{merge['run_id']}").json()["undo_run_id"] is None
    undoer.stub.person_fail_methods = set()
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert undoer.client.get(f"/api/merge/{merge['run_id']}").json()["undo_run_id"] == document["journal_id"]
    assert undoer.post_undo(merge).status_code == 409


@pytest.mark.parametrize(
    ("results", "wrote"),
    [
        ({}, False),
        ({"failed": [{"id": "a", "kind": "person", "error": "Immich answered 400"}]}, False),
        ({"failed": [{"id": "a", "kind": "person", "error": "unverified: Immich is unreachable"}]}, True),
        ({"restored": [{"old_id": "a"}]}, True),
        ({"holding": {"id": "h"}}, True),
        ({"done": {"faces_restored": 1}}, True),
        ({"in_flight": [{"id": "a", "kind": "person"}]}, True),
    ],
)
def test_an_undo_counts_only_where_its_results_record_a_write(results: dict[str, Any], wrote: bool) -> None:
    assert state.undo_wrote(results) is wrote


@pytest.mark.parametrize(
    ("outcome", "failed", "ended"),
    [
        ("completed", [], True),
        ("partial", [], True),
        ("partial", [{"id": "f", "kind": "face", "error": "the face no longer exists"}], True),
        ("partial", [{"id": "h", "kind": "holding", "error": "not deleted"}], False),
        ("partial", [{"id": "a", "kind": "anchor", "error": "not cleared"}], False),
        ("partial", [{"id": "p", "kind": "feature_face", "error": "not set"}], False),
        ("stopped", [], False),
        ("failed", [], False),
        ("interrupted", [], False),
        (None, [], False),
    ],
)
def test_an_undo_ends_only_where_it_took_every_step_and_left_no_write_to_repeat(
    outcome: str | None, failed: list[dict[str, str]], ended: bool
) -> None:
    assert state.undo_ended(outcome, {"failed": failed}) is ended


@pytest.mark.parametrize(("reason", "ended"), [("moved_since", True), ("maybe_returned", False)])
def test_an_undo_that_left_a_face_it_cannot_place_does_not_end(reason: str, ended: bool) -> None:
    assert state.undo_ended("partial", {"skipped": [{"id": "f", "kind": "face", "reason": reason}]}) is ended


def test_only_what_a_merge_recorded_as_merged_is_undone(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(2, 0)
    rewrite_merge_results(
        undoer,
        merge,
        merged=[{"id": sources[0], "kind": "person"}],
        not_attempted=[{"id": sources[1], "kind": "person", "reason": "stopped"}],
    )
    document = undoer.undo(merge)
    assert [item["old_id"] for item in document["restored"]] == [sources[0]]
    assert entry(document["skipped"], "id", sources[1])["reason"] == "not_merged"
    assert all(library.face_person[face] == undoer.anchor for face in undoer.faces[sources[1]])
    assert len(undoer.created()) == 1


def test_a_person_in_flight_in_an_interrupted_merge_is_decided_by_the_re_read(undoer: Undoer) -> None:
    merge, sources = undoer.merged(2, 0)
    rewrite_merge_results(
        undoer,
        merge,
        merged=[{"id": sources[0], "kind": "person"}],
        in_flight=[{"id": sources[1], "kind": "person"}],
    )
    document = undoer.undo(merge)
    assert {item["old_id"] for item in document["restored"]} == set(sources)


def test_a_loose_face_is_undone_only_where_the_merge_assigned_it(undoer: Undoer) -> None:
    library = undoer.library
    merge, _ = undoer.merged(1, 3)
    kept, unassigned, released = undoer.loose[:3]
    stored = state.get_merge(user_state(undoer.tmp_path / "cfg"), int(merge["journal_id"]))
    assert stored is not None
    rewrite_merge_results(undoer, merge, merged=[item for item in stored["results"]["merged"] if item["id"] != kept])
    library.face_person[unassigned] = None
    document = undoer.undo(merge)
    reasons = {item["id"]: item["reason"] for item in document["skipped"]}
    assert (reasons[kept], reasons[unassigned]) == ("not_merged", "moved_since")
    assert library.face_person[kept] == undoer.anchor
    assert library.face_person[released] is None
    assert document["done"]["loose_faces_released"] == 1


def test_a_replacement_cover_that_is_the_recorded_one_is_not_set_again(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    anchor = library.people[undoer.anchor]
    original = anchor.feature_face_id
    assert original is not None
    owner = library.face_person[original]
    rest = {face: person for face, person in library.face_person.items() if face != original}
    library.face_person.clear()
    library.face_person[original] = owner
    library.face_person.update(rest)
    anchor.feature_face_id = undoer.faces[sources[0]][0]
    document = undoer.undo(merge)
    assert anchor.feature_face_id == original
    assert document["anchor"]["feature_face"] == "unchanged"


def test_a_group_whose_faces_all_left_after_the_create_sends_nothing(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    other = other_person(undoer, *sources)

    def shuffle(request: httpx.Request, _response: httpx.Response) -> None:
        if (request.method, request.url.path) == ("POST", "/api/people"):
            for face in undoer.faces[sources[0]]:
                library.face_person[face] = other

    undoer.stub.after = shuffle
    document = undoer.undo(merge)
    assert not undoer.writes_of("PUT")
    assert document["outcome"] == "partial"
    assert {item["reason"] for item in document["skipped"] if item["kind"] == "face"} == {"moved_since"}
    removed = entry(document["skipped"], "id", sources[0])["removed_id"]
    assert removed not in undoer.library.people
    assert [request.method for request in undoer.writes_of("DELETE")] == ["DELETE"]
    assert document["restored"] == []


def test_an_empty_person_that_cannot_be_removed_is_named_for_the_admin(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    other = other_person(undoer, *sources)

    def shuffle(request: httpx.Request, _response: httpx.Response) -> None:
        if (request.method, request.url.path) == ("POST", "/api/people"):
            for face in undoer.faces[sources[0]]:
                library.face_person[face] = other

    undoer.stub.after = shuffle
    undoer.stub.person_fail_methods = {"DELETE"}
    document = undoer.undo(merge)
    failed = next(item for item in document["failed"] if item["kind"] == "person")
    assert failed["error"].startswith("The person was created empty and not removed")
    assert failed["id"] in library.people
    assert document["outcome"] == "partial"


def test_a_transport_error_creating_a_person_says_it_may_exist(undoer: Undoer, monkeypatch: pytest.MonkeyPatch) -> None:
    merge, sources = undoer.merged(1, 0)

    def lost(self: ImmichClient, fields: dict[str, Any]) -> str:
        raise ImmichError("Immich is unreachable: ReadTimeout")

    monkeypatch.setattr(ImmichClient, "create_person", lost)
    document = undoer.undo(merge)
    error = entry(document["failed"], "id", sources[0])["error"]
    assert error.startswith("unverified:")
    assert "may have been created in Immich" in error


def test_a_transport_error_creating_the_holding_person_says_it_may_exist(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge, _ = undoer.merged(1, 2)
    original = ImmichClient.create_person

    def lost(self: ImmichClient, fields: dict[str, Any]) -> str:
        if fields.get("name") == HOLDING_NAME:
            raise ImmichError("Immich is unreachable: ReadTimeout")
        return original(self, fields)

    monkeypatch.setattr(ImmichClient, "create_person", lost)
    document = undoer.undo(merge)
    error = entry(document["failed"], "id", "holding")["error"]
    assert HOLDING_NAME in error
    assert "may have been created in Immich" in error


def test_a_face_the_store_leaves_out_is_verified_against_the_full_face_list(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge, sources = undoer.merged(1, 0)
    original = undoer.workbench.merge_view
    sent = set(undoer.faces[sources[0]])

    def without_store_faces(person_ids: Any, face_ids: Any, **options: Any) -> MergeView:
        view = original(person_ids, face_ids, **options)
        faces = {key: face for key, face in view.faces.items() if key not in sent}
        return MergeView(view.assignment_generation, view.people, faces)

    monkeypatch.setattr(undoer.workbench, "merge_view", without_store_faces)
    document = undoer.undo(merge)
    restored = entry(document["restored"], "old_id", sources[0])
    assert set(restored["face_ids"]) == sent
    assert document["failed"] == []


def test_an_in_flight_loose_face_that_is_unassigned_now_was_never_merged(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 2)
    row = state.get_merge(user_state(undoer.tmp_path / "cfg"), int(merge["journal_id"]))
    assert row is not None
    face = undoer.loose[0]
    kept = [item for item in row["results"]["merged"] if item["id"] != face]
    rewrite_merge_results(undoer, merge, merged=kept, in_flight=[{"id": face, "kind": "face"}])
    undoer.library.face_person[face] = None
    document = undoer.undo(merge)
    assert entry(document["skipped"], "id", face)["reason"] == "not_merged"
    assert document["outcome"] == "completed"
    assert document["done"]["loose_faces_released"] == 1


def test_the_holding_delete_is_journaled_as_sent_before_it_is_sent(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 1)
    seen: list[dict[str, Any]] = []

    def look(request: httpx.Request) -> None:
        if request.method == "DELETE":
            row = state.get_merge(user_state(undoer.tmp_path / "cfg"), undoer.rows()[-1][0])
            assert row is not None
            seen.append({**row["results"]["holding"], "in_flight": row["results"]["in_flight"]})

    undoer.stub.before = look
    undoer.undo(merge)
    assert seen[0]["delete_sent"] is True
    assert seen[0]["in_flight"][0]["action"] == "delete"


def test_a_cover_the_undo_never_moved_is_left_alone_when_changed_during_the_run(undoer: Undoer) -> None:
    library = undoer.library
    merge, _ = undoer.merged(1, 0)
    anchor = library.people[undoer.anchor]
    start = anchor.feature_face_id
    picked = next(face for face in undoer.faces[undoer.anchor] if face != start)

    def pick(request: httpx.Request, _response: httpx.Response) -> None:
        if request.method == "PUT":
            anchor.feature_face_id = picked

    undoer.stub.after = pick
    document = undoer.undo(merge)
    assert anchor.feature_face_id == picked
    assert document["anchor"]["feature_face"] == "unchanged"
    assert all(request.url.path != f"/api/people/{undoer.anchor}" for request in undoer.writes_of("PATCH"))


def test_a_failed_unverified_merge_write_is_planned_for_the_undo(undoer: Undoer) -> None:
    merge, sources = undoer.merged(2, 0)
    row = state.get_merge(user_state(undoer.tmp_path / "cfg"), int(merge["journal_id"]))
    assert row is not None
    merged = row["results"]["merged"]
    kept = [item for item in merged if item["id"] != sources[1]]
    failed = [{"id": sources[1], "kind": "person", "error": "unverified: Immich is unreachable"}]
    rewrite_merge_results(undoer, merge, merged=kept, failed=failed)
    document = undoer.undo(merge)
    assert {item["old_id"] for item in document["restored"]} == set(sources)


def test_a_failed_merge_person_that_was_merged_is_planned_for_the_undo(undoer: Undoer) -> None:
    merge, sources = undoer.merged(2, 0)
    row = state.get_merge(user_state(undoer.tmp_path / "cfg"), int(merge["journal_id"]))
    assert row is not None
    kept = [item for item in row["results"]["merged"] if item["id"] != sources[1]]
    failed = [
        {
            "id": sources[1],
            "kind": "person",
            "error": "verification failed: 1 of its 2 store faces are not on the anchor",
        }
    ]
    rewrite_merge_results(undoer, merge, merged=kept, failed=failed)
    document = undoer.undo(merge)
    assert {item["old_id"] for item in document["restored"]} == set(sources)


def test_a_crash_leaves_the_anchor_step_unrun_and_not_reached(undoer: Undoer, monkeypatch: pytest.MonkeyPatch) -> None:
    library = undoer.library
    sources = undoer.rich_sources(1)
    library.people[undoer.anchor].name = None
    library.people[sources[0]].name = "Copied Name"
    merge = undoer.run(sources)
    original = ImmichClient.reassign_face
    calls: list[str] = []

    def crash(self: ImmichClient, person_id: str, face_id: str) -> dict[str, Any]:
        calls.append(face_id)
        if len(calls) == 2:
            raise RuntimeError("the process failed")
        return original(self, person_id, face_id)

    monkeypatch.setattr(ImmichClient, "reassign_face", crash)
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert document["anchor"] == {
        "feature_face": "pending",
        "name": "pending",
        "birth_date": "pending",
        "hidden": "pending",
    }
    assert library.people[undoer.anchor].name == "Copied Name"


def test_a_transport_error_removing_an_empty_person_is_decided_by_the_re_read(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    other = other_person(undoer, *sources)

    def shuffle(request: httpx.Request, _response: httpx.Response) -> None:
        if (request.method, request.url.path) == ("POST", "/api/people"):
            for face in undoer.faces[sources[0]]:
                library.face_person[face] = other

    undoer.stub.after = shuffle
    original = ImmichClient.delete_person

    def lost(self: ImmichClient, person_id: str) -> None:
        original(self, person_id)
        raise ImmichError("Immich is unreachable: ReadTimeout")

    monkeypatch.setattr(ImmichClient, "delete_person", lost)
    document = undoer.undo(merge)
    assert not any(item["kind"] == "person" for item in document["failed"])
    assert entry(document["skipped"], "id", sources[0])["removed_id"]


def test_a_face_the_store_leaves_out_that_stays_on_the_anchor_halts_the_run(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge, sources = undoer.merged(1, 0)
    original = undoer.workbench.merge_view
    hidden = set(undoer.faces[sources[0]])

    def without_store_faces(person_ids: Any, face_ids: Any, **options: Any) -> MergeView:
        view = original(person_ids, face_ids, **options)
        return MergeView(
            view.assignment_generation, view.people, {k: f for k, f in view.faces.items() if k not in hidden}
        )

    monkeypatch.setattr(undoer.workbench, "merge_view", without_store_faces)
    undoer.stub.reassign_noop = True
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    assert {item["error"] for item in document["failed"] if item["kind"] == "face"} == {
        "verification failed: the face is not on the restored person"
    }


def answer_500(monkeypatch: pytest.MonkeyPatch, method: str, matches: Callable[..., bool], *, apply: bool) -> None:
    """Make the matching calls of a client method end in a 500, after Immich applied the write or without sending it."""
    original = getattr(ImmichClient, method)

    def failing(self: ImmichClient, *args: Any) -> Any:
        if not matches(*args):
            return original(self, *args)
        if apply:
            original(self, *args)
        raise ImmichError("Immich answered HTTP 500", 500)

    monkeypatch.setattr(ImmichClient, method, failing)


@pytest.mark.parametrize("apply", [True, False])
def test_a_face_move_answered_5xx_is_decided_by_the_re_read(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    merge, sources = undoer.merged(1, 0)
    faces = undoer.faces[sources[0]]

    def first_face(_person: str, face: str) -> bool:
        return face == faces[0]

    answer_500(monkeypatch, "reassign_face", first_face, apply=apply)
    document = undoer.undo(merge)
    if apply:
        assert document["outcome"] == "completed"
        assert document["error"] is None
        assert entry(document["restored"], "old_id", sources[0])["faces_restored"] == len(faces)
    else:
        assert document["outcome"] == "failed"
        assert "HTTP 500" in document["error"]
        assert entry(document["failed"], "id", faces[0])["error"].startswith("unverified")


@pytest.mark.parametrize("apply", [True, False])
def test_a_create_answered_5xx_says_the_person_may_exist(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    merge, sources = undoer.merged(1, 0)
    answer_500(monkeypatch, "create_person", answering(True), apply=apply)
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    error = entry(document["failed"], "id", sources[0])["error"]
    assert error.startswith("unverified: ")
    assert "may have been created in Immich" in error
    assert undoer.client.get(f"/api/merge/{merge['run_id']}").json()["unfinished_undo_id"] == document["journal_id"]


@pytest.mark.parametrize("apply", [True, False])
def test_a_holding_create_answered_5xx_says_it_may_exist(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    merge, _ = undoer.merged(1, 2)

    def holding_fields(fields: dict[str, Any]) -> bool:
        return fields.get("name") == HOLDING_NAME

    answer_500(monkeypatch, "create_person", holding_fields, apply=apply)
    document = undoer.undo(merge)
    assert document["outcome"] == "failed"
    error = entry(document["failed"], "id", "holding")["error"]
    assert error.startswith("unverified: ")
    assert "may have been created in Immich" in error


def test_a_refused_create_does_not_say_the_person_may_exist(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    undoer.stub.person_fail_methods = {"POST"}
    error = entry(undoer.undo(merge)["failed"], "id", sources[0])["error"]
    assert "HTTP 400" in error
    assert "unverified" not in error
    assert "may have been created" not in error


@pytest.mark.parametrize("apply", [True, False])
def test_a_feature_face_write_answered_5xx_is_decided_by_the_re_read(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    merge, sources = undoer.merged(1, 0)

    def drop_cover(request: httpx.Request, _response: httpx.Response) -> None:
        """Take away the cover the first face moved gives a person, so only the write can set the recorded one."""
        if request.method == "PUT" and request.url.path.startswith("/api/faces/"):
            undoer.library.people[request.url.path.rsplit("/", 1)[1]].feature_face_id = None

    undoer.stub.after = drop_cover

    def cover_write(person: str, fields: dict[str, Any]) -> bool:
        return person != undoer.anchor and "featureFaceAssetId" in fields

    answer_500(monkeypatch, "update_person", cover_write, apply=apply)
    document = undoer.undo(merge)
    restored = entry(document["restored"], "old_id", sources[0])
    if apply:
        assert document["outcome"] == "completed"
        assert restored["feature_face"] == "restored"
        assert document["failed"] == []
    else:
        assert document["outcome"] == "partial"
        assert restored["feature_face"] == "failed"
        assert entry(document["failed"], "kind", "feature_face")["error"] == (
            "unverified: Immich answered HTTP 500: the feature face is not the recorded one"
        )


@pytest.mark.parametrize("apply", [True, False])
def test_an_empty_person_delete_answered_5xx_is_decided_by_the_re_read(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    other = other_person(undoer, *sources)

    def shuffle(request: httpx.Request, _response: httpx.Response) -> None:
        if (request.method, request.url.path) == ("POST", "/api/people"):
            for face in undoer.faces[sources[0]]:
                library.face_person[face] = other

    undoer.stub.after = shuffle
    answer_500(monkeypatch, "delete_person", answering(True), apply=apply)
    document = undoer.undo(merge)
    failed = [item for item in document["failed"] if item["kind"] == "person"]
    if apply:
        assert failed == []
        assert entry(document["skipped"], "id", sources[0])["removed_id"] not in library.people
        assert document["restored"] == []
    else:
        assert [item["id"] in library.people for item in failed] == [True]
        assert failed[0]["error"].startswith("The person was created empty and not removed: unverified: ")
        assert [item["new_id"] for item in document["restored"]] == [failed[0]["id"]]


@pytest.mark.parametrize("apply", [True, False])
def test_a_holding_delete_answered_5xx_is_decided_by_the_re_read(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    merge, _ = undoer.merged(1, 2)
    answer_500(monkeypatch, "delete_person", answering(True), apply=apply)
    document = undoer.undo(merge)
    holding = document["holding"]
    assert holding["deleted"] is apply
    if apply:
        assert document["outcome"] == "completed"
        assert document["failed"] == []
        assert document["done"]["loose_faces_released"] == 2
    else:
        assert document["outcome"] == "partial"
        assert document["done"]["loose_faces_released"] == 0
        assert entry(document["failed"], "id", holding["id"])["error"] == (
            "unverified: Immich answered HTTP 500: the holding person still exists"
        )


Match = Callable[[httpx.Request], bool]


def creates_person(request: httpx.Request) -> bool:
    return (request.method, request.url.path) == ("POST", "/api/people")


def moves_face(request: httpx.Request) -> bool:
    return request.method == "PUT"


def deletes_person(request: httpx.Request) -> bool:
    return request.method == "DELETE"


def nth(match: Match, count: int) -> Match:
    """A match that is true only for the `count`th request `match` accepts."""
    seen: list[None] = []

    def counted(request: httpx.Request) -> bool:
        if not match(request):
            return False
        seen.append(None)
        return len(seen) == count

    return counted


def stopped(undoer: Undoer, merge: Doc, match: Match) -> Doc:
    """An undo that is asked to stop while the matching request is on its way."""
    gate, reached = threading.Event(), threading.Event()

    def hold(request: httpx.Request) -> None:
        if match(request):
            reached.set()
            assert gate.wait(20)

    undoer.stub.before = hold
    run_id = undoer.post_undo(merge).json()["run_id"]
    assert reached.wait(20)
    undoer.client.post(f"/api/merge/{run_id}/stop", json={})
    gate.set()
    document = wait_done(undoer.client, run_id)
    undoer.stub.before = None
    assert document["outcome"] == "stopped"
    return document


def killed(
    undoer: Undoer, merge: Doc, match: Match, *, landed: bool, after: Callable[[httpx.Request], None] | None = None
) -> Doc:
    """An undo whose process ends at the matching request, before or after Immich applied it, and the app restarted.

    The run's thread ends with no outcome journaled, as it does when the process dies.
    `after` sees each request Immich answered before that.
    """

    def die(request: httpx.Request) -> None:
        if match(request):
            raise SystemExit

    def answered(request: httpx.Request, _response: httpx.Response) -> None:
        if after is not None:
            after(request)
        if landed:
            die(request)

    undoer.stub.before = None if landed else die
    undoer.stub.after = answered
    run_id = undoer.post_undo(merge).json()["run_id"]
    deadline = time.monotonic() + 20
    while any(thread.name == f"{MERGE_UNDO_KIND}-{run_id}" for thread in threading.enumerate()):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    undoer.stub.before = undoer.stub.after = None
    undoer.client, undoer.workbench = make_app(undoer.tmp_path, undoer.stub)
    document: Doc = undoer.client.get(f"/api/merge/{run_id}").json()
    assert document["outcome"] == "interrupted"
    return document


def undo_marks(undoer: Undoer, merge: Doc) -> tuple[int | None, int | None]:
    document = undoer.client.get(f"/api/merge/{merge['run_id']}").json()
    return document["undo_run_id"], document["unfinished_undo_id"]


def assert_as_before(undoer: Undoer, document: Doc, sources: list[str], *earlier: Doc) -> None:
    """Each source has one recreated person across the runs, holding exactly its faces, and the anchor only its own."""
    new_ids = {item["old_id"]: item["new_id"] for run in (*earlier, document) for item in run["restored"]}
    pairs = {(item["old_id"], item["new_id"]) for run in (*earlier, document) for item in run["restored"]}
    assert set(new_ids) == set(sources) and len(pairs) == len(sources)
    for source in sources:
        assert set(undoer.faces_of(new_ids[source])) == set(undoer.faces[source])
    assert set(undoer.faces_of(undoer.anchor)) == set(undoer.faces[undoer.anchor])
    assert set(undoer.library.people) == set(undoer.people) - set(sources) | set(new_ids.values())


@pytest.fixture
def single(monkeypatch: pytest.MonkeyPatch) -> None:
    """Send faces one to a group, so a run can end between two faces of one person."""
    monkeypatch.setattr("immich_merge.undo.FACE_GROUP", 1)


def test_a_stopped_undo_is_resumed_for_the_people_it_never_reached(undoer: Undoer) -> None:
    merge, sources = undoer.merged(2, 2)
    first = stopped(undoer, merge, creates_person)
    assert undo_marks(undoer, merge) == (None, first["journal_id"])
    assert [item["unfinished_undo_id"] for item in undoer.client.get("/api/merges").json()] == [first["journal_id"]]
    undoer.stub.requests.clear()
    document = undoer.undo(merge)
    assert (document["outcome"], document["resumes"]) == ("completed", [first["journal_id"]])
    assert [item["old_id"] for item in document["restored"]] == [sources[1]]
    assert {(item["id"], item["reason"]) for item in document["skipped"]} == {(sources[0], "already_restored")}
    assert json.loads(undoer.created()[-1].content).get("name") == HOLDING_NAME
    assert len(undoer.created()) == 2
    assert_as_before(undoer, document, sources, first)
    assert all(undoer.library.face_person[face] is None for face in undoer.loose[:2])
    assert undo_marks(undoer, merge) == (document["journal_id"], None)
    refused = undoer.post_undo(merge)
    assert refused.status_code == 409 and str(document["journal_id"]) in refused.json()["detail"]


@pytest.mark.usefixtures("single")
def test_a_person_stopped_partway_takes_the_rest_of_its_faces(undoer: Undoer) -> None:
    library = undoer.library
    source = undoer.rich_sources(1)[0]
    recorded = undoer.faces[source][-1]
    library.people[source].feature_face_id = recorded
    merge = undoer.run([source])
    first = stopped(undoer, merge, moves_face)
    new_id = first["restored"][0]["new_id"]
    assert (first["restored"][0]["faces_restored"], first["restored"][0]["feature_face"]) == (1, "pending")
    undoer.stub.requests.clear()
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert not undoer.created()
    restored = document["restored"][0]
    assert (restored["new_id"], restored["resumed"], restored["feature_face"]) == (new_id, True, "restored")
    assert library.people[new_id].feature_face_id == recorded
    assert_as_before(undoer, document, [source], first)


@pytest.mark.usefixtures("single")
def test_partial_undos_accumulate_over_stops_and_a_restart(undoer: Undoer) -> None:
    merge, sources = undoer.merged(3, 2)
    runs = [stopped(undoer, merge, moves_face)]
    runs.append(stopped(undoer, merge, creates_person))
    runs.append(killed(undoer, merge, nth(moves_face, 2), landed=True))
    assert undo_marks(undoer, merge) == (None, runs[-1]["journal_id"])
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert document["resumes"] == [run["journal_id"] for run in runs]
    assert_as_before(undoer, document, sources, *runs)
    assert all(undoer.library.face_person[face] is None for face in undoer.loose[:2])
    assert undo_marks(undoer, merge) == (document["journal_id"], None)


@pytest.mark.parametrize("name", ["Lost Name", None])
def test_a_create_that_landed_unanswered_is_found_and_reused(undoer: Undoer, name: str | None) -> None:
    library = undoer.library
    source = undoer.rich_sources(1)[0]
    person = library.people[source]
    person.name, person.birth_date, person.color = name, "1990-01-02", "#112233"
    library.people[undoer.anchor].name = "Own Name"
    merge = undoer.run([source])
    first = killed(undoer, merge, creates_person, landed=True)
    assert first["restored"] == [] and first["in_flight"][0]["action"] == "create"
    before = set(library.people)
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert set(library.people) == before
    assert document["restored"][0]["resumed"] is True
    assert_as_before(undoer, document, [source])


@pytest.mark.parametrize("name", ["Lost Name", None])
def test_a_create_that_never_landed_is_made_again(undoer: Undoer, name: str | None) -> None:
    library = undoer.library
    source = undoer.rich_sources(1)[0]
    library.people[source].name = name
    merge = undoer.run([source])
    first = killed(undoer, merge, creates_person, landed=False)
    assert undo_marks(undoer, merge) == (None, first["journal_id"])
    other = other_person(undoer, source)
    moved = undoer.faces[other][0]
    made = ImmichClient("http://immich.example.invalid", "user-key", transport=undoer.stub.transport())
    stranger = made.create_person({})
    made.reassign_face(stranger, moved)
    made.close()
    undoer.stub.requests.clear()
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert len(undoer.created()) == 1
    assert document["restored"][0]["new_id"] != stranger
    assert set(undoer.faces_of(document["restored"][0]["new_id"])) == set(undoer.faces[source])


def twin(undoer: Undoer, person_id: str) -> str:
    """Another person of the stub made now, with every field of the given one and no face."""
    person = undoer.library.people[person_id]
    client = ImmichClient("http://immich.example.invalid", "user-key", transport=undoer.stub.transport())
    fields = {"name": person.name or "", "isHidden": person.is_hidden, "isFavorite": person.is_favorite}
    new_id = client.create_person({**fields, "birthDate": person.birth_date, "color": person.color})
    client.close()
    return new_id


@pytest.mark.parametrize("name", ["Lost Name", None])
def test_a_lost_create_with_two_matches_is_refused_until_one_is_left(undoer: Undoer, name: str | None) -> None:
    library = undoer.library
    source = undoer.rich_sources(1)[0]
    library.people[source].name = name
    merge = undoer.run([source])
    known = set(library.people)
    first = killed(undoer, merge, creates_person, landed=True)
    landed = (set(library.people) - known).pop()
    other = twin(undoer, landed)
    refused = undoer.post_undo(merge)
    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert f"Undo run {first['journal_id']}" in detail and landed in detail and other in detail
    assert "delete it, then resume the undo" in detail
    assert len(undoer.rows()) == 2
    del library.people[other]
    document = undoer.undo(merge)
    assert document["restored"][0]["new_id"] == landed
    assert_as_before(undoer, document, [source])


def alike(undoer: Undoer, name: str | None) -> list[str]:
    """Two sources whose fields are equal, so that an undo recreates them by equal creates."""
    sources = undoer.rich_sources(2)
    for source in sources:
        person = undoer.library.people[source]
        person.name, person.birth_date, person.color = name, None, None
        person.is_hidden = person.is_favorite = False
    undoer.library.people[undoer.anchor].name = "Own Name"
    return sources


@pytest.mark.parametrize("name", ["Same Name", None])
@pytest.mark.parametrize(("landed", "newest_first"), [(False, False), (True, False), (True, True)])
def test_two_lost_creates_with_equal_fields_never_share_one_person(
    undoer: Undoer, name: str | None, landed: bool, newest_first: bool
) -> None:
    library = undoer.library
    sources = alike(undoer, name)
    merge = undoer.run(sources)
    known = set(library.people)
    killed(undoer, merge, creates_person, landed=landed)
    away = other_person(undoer, *sources)
    for face in undoer.faces[sources[0]]:
        library.face_person[face] = away
    second = killed(undoer, merge, creates_person, landed=True)
    assert second["in_flight"][0]["id"] == sources[1]
    made = set(library.people) - known
    assert len(made) == (2 if landed else 1)
    if newest_first:
        oldest = next(person for person in library.people if person in made)
        library.people[oldest] = library.people.pop(oldest)
    for face in undoer.faces[sources[0]]:
        library.face_person[face] = undoer.anchor
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert made <= {item["new_id"] for item in document["restored"]}
    assert_as_before(undoer, document, sources)


@pytest.mark.parametrize("name", ["Same Name", None])
def test_a_person_another_merges_undo_made_is_not_taken_for_a_lost_create(undoer: Undoer, name: str | None) -> None:
    library = undoer.library
    first, second = alike(undoer, name)
    merge, other = undoer.run([first]), undoer.run([second])
    killed(undoer, merge, creates_person, landed=False)
    begun = killed(undoer, other, moves_face, landed=False)
    theirs = begun["restored"][0]["new_id"]
    assert undoer.faces_of(theirs) == []
    document = undoer.undo(merge)
    new_id = document["restored"][0]["new_id"]
    assert new_id != theirs and set(undoer.faces_of(new_id)) == set(undoer.faces[first])
    resumed = undoer.undo(other)
    assert resumed["restored"][0]["new_id"] == theirs
    assert set(undoer.faces_of(theirs)) == set(undoer.faces[second])
    assert set(library.people) == set(undoer.people) - {first, second} | {new_id, theirs}


@pytest.mark.parametrize("name", ["Same Name", None])
@pytest.mark.parametrize("begun", [True, False])
@pytest.mark.parametrize("landed", [True, False])
def test_a_person_a_later_merge_emptied_is_not_taken_for_a_lost_create(
    undoer: Undoer, name: str | None, begun: bool, landed: bool
) -> None:
    """Two people of one name may be left, and no face goes to somebody else."""
    first, second = alike(undoer, name)
    merge = undoer.run([first])
    known = set(undoer.library.people)
    killed(undoer, merge, creates_person, landed=landed)
    fits = made_since(undoer, known)[0] if landed else twin(undoer, second)
    face = undoer.faces[second][0]
    put(undoer, face, fits)
    undoer.faces[fits] = [face]
    later = moved_not_deleted(undoer, [fits], fits)
    if begun:
        killed(undoer, later, moves_face, landed=False)
    document = undoer.undo(merge)
    new_id = document["restored"][0]["new_id"]
    assert new_id != fits and set(undoer.faces_of(new_id)) == set(undoer.faces[first])
    assert undoer.undo(later)["outcome"] == "completed"
    assert undoer.faces_of(fits) == [face]


def test_a_lost_create_that_a_later_merge_listed_is_refused_while_it_holds_a_face_put_there_by_hand(
    undoer: Undoer,
) -> None:
    merge, [source] = undoer.merged(1, 0)
    known = set(undoer.library.people)
    killed(undoer, merge, creates_person, landed=True)
    [landed] = made_since(undoer, known)
    put(undoer, undoer.faces[source][0], landed)
    refused_merge(undoer, [landed], landed)
    refused = undoer.post_undo(merge)
    assert refused.status_code == 409 and landed in refused.json()["detail"]
    assert made_since(undoer, known) == [landed]


def test_a_lost_create_that_a_later_merge_listed_empty_is_still_taken(undoer: Undoer) -> None:
    merge, [source] = undoer.merged(1, 0)
    known = set(undoer.library.people)
    killed(undoer, merge, creates_person, landed=True)
    [landed] = made_since(undoer, known)
    refused_merge(undoer, [landed], landed)
    assert undoer.undo(merge)["outcome"] == "completed"
    assert made_since(undoer, known) == [landed]
    assert set(undoer.faces_of(landed)) == set(undoer.faces[source])


def test_the_undos_of_later_merges_are_read_from_the_journal_once(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = undoer.rich_sources(3)
    merge, *others = [undoer.run([source]) for source in sources]
    undoer.undo(others[0])
    opened: list[Path] = []
    real = state.open_state

    def counted(config_dir: Path) -> sqlite3.Connection:
        opened.append(config_dir)
        return real(config_dir)

    monkeypatch.setattr(state, "open_state", counted)
    later = state.later_merges(user_state(undoer.tmp_path / "cfg"), merge["journal_id"], undoer.anchor)
    assert [(item.undone, item.returned) for item in later] == [(True, frozenset({sources[1]})), (False, frozenset())]
    assert len(opened) == 2


def test_a_lost_create_that_immich_cleaned_up_is_made_again(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    known = set(library.people)
    killed(undoer, merge, creates_person, landed=True)
    del library.people[(set(library.people) - known).pop()]
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert document["restored"][0]["resumed"] is False
    assert_as_before(undoer, document, sources)


@pytest.mark.parametrize("late", [False, True])
def test_a_recreated_person_immich_cleaned_up_before_a_face_reached_it_is_made_again(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    merge, sources = undoer.merged(1, 0)
    first = killed(undoer, merge, moves_face, landed=False)
    empty = first["restored"][0]["new_id"]
    assert undoer.faces_of(empty) == []
    original = UndoRun._restore_person  # pyright: ignore[reportPrivateUsage]

    def clean_first(self: UndoRun, person: PersonPlan) -> None:
        undoer.library.people.pop(empty, None)
        original(self, person)

    if late:
        monkeypatch.setattr(UndoRun, "_restore_person", clean_first)
    else:
        del undoer.library.people[empty]
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert document["restored"][0]["new_id"] != empty and document["restored"][0]["resumed"] is False
    assert document["faces_resent"] == len(undoer.faces[sources[0]])
    assert_as_before(undoer, document, sources)


@pytest.mark.parametrize("late", [False, True])
def test_an_empty_holding_person_immich_cleaned_up_does_not_stop_the_resume(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    merge = undoer.run([], undoer.loose[:2])
    killed(undoer, merge, moves_face, landed=False)
    left = holding_id(undoer)
    original = UndoRun._release_loose  # pyright: ignore[reportPrivateUsage]

    def clean_first(self: UndoRun) -> None:
        undoer.library.people.pop(left, None)
        original(self)

    if late:
        monkeypatch.setattr(UndoRun, "_release_loose", clean_first)
    else:
        del undoer.library.people[left]
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert document["holding"]["id"] != left and document["holding"]["deleted"] is True
    assert document["done"]["loose_faces_released"] == 2
    assert all(undoer.library.face_person[face] is None for face in undoer.loose[:2])
    assert set(undoer.library.people) == set(undoer.people)


def test_a_lost_create_whose_person_took_faces_by_hand_is_refused_until_they_are_back(undoer: Undoer) -> None:
    library = undoer.library
    source = undoer.rich_sources(1)[0]
    library.people[source].name = "Lost Name"
    merge = undoer.run([source])
    known = set(library.people)
    killed(undoer, merge, creates_person, landed=True)
    landed = (set(library.people) - known).pop()
    face = undoer.faces[source][0]
    library.face_person[face] = landed
    refused = undoer.post_undo(merge)
    assert refused.status_code == 409
    assert landed in refused.json()["detail"] and "move those faces back" in refused.json()["detail"]
    library.face_person[face] = undoer.anchor
    document = undoer.undo(merge)
    assert document["restored"][0]["new_id"] == landed
    assert_as_before(undoer, document, [source])


def test_a_new_person_that_differs_in_a_field_is_not_taken_for_a_lost_create(undoer: Undoer) -> None:
    library = undoer.library
    source = undoer.rich_sources(1)[0]
    library.people[source].name = "Lost Name"
    merge = undoer.run([source])
    known = set(library.people)
    killed(undoer, merge, creates_person, landed=True)
    landed = (set(library.people) - known).pop()
    library.people[landed].is_favorite = not library.people[landed].is_favorite
    document = undoer.undo(merge)
    assert document["restored"][0]["new_id"] != landed
    assert undoer.faces_of(landed) == []


@pytest.mark.usefixtures("single")
def test_a_recreated_person_renamed_meanwhile_keeps_its_name_and_takes_the_rest(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    first = stopped(undoer, merge, moves_face)
    new_id = first["restored"][0]["new_id"]
    undoer.library.people[new_id].name = "Renamed Since"
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert document["restored"][0]["name"] == "Renamed Since"
    assert undoer.library.people[new_id].name == "Renamed Since"
    assert_as_before(undoer, document, sources, first)


@pytest.mark.usefixtures("single")
def test_a_recreated_person_deleted_meanwhile_is_reported_and_not_made_again(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(2, 0)
    first = stopped(undoer, merge, moves_face)
    new_id = first["restored"][0]["new_id"]
    moved = undoer.faces_of(new_id)
    del library.people[new_id]
    for face in moved:
        library.face_person[face] = None
    document = undoer.undo(merge)
    assert document["outcome"] == "partial"
    assert [item["old_id"] for item in document["restored"]] == [sources[1]]
    reasons = {item["id"]: item["reason"] for item in document["skipped"]}
    assert reasons[sources[0]] == "restored_person_gone"
    left = set(undoer.faces[sources[0]]) - set(moved)
    assert {reasons[face] for face in left} == {"restored_person_gone"}
    assert {reasons[face] for face in moved} == {"moved_since"}
    assert set(undoer.faces_of(undoer.anchor)) == set(undoer.faces[undoer.anchor]) | left
    assert undo_marks(undoer, merge) == (document["journal_id"], None)


@pytest.mark.usefixtures("single")
def test_a_resume_leaves_a_merge_made_after_the_stop_alone(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    first = stopped(undoer, merge, moves_face)
    again = undoer.run([first["restored"][0]["new_id"]])
    assert again["outcome"] == "completed"
    held = set(undoer.faces_of(undoer.anchor))
    document = undoer.undo(merge)
    assert document["restored"] == [] and set(undoer.faces_of(undoer.anchor)) == held
    reasons = {item["id"]: item["reason"] for item in document["skipped"]}
    assert reasons[sources[0]] == "restored_person_gone"
    assert reasons[first["restored"][0]["face_ids"][0]] == "moved_since"


def test_an_undo_leaves_a_face_a_later_merge_put_on_the_anchor(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    face = undoer.faces[sources[0]][0]
    other = other_person(undoer, *sources)
    undoer.library.face_person[face] = other
    assert undoer.run([other])["outcome"] == "completed"
    assert undoer.library.face_person[face] == undoer.anchor
    document = undoer.undo(merge)
    assert undoer.library.face_person[face] == undoer.anchor
    assert {"id": face, "kind": "face", "person_id": sources[0], "reason": "moved_since"} in document["skipped"]
    assert set(document["restored"][0]["face_ids"]) == set(undoer.faces[sources[0]]) - {face}


def test_an_undo_leaves_a_loose_face_a_later_merge_assigned(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 1)
    face = undoer.loose[0]
    undoer.library.face_person[face] = None
    assert undoer.run([], [face])["outcome"] == "completed"
    document = undoer.undo(merge)
    assert undoer.library.face_person[face] == undoer.anchor
    assert {"id": face, "kind": "face", "person_id": None, "reason": "moved_since"} in document["skipped"]


@pytest.mark.usefixtures("single")
def test_a_restored_face_put_back_on_the_anchor_by_hand_stays_there(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    first = stopped(undoer, merge, moves_face)
    face = first["restored"][0]["face_ids"][0]
    undoer.library.face_person[face] = undoer.anchor
    document = undoer.undo(merge)
    assert undoer.library.face_person[face] == undoer.anchor
    assert {"id": face, "kind": "face", "person_id": sources[0], "reason": "moved_since"} in document["skipped"]
    assert document["done"]["faces_restored"] == len(undoer.faces[sources[0]]) - 1


def test_faces_in_flight_at_a_restart_are_sent_again_and_counted(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    first = killed(undoer, merge, nth(moves_face, 2), landed=False)
    faces = undoer.faces[sources[0]]
    assert [item["id"] for item in first["in_flight"]] == faces
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert document["faces_resent"] == len(faces) - 1
    assert undoer.client.get(f"/api/merge/{document['run_id']}").json()["faces_resent"] == len(faces) - 1
    assert_as_before(undoer, document, sources, first)


def test_a_face_in_flight_that_must_have_landed_is_not_sent_again(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    killed(undoer, merge, nth(moves_face, 2), landed=True)
    back, *rest = undoer.faces[sources[0]]
    undoer.library.face_person[back] = undoer.anchor
    skipped = {"id": back, "kind": "face", "person_id": sources[0], "reason": "maybe_returned"}
    document = undoer.undo(merge)
    assert document["faces_resent"] == len(rest) - 1
    for run in (document, undoer.undo(merge)):
        assert skipped in run["skipped"]
    assert undoer.library.face_person[back] == undoer.anchor
    assert undo_marks(undoer, merge)[0] is None


def test_the_anchor_step_a_restart_cut_off_runs_on_the_resume(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(2)
    anchor = library.people[undoer.anchor]
    anchor.name = anchor.birth_date = None
    library.people[sources[0]].name, library.people[sources[0]].birth_date = "Copied Name", "1988-08-08"
    merge = undoer.run(sources)
    first = killed(undoer, merge, nth(creates_person, 2), landed=False)
    assert first["anchor"]["name"] == "pending" and anchor.name == "Copied Name"
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert (anchor.name, anchor.birth_date) == (None, None)
    assert (document["anchor"]["name"], document["anchor"]["birth_date"]) == ("restored", "restored")
    assert_as_before(undoer, document, sources, first)


@pytest.mark.parametrize("picked", [False, True])
def test_a_cover_an_earlier_undo_moved_away_is_put_back_unless_the_user_picked_one(
    undoer: Undoer, picked: bool
) -> None:
    library = undoer.library
    merge, sources = undoer.merged(2, 0)
    anchor = library.people[undoer.anchor]
    own = undoer.faces[undoer.anchor]
    recorded = anchor.feature_face_id
    moved = undoer.faces[sources[0]][0]
    anchor.feature_face_id = moved
    replacement = next(face for face in own if face != recorded)

    def replace_cover(request: httpx.Request) -> None:
        if moves_face(request) and anchor.feature_face_id != moved:
            anchor.feature_face_id = replacement

    first = killed(undoer, merge, nth(creates_person, 2), landed=False, after=replace_cover)
    assert first["anchor"]["feature_face"] == "pending"
    assert anchor.feature_face_id == replacement
    mine = next(face for face in own if face not in (recorded, replacement))
    if picked:
        anchor.feature_face_id = mine
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert anchor.feature_face_id == (mine if picked else recorded)
    assert document["anchor"]["feature_face"] == ("changed_since" if picked else "restored")


@pytest.mark.parametrize("lucky", [False, True])
def test_a_cover_moved_by_a_group_a_restart_cut_off_is_left_and_reported_as_maybe_moved(
    undoer: Undoer, lucky: bool
) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    anchor = library.people[undoer.anchor]
    own = undoer.faces[undoer.anchor]
    recorded = anchor.feature_face_id
    moved = anchor.feature_face_id = undoer.faces[sources[0]][0]
    replacement = recorded if lucky else next(face for face in own if face != recorded)

    def replace_cover(request: httpx.Request) -> None:
        if moves_face(request) and anchor.feature_face_id != moved:
            anchor.feature_face_id = replacement

    first = killed(undoer, merge, nth(moves_face, 2), landed=True, after=replace_cover)
    assert first["anchor"]["feature_face"] == "pending"
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert anchor.feature_face_id == replacement
    assert document["anchor"]["feature_face"] == ("unchanged" if lucky else "maybe_moved")


@pytest.mark.usefixtures("single")
def test_a_cover_the_user_picked_on_a_recreated_person_is_kept(undoer: Undoer) -> None:
    library = undoer.library
    source = next(person for person in undoer.sources if len(undoer.faces[person]) >= 3)
    library.people[source].feature_face_id = undoer.faces[source][-1]
    merge = undoer.run([source])
    first = stopped(undoer, merge, nth(moves_face, 2))
    new_id = first["restored"][0]["new_id"]
    shown = library.people[new_id].feature_face_id
    picked = next(face for face in undoer.faces_of(new_id) if face != shown)
    library.people[new_id].feature_face_id = picked
    document = undoer.undo(merge)
    assert library.people[new_id].feature_face_id == picked
    assert document["restored"][0]["feature_face"] == "changed_since"
    assert document["outcome"] == "completed"


@pytest.mark.usefixtures("single")
def test_a_cover_the_user_picked_is_kept_over_a_second_stop(undoer: Undoer) -> None:
    library = undoer.library
    source = next(person for person in undoer.sources if len(undoer.faces[person]) >= 4)
    library.people[source].feature_face_id = undoer.faces[source][-1]
    merge = undoer.run([source])
    first = stopped(undoer, merge, nth(moves_face, 2))
    new_id = first["restored"][0]["new_id"]
    picked = next(face for face in undoer.faces_of(new_id) if face != library.people[new_id].feature_face_id)
    library.people[new_id].feature_face_id = picked
    second = stopped(undoer, merge, moves_face)
    assert second["restored"][0]["feature_face"] == "changed_since"
    document = undoer.undo(merge)
    assert library.people[new_id].feature_face_id == picked
    assert document["outcome"] == "completed"
    assert_as_before(undoer, document, [source], first, second)


def test_a_cover_that_a_restart_cut_off_is_set_though_no_face_is_left_to_move(undoer: Undoer) -> None:
    library = undoer.library
    source = undoer.rich_sources(1)[0]
    recorded = undoer.faces[source][-1]
    library.people[source].feature_face_id = recorded
    merge = undoer.run([source])
    first = killed(undoer, merge, lambda request: request.method == "PATCH", landed=False)
    new_id = first["restored"][0]["new_id"]
    assert library.people[new_id].feature_face_id != recorded
    undoer.stub.requests.clear()
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert library.people[new_id].feature_face_id == recorded
    assert not undoer.created() and not undoer.writes_of("PUT")
    assert_as_before(undoer, document, [source], first)


@pytest.mark.usefixtures("single")
def test_a_name_put_back_after_an_undo_cleared_it_is_kept_by_the_resume(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(2)
    anchor = library.people[undoer.anchor]
    anchor.name = None
    library.people[sources[0]].name = "Copied Name"
    merge = undoer.run(sources)
    first = stopped(undoer, merge, moves_face)
    assert first["anchor"]["name"] == "restored" and anchor.name is None
    anchor.name = "Copied Name"
    document = undoer.undo(merge)
    assert anchor.name == "Copied Name"
    assert document["anchor"]["name"] == "changed_since"


def test_a_hide_the_user_set_again_after_an_undo_is_kept_by_the_resume(undoer: Undoer) -> None:
    library = undoer.library
    sources = undoer.rich_sources(2)
    body = {"anchor_id": undoer.anchor, "person_ids": sources, "face_ids": [], "hide": True}
    merge = wait_done(undoer.client, undoer.client.post("/api/merge", json=body).json()["run_id"])
    first = stopped(undoer, merge, creates_person)
    assert first["anchor"]["hidden"] == "restored"
    library.people[undoer.anchor].is_hidden = True
    document = undoer.undo(merge)
    assert library.people[undoer.anchor].is_hidden is True
    assert document["anchor"]["hidden"] == "unchanged"


def run_with(undoer: Undoer, people: list[str], **update: Any) -> Doc:
    """A merge that also names or hides the anchor."""
    body = {"anchor_id": undoer.anchor, "person_ids": people, "face_ids": [], **update}
    response = undoer.client.post("/api/merge", json=body)
    assert response.status_code == 202, response.text
    return wait_done(undoer.client, response.json()["run_id"])


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("field", ["hidden", "set_name", "copied"])
def test_an_undo_leaves_an_anchor_field_a_later_merge_set_after_the_user_cleared_it(
    undoer: Undoer, field: str, resumed: bool
) -> None:
    library = undoer.library
    first, second = undoer.rich_sources(2)
    anchor = library.people[undoer.anchor]
    anchor.name, anchor.birth_date, anchor.is_hidden = None, None, False
    copied = field == "copied"
    for source in (first, second):
        library.people[source].name = "Same Name" if copied else None
        library.people[source].birth_date = "1990-01-02" if copied else None
    updates: dict[str, dict[str, Any]] = {"hidden": {"hide": True}, "set_name": {"name": "Same Name"}, "copied": {}}
    update = updates[field]

    def fields() -> tuple[str | None, str | None, bool]:
        return anchor.name, anchor.birth_date, anchor.is_hidden

    merge = run_with(undoer, [first], **update)
    held = fields()
    assert held != (None, None, False)
    if resumed:
        assert killed(undoer, merge, moves_face, landed=False)["anchor"]["name"] == "pending"
    anchor.name, anchor.birth_date, anchor.is_hidden = None, None, False
    later = run_with(undoer, [second], **update)
    assert fields() == held
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert fields() == held
    status = document["anchor"]
    expected = {
        "hidden": ("unchanged", "unchanged", "later_merge"),
        "set_name": ("changed_since", "unchanged", "unchanged"),
        "copied": ("changed_since", "changed_since", "unchanged"),
    }[field]
    assert (status["name"], status["birth_date"], status["hidden"]) == expected
    undoer.undo(later)
    assert fields() == (None, None, False)


@pytest.mark.parametrize("newest_first", [False, True])
def test_a_hide_two_merges_asked_for_is_undone_only_once_the_later_merge_is(undoer: Undoer, newest_first: bool) -> None:
    anchor = undoer.library.people[undoer.anchor]
    anchor.is_hidden = False
    first, second = undoer.rich_sources(2)
    merge, later = run_with(undoer, [first], hide=True), run_with(undoer, [second], hide=True)
    assert later["anchor_update"]["dropped"] == [{"field": "hide", "reason": "already_hidden"}]
    if newest_first:
        assert undoer.undo(later)["anchor"]["hidden"] == "unchanged"
        assert anchor.is_hidden is True
    document = undoer.undo(merge)
    assert document["anchor"]["hidden"] == ("restored" if newest_first else "later_merge")
    assert anchor.is_hidden is not newest_first


def test_a_later_merge_that_did_not_ask_to_hide_does_not_keep_the_anchor_hidden(undoer: Undoer) -> None:
    anchor = undoer.library.people[undoer.anchor]
    anchor.is_hidden = False
    first, second = undoer.rich_sources(2)
    merge = run_with(undoer, [first], hide=True)
    run_with(undoer, [second])
    assert undoer.undo(merge)["anchor"]["hidden"] == "restored"
    assert anchor.is_hidden is False


def test_a_later_merge_into_another_person_settles_none_of_the_anchors_fields(undoer: Undoer) -> None:
    library = undoer.library
    first, second, other = undoer.rich_sources(3)
    anchor = library.people[undoer.anchor]
    anchor.name, anchor.is_hidden = None, False
    library.people[first].name = "Copied Name"
    library.people[second].name, library.people[second].is_hidden = None, False

    def fields() -> tuple[str | None, bool]:
        return anchor.name, anchor.is_hidden

    merge = run_with(undoer, [first], hide=True)
    assert fields() == ("Copied Name", True)
    body = {"anchor_id": second, "person_ids": [other], "face_ids": [], "hide": True}
    response = undoer.client.post("/api/merge", json=body)
    assert wait_done(undoer.client, response.json()["run_id"])["outcome"] == "completed"
    document = undoer.undo(merge)
    assert (document["anchor"]["name"], document["anchor"]["hidden"]) == ("restored", "restored")
    assert (anchor.name, anchor.is_hidden) == (None, False)


def test_a_refused_anchor_clear_leaves_the_undo_to_resume(undoer: Undoer) -> None:
    library = undoer.library
    source = undoer.rich_sources(1)[0]
    anchor = library.people[undoer.anchor]
    anchor.name = None
    library.people[source].name = "Copied Name"
    library.people[source].feature_face_id = None
    merge = undoer.run([source])
    undoer.stub.person_fail_methods = {"PATCH"}
    first = undoer.undo(merge)
    assert (first["outcome"], first["anchor"]["name"]) == ("partial", "failed")
    assert undo_marks(undoer, merge) == (None, first["journal_id"])
    undoer.stub.person_fail_methods = set()
    document = undoer.undo(merge)
    assert (document["outcome"], document["anchor"]["name"]) == ("completed", "restored")
    assert anchor.name is None
    assert undo_marks(undoer, merge) == (document["journal_id"], None)


def test_a_holding_person_that_was_not_deleted_is_deleted_by_the_resume(undoer: Undoer) -> None:
    merge, _ = undoer.merged(1, 2)
    undoer.stub.person_fail_methods = {"DELETE"}
    first = undoer.undo(merge)
    assert first["outcome"] == "partial"
    assert undo_marks(undoer, merge) == (None, first["journal_id"])
    undoer.stub.person_fail_methods = set()
    undoer.stub.requests.clear()
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert not undoer.created()
    assert (document["holding"]["id"], document["holding"]["deleted"]) == (first["holding"]["id"], True)
    assert document["done"]["loose_faces_released"] == 2
    assert first["holding"]["id"] not in undoer.library.people
    assert all(undoer.library.face_person[face] is None for face in undoer.loose[:2])
    assert undo_marks(undoer, merge) == (document["journal_id"], None)


def test_a_holding_person_left_by_a_restart_takes_the_rest_of_the_loose_faces(undoer: Undoer) -> None:
    merge = undoer.run([], undoer.loose[:3])
    first = killed(undoer, merge, nth(moves_face, 2), landed=False)
    left = holding_id(undoer)
    assert first["holding"]["id"] == left
    undoer.stub.requests.clear()
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert not undoer.created()
    assert (document["totals"]["loose_faces"], document["done"]["loose_faces_released"]) == (3, 3)
    assert document["faces_resent"] == 2
    assert left not in undoer.library.people
    assert all(undoer.library.face_person[face] is None for face in undoer.loose[:3])


def test_an_empty_holding_person_left_by_a_restart_is_deleted(undoer: Undoer) -> None:
    merge = undoer.run([], undoer.loose[:1])
    killed(undoer, merge, moves_face, landed=False)
    left = holding_id(undoer)
    undoer.library.face_person[undoer.loose[0]] = undoer.people[3]
    document = undoer.undo(merge)
    assert left not in undoer.library.people
    assert undoer.library.face_person[undoer.loose[0]] == undoer.people[3]
    assert document["outcome"] == "partial"


@pytest.mark.parametrize("change", ["renamed", "used"])
def test_a_holding_person_the_user_took_over_is_never_deleted(undoer: Undoer, change: str) -> None:
    library = undoer.library
    merge = undoer.run([], undoer.loose[:2])
    killed(undoer, merge, deletes_person, landed=False)
    left = holding_id(undoer)
    if change == "renamed":
        library.people[left].name = "Someone"
    else:
        library.face_person[undoer.faces[undoer.people[3]][0]] = left
    held = set(undoer.faces_of(left))
    document = undoer.undo(merge)
    assert set(undoer.faces_of(left)) == held
    assert {item["reason"] for item in document["skipped"]} == {"moved_since"}
    assert not undoer.writes_of("DELETE")


def test_a_holding_person_taken_over_after_the_classification_is_left(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge = undoer.run([], undoer.loose[:2])
    killed(undoer, merge, deletes_person, landed=False)
    left = holding_id(undoer)
    original = UndoRun._release_loose  # pyright: ignore[reportPrivateUsage]

    def rename_first(self: UndoRun) -> None:
        undoer.library.people[left].name = "Someone"
        original(self)

    monkeypatch.setattr(UndoRun, "_release_loose", rename_first)
    document = undoer.undo(merge)
    assert set(undoer.faces_of(left)) == set(undoer.loose[:2])
    assert document["outcome"] == "partial"


@pytest.mark.usefixtures("single")
def test_a_recreated_person_that_vanishes_after_the_classification_is_skipped(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge, sources = undoer.merged(1, 0)
    first = stopped(undoer, merge, moves_face)
    new_id = first["restored"][0]["new_id"]
    original = UndoRun._restore_person  # pyright: ignore[reportPrivateUsage]

    def vanish_first(self: UndoRun, person: PersonPlan) -> None:
        for face in undoer.faces_of(new_id):
            undoer.library.face_person[face] = None
        undoer.library.people.pop(new_id, None)
        original(self, person)

    monkeypatch.setattr(UndoRun, "_restore_person", vanish_first)
    document = undoer.undo(merge)
    assert document["outcome"] == "partial"
    assert document["restored"] == []
    assert {item["reason"] for item in document["skipped"] if item["id"] == sources[0]} == {"restored_person_gone"}


@pytest.mark.usefixtures("single")
def test_a_dry_run_resume_writes_nothing_and_leaves_the_undo_to_resume(undoer: Undoer) -> None:
    merge, sources = undoer.merged(2, 2)
    first = stopped(undoer, merge, moves_face)
    assert undoer.client.put("/api/settings", json={"dry_run": True}).status_code == 200
    undoer.stub.requests.clear()
    owners = dict(undoer.library.face_person)
    document = undoer.undo(merge)
    assert (document["mode"], document["outcome"]) == ("dry_run", "simulated")
    assert [item["resumed"] for item in document["restored"]] == [True, False]
    assert not undoer.writes_of("POST", "PUT", "PATCH", "DELETE")
    assert undoer.library.face_person == owners
    assert undo_marks(undoer, merge) == (None, first["journal_id"])
    assert undoer.client.put("/api/settings", json={"dry_run": False}).status_code == 200
    document = undoer.undo(merge)
    assert document["resumes"] == [first["journal_id"]]
    assert_as_before(undoer, document, sources, first)


def view_of(anchor_faces: tuple[str, ...], **people: tuple[str, ...]) -> MergeView:
    held = {"anchor": anchor_faces, **people}
    faces = {face: MergeFace(face, "asset", person) for person, owned in held.items() for face in owned}
    return MergeView(1, {item: MergePerson(item, None, False, None, owned) for item, owned in held.items()}, faces)


PERSON_PAYLOAD: Doc = {"payload_version": 2, "people": [{"id": "old", "name": "P", "face_ids": ["a", "b"]}]}
PERSON_MERGED: Doc = {"merged": [{"id": "old", "kind": "person"}]}


def test_a_recreated_person_that_is_gone_is_made_again_only_where_no_face_reached_it() -> None:
    bench = FakeBench(view_of(("a", "b")))
    in_flight = (("a", "b"),)
    for empty in (EarlierPerson("new"), EarlierPerson("new", unsure=in_flight)):
        plan = classify(2, PERSON_PAYLOAD, PERSON_MERGED, bench, "anchor", Earlier((1,), {"old": empty}))
        assert [(person.new_id, person.faces) for person in plan.people] == [(None, ("a", "b"))]
        assert plan.resent == {face for group in empty.unsure for face in group}
    one_left = FakeBench(view_of(("b",)))
    for used, seen in (
        (EarlierPerson("new", frozenset({"a"})), bench),
        (EarlierPerson("new", unsure=in_flight), one_left),
    ):
        plan = classify(2, PERSON_PAYLOAD, PERSON_MERGED, seen, "anchor", Earlier((1,), {"old": used}))
        assert plan.people == ()
        assert plan.skipped_people == (("old", "P", "restored_person_gone"),)


def test_a_face_that_landed_proves_only_the_faces_before_it_in_its_own_group() -> None:
    payload = {"payload_version": 2, "people": [{"id": "old", "face_ids": ["a", "b", "c", "d"]}]}
    bench = FakeBench(view_of(("a", "b", "c"), new=("d",)))
    for groups, left in (((("a", "b"), ("c", "d")), ("a", "b")), ((("a", "b", "c", "d"),), ())):
        earlier = Earlier((1, 2), {"old": EarlierPerson("new", unsure=groups)})
        plan = classify(2, payload, PERSON_MERGED, bench, "anchor", earlier)
        assert tuple(face for person in plan.people for face in person.faces) == left
        assert plan.resent == set(left)


def test_a_person_merged_away_after_two_cut_offs_is_not_made_again(undoer: Undoer) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    faces = undoer.faces[sources[0]]
    first = killed(undoer, merge, moves_face, landed=True)
    new_id = first["restored"][0]["new_id"]
    assert first["restored"][0]["face_ids"] == [] and undoer.faces_of(new_id) == faces[:1]
    second = killed(undoer, merge, moves_face, landed=False)
    assert [item["id"] for item in second["in_flight"]] == faces[1:]
    other = other_person(undoer, *sources)
    library.face_person[faces[0]] = other
    del library.people[new_id]
    known = set(library.people)
    document = undoer.undo(merge)
    assert document["restored"] == [] and set(library.people) == known
    reasons = {item["id"]: item["reason"] for item in document["skipped"]}
    assert reasons[sources[0]] == "restored_person_gone"
    assert library.face_person[faces[0]] == other


def test_loose_faces_released_unrecorded_stay_released_after_a_second_cut_off(undoer: Undoer) -> None:
    library = undoer.library
    loose = undoer.loose[:3]
    merge = undoer.run([], loose)
    killed(undoer, merge, nth(moves_face, 2), landed=True)
    del library.people[holding_id(undoer)]
    for face in loose[:2]:
        library.face_person[face] = None
    second = killed(undoer, merge, moves_face, landed=False)
    assert [item["id"] for item in second["in_flight"]] == loose[2:]
    document = undoer.undo(merge)
    assert (document["outcome"], document["skipped"]) == ("completed", [])
    assert all(library.face_person[face] is None for face in loose)


def later_of(payload: Doc, results: Doc) -> state.LaterMerge:
    return state.LaterMerge(2, "anchor", payload, results)


def test_a_field_a_later_merge_found_empty_is_settled_whatever_version_recorded_it() -> None:
    held = {"name": "N", "birth_date": "1990-01-02", "is_hidden": True}
    assert emptied_later([later_of({"anchor": held}, {})]) == set()
    assert emptied_later([later_of({"anchor": {}}, {})]) == {"name", "birth_date", "hidden"}
    assert emptied_later([later_of({"anchor_name": None}, {})]) == {"name"}
    assert emptied_later([later_of({"anchor_name": "N"}, {}), later_of({}, {})]) == set()
    hid = {"anchor_update": {"status": "sent", "sent": {"hide": True}}}
    assert emptied_later([later_of({"anchor": held}, hid)]) == {"hidden"}


def test_an_undo_records_the_decision_and_its_end(undoer: Undoer) -> None:
    merge, _ = undoer.merged()
    before = state.list_decisions(user_state(undoer.tmp_path / "cfg"), 0, 100)[1]
    response = undoer.client.post(f"/api/merge/{merge['run_id']}/undo", json={}, headers={"ImmichMerge-Client": "page"})
    document = wait_done(undoer.client, response.json()["run_id"])

    found, _ = state.list_decisions(user_state(undoer.tmp_path / "cfg"), before, 100)

    shown = [(each["action"], each["client"], each["bulk"], each["mode"], each["run_id"]) for each in found]
    run = document["journal_id"]
    assert shown == [("undo_merge", "page", False, "live", run), ("ended", None, None, "live", run)]
    assert found[0]["detail"] == {"anchor_id": undoer.anchor, "merge_id": merge["journal_id"]}
    assert found[1]["detail"] == {"run_kind": "merge_undo", "outcome": document["outcome"], "not_landed": []}


def test_an_undo_records_what_it_skipped_without_a_name(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    for face in undoer.faces[sources[0]]:
        undoer.library.face_person[face] = undoer.sources[-1]
    undoer.undo(merge)
    ended = state.list_decisions(user_state(undoer.tmp_path / "cfg"), 0, 100)[0][-1]
    assert ended["action"] == "ended"
    assert ended["detail"]["not_landed"] != []
    assert all(set(each) == {"id", "kind", "why", "reason"} for each in ended["detail"]["not_landed"])


def test_a_refused_undo_records_nothing(undoer: Undoer) -> None:
    before = state.list_decisions(user_state(undoer.tmp_path / "cfg"), 0, 100)[1]
    assert undoer.post_undo("999").status_code == 404
    assert state.list_decisions(user_state(undoer.tmp_path / "cfg"), 0, 100)[1] == before


Missed = list[tuple[str, str, str, str | None]]


def ends(undoer: Undoer) -> list[Doc]:
    """The `ended` records, without what tells a taken-in one from a live one."""
    found, _ = state.list_decisions(user_state(undoer.tmp_path / "cfg"), 0, 10_000)
    fields = ("decided_at", "mode", "run_id", "detail")
    return [{field: each[field] for field in fields} for each in found if each["action"] == "ended"]


def taken_in_again(undoer: Undoer) -> list[Doc]:
    """The `ended` records migration 12 writes for the journal as it is now."""
    with closing(sqlite3.connect(undoer.tmp_path / "cfg" / "state.db")) as conn:
        conn.executescript(
            f"BEGIN; DELETE FROM decisions; DROP INDEX decisions_candidate; {state.MIGRATIONS[11]} COMMIT;"
        )
    return ends(undoer)


def ended_partial_merge(undoer: Undoer) -> Missed:
    sources = undoer.rich_sources(2)
    undoer.stub.merge_fail_ids = {sources[0]}
    assert undoer.run(sources, undoer.loose[:1])["outcome"] == "partial"
    return [(sources[0], "person", "failed", None), (undoer.loose[0], "face", "not_attempted", EARLIER_FAILURE)]


def ended_unverified_merge(undoer: Undoer) -> Missed:
    sources = undoer.rich_sources(1)
    undoer.stub.merge_anchor_result = "missing"
    undoer.run(sources)
    return [(sources[0], "person", "unverified", None)]


def ended_with_a_refused_holding_delete(undoer: Undoer) -> Missed:
    merge, _ = undoer.merged(1, 2)
    undoer.stub.person_fail_methods = {"DELETE"}
    assert undoer.undo(merge)["holding"]["deleted"] is False
    return [(face, "face", "held", None) for face in undoer.loose[:2]]


def ended_at_the_holding_delete(undoer: Undoer) -> Missed:
    merge, _ = undoer.merged(1, 2)
    assert killed(undoer, merge, deletes_person, landed=True)["holding"]["deleted"] is None
    return [(face, "face", "held", None) for face in undoer.loose[:2]]


def ended_with_faces_failed_and_held(undoer: Undoer) -> Missed:
    merge, _ = undoer.merged(1, 2)
    undoer.stub.after = lambda request, response: (
        undoer.stub.delete_noop_ids.add(response.json()["id"]) if creates_person(request) else None
    )
    document = undoer.undo(merge)
    assert set(document["holding"]["face_ids"]) == set(undoer.loose[:2])
    return [(face, "face", "failed", None) for face in undoer.loose[:2]]


def ended_resumed(undoer: Undoer) -> Missed:
    merge, sources = undoer.merged(2, 2)
    stopped(undoer, merge, creates_person)
    document = undoer.undo(merge)
    assert [(each["id"], each["reason"]) for each in document["skipped"]] == [(sources[0], "already_restored")]
    assert (len(document["holding"]["face_ids"]), document["holding"]["deleted"]) == (2, True)
    return []


def ended_with_a_failed_anchor_step(undoer: Undoer) -> Missed:
    source = undoer.rich_sources(1)[0]
    undoer.library.people[undoer.anchor].name = None
    undoer.library.people[source].name = "Copied Name"
    undoer.library.people[source].feature_face_id = None
    merge = undoer.run([source])
    undoer.stub.person_fail_methods = {"PATCH"}
    document = undoer.undo(merge)
    assert (document["outcome"], {each["kind"] for each in document["failed"]}) == ("partial", {"anchor"})
    return []


def ended_by_a_restart(undoer: Undoer) -> Missed:
    merge, sources = undoer.merged(2, 1)
    killed(undoer, merge, nth(moves_face, 1), landed=False)
    first, second = (undoer.faces[source] for source in sources)
    return [
        *((face, "face", "in_flight", None) for face in first),
        (sources[1], "person", "unsent", None),
        *((face, "face", "unsent", None) for face in second),
        (undoer.loose[0], "face", "unsent", None),
    ]


def ended_with_an_empty_person_left(undoer: Undoer) -> Missed:
    merge, sources = undoer.merged(1, 0)
    other = other_person(undoer, *sources)
    undoer.stub.after = lambda request, _response: (
        undoer.library.face_person.update(dict.fromkeys(undoer.faces[sources[0]], other))
        if creates_person(request)
        else None
    )
    undoer.stub.person_fail_methods = {"DELETE"}
    document = undoer.undo(merge)
    assert entry(document["failed"], "kind", "person")["id"] == document["restored"][0]["new_id"]
    moved = ((face, "face", "skipped", "moved_since") for face in undoer.faces[sources[0]])
    return [(sources[0], "person", "failed", None), *moved]


def ended_with_items_the_merge_never_merged(undoer: Undoer) -> Missed:
    sources = undoer.rich_sources(2)
    undoer.stub.merge_fail_ids = {sources[1]}
    merge = undoer.run(sources, undoer.loose[:1])
    moved = undoer.faces[sources[0]][0]
    undoer.library.face_person[moved] = other_person(undoer, *sources)
    document = undoer.undo(merge)
    reasons = {each["id"]: each["reason"] for each in document["skipped"]}
    assert reasons == {sources[1]: "not_merged", undoer.loose[0]: "not_merged", moved: "moved_since"}
    return [(moved, "face", "skipped", "moved_since")]


@pytest.mark.parametrize(
    "scenario",
    [
        ended_partial_merge,
        ended_unverified_merge,
        ended_with_a_refused_holding_delete,
        ended_at_the_holding_delete,
        ended_with_faces_failed_and_held,
        ended_resumed,
        ended_with_a_failed_anchor_step,
        ended_by_a_restart,
        ended_with_an_empty_person_left,
        ended_with_items_the_merge_never_merged,
    ],
)
def test_a_run_ends_with_each_item_left_undone_once_live_and_taken_in(
    undoer: Undoer, scenario: Callable[[Undoer], Missed]
) -> None:
    expected = scenario(undoer)
    live = ends(undoer)
    shown = [tuple(each[key] for key in ("id", "kind", "why", "reason")) for each in live[-1]["detail"]["not_landed"]]
    assert sorted(shown, key=str) == sorted(expected, key=str)
    assert len(live) == len(undoer.rows())
    assert taken_in_again(undoer) == live


def put(undoer: Undoer, face: str, person: str | None) -> None:
    """The user moves a face by hand in Immich."""
    undoer.library.face_person[face] = person


def owner(undoer: Undoer, face: str) -> str | None:
    return undoer.library.face_person[face]


def owners(undoer: Undoer, faces: list[str]) -> set[str | None]:
    return {owner(undoer, face) for face in faces}


def merged_by_hand(undoer: Undoer, person: str, into: str) -> None:
    for face in undoer.faces_of(person):
        put(undoer, face, into)
    del undoer.library.people[person]


def merge_into(undoer: Undoer, anchor: str, people: list[str]) -> Doc:
    body = {"anchor_id": anchor, "person_ids": people, "face_ids": []}
    response = undoer.client.post("/api/merge", json=body)
    assert response.status_code == 202, response.text
    return wait_done(undoer.client, response.json()["run_id"])


def refused_merge(undoer: Undoer, people: list[str], refused: str) -> Doc:
    """A merge whose answer refuses one person, which keeps its faces."""
    undoer.stub.merge_fail_ids = {refused}
    merge = undoer.run(people)
    undoer.stub.merge_fail_ids = set()
    assert refused in undoer.library.people
    return merge


def unanswered_merge(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, people: list[str], anchor: str | None = None
) -> Doc:
    """A merge that Immich never answers, and has not applied."""

    def lost(self: ImmichClient, ids: list[str]) -> list[Any]:
        raise ImmichError("Immich is unreachable: ReadTimeout")

    with monkeypatch.context() as patched:
        patched.setattr(ImmichClient, "merge_people", lost)
        merge = merge_into(undoer, anchor or undoer.anchor, people)
    assert merge["outcome"] == "failed"
    return merge


def unsent_merge(
    undoer: Undoer,
    monkeypatch: pytest.MonkeyPatch,
    people: list[str],
    faces: list[str] | None = None,
    first: Callable[[], None] | None = None,
) -> Doc:
    """A merge asked to stop before its first write, with `first` run once it has listed what to send."""
    original = MergeRun._execute  # pyright: ignore[reportPrivateUsage]

    def stop(self: MergeRun) -> None:
        if first is not None:
            first()
        self.request_stop()
        original(self)

    with monkeypatch.context() as patched:
        patched.setattr(MergeRun, "_execute", stop)
        merge = undoer.run(people, faces or [])
    assert merge["outcome"] == "stopped" and merge["merged"] == []
    return merge


def undo_of_a_retry(undoer: Undoer, sources: list[str], face: str) -> None:
    """The user moves the face to another person, merges that person, and undoes that merge."""
    other = other_person(undoer, *sources)
    put(undoer, face, other)
    later = undoer.run([other])
    assert later["outcome"] == "completed"
    assert undoer.undo(later)["outcome"] == "completed"
    assert owner(undoer, face) != undoer.anchor


def undo_each(undoer: Undoer, *merges: Doc) -> None:
    """Undo each merge in turn."""
    for merge in merges:
        undoer.undo(merge)


def made_since(undoer: Undoer, known: set[str]) -> list[str]:
    return [person for person in undoer.library.people if person not in known]


def assert_one_restored(undoer: Undoer, known: set[str], faces: list[str]) -> None:
    made = made_since(undoer, known)
    assert len(made) == 1 and owners(undoer, faces) == set(made)


def skipped_for(document: Doc, item: str) -> set[str]:
    return {each["reason"] for each in document["skipped"] if each["id"] == item}


def test_a_face_put_back_by_hand_after_a_later_merge_was_undone_is_returned(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    face = undoer.faces[sources[0]][0]
    undo_of_a_retry(undoer, sources, face)
    put(undoer, face, undoer.anchor)
    document = undoer.undo(merge)
    assert owner(undoer, face) == document["restored"][0]["new_id"]


def test_a_loose_face_put_back_after_a_later_merge_was_undone_is_released(undoer: Undoer) -> None:
    face = undoer.loose[0]
    merge = undoer.run([], [face])
    put(undoer, face, None)
    undoer.undo(undoer.run([], [face]))
    assert owner(undoer, face) is None
    put(undoer, face, undoer.anchor)
    undoer.undo(merge)
    assert owner(undoer, face) is None


@pytest.mark.usefixtures("single")
def test_a_face_a_partial_later_undo_left_behind_is_returned(undoer: Undoer) -> None:
    other, source = undoer.rich_sources(2)
    merge = undoer.run([source])
    face = undoer.faces[source][-1]
    put(undoer, face, other)
    later = undoer.run([other])
    new_id = stopped(undoer, later, moves_face)["restored"][0]["new_id"]
    for moved in undoer.faces_of(new_id):
        put(undoer, moved, None)
    del undoer.library.people[new_id]
    assert undoer.undo(later)["outcome"] == "partial"
    assert owner(undoer, face) == undoer.anchor
    document = undoer.undo(merge)
    assert owner(undoer, face) == document["restored"][0]["new_id"]


@pytest.mark.usefixtures("single")
@pytest.mark.parametrize("half_undone", [False, True])
def test_a_face_a_later_merge_still_claims_is_left_to_it(undoer: Undoer, half_undone: bool) -> None:
    other, source = undoer.rich_sources(2)
    merge = undoer.run([source])
    face = undoer.faces[source][-1]
    put(undoer, face, other)
    later = undoer.run([other])
    if half_undone:
        stopped(undoer, later, moves_face)
    undoer.undo(merge)
    assert owner(undoer, face) == undoer.anchor
    undoer.undo(later)
    assert owner(undoer, face) not in (undoer.anchor, None)


def test_a_later_merge_begun_before_a_cut_off_run_says_nothing_of_its_faces(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    faces = undoer.faces[sources[0]]
    undo_of_a_retry(undoer, sources, faces[0])
    put(undoer, faces[0], undoer.anchor)
    first = killed(undoer, merge, moves_face, landed=False)
    del undoer.library.people[first["restored"][0]["new_id"]]
    document = undoer.undo(merge)
    assert set(undoer.faces_of(document["restored"][0]["new_id"])) == set(faces)


def test_a_face_in_flight_that_a_later_merge_listed_was_returned(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    face = undoer.faces[sources[0]][0]
    killed(undoer, merge, moves_face, landed=True)
    undo_of_a_retry(undoer, sources, face)
    put(undoer, face, undoer.anchor)
    undoer.undo(merge)
    assert owner(undoer, face) == undoer.anchor


def test_a_loose_face_is_left_after_a_cut_off_run_only_where_a_merge_listed_it_since(
    undoer: Undoer, tmp_path: Path, corpus: Corpus
) -> None:
    for listed_after in (False, True):
        harness = Undoer(tmp_path / str(listed_after), corpus)
        face = harness.loose[0]
        merge = harness.run([], [face])
        if not listed_after:
            put(harness, face, None)
            harness.undo(harness.run([], [face]))
            put(harness, face, harness.anchor)
        first = killed(harness, merge, moves_face, landed=listed_after)
        harness.library.people.pop(first["holding"]["id"], None)
        if listed_after:
            put(harness, face, None)
            harness.undo(harness.run([], [face]))
            put(harness, face, harness.anchor)
        harness.undo(merge)
        assert owner(harness, face) == (harness.anchor if listed_after else None)


def test_a_later_merge_that_was_refused_claims_nothing(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    face = undoer.faces[sources[0]][0]
    other = other_person(undoer, *sources)
    put(undoer, face, other)
    later = refused_merge(undoer, [other], other)
    put(undoer, face, undoer.anchor)
    undoer.undo(later)
    document = undoer.undo(merge)
    assert owner(undoer, face) == document["restored"][0]["new_id"]


def test_a_refused_later_merge_still_shows_that_a_face_in_flight_had_landed(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    face = undoer.faces[sources[0]][0]
    killed(undoer, merge, moves_face, landed=True)
    other = other_person(undoer, *sources)
    put(undoer, face, other)
    refused_merge(undoer, [other], other)
    put(undoer, face, undoer.anchor)
    undoer.undo(merge)
    assert owner(undoer, face) == undoer.anchor


def test_a_merge_of_the_anchor_itself_lists_faces_that_never_left_it(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge, sources = undoer.merged(1, 0)
    face = undoer.faces[sources[0]][0]
    killed(undoer, merge, moves_face, landed=False)
    unanswered_merge(undoer, monkeypatch, [undoer.anchor], anchor=other_person(undoer, *sources))
    document = undoer.undo(merge)
    assert owner(undoer, face) == document["restored"][0]["new_id"]


@pytest.mark.parametrize("asked_for_first", [False, True])
def test_a_merge_into_another_person_claims_no_face_and_still_reaches_it(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, asked_for_first: bool
) -> None:
    source, second = undoer.rich_sources(2)
    merge = undoer.run([source])
    face = undoer.faces[source][0]
    other = other_person(undoer, source, second)
    put(undoer, face, other)
    if asked_for_first:
        unanswered_merge(undoer, monkeypatch, [other])
    assert merge_into(undoer, second, [other])["outcome"] == "completed"
    put(undoer, face, undoer.anchor)
    document = undoer.undo(merge)
    assert owner(undoer, face) == document["restored"][0]["new_id"]


def test_a_merge_of_the_anchor_into_another_person_reaches_no_face_of_it(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    face = undoer.loose[0]
    merge = undoer.run([], [face])
    rewrite_merge_results(undoer, merge, merged=[], failed=[{"id": face, "kind": "face", "error": "unverified: x"}])
    unanswered_merge(undoer, monkeypatch, [undoer.anchor], anchor=other_person(undoer))
    undoer.undo(merge)
    assert owner(undoer, face) is None


@pytest.mark.parametrize("answered", [True, False])
@pytest.mark.parametrize("then", ["stands", "undone", "moved_back"])
def test_a_person_a_later_merge_retried_is_that_merges(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, answered: bool, then: str
) -> None:
    kept_out, source = undoer.rich_sources(2)
    merge = (
        refused_merge(undoer, [kept_out, source], source)
        if answered
        else unanswered_merge(undoer, monkeypatch, [source])
    )
    later = undoer.run([source])
    assert source not in undoer.library.people
    if then != "stands":
        undoer.undo(later)
    faces = undoer.faces[source]
    if then == "moved_back":
        put(undoer, faces[0], undoer.anchor)
    before = {face: owner(undoer, face) for face in faces}
    document = undoer.undo(merge)
    assert {face: owner(undoer, face) for face in faces} == before
    assert source not in [item["old_id"] for item in document["restored"]]
    assert skipped_for(document, source) == {"not_merged"}


@pytest.mark.usefixtures("single")
@pytest.mark.parametrize("answered", [True, False])
def test_a_retried_person_the_user_merged_back_is_not_made_again(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, answered: bool
) -> None:
    kept_out, source = undoer.rich_sources(2)
    merge = (
        refused_merge(undoer, [kept_out, source], source)
        if answered
        else unanswered_merge(undoer, monkeypatch, [source])
    )
    later = undoer.run([source])
    merged_by_hand(undoer, stopped(undoer, later, moves_face)["restored"][0]["new_id"], undoer.anchor)
    undoer.undo(later)
    document = undoer.undo(merge)
    assert owners(undoer, undoer.faces[source]) == {undoer.anchor}
    assert skipped_for(document, source) == {"not_merged"}


@pytest.mark.parametrize("undone", [False, True])
def test_a_loose_face_a_later_merge_reached_is_not_the_unverified_merges(undoer: Undoer, undone: bool) -> None:
    face = undoer.loose[0]
    merge = undoer.run([], [face])
    put(undoer, face, None)
    rewrite_merge_results(undoer, merge, merged=[], failed=[{"id": face, "kind": "face", "error": "unverified: x"}])
    later = undoer.run([], [face])
    if undone:
        undoer.undo(later)
        put(undoer, face, undoer.anchor)
    document = undoer.undo(merge)
    assert owner(undoer, face) == undoer.anchor
    assert skipped_for(document, face) == {"not_merged"}


@pytest.mark.parametrize("journaled_kept", [True, False])
def test_a_person_taken_by_a_third_merge_leaves_the_second_no_claim(undoer: Undoer, journaled_kept: bool) -> None:
    merge, sources = undoer.merged(1, 0)
    face = undoer.faces[sources[0]][0]
    other = other_person(undoer, *sources)
    put(undoer, face, other)
    second = refused_merge(undoer, [other], other)
    if not journaled_kept:
        forget_kept(undoer, second)
    undoer.undo(undoer.run([other]))
    put(undoer, face, undoer.anchor)
    document = undoer.undo(merge)
    assert owner(undoer, face) == document["restored"][0]["new_id"]


@pytest.mark.parametrize("oldest_first", [True, False])
@pytest.mark.parametrize("retry_reaches", [False, True])
def test_a_person_an_unanswered_merge_finished_late_is_restored_once(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, oldest_first: bool, retry_reaches: bool
) -> None:
    source = undoer.rich_sources(1)[0]
    merge = unanswered_merge(undoer, monkeypatch, [source])

    def finish() -> None:
        merged_by_hand(undoer, source, undoer.anchor)

    if retry_reaches:
        original = MergeRun._execute  # pyright: ignore[reportPrivateUsage]

        def late(self: MergeRun) -> None:
            finish()
            original(self)

        with monkeypatch.context() as patched:
            patched.setattr(MergeRun, "_execute", late)
            later = undoer.run([source])
    else:
        later = unsent_merge(undoer, monkeypatch, [source])
        finish()
    known = set(undoer.library.people)
    undo_each(undoer, *((merge, later) if oldest_first else (later, merge)))
    assert_one_restored(undoer, known, undoer.faces[source])


def test_a_loose_face_an_unanswered_merge_assigned_late_is_released(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    face = undoer.loose[0]
    merge = undoer.run([], [face])
    put(undoer, face, None)
    rewrite_merge_results(undoer, merge, merged=[], in_flight=[{"id": face, "kind": "face"}])
    later = unsent_merge(undoer, monkeypatch, [], [face])
    put(undoer, face, undoer.anchor)
    undo_each(undoer, later, merge)
    assert owner(undoer, face) is None


def empty_into_anchor(undoer: Undoer, source: str) -> None:
    """Make Immich move the person's faces on the next merge and then fail to delete the person."""

    def move(_call: int, phase: str) -> None:
        if phase == "before":
            for face in undoer.faces[source]:
                put(undoer, face, undoer.anchor)

    undoer.stub.merge_hook = move


def moved_not_deleted(undoer: Undoer, people: list[str], source: str) -> Doc:
    empty_into_anchor(undoer, source)
    merge = refused_merge(undoer, people, source)
    undoer.stub.merge_hook = None
    assert undoer.faces_of(source) == []
    return merge


@pytest.mark.parametrize("oldest_first", [True, False])
def test_a_person_emptied_by_a_failed_merge_and_merged_again_is_restored_once(
    undoer: Undoer, oldest_first: bool
) -> None:
    source = undoer.rich_sources(1)[0]
    merge = moved_not_deleted(undoer, [source], source)
    later = undoer.run([source])
    assert source not in undoer.library.people and later["outcome"] == "completed"
    known = set(undoer.library.people)
    undo_each(undoer, *((merge, later) if oldest_first else (later, merge)))
    assert_one_restored(undoer, known, undoer.faces[source])


@pytest.mark.parametrize("answered", [True, False])
def test_a_person_a_later_merge_took_into_another_is_not_made_again(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, answered: bool
) -> None:
    source, second = undoer.rich_sources(2)
    merge = refused_merge(undoer, [source], source) if answered else unanswered_merge(undoer, monkeypatch, [source])
    merge_into(undoer, second, [source])
    for face in undoer.faces[source]:
        put(undoer, face, undoer.anchor)
    known = set(undoer.library.people)
    undo_each(undoer, merge)
    assert made_since(undoer, known) == []


def test_a_person_a_refused_merge_kept_and_the_user_merged_is_not_made_again(undoer: Undoer) -> None:
    source = undoer.rich_sources(1)[0]
    merge = refused_merge(undoer, [source], source)
    merged_by_hand(undoer, source, undoer.anchor)
    known = set(undoer.library.people)
    undo_each(undoer, merge)
    assert made_since(undoer, known) == []


def test_a_person_a_refused_later_merge_kept_and_the_user_merged_is_not_that_merges(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    face = undoer.faces[sources[0]][0]
    other = other_person(undoer, *sources)
    put(undoer, face, other)
    later = refused_merge(undoer, [other], other)
    merged_by_hand(undoer, other, undoer.anchor)
    known = set(undoer.library.people)
    undo_each(undoer, later)
    assert made_since(undoer, known) == []
    document = undoer.undo(merge)
    assert owner(undoer, face) == document["restored"][0]["new_id"]


def test_a_person_emptied_by_a_failed_merge_and_deleted_by_immich_is_restored(undoer: Undoer) -> None:
    source = undoer.rich_sources(1)[0]
    merge = moved_not_deleted(undoer, [source], source)
    del undoer.library.people[source]
    document = undoer.undo(merge)
    assert set(undoer.faces_of(document["restored"][0]["new_id"])) == set(undoer.faces[source])


def test_a_face_put_back_between_two_cut_off_runs_stays_when_a_merge_lists_the_recreated_person(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = next(person for person in undoer.sources if len(undoer.faces[person]) >= 6)
    merge = undoer.run([source])
    new_id = killed(undoer, merge, nth(moves_face, 3), landed=True)["restored"][0]["new_id"]
    back = undoer.faces[source][1]
    put(undoer, back, undoer.anchor)
    killed(undoer, merge, nth(moves_face, 2), landed=True)
    unsent_merge(undoer, monkeypatch, [new_id])
    undoer.undo(merge)
    assert owner(undoer, back) == undoer.anchor
    assert owners(undoer, [face for face in undoer.faces[source] if face != back]) == {new_id}


@pytest.mark.parametrize("beside", [True, False])
def test_a_person_immich_emptied_and_did_not_delete_gets_its_faces_back(undoer: Undoer, beside: bool) -> None:
    merged, source = undoer.rich_sources(2)
    cover = undoer.library.people[source].feature_face_id
    merge = moved_not_deleted(undoer, [merged, source] if beside else [source], source)
    known = set(undoer.library.people)
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert set(undoer.faces_of(source)) == set(undoer.faces[source])
    assert undoer.library.people[source].feature_face_id == cover
    assert len(made_since(undoer, known)) == int(beside)
    restored = entry(document["restored"], "old_id", source)
    assert (restored["new_id"], restored["resumed"]) == (source, False)
    assert restored["faces_restored"] == len(undoer.faces[source])
    assert undoer.post_undo(merge).status_code == 409


def test_a_person_emptied_by_a_merge_cut_off_before_its_answer_gets_its_faces_back(undoer: Undoer) -> None:
    source = undoer.rich_sources(1)[0]
    merge = moved_not_deleted(undoer, [source], source)
    rewrite_merge_results(undoer, merge, failed=[], in_flight=[{"id": source, "kind": "person"}])
    assert undoer.undo(merge)["outcome"] == "completed"
    assert set(undoer.faces_of(source)) == set(undoer.faces[source])


def test_an_emptied_person_given_another_face_since_gets_its_own_back_and_keeps_it(undoer: Undoer) -> None:
    source = undoer.rich_sources(1)[0]
    merge = moved_not_deleted(undoer, [source], source)
    added = undoer.loose[0]
    put(undoer, added, source)
    assert undoer.undo(merge)["outcome"] == "completed"
    assert set(undoer.faces_of(source)) == {*undoer.faces[source], added}


def test_a_person_that_holds_a_face_the_unanswered_merge_listed_was_not_emptied(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = undoer.rich_sources(1)[0]
    merge = unanswered_merge(undoer, monkeypatch, [source])
    moved = undoer.faces[source][0]
    put(undoer, moved, undoer.anchor)
    document = undoer.undo(merge)
    assert skipped_for(document, source) == {"not_merged"}
    assert owner(undoer, moved) == undoer.anchor


def test_a_person_that_holds_only_a_listed_face_outside_the_store_was_not_emptied(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = undoer.rich_sources(1)[0]
    undoer.library.outside_store["11111111-2222-4333-8444-555555555555"] = source
    merge = unanswered_merge(undoer, monkeypatch, [source])
    for face in undoer.faces[source]:
        put(undoer, face, undoer.anchor)
    document = undoer.undo(merge)
    assert skipped_for(document, source) == {"not_merged"}
    assert owners(undoer, undoer.faces[source]) == {undoer.anchor}


def test_a_person_whose_faces_all_left_for_another_was_not_emptied_by_the_merge(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, other = undoer.rich_sources(2)
    merge = unanswered_merge(undoer, monkeypatch, [source])
    for face in undoer.faces[source]:
        put(undoer, face, other)
    document = undoer.undo(merge)
    assert skipped_for(document, source) == {"not_merged"}
    assert document["outcome"] == "completed"


def test_the_name_an_emptied_person_gave_the_anchor_is_cleared(undoer: Undoer) -> None:
    source = undoer.rich_sources(1)[0]
    anchor = undoer.library.people[undoer.anchor]
    anchor.name, undoer.library.people[source].name = None, "Emptied"
    merge = moved_not_deleted(undoer, [source], source)
    anchor.name = "Emptied"
    assert undoer.undo(merge)["anchor"]["name"] == "restored"
    assert not anchor.name
    assert undoer.library.people[source].name == "Emptied"


@pytest.mark.usefixtures("single")
@pytest.mark.parametrize("landed", [True, False])
def test_a_cut_off_undo_of_an_emptied_person_is_resumed(undoer: Undoer, landed: bool) -> None:
    source = undoer.rich_sources(1)[0]
    merge = moved_not_deleted(undoer, [source], source)
    known = set(undoer.library.people)
    killed(undoer, merge, nth(moves_face, 2), landed=landed)
    assert undoer.faces_of(source)
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert document["restored"] == [] or not document["restored"][0]["resumed"]
    assert set(undoer.faces_of(source)) == set(undoer.faces[source])
    assert made_since(undoer, known) == []


@pytest.mark.usefixtures("single")
def test_the_rest_of_an_emptied_person_merged_since_its_cut_off_undo_is_left(undoer: Undoer) -> None:
    source = next(person for person in undoer.sources if len(undoer.faces[person]) >= 3)
    merge = moved_not_deleted(undoer, [source], source)
    killed(undoer, merge, nth(moves_face, 2), landed=True)
    assert undoer.run([source])["outcome"] == "completed"
    known = set(undoer.library.people)
    document = undoer.undo(merge)
    assert skipped_for(document, source) == {"restored_person_gone"}
    assert made_since(undoer, known) == []


@pytest.mark.usefixtures("single")
def test_a_cover_the_user_picked_on_an_emptied_person_after_a_cut_off_undo_is_kept(undoer: Undoer) -> None:
    source = undoer.rich_sources(1)[0]
    first, second = undoer.faces[source][:2]
    undoer.library.people[source].feature_face_id = second
    merge = moved_not_deleted(undoer, [source], source)
    killed(undoer, merge, moves_face, landed=True)
    assert undoer.faces_of(source) == [first]
    undoer.library.people[source].feature_face_id = first
    document = undoer.undo(merge)
    assert document["restored"][0]["feature_face"] == "changed_since"
    assert undoer.library.people[source].feature_face_id == first


def test_an_emptied_person_immich_deletes_during_the_undo_is_created(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = undoer.rich_sources(1)[0]
    merge = moved_not_deleted(undoer, [source], source)
    known = set(undoer.library.people)
    original = UndoRun._restore_person  # pyright: ignore[reportPrivateUsage]

    def cleaned_up(self: UndoRun, person: PersonPlan) -> None:
        undoer.library.people.pop(source, None)
        original(self, person)

    monkeypatch.setattr(UndoRun, "_restore_person", cleaned_up)
    assert undoer.undo(merge)["outcome"] == "completed"
    assert_one_restored(undoer, known, undoer.faces[source])


def test_two_unanswered_merges_into_two_people_leave_a_person_neither_restores(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, second = undoer.rich_sources(2)
    merge = unanswered_merge(undoer, monkeypatch, [source])
    later = unanswered_merge(undoer, monkeypatch, [source], anchor=second)
    merged_by_hand(undoer, source, undoer.anchor)
    known = set(undoer.library.people)
    undo_each(undoer, merge, later)
    assert made_since(undoer, known) == []


def test_an_older_merge_undone_first_leaves_the_newer_merges_faces(undoer: Undoer) -> None:
    source, other = undoer.rich_sources(2)
    merge = undoer.run([source])
    face = undoer.faces[source][0]
    put(undoer, face, other)
    later = undoer.run([other])
    undoer.undo(merge)
    undoer.undo(later)
    assert owner(undoer, face) not in (undoer.anchor, source)
    assert undoer.post_undo(merge).status_code == 409


@pytest.mark.parametrize("answered", [True, False])
def test_a_person_the_user_merged_is_made_again_where_the_journal_cannot_tell(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, answered: bool
) -> None:
    source = undoer.rich_sources(1)[0]
    if answered:
        merge = refused_merge(undoer, [source], source)
        forget_kept(undoer, merge)
    else:
        merge = unanswered_merge(undoer, monkeypatch, [source])
    merged_by_hand(undoer, source, undoer.anchor)
    known = set(undoer.library.people)
    undo_each(undoer, merge)
    assert_one_restored(undoer, known, undoer.faces[source])


def test_a_face_in_flight_that_the_user_put_back_moves_again(undoer: Undoer) -> None:
    merge, sources = undoer.merged(1, 0)
    face = undoer.faces[sources[0]][0]
    new_id = killed(undoer, merge, moves_face, landed=True)["restored"][0]["new_id"]
    put(undoer, face, undoer.anchor)
    undoer.undo(merge)
    assert owner(undoer, face) == new_id


@pytest.mark.parametrize("listed", [False, True])
def test_one_face_in_flight_can_hold_back_its_person(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, listed: bool
) -> None:
    merge, sources = undoer.merged(1, 0)
    faces = undoer.faces[sources[0]]
    new_id = killed(undoer, merge, moves_face, landed=False)["restored"][0]["new_id"]
    del undoer.library.people[new_id]
    other = other_person(undoer, *sources)
    put(undoer, faces[0], other)
    if listed:
        unsent_merge(undoer, monkeypatch, [other])
        put(undoer, faces[0], undoer.anchor)
    document = undoer.undo(merge)
    assert document["restored"] == []
    assert skipped_for(document, sources[0]) == {"restored_person_gone"}
    assert owners(undoer, faces[1:]) == {undoer.anchor}


@pytest.mark.usefixtures("single")
@pytest.mark.parametrize(("half_undone", "merged_again"), [(False, False), (True, False), (True, True)])
def test_an_older_undo_leaves_the_faces_of_a_person_a_later_merge_emptied(
    undoer: Undoer, half_undone: bool, merged_again: bool
) -> None:
    source, other = undoer.rich_sources(2)
    merge = undoer.run([source])
    for face in undoer.faces[source]:
        put(undoer, face, other)
    undoer.faces[other] = undoer.faces_of(other)
    later = moved_not_deleted(undoer, [other], other)
    if half_undone:
        killed(undoer, later, moves_face, landed=True)
        assert len(undoer.faces_of(other)) == 1
    left = [face for face in undoer.faces[source] if owner(undoer, face) == undoer.anchor]
    assert left
    if merged_again:
        assert undoer.run([other])["outcome"] == "completed"
    known = set(undoer.library.people)
    undoer.undo(merge)
    assert owners(undoer, left) == {undoer.anchor} and made_since(undoer, known) == []
    if not merged_again:
        assert undoer.undo(later)["outcome"] == "completed"
        assert set(undoer.faces_of(other)) == set(undoer.faces[other])


def test_an_emptied_person_merged_again_with_a_new_face_leaves_the_first_merges_faces(undoer: Undoer) -> None:
    source = undoer.rich_sources(1)[0]
    merge = moved_not_deleted(undoer, [source], source)
    added = undoer.loose[0]
    put(undoer, added, source)
    undoer.run([source])
    known = set(undoer.library.people)
    undo_each(undoer, merge)
    assert made_since(undoer, known) == []
    assert owners(undoer, undoer.faces[source]) == {undoer.anchor}


def test_a_loose_face_released_before_and_listed_since_reads_as_not_merged(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    face = undoer.loose[0]
    merge = undoer.run([], [face])
    rewrite_merge_results(undoer, merge, merged=[], failed=[{"id": face, "kind": "face", "error": "unverified: x"}])
    undoer.stub.person_fail_methods = {"DELETE"}
    undoer.undo(merge)
    undoer.stub.person_fail_methods = set()
    put(undoer, face, None)
    later = undoer.run([], [face])
    assert later["outcome"] == "completed"
    assert skipped_for(undoer.undo(merge), face) == {"not_merged"}


def left_in_doubt(undoer: Undoer) -> tuple[Doc, str, Doc, list[str], str]:
    """An undo cut off before any face landed, then one late face moved by hand, then the undo resumed."""
    source = max(undoer.sources, key=lambda person: len(undoer.faces[person]))
    merge = undoer.run([source])
    first = killed(undoer, merge, moves_face, landed=False)
    new_id = first["restored"][0]["new_id"]
    *doubted, late = undoer.faces[source]
    assert len(doubted) >= 2
    put(undoer, late, new_id)
    document = undoer.undo(merge)
    assert document["outcome"] == "partial"
    assert {item["id"] for item in document["skipped"] if item["reason"] == "maybe_returned"} == set(doubted)
    assert owners(undoer, doubted) == {undoer.anchor}
    assert undo_marks(undoer, merge) == (None, first["journal_id"])
    return merge, source, first, doubted, late


def test_a_late_face_moved_by_hand_leaves_the_undo_open_until_it_is_put_back(undoer: Undoer) -> None:
    merge, source, first, _, late = left_in_doubt(undoer)
    put(undoer, late, undoer.anchor)
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert_as_before(undoer, document, [source], first)
    assert undo_marks(undoer, merge) == (document["journal_id"], None)


def test_faces_left_in_doubt_and_moved_by_hand_finish_the_undo(undoer: Undoer) -> None:
    merge, _, first, doubted, _ = left_in_doubt(undoer)
    for face in doubted:
        put(undoer, face, first["restored"][0]["new_id"])
    undoer.stub.requests.clear()
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert not undoer.writes_of("PUT", "POST")
    assert undo_marks(undoer, merge) == (document["journal_id"], None)


def test_a_loose_face_left_in_doubt_keeps_the_undo_open(undoer: Undoer) -> None:
    merge = undoer.run([], undoer.loose[:3])
    first = killed(undoer, merge, moves_face, landed=False)
    *doubted, late = undoer.loose[:3]
    put(undoer, late, None)
    document = undoer.undo(merge)
    reasons = {item["id"]: item["reason"] for item in document["skipped"]}
    assert reasons == dict.fromkeys(doubted, "maybe_returned")
    assert owners(undoer, doubted) == {undoer.anchor}
    assert first["journal_id"] < document["journal_id"]
    assert undo_marks(undoer, merge) == (None, document["journal_id"])
    for face in doubted:
        put(undoer, face, None)
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert undo_marks(undoer, merge) == (document["journal_id"], None)


@pytest.mark.parametrize(
    ("landed", "claim", "reason"),
    [((), False, MAYBE_RETURNED), ((), True, "moved_since"), (("first",), False, "moved_since")],
)
def test_only_a_face_that_the_order_alone_shows_returned_is_in_doubt(
    landed: tuple[str, ...], claim: bool, reason: str
) -> None:
    anchor = MergePerson("anchor", None, False, None, ("first", "loose"))
    new = MergePerson("new", "S", False, None, ("second",))
    view = MergeView(0, {"anchor": anchor, "new": new}, {"proof": MergeFace("proof", "asset", None)})
    payload = {
        "payload_version": 2,
        "people": [{"id": "src", "name": "S", "is_hidden": False, "face_ids": ["first", "second"]}],
        "faces": [{"id": "loose", "asset_id": "asset"}, {"id": "proof", "asset_id": "asset"}],
    }
    results = {"merged": [{"id": item, "kind": "person"} for item in ("src", "loose", "proof")]}
    earlier = Earlier(
        people={"src": EarlierPerson("new", frozenset(landed), (("first", "second"),))},
        released=frozenset(face for face in ("loose",) if landed),
        loose_unsure=(("loose", "proof"),),
    )
    moved = {"moved": [{"id": "first"}, {"id": "loose"}]}
    moves = [state.LaterMove(2, "anchor", moved)] if claim else []
    plan = classify(1, payload, results, FakeBench(view), "anchor", earlier, moves=moves)
    assert [(face, why) for face, _, why in plan.skipped_faces] == [("first", reason)]
    assert plan.loose_skipped == (("loose", reason),)
    assert plan.loose == ()


@pytest.mark.parametrize("fate", ["late", "kept", "deleted"])
def test_an_empty_person_that_an_unanswered_write_may_reach_is_kept(
    undoer: Undoer, monkeypatch: pytest.MonkeyPatch, fate: str
) -> None:
    library = undoer.library
    merge, sources = undoer.merged(1, 0)
    face, *rest = undoer.faces[sources[0]]

    def of_that_face(_person: str, sent: str) -> bool:
        return sent == face

    answer_500(monkeypatch, "reassign_face", of_that_face, apply=False)
    first = undoer.undo(merge)
    assert first["outcome"] == "failed"
    assert entry(first["failed"], "id", face)["error"].startswith("unverified")
    [restored] = first["restored"]
    new_id = restored["new_id"]
    assert restored["face_ids"] == [] and new_id in library.people
    assert not undoer.writes_of("DELETE")
    assert undo_marks(undoer, merge) == (None, first["journal_id"])
    monkeypatch.undo()
    if fate == "late":
        put(undoer, face, new_id)
    elif fate == "deleted":
        del library.people[new_id]
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    [again] = document["restored"]
    assert (again["new_id"] == new_id) is (fate != "deleted")
    assert set(undoer.faces_of(again["new_id"])) == {face, *rest}
    assert undo_marks(undoer, merge) == (document["journal_id"], None)


@pytest.mark.parametrize("loose", [False, True])
def test_a_doubted_face_is_never_sent_however_often_the_undo_is_resumed(undoer: Undoer, loose: bool) -> None:
    source = max(undoer.sources, key=lambda person: len(undoer.faces[person]))
    faces = undoer.loose[:3] if loose else undoer.faces[source]
    merge = undoer.run([], faces) if loose else undoer.run([source])
    first = killed(undoer, merge, nth(moves_face, len(faces)), landed=True)
    back = faces[0]
    put(undoer, back, undoer.anchor)
    for _ in range(3):
        document = undoer.undo(merge)
        reasons = {item["id"]: item["reason"] for item in document["skipped"] if item["kind"] == "face"}
        assert reasons[back] == "maybe_returned"
        assert document["faces_resent"] == 0
        assert owner(undoer, back) == undoer.anchor
        finished, unfinished = undo_marks(undoer, merge)
        assert finished is None and unfinished is not None and unfinished >= first["journal_id"]


def test_a_loose_face_deleted_since_is_no_proof_for_the_ones_sent_before_it(undoer: Undoer) -> None:
    faces = undoer.loose[:3]
    merge = undoer.run([], faces)
    killed(undoer, merge, moves_face, landed=False)
    del undoer.library.face_person[faces[-1]]
    document = undoer.undo(merge)
    assert document["outcome"] == "completed"
    assert document["faces_resent"] == 2
    assert owners(undoer, faces[:2]) == {None}
    assert undo_marks(undoer, merge) == (document["journal_id"], None)


def test_a_late_face_put_back_with_a_face_move_is_left_and_the_undo_ends(undoer: Undoer) -> None:
    merge, _, first, doubted, late = left_in_doubt(undoer)
    new_id = first["restored"][0]["new_id"]
    put(undoer, undoer.loose[0], new_id)
    body = {"person_id": new_id, "face_ids": [late], "target_id": undoer.anchor}
    response = undoer.client.post("/api/face-moves", json=body)
    assert response.status_code == 202, response.text
    assert wait_done(undoer.client, response.json()["run_id"])["outcome"] == "completed"
    document = undoer.undo(merge)
    assert document["outcome"] == "partial"
    reasons = {item["id"]: item["reason"] for item in document["skipped"] if item["kind"] == "face"}
    assert reasons == {late: "moved_since"}
    assert owner(undoer, late) == undoer.anchor
    assert owners(undoer, doubted) == {new_id}
    assert undo_marks(undoer, merge) == (document["journal_id"], None)
    assert undoer.post_undo(merge).status_code == 409


def test_a_face_found_held_stays_as_proof_and_a_face_sent_again_does_not() -> None:
    def run(journal_id: int, held: list[str], recorded: list[str], flying: list[str]) -> state.UndoRow:
        payload = {"anchor_id": "a", "people": [], "held_faces": held, "anchor": {"start_feature_face_id": None}}
        results = {
            "restored": [],
            "failed": [],
            "in_flight": [{"id": face, "kind": "face"} for face in flying],
            "holding": {"id": "h", "face_ids": recorded, "deleted": True},
            "anchor": {"feature_face": "unchanged"},
        }
        return state.UndoRow(journal_id, None, payload, results)

    earlier = read_earlier([run(2, [], [], ["x", "y", "z"]), run(3, ["z"], ["x", "z"], [])])
    assert earlier.loose_unsure == (("y", "z"),)
    assert earlier.released == {"x", "z"}


def test_a_loose_face_recorded_as_released_stays_proof_wherever_it_went(undoer: Undoer) -> None:
    faces = undoer.loose[:3]
    merge = undoer.run([], faces)
    killed(undoer, merge, nth(moves_face, 3), landed=True)
    back, *proof = faces
    put(undoer, back, undoer.anchor)
    undoer.undo(merge)
    other = other_person(undoer)
    for face in proof:
        put(undoer, face, other)
    document = undoer.undo(merge)
    assert {item["id"]: item["reason"] for item in document["skipped"]} == {back: "maybe_returned"} | dict.fromkeys(
        proof, "moved_since"
    )
    assert owner(undoer, back) == undoer.anchor


@pytest.mark.parametrize("by_person", [False, True])
def test_a_face_that_a_later_merge_lists_is_no_proof_for_the_ones_sent_before_it(
    undoer: Undoer, by_person: bool
) -> None:
    faces = undoer.loose[:3]
    merge = undoer.run([], faces)
    killed(undoer, merge, moves_face, landed=False)
    first, second, last = faces
    if by_person:
        other = other_person(undoer)
        put(undoer, last, other)
        later = merge_into(undoer, undoer.anchor, [other])
    else:
        put(undoer, last, None)
        later = undoer.run([], [last])
    assert later["outcome"] == "completed" and owner(undoer, last) == undoer.anchor
    document = undoer.undo(merge)
    assert owners(undoer, [first, second]) == {None}
    assert owner(undoer, last) == undoer.anchor
    assert document["outcome"] == "partial"
    assert [(item["id"], item["reason"]) for item in document["skipped"]] == [(last, "moved_since")]
    assert undo_marks(undoer, merge) == (document["journal_id"], None)
