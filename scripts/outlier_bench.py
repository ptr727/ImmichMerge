"""Measure how the outlier ranking finds faces of other people mixed into one person, on synthetic faces.

Run it as `uv run python scripts/outlier_bench.py`. It is a measurement script, not a test, so pytest does not
collect it.
It compares the neighbor count k, and the mean against the median of the k distances.
It then compares ways of saying how much closer a face is to another named person.
`--faces-left` leaves each other person only that many faces in that comparison.
`--time` times the engine on the large corpus instead.
The corpus generator is test code, kept under `tests/` so the package and the image never ship it.

Each trial takes a person's faces and mixes faces of other identities into them.
A group is one random face of the other identity and the faces nearest to it.
That is the hardest group of its size to find.
The other identity is unrelated, or the person's look-alike.
"""

import argparse
import math
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from numpy.typing import NDArray
from turn_classifier import positive

from immich_merge import interrupt
from immich_merge.candidates import IndexArray, nearest_faces
from immich_merge.face_store import FaceStore, FixtureSource, PersonRecord
from immich_merge.outliers import OutlierEngine, neighbor_distances

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
import synthetic

NEIGHBORS = (1, 3, 5, 10, 20)
STATISTICS: dict[str, Callable[..., NDArray[np.float64]]] = {"mean": np.mean, "median": np.median}
HOST_SIZES = (30, 100, 1000, 4000)
LOOKALIKE_SIZE = 200
DONORS = 12
DONOR_SIZE = 60
KINDS = (
    ("5 single", 5, False, False),
    ("1 single, look-alike", 1, False, True),
    *((f"group of {size}", size, True, False) for size in (2, 3, 5, 10)),
    *((f"group of {size}, look-alike", size, True, True) for size in (2, 3, 5, 10)),
)
"""Each kind of mixed-in faces: name, how many, whether one identity's group, and whether from the look-alike."""


@dataclass(frozen=True)
class Trial:
    """One person's rows with the mixed-in faces last, and the other faces of each identity that gave one."""

    kind: str
    size: int
    rows: IndexArray
    mixed: int
    others: tuple[IndexArray, ...]


def trials(
    seeds: int, repeats: int, lookalike_distance: float, face_spread: float, faces_left: int | None = None
) -> Iterator[tuple[NDArray[np.float32], Trial]]:
    for seed in range(seeds):
        sizes = tuple(size for host in HOST_SIZES for size in (host, LOOKALIKE_SIZE)) + (DONOR_SIZE,) * DONORS
        corpus = synthetic.generate(
            synthetic.SyntheticConfig(
                seed=seed,
                dim=512,
                n_identities=len(sizes),
                total_faces=sum(sizes),
                anchor_sizes=sizes,
                modes=6,
                lookalike_pairs=len(HOST_SIZES),
                lookalike_start=0,
                lookalike_distance=lookalike_distance,
                face_spread=face_spread,
                named_identities=len(sizes),
            )
        )
        embeddings = corpus.faces.embeddings
        identity = corpus.identity_of_face
        faces_of = [np.flatnonzero(identity == each) for each in range(len(sizes))]
        rng = np.random.default_rng(1000 + seed)
        kept = np.random.default_rng(2000 + seed)
        for index, host_size in enumerate(HOST_SIZES):
            host, lookalike = 2 * index, 2 * index + 1
            donors = range(2 * len(HOST_SIZES), len(sizes))
            for _ in range(repeats):
                for kind, count, one_identity, alike in KINDS:
                    if alike:
                        chosen = [lookalike]
                    else:
                        chosen = [int(d) for d in rng.choice(donors, 1 if one_identity else count, replace=False)]
                    if one_identity:
                        pool = faces_of[chosen[0]]
                        seed_face = int(rng.choice(pool))
                        mixed = pool[np.argsort(-(embeddings[pool] @ embeddings[seed_face]))[:count]]
                    elif alike:
                        mixed = rng.choice(faces_of[lookalike], 1)
                    else:
                        mixed = np.array([rng.choice(faces_of[each]) for each in chosen], dtype=np.intp)
                    rows = np.concatenate([faces_of[host], mixed]).astype(np.intp)
                    others = tuple(np.setdiff1d(faces_of[each], mixed) for each in chosen)
                    if faces_left is not None:
                        others = tuple(kept.choice(each, faces_left, replace=False) for each in others)
                    yield embeddings, Trial(kind, host_size, rows, int(mixed.size), others)


def scores(found: NDArray[np.float64], k: int, statistic: str) -> NDArray[np.float64]:
    return STATISTICS[statistic](found[:, :k], axis=1)


def order(values: NDArray[np.float64]) -> IndexArray:
    """Positions by value descending. The mixed-in faces are last, so a tie counts against finding them."""
    return np.argsort(-values, kind="stable")


def compare_neighbors(seeds: int, repeats: int, lookalike_distance: float, face_spread: float) -> None:
    kinds = [kind[0] for kind in KINDS]
    keys = [(k, statistic) for k in NEIGHBORS for statistic in STATISTICS]
    top_n = {key: dict.fromkeys(kinds, 0) for key in keys}
    top_5 = {key: dict.fromkeys(kinds, 0) for key in keys}
    by_size: dict[tuple[int, str], dict[int, int]] = {key: dict.fromkeys(HOST_SIZES, 0) for key in keys}
    mixed_of_size: dict[int, int] = dict.fromkeys(HOST_SIZES, 0)
    mixed_of_kind = dict.fromkeys(kinds, 0)
    for embeddings, trial in trials(seeds, repeats, lookalike_distance, face_spread):
        here = np.arange(trial.rows.size)
        found, _ = neighbor_distances(embeddings, trial.rows, trial.rows, max(NEIGHBORS), self_positions=here)
        total = trial.rows.size
        first_mixed = total - trial.mixed
        mixed_of_kind[trial.kind] += trial.mixed
        mixed_of_size[trial.size] += trial.mixed
        for k, statistic in keys:
            ranked = order(scores(found, k, statistic))
            hits = int((ranked[: trial.mixed] >= first_mixed).sum())
            top_n[k, statistic][trial.kind] += hits
            by_size[k, statistic][trial.size] += hits
            top_5[k, statistic][trial.kind] += int((ranked[: math.ceil(total * 0.05)] >= first_mixed).sum())
    print(f"look-alike distance {lookalike_distance}, face spread {face_spread}, {seeds} seeds, {repeats} repeats")
    for index, kind in enumerate(kinds):
        print(f"  [{index}] {kind}: {mixed_of_kind[kind]} mixed in")
    for title, table in (("in the top N", top_n), ("in the top 5 percent", top_5)):
        print(f"percent of mixed-in faces {title}")
        print("  k stat    " + " ".join(f"{f'[{i}]':>5}" for i in range(len(kinds))) + "   all")
        for k, statistic in keys:
            row = table[k, statistic]
            cells = " ".join(f"{100 * row[kind] / mixed_of_kind[kind]:5.1f}" for kind in kinds)
            overall = 100 * sum(row.values()) / sum(mixed_of_kind.values())
            print(f"{k:>3} {statistic:<7} {cells} {overall:5.1f}")
    print("percent of mixed-in faces in the top N, by the person's own face count")
    print("  k stat    " + " ".join(f"{size:>6}" for size in HOST_SIZES))
    for k, statistic in keys:
        cells = " ".join(f"{100 * by_size[k, statistic][s] / mixed_of_size[s]:6.1f}" for s in HOST_SIZES)
        print(f"{k:>3} {statistic:<7} {cells}")


def compare_other(
    seeds: int,
    repeats: int,
    lookalike_distance: float,
    face_spread: float,
    k: int,
    statistic: str,
    faces_left: int | None,
) -> None:
    """Count the person's own faces flagged at the threshold that catches the same share of the mixed-in faces."""
    recalls = (1.0, 0.9)
    labels = ("own distance alone", "nearest single face", f"{statistic} of up to {k}", "own cut to the other's")
    flagged = {recall: dict.fromkeys(labels, 0) for recall in recalls}
    correct = 0
    for embeddings, trial in trials(seeds, repeats, lookalike_distance, face_spread, faces_left):
        here = np.arange(trial.rows.size)
        found, _ = neighbor_distances(embeddings, trial.rows, trial.rows, k, self_positions=here)
        own = scores(found, k, statistic)
        targets: IndexArray = np.concatenate(trial.others)
        person_of_target: IndexArray = np.repeat(np.arange(len(trial.others)), [each.size for each in trial.others])
        nearest, position = nearest_faces(embeddings, trial.rows, targets)
        alike = np.empty(trial.rows.size)
        cut = np.empty(trial.rows.size)
        chosen: IndexArray = person_of_target[position]
        people: list[int] = np.unique(chosen).tolist()
        for person in people:
            mine = chosen == person
            to_other, _ = neighbor_distances(embeddings, trial.rows[mine], trial.others[person], k)
            alike[mine] = scores(to_other, k, statistic)
            cut[mine] = scores(found[mine], to_other.shape[1], statistic)
        first_mixed = trial.rows.size - trial.mixed
        correct += first_mixed
        for label, value in zip(labels, (own, own - nearest, own - alike, cut - alike), strict=True):
            mixed = np.sort(value[first_mixed:])[::-1]
            for recall in recalls:
                threshold = mixed[math.ceil(recall * trial.mixed) - 1]
                flagged[recall][label] += int((value[:first_mixed] >= threshold).sum())
    left = "all" if faces_left is None else str(faces_left)
    print(f"look-alike distance {lookalike_distance}, face spread {face_spread}, {left} left: flagged of {correct}")
    for recall in recalls:
        for label in labels:
            print(f"  recall {recall:.0%} {label:<26} {flagged[recall][label]}")


def time_engine(seed: int) -> None:
    corpus = synthetic.large(seed)
    for named_all in (False, True):
        store = FaceStore.from_source(FixtureSource(corpus.faces, corpus.assignments))
        if named_all:
            for row, person in enumerate(store.people):
                store.people[row] = PersonRecord(person.id, person.name or "Named", person.is_hidden)
        named = sum(1 for person in store.people if person.name is not None)
        engine = OutlierEngine(store)
        for identity in (1, 0):
            started = time.perf_counter()
            result = engine.rank(corpus.largest_person[identity])
            print(
                f"{result.rows.size:>7} faces, {named:>7} named people, "
                f"{time.perf_counter() - started:6.2f} s (engine {result.seconds:.2f} s)"
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=positive, default=3)
    parser.add_argument("--repeats", type=positive, default=5)
    parser.add_argument("--lookalike-distance", type=float, default=0.6)
    parser.add_argument("--face-spread", type=float, default=0.1, help="how far a face sits from its mode")
    parser.add_argument("--faces-left", type=positive, help="the faces each other person keeps in that comparison")
    parser.add_argument("--k", type=positive, default=20, help="the k of the other-person comparison")
    parser.add_argument("--statistic", choices=tuple(STATISTICS), default="mean")
    parser.add_argument("--other-only", action="store_true", help="skip the k comparison")
    parser.add_argument("--time", action="store_true", help="time the engine on the large corpus")
    args = parser.parse_args()
    if args.time:
        time_engine(0)
        return 0
    if not args.other_only:
        compare_neighbors(args.seeds, args.repeats, args.lookalike_distance, args.face_spread)
    compare_other(
        args.seeds, args.repeats, args.lookalike_distance, args.face_spread, args.k, args.statistic, args.faces_left
    )
    return 0


if __name__ == "__main__":
    sys.exit(interrupt.run_interruptible(main, "outlier_bench"))
