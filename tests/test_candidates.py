from dataclasses import replace
from datetime import datetime

import numpy as np
import pytest
import synthetic
from numpy.typing import NDArray

from immich_merge import candidates as candidates_module
from immich_merge.candidates import (
    CLOSE_MARGIN,
    Candidate,
    CandidateEngine,
    SearchResult,
    UnknownAnchorError,
    nearest_faces,
)
from immich_merge.face_store import (
    AssetRecord,
    AssignmentSnapshot,
    FaceSnapshot,
    FaceStore,
    PersonRecord,
)

CAPS = (0.3, 0.5, 0.8, 2.0)


def build(min_faces: int = 1) -> tuple[synthetic.Corpus, FaceStore]:
    corpus = synthetic.small(min_faces=min_faces)
    return corpus, FaceStore(corpus.faces, corpus.assignments)


def brute_force(store: FaceStore, anchor_id: str, cap: float) -> list[dict[str, object]]:
    """A plain full distance matrix, written without the engine's chunking or grouping."""
    people = [p.id for p in store.people]
    anchor_person = people.index(anchor_id)
    faces = store.embeddings
    owner = store.face_person.tolist()
    anchor_faces = [i for i, p in enumerate(owner) if p == anchor_person]
    other_faces = [i for i, p in enumerate(owner) if p != anchor_person]
    distance = 1.0 - faces[other_faces].astype(np.float64) @ faces[anchor_faces].astype(np.float64).T
    anchor_assets = {int(store.face_asset[i]) for i in anchor_faces}
    groups: dict[object, list[int]] = {}
    for position, face in enumerate(other_faces):
        key: object = owner[face] if owner[face] >= 0 else ("loose", face)
        groups.setdefault(key, []).append(position)
    named_on_asset: dict[int, set[int]] = {}
    for face, person in enumerate(owner):
        if person >= 0 and person != anchor_person and store.people[person].name is not None:
            named_on_asset.setdefault(int(store.face_asset[face]), set()).add(person)
    found = []
    for key, positions in groups.items():
        per_face = distance[positions].min(axis=1)
        if per_face.min() > cap:
            continue
        best = positions[int(per_face.argmin())]
        found.append(
            {
                "id": people[key] if isinstance(key, int) else store.face_ids[other_faces[positions[0]]],
                "best": float(per_face.min()),
                "face": store.face_ids[other_faces[best]],
                "anchor": store.face_ids[anchor_faces[int(distance[best].argmin())]],
                "in_cap": int((per_face <= cap).sum()),
                "dists": sorted(round(float(d), 4) for d in per_face if d <= cap),
                "companions": len(
                    set().union(*(named_on_asset.get(int(store.face_asset[other_faces[p]]), set()) for p in positions))
                    - {key}
                ),
                "co": len({int(store.face_asset[other_faces[p]]) for p in positions} & anchor_assets),
                "tie_faces": {
                    store.face_ids[other_faces[p]]
                    for p, d in zip(positions, per_face, strict=True)
                    if d - per_face.min() < 1e-6
                },
                "tie_anchors": {
                    store.face_ids[anchor_faces[a]]
                    for a, d in enumerate(distance[best])
                    if d - distance[best].min() < 1e-6
                },
            }
        )
    found.sort(key=lambda item: (item["best"], item["id"]))  # type: ignore[arg-type,return-value]
    return found


def nearest_other(store: FaceStore, anchor_id: str, candidate_id: str) -> tuple[float, str, set[str]] | None:
    """By a full matrix, the distance to the nearest other named person, that person, and the faces that tie for it."""
    anchor = store.person_index[anchor_id]
    own = store.person_index.get(candidate_id)
    if own is None:
        row = store.face_index[candidate_id]
        mine = [row]
        own = int(store.face_person[row])
    else:
        mine = [i for i, p in enumerate(store.face_person.tolist()) if p == own]
    theirs = [
        i
        for i, p in enumerate(store.face_person.tolist())
        if p >= 0 and p not in (anchor, own) and store.people[p].name is not None
    ]
    if not theirs:
        return None
    faces = store.embeddings.astype(np.float64)
    distance = np.maximum(0.0, 1.0 - faces[mine] @ faces[theirs].T).min(axis=0)
    least = float(distance.min())
    person = store.people[int(store.face_person[theirs[int(distance.argmin())]])].id
    return least, person, {store.face_ids[f] for f, d in zip(theirs, distance, strict=True) if d - least < 1e-6}


def assert_other(store: FaceStore, anchor_id: str, candidate: Candidate) -> None:
    expected = nearest_other(store, anchor_id, candidate.id)
    other = candidate.also_close_to
    if expected is None or expected[0] - candidate.best_distance > CLOSE_MARGIN:
        assert other is None
        return
    assert other is not None
    distance, person_id, faces = expected
    assert other.distance == pytest.approx(distance, abs=1e-5)
    assert other.face_id in faces
    person = store.people[int(store.face_person[store.face_index[other.face_id]])]
    assert (other.person_id, other.name, other.is_hidden) == (person.id, person.name, person.is_hidden)
    if len(faces) == 1:
        assert other.person_id == person_id


def assert_matches(store: FaceStore, result: SearchResult, anchor_id: str, cap: float) -> None:
    expected = brute_force(store, anchor_id, cap)
    assert [c.id for c in result.candidates] == [item["id"] for item in expected]
    for candidate, item in zip(result.candidates, expected, strict=True):
        assert candidate.best_distance == pytest.approx(item["best"], abs=1e-5)
        assert candidate.best_face.id in item["tie_faces"]  # type: ignore[operator]
        assert candidate.anchor_face_id in item["tie_anchors"]  # type: ignore[operator]
        assert candidate.in_cap_count == item["in_cap"]
        assert candidate.co_occurrence == item["co"]
        assert candidate.in_cap_distances == pytest.approx(item["dists"], abs=1.1e-4)  # type: ignore[arg-type]
        assert len(candidate.in_cap_distances) == candidate.in_cap_count
        assert candidate.known_companions == item["companions"]
        assert_other(store, anchor_id, candidate)


def assert_same_candidates(actual: tuple[Candidate, ...], expected: tuple[Candidate, ...]) -> None:
    """Equal except that distances may differ in the last float32 bits when block shapes differ.

    Such a difference can put a distance on the other side of a rounding step, so the rounded ones may differ by one.
    """
    assert [c.id for c in actual] == [c.id for c in expected]
    for got, want in zip(actual, expected, strict=True):
        assert got.best_distance == pytest.approx(want.best_distance, abs=1e-6)
        other, wanted = got.also_close_to, want.also_close_to
        if other is not None and wanted is not None:
            assert other.distance == pytest.approx(wanted.distance, abs=1e-6)
            got = replace(got, also_close_to=replace(other, distance=wanted.distance))
        assert got.in_cap_distances == pytest.approx(want.in_cap_distances, abs=1.1e-4)
        got = replace(got, in_cap_distances=want.in_cap_distances)
        assert replace(got, best_distance=0.0) == replace(want, best_distance=0.0)


def anchors_of(corpus: synthetic.Corpus) -> list[str]:
    return [corpus.largest_person[i] for i in (0, 2, 3, 12)]


def test_engine_matches_brute_force() -> None:
    corpus, store = build()
    engine = CandidateEngine(store)
    for anchor_id in anchors_of(corpus):
        for cap in CAPS:
            result = engine.search(anchor_id, cap)
            assert result.method == "exact"
            assert_matches(store, result, anchor_id, cap)


def test_exemplar_path_equals_exact_path() -> None:
    corpus, store = build()
    exact = CandidateEngine(store)
    pruned = CandidateEngine(store, budget=1, max_exemplars=4, block_cells=500)
    for anchor_id in anchors_of(corpus):
        for cap in CAPS:
            expected = exact.search(anchor_id, cap)
            result = pruned.search(anchor_id, cap)
            assert result.method == "exemplar"
            assert result.survivors <= result.candidate_faces
            assert_same_candidates(result.candidates, expected.candidates)
            assert_matches(store, result, anchor_id, cap)
    tight = pruned.search(corpus.largest_person[0], 0.3)
    assert tight.survivors < tight.candidate_faces


def test_exemplar_path_with_more_exemplars_than_anchor_faces() -> None:
    corpus, store = build()
    anchor_id = corpus.largest_person[4]
    result = CandidateEngine(store, budget=1, max_exemplars=10_000).search(anchor_id, 0.5)
    assert result.method == "exemplar"
    assert_same_candidates(result.candidates, CandidateEngine(store).search(anchor_id, 0.5).candidates)


@pytest.mark.parametrize("min_faces", [1, 2, 10])
def test_identity_recovery(min_faces: int) -> None:
    corpus, store = build(min_faces)
    engine = CandidateEngine(store)
    for identity in corpus.named_identities:
        anchor_id = corpus.largest_person.get(identity)
        if anchor_id is None:
            continue
        expected = {
            face_id
            for face_id, who in zip(store.face_ids, corpus.identity_of_face.tolist(), strict=True)
            if who == identity
        }
        members = {face_id for face_id, person in corpus.assignments.face_person.items() if person == anchor_id}
        for _ in range(20):
            found = engine.search(anchor_id, 0.3).candidates
            if not found:
                break
            for candidate in found:
                if candidate.person_id is None:
                    members.add(candidate.best_face.id)
                else:
                    members |= {f for f, p in corpus.assignments.face_person.items() if p == candidate.person_id}
            store.apply_assignments(
                AssignmentSnapshot(
                    store.people, {**corpus.assignments.face_person, **dict.fromkeys(members, anchor_id)}
                )
            )
        assert members == expected
        store.apply_assignments(corpus.assignments)


def test_lookalikes_sit_between_the_default_threshold_and_the_cap() -> None:
    corpus, store = build()
    engine = CandidateEngine(store)
    nearest: list[float] = []
    for first, second in corpus.lookalike_pairs:
        anchor_id = corpus.largest_person[first]
        partner = {
            p
            for p, who in zip(corpus.assignments.face_person.values(), corpus.identity_of_face.tolist(), strict=True)
            if who == second
        }
        partner.discard(None)
        near = [c for c in engine.search(anchor_id, 0.3).candidates if c.person_id in partner]
        wide = [c for c in engine.search(anchor_id, 0.8).candidates if c.person_id in partner]
        assert near == []
        assert wide
        assert all(0.3 < c.best_distance < 0.8 for c in wide)
        nearest.append(min(c.best_distance for c in wide))
    assert 0.3 < min(nearest) < 0.6


def test_candidate_fields_for_person_and_loose_face() -> None:
    corpus, store = build()
    result = CandidateEngine(store).search(corpus.largest_person[0], 2.0)
    kinds = {c.kind for c in result.candidates}
    assert kinds == {"person", "face"}
    person = next(c for c in result.candidates if c.kind == "person" and c.name is not None)
    assert person.face_count == int(store.person_face_counts[store.person_index[person.id]])
    assert person.best_face.asset_id in {a.id for a in store.assets}
    row = store.face_index[person.best_face.id]
    assert person.best_face.box == tuple(store.boxes[row].tolist())
    assert person.photo_date == store.assets[int(store.face_asset[row])].local_datetime
    loose = next(c for c in result.candidates if c.kind == "face")
    assert (loose.person_id, loose.name, loose.is_hidden, loose.face_count) == (None, None, False, 1)
    assert loose.co_occurrence in (0, 1)
    assert loose.id == loose.best_face.id
    assert any(c.is_hidden for c in result.candidates)
    assert any(c.co_occurrence > 0 for c in result.candidates)
    distances = [c.best_distance for c in result.candidates]
    assert distances == sorted(distances)
    assert result.anchor_faces + result.candidate_faces == len(store.face_ids)


def test_cache_hit_and_generation_invalidation() -> None:
    corpus, store = build()
    engine = CandidateEngine(store, cache_size=2)
    anchor_id = corpus.largest_person[0]
    first = engine.search(anchor_id, 0.5)
    assert engine.search(anchor_id, 0.5) is first
    assert engine.search(anchor_id, 0.4) is not first
    store.apply_assignments(corpus.assignments)
    assert engine.search(anchor_id, 0.5) is first
    moved = dict(corpus.assignments.face_person)
    moved[next(face_id for face_id, person in moved.items() if person is None)] = anchor_id
    store.apply_assignments(AssignmentSnapshot(corpus.assignments.people, moved))
    second = engine.search(anchor_id, 0.5)
    assert second is not first
    other = corpus.largest_person[2]
    engine.search(other, 0.5)
    engine.search(other, 0.6)
    assert engine.search(anchor_id, 0.5) is not second


def test_error_paths_and_empty_anchor() -> None:
    corpus, store = build()
    engine = CandidateEngine(store)
    with pytest.raises(UnknownAnchorError):
        engine.search("no-such-person", 0.5)
    with pytest.raises(KeyError):
        engine.search("no-such-person", 0.5)
    for bad in (0.0, -0.1, 2.5, float("nan")):
        with pytest.raises(ValueError, match="distance cap"):
            engine.search(corpus.largest_person[0], bad)
    with pytest.raises(ValueError, match="at least 1"):
        CandidateEngine(store, max_exemplars=0)
    emptied = AssignmentSnapshot(store.people, dict.fromkeys(store.face_ids))
    store.apply_assignments(emptied)
    result = engine.search(corpus.largest_person[0], 0.5)
    assert result.candidates == ()
    assert result.anchor_faces == 0
    assert result.method == "exact"


def test_nothing_in_cap_returns_no_candidates() -> None:
    corpus, store = build()
    result = CandidateEngine(store).search(corpus.largest_person[0], 1e-6)
    assert result.candidates == ()
    assert result.survivors == result.candidate_faces


def test_candidate_is_a_value() -> None:
    corpus, store = build()
    candidate = CandidateEngine(store).search(corpus.largest_person[0], 0.5).candidates[0]
    assert isinstance(candidate, Candidate)
    assert candidate.id == (candidate.person_id or candidate.best_face.id)


def test_anchor_blocks_merge_to_the_brute_force_answer() -> None:
    corpus, store = build()
    engine = CandidateEngine(store, anchor_block=7, block_cells=50)
    for anchor_id in anchors_of(corpus):
        for cap in CAPS:
            assert_matches(store, engine.search(anchor_id, cap), anchor_id, cap)
    with pytest.raises(ValueError, match="anchor_block"):
        CandidateEngine(store, anchor_block=0)


@pytest.mark.parametrize("cap", [0.3, 0.5, 0.8])
@pytest.mark.parametrize("offset", [5e-5, 1e-4, 2e-4, 5e-4])
def test_exemplar_radius_survives_float32_rounding(cap: float, offset: float) -> None:
    """An anchor face a hair from its exemplar has a float32 dot of exactly 1, which must not zero the radius."""
    alpha = float(np.arccos(1 - cap)) - 1e-6
    angles = [0.0, offset, offset + alpha]
    embeddings = np.array([[np.cos(t), np.sin(t)] for t in angles], dtype=np.float32)
    faces = FaceSnapshot(
        ["x", "a", "c"],
        embeddings,
        np.array([0, 1, 2], dtype=np.int32),
        np.zeros((3, 4), dtype=np.int32),
        np.ones((3, 2), dtype=np.int32),
        [AssetRecord(f"s{i}", datetime(2020, 1, 1)) for i in range(3)],
    )
    people = [PersonRecord("anchor", None, False), PersonRecord("other", None, False)]
    store = FaceStore(faces, AssignmentSnapshot(people, {"x": "anchor", "a": "anchor", "c": "other"}))
    exact = CandidateEngine(store).search("anchor", cap)
    pruned = CandidateEngine(store, budget=1, max_exemplars=1).search("anchor", cap)
    assert pruned.method == "exemplar"
    assert [c.id for c in pruned.candidates] == [c.id for c in exact.candidates] == ["other"]


def test_gathered_blocks_stay_within_block_cells(monkeypatch: pytest.MonkeyPatch) -> None:
    corpus, store = build()
    block_cells = store.dimension * 40
    sizes: list[int] = []
    original = candidates_module._gather  # pyright: ignore[reportPrivateUsage]

    def spy(embeddings: NDArray[np.float32], rows: NDArray[np.intp]) -> NDArray[np.float32]:
        block = original(embeddings, rows)
        sizes.append(int(block.size))
        return block

    monkeypatch.setattr(candidates_module, "_gather", spy)
    anchor_id = corpus.largest_person[0]
    for engine in (
        CandidateEngine(store, block_cells=block_cells),
        CandidateEngine(store, block_cells=block_cells, budget=1, max_exemplars=4),
    ):
        assert_matches(store, engine.search(anchor_id, 0.5), anchor_id, 0.5)
    assert sizes
    assert max(sizes) <= block_cells


def test_skip_ranges_hold_at_every_step_and_block() -> None:
    """At these sizes the rows go 12 to a held block, 4 to a step, and the targets 12 to a block."""
    generator = np.random.default_rng(0)
    embeddings = generator.standard_normal((40, 4)).astype(np.float32)
    embeddings /= np.linalg.norm(embeddings, axis=1, keepdims=True)
    person = np.sort(generator.integers(0, 6, 40))
    rows = np.arange(40, dtype=np.intp)
    skip = (np.searchsorted(person, person), np.searchsorted(person, person, side="right"))
    distance, position = nearest_faces(embeddings, rows, rows, skip=skip, block_cells=48, target_block=12)
    dots = np.where(person[:, None] == person[None, :], -np.inf, embeddings @ embeddings.T)
    assert position.tolist() == dots.argmax(axis=1).tolist()
    np.testing.assert_allclose(distance, 1.0 - dots.max(axis=1), atol=1e-6)


def test_co_occurrence_counts_photos_not_faces() -> None:
    embeddings = np.array([[1.0, 0.0], [0.99, 0.1], [0.98, 0.2], [0.97, 0.24], [0.9, 0.4]], dtype=np.float32)
    # Photo 0 holds two anchor faces and two faces of the candidate, photo 1 holds one more of the candidate.
    faces = FaceSnapshot(
        ["a1", "a2", "c1", "c2", "c3"],
        embeddings,
        np.array([0, 0, 0, 0, 1], dtype=np.int32),
        np.zeros((5, 4), dtype=np.int32),
        np.ones((5, 2), dtype=np.int32),
        [AssetRecord("photo0", datetime(2020, 1, 1)), AssetRecord("photo1", datetime(2021, 1, 1))],
    )
    people = [PersonRecord("anchor", None, False), PersonRecord("cand", None, False)]
    mapping = {"a1": "anchor", "a2": "anchor", "c1": "cand", "c2": "cand", "c3": "cand"}
    store = FaceStore(faces, AssignmentSnapshot(people, mapping))
    candidate = CandidateEngine(store).search("anchor", 2.0).candidates[0]
    assert candidate.face_count == 3
    assert candidate.co_occurrence == 1


def test_known_companions_and_distances_are_not_trivial() -> None:
    corpus, store = build()
    result = CandidateEngine(store).search(corpus.largest_person[0], 0.8)
    assert any(c.known_companions > 0 for c in result.candidates)
    assert any(len(c.in_cap_distances) > 1 for c in result.candidates)
    for candidate in result.candidates:
        assert list(candidate.in_cap_distances) == sorted(candidate.in_cap_distances)
        assert candidate.in_cap_distances[0] == pytest.approx(candidate.best_distance, abs=1e-4)


def test_known_companions_count_named_people_once_and_skip_the_anchor() -> None:
    # Photos 0 and 1 hold candidate C, and photo 0 also holds anchor A and named people N and H (hidden).
    # Photo 1 holds N again and an unnamed person U.
    # Only N and H are companions of C, each once.
    faces = [(0, "A"), (0, "N"), (0, "H"), (0, "C"), (1, "N"), (1, "U"), (1, "C")]
    ids = [f"f{i}" for i in range(len(faces))]
    vectors = np.zeros((len(faces), 4), dtype=np.float32)
    vectors[:, 0] = 1.0
    vectors[:, 1] = np.arange(len(faces)) * 0.01
    people = [
        PersonRecord("A", "Anchor", False),
        PersonRecord("N", "Named", False),
        PersonRecord("H", "Hidden", True),
        PersonRecord("C", None, False),
        PersonRecord("U", None, False),
    ]
    snapshot = FaceSnapshot(
        face_ids=ids,
        embeddings=vectors,
        face_asset=np.array([asset for asset, _ in faces], dtype=np.int32),
        boxes=np.zeros((len(faces), 4), dtype=np.int32),
        image_sizes=np.ones((len(faces), 2), dtype=np.int32),
        assets=[AssetRecord(f"a{i}", datetime(2020, 1, 1 + i)) for i in range(2)],
    )
    store = FaceStore(snapshot, AssignmentSnapshot(people, {ids[i]: person for i, (_, person) in enumerate(faces)}))
    by_id = {c.id: c for c in CandidateEngine(store).search("A", 2.0).candidates}
    assert by_id["C"].known_companions == 2
    assert by_id["N"].known_companions == 1
    assert by_id["U"].known_companions == 1


def test_a_match_is_the_searchs_own_best_pair_whatever_the_distance() -> None:
    corpus, store = build()
    engine = CandidateEngine(store)
    for anchor_id in anchors_of(corpus):
        found = engine.search(anchor_id, 2.0).candidates
        people = [each.id for each in found if each.kind == "person"]
        faces = [each.id for each in found if each.kind == "face"]
        matches = engine.match(anchor_id, people, faces)
        assert set(matches) == {(each.kind, each.id) for each in found}
        for each in found:
            match = matches[each.kind, each.id]
            assert match.distance == pytest.approx(each.best_distance, abs=1e-6)
            assert (match.face_id, match.anchor_face_id) == (each.best_face.id, each.anchor_face_id)


def test_a_match_leaves_out_what_the_store_cannot_compare() -> None:
    corpus, store = build()
    engine = CandidateEngine(store)
    anchor, other = corpus.largest_person[0], corpus.largest_person[1]
    own = store.face_ids[int(np.flatnonzero(store.face_person == store.person_index[anchor])[0])]
    assert engine.match("nobody", [other], []) == {}
    assert engine.match(anchor, [], []) == {}
    assert set(engine.match(anchor, [anchor, "nobody", other], [own, "no-face"])) == {("person", other)}


def planar(faces: list[tuple[str, str | None, float]], people: list[PersonRecord]) -> FaceStore:
    """One face a photo on the unit circle, each at the distance its angle gives from the face at distance 0."""
    angles = np.array([np.arccos(1 - distance) for _, _, distance in faces])
    snapshot = FaceSnapshot(
        [face_id for face_id, _, _ in faces],
        np.stack([np.cos(angles), np.sin(angles)], axis=1).astype(np.float32),
        np.arange(len(faces), dtype=np.int32),
        np.zeros((len(faces), 4), dtype=np.int32),
        np.ones((len(faces), 2), dtype=np.int32),
        [AssetRecord(f"s{i}", datetime(2020, 1, 1)) for i in range(len(faces))],
    )
    return FaceStore(snapshot, AssignmentSnapshot(people, {face_id: person for face_id, person, _ in faces}))


def on_circle(angle: float) -> float:
    return float(1 - np.cos(angle))


ANCHOR = PersonRecord("A", "Anchor", False)
CANDIDATE = PersonRecord("C", None, False)
SAM = PersonRecord("S", "Sam", False)


def also(store: FaceStore, candidate_id: str = "C") -> Candidate:
    return next(c for c in CandidateEngine(store).search("A", 2.0).candidates if c.id == candidate_id)


@pytest.mark.parametrize(("beyond", "warned"), [(-0.04, True), (0.0, True), (0.049, True), (0.051, False)])
def test_a_candidate_warns_up_to_the_margin_beyond_its_best_distance(beyond: float, warned: bool) -> None:
    at = float(np.arccos(0.8))
    sam = on_circle(at + float(np.arccos(1 - (0.2 + beyond))))
    store = planar([("a", "A", 0.0), ("c", "C", 0.2), ("s", "S", sam)], [ANCHOR, CANDIDATE, SAM])
    candidate = also(store)
    assert candidate.best_distance == pytest.approx(0.2, abs=1e-6)
    if warned:
        assert candidate.also_close_to is not None
        assert (candidate.also_close_to.name, candidate.also_close_to.face_id) == ("Sam", "s")
        assert candidate.also_close_to.distance == pytest.approx(0.2 + beyond, abs=1e-5)
    else:
        assert candidate.also_close_to is None
    other = CandidateEngine(store).match("A", ["C"], [])["person", "C"].other
    assert other is not None
    assert (other.person_id, other.distance) == ("S", pytest.approx(0.2 + beyond, abs=1e-5))


def test_any_face_of_the_candidate_counts_and_not_only_the_one_nearest_the_anchor() -> None:
    faces: list[tuple[str, str | None, float]] = [
        ("a", "A", 0.0),
        ("c1", "C", 0.2),
        ("c2", "C", on_circle(1.5)),
        ("s", "S", on_circle(1.5 + float(np.arccos(0.99)))),
    ]
    store = planar(faces, [ANCHOR, CANDIDATE, SAM])
    (candidate,) = CandidateEngine(store).search("A", 0.3).candidates
    assert (candidate.best_face.id, candidate.in_cap_count) == ("c1", 1)
    assert candidate.also_close_to is not None
    assert candidate.also_close_to.distance == pytest.approx(0.01, abs=1e-5)


def test_the_other_person_is_never_the_anchor_or_the_candidate_and_a_hidden_one_counts() -> None:
    faces: list[tuple[str, str | None, float]] = [
        ("a", "A", 0.0),
        ("n1", "N", 0.1),
        ("n2", "N", 0.1),
        ("x", None, 0.1),
    ]
    named = PersonRecord("N", "Nora", False)
    store = planar(faces, [ANCHOR, named])
    assert also(store, "N").also_close_to is None
    assert CandidateEngine(store).match("A", ["N"], [])["person", "N"].other is None
    loose = also(store, "x").also_close_to
    assert loose is not None
    assert (loose.person_id, loose.distance) == ("N", pytest.approx(0.0, abs=1e-6))
    hidden = planar(faces, [ANCHOR, replace(named, is_hidden=True)])
    other = also(hidden, "x").also_close_to
    assert other is not None
    assert other.is_hidden


def test_an_unnamed_anchor_and_a_rename_are_read_again() -> None:
    faces: list[tuple[str, str | None, float]] = [("a", "A", 0.0), ("c", "C", 0.2), ("s", "S", 0.2)]
    mapping = {face_id: person for face_id, person, _ in faces}
    anchor = replace(ANCHOR, name=None)
    store = planar(faces, [anchor, CANDIDATE, SAM])
    engine = CandidateEngine(store)

    def names() -> dict[str, str | None]:
        found = engine.search("A", 2.0).candidates
        return {c.id: c.also_close_to.name if c.also_close_to else None for c in found}

    assert names() == {"C": "Sam", "S": None}
    store.apply_assignments(AssignmentSnapshot([anchor, CANDIDATE, replace(SAM, name="Samira")], mapping))
    assert names() == {"C": "Samira", "S": None}
    store.apply_assignments(AssignmentSnapshot([anchor, CANDIDATE, replace(SAM, name=None)], mapping))
    assert names() == {"C": None, "S": None}


def test_small_blocks_give_the_same_other_person() -> None:
    corpus, store = build()
    whole = CandidateEngine(store)
    small = CandidateEngine(store, anchor_block=3, block_cells=store.dimension * 5)
    warned = 0
    for anchor_id in anchors_of(corpus):
        expected = whole.search(anchor_id, 0.6).candidates
        assert_same_candidates(small.search(anchor_id, 0.6).candidates, expected)
        warned += sum(c.also_close_to is not None for c in expected)
        for candidate in expected:
            people, faces = ([candidate.id], []) if candidate.kind == "person" else ([], [candidate.id])
            other = small.match(anchor_id, people, faces)[candidate.kind, candidate.id].other
            wanted = nearest_other(store, anchor_id, candidate.id)
            assert (other is None) == (wanted is None)
            if other is not None and wanted is not None:
                assert other.distance == pytest.approx(wanted[0], abs=1e-5)
    assert warned


@pytest.mark.parametrize("budget", [candidates_module.DEFAULT_BUDGET, 1])
def test_a_hidden_person_is_no_candidate_and_an_unnamed_one_counts_for_nobody(budget: float) -> None:
    corpus, store = build()
    anchor_id = corpus.largest_person[0]
    engine = CandidateEngine(store, budget=budget)
    plain = engine.search(anchor_id, 2.0)
    near = [each.also_close_to.person_id for each in plain.candidates if each.also_close_to is not None]
    left_out = max(set(near), key=near.count)
    row = store.person_index[left_out]
    result = engine.search(anchor_id, 2.0, hidden=[row], unnamed=[row])
    assert engine.search(anchor_id, 2.0) is plain
    assert engine.search(anchor_id, 2.0, hidden=[row], unnamed=[row]) is result
    assert result.candidate_faces == plain.candidate_faces - int(store.person_face_counts[row])

    people = [replace(each, name=None) if each.id == left_out else each for each in corpus.assignments.people]
    without = FaceStore(corpus.faces, replace(corpus.assignments, people=people))
    expected = CandidateEngine(without, budget=budget).search(anchor_id, 2.0).candidates
    assert_same_candidates(result.candidates, tuple(each for each in expected if each.id != left_out))
    assert any(each.known_companions != other.known_companions for each, other in _pairs(plain, result))

    match = engine.match(anchor_id, [], [store.face_ids[0]], unnamed=[row])
    assert all(each.other is None or each.other.person_id != left_out for each in match.values())


def _pairs(before: SearchResult, after: SearchResult) -> list[tuple[Candidate, Candidate]]:
    """Each candidate that both searches found, as each showed it."""
    found = {each.id: each for each in after.candidates}
    return [(each, found[each.id]) for each in before.candidates if each.id in found]
