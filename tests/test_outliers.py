import itertools
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from numpy.typing import NDArray
from support import library_stub, make_app, user_state
from synthetic import Corpus
from test_merge import PAGE, Recorder

from immich_merge.face_store import (
    LOOSE,
    AssetRecord,
    AssignmentSnapshot,
    FaceSnapshot,
    FaceStore,
    PersonRecord,
)
from immich_merge.outliers import Order, OutlierEngine, Ranking, UnknownPersonError
from immich_merge.state import (
    MIGRATIONS,
    add_confirmations,
    add_dismissal,
    clear_confirmations,
    confirmed_faces,
    list_decisions,
    open_state,
)
from immich_merge.workbench import Workbench

BIG, NAMED, HIDDEN, UNNAMED, ONE, TWO = range(6)
SIZES = (40, 25, 7, 20, 1, 2)
"""The face count of each person row of `random_store`."""


def build_store(
    vectors: NDArray[np.float32], person_of_face: list[int], people: list[tuple[str | None, bool]]
) -> FaceStore:
    """A store over the vectors, whose face ids run against the row order.

    So a tie broken by row does not pass for one broken by id.
    """
    count = len(person_of_face)
    face_ids = [f"face-{count - row:03}" for row in range(count)]
    records = [PersonRecord(f"person-{row}", name, hidden) for row, (name, hidden) in enumerate(people)]
    faces = FaceSnapshot(
        face_ids,
        vectors.copy(),
        np.arange(count, dtype=np.int32),
        np.zeros((count, 4), dtype=np.int32),
        np.full((count, 2), 100, dtype=np.int32),
        [AssetRecord(f"asset-{row}", datetime(2020, 1, 1)) for row in range(count)],
    )
    owners = {face_ids[row]: (None if who == LOOSE else records[who].id) for row, who in enumerate(person_of_face)}
    return FaceStore(faces, AssignmentSnapshot(records, owners))


def random_store(seed: int = 0) -> FaceStore:
    rng = np.random.default_rng(seed)
    person_of_face = [person for person, size in enumerate(SIZES) for _ in range(size)] + [LOOSE] * 5
    vectors = rng.standard_normal((len(person_of_face), 8)).astype(np.float32)
    people: list[tuple[str | None, bool]] = [
        ("Big", False),
        ("Named", False),
        ("Hidden", True),
        (None, False),
        ("One", False),
        (None, False),
    ]
    return build_store(vectors, person_of_face, people)


def distance(store: FaceStore, first: int, second: int) -> float:
    return max(0.0, 1.0 - float(np.dot(store.embeddings[first].astype(np.float64), store.embeddings[second])))


def check_against_brute_force(store: FaceStore, person: int, ranking: Ranking, neighbors: int) -> None:
    """Check the ranking against distances computed one pair at a time.

    Two faces can score the same, such as a pair that are each other's nearest.
    A BLAS kernel may then give their float32 distances different last bits.
    So the order is held to the ranking's own scores exactly, and to the brute-force scores within that error.
    """
    mine = [row for row in range(len(store.face_ids)) if store.face_person[row] == person]
    named = [
        row
        for row in range(len(store.face_ids))
        if store.face_person[row] not in (LOOSE, person) and store.people[int(store.face_person[row])].name is not None
    ]
    k = min(neighbors, len(mine) - 1)
    assert ranking.rows.tolist() == mine
    assert ranking.k == k
    closer: dict[int, float] = {}
    own: dict[int, float] = {}
    for position, row in enumerate(mine):
        to_own = sorted((distance(store, row, each), each) for each in mine if each != row)
        own[row] = float(np.mean([value for value, _ in to_own[:k]]))
        assert ranking.own[position] == pytest.approx(own[row], abs=1e-6)
        assert ranking.closest_own[position] == to_own[0][1]
        nearest = min(named, key=lambda each: distance(store, row, each))
        assert ranking.other[position] == nearest
        assert ranking.other_distance[position] == pytest.approx(distance(store, row, nearest), abs=1e-6)
        theirs = [each for each in named if store.face_person[each] == store.face_person[nearest]]
        count = min(k, len(theirs))
        typical = float(np.mean(sorted(distance(store, row, each) for each in theirs)[:count]))
        closer[row] = own[row] - typical
        assert ranking.other_typical[position] == pytest.approx(typical, abs=1e-6)
        assert ranking.closer[position] == pytest.approx(closer[row], abs=1e-6)
    orders: tuple[tuple[Order, dict[int, float]], ...] = (("unlike", own), ("closer_to_other", closer))
    for order, score in orders:
        values = ranking.own if order == "unlike" else ranking.closer
        ids = [store.face_ids[row] for row in mine]
        positions = ranking.positions(order).tolist()
        assert positions == sorted(range(len(mine)), key=lambda p: (-values[p], ids[p]))
        expected = [score[mine[p]] for p in positions]
        assert all(first >= second - 2e-6 for first, second in itertools.pairwise(expected))


@pytest.mark.parametrize("neighbors", [1, 5, 20, 100])
def test_the_ranking_and_the_other_person_match_brute_force(neighbors: int) -> None:
    store = random_store()
    check_against_brute_force(store, BIG, OutlierEngine(store, neighbors=neighbors).rank("person-0"), neighbors)


@pytest.mark.parametrize("threaded_cells", [1, 1 << 40])
@pytest.mark.parametrize("block_cells", [1, 100, 1000, 1 << 20])
def test_results_are_the_same_for_every_block_size(
    monkeypatch: pytest.MonkeyPatch, block_cells: int, threaded_cells: int
) -> None:
    monkeypatch.setattr("immich_merge.outliers.THREADED_CELLS", threaded_cells)
    store = random_store()
    ranking = OutlierEngine(store, neighbors=5, block_cells=block_cells).rank("person-0")
    check_against_brute_force(store, BIG, ranking, 5)


def test_a_face_is_never_its_own_neighbor_even_beside_an_identical_one() -> None:
    vectors = np.array([[1, 0], [1, 0], [1, 0], [0, 1]], dtype=np.float32)
    store = build_store(vectors, [0, 0, 0, 0], [("Twin", False)])
    ranking = OutlierEngine(store, neighbors=2).rank("person-0")
    assert ranking.own.tolist() == pytest.approx([0, 0, 0, 1])
    assert all(ranking.closest_own[position] != row for position, row in enumerate(ranking.rows))


def test_identical_faces_are_ordered_by_face_id() -> None:
    store = build_store(np.ones((4, 2), dtype=np.float32), [0, 0, 0, 0], [("Same", False)])
    ranking = OutlierEngine(store).rank("person-0")
    ids = [store.face_ids[int(ranking.rows[int(p)])] for p in ranking.positions("unlike")]
    assert ids == sorted(store.face_ids)


def test_a_person_with_one_face_has_no_own_distance() -> None:
    store = random_store()
    ranking = OutlierEngine(store).rank(f"person-{ONE}")
    assert ranking.k == 0
    assert np.isnan(ranking.own).all() and np.isnan(ranking.closer).all() and np.isnan(ranking.other_typical).all()
    assert ranking.closest_own.tolist() == [-1]
    assert ranking.other[0] >= 0
    assert ranking.positions("closer_to_other").tolist() == [0]


def test_a_person_with_two_faces_compares_them_with_each_other() -> None:
    store = random_store()
    check_against_brute_force(store, TWO, OutlierEngine(store).rank(f"person-{TWO}"), 20)


def test_a_person_with_no_store_face_ranks_nothing_and_an_unknown_one_is_refused() -> None:
    store = build_store(np.ones((1, 2), dtype=np.float32), [0], [("Here", False), ("Empty", False)])
    engine = OutlierEngine(store)
    assert engine.rank("person-1").rows.size == 0
    with pytest.raises(UnknownPersonError):
        engine.rank("gone")


def test_with_no_other_named_person_there_is_no_other_face() -> None:
    vectors = np.random.default_rng(1).standard_normal((6, 4)).astype(np.float32)
    store = build_store(vectors, [0, 0, 0, 1, 1, LOOSE], [("Only", False), (None, False)])
    ranking = OutlierEngine(store).rank("person-0")
    assert ranking.other.tolist() == [-1, -1, -1]
    assert np.isnan(ranking.other_distance).all() and np.isnan(ranking.closer).all()
    assert len(ranking.positions("closer_to_other")) == 3


def test_a_hidden_named_person_is_the_other_person() -> None:
    vectors = np.array([[1, 0], [0.9, 0.1], [1, 0.01], [0, 1]], dtype=np.float32)
    store = build_store(vectors, [0, 0, 1, 2], [("Mine", False), ("Hidden", True), ("Far", False)])
    ranking = OutlierEngine(store).rank("person-0")
    assert [int(store.face_person[int(row)]) for row in ranking.other] == [1, 1]


def test_a_nearly_emptied_person_does_not_cut_the_own_mean_of_their_wrong_faces() -> None:
    noise = np.random.default_rng(2).standard_normal((36, 8)).astype(np.float32) * 0.02
    centers = np.repeat(np.eye(8, dtype=np.float32)[:2], (30, 6), axis=0)
    store = build_store((centers + noise).astype(np.float32), [0] * 35 + [1], [("Holder", False), ("Owner", False)])
    ranking = OutlierEngine(store).rank("person-0")
    wrong = ranking.rows >= 30
    assert (ranking.closer[wrong] > 0.5).all()
    assert (ranking.closer[~wrong] < 0).all()


@pytest.mark.parametrize("person", [BIG, TWO, ONE])
def test_named_faces_alone_rank_as_they_do_among_all(person: int) -> None:
    store = random_store()
    full = OutlierEngine(store, neighbors=5).rank(f"person-{person}")
    picked = full.rows[::-7]
    engine = OutlierEngine(store, neighbors=5)
    alone = engine.of_faces(f"person-{person}", picked)
    assert alone.rows.tolist() == picked.tolist()
    assert alone.k == full.k
    at = np.searchsorted(full.rows, picked)
    for name in ("own", "other_distance", "other_typical", "closer"):
        assert getattr(alone, name) == pytest.approx(getattr(full, name)[at], abs=1e-6, nan_ok=True)
    assert alone.closest_own.tolist() == full.closest_own[at].tolist()
    assert alone.other.tolist() == full.other[at].tolist()
    cached = engine.rank(f"person-{person}")
    assert cached.rows.tolist() == full.rows.tolist()
    assert engine.of_faces(f"person-{person}", picked) is cached


def test_named_faces_alone_are_ranked_again_once_the_assignments_change() -> None:
    store = random_store()
    engine = OutlierEngine(store, neighbors=5)
    before = engine.rank("person-0")
    owners = {
        face_id: (None if store.face_person[row] == LOOSE else store.people[int(store.face_person[row])].id)
        for row, face_id in enumerate(store.face_ids)
    }
    owners[store.face_ids[int(before.closest_own[-1])]] = None
    store.apply_assignments(AssignmentSnapshot(store.people, owners))
    picked = before.rows[-1:]
    after = engine.of_faces("person-0", picked)
    full = OutlierEngine(store, neighbors=5).rank("person-0")
    at: int = full.rows.tolist().index(int(picked[0]))
    here = after.rows.tolist().index(int(picked[0]))
    assert after.closest_own[here] == full.closest_own[at] != before.closest_own[-1]
    assert after.own[here] == pytest.approx(full.own[at], abs=1e-6)


def test_the_cache_holds_until_the_assignments_change() -> None:
    store = random_store()
    engine = OutlierEngine(store)
    first = engine.rank("person-0")
    assert engine.rank("person-0") is first
    owners = {
        face_id: (None if store.face_person[row] == LOOSE else store.people[int(store.face_person[row])].id)
        for row, face_id in enumerate(store.face_ids)
    }
    owners[store.face_ids[0]] = None
    store.apply_assignments(AssignmentSnapshot(store.people, owners))
    second = engine.rank("person-0")
    assert second is not first
    assert second.rows.size == first.rows.size - 1


def test_migration_adds_the_confirmations_table(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "state.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    for version, script in enumerate(MIGRATIONS[:-1], start=1):
        conn.executescript(f"BEGIN;{script}INSERT INTO schema_version (version) VALUES ({version});COMMIT;")
    conn.close()
    with closing(open_state(tmp_path)) as upgraded:
        columns = [row[1] for row in upgraded.execute("PRAGMA table_info(confirmations)")]
        assert upgraded.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == len(MIGRATIONS)
    assert columns == ["owner_id", "person_id", "face_id", "created_at"]


def answers(config: Path) -> list[tuple[str, bool, str]]:
    return [
        (each["action"], each["bulk"], each["detail"]["candidate_id"])
        for each in list_decisions(user_state(config), 0, 100)[0]
    ]


def test_storing_and_clearing_are_idempotent_and_record_each_change_once(tmp_path: Path) -> None:
    add_confirmations(user_state(tmp_path), "p", {"f": {"own_distance": 0.5}}, "page")
    add_confirmations(user_state(tmp_path), "p", {"f": {}, "g": {}}, "page")
    assert confirmed_faces(user_state(tmp_path), "p") == {"f", "g"}
    assert confirmed_faces(user_state(tmp_path), "q") == set()
    assert clear_confirmations(user_state(tmp_path), "p", ["f", "f", "none"], "page") == 1
    assert clear_confirmations(user_state(tmp_path), "p", ["f"], "page") == 0
    assert confirmed_faces(user_state(tmp_path), "p") == {"g"}
    assert answers(tmp_path) == [("confirm", False, "f"), ("confirm", True, "g"), ("unconfirm", True, "f")]
    first = list_decisions(user_state(tmp_path), 0, 100)[0][0]["detail"]
    assert first == {"anchor_id": "p", "candidate_kind": "face", "candidate_id": "f", "proposed": {"own_distance": 0.5}}


def test_a_confirmation_and_a_dismissal_of_one_pair_each_count_as_another_answer(tmp_path: Path) -> None:
    add_dismissal(user_state(tmp_path), "p", "face", "f")
    add_confirmations(user_state(tmp_path), "p", {"f": {}})
    add_dismissal(user_state(tmp_path), "p", "face", "f")
    add_confirmations(user_state(tmp_path), "p", {"f": {}})
    assert [each[0] for each in answers(tmp_path)] == ["not_same", "confirm", "not_same", "confirm"]


class Reviewed(Recorder):
    """The recording app, with the anchor's outliers at hand."""

    def outliers(self, **params: Any) -> dict[str, Any]:
        response = self.client.get(f"/api/people/{self.anchor}/outliers", params=params)
        assert response.status_code == 200, response.text
        body: dict[str, Any] = response.json()
        return body

    def confirm(self, face_ids: list[str], path: str = "/api/confirmations") -> Any:
        return self.client.post(path, json={"person_id": self.anchor, "face_ids": face_ids}, headers=PAGE)


@pytest.fixture
def reviewed(tmp_path: Path, corpus: Corpus) -> Reviewed:
    return Reviewed(tmp_path, corpus)


def test_the_answer_lists_the_faces_most_unlike_first(reviewed: Reviewed) -> None:
    document = reviewed.outliers()
    total = reviewed.workbench.person(reviewed.anchor).face_count
    assert (document["person_id"], document["total"], document["confirmed"], document["k"]) == (
        reviewed.anchor,
        total,
        0,
        min(20, total - 1),
    )
    own = [face["own_distance"] for face in document["faces"]]
    assert own == sorted(own, reverse=True)
    first = document["faces"][0]
    listed = reviewed.client.get(f"/api/people/{reviewed.anchor}/faces", params={"limit": 1000}).json()["faces"]
    assert {key: first[key] for key in listed[0]} in listed
    assert first["closest_own_face_id"] in {face["id"] for face in listed}
    assert first["other"]["person_id"] != reviewed.anchor and first["other"]["name"]
    assert len(reviewed.outliers(limit=1)["faces"]) == 1


def test_a_confirmation_hides_the_face_and_keeps_the_ranking(reviewed: Reviewed) -> None:
    before = reviewed.outliers()
    top = before["faces"][0]["id"]
    assert reviewed.confirm([top, top]).json() == {"person_id": reviewed.anchor, "face_ids": [top]}
    after = reviewed.outliers()
    assert after["seconds"] == before["seconds"], "the ranking was computed again"
    assert reviewed.outliers(order="closer_to_other")["seconds"] == before["seconds"]
    assert (after["confirmed"], after["total"]) == (1, before["total"])
    assert top not in [face["id"] for face in after["faces"]]
    shown = reviewed.outliers(confirmed=True)["faces"]
    assert [face["confirmed"] for face in shown if face["id"] == top] == [True]
    cleared = reviewed.confirm([top], "/api/confirmations/clear").json()
    assert cleared == {"person_id": reviewed.anchor, "face_ids": [top], "cleared": 1}
    assert reviewed.outliers()["faces"][0]["id"] == top


def test_a_confirmation_records_what_was_shown(reviewed: Reviewed) -> None:
    document = reviewed.outliers()
    shown = document["faces"][0]
    assert reviewed.confirm([shown["id"]]).status_code == 200
    (record,) = reviewed.records()
    assert (record["kind"], record["action"], record["client"], record["bulk"]) == ("person", "confirm", "page", False)
    proposed = record["detail"]["proposed"]
    assert (proposed["own_distance"], proposed["k"], proposed["model"]) == (
        shown["own_distance"],
        document["k"],
        "buffalo_l",
    )
    assert proposed["face"]["sha1"] == f"sha-{shown['asset_id']}"
    assert proposed["face"]["box"] == shown["box"]
    assert proposed["own_face"]["face_id"] == shown["closest_own_face_id"]
    other = shown["other"]
    assert proposed["other"]["face"]["face_id"] == other["face_id"]
    assert {key: proposed["other"][key] for key in ("person_id", "distance", "typical_distance")} == {
        key: other[key] for key in ("person_id", "distance", "typical_distance")
    }
    assert "name" not in str(record["detail"])


def test_a_confirmation_with_no_cached_ranking_computes_the_named_faces_alone(
    reviewed: Reviewed, monkeypatch: pytest.MonkeyPatch
) -> None:
    top = reviewed.workbench.person_faces(reviewed.anchor, limit=1).faces[0].id

    def full_ranking(self: OutlierEngine, person_id: str) -> Ranking:
        raise AssertionError("the whole person was ranked")

    with monkeypatch.context() as patched:
        patched.setattr(OutlierEngine, "rank", full_ranking)
        assert reviewed.confirm([top]).status_code == 200
    (record,) = reviewed.records()
    proposed = record["detail"]["proposed"]
    (shown,) = [face for face in reviewed.outliers(limit=5000, confirmed=True)["faces"] if face["id"] == top]
    assert proposed["own_distance"] == pytest.approx(shown["own_distance"], abs=1e-6)
    assert proposed["own_face"]["face_id"] == shown["closest_own_face_id"]
    assert proposed["other"]["face"]["face_id"] == shown["other"]["face_id"]
    for key in ("distance", "typical_distance"):
        assert proposed["other"][key] == pytest.approx(shown["other"][key], abs=1e-6)


@pytest.mark.parametrize("broken", ["photos", "model"])
def test_a_confirmation_whose_evidence_cannot_be_read_stores_nothing(reviewed: Reviewed, broken: str) -> None:
    top = reviewed.outliers()["faces"][0]["id"]
    if broken == "photos":
        reviewed.stub.reads_fail = "the database is gone"
    else:
        reviewed.stub.fail_routes.add("/api/admin/config")
    assert reviewed.confirm([top]).status_code == 502
    assert reviewed.records() == []
    assert confirmed_faces(user_state(reviewed.config), reviewed.anchor) == set()


def test_a_face_that_is_not_on_the_person_refuses_the_whole_request(reviewed: Reviewed) -> None:
    mine = reviewed.outliers()["faces"][0]["id"]
    for other in (reviewed.face.best_face.id, reviewed.person.best_face.id, "no-such-face"):
        response = reviewed.confirm([mine, other])
        assert response.status_code == 422, response.text
        assert other in response.json()["detail"]
    body = {"person_id": "gone", "face_ids": [mine]}
    assert reviewed.client.post("/api/confirmations", json=body).status_code == 422
    assert reviewed.records() == []
    assert confirmed_faces(user_state(reviewed.config), reviewed.anchor) == set()
    assert reviewed.confirm([reviewed.face.best_face.id], "/api/confirmations/clear").json()["cleared"] == 0


def test_a_confirmation_outlasts_the_face_leaving_and_counts_again_when_it_returns(reviewed: Reviewed) -> None:
    top = reviewed.outliers()["faces"][0]["id"]
    assert reviewed.confirm([top]).status_code == 200
    assert reviewed.stub.library is not None
    reviewed.stub.library.face_person[top] = None
    away = reviewed.outliers()
    assert away["confirmed"] == 0
    assert reviewed.confirm([top]).status_code == 422
    reviewed.stub.library.face_person[top] = reviewed.anchor
    back = reviewed.outliers()
    assert (back["confirmed"], back["assignment_generation"]) == (1, away["assignment_generation"] + 1)


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("outliers", {"limit": 0}),
        ("outliers", {"limit": 5001}),
        ("outliers", {"order": "likeness"}),
    ],
)
def test_a_query_outside_its_range_is_refused(reviewed: Reviewed, path: str, params: dict[str, Any]) -> None:
    assert reviewed.client.get(f"/api/people/{reviewed.anchor}/{path}", params=params).status_code == 422


@pytest.mark.parametrize("path", ["/api/confirmations", "/api/confirmations/clear"])
@pytest.mark.parametrize(
    "body",
    [
        {"person_id": "p", "face_ids": []},
        {"person_id": "p", "face_ids": [""]},
        {"person_id": "p", "face_ids": ["f"] * 501},
        {"person_id": "", "face_ids": ["f"]},
        {"person_id": "p", "face_ids": ["f"], "more": 1},
        {"person_id": "p"},
    ],
)
def test_a_malformed_body_is_refused(reviewed: Reviewed, path: str, body: dict[str, Any]) -> None:
    assert reviewed.client.post(path, json=body).status_code == 422


def test_an_unknown_person_answers_404(reviewed: Reviewed) -> None:
    assert reviewed.client.get("/api/people/gone/outliers").status_code == 404


def test_a_store_that_is_not_ready_answers_503(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus), Workbench(None, "no database"))
    assert client.get("/api/people/x/outliers").status_code == 503
    body = {"person_id": "x", "face_ids": ["f"]}
    assert client.post("/api/confirmations", json=body).status_code == 503
    assert client.post("/api/confirmations/clear", json=body).json()["cleared"] == 0
