"""The face store and candidate engine behind one lock, with the reads the HTTP API serializes.

The store and the engine are not thread-safe.
FastAPI runs its sync endpoints on a thread pool, so every access to either goes through the one lock held here.
"""

import logging
import math
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cache
from typing import Literal, Protocol, cast

import numpy as np
from numpy.typing import NDArray

from immich_merge.candidates import CandidateEngine, FaceRef, SearchResult
from immich_merge.face_store import (
    LOOSE,
    AssetEdit,
    AssetRecord,
    AssignmentSnapshot,
    FaceSource,
    FaceStore,
    PersonRecord,
    leftover_holding,
)
from immich_merge.grouping import Grouper, GroupingInput, GroupingResult, GroupingStatus, Method
from immich_merge.outliers import Order, OutlierEngine, Ranking

State = Literal["unconfigured", "loading", "ready", "error", "cancelled"]
NamedFilter = Literal["named", "unnamed", "all"]
PeopleSort = Literal["name", "faces"]
MICROSECOND = np.timedelta64(1, "us")
# Full loads one load may run when faces keep appearing between its two reads.
LOAD_ATTEMPTS = 3
GROUPING_JOIN_SECONDS = 60.0
logger = logging.getLogger(__name__)


class NotReady(Exception):  # noqa: N818 - the name is the API's vocabulary for a store that is not ready
    """A call needing the store came before the store was ready."""

    def __init__(self, state: State, error: str | None) -> None:
        super().__init__(f"The face store is {state}" + (f": {error}" if error else ""))
        self.state: State = state
        self.error = error


class NotLoading(Exception):  # noqa: N818 - the name is the API's vocabulary for a cancel that has nothing to cancel
    """A cancel came while no load was running."""

    def __init__(self, state: State) -> None:
        super().__init__(f"The face store is {state}, so there is no load to cancel")
        self.state: State = state


class _Cancelled(Exception):  # noqa: N818 - internal signal that unwinds the load thread
    """The load saw its cancel flag between two steps."""


class UnknownIdError(KeyError):
    """A person, face, or asset id that is not in the store."""


@dataclass(frozen=True)
class StoreStatus:
    """The state of the workbench and, once ready, what it holds.

    While loading, `expected_faces` is the number of faces the load is reading, once the source has counted them.
    """

    state: State
    error: str | None
    faces: int = 0
    people: int = 0
    named_people: int = 0
    unnamed_people: int = 0
    """People with no name who are not hidden, since hiding one finishes with them."""
    loose_faces: int = 0
    dimension: int = 0
    assignment_generation: int = 0
    expected_faces: int | None = None


@dataclass(frozen=True)
class PersonRow:
    id: str
    name: str | None
    is_hidden: bool
    face_count: int
    thumbnail_face_id: str | None


@dataclass(frozen=True)
class FaceRow:
    id: str
    asset_id: str
    box: tuple[int, int, int, int]
    image_width: int
    image_height: int
    photo_date: datetime
    edit: AssetEdit | None


@dataclass(frozen=True)
class AssetFace:
    id: str
    box: tuple[int, int, int, int]
    image_width: int
    image_height: int
    person_id: str | None
    name: str | None
    is_hidden: bool


@dataclass(frozen=True)
class AssetFaces:
    asset_id: str
    photo_date: datetime
    faces: tuple[AssetFace, ...]
    edit: AssetEdit | None


@dataclass(frozen=True)
class Searched:
    """A search result with the assignment generation it was computed against, captured under the same lock."""

    result: SearchResult
    assignment_generation: int


@dataclass(frozen=True)
class MergePerson:
    """A person as a merge sees it: the identity fields and its faces, recorded before the person is merged.

    For a person the view named in `every_face_of`, as the merge journal's view names each merged person, `face_ids`
    is every face the source holds. That includes the faces the store leaves out. Otherwise it is the store faces.
    """

    id: str
    name: str | None
    is_hidden: bool
    feature_face_id: str | None
    face_ids: tuple[str, ...]
    birth_date: str | None = None
    is_favorite: bool = False
    color: str | None = None
    feature_face_asset_id: str | None = None


@dataclass(frozen=True)
class MergeFace:
    """A face as a merge sees it; person_id is None while the face is loose."""

    id: str
    asset_id: str
    person_id: str | None


@dataclass(frozen=True)
class MergeView:
    """The requested people and faces that exist, as of one re-read of assignments."""

    assignment_generation: int
    people: dict[str, MergePerson]
    faces: dict[str, MergeFace]


@dataclass(frozen=True, slots=True)
class ExportFace:
    """A face as the export holds it; person_id is None while the face is loose."""

    id: str
    asset_id: str
    person_id: str | None
    box: list[int]
    image_width: int
    image_height: int
    edit: AssetEdit | None


@dataclass(frozen=True)
class ExportView:
    """The people and faces an export holds, and the store's edited assets, as of one re-read of assignments."""

    people: tuple[PersonRecord, ...]
    faces: list[ExportFace]
    edited_asset_ids: tuple[str, ...]


@dataclass(frozen=True)
class ReplayView:
    """What a replay plan reads of the store: the faces on some assets and the people on them, as of one re-read."""

    faces: list[ExportFace]
    people: dict[str, PersonRecord]
    faces_of: dict[str, Sequence[str]]
    """Every store face of each of those people, on whatever asset."""


@dataclass(frozen=True)
class ClosestOther:
    """The nearest named person but the anchor and itself, with that person's nearest face."""

    person_id: str
    distance: float
    face: FaceRow


@dataclass(frozen=True)
class ClosestFaces:
    """The closest pair of faces between a person or loose face and an anchor, and their distance."""

    distance: float
    face: FaceRow
    anchor_face: FaceRow
    other: ClosestOther | None
    """At any distance, and None with no other named person."""


@dataclass(frozen=True)
class _Lookup:
    """Face and asset ids with their boxes, sizes, dates, and edits, read without the lock.

    A refresh publishes a new one whole, so a reader never pairs one read's faces with another read's edits.
    """

    face_index: dict[str, int]
    face_ids: list[str]
    face_asset: NDArray[np.int32]
    boxes: NDArray[np.int32]
    image_sizes: NDArray[np.int32]
    assets: list[AssetRecord]
    asset_index: dict[str, int]
    asset_edits: Mapping[str, AssetEdit]

    def face(self, face_id: str) -> FaceRow:
        row = self.face_index.get(face_id)
        if row is None:
            raise UnknownIdError(face_id)
        return _face_row(self, face_id, row)


@dataclass(frozen=True)
class PeoplePage:
    total: int
    people: tuple[PersonRow, ...]


@dataclass(frozen=True)
class PersonFaces:
    person_id: str
    total: int
    faces: tuple[FaceRow, ...]


class NotOnPerson(Exception):  # noqa: N818 - the name is the API's vocabulary for a refused confirmation
    """A face named as a person's that is not on that person."""

    def __init__(self, face_ids: Sequence[str]) -> None:
        super().__init__(f"not on this person: {', '.join(face_ids)}")


@dataclass(frozen=True)
class OtherFace:
    """The nearest face of another named person, and how near that person's faces are.

    `distance` is to that one face.
    `typical_distance` is the mean distance to up to k of that person's nearest faces, with k as the ranking's.
    A person with fewer faces gives all they have, and a ranked person with one face gives None.
    """

    person_id: str
    name: str
    is_hidden: bool
    face: FaceRow
    distance: float
    typical_distance: float | None


@dataclass(frozen=True)
class OutlierFace:
    """One of a person's faces and how unlike the rest it is, None where the person has no other face."""

    face: FaceRow
    own_distance: float | None
    closest_own_face: FaceRow | None
    other: OtherFace | None
    confirmed: bool


@dataclass(frozen=True)
class Outliers:
    """A person's faces, most unusual first, with the assignment generation they were ranked at.

    `total` counts every face of the person and `confirmed` those of them that are confirmed, whatever the page.
    """

    person_id: str
    assignment_generation: int
    k: int
    total: int
    confirmed: int
    seconds: float
    faces: tuple[OutlierFace, ...]


class Workbench:
    """Owns an optional face source, the store built from it, and the engine over the store.

    `_transition` guards every change to the load state, the cancel flag, and the settled event.
    So a check of the state and the transition it decides are one step.
    Where both locks are held, `_transition` is taken after `_lock`.
    """

    def __init__(self, source: FaceSource | None = None, unconfigured_reason: str | None = None) -> None:
        self._source = source
        self._lock = threading.Lock()
        self._transition = threading.Lock()
        self._settled = threading.Event()
        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()
        self._store: FaceStore | None = None
        self._engine: CandidateEngine | None = None
        self._outliers: OutlierEngine | None = None
        self._state: State = "unconfigured"
        self._error: str | None = unconfigured_reason if source is None else None
        self._status = StoreStatus(self._state, self._error)
        self._lookup: _Lookup | None = None
        self._asset_index: dict[str, int] = {}
        self._asset_us: NDArray[np.int64] = np.empty(0, dtype=np.int64)
        self._asset_order: NDArray[np.intp] = np.empty(0, dtype=np.intp)
        self._asset_starts: NDArray[np.intp] = np.empty(0, dtype=np.intp)
        self._derived_generation = -1
        self._name_order: NDArray[np.intp] = np.empty(0, dtype=np.intp)
        self._faces_order: NDArray[np.intp] = np.empty(0, dtype=np.intp)
        self._is_named: NDArray[np.bool_] = np.empty(0, dtype=np.bool_)
        self._is_hidden: NDArray[np.bool_] = np.empty(0, dtype=np.bool_)
        self._first_face: NDArray[np.intp] = np.empty(0, dtype=np.intp)
        self._grouper = Grouper()
        if source is None:
            self._settled.set()

    def status(self) -> StoreStatus:
        """The current state and counts. It never waits for a search, so progress can be shown during one."""
        return self._status

    def start(self) -> None:
        """Load on a background thread. Without a source, or while loading, this does nothing."""
        with self._transition:
            if self._source is None or self._state in ("loading", "ready"):
                return
            self._begin_background_load()

    def _begin_loading(self) -> threading.Event:
        """Enter the loading state and return the new load's fresh cancel flag. Caller holds `_transition`.

        The settled event is cleared before the state reads `loading`, since `wait()` does not take the lock.
        """
        self._settled.clear()
        self._set_state("loading", None)
        self._cancel = threading.Event()
        return self._cancel

    def _begin_background_load(self) -> None:
        """Start the load thread. Caller holds `_transition`."""
        cancel = self._begin_loading()
        self._thread = threading.Thread(target=self._load, args=(cancel,), name="face-store-load", daemon=True)
        self._thread.start()

    def load(self) -> StoreStatus:
        """Load in the calling thread and return the resulting status. A failure becomes the error state."""
        with self._transition:
            if self._source is None or self._state in ("loading", "ready"):
                return self._status
            cancel = self._begin_loading()
        self._load(cancel)
        return self._status

    def cancel(self) -> StoreStatus:
        """Ask the running load to stop at its next step boundary. The state turns `cancelled` once it has.

        The status returned is the current one, which still reads `loading` until the load thread notices.
        """
        with self._transition:
            if self._state != "loading":
                raise NotLoading(self._state)
            self._cancel.set()
            return self._status

    def wait(self, timeout: float | None = None) -> bool:
        """Block until the state is no longer loading; False when the timeout ran out first."""
        return self._settled.wait(timeout)

    def _set_state(self, state: State, error: str | None) -> None:
        """Caller holds `_transition`."""
        self._state = state
        self._error = error
        self._status = StoreStatus(state, error)

    def _load(self, cancel: threading.Event) -> None:
        """Load in steps, checking `cancel` between them. A cancelled load publishes nothing."""
        assert self._source is not None

        def checkpoint() -> None:
            if cancel.is_set():
                raise _Cancelled

        def expect(count: int) -> None:
            # Only this thread ends the loading state, and only after the faces read, so the status is this load's.
            with self._transition:
                self._status = replace(self._status, expected_faces=count)

        # A reload begins while the caller that released the store still holds the lock.
        # Waiting for the lock here means the old matrix is freed before the new one is allocated.
        with self._lock:
            pass
        while not self._grouper.wait(GROUPING_JOIN_SECONDS):
            logger.warning(
                "a grouping run is still stopping after %s s; the reload keeps waiting", GROUPING_JOIN_SECONDS
            )
        try:
            store = self._load_store(checkpoint, expect)
            checkpoint()
            engine = CandidateEngine(store)
            with self._lock:
                checkpoint()
                self._grouper.reset()
                self._store, self._engine = store, engine
                self._outliers = OutlierEngine(store)
                self._derived_generation = -1
                self._index_faces(store)
                with self._transition:
                    self._publish(store)
                    self._settled.set()
        except _Cancelled:
            self._settle("cancelled", None)
        except Exception as error:  # any load failure is shown to the user as the error state
            self._settle("error", f"{type(error).__name__}: {error}"[:500])

    def _settle(self, state: State, error: str | None) -> None:
        """End a load in `state`. Settling in the same step keeps a restart's cleared event from being set late."""
        with self._transition:
            self._set_state(state, error)
            self._settled.set()

    def _load_store(self, checkpoint: Callable[[], None], expect: Callable[[int], None]) -> FaceStore:
        """Read the faces, then the assignments, and reconcile them: Immich keeps changing between the two reads.

        The store is built with every face loose and no people, then reconciled against the real assignments. Where
        the faces added since the faces read exceed the spare rows, the whole load runs again, a few times at most.
        """
        assert self._source is not None
        for _ in range(LOAD_ATTEMPTS):
            faces = self._source.load_faces(checkpoint, expect)
            checkpoint()
            store = FaceStore(faces, AssignmentSnapshot([], dict.fromkeys(faces.face_ids)))
            del faces
            assignments = self._source.load_assignments()
            checkpoint()
            if self._reconcile(store, assignments) is not None:
                # The provisional assignments are not a change a reader saw, so a fresh store starts at 0.
                store.assignment_generation = 0
                return store
            # The next read starts only after this matrix is freed, so two full matrices never coexist.
            del store
        raise RuntimeError(f"The face set kept changing during {LOAD_ATTEMPTS} loads")

    def _publish(self, store: FaceStore) -> None:
        """Publish the ready status with counts. Caller holds `_lock` and `_transition`."""
        self._state, self._error = "ready", None
        self._status = StoreStatus(
            state="ready",
            error=None,
            faces=len(store.face_ids),
            people=len(store.people),
            named_people=sum(1 for person in store.people if person.name is not None),
            unnamed_people=sum(1 for person in store.people if person.name is None and not person.is_hidden),
            loose_faces=int((store.face_person == LOOSE).sum()),
            dimension=store.dimension,
            assignment_generation=store.assignment_generation,
        )

    def _ready(self) -> tuple[FaceStore, CandidateEngine]:
        """The store and engine, or NotReady. Caller holds the lock."""
        if self._store is None or self._engine is None or self._state != "ready":
            raise NotReady(self._state, self._error)
        return self._store, self._engine

    def _index_faces(self, store: FaceStore) -> None:
        """Build the indexes derived from the face set: assets, per-asset face order, and the lock-free lookup.

        Caller holds the lock, or the store is not yet shared.
        """
        self._asset_index = {asset.id: row for row, asset in enumerate(store.assets)}
        self._asset_us = np.array(
            [np.datetime64(asset.local_datetime, "us") for asset in store.assets], dtype="datetime64[us]"
        ).astype(np.int64)
        self._asset_order = np.argsort(store.face_asset, kind="stable")
        self._asset_starts = np.searchsorted(
            store.face_asset[self._asset_order], np.arange(len(store.assets) + 1)
        ).astype(np.intp)
        self._derived_generation = -1
        self._lookup = _Lookup(
            store.face_index,
            store.face_ids,
            store.face_asset,
            store.boxes,
            store.image_sizes,
            store.assets,
            self._asset_index,
            store.asset_edits,
        )

    def _release(self) -> None:
        """Drop the store, the engine, and everything derived from them. Caller holds the lock."""
        self._store = self._engine = self._outliers = self._lookup = None
        self._grouper.reset()
        self._asset_index = {}
        self._asset_us = np.empty(0, dtype=np.int64)
        self._asset_order = np.empty(0, dtype=np.intp)
        self._asset_starts = np.empty(0, dtype=np.intp)
        self._name_order = np.empty(0, dtype=np.intp)
        self._faces_order = np.empty(0, dtype=np.intp)
        self._first_face = np.empty(0, dtype=np.intp)
        self._is_named = np.empty(0, dtype=np.bool_)
        self._is_hidden = np.empty(0, dtype=np.bool_)

    def _reread(self, store: FaceStore) -> bool:
        """Re-read the assignments and bring the face set up to date. Caller holds the lock.

        New faces are fetched by id and appended, vanished faces are swap-removed, and then the assignments are
        applied. Where the new faces exceed the spare rows, the store is released and a background reload starts,
        so two full matrices never coexist. The result is then True, and the caller must not use the store.
        """
        assert self._source is not None
        source = self._source
        assignments = source.load_assignments()
        changed = self._reconcile(store, assignments)
        if changed is None:
            self._release()
            with self._transition:
                self._begin_background_load()
            return True
        if changed:
            self._index_faces(store)
        elif self._lookup is not None and self._lookup.asset_edits is not store.asset_edits:
            self._lookup = replace(self._lookup, asset_edits=store.asset_edits)
        if store.assignment_generation != self._status.assignment_generation:
            self._grouper.reset()
            with self._transition:
                self._publish(store)
        return False

    def _reconcile(self, store: FaceStore, assignments: AssignmentSnapshot) -> bool | None:
        """Bring the store's face set in line with the assignments, then apply them.

        New faces are fetched by id and appended, and a face that vanished before it could be fetched is left out
        of the mapping. Vanished faces are swap-removed. The result says whether the face set changed, or is None,
        with the store untouched, where the new faces do not fit the spare rows.
        """
        assert self._source is not None
        new_ids = store.new_face_ids(assignments)
        # A store that holds no face has no embedding dimension to adopt new faces into, so it cannot take any.
        if new_ids and (len(new_ids) > store.spare_rows or not store.face_ids):
            return None
        gone = store.vanished_face_ids(assignments)
        if new_ids:
            store.add_faces(self._source.load_faces_by_id(new_ids))
            missing = {face_id for face_id in new_ids if face_id not in store.face_index}
            if missing:
                assignments = replace(
                    assignments, face_person={k: v for k, v in assignments.face_person.items() if k not in missing}
                )
        if gone:
            store.remove_faces(gone)
        store.apply_assignments(assignments)
        return bool(new_ids or gone)

    def refresh(self) -> StoreStatus:
        """Re-read the person assignments, which change whenever Immich merges people.

        After a failed or cancelled load there is nothing to re-read, so this restarts the background load instead.
        """
        if self._state in ("error", "cancelled"):
            self.start()
            return self._status
        with self._lock:
            store, _ = self._ready()
            self._reread(store)
            del store
            return self._status

    def merge_view(
        self, person_ids: Sequence[str], face_ids: Sequence[str], *, every_face_of: Collection[str] = ()
    ) -> MergeView:
        """Re-read assignments, then report the requested people and faces that still exist, as one step.

        The `face_ids` of each person named in `every_face_of` is read from the source and holds the faces the store
        leaves out. Every other person's `face_ids` is its store faces, which need no source read of their own.
        """
        with self._lock:
            store, _ = self._ready()
            if self._reread(store):
                del store
                raise NotReady(self._state, self._error)
            rows = {pid: store.person_index[pid] for pid in person_ids if pid in store.person_index}
            wanted = set(every_face_of)
            every = [pid for pid in rows if pid in wanted]
            faces_of: dict[str, Sequence[str]] = dict(
                _store_faces(store, {pid: row for pid, row in rows.items() if pid not in wanted})
            )
            if every:
                assert self._source is not None
                faces_of.update(self._source.load_person_faces(every))
            people: dict[str, MergePerson] = {}
            for pid, row in rows.items():
                record = store.people[row]
                people[pid] = MergePerson(
                    pid,
                    record.name,
                    record.is_hidden,
                    record.feature_face_id,
                    tuple(faces_of.get(pid, ())),
                    record.birth_date,
                    record.is_favorite,
                    record.color,
                    record.feature_face_asset_id,
                )
            faces: dict[str, MergeFace] = {}
            for face_id in face_ids:
                found = store.face_index.get(face_id)
                if found is None:
                    continue
                owner_row = int(store.face_person[found])
                owner = None if owner_row == LOOSE else store.people[owner_row].id
                faces[face_id] = MergeFace(face_id, store.assets[int(store.face_asset[found])].id, owner)
            return MergeView(store.assignment_generation, people, faces)

    def every_person(self) -> tuple[PersonRecord, ...]:
        """Re-read assignments, then every person's record, those with no face included, which `people` leaves out."""
        with self._lock:
            store, _ = self._ready()
            if self._reread(store):
                del store
                raise NotReady(self._state, self._error)
            return tuple(store.people)

    def export_view(self, person_ids: Collection[str], face_ids: Collection[str]) -> ExportView:
        """Re-read assignments, then list the named people and the given ones that exist, with all their store faces.

        Each of `face_ids` that the store holds is listed too, with its person, so every face's person is listed.
        """
        with self._lock:
            store, _ = self._ready()
            if self._reread(store):
                del store
                raise NotReady(self._state, self._error)
            named_faces = np.array(
                [store.face_index[each] for each in face_ids if each in store.face_index], dtype=np.intp
            )
            wanted = {row for row, person in enumerate(store.people) if person.name is not None}
            wanted.update(store.person_index[each] for each in person_ids if each in store.person_index)
            wanted.update(store.face_person[named_faces].tolist())
            wanted.discard(LOOSE)
            listed = np.isin(store.face_person, np.fromiter(wanted, dtype=np.int32, count=len(wanted)))
            listed[named_faces] = True
            faces = _export_faces(store, np.flatnonzero(listed))
            return ExportView(tuple(store.people[row] for row in sorted(wanted)), faces, tuple(store.asset_edits))

    def replay_view(self, asset_ids: Collection[str]) -> ReplayView:
        """Re-read assignments, then report the store faces on the given assets and each person holding one."""
        with self._lock:
            store, _ = self._ready()
            if self._reread(store):
                del store
                raise NotReady(self._state, self._error)
            assets = np.array(
                [self._asset_index[each] for each in asset_ids if each in self._asset_index], dtype=np.int32
            )
            rows = np.flatnonzero(np.isin(store.face_asset, assets))
            on = set(cast("list[int]", store.face_person[rows].tolist()))
            on.discard(LOOSE)
            people = {store.people[row].id: store.people[row] for row in sorted(on)}
            faces_of = _store_faces(store, {person_id: store.person_index[person_id] for person_id in people})
            return ReplayView(_export_faces(store, rows), people, dict(faces_of))

    def search(
        self, anchor_id: str, cap: float, holdings: Callable[[], Mapping[str, Collection[str]]] = dict
    ) -> Searched:
        """Re-read assignments and search, as one step, so the answer matches Immich as of this call.

        `holdings` answers the holding persons on record with the people each one's faces left. A leftover one is no
        candidate of those people, and its name counts for nobody.
        """
        with self._lock:
            store, engine = self._ready()
            if self._reread(store):
                del store, engine
                raise NotReady(self._state, self._error)
            try:
                recorded = cache(holdings)
                leftover = _leftover_rows(store, recorded)
                hidden = [row for row in leftover if anchor_id in recorded()[store.people[row].id]]
                result = engine.search(anchor_id, cap, hidden=hidden, unnamed=leftover)
                return Searched(result, store.assignment_generation)
            except KeyError as error:
                raise UnknownIdError(anchor_id) from error

    def _rank(self, person_id: str, recorded: Callable[[], Collection[str]]) -> tuple[FaceStore, Ranking]:
        """Re-read assignments, then rank the person's faces. Caller holds the lock."""
        store, _ = self._ready()
        if self._reread(store):
            del store
            raise NotReady(self._state, self._error)
        assert self._outliers is not None
        try:
            return store, self._outliers.rank(person_id, _leftover_rows(store, recorded))
        except KeyError as error:
            raise UnknownIdError(person_id) from error

    def outliers(
        self,
        person_id: str,
        order: Order,
        limit: int,
        confirmed: Collection[str],
        *,
        include_confirmed: bool,
        holdings: Callable[[], Collection[str]] = tuple,
    ) -> Outliers:
        """The person's faces by `order`, at most `limit`, leaving out those of `confirmed` unless asked for.

        A leftover holding person, by the ids `holdings` answers, is never the other person of a face.
        """
        with self._lock:
            store, ranking = self._rank(person_id, holdings)
            positions = cast("list[int]", ranking.positions(order).tolist())
            stored = set(confirmed)
            answered = {position for position in positions if store.face_ids[int(ranking.rows[position])] in stored}
            page = [each for each in positions if include_confirmed or each not in answered][:limit]
            return Outliers(
                person_id,
                store.assignment_generation,
                ranking.k,
                len(positions),
                len(answered),
                ranking.seconds,
                tuple(_outlier_face(store, ranking, each, each in answered) for each in page),
            )

    def shown_faces(
        self, person_id: str, face_ids: Sequence[str], holdings: Callable[[], Collection[str]] = tuple
    ) -> tuple[int, dict[str, OutlierFace]]:
        """The k and, by face id, what the ranking shows of each named face, all of which must be on the person."""
        with self._lock:
            store, _ = self._ready()
            if self._reread(store):
                del store
                raise NotReady(self._state, self._error)
            person_row = store.person_index.get(person_id)
            rows = [store.face_index.get(face_id) for face_id in face_ids]
            missing = [
                face_id
                for face_id, row in zip(face_ids, rows, strict=True)
                if person_row is None or row is None or store.face_person[row] != person_row
            ]
            if missing:
                raise NotOnPerson(missing)
            assert self._outliers is not None
            ranking = self._outliers.of_faces(person_id, np.array(rows, dtype=np.intp), _leftover_rows(store, holdings))
            position = {row: index for index, row in enumerate(cast("list[int]", ranking.rows.tolist()))}
            shown = {
                face_id: _outlier_face(store, ranking, position[cast("int", row)], False)
                for face_id, row in zip(face_ids, rows, strict=True)
            }
            return ranking.k, shown

    def closest_faces(
        self,
        anchor_id: str,
        person_ids: Sequence[str],
        face_ids: Sequence[str],
        holdings: Callable[[], Collection[str]] = tuple,
    ) -> dict[tuple[Literal["person", "face"], str], ClosestFaces]:
        """The closest faces of each given person and loose face to the anchor's, by kind and id.

        One the store cannot compare is left out. A leftover holding person, by the ids `holdings` answers, is never
        the other person.
        They are as of the last assignments read, which a search or a merge has just made.
        """
        with self._lock:
            store, engine = self._ready()
            matches = engine.match(anchor_id, person_ids, face_ids, unnamed=_leftover_rows(store, holdings))

            def face(face_id: str) -> FaceRow:
                return _face_row(store, face_id, store.face_index[face_id])

            return {
                key: ClosestFaces(
                    match.distance,
                    face(match.face_id),
                    face(match.anchor_face_id),
                    None
                    if match.other is None
                    else ClosestOther(match.other.person_id, match.other.distance, face(match.other.face_id)),
                )
                for key, match in matches.items()
            }

    def start_grouping(self, cap: float, method: Method) -> GroupingStatus:
        """Start grouping the unnamed, visible people, or report the run or cached result for this cap and generation.

        Assignments are re-read first, so the generation is Immich's as of this call.
        The run works on a copy of the faces and holds no lock while it computes.
        """
        with self._lock:
            store, _ = self._ready()
            if self._reread(store):
                raise NotReady(self._state, self._error)
            return self._grouper.start(cap, method, store.assignment_generation, lambda: self._grouping_input(store))

    def grouping_status(self) -> GroupingStatus:
        """The state of the grouping run. It never waits for the run or the lock."""
        return self._grouper.status()

    def stop_grouping(self) -> GroupingStatus:
        return self._grouper.stop()

    def grouping_result(self, cap: float, method: Method) -> GroupingResult | None:
        """The cached result for this cap and method at the current assignment generation, or None."""
        with self._lock:
            store, _ = self._ready()
            if self._reread(store):
                del store
                raise NotReady(self._state, self._error)
            return self._grouper.cached(cap, method, store.assignment_generation)

    def _grouping_input(self, store: FaceStore) -> GroupingInput:
        """Copy the faces of unnamed, visible people with the person tables a run reads. Caller holds the lock."""
        self._derive(store)
        counts = store.person_face_counts
        rows = np.flatnonzero(~self._is_named & ~self._is_hidden & (counts > 0))
        number = np.full(len(store.people), -1, dtype=np.intp)
        number[rows] = np.arange(rows.size, dtype=np.intp)
        owner = np.full(store.face_person.size, -1, dtype=np.intp)
        assigned = store.face_person != LOOSE
        owner[assigned] = number[store.face_person[assigned]]
        faces = np.flatnonzero(owner >= 0)
        representatives: list[FaceRef] = []
        for row in rows.tolist():
            face = self._thumbnail_row(store, row)
            box = store.boxes[face]
            representatives.append(
                FaceRef(
                    store.face_ids[face],
                    store.assets[int(store.face_asset[face])].id,
                    (int(box[0]), int(box[1]), int(box[2]), int(box[3])),
                )
            )
        return GroupingInput(
            generation=store.assignment_generation,
            embeddings=store.embeddings[faces],
            person_of_face=owner[faces],
            person_ids=tuple(store.people[row].id for row in rows.tolist()),
            face_counts=tuple(int(counts[row]) for row in rows.tolist()),
            created=tuple(_created_seconds(store.people[row]) for row in rows.tolist()),
            representatives=tuple(representatives),
            dimension=store.dimension,
        )

    def _derive(self, store: FaceStore) -> None:
        """Per-generation tables for listing people. Caller holds the lock."""
        if self._derived_generation == store.assignment_generation:
            return
        counts = store.person_face_counts
        people = store.people
        present = [row for row in range(len(people)) if counts[row] > 0]
        named = sorted((row for row in present if people[row].name is not None), key=lambda r: _name_key(people[r], r))
        unnamed = sorted(
            (row for row in present if people[row].name is None), key=lambda r: (-int(counts[r]), people[r].id)
        )
        self._name_order = np.array(named + unnamed, dtype=np.intp)
        # Face count descending, ties by the name order's own key so equal counts stay stable.
        self._faces_order = np.array(
            sorted(present, key=lambda r: (-int(counts[r]), _name_key(people[r], r))), dtype=np.intp
        )
        self._is_named = np.array([person.name is not None for person in people], dtype=np.bool_)
        self._is_hidden = np.array([person.is_hidden for person in people], dtype=np.bool_)
        first = np.full(len(people), -1, dtype=np.intp)
        assigned = np.flatnonzero(store.face_person != LOOSE)
        if assigned.size:
            rows, index = np.unique(store.face_person[assigned], return_index=True)
            first[rows] = assigned[index]
        self._first_face = first
        self._derived_generation = store.assignment_generation

    def _thumbnail_row(self, store: FaceStore, row: int) -> int:
        """The face row that stands for a person: its feature face if it is still the person's, else its first face.

        Caller holds the lock, after `_derive`. A person with no face gives -1.
        """
        person = store.people[row]
        feature = store.face_index.get(person.feature_face_id) if person.feature_face_id else None
        # A feature face that has since moved to another person is no thumbnail for this one.
        if feature is not None and store.face_person[feature] == row:
            return feature
        return int(self._first_face[row])

    def _person_row(self, store: FaceStore, row: int) -> PersonRow:
        person = store.people[row]
        thumbnail = self._thumbnail_row(store, row)
        return PersonRow(
            person.id,
            person.name,
            person.is_hidden,
            int(store.person_face_counts[row]),
            store.face_ids[thumbnail] if thumbnail >= 0 else None,
        )

    def people(
        self,
        query: str = "",
        limit: int = 50,
        *,
        offset: int = 0,
        named: NamedFilter = "all",
        hidden: bool = True,
        min_faces: int = 1,
        sort: PeopleSort = "name",
        without_holdings: Callable[[], Collection[str]] | None = None,
    ) -> PeoplePage:
        """People with at least one face, filtered, in one order, as a page of `limit` from `offset`.

        The `name` order puts named people first by name, then unnamed by face count. The `faces` order is face
        count descending. `total` counts the whole filtered set, not the page. With `without_holdings`, the leftover
        holding persons among the ids it answers are left out.
        """
        with self._lock:
            store, _ = self._ready()
            self._derive(store)
            rows = self._name_order if sort == "name" else self._faces_order
            keep = store.person_face_counts[rows] >= min_faces
            if named != "all":
                keep &= self._is_named[rows] == (named == "named")
            if not hidden:
                keep &= ~self._is_hidden[rows]
            rows = rows[keep]
            needle = query.strip().casefold()
            if needle:
                rows = np.array(
                    [
                        row
                        for row in cast("list[int]", rows.tolist())
                        if store.people[row].id.startswith(needle)
                        or needle in (store.people[row].name or "").casefold()
                    ],
                    dtype=np.intp,
                )
            if without_holdings is not None:
                rows = rows[~np.isin(rows, _leftover_rows(store, without_holdings))]
            page = cast("list[int]", rows[offset : offset + limit].tolist())
            return PeoplePage(int(rows.size), tuple(self._person_row(store, row) for row in page))

    def person(self, person_id: str) -> PersonRow:
        with self._lock:
            store, _ = self._ready()
            self._derive(store)
            row = store.person_index.get(person_id)
            if row is None:
                raise UnknownIdError(person_id)
            return self._person_row(store, row)

    def person_faces(self, person_id: str, near: datetime | None = None, limit: int = 100) -> PersonFaces:
        """A person's faces by date ascending, or by distance in time from `near` when given."""
        with self._lock:
            store, _ = self._ready()
            person_row = store.person_index.get(person_id)
            if person_row is None:
                raise UnknownIdError(person_id)
            rows = np.flatnonzero(store.face_person == person_row)
            times = self._asset_us[store.face_asset[rows]]
            if near is not None:
                anchor = int((np.datetime64(near.replace(tzinfo=None), "us") - np.datetime64(0, "us")) // MICROSECOND)
                keys = np.abs(times - anchor)
            else:
                keys = times
            order = np.lexsort((rows, keys))
            page = rows[order][:limit]
            return PersonFaces(
                person_id,
                int(rows.size),
                tuple(_face_row(store, store.face_ids[int(row)], int(row)) for row in page),
            )

    def asset_faces(self, asset_id: str) -> AssetFaces:
        """Every face on an asset with its person, including loose faces, and the asset's edits."""
        with self._lock:
            store, _ = self._ready()
            asset_row = self._asset_index.get(asset_id)
            if asset_row is None:
                raise UnknownIdError(asset_id)
            rows = self._asset_order[self._asset_starts[asset_row] : self._asset_starts[asset_row + 1]]
            faces: list[AssetFace] = []
            for row in cast("list[int]", rows.tolist()):
                person_row = int(store.face_person[row])
                person: PersonRecord | None = store.people[person_row] if person_row != LOOSE else None
                faces.append(
                    AssetFace(
                        id=store.face_ids[row],
                        box=_box(store, row),
                        image_width=int(store.image_sizes[row][0]),
                        image_height=int(store.image_sizes[row][1]),
                        person_id=person.id if person else None,
                        name=person.name if person else None,
                        is_hidden=person.is_hidden if person else False,
                    )
                )
            return AssetFaces(
                asset_id,
                store.assets[asset_row].local_datetime,
                tuple(faces),
                store.asset_edits.get(asset_id),
            )

    def _lookup_or_raise(self) -> _Lookup:
        lookup = self._lookup
        if lookup is None or self._state != "ready":
            raise NotReady(self._state, self._error)
        return lookup

    def face(self, face_id: str) -> FaceRow:
        """One face's asset, box, image size, and its asset's edits.

        It reads an immutable snapshot, so it never waits for a search. They are as of the last assignments read.
        """
        return self._lookup_or_raise().face(face_id)

    def has_asset(self, asset_id: str) -> bool:
        """Whether the store holds the asset. Like `face`, it never takes the lock."""
        return asset_id in self._lookup_or_raise().asset_index


def _created_seconds(person: PersonRecord) -> float:
    return math.inf if person.created_at is None else person.created_at.timestamp()


def _name_key(person: PersonRecord, row: int) -> tuple[str, str, int]:
    return ((person.name or "").casefold(), person.id, row)


class _FaceRows(Protocol):
    """The per-row face arrays the store and the lock-free lookup hold."""

    @property
    def face_asset(self) -> NDArray[np.int32]: ...
    @property
    def boxes(self) -> NDArray[np.int32]: ...
    @property
    def image_sizes(self) -> NDArray[np.int32]: ...
    @property
    def assets(self) -> list[AssetRecord]: ...
    @property
    def asset_edits(self) -> Mapping[str, AssetEdit]: ...


def _leftover_rows(store: FaceStore, recorded: Callable[[], Collection[str]]) -> list[int]:
    """The person rows of the leftover holding persons, by the ids that `recorded` answers."""
    return [store.person_index[each] for each in leftover_holding(store.people, recorded)]


def _face_row(rows: _FaceRows, face_id: str, row: int) -> FaceRow:
    """The one place a `FaceRow` is built, so every reader of a face sees the same fields."""
    asset = rows.assets[int(rows.face_asset[row])]
    box = rows.boxes[row]
    return FaceRow(
        id=face_id,
        asset_id=asset.id,
        box=(int(box[0]), int(box[1]), int(box[2]), int(box[3])),
        image_width=int(rows.image_sizes[row][0]),
        image_height=int(rows.image_sizes[row][1]),
        photo_date=asset.local_datetime,
        edit=rows.asset_edits.get(asset.id),
    )


def _export_faces(store: FaceStore, rows: NDArray[np.intp]) -> list[ExportFace]:
    """The faces at the store rows, read from the arrays in one pass."""
    faces: list[ExportFace] = []
    for row, asset_row, person_row, box, size in zip(
        cast("list[int]", rows.tolist()),
        cast("list[int]", store.face_asset[rows].tolist()),
        cast("list[int]", store.face_person[rows].tolist()),
        cast("list[list[int]]", store.boxes[rows].tolist()),
        cast("list[list[int]]", store.image_sizes[rows].tolist()),
        strict=True,
    ):
        asset_id = store.assets[asset_row].id
        person_id = None if person_row == LOOSE else store.people[person_row].id
        edit = store.asset_edits.get(asset_id)
        faces.append(ExportFace(store.face_ids[row], asset_id, person_id, box, size[0], size[1], edit))
    return faces


def _outlier_face(store: FaceStore, ranking: Ranking, position: int, confirmed: bool) -> OutlierFace:
    """One position of a ranking, as ids and records. Caller holds the lock the ranking was made under."""

    def face(row: int) -> FaceRow:
        return _face_row(store, store.face_ids[row], row)

    own = float(ranking.own[position])
    closest = int(ranking.closest_own[position])
    row = int(ranking.other[position])
    other: OtherFace | None = None
    if row >= 0:
        person = store.people[int(store.face_person[row])]
        typical = float(ranking.other_typical[position])
        other = OtherFace(
            person.id,
            cast("str", person.name),
            person.is_hidden,
            face(row),
            float(ranking.other_distance[position]),
            None if math.isnan(typical) else typical,
        )
    return OutlierFace(
        face(int(ranking.rows[position])),
        None if math.isnan(own) else own,
        face(closest) if closest >= 0 else None,
        other,
        confirmed,
    )


def _box(store: FaceStore, row: int) -> tuple[int, int, int, int]:
    box = store.boxes[row]
    return int(box[0]), int(box[1]), int(box[2]), int(box[3])


def _store_faces(store: FaceStore, rows: Mapping[str, int]) -> dict[str, list[str]]:
    """The store faces of each person, by person id, from the person rows given."""
    faces_of: dict[str, list[str]] = {pid: [] for pid in rows}
    if rows:
        ids = {row: pid for pid, row in rows.items()}
        owned = np.flatnonzero(np.isin(store.face_person, np.fromiter(rows.values(), dtype=np.int32)))
        for face_row, person_row in zip(owned.tolist(), store.face_person[owned].tolist(), strict=True):
            faces_of[ids[person_row]].append(store.face_ids[face_row])
    return faces_of
