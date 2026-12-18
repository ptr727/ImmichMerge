from dataclasses import replace
from datetime import datetime

import numpy as np
import pytest

from immich_people_merge.face_store import (
    AssetEdit,
    AssetRecord,
    AssignmentSnapshot,
    CapacityExhausted,
    FaceSnapshot,
    FaceStore,
    FixtureSource,
    PersonRecord,
)


def build_faces(embeddings: list[list[float]] | None = None) -> FaceSnapshot:
    rows = embeddings or [[3.0, 4.0], [0.0, 2.0], [1.0, 0.0]]
    count = len(rows)
    return FaceSnapshot(
        face_ids=[f"f{i}" for i in range(count)],
        embeddings=np.array(rows, dtype=np.float32),
        face_asset=np.array([i % 2 for i in range(count)], dtype=np.int32),
        boxes=np.tile(np.array([1, 2, 3, 4], dtype=np.int32), (count, 1)),
        image_sizes=np.tile(np.array([100, 80], dtype=np.int32), (count, 1)),
        assets=[AssetRecord("a0", datetime(2020, 1, 2)), AssetRecord("a1", datetime(2021, 3, 4))],
    )


def build_assignments() -> AssignmentSnapshot:
    return AssignmentSnapshot(
        people=[PersonRecord("p0", "", False), PersonRecord("p1", "Ann", True)],
        face_person={"f0": "p0", "f1": "p1", "f2": None},
    )


def test_store_normalizes_and_indexes() -> None:
    faces = build_faces()
    store = FaceStore.from_source(FixtureSource(faces, build_assignments()))
    assert store.dimension == 2
    assert np.allclose(np.linalg.norm(store.embeddings, axis=1), 1.0)
    assert faces.embeddings[0, 0] == 3.0
    assert store.face_index == {"f0": 0, "f1": 1, "f2": 2}
    assert store.face_person.tolist() == [0, 1, -1]
    assert store.person_face_counts.tolist() == [1, 1]
    assert store.people[0].name is None
    assert store.people[1].name == "Ann"
    assert store.assignment_generation == 0


def test_apply_assignments_replaces_mapping_and_bumps_generation() -> None:
    store = FaceStore(build_faces(), build_assignments())
    store.apply_assignments(
        AssignmentSnapshot(people=[PersonRecord("p9", "Zed", False)], face_person={"f0": "p9", "f1": "p9", "f2": "p9"})
    )
    assert store.assignment_generation == 1
    assert store.person_index == {"p9": 0}
    assert store.person_face_counts.tolist() == [3]


def test_unchanged_assignments_keep_the_generation() -> None:
    store = FaceStore(build_faces(), build_assignments())
    store.apply_assignments(build_assignments())
    assert store.assignment_generation == 0
    renamed = AssignmentSnapshot(
        [PersonRecord("p0", "", False), PersonRecord("p1", "Bea", True)], {"f0": "p0", "f1": "p1", "f2": None}
    )
    store.apply_assignments(renamed)
    assert store.assignment_generation == 1
    moved = AssignmentSnapshot(renamed.people, {"f0": "p0", "f1": "p0", "f2": None})
    store.apply_assignments(moved)
    assert store.assignment_generation == 2


def test_rotate_edits_are_replaced_with_the_assignments_without_moving_the_generation() -> None:
    edited = AssignmentSnapshot(
        build_assignments().people, build_assignments().face_person, {"a1": AssetEdit.rotated(90, 80, 100)}
    )
    store = FaceStore(build_faces(), edited)
    assert store.asset_edits == {"a1": AssetEdit.rotated(90, 80, 100)}
    held = store.asset_edits
    store.apply_assignments(build_assignments())
    assert store.asset_edits == {}
    assert held == {"a1": AssetEdit.rotated(90, 80, 100)}
    assert store.assignment_generation == 0


def test_the_journal_fingerprints_and_version_are_replaced_with_the_assignments() -> None:
    journaled = replace(build_assignments(), edit_fingerprints={"a1": "print"}, immich_version="3.4.2")
    store = FaceStore(build_faces(), journaled)
    assert (store.edit_fingerprints, store.immich_version) == ({"a1": "print"}, "3.4.2")
    store.apply_assignments(build_assignments())
    assert (store.edit_fingerprints, store.immich_version) == ({}, None)
    assert store.assignment_generation == 0


def test_store_rejects_a_non_matrix_embedding_array() -> None:
    faces = build_faces()
    flat = FaceSnapshot(
        ["f0"], np.zeros(3, dtype=np.float32), faces.face_asset, faces.boxes, faces.image_sizes, faces.assets
    )
    with pytest.raises(ValueError, match="must be a matrix"):
        FaceStore(flat, build_assignments())


def test_normalization_in_chunks_matches_whole_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("immich_people_merge.face_store.NORMALIZE_CELLS", 4)
    rows = [[3.0, 4.0], [0.0, 2.0], [1.0, 1.0]]
    store = FaceStore(build_faces(rows), build_assignments())
    expected = np.array(rows, dtype=np.float32)
    expected /= np.linalg.norm(expected, axis=1, keepdims=True)
    assert np.array_equal(store.embeddings, expected)


def test_empty_store_is_allowed() -> None:
    empty = FaceSnapshot(
        [],
        np.empty((0, 4), dtype=np.float32),
        np.empty(0, np.int32),
        np.empty((0, 4), np.int32),
        np.empty((0, 2), np.int32),
        [],
    )
    store = FaceStore(empty, AssignmentSnapshot([], {}))
    assert store.face_person.size == 0
    assert store.person_face_counts.size == 0


def build_database(count: int) -> FaceSnapshot:
    """A database of `count` faces f0.. with distinct directions, two faces per asset."""
    angles = np.linspace(0.1, 1.4, count)
    return FaceSnapshot(
        face_ids=[f"f{i}" for i in range(count)],
        embeddings=np.stack([np.cos(angles), np.sin(angles)], axis=1).astype(np.float32) * 5.0,
        face_asset=np.array([i // 2 for i in range(count)], dtype=np.int32),
        boxes=np.array([[i, i + 1, i + 2, i + 3] for i in range(count)], dtype=np.int32),
        image_sizes=np.array([[100 + i, 80 + i] for i in range(count)], dtype=np.int32),
        assets=[AssetRecord(f"a{i}", datetime(2020, 1, 1 + i)) for i in range((count + 1) // 2)],
    )


def listing(face_ids: list[str], person: str | None = "p0") -> AssignmentSnapshot:
    return AssignmentSnapshot([PersonRecord("p0", "Ann", False)], dict.fromkeys(face_ids, person))


def test_the_store_adopts_a_float32_matrix_without_copying_and_normalizes_it_in_place() -> None:
    source = FixtureSource(build_database(4), listing(["f0", "f1", "f2"]), spare_rows=5)
    snapshot = source.load_faces(lambda: None)
    store = FaceStore(snapshot, source.load_assignments())
    assert store.embeddings.base is snapshot.embeddings
    assert store.embeddings.shape == (3, 2)
    assert store.spare_rows == 5
    assert np.allclose(np.linalg.norm(snapshot.embeddings[:3], axis=1), 1.0)
    assert not snapshot.embeddings[3:].any()


def test_a_matrix_of_another_type_is_converted_into_a_copy() -> None:
    database = build_database(3)
    wide = FaceSnapshot(
        database.face_ids,
        np.asarray(database.embeddings, dtype=np.float64),  # pyright: ignore[reportArgumentType]
        database.face_asset,
        database.boxes,
        database.image_sizes,
        database.assets,
    )
    store = FaceStore(wide, listing(["f0", "f1", "f2"]))
    assert store.embeddings.dtype == np.float32
    assert wide.embeddings[0, 0] > 1.0


def test_fewer_embedding_rows_than_faces_is_refused() -> None:
    database = build_database(3)
    short = FaceSnapshot(
        database.face_ids,
        database.embeddings[:2].copy(),
        database.face_asset,
        database.boxes,
        database.image_sizes,
        database.assets,
    )
    with pytest.raises(ValueError, match="only 2 embedding rows"):
        FaceStore(short, listing(["f0", "f1", "f2"]))


def new_store(present: int, total: int = 8, spare: int = 4) -> tuple[FaceStore, FixtureSource]:
    source = FixtureSource(build_database(total), listing([f"f{i}" for i in range(present)]), spare_rows=spare)
    return FaceStore.from_source(source), source


def test_new_faces_are_appended_into_spare_rows_with_assets_deduplicated() -> None:
    store, source = new_store(3)
    source.assignments = listing([f"f{i}" for i in range(6)])
    assert store.new_face_ids(source.assignments) == ["f3", "f4", "f5"]
    assert store.vanished_face_ids(source.assignments) == []
    added = source.load_faces_by_id(["f3", "f4", "f5"])
    store.add_faces(added)
    assert store.face_ids == [f"f{i}" for i in range(6)]
    assert store.face_index["f5"] == 5
    assert store.spare_rows == 1
    assert np.allclose(np.linalg.norm(store.embeddings, axis=1), 1.0)
    full = build_database(8)
    expected = full.embeddings[5] / np.linalg.norm(full.embeddings[5])
    assert np.allclose(store.embeddings[5], expected)
    # Face f3 shares asset a1 with f2, and f4 and f5 share a2, so only a2 is new.
    assert [asset.id for asset in store.assets] == ["a0", "a1", "a2"]
    assert [store.assets[int(row)].id for row in store.face_asset] == ["a0", "a0", "a1", "a1", "a2", "a2"]
    assert store.boxes[4].tolist() == [4, 5, 6, 7]
    assert store.image_sizes[5].tolist() == [105, 85]
    assert store.face_person.tolist() == [0, 0, 0, -1, -1, -1]
    assert store.assignment_generation == 1
    store.apply_assignments(source.assignments)
    assert store.person_face_counts.tolist() == [6]


def test_adding_nothing_changes_nothing() -> None:
    store, source = new_store(3)
    store.add_faces(source.load_faces_by_id([]))
    store.remove_faces([])
    assert store.assignment_generation == 0
    assert store.face_ids == ["f0", "f1", "f2"]


def test_more_new_faces_than_spare_rows_raises_and_changes_nothing() -> None:
    store, source = new_store(3, spare=1)
    with pytest.raises(CapacityExhausted) as caught:
        store.add_faces(source.load_faces_by_id(["f3", "f4"]))
    assert (caught.value.needed, caught.value.spare) == (2, 1)
    assert store.face_ids == ["f0", "f1", "f2"]
    assert store.assignment_generation == 0


def test_new_embeddings_must_share_the_dimension() -> None:
    store, _ = new_store(3)
    database = build_database(5)
    wide = FaceSnapshot(
        ["f3"],
        np.ones((1, 3), dtype=np.float32),
        database.face_asset[3:4],
        database.boxes[3:4],
        database.image_sizes[3:4],
        database.assets,
    )
    with pytest.raises(ValueError, match="2 dimensions"):
        store.add_faces(wide)


def test_a_removed_face_is_replaced_by_the_last_row_across_every_array() -> None:
    store, _ = new_store(6)
    before = {face_id: store.embeddings[row].copy() for face_id, row in store.face_index.items()}
    store.apply_assignments(
        AssignmentSnapshot([PersonRecord("p0", "Ann", False)], {f"f{i}": ("p0" if i % 2 else None) for i in range(6)})
    )
    generation = store.assignment_generation
    store.remove_faces(["f1"])
    assert store.face_ids == ["f0", "f5", "f2", "f3", "f4"]
    assert store.face_index == {"f0": 0, "f5": 1, "f2": 2, "f3": 3, "f4": 4}
    assert np.array_equal(store.embeddings[1], before["f5"])
    assert [store.assets[int(row)].id for row in store.face_asset] == ["a0", "a2", "a1", "a1", "a2"]
    assert store.boxes[1].tolist() == [5, 6, 7, 8]
    assert store.image_sizes[1].tolist() == [105, 85]
    assert store.face_person.tolist() == [-1, 0, -1, 0, -1]
    assert store.person_face_counts.tolist() == [2]
    assert store.embeddings.shape == (5, 2)
    assert store.spare_rows == 4 + 1
    assert store.assignment_generation == generation + 1
    assert len(store.assets) == 3


def test_removing_several_faces_including_the_last_row_stays_consistent() -> None:
    store, _ = new_store(6)
    before = {face_id: store.embeddings[row].copy() for face_id, row in store.face_index.items()}
    store.remove_faces(["f5", "f0", "f4"])
    assert sorted(store.face_ids) == ["f1", "f2", "f3"]
    assert len(store.face_ids) == len(store.face_index) == store.embeddings.shape[0] == 3
    for face_id, row in store.face_index.items():
        assert store.face_ids[row] == face_id
        assert np.array_equal(store.embeddings[row], before[face_id])
        assert store.boxes[row].tolist() == [int(face_id[1:]) + offset for offset in range(4)]
    # An asset left with no faces stays in the list.
    assert [asset.id for asset in store.assets] == ["a0", "a1", "a2"]


def test_the_assignments_must_list_exactly_the_store_faces() -> None:
    store, _ = new_store(3)
    with pytest.raises(ValueError, match="omit faces"):
        store.apply_assignments(listing(["f0", "f1"]))
    with pytest.raises(KeyError):
        store.apply_assignments(listing(["f0", "f1", "f2", "f7"]))
