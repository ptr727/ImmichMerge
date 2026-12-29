"""Moving faces between people and undoing it, end to end against the stub."""

import json
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from stub_immich import StubPerson
from support import make_app, user_state
from synthetic import Corpus
from test_merge import wait_done
from test_undo import UNDO_KEYS, Match, Undoer, nth

from immich_merge import state
from immich_merge.export import _assembled  # pyright: ignore[reportPrivateUsage]
from immich_merge.face_store import HOLDING_NAME
from immich_merge.immich_client import ImmichClient, ImmichError
from immich_merge.moves import MoveRun

pytestmark = pytest.mark.filterwarnings(
    "error::pytest.PytestUnhandledThreadExceptionWarning",
    r"ignore:(?s)Exception in thread (face_move|merge).*\nSystemExit\n:pytest.PytestUnhandledThreadExceptionWarning",
)

Doc = dict[str, Any]


class Mover(Undoer):
    """A live harness for face moves."""

    def people_of_size(self, count: int, minimum: int = 3) -> list[str]:
        found = [person for person in self.people if len(self.faces[person]) >= minimum][:count]
        assert len(found) == count
        return found

    def body(
        self,
        person: str,
        faces: list[str],
        target: str | None = None,
        new: str | bool | None = False,
        unassign: bool = False,
    ) -> Doc:
        body: Doc = {"person_id": person, "face_ids": faces}
        if unassign:
            body["unassign"] = True
        if target is not None:
            body["target_id"] = target
        if new is not False:
            body["new_person"] = {"name": new}
        return body

    def post_move(self, person: str, faces: list[str], target: str | None = None, **options: Any) -> httpx2.Response:
        return self.client.post("/api/face-moves", json=self.body(person, faces, target, **options))

    def move(self, person: str, faces: list[str], target: str | None = None, **options: Any) -> Doc:
        response = self.post_move(person, faces, target, **options)
        assert response.status_code == 202, response.text
        return wait_done(self.client, response.json()["run_id"])

    def unassign(self, person: str, faces: list[str]) -> Doc:
        return self.move(person, faces, unassign=True)

    def holding_people(self) -> list[str]:
        return [person for person, record in self.library.people.items() if record.name == HOLDING_NAME]

    def post_back(self, move: Doc) -> httpx2.Response:
        return self.client.post(f"/api/face-moves/{move['run_id']}/undo", json={})

    def back(self, move: Doc) -> Doc:
        response = self.post_back(move)
        assert response.status_code == 202, response.text
        return wait_done(self.client, response.json()["run_id"])

    def owner(self, face: str) -> str | None:
        return self.library.face_person[face]

    def decisions(self) -> list[Doc]:
        decisions: list[Doc] = self.client.get("/api/decisions?limit=1000").json()["decisions"]
        return decisions

    def delete_by_hand(self, person: str) -> None:
        """Delete a person as Immich does, which leaves its faces on no person."""
        del self.library.people[person]
        for face, owner in list(self.library.face_person.items()):
            if owner == person:
                self.library.face_person[face] = None

    def face_writes(self) -> list[str]:
        return [json.loads(request.content)["id"] for request in self.writes_of("PUT") if "/faces/" in request.url.path]


@pytest.fixture
def mover(tmp_path: Path, corpus: Corpus) -> Mover:
    return Mover(tmp_path, corpus)


def reasons(items: list[Doc]) -> dict[str, str]:
    return {item["id"]: item["reason"] for item in items}


def ids(items: list[Doc]) -> list[str]:
    return [item["id"] for item in items]


@pytest.mark.parametrize(
    ("change", "status", "words"),
    [
        ({"person_id": str(uuid.uuid4())}, 404, "not in the face store"),
        ({"target_id": str(uuid.uuid4())}, 404, "not in the face store"),
        ({"target_id": None}, 422, "exactly one"),
        ({"new_person": {"name": "A"}}, 422, "exactly one"),
        ({"unassign": True}, 422, "exactly one"),
        ({"target_id": None, "new_person": {"name": "A"}, "unassign": True}, 422, "exactly one"),
        ({"new_person": {"name": "A"}, "unassign": True}, 422, "exactly one"),
        ({"target_id": "person"}, 422, "already"),
        ({"target_id": None, "new_person": {"name": "  "}}, 422, "empty"),
        ({"face_ids": []}, 422, ""),
        ({"face_ids": [str(uuid.uuid4())] * 501}, 422, ""),
        ({"face_ids": "twice"}, 422, "more than once"),
        ({"face_ids": ["nonsense"]}, 422, ""),
        ({"face_ids": "all"}, 422, "a merge"),
        ({"face_ids": "none"}, 409, "None of these faces"),
    ],
)
def test_a_refused_move_journals_and_writes_nothing(mover: Mover, change: Doc, status: int, words: str) -> None:
    source, target = mover.people_of_size(2)
    face = mover.faces[source][0]
    change = dict(change)
    if change.get("target_id") == "person":
        change["target_id"] = source
    special = {"twice": [face, face], "all": mover.faces[source], "none": [mover.faces[target][0]]}
    if isinstance(change.get("face_ids"), str):
        change["face_ids"] = special[change["face_ids"]]
    response = mover.client.post("/api/face-moves", json={**mover.body(source, [face], target), **change})
    assert response.status_code == status, response.text
    assert words in str(response.json()["detail"])
    assert mover.rows() == []
    assert mover.writes_of("PUT", "POST", "PATCH", "DELETE")[1:] == []
    assert mover.decisions() == []


def test_a_face_the_store_leaves_out_counts_toward_keeping_one_and_is_never_sent(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    hidden = str(uuid.uuid4())
    mover.library.outside_store[hidden] = source
    document = mover.move(source, [*mover.faces[source], hidden], target)
    assert reasons(document["not_attempted"]) == {hidden: "unverifiable"}
    assert sorted(ids(document["moved"])) == sorted(mover.faces[source])
    assert hidden not in mover.face_writes()


@pytest.mark.parametrize(("missing", "new"), [("face.update", False), ("face.update", None), ("person.create", None)])
def test_a_live_move_without_its_permission_is_refused(
    tmp_path: Path, corpus: Corpus, missing: str, new: bool | None
) -> None:
    mover = Mover(tmp_path, corpus, permissions=[name for name in UNDO_KEYS if name != missing])
    source, target = mover.people_of_size(2)
    response = mover.post_move(source, mover.faces[source][:1], target if new is False else None, new=new)
    assert response.status_code == 403
    assert missing in response.json()["detail"]
    assert mover.rows() == []


def test_a_move_to_an_existing_person_needs_no_person_create_and_its_undo_no_delete(
    tmp_path: Path, corpus: Corpus
) -> None:
    mover = Mover(tmp_path, corpus, permissions=[n for n in UNDO_KEYS if n not in ("person.create", "person.delete")])
    source, target = mover.people_of_size(2)
    move = mover.move(source, mover.faces[source][1:2], target)
    assert mover.back(move)["outcome"] == "completed"


def test_a_move_on_an_untested_version_is_refused(tmp_path: Path, corpus: Corpus) -> None:
    mover = Mover(tmp_path, corpus, version=(9, 0, 0))
    source, target = mover.people_of_size(2)
    assert mover.post_move(source, mover.faces[source][:1], target).status_code == 403
    assert mover.rows() == []


def test_a_move_holds_the_run_slot(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    gate, reached = threading.Event(), threading.Event()

    def hold(request: httpx.Request) -> None:
        if request.method == "PUT" and "/faces/" in request.url.path:
            reached.set()
            assert gate.wait(20)

    mover.stub.before = hold
    run_id = mover.post_move(source, mover.faces[source][:1], target).json()["run_id"]
    assert reached.wait(20)
    refused = mover.post_move(source, mover.faces[source][1:2], target)
    assert refused.status_code == 409
    assert refused.json()["detail"] == "A face move run is active"
    assert mover.client.get("/api/merge/current").json()["kind"] == "face_move"
    assert mover.post_back({"run_id": run_id}).status_code == 409
    gate.set()
    wait_done(mover.client, run_id)


def test_a_move_to_an_existing_person_moves_records_and_clears(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    faces = mover.faces[source][:2]
    mover.client.post("/api/confirmations", json={"person_id": source, "face_ids": faces[:1]})
    move = mover.move(source, faces, target)
    assert (move["kind"], move["outcome"], move["target_id"], move["target_created"]) == (
        "face_move",
        "completed",
        target,
        False,
    )
    assert move["done"] == {"faces_moved": 2}
    assert {mover.owner(face) for face in faces} == {target}
    assert state.confirmed_faces(user_state(mover.tmp_path / "cfg"), source) == set()
    payload = state.get_merge_payload(user_state(mover.tmp_path / "cfg"), move["journal_id"])
    assert payload is not None
    assert (payload["source"]["id"], payload["target"]["id"], payload["new_person"]) == (source, target, None)
    assert payload["source"]["feature_face_id"] == mover.faces[source][0]
    assert ids(payload["faces"]) == faces
    assert all(face["asset_id"] for face in payload["faces"])
    records = [item for item in mover.decisions() if item["action"] in ("move", "ended")]
    assert [item["action"] for item in records] == ["move", "move", "ended"]
    detail = records[0]["detail"]
    assert (detail["anchor_id"], detail["candidate_kind"], detail["candidate_id"]) == (source, "face", faces[0])
    assert (detail["target_id"], detail["target_created"], records[0]["bulk"]) == (target, False, True)
    assert detail["proposed"]["face"]["face_id"] == faces[0]
    assert records[2]["detail"] == {"run_kind": "face_move", "outcome": "completed", "not_landed": []}
    listed = mover.client.get("/api/merges?kind=face_move").json()
    assert [item["run_id"] for item in listed] == [move["run_id"]]
    assert "person" not in listed[0]
    read = mover.client.get(f"/api/merge/{move['run_id']}").json()
    assert (read["person"]["id"], read["target"]["id"]) == (source, target)


def test_a_confirmation_after_a_move_and_its_undo_is_recorded_again(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    face = mover.faces[source][1]
    confirm = {"person_id": source, "face_ids": [face]}
    mover.client.post("/api/confirmations", json=confirm)
    mover.back(mover.move(source, [face], target))
    mover.client.post("/api/confirmations", json=confirm)
    actions = [item["action"] for item in mover.decisions() if item["action"] in ("confirm", "move", "unconfirm")]
    assert actions == ["confirm", "move", "confirm"]


@pytest.mark.parametrize("name", ["Somebody", None])
def test_a_move_to_a_new_person_creates_it_and_the_undo_leaves_it_empty(mover: Mover, name: str | None) -> None:
    source = mover.people_of_size(1)[0]
    faces = mover.faces[source][:2]
    move = mover.move(source, faces, new=name)
    target = move["target_id"]
    assert (move["outcome"], move["target_created"]) == ("completed", True)
    assert json.loads(mover.created()[0].content) == ({"name": name} if name else {})
    assert {mover.owner(face) for face in faces} == {target}
    records = [item for item in mover.decisions() if item["action"] == "move"]
    assert [(item["detail"]["target_id"], item["detail"]["target_created"]) for item in records] == [(None, True)] * 2
    assert "Somebody" not in json.dumps(mover.decisions())
    undo = mover.back(move)
    assert (undo["outcome"], undo["target_emptied"], undo["remaining"]) == ("completed", True, 0)
    assert {mover.owner(face) for face in faces} == {source}
    assert target in mover.library.people
    assert mover.writes_of("DELETE") == []
    assert [item["detail"] for item in mover.decisions() if item["action"] == "undo_move"] == [
        {"anchor_id": source, "move_id": move["journal_id"]}
    ]


def test_skipped_faces_of_a_move_name_their_reason(mover: Mover) -> None:
    source, target, other = mover.people_of_size(3)
    moved, gone = mover.faces[other][0], str(uuid.uuid4())
    document = mover.move(source, [mover.faces[source][0], moved, gone], target)
    assert document["outcome"] == "partial"
    assert reasons(document["not_attempted"]) == {moved: "moved_since", gone: "gone"}


@pytest.mark.parametrize(("status", "landed"), [(500, True), (500, False), (400, False)])
def test_a_create_that_fails_sends_no_face(mover: Mover, status: int, landed: bool) -> None:
    source = mover.people_of_size(1)[0]

    def fail(request: httpx.Request) -> httpx.Response | None:
        if (request.method, request.url.path) != ("POST", "/api/people"):
            return None
        if landed:
            mover.library.people[str(uuid.uuid4())] = StubPerson(None, False, None)
        return httpx.Response(status, json={"message": "no"})

    mover.stub.before = fail
    move = mover.move(source, mover.faces[source][:2], new=None)
    mover.stub.before = None
    assert (move["outcome"], move["target_id"], move["target_created"]) == ("failed", None, False)
    (failure,) = move["failed"]
    assert failure["kind"] == "new_person"
    assert ("may have been created" in failure["error"]) is (status == 500)
    assert ("removes such a person at night" in failure["error"]) is (status == 500)
    assert set(reasons(move["not_attempted"]).values()) == {"earlier_failure"}
    assert mover.face_writes() == []
    assert mover.post_back(move).status_code == 409


@pytest.mark.parametrize("landed", [True, False])
def test_a_face_answered_with_a_server_error_is_settled_by_the_reread(mover: Mover, landed: bool) -> None:
    source, target = mover.people_of_size(2)
    faces = mover.faces[source][:2]

    def fail(request: httpx.Request) -> httpx.Response | None:
        if request.method != "PUT" or "/faces/" not in request.url.path:
            return None
        if landed:
            mover.library.face_person[json.loads(request.content)["id"]] = target
        return httpx.Response(500, json={"message": "no"})

    mover.stub.before = fail
    move = mover.move(source, faces, target)
    mover.stub.before = None
    if landed:
        assert (move["outcome"], sorted(ids(move["moved"]))) == ("completed", sorted(faces))
        assert mover.back(move)["outcome"] == "completed"
    else:
        assert (move["outcome"], move["moved"]) == ("failed", [])
        # The call may still land, so the undo looks, and finds the face where it was.
        assert move["failed"][0]["error"].startswith("unverified")
        undo = mover.back(move)
        assert (undo["outcome"], undo["returned"], undo["returned_before"]) == ("completed", [], faces[:1])
    assert {mover.owner(face) for face in faces} == {source}


def test_a_refused_face_is_never_taken_even_when_it_reaches_the_target_another_way(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    first, refused = mover.faces[source][:2]
    mover.stub.reassign_fail_ids = {refused}
    move = mover.move(source, [first, refused], target)
    mover.stub.reassign_fail_ids = set()
    assert (move["outcome"], ids(move["moved"]), ids(move["failed"])) == ("failed", [first], [refused])
    mover.library.face_person[refused] = target
    undo = mover.back(move)
    assert reasons(undo["skipped"]) == {refused: "not_moved"}
    assert (mover.owner(first), mover.owner(refused)) == (source, target)
    assert undo["outcome"] == "completed"
    assert mover.post_back(move).status_code == 409


def test_a_stop_after_the_create_still_sends_the_first_group(mover: Mover, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("immich_merge.moves.FACE_GROUP", 1)
    source = mover.people_of_size(1)[0]
    faces = mover.faces[source][:2]
    gate, reached = threading.Event(), threading.Event()

    def hold(request: httpx.Request) -> None:
        if (request.method, request.url.path) == ("POST", "/api/people"):
            reached.set()
            assert gate.wait(20)

    mover.stub.before = hold
    run_id = mover.post_move(source, faces, new=None).json()["run_id"]
    assert reached.wait(20)
    mover.client.post(f"/api/merge/{run_id}/stop", json={})
    gate.set()
    move = wait_done(mover.client, run_id)
    assert (move["outcome"], ids(move["moved"])) == ("stopped", faces[:1])
    assert move["target_id"] in mover.library.people
    assert reasons(move["not_attempted"]) == {faces[1]: "stopped"}


def test_a_halt_before_the_first_group_leaves_the_new_person_in_the_report(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]

    def vanish(request: httpx.Request, _response: httpx.Response) -> None:
        if (request.method, request.url.path) == ("POST", "/api/people"):
            mover.delete_by_hand(source)

    mover.stub.after = vanish
    move = mover.move(source, mover.faces[source][:2], new=None)
    mover.stub.after = None
    assert (move["outcome"], move["target_created"], move["moved"]) == ("failed", True, [])
    assert move["target_id"] in mover.library.people
    assert set(reasons(move["not_attempted"]).values()) == {"anchor_gone"}
    assert mover.client.get(f"/api/merge/{move['run_id']}").json()["target_id"] == move["target_id"]


def test_a_dry_move_writes_nothing_and_keeps_confirmations(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    faces = mover.faces[source][:2]
    mover.client.post("/api/confirmations", json={"person_id": source, "face_ids": faces[:1]})
    mover.client.put("/api/settings", json={"dry_run": True})
    before = len(mover.writes_of("PUT", "POST", "PATCH", "DELETE"))
    move = mover.move(source, faces, new="Nobody")
    assert (move["mode"], move["outcome"]) == ("dry_run", "simulated")
    assert len(mover.writes_of("PUT", "POST", "PATCH", "DELETE")) == before
    assert state.confirmed_faces(user_state(mover.tmp_path / "cfg"), source) == {faces[0]}
    assert {item["mode"] for item in mover.decisions() if item["action"] in ("move", "ended")} == {"dry_run"}
    assert mover.post_back(move).status_code == 422


def test_a_dry_undo_of_a_live_move_writes_nothing_and_does_not_count(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    face = mover.faces[source][0]
    move = mover.move(source, [face], target)
    mover.client.put("/api/settings", json={"dry_run": True})
    dry = mover.back(move)
    assert (dry["outcome"], dry["cover"]) == ("simulated", "unchanged")
    assert mover.owner(face) == target
    mover.client.put("/api/settings", json={"dry_run": False})
    assert mover.back(move)["outcome"] == "completed"


@pytest.mark.parametrize("run", ["merge", "nothing"])
def test_only_a_move_is_undone_as_a_move(mover: Mover, run: str) -> None:
    document = mover.merged(1, 0)[0] if run == "merge" else {"run_id": "99"}
    assert mover.post_back(document).status_code == 404
    assert mover.post_back({"run_id": "nonsense"}).status_code == 404


def test_a_second_undo_is_refused_even_when_a_face_is_on_the_target_again(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    faces = mover.faces[source][:2]
    move = mover.move(source, faces, target)
    undo = mover.back(move)
    assert mover.client.get(f"/api/merge/{move['run_id']}").json()["undo_run_id"] == undo["journal_id"]
    mover.library.face_person[faces[0]] = target
    refused = mover.post_back(move)
    assert refused.status_code == 409
    assert "already undone" in refused.json()["detail"]


def test_a_partial_undo_runs_again_and_does_what_is_left(mover: Mover) -> None:
    source, target, other = mover.people_of_size(3)
    first, second = mover.faces[source][1:3]
    move = mover.move(source, [first, second], target)
    mover.library.face_person[second] = other
    undo = mover.back(move)
    assert (undo["outcome"], ids(undo["returned"]), undo["remaining"]) == ("partial", [first], 1)
    assert reasons(undo["skipped"]) == {second: "moved_since"}
    assert mover.client.get(f"/api/merge/{move['run_id']}").json()["unfinished_undo_id"] == undo["journal_id"]
    mover.library.face_person[first] = target
    mover.library.face_person[second] = target
    again = mover.back(move)
    assert (again["outcome"], ids(again["returned"]), again["resumes"]) == ("completed", [second], [undo["journal_id"]])
    assert reasons(again["skipped"]) == {first: "already_restored"}
    assert mover.owner(first) == target


def test_an_undo_whose_source_is_gone_recreates_nothing(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    move = mover.move(source, mover.faces[source][:1], target)
    mover.delete_by_hand(source)
    refused = mover.post_back(move)
    assert refused.status_code == 409
    assert "not recreated" in refused.json()["detail"]
    assert mover.created() == []


def test_an_undo_after_the_target_was_merged_away_skips_every_face(mover: Mover) -> None:
    source, target, holder = mover.people_of_size(3)
    faces = mover.faces[source][:2]
    move = mover.move(source, faces, target)
    mover.anchor = holder
    assert mover.run([target])["outcome"] == "completed"
    written = len(mover.face_writes())
    undo = mover.back(move)
    assert set(reasons(undo["skipped"]).values()) == {"moved_since"}
    assert (undo["outcome"], undo["returned"]) == ("partial", [])
    assert len(mover.face_writes()) == written
    assert {mover.owner(face) for face in faces} == {holder}


def test_an_undo_after_the_target_was_deleted_skips_every_face(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    faces = mover.faces[source][:2]
    move = mover.move(source, faces, target)
    mover.stub.requests.clear()
    mover.delete_by_hand(target)
    undo = mover.back(move)
    assert set(reasons(undo["skipped"]).values()) == {"target_gone"}
    assert mover.face_writes() == []


@pytest.mark.parametrize("first_cover", [True, False])
def test_the_cover_is_put_back_only_where_the_move_took_it(mover: Mover, first_cover: bool) -> None:
    source, target = mover.people_of_size(2)
    cover = mover.faces[source][0]
    face = cover if first_cover else mover.faces[source][1]
    move = mover.move(source, [face], target)
    assert (mover.library.people[source].feature_face_id != cover) is first_cover
    undo = mover.back(move)
    assert undo["cover"] == ("restored" if first_cover else "unchanged")
    assert mover.library.people[source].feature_face_id == cover
    assert len(mover.writes_of("PATCH")) == int(first_cover)


def test_person_update_is_asked_for_only_to_put_a_cover_back(tmp_path: Path, corpus: Corpus) -> None:
    mover = Mover(tmp_path, corpus, permissions=[name for name in UNDO_KEYS if name != "person.update"])
    source, target = mover.people_of_size(2)
    cover, other = mover.faces[source][:2]
    assert mover.back(mover.move(source, [other], target))["outcome"] == "completed"
    refused = mover.post_back(mover.move(source, [cover], target))
    assert refused.status_code == 403
    assert "person.update" in refused.json()["detail"]


def test_a_cover_that_failed_is_made_again(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    cover = mover.faces[source][0]
    move = mover.move(source, [cover], target)
    mover.stub.person_fail_methods = {"PATCH"}
    undo = mover.back(move)
    assert (undo["outcome"], undo["cover"]) == ("partial", "failed")
    mover.stub.person_fail_methods = set()
    again = mover.back(move)
    assert (again["outcome"], again["cover"], again["returned"]) == ("completed", "restored", [])
    assert mover.library.people[source].feature_face_id == cover
    assert mover.post_back(move).status_code == 409


def test_moves_undone_newest_first_put_every_cover_back(mover: Mover) -> None:
    source, target = mover.people_of_size(2, 4)
    cover = mover.library.people[source].feature_face_id
    assert cover is not None
    first = mover.move(source, [cover], target)
    left = mover.library.people[source].feature_face_id
    assert left is not None
    assert first["cover_left"] == left
    second = mover.move(source, [left], target)
    assert (mover.back(second)["cover"], mover.library.people[source].feature_face_id) == ("restored", left)
    assert (mover.back(first)["cover"], mover.library.people[source].feature_face_id) == ("restored", cover)


def test_moves_undone_oldest_first_keep_a_cover_of_the_person(mover: Mover) -> None:
    source, target = mover.people_of_size(2, 4)
    cover = mover.library.people[source].feature_face_id
    assert cover is not None
    first = mover.move(source, [cover], target)
    left = mover.library.people[source].feature_face_id
    assert left is not None
    second = mover.move(source, [left], target)
    undo = mover.back(first)
    assert (undo["outcome"], undo["cover"]) == ("completed", "changed_since")
    assert mover.back(second)["cover"] == "restored"
    assert mover.library.people[source].feature_face_id == left
    assert mover.post_back(first).status_code == 409


def test_a_cover_the_user_picked_after_a_move_is_left(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    cover = mover.faces[source][0]
    move = mover.move(source, [cover], target)
    picked = next(face for face in mover.faces[source][1:] if face != move["cover_left"])
    mover.library.people[source].feature_face_id = picked
    undo = mover.back(move)
    assert (undo["outcome"], undo["cover"]) == ("completed", "changed_since")
    assert mover.library.people[source].feature_face_id == picked
    assert mover.writes_of("PATCH") == []
    assert mover.post_back(move).status_code == 409


def test_the_cover_is_left_where_the_move_cannot_say_which_it_left(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    cover, other = mover.faces[source][:2]
    move = killed(
        mover, lambda: mover.post_move(source, [cover, other], target), "face_move", nth(writes, 2), landed=True
    )
    undo = mover.back(move)
    assert (undo["outcome"], undo["cover"]) == ("completed", "maybe_moved")
    assert mover.writes_of("PATCH") == []


def test_a_face_put_back_on_the_target_after_a_cut_off_undo_stays_there(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    faces = mover.faces[source][1:3]
    move = mover.move(source, faces, target)
    killed(mover, lambda: mover.post_back(move), "face_move_undo", nth(writes, 2), landed=True)
    mover.library.face_person[faces[0]] = target
    undo = mover.back(move)
    # A hand change cannot be told from a write that did not land, so the face is neither taken nor called returned.
    assert (undo["returned"], undo["returned_before"], undo["remaining"]) == ([], faces[1:], 1)
    assert (undo["outcome"], reasons(undo["skipped"])[faces[0]]) == ("partial", "moved_since")
    assert mover.owner(faces[0]) == target
    again = mover.back(move)
    assert (again["returned"], again["remaining"], mover.owner(faces[0])) == ([], 1, target)
    assert mover.move(target, faces[:1], source)["outcome"] == "completed"
    assert mover.owner(faces[0]) == source


def test_a_write_that_lands_after_its_call_failed_can_be_undone(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    face = mover.faces[source][1]

    def lose(request: httpx.Request) -> None:
        if request.method == "PUT" and "/faces/" in request.url.path:
            raise httpx.ReadTimeout("lost")

    mover.stub.before = lose
    move = mover.move(source, [face], target)
    mover.stub.before = None
    mover.library.face_person[face] = target
    assert ids(mover.back(move)["returned"]) == [face]
    assert mover.owner(face) == source


@pytest.mark.parametrize("new", [True, False])
def test_a_move_halts_before_it_would_take_the_persons_last_face(
    mover: Mover, monkeypatch: pytest.MonkeyPatch, new: bool
) -> None:
    source, target = mover.people_of_size(2)
    faces = mover.faces[source]
    execute = MoveRun._execute  # pyright: ignore[reportPrivateUsage]

    def after_the_others_left(run: MoveRun) -> None:
        mover.library.face_person[faces[-1]] = target
        execute(run)

    monkeypatch.setattr(MoveRun, "_execute", after_the_others_left)
    move = mover.move(source, faces[:-1], new=None) if new else mover.move(source, faces[:-1], target)
    assert (move["outcome"], move["moved"], move["target_created"]) == ("failed", [], False)
    assert set(reasons(move["not_attempted"]).values()) == {"last_face"}
    assert "no face" in move["error"]
    assert mover.created() == []
    assert mover.face_writes() == []


def test_a_move_halts_between_groups_before_the_persons_last_face(
    mover: Mover, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("immich_merge.moves.FACE_GROUP", 1)
    source, target = mover.people_of_size(2)
    faces = mover.faces[source]

    def leave(request: httpx.Request, _response: httpx.Response) -> None:
        if request.method == "PUT" and "/faces/" in request.url.path:
            mover.stub.after = None
            mover.library.face_person[faces[-1]] = target

    mover.stub.after = leave
    move = mover.move(source, faces[:-1], target)
    assert (move["outcome"], ids(move["moved"])) == ("failed", faces[:-2])
    assert reasons(move["not_attempted"]) == {faces[-2]: "last_face"}
    assert mover.owner(faces[-2]) == source


def killed(mover: Mover, post: Callable[[], httpx2.Response], kind: str, match: Match, *, landed: bool) -> Doc:
    """A run whose process ends at the matching request, before or after Immich applied it, and the app restarted."""

    def die(request: httpx.Request) -> None:
        if match(request):
            raise SystemExit

    mover.stub.before = None if landed else die
    mover.stub.after = (lambda request, _response: die(request)) if landed else None
    run_id = post().json()["run_id"]
    deadline = time.monotonic() + 20
    while any(thread.name == f"{kind}-{run_id}" for thread in threading.enumerate()):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    mover.stub.before = mover.stub.after = None
    mover.client, mover.workbench = make_app(mover.tmp_path, mover.stub)
    document: Doc = mover.client.get(f"/api/merge/{run_id}").json()
    assert document["outcome"] == "interrupted"
    return document


def changes(request: httpx.Request) -> bool:
    """A write of any kind to a person or a face, the delete of a holding person included."""
    return request.method == "DELETE" or writes(request)


def writes(request: httpx.Request) -> bool:
    return request.method in ("POST", "PUT", "PATCH") and request.url.path.startswith(("/api/people", "/api/faces"))


@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize("number", [1, 2, 3])
def test_a_move_cut_off_at_any_write_is_swept_and_undone(mover: Mover, number: int, landed: bool) -> None:
    source = mover.people_of_size(1)[0]
    faces = mover.faces[source][:2]
    people = set(mover.library.people)
    move = killed(
        mover,
        lambda: mover.post_move(source, faces, new="Cut Off"),
        "face_move",
        nth(writes, number),
        landed=landed,
    )
    if number == 1:
        assert move["target_id"] is None
        assert ids(move["unsent"]) == faces
        assert mover.post_back(move).status_code == 409
        assert len(set(mover.library.people) - people) == int(landed)
        return
    assert move["target_id"] in mover.library.people
    assert ids(move["in_flight"]) == faces
    on_target = [face for face in faces if mover.owner(face) == move["target_id"]]
    assert len(on_target) == number - 2 + int(landed)
    if on_target:
        undo = mover.back(move)
        assert ids(undo["returned"]) == on_target
    else:
        undo = mover.back(move)
        assert undo["returned"] == []
    assert {mover.owner(face) for face in faces} == {source}
    assert mover.post_back(move).status_code == 409


@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize("number", [1, 2, 3])
def test_an_undo_cut_off_at_any_write_is_swept_and_run_again(mover: Mover, number: int, landed: bool) -> None:
    source, target = mover.people_of_size(2)
    cover, other = mover.faces[source][:2]
    move = mover.move(source, [cover, other], target)
    killed(mover, lambda: mover.post_back(move), "face_move_undo", nth(writes, number), landed=landed)
    again = mover.post_back(move)
    assert again.status_code == 202, again.text
    assert wait_done(mover.client, again.json()["run_id"])["outcome"] == "completed"
    assert (mover.owner(cover), mover.owner(other)) == (source, source)
    assert mover.library.people[source].feature_face_id == cover
    assert mover.post_back(move).status_code == 409


def test_a_face_found_back_after_a_cut_off_undo_is_never_taken_again(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    faces = mover.faces[source][1:3]
    move = mover.move(source, faces, target)
    killed(mover, lambda: mover.post_back(move), "face_move_undo", nth(writes, 1), landed=True)
    mover.library.face_person[faces[1]] = source
    undo = mover.back(move)
    assert (undo["returned"], sorted(undo["returned_before"]), undo["remaining"]) == ([], sorted(faces), 0)
    mover.library.face_person[faces[0]] = target
    assert mover.post_back(move).status_code == 409


def test_a_later_move_claims_a_face_until_it_is_undone(mover: Mover) -> None:
    first, second, third = mover.people_of_size(3)
    face = mover.faces[first][1]
    older = mover.move(first, [face], second)
    newer = mover.move(second, [face], third)
    mover.library.face_person[face] = second
    skipped = mover.back(older)
    assert reasons(skipped["skipped"]) == {face: "moved_since"}
    mover.library.face_person[face] = third
    assert mover.back(newer)["outcome"] == "completed"
    assert mover.back(older)["outcome"] == "completed"
    assert mover.owner(face) == first


@pytest.mark.parametrize("to_the_target", [True, False])
def test_an_unconfirmed_later_write_claims_only_where_it_was_to_go_to_the_target(
    mover: Mover, to_the_target: bool
) -> None:
    first, second, third, fourth = mover.people_of_size(4)
    face = mover.faces[first][1]
    older = mover.move(first, [face], second)
    if to_the_target:
        # The face leaves the target by hand, and a later move back to it is cut off with its write applied.
        mover.library.face_person[face] = third
        killed(mover, lambda: mover.post_move(third, [face], second), "face_move", nth(writes, 1), landed=True)
    else:
        killed(mover, lambda: mover.post_move(second, [face], fourth), "face_move", nth(writes, 1), landed=False)
    assert mover.owner(face) == second
    undo = mover.back(older)
    if to_the_target:
        assert reasons(undo["skipped"]) == {face: "moved_since"}
        assert mover.owner(face) == second
    else:
        assert ids(undo["returned"]) == [face]
        assert mover.owner(face) == first


def test_a_later_merge_claims_a_face_until_it_is_undone(mover: Mover) -> None:
    first, second, third = mover.people_of_size(3)
    face = mover.faces[first][1]
    move = mover.move(first, [face], second)
    mover.library.face_person[face] = third
    mover.anchor = second
    merge = mover.run([third])
    assert reasons(mover.back(move)["skipped"]) == {face: "moved_since"}
    assert mover.undo(merge)["outcome"] == "completed"
    assert mover.owner(face) not in (first, second)


@pytest.mark.parametrize("undone", [False, True])
def test_the_undo_of_a_merge_leaves_a_face_a_later_move_put_on_the_anchor(mover: Mover, undone: bool) -> None:
    anchor, source, other = mover.people_of_size(3)
    mover.anchor = anchor
    face = mover.faces[source][0]
    merge = mover.run([source])
    out = mover.move(anchor, [face], other)
    back = mover.move(other, [face], anchor)
    if undone:
        assert mover.back(back)["outcome"] == "completed"
        assert mover.back(out)["outcome"] == "completed"
    document = mover.undo(merge)
    restored = {item for entry in document["restored"] for item in entry["face_ids"]}
    assert (face in restored) is undone
    if not undone:
        assert {"id": face, "kind": "face", "person_id": source, "reason": "moved_since"} in document["skipped"]
        assert mover.owner(face) == anchor


def test_the_undo_of_a_merge_skips_a_face_a_later_move_took_off_the_anchor(mover: Mover) -> None:
    anchor, source, other = mover.people_of_size(3)
    mover.anchor = anchor
    face = mover.faces[source][0]
    merge = mover.run([source])
    mover.move(anchor, [face], other)
    document = mover.undo(merge)
    assert {"id": face, "kind": "face", "person_id": source, "reason": "moved_since"} in document["skipped"]
    assert mover.owner(face) == other


def test_a_person_a_move_made_is_not_taken_for_a_lost_create(mover: Mover, monkeypatch: pytest.MonkeyPatch) -> None:
    anchor, source, other = mover.people_of_size(3)
    mover.anchor = anchor
    person = mover.library.people[source]
    person.name, person.is_hidden, person.is_favorite, person.color, person.birth_date = None, False, False, None, None
    merge = mover.run([source])
    original = ImmichClient.create_person

    def lost(self: ImmichClient, fields: dict[str, Any]) -> str:
        raise ImmichError("no answer")

    monkeypatch.setattr(ImmichClient, "create_person", lost)
    assert mover.undo(merge)["outcome"] == "failed"
    monkeypatch.setattr(ImmichClient, "create_person", original)
    made = mover.move(other, mover.faces[other][1:2], new=None)
    mover.back(made)
    document = mover.undo(merge)
    assert document["outcome"] == "completed"
    assert document["restored"][0]["new_id"] != made["target_id"]


def test_the_undo_of_a_merge_leaves_a_face_an_unconfirmed_move_put_on_the_anchor(mover: Mover) -> None:
    anchor, source, other = mover.people_of_size(3)
    mover.anchor = anchor
    face = mover.faces[source][0]
    merge = mover.run([source])
    mover.move(anchor, [face], other)
    killed(mover, lambda: mover.post_move(other, [face], anchor), "face_move", nth(writes, 1), landed=True)
    document = mover.undo(merge)
    assert {"id": face, "kind": "face", "person_id": source, "reason": "moved_since"} in document["skipped"]
    assert mover.owner(face) == anchor


def test_a_cut_off_move_cannot_take_back_what_the_undo_of_an_older_move_returned(mover: Mover) -> None:
    first, second = mover.people_of_size(2)
    face = mover.faces[first][1]
    one = mover.move(first, [face], second)
    two = killed(mover, lambda: mover.post_move(second, [face], first), "face_move", nth(writes, 1), landed=False)
    assert mover.back(one)["outcome"] == "completed"
    undo = mover.back(two)
    assert (undo["returned"], reasons(undo["skipped"])) == ([], {face: "moved_since"})
    assert mover.owner(face) == first


def test_a_cut_off_merge_cannot_take_back_what_the_undo_of_an_older_move_returned(mover: Mover) -> None:
    anchor = mover.people_of_size(1)[0]
    mover.anchor = anchor
    face = mover.faces[anchor][1]
    one = mover.move(anchor, [face], new=None)
    made = one["target_id"]
    merge = killed(mover, lambda: mover.start([made]), "merge", nth(writes, 1), landed=False)
    assert mover.back(one)["outcome"] == "completed"
    document = mover.undo(merge)
    assert [face for entry in document["restored"] for face in entry["face_ids"]] == []
    assert mover.owner(face) == anchor


def test_a_move_takes_back_its_face_once_an_older_undo_skipped_it(mover: Mover) -> None:
    first, second, third = mover.people_of_size(3)
    face = mover.faces[first][1]
    one = mover.move(first, [face], second)
    two = mover.move(second, [face], third)
    assert reasons(mover.back(one)["skipped"]) == {face: "moved_since"}
    assert ids(mover.back(two)["returned"]) == [face]
    assert ids(mover.back(one)["returned"]) == [face]
    assert mover.owner(face) == first


def test_a_resumed_undo_is_not_blocked_by_its_own_run_or_by_the_undo_of_a_newer_one(mover: Mover) -> None:
    first, second, third = mover.people_of_size(3)
    faces = mover.faces[first][1:3]
    one = mover.move(first, faces, second)
    mover.back(mover.move(second, faces, third))
    killed(mover, lambda: mover.post_back(one), "face_move_undo", nth(writes, 2), landed=False)
    undo = mover.back(one)
    assert (undo["outcome"], undo["remaining"]) == ("completed", 0)
    assert {mover.owner(face) for face in faces} == {first}


def test_a_resumed_merge_undo_is_not_blocked_by_the_undo_of_a_newer_move(mover: Mover) -> None:
    anchor, source, other = mover.people_of_size(3)
    mover.anchor = anchor
    faces = mover.faces[source]
    merge = mover.run([source])
    mover.back(mover.move(anchor, faces[:1], other))
    killed(mover, lambda: mover.post_undo(merge), "merge_undo", nth(writes, 3), landed=True)
    document = mover.undo(merge)
    assert document["outcome"] == "completed", document
    (new_id,) = {mover.owner(face) for face in faces}
    assert new_id not in (None, anchor, other)


def test_a_face_an_older_undo_returned_is_skipped_since_the_user_decided_on_it_later(mover: Mover) -> None:
    anchor, source, second, other = mover.people_of_size(4)
    face = mover.faces[source][1]
    owner = mover.library.face_person
    mover.anchor = anchor
    older = mover.run([source])
    owner[face] = None
    mover.anchor = second
    newer = mover.run([other], [face])
    owner[face] = anchor
    assert face in [item for entry in mover.undo(older)["restored"] for item in entry["face_ids"]]
    owner[face] = second
    document = mover.undo(newer)
    assert (document["outcome"], document["done"]["loose_faces_released"]) == ("partial", 0)
    assert owner[face] == second


def refuse_to_answer(mover: Mover, face: str) -> None:
    """Answer the next call that moves the face with a server error, without applying it."""

    def answer(request: httpx.Request) -> httpx.Response | None:
        if request.method == "PUT" and "/faces/" in request.url.path and json.loads(request.content)["id"] == face:
            mover.stub.before = None
            return httpx.Response(502, json={"message": "no answer"})
        return None

    mover.stub.before = answer


def test_a_face_a_newer_move_took_from_the_source_is_not_counted_as_returned(mover: Mover) -> None:
    source, target, third = mover.people_of_size(3)
    face, other = mover.faces[source][1:3]
    one = mover.move(source, [face, other], target)
    killed(mover, lambda: mover.post_back(one), "face_move_undo", nth(writes, 2), landed=True)
    newer = mover.move(source, [face], third)
    resumed = mover.back(one)
    assert (resumed["returned_before"], reasons(resumed["skipped"])[face]) == ([other], "moved_since")
    assert ids(mover.back(newer)["returned"]) == [face]
    assert mover.owner(face) == source


def test_a_face_a_newer_move_put_on_the_source_is_no_proof_of_an_earlier_one(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    face, other = mover.faces[source][1:3]
    one = mover.move(source, [face, other], target)
    killed(mover, lambda: mover.post_back(one), "face_move_undo", nth(writes, 1), landed=False)
    newer = mover.move(target, [other], source)
    assert ids(mover.back(one)["returned"]) == [face]
    assert ids(mover.back(newer)["returned"]) == [other]
    assert ids(mover.back(one)["returned"]) == [other]
    assert (mover.owner(face), mover.owner(other)) == (source, source)


def test_a_face_a_move_put_on_a_restored_person_is_no_proof_of_an_earlier_one(mover: Mover) -> None:
    anchor, source = mover.people_of_size(2)
    mover.anchor = anchor
    faces = mover.faces[source][:3]
    merge = mover.run([source])
    cut = killed(mover, lambda: mover.post_undo(merge), "merge_undo", nth(writes, 2), landed=False)
    restored = cut["restored"][0]["new_id"]
    mover.move(anchor, [faces[-1]], restored)
    mover.undo(merge)
    assert {mover.owner(face) for face in faces} == {restored}


def test_a_cover_the_move_still_shows_is_put_back_though_a_face_is_uncertain(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    cover, other = mover.faces[source][:2]
    refuse_to_answer(mover, other)
    move = mover.move(source, [cover, other], target)
    assert (move["outcome"], mover.library.people[source].feature_face_id) == ("failed", move["cover_left"])
    undo = mover.back(move)
    assert (ids(undo["returned"]), undo["cover"]) == ([cover], "restored")
    assert mover.library.people[source].feature_face_id == cover


def test_a_cover_the_user_picked_asks_for_no_person_update(tmp_path: Path, corpus: Corpus) -> None:
    mover = Mover(tmp_path, corpus, permissions=[name for name in UNDO_KEYS if name != "person.update"])
    source, target = mover.people_of_size(2)
    cover = mover.faces[source][0]
    move = mover.move(source, [cover], target)
    picked = next(face for face in mover.faces[source][1:] if face != move["cover_left"])
    mover.library.people[source].feature_face_id = picked
    assert mover.back(move)["cover"] == "changed_since"


def test_an_unconfirmed_return_by_an_older_move_undo_claims_the_face(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    face = mover.faces[source][1]
    one = mover.move(source, [face], target)
    two = killed(mover, lambda: mover.post_move(target, [face], source), "face_move", nth(writes, 1), landed=False)
    refuse_to_answer(mover, face)
    assert mover.back(one)["outcome"] == "failed"
    mover.library.face_person[face] = source
    assert reasons(mover.back(two)["skipped"]) == {face: "moved_since"}
    assert mover.owner(face) == source


def test_an_unconfirmed_return_by_an_older_merge_undo_claims_the_face(mover: Mover) -> None:
    anchor, source = mover.people_of_size(2)
    mover.anchor = anchor
    face = mover.faces[source][1]
    merge = mover.run([source])
    cut = killed(mover, lambda: mover.post_undo(merge), "merge_undo", nth(writes, 2), landed=False)
    restored = cut["restored"][0]["new_id"]
    move = killed(mover, lambda: mover.post_move(anchor, [face], restored), "face_move", nth(writes, 1), landed=False)
    refuse_to_answer(mover, face)
    mover.undo(merge)
    mover.library.face_person[face] = restored
    assert reasons(mover.back(move)["skipped"]) == {face: "moved_since"}
    assert mover.owner(face) == restored


def test_a_face_an_older_merge_undo_released_is_claimed(mover: Mover) -> None:
    anchor, target = mover.people_of_size(2)
    mover.anchor = anchor
    face = mover.loose[0]
    merge = mover.run([], [face])
    move = killed(mover, lambda: mover.post_move(anchor, [face], target), "face_move", nth(writes, 1), landed=False)
    assert mover.undo(merge)["done"]["loose_faces_released"] == 1
    mover.library.face_person[face] = target
    assert reasons(mover.back(move)["skipped"]) == {face: "moved_since"}
    assert mover.owner(face) == target


def cut_before_it_sent(mover: Mover, faces: list[str], source: str, target: str) -> Doc:
    """A move of the faces whose undo ended before its first write reached Immich."""
    move = mover.move(source, faces, target)
    killed(mover, lambda: mover.post_back(move), "face_move_undo", nth(writes, 1), landed=False)
    return move


@pytest.mark.parametrize("third_person", [False, True])
def test_a_face_a_later_run_of_the_undo_returned_is_no_proof(mover: Mover, third_person: bool) -> None:
    source, target, third = mover.people_of_size(3)
    face, other = mover.faces[source][1:3]
    one = cut_before_it_sent(mover, [face, other], source, target)
    newer = mover.move(target, [face], third if third_person else source)
    assert ids(mover.back(one)["returned"]) == [other]
    assert ids(mover.back(newer)["returned"]) == [face]
    assert ids(mover.back(one)["returned"]) == [face]
    assert (mover.owner(face), mover.owner(other)) == (source, source)


@pytest.mark.parametrize("both", [False, True])
def test_an_unconfirmed_later_move_claims_a_face_that_reached_its_own_target(mover: Mover, both: bool) -> None:
    source, target = mover.people_of_size(2)
    first, face = mover.faces[source][1:3]
    faces = [first, face] if both else [face]
    one = cut_before_it_sent(mover, faces, source, target)
    newer = killed(mover, lambda: mover.post_move(target, [face], source), "face_move", nth(writes, 1), landed=True)
    resumed = mover.back(one)
    assert (reasons(resumed["skipped"])[face], resumed["returned_before"]) == ("moved_since", [])
    assert ids(resumed["returned"]) == faces[:-1]
    assert ids(mover.back(newer)["returned"]) == [face]
    assert ids(mover.back(one)["returned"]) == [face]
    assert {mover.owner(item) for item in faces} == {source}


def test_an_unconfirmed_later_move_to_a_third_person_claims_a_face_that_reached_it(mover: Mover) -> None:
    source, target, third = mover.people_of_size(3)
    face, other = mover.faces[source][1:3]
    one = mover.move(source, [face, other], target)
    killed(mover, lambda: mover.post_back(one), "face_move_undo", nth(writes, 2), landed=True)
    newer = killed(mover, lambda: mover.post_move(source, [face], third), "face_move", nth(writes, 1), landed=True)
    resumed = mover.back(one)
    assert (reasons(resumed["skipped"])[face], resumed["returned_before"]) == ("moved_since", [other])
    assert ids(mover.back(newer)["returned"]) == [face]
    assert mover.owner(face) == source


def test_a_resumed_undo_is_not_blocked_by_an_unsent_move_back_to_the_source(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    face = mover.faces[source][1]
    one = mover.move(source, [face], target)
    killed(mover, lambda: mover.post_move(target, [face], source), "face_move", nth(writes, 1), landed=False)
    killed(mover, lambda: mover.post_back(one), "face_move_undo", nth(writes, 1), landed=True)
    resumed = mover.back(one)
    assert (resumed["outcome"], resumed["returned_before"], resumed["remaining"]) == ("completed", [face], 0)
    assert mover.owner(face) == source


def test_two_undos_do_not_block_each_other_after_an_unanswered_call(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    face = mover.faces[source][1]
    one = mover.move(source, [face], target)
    two = mover.move(target, [face], source)
    refuse_to_answer(mover, face)
    three = mover.move(source, [face], target)
    assert mover.back(two)["outcome"] == "completed"
    assert ids(mover.back(one)["returned"]) == [face]
    assert mover.back(three)["outcome"] == "partial"
    assert mover.owner(face) == source


def left_holding(mover: Mover, source: str, faces: list[str]) -> Doc:
    """An unassigning move whose holding person Immich refused to delete, so that the faces are still on it."""
    mover.stub.person_fail_methods = {"DELETE"}
    move = mover.unassign(source, faces)
    mover.stub.person_fail_methods = set()
    assert move["holding"]["deleted"] is False
    return move


def test_an_unassigning_move_takes_the_faces_off_every_person(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    faces = mover.faces[source][:2]
    mover.client.post("/api/confirmations", json={"person_id": source, "face_ids": faces[:1]})
    move = mover.unassign(source, faces)
    holding = move["target_id"]
    assert (move["outcome"], move["unassign"], move["target_created"]) == ("completed", True, True)
    assert (move["done"], sorted(ids(move["moved"]))) == ({"faces_moved": 2}, sorted(faces))
    assert move["holding"] == {
        "id": holding,
        "faces": 2,
        "deleted": True,
        "delete_sent": True,
        "face_ids": sorted(faces),
    }
    assert [mover.owner(face) for face in faces] == [None, None]
    assert holding not in mover.library.people
    assert json.loads(mover.created()[0].content) == {"name": HOLDING_NAME, "isHidden": True}
    assert state.confirmed_faces(user_state(mover.tmp_path / "cfg"), source) == set()
    assert holding in state.move_created(user_state(mover.tmp_path / "cfg"))
    records = [item for item in mover.decisions() if item["action"] in ("move", "unassign", "ended")]
    assert [item["action"] for item in records] == ["unassign", "unassign", "ended"]
    detail = dict(records[0]["detail"])
    assert detail.pop("proposed")["face"]["face_id"] == faces[0]
    assert detail == {"anchor_id": source, "candidate_kind": "face", "candidate_id": faces[0]}
    assert records[2]["detail"] == {"run_kind": "face_move", "outcome": "completed", "not_landed": []}
    read = mover.client.get(f"/api/merge/{move['run_id']}").json()
    assert (read["target"], read["new_person"], read["holding"]) == (None, None, move["holding"])
    mover.client.post("/api/confirmations", json={"person_id": source, "face_ids": faces[:1]})
    assert len(state.confirmed_faces(user_state(mover.tmp_path / "cfg"), source)) == 0


def test_the_undo_of_an_unassigning_move_puts_the_faces_back(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    cover, other = mover.faces[source][:2]
    move = mover.unassign(source, [cover, other])
    assert mover.library.people[source].feature_face_id != cover
    undo = mover.back(move)
    assert (undo["outcome"], undo["unassign"], undo["remaining"], undo["cover"]) == ("completed", True, 0, "restored")
    assert (sorted(ids(undo["returned"])), undo["target_emptied"]) == (sorted([cover, other]), False)
    assert (mover.owner(cover), mover.owner(other)) == (source, source)
    assert mover.library.people[source].feature_face_id == cover
    assert len(mover.writes_of("DELETE")) == 1
    assert [item["detail"] for item in mover.decisions() if item["action"] == "undo_move"] == [
        {"anchor_id": source, "move_id": move["journal_id"]}
    ]
    assert mover.post_back(move).status_code == 409


def test_a_refusal_to_unassign_every_face_does_not_speak_of_a_merge(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    response = mover.post_move(source, mover.faces[source], unassign=True)
    assert response.status_code == 422
    assert "no face" in response.json()["detail"]
    assert "merge" not in response.json()["detail"]
    assert mover.created() == []


@pytest.mark.parametrize("missing", ["face.update", "person.create", "person.delete"])
def test_an_unassigning_move_without_its_permission_is_refused(tmp_path: Path, corpus: Corpus, missing: str) -> None:
    mover = Mover(tmp_path, corpus, permissions=[name for name in UNDO_KEYS if name != missing])
    source = mover.people_of_size(1)[0]
    response = mover.post_move(source, mover.faces[source][:1], unassign=True)
    assert response.status_code == 403
    assert missing in response.json()["detail"]
    assert mover.rows() == []


def test_the_undo_of_an_unassigning_move_needs_no_permission_to_create_or_delete(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    move = mover.unassign(source, mover.faces[source][1:3])
    for key in mover.stub.keys.values():
        key.permissions = [name for name in key.permissions if name not in ("person.create", "person.delete")]
    assert mover.back(move)["outcome"] == "completed"


def test_a_dry_unassigning_move_writes_nothing_and_keeps_confirmations(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    faces = mover.faces[source][:2]
    mover.client.post("/api/confirmations", json={"person_id": source, "face_ids": faces[:1]})
    mover.client.put("/api/settings", json={"dry_run": True})
    before = len(mover.writes_of("PUT", "POST", "PATCH", "DELETE"))
    move = mover.unassign(source, faces)
    assert (move["mode"], move["outcome"], move["holding"]["deleted"]) == ("dry_run", "simulated", True)
    assert len(mover.writes_of("PUT", "POST", "PATCH", "DELETE")) == before
    assert state.confirmed_faces(user_state(mover.tmp_path / "cfg"), source) == {faces[0]}


def dismissed(mover: Mover, person: str) -> list[str]:
    """The faces the candidate search of a person answers as dismissed."""
    candidates = mover.client.get("/api/candidates", params={"anchor": person, "cap": 0.6}).json()
    return [entry["id"] for entry in candidates["dismissed"] if entry["kind"] == "face"]


def test_an_unassigning_move_dismisses_its_faces_until_it_is_undone(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    faces = mover.faces[source][:2]
    move = mover.unassign(source, faces)
    assert dismissed(mover, source) == sorted(faces)
    stored = state.all_dismissals(user_state(mover.tmp_path / "cfg"))
    assert stored == sorted((source, "face", face) for face in faces)
    mover.back(move)
    assert dismissed(mover, source) == []
    assert [item for item in mover.decisions() if item["action"] in ("not_same", "take_back")] == []


def test_a_dry_move_or_undo_leaves_dismissals_as_they_are(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    faces = mover.faces[source][:2]
    mover.client.put("/api/settings", json={"dry_run": True})
    mover.unassign(source, faces)
    assert dismissed(mover, source) == []
    mover.client.put("/api/settings", json={"dry_run": False})
    move = mover.unassign(source, faces)
    mover.client.put("/api/settings", json={"dry_run": True})
    assert mover.back(move)["mode"] == "dry_run"
    assert dismissed(mover, source) == sorted(faces)


def test_a_move_to_a_person_dismisses_nothing(mover: Mover) -> None:
    source, target = mover.people_of_size(2)[:2]
    mover.move(source, mover.faces[source][:1], target)
    assert dismissed(mover, source) == []


def test_the_undo_of_a_move_keeps_a_dismissal_the_user_stored_before(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    mine, other = mover.faces[source][:2]
    mover.client.post("/api/dismissals", json={"anchor_id": source, "kind": "face", "id": mine})
    mover.back(mover.unassign(source, [mine, other]))
    assert dismissed(mover, source) == [mine]


def test_the_undo_does_not_store_again_a_dismissal_the_user_restored(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    face = mover.faces[source][0]
    move = mover.unassign(source, [face])
    pair = {"anchor_id": source, "kind": "face", "id": face}
    assert mover.client.post("/api/dismissals/clear", json=pair).status_code == 200
    assert [item["action"] for item in mover.decisions() if item["action"] in ("not_same", "take_back")] == [
        "take_back"
    ]
    assert mover.back(move)["outcome"] == "completed"
    assert dismissed(mover, source) == []


def test_the_undo_of_a_move_keeps_a_dismissal_the_user_stored_again(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    face = mover.faces[source][0]
    move = mover.unassign(source, [face])
    mover.client.post("/api/dismissals", json={"anchor_id": source, "kind": "face", "id": face})
    assert [item["action"] for item in mover.decisions() if item["action"] == "not_same"] == ["not_same"]
    mover.back(move)
    assert dismissed(mover, source) == [face]


def test_the_newest_move_of_a_face_owns_its_dismissal(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    face = mover.faces[source][0]
    first = mover.unassign(source, [face])
    mover.library.face_person[face] = source
    second = mover.unassign(source, [face])
    mover.library.face_person[face] = source
    third = mover.unassign(source, [face])
    mover.back(third)
    assert dismissed(mover, source) == []
    mover.back(second)
    mover.back(first)
    assert dismissed(mover, source) == []


def test_the_undo_of_an_older_move_leaves_the_newer_moves_dismissal(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    face = mover.faces[source][0]
    first = mover.unassign(source, [face])
    mover.library.face_person[face] = source
    mover.unassign(source, [face])
    mover.back(first)
    assert dismissed(mover, source) == [face]


def found(mover: Mover, **query: Any) -> tuple[int, list[str]]:
    """The total and the ids of a people search for the holding person's name."""
    page = mover.client.get("/api/people", params={"q": HOLDING_NAME, **query}).json()
    return page["total"], [each["id"] for each in page["people"]]


def others(mover: Mover, person: str) -> set[str]:
    """The other persons that the ranking of a person's faces says they are closest to."""
    faces = mover.client.get(f"/api/people/{person}/outliers").json()["faces"]
    return {face["other"]["person_id"] for face in faces if face["other"] is not None}


def test_a_leftover_holding_person_is_neither_found_nor_suggested_nor_a_target(mover: Mover) -> None:
    source, other = mover.people_of_size(2, 4)[:2]
    holding = left_holding(mover, source, mover.faces[source][:2])["target_id"]
    everyone = mover.client.get("/api/people").json()["total"]
    assert found(mover) == (1, [holding])
    assert found(mover, holding=False) == (0, [])
    assert mover.client.get("/api/people", params={"holding": False}).json()["total"] == everyone - 1
    assert holding not in others(mover, source)

    journaled = len(mover.client.get("/api/merges", params={"kind": "face_move"}).json())
    writes = len(mover.writes_of("PUT", "POST", "PATCH", "DELETE"))
    response = mover.post_move(other, mover.faces[other][:1], holding)
    assert response.status_code == 422
    assert "temporary" in response.json()["detail"]
    assert len(mover.client.get("/api/merges", params={"kind": "face_move"}).json()) == journaled
    assert len(mover.writes_of("PUT", "POST", "PATCH", "DELETE")) == writes

    mover.library.people[holding].name = "A Real Person"
    mover.workbench.merge_view([], [])
    assert holding in others(mover, source)
    assert mover.client.get("/api/people", params={"holding": False}).json()["total"] == everyone
    assert mover.move(other, mover.faces[other][:1], holding)["outcome"] == "completed"


def test_a_holding_person_a_merge_undo_left_is_neither_found_nor_a_target(mover: Mover) -> None:
    merge = mover.run([], mover.loose[:2])
    mover.stub.person_fail_methods = {"DELETE"}
    holding = mover.undo(merge)["holding"]["id"]
    mover.stub.person_fail_methods = set()
    assert found(mover) == (1, [holding])
    assert found(mover, holding=False) == (0, [])
    source = mover.people_of_size(1)[0]
    response = mover.post_move(source, mover.faces[source][:1], holding)
    assert response.status_code == 422
    assert "temporary" in response.json()["detail"]


def candidates(mover: Mover, anchor: str) -> dict[str, Doc]:
    """Every candidate of the anchor at the widest cap, by id."""
    answer = mover.client.get("/api/candidates", params={"anchor": anchor, "cap": 1.0})
    assert answer.status_code == 200, answer.text
    return {each["id"]: each for each in answer.json()["candidates"]}


def also_close(found: dict[str, Doc]) -> set[str]:
    return {each["also_close_to"]["person_id"] for each in found.values() if each["also_close_to"] is not None}


def recorded_other(mover: Mover, anchor: str, face: str) -> str:
    """The other person that the record of dismissing the face for the anchor names."""
    body = {"anchor_id": anchor, "kind": "face", "id": face}
    assert mover.client.post("/api/dismissals", json=body).status_code == 200
    assert mover.client.post("/api/dismissals/clear", json=body).status_code == 200
    records = [each["detail"] for each in mover.decisions() if each["detail"].get("proposed")]
    proposed = [each["proposed"] for each in records if each["candidate_id"] == face]
    person_id: str = proposed[-1]["other"]["person_id"]
    return person_id


def test_a_leftover_holding_person_is_a_candidate_only_of_people_its_faces_did_not_leave(mover: Mover) -> None:
    source, other = mover.people_of_size(2, 4)[:2]
    holding = left_holding(mover, source, mover.faces[source][:2])["target_id"]
    of_source, of_other = candidates(mover, source), candidates(mover, other)
    assert holding not in of_source
    assert holding in of_other
    assert holding not in also_close(of_source) | also_close(of_other)
    beside = mover.faces[source][2]
    assert recorded_other(mover, other, beside) != holding

    mover.library.people[holding].name = "A Real Person"
    of_source, of_other = candidates(mover, source), candidates(mover, other)
    assert holding in of_source
    assert holding in also_close(of_other)
    assert recorded_other(mover, other, beside) == holding


def test_a_holding_person_a_merge_undo_left_is_no_candidate_of_the_merged_person(mover: Mover) -> None:
    merge = mover.run([], mover.loose[:2])
    mover.stub.person_fail_methods = {"DELETE"}
    holding = mover.undo(merge)["holding"]["id"]
    mover.stub.person_fail_methods = set()
    other = next(person for person in mover.people_of_size(2) if person != mover.anchor)
    assert holding not in candidates(mover, mover.anchor)
    assert holding in candidates(mover, other)


def test_a_person_that_only_has_the_holding_name_is_still_a_candidate(mover: Mover) -> None:
    source, named = mover.people_of_size(2, 4)[:2]
    mover.unassign(source, mover.faces[source][:1])
    mover.library.people[named].name = HOLDING_NAME
    assert named in candidates(mover, source)


def test_a_person_that_only_has_the_holding_name_is_still_offered(mover: Mover) -> None:
    source, named = mover.people_of_size(2, 4)[:2]
    mover.library.people[named].name = HOLDING_NAME
    mover.workbench.merge_view([], [])
    assert found(mover, holding=False) == (1, [named])
    assert mover.move(source, mover.faces[source][:1], named)["outcome"] == "completed"


@pytest.mark.parametrize("at", ["create", "face"])
def test_a_stop_still_deletes_the_holding_person(mover: Mover, monkeypatch: pytest.MonkeyPatch, at: str) -> None:
    monkeypatch.setattr("immich_merge.moves.FACE_GROUP", 1)
    source = mover.people_of_size(1)[0]
    faces = mover.faces[source][:2]
    gate, reached = threading.Event(), threading.Event()

    def hold(request: httpx.Request) -> None:
        create = (request.method, request.url.path) == ("POST", "/api/people")
        if create if at == "create" else request.method == "PUT":
            reached.set()
            assert gate.wait(20)

    mover.stub.before = hold
    run_id = mover.post_move(source, faces, unassign=True).json()["run_id"]
    assert reached.wait(20)
    mover.client.post(f"/api/merge/{run_id}/stop", json={})
    gate.set()
    move = wait_done(mover.client, run_id)
    assert (move["outcome"], ids(move["moved"])) == ("stopped", faces[:1])
    assert reasons(move["not_attempted"]) == {faces[1]: "stopped"}
    assert (move["holding"]["deleted"], mover.holding_people()) == (True, [])
    assert (mover.owner(faces[0]), mover.owner(faces[1])) == (None, source)


def test_a_refused_face_still_deletes_the_holding_person(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    first, refused = mover.faces[source][:2]
    mover.stub.reassign_fail_ids = {refused}
    move = mover.unassign(source, [first, refused])
    assert (move["outcome"], move["holding"]["deleted"], mover.holding_people()) == ("failed", True, [])
    assert (mover.owner(first), mover.owner(refused)) == (None, source)


@pytest.mark.parametrize(("status", "landed"), [(500, True), (500, False), (400, False)])
def test_a_holding_create_that_fails_sends_no_face(
    mover: Mover, monkeypatch: pytest.MonkeyPatch, status: int, landed: bool
) -> None:
    source = mover.people_of_size(1)[0]
    faces = mover.faces[source][:2]
    original = ImmichClient.create_person

    def failing(self: ImmichClient, fields: dict[str, Any]) -> str:
        if landed:
            original(self, fields)
        raise ImmichError(f"Immich answered HTTP {status}", status)

    monkeypatch.setattr(ImmichClient, "create_person", failing)
    move = mover.unassign(source, faces)
    assert (move["outcome"], move["target_id"], move["moved"]) == ("failed", None, [])
    assert [(item["kind"], item["id"]) for item in move["failed"]] == [("holding", "holding")]
    assert ("may have been created" in move["failed"][0]["error"]) is (status == 500)
    assert (move["in_flight"], mover.face_writes(), mover.writes_of("DELETE")) == ([], [], [])
    assert {mover.owner(face) for face in faces} == {source}
    assert len(mover.holding_people()) == int(landed)
    assert mover.post_back(move).status_code == 409


@pytest.mark.parametrize(("status", "landed"), [(500, True), (500, False), (400, False)])
def test_a_holding_delete_that_fails_is_decided_by_the_re_read(
    mover: Mover, monkeypatch: pytest.MonkeyPatch, status: int, landed: bool
) -> None:
    source = mover.people_of_size(1)[0]
    faces = mover.faces[source][:2]
    original = ImmichClient.delete_person

    def failing(self: ImmichClient, person_id: str) -> None:
        if landed:
            original(self, person_id)
        raise ImmichError(f"Immich answered HTTP {status}", status)

    monkeypatch.setattr(ImmichClient, "delete_person", failing)
    move = mover.unassign(source, faces)
    held = next(item for item in mover.decisions() if item["action"] == "ended")["detail"]["not_landed"]
    if landed:
        assert (move["outcome"], move["holding"]["deleted"], move["failed"], held) == ("completed", True, [], [])
        assert {mover.owner(face) for face in faces} == {None}
        return
    assert (move["outcome"], move["holding"]["deleted"]) == ("partial", False)
    assert ("holding", move["target_id"]) in [(item["kind"], item["id"]) for item in move["failed"]]
    why = "held" if status == 400 else "failed"
    assert sorted((item["id"], item["why"]) for item in held) == sorted((face, why) for face in faces)
    assert {mover.owner(face) for face in faces} == {move["target_id"]}


def test_a_holding_delete_whose_check_fails_leaves_it_unknown(mover: Mover, monkeypatch: pytest.MonkeyPatch) -> None:
    source = mover.people_of_size(1)[0]
    original = mover.workbench.merge_view

    def failing(*args: Any, **options: Any) -> Any:
        if mover.writes_of("DELETE"):
            raise RuntimeError("no answer")
        return original(*args, **options)

    monkeypatch.setattr(mover.workbench, "merge_view", failing)
    move = mover.unassign(source, mover.faces[source][:2])
    assert (move["outcome"], move["holding"]["deleted"], move["holding"]["delete_sent"]) == ("failed", None, True)
    assert [item["kind"] for item in move["failed"]] == ["holding"]
    assert move["failed"][0]["error"].startswith("unverified")


@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize("number", [1, 2, 3, 4])
def test_an_unassigning_move_cut_off_at_any_write_is_swept_and_undone(mover: Mover, number: int, landed: bool) -> None:
    source = mover.people_of_size(1)[0]
    faces = mover.faces[source][:2]
    move = killed(
        mover, lambda: mover.post_move(source, faces, unassign=True), "face_move", nth(changes, number), landed=landed
    )
    if number == 1:
        assert (move["target_id"], ids(move["unsent"])) == (None, faces)
        assert mover.post_back(move).status_code == 409
        assert len(mover.holding_people()) == int(landed)
        return
    on_none = [face for face in faces if mover.owner(face) is None]
    off = [face for face in faces if mover.owner(face) != source]
    assert len(off) == min(number - 2 + int(landed), 2)
    assert bool(on_none) is (number == 4 and landed)
    undo = mover.back(move)
    assert (undo["outcome"], sorted(ids(undo["returned"])), undo["remaining"]) == ("completed", sorted(off), 0)
    assert {mover.owner(face) for face in faces} == {source}
    assert mover.post_back(move).status_code == 409


@pytest.mark.parametrize("left", [False, True])
@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize("number", [1, 2, 3])
def test_an_undo_of_an_unassigning_move_cut_off_at_any_write_is_run_again(
    mover: Mover, number: int, landed: bool, left: bool
) -> None:
    source = mover.people_of_size(1)[0]
    cover, other = mover.faces[source][:2]
    move = left_holding(mover, source, [cover, other]) if left else mover.unassign(source, [cover, other])
    killed(mover, lambda: mover.post_back(move), "face_move_undo", nth(changes, number), landed=landed)
    again = mover.post_back(move)
    assert again.status_code == 202, again.text
    assert wait_done(mover.client, again.json()["run_id"])["outcome"] == "completed"
    assert (mover.owner(cover), mover.owner(other)) == (source, source)
    assert mover.library.people[source].feature_face_id == cover
    assert mover.post_back(move).status_code == 409


def test_an_undo_moves_the_faces_off_a_left_holding_person_first(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    loose, held = mover.faces[source][1:3]
    move = left_holding(mover, source, [loose, held])
    mover.library.face_person[loose] = None
    before = len(mover.face_writes())
    undo = mover.back(move)
    assert (undo["outcome"], undo["remaining"], undo["target_emptied"]) == ("completed", 0, True)
    assert mover.face_writes()[before:] == [held, loose]
    assert (mover.owner(loose), mover.owner(held)) == (source, source)


@pytest.mark.parametrize("cover_back", [True, False])
def test_a_face_recognition_put_back_on_the_source_is_settled(mover: Mover, cover_back: bool) -> None:
    source = mover.people_of_size(1)[0]
    cover, other = mover.faces[source][:2]
    move = mover.unassign(source, [cover, other])
    back = cover if cover_back else other
    mover.library.face_person[back] = source
    undo = mover.back(move)
    assert (undo["outcome"], undo["remaining"], undo["returned_before"]) == ("completed", 0, [back])
    assert reasons(undo["skipped"]) == {back: "already_restored"}
    assert undo["cover"] == "restored"
    assert mover.post_back(move).status_code == 409


def test_a_face_recognition_put_on_another_person_keeps_the_undo_open(mover: Mover) -> None:
    source, other = mover.people_of_size(2)
    face, returned = mover.faces[source][1:3]
    move = mover.unassign(source, [face, returned])
    mover.library.face_person[face] = other
    undo = mover.back(move)
    assert (undo["outcome"], ids(undo["returned"]), undo["remaining"]) == ("partial", [returned], 1)
    assert reasons(undo["skipped"]) == {face: "moved_since"}
    mover.library.face_person[face] = None
    assert ids(mover.back(move)["returned"]) == [face]


def test_an_unassigned_face_the_store_does_not_hold_is_unverifiable(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    face = mover.faces[source][1]
    move = mover.unassign(source, [face])
    del mover.library.face_person[face]
    assert reasons(mover.back(move)["skipped"]) == {face: "unverifiable"}


def test_a_newer_move_claims_an_unassigned_face(mover: Mover) -> None:
    source, target, third = mover.people_of_size(3)
    face = mover.faces[source][1]
    older = mover.unassign(source, [face])
    mover.library.face_person[face] = target
    newer = mover.move(target, [face], third)
    mover.library.face_person[face] = None
    assert reasons(mover.back(older)["skipped"]) == {face: "moved_since"}
    assert mover.owner(face) is None
    mover.library.face_person[face] = third
    assert mover.back(newer)["outcome"] == "completed"
    mover.library.face_person[face] = None
    assert ids(mover.back(older)["returned"]) == [face]


def test_a_newer_merge_that_assigned_an_unassigned_face_claims_it(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    face = mover.faces[source][1]
    move = mover.unassign(source, [face])
    mover.anchor = target
    merge = mover.run([], [face])
    mover.library.face_person[face] = None
    assert reasons(mover.back(move)["skipped"]) == {face: "moved_since"}
    mover.library.face_person[face] = target
    assert mover.undo(merge)["outcome"] == "completed"
    assert ids(mover.back(move)["returned"]) == [face]


def test_a_cut_off_unassign_cannot_take_back_what_the_undo_of_an_older_move_returned(mover: Mover) -> None:
    source, target = mover.people_of_size(2)
    face = mover.faces[source][1]
    older = mover.move(source, [face], target)
    newer = killed(
        mover, lambda: mover.post_move(target, [face], unassign=True), "face_move", nth(changes, 2), landed=False
    )
    assert ids(mover.back(older)["returned"]) == [face]
    mover.library.face_person[face] = None
    assert reasons(mover.back(newer)["skipped"]) == {face: "moved_since"}
    assert mover.owner(face) is None


def test_an_unconfirmed_later_unassign_claims_the_face_it_released(mover: Mover) -> None:
    source, other = mover.people_of_size(2)
    face = mover.faces[source][1]
    older = mover.unassign(source, [face])
    mover.library.face_person[face] = other
    newer = killed(
        mover, lambda: mover.post_move(other, [face], unassign=True), "face_move", nth(changes, 2), landed=True
    )
    mover.delete_by_hand(mover.holding_people()[0])
    assert reasons(mover.back(older)["skipped"]) == {face: "moved_since"}
    assert ids(mover.back(newer)["returned"]) == [face]
    assert mover.owner(face) == other


def test_an_unconfirmed_unassign_holds_the_undo_of_an_older_unconfirmed_move_open(mover: Mover) -> None:
    source, target = mover.people_of_size(2, 5)
    face = mover.faces[source][1]
    move = killed(mover, lambda: mover.post_move(source, [face], target), "face_move", nth(changes, 1), landed=True)
    unassign = killed(
        mover, lambda: mover.post_move(target, [face], unassign=True), "face_move", nth(changes, 2), landed=True
    )
    mover.delete_by_hand(mover.holding_people()[0])
    assert mover.owner(face) is None

    first = mover.back(move)
    assert (first["outcome"], reasons(first["skipped"])) == ("partial", {face: "moved_since"})
    mover.back(unassign)
    assert mover.owner(face) == target
    assert mover.back(move)["outcome"] == "completed"
    assert mover.owner(face) == source


def test_an_unconfirmed_later_unassign_claims_a_face_still_on_the_same_source(mover: Mover) -> None:
    source = mover.people_of_size(1)[0]
    face = mover.faces[source][1]
    older = mover.unassign(source, [face])
    mover.library.face_person[face] = source
    killed(mover, lambda: mover.post_move(source, [face], unassign=True), "face_move", nth(changes, 2), landed=False)
    assert reasons(mover.back(older)["skipped"]) == {face: "moved_since"}


@pytest.mark.parametrize("loose", [False, True])
def test_the_undo_of_a_merge_skips_a_face_unassigned_since(mover: Mover, loose: bool) -> None:
    anchor, source = mover.people_of_size(2)
    mover.anchor = anchor
    face = mover.loose[0] if loose else mover.faces[source][1]
    merge = mover.run([source], [face] if loose else [])
    mover.unassign(anchor, [face])
    document = mover.undo(merge)
    assert reasons(document["skipped"])[face] == "moved_since"
    assert mover.owner(face) is None


def test_a_face_unassigned_since_is_no_proof_that_a_cut_off_release_landed_the_one_before(mover: Mover) -> None:
    anchor = mover.people_of_size(1)[0]
    mover.anchor = anchor
    merge = mover.run([], mover.loose[:2])
    cut = killed(mover, lambda: mover.post_undo(merge), "merge_undo", nth(changes, 2), landed=False)
    first, second = ids(cut["in_flight"])
    mover.unassign(anchor, [second])
    document = mover.undo(merge)
    assert first not in reasons(document["skipped"])
    assert mover.owner(first) is None


def test_an_unassign_undo_leaves_a_face_an_older_merge_undo_may_have_released(mover: Mover) -> None:
    anchor = mover.people_of_size(1)[0]
    mover.anchor = anchor
    face = mover.loose[0]
    merge = mover.run([], [face])
    move = mover.unassign(anchor, [face])
    mover.library.face_person[face] = anchor
    killed(mover, lambda: mover.post_undo(merge), "merge_undo", nth(changes, 2), landed=True)
    mover.delete_by_hand(mover.holding_people()[0])
    assert reasons(mover.back(move)["skipped"]) == {face: "moved_since"}
    assert mover.owner(face) is None


@pytest.mark.parametrize(("method", "assembled"), [("POST", True), ("DELETE", False)])
def test_an_unassign_that_failed_keeps_a_person_assembled_only_while_the_face_stays_on_it(
    mover: Mover, method: str, assembled: bool
) -> None:
    source, target = mover.people_of_size(2)
    face = mover.faces[source][1]
    mover.move(source, [face], target)
    mover.stub.person_fail_methods = {method}
    mover.unassign(target, [face])
    assert (mover.owner(face) == target) is assembled
    faces = mover.workbench.export_view([], [face]).faces
    assert (target in _assembled(mover.decisions(), faces)) is assembled


@pytest.mark.parametrize("gone", [False, True])
def test_a_face_unassigned_before_a_cut_off_release_is_still_its_proof(mover: Mover, gone: bool) -> None:
    anchor = mover.people_of_size(1)[0]
    mover.anchor = anchor
    first, second = mover.loose[:2]
    merge = mover.run([], [first, second])
    mover.unassign(anchor, [second])
    mover.library.face_person[second] = anchor
    cut = killed(mover, lambda: mover.post_undo(merge), "merge_undo", nth(changes, 3), landed=True)
    assert ids(cut["in_flight"]) == [first, second]
    if gone:
        mover.delete_by_hand(mover.holding_people()[0])
    mover.library.face_person[first] = anchor
    assert reasons(mover.undo(merge)["skipped"])[first] == "maybe_returned"
    assert mover.owner(first) == anchor


def test_an_unassign_undo_ends_where_an_older_merge_undo_was_to_release_a_face_on_the_source(mover: Mover) -> None:
    anchor = mover.people_of_size(1)[0]
    mover.anchor = anchor
    face, other = mover.loose[:2]
    merge = mover.run([], [face, other])
    move = mover.unassign(anchor, [face])
    mover.library.face_person[face] = anchor
    cut = killed(mover, lambda: mover.post_undo(merge), "merge_undo", nth(changes, 3), landed=True)
    assert ids(cut["in_flight"]) == [face, other]
    mover.library.face_person[face] = anchor
    assert (mover.back(move)["outcome"], mover.post_back(move).status_code) == ("completed", 409)


def test_a_merge_undo_cut_off_before_a_release_and_the_unassign_undo_both_finish(mover: Mover) -> None:
    anchor = mover.people_of_size(1)[0]
    mover.anchor = anchor
    face = mover.loose[0]
    merge = mover.run([], [face])
    move = mover.unassign(anchor, [face])
    mover.library.face_person[face] = anchor
    killed(mover, lambda: mover.post_undo(merge), "merge_undo", nth(changes, 2), landed=False)
    mover.back(move)
    mover.undo(merge)
    assert (mover.post_back(move).status_code, mover.post_undo(merge).status_code) == (409, 409)


def test_a_face_a_run_recorded_stays_proof_though_a_later_move_unassigned_it(mover: Mover) -> None:
    anchor = mover.people_of_size(1)[0]
    mover.anchor = anchor
    first, second = mover.loose[:2]
    merge = mover.run([], [first, second])
    killed(mover, lambda: mover.post_undo(merge), "merge_undo", nth(changes, 3), landed=True)
    mover.library.face_person[first] = anchor
    mover.undo(merge)
    mover.library.face_person[second] = anchor
    mover.unassign(anchor, [second])
    assert reasons(mover.undo(merge)["skipped"])[first] == "maybe_returned"
    assert mover.owner(first) == anchor
