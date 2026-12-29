import numpy as np
import synthetic

from immich_merge.face_store import FaceStore


def test_same_seed_gives_identical_arrays() -> None:
    first = synthetic.small(seed=3)
    second = synthetic.small(seed=3)
    other = synthetic.small(seed=4)
    assert np.array_equal(first.faces.embeddings, second.faces.embeddings)
    assert np.array_equal(first.faces.boxes, second.faces.boxes)
    assert np.array_equal(first.faces.face_asset, second.faces.face_asset)
    assert np.array_equal(first.identity_of_face, second.identity_of_face)
    assert list(first.faces.face_ids) == list(second.faces.face_ids)
    assert first.assignments.face_person == second.assignments.face_person
    assert not np.array_equal(first.faces.embeddings, other.faces.embeddings)


def test_small_corpus_has_the_documented_shape() -> None:
    corpus = synthetic.small()
    store = FaceStore(corpus.faces, corpus.assignments)
    assert 500 <= len(store.face_ids) <= 700
    assert len(set(corpus.identity_of_face.tolist())) == 30
    assert (store.face_person < 0).any()
    assert any(person.name is None for person in store.people)
    assert any(person.name is not None for person in store.people)
    assert any(person.is_hidden for person in store.people)
    assert not any(person.is_hidden for person in store.people if person.name is not None)
    assert len(corpus.lookalike_pairs) == 3
    assert corpus.named_identities == (0, 1, 2, 3, 4, 5)


def test_photos_hold_distinct_identities_and_valid_boxes() -> None:
    corpus = synthetic.small()
    faces = corpus.faces
    per_asset: dict[int, list[int]] = {}
    for row, asset in enumerate(faces.face_asset.tolist()):
        per_asset.setdefault(asset, []).append(int(corpus.identity_of_face[row]))
    assert max(len(identities) for identities in per_asset.values()) <= 5
    assert max(len(identities) for identities in per_asset.values()) > 1
    assert all(len(set(identities)) == len(identities) for identities in per_asset.values())
    x1, y1, x2, y2 = faces.boxes.T
    width, height = faces.image_sizes.T
    assert (x1 >= 0).all()
    assert (y1 >= 0).all()
    assert (x2 > x1).all()
    assert (y2 > y1).all()
    assert (x2 <= width).all()
    assert (y2 <= height).all()


def test_min_faces_turns_small_fragments_into_loose_faces() -> None:
    sizes: list[int] = []
    for min_faces in (1, 2, 10):
        corpus = synthetic.small(min_faces=min_faces)
        store = FaceStore(corpus.faces, corpus.assignments)
        sizes.append(int((store.face_person < 0).sum()))
        assert min_faces == 1 or int(store.person_face_counts.min()) >= min_faces
    assert sizes[0] < sizes[1] < sizes[2]


def test_anchor_sizes_are_honored() -> None:
    config = synthetic.SyntheticConfig(n_identities=6, total_faces=150, anchor_sizes=(60, 20), lookalike_pairs=1)
    corpus = synthetic.generate(config)
    counts = np.bincount(corpus.identity_of_face)
    assert counts[0] == 60
    assert counts[1] == 20
    assert counts.min() >= config.min_identity_faces
