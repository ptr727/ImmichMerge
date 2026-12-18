"""In-memory face embeddings and the face to person mapping.

Embeddings never change for a face id, while the person assignments change after every merge. The store therefore
keeps the two apart: `FaceSnapshot` loads once, and `AssignmentSnapshot` is replaced as often as needed.
The face set itself changes slowly: a new face is appended into spare matrix rows and a vanished face is swap-removed.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

import numpy as np
from numpy.typing import NDArray

from immich_people_merge.fingerprint import edits_fingerprint

FloatMatrix = NDArray[np.float32]
IntMatrix = NDArray[np.int32]

LOOSE = -1
# Floats per normalization chunk, 16 MB as float32.
NORMALIZE_CELLS = 4 * 1024 * 1024
# Rows between two checkpoint calls while a source loads faces.
CHECKPOINT_ROWS = 4096
EDITS_KEY_LENGTH = 16
"""Hex digits of an edit list's fingerprint that name it in a URL and a cache key."""


class CapacityExhausted(Exception):  # noqa: N818 - names the condition the workbench answers with a reload
    """More new faces than the matrix has spare rows."""

    def __init__(self, needed: int, spare: int) -> None:
        super().__init__(f"{needed} new faces do not fit in {spare} spare rows")
        self.needed = needed
        self.spare = spare


@dataclass(frozen=True)
class PersonRecord:
    """One person row. An empty name is stored as None, which is how Immich treats it."""

    id: str
    name: str | None
    is_hidden: bool
    feature_face_id: str | None = None


@dataclass(frozen=True)
class AssetRecord:
    """One photo, reduced to what the engine reports."""

    id: str
    local_datetime: datetime


@dataclass(frozen=True)
class CropRect:
    """A crop edit's rectangle, in pixels of the original image after its EXIF orientation."""

    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True)
class EditStep:
    """One rotate or mirror edit. A rotate has an `angle` clockwise and a mirror has an `axis`.

    A `horizontal` mirror flips left to right and a `vertical` one flips top to bottom.
    """

    action: Literal["rotate", "mirror"]
    angle: int = 0
    axis: Literal["horizontal", "vertical"] = "horizontal"

    @property
    def parameters(self) -> dict[str, Any]:
        """The edit's parameters as Immich stores them."""
        return {"angle": self.angle} if self.action == "rotate" else {"axis": self.axis}


@dataclass(frozen=True)
class AssetEdit:
    """An asset's Immich edit list: the crop, then each rotate and mirror in sequence order.

    `width` and `height` are the asset's size after the edits.
    `original_width` and `original_height` are the original image's size after its EXIF orientation, which is what a
    crop is measured in.
    A size Immich has not recorded is 0.
    """

    crop: CropRect | None = None
    steps: tuple[EditStep, ...] = ()
    width: int = 0
    height: int = 0
    original_width: int = 0
    original_height: int = 0

    @classmethod
    def rotated(cls, angle: int, width: int, height: int) -> AssetEdit:
        """An edit list holding one rotate, given the asset's size after it; the original size follows from it."""
        swapped = angle in (90, 270)
        return cls(
            None,
            (EditStep("rotate", angle=angle),),
            width,
            height,
            height if swapped else width,
            width if swapped else height,
        )

    @property
    def actions(self) -> list[dict[str, Any]]:
        """The edit list as Immich's action and parameters documents, in order."""
        crop = (
            []
            if self.crop is None
            else [
                {
                    "action": "crop",
                    "parameters": {
                        "x": self.crop.x,
                        "y": self.crop.y,
                        "width": self.crop.width,
                        "height": self.crop.height,
                    },
                }
            ]
        )
        return crop + [{"action": step.action, "parameters": step.parameters} for step in self.steps]

    @property
    def key(self) -> str:
        """A short fingerprint of the edit list, which changes with any crop, rotate, or mirror edit."""
        return edits_fingerprint(self.actions)[:EDITS_KEY_LENGTH]


@dataclass(frozen=True)
class FaceSnapshot:
    """Everything about faces that does not change when people are merged.

    `face_asset` holds a row into `assets`. `boxes` is x1, y1, x2, y2 and `image_sizes` is width, height.
    `embeddings` may hold more rows than `face_ids`. The rows beyond are spare capacity that the store adopts as is.
    """

    face_ids: Sequence[str]
    embeddings: FloatMatrix
    face_asset: IntMatrix
    boxes: IntMatrix
    image_sizes: IntMatrix
    assets: Sequence[AssetRecord]


@dataclass(frozen=True)
class AssignmentSnapshot:
    """The person table and each face's person, for every face that is present, and the edited assets.

    A face mapped to None is loose. A store face absent from the mapping has vanished, and a mapped face the store
    does not hold is new. `asset_edits` holds every asset that carries a crop, rotate, or mirror edit, by asset id.
    It is read with the assignments because an edit made in Immich changes how a face is cropped, not which faces exist.

    `edit_fingerprints` holds the fingerprint of the whole edit list of each asset the Orientation tab's journal holds
    a landed change for. `immich_version` is the server version read beside them, None where the read failed. Both
    stay empty while the journal holds no landed change (docs/DESIGN.md section 5, Database Reads).
    `manual_faces` holds the faces drawn by hand in Immich, which it stores before the asset's edits.
    """

    people: Sequence[PersonRecord]
    face_person: Mapping[str, str | None]
    asset_edits: Mapping[str, AssetEdit] = field(default_factory=lambda: {})
    edit_fingerprints: Mapping[str, str] = field(default_factory=lambda: {})
    immich_version: str | None = None
    manual_faces: frozenset[str] = frozenset()


class FaceSource(Protocol):
    """Where a store gets its data: Postgres in production, in-memory snapshots in tests."""

    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        """Load every face. `checkpoint` is called every few thousand rows and raises to stop the load.

        `expect`, where given, is called before the rows are read with the number of faces the load is about to read.
        """
        ...

    def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
        """Load only the named faces, as the store appends them. A face that has vanished is left out."""
        ...

    def load_person_faces(self, person_ids: Sequence[str]) -> Mapping[str, Sequence[str]]:
        """Every face id of each named person, by person, including the faces the store leaves out.

        Those include hidden faces and faces with no embedding, such as an EXIF face. They also include faces on an
        asset off the timeline, such as an archived, trashed, or locked one. A merge journals them all, since a face
        missing from the journal cannot be added after the merge.
        """
        ...

    def load_assignments(self) -> AssignmentSnapshot: ...


@dataclass(frozen=True)
class AssignmentPrefetch:
    """What an assignments read needs from outside Postgres: the owner, the journaled assets, and their Immich version.

    `owner` is the library owner the source resolved, None from a source that does not name one.
    `immich_version` is None where no asset is journaled, and where the version could not be read.
    `sequence` numbers the journal reads in the order they happened, so a later one holds the newer journal.
    A source that does not number them leaves it 0.
    """

    journaled: Sequence[str]
    immich_version: str | None
    sequence: int = 0
    owner: str | None = None


@runtime_checkable
class PrefetchingSource(FaceSource, Protocol):
    """A source whose assignments read needs a lookup that must not run under the workbench lock.

    The caller runs `prefetch_assignments` first, outside any lock, and hands its answer to `load_assignments`.
    """

    def prefetch_assignments(self) -> AssignmentPrefetch: ...

    def load_assignments(self, prefetched: AssignmentPrefetch | None = None) -> AssignmentSnapshot: ...


class FixtureSource:
    """A `FaceSource` over snapshots held in memory. Replace `assignments` to simulate a merge.

    `faces` holds every face a store could load. A load returns the faces the current assignments list, in a copy
    that the store may normalize in place. The copy is followed by `spare_rows` rows of spare capacity.
    `outside_store` maps each face the store never loads, such as a hidden one, to its person.
    """

    def __init__(
        self,
        faces: FaceSnapshot,
        assignments: AssignmentSnapshot,
        spare_rows: int = 0,
        outside_store: Mapping[str, str] | None = None,
    ) -> None:
        self.faces = faces
        self.assignments = assignments
        self.spare_rows = spare_rows
        self.outside_store: Mapping[str, str] = outside_store or {}

    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        checkpoint()
        wanted = list(self.assignments.face_person)
        if expect is not None:
            expect(len(wanted))
        return self._select(wanted, self.spare_rows)

    def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
        return self._select(list(face_ids), 0)

    def load_person_faces(self, person_ids: Sequence[str]) -> dict[str, list[str]]:
        return faces_by_person(person_ids, [self.assignments.face_person, self.outside_store])

    def load_assignments(self) -> AssignmentSnapshot:
        return self.assignments

    def _select(self, wanted: Sequence[str], spare: int) -> FaceSnapshot:
        position = {face_id: row for row, face_id in enumerate(self.faces.face_ids)}
        keep = sorted(position[face_id] for face_id in wanted if face_id in position)
        faces = self.faces
        embeddings = np.zeros((len(keep) + spare, faces.embeddings.shape[1]), dtype=np.float32)
        embeddings[: len(keep)] = faces.embeddings[keep]
        face_asset = np.asarray(faces.face_asset, dtype=np.int32)[keep]
        if len(keep) == len(faces.face_ids):
            assets = list(faces.assets)
        else:
            used, inverse = np.unique(face_asset, return_inverse=True)
            face_asset = inverse.astype(np.int32)
            assets = [faces.assets[int(row)] for row in used]
        return FaceSnapshot(
            face_ids=[faces.face_ids[row] for row in keep],
            embeddings=embeddings,
            face_asset=np.asarray(face_asset, dtype=np.int32),
            boxes=np.asarray(faces.boxes, dtype=np.int32)[keep],
            image_sizes=np.asarray(faces.image_sizes, dtype=np.int32)[keep],
            assets=assets,
        )


def faces_by_person(person_ids: Sequence[str], owners: Sequence[Mapping[str, str | None]]) -> dict[str, list[str]]:
    """Group the faces of the named people by person, from face-to-person maps read in order."""
    faces: dict[str, list[str]] = {person_id: [] for person_id in person_ids}
    for owner_of in owners:
        for face_id, person_id in owner_of.items():
            if person_id in faces:
                faces[person_id].append(face_id)
    return faces


def _normalize(rows: FloatMatrix) -> None:
    """Scale every row to unit length in place, in chunks so the temporaries stay small."""
    chunk = max(1, NORMALIZE_CELLS // max(1, rows.shape[1]))
    for start in range(0, rows.shape[0], chunk):
        block = rows[start : start + chunk]
        block /= np.linalg.norm(block, axis=1, keepdims=True)


class FaceStore:
    """Unit-length embeddings plus per-face asset, person, box, and image size, indexed by row.

    The embeddings live in one buffer that may be larger than the face set. `embeddings` is the view over the used
    rows, and the rows after them are spare capacity for new faces.
    """

    people: list[PersonRecord]
    person_index: dict[str, int]
    face_person: IntMatrix
    person_face_counts: NDArray[np.intp]
    asset_edits: Mapping[str, AssetEdit]
    edit_fingerprints: Mapping[str, str]
    immich_version: str | None
    manual_faces: frozenset[str]

    def __init__(self, faces: FaceSnapshot, assignments: AssignmentSnapshot) -> None:
        buffer = faces.embeddings
        # A float32, C-contiguous, writable matrix is adopted as it is.
        # Anything else is converted into a copy.
        if not (buffer.dtype == np.float32 and buffer.flags.c_contiguous and buffer.flags.writeable):
            buffer = np.array(buffer, dtype=np.float32)
        if buffer.ndim != 2:
            raise ValueError(f"embeddings must be a matrix, got {buffer.ndim} dimensions")
        count = len(faces.face_ids)
        if buffer.shape[0] < count:
            raise ValueError(f"{count} faces but only {buffer.shape[0]} embedding rows")
        _normalize(buffer[:count])
        self._buffer: FloatMatrix = buffer
        self.embeddings: FloatMatrix = buffer[:count]
        self.face_ids: list[str] = list(faces.face_ids)
        self.face_index: dict[str, int] = {face_id: row for row, face_id in enumerate(self.face_ids)}
        self.face_asset: IntMatrix = np.array(faces.face_asset, dtype=np.int32)
        self.boxes: IntMatrix = np.array(faces.boxes, dtype=np.int32)
        self.image_sizes: IntMatrix = np.array(faces.image_sizes, dtype=np.int32)
        self.assets: list[AssetRecord] = list(faces.assets)
        self.assignment_generation = 0
        self._set_assignments(assignments)

    @classmethod
    def from_source(cls, source: FaceSource, checkpoint: Callable[[], None] = lambda: None) -> FaceStore:
        return cls(source.load_faces(checkpoint), source.load_assignments())

    @property
    def dimension(self) -> int:
        return int(self.embeddings.shape[1])

    @property
    def spare_rows(self) -> int:
        """How many new faces fit without a reload."""
        return int(self._buffer.shape[0]) - len(self.face_ids)

    def new_face_ids(self, assignments: AssignmentSnapshot) -> list[str]:
        """The faces the assignments list that the store does not hold, in the mapping's order."""
        return [face_id for face_id in assignments.face_person if face_id not in self.face_index]

    def vanished_face_ids(self, assignments: AssignmentSnapshot) -> list[str]:
        """The store's faces that the assignments no longer list, in row order."""
        present = assignments.face_person
        return [face_id for face_id in self.face_ids if face_id not in present]

    def add_faces(self, faces: FaceSnapshot) -> None:
        """Append faces into the spare rows, their assets deduplicated by asset id. The generation moves.

        Raises CapacityExhausted without changing anything when the spare rows are too few.
        """
        added = len(faces.face_ids)
        if added == 0:
            return
        if added > self.spare_rows:
            raise CapacityExhausted(added, self.spare_rows)
        if faces.embeddings.ndim != 2 or faces.embeddings.shape[1] != self.dimension:
            raise ValueError(f"new embeddings must have {self.dimension} dimensions")
        asset_row = {asset.id: row for row, asset in enumerate(self.assets)}
        assets = list(self.assets)
        remap = np.empty(len(faces.assets), dtype=np.int32)
        for row, asset in enumerate(faces.assets):
            known = asset_row.get(asset.id)
            if known is None:
                known = asset_row[asset.id] = len(assets)
                assets.append(asset)
            remap[row] = known
        used = len(self.face_ids)
        target = self._buffer[used : used + added]
        target[:] = faces.embeddings[:added]
        _normalize(target)
        face_ids = self.face_ids + list(faces.face_ids)
        # Replacing each per-row object instead of growing it keeps a reader of the old ones consistent.
        self.face_index = {**self.face_index, **{face_id: used + row for row, face_id in enumerate(faces.face_ids)}}
        self.face_ids = face_ids
        self.face_asset = np.concatenate([self.face_asset, remap[np.asarray(faces.face_asset, dtype=np.int64)]])
        self.boxes = np.concatenate([self.boxes, np.asarray(faces.boxes, dtype=np.int32)])
        self.image_sizes = np.concatenate([self.image_sizes, np.asarray(faces.image_sizes, dtype=np.int32)])
        self.assets = assets
        self.face_person = np.concatenate([self.face_person, np.full(added, LOOSE, dtype=np.int32)])
        self.embeddings = self._buffer[: used + added]
        self._count_people()
        self.assignment_generation += 1

    def remove_faces(self, face_ids: Sequence[str]) -> None:
        """Drop faces by swap-remove: the last used row moves into each gap, across every per-row array.

        An asset left with no faces stays in the asset list. The generation moves.
        """
        if not face_ids:
            return
        ids = list(self.face_ids)
        index = dict(self.face_index)
        face_asset, boxes = self.face_asset.copy(), self.boxes.copy()
        image_sizes, face_person = self.image_sizes.copy(), self.face_person.copy()
        last = len(ids) - 1
        for face_id in face_ids:
            row = index.pop(face_id)
            if row != last:
                moved = ids[last]
                ids[row] = moved
                index[moved] = row
                self._buffer[row] = self._buffer[last]
                face_asset[row], boxes[row] = face_asset[last], boxes[last]
                image_sizes[row], face_person[row] = image_sizes[last], face_person[last]
            ids.pop()
            last -= 1
        count = last + 1
        self.face_ids, self.face_index = ids, index
        self.face_asset, self.boxes = face_asset[:count], boxes[:count]
        self.image_sizes, self.face_person = image_sizes[:count], face_person[:count]
        self.embeddings = self._buffer[:count]
        self._count_people()
        self.assignment_generation += 1

    def apply_assignments(self, assignments: AssignmentSnapshot) -> None:
        """Replace the person table and face mapping. The generation moves only when either one differs.

        The mapping must list exactly the faces the store holds, so a face-set change is applied first.
        """
        before = (self.people, self.face_person)
        self._set_assignments(assignments)
        if self.people != before[0] or not np.array_equal(self.face_person, before[1]):
            self.assignment_generation += 1

    def _set_assignments(self, assignments: AssignmentSnapshot) -> None:
        people = list(assignments.people)
        person_index = {person.id: row for row, person in enumerate(people)}
        face_person = np.full(len(self.face_ids), LOOSE, dtype=np.int32)
        for face_id, person_id in assignments.face_person.items():
            row = self.face_index[face_id]
            if person_id is not None:
                face_person[row] = person_index[person_id]
        if len(assignments.face_person) != len(self.face_ids):
            raise ValueError("the assignments omit faces the store holds")
        self.people = [
            PersonRecord(person.id, person.name or None, person.is_hidden, person.feature_face_id) for person in people
        ]
        self.asset_edits = dict(assignments.asset_edits)
        self.edit_fingerprints = dict(assignments.edit_fingerprints)
        self.immich_version = assignments.immich_version
        self.manual_faces = assignments.manual_faces
        self.person_index = person_index
        self.face_person = face_person
        self._count_people()

    def _count_people(self) -> None:
        assigned = self.face_person[self.face_person != LOOSE]
        self.person_face_counts = np.bincount(assigned, minlength=len(self.people))
