"""Naming or hiding a merge's target after the merge, and the undo that reverses exactly what the run set."""

import json
import sqlite3
import threading
from contextlib import closing
from typing import Any

import httpx2
import pytest
from support import user_state
from synthetic import Corpus
from test_merge import Pause, ids_of, wait_done
from test_undo import Undoer, rewrite_merge_results

from immich_merge import state
from immich_merge.immich_client import ImmichClient, ImmichError
from immich_merge.merge import MergeRun

Doc = dict[str, Any]
NAME = "Synthetic Name"


@pytest.fixture
def unnamed(tmp_path: Any, corpus: Corpus) -> Undoer:
    """A live harness whose anchor has no name and is not hidden, as a merge's target is when it is to be named."""
    harness = Undoer(tmp_path, corpus)
    anchor = harness.library.people[harness.anchor]
    anchor.name, anchor.is_hidden = None, False
    return harness


def start(harness: Undoer, people: int = 2, **extra: Any) -> httpx2.Response:
    body = {"anchor_id": harness.anchor, "person_ids": harness.sources[:people], **extra}
    return harness.client.post("/api/merge", json=body)


def run(harness: Undoer, people: int = 2, **extra: Any) -> Doc:
    response = start(harness, people, **extra)
    assert response.status_code == 202, response.text
    return wait_done(harness.client, response.json()["run_id"])


def patches(harness: Undoer) -> list[dict[str, Any]]:
    """The bodies of the updates sent to the anchor, leaving out the cover it may be given back."""
    bodies = [
        json.loads(r.content)
        for r in harness.stub.requests
        if r.method == "PATCH" and r.url.path == f"/api/people/{harness.anchor}"
    ]
    return [body for body in bodies if "featureFaceAssetId" not in body]


def outcome(
    name: str | None,
    hide: bool,
    status: str,
    sent: Doc | None = None,
    dropped: list[Doc] | None = None,
) -> Doc:
    return {"name": name, "hide": hide, "status": status, "sent": sent, "dropped": dropped or []}


def no_runs(harness: Undoer) -> bool:
    return (
        not (harness.tmp_path / "cfg" / "state.db").exists()
        or state.list_merges(user_state(harness.tmp_path / "cfg")) == []
    )


def anchor_of(harness: Undoer) -> Any:
    return harness.library.people[harness.anchor]


def payload_of(harness: Undoer, merge: Doc) -> Doc:
    payload = state.get_merge_payload(user_state(harness.tmp_path / "cfg"), int(merge["journal_id"]))
    assert payload is not None
    return payload


def test_a_name_alone_is_sent_once_after_the_merge(unnamed: Undoer) -> None:
    document = run(unnamed, name=f"  {NAME}  ")
    assert document["outcome"] == "completed"
    assert patches(unnamed) == [{"name": NAME}]
    assert document["anchor_update"] == outcome(NAME, False, "sent", {"name": NAME})
    assert (anchor_of(unnamed).name, anchor_of(unnamed).is_hidden) == (NAME, False)
    assert payload_of(unnamed, document)["anchor_update"] == {"name": NAME, "hide": False}
    kinds = [request.method for request in unnamed.stub.requests if request.method in ("POST", "PATCH")]
    assert kinds[-1] == "PATCH"
    stored = state.get_merge(user_state(unnamed.tmp_path / "cfg"), int(document["journal_id"]))
    assert stored is not None
    assert stored["results"]["anchor_update"] == document["anchor_update"]


def test_the_workbench_reflects_the_new_name_and_hidden_flag_without_another_read(unnamed: Undoer) -> None:
    run(unnamed, name=NAME, hide=True)
    row = unnamed.workbench.person(unnamed.anchor)
    assert (row.name, row.is_hidden) == (NAME, True)


def test_a_hide_alone_sends_the_hidden_flag(unnamed: Undoer) -> None:
    document = run(unnamed, hide=True)
    assert patches(unnamed) == [{"isHidden": True}]
    assert document["anchor_update"] == outcome(None, True, "sent", {"hide": True})
    assert anchor_of(unnamed).is_hidden is True
    assert anchor_of(unnamed).name is None


def test_a_name_and_a_hide_are_one_update(unnamed: Undoer) -> None:
    document = run(unnamed, name=NAME, hide=True)
    assert patches(unnamed) == [{"name": NAME, "isHidden": True}]
    assert document["anchor_update"]["status"] == "sent"
    assert document["outcome"] == "completed"


def test_a_hide_on_a_hidden_anchor_sends_nothing(unnamed: Undoer) -> None:
    anchor_of(unnamed).is_hidden = True
    document = run(unnamed, hide=True)
    assert patches(unnamed) == []
    dropped = [{"field": "hide", "reason": "already_hidden"}]
    assert document["anchor_update"] == outcome(None, True, "unchanged", None, dropped)
    assert document["outcome"] == "completed"
    undo = unnamed.undo(document)
    assert undo["anchor"]["hidden"] == "unchanged"
    assert patches(unnamed) == []
    assert anchor_of(unnamed).is_hidden is True


def test_a_request_without_an_update_records_none(unnamed: Undoer) -> None:
    document = run(unnamed)
    assert document["anchor_update"] is None
    assert "anchor_update" not in payload_of(unnamed, document)
    assert patches(unnamed) == []


def test_a_dry_run_reports_the_update_as_would_send(unnamed: Undoer) -> None:
    assert unnamed.client.put("/api/settings", json={"dry_run": True}).status_code == 200
    document = run(unnamed, name=NAME, hide=True)
    assert (document["mode"], document["outcome"]) == ("dry_run", "simulated")
    assert document["anchor_update"] == outcome(NAME, True, "would_send", {"name": NAME, "hide": True})
    assert not [r for r in unnamed.stub.requests if r.method in ("POST", "PUT", "PATCH")]
    assert (anchor_of(unnamed).name, anchor_of(unnamed).is_hidden) == (None, False)


def test_a_stop_before_the_update_sends_nothing(tmp_path: Any, corpus: Corpus) -> None:
    harness = Undoer(tmp_path, corpus, chunk=2)
    anchor_of(harness).name = None
    pause = Pause(harness.stub)
    run_id = start(harness, 2, name=NAME, hide=True).json()["run_id"]
    assert pause.reached.wait(20)
    assert harness.client.post(f"/api/merge/{run_id}/stop", json={}).status_code == 200
    pause.release.set()
    document = wait_done(harness.client, run_id)
    assert document["outcome"] == "stopped"
    assert ids_of(document["merged"]) == harness.sources[:2]
    assert document["anchor_update"] == outcome(NAME, True, "not_attempted")
    assert patches(harness) == []


def test_a_halted_run_sends_no_update(unnamed: Undoer) -> None:
    unnamed.stub.merge_anchor_result = "failed"
    document = run(unnamed, name=NAME, hide=True)
    assert document["outcome"] == "failed"
    assert document["anchor_update"]["status"] == "not_attempted"
    assert patches(unnamed) == []


def test_an_update_refused_by_immich_is_failed_and_ends_the_run_partial(unnamed: Undoer) -> None:
    unnamed.stub.person_fail_methods.add("PATCH")
    document = run(unnamed, name=NAME)
    assert document["outcome"] == "partial"
    assert document["anchor_update"]["status"] == "failed"
    assert [(item["id"], item["kind"]) for item in document["failed"]] == [(unnamed.anchor, "anchor")]
    assert ids_of(document["merged"]) == unnamed.sources[:2]
    assert document["in_flight"] == []
    assert document["anchor_update"]["sent"] == {"name": NAME}
    unnamed.stub.person_fail_methods.clear()
    anchor_of(unnamed).name = NAME
    unnamed.stub.requests.clear()
    undone = unnamed.undo(document)
    assert (undone["anchor"]["name"], undone["anchor"]["hidden"]) == ("changed_since", "unchanged")
    assert patches(unnamed) == []
    assert anchor_of(unnamed).name == NAME


def test_an_update_lost_to_a_transport_error_is_decided_by_the_re_read(
    unnamed: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = ImmichClient.update_person

    def lost(self: ImmichClient, person_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        real(self, person_id, fields)
        raise ImmichError("Immich is unreachable: ReadTimeout")

    monkeypatch.setattr(ImmichClient, "update_person", lost)
    document = run(unnamed, name=NAME)
    assert document["outcome"] == "completed"
    assert document["anchor_update"]["status"] == "sent"


def test_a_5xx_answer_is_unverified_since_the_write_may_have_landed(
    unnamed: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = ImmichClient.update_person

    def late(self: ImmichClient, person_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        real(self, person_id, fields)
        raise ImmichError("Immich answered 503", 503)

    monkeypatch.setattr(ImmichClient, "update_person", late)
    document = run(unnamed, name=NAME)
    assert document["anchor_update"]["status"] == "sent"
    assert document["outcome"] == "completed"
    monkeypatch.undo()
    undone = unnamed.undo(document)
    assert undone["anchor"]["name"] == "restored"


def test_a_5xx_answer_that_never_applied_is_unverified_not_failed(
    unnamed: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(self: ImmichClient, person_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        raise ImmichError("Immich answered 503", 503)

    monkeypatch.setattr(ImmichClient, "update_person", refused)
    document = run(unnamed, name=NAME)
    assert document["anchor_update"]["status"] == "unverified"
    assert document["anchor_update"]["sent"] == {"name": NAME}


def test_a_stop_arriving_while_the_update_is_planned_still_prevents_it(
    unnamed: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = MergeRun._plan_update  # pyright: ignore[reportPrivateUsage]

    def stopping(self: MergeRun, update: Any, current: Any) -> Any:
        answer = real(self, update, current)
        self.request_stop()
        return answer

    monkeypatch.setattr(MergeRun, "_plan_update", stopping)
    document = run(unnamed, name=NAME)
    assert document["outcome"] == "stopped"
    assert document["anchor_update"] == outcome(NAME, False, "not_attempted")
    assert patches(unnamed) == []


def anchor_only_merge(harness: Undoer, **extra: Any) -> Doc:
    """A merge whose one person is gone before it starts, so its only write is the anchor update."""
    gone = harness.sources[0]
    del harness.library.people[gone]
    for face, owner in list(harness.library.face_person.items()):
        if owner == gone:
            harness.library.face_person[face] = None
    merge = run(harness, 1, **extra)
    assert merge["merged"] == []
    assert merge["anchor_update"]["status"] == "sent"
    return merge


def undo_run_of(harness: Undoer, merge: Doc) -> Any:
    return harness.client.get(f"/api/merge/{merge['run_id']}").json()["undo_run_id"]


def test_an_undo_that_only_restores_the_anchor_counts_as_the_merges_undo(unnamed: Undoer) -> None:
    merge = anchor_only_merge(unnamed, name=NAME)
    undone = unnamed.undo(merge)
    assert undone["anchor"]["name"] == "restored"
    again = unnamed.client.get(f"/api/merge/{merge['run_id']}").json()
    assert again["undo_run_id"] == undone["journal_id"]
    assert unnamed.post_undo(merge).status_code == 409


def test_an_update_that_never_reached_immich_is_unverified(unnamed: Undoer, monkeypatch: pytest.MonkeyPatch) -> None:
    def lost(self: ImmichClient, person_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        raise ImmichError("Immich is unreachable: ReadTimeout")

    monkeypatch.setattr(ImmichClient, "update_person", lost)
    document = run(unnamed, name=NAME)
    assert document["outcome"] == "partial"
    assert document["anchor_update"]["status"] == "unverified"
    assert document["failed"][0]["error"].startswith("unverified")


def test_a_sweep_leaves_an_update_in_flight_as_unknown(unnamed: Undoer, monkeypatch: pytest.MonkeyPatch) -> None:
    real = ImmichClient.update_person
    sent, release = threading.Event(), threading.Event()

    def held(self: ImmichClient, person_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        answer = real(self, person_id, fields)
        sent.set()
        assert release.wait(20)
        return answer

    monkeypatch.setattr(ImmichClient, "update_person", held)
    run_id = start(unnamed, name=NAME).json()["run_id"]
    try:
        assert sent.wait(20)
        running = unnamed.client.get(f"/api/merge/{run_id}").json()
        assert running["in_flight"] == [{"id": unnamed.anchor, "kind": "anchor"}]
        assert running["anchor_update"]["status"] == "pending"
        row = state.get_merge(user_state(unnamed.tmp_path / "cfg"), int(run_id))
        assert row is not None
        assert row["results"]["in_flight"] == [{"id": unnamed.anchor, "kind": "anchor"}]
        assert state.interrupt_open_merges(unnamed.tmp_path / "cfg") == 1
        swept = state.get_merge(user_state(unnamed.tmp_path / "cfg"), int(run_id))
        assert swept is not None
        assert swept["outcome"] == "interrupted"
        assert swept["results"]["in_flight"] == [{"id": unnamed.anchor, "kind": "anchor"}]
        assert swept["results"]["anchor_update"]["status"] == "unverified"
    finally:
        release.set()
        wait_done(unnamed.client, run_id)


def test_an_update_is_refused_with_422_where_the_anchor_is_named(unnamed: Undoer) -> None:
    anchor_of(unnamed).name = "Already Named"
    response = start(unnamed, name=NAME)
    assert response.status_code == 422
    assert "already named" in response.json()["detail"]
    assert no_runs(unnamed)
    assert not unnamed.writes()
    assert start(unnamed, hide=True).status_code == 202


@pytest.mark.parametrize("name", ["", "   ", "\t\n"])
def test_an_empty_name_is_refused_with_422(unnamed: Undoer, name: str) -> None:
    response = start(unnamed, name=name)
    assert response.status_code == 422
    assert no_runs(unnamed)
    assert not unnamed.writes()


def test_a_non_string_name_is_refused_with_422(unnamed: Undoer) -> None:
    assert start(unnamed, name=3).status_code == 422
    assert start(unnamed, hide="yes please").status_code == 422
    assert no_runs(unnamed)


def test_a_null_name_and_no_hide_is_a_plain_merge(unnamed: Undoer) -> None:
    document = run(unnamed, name=None, hide=False)
    assert document["anchor_update"] is None
    assert patches(unnamed) == []


def test_an_update_needs_person_update_which_a_face_merge_does_not(tmp_path: Any, corpus: Corpus) -> None:
    keys = ["person.read", "person.merge", "face.read", "face.update"]
    harness = Undoer(tmp_path, corpus, permissions=keys)
    anchor_of(harness).name = None
    extras: list[Doc] = [{"name": NAME}, {"hide": True}]
    for extra in extras:
        response = start(harness, **extra)
        assert response.status_code == 403
        assert "person.update" in response.json()["detail"]
        assert "naming or hiding" in response.json()["detail"]
    assert no_runs(harness)
    assert not harness.writes()
    assert start(harness).status_code == 202


def test_a_dry_run_key_without_person_merge_needs_no_person_update(tmp_path: Any, corpus: Corpus) -> None:
    harness = Undoer(tmp_path, corpus, permissions=["person.read", "face.update"])
    anchor_of(harness).name = None
    document = run(harness, name=NAME)
    assert (document["mode"], document["anchor_update"]["status"]) == ("dry_run", "would_send")


def test_the_gate_names_both_purposes_where_faces_and_an_update_are_sent(tmp_path: Any, corpus: Corpus) -> None:
    harness = Undoer(tmp_path, corpus, permissions=["person.read", "person.merge", "face.read"])
    anchor_of(harness).name = None
    response = harness.client.post(
        "/api/merge",
        json={
            "anchor_id": harness.anchor,
            "person_ids": harness.sources[:1],
            "face_ids": harness.loose[:1],
            "hide": True,
        },
    )
    assert response.status_code == 403
    assert "face.update, person.update" in response.json()["detail"]


def test_an_undo_clears_the_name_and_unhides_in_one_update(unnamed: Undoer) -> None:
    merge = run(unnamed, name=NAME, hide=True)
    unnamed.stub.requests.clear()
    document = unnamed.undo(merge)
    assert document["outcome"] == "completed"
    assert (document["anchor"]["name"], document["anchor"]["hidden"]) == ("restored", "restored")
    assert patches(unnamed) == [{"name": "", "isHidden": False}]
    assert (anchor_of(unnamed).name, anchor_of(unnamed).is_hidden) == (None, False)
    plan = state.get_merge_payload(user_state(unnamed.tmp_path / "cfg"), int(document["journal_id"]))
    assert plan is not None
    assert (plan["anchor"]["set_name"], plan["anchor"]["set_hidden"]) == (NAME, True)


def test_an_undo_of_a_name_alone_leaves_the_hidden_flag(unnamed: Undoer) -> None:
    merge = run(unnamed, name=NAME)
    anchor_of(unnamed).is_hidden = True
    unnamed.stub.requests.clear()
    document = unnamed.undo(merge)
    assert (document["anchor"]["name"], document["anchor"]["hidden"]) == ("restored", "unchanged")
    assert patches(unnamed) == [{"name": ""}]
    assert anchor_of(unnamed).is_hidden is True


def test_an_undo_of_a_hide_alone_leaves_the_name(unnamed: Undoer) -> None:
    merge = run(unnamed, hide=True)
    anchor_of(unnamed).name = "Named Since"
    unnamed.stub.requests.clear()
    document = unnamed.undo(merge)
    assert document["anchor"]["hidden"] == "restored"
    assert patches(unnamed) == [{"isHidden": False}]
    assert anchor_of(unnamed).name == "Named Since"


def test_a_name_with_a_named_source_is_refused_with_422_and_a_hide_alone_still_runs(unnamed: Undoer) -> None:
    source = unnamed.library.people[unnamed.sources[0]]
    source.name = "Copied Source"
    response = start(unnamed, 2, name=NAME)
    assert response.status_code == 422
    assert "cannot also be set" in response.json()["detail"]
    assert no_runs(unnamed)
    assert not unnamed.writes()
    document = run(unnamed, 2, hide=True)
    assert document["outcome"] == "completed"
    assert document["anchor_update"]["status"] == "sent"
    assert anchor_of(unnamed).is_hidden is True


def test_an_undo_leaves_a_name_and_a_hidden_flag_the_user_changed_since(unnamed: Undoer) -> None:
    merge = run(unnamed, name=NAME, hide=True)
    anchor_of(unnamed).name = "Renamed By Hand"
    anchor_of(unnamed).is_hidden = False
    unnamed.stub.requests.clear()
    document = unnamed.undo(merge)
    assert (document["anchor"]["name"], document["anchor"]["hidden"]) == ("changed_since", "unchanged")
    assert patches(unnamed) == []
    assert anchor_of(unnamed).name == "Renamed By Hand"
    assert anchor_of(unnamed).is_hidden is False


def test_a_merge_journaled_before_the_update_existed_undoes_as_before(unnamed: Undoer) -> None:
    merge = run(unnamed, 2)
    config_dir = unnamed.tmp_path / "cfg"
    payload = state.get_merge_payload(user_state(config_dir), int(merge["journal_id"]))
    assert payload is not None
    assert "anchor_update" not in payload
    rewrite_merge_results(unnamed, merge)
    with closing(sqlite3.connect(config_dir / "state.db")) as conn, conn:
        stored = json.loads(conn.execute("SELECT results_json FROM merge_journal").fetchone()[0])
        stored.pop("anchor_update", None)
        conn.execute("UPDATE merge_journal SET results_json = ?", (json.dumps(stored),))
    document = unnamed.undo(merge)
    assert document["outcome"] == "completed"
    assert document["anchor"]["hidden"] == "unchanged"
    assert patches(unnamed) == []
    again = unnamed.client.get(f"/api/merge/{merge['run_id']}").json()
    assert again["anchor_update"] is None


def test_an_update_in_flight_at_the_sweep_is_decided_by_the_current_values(unnamed: Undoer) -> None:
    merge = run(unnamed, name=NAME, hide=True)
    stuck: Doc = {**merge["anchor_update"], "status": "pending"}
    rewrite_merge_results(unnamed, merge, anchor_update=stuck, in_flight=[{"id": unnamed.anchor, "kind": "anchor"}])
    with closing(sqlite3.connect(unnamed.tmp_path / "cfg" / "state.db")) as conn, conn:
        conn.execute("UPDATE merge_journal SET outcome = 'interrupted' WHERE id = ?", (merge["journal_id"],))
    unnamed.stub.requests.clear()
    document = unnamed.undo(merge)
    assert (document["anchor"]["name"], document["anchor"]["hidden"]) == ("restored", "restored")
    assert patches(unnamed) == [{"name": "", "isHidden": False}]


def test_an_unswept_pending_update_with_nothing_in_flight_is_not_undone(unnamed: Undoer) -> None:
    merge = run(unnamed, hide=True)
    stuck: Doc = {**merge["anchor_update"], "status": "pending", "sent": None}
    rewrite_merge_results(unnamed, merge, anchor_update=stuck, in_flight=[])
    unnamed.stub.requests.clear()
    document = unnamed.undo(merge)
    assert document["anchor"]["hidden"] == "unchanged"
    assert patches(unnamed) == []
    assert anchor_of(unnamed).is_hidden is True


def test_a_run_killed_before_the_update_leaves_a_hand_hidden_anchor_hidden_on_undo(unnamed: Undoer) -> None:
    merge = run(unnamed, hide=True)
    config_dir = unnamed.tmp_path / "cfg"
    anchor_of(unnamed).is_hidden = False
    stuck: Doc = {**merge["anchor_update"], "status": "pending", "sent": None}
    rewrite_merge_results(unnamed, merge, anchor_update=stuck, in_flight=[{"id": unnamed.sources[0], "kind": "person"}])
    with closing(sqlite3.connect(config_dir / "state.db")) as conn, conn:
        conn.execute("UPDATE merge_journal SET outcome = NULL, finished_at = NULL WHERE id = ?", (merge["journal_id"],))
    assert state.interrupt_open_merges(config_dir) == 1
    swept = state.get_merge(user_state(config_dir), int(merge["journal_id"]))
    assert swept is not None
    assert swept["outcome"] == "interrupted"
    assert swept["results"]["anchor_update"]["status"] == "not_attempted"
    anchor_of(unnamed).is_hidden = True
    unnamed.stub.requests.clear()
    document = unnamed.undo(merge)
    assert document["anchor"]["hidden"] == "unchanged"
    assert patches(unnamed) == []
    assert anchor_of(unnamed).is_hidden is True


def test_an_update_in_flight_at_the_sweep_becomes_unverified(unnamed: Undoer) -> None:
    merge = run(unnamed, name=NAME)
    config_dir = unnamed.tmp_path / "cfg"
    stuck: Doc = {**merge["anchor_update"], "status": "pending"}
    rewrite_merge_results(unnamed, merge, anchor_update=stuck, in_flight=[{"id": unnamed.anchor, "kind": "anchor"}])
    with closing(sqlite3.connect(config_dir / "state.db")) as conn, conn:
        conn.execute("UPDATE merge_journal SET outcome = NULL, finished_at = NULL WHERE id = ?", (merge["journal_id"],))
    assert state.interrupt_open_merges(config_dir) == 1
    swept = state.get_merge(user_state(config_dir), int(merge["journal_id"]))
    assert swept is not None
    assert swept["results"]["anchor_update"]["status"] == "unverified"
    document = unnamed.undo(merge)
    assert document["anchor"]["name"] == "restored"


def test_a_dry_run_update_in_flight_at_the_sweep_stays_simulated(unnamed: Undoer) -> None:
    merge = run(unnamed, name=NAME)
    config_dir = unnamed.tmp_path / "cfg"
    stuck: Doc = {**merge["anchor_update"], "status": "pending"}
    rewrite_merge_results(unnamed, merge, anchor_update=stuck, in_flight=[{"id": unnamed.anchor, "kind": "anchor"}])
    with closing(sqlite3.connect(config_dir / "state.db")) as conn, conn:
        row = conn.execute("SELECT payload_json FROM merge_journal WHERE id = ?", (merge["journal_id"],)).fetchone()
        payload = {**json.loads(row[0]), "mode": "dry_run"}
        conn.execute(
            "UPDATE merge_journal SET outcome = NULL, finished_at = NULL, payload_json = ? WHERE id = ?",
            (json.dumps(payload), merge["journal_id"]),
        )
    assert state.interrupt_open_merges(config_dir) == 1
    swept = state.get_merge(user_state(config_dir), int(merge["journal_id"]))
    assert swept is not None
    assert swept["results"]["anchor_update"]["status"] == "would_send"


def test_a_write_immich_accepted_but_only_partly_applied_is_unverified_and_undone_per_field(
    unnamed: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = ImmichClient.update_person

    def partly(self: ImmichClient, person_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        return real(self, person_id, {key: value for key, value in fields.items() if key != "isHidden"})

    monkeypatch.setattr(ImmichClient, "update_person", partly)
    merge = run(unnamed, name=NAME, hide=True)
    assert merge["outcome"] == "partial"
    assert merge["anchor_update"]["status"] == "unverified"
    assert merge["anchor_update"]["sent"] == {"name": NAME}
    assert "not the requested one" not in merge["failed"][0]["error"]
    monkeypatch.undo()
    anchor_of(unnamed).is_hidden = True
    unnamed.stub.requests.clear()
    document = unnamed.undo(merge)
    assert (document["anchor"]["name"], document["anchor"]["hidden"]) == ("restored", "unchanged")
    assert patches(unnamed) == [{"name": ""}]
    assert anchor_of(unnamed).is_hidden is True


def test_a_transport_error_keeps_every_sent_field_even_where_the_re_read_shows_one_missing(
    unnamed: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = ImmichClient.update_person

    def lost(self: ImmichClient, person_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        real(self, person_id, {key: value for key, value in fields.items() if key != "isHidden"})
        raise ImmichError("Immich is unreachable: ReadTimeout")

    monkeypatch.setattr(ImmichClient, "update_person", lost)
    merge = run(unnamed, name=NAME, hide=True)
    assert merge["anchor_update"]["status"] == "unverified"
    assert merge["anchor_update"]["sent"] == {"name": NAME, "hide": True}


def hand_edit_after_merge(monkeypatch: pytest.MonkeyPatch, harness: Undoer, **changes: Any) -> None:
    """Change the anchor in Immich right after the people merge call, as a user working there meanwhile would."""
    real = ImmichClient.merge_people

    def merging(self: ImmichClient, ids: list[str]) -> Any:
        answer = real(self, ids)
        for key, value in changes.items():
            setattr(anchor_of(harness), key, value)
        return answer

    monkeypatch.setattr(ImmichClient, "merge_people", merging)


def test_a_name_set_by_hand_mid_run_is_dropped_and_never_cleared_by_undo(
    unnamed: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    hand_edit_after_merge(monkeypatch, unnamed, name="Hand Name")
    document = run(unnamed, name=NAME, hide=True)
    assert document["outcome"] == "completed"
    assert patches(unnamed) == [{"isHidden": True}]
    dropped = [{"field": "name", "reason": "named_since"}]
    assert document["anchor_update"] == outcome(NAME, True, "sent", {"hide": True}, dropped)
    assert anchor_of(unnamed).name == "Hand Name"
    unnamed.stub.requests.clear()
    undone = unnamed.undo(document)
    assert undone["anchor"]["hidden"] == "restored"
    assert undone["anchor"]["name"] == "changed_since"
    assert patches(unnamed) == [{"isHidden": False}]
    assert anchor_of(unnamed).name == "Hand Name"


def test_a_hide_set_by_hand_mid_run_is_not_sent_and_undo_leaves_it_hidden(
    unnamed: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    hand_edit_after_merge(monkeypatch, unnamed, is_hidden=True)
    document = run(unnamed, name=NAME, hide=True)
    assert patches(unnamed) == [{"name": NAME}]
    dropped = [{"field": "hide", "reason": "hidden_since"}]
    assert document["anchor_update"] == outcome(NAME, True, "sent", {"name": NAME}, dropped)
    unnamed.stub.requests.clear()
    undone = unnamed.undo(document)
    assert (undone["anchor"]["name"], undone["anchor"]["hidden"]) == ("restored", "unchanged")
    assert patches(unnamed) == [{"name": ""}]
    assert anchor_of(unnamed).is_hidden is True


def test_an_update_with_nothing_left_after_a_hand_edit_sends_nothing(
    unnamed: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    hand_edit_after_merge(monkeypatch, unnamed, name="Hand Name")
    document = run(unnamed, name=NAME)
    assert patches(unnamed) == []
    assert document["anchor_update"]["status"] == "unchanged"
    assert document["outcome"] == "completed"


@pytest.mark.parametrize("status", ["failed", "not_attempted"])
def test_an_update_that_did_not_apply_is_never_undone(unnamed: Undoer, status: str) -> None:
    merge = run(unnamed, name=NAME, hide=True)
    rewrite_merge_results(unnamed, merge, anchor_update={**merge["anchor_update"], "status": status})
    unnamed.stub.requests.clear()
    document = unnamed.undo(merge)
    assert (document["anchor"]["name"], document["anchor"]["hidden"]) == ("changed_since", "unchanged")
    assert patches(unnamed) == []
    assert anchor_of(unnamed).name == NAME


def test_an_undo_dry_run_reports_without_writing(unnamed: Undoer) -> None:
    merge = run(unnamed, name=NAME, hide=True)
    assert unnamed.client.put("/api/settings", json={"dry_run": True}).status_code == 200
    unnamed.stub.requests.clear()
    document = unnamed.undo(merge)
    assert document["mode"] == "dry_run"
    assert (document["anchor"]["name"], document["anchor"]["hidden"]) == ("restored", "restored")
    assert not [r for r in unnamed.stub.requests if r.method in ("POST", "PUT", "PATCH", "DELETE")]
    assert anchor_of(unnamed).name == NAME


def test_an_undo_update_answered_5xx_after_applying_is_decided_by_the_re_read(
    unnamed: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge = anchor_only_merge(unnamed, name=NAME, hide=True)
    real = ImmichClient.update_person

    def late(self: ImmichClient, person_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        answer = real(self, person_id, fields)
        if person_id != unnamed.anchor:
            return answer
        raise ImmichError("Immich answered 500", 500)

    monkeypatch.setattr(ImmichClient, "update_person", late)
    undone = unnamed.undo(merge)
    assert (undone["anchor"]["name"], undone["anchor"]["hidden"]) == ("restored", "restored")
    assert undone["failed"] == []
    assert (anchor_of(unnamed).name, anchor_of(unnamed).is_hidden) == (None, False)
    assert undo_run_of(unnamed, merge) == undone["journal_id"]
    assert unnamed.post_undo(merge).status_code == 409


def test_an_undo_update_answered_5xx_without_applying_is_unverified_per_the_re_read(
    unnamed: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge = anchor_only_merge(unnamed, name=NAME, hide=True)
    real = ImmichClient.update_person

    def refused(self: ImmichClient, person_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        if person_id != unnamed.anchor:
            return real(self, person_id, fields)
        raise ImmichError("Immich answered 500", 500)

    monkeypatch.setattr(ImmichClient, "update_person", refused)
    undone = unnamed.undo(merge)
    assert (undone["anchor"]["name"], undone["anchor"]["hidden"]) == ("failed", "failed")
    assert all(item["error"].startswith("unverified") for item in undone["failed"])
    assert (anchor_of(unnamed).name, anchor_of(unnamed).is_hidden) == (NAME, True)
    assert undo_run_of(unnamed, merge) is None
    document = unnamed.client.get(f"/api/merge/{merge['run_id']}").json()
    assert document["unfinished_undo_id"] == undone["journal_id"]


def test_an_undo_update_refused_with_4xx_is_failed_and_leaves_the_merge_undoable(
    unnamed: Undoer, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge = anchor_only_merge(unnamed, name=NAME, hide=True)
    real = ImmichClient.update_person

    def refused(self: ImmichClient, person_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        if person_id != unnamed.anchor:
            return real(self, person_id, fields)
        raise ImmichError("Validation failed", 400)

    monkeypatch.setattr(ImmichClient, "update_person", refused)
    undone = unnamed.undo(merge)
    assert (undone["anchor"]["name"], undone["anchor"]["hidden"]) == ("failed", "failed")
    assert not any(item["error"].startswith("unverified") for item in undone["failed"])
    assert undo_run_of(unnamed, merge) is None


def test_an_unhide_that_does_not_take_is_reported_failed(unnamed: Undoer, monkeypatch: pytest.MonkeyPatch) -> None:
    merge = run(unnamed, hide=True)
    real = ImmichClient.update_person

    def ignoring(self: ImmichClient, person_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        return real(
            self, person_id, {key: value for key, value in fields.items() if key != "isHidden"} or {"color": None}
        )

    monkeypatch.setattr(ImmichClient, "update_person", ignoring)
    document = unnamed.undo(merge)
    assert document["anchor"]["hidden"] == "failed"
    assert document["outcome"] == "partial"


def only(harness: Undoer, **extra: Any) -> httpx2.Response:
    return harness.client.post("/api/merge", json={"anchor_id": harness.anchor, **extra})


@pytest.mark.parametrize(
    "extra",
    [{"name": NAME}, {"hide": True}, {"name": NAME, "hide": True}],
    ids=["name", "hide", "both"],
)
def test_a_request_with_only_a_name_or_a_hide_updates_the_anchor_and_its_undo_puts_it_back(
    unnamed: Undoer, extra: Doc
) -> None:
    held = dict(unnamed.library.face_person)
    response = only(unnamed, **extra)
    assert response.status_code == 202, response.text
    merge = wait_done(unnamed.client, response.json()["run_id"])
    assert (merge["outcome"], merge["mode"], merge["totals"]) == ("completed", "live", {"people": 0, "faces": 0})
    assert merge["anchor_update"]["status"] == "sent"
    assert [(r.method, r.url.path) for r in unnamed.stub.requests if r.method != "GET"] == [
        ("PATCH", f"/api/people/{unnamed.anchor}")
    ]
    assert (anchor_of(unnamed).name, anchor_of(unnamed).is_hidden) == (extra.get("name"), extra.get("hide", False))
    record = unnamed.client.get("/api/decisions").json()["decisions"]
    assert [each["action"] for each in record] == ["ended"]

    document = unnamed.undo(merge)

    assert document["outcome"] == "completed"
    assert (anchor_of(unnamed).name, anchor_of(unnamed).is_hidden) == (None, False)
    assert unnamed.library.face_person == held
    assert unnamed.client.get(f"/api/merge/{merge['run_id']}").json()["undo_run_id"] == int(document["run_id"])


def test_a_name_only_request_asks_for_person_update_and_not_for_more(tmp_path: Any, corpus: Corpus) -> None:
    harness = Undoer(tmp_path, corpus, permissions=["person.read", "person.update"])
    anchor_of(harness).name = None
    response = only(harness, name=NAME)
    assert response.status_code == 202, response.text
    merge = wait_done(harness.client, response.json()["run_id"])
    assert (merge["mode"], merge["anchor_update"]["status"]) == ("live", "sent")


def test_a_name_only_request_without_person_update_is_refused(tmp_path: Any, corpus: Corpus) -> None:
    harness = Undoer(tmp_path, corpus, permissions=["person.read", "person.merge"])
    anchor_of(harness).name = None
    response = only(harness, name=NAME)
    assert response.status_code == 403
    assert "person.update" in response.json()["detail"]
    assert no_runs(harness)


def test_a_name_only_request_in_a_dry_run_sends_nothing(unnamed: Undoer) -> None:
    assert unnamed.client.put("/api/settings", json={"dry_run": True}).status_code == 200
    merge = wait_done(unnamed.client, only(unnamed, name=NAME).json()["run_id"])
    assert (merge["outcome"], merge["anchor_update"]["status"]) == ("simulated", "would_send")
    assert not unnamed.writes()
    assert anchor_of(unnamed).name is None


def test_a_request_with_nothing_to_do_is_refused(unnamed: Undoer) -> None:
    for extra in ({}, {"name": None}, {"hide": False}):
        assert only(unnamed, **extra).status_code == 422
    assert only(unnamed, name=" ").status_code == 422
    assert no_runs(unnamed)
