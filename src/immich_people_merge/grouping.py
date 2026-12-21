"""Groups of unnamed people who resemble each other, with no anchor person (docs/DESIGN.md section 5).

Two people are linked when their closest pair of faces is within the distance cap, the measure the candidate engine
uses. Linking runs over a copy of the eligible faces, so a run never holds the workbench lock while it computes.
A grouping method then turns the links into groups.
"""

import math
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import numpy as np
from numpy.typing import NDArray

from immich_people_merge.candidates import DEFAULT_BLOCK_CELLS, FaceRef, row_step

Method = Literal["single", "majority"]
RunState = Literal["idle", "running", "done", "error", "cancelled"]
DEFAULT_METHOD: Method = "majority"
DEFAULT_CACHE_SIZE = 4

IndexArray = NDArray[np.intp]
Edges = dict[tuple[int, int], float]


class GroupingCancelled(Exception):  # noqa: N818 - internal signal that unwinds a run
    """The run was replaced or stopped."""


@dataclass(frozen=True)
class GroupingInput:
    """A copy of what a run needs, taken under the workbench lock at one assignment generation.

    Person numbers are positions in `person_ids`. `person_of_face` parallels `embeddings`.
    """

    generation: int
    embeddings: NDArray[np.float32]
    person_of_face: IndexArray
    person_ids: tuple[str, ...]
    face_counts: tuple[int, ...]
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


def link_people(
    data: GroupingInput,
    cap: float,
    block_cells: int = DEFAULT_BLOCK_CELLS,
    progress: Callable[[int, int], None] | None = None,
) -> Edges:
    """Every pair of people whose closest faces are within `cap`, with that closest distance.

    The face product runs in blocks of at most `block_cells` cells, over the upper triangle of face blocks.
    `progress` is told the blocks done and the blocks in all, and may raise to stop the run.
    """
    faces = data.embeddings.shape[0]
    people = len(data.person_ids)
    if faces == 0:
        return {}
    width = min(faces, math.isqrt(block_cells))
    step = min(width, row_step(block_cells, width, data.dimension))
    starts = range(0, faces, step)
    total = len(starts) * (len(starts) + 1) // 2
    threshold = np.float32(1.0 - cap)
    best: dict[int, float] = {}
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
                distance = np.maximum(0.0, 1.0 - dots[near, far]).astype(np.float64)
                order = np.lexsort((distance, keys))
                keys, distance = keys[order], distance[order]
                unique, index = np.unique(keys, return_index=True)
                for key, value in zip(unique.tolist(), distance[index].tolist(), strict=True):
                    if value < best.get(key, 2.0):
                        best[key] = value
            done += 1
            if progress is not None:
                progress(done, total)
    return {(key // people, key % people): value for key, value in best.items()}


def _order(data: GroupingInput) -> list[int]:
    """People largest first, ties by id, so a method's result does not depend on the store's row order."""
    return sorted(range(len(data.person_ids)), key=lambda p: (-data.face_counts[p], data.person_ids[p]))


def group_single(data: GroupingInput, edges: Edges) -> list[list[int]]:
    """Single linkage: two people share a group when a chain of links joins them."""
    parent = list(range(len(data.person_ids)))

    def find(person: int) -> int:
        while parent[person] != person:
            parent[person] = parent[parent[person]]
            person = parent[person]
        return person

    for first, second in edges:
        parent[find(first)] = find(second)
    groups: dict[int, list[int]] = {}
    for person in _order(data):
        groups.setdefault(find(person), []).append(person)
    return list(groups.values())


def group_majority(data: GroupingInput, edges: Edges) -> list[list[int]]:
    """A person joins a group only when linked to more than half of the group's members so far.

    People are taken largest first, so a group grows around its largest person.
    Of the groups a person qualifies for, it joins the one it is linked to most, then the earliest started.
    """
    neighbours: dict[int, list[int]] = {}
    for first, second in edges:
        neighbours.setdefault(first, []).append(second)
        neighbours.setdefault(second, []).append(first)
    group_of: dict[int, int] = {}
    groups: list[list[int]] = []
    for person in _order(data):
        linked: dict[int, int] = {}
        for other in neighbours.get(person, ()):
            group = group_of.get(other)
            if group is not None:
                linked[group] = linked.get(group, 0) + 1
        joined = [(-count, group) for group, count in linked.items() if count * 2 > len(groups[group])]
        if joined:
            group = min(joined)[1]
            groups[group].append(person)
        else:
            group = len(groups)
            groups.append([person])
        group_of[person] = group
    return groups


METHODS: dict[Method, Callable[[GroupingInput, Edges], list[list[int]]]] = {
    "single": group_single,
    "majority": group_majority,
}


def build_groups(data: GroupingInput, edges: Edges, members: list[list[int]]) -> tuple[Group, ...]:
    """The groups of two or more people, largest first by total faces, each with its merge target.

    The target is the member with the most faces, and a tie goes to the lowest id.
    The store records no creation time, so the oldest person cannot be told apart.
    `max_distance` is the largest link inside the group, which is at most the cap.
    """
    group_of = {person: number for number, group in enumerate(members) for person in group}
    widest = [0.0] * len(members)
    for (first, second), distance in edges.items():
        number = group_of[first]
        if number == group_of[second] and distance > widest[number]:
            widest[number] = distance
    found: list[Group] = []
    for number, group in enumerate(members):
        if len(group) < 2:
            continue
        ranked = sorted(group, key=lambda p: (-data.face_counts[p], data.person_ids[p]))
        found.append(
            Group(
                people=tuple(
                    GroupPerson(data.person_ids[p], data.face_counts[p], data.representatives[p]) for p in ranked
                ),
                total_faces=sum(data.face_counts[p] for p in group),
                target_id=data.person_ids[ranked[0]],
                max_distance=round(widest[number], 6),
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
) -> GroupingResult:
    started = time.perf_counter()
    edges = link_people(data, cap, block_cells, progress)
    groups = build_groups(data, edges, METHODS[method](data, edges))
    return GroupingResult(
        cap=cap,
        method=method,
        assignment_generation=data.generation,
        eligible_people=len(data.person_ids),
        eligible_faces=int(data.embeddings.shape[0]),
        links=len(edges),
        seconds=time.perf_counter() - started,
        groups=groups,
    )


class Grouper:
    """Runs one grouping at a time on a background thread and caches results per (cap, method, generation)."""

    def __init__(self, block_cells: int = DEFAULT_BLOCK_CELLS, cache_size: int = DEFAULT_CACHE_SIZE) -> None:
        self._block_cells = block_cells
        self._cache_size = cache_size
        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple[float, Method, int], GroupingResult] = OrderedDict()
        self._status = GroupingStatus("idle")
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None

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
                self._status = self._done(cached)
                return self._status
            status = self._status
            if (status.state, status.cap, status.method, status.assignment_generation) == (
                "running",
                cap,
                method,
                generation,
            ):
                return status
            data = build()
            self._cancel.set()
            cancel = self._cancel = threading.Event()
            self._status = status = GroupingStatus("running", cap, method, generation)
            self._thread = threading.Thread(
                target=self._run, args=(data, cap, method, cancel), name="grouping", daemon=True
            )
            self._thread.start()
            return status

    def stop(self) -> GroupingStatus:
        """Ask the run in flight to stop. A run that already finished is left as it is."""
        with self._lock:
            if self._status.state == "running":
                self._cancel.set()
            return self._status

    def wait(self, timeout: float | None = None) -> bool:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
            return not thread.is_alive()
        return True

    @staticmethod
    def _done(result: GroupingResult) -> GroupingStatus:
        return GroupingStatus(
            "done",
            result.cap,
            result.method,
            result.assignment_generation,
            seconds=result.seconds,
            groups=len(result.groups),
        )

    def _run(self, data: GroupingInput, cap: float, method: Method, cancel: threading.Event) -> None:
        started = time.perf_counter()

        def progress(done: int, total: int) -> None:
            if cancel.is_set():
                raise GroupingCancelled
            with self._lock:
                if self._cancel is cancel:
                    self._status = GroupingStatus(
                        "running", cap, method, data.generation, done, total, time.perf_counter() - started
                    )

        try:
            result = compute_groups(data, cap, method, self._block_cells, progress)
            if cancel.is_set():
                raise GroupingCancelled
        except GroupingCancelled:
            self._settle(cancel, GroupingStatus("cancelled", cap, method, data.generation))
        except Exception as error:
            self._settle(cancel, GroupingStatus("error", cap, method, data.generation, error=str(error)))
        else:
            with self._lock:
                self._cache[(cap, method, data.generation)] = result
                while len(self._cache) > self._cache_size:
                    self._cache.popitem(last=False)
            self._settle(cancel, self._done(result))

    def _settle(self, cancel: threading.Event, status: GroupingStatus) -> None:
        """Publish the run's end, unless a newer run owns the status."""
        with self._lock:
            if self._cancel is cancel:
                self._status = status
