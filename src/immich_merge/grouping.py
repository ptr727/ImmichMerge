"""Groups of unnamed people who resemble each other, with no anchor person (ARCHITECTURE.md section 5).

Two people are linked when their closest pair of faces is within the distance cap, the measure the candidate engine
uses. Linking runs over a copy of the eligible faces, so a run never holds the workbench lock while it computes.
A grouping method then turns the links into groups.
"""

import math
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, cast

import numpy as np
from numpy.typing import NDArray

from immich_merge.candidates import DEFAULT_BLOCK_CELLS, FaceRef, row_step

Method = Literal["single", "majority"]
RunState = Literal["idle", "running", "done", "error", "cancelled"]
DEFAULT_METHOD: Method = "majority"
DEFAULT_CACHE_SIZE = 4
MAX_LINKS = 60_000_000
MAX_GROUPING_CAP = 0.5
DEFAULT_GROUPING_CAP = 0.30

IndexArray = NDArray[np.intp]


class GroupingCancelled(Exception):  # noqa: N818 - internal signal that unwinds a run
    """The run was replaced or stopped."""


class TooManyLinks(Exception):  # noqa: N818 - names the condition the run ends in the error state with
    """The links exceed what a run may hold."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"more than {limit:,} links between people: lower the distance cap")


@dataclass(frozen=True)
class GroupingInput:
    """A copy of what a run needs, taken under the workbench lock at one assignment generation.

    Person numbers are positions in `person_ids`. `person_of_face` parallels `embeddings`.
    `created` is each person's creation time in seconds since the epoch, or infinity where unknown, so it sorts last.
    """

    generation: int
    embeddings: NDArray[np.float32]
    person_of_face: IndexArray
    person_ids: tuple[str, ...]
    face_counts: tuple[int, ...]
    created: tuple[float, ...]
    representatives: tuple[FaceRef, ...]
    dimension: int


@dataclass(frozen=True)
class GroupPerson:
    id: str
    face_count: int
    face: FaceRef


@dataclass(frozen=True)
class Group:
    """People who resemble each other. `people` runs largest first, and `target_id` is the first of them."""

    people: tuple[GroupPerson, ...]
    total_faces: int
    target_id: str
    max_distance: float


@dataclass(frozen=True)
class GroupingResult:
    cap: float
    method: Method
    assignment_generation: int
    eligible_people: int
    eligible_faces: int
    links: int
    seconds: float
    groups: tuple[Group, ...]


@dataclass(frozen=True)
class GroupingStatus:
    state: RunState
    cap: float | None = None
    method: Method | None = None
    assignment_generation: int | None = None
    done: int = 0
    total: int = 0
    seconds: float = 0.0
    error: str | None = None
    groups: int | None = None
    run: str | None = None


@dataclass(frozen=True)
class Links:
    """Pairs of people whose closest faces are within the cap, as packed arrays.

    `first[i] < second[i]` are person numbers, `distance[i]` is the pair's closest face distance, and no pair repeats.
    """

    first: NDArray[np.int32]
    second: NDArray[np.int32]
    distance: NDArray[np.float32]

    def __len__(self) -> int:
        return int(self.first.size)

    def to_dict(self) -> dict[tuple[int, int], float]:
        return {
            (a, b): d for a, b, d in zip(self.first.tolist(), self.second.tolist(), self.distance.tolist(), strict=True)
        }


REDUCE_ROWS = 4_000_000
CHECK_EVERY = 1024


def _reduce(keys: NDArray[np.int64], distance: NDArray[np.float32]) -> tuple[NDArray[np.int64], NDArray[np.float32]]:
    """One row per pair key, with its smallest distance.

    `link_people` reduces its held rows once they pass `REDUCE_ROWS` or twice the last reduced count.
    """
    if keys.size == 0:
        return keys, distance
    order = np.argsort(keys, kind="stable")
    keys, distance = keys[order], distance[order]
    starts = np.flatnonzero(np.r_[True, keys[1:] != keys[:-1]])
    return keys[starts], np.minimum.reduceat(distance, starts)


def link_people(
    data: GroupingInput,
    cap: float,
    block_cells: int = DEFAULT_BLOCK_CELLS,
    progress: Callable[[int, int], None] | None = None,
    max_links: int = MAX_LINKS,
    checkpoint: Callable[[], None] = lambda: None,
) -> Links:
    """Every pair of people whose closest faces are within `cap`, with that closest distance.

    The face product runs in blocks of at most `block_cells` cells, over the upper triangle of face blocks.
    `progress` is told the blocks done and the blocks in all, and may raise to stop the run.
    More than `max_links` links raise `TooManyLinks`.
    `checkpoint` may raise to stop the run, and is called at each phase boundary and each block.
    """
    faces = data.embeddings.shape[0]
    people = len(data.person_ids)
    empty = Links(np.empty(0, np.int32), np.empty(0, np.int32), np.empty(0, np.float32))
    if faces == 0:
        return empty
    width = min(faces, math.isqrt(block_cells))
    step = min(width, row_step(block_cells, width, data.dimension))
    starts = range(0, faces, step)
    total = len(starts) * (len(starts) + 1) // 2
    threshold = np.float32(1.0 - cap)
    held_keys: list[NDArray[np.int64]] = []
    held_distance: list[NDArray[np.float32]] = []
    held_rows = 0
    reduce_at = REDUCE_ROWS
    done = 0
    for i, row_start in enumerate(starts):
        rows = data.embeddings[row_start : row_start + step]
        row_people = data.person_of_face[row_start : row_start + step]
        for col_start in starts[i:]:
            cols = data.embeddings[col_start : col_start + step]
            col_people = data.person_of_face[col_start : col_start + step]
            dots = rows @ cols.T
            near, far = np.nonzero(dots >= threshold)
            if near.size:
                first = row_people[near]
                second = col_people[far]
                apart = first != second
                near, far, first, second = near[apart], far[apart], first[apart], second[apart]
                keys = np.minimum(first, second).astype(np.int64) * people + np.maximum(first, second)
                distance = np.maximum(0.0, 1.0 - dots[near, far]).astype(np.float32)
                keys, distance = _reduce(keys, distance)
                held_keys.append(keys)
                held_distance.append(distance)
                held_rows += keys.size
                if held_rows > reduce_at:
                    checkpoint()
                    keys, distance = _reduce(np.concatenate(held_keys), np.concatenate(held_distance))
                    checkpoint()
                    if keys.size > max_links:
                        raise TooManyLinks(max_links)
                    held_keys, held_distance, held_rows = [keys], [distance], keys.size
                    reduce_at = max(REDUCE_ROWS, 2 * keys.size)
            done += 1
            checkpoint()
            if progress is not None:
                progress(done, total)
    if not held_keys:
        return empty
    checkpoint()
    keys, distance = _reduce(np.concatenate(held_keys), np.concatenate(held_distance))
    checkpoint()
    if keys.size > max_links:
        raise TooManyLinks(max_links)
    return Links((keys // people).astype(np.int32), (keys % people).astype(np.int32), distance)


def _order(data: GroupingInput) -> list[int]:
    """People largest first, then oldest, then by id, so a result does not depend on the store's row order."""
    return sorted(
        range(len(data.person_ids)), key=lambda p: (-data.face_counts[p], data.created[p], data.person_ids[p])
    )


def group_single(data: GroupingInput, links: Links, checkpoint: Callable[[], None] = lambda: None) -> list[list[int]]:
    """Single linkage: two people share a group when a chain of links joins them."""
    labels = np.arange(len(data.person_ids), dtype=np.intp)
    while True:
        checkpoint()
        low = np.minimum(labels[links.first], labels[links.second])
        merged = labels.copy()
        np.minimum.at(merged, labels[links.first], low)
        np.minimum.at(merged, labels[links.second], low)
        while True:
            jumped = merged[merged]
            if np.array_equal(jumped, merged):
                break
            merged = jumped
        if np.array_equal(merged, labels):
            break
        labels = merged
    groups: dict[int, list[int]] = {}
    for turn, person in enumerate(_order(data)):
        if turn % CHECK_EVERY == 0:
            checkpoint()
        groups.setdefault(int(labels[person]), []).append(person)
    return list(groups.values())


def group_majority(data: GroupingInput, links: Links, checkpoint: Callable[[], None] = lambda: None) -> list[list[int]]:
    """A person joins a group only when linked to more than half of the group's members so far.

    People are taken largest first, so a group grows around its largest person.
    Of the groups a person qualifies for, it joins the one it is linked to most, then the earliest started.
    """
    count = len(data.person_ids)
    source = np.concatenate((links.first, links.second))
    target = np.concatenate((links.second, links.first))
    order = np.argsort(source, kind="stable")
    target = target[order]
    del source, order
    ends = np.cumsum(np.bincount(np.concatenate((links.first, links.second)), minlength=count))
    group_of = np.full(count, -1, dtype=np.intp)
    groups: list[list[int]] = []
    for turn, person in enumerate(_order(data)):
        if turn % CHECK_EVERY == 0:
            checkpoint()
        placed = group_of[target[(ends[person - 1] if person else 0) : ends[person]]]
        placed = placed[placed >= 0]
        joined = -1
        if placed.size:
            ids, linked = np.unique(placed, return_counts=True)
            best = -1
            for group, hits in zip(cast(list[int], ids.tolist()), cast(list[int], linked.tolist()), strict=True):
                if hits * 2 > len(groups[group]) and hits > best:
                    joined, best = group, hits
        if joined < 0:
            joined = len(groups)
            groups.append([])
        groups[joined].append(person)
        group_of[person] = joined
    return groups


METHODS: dict[Method, Callable[[GroupingInput, Links, Callable[[], None]], list[list[int]]]] = {
    "single": group_single,
    "majority": group_majority,
}


def build_groups(data: GroupingInput, links: Links, members: list[list[int]]) -> tuple[Group, ...]:
    """The groups of two or more people, largest first by total faces, each with its merge target.

    The target is the member with the most faces, then the oldest by creation time, then the lowest id.
    `max_distance` is the largest link inside the group, which is at most the cap.
    """
    group_of = np.zeros(len(data.person_ids), dtype=np.intp)
    for number, group in enumerate(members):
        group_of[group] = number
    inside = group_of[links.first] == group_of[links.second]
    widest = np.zeros(len(members), dtype=np.float32)
    np.maximum.at(widest, group_of[links.first[inside]], links.distance[inside])
    found: list[Group] = []
    for number, group in enumerate(members):
        if len(group) < 2:
            continue
        ranked = sorted(group, key=lambda p: (-data.face_counts[p], data.created[p], data.person_ids[p]))
        found.append(
            Group(
                people=tuple(
                    GroupPerson(data.person_ids[p], data.face_counts[p], data.representatives[p]) for p in ranked
                ),
                total_faces=sum(data.face_counts[p] for p in group),
                target_id=data.person_ids[ranked[0]],
                max_distance=round(float(widest[number]), 6),
            )
        )
    found.sort(key=lambda g: (-g.total_faces, g.target_id))
    return tuple(found)


def compute_groups(
    data: GroupingInput,
    cap: float,
    method: Method,
    block_cells: int = DEFAULT_BLOCK_CELLS,
    progress: Callable[[int, int], None] | None = None,
    max_links: int = MAX_LINKS,
    checkpoint: Callable[[], None] = lambda: None,
) -> GroupingResult:
    started = time.perf_counter()
    links = link_people(data, cap, block_cells, progress, max_links, checkpoint=checkpoint)
    members = METHODS[method](data, links, checkpoint)
    checkpoint()
    groups = build_groups(data, links, members)
    return GroupingResult(
        cap=cap,
        method=method,
        assignment_generation=data.generation,
        eligible_people=len(data.person_ids),
        eligible_faces=int(data.embeddings.shape[0]),
        links=len(links),
        seconds=time.perf_counter() - started,
        groups=groups,
    )


class Grouper:
    """Runs one grouping at a time on a background thread and caches results per (cap, method, generation)."""

    def __init__(
        self,
        block_cells: int = DEFAULT_BLOCK_CELLS,
        cache_size: int = DEFAULT_CACHE_SIZE,
        max_links: int = MAX_LINKS,
        before_store: Callable[[], None] = lambda: None,
    ) -> None:
        self._before_store = before_store
        self._block_cells = block_cells
        self._max_links = max_links
        self._epoch = 0
        self._cache_size = cache_size
        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple[float, Method, int], GroupingResult] = OrderedDict()
        self._status = GroupingStatus("idle")
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._threads: set[threading.Thread] = set()

    def status(self) -> GroupingStatus:
        return self._status

    def cached(self, cap: float, method: Method, generation: int) -> GroupingResult | None:
        with self._lock:
            key = (cap, method, generation)
            result = self._cache.get(key)
            if result is not None:
                self._cache.move_to_end(key)
            return result

    def start(self, cap: float, method: Method, generation: int, build: Callable[[], GroupingInput]) -> GroupingStatus:
        """Start a run, or report the cached or running one for the same settings.

        `build` copies the input and is called only when a run starts. A run in flight for other settings is replaced.
        """
        with self._lock:
            key = (cap, method, generation)
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                self._cancel.set()
                self._cancel = threading.Event()
                self._status = self._done(cached)
                return self._status
            status = self._status
            if (status.state, status.cap, status.method, status.assignment_generation) == (
                "running",
                cap,
                method,
                generation,
            ) and not self._cancel.is_set():
                return status
            data = build()
            self._cancel.set()
            cancel = self._cancel = threading.Event()
            run = uuid.uuid4().hex
            self._status = status = GroupingStatus("running", cap, method, generation, run=run)
            predecessor = self._thread
            self._thread = threading.Thread(
                target=self._run,
                args=(data, cap, method, run, cancel, self._epoch, predecessor),
                name="grouping",
                daemon=True,
            )
            self._threads.add(self._thread)
            self._thread.start()
            return status

    def reset(self) -> None:
        """Forget every result and stop any run, for a store that is being dropped or replaced.

        A run that was in flight stores nothing and publishes nothing, since its epoch is no longer current.
        """
        with self._lock:
            self._cancel.set()
            self._cancel = threading.Event()
            self._epoch += 1
            self._cache.clear()
            self._status = GroupingStatus("idle")

    def stop(self) -> GroupingStatus:
        """Ask the run in flight to stop. A run that already finished is left as it is."""
        with self._lock:
            if self._status.state == "running":
                self._cancel.set()
            return self._status

    def wait(self, timeout: float | None = None) -> bool:
        """Join every run still alive, replaced ones included, within one timeout. True when none is."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._lock:
            threads = list(self._threads)
        for thread in threads:
            thread.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
        return not any(thread.is_alive() for thread in threads)

    @staticmethod
    def _done(result: GroupingResult, run: str | None = None) -> GroupingStatus:
        return GroupingStatus(
            "done",
            result.cap,
            result.method,
            result.assignment_generation,
            seconds=result.seconds,
            groups=len(result.groups),
            run=run,
        )

    def _run(
        self,
        data: GroupingInput,
        cap: float,
        method: Method,
        run: str,
        cancel: threading.Event,
        epoch: int,
        predecessor: threading.Thread | None,
    ) -> None:
        started = time.perf_counter()

        def checkpoint() -> None:
            if cancel.is_set():
                raise GroupingCancelled

        def progress(done: int, total: int) -> None:
            checkpoint()
            with self._lock:
                if self._cancel is cancel:
                    self._status = GroupingStatus(
                        "running", cap, method, data.generation, done, total, time.perf_counter() - started, run=run
                    )

        try:
            if predecessor is not None:
                predecessor.join()
                checkpoint()
            result = compute_groups(data, cap, method, self._block_cells, progress, self._max_links, checkpoint)
            if cancel.is_set():
                raise GroupingCancelled
        except GroupingCancelled:
            self._settle(cancel, GroupingStatus("cancelled", cap, method, data.generation, run=run))
        except Exception as error:
            self._settle(cancel, GroupingStatus("error", cap, method, data.generation, error=str(error), run=run))
        else:
            self._before_store()
            with self._lock:
                if epoch == self._epoch:
                    self._cache[(cap, method, data.generation)] = result
                    while len(self._cache) > self._cache_size:
                        self._cache.popitem(last=False)
            self._settle(cancel, self._done(result, run))
        finally:
            with self._lock:
                self._threads.discard(threading.current_thread())

    def _settle(self, cancel: threading.Event, status: GroupingStatus) -> None:
        """Publish the run's end, unless a newer run owns the status."""
        with self._lock:
            if self._cancel is cancel:
                self._status = status
