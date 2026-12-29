"""The merge flow end to end against the stub: validation, modes, chunking, verification, failures, and the journal."""

import dataclasses
import json
import sqlite3
import threading
import uuid
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient
from stub_immich import KeyRecord, StubAsset, StubImmich
from support import KEY, URL, library_stub, make_app, make_env, run_end, user_state
from synthetic import Corpus

from immich_merge import state
from immich_merge.api import Dependencies, create_app
from immich_merge.candidates import CLOSE_MARGIN, Candidate
from immich_merge.config import SettingsStore
from immich_merge.immich_client import BulkIdResult, ImmichClient, ImmichError
from immich_merge.immich_schema import DatabaseStatus
from immich_merge.merge import (
    MERGE,
    DryRunExecutor,
    MergeEnvironment,
    MergeManager,
    MergeRun,
    Run,
    RunKind,
    RunManager,
    RunRefused,
    _initial_results,  # pyright: ignore[reportPrivateUsage]
    _unmerged,  # pyright: ignore[reportPrivateUsage]
)
from immich_merge.state import (
    UserState,
    finish_merge,
    get_merge,
    interrupt_open_merges,
    list_merges,
    save_merge_results,
    start_merge,
)
from immich_merge.workbench import MergeFace, MergePerson, MergeView, Workbench

Doc = dict[str, Any]


class Live:
    """An app over a stub with merges enabled, and the ids a test merges."""

    def __init__(
        self,
        tmp_path: Path,
        corpus: Corpus,
        permissions: list[str] | None = None,
        chunk: int | None = None,
        version: tuple[int, int, int] | None = None,
        allow_untested_version: bool = False,
    ):
        self.tmp_path = tmp_path
        self.corpus = corpus
        self.stub = library_stub(corpus, permissions)
        if version is not None:
            self.stub.version = version
        self.client, self.workbench = make_app(tmp_path, self.stub, allow_untested_version=allow_untested_version)
        changes: dict[str, object] = {"dry_run": False}
        if chunk is not None:
            changes["merge_chunk_size"] = chunk
        assert self.client.put("/api/settings", json=changes).status_code == 200
        self.people = [person.id for person in corpus.assignments.people]
        self.anchor = self.people[0]
        self.sources = self.people[1:]
        face_person = corpus.assignments.face_person
        self.loose = [face for face in corpus.faces.face_ids if face_person.get(face) is None]

    def start(self, people: list[str] | None = None, faces: list[str] | None = None) -> httpx2.Response:
        body = {"anchor_id": self.anchor, "person_ids": people or [], "face_ids": faces or []}
        return self.client.post("/api/merge", json=body)

    def run(self, people: list[str] | None = None, faces: list[str] | None = None) -> Doc:
        response = self.start(people, faces)
        assert response.status_code == 202, response.text
        return wait_done(self.client, response.json()["run_id"])

    def writes(self) -> list[httpx.Request]:
        return [request for request in self.stub.requests if request.method in ("POST", "PUT")]

    def face_owners(self, faces: list[str]) -> set[str | None]:
        view = self.workbench.merge_view([], faces)
        return {view.faces[face].person_id for face in faces}


def wait_done(client: TestClient, run_id: str, timeout: float = 30.0) -> Doc:
    return run_end(lambda: client.get(f"/api/merge/{run_id}").json(), timeout)


def ids_of(items: list[dict[str, str]]) -> list[str]:
    return [item["id"] for item in items]


def merge_calls(stub: StubImmich) -> list[list[str]]:
    return [ids for _, _, ids in stub.merge_calls]


def journal_rows(config_dir: Path) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(config_dir / "state.db")) as conn:
        return conn.execute("SELECT id, outcome, mode, payload_json, results_json FROM merge_journal").fetchall()


def loosen(stub: StubImmich, corpus: Corpus, count: int) -> list[str]:
    """Unassign `count` assigned faces in the stub; answer the first `count` loose faces in corpus order."""
    assert stub.library is not None
    victims = [face for face, owner in stub.library.face_person.items() if owner is not None][:count]
    for face in victims:
        stub.library.face_person[face] = None
    loose = [face for face in corpus.faces.face_ids if stub.library.face_person[face] is None]
    assert len(loose) >= count
    return loose[:count]


def record_flights(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record the in-flight ids of every journal write a run makes, in order."""
    flights: list[list[str]] = []

    def recording(user: UserState, journal_id: int, results: dict[str, Any]) -> None:
        flights.append(ids_of(results["in_flight"]))
        save_merge_results(user, journal_id, results)

    monkeypatch.setattr("immich_merge.state.save_merge_results", recording)
    return flights


def break_journal(monkeypatch: pytest.MonkeyPatch, function: str) -> None:
    """Make one journal function of the state module raise as a full disk would."""

    def refuse(*_args: object) -> None:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(f"immich_merge.state.{function}", refuse)


@pytest.fixture
def live(tmp_path: Path, corpus: Corpus) -> Live:
    return Live(tmp_path, corpus)


def test_120_people_merge_in_three_sequential_chunks(tmp_path: Path, corpus: Corpus) -> None:
    live = Live(tmp_path, corpus)
    live.stub.merge_delay = 0.05
    sources = live.sources[:120]
    before = sum(1 for owner in corpus.assignments.face_person.values() if owner in sources)
    anchor_before = live.workbench.person(live.anchor).face_count
    document = live.run(sources)
    calls = live.stub.merge_calls
    assert [len(ids) for _, _, ids in calls] == [51, 51, 21]
    assert all(ids[0] == live.anchor for _, _, ids in calls)
    assert [ids[1:] for _, _, ids in calls] == [sources[:50], sources[50:100], sources[100:]]
    # A call starts only after the previous one has ended.
    assert all(calls[i + 1][0] >= calls[i][1] for i in range(2))
    assert all(end - start >= 0.05 for start, end, _ in calls)
    assert live.workbench.person(live.anchor).face_count == anchor_before + before
    assert all(source not in {person.id for person in live.workbench.people(limit=500).people} for source in sources)
    assert (document["outcome"], document["mode"], document["state"]) == ("completed", "live", "done")
    assert document["totals"] == {"people": 120, "faces": 0}
    assert document["done"] == {"people_merged": 120, "faces_assigned": 0}
    assert document["chunk"] == {"index": 3, "count": 3}
    assert ids_of(document["merged"]) == sources
    assert document["failed"] == document["not_attempted"] == []
    row = get_merge(user_state(live.tmp_path / "cfg"), int(str(document["journal_id"])))
    assert row is not None
    assert row["outcome"] == "completed"
    assert ids_of(row["results"]["merged"]) == sources
    assert row["finished_at"] == document["finished_at"]


def test_a_source_failing_in_chunk_two_stops_the_run_as_partial(tmp_path: Path, corpus: Corpus) -> None:
    live = Live(tmp_path, corpus)
    sources = live.sources[:120]
    live.stub.merge_fail_ids = {sources[60]}
    document = live.run(sources)
    assert len(live.stub.merge_calls) == 2
    # Immich reported the failure and the re-read agrees with every other answer, so the record is trustworthy.
    assert document["outcome"] == "partial"
    assert document["failed"] == [{"id": sources[60], "kind": "person", "error": "unknown"}]
    assert ids_of(document["merged"]) == [s for s in sources[:100] if s != sources[60]]
    assert ids_of(document["not_attempted"]) == sources[100:]
    assert {item["reason"] for item in document["not_attempted"]} == {"earlier_failure"}
    assert document["done"] == {"people_merged": 99, "faces_assigned": 0}


def vanish(live: Live) -> None:
    """Delete the anchor the way Immich would, unassigning its faces."""
    with live.stub.lock:
        assert live.stub.library is not None
        for face, owner in live.stub.library.face_person.items():
            if owner == live.anchor:
                live.stub.library.face_person[face] = None
        del live.stub.library.people[live.anchor]


def test_the_anchor_vanishing_between_chunks_sends_nothing_more(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = Live(tmp_path, corpus, chunk=2)
    real = live.workbench.merge_view
    reads: list[int] = []

    def watching(people: list[str], faces: list[str], every_face_of: Sequence[str] = ()) -> MergeView:
        # The reads are: the request, before chunk 1, after chunk 1, and before chunk 2.
        reads.append(1)
        if len(reads) == 4:
            vanish(live)
        return real(people, faces, every_face_of=every_face_of)

    monkeypatch.setattr(live.workbench, "merge_view", watching)
    document = live.run(live.sources[:6])
    assert len(live.stub.merge_calls) == 1
    assert document["outcome"] == "failed"
    assert "anchor" in str(document["error"])
    assert ids_of(document["merged"]) == live.sources[:2]
    assert ids_of(document["not_attempted"]) == live.sources[2:6]
    assert {item["reason"] for item in document["not_attempted"]} == {"anchor_gone"}


def test_the_anchor_vanishing_during_a_chunk_fails_that_chunk(tmp_path: Path, corpus: Corpus) -> None:
    live = Live(tmp_path, corpus, chunk=2)
    live.stub.merge_hook = lambda call, phase: vanish(live) if (call, phase) == (1, "after") else None
    document = live.run(live.sources[:6])
    assert len(live.stub.merge_calls) == 1
    assert document["outcome"] == "failed"
    assert ids_of(document["failed"]) == live.sources[:2]
    assert ids_of(document["not_attempted"]) == live.sources[2:6]


@pytest.mark.parametrize("answer", ["missing", "failed"])
def test_a_bad_anchor_result_stops_the_run(tmp_path: Path, corpus: Corpus, answer: str) -> None:
    live = Live(tmp_path, corpus, chunk=2)
    live.stub.merge_anchor_result = answer
    document = live.run(live.sources[:6])
    # The sources merged and would verify, so only the anchor's own result stops the run.
    assert len(live.stub.merge_calls) == 1
    assert document["outcome"] == "failed"
    assert "the anchor's own result" in str(document["error"])
    assert ids_of(document["failed"]) == live.sources[:2]
    assert all(item["error"].startswith("unverified") for item in document["failed"])
    assert ids_of(document["not_attempted"]) == live.sources[2:6]


def test_a_verification_mismatch_stops_the_run(tmp_path: Path, corpus: Corpus) -> None:
    live = Live(tmp_path, corpus, chunk=2)
    live.stub.merge_noop = True
    document = live.run(live.sources[:5])
    assert len(live.stub.merge_calls) == 1
    assert document["outcome"] == "failed"
    assert ids_of(document["failed"]) == live.sources[:2]
    assert all("verification failed" in item["error"] for item in document["failed"])
    assert ids_of(document["not_attempted"]) == live.sources[2:5]
    assert document["merged"] == []


def test_a_loose_face_failure_stops_the_run(live: Live) -> None:
    faces = live.loose[:5]
    live.stub.reassign_fail_ids = {faces[2]}
    document = live.run(faces=faces)
    assert document["outcome"] == "failed"
    assert ids_of(document["merged"]) == faces[:2]
    assert ids_of(document["failed"]) == [faces[2]]
    assert ids_of(document["not_attempted"]) == faces[3:]
    assert live.face_owners(faces[:2]) == {live.anchor}
    assert live.face_owners(faces[2:]) == {None}


def test_loose_faces_verify_in_groups_of_fifty(tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch) -> None:
    stub = library_stub(corpus)
    loose = loosen(stub, corpus, 60)
    client, workbench = make_app(tmp_path, stub)
    client.put("/api/settings", json={"dry_run": False})
    anchor = corpus.assignments.people[0].id
    reads: list[int] = []
    real = workbench.merge_view

    def counting(people: list[str], faces: list[str], every_face_of: Sequence[str] = ()) -> MergeView:
        reads.append(len(faces))
        return real(people, faces, every_face_of=every_face_of)

    monkeypatch.setattr(workbench, "merge_view", counting)
    response = client.post("/api/merge", json={"anchor_id": anchor, "face_ids": loose})
    document = wait_done(client, response.json()["run_id"])
    assert document["outcome"] == "completed"
    assert document["done"] == {"people_merged": 0, "faces_assigned": 60}
    # The request's own read of all 60 comes first, then a read of each group before and after its writes.
    assert [count for count in reads if count] == [60, 50, 50, 10, 10]


def test_loose_faces_are_journaled_once_before_and_once_after_each_group(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = library_stub(corpus)
    loose = loosen(stub, corpus, 60)
    client, _ = make_app(tmp_path, stub)
    client.put("/api/settings", json={"dry_run": False})
    flights = record_flights(monkeypatch)
    response = client.post("/api/merge", json={"anchor_id": corpus.assignments.people[0].id, "face_ids": loose})
    document = wait_done(client, response.json()["run_id"])
    assert document["outcome"] == "completed"
    assert flights == [loose[:50], [], loose[50:], []]


def test_a_face_mismatch_after_a_group_stops_the_run(live: Live) -> None:
    live.stub.reassign_noop = True
    faces = live.loose[:3]
    document = live.run(faces=faces)
    assert document["outcome"] == "failed"
    assert ids_of(document["failed"]) == faces
    assert all("verification failed" in item["error"] for item in document["failed"])


def test_a_face_gone_after_its_call_is_failed_and_the_run_continues(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    faces = live.loose[:3]
    real = live.workbench.merge_view

    def without_second(people: list[str], wanted: list[str], every_face_of: Sequence[str] = ()) -> MergeView:
        view = real(people, wanted, every_face_of=every_face_of)
        if live.writes():
            view = dataclasses.replace(view, faces={k: v for k, v in view.faces.items() if k != faces[1]})
        return view

    monkeypatch.setattr(live.workbench, "merge_view", without_second)
    document = live.run(faces=faces)
    assert document["outcome"] == "partial"
    assert ids_of(document["merged"]) == [faces[0], faces[2]]
    assert ids_of(document["failed"]) == [faces[1]]
    assert document["failed"][0]["error"] == "verification failed: the face no longer exists"


def test_immich_becoming_unreachable_mid_run(tmp_path: Path, corpus: Corpus) -> None:
    live = Live(tmp_path, corpus, chunk=2)

    def hook(call: int, phase: str) -> None:
        if (call, phase) == (1, "after"):
            live.stub.unreachable = True

    live.stub.merge_hook = hook
    document = live.run(live.sources[:6])
    assert document["outcome"] == "failed"
    assert "unreachable" in str(document["error"])
    assert ids_of(document["merged"]) == live.sources[:2]
    # The database re-read shows the second chunk never applied, so it is recorded as failed rather than guessed.
    assert ids_of(document["failed"]) == live.sources[2:4]
    assert ids_of(document["not_attempted"]) == live.sources[4:6]


def test_the_journal_row_exists_before_the_first_merge_request(live: Live) -> None:
    seen: list[tuple[object, ...]] = []

    def hook(call: int, phase: str) -> None:
        if (call, phase) == (1, "before"):
            seen.extend(journal_rows(live.tmp_path / "cfg"))

    live.stub.merge_hook = hook
    sources = live.sources[:3]
    live.run(sources)
    assert len(seen) == 1
    _, outcome, mode, payload, results = seen[0]
    assert (outcome, mode) == (None, "live")
    before = json.loads(str(payload))
    assert [person["id"] for person in before["people"]] == sources
    assert before["anchor_id"] == live.anchor
    assert set(before["people"][0]) == {
        "id",
        "name",
        "birth_date",
        "is_hidden",
        "is_favorite",
        "color",
        "feature_face_id",
        "feature_face_asset_id",
        "face_ids",
    }
    assert before["payload_version"] == 2
    assert before["mode"] == "live"
    # The chunk about to be sent is recorded as in flight.
    assert [item["id"] for item in json.loads(str(results))["in_flight"]] == sources


def test_the_journal_payload_records_the_state_before_any_write(live: Live) -> None:
    person = live.sources[0]
    faces_before = [f for f, owner in live.corpus.assignments.face_person.items() if owner == person]
    loose = live.loose[:2]
    live.run([person], loose)
    ((_, outcome, mode, payload, _),) = journal_rows(live.tmp_path / "cfg")
    before = json.loads(str(payload))
    assert (outcome, mode) == ("completed", "live")
    assert before["people"][0]["face_ids"] == faces_before
    assert [face["id"] for face in before["faces"]] == loose
    assert all(face["asset_id"] for face in before["faces"])
    assert before["assignment_generation"] == 0
    assert before["not_attempted"] == []


def test_the_journal_payload_records_every_field_an_undo_needs(live: Live) -> None:
    library = live.stub.library
    assert library is not None
    anchor = library.people[live.anchor]
    anchor.birth_date, anchor.is_favorite, anchor.color = "1984-03-07", True, "#a1b2c3"
    source = library.people[live.sources[0]]
    source.birth_date, source.is_favorite, source.color = "1991-12-25", True, "#0f0e0d"
    live.run([live.sources[0]])
    ((_, _, _, payload, _),) = journal_rows(live.tmp_path / "cfg")
    before = json.loads(str(payload))
    person = before["people"][0]
    assert (person["birth_date"], person["is_favorite"], person["color"]) == ("1991-12-25", True, "#0f0e0d")
    assert person["feature_face_asset_id"] == library.asset_of_face(source.feature_face_id)
    assert person["feature_face_asset_id"] is not None
    assert before["anchor"] == {
        "id": live.anchor,
        "name": anchor.name,
        "birth_date": "1984-03-07",
        "is_hidden": anchor.is_hidden,
        "is_favorite": True,
        "color": "#a1b2c3",
        "feature_face_id": anchor.feature_face_id,
        "feature_face_asset_id": library.asset_of_face(anchor.feature_face_id),
    }
    assert (before["anchor_id"], before["anchor_name"]) == (live.anchor, anchor.name)


def test_the_journal_records_every_face_of_a_person_not_only_the_store_faces(live: Live) -> None:
    """A hidden face and a face on an archived asset belong to the person, but the store never loads either."""
    person = live.sources[0]
    hidden, archived = "f0f0f0f0-0000-4000-8000-000000000001", "f0f0f0f0-0000-4000-8000-000000000002"
    library = live.stub.library
    assert library is not None
    library.outside_store.update({hidden: person, archived: person})
    store_faces = [f for f, owner in live.corpus.assignments.face_person.items() if owner == person]
    live.run([person])
    ((_, outcome, _, payload, _),) = journal_rows(live.tmp_path / "cfg")
    assert outcome == "completed"
    assert json.loads(str(payload))["people"][0]["face_ids"] == [*store_faces, hidden, archived]
    assert library.outside_store == {hidden: live.anchor, archived: live.anchor}


def test_a_dry_run_setting_makes_no_write_and_ends_simulated(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    client, workbench = make_app(tmp_path, stub)
    anchor, sources = corpus.assignments.people[0].id, [p.id for p in corpus.assignments.people[1:4]]
    loose = [f for f in corpus.faces.face_ids if corpus.assignments.face_person.get(f) is None][:2]
    count = workbench.person(anchor).face_count
    response = client.post("/api/merge", json={"anchor_id": anchor, "person_ids": sources, "face_ids": loose})
    assert response.status_code == 202
    document = wait_done(client, response.json()["run_id"])
    assert (document["mode"], document["outcome"]) == ("dry_run", "simulated")
    assert ids_of(document["merged"]) == [*sources, *loose]
    assert not [r for r in stub.requests if r.method in ("POST", "PUT")]
    assert workbench.person(anchor).face_count == count
    assert all(workbench.person(source) for source in sources)


def test_a_key_without_person_merge_runs_as_a_dry_run(tmp_path: Path, corpus: Corpus) -> None:
    live = Live(tmp_path, corpus, permissions=["person.read", "face.update"])
    document = live.run(live.sources[:3])
    assert (document["mode"], document["outcome"]) == ("dry_run", "simulated")
    assert not live.writes()


def test_assigning_faces_without_face_update_is_refused_before_the_journal(tmp_path: Path, corpus: Corpus) -> None:
    live = Live(tmp_path, corpus, permissions=["person.read", "person.merge"])
    response = live.start(live.sources[:2], live.loose[:1])
    assert response.status_code == 403
    assert "face.update" in response.json()["detail"]
    assert not (tmp_path / "cfg" / "state.db").exists() or list_merges(user_state(tmp_path / "cfg")) == []
    assert not live.writes()
    # The same key may merge people alone.
    assert live.start(live.sources[:2]).status_code == 202


def test_unknown_key_permissions_refuse_a_live_run_before_it_is_classified(live: Live) -> None:
    live.stub.report_permissions = False
    response = live.start(live.sources[:2])
    assert response.status_code == 403
    assert "whether it holds person.merge is unknown" in response.json()["detail"]
    assert not live.writes()
    assert list_merges(user_state(live.tmp_path / "cfg")) == []
    absent = {"anchor_id": str(uuid.uuid4()), "person_ids": live.sources[:2]}
    assert live.client.post("/api/merge", json=absent).status_code == 403
    assert live.client.put("/api/settings", json={"dry_run": True}).status_code == 200
    assert live.client.post("/api/merge", json=absent).status_code == 404
    document = live.run(live.sources[:2])
    assert (document["mode"], document["outcome"]) == ("dry_run", "simulated")


def test_a_failed_permission_read_is_refused_with_502(live: Live) -> None:
    live.stub.fail_routes = {"/api/api-keys/me"}
    response = live.start(live.sources[:2])
    assert response.status_code == 502
    assert not live.writes()
    assert list_merges(user_state(live.tmp_path / "cfg")) == []


def test_gone_and_reassigned_ids_are_not_attempted_and_never_sent(live: Live) -> None:
    assert live.stub.library is not None
    gone_person, gone_face = str(uuid.uuid4()), str(uuid.uuid4())
    taken = live.loose[0]
    live.stub.library.face_person[taken] = live.sources[5]
    kept_person, kept_face = live.sources[0], live.loose[1]
    document = live.run([gone_person, kept_person], [gone_face, taken, kept_face])
    assert document["outcome"] == "partial"
    assert document["not_attempted"] == [
        {"id": gone_person, "kind": "person", "reason": "gone"},
        {"id": gone_face, "kind": "face", "reason": "gone"},
        {"id": taken, "kind": "face", "reason": "assigned_since"},
    ]
    assert ids_of(document["merged"]) == [kept_person, kept_face]
    assert document["totals"] == {"people": 1, "faces": 1}
    assert merge_calls(live.stub) == [[live.anchor, kept_person]]
    put_paths = [r for r in live.writes() if r.method == "PUT"]
    assert [json.loads(r.content)["id"] for r in put_paths] == [kept_face]
    ((_, _, _, payload, _),) = journal_rows(live.tmp_path / "cfg")
    assert len(json.loads(str(payload))["not_attempted"]) == 3


class Pause:
    """Holds the numbered merge request, the first by default, until released, so a test can act mid-run."""

    def __init__(self, stub: StubImmich, call: int = 1) -> None:
        self.call = call
        self.reached = threading.Event()
        self.release = threading.Event()
        stub.merge_hook = self

    def __call__(self, call: int, phase: str) -> None:
        if (call, phase) == (self.call, "before"):
            self.reached.set()
            assert self.release.wait(20)


def test_stop_ends_the_run_after_the_current_chunk(tmp_path: Path, corpus: Corpus) -> None:
    live = Live(tmp_path, corpus, chunk=2)
    pause = Pause(live.stub)
    run_id = live.start(live.sources[:6]).json()["run_id"]
    assert pause.reached.wait(20)
    stopped = live.client.post(f"/api/merge/{run_id}/stop", json={})
    assert stopped.status_code == 200
    pause.release.set()
    document = wait_done(live.client, run_id)
    assert len(live.stub.merge_calls) == 1
    assert document["outcome"] == "stopped"
    assert ids_of(document["merged"]) == live.sources[:2]
    assert ids_of(document["not_attempted"]) == live.sources[2:6]
    assert {item["reason"] for item in document["not_attempted"]} == {"stopped"}


def test_a_second_start_while_one_runs_answers_409(tmp_path: Path, corpus: Corpus) -> None:
    live = Live(tmp_path, corpus)
    pause = Pause(live.stub)
    run_id = live.start(live.sources[:3]).json()["run_id"]
    assert pause.reached.wait(20)
    second = live.start(live.sources[3:5])
    assert second.status_code == 409
    current = live.client.get("/api/merge/current")
    assert current.status_code == 200
    assert (current.json()["run_id"], current.json()["state"]) == (run_id, "running")
    pause.release.set()
    wait_done(live.client, run_id)
    assert live.client.get("/api/merge/current").status_code == 404
    assert len(list_merges(user_state(live.tmp_path / "cfg"))) == 1
    assert live.start(live.sources[3:5]).status_code == 202


def test_startup_marks_open_journal_rows_interrupted(tmp_path: Path, corpus: Corpus) -> None:
    config = tmp_path / "cfg"
    journal_id, _ = start_merge(user_state(config), "a" * 8, {}, "live", {"merged": [{"id": "x", "kind": "person"}]})
    client, _ = make_app(tmp_path, library_stub(corpus))
    row = get_merge(user_state(config), journal_id)
    assert row is not None
    assert (row["outcome"], row["finished_at"] is None) == ("interrupted", False)
    document = client.get(f"/api/merge/{journal_id}").json()
    assert (document["state"], document["outcome"], document["mode"]) == ("done", "interrupted", "live")
    assert document["merged"] == [{"id": "x", "kind": "person"}]
    assert client.get("/api/merge/current").status_code == 404
    assert interrupt_open_merges(config) == 0


def test_an_interrupted_run_names_the_in_flight_and_unsent_people(tmp_path: Path, corpus: Corpus) -> None:
    live = Live(tmp_path, corpus, chunk=2)
    pause = Pause(live.stub, call=2)
    sources = live.sources[:6]
    run_id = live.start(sources).json()["run_id"]
    try:
        assert pause.reached.wait(20)
        running = live.client.get(f"/api/merge/{run_id}").json()
        assert (running["state"], ids_of(running["in_flight"]), ids_of(running["unsent"])) == (
            "running",
            sources[2:4],
            sources[4:],
        )
        restarted, _ = make_app(tmp_path, library_stub(corpus))
        document = restarted.get(f"/api/merge/{run_id}").json()
    finally:
        pause.release.set()
        wait_done(live.client, run_id)
    assert document["outcome"] == "interrupted"
    assert ids_of(document["merged"]) == sources[:2]
    assert ids_of(document["in_flight"]) == sources[2:4]
    assert ids_of(document["unsent"]) == sources[4:]
    assert {item["kind"] for item in document["in_flight"] + document["unsent"]} == {"person"}


def test_an_interrupted_face_group_lists_its_whole_group_in_flight(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = Live(tmp_path, corpus)
    faces = loosen(live.stub, corpus, 51)
    reached = threading.Event()
    release = threading.Event()
    real = ImmichClient.reassign_face

    def reassign(self: ImmichClient, person_id: str, face_id: str) -> dict[str, Any]:
        if face_id == faces[1]:
            reached.set()
            assert release.wait(20)
        return real(self, person_id, face_id)

    monkeypatch.setattr(ImmichClient, "reassign_face", reassign)
    run_id = live.start(faces=faces).json()["run_id"]
    try:
        assert reached.wait(20)
        running = live.client.get(f"/api/merge/{run_id}").json()
        assert (ids_of(running["in_flight"]), ids_of(running["unsent"])) == (faces[:2], faces[2:])
        restarted, _ = make_app(tmp_path, library_stub(corpus))
        document = restarted.get(f"/api/merge/{run_id}").json()
    finally:
        release.set()
        wait_done(live.client, run_id)
    assert document["outcome"] == "interrupted"
    assert (ids_of(document["in_flight"]), ids_of(document["unsent"])) == (faces[:50], faces[50:])
    assert {item["kind"] for item in document["in_flight"] + document["unsent"]} == {"face"}


def test_an_older_run_is_served_from_the_journal(tmp_path: Path, corpus: Corpus) -> None:
    first = Live(tmp_path, corpus)
    document = first.run(first.sources[:3])
    again, _ = make_app(tmp_path, library_stub(corpus))
    assert again.get(f"/api/merge/{document['run_id']}").json() == document


def test_a_finished_run_serves_each_persons_name_and_feature_face_from_the_journal(
    tmp_path: Path, corpus: Corpus
) -> None:
    config = tmp_path / "cfg"
    named, unnamed, faceless = "n" * 8, "u" * 8, "f" * 8
    payload: dict[str, Any] = {
        "people": [
            {"id": named, "name": "Ada Example", "feature_face_id": "face-1", "face_ids": []},
            {"id": unnamed, "name": "", "feature_face_id": "face-2", "face_ids": []},
            {"id": faceless, "name": "Grace Example", "feature_face_id": None, "face_ids": []},
        ]
    }
    merged = [{"id": item, "kind": "person"} for item in (named, unnamed, faceless)]
    journal_id, _ = start_merge(user_state(config), "a" * 8, payload, "live", {})
    finish_merge(user_state(config), journal_id, "completed", {"merged": merged})
    client, _ = make_app(tmp_path, library_stub(corpus))
    document = client.get(f"/api/merge/{journal_id}").json()
    assert document["people"] == [
        {"id": named, "name": "Ada Example", "feature_face_id": "face-1"},
        {"id": unnamed, "name": None, "feature_face_id": "face-2"},
        {"id": faceless, "name": "Grace Example", "feature_face_id": None},
    ]
    assert all("people" not in row for row in client.get("/api/merges").json())


def test_a_run_with_no_readable_payload_serves_no_people(tmp_path: Path, corpus: Corpus) -> None:
    config = tmp_path / "cfg"
    journal_id, _ = start_merge(user_state(config), "a" * 8, {}, "live", {})
    finish_merge(user_state(config), journal_id, "completed", {})
    client, _ = make_app(tmp_path, library_stub(corpus))
    assert client.get(f"/api/merge/{journal_id}").json()["people"] == []


def test_a_live_run_document_lists_the_people_it_merged(live: Live) -> None:
    document = live.run(live.sources[:2])
    assert [item["id"] for item in document["people"]] == live.sources[:2]


def test_history_lists_newest_first_without_the_payload(live: Live) -> None:
    first = live.run(live.sources[:2])
    second = live.run(live.sources[2:4])
    rows = live.client.get("/api/merges").json()
    assert [row["run_id"] for row in rows] == [second["run_id"], first["run_id"]]
    assert all("payload" not in row and "payload_json" not in row for row in rows)
    assert rows[0] == {key: value for key, value in second.items() if key not in ("people", "payload_version")}
    assert [row["run_id"] for row in live.client.get("/api/merges?limit=1").json()] == [second["run_id"]]
    assert live.client.get("/api/merges?limit=0").status_code == 422


def test_a_text_plain_post_is_refused_without_a_journal_row_or_immich_call(live: Live) -> None:
    body = json.dumps({"anchor_id": live.anchor, "person_ids": live.sources[:2], "face_ids": []})
    response = live.client.post("/api/merge", content=body, headers={"content-type": "text/plain"})
    assert response.status_code == 422
    assert live.stub.requests == []
    assert not (live.tmp_path / "cfg" / "state.db").exists() or list_merges(user_state(live.tmp_path / "cfg")) == []
    form = live.client.post("/api/merge", content=body, headers={"content-type": "application/x-www-form-urlencoded"})
    assert form.status_code == 422
    stop = live.client.post("/api/merge/1/stop", content="{}", headers={"content-type": "text/plain"})
    assert stop.status_code == 422
    assert live.stub.requests == []


def test_requests_are_validated(live: Live) -> None:
    people = live.sources[:3]
    upper = people[0].upper()

    def post(body: dict[str, object]) -> httpx2.Response:
        return live.client.post("/api/merge", json=body)

    assert post({"anchor_id": live.anchor}).status_code == 422
    assert post({"anchor_id": live.anchor, "person_ids": [people[0], people[0]]}).status_code == 422
    assert post({"anchor_id": live.anchor, "face_ids": [live.loose[0], live.loose[0]]}).status_code == 422
    assert post({"anchor_id": live.anchor, "person_ids": [live.anchor]}).status_code == 422
    assert post({"anchor_id": live.anchor, "person_ids": ["not-a-uuid"]}).status_code == 422
    assert post({"anchor_id": "x", "person_ids": people}).status_code == 422
    assert post({"person_ids": people}).status_code == 422
    assert post({"anchor_id": live.anchor, "person_ids": people, "extra": 1}).status_code == 422
    assert post({"anchor_id": str(uuid.uuid4()), "person_ids": people}).status_code == 404
    assert not live.writes()
    assert list_merges(user_state(live.tmp_path / "cfg")) == []
    # An uppercase UUID is accepted and recorded in its canonical form.
    document = wait_done(live.client, post({"anchor_id": live.anchor, "person_ids": [upper]}).json()["run_id"])
    assert ids_of(document["merged"]) == [people[0]]


def test_a_merge_before_the_store_is_ready_answers_503(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus), Workbench(None, "reading faces is not built"))
    response = client.post("/api/merge", json={"anchor_id": str(uuid.uuid4()), "person_ids": [str(uuid.uuid4())]})
    assert response.status_code == 503
    assert response.json()["detail"]["state"] == "unconfigured"


def test_unknown_runs_answer_404(live: Live) -> None:
    assert live.client.get("/api/merge/999").status_code == 404
    assert live.client.get("/api/merge/abc").status_code == 404
    assert live.client.post("/api/merge/999/stop", json={}).status_code == 404
    assert live.client.get("/api/merge/current").status_code == 404


def test_stopping_a_finished_run_answers_its_document(live: Live) -> None:
    document = live.run(live.sources[:2])
    stopped = live.client.post(f"/api/merge/{document['run_id']}/stop", json={})
    assert stopped.status_code == 200
    assert stopped.json() == document


def test_merge_view_reports_what_exists_as_of_a_re_read(live: Live) -> None:
    person = live.sources[0]
    faces = [f for f, owner in live.corpus.assignments.face_person.items() if owner == person]
    view = live.workbench.merge_view([person, live.anchor, "missing"], [faces[0], live.loose[0], "missing"])
    assert set(view.people) == {person, live.anchor}
    assert view.people[person].face_ids == tuple(faces)
    assert view.faces[faces[0]].person_id == person
    assert view.faces[live.loose[0]].person_id is None
    assert "missing" not in view.faces
    live.run([person])
    after = live.workbench.merge_view([person, live.anchor], [faces[0]])
    assert set(after.people) == {live.anchor}
    assert after.faces[faces[0]].person_id == live.anchor
    assert after.assignment_generation > view.assignment_generation


def answer_of(call: Callable[..., object], *args: object) -> object:
    """What a call answers, for one declared to answer nothing."""
    return call(*args)


def test_executors() -> None:
    dry = DryRunExecutor()
    assert [(r.id, r.success) for r in dry.merge_people(["a", "b"])] == [("a", True), ("b", True)]
    assert answer_of(dry.reassign_face, "a", "b") is None
    dry.close()


def test_the_client_sends_both_writes_as_the_executor(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    client = ImmichClient(URL, KEY, transport=stub.transport())
    executor = client
    anchor, source = corpus.assignments.people[0].id, corpus.assignments.people[1].id
    assert [(r.id, r.success) for r in executor.merge_people([anchor, source])] == [(anchor, True), (source, True)]
    face = next(f for f in corpus.faces.face_ids if corpus.assignments.face_person.get(f) is None)
    executor.reassign_face(anchor, face)
    assert [(r.method, r.url.path) for r in stub.requests] == [
        ("POST", "/api/people/merge"),
        ("PUT", f"/api/faces/{anchor}"),
    ]
    executor.close()


def test_an_unexpected_failure_ends_the_run_with_the_chunk_unverified(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = Live(tmp_path, corpus, chunk=2)
    real = live.workbench.merge_view
    reads: list[int] = []

    def breaking(people: list[str], faces: list[str], every_face_of: Sequence[str] = ()) -> MergeView:
        reads.append(1)
        if len(reads) == 3:
            raise RuntimeError("the database went away")
        return real(people, faces, every_face_of=every_face_of)

    monkeypatch.setattr(live.workbench, "merge_view", breaking)
    document = live.run(live.sources[:4])
    assert document["outcome"] == "failed"
    assert "RuntimeError: the database went away" in document["error"]
    assert ids_of(document["failed"]) == live.sources[:2]
    assert all(item["error"].startswith("unverified") for item in document["failed"])
    assert ids_of(document["not_attempted"]) == live.sources[2:4]


def test_the_anchor_vanishing_during_a_face_group_fails_the_group(live: Live, monkeypatch: pytest.MonkeyPatch) -> None:
    real = live.workbench.merge_view
    reads: list[int] = []

    def watching(people: list[str], faces: list[str], every_face_of: Sequence[str] = ()) -> MergeView:
        # The reads are: the request, before the group, and after the group.
        reads.append(1)
        if len(reads) == 3:
            vanish(live)
        return real(people, faces, every_face_of=every_face_of)

    monkeypatch.setattr(live.workbench, "merge_view", watching)
    faces = live.loose[:3]
    document = live.run(faces=faces)
    assert document["outcome"] == "failed"
    assert document["merged"] == []
    assert ids_of(document["failed"]) == faces
    assert all(item["error"] == "unverified: the anchor no longer exists" for item in document["failed"])
    assert document["not_attempted"] == []


def test_a_journal_write_failure_at_the_end_is_reported_in_the_document(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    break_journal(monkeypatch, "finish_merge")
    document = live.run(live.sources[:2])
    assert document["outcome"] == "completed"
    assert "The journal could not be written: disk full" in document["error"]


def test_a_journal_write_failure_at_the_start_releases_the_executor(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    break_journal(monkeypatch, "start_merge")
    closed: list[bool] = []
    created: list[ImmichClient] = []
    client, _ = make_app(live.tmp_path / "again", live.stub, created=created)
    client.put("/api/settings", json={"dry_run": False})
    real_close = ImmichClient.close

    def counting_close(self: ImmichClient) -> None:
        closed.append(True)
        real_close(self)

    monkeypatch.setattr(ImmichClient, "close", counting_close)
    with pytest.raises(sqlite3.OperationalError):
        client.post("/api/merge", json={"anchor_id": live.anchor, "person_ids": live.sources[:2]})
    # One client read the permissions, one read the version, and one was built for the executor, and all were closed.
    assert len(closed) == 3


def drop_last_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the client's merge answer omit the last id, as a malformed answer would."""
    real = ImmichClient.merge_people

    def without_last(self: ImmichClient, ids: list[str]) -> list[BulkIdResult]:
        return real(self, ids)[:-1]

    monkeypatch.setattr(ImmichClient, "merge_people", without_last)


def test_an_id_missing_from_immichs_answer_is_failed(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = Live(tmp_path, corpus)
    drop_last_answer(monkeypatch)
    document = live.run(live.sources[:3])
    assert document["failed"] == [{"id": live.sources[2], "kind": "person", "error": "missing from Immich's answer"}]
    assert document["outcome"] == "partial"


@pytest.mark.parametrize(
    ("then", "kept"),
    [("refused", True), ("refused_whole", True), ("emptied", False), ("gone", False), ("no_answer", False)],
)
def test_a_failed_person_is_journaled_as_kept_only_where_immich_answered_and_it_holds_a_face(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch, then: str, kept: bool
) -> None:
    live = Live(tmp_path, corpus)
    library = live.stub.library
    assert library is not None
    source = next(person for person in live.sources if person in library.face_person.values())
    faces = [face for face, owner in library.face_person.items() if owner == source]
    real = ImmichClient.merge_people

    def merge(self: ImmichClient, ids: list[str]) -> list[Any]:
        if then == "refused_whole":
            raise ImmichError("Immich refused the merge", 400)
        if then == "no_answer":
            raise ImmichError("Immich is unreachable: ReadTimeout")
        if then in ("emptied", "gone"):
            library.face_person.update(dict.fromkeys(faces, live.anchor))
        answers = real(self, ids)
        if then == "gone":
            del library.people[source]
        return answers

    monkeypatch.setattr(ImmichClient, "merge_people", merge)
    live.stub.merge_fail_ids = {source}
    document = live.run([source])
    assert [each["id"] for each in document["failed"]] == [source]
    stored = state.get_merge(user_state(tmp_path / "cfg"), document["journal_id"])
    assert stored is not None
    assert stored["results"]["kept"] == ([source] if kept else [])
    assert "kept" not in document
    assert "kept" not in live.client.get(f"/api/merge/{document['run_id']}").json()


def test_stopping_a_run_known_only_to_the_journal_changes_nothing(tmp_path: Path, corpus: Corpus) -> None:
    first = Live(tmp_path, corpus)
    document = first.run(first.sources[:2])
    again, _ = make_app(tmp_path, library_stub(corpus))
    stopped = again.post(f"/api/merge/{document['run_id']}/stop", json={})
    assert stopped.json() == document


def test_unmerged_reports_a_gone_person_whose_faces_are_elsewhere() -> None:
    person = MergePerson("p", None, False, None, ("f1", "f2", "hidden"))
    faces = {"f1": MergeFace("f1", "a", "anchor"), "f2": MergeFace("f2", "a", None)}
    assert _unmerged(person, {}, faces, "anchor") == "1 of its 2 store faces are not on the anchor"
    assert _unmerged(person, {"p": person}, faces, "anchor") == "the person still exists"
    assert _unmerged(person, {}, {"f1": faces["f1"], "f2": MergeFace("f2", "a", "anchor")}, "anchor") is None


def break_reassign(monkeypatch: pytest.MonkeyPatch, face: str, error: Exception, *, apply: bool) -> None:
    """Make the reassignment of one face raise, after Immich applied it or without sending it."""
    real = ImmichClient.reassign_face

    def reassign(self: ImmichClient, person_id: str, face_id: str) -> dict[str, Any]:
        if face_id != face:
            return real(self, person_id, face_id)
        if apply:
            real(self, person_id, face_id)
        raise error

    monkeypatch.setattr(ImmichClient, "reassign_face", reassign)


def test_a_face_call_lost_to_a_transport_error_is_verified_by_the_re_read(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    faces = live.loose[:3]
    break_reassign(monkeypatch, faces[1], ImmichError("Immich is unreachable: ReadTimeout"), apply=True)
    document = live.run(faces=faces)
    assert document["outcome"] == "completed"
    assert ids_of(document["merged"]) == faces
    assert document["failed"] == []
    assert document["not_attempted"] == []
    assert live.face_owners(faces) == {live.anchor}
    assert [json.loads(request.content)["id"] for request in live.writes()] == faces


def test_the_faces_a_transport_error_splits_off_are_journaled_as_a_group_of_their_own(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    faces = live.loose[:3]
    break_reassign(monkeypatch, faces[1], ImmichError("Immich is unreachable: ReadTimeout"), apply=True)
    flights = record_flights(monkeypatch)
    document = live.run(faces=faces)
    assert document["outcome"] == "completed"
    assert flights == [faces, [], faces[2:], []]


def test_a_face_call_lost_to_a_transport_error_that_never_applied_is_failed_by_the_re_read(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    faces = live.loose[:3]
    break_reassign(monkeypatch, faces[1], ImmichError("Immich is unreachable: ReadTimeout"), apply=False)
    document = live.run(faces=faces)
    assert ids_of(document["merged"]) == [faces[0]]
    assert ids_of(document["failed"]) == [faces[1]]
    assert "verification failed" in document["failed"][0]["error"]
    assert document["not_attempted"] == [{"id": faces[2], "kind": "face", "reason": "earlier_failure"}]
    assert "unreachable" in document["error"]


def test_a_face_call_refused_with_a_4xx_is_failed_without_the_re_read(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    faces = live.loose[:3]
    break_reassign(monkeypatch, faces[1], ImmichError("Immich answered HTTP 400", 400), apply=True)
    document = live.run(faces=faces)
    assert ids_of(document["merged"]) == [faces[0]]
    assert document["failed"] == [{"id": faces[1], "kind": "face", "error": "Immich answered HTTP 400"}]


def test_a_face_call_answered_5xx_after_applying_is_verified_by_the_re_read(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    faces = live.loose[:3]
    break_reassign(monkeypatch, faces[1], ImmichError("Immich answered HTTP 500", 500), apply=True)
    document = live.run(faces=faces)
    assert document["outcome"] == "completed"
    assert ids_of(document["merged"]) == faces
    assert document["failed"] == []
    assert document["not_attempted"] == []


def test_a_face_call_answered_5xx_without_applying_is_failed_by_the_re_read(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    faces = live.loose[:3]
    break_reassign(monkeypatch, faces[1], ImmichError("Immich answered HTTP 500", 500), apply=False)
    document = live.run(faces=faces)
    assert document["outcome"] == "failed"
    assert ids_of(document["merged"]) == [faces[0]]
    assert ids_of(document["failed"]) == [faces[1]]
    assert "verification failed" in document["failed"][0]["error"]
    assert document["not_attempted"] == [{"id": faces[2], "kind": "face", "reason": "earlier_failure"}]
    assert "HTTP 500" in document["error"]


def test_a_face_assigned_after_the_request_is_skipped_not_moved(live: Live, monkeypatch: pytest.MonkeyPatch) -> None:
    assert live.stub.library is not None
    faces = live.loose[:3]
    real = live.workbench.merge_view
    reads: list[int] = []

    def watching(people: list[str], wanted: list[str], every_face_of: Sequence[str] = ()) -> MergeView:
        reads.append(1)
        if len(reads) == 2:
            assert live.stub.library is not None
            live.stub.library.face_person[faces[1]] = live.sources[5]
        return real(people, wanted, every_face_of=every_face_of)

    monkeypatch.setattr(live.workbench, "merge_view", watching)
    document = live.run(faces=faces)
    assert document["outcome"] == "partial"
    assert ids_of(document["merged"]) == [faces[0], faces[2]]
    assert document["not_attempted"] == [{"id": faces[1], "kind": "face", "reason": "assigned_since"}]
    assert [json.loads(r.content)["id"] for r in live.writes()] == [faces[0], faces[2]]
    assert live.face_owners([faces[1]]) == {live.sources[5]}


def test_a_face_gone_before_its_group_is_not_attempted(live: Live, monkeypatch: pytest.MonkeyPatch) -> None:
    faces = live.loose[:3]
    real = live.workbench.merge_view
    reads: list[int] = []

    def watching(people: list[str], wanted: list[str], every_face_of: Sequence[str] = ()) -> MergeView:
        reads.append(1)
        view = real(people, wanted, every_face_of=every_face_of)
        if len(reads) == 2:
            view = dataclasses.replace(view, faces={k: v for k, v in view.faces.items() if k != faces[1]})
        return view

    monkeypatch.setattr(live.workbench, "merge_view", watching)
    document = live.run(faces=faces)
    assert document["outcome"] == "partial"
    assert ids_of(document["merged"]) == [faces[0], faces[2]]
    assert document["not_attempted"] == [{"id": faces[1], "kind": "face", "reason": "gone"}]
    assert [json.loads(r.content)["id"] for r in live.writes()] == [faces[0], faces[2]]


def test_an_unexpected_failure_mid_group_fails_only_the_sent_faces(live: Live, monkeypatch: pytest.MonkeyPatch) -> None:
    faces = live.loose[:3]
    break_reassign(monkeypatch, faces[1], RuntimeError("boom"), apply=False)
    document = live.run(faces=faces)
    assert document["outcome"] == "failed"
    assert ids_of(document["failed"]) == faces[:2]
    assert all(item["error"].startswith("unverified") for item in document["failed"])
    assert document["not_attempted"] == [{"id": faces[2], "kind": "face", "reason": "earlier_failure"}]


def test_a_journal_write_failure_before_a_chunk_does_not_fail_the_unsent_chunk(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    break_journal(monkeypatch, "save_merge_results")
    document = live.run(live.sources[:2])
    assert document["outcome"] == "failed"
    assert document["failed"] == []
    assert ids_of(document["not_attempted"]) == live.sources[:2]
    assert not live.writes()


def test_a_journal_write_failure_before_a_face_group_does_not_fail_the_unsent_group(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    break_journal(monkeypatch, "save_merge_results")
    faces = live.loose[:2]
    document = live.run(faces=faces)
    assert document["outcome"] == "failed"
    assert document["failed"] == []
    assert ids_of(document["not_attempted"]) == faces
    assert not live.writes()


def test_a_snapshot_is_done_only_with_an_outcome(live: Live, tmp_path: Path) -> None:
    run = MergeRun(
        journal_id=1,
        started_at="2026-01-01T00:00:00+00:00",
        mode="dry_run",
        anchor_id=live.anchor,
        people=[],
        faces=[],
        not_attempted=[],
        chunk_size=50,
        executor=DryRunExecutor(),
        workbench=live.workbench,
        user=user_state(tmp_path),
    )
    run._finished.set()  # pyright: ignore[reportPrivateUsage]
    document = run.snapshot()
    assert (document["state"], document["outcome"]) == ("running", None)


def test_loose_faces_without_person_merge_run_as_a_dry_run(tmp_path: Path, corpus: Corpus) -> None:
    live = Live(tmp_path, corpus, permissions=["person.read", "face.update"])
    document = live.run(faces=live.loose[:2])
    assert (document["mode"], document["outcome"]) == ("dry_run", "simulated")
    assert live.writes() == []
    assert live.face_owners(live.loose[:2]) == {None}


def test_initial_results_and_a_runs_results_differ_only_by_the_in_flight_key(tmp_path: Path, corpus: Corpus) -> None:
    initial = _initial_results(3, 2, 2, [{"id": "x", "kind": "person", "reason": "gone"}])
    assert list(initial) == [
        "totals",
        "done",
        "chunk",
        "merged",
        "failed",
        "not_attempted",
        "error",
        "anchor_update",
        "kept",
        "in_flight",
    ]
    assert initial["chunk"] == {"index": 0, "count": 2}
    assert initial["in_flight"] == []
    live = Live(tmp_path, corpus)
    document = live.run(live.sources[:2])
    stored = state.get_merge(user_state(tmp_path / "cfg"), document["journal_id"])
    assert stored is not None
    assert list(stored["results"]) == list(initial)[:-1]
    assert "kept" not in document
    shown = {key: value for key, value in stored["results"].items() if key != "kept"}
    assert {key: value for key, value in document.items() if key in initial} == {**shown, "in_flight": []}


def test_an_unreadable_key_refuses_a_live_run_with_a_bad_gateway(live: Live) -> None:
    live.stub.unreachable = True
    response = live.start(live.sources[:2])
    assert response.status_code == 502
    assert response.json()["detail"].startswith("Reading the API key's permissions: ")
    assert list_merges(user_state(live.tmp_path / "cfg")) == []


class ProbeRun(Run):
    """A run of another kind, which holds until released so a test can act while it is active."""

    kind = "probe"

    def __init__(self, journal_id: int, started_at: str, config_dir: Path) -> None:
        super().__init__(journal_id=journal_id, started_at=started_at, mode="dry_run", user=user_state(config_dir))
        self.release = threading.Event()

    def results(self) -> dict[str, Any]:
        with self._lock:
            return {"error": self._error}

    def _fields(self) -> dict[str, Any]:
        return {"probe": True, **self.results()}

    def _execute(self) -> None:
        assert self.release.wait(20)
        self.check_stop()

    def _ended(self) -> str:
        return "completed"

    def _halted(self, reason: str) -> None:
        return None

    def _crashed(self, error: Exception) -> None:
        return None

    def _close(self) -> None:
        return None


def probe_document(_user: UserState, row: dict[str, Any], detail: bool) -> dict[str, Any]:
    return {"probe": True, "detail": detail, **row["results"]}


def probe_sweep(
    _conn: sqlite3.Connection, _owner_id: str, _journal_id: int, _payload: dict[str, Any], results: dict[str, Any]
) -> dict[str, Any]:
    return {**results, "swept": True}


PROBE = RunKind("probe", probe_document, probe_sweep)


def begin_probe(config_dir: Path, runs: list[ProbeRun]) -> ProbeRun:
    journal_id, created = start_merge(user_state(config_dir), None, {}, "dry_run", {"error": None}, kind="probe")
    run = ProbeRun(journal_id, created, config_dir)
    runs.append(run)
    return run


class Kinds:
    """A merge manager and a probe kind sharing one run manager, over a stub whose merges are live."""

    def __init__(self, tmp_path: Path, corpus: Corpus) -> None:
        self.config = tmp_path / "cfg"
        self.stub = library_stub(corpus)
        transport = self.stub.transport()
        workbench = Workbench(self.stub.face_source())
        workbench.load()
        self.runs = RunManager(self.config, [MERGE, PROBE])
        self.merges = MergeManager(
            workbench,
            MergeEnvironment(
                user_state(self.config),
                lambda: (False, 50),
                lambda: ["person.merge", "face.update"],
                lambda: ImmichClient(URL, KEY, transport=transport),
                lambda: None,
                allow_untested_version=True,
            ),
            self.runs,
        )
        people = [person.id for person in corpus.assignments.people]
        self.anchor, self.sources = people[0], people[1:]
        self.probes: list[ProbeRun] = []

    def probe(self) -> dict[str, Any]:
        return self.runs.launch(lambda: begin_probe(self.config, self.probes))

    def finished(self, run_id: str) -> dict[str, Any]:
        return run_end(lambda: self.runs.get(user_state(self.config), run_id))


def test_a_run_of_another_kind_refuses_a_merge_with_409(tmp_path: Path, corpus: Corpus) -> None:
    kinds = Kinds(tmp_path, corpus)
    probe = kinds.probe()
    assert (probe["kind"], probe["state"]) == ("probe", "running")
    try:
        with pytest.raises(RunRefused) as refused:
            kinds.merges.start(kinds.anchor, kinds.sources[:2], [])
        assert (refused.value.status, refused.value.detail) == (409, "A probe run is active")
        current = kinds.runs.current()
        assert current is not None
        assert (current["run_id"], current["kind"]) == (probe["run_id"], "probe")
    finally:
        kinds.probes[0].release.set()
    assert kinds.finished(probe["run_id"])["outcome"] == "completed"
    assert kinds.stub.merge_calls == []
    assert list_merges(user_state(kinds.config)) == []
    merge = kinds.merges.start(kinds.anchor, kinds.sources[:2], [])
    assert kinds.finished(merge["run_id"])["outcome"] == "completed"


def test_a_merge_refuses_a_run_of_another_kind_with_409(tmp_path: Path, corpus: Corpus) -> None:
    kinds = Kinds(tmp_path, corpus)
    pause = Pause(kinds.stub)
    merge = kinds.merges.start(kinds.anchor, kinds.sources[:2], [])
    try:
        assert pause.reached.wait(20)
        with pytest.raises(RunRefused) as refused:
            kinds.probe()
        assert (refused.value.status, refused.value.detail) == (409, "A merge run is active")
        assert kinds.probes == []
        assert list_merges(user_state(kinds.config), kind="probe") == []
    finally:
        pause.release.set()
    assert kinds.finished(merge["run_id"])["outcome"] == "completed"
    assert kinds.merges.get(merge["run_id"]) == kinds.runs.get(user_state(kinds.config), merge["run_id"])
    probe = kinds.probe()
    kinds.probes[0].release.set()
    assert kinds.finished(probe["run_id"])["outcome"] == "completed"


def test_a_run_of_another_kind_is_stopped_and_read_through_the_run_reads(tmp_path: Path, corpus: Corpus) -> None:
    kinds = Kinds(tmp_path, corpus)
    probe = kinds.probe()
    stopping = kinds.runs.stop(user_state(kinds.config), probe["run_id"])
    assert stopping is not None
    assert stopping["kind"] == "probe"
    kinds.probes[0].release.set()
    document = kinds.finished(probe["run_id"])
    assert (document["kind"], document["outcome"], document["probe"]) == ("probe", "stopped", True)
    again = RunManager(kinds.config, [MERGE, PROBE])
    stored = again.get(user_state(kinds.config), probe["run_id"])
    assert stored is not None
    assert (stored["kind"], stored["outcome"], stored["detail"]) == ("probe", "stopped", True)
    listed = again.history(user_state(kinds.config), 10, "probe")
    assert [(row["run_id"], row["detail"]) for row in listed] == [(probe["run_id"], False)]
    assert again.history(user_state(kinds.config), 10, MERGE.name) == []


def test_a_run_of_another_owner_is_unknown_to_the_run_reads(tmp_path: Path, corpus: Corpus) -> None:
    kinds = Kinds(tmp_path, corpus)
    other = UserState(kinds.config, "b2222222-2222-4222-8222-222222222222")
    probe = kinds.probe()
    try:
        assert kinds.runs.get(other, probe["run_id"]) is None
        assert kinds.runs.stop(other, probe["run_id"]) is None
        assert kinds.runs.history(other, 10, "probe") == []
    finally:
        kinds.probes[0].release.set()
    assert kinds.finished(probe["run_id"])["outcome"] == "completed"
    assert kinds.runs.get(other, probe["run_id"]) is None
    assert kinds.runs.history(other, 10, "probe") == []
    assert [row["run_id"] for row in kinds.runs.history(user_state(kinds.config), 10, "probe")] == [probe["run_id"]]


def test_the_startup_sweep_closes_open_rows_of_every_kind(tmp_path: Path, corpus: Corpus) -> None:
    config = tmp_path / "cfg"
    person: dict[str, Any] = {"id": "p1", "name": "", "feature_face_id": None, "face_ids": []}
    merge_id, _ = start_merge(user_state(config), "a" * 8, {"people": [person]}, "live", {})
    probe_id, _ = start_merge(user_state(config), None, {}, "live", {"error": None}, kind="probe")
    unknown_id, _ = start_merge(user_state(config), None, {}, "live", {"done": 1}, kind="unknown")
    runs = RunManager(config, [MERGE, PROBE])
    merge, probe, unknown = (runs.get(user_state(config), str(item)) for item in (merge_id, probe_id, unknown_id))
    assert merge is not None and probe is not None and unknown is not None
    assert [document["outcome"] for document in (merge, probe, unknown)] == ["interrupted"] * 3
    assert merge["unsent"] == [{"id": "p1", "kind": "person"}]
    assert (probe["kind"], probe["swept"]) == ("probe", True)
    assert unknown == {
        "run_id": str(unknown_id),
        "journal_id": unknown_id,
        "kind": "unknown",
        "state": "done",
        "mode": "live",
        "outcome": "interrupted",
        "started_at": unknown["started_at"],
        "finished_at": unknown["finished_at"],
    }
    assert runs.current() is None


def test_each_state_document_carries_its_kind(live: Live) -> None:
    document = live.run(live.sources[:2])
    assert document["kind"] == "merge"
    assert live.client.get(f"/api/merge/{document['run_id']}").json()["kind"] == "merge"
    assert [row["kind"] for row in live.client.get("/api/merges").json()] == ["merge"]


@pytest.mark.undeclared_answer("GET /api/merge/{run_id}")
def test_the_merge_history_lists_merges_only_unless_kind_names_another(live: Live) -> None:
    config = live.tmp_path / "cfg"
    document = live.run(live.sources[:2])
    other_id, _ = start_merge(user_state(config), None, {}, "dry_run", {}, kind="probe")
    finish_merge(user_state(config), other_id, "completed", {})
    assert [row["run_id"] for row in live.client.get("/api/merges").json()] == [document["run_id"]]
    assert [row["run_id"] for row in live.client.get("/api/merges?kind=merge").json()] == [document["run_id"]]
    refused = live.client.get("/api/merges?kind=probe")
    assert (refused.status_code, refused.json()["detail"]) == (422, "probe is not a run kind")
    other = live.client.get(f"/api/merge/{other_id}").json()
    assert (other["kind"], other["outcome"], "anchor_id" in other) == ("probe", "completed", False)


class BrokenProbeRun(ProbeRun):
    """A probe whose named hook raises, as a kind's own code might."""

    def __init__(self, journal_id: int, started_at: str, config_dir: Path, broken: str) -> None:
        super().__init__(journal_id, started_at, config_dir)
        self.broken = broken

    def _execute(self) -> None:
        if self.broken == "crashed":
            assert self.release.wait(20)
            raise RuntimeError("steps broke")
        super()._execute()

    def _halted(self, reason: str) -> None:
        if self.broken == "halted":
            raise RuntimeError("halted broke")

    def _crashed(self, error: Exception) -> None:
        if self.broken == "crashed":
            raise RuntimeError("crashed broke")

    def _close(self) -> None:
        if self.broken == "close":
            raise RuntimeError("close broke")


@pytest.mark.parametrize("broken", ["halted", "crashed", "close"])
def test_a_raising_hook_still_releases_the_run_slot(tmp_path: Path, corpus: Corpus, broken: str) -> None:
    kinds = Kinds(tmp_path, corpus)
    runs: list[BrokenProbeRun] = []

    def begin() -> BrokenProbeRun:
        journal_id, created = start_merge(user_state(kinds.config), None, {}, "dry_run", {"error": None}, kind="probe")
        runs.append(BrokenProbeRun(journal_id, created, kinds.config, broken))
        return runs[-1]

    probe = kinds.runs.launch(begin)
    kinds.runs.stop(user_state(kinds.config), probe["run_id"])
    runs[0].release.set()
    document = kinds.finished(probe["run_id"])
    expected = {
        "halted": ("failed", "RuntimeError: halted broke"),
        "crashed": ("failed", "RuntimeError: steps broke; then RuntimeError: crashed broke"),
        "close": ("stopped", "Releasing the run failed: RuntimeError: close broke"),
    }[broken]
    assert (document["outcome"], document["error"], kinds.runs.current()) == (*expected, None)
    row = get_merge(user_state(kinds.config), int(probe["run_id"]))
    assert row is not None
    assert (row["outcome"], row["results"]["error"]) == expected
    merge = kinds.merges.start(kinds.anchor, kinds.sources[:2], [])
    assert kinds.finished(merge["run_id"])["outcome"] == "completed"


def test_work_holding_the_slot_and_a_run_exclude_each_other_with_409(tmp_path: Path, corpus: Corpus) -> None:
    kinds = Kinds(tmp_path, corpus)
    with kinds.runs.hold("lookup", "item request", "dry_run") as held_id:
        with pytest.raises(RunRefused) as refused:
            kinds.merges.start(kinds.anchor, kinds.sources[:2], [])
        assert (refused.value.status, refused.value.detail) == (409, "An item request is active")
        with pytest.raises(RunRefused) as second, kinds.runs.hold("lookup", "probe request", "live"):
            pass
        assert second.value.detail == "An item request is active"
        held = kinds.runs.current()
        assert held is not None
        assert {key: held[key] for key in ("run_id", "journal_id", "kind", "state", "mode", "outcome", "work")} == {
            "run_id": None,
            "journal_id": None,
            "kind": "lookup",
            "state": "running",
            "mode": "dry_run",
            "outcome": None,
            "work": "item request",
        }
        assert held["started_at"] is not None and held["finished_at"] is None
        assert held_id and held["held_id"] == held_id
    assert kinds.runs.current() is None
    probe = kinds.probe()
    with pytest.raises(RunRefused) as refused, kinds.runs.hold("lookup", "probe request", "live"):
        pass
    assert (refused.value.status, refused.value.detail) == (409, "A probe run is active")
    kinds.probes[0].release.set()
    kinds.finished(probe["run_id"])
    with kinds.runs.hold("lookup", "probe request", "live") as next_id:
        assert next_id != held_id
    merge = kinds.merges.start(kinds.anchor, kinds.sources[:2], [])
    assert kinds.finished(merge["run_id"])["outcome"] == "completed"


ADMIN_KEY = "admin-key"
PAGE = {"ImmichMerge-Client": "page"}


class Recorder:
    """An app that reads every kind of evidence, over a stub that knows each photo of the corpus."""

    def __init__(self, tmp_path: Path, corpus: Corpus, *, dry_run: bool = False, admin: bool = True) -> None:
        self.stub = library_stub(corpus)
        self.stub.keys[ADMIN_KEY] = KeyRecord(["all"], admin=admin)
        for asset in corpus.faces.assets:
            self.stub.assets[asset.id] = StubAsset(size=(400, 300), sha1=f"sha-{asset.id}", exif_orientation="6")
        environment = make_env(tmp_path, admin_api_key=ADMIN_KEY)
        self.config = environment.config_dir
        transport = self.stub.transport()
        self.opened: list[ImmichClient] = []

        def factory(url: str, key: str | None) -> ImmichClient:
            self.opened.append(ImmichClient(url, key, transport=transport))
            return self.opened[-1]

        self.workbench = Workbench(self.stub.face_source())
        self.workbench.load()
        deps = Dependencies(
            env=environment,
            settings=SettingsStore(environment.config_dir),
            client_factory=factory,
            database_check=lambda _url: DatabaseStatus(reachable=True, schema_ok=True),
            workbench=self.workbench,
            orientation_reads=self.stub.suspect_reads(),
        )
        self.client = TestClient(create_app(deps))
        assert self.client.put("/api/settings", json={"dry_run": dry_run}).status_code == 200
        self.anchor = corpus.largest_person[0]
        found = self.workbench.search(self.anchor, 1.0).result.candidates
        self.person = next(each for each in found if each.kind == "person")
        self.face = next(each for each in found if each.kind == "face")

    def post(self, people: list[str], faces: list[str], **extra: object) -> httpx2.Response:
        """The request the page sends."""
        body = {"anchor_id": self.anchor, "person_ids": people, "face_ids": faces, **extra}
        return self.client.post("/api/merge", json=body, headers=PAGE)

    def records(self) -> list[Doc]:
        return state.list_decisions(user_state(self.config), 0, 1000)[0]


@pytest.fixture
def recorder(tmp_path: Path, corpus: Corpus) -> Recorder:
    return Recorder(tmp_path, corpus)


def assert_other_recorded(recorder: Recorder, shown: Candidate, proposed: Doc) -> None:
    """The nearest other named person is recorded with that person's face, whether or not the card warned."""
    other = proposed["other"]
    assert set(other) == {"person_id", "distance", "face"}
    assert other["person_id"] not in (recorder.anchor, shown.id)
    if shown.also_close_to is None:
        assert other["distance"] - shown.best_distance > CLOSE_MARGIN
    else:
        assert other["person_id"] == shown.also_close_to.person_id
        assert other["distance"] == pytest.approx(shown.also_close_to.distance, abs=1e-6)
        assert other["face"]["face_id"] == shown.also_close_to.face_id
    face = recorder.workbench.face(other["face"]["face_id"])
    assert other["face"]["asset_id"] == face.asset_id
    assert other["face"]["sha1"] == f"sha-{face.asset_id}"
    assert other["face"]["box"] == list(face.box)


@pytest.mark.parametrize("decision", ["merge", "dismissal"])
def test_a_decision_records_the_other_person_in_and_out_of_the_margin(
    tmp_path: Path, corpus: Corpus, decision: str
) -> None:
    recorder = Recorder(tmp_path, corpus)
    recorder.anchor = corpus.largest_person[2]
    found = recorder.workbench.search(recorder.anchor, 1.0).result.candidates
    close = next(each for each in found if each.kind == "person" and each.also_close_to is not None)
    clear = next(each for each in found if each.kind == "person" and each.also_close_to is None)
    for shown in (close, clear):
        if decision == "merge":
            wait_done(recorder.client, recorder.post([shown.id], []).json()["run_id"])
        else:
            pair = {"anchor_id": recorder.anchor, "kind": shown.kind, "id": shown.id}
            assert recorder.client.post("/api/dismissals", json=pair, headers=PAGE).status_code == 200
        (record,) = [each for each in recorder.records() if each["detail"].get("candidate_id") == shown.id]
        assert_other_recorded(recorder, shown, record["detail"]["proposed"])


@pytest.mark.parametrize("decision", ["merge", "dismissal"])
def test_a_decision_with_no_other_named_person_records_none(recorder: Recorder, decision: str) -> None:
    library = recorder.stub.library
    assert library is not None
    for person in library.people.values():
        person.name = None
    recorder.workbench.search(recorder.anchor, 1.0)
    shown = recorder.person
    if decision == "merge":
        wait_done(recorder.client, recorder.post([shown.id], []).json()["run_id"])
    else:
        pair = {"anchor_id": recorder.anchor, "kind": shown.kind, "id": shown.id}
        assert recorder.client.post("/api/dismissals", json=pair, headers=PAGE).status_code == 200
    proposed = recorder.records()[0]["detail"]["proposed"]
    assert proposed["distance"] == pytest.approx(shown.best_distance, abs=1e-6)
    assert proposed["other"] is None


def test_a_merge_records_each_item_with_what_was_proposed(recorder: Recorder) -> None:
    found_by = {"source": "candidates", "cap": 0.45}
    response = recorder.post([recorder.person.id], [recorder.face.id], found_by=found_by)
    assert response.status_code == 202, response.text
    document = wait_done(recorder.client, response.json()["run_id"])
    first, second, ended = recorder.records()

    for record, shown in ((first, recorder.person), (second, recorder.face)):
        assert (record["kind"], record["action"], record["client"], record["bulk"]) == ("person", "merge", "page", True)
        assert (record["mode"], record["run_id"]) == ("live", document["journal_id"])
        detail = record["detail"]
        named = (detail["anchor_id"], detail["candidate_kind"], detail["candidate_id"])
        assert named == (recorder.anchor, shown.kind, shown.id)
        proposed = detail["proposed"]
        row = recorder.workbench.face(shown.best_face.id)
        assert proposed["distance"] == pytest.approx(shown.best_distance, abs=1e-6)
        assert (proposed["model"], proposed["default_distance_cap"]) == ("buffalo_l", 0.6)
        assert proposed["found_by"] == found_by
        assert proposed["face"] == {
            "face_id": shown.best_face.id,
            "asset_id": shown.best_face.asset_id,
            "sha1": f"sha-{shown.best_face.asset_id}",
            "exif_orientation": 6,
            "original_width": 400,
            "original_height": 300,
            "box": list(shown.best_face.box),
            "image_width": row.image_width,
            "image_height": row.image_height,
        }
        assert proposed["anchor_face"]["face_id"] == shown.anchor_face_id
        assert_other_recorded(recorder, shown, proposed)
    assert ended["detail"] == {"run_kind": "merge", "outcome": document["outcome"], "not_landed": []}
    assert [call for call, _ in recorder.stub.read_calls].count("photos") == 1


def test_bulk_counts_what_the_request_named_and_not_what_was_eligible(recorder: Recorder) -> None:
    gone = str(uuid.uuid4())
    response = recorder.post([recorder.person.id], [])
    wait_done(recorder.client, response.json()["run_id"])
    response = recorder.post([gone], [recorder.face.id])
    wait_done(recorder.client, response.json()["run_id"])
    merges = [each for each in recorder.records() if each["action"] == "merge"]
    assert [(each["detail"]["candidate_id"], each["bulk"]) for each in merges] == [
        (recorder.person.id, False),
        (recorder.face.id, True),
    ]


def test_a_dry_run_is_recorded_as_one(tmp_path: Path, corpus: Corpus) -> None:
    recorder = Recorder(tmp_path, corpus, dry_run=True)
    wait_done(recorder.client, recorder.post([recorder.person.id], []).json()["run_id"])
    assert [(each["action"], each["mode"]) for each in recorder.records()] == [
        ("merge", "dry_run"),
        ("ended", "dry_run"),
    ]


def test_a_photo_or_model_that_cannot_be_known_is_recorded_as_unknown(tmp_path: Path, corpus: Corpus) -> None:
    recorder = Recorder(tmp_path, corpus, admin=False)
    recorder.stub.assets.clear()
    wait_done(recorder.client, recorder.post([recorder.person.id], []).json()["run_id"])
    proposed = recorder.records()[0]["detail"]["proposed"]
    assert proposed["model"] is None
    assert (proposed["face"]["sha1"], proposed["face"]["original_width"]) == (None, None)
    assert proposed["face"]["face_id"] == recorder.person.best_face.id


@pytest.mark.parametrize("broken", ["photos", "model"])
def test_evidence_that_cannot_be_read_refuses_the_decision_before_anything_is_written(
    recorder: Recorder, broken: str
) -> None:
    if broken == "photos":
        recorder.stub.reads_fail = "the database is gone"
    else:
        recorder.stub.fail_routes.add("/api/admin/config")
    assert recorder.post([recorder.person.id], []).status_code == 502
    pair = {"anchor_id": recorder.anchor, "kind": "person", "id": recorder.person.id}
    assert recorder.client.post("/api/dismissals", json=pair, headers=PAGE).status_code == 502
    assert recorder.records() == []
    assert list_merges(user_state(recorder.config), 10) == []
    assert state.dismissed_for(user_state(recorder.config), recorder.anchor) == []
    assert merge_calls(recorder.stub) == []
    assert recorder.client.get("/api/merge/current").status_code == 404


@pytest.mark.parametrize("broken", ["photos", "model"])
def test_a_merge_refused_for_its_evidence_leaves_the_next_one_free_to_start(recorder: Recorder, broken: str) -> None:
    if broken == "photos":
        recorder.stub.reads_fail = "the database is gone"
    else:
        recorder.stub.fail_routes.add("/api/admin/config")
    assert recorder.post([recorder.person.id], []).status_code == 502
    assert recorder.opened != []
    assert all(client._http.is_closed for client in recorder.opened)  # pyright: ignore[reportPrivateUsage]
    recorder.stub.reads_fail = None
    recorder.stub.fail_routes.clear()

    response = recorder.post([recorder.person.id], [])

    assert response.status_code == 202, response.text
    assert wait_done(recorder.client, response.json()["run_id"])["outcome"] == "completed"
    assert [each["action"] for each in recorder.records()] == ["merge", "ended"]


def test_a_dismissal_records_what_was_proposed(recorder: Recorder) -> None:
    pair = {"anchor_id": recorder.anchor, "kind": "face", "id": recorder.face.id}
    found_by = {"source": "candidates", "cap": 0.5}
    response = recorder.client.post("/api/dismissals", json={**pair, "found_by": found_by}, headers=PAGE)
    assert response.status_code == 200
    (record,) = recorder.records()
    assert (record["action"], record["mode"], record["run_id"]) == ("not_same", None, None)
    proposed = record["detail"]["proposed"]
    assert (proposed["face"]["face_id"], proposed["found_by"]) == (recorder.face.id, found_by)
    assert_other_recorded(recorder, recorder.face, proposed)
