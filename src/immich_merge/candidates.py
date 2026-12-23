"""The candidate engine: people and loose faces near an anchor person, ranked by face-to-face distance.

Distance is Immich's cosine distance d = 1 - dot on unit vectors. Bounds use the Euclidean distance
e = sqrt(2 d), which is a true metric and so obeys the triangle inequality.
"""

import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, cast

import numpy as np
from numpy.typing import NDArray

from immich_merge.face_store import LOOSE, FaceStore, PersonRecord

IndexArray = NDArray[np.intp]

# Absorbs float32 rounding in the exemplar filter.
# The distance slack is in Euclidean units.
# The dot slack is in cosine units and is added to each radius as well as to the threshold.
# A dot rounds to 1.0 for faces about 2e-4 apart.
# Then sqrt turns that lost 1e-7 into a radius of exactly 0 where the true value is not.
EUCLIDEAN_EPSILON = 1e-4
DOT_SLACK = 1e-5

DEFAULT_BUDGET = 2_000_000_000
DEFAULT_MAX_EXEMPLARS = 256
# A float32 product block of this many cells is 256 MB.
DEFAULT_BLOCK_CELLS = 64 * 1024 * 1024
DEFAULT_ANCHOR_BLOCK = 8192
DEFAULT_CACHE_SIZE = 8


def row_step(block_cells: int, width: int, dimension: int) -> int:
    """Rows per block so that both the gathered rows and their product with `width` columns fit block_cells."""
    return max(1, min(block_cells // width, block_cells // dimension))


class UnknownAnchorError(KeyError):
    """The anchor person id is not in the store."""


@dataclass(frozen=True)
class FaceRef:
    id: str
    asset_id: str
    box: tuple[int, int, int, int]


@dataclass(frozen=True)
class Candidate:
    kind: Literal["person", "face"]
    person_id: str | None
    name: str | None
    is_hidden: bool
    face_count: int
    best_distance: float
    best_face: FaceRef
    anchor_face_id: str
    in_cap_count: int
    photo_date: datetime
    co_occurrence: int
    # Best distance of each in-cap face, ascending, rounded to 4 decimals.
    # Its length is `in_cap_count`.
    in_cap_distances: tuple[float, ...]
    # Distinct named people, other than the anchor and the candidate, on any photo holding one of its faces.
    known_companions: int

    @property
    def id(self) -> str:
        """The person id, or the face id for a loose face. It orders candidates that tie on distance."""
        return self.person_id if self.person_id is not None else self.best_face.id


@dataclass(frozen=True)
class SearchResult:
    anchor_id: str
    cap: float
    method: Literal["exact", "exemplar"]
    anchor_faces: int
    candidate_faces: int
    survivors: int
    seconds: float
    candidates: tuple[Candidate, ...]


@dataclass(frozen=True)
class Match:
    """The closest pair of faces between a person or loose face and an anchor, by face id."""

    distance: float
    face_id: str
    anchor_face_id: str


class CandidateEngine:
    """Searches a `FaceStore` and caches results per (anchor, cap, assignment generation)."""

    def __init__(
        self,
        store: FaceStore,
        *,
        budget: float = DEFAULT_BUDGET,
        max_exemplars: int = DEFAULT_MAX_EXEMPLARS,
        block_cells: int = DEFAULT_BLOCK_CELLS,
        anchor_block: int = DEFAULT_ANCHOR_BLOCK,
        cache_size: int = DEFAULT_CACHE_SIZE,
    ) -> None:
        if max_exemplars < 1 or block_cells < 1 or anchor_block < 1 or cache_size < 1:
            raise ValueError("max_exemplars, block_cells, anchor_block, and cache_size must be at least 1")
        self._store = store
        self._budget = budget
        self._max_exemplars = max_exemplars
        self._block_cells = block_cells
        self._anchor_block = anchor_block
        self._cache_size = cache_size
        self._cache: OrderedDict[tuple[str, float, int], SearchResult] = OrderedDict()

    def search(self, anchor_id: str, cap: float) -> SearchResult:
        if not 0 < cap <= 2:
            raise ValueError(f"distance cap must be above 0 and at most 2, got {cap}")
        store = self._store
        anchor_row = store.person_index.get(anchor_id)
        if anchor_row is None:
            raise UnknownAnchorError(anchor_id)
        key = (anchor_id, cap, store.assignment_generation)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        result = self._compute(anchor_id, anchor_row, cap)
        self._cache[key] = result
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)
        return result

    def match(
        self, anchor_id: str, person_ids: Sequence[str], face_ids: Sequence[str]
    ) -> dict[tuple[Literal["person", "face"], str], Match]:
        """The closest pair of faces for each given person and face, whatever its distance, by kind and id.

        Only their own faces are compared, so the cost follows what is asked and not the library.
        One the store does not hold, or that is the anchor's own, is left out, and so is a person with no store face.
        """
        store = self._store
        anchor_row = store.person_index.get(anchor_id)
        if anchor_row is None:
            return {}
        anchor_rows = np.flatnonzero(store.face_person == anchor_row)
        people = [row for row in (store.person_index.get(each) for each in person_ids) if row not in (None, anchor_row)]
        faces = [row for row in (store.face_index.get(each) for each in face_ids) if row is not None]
        loose = np.array([row for row in faces if store.face_person[row] != anchor_row], dtype=np.intp)
        owned = np.flatnonzero(np.isin(store.face_person, np.array(people, dtype=np.int32)))
        rows = np.concatenate([owned, loose])
        if not anchor_rows.size or not rows.size:
            return {}
        people_count = len(store.people)
        groups = np.concatenate([store.face_person[owned], people_count + np.arange(loose.size)])
        distance, matched = self._nearest(rows, anchor_rows)
        order = np.lexsort((rows, distance, groups))
        present, first = np.unique(groups[order], return_index=True)
        found: dict[tuple[Literal["person", "face"], str], Match] = {}
        for group, best in zip(cast(list[int], present.tolist()), order[first].tolist(), strict=True):
            face_id = store.face_ids[int(rows[best])]
            anchor_face_id = store.face_ids[int(anchor_rows[matched[best]])]
            match = Match(float(distance[best]), face_id, anchor_face_id)
            if group < people_count:
                found["person", store.people[group].id] = match
            else:
                found["face", face_id] = match
        return found

    def _compute(self, anchor_id: str, anchor_row: int, cap: float) -> SearchResult:
        started = time.perf_counter()
        store = self._store
        anchor_rows = np.flatnonzero(store.face_person == anchor_row)
        candidate_rows = np.flatnonzero(store.face_person != anchor_row)
        method: Literal["exact", "exemplar"] = "exact"
        survivors = candidate_rows
        if anchor_rows.size and anchor_rows.size * candidate_rows.size > self._budget:
            method = "exemplar"
            survivors = self._prune(anchor_rows, candidate_rows, float(np.sqrt(2 * cap)))
        candidates: tuple[Candidate, ...] = ()
        if anchor_rows.size and survivors.size:
            candidates = self._rank(anchor_row, anchor_rows, candidate_rows, survivors, cap)
        return SearchResult(
            anchor_id=anchor_id,
            cap=cap,
            method=method,
            anchor_faces=int(anchor_rows.size),
            candidate_faces=int(candidate_rows.size),
            survivors=int(survivors.size),
            seconds=time.perf_counter() - started,
            candidates=candidates,
        )

    def _prune(self, anchor_rows: IndexArray, candidate_rows: IndexArray, euclidean_cap: float) -> IndexArray:
        """Keep every candidate face that could be within the cap of some anchor face.

        Take a face c within the cap of anchor face a, where a is assigned to exemplar x.
        By the triangle inequality, e(c, x) <= e_cap + e(a, x) <= e_cap + r_x. So testing each candidate
        against the exemplars and their radii never drops a face that is within the cap.
        The exact pass over the survivors then makes the result exact.
        """
        anchors = self._store.embeddings[anchor_rows]
        count = min(self._max_exemplars, anchors.shape[0])
        chosen = np.empty(count, dtype=np.intp)
        chosen[0] = 0
        best_dot: NDArray[np.float32] = anchors @ anchors[0]
        assigned = np.zeros(anchors.shape[0], dtype=np.intp)
        for k in range(1, count):
            farthest = int(best_dot.argmin())
            chosen[k] = farthest
            dots: NDArray[np.float32] = anchors @ anchors[farthest]
            closer: NDArray[np.bool_] = dots > best_dot
            best_dot = np.where(closer, dots, best_dot)
            assigned[closer] = k
        # The least similar assigned anchor sets each exemplar's radius.
        least_dot = np.full(count, 2.0, dtype=np.float32)
        np.minimum.at(least_dot, assigned, best_dot)
        radius = np.sqrt(np.maximum(0.0, 2.0 * (1.0 - least_dot.astype(np.float64) + DOT_SLACK)))
        reach = euclidean_cap + EUCLIDEAN_EPSILON + radius
        threshold = (1.0 - reach * reach / 2.0 - DOT_SLACK).astype(np.float32)
        exemplars = np.ascontiguousarray(anchors[chosen].T)
        step = self._row_step(count)
        keep = np.empty(candidate_rows.size, dtype=np.bool_)
        for start in range(0, candidate_rows.size, step):
            block = self._gather(candidate_rows[start : start + step])
            keep[start : start + step] = (block @ exemplars >= threshold).any(axis=1)
        return candidate_rows[keep]

    def _row_step(self, width: int) -> int:
        return row_step(self._block_cells, width, self._store.dimension)

    def _gather(self, rows: IndexArray) -> NDArray[np.float32]:
        """Copy the embeddings of `rows`. Every large gather goes through here so its size stays bounded."""
        return self._store.embeddings[rows]

    def _nearest(self, rows: IndexArray, anchor_rows: IndexArray) -> tuple[NDArray[np.float32], IndexArray]:
        """Distance from each row to its nearest anchor face, and which anchor face (an index into anchor_rows)."""
        anchors = self._store.embeddings[anchor_rows]
        anchor_step = min(anchors.shape[0], self._anchor_block)
        row_step = self._row_step(anchor_step)
        best_dot = np.empty(rows.size, dtype=np.float32)
        best_anchor = np.empty(rows.size, dtype=np.intp)
        for start in range(0, rows.size, row_step):
            block = self._gather(rows[start : start + row_step])
            run_dot = np.full(block.shape[0], -np.inf, dtype=np.float32)
            run_anchor = np.zeros(block.shape[0], dtype=np.intp)
            line: IndexArray = np.arange(block.shape[0], dtype=np.intp)
            for anchor_start in range(0, anchors.shape[0], anchor_step):
                sims = block @ anchors[anchor_start : anchor_start + anchor_step].T
                local = sims.argmax(axis=1)
                top = sims[line, local]
                better = top > run_dot
                run_dot[better] = top[better]
                run_anchor[better] = local[better] + anchor_start
            best_dot[start : start + row_step] = run_dot
            best_anchor[start : start + row_step] = run_anchor
        return np.maximum(0.0, 1.0 - best_dot).astype(np.float32), best_anchor

    def _rank(
        self, anchor_row: int, anchor_rows: IndexArray, candidate_rows: IndexArray, survivors: IndexArray, cap: float
    ) -> tuple[Candidate, ...]:
        store = self._store
        distance, matched = self._nearest(survivors, anchor_rows)
        inside = distance <= cap
        rows = survivors[inside]
        if rows.size == 0:
            return ()
        distance = distance[inside]
        matched = matched[inside]
        group_of_face, group_count = self._groups()
        groups = group_of_face[rows]
        # Sort by group, then distance, then row, so the first entry of each group is its best face.
        order = np.lexsort((rows, distance, groups))
        groups, rows, distance, matched = groups[order], rows[order], distance[order], matched[order]
        present, first = np.unique(groups, return_index=True)
        in_cap = np.bincount(groups, minlength=group_count)[present]
        co_occurrence = self._co_occurrence(anchor_rows, candidate_rows, group_of_face, present, group_count)[present]
        companions = self._known_companions(anchor_row, group_of_face, present, group_count)[present]
        rounded = cast(list[float], np.round(distance.astype(np.float64), 4).tolist())
        ends = [*cast(list[int], first.tolist()[1:]), len(rounded)]
        people_count = len(store.people)
        found: list[Candidate] = []
        for slot, group in enumerate(cast(list[int], present.tolist())):
            row = int(rows[first[slot]])
            face_asset = store.assets[int(store.face_asset[row])]
            box = store.boxes[row]
            person: PersonRecord | None = store.people[group] if group < people_count else None
            found.append(
                Candidate(
                    kind="person" if person is not None else "face",
                    person_id=person.id if person is not None else None,
                    name=person.name if person is not None else None,
                    is_hidden=person.is_hidden if person is not None else False,
                    face_count=int(store.person_face_counts[group]) if person is not None else 1,
                    best_distance=float(distance[first[slot]]),
                    best_face=FaceRef(
                        id=store.face_ids[row],
                        asset_id=face_asset.id,
                        box=(int(box[0]), int(box[1]), int(box[2]), int(box[3])),
                    ),
                    anchor_face_id=store.face_ids[int(anchor_rows[matched[first[slot]]])],
                    in_cap_count=int(in_cap[slot]),
                    photo_date=face_asset.local_datetime,
                    co_occurrence=int(co_occurrence[slot]),
                    in_cap_distances=tuple(rounded[int(first[slot]) : ends[slot]]),
                    known_companions=int(companions[slot]),
                )
            )
        found.sort(key=lambda candidate: (candidate.best_distance, candidate.id))
        return tuple(found)

    def _groups(self) -> tuple[IndexArray, int]:
        """Candidate group per face: the person row, or a fresh group above the people for each loose face."""
        face_person = self._store.face_person
        people_count = len(self._store.people)
        loose = face_person == LOOSE
        groups = np.where(loose, people_count + np.cumsum(loose) - 1, face_person).astype(np.intp)
        return groups, people_count + int(loose.sum())

    def _co_occurrence(
        self,
        anchor_rows: IndexArray,
        candidate_rows: IndexArray,
        group_of_face: IndexArray,
        wanted: IndexArray,
        group_count: int,
    ) -> NDArray[np.intp]:
        """Per wanted group, the distinct assets that hold one of its faces and an anchor face."""
        store = self._store
        anchor_assets = np.unique(store.face_asset[anchor_rows])
        assets = store.face_asset[candidate_rows]
        groups = group_of_face[candidate_rows]
        shared = np.isin(assets, anchor_assets) & np.isin(groups, wanted)
        pairs = groups[shared].astype(np.int64) * len(store.assets) + assets[shared]
        return np.bincount(np.unique(pairs) // len(store.assets), minlength=group_count)

    def _known_companions(
        self, anchor_row: int, group_of_face: IndexArray, wanted: IndexArray, group_count: int
    ) -> NDArray[np.intp]:
        """Per wanted group, the distinct named people other than the anchor and the group itself on its photos.

        Every face of the group counts, not only those inside the cap, and hidden named people count.
        """
        store = self._store
        people_count = len(store.people)
        named = np.array([person.name is not None for person in store.people], dtype=np.bool_)
        face_person = store.face_person
        assigned = face_person != LOOSE
        is_named = np.zeros(face_person.size, dtype=np.bool_)
        is_named[assigned] = named[face_person[assigned]]
        named_rows = np.flatnonzero(is_named & (face_person != anchor_row))
        # One (asset, person) key per named person on an asset, sorted by asset so each asset's people are a slice.
        keys = np.unique(store.face_asset[named_rows].astype(np.int64) * people_count + face_person[named_rows])
        key_assets = keys // people_count
        key_people = keys % people_count
        starts = np.searchsorted(key_assets, np.arange(len(store.assets) + 1))
        rows = np.flatnonzero(np.isin(group_of_face, wanted))
        groups = group_of_face[rows]
        assets = store.face_asset[rows]
        counts = starts[assets + 1] - starts[assets]
        total = int(counts.sum())
        # Expand each wanted face to the named people on its asset: a repeated base offset plus a running index.
        base = np.repeat(starts[assets] - (np.cumsum(counts) - counts), counts)
        companions = key_people[base + np.arange(total)]
        owners = np.repeat(groups, counts)
        other = companions != owners
        pairs = np.unique(owners[other].astype(np.int64) * people_count + companions[other])
        return np.bincount(pairs // people_count, minlength=group_count)
