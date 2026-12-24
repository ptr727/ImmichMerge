"""Which of a person's faces look unlike the rest of that person's faces."""

import os
import time
from collections import OrderedDict
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Literal

import numpy as np
from numpy.typing import NDArray

from immich_merge.candidates import DEFAULT_ANCHOR_BLOCK, DEFAULT_BLOCK_CELLS, DEFAULT_CACHE_SIZE, IndexArray, row_step
from immich_merge.face_store import LOOSE, FaceStore

NEIGHBORS = 20
"""Chosen by measurement (ARCHITECTURE.md section 5, Outlier Faces)."""
SELECT_THREADS = min(8, os.process_cpu_count() or 1)
"""Threads that select each block's nearest faces, since numpy partitions on one core."""
THREADED_CELLS = 4 * 1024 * 1024
"""A smaller block is partitioned inline, since handing it to the threads costs more than it saves."""
_SELECT_POOL = ThreadPoolExecutor(SELECT_THREADS, "outlier-select")

FloatArray = NDArray[np.float64]
Order = Literal["unlike", "closer_to_other"]


class UnknownPersonError(KeyError):
    """The person id is not in the store."""


def _partition(sims: NDArray[np.float32], kth: int) -> None:
    """Partition each row around `kth`, in place, since a copy would double the largest allocation."""
    if sims.size < THREADED_CELLS:
        sims.partition(kth, axis=1)
    else:
        parts: list[NDArray[np.float32]] = np.array_split(sims, SELECT_THREADS)

        def select(part: NDArray[np.float32]) -> None:
            part.partition(kth, axis=1)

        list(_SELECT_POOL.map(select, parts))


def neighbor_distances(
    embeddings: NDArray[np.float32],
    rows: IndexArray,
    targets: IndexArray,
    k: int,
    *,
    self_positions: IndexArray | None = None,
    block_cells: int = DEFAULT_BLOCK_CELLS,
) -> tuple[FloatArray, IndexArray]:
    """The distances from each face of `rows` to its `k` nearest faces of `targets`, ascending, and the nearest one.

    `self_positions` gives where each face of `rows` stands in `targets`.
    With it no face is its own neighbor, by that position, whatever its distance.
    `k` is capped at the faces there are to compare with. The nearest face is a position in `targets`, -1 with none.
    """
    available = targets.size - int(self_positions is not None)
    k = min(k, available)
    found = np.empty((rows.size, max(k, 0)), dtype=np.float64)
    closest = np.full(rows.size, -1, dtype=np.intp)
    if k < 1:
        return found, closest
    others = embeddings[targets]
    step = row_step(block_cells, targets.size, embeddings.shape[1])
    for start in range(0, rows.size, step):
        sims = embeddings[rows[start : start + step]] @ others.T
        line: IndexArray = np.arange(sims.shape[0], dtype=np.intp)
        if self_positions is not None:
            sims[line, self_positions[start : start + step]] = -np.inf
        closest[start : start + step] = sims.argmax(axis=1)
        _partition(sims, targets.size - k)
        top = np.sort(sims[:, targets.size - k :], axis=1)[:, ::-1]
        found[start : start + step] = np.maximum(0.0, 1.0 - top.astype(np.float64))
    return found, closest


def nearest_faces(
    embeddings: NDArray[np.float32],
    rows: IndexArray,
    targets: IndexArray,
    *,
    block_cells: int = DEFAULT_BLOCK_CELLS,
    target_block: int = DEFAULT_ANCHOR_BLOCK,
) -> tuple[FloatArray, IndexArray]:
    """The distance from each face of `rows` to the nearest face of `targets`, and its position in `targets`.

    The targets are gathered a block at a time, since they can be most of the library. With no target every
    distance is NaN and every position -1.
    """
    best = np.full(rows.size, -np.inf, dtype=np.float32)
    position = np.full(rows.size, -1, dtype=np.intp)
    if targets.size:
        faces = embeddings[rows]
        width = min(targets.size, target_block)
        step = row_step(block_cells, width, embeddings.shape[1])
        for first in range(0, targets.size, width):
            others = embeddings[targets[first : first + width]].T
            for start in range(0, rows.size, step):
                sims = faces[start : start + step] @ others
                local = sims.argmax(axis=1)
                top = sims[np.arange(local.size), local]
                better = top > best[start : start + step]
                best[start : start + step][better] = top[better]
                position[start : start + step][better] = local[better] + first
    distance = np.maximum(0.0, 1.0 - best.astype(np.float64))
    distance[position < 0] = np.nan
    return distance, position


def nearest_named_faces(
    store: FaceStore, rows: IndexArray, excluded: Sequence[int], *, block_cells: int = DEFAULT_BLOCK_CELLS
) -> tuple[FloatArray, IndexArray]:
    """For each face of `rows`, the nearest face of any named person but the `excluded` person rows.

    Returns its distance and its row in the store, hidden named people included. With no such face the distance
    is NaN and the row -1. It reads the store, so the caller holds the lock that guards it.
    """
    wanted = np.array([person.name is not None for person in store.people], dtype=np.bool_)
    wanted[list(excluded)] = False
    assigned = np.flatnonzero(store.face_person != LOOSE)
    targets = assigned[wanted[store.face_person[assigned]]]
    distance, position = nearest_faces(store.embeddings, rows, targets, block_cells=block_cells)
    found = np.full(rows.size, -1, dtype=np.intp)
    found[position >= 0] = targets[position[position >= 0]]
    return distance, found


@dataclass(frozen=True)
class Ranking:
    """One person's faces and how unlike the rest each is, in arrays that run parallel to `rows`.

    Rows are the store's, so they hold only for the assignment generation the ranking was computed at.
    A row of -1 and a distance of NaN mean there is no such face.
    `own` is the mean distance to the `k` nearest of the person's other faces, and `k` is 0 for a single face.
    `other` is the nearest face of another named person, and `other_distance` its distance.
    `other_typical` is the mean distance to that person's nearest faces.
    It is over up to `k` of those faces, and over all of them where that person has fewer.
    `closer` is how much smaller it is than `own`, which is never cut to the other person's face count.
    `id_order` is each face's position in face id order, which breaks ties.
    """

    k: int
    seconds: float
    rows: IndexArray
    own: FloatArray
    closest_own: IndexArray
    other: IndexArray
    other_distance: FloatArray
    other_typical: FloatArray
    closer: FloatArray
    id_order: IndexArray

    def positions(self, order: Order) -> IndexArray:
        """Positions in the arrays, most unusual first by `order`, and last where it has no value."""
        score = self.own if order == "unlike" else self.closer
        return np.lexsort((self.id_order, -np.where(np.isnan(score), -np.inf, score)))


class OutlierEngine:
    """Ranks the faces of a person and caches each ranking per (person, assignment generation)."""

    def __init__(
        self,
        store: FaceStore,
        *,
        neighbors: int = NEIGHBORS,
        block_cells: int = DEFAULT_BLOCK_CELLS,
        cache_size: int = DEFAULT_CACHE_SIZE,
    ) -> None:
        if neighbors < 1 or block_cells < 1 or cache_size < 1:
            raise ValueError("neighbors, block_cells, and cache_size must be at least 1")
        self._store = store
        self._neighbors = neighbors
        self._block_cells = block_cells
        self._cache_size = cache_size
        self._cache: OrderedDict[tuple[str, int], Ranking] = OrderedDict()

    def rank(self, person_id: str) -> Ranking:
        store = self._store
        person_row = store.person_index.get(person_id)
        if person_row is None:
            raise UnknownPersonError(person_id)
        key = (person_id, store.assignment_generation)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        ranking = self._compute(person_row)
        self._cache[key] = ranking
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)
        return ranking

    def of_faces(self, person_id: str, rows: IndexArray) -> Ranking:
        """A ranking that holds at least the faces of `rows`, which are all the person's.

        It is the person's cached ranking where there is one.
        Otherwise it is computed for those faces alone, so its cost follows them, and it is not cached.
        """
        store = self._store
        person_row = store.person_index.get(person_id)
        if person_row is None:
            raise UnknownPersonError(person_id)
        cached = self._cache.get((person_id, store.assignment_generation))
        return cached if cached is not None else self._compute(person_row, rows)

    def _compute(self, person_row: int, wanted: IndexArray | None = None) -> Ranking:
        started = time.perf_counter()
        store = self._store
        mine = np.flatnonzero(store.face_person == person_row)
        rows = mine if wanted is None else wanted
        nearest, closest = neighbor_distances(
            store.embeddings,
            rows,
            mine,
            self._neighbors,
            self_positions=np.searchsorted(mine, rows),
            block_cells=self._block_cells,
        )
        k = nearest.shape[1]
        own = nearest.mean(axis=1) if k else np.full(rows.size, np.nan)
        closest_own = np.full(rows.size, -1, dtype=np.intp)
        closest_own[closest >= 0] = mine[closest[closest >= 0]]
        other_distance, other = nearest_named_faces(store, rows, [person_row], block_cells=self._block_cells)
        typical = self._to_other(rows, k, other)
        id_order = np.empty(rows.size, dtype=np.intp)
        by_id = sorted(range(rows.size), key=lambda position: store.face_ids[int(rows[position])])
        id_order[by_id] = np.arange(rows.size)
        return Ranking(
            k=k,
            seconds=time.perf_counter() - started,
            rows=rows,
            own=own,
            closest_own=closest_own,
            other=other,
            other_distance=other_distance,
            other_typical=typical,
            closer=own - typical,
            id_order=id_order,
        )

    def _to_other(self, rows: IndexArray, k: int, other: IndexArray) -> FloatArray:
        """Each face's mean distance to its `k` nearest faces of the person its `other` face is on.

        A person with fewer than `k` faces gives all of theirs.
        """
        store = self._store
        typical = np.full(rows.size, np.nan)
        found = np.flatnonzero(other >= 0)
        if not k or not found.size:
            return typical
        owner = store.face_person[other[found]]
        for person in np.unique(owner):
            mine = found[owner == person]
            theirs = np.flatnonzero(store.face_person == person)
            distances, _ = neighbor_distances(store.embeddings, rows[mine], theirs, k, block_cells=self._block_cells)
            typical[mine] = distances.mean(axis=1)
        return typical
