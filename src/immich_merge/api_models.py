"""The answers of the supported HTTP API, which scripts may rely on (ARCHITECTURE.md section 5, Scripts).

They describe the answers for OpenAPI and never check one while the app serves, so a route sends what it always sent.
The tests check every answer of a supported route against them instead.
A field that some answers leave out is `NotRequired`, and one that is always there but may be empty is nullable.
"""

from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field, GetCoreSchemaHandler, GetJsonSchemaHandler, TypeAdapter
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema, core_schema

from immich_merge.config import MAX_DISTANCE_CAP
from immich_merge.grouping import Method, RunState
from immich_merge.merge import Mode
from immich_merge.orientation import Source, Status
from immich_merge.replay import Reason, Step, UnmatchedKind
from immich_merge.workbench import State

API_VERSION = 20
"""The version of the supported API, raised by one whenever `openapi.json` changes in anything but its wording."""

type Kind = Literal["person", "face"]
type Turn = Literal[90, 180, 270]
type Box = tuple[int, int, int, int]
type RunPhase = Literal["running", "done"]
type Outcome = Literal["completed", "partial", "stopped", "failed", "simulated", "interrupted"]
type ClipState = Literal["idle", "running", "finished", "stopped", "failed"]
type RestoreStatus = Literal[
    "pending",
    "restored",
    "kept",
    "unchanged",
    "changed_since",
    "maybe_moved",
    "later_merge",
    "not_restored",
    "not_recorded",
    "failed",
]
type ChangeOutcome = Literal[
    "sent", "simulated", "verified", "refused", "unknown", "not applied", "mismatch", "interrupted"
]
type ItemOutcome = (
    ChangeOutcome
    | Literal[
        "not attempted",
        "taken back",
        "pending redraw",
        "not a suspect",
        "no fix",
        "partner fixed",
        "detection pending",
        "changed",
        "read failed",
    ]
)


class EmptyBody(BaseModel):
    """A JSON body that must be an empty object, so a cross-site form post, which cannot send JSON, is refused."""

    model_config = ConfigDict(extra="forbid")


class StopBody(BaseModel):
    """The run to stop, as a read of it named it, or nothing to stop whichever runs."""

    model_config = ConfigDict(extra="forbid")

    run: str | None = None


class Refusal(TypedDict):
    """Why a request was refused or could not be answered."""

    detail: str


class InvalidField(TypedDict):
    """One part of a request that does not fit."""

    type: str
    loc: list[str | int]
    msg: str
    input: NotRequired[Any]
    ctx: NotRequired[dict[str, Any]]


class InvalidRequest(TypedDict):
    """A request that does not fit: a reason, or each part that is wrong."""

    detail: str | list[InvalidField]


class StoreNotReady(TypedDict):
    """The face store's state while it cannot answer."""

    state: State
    error: str | None


class Unavailable(TypedDict):
    """What is not configured, or the face store's state while it is not ready."""

    detail: str | StoreNotReady


class ToolSettings(TypedDict):
    """The tool's own settings."""

    schema_version: int
    default_distance_cap: float
    merge_chunk_size: int
    dry_run: bool
    theme: Literal["dark", "light", "system"]
    allow_immich_config_writes: bool


class SettingsUpdate(TypedDict, total=False):
    """The settings to change. One left out keeps its value, and one that does not exist is refused."""

    default_distance_cap: Annotated[float, Field(gt=0, le=MAX_DISTANCE_CAP)]
    merge_chunk_size: Annotated[int, Field(ge=1)]
    dry_run: bool
    theme: Literal["dark", "light", "system"]
    allow_immich_config_writes: bool


class ToolInfo(TypedDict):
    version: str
    config_dir: str
    settings_error: str | None


class ImmichInfo(TypedDict):
    url: str | None
    external_url: str | None
    reachable: bool
    version: str | None
    error: str | None


class KeyInfo(TypedDict):
    present: bool
    permissions: list[str] | None
    error: str | None


class Modes(TypedDict):
    merge_enabled: bool
    settings_readable: bool
    settings_writable: bool


class VersionCheck(TypedDict):
    tested_lowest: str
    tested_highest: str
    in_range: bool
    override: bool
    merge_allowed: bool


class DatabaseInfo(TypedDict):
    reachable: bool
    schema_ok: bool
    missing: list[str]
    counts: dict[str, int]
    smart_search: Literal["granted", "missing", "not_granted"] | None
    error: str | None


class StatusAnswer(TypedDict):
    """The tool, its settings, and what it reaches. `api_version` is the version of this API."""

    api_version: int
    tool: ToolInfo
    settings: ToolSettings
    immich: ImmichInfo
    key: KeyInfo
    admin_key: KeyInfo
    modes: Modes
    version_check: VersionCheck
    database: DatabaseInfo


class StoreAnswer(TypedDict):
    """The face store's state and counts."""

    state: State
    error: str | None
    faces: int
    people: int
    named_people: int
    loose_faces: int
    dimension: int
    assignment_generation: int
    expected_faces: int | None


class Person(TypedDict):
    """A person. The `thumbnail_face_id` of one with no face in the store is null."""

    id: str
    name: str | None
    is_hidden: bool
    face_count: int
    thumbnail_face_id: str | None


class PeoplePage(TypedDict):
    """One page of the people a query matches, and how many it matches in all."""

    total: int
    people: list[Person]


class PersonFace(TypedDict):
    id: str
    asset_id: str
    box: Box
    image_width: int
    image_height: int
    photo_date: str


class PersonFaces(TypedDict):
    """A person's faces, and how many there are in all."""

    person_id: str
    total: int
    faces: list[PersonFace]


class OtherPerson(TypedDict):
    """The nearest face of another named person, and how near that person's faces are.

    `distance` is to the face `face_id`.
    `typical_distance` is the mean distance to up to k of that person's nearest faces.
    A person with fewer faces gives all they have, and a ranked person with one face gives null.
    """

    person_id: str
    name: str
    is_hidden: bool
    face_id: str
    distance: float
    typical_distance: float | None


class OutlierFace(PersonFace):
    """One of a person's faces and how unlike the rest it is, null where the person has no other face."""

    own_distance: float | None
    closest_own_face_id: str | None
    confirmed: bool
    other: OtherPerson | None


class OutliersAnswer(TypedDict):
    """A person's faces, most unusual first. `total` and `confirmed` count the whole person, not the page."""

    person_id: str
    assignment_generation: int
    k: int
    total: int
    confirmed: int
    seconds: float
    faces: list[OutlierFace]


class Confirmations(TypedDict):
    person_id: str
    face_ids: list[str]


class ClearedConfirmations(Confirmations):
    cleared: int


class FaceCrop(TypedDict):
    id: str
    asset_id: str
    box: Box


class Dismissal(TypedDict):
    kind: Kind
    id: str


class AlsoCloseTo(TypedDict):
    """Another named person a candidate is nearly as close to as to the anchor, or closer."""

    person_id: str
    name: str
    is_hidden: bool
    distance: float
    face_id: str


class Candidate(TypedDict):
    """A person or an unassigned face near the anchor."""

    kind: Kind
    id: str
    person_id: str | None
    name: str | None
    is_hidden: bool
    face_count: int
    best_distance: float
    best_face: FaceCrop
    anchor_face_id: str
    in_cap_count: int
    photo_date: str
    co_occurrence: int
    in_cap_distances: list[float]
    known_companions: int
    also_close_to: AlsoCloseTo | None


class CandidatesAnswer(TypedDict):
    """The candidates of one anchor, closest first, with the anchor's stored dismissals."""

    anchor_id: str
    cap: float
    method: Literal["exact", "exemplar"]
    anchor_faces: int
    candidate_faces: int
    survivors: int
    seconds: float
    assignment_generation: int
    dismissed: list[Dismissal]
    candidates: list[Candidate]


class GroupingAnswer(TypedDict):
    """The progress of a grouping run."""

    run: str | None
    state: RunState
    cap: float | None
    method: Method | None
    assignment_generation: int | None
    done: int
    total: int
    seconds: float
    error: str | None
    groups: int | None


class GroupMember(TypedDict):
    id: str
    face_count: int
    face: FaceCrop


class PersonGroup(TypedDict):
    target_id: str
    total_faces: int
    max_distance: float
    people: list[GroupMember]


class GroupsAnswer(TypedDict):
    """The groups of unnamed people that a finished grouping run found."""

    cap: float
    method: Method
    assignment_generation: int
    eligible_people: int
    eligible_faces: int
    links: int
    seconds: float
    groups: list[PersonGroup]


class StoredDismissal(TypedDict):
    anchor_id: str
    kind: Kind
    id: str


class ClearedDismissal(StoredDismissal):
    cleared: int


class Cleared(TypedDict):
    cleared: int


type MergeItemKind = Literal["person", "face", "anchor"]
type UndoItemKind = Literal["person", "face", "feature_face", "holding", "anchor"]


class MergeItem(TypedDict):
    id: str
    kind: MergeItemKind


class MergeFailure(MergeItem):
    error: str


class MergeNotAttempted(MergeItem):
    reason: str


class MergeTotals(TypedDict):
    people: int
    faces: int


class MergeDone(TypedDict):
    people_merged: int
    faces_assigned: int


class MergeChunk(TypedDict):
    index: int
    count: int


class AnchorFields(TypedDict):
    name: NotRequired[str]
    hide: NotRequired[bool]


class DroppedField(TypedDict):
    field: Literal["name", "hide"]
    reason: Literal["named_since", "already_hidden", "hidden_since"]


class AnchorUpdate(TypedDict):
    """The name or hidden flag a merge was asked to put on its anchor, and what became of it."""

    name: str | None
    hide: bool
    status: Literal["pending", "sent", "would_send", "unchanged", "failed", "unverified", "not_attempted"]
    sent: AnchorFields | None
    dropped: list[DroppedField]


class RunPerson(TypedDict):
    id: str
    name: str | None
    feature_face_id: str | None


class MergeRun(TypedDict):
    """A merge run. The history leaves out `people` and `payload_version`."""

    run_id: str
    journal_id: int
    kind: Literal["merge"]
    state: RunPhase
    mode: Mode | None
    outcome: Outcome | None
    anchor_id: str
    totals: MergeTotals
    done: MergeDone
    chunk: MergeChunk
    merged: list[MergeItem]
    failed: list[MergeFailure]
    not_attempted: list[MergeNotAttempted]
    error: str | None
    anchor_update: AnchorUpdate | None
    in_flight: list[MergeItem]
    unsent: list[MergeItem]
    people: NotRequired[list[RunPerson]]
    payload_version: NotRequired[int]
    undo_run_id: int | None
    unfinished_undo_id: int | None
    started_at: str
    finished_at: str | None


class UndoItem(TypedDict):
    id: str
    kind: UndoItemKind


class UndoFailure(UndoItem):
    error: str


class UndoNotAttempted(UndoItem):
    reason: str


class UndoInFlight(UndoItem):
    action: NotRequired[Literal["create", "update", "delete"]]
    name: NotRequired[str]


class UndoSkipped(TypedDict):
    """A person or face an undo left as it is. `removed_id` is a person it made, and removed as no face reached it."""

    id: str
    kind: Kind
    reason: str
    name: NotRequired[str | None]
    person_id: NotRequired[str | None]
    removed_id: NotRequired[str]


class UndoTotals(TypedDict):
    people: int
    faces: int
    loose_faces: int


class UndoDone(TypedDict):
    people_restored: int
    faces_restored: int
    loose_faces_released: int


class RestoredPerson(TypedDict):
    old_id: str
    new_id: str
    name: str | None
    resumed: bool
    faces_restored: int
    face_ids: list[str]
    cover: str | None
    feature_face: RestoreStatus


class RestoredAnchor(TypedDict):
    feature_face: NotRequired[RestoreStatus]
    name: NotRequired[RestoreStatus]
    birth_date: NotRequired[RestoreStatus]
    hidden: NotRequired[RestoreStatus]


class HoldingPerson(TypedDict):
    """The temporary person that takes faces off a person to leave them on none, and is then deleted."""

    id: str | None
    faces: int
    deleted: bool | None
    delete_sent: bool
    face_ids: list[str]


class MergeUndoRun(TypedDict):
    """An undo run of a merge."""

    run_id: str
    journal_id: int
    kind: Literal["merge_undo"]
    state: RunPhase
    mode: Mode | None
    outcome: Outcome | None
    merge_id: int | None
    anchor_id: str
    totals: UndoTotals
    done: UndoDone
    restored: list[RestoredPerson]
    skipped: list[UndoSkipped]
    failed: list[UndoFailure]
    not_attempted: list[UndoNotAttempted]
    anchor: RestoredAnchor
    holding: HoldingPerson
    limits: list[str]
    error: str | None
    resumes: list[int]
    anchor_cover: NotRequired[str | None]
    faces_resent: int
    in_flight: list[UndoInFlight]
    unsent: list[UndoItem]
    started_at: str
    finished_at: str | None


type FaceMoveReason = Literal[
    "gone",
    "moved_since",
    "unverifiable",
    "stopped",
    "anchor_gone",
    "target_gone",
    "last_face",
    "earlier_failure",
    "not_moved",
    "already_restored",
]


class FaceItem(TypedDict):
    id: str
    kind: Literal["face"]


class FaceSkip(FaceItem):
    reason: FaceMoveReason


class MoveFailure(TypedDict):
    id: str
    kind: Literal["face", "new_person", "feature_face", "holding"]
    error: str


class MoveFlight(TypedDict):
    """A write that may have reached Immich: a face, the new person, the cover, or the holding person."""

    id: str
    kind: Literal["face", "new_person", "feature_face", "holding"]
    action: NotRequired[Literal["create", "update", "delete"]]
    name: NotRequired[str]


class MoveTotals(TypedDict):
    faces: int


class MovedCount(TypedDict):
    faces_moved: int


class NewPersonName(TypedDict):
    name: str | None


class FaceMoveRun(TypedDict):
    """A move of faces off a person, to another or to none with `unassign`.

    The history leaves out `person`, `target`, and `new_person`.
    """

    run_id: str
    journal_id: int
    kind: Literal["face_move"]
    state: RunPhase
    mode: Mode | None
    outcome: Outcome | None
    person_id: str
    person: NotRequired[RunPerson]
    target: NotRequired[RunPerson | None]
    new_person: NotRequired[NewPersonName | None]
    target_id: str | None
    target_created: bool
    unassign: bool
    holding: HoldingPerson | None
    cover_left: str | None
    totals: MoveTotals
    done: MovedCount
    moved: list[FaceItem]
    failed: list[MoveFailure]
    not_attempted: list[FaceSkip]
    error: str | None
    in_flight: list[MoveFlight]
    unsent: list[FaceItem]
    undo_run_id: int | None
    unfinished_undo_id: int | None
    started_at: str
    finished_at: str | None


class ReturnedCount(TypedDict):
    faces_returned: int


class FaceMoveUndoRun(TypedDict):
    """An undo of a face move. `remaining` counts the faces the move took that no undo has returned."""

    run_id: str
    journal_id: int
    kind: Literal["face_move_undo"]
    state: RunPhase
    mode: Mode | None
    outcome: Outcome | None
    move_id: int
    unassign: bool
    person_id: str
    target_id: str
    totals: MoveTotals
    done: ReturnedCount
    returned: list[FaceItem]
    returned_before: list[str]
    skipped: list[FaceSkip]
    failed: list[MoveFailure]
    not_attempted: list[FaceSkip]
    cover: RestoreStatus
    remaining: int
    target_emptied: bool
    error: str | None
    resumes: list[int]
    in_flight: list[MoveFlight]
    unsent: list[FaceItem]
    started_at: str
    finished_at: str | None


class AssetTotals(TypedDict):
    assets: int


class TurnItem(TypedDict):
    """One photo of an apply or undo run. An undo item has no `turn` and no `edits_fingerprint`."""

    asset_id: str
    turn: NotRequired[Turn]
    edits_fingerprint: NotRequired[str]
    outcome: ItemOutcome | None
    detail: str | None
    change_id: int | None


class _TurnRun(TypedDict):
    run_id: str
    journal_id: int
    state: RunPhase
    mode: Mode | None
    outcome: Outcome | None
    totals: AssetTotals
    done: int
    items: list[TurnItem]
    dry_run_reason: str | None
    error: str | None
    started_at: str
    finished_at: str | None


class ApplyRun(_TurnRun):
    """A run that turns photos."""

    kind: Literal["apply"]


class UndoRun(_TurnRun):
    """A run that takes the turns of photos back."""

    kind: Literal["undo"]


class HeldRun(TypedDict):
    """What holds the run slot while a face detection request is sent, which is not a run and has no run id."""

    run_id: None
    journal_id: None
    held_id: str
    kind: Literal["detection"]
    state: Literal["running"]
    mode: Mode
    outcome: None
    work: str
    started_at: str
    finished_at: None


type Run = Annotated[
    MergeRun | MergeUndoRun | FaceMoveRun | FaceMoveUndoRun | ApplyRun | UndoRun, Field(discriminator="kind")
]
type ActiveRun = Annotated[
    MergeRun | MergeUndoRun | FaceMoveRun | FaceMoveUndoRun | ApplyRun | UndoRun | HeldRun, Field(discriminator="kind")
]


class AssetEdit(TypedDict):
    """One edit of a photo as Immich holds it."""

    action: str
    parameters: dict[str, Any]


class UndoOffer(TypedDict):
    change_id: int


class SuspectOpinion(TypedDict):
    """What one picture detector says of the photo: the turn that makes it upright, 0 where it already is."""

    detector: str
    turn: Literal[0, 90, 180, 270]
    confidence: float | None


class Suspect(TypedDict):
    """A photo in the Orientation tab's queue. Accepting a turn sends its `edits_fingerprint` back."""

    asset_id: str
    width: int
    height: int
    edits: list[AssetEdit]
    edits_fingerprint: str
    face_count: int
    source: Source
    pair_asset_id: str | None
    proposed_turn: Turn | None
    proposal_current: bool
    confidence: float | None
    opinions: list[SuspectOpinion]
    status: Status
    created_at: str
    updated_at: str
    paired: bool
    undo: UndoOffer | None
    dismiss_answer: Literal["upright", "unclear"] | None


class SuspectCounts(TypedDict):
    source: dict[Source, int]
    status: dict[Status, int]
    compared: int


class SuspectsPage(TypedDict):
    """One page of the suspects a query matches, how many it matches in all, and counts.

    `source` and `status` count the whole queue.
    `compared` counts the pending cards, among the matches of the other filters, that the rotation comparison takes.
    """

    total: int
    counts: SuspectCounts
    suspects: list[Suspect]


class ScanAnswer(TypedDict):
    """What a duplicate scan found."""

    pairs: int
    added: int
    updated: int
    kept: int
    unscored: int
    error: str | None


class SearchAnswer(TypedDict):
    """What a smart search found."""

    results: int
    rejected: int
    added: int
    updated: int
    kept: int


class SearchStep(SearchAnswer):
    prompt: str


class ClipClassifier(TypedDict):
    model: str
    version: str
    holdout_accuracy: float


class ClipModelCheck(TypedDict):
    answers: int
    median_cosine: float | None
    below_floor_share: float | None


class ClipAnswer(TypedDict):
    """The progress of a CLIP scan."""

    run: str | None
    state: ClipState
    phase: Literal["checking", "training", "scoring", "confirming"] | None
    done: int
    total: int
    added: int
    updated: int
    kept: int
    unscored: int
    error: str | None
    note: str | None
    started_at: str | None
    ended_at: str | None
    started_by: Literal["schedule", "person"] | None
    classifier: ClipClassifier | None
    model_check: ClipModelCheck | None


class RotationAnswer(TypedDict):
    """The progress of a rotation model scan, and how many of its proposals wait for an answer."""

    run: str | None
    state: ClipState
    phase: Literal["queued", "library"] | None
    done: int
    total: int
    added: int
    updated: int
    kept: int
    unscored: int
    error: str | None
    note: str | None
    started_at: str | None
    ended_at: str | None
    waiting: int | None
    limit: int
    unavailable: str | None


class Skipped(TypedDict):
    skipped: str


class ScheduleSteps(TypedDict):
    duplicates: NotRequired[ScanAnswer | Skipped]
    search: NotRequired[list[SearchStep]]
    clip: NotRequired[ClipAnswer | Skipped]


class ScheduledScan(TypedDict):
    started_at: str
    finished_at: str
    outcome: Literal["ran", "skipped", "failed"]
    reason: str | None
    busy_check: bool | None
    steps: ScheduleSteps


class ScheduleAnswer(TypedDict):
    """The automatic scans: their interval, the next one, and the last one. An interval of 0 is off."""

    interval_hours: int
    next_run_at: str | None
    running: bool
    last: ScheduledScan | None


class Flagged(TypedDict):
    asset_id: str
    added: bool


class SkippedSuspect(TypedDict):
    asset_id: str
    status: Status | None


class StatusChanged(TypedDict):
    """The suspects a request changed, and each one it did not, with the status it has."""

    changed: list[str]
    skipped: list[SkippedSuspect]


class CorrectedAnswer(TypedDict):
    """The photo whose answer a correction replaced, and the answer it now holds."""

    asset_id: str
    answer: Literal["upright", "unclear", 90, 180, 270]


class Unpaired(TypedDict):
    """The photos whose pair link was cleared, and those that had none."""

    changed: list[str]
    skipped: list[str]


class AcceptedTurn(TypedDict):
    asset_id: str
    turn: Turn


class StoredTurn(TypedDict):
    turn: Turn
    bulk: bool
    suspect: Suspect


class TurnsAnswer(TypedDict):
    """The accepted turns, in the order they were accepted."""

    turns: list[StoredTurn]


class RemovedTurns(TypedDict):
    removed: int


class FixedFace(TypedDict):
    face_id: str
    named: bool
    journaled: bool


class FixedPhoto(TypedDict):
    asset_id: str
    width: int
    height: int
    edits_fingerprint: str
    edited: bool
    change_id: int
    current_change_id: int
    ready_at: str | None
    redraw_expired: bool
    ready: bool
    faces: list[FixedFace]
    face_count: int
    named_face_count: int
    journaled_face_count: int


class FixedPage(TypedDict):
    """One page of the fixed photos, newest fix first, and how many there are in all."""

    total: int
    assets: list[FixedPhoto]


class DetectionRequest(TypedDict):
    """One face detection request to Immich, for at most 100 photos.

    `held_id` is that of the document `GET /api/merge/current` answered while it was sent.
    """

    id: int
    held_id: str
    created_at: str
    name: str
    asset_ids: list[str]
    mode: Mode
    immich_version: str | None
    outcome: Literal["pending", "sent", "refused", "unknown", "simulated"]
    detail: str | None


class DetectionAnswer(TypedDict):
    """Whether face detection may be running in Immich, which can delete faces a merge would move."""

    running: bool | None
    last_request_at: str | None
    warn: bool


class EditChange(TypedDict):
    """One journaled change of a photo's edits."""

    id: int
    run_id: int | None
    created_at: str
    asset_id: str
    mode: Mode
    before: list[AssetEdit]
    after: list[AssetEdit]
    face_ids: list[str]
    outcome: ChangeOutcome | None
    detail: str | None
    undo_of: int | None
    ready_at: str | None
    redraw_expired: bool
    is_fix: bool


class Decision(TypedDict):
    """One recorded review decision, or with no `client` its outcome for one photo or one run.

    `kind`, `action`, and the fields of `detail` are listed in ARCHITECTURE.md section 5, Decision Record.
    """

    id: int
    decided_at: str
    kind: str
    action: str
    client: Literal["page", "script", "replay", "journal"] | None
    bulk: bool | None
    mode: Mode | None
    run_id: int | None
    app_version: str | None
    detail: dict[str, Any]


class DecisionsPage(TypedDict):
    """The records after the id asked for, oldest first, and the newest id of all, 0 for an empty record."""

    decisions: list[Decision]
    newest: int


class ExportPhoto(TypedDict):
    """What identifies one photo's original file, and the edits the photo has now."""

    asset_id: str
    sha1: str | None
    exif_orientation: int | None
    original_width: int | None
    original_height: int | None
    edits: list[AssetEdit]


class ExportPerson(TypedDict):
    """A person as Immich holds it now, and whether the user put faces on it with a merge or a face move."""

    person_id: str
    name: str | None
    is_hidden: bool
    assembled: bool


class ExportFace(TypedDict):
    """A face, with its box as Immich stores it in a picture of the given size."""

    face_id: str
    asset_id: str
    person_id: str | None
    box: Box
    image_width: int
    image_height: int
    box_edited: bool


class ExportConfirmed(TypedDict):
    """A face stored as being a person."""

    person_id: str
    face_id: str


class ExportUnassigned(TypedDict):
    """A face the user returned to unassigned, and the person it was on."""

    person_id: str
    face_id: str


class ExportDismissedTurn(TypedDict):
    """A photo dismissed from the Orientation tab's queue, from its last dismissal's record.

    `proposed_turn` is the turn the detector proposed and the dismissal rejected.
    It is null where it is known to have been proposed for other edits than `edits_fingerprint` names.
    """

    asset_id: str
    answer: Literal["upright", "unclear"] | None
    proposed_turn: Turn | None
    edits_fingerprint: str | None


class ExportAcceptedTurn(TypedDict):
    """A turn accepted and not yet applied."""

    asset_id: str
    turn: Turn
    edits_fingerprint: str


class ExportDuplicate(TypedDict):
    """The answer on a pair of photos."""

    first: str
    second: str
    answer: Literal["same", "different", "skip"]


class ExportRotationMark(TypedDict):
    """How far the rotation scan has got in its order of the library, under one revision of the model."""

    revision: str
    position: float
    judged: int
    above_threshold: int


class ExportOpinion(TypedDict):
    """What one picture detector last said of a photo with a turn record or a queue row. `detector` names it."""

    asset_id: str
    turn: Literal[0, 90, 180, 270]
    confidence: float | None
    edits_fingerprint: str
    detector: dict[str, Any]


class Export(TypedDict):
    """One user's stored answers and decision record, with the photos, people, and faces they name.

    ARCHITECTURE.md section 5, Export, says what each list holds.
    """

    format: Literal[1]
    exported_at: str
    app_version: str
    photos: list[ExportPhoto]
    people: list[ExportPerson]
    faces: list[ExportFace]
    not_same: list[StoredDismissal]
    confirmed: list[ExportConfirmed]
    unassigned: list[ExportUnassigned]
    dismissed_turns: list[ExportDismissedTurn]
    accepted_turns: list[ExportAcceptedTurn]
    duplicates: list[ExportDuplicate]
    opinions: list[ExportOpinion]
    rotation_mark: ExportRotationMark | None
    decisions: list[Decision]


class Described:
    """Gives a route's answer the OpenAPI schema of `model`, and neither checks nor converts it while the app serves."""

    def __init__(self, model: Any) -> None:
        self.model = model

    def __get_pydantic_core_schema__(self, _source: Any, _handler: GetCoreSchemaHandler) -> CoreSchema:
        return core_schema.any_schema()

    def __get_pydantic_json_schema__(self, _schema: CoreSchema, handler: GetJsonSchemaHandler) -> JsonSchemaValue:
        """The model's schema, whose empty definitions make it a named component rather than a copy in each route."""
        return handler(core_schema.definitions_schema(TypeAdapter(self.model).core_schema, []))


class ReplayRequest(TypedDict):
    """A request to POST as `body` to `path`; `run` says it starts a run to wait for before the next request."""

    step: Step
    path: str
    body: dict[str, Any]
    run: bool


class ReplayMatched(TypedDict):
    """How many of the file's photos and faces were found here, and how many of its answered people have a person."""

    photos: int
    faces: int
    people: int


class ReplayPerson(TypedDict):
    """One person of the file who is an answer, and the person here its faces belong on, if there is one.

    `faces` counts its faces in the file, `matched` those found here, and `extra` the other faces of `target_id`.
    """

    person_id: str
    target_id: str | None
    faces: int
    matched: int
    extra: int


class ReplayPhotoMatch(TypedDict):
    """The photos of the file and of this library that match, by key and EXIF orientation."""

    file: list[str]
    here: list[str]


class ReplayHereFace(TypedDict):
    """A face here, and the person it is on now, null for a loose one."""

    face_id: str
    person_id: str | None


class ReplayFaceMatch(TypedDict):
    """A face of the file, by its file id, and the faces here that are it."""

    face_id: str
    here: list[ReplayHereFace]


class ReplayMatches(TypedDict):
    """What of the file was found here as what."""

    photos: list[ReplayPhotoMatch]
    faces: list[ReplayFaceMatch]


class ReplayUnmatched(TypedDict):
    """What of the file is not replayed for one reason, each item as the file's own ids.

    A photo, face, or person is one id, a turn dismissal its photo's, and a pair both of its ids.
    """

    kind: UnmatchedKind
    reason: Reason
    ids: list[list[str]]


class ReplayPlan(TypedDict):
    """The requests that move this library towards an export's answers, and what cannot.

    Send them in order and ask again until there are none. ARCHITECTURE.md section 5, Replay, holds the rules.
    """

    format: Literal[1]
    requests: list[ReplayRequest]
    waiting: int
    matched: ReplayMatched
    people: list[ReplayPerson]
    matches: ReplayMatches | None
    unmatched: list[ReplayUnmatched]


def answers(model: Any, *refusals: int) -> dict[str, Any]:
    """The route arguments that describe a supported route: its answer, and each status it can refuse with."""
    shapes = {422: InvalidRequest, 503: Unavailable}
    return {
        "response_model": Annotated[Any, Described(model)],
        "responses": {status: {"model": shapes.get(status, Refusal)} for status in refusals},
    }
