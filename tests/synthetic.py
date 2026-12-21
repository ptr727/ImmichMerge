"""A deterministic synthetic face corpus with known ground truth.

Vectors are built as v = normalize(sqrt(1 - t) * base + sqrt(t) * u) with u a fresh random unit vector. In high
dimension u is nearly orthogonal to base. So d(v, base) is about 1 - sqrt(1 - t), and two vectors built from one base
are about t apart. Identities are random unit centers, which sit about 1 apart. Each identity has several appearance
modes around its center and faces around its modes. A look-alike identity reuses its partner's modes at a confusing
distance.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import numpy as np
from numpy.typing import NDArray

from immich_people_merge.face_store import (
    AssetRecord,
    AssignmentSnapshot,
    FaceSnapshot,
    FloatMatrix,
    IntMatrix,
    PersonRecord,
)

IMAGE_SIZES = ((4000, 3000), (3000, 4000), (6000, 4000), (4032, 3024))
FACES_PER_ASSET = (1, 2, 3, 4, 5)
FACES_PER_ASSET_WEIGHTS = (0.35, 0.3, 0.2, 0.1, 0.05)
EPOCH = datetime(2005, 1, 1, 12, 0, 0)
SPAN_SECONDS = 20 * 365 * 86400


@dataclass(frozen=True)
class SyntheticConfig:
    """Shape of a corpus. The defaults give a small corpus whose identities are recoverable at cap 0.3."""

    seed: int = 0
    dim: int = 256
    n_identities: int = 30
    total_faces: int = 600
    # Sizes of the first identities, for a corpus that needs known big anchors.
    # Each is one person plus strays.
    anchor_sizes: tuple[int, ...] = ()
    anchor_stray_fraction: float = 0.12
    min_identity_faces: int = 6
    size_skew: float = 0.7
    # Appearance modes per identity, an identity with few faces gets fewer.
    modes: int = 4
    mode_spread: float = 0.15
    face_spread: float = 0.10
    lookalike_pairs: int = 3
    lookalike_start: int = 2
    lookalike_distance: float = 0.6
    # Fraction of faces that become a one-face person of their own.
    singleton_fraction: float = 0.1
    # Fraction of faces that are on no person at all.
    loose_fraction: float = 0.03
    # A person with fewer faces than this is dissolved into loose faces.
    min_faces: int = 1
    named_identities: int = 6
    hidden_fraction: float = 0.1


@dataclass(frozen=True)
class Corpus:
    """A snapshot pair plus ground truth. `identity_of_face` parallels `faces.face_ids`."""

    faces: FaceSnapshot
    assignments: AssignmentSnapshot
    identity_of_face: IntMatrix
    lookalike_pairs: tuple[tuple[int, int], ...]
    named_identities: tuple[int, ...]
    # Identity to the id of its largest person, for identities that have one.
    largest_person: dict[int, str]


def small(seed: int = 0, min_faces: int = 1) -> Corpus:
    """About 30 identities and 600 faces, for unit and browser tests."""
    return generate(SyntheticConfig(seed=seed, min_faces=min_faces))


def large(seed: int = 0) -> Corpus:
    """About 350,000 faces shaped like a real library, for performance.

    It has two anchor identities of 40,000 and 2,200 faces, each one person of about 35,000 and 1,900 faces plus
    strays. Then comes a long tail of small identities split mostly into one-face people, and about 1,600 loose faces.
    """
    config = SyntheticConfig(
        seed=seed,
        dim=512,
        n_identities=3000,
        total_faces=350_000,
        anchor_sizes=(40_000, 2_200),
        modes=6,
        lookalike_pairs=20,
        lookalike_start=0,
        singleton_fraction=0.405,
        loose_fraction=1600 / 350_000,
        named_identities=20,
    )
    return generate(config)


def _unit(rng: np.random.Generator, rows: int, dim: int) -> FloatMatrix:
    vectors = rng.standard_normal((rows, dim), dtype=np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors


def _blend(rng: np.random.Generator, base: FloatMatrix, spread: float, shared: bool = False) -> FloatMatrix:
    """Unit vectors about `spread` cosine distance from their base rows.

    Each row gets its own random direction, or one direction for all rows when `shared` is set. A shared direction
    moves a set of vectors together, so their distances to each other stay close to what they were.
    """
    noise = _unit(rng, 1 if shared else base.shape[0], base.shape[1])
    vectors: FloatMatrix = (np.float32(np.sqrt(1 - spread)) * base + np.float32(np.sqrt(spread)) * noise).astype(
        np.float32
    )
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors


def _identity_sizes(config: SyntheticConfig) -> list[int]:
    anchors = list(config.anchor_sizes)
    rest_count = config.n_identities - len(anchors)
    remaining = config.total_faces - sum(anchors)
    weights = 1.0 / np.arange(1, rest_count + 1) ** config.size_skew
    shares = np.floor(remaining * weights / weights.sum()).astype(int)
    rest: list[int] = np.maximum(config.min_identity_faces, shares).tolist()
    return anchors + rest


def _uuid(kind: int, number: int) -> str:
    return str(uuid.UUID(int=(kind << 96) | number, version=4))


def generate(config: SyntheticConfig) -> Corpus:
    """Build a corpus from `config`. The same config always gives identical arrays."""
    rng = np.random.default_rng(config.seed)
    sizes = _identity_sizes(config)
    partner_of = {
        config.lookalike_start + 2 * k + 1: config.lookalike_start + 2 * k for k in range(config.lookalike_pairs)
    }
    modes_of: dict[int, FloatMatrix] = {}
    embeddings: list[FloatMatrix] = []
    identity_parts: list[NDArray[np.int32]] = []
    fragment_parts: list[NDArray[np.int64]] = []
    next_fragment = 0
    for identity, size in enumerate(sizes):
        mode_count = min(config.modes, max(1, size // config.min_identity_faces))
        partner = partner_of.get(identity)
        if partner is not None:
            modes_of[identity] = _blend(rng, modes_of[partner][:mode_count], config.lookalike_distance, shared=True)
            mode_count = modes_of[identity].shape[0]
        else:
            modes_of[identity] = _blend(
                rng, np.repeat(_unit(rng, 1, config.dim), mode_count, axis=0), config.mode_spread
            )
        mode_of_face = np.arange(size) % mode_count
        embeddings.append(_blend(rng, modes_of[identity][mode_of_face], config.face_spread))
        identity_parts.append(np.full(size, identity, dtype=np.int32))
        whole = identity < len(config.anchor_sizes)
        single = rng.random(size) < (config.anchor_stray_fraction if whole else config.singleton_fraction)
        loose = rng.random(size) < config.loose_fraction
        # An anchor identity is one big person plus strays, like a heavily photographed family member.
        fragment = next_fragment + (np.zeros(size, dtype=np.int64) if whole else mode_of_face.astype(np.int64))
        next_fragment += 1 if whole else mode_count
        fragment[single] = next_fragment + np.arange(int(single.sum()))
        next_fragment += int(single.sum())
        fragment[loose] = -1
        fragment_parts.append(fragment)
    order = rng.permutation(sum(sizes))
    vectors = np.concatenate(embeddings)[order]
    identity_of_face = np.concatenate(identity_parts)[order]
    fragment_of_face = np.concatenate(fragment_parts)[order]

    # A fragment below min_faces dissolves into loose faces, then the rest become people numbered by first face.
    counts = np.bincount(fragment_of_face[fragment_of_face >= 0], minlength=next_fragment)
    fragment_of_face = np.where(
        fragment_of_face >= 0, np.where(counts[fragment_of_face] >= config.min_faces, fragment_of_face, -1), -1
    )
    kept_fragments, person_of_face = np.unique(fragment_of_face, return_inverse=True)
    if kept_fragments.size and kept_fragments[0] == -1:
        person_of_face = person_of_face - 1
        kept_fragments = kept_fragments[1:]
    person_of_face = person_of_face.astype(np.int64)
    person_count = int(kept_fragments.size)
    person_sizes = np.bincount(person_of_face[person_of_face >= 0], minlength=person_count)
    identity_of_person = np.zeros(person_count, dtype=np.int32)
    identity_of_person[person_of_face[person_of_face >= 0]] = identity_of_face[person_of_face >= 0]

    largest: dict[int, int] = {}
    for person in range(person_count):
        identity = int(identity_of_person[person])
        if identity not in largest or person_sizes[person] > person_sizes[largest[identity]]:
            largest[identity] = person
    named = {largest[i]: i for i in range(config.named_identities) if i in largest}
    hidden = rng.random(person_count) < config.hidden_fraction
    people = [
        PersonRecord(
            id=_uuid(1, person),
            name=f"Person {named[person]}" if person in named else None,
            is_hidden=bool(hidden[person]) and person not in named,
            birth_date=f"19{70 + person % 30}-0{1 + person % 9}-1{person % 10}" if person % 3 == 0 else None,
            is_favorite=person % 4 == 1,
            color=f"#{(person * 40503) % 0x1000000:06x}" if person % 2 == 0 else None,
            created_at=EPOCH.replace(tzinfo=UTC) + timedelta(days=(person * 7919) % 5000),
        )
        for person in range(person_count)
    ]

    face_count = vectors.shape[0]
    face_ids = [_uuid(2, row) for row in range(face_count)]
    asset_of_face, asset_count = _assign_assets(rng, identity_of_face, config.n_identities)
    seconds = rng.integers(0, SPAN_SECONDS, asset_count)
    assets = [
        AssetRecord(_uuid(3, number), EPOCH + timedelta(seconds=int(value))) for number, value in enumerate(seconds)
    ]
    sizes_of_asset: IntMatrix = np.array(IMAGE_SIZES, dtype=np.int32)[rng.integers(0, len(IMAGE_SIZES), asset_count)]
    image_sizes: IntMatrix = sizes_of_asset[asset_of_face]
    short_edge: IntMatrix = image_sizes.min(axis=1)
    side: IntMatrix = (rng.uniform(0.05, 0.3, face_count) * short_edge).astype(np.int32)
    x1 = _below(rng, image_sizes[:, 0] - side)
    y1 = _below(rng, image_sizes[:, 1] - side)
    boxes: IntMatrix = np.stack([x1, y1, x1 + side, y1 + side], axis=1).astype(np.int32)

    faces = FaceSnapshot(
        face_ids=face_ids,
        embeddings=vectors,
        face_asset=asset_of_face,
        boxes=boxes,
        image_sizes=image_sizes,
        assets=assets,
    )
    assignments = AssignmentSnapshot(
        people=people,
        face_person={
            face_ids[row]: (people[int(person)].id if person >= 0 else None)
            for row, person in enumerate(person_of_face)
        },
    )
    return Corpus(
        faces=faces,
        assignments=assignments,
        identity_of_face=identity_of_face,
        lookalike_pairs=tuple(sorted((a, b) for b, a in partner_of.items())),
        named_identities=tuple(sorted(named.values())),
        largest_person={identity: people[person].id for identity, person in largest.items()},
    )


def _below(rng: np.random.Generator, room: IntMatrix) -> IntMatrix:
    """A random integer in [0, room) for each entry."""
    unit = rng.random(int(room.shape[0]))
    return np.asarray(unit * room.astype(np.float64), dtype=np.int32)


def _assign_assets(rng: np.random.Generator, identity_of_face: IntMatrix, identity_count: int) -> tuple[IntMatrix, int]:
    """Group the (already shuffled) faces into photos of 1 to 5 faces, never two of one identity in a photo."""
    count = int(identity_of_face.shape[0])
    edges = np.cumsum(np.array(FACES_PER_ASSET_WEIGHTS))
    per_asset = np.asarray(FACES_PER_ASSET, dtype=np.int64)[
        np.searchsorted(edges[:-1], rng.random(count), side="right")
    ]
    ends: NDArray[np.int64] = np.cumsum(per_asset)
    asset: NDArray[np.int64] = np.searchsorted(ends, np.arange(count, dtype=np.int64), side="right").astype(np.int64)
    key: NDArray[np.int64] = asset * identity_count + identity_of_face.astype(np.int64)
    _, first = np.unique(key, return_index=True)
    repeat = np.ones(count, dtype=np.bool_)
    repeat[first] = False
    next_asset = int(asset.max()) + 1
    repeats = int(repeat.sum())
    asset[repeat] = next_asset + np.arange(repeats, dtype=np.int64)
    result: IntMatrix = asset.astype(np.int32)
    return result, next_asset + repeats
