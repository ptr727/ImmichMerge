export interface Settings {
  schema_version: number;
  default_distance_cap: number;
  merge_chunk_size: number;
  dry_run: boolean;
  theme: "dark" | "light" | "system";
  allow_immich_config_writes: boolean;
}

export interface KeyStatus {
  present: boolean;
  permissions: string[] | null;
  error: string | null;
}

export interface Status {
  tool: { version: string; config_dir: string; settings_error: string | null };
  settings: Settings;
  immich: {
    url: string | null;
    external_url: string | null;
    reachable: boolean;
    version: string | null;
    error: string | null;
  };
  key: KeyStatus;
  admin_key: KeyStatus;
  modes: {
    merge_enabled: boolean;
    settings_readable: boolean;
    settings_writable: boolean;
  };
  version_check: {
    tested_lowest: string;
    tested_highest: string;
    in_range: boolean;
    override: boolean;
    merge_allowed: boolean;
  };
  database: {
    reachable: boolean;
    schema_ok: boolean;
    missing: string[];
    smart_search?: "granted" | "missing" | "not_granted";
    counts: Record<string, number>;
    error: string | null;
  };
}

export interface FaceSetting {
  key: string;
  scope: "admin" | "user";
  kind: "bool" | "int" | "float" | "str";
  minimum: number | null;
  maximum: number | null;
  title: string;
  meaning: string;
  effect: string;
  follow_up: string;
  destructive_follow_up: boolean;
  readable: boolean;
  value: unknown;
  default: unknown;
  source: string;
  writable: boolean;
  write_block: string | null;
}

export interface QueueStatus {
  name: string;
  active: number;
  waiting: number;
  paused: boolean;
  running: boolean;
}

export interface FaceSettingsDocument {
  settings: FaceSetting[];
  queues: QueueStatus[] | null;
  recognition_running: boolean;
  links: { settings: string; queues: string } | null;
  errors: string[];
}

// One change of a batch, as the server's preview and apply answers both list it.
export interface BatchChange {
  key: string;
  path: string;
  before: unknown;
  after: unknown;
  follow_up: string;
  destructive_follow_up: boolean;
}

// One fingerprint per scope the batch touches; the apply must send them back unchanged.
export interface BatchPreview {
  changes: BatchChange[];
  fingerprints: Record<string, string>;
}

export interface BatchResult extends BatchChange {
  change_id: number | null;
  status: "verified" | "failed" | "unverified" | "not_attempted";
  error: string | null;
}

export interface BatchApplied {
  results: BatchResult[];
}

export interface ChangeRecord {
  id: number | string;
  created_at: string;
  path: string;
  before: unknown;
  after: unknown;
  outcome: string;
}

export type StoreState = "unconfigured" | "loading" | "ready" | "error" | "cancelled";

export interface StoreStatus {
  state: StoreState;
  error: string | null;
  faces: number;
  people: number;
  named_people: number;
  loose_faces: number;
  dimension: number;
  assignment_generation: number;
  /** While loading, the number of faces the load reads, once the source has counted them. */
  expected_faces: number | null;
}

export interface Person {
  id: string;
  name: string | null;
  is_hidden: boolean;
  face_count: number;
  thumbnail_face_id: string;
}

export interface PeoplePage {
  total: number;
  people: Person[];
}

export type NamedFilter = "all" | "named" | "unnamed";
export type PeopleSort = "name" | "faces";

// What the people browser asks /api/people for.
// Every field shapes the answer, so any change starts a new listing.
export interface PeopleQuery {
  q: string;
  named: NamedFilter;
  hidden: boolean;
  minFaces: number;
  sort: PeopleSort;
}

export type Box = [number, number, number, number];

export interface AlsoCloseTo {
  person_id: string;
  name: string;
  is_hidden: boolean;
  distance: number;
  face_id: string;
}

export interface Candidate {
  kind: "person" | "face";
  id: string;
  person_id: string | null;
  name: string | null;
  is_hidden: boolean;
  face_count: number;
  best_distance: number;
  best_face: { id: string; asset_id: string; box: Box };
  anchor_face_id: string;
  in_cap_count: number;
  photo_date: string;
  co_occurrence: number;
  // Best distance of each in-cap face, ascending.
  // Its length is in_cap_count.
  in_cap_distances: number[];
  // Distinct named people other than the anchor and this candidate on any photo holding one of its faces.
  known_companions: number;
  also_close_to: AlsoCloseTo | null;
}

export interface DismissedEntry {
  kind: "person" | "face";
  id: string;
}

export interface CandidatesResponse {
  anchor_id: string;
  cap: number;
  method: string;
  anchor_faces: number;
  candidate_faces: number;
  survivors: number;
  seconds: number;
  assignment_generation: number;
  dismissed: DismissedEntry[];
  candidates: Candidate[];
}

export interface PersonFace {
  id: string;
  asset_id: string;
  box: Box;
  image_width: number;
  image_height: number;
  photo_date: string;
}

export interface PersonFaces {
  person_id: string;
  total: number;
  faces: PersonFace[];
}

export interface AssetFace {
  id: string;
  box: Box;
  image_width: number;
  image_height: number;
  person_id: string | null;
  name: string | null;
  is_hidden: boolean;
  box_edited: boolean;
  view_box: Box | null;
  view_width: number;
  view_height: number;
}

export interface AssetFaces {
  asset_id: string;
  photo_date: string;
  edited: boolean;
  edits_key: string;
  faces: AssetFace[];
}

export type MergeMode = "live" | "dry_run";
export type MergeOutcome = "completed" | "partial" | "stopped" | "failed" | "simulated" | "interrupted";
export type MergeKind = "person" | "face" | "anchor";

export interface FoundBy {
  source: "candidates" | "groups";
  cap: number;
}

export interface MergeRequest {
  anchor_id: string;
  person_ids: string[];
  face_ids: string[];
  name?: string;
  hide?: boolean;
  found_by?: FoundBy;
}

export type GroupingState = "idle" | "running" | "done" | "error" | "cancelled";

export interface GroupingStatus {
  run: string | null;
  state: GroupingState;
  cap: number | null;
  method: string | null;
  assignment_generation: number | null;
  done: number;
  total: number;
  seconds: number;
  error: string | null;
  groups: number | null;
}

export interface GroupMember {
  id: string;
  face_count: number;
  face: { id: string; asset_id: string; box: Box };
}

export interface PersonGroup {
  target_id: string;
  total_faces: number;
  max_distance: number;
  people: GroupMember[];
}

export interface GroupingResult {
  cap: number;
  method: string;
  assignment_generation: number;
  eligible_people: number;
  eligible_faces: number;
  links: number;
  seconds: number;
  groups: PersonGroup[];
}

// A person of a run as captured when the run was confirmed, which outlives the person in Immich.
export interface RunPerson {
  id: string;
  name: string | null;
  feature_face_id: string | null;
}

export type AnchorUpdateStatus = "pending" | "sent" | "would_send" | "unchanged" | "failed" | "unverified" | "not_attempted";

export interface AnchorUpdate {
  name: string | null;
  hide: boolean;
  status: AnchorUpdateStatus;
  sent?: { name?: string; hide?: boolean } | null;
  dropped?: { field: string; reason: string }[];
}

// The state document of a merge run, from the live run or from the journal.
export interface MergeRun {
  run_id: string;
  journal_id: number;
  kind: "merge";
  state: "running" | "done";
  mode: MergeMode | null;
  outcome: MergeOutcome | null;
  anchor_id: string;
  totals: { people: number; faces: number };
  done: { people_merged: number; faces_assigned: number };
  chunk: { index: number; count: number };
  merged: { id: string; kind: MergeKind }[];
  failed: { id: string; kind: MergeKind; error: string }[];
  not_attempted: { id: string; kind: MergeKind; reason: string }[];
  error: string | null;
  anchor_update?: AnchorUpdate | null;
  in_flight?: { id: string; kind: MergeKind }[];
  unsent?: { id: string; kind: MergeKind }[];
  // Absent from the history listing, which leaves the journal payload unread.
  people?: RunPerson[];
  payload_version?: number;
  undo_run_id?: number | null;
  unfinished_undo_id?: number | null;
  started_at: string;
  finished_at: string | null;
}

export interface UndoRestored {
  old_id: string;
  new_id: string;
  name: string | null;
  resumed?: boolean;
  faces_restored: number;
  feature_face: string;
}

export interface UndoFlight {
  id: string;
  kind: string;
  action?: string;
  name?: string;
}

export interface UndoSkipped {
  id: string;
  kind: MergeKind;
  reason: string;
  person_id?: string | null;
  name?: string | null;
  removed_id?: string | null;
}

export interface UndoAnchor {
  feature_face?: string;
  name?: string;
  birth_date?: string;
  hidden?: string;
}

export interface UndoHolding {
  id: string | null;
  faces: number;
  deleted: boolean | null;
  delete_sent?: boolean;
}

export interface UndoRun {
  run_id: string;
  journal_id: number;
  kind: "merge_undo";
  state: "running" | "done";
  mode: MergeMode | null;
  outcome: MergeOutcome | null;
  merge_id: number | null;
  anchor_id: string;
  totals: { people: number; faces: number; loose_faces: number };
  done: { people_restored: number; faces_restored: number; loose_faces_released: number };
  restored: UndoRestored[];
  skipped: UndoSkipped[];
  failed: { id: string; kind: string; error: string }[];
  not_attempted: { id: string; kind: string; reason: string }[];
  in_flight?: UndoFlight[];
  unsent?: { id: string; kind: string }[];
  anchor: UndoAnchor;
  holding: UndoHolding;
  limits: string[];
  resumes?: number[];
  faces_resent?: number;
  error: string | null;
  started_at: string;
  finished_at: string | null;
}

// One asset of an apply or undo run: its outcome, null until it has one, the outcome's detail, and its journaled change.
export interface OrientationRunItem {
  asset_id: string;
  turn?: Turn;
  edits_fingerprint?: string;
  outcome: string | null;
  detail: string | null;
  change_id: number | null;
}

// The state document of an Orientation tab apply or undo run, which the merge run routes also answer.
export interface OrientationRun {
  run_id: string;
  journal_id: number;
  kind: "apply" | "undo";
  state: "running" | "done";
  mode: MergeMode | null;
  outcome: MergeOutcome | null;
  totals: { assets: number };
  done: number;
  items: OrientationRunItem[];
  dry_run_reason: string | null;
  error: string | null;
  started_at: string;
  finished_at: string | null;
}

// The nearest face of another named person, and how near that person's faces are.
// `distance` is to the face `face_id`, and `typical_distance` the mean to that person's nearest faces, null where the ranked person has one face.
export interface OtherPerson {
  person_id: string;
  name: string;
  is_hidden: boolean;
  face_id: string;
  distance: number;
  typical_distance: number | null;
}

export interface OutlierFace extends PersonFace {
  // Null where the person has no other face.
  own_distance: number | null;
  closest_own_face_id: string | null;
  confirmed: boolean;
  other: OtherPerson | null;
}

export type OutlierOrder = "unlike" | "closer_to_other";

// `total` and `confirmed` count the whole person, not the faces answered.
export interface OutliersAnswer {
  person_id: string;
  assignment_generation: number;
  k: number;
  total: number;
  confirmed: number;
  seconds: number;
  faces: OutlierFace[];
}

export type FaceMoveReason =
  | "gone"
  | "moved_since"
  | "unverifiable"
  | "stopped"
  | "anchor_gone"
  | "target_gone"
  | "last_face"
  | "earlier_failure"
  | "not_moved"
  | "already_restored";

export type RestoreStatus =
  | "pending"
  | "restored"
  | "kept"
  | "unchanged"
  | "changed_since"
  | "maybe_moved"
  | "later_merge"
  | "not_restored"
  | "not_recorded"
  | "failed";

export interface FaceItem {
  id: string;
  kind: "face";
}

export interface FaceSkip extends FaceItem {
  reason: FaceMoveReason;
}

export type MoveWriteKind = "face" | "new_person" | "feature_face" | "holding";

export interface MoveFailure {
  id: string;
  kind: MoveWriteKind;
  error: string;
}

export interface MoveFlight {
  id: string;
  kind: MoveWriteKind;
  action?: "create" | "update" | "delete";
  name?: string;
}

interface FaceRunBase {
  run_id: string;
  journal_id: number;
  state: "running" | "done";
  mode: MergeMode | null;
  outcome: MergeOutcome | null;
  person_id: string;
  target_id: string | null;
  totals: { faces: number };
  failed: MoveFailure[];
  not_attempted: FaceSkip[];
  in_flight: MoveFlight[];
  unsent: FaceItem[];
  error: string | null;
  started_at: string;
  finished_at: string | null;
}

// The history leaves out `person`, `target`, and `new_person`.
export interface FaceMoveRun extends FaceRunBase {
  kind: "face_move";
  person?: RunPerson;
  target?: RunPerson | null;
  new_person?: { name: string | null } | null;
  target_created: boolean;
  // A move recorded before these fields existed has neither.
  unassign?: boolean;
  holding?: UndoHolding | null;
  done: { faces_moved: number };
  moved: FaceItem[];
  undo_run_id: number | null;
  unfinished_undo_id: number | null;
}

export interface FaceMoveUndoRun extends FaceRunBase {
  kind: "face_move_undo";
  target_id: string;
  move_id: number;
  unassign?: boolean;
  done: { faces_returned: number };
  returned: FaceItem[];
  skipped: FaceSkip[];
  cover: RestoreStatus;
  remaining: number;
  target_emptied: boolean;
  resumes: number[];
}

export interface HeldRun {
  run_id: null;
  journal_id: null;
  held_id: string;
  kind: "detection";
  state: "running";
  mode: MergeMode;
  outcome: null;
  work: string;
  started_at: string;
  finished_at: null;
}

// What `GET /api/merge/current` answers: the active run, whatever its kind.
export type ActiveRun = MergeRun | UndoRun | FaceMoveRun | FaceMoveUndoRun | OrientationRun | HeldRun;

// The Orientation tab (ARCHITECTURE.md section 14).
export type SuspectSource = "duplicates" | "clip" | "rotation" | "import" | "search" | "flag";
export type SuspectStatus = "pending" | "dismissed" | "fixed" | "partner fixed";
export type FaceFilter = "any" | "at-most-one" | "none";
// A clockwise quarter turn that makes the photo upright as its edited preview shows it.
export type Turn = 90 | 180 | 270;

// One edit as Immich's `asset_edit` holds it, in `sequence` order.
export interface AssetEdit {
  action: string;
  parameters: Record<string, unknown>;
}

export interface SuspectOpinion {
  detector: string;
  turn: 0 | Turn;
  confidence: number | null;
}

export interface Suspect {
  asset_id: string;
  width: number;
  height: number;
  edits: AssetEdit[];
  edits_fingerprint: string;
  face_count: number;
  source: SuspectSource;
  pair_asset_id: string | null;
  // Whether either copy's row links the two, which `pair_asset_id` alone misses where only the partner's does.
  paired: boolean;
  proposed_turn: Turn | null;
  // Whether the photo's edits are still those the proposed turn was computed against.
  // False too where the queue holds no record of them.
  proposal_current: boolean;
  confidence: number | null;
  opinions: SuspectOpinion[];
  status: SuspectStatus;
  // A suspect showing fixed has its fix's undo offer, and any other suspect has null.
  undo: SuspectUndo | null;
  // What a dismissed suspect's record says of the photo, null where it holds no answer or the suspect is not dismissed.
  dismiss_answer: DismissAnswer | null;
  created_at: string;
  updated_at: string;
}

// Whether a dismissed photo is already the right way up, or has no clear way up.
export type DismissAnswer = "upright" | "unclear";

// A fixed suspect's undo offer: its fix's change.
export interface SuspectUndo {
  change_id: number;
}

export interface SuspectsPage {
  total: number;
  counts: { source: Record<SuspectSource, number>; status: Record<SuspectStatus, number>; compared?: number };
  suspects: Suspect[];
}

export interface SuspectQuery {
  source: SuspectSource | null;
  status: SuspectStatus | null;
  faces: FaceFilter;
  compared?: boolean;
}

export interface ScanResult {
  pairs: number;
  added: number;
  updated: number;
  kept: number;
  unscored: number;
  error: string | null;
}

export interface SearchResult {
  results: number;
  rejected: number;
  added: number;
  updated: number;
  kept: number;
}

export interface SearchStep extends SearchResult {
  prompt: string;
}

export interface TickSteps {
  duplicates?: ScanResult | { skipped: string };
  search?: SearchStep[];
  rotation?: RotationScanState | { skipped: string };
}

export type ClipState = "idle" | "running" | "finished" | "stopped" | "failed";

export type ClipPhase = "checking" | "training" | "scoring" | "confirming";

export interface ClipClassifier {
  model: string;
  version: string;
  holdout_accuracy: number;
}

export interface ClipModelCheck {
  answers: number;
  median_cosine: number | null;
  below_floor_share: number | null;
}

export interface ClipScanState {
  run: string | null;
  state: ClipState;
  phase: ClipPhase | null;
  done: number;
  total: number;
  added: number;
  updated: number;
  kept: number;
  unscored: number;
  error: string | null;
  note: string | null;
  started_at: string | null;
  ended_at: string | null;
  started_by: "schedule" | "person" | null;
  classifier: ClipClassifier | null;
  model_check: ClipModelCheck | null;
}

export interface PhotoAnalysisState {
  run: string | null;
  state: ClipState;
  done: number;
  total: number;
  unchanged: number | null;
  skipped: number;
  waiting_for: string[];
  error: string | null;
  started_at: string | null;
  ended_at: string | null;
}

export interface RotationScanState {
  run: string | null;
  state: ClipState;
  phase: "queued" | "library" | null;
  done: number;
  total: number;
  added: number;
  updated: number;
  kept: number;
  unscored: number;
  error: string | null;
  note: string | null;
  started_at: string | null;
  ended_at: string | null;
  started_by: "schedule" | "person" | null;
  unavailable: string | null;
}

export interface Tick {
  started_at: string;
  finished_at: string;
  outcome: "ran" | "skipped" | "failed";
  reason: string | null;
  busy_check: boolean | null;
  steps: TickSteps;
}

export interface Schedule {
  interval_hours: number;
  next_run_at: string | null;
  running: boolean;
  last: Tick | null;
}

export interface StatusChange {
  changed: string[];
  skipped: { asset_id: string; status: SuspectStatus | null }[];
}

// One accepted turn as the server stores it, with its suspect as a listing answers it.
export interface StoredTurn {
  turn: Turn;
  bulk: boolean;
  suspect: Suspect;
}

// The unpair route's answer: a skipped id had no pair link.
export interface UnpairResult {
  changed: string[];
  skipped: string[];
}

export interface FixedFace {
  face_id: string;
  named: boolean;
  journaled: boolean;
}

export interface FixedAsset {
  asset_id: string;
  width: number;
  height: number;
  edits_fingerprint: string;
  edited: boolean;
  change_id: number;
  current_change_id: number;
  ready_at: string | null;
  redraw_expired: boolean;
  ready: boolean;
  faces: FixedFace[];
  face_count: number;
  named_face_count: number;
  journaled_face_count: number;
}

export interface FixedPage {
  total: number;
  assets: FixedAsset[];
}

export type JobOutcome = "pending" | "sent" | "refused" | "unknown" | "simulated";

export interface JobRequest {
  id: number;
  held_id: string;
  created_at: string;
  name: string;
  asset_ids: string[];
  mode: MergeMode;
  immich_version: string | null;
  outcome: JobOutcome;
  detail: string | null;
}

export interface DetectionState {
  running: boolean | null;
  last_request_at: string | null;
  warn: boolean;
}

export type DuplicateChoice = "same" | "different" | "skip";

export interface DuplicatesDocument {
  run: string | null;
  state: "idle" | "running" | "finished" | "stopped" | "failed";
  done: number;
  total: number;
  queued: number;
  skipped: Record<string, number>;
  error: string | null;
  started_at: string | null;
  ended_at: string | null;
  limit: number;
  same: number;
  different: number;
  skip: number;
  revised: number;
  exportable: number;
  waiting: number;
}

export interface DuplicatePair {
  first: string;
  second: string;
  first_size: [number, number];
  second_size: [number, number];
}

export interface EngineVerdict {
  outcome: "same" | "different" | "unsure";
  score: number;
}

export interface DuplicateResult {
  first: string;
  second: string;
  answer: DuplicateChoice;
  category: string | null;
  verdicts: Record<string, EngineVerdict> | null;
}

export type StepId = "setup" | "jobs" | "analyze" | "orientation" | "duplicates" | "people";
export type StepState = "ready" | "attention" | "busy" | "unknown" | "not_built";
export type CheckState = "pass" | "fail" | "unknown" | "later";

export interface PipelineLink {
  label: string;
  href: string;
}

export interface PipelineCheck {
  key: string;
  title: string;
  state: CheckState;
  detail: string;
  needed_by: StepId[];
  required_by: StepId[];
  fix: PipelineLink | null;
  missing: string[];
  use: string;
}

export interface PipelineQueue {
  name: string;
  active: number;
  waiting: number;
  held: number;
  paused: boolean;
  busy: boolean;
}

export interface PipelineStep {
  id: StepId;
  title: string;
  state: StepState;
  detail: string;
  work: string | null;
  link: PipelineLink | null;
}

export interface Session {
  required: boolean;
  signed_in: boolean;
  name: string | null;
}

export interface Pipeline {
  checks: PipelineCheck[];
  queues: PipelineQueue[] | null;
  queues_error: string | null;
  queues_url: string | null;
  steps: PipelineStep[];
}
