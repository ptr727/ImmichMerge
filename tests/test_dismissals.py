import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support import library_stub, make_app, user_state
from synthetic import Corpus

from immich_merge.state import (
    MIGRATIONS,
    Decision,
    add_dismissal,
    clear_dismissal,
    clear_dismissals,
    dismissed_for,
    list_decisions,
    open_state,
    pair_detail,
    start_merge,
)


def test_migration_adds_the_dismissals_table(tmp_path: Path) -> None:
    with closing(open_state(tmp_path)) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(dismissals)")]
        versions = [row[0] for row in conn.execute("SELECT version FROM schema_version")]
    assert columns == ["owner_id", "id", "created_at", "anchor_person_id", "candidate_kind", "candidate_id", "run_id"]
    assert versions == list(range(1, len(MIGRATIONS) + 1))


def test_migration_upgrades_a_database_one_version_behind(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "state.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    for version, script in enumerate(MIGRATIONS[:-1], start=1):
        conn.executescript(f"BEGIN;{script}INSERT INTO schema_version (version) VALUES ({version});COMMIT;")
    conn.close()
    with closing(open_state(tmp_path)) as upgraded:
        assert upgraded.execute("SELECT COUNT(*) FROM dismissals").fetchone()[0] == 0
        assert upgraded.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == len(MIGRATIONS)


def test_a_dismissal_from_before_runs_stored_them_is_the_users_own(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        for version, script in enumerate(MIGRATIONS[:17], start=1):
            conn.executescript(f"BEGIN;{script}INSERT INTO schema_version (version) VALUES ({version});COMMIT;")
        with conn:
            conn.execute(INSERT_ROW, ("t", "a", "face", "x"))
    with closing(open_state(tmp_path)) as upgraded:
        assert upgraded.execute("SELECT candidate_id, run_id FROM dismissals").fetchall() == [("x", None)]


INSERT_ROW = (
    "INSERT INTO dismissals (owner_id, created_at, anchor_person_id, candidate_kind, candidate_id) "
    "VALUES ('', ?, ?, ?, ?)"
)


def test_the_table_refuses_an_unknown_kind_and_a_duplicate_pair(tmp_path: Path) -> None:
    with closing(open_state(tmp_path)) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(INSERT_ROW, ("t", "a", "asset", "x"))
        conn.execute(INSERT_ROW, ("t", "a", "face", "x"))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(INSERT_ROW, ("u", "a", "face", "x"))


def test_adding_a_pair_twice_stores_one_row(tmp_path: Path) -> None:
    add_dismissal(user_state(tmp_path), "a", "person", "b")
    add_dismissal(user_state(tmp_path), "a", "person", "b")
    with closing(open_state(tmp_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM dismissals").fetchone()[0] == 1


def test_a_person_dismissal_holds_both_ways(tmp_path: Path) -> None:
    add_dismissal(user_state(tmp_path), "a", "person", "b")
    assert dismissed_for(user_state(tmp_path), "a") == [("person", "b")]
    assert dismissed_for(user_state(tmp_path), "b") == [("person", "a")]
    assert dismissed_for(user_state(tmp_path), "c") == []


def test_a_face_dismissal_is_one_way(tmp_path: Path) -> None:
    add_dismissal(user_state(tmp_path), "a", "face", "f1")
    assert dismissed_for(user_state(tmp_path), "a") == [("face", "f1")]
    assert dismissed_for(user_state(tmp_path), "f1") == []


def test_a_read_lists_people_before_faces_in_id_order(tmp_path: Path) -> None:
    add_dismissal(user_state(tmp_path), "a", "face", "f2")
    add_dismissal(user_state(tmp_path), "a", "person", "z")
    add_dismissal(user_state(tmp_path), "a", "face", "f1")
    add_dismissal(user_state(tmp_path), "m", "person", "a")
    assert dismissed_for(user_state(tmp_path), "a") == [
        ("person", "m"),
        ("person", "z"),
        ("face", "f1"),
        ("face", "f2"),
    ]


def test_clearing_a_person_deletes_both_orientations(tmp_path: Path) -> None:
    add_dismissal(user_state(tmp_path), "a", "person", "b")
    add_dismissal(user_state(tmp_path), "b", "person", "a")
    add_dismissal(user_state(tmp_path), "a", "person", "c")
    assert clear_dismissal(user_state(tmp_path), "a", "person", "b") == 2
    assert dismissed_for(user_state(tmp_path), "a") == [("person", "c")]
    assert dismissed_for(user_state(tmp_path), "b") == []
    assert clear_dismissal(user_state(tmp_path), "b", "person", "a") == 0


def test_clearing_from_the_dismissed_side_clears_the_stored_row(tmp_path: Path) -> None:
    add_dismissal(user_state(tmp_path), "a", "person", "b")
    assert clear_dismissal(user_state(tmp_path), "b", "person", "a") == 1
    assert dismissed_for(user_state(tmp_path), "a") == []


def test_clearing_a_face_leaves_a_person_with_the_same_id(tmp_path: Path) -> None:
    add_dismissal(user_state(tmp_path), "a", "face", "x")
    add_dismissal(user_state(tmp_path), "a", "person", "x")
    assert clear_dismissal(user_state(tmp_path), "a", "face", "x") == 1
    assert dismissed_for(user_state(tmp_path), "a") == [("person", "x")]


def test_clear_all_removes_every_row_that_hides_something_under_the_anchor(tmp_path: Path) -> None:
    add_dismissal(user_state(tmp_path), "a", "person", "b")
    add_dismissal(user_state(tmp_path), "a", "face", "f1")
    add_dismissal(user_state(tmp_path), "c", "person", "a")
    add_dismissal(user_state(tmp_path), "c", "face", "a")
    add_dismissal(user_state(tmp_path), "c", "person", "d")
    assert clear_dismissals(user_state(tmp_path), "a") == 3
    assert dismissed_for(user_state(tmp_path), "a") == []
    assert dismissed_for(user_state(tmp_path), "c") == [("person", "d"), ("face", "a")]
    assert dismissed_for(user_state(tmp_path), "b") == []


def test_a_pair_naming_a_missing_person_is_kept_and_read_unchanged(tmp_path: Path) -> None:
    add_dismissal(user_state(tmp_path), "gone-anchor", "person", "gone-person")
    for _ in range(2):
        assert dismissed_for(user_state(tmp_path), "gone-anchor") == [("person", "gone-person")]
    with closing(open_state(tmp_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM dismissals").fetchone()[0] == 1


def candidates_of(client: TestClient, anchor: str) -> dict[str, Any]:
    body: dict[str, Any] = client.get("/api/candidates", params={"anchor": anchor, "cap": 0.6}).json()
    return body


def test_the_candidates_answer_lists_the_stored_dismissals(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    anchor = corpus.largest_person[0]
    assert candidates_of(client, anchor)["dismissed"] == []
    response = client.post("/api/dismissals", json={"anchor_id": anchor, "kind": "face", "id": "face-1"})
    assert response.status_code == 200
    assert response.json() == {"anchor_id": anchor, "kind": "face", "id": "face-1"}
    assert candidates_of(client, anchor)["dismissed"] == [{"kind": "face", "id": "face-1"}]


def test_a_dismissal_after_a_cached_search_shows_on_the_next_request(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    anchor = corpus.largest_person[0]
    first = candidates_of(client, anchor)
    other = next(row for row in first["candidates"] if row["kind"] == "person")
    client.post("/api/dismissals", json={"anchor_id": anchor, "kind": "person", "id": other["person_id"]})
    second = candidates_of(client, anchor)
    assert second["dismissed"] == [{"kind": "person", "id": other["person_id"]}]
    assert second["candidates"] == first["candidates"]
    other_anchor = candidates_of(client, other["person_id"])
    assert other_anchor["dismissed"] == [{"kind": "person", "id": anchor}]


def test_clear_removes_a_person_pair_both_ways(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    anchor = corpus.largest_person[0]
    other = corpus.largest_person[1]
    client.post("/api/dismissals", json={"anchor_id": anchor, "kind": "person", "id": other})
    client.post("/api/dismissals", json={"anchor_id": other, "kind": "person", "id": anchor})
    response = client.post("/api/dismissals/clear", json={"anchor_id": anchor, "kind": "person", "id": other})
    assert response.status_code == 200
    assert response.json()["cleared"] == 2
    assert candidates_of(client, anchor)["dismissed"] == []
    assert candidates_of(client, other)["dismissed"] == []


def test_clear_all_answers_the_count(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    anchor = corpus.largest_person[0]
    client.post("/api/dismissals", json={"anchor_id": anchor, "kind": "face", "id": "face-1"})
    client.post("/api/dismissals", json={"anchor_id": anchor, "kind": "person", "id": "person-x"})
    response = client.post("/api/dismissals/clear-all", json={"anchor_id": anchor})
    assert response.status_code == 200
    assert response.json() == {"cleared": 2}
    assert candidates_of(client, anchor)["dismissed"] == []
    assert client.post("/api/dismissals/clear-all", json={"anchor_id": anchor}).json() == {"cleared": 0}


def test_a_stale_pair_is_ignored_by_the_search_and_kept(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    anchor = corpus.largest_person[0]
    client.post("/api/dismissals", json={"anchor_id": anchor, "kind": "person", "id": "no-such-person"})
    body = candidates_of(client, anchor)
    assert body["dismissed"] == [{"kind": "person", "id": "no-such-person"}]
    assert "no-such-person" not in {row["id"] for row in body["candidates"]}
    with closing(open_state(tmp_path / "cfg")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM dismissals").fetchone()[0] == 1


@pytest.mark.parametrize(
    "body",
    [
        {"anchor_id": "a", "kind": "asset", "id": "x"},
        {"anchor_id": "", "kind": "face", "id": "x"},
        {"anchor_id": "a", "kind": "face", "id": ""},
        {"anchor_id": "a", "kind": "face"},
        {"anchor_id": "a", "kind": "face", "id": "x", "extra": 1},
    ],
)
def test_a_malformed_body_answers_422(tmp_path: Path, corpus: Corpus, body: dict[str, object]) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    assert client.post("/api/dismissals", json=body).status_code == 422


def test_a_non_json_body_is_refused(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    response = client.post(
        "/api/dismissals",
        content="anchor_id=a&kind=face&id=x",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 422
    assert (
        client.post(
            "/api/dismissals/clear-all", content="anchor_id=a", headers={"Content-Type": "text/plain"}
        ).status_code
        == 422
    )


def test_a_dismissal_ignores_dry_run_and_works_with_no_key(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus), api_key=None, immich_url=None)
    anchor = corpus.largest_person[0]
    assert client.post("/api/dismissals", json={"anchor_id": anchor, "kind": "face", "id": "face-1"}).status_code == 200
    assert client.post("/api/dismissals/clear-all", json={"anchor_id": anchor}).json() == {"cleared": 1}


def recorded(config_dir: Path) -> list[tuple[str, str | None, bool | None, str, str]]:
    found, _ = list_decisions(user_state(config_dir), 0, 100)
    return [
        (
            each["action"],
            each["client"],
            each["bulk"],
            each["detail"].get("anchor_id"),
            each["detail"].get("candidate_id"),
        )
        for each in found
    ]


def test_the_same_answer_again_is_recorded_once_either_way_round(tmp_path: Path) -> None:
    add_dismissal(user_state(tmp_path), "a", "person", "b", "page")
    add_dismissal(user_state(tmp_path), "a", "person", "b", "page")
    add_dismissal(user_state(tmp_path), "b", "person", "a", "page")
    add_dismissal(user_state(tmp_path), "a", "face", "b", "page")
    assert recorded(tmp_path) == [("not_same", "page", False, "a", "b"), ("not_same", "page", False, "a", "b")]


def test_an_answer_given_again_after_another_is_recorded(tmp_path: Path) -> None:
    add_dismissal(user_state(tmp_path), "a", "person", "b", "page")
    clear_dismissal(user_state(tmp_path), "b", "person", "a", "page")
    add_dismissal(user_state(tmp_path), "a", "person", "b", "page")
    merge = Decision("person", "merge", pair_detail("b", "person", "a"), "page", bulk=False)
    start_merge(user_state(tmp_path), "b", {}, "live", {}, decisions=[merge])
    add_dismissal(user_state(tmp_path), "a", "person", "b", "page")
    assert [each[0] for each in recorded(tmp_path)] == ["not_same", "take_back", "not_same", "merge", "not_same"]


def test_a_take_back_is_recorded_only_where_a_pair_was_stored(tmp_path: Path) -> None:
    clear_dismissal(user_state(tmp_path), "a", "person", "b", "page")
    clear_dismissals(user_state(tmp_path), "a", "page")
    assert recorded(tmp_path) == []


def test_clearing_all_takes_each_pair_back_once_in_bulk(tmp_path: Path) -> None:
    for anchor, kind, candidate in (
        ("a", "person", "b"),
        ("b", "person", "a"),
        ("c", "person", "a"),
        ("a", "face", "f"),
    ):
        add_dismissal(user_state(tmp_path), anchor, kind, candidate, "page")
    assert clear_dismissals(user_state(tmp_path), "a", "page") == 4
    assert recorded(tmp_path)[-3:] == [
        ("take_back", "page", True, "a", "b"),
        ("take_back", "page", True, "c", "a"),
        ("take_back", "page", True, "a", "f"),
    ]


def test_the_routes_record_who_sent_the_decision(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    anchor, other = corpus.largest_person[0], corpus.largest_person[1]
    page = {"ImmichMerge-Client": "page"}
    pair = {"anchor_id": anchor, "kind": "person", "id": other}
    found_by = {"source": "candidates", "cap": 0}
    assert client.post("/api/dismissals", json={**pair, "found_by": found_by}, headers=page).status_code == 200
    assert client.post("/api/dismissals/clear", json=pair, headers=page).status_code == 200
    assert client.post("/api/dismissals", json=pair).status_code == 200
    assert client.post("/api/dismissals/clear-all", json={"anchor_id": anchor}, headers=page).status_code == 200
    assert recorded(tmp_path / "cfg") == [
        ("not_same", "page", False, anchor, other),
        ("take_back", "page", False, anchor, other),
        ("not_same", "script", False, anchor, other),
        ("take_back", "page", True, anchor, other),
    ]
    first, _, second, _ = list_decisions(user_state(tmp_path / "cfg"), 0, 100)[0]
    assert first["detail"]["proposed"]["found_by"] == found_by
    assert second["detail"]["proposed"]["found_by"] is None


def test_a_dismissal_of_what_the_store_does_not_hold_has_no_proposal(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    pair = {"anchor_id": corpus.largest_person[0], "kind": "face", "id": "no-such-face"}
    assert client.post("/api/dismissals", json=pair).status_code == 200
    assert list_decisions(user_state(tmp_path / "cfg"), 0, 100)[0][0]["detail"]["proposed"] is None


@pytest.mark.parametrize("found_by", [{"source": "elsewhere", "cap": 0.3}, {"source": "groups", "cap": 1.1}])
def test_an_unknown_origin_is_refused(tmp_path: Path, corpus: Corpus, found_by: dict[str, object]) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    pair = {"anchor_id": corpus.largest_person[0], "kind": "face", "id": "f", "found_by": found_by}
    assert client.post("/api/dismissals", json=pair).status_code == 422
