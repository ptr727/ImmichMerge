"""The Orientation tab's suspect queue and its four sources (docs/DESIGN.md section 14, Suspects).

The queue lives in `state.db`, and every source admits only images an owner-scoped database read confirms.
A suspect's `fixed` and `partner fixed` statuses are read from the asset's live edits and the edit change journal.
The apply and undo runs (section 14, Apply) are run kinds of `merge`'s run machinery.
They journal each change in `asset_edit_changes` before they send it, and readiness follows each asset's current change.
The fixed list and the face detection request (section 14, Then Faces) follow a fix once it is ready.
The request holds the run slot while it sends, and journals each chunk in `immich_job_requests` before it is sent.
"""

import csv
import hashlib
import io
import json
import math
import sqlite3
import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar, Literal, Protocol, cast

import numpy as np
import psycopg
from numpy.typing import NDArray
from PIL import Image

from immich_people_merge import state
from immich_people_merge.face_settings import queue_rows
from immich_people_merge.face_store import AssetEdit
from immich_people_merge.fingerprint import edit_actions, edits_fingerprint
from immich_people_merge.immich_client import ImageBytes, ImmichError, check_uuid, has_permission
from immich_people_merge.immich_schema import (
    ASSET_EDITS_SQL,
    ASSET_FACE_COUNTS_SQL,
    ASSET_FACES_SQL,
    DUPLICATE_IMAGES_SQL,
    ORIENTATION_ASSETS_SQL,
    connect_read_only,
)
from immich_people_merge.media import CLOCKWISE, plan_crop
from immich_people_merge.merge import EARLIER_FAILURE, Mode, Run, RunKind, RunManager, RunRefused
from immich_people_merge.postgres_source import OwnerLookupError
from immich_people_merge.state import EditChange, NewChange, Proposal, Suspect
from immich_people_merge.tested_versions import parse_version, write_refusal

Source = Literal["duplicates", "import", "search", "flag"]
Status = Literal["pending", "dismissed", "fixed", "partner fixed"]
FaceFilter = Literal["any", "at-most-one", "none"]

SOURCES: tuple[Source, ...] = ("duplicates", "import", "search", "flag")
STATUSES: tuple[Status, ...] = ("pending", "dismissed", "fixed", "partner fixed")
TURNS = (90, 180, 270)
IMPORT_HEADER = ["asset_id", "turn", "confidence"]
IMPORT_MAX_ROWS = 100_000
COMPARE_EDGE = 32
NOT_ADMITTED = (
    "not an image the Orientation tab can turn: it must be the key owner's image, on the timeline, not trashed, "
    "with recorded dimensions, and not a live photo, a GIF, or an SVG"
)

Edits = list[dict[str, Any]]

APPLY_KIND = "apply"
UNDO_KIND = "undo"
# Readiness compares Immich's edited preview, the size the grid shows and the asset proxy relays by default.
# The baseline and every later check fetch that one size, so no check compares two sizes.
READINESS_SIZE = "preview"
# A change whose new edited preview is not seen in this time is taken as ready, recorded as expired.
REDRAW_WAIT = timedelta(hours=24)
# How long after a change turns ready the asset proxy still asks the browser to revalidate, its own cache lifetime.
# So a preview served while an early signal set `ready_at` is not kept past the real redraw.
REVALIDATE_AFTER_READY = timedelta(days=1)
# How often a running apply or undo saves its results to its journal row, which every save rewrites whole.
RESULTS_SAVE_SECONDS = 2.0
# Where the admin key cannot read queues, how long a detection request holds an asset as `detection pending`.
DETECTION_FALLBACK = timedelta(hours=1)
EDIT_PERMISSIONS = ("asset.edit.get", "asset.edit.create", "asset.edit.delete")
DETECTION_PERMISSION = "job.create"
DETECTION_KIND = "detection"
DETECTION_WORK = "face detection request"
DETECTION_CHUNK = 100
REFUSALS_NAMED = 20
EDITED_SPACE_VERSION = (4, 0, 0)
# Why step 1 refuses an asset, why steps 2 to 4 skip it, and why a stopped run never reached it.
PENDING_REDRAW = "pending redraw"
NOT_A_SUSPECT = "not a suspect"
NO_FIX = "no fix"
EDITED_SPACE_FACES = "edited-space faces"
PARTNER_FIXED = "partner fixed"
DETECTION_PENDING = "detection pending"
CHANGED = "changed"
READ_FAILED = "read failed"
NOT_ATTEMPTED = "not attempted"
NOT_A_FIX = "not a fix"
REDRAW_EXPIRED = "redraw expired"


@dataclass(frozen=True)
class AssetFace:
    """One face on an asset that is not deleted, with the size of the image its box was detected on.

    `named` says whether it sits on a person with a name.
    """

    face_id: str
    width: int
    height: int
    named: bool = False


@dataclass(frozen=True)
class DuplicateImage:
    """One image in an Immich duplicate group, with its recorded size after orientation and edits."""

    asset_id: str
    width: int
    height: int
    duplicate_id: str


class SuspectSession(Protocol):
    """The owner-scoped reads of one database session."""

    def admitted(self, asset_ids: Sequence[str]) -> dict[str, tuple[int, int]]:
        """The images among the ids a source may queue, each with its width and height."""
        ...

    def duplicate_images(self) -> list[DuplicateImage]:
        """Every image a source may queue that sits in a duplicate group, by group."""
        ...

    def edits(self, asset_ids: Sequence[str]) -> dict[str, Edits]:
        """Each asset's edits that has any, as action and parameters, in Immich's sequence order."""
        ...

    def face_counts(self, asset_ids: Sequence[str]) -> dict[str, int]:
        """How many faces that are not deleted each asset holds."""
        ...

    def faces(self, asset_ids: Sequence[str]) -> dict[str, list[AssetFace]]:
        """The faces that are not deleted of each asset that has any, with their stored image sizes."""
        ...


class SuspectReads(Protocol):
    """Opens a session of owner-scoped reads; a failure to read raises `ReadFailedError`."""

    def open(self) -> AbstractContextManager[SuspectSession]:
        """Open one session, whose reads all see one snapshot."""
        ...


class ReadFailedError(Exception):
    """Immich's database, or the key's owner, could not be read."""


class OrientationClient(Protocol):
    """The Immich calls the sources make."""

    def smart_search(self, query: str, size: int, search_filter: dict[str, Any] | None = None) -> list[str]:
        """The ids a smart search ranks first."""
        ...

    def asset_image(self, asset_id: str, size: str, edited: bool = False) -> ImageBytes:
        """Fetch an asset image, the edited one when `edited`."""
        ...

    def asset_edits(self, asset_id: str) -> list[dict[str, Any]]:
        """An asset's edits, each with its id, action, and parameters, in Immich's sequence order."""
        ...

    def replace_asset_edits(self, asset_id: str, edits: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Replace an asset's whole edit list, which must not be empty."""
        ...

    def delete_asset_edits(self, asset_id: str) -> None:
        """Remove every edit of an asset."""
        ...

    def refresh_faces(self, asset_ids: list[str]) -> None:
        """Queue face detection again for each asset."""
        ...

    def close(self) -> None:
        """Release resources."""
        ...


class SuspectError(Exception):
    """A request the queue refuses, with the HTTP status that says why."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class _PostgresSession:
    def __init__(self, conn: psycopg.Connection, owner: str) -> None:
        self._conn = conn
        self._owner = owner

    def admitted(self, asset_ids: Sequence[str]) -> dict[str, tuple[int, int]]:
        rows = self._conn.execute(ORIENTATION_ASSETS_SQL, (self._owner, list(asset_ids))).fetchall()
        return {str(row[0]): (int(row[1]), int(row[2])) for row in rows}

    def duplicate_images(self) -> list[DuplicateImage]:
        rows = self._conn.execute(DUPLICATE_IMAGES_SQL, (self._owner,)).fetchall()
        return [DuplicateImage(str(row[0]), int(row[1]), int(row[2]), str(row[3])) for row in rows]

    def edits(self, asset_ids: Sequence[str]) -> dict[str, Edits]:
        found: dict[str, Edits] = {}
        for asset_id, action, parameters in self._conn.execute(
            ASSET_EDITS_SQL, (self._owner, list(asset_ids))
        ).fetchall():
            found.setdefault(str(asset_id), []).append({"action": str(action), "parameters": parameters})
        return found

    def face_counts(self, asset_ids: Sequence[str]) -> dict[str, int]:
        rows = self._conn.execute(ASSET_FACE_COUNTS_SQL, (self._owner, list(asset_ids))).fetchall()
        return {str(row[0]): int(row[1]) for row in rows}

    def faces(self, asset_ids: Sequence[str]) -> dict[str, list[AssetFace]]:
        found: dict[str, list[AssetFace]] = {}
        for asset_id, face_id, width, height, named in self._conn.execute(
            ASSET_FACES_SQL, (self._owner, list(asset_ids))
        ).fetchall():
            found.setdefault(str(asset_id), []).append(
                AssetFace(str(face_id), int(width or 0), int(height or 0), bool(named))
            )
        return found


class PostgresSuspectReads:
    """The production reads, over a read-only session for the key's owner.

    The app shares one resolver, which keeps the owner once found, between this and the face store.
    A lookup that fails answers at once rather than retrying, since a request is waiting on it.
    """

    def __init__(self, url: str, resolve_owner: Callable[[], str]) -> None:
        self._url = url
        self._resolve = resolve_owner

    @contextmanager
    def open(self) -> Generator[SuspectSession]:
        try:
            owner = check_uuid(self._resolve(), "the owner id")
        except (OwnerLookupError, ValueError) as error:
            raise ReadFailedError(str(error)) from error
        try:
            with connect_read_only(self._url) as conn:
                yield _PostgresSession(conn, owner)
        except psycopg.Error as error:
            raise ReadFailedError(f"Reading Immich's database failed: {type(error).__name__}") from error


def fixed_assets(changes: Mapping[str, Sequence[EditChange]], edits: Mapping[str, Edits]) -> set[str]:
    """The assets in `changes` that have a fix, by `fix_of`.

    `edits` holds the live edits of every asset in `changes` that has any, and an asset it lacks has none.
    """
    return {asset_id for asset_id, mine in changes.items() if fix_of(mine, edits.get(asset_id, [])) is not None}


def pair_partners(rows: Sequence[Suspect]) -> dict[str, set[str]]:
    """Each asset's pair partners, read from either row's link, so a link written on one side holds for both."""
    partners: dict[str, set[str]] = {}
    for row in rows:
        if row.pair_asset_id is not None:
            partners.setdefault(row.asset_id, set()).add(row.pair_asset_id)
            partners.setdefault(row.pair_asset_id, set()).add(row.asset_id)
    return partners


def shown_status(row: Suspect, fixed: set[str], partners: Mapping[str, set[str]]) -> Status:
    """The status a suspect shows: `fixed` first, then `partner fixed`, then its stored one."""
    if row.asset_id in fixed:
        return "fixed"
    if not fixed.isdisjoint(partners.get(row.asset_id, ())):
        return "partner fixed"
    return "dismissed" if row.status == "dismissed" else "pending"


def rotate_angle(edits: Edits) -> int:
    """The angle of an edit list's rotate edit, 0 where it has none."""
    for edit in edits:
        if edit["action"] == "rotate":
            return int(edit["parameters"]["angle"]) % 360
    return 0


def turned_edits(edits: Sequence[Mapping[str, Any]], turn: int) -> Edits:
    """The edit list that turns the asset's edited preview clockwise by `turn` (section 14, Review).

    With no rotate edit, a rotate edit of the turn is added last.
    With one, the mirror edits after it decide the direction, since a mirror reverses a turn applied after it.
    With none or two its angle gains the turn, and with one it loses it.
    An angle that comes out at 0 removes the rotate edit, and every other edit keeps Immich's own values.
    """
    result = edit_actions(edits)
    index = next((position for position, edit in enumerate(result) if edit["action"] == "rotate"), None)
    if index is None:
        result.append({"action": "rotate", "parameters": {"angle": turn % 360}})
        return result
    mirrors = sum(1 for edit in result[index + 1 :] if edit["action"] == "mirror")
    current = int(result[index]["parameters"]["angle"])
    angle = (current - turn if mirrors == 1 else current + turn) % 360
    if angle == 0:
        del result[index]
    else:
        result[index]["parameters"]["angle"] = angle
    return result


def current_change(changes: Sequence[EditChange], live: Edits) -> EditChange | None:
    """The asset's current change: the newest landed change, an apply or an undo, whose after list equals its edits.

    `changes` is the asset's changes newest first, and an asset whose edits match none has no current change.
    """
    target = edits_fingerprint(live)
    return next((change for change in changes if change.landed and edits_fingerprint(change.after) == target), None)


def fix_of(changes: Sequence[EditChange], live: Edits) -> EditChange | None:
    """The asset's fix: its newest landed apply whose after list equals its edits, or None where it is not fixed."""
    return current_change([change for change in changes if change.undo_of is None], live)


def edited_space_version(version: str | None) -> bool:
    """Whether a version stores a box detected after a rotate edit in that edit's space: below 4.0.0, or unread."""
    parsed = parse_version(version)
    return parsed is None or parsed < EDITED_SPACE_VERSION


def edited_space_faces(
    version: str | None,
    live: Edits,
    size: tuple[int, int],
    faces: Sequence[AssetFace],
    current: EditChange | None,
) -> list[str]:
    """The faces that refuse an apply or an undo of the asset as `edited-space faces` (section 14, Apply).

    Only below 4.0.0, or where the version could not be read, and only while the live edits hold a rotate.
    On an asset with a current change, a face the change journaled is pre-edit and any other is in the edited space.
    On one with none, section 5's size test decides.
    """
    if not edited_space_version(version):
        return []
    angle = rotate_angle(live)
    if angle == 0:
        return []
    if current is not None:
        journaled = set(current.face_ids)
        return [face.face_id for face in faces if face.face_id not in journaled]
    edit = AssetEdit(angle, size[0], size[1])
    return [face.face_id for face in faces if plan_crop((face.width, face.height), edit).edited]


def detection_running(queues: list[dict[str, Any]]) -> bool:
    """Whether Immich's queue status shows face detection running, active or waiting."""
    return any(row["running"] for row in queue_rows(queues) if row["name"] == "faceDetection")


def _gray_square(image: Image.Image) -> NDArray[np.float32]:
    return np.asarray(image.convert("L").resize((COMPARE_EDGE, COMPARE_EDGE), Image.Resampling.BOX), dtype=np.float32)


def duplicate_turn(copy: Image.Image, other: Image.Image) -> tuple[int, float] | None:
    """The clockwise quarter turn, 90 or 270, under which `copy` best matches `other`, and its confidence.

    Both images are reduced to small gray squares and compared by mean absolute difference.
    The confidence is the worse turn's difference minus the better one's, over the worse one's, from 0 to 1.
    Where both turns differ equally, both zero included as for two uniform images, neither is better.
    That proposes no turn, rather than dividing by zero or guessing.
    """
    target = _gray_square(other)
    differences = {
        turn: float(np.mean(np.abs(_gray_square(copy.transpose(CLOCKWISE[turn])) - target))) for turn in (90, 270)
    }
    better, worse = sorted(differences, key=lambda turn: differences[turn])
    if differences[worse] == differences[better]:
        return None
    return better, (differences[worse] - differences[better]) / differences[worse]


def _decode(image: ImageBytes) -> Image.Image:
    decoded = Image.open(io.BytesIO(image.content))
    decoded.load()
    return decoded


def swapped_pairs(images: Sequence[DuplicateImage]) -> list[tuple[DuplicateImage, DuplicateImage]]:
    """The duplicate groups of exactly two images whose recorded sizes are swapped, neither square.

    The group is counted among the images a source may queue.
    So a video or a trashed copy beside two images still leaves a pair whose link is unambiguous.
    A larger group adds nothing.
    """
    groups: dict[str, list[DuplicateImage]] = {}
    for image in images:
        groups.setdefault(image.duplicate_id, []).append(image)
    pairs: list[tuple[DuplicateImage, DuplicateImage]] = []
    for members in groups.values():
        if len(members) != 2:
            continue
        first, second = members
        if first.width != first.height and (first.width, first.height) == (second.height, second.width):
            pairs.append((first, second))
    return pairs


def _sort_key(row: Suspect) -> tuple[int, int, float, str, str]:
    """By source in `SOURCES` order, then confidence descending with none last, then age.

    So a page is the same on every request.
    """
    confidence = row.confidence
    return (
        SOURCES.index(cast("Source", row.source)),
        confidence is None,
        -(confidence or 0.0),
        row.created_at,
        row.asset_id,
    )


def _face_filter_admits(count: int, faces: FaceFilter) -> bool:
    """Whether a face count passes a filter other than `any`."""
    return count == 0 if faces == "none" else count <= 1


def _check_ids(asset_ids: Sequence[str]) -> list[str]:
    try:
        return [check_uuid(asset_id, f"asset id {asset_id!r}") for asset_id in asset_ids]
    except ValueError as error:
        raise SuspectError(422, str(error)) from error


@dataclass(frozen=True)
class _ImportRow:
    line: int
    asset_id: str
    turn: int
    confidence: float | None


def _parse_turn(value: str) -> int | None:
    text = value.strip()
    return int(text) if text in ("90", "180", "270") else None


def _parse_confidence(value: str) -> tuple[bool, float | None]:
    """Whether the value is a valid confidence, and the confidence, None where it is blank."""
    text = value.strip()
    if not text:
        return True, None
    try:
        confidence = float(text)
    except ValueError:
        return False, None
    return math.isfinite(confidence) and 0 <= confidence <= 1, confidence


def parse_import(text: str) -> tuple[list[_ImportRow], list[dict[str, Any]]]:
    """The valid rows of an imported CSV and each rejected row with its reason, checked before any read.

    A missing header or more than `IMPORT_MAX_ROWS` rows refuses the whole import.
    """
    reader = csv.reader(io.StringIO(text), strict=True)
    valid: list[_ImportRow] = []
    rejected: list[dict[str, Any]] = []
    seen: set[str] = set()
    header: list[str] | None = None
    rows = 0
    try:
        for fields in reader:
            if not fields or all(not field.strip() for field in fields):
                continue
            if header is None:
                header = [field.strip().lstrip("\ufeff").strip() for field in fields]
                if header != IMPORT_HEADER:
                    raise SuspectError(422, "The CSV must start with the header asset_id,turn,confidence")
                continue
            rows += 1
            if rows > IMPORT_MAX_ROWS:
                raise SuspectError(422, f"The CSV holds more than {IMPORT_MAX_ROWS:,} rows")
            reason, row = _parse_row(reader.line_num, fields, seen)
            if row is None:
                rejected.append({"line": reader.line_num, "asset_id": fields[0].strip(), "reason": reason})
            else:
                seen.add(row.asset_id)
                valid.append(row)
    except csv.Error as error:
        raise SuspectError(422, f"The CSV cannot be read: {error}") from error
    if header is None:
        raise SuspectError(422, "The CSV must start with the header asset_id,turn,confidence")
    return valid, rejected


def _parse_row(line: int, fields: list[str], seen: set[str]) -> tuple[str, _ImportRow | None]:
    if len(fields) not in (2, 3):
        return "the row must hold asset_id, turn, and an optional confidence", None
    try:
        asset_id = check_uuid(fields[0].strip(), "asset_id")
    except ValueError:
        return "asset_id is not a UUID", None
    if asset_id in seen:
        return "the asset is on an earlier row", None
    turn = _parse_turn(fields[1])
    if turn is None:
        return "turn must be the integer 90, 180, or 270", None
    valid, confidence = _parse_confidence(fields[2] if len(fields) == 3 else "")
    if not valid:
        return "confidence must be a number from 0 to 1", None
    return "", _ImportRow(line, asset_id, turn, confidence)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _unknown() -> bool | None:
    return None


def _nothing() -> None:
    return None


@dataclass(frozen=True)
class RunEnvironment:
    """What the apply and undo runs need from the app.

    `dry_run` is the tool's setting, and `permissions` the key's as Immich reports them now, None where it does not.
    `server_version` is read at the start of each run and of each listing, None where it cannot be read.
    `detection_running` says whether the queue status shows face detection running, None where the admin key cannot
    read queues.
    `immich_external_url` is the address the browser reaches Immich at, for the editor link a refusal gives.
    `after_run` reads the store's assignments where the store is ready, after a live run.
    `require_store` raises the workbench's `NotReady` while the face store is not ready, which the fixed list needs.
    """

    runs: RunManager
    dry_run: Callable[[], bool]
    permissions: Callable[[], list[str] | None]
    server_version: Callable[[], str | None]
    allow_untested_version: bool
    immich_external_url: str | None = None
    detection_running: Callable[[], bool | None] = _unknown
    after_run: Callable[[], None] = _nothing
    require_store: Callable[[], None] = _nothing


@dataclass(frozen=True)
class _Admitted:
    """An asset step 1 admits: its live edits from `asset_edit`, and its fix, None where it has none."""

    live: Edits
    fix: EditChange | None


@dataclass
class EditWork:
    """What one apply or undo run holds while it takes its steps: its client, mode, and the version it read."""

    kind: str
    journal_id: int
    mode: Mode
    version: str | None
    can_get: bool
    client: OrientationClient
    # The queue status, read once a run first needs it; empty until then.
    detection: list[bool | None] = field(default_factory=lambda: [])


class Orientation:
    """The tab's routes' work: the listing, the four sources, dismiss and restore, the runs, and the face phase."""

    def __init__(
        self,
        config_dir: Path,
        reads: SuspectReads,
        client: Callable[[], OrientationClient],
        environment: RunEnvironment | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._config_dir = config_dir
        self._reads = reads
        self._client = client
        self._environment = environment
        self._clock = clock
        self._scan_lock = threading.Lock()

    def _fixed(self, session: SuspectSession, asset_ids: set[str]) -> set[str]:
        changes = state.asset_changes(self._config_dir, asset_ids)
        if not changes:
            return set()
        return fixed_assets(changes, session.edits(sorted(changes)))

    def is_queued_image(self, asset_id: str) -> bool:
        """Whether the asset is in the queue and still an image the owner-scoped read admits, for the asset proxy."""
        try:
            canonical = check_uuid(asset_id, "asset id")
        except ValueError:
            return False
        if not state.is_queued(self._config_dir, canonical):
            return False
        with self._reads.open() as session:
            return canonical in session.admitted([canonical])

    def page(
        self, source: Source | None, status: Status | None, faces: FaceFilter, limit: int, offset: int
    ) -> dict[str, Any]:
        """`{total, counts, suspects}` for the queue's rows whose asset the owner-scoped read still admits."""
        rows = state.suspects(self._config_dir)
        partners = pair_partners(rows)
        with self._reads.open() as session:
            admitted = session.admitted([row.asset_id for row in rows]) if rows else {}
            rows = [row for row in rows if row.asset_id in admitted]
            linked = {row.asset_id for row in rows} | {p for row in rows for p in partners.get(row.asset_id, ())}
            fixed = self._fixed(session, linked)
            shown: dict[str, Status] = {row.asset_id: shown_status(row, fixed, partners) for row in rows}
            counts: dict[str, dict[str, int]] = {
                "source": {name: 0 for name in SOURCES},
                "status": {name: 0 for name in STATUSES},
            }
            for row in rows:
                counts["source"][row.source] += 1
                counts["status"][shown[row.asset_id]] += 1
            chosen = [
                row
                for row in rows
                if (source is None or row.source == source) and (status is None or shown[row.asset_id] == status)
            ]
            face_counts: dict[str, int] = {}
            if faces != "any" and chosen:
                face_counts = session.face_counts([row.asset_id for row in chosen])
                chosen = [row for row in chosen if _face_filter_admits(face_counts.get(row.asset_id, 0), faces)]
            chosen.sort(key=_sort_key)
            window = chosen[offset : offset + limit]
            ids = [row.asset_id for row in window]
            edits = session.edits(ids) if ids else {}
            if faces == "any" and ids:
                face_counts = session.face_counts(ids)
            undo = self._undo_offers(
                session, [asset_id for asset_id in ids if shown[asset_id] == "fixed"], edits, admitted
            )
        return {
            "total": len(chosen),
            "counts": counts,
            "suspects": [
                {
                    **_suspect_json(row, admitted[row.asset_id], edits.get(row.asset_id, []), face_counts, shown),
                    "undo": undo.get(row.asset_id),
                }
                for row in window
            ],
        }

    def _undo_offers(
        self,
        session: SuspectSession,
        fixed: list[str],
        edits: Mapping[str, Edits],
        sizes: Mapping[str, tuple[int, int]],
    ) -> dict[str, dict[str, Any]]:
        """Each fixed asset's fix, and the reason its undo would be refused as `edited-space faces`, or None.

        The version is read once, and only where a fixed asset is listed, so the card offers undo by the run's own rule.
        """
        if not fixed:
            return {}
        version = self._version()
        faces = session.faces(fixed)
        changes = state.asset_changes(self._config_dir, fixed)
        offers: dict[str, dict[str, Any]] = {}
        for asset_id in fixed:
            live, mine = edits.get(asset_id, []), changes.get(asset_id, [])
            fix = fix_of(mine, live)
            if fix is None:
                continue
            space = edited_space_faces(
                version, live, sizes[asset_id], faces.get(asset_id, []), current_change(mine, live)
            )
            offers[asset_id] = {"change_id": fix.id, "refused": self._space_reason(asset_id, space) if space else None}
        return offers

    def _version(self) -> str | None:
        return None if self._environment is None else self._environment.server_version()

    def _space_reason(self, asset_id: str, faces: Sequence[str]) -> str:
        """The `edited-space faces` refusal: the faces, and the asset's link to Immich, whose own editor still works."""
        url = None if self._environment is None else self._environment.immich_external_url
        where = f" at {url}/photos/{asset_id}" if url else ""
        return (
            f"Immich detected face {', '.join(faces)} on the edited photo, in a space no edit describes once its "
            f"edits change again. Change it in Immich's own editor{where}"
        )

    def unpair(self, asset_ids: Sequence[str]) -> dict[str, Any]:
        """Clear the pair link on both rows of each asset's pair, so a partner-fixed copy shows pending again."""
        ids = list(dict.fromkeys(_check_ids(asset_ids)))
        changed = state.unpair(self._config_dir, ids)
        moved = set(changed)
        return {"changed": changed, "skipped": [asset_id for asset_id in ids if asset_id not in moved]}

    def changes(self, asset_id: str | None, limit: int) -> list[dict[str, Any]]:
        """The change journal newest first, each change with whether it is its asset's fix, read from live edits."""
        canonical = None if asset_id is None else _check_ids([asset_id])[0]
        rows = state.list_changes(self._config_dir, canonical, limit)
        ids = sorted({change.asset_id for change in rows})
        if not ids:
            return []
        with self._reads.open() as session:
            edits = session.edits(ids)
        landed = state.asset_changes(self._config_dir, ids)
        fixes: dict[str, int] = {}
        for each in ids:
            fix = fix_of(landed.get(each, []), edits.get(each, []))
            if fix is not None:
                fixes[each] = fix.id
        return [_change_json(change, fixes.get(change.asset_id) == change.id) for change in rows]

    def ready(self, change: EditChange, client: OrientationClient) -> tuple[str | None, bool]:
        """A change's `ready_at`, checked now while it has none, and whether it expired rather than was seen.

        Ready means the edited preview Immich serves now differs from the change's baseline.
        Readiness only moves from not ready to ready, so once `ready_at` is set no check fetches the preview again.
        A change still not ready `REDRAW_WAIT` after it was journaled is recorded ready, as expired.
        A fetch that fails is not a redraw, so it leaves the change not ready until it expires.
        """
        if change.ready_at is not None:
            return change.ready_at, change.redraw_expired
        try:
            drawn: str | None = _sha256(client.asset_image(change.asset_id, READINESS_SIZE, edited=True))
        except ImmichError:
            drawn = None
        if drawn is not None and drawn != change.baseline_sha256:
            return state.set_ready(self._config_dir, change.id)
        if self._clock() >= datetime.fromisoformat(change.created_at) + REDRAW_WAIT:
            return state.set_ready(self._config_dir, change.id, expired=True)
        return None, False

    def needs_revalidation(self, asset_id: str) -> bool:
        """Whether the asset proxy serves the asset with `no-cache`, for its current change's redraw.

        That holds while the current change, an apply or an undo, is not ready.
        It holds for `REVALIDATE_AFTER_READY` after it turned ready too, so a preview served early is not kept.
        An expired change ends it, and a change still being written, `sent`, starts it before Immich answers.
        The journal is read first, so an asset with no landed change costs no database read.
        Its edits are read from `asset_edit`, never the store, so the rule holds while the store loads or lags.
        A failed read answers `no-cache`, the side that never keeps a stale preview.
        """
        try:
            canonical = check_uuid(asset_id, "asset id")
        except ValueError:
            return False
        outcomes = (*state.LANDED_OUTCOMES, "sent")
        changes = state.asset_changes(self._config_dir, [canonical], outcomes).get(canonical, [])
        if not changes:
            return False
        if any(change.outcome == "sent" for change in changes):
            return True
        try:
            with self._reads.open() as session:
                live = session.edits([canonical]).get(canonical, [])
        except ReadFailedError:
            return True
        current = current_change(changes, live)
        if current is None:
            return False
        client = self._client()
        try:
            ready_at, expired = self.ready(current, client)
        finally:
            client.close()
        if ready_at is None:
            return True
        return not expired and self._clock() < datetime.fromisoformat(ready_at) + REVALIDATE_AFTER_READY

    def apply(self, items: Sequence[tuple[str, int, str]]) -> dict[str, Any]:
        """Start an apply run of each asset's turn, checked against the edit fingerprint its card showed."""
        environment = self._run_environment()
        ids = _unique_ids([asset_id for asset_id, _, _ in items])
        work = [
            {"asset_id": asset_id, "turn": turn, "edits_fingerprint": fingerprint}
            for asset_id, (_, turn, fingerprint) in zip(ids, items, strict=True)
        ]
        return environment.runs.launch(lambda: self._begin(APPLY_KIND, work))

    def undo(self, asset_ids: Sequence[str]) -> dict[str, Any]:
        """Start an undo run of each asset's fix."""
        environment = self._run_environment()
        work = [{"asset_id": asset_id} for asset_id in _unique_ids(asset_ids)]
        return environment.runs.launch(lambda: self._begin(UNDO_KIND, work))

    def _run_environment(self) -> RunEnvironment:
        if self._environment is None:
            raise SuspectError(503, "The apply and undo runs are not configured")
        return self._environment

    def _begin(self, kind: str, work: list[dict[str, Any]]) -> EditRun:
        """Decide the mode, read the version, and journal the run, under the run manager's lock.

        A live run is refused before anything is journaled where the key's permissions are unreported or the version
        is untested. A key lacking an edit permission makes the run a dry run, named in `dry_run_reason`.
        """
        environment = self._run_environment()
        dry_run = environment.dry_run()
        try:
            permissions = environment.permissions()
        except RunRefused:
            if not dry_run:
                raise
            permissions = None
        mode: Mode = "live"
        reason: str | None = None
        if dry_run:
            mode, reason = "dry_run", "The dry run setting is on."
        elif permissions is None:
            raise RunRefused(
                403,
                "The API key's permissions could not be read, so whether it holds "
                f"{', '.join(EDIT_PERMISSIONS)} is unknown",
            )
        else:
            missing = [name for name in EDIT_PERMISSIONS if not has_permission(permissions, name)]
            if missing:
                mode, reason = "dry_run", f"The API key lacks {', '.join(missing)}."
        version = environment.server_version()
        if mode == "live":
            refusal = write_refusal(lambda: version, environment.allow_untested_version)
            if refusal is not None:
                raise RunRefused(403, refusal)
        items = [{**entry, "outcome": None, "detail": None, "change_id": None} for entry in work]
        payload = {"time": state.now(), "mode": mode, "dry_run_reason": reason, "version": version, "items": work}
        client = self._client()
        try:
            journal_id, created = state.start_merge(
                self._config_dir, None, payload, mode, edit_results(items, reason, None), kind
            )
        except BaseException:
            client.close()
            raise
        run_type = ApplyRun if kind == APPLY_KIND else UndoRun
        return run_type(
            journal_id=journal_id,
            started_at=created,
            mode=mode,
            config_dir=self._config_dir,
            orientation=self,
            work=EditWork(kind, journal_id, mode, version, has_permission(permissions, "asset.edit.get"), client),
            items=items,
            dry_run_reason=reason,
            after_run=environment.after_run,
        )

    def edit_one(
        self, work: EditWork, item: Mapping[str, Any], sent: Callable[[int], None]
    ) -> tuple[str, str | None, int | None]:
        """Take one asset's steps 1 to 8 (section 14, Apply) and answer its outcome, detail, and journaled change.

        Steps 1 to 4 send nothing, so a failed call in them skips the asset as `read failed` with nothing journaled.
        """
        asset_id: str = item["asset_id"]
        checked = self._refusal(work, asset_id)
        if not isinstance(checked, _Admitted):
            return (*checked, None)
        live, fix = checked.live, checked.fix
        undo = work.kind == UNDO_KIND
        if work.can_get:
            try:
                before = edit_actions(work.client.asset_edits(asset_id))
            except ImmichError as error:
                return READ_FAILED, f"Reading its edits: {error}", None
        else:
            before = live
        expected = edits_fingerprint(fix.after) if undo and fix is not None else item.get("edits_fingerprint")
        if edits_fingerprint(before) != expected:
            what = "its fix left" if undo else "its card showed"
            return CHANGED, f"Its edits are no longer the ones {what}", None
        after = edit_actions(fix.before) if undo and fix is not None else turned_edits(before, int(item["turn"]))
        try:
            baseline = _sha256(work.client.asset_image(asset_id, READINESS_SIZE, edited=True))
        except ImmichError as error:
            return READ_FAILED, f"Fetching its edited preview: {error}", None
        try:
            with self._reads.open() as session:
                face_ids = [face.face_id for face in session.faces([asset_id]).get(asset_id, [])]
        except ReadFailedError as error:
            return READ_FAILED, f"Reading its faces: {error}", None
        live_run = work.mode == "live"
        change_id = state.journal_change(
            self._config_dir,
            NewChange(
                work.journal_id,
                asset_id,
                work.mode,
                before,
                after,
                baseline,
                face_ids,
                "sent" if live_run else "simulated",
                fix.id if undo and fix is not None else None,
            ),
            clear_proposal=live_run,
        )
        if not live_run:
            return "simulated", None, change_id
        sent(change_id)
        outcome, detail = _write(work.client, asset_id, before, after)
        state.set_change_outcome(self._config_dir, change_id, outcome, detail)
        return outcome, detail, change_id

    def _refusal(self, work: EditWork, asset_id: str) -> tuple[str, str] | _Admitted:
        """Step 1: the asset's refusal and its reason, or its live edits and its fix where none applies."""
        rows = {row.asset_id: row for row in state.pair_rows(self._config_dir, asset_id)}
        partners = sorted(pair_partners(list(rows.values())).get(asset_id, set()))
        try:
            with self._reads.open() as session:
                admitted = session.admitted([asset_id])
                edits = session.edits([asset_id, *partners])
                faces = session.faces([asset_id]).get(asset_id, [])
        except ReadFailedError as error:
            return READ_FAILED, f"Reading the asset: {error}"
        live = edits.get(asset_id, [])
        changes = state.asset_changes(self._config_dir, [asset_id, *partners])
        mine = changes.get(asset_id, [])
        current = current_change(mine, live)
        if current is not None and self.ready(current, work.client)[0] is None:
            return PENDING_REDRAW, f"Immich has not yet drawn the edited preview of change {current.id}"
        if asset_id not in rows or asset_id not in admitted:
            return NOT_A_SUSPECT, f"It is not in the queue, or it is {NOT_ADMITTED}"
        fix = fix_of(mine, live)
        if work.kind == UNDO_KIND and fix is None:
            return NO_FIX, "It has no fix to undo"
        space = edited_space_faces(work.version, live, admitted[asset_id], faces, current)
        if space:
            return EDITED_SPACE_FACES, self._space_reason(asset_id, space)
        if work.kind == APPLY_KIND:
            fixed = fixed_assets({partner: changes.get(partner, []) for partner in partners}, edits)
            if fixed:
                return PARTNER_FIXED, f"Its pair partner {', '.join(sorted(fixed))} has a fix"
        if self._detection_pending(work, asset_id, current):
            return DETECTION_PENDING, "A face detection request for it may still be running in Immich"
        return _Admitted(live, fix)

    def _detection_pending(self, work: EditWork, asset_id: str, current: EditChange | None) -> bool:
        """Whether a detection request for the asset, journaled after its current change, may still be running.

        It is while the queue status shows face detection running, or for an hour after the request where the admin key
        cannot read queues.
        """
        opened = state.open_detection_requests(
            self._config_dir, asset_id, None if current is None else current.created_at
        )
        if not opened:
            return False
        if not work.detection:
            work.detection.append(None if self._environment is None else self._environment.detection_running())
        running = work.detection[0]
        if running is not None:
            return running
        now = self._clock()
        return any(now < datetime.fromisoformat(created) + DETECTION_FALLBACK for created in opened)

    def fixed(self, limit: int, offset: int) -> dict[str, Any]:
        """`{total, assets}`, the fixed assets newest fix first, each with its faces and its current change's readiness.

        Only assets the owner-scoped read still admits are listed.
        Faces and their counts are read from `asset_face`, since the store can lag, but the crops need the store.
        So the list answers the store's `NotReady` until it is ready.
        """
        if self._environment is not None:
            self._environment.require_store()
        changes = state.asset_changes(self._config_dir)
        if not changes:
            return {"total": 0, "assets": []}
        with self._reads.open() as session:
            ids = sorted(changes)
            admitted = session.admitted(ids)
            edits = session.edits(ids)
            fixes: dict[str, tuple[EditChange, EditChange]] = {}
            for asset_id in ids:
                live = edits.get(asset_id, [])
                fix = fix_of(changes[asset_id], live) if asset_id in admitted else None
                if fix is not None:
                    fixes[asset_id] = (fix, current_change(changes[asset_id], live) or fix)
            ordered = sorted(fixes, key=lambda asset_id: fixes[asset_id][0].id, reverse=True)
            window = ordered[offset : offset + limit]
            faces = session.faces(window) if window else {}
        readiness = self._readiness([fixes[asset_id][1] for asset_id in window])
        return {
            "total": len(ordered),
            "assets": [
                _fixed_json(
                    asset_id,
                    admitted[asset_id],
                    edits.get(asset_id, []),
                    fixes[asset_id],
                    readiness[asset_id],
                    faces.get(asset_id, []),
                )
                for asset_id in window
            ],
        }

    def _readiness(self, changes: Sequence[EditChange]) -> dict[str, tuple[str | None, bool]]:
        """Each change's `ready_at` and whether it expired, by its asset, checking only a change not yet ready."""
        found = {change.asset_id: (change.ready_at, change.redraw_expired) for change in changes}
        waiting = [change for change in changes if change.ready_at is None]
        if not waiting:
            return found
        client = self._client()
        try:
            for change in waiting:
                found[change.asset_id] = self.ready(change, client)
        finally:
            client.close()
        return found

    def refresh_faces(self, asset_ids: Sequence[str]) -> list[dict[str, Any]]:
        """Send the face detection request for the assets, gated and journaled, and answer its journal rows.

        A live request is refused with 403 where the key's permissions are unread or lack `job.create`, or the version
        is untested. A dry run is allowed on any version, and journals each chunk as `simulated` with nothing sent.
        It holds the run slot while it checks and sends, so it is refused with 409 while any run is active.
        Meanwhile `GET /api/merge/current` answers the held document of kind `DETECTION_KIND`, and a start is refused
        naming `DETECTION_WORK`.
        It is refused with 409 too unless every asset is a fix whose current change is ready, and not expired.
        """
        environment = self._run_environment()
        ids = _unique_ids(asset_ids)
        mode: Mode = "dry_run" if environment.dry_run() else "live"
        if mode == "live":
            permissions = environment.permissions()
            if permissions is None:
                raise RunRefused(
                    403,
                    "The API key's permissions could not be read, "
                    f"so whether it holds {DETECTION_PERMISSION} is unknown",
                )
            if not has_permission(permissions, DETECTION_PERMISSION):
                raise RunRefused(
                    403,
                    f"The API key lacks {DETECTION_PERMISSION}, which the face detection request needs. "
                    "Each photo's menu in Immich holds the same action",
                )
        version = environment.server_version()
        if mode == "live":
            refusal = write_refusal(lambda: version, environment.allow_untested_version)
            if refusal is not None:
                raise RunRefused(403, refusal)
        with environment.runs.hold(DETECTION_KIND, DETECTION_WORK, mode):
            client = self._client()
            try:
                refused = self._detection_refusals(ids, client)
                if refused:
                    raise RunRefused(409, _detection_refusal(refused))
                journaled = self._send_detection(ids, mode, version, client)
            finally:
                client.close()
        return [_job_json(request) for request in state.job_requests(self._config_dir, journaled)]

    def _detection_refusals(self, asset_ids: Sequence[str], client: OrientationClient) -> list[tuple[str, str]]:
        """Each asset the face detection request refuses, with the reason, in the order given.

        An asset is refused unless the owner-scoped read admits it, it has a fix, and its current change is ready.
        A change whose redraw was not seen before it expired is refused too, since detection on the old preview finds
        the same faces again.
        The reasons are `NOT_A_FIX`, `PENDING_REDRAW`, and `REDRAW_EXPIRED`.
        """
        with self._reads.open() as session:
            admitted = session.admitted(asset_ids)
            edits = session.edits(asset_ids)
        changes = state.asset_changes(self._config_dir, asset_ids)
        refused: list[tuple[str, str]] = []
        for asset_id in asset_ids:
            live, mine = edits.get(asset_id, []), changes.get(asset_id, [])
            fix = fix_of(mine, live) if asset_id in admitted else None
            if fix is None:
                refused.append((asset_id, NOT_A_FIX))
                continue
            ready_at, expired = self.ready(current_change(mine, live) or fix, client)
            if ready_at is None:
                refused.append((asset_id, PENDING_REDRAW))
            elif expired:
                refused.append((asset_id, REDRAW_EXPIRED))
        return refused

    def _send_detection(
        self, asset_ids: Sequence[str], mode: Mode, version: str | None, client: OrientationClient
    ) -> list[int]:
        """Journal and send the request in chunks of `DETECTION_CHUNK`, and answer the journal rows' ids.

        Each live chunk is journaled `pending` before it is sent, and then has its outcome.
        An error Immich answered is `refused`, and a chunk with no answer is `unknown`, since Immich may have queued it.
        Every chunk is sent, so a refused one leaves the others theirs.
        Any other exception also sets the chunk `unknown` before it propagates, since the chunk may have reached Immich.
        """
        journaled: list[int] = []
        for start in range(0, len(asset_ids), DETECTION_CHUNK):
            chunk = list(asset_ids[start : start + DETECTION_CHUNK])
            if mode == "dry_run":
                journaled.append(
                    state.journal_job_request(self._config_dir, state.DETECTION_JOB, chunk, mode, version, "simulated")
                )
                continue
            request_id = state.journal_job_request(
                self._config_dir, state.DETECTION_JOB, chunk, mode, version, "pending"
            )
            journaled.append(request_id)
            try:
                client.refresh_faces(chunk)
            except ImmichError as error:
                outcome = "refused" if error.status is not None else "unknown"
                state.set_job_request_outcome(self._config_dir, request_id, outcome, str(error)[:500])
            except BaseException as error:
                detail = f"{type(error).__name__}: {error}"[:500]
                state.set_job_request_outcome(self._config_dir, request_id, "unknown", detail)
                raise
            else:
                state.set_job_request_outcome(self._config_dir, request_id, "sent", None)
        return journaled

    def detection_warning(self) -> dict[str, Any]:
        """Whether a merge confirmation warns that a face detection Immich runs may still be deleting faces.

        It warns while the queue status shows face detection running.
        Where the admin key cannot read queues, it warns for `DETECTION_FALLBACK` after the newest live request that
        may have reached Immich.
        """
        running = None if self._environment is None else self._environment.detection_running()
        last = state.last_detection_request(self._config_dir)
        if running is not None:
            warn = running
        else:
            warn = last is not None and self._clock() < datetime.fromisoformat(last) + DETECTION_FALLBACK
        return {"running": running, "last_request_at": last, "warn": warn}

    def scan_duplicates(self) -> dict[str, Any]:
        """Queue both copies of each duplicate pair with swapped sizes, linked, each with the turn that matches."""
        if not self._scan_lock.acquire(blocking=False):
            raise SuspectError(409, "A duplicate scan is already running")
        try:
            return self._scan()
        finally:
            self._scan_lock.release()

    def _scan(self) -> dict[str, Any]:
        mark = state.change_mark(self._config_dir)
        with self._reads.open() as session:
            pairs = swapped_pairs(session.duplicate_images())
            fixed = self._fixed(session, {image.asset_id for pair in pairs for image in pair})
        rows = {row.asset_id: row for row in state.suspects(self._config_dir)}
        proposals: list[Proposal] = []
        unscored = 0
        error: str | None = None
        client = self._client()
        try:
            for first, second in pairs:
                scored: tuple[int, float] | None = None
                if _takes_turn(rows.get(first.asset_id), first.asset_id, fixed) or _takes_turn(
                    rows.get(second.asset_id), second.asset_id, fixed
                ):
                    try:
                        scored = duplicate_turn(
                            _decode(client.asset_image(first.asset_id, "thumbnail", edited=True)),
                            _decode(client.asset_image(second.asset_id, "thumbnail", edited=True)),
                        )
                    except (ImmichError, OSError, ValueError, Image.DecompressionBombError) as failure:
                        unscored += 1
                        error = error or f"{first.asset_id} and {second.asset_id}: {failure}"
                proposals.extend(_pair_proposals(first.asset_id, second.asset_id, scored))
        finally:
            client.close()
        counts = state.add_suspects(self._config_dir, proposals, fixed, mark)
        return {
            "pairs": len(pairs),
            "added": counts.added,
            "updated": counts.updated,
            "kept": counts.kept,
            "unscored": unscored,
            "error": error,
        }

    def search(self, prompt: str, limit: int) -> dict[str, Any]:
        """Queue the images a smart search ranks first, with no proposed turn."""
        mark = state.change_mark(self._config_dir)
        client = self._client()
        try:
            found = client.smart_search(prompt, limit)
        except ImmichError as error:
            raise SuspectError(502, f"Smart search failed: {error}") from error
        finally:
            client.close()
        ranked: dict[str, None] = {}
        for asset_id in found:
            try:
                ranked[check_uuid(asset_id, "asset id")] = None
            except ValueError:
                continue
        ids = list(ranked)
        with self._reads.open() as session:
            admitted = session.admitted(ids) if ids else {}
            fixed = self._fixed(session, set(admitted))
        proposals = [Proposal(asset_id, "search") for asset_id in ids if asset_id in admitted]
        counts = state.add_suspects(self._config_dir, proposals, fixed, mark)
        return {
            "results": len(found),
            "rejected": len(found) - len(proposals),
            "added": counts.added,
            "updated": counts.updated,
            "kept": counts.kept,
        }

    def import_csv(self, text: str) -> dict[str, Any]:
        """Queue an external detector's proposals, each turn made relative to the asset's edited preview."""
        valid, rejected = parse_import(text)
        mark = state.change_mark(self._config_dir)
        ids = [row.asset_id for row in valid]
        with self._reads.open() as session:
            admitted = session.admitted(ids) if ids else {}
            edits = session.edits(sorted(admitted)) if admitted else {}
            fixed = self._fixed(session, set(admitted))
        proposals: list[Proposal] = []
        for row in valid:
            reason, proposal = _imported_proposal(row, row.asset_id in admitted, edits.get(row.asset_id, []))
            if proposal is None:
                rejected.append({"line": row.line, "asset_id": row.asset_id, "reason": reason})
            else:
                proposals.append(proposal)
        rejected.sort(key=lambda entry: int(entry["line"]))
        counts = state.add_suspects(self._config_dir, proposals, fixed, mark)
        return {"added": counts.added, "updated": counts.updated, "kept": counts.kept, "rejected": rejected}

    def flag(self, asset_id: str) -> dict[str, Any]:
        """Queue the asset as the user flagged it from the workbench, with no proposed turn."""
        (canonical,) = _check_ids([asset_id])
        with self._reads.open() as session:
            admitted = session.admitted([canonical])
        if canonical not in admitted:
            raise SuspectError(422, f"{canonical} is {NOT_ADMITTED}")
        added = state.flag_suspect(self._config_dir, canonical, "flag")
        return {"asset_id": canonical, "added": added}

    def dismiss(self, asset_ids: Sequence[str]) -> dict[str, Any]:
        """Dismiss each suspect showing `pending`."""
        return self._set_status(asset_ids, "dismissed")

    def restore(self, asset_ids: Sequence[str]) -> dict[str, Any]:
        """Return each suspect showing `dismissed` to `pending`.

        Dismiss and restore act only on a suspect showing either, never on one showing `fixed` or `partner fixed`.
        """
        return self._set_status(asset_ids, "pending")

    def _set_status(self, asset_ids: Sequence[str], target: Literal["pending", "dismissed"]) -> dict[str, Any]:
        ids = list(dict.fromkeys(_check_ids(asset_ids)))
        mark = state.change_mark(self._config_dir)
        rows = state.suspects(self._config_dir)
        partners = pair_partners(rows)
        by_id = {row.asset_id: row for row in rows}
        wanted = {asset_id for asset_id in ids if asset_id in by_id}
        with self._reads.open() as session:
            fixed = self._fixed(session, wanted | {p for asset_id in wanted for p in partners.get(asset_id, ())})
        shown = {asset_id: shown_status(by_id[asset_id], fixed, partners) for asset_id in wanted}
        blocked = {asset_id for asset_id, status in shown.items() if status not in ("pending", "dismissed")}
        changed = state.set_suspect_status(
            self._config_dir, [asset_id for asset_id in ids if asset_id in wanted], target, blocked, partners, mark
        )
        moved = set(changed)
        return {
            "changed": changed,
            "skipped": [
                {"asset_id": asset_id, "status": shown.get(asset_id)} for asset_id in ids if asset_id not in moved
            ],
        }


def _takes_turn(row: Suspect | None, asset_id: str, fixed: set[str]) -> bool:
    """Whether a source's proposed turn could land on this asset's row, so scoring it is worth an Immich call."""
    if asset_id in fixed:
        return False
    return row is None or (row.status == "pending" and row.proposed_turn is None)


def _pair_proposals(first: str, second: str, scored: tuple[int, float] | None) -> list[Proposal]:
    """Both copies, linked, each with its turn.

    Turning both thumbnails together changes no difference, so the second copy's turn is the first's opposite with
    the same confidence.
    """
    if scored is None:
        return [Proposal(first, "duplicates", second), Proposal(second, "duplicates", first)]
    turn, confidence = scored
    return [
        Proposal(first, "duplicates", second, turn, confidence),
        Proposal(second, "duplicates", first, 360 - turn, confidence),
    ]


def _imported_proposal(row: _ImportRow, admitted: bool, edits: Edits) -> tuple[str, Proposal | None]:
    """An imported row's proposal, its turn made relative to the edited preview, or the reason it is rejected.

    A mirror edit reverses a turn's direction, so an asset carrying one takes no turn and the user picks it on the tab.
    """
    if not admitted:
        return NOT_ADMITTED, None
    if any(edit["action"] == "mirror" for edit in edits):
        return "", Proposal(row.asset_id, "import")
    turn = (row.turn - rotate_angle(edits)) % 360
    if turn == 0:
        return "already upright in its edited preview", None
    return "", Proposal(row.asset_id, "import", None, turn, row.confidence)


def _suspect_json(
    row: Suspect, size: tuple[int, int], edits: Edits, face_counts: Mapping[str, int], shown: Mapping[str, Status]
) -> dict[str, Any]:
    return {
        "asset_id": row.asset_id,
        "width": size[0],
        "height": size[1],
        "edits": edits,
        "edits_fingerprint": edits_fingerprint(edits),
        "face_count": face_counts.get(row.asset_id, 0),
        "source": row.source,
        "pair_asset_id": row.pair_asset_id,
        "proposed_turn": row.proposed_turn,
        "confidence": row.confidence,
        "status": shown[row.asset_id],
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _unique_ids(asset_ids: Sequence[str]) -> list[str]:
    ids = _check_ids(asset_ids)
    if len(set(ids)) != len(ids):
        raise SuspectError(422, "An asset appears more than once")
    return ids


def _sha256(image: ImageBytes) -> str:
    return hashlib.sha256(image.content).hexdigest()


def _write(client: OrientationClient, asset_id: str, before: Edits, after: Edits) -> tuple[str, str | None]:
    """Steps 6 to 8: send the after list, re-read the edits, and judge the outcome as a settings write does.

    An error Immich answered is `refused` with its reason.
    A write with no answer is judged by the re-read, since Immich may have applied it.
    It is `verified` where it did, and `not applied` where the edits are still the before list.
    A re-read that fails is `unknown`, and one that shows any other list is `mismatch`.
    """
    unanswered: str | None = None
    try:
        if after:
            client.replace_asset_edits(asset_id, after)
        else:
            client.delete_asset_edits(asset_id)
    except ImmichError as error:
        if error.status is not None:
            return "refused", str(error)
        unanswered = str(error)
    try:
        reread = edit_actions(client.asset_edits(asset_id))
    except ImmichError as error:
        prefix = "" if unanswered is None else f"{unanswered}, then "
        return "unknown", f"{prefix}re-reading its edits failed: {error}"
    found = edits_fingerprint(reread)
    if found == edits_fingerprint(after):
        return "verified", None
    if unanswered is not None and found == edits_fingerprint(before):
        return "not applied", unanswered
    return "mismatch", f"Immich holds {json.dumps(reread)[:300]}"


def _change_json(change: EditChange, is_fix: bool) -> dict[str, Any]:
    return {
        "id": change.id,
        "run_id": change.run_id,
        "created_at": change.created_at,
        "asset_id": change.asset_id,
        "mode": change.mode,
        "before": change.before,
        "after": change.after,
        "face_ids": change.face_ids,
        "outcome": change.outcome,
        "detail": change.detail,
        "undo_of": change.undo_of,
        "ready_at": change.ready_at,
        "redraw_expired": change.redraw_expired,
        "is_fix": is_fix,
    }


def _fixed_json(
    asset_id: str,
    size: tuple[int, int],
    live: Edits,
    changes: tuple[EditChange, EditChange],
    readiness: tuple[str | None, bool],
    faces: Sequence[AssetFace],
) -> dict[str, Any]:
    """One fixed asset: its fix, its current change's readiness, and its faces, each named and journaled or not.

    `ready` says whether the face detection request would take it: its current change is ready and did not expire.
    """
    fix, current = changes
    ready_at, expired = readiness
    journaled = set(fix.face_ids)
    shown = [{"face_id": face.face_id, "named": face.named, "journaled": face.face_id in journaled} for face in faces]
    return {
        "asset_id": asset_id,
        "width": size[0],
        "height": size[1],
        "edits_fingerprint": edits_fingerprint(live),
        "change_id": fix.id,
        "current_change_id": current.id,
        "ready_at": ready_at,
        "redraw_expired": expired,
        "ready": ready_at is not None and not expired,
        "faces": shown,
        "face_count": len(shown),
        "named_face_count": sum(1 for face in shown if face["named"]),
        "journaled_face_count": sum(1 for face in shown if face["journaled"]),
    }


def _detection_refusal(refused: Sequence[tuple[str, str]]) -> str:
    """The 409 a face detection request answers, naming at most `REFUSALS_NAMED` assets and counting the rest."""
    named = ", ".join(f"{asset_id} ({reason})" for asset_id, reason in refused[:REFUSALS_NAMED])
    rest = len(refused) - REFUSALS_NAMED
    more = f", and {rest} more" if rest > 0 else ""
    return (
        "Face detection is sent only for fixed photos whose new edited preview Immich has drawn, "
        f"and these are not: {named}{more}"
    )


def _job_json(request: state.JobRequest) -> dict[str, Any]:
    return {
        "id": request.id,
        "created_at": request.created_at,
        "name": request.name,
        "asset_ids": request.asset_ids,
        "mode": request.mode,
        "immich_version": request.immich_version,
        "outcome": request.outcome,
        "detail": request.detail,
    }


def edit_results(items: list[dict[str, Any]], dry_run_reason: str | None, error: str | None) -> dict[str, Any]:
    """An apply or undo run's results, which its journal row stores and its state document carries.

    Each item names its asset, its outcome, None until it has one, the outcome's detail, and its journaled change.
    """
    return {
        "totals": {"assets": len(items)},
        "done": sum(1 for item in items if item["outcome"] not in (None, "sent")),
        "items": items,
        "dry_run_reason": dry_run_reason,
        "error": error,
    }


class EditRun(Run):
    """One apply or undo run executing on a background thread, one asset at a time in the order given."""

    def __init__(
        self,
        *,
        journal_id: int,
        started_at: str,
        mode: Mode,
        config_dir: Path,
        orientation: Orientation,
        work: EditWork,
        items: list[dict[str, Any]],
        dry_run_reason: str | None,
        after_run: Callable[[], None],
    ) -> None:
        super().__init__(journal_id=journal_id, started_at=started_at, mode=mode, config_dir=config_dir)
        self._orientation = orientation
        self._work = work
        self._items = items
        self._reason = dry_run_reason
        self._after_run = after_run
        self._saved = time.monotonic()

    def results(self) -> dict[str, Any]:
        with self._lock:
            return edit_results([dict(item) for item in self._items], self._reason, self._error)

    def _fields(self) -> dict[str, Any]:
        return self.results()

    def _set(self, index: int, outcome: str, detail: str | None, change_id: int | None) -> None:
        """Record an item's outcome, and save the results at most every `RESULTS_SAVE_SECONDS`.

        The change journal holds each change before it is sent, so the startup sweep rebuilds what a save missed.
        """
        with self._lock:
            self._items[index].update(outcome=outcome, detail=detail, change_id=change_id)
            due = time.monotonic() >= self._saved + RESULTS_SAVE_SECONDS
            if due:
                self._saved = time.monotonic()
        if due:
            state.save_merge_results(self._config_dir, self.journal_id, self.results())

    def _execute(self) -> None:
        for index, item in enumerate(self._items):
            self.check_stop()

            def sent(change_id: int, index: int = index) -> None:
                self._set(index, "sent", None, change_id)

            outcome, detail, change_id = self._orientation.edit_one(self._work, item, sent)
            self._set(index, outcome, detail, change_id)

    def _ended(self) -> str:
        with self._lock:
            outcomes = {item["outcome"] for item in self._items}
        if self._mode == "dry_run":
            return "simulated" if outcomes <= {"simulated"} else "partial"
        return "completed" if outcomes <= {"verified"} else "partial"

    def _halted(self, reason: str) -> None:
        self._skip_rest(reason)

    def _crashed(self, error: Exception) -> None:
        """A change left `sent` may have reached Immich, so it is recorded `unknown`."""
        with self._lock:
            in_flight = [
                (index, item["change_id"]) for index, item in enumerate(self._items) if item["outcome"] == "sent"
            ]
        for index, change_id in in_flight:
            detail = f"unverified: {type(error).__name__}: {error}"[:500]
            state.set_change_outcome(self._config_dir, change_id, "unknown", detail)
            self._set(index, "unknown", detail, change_id)
        self._skip_rest(EARLIER_FAILURE)

    def _skip_rest(self, reason: str) -> None:
        with self._lock:
            for item in self._items:
                if item["outcome"] is None:
                    item.update(outcome=NOT_ATTEMPTED, detail=reason)

    def _close(self) -> None:
        """Read the store's assignments after a live run that may have landed a change, then release the client."""
        try:
            with self._lock:
                landed = any(item["outcome"] in state.LANDED_OUTCOMES for item in self._items)
            if self._mode == "live" and landed:
                self._after_run()
        finally:
            self._work.client.close()


class ApplyRun(EditRun):
    """An apply run, which turns each asset by its accepted turn."""

    kind: ClassVar[str] = APPLY_KIND


class UndoRun(EditRun):
    """An undo run, which writes each asset's fix's before list back."""

    kind: ClassVar[str] = UNDO_KIND


def sweep_edit_run(
    conn: sqlite3.Connection, journal_id: int, _payload: dict[str, Any], results: dict[str, Any]
) -> dict[str, Any]:
    """Close an apply or undo row the process did not finish, in the startup sweep's transaction.

    Each change it left `sent` becomes `interrupted`, in the journal and in the row's results, since it may have
    reached Immich. The results are saved only now and then, so an item's change in the journal decides its outcome.
    An item with no change and no saved outcome is `not attempted`.
    """
    journaled = state.interrupt_sent_changes(conn, journal_id)
    items: list[dict[str, Any]] = []
    for item in cast("list[dict[str, Any]]", results.get("items", [])):
        change = journaled.get(str(item.get("asset_id")))
        if change is not None:
            change_id, outcome, detail = change
            items.append({**item, "outcome": outcome, "detail": detail, "change_id": change_id})
        elif item.get("outcome") in (None, "sent"):
            items.append({**item, "outcome": NOT_ATTEMPTED, "detail": "interrupted"})
        else:
            items.append(item)
    return edit_results(items, results.get("dry_run_reason"), results.get("error"))


def _edit_document(_config_dir: Path, row: dict[str, Any], _detail: bool) -> dict[str, Any]:
    """An apply or undo row's own fields of its state document, from its stored results."""
    results: dict[str, Any] = row["results"]
    items = cast("list[dict[str, Any]]", results.get("items", []))
    return edit_results(items, results.get("dry_run_reason"), results.get("error"))


APPLY = RunKind(APPLY_KIND, _edit_document, sweep_edit_run)
UNDO = RunKind(UNDO_KIND, _edit_document, sweep_edit_run)
