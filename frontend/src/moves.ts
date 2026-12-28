import { formatCount, grants, keyUnknown, plural, unknownKeyBlock, untestedReason, type Tone } from "./merge";
import type { ActiveRun, FaceMoveReason, FaceMoveRun, FaceMoveUndoRun, MergeMode, MoveWriteKind, OutlierFace, OutlierOrder, OtherPerson, RestoreStatus, Status, UndoHolding } from "./types";

export const OUTLIER_PAGE = 500;
export const OUTLIER_MAX = 5000;
export const MOVE_MAX = 500;
export const CONFIRM_CHUNK = 500;
export const MOVE_KIND = "face_move";
export const MOVE_UNDO_KIND = "face_move_undo";

export function outliersUrl(personId: string, order: OutlierOrder, limit: number, confirmed: boolean): string {
  const params = new URLSearchParams({ order, limit: String(limit), confirmed: String(confirmed) });
  return `/api/people/${encodeURIComponent(personId)}/outliers?${params.toString()}`;
}

export const otherDistance = (other: OtherPerson): number => other.typical_distance ?? other.distance;

export const closerToOther = (face: OutlierFace): boolean =>
  face.own_distance !== null && face.other !== null && face.other.typical_distance !== null && face.other.typical_distance < face.own_distance;

export function describeFace(face: OutlierFace): string {
  const parts = [face.own_distance === null ? "no other face to compare with" : `distance ${face.own_distance.toFixed(2)} from this person's other faces`];
  if (face.other !== null) parts.push(`nearest other person ${face.other.name} at ${otherDistance(face.other).toFixed(2)}`);
  if (closerToOther(face)) parts.push(`closer to ${face.other?.name ?? ""} than to this person`);
  if (face.confirmed) parts.push("confirmed as this person");
  return `Face, ${parts.join(", ")}`;
}

export function ownSentence(face: OutlierFace, person: string, k: number): string {
  if (face.own_distance === null) return `${person === "this person" ? "This person" : person} has no other face to compare with.`;
  return `On average ${face.own_distance.toFixed(2)} from ${person}'s ${k === 1 ? "1 other face" : `${formatCount(k)} closest faces`}.`;
}

export function otherSentence(other: OtherPerson): string {
  return other.typical_distance === null
    ? `${other.distance.toFixed(2)} from ${other.name}'s closest face.`
    : `On average ${other.typical_distance.toFixed(2)} from ${other.name}'s closest faces.`;
}

export interface Suggestion {
  other: OtherPerson;
  count: number;
}

export function suggestions(faces: readonly OutlierFace[]): Suggestion[] {
  const found = new Map<string, Suggestion>();
  for (const { other } of faces) {
    if (other === null) continue;
    const held = found.get(other.person_id);
    if (held) held.count += 1;
    else found.set(other.person_id, { other, count: 1 });
  }
  return [...found.values()].sort((a, b) => b.count - a.count);
}

export interface MoveModeInfo {
  dryRun: boolean;
  blocked: string | null;
}

const BLOCK_REMEDY = "Turn dry run on in Settings, This tool, to simulate.";

export type MoveTargetKind = "person" | "new" | "none";

const TARGET_PERMISSIONS: Record<MoveTargetKind, readonly string[]> = {
  person: ["face.update"],
  new: ["face.update", "person.create"],
  none: ["face.update", "person.create", "person.delete"],
};

// A key that lacks a permission does not downgrade a move to a dry run, as it does a merge.
export function moveMode(status: Status, target: MoveTargetKind): MoveModeInfo {
  if (status.settings.dry_run) return { dryRun: true, blocked: null };
  const needed = TARGET_PERMISSIONS[target];
  const named = needed.length > 2 ? `${needed.slice(0, -1).join(", ")}, and ${needed[needed.length - 1]}` : needed.join(" and ");
  if (keyUnknown(status)) return { dryRun: false, blocked: unknownKeyBlock(status, named, "moving faces is off") };
  const missing = needed.filter((name) => !grants(status.key.permissions, name));
  if (missing.length > 0) return { dryRun: false, blocked: `The API key lacks ${missing.join(", ")}, which moving faces needs. ${BLOCK_REMEDY}` };
  const check = status.version_check;
  if (check.merge_allowed) return { dryRun: false, blocked: null };
  const remedy = "Turn dry run on in Settings, This tool, to simulate, or set IMMICHMERGE_ALLOW_UNTESTED_VERSION=true to write anyway.";
  return { dryRun: false, blocked: untestedReason(status.immich.version, check, "writes to Immich are off", remedy) };
}

const MOVE_REASONS: Record<FaceMoveReason, string> = {
  gone: "No longer exists in Immich",
  moved_since: "Is no longer on this person, so it was left where it is",
  unverifiable: "Could not be checked in Immich, so it was left alone",
  stopped: "Not reached, the move was stopped",
  anchor_gone: "Not sent, the person it was on no longer exists",
  target_gone: "Not sent, the person it was to go to no longer exists",
  last_face: "Not sent, it would have left the person with no face",
  earlier_failure: "Not reached, an earlier step failed",
  not_moved: "The move did not take it",
  already_restored: "An earlier undo already returned it",
};

const UNDO_REASONS: Record<FaceMoveReason, string> = {
  gone: "No longer exists in Immich",
  moved_since: "Is not where the move put it, or may have been put back by hand, so it was left. Use Move to... to move it back.",
  unverifiable: "Could not be checked in Immich, so it was left alone",
  stopped: "Not reached, the undo was stopped",
  anchor_gone: "Not sent, the person it came from no longer exists",
  target_gone: "Not sent, the person it went to no longer exists",
  last_face: "Not sent, it would have left the person with no face",
  earlier_failure: "Not reached, an earlier step failed",
  not_moved: "The move did not take it, so there was nothing to undo",
  already_restored: "An earlier undo already returned it",
};

// A move to no person has no target to go back from, and Immich's face recognition can return a face before the undo does.
const UNASSIGN_UNDO_REASONS: Partial<Record<FaceMoveReason, string>> = {
  moved_since: "Was moved since, or may have been taken off again by hand, so it was left. If it is on a person now, Move to... there can move it back.",
  already_restored: "An earlier undo returned it, or it was already back on the person",
};

export const moveReason = (reason: FaceMoveReason, undo = false, unassign = false): string =>
  (undo && unassign ? UNASSIGN_UNDO_REASONS[reason] : undefined) ?? (undo ? UNDO_REASONS : MOVE_REASONS)[reason] ?? reason;

const COVER_TEXT: Record<RestoreStatus, string> = {
  pending: "was not reached",
  restored: "was put back",
  kept: "was kept",
  unchanged: "needed no change",
  changed_since: "was left as it is, since it changed after the move",
  maybe_moved: "was left as it is, since the move may or may not have changed it",
  later_merge: "was left as it is, since a later merge set it",
  not_restored: "is as Immich set it, since the face it showed did not come back",
  not_recorded: "was not put back, since it was not recorded",
  failed: "could not be put back",
};

export const coverText = (status: RestoreStatus): string => `The cover picture ${COVER_TEXT[status] ?? status}.`;

const WRITE_LABEL: Record<MoveWriteKind, string> = { face: "Face", new_person: "New person", feature_face: "Cover picture", holding: "Holding person" };

export const writeLabel = (kind: MoveWriteKind): string => WRITE_LABEL[kind] ?? kind;

export const isUnverified = (error: string): boolean => error.startsWith("unverified");

export function takenFaces(run: FaceMoveRun): ReadonlySet<string> {
  const writes = [...run.moved, ...run.in_flight, ...run.failed.filter((item) => isUnverified(item.error))];
  return new Set(writes.filter((item) => item.kind === "face").map((item) => item.id));
}

export function isMoveUndoable(run: FaceMoveRun): boolean {
  return run.mode === "live" && run.state === "done" && run.undo_run_id === null && takenFaces(run).size > 0;
}

export const isMoveResumable = (run: FaceMoveRun): boolean => isMoveUndoable(run) && run.unfinished_undo_id !== null;

export const HOLDING_NAME = "ImmichMerge holding";

interface HoldingRunLike {
  mode: MergeMode | null;
  holding: UndoHolding | null;
  failed: readonly { id: string; kind: string; error: string }[];
  in_flight?: readonly { id: string; kind: string }[];
}

// `left` is a holding person not confirmed gone, and `mayExist` one whose unanswered create gave no id.
export function holdingState({ mode, holding, failed, in_flight = [] }: HoldingRunLike): { left: "kept" | "unchecked" | null; mayExist: boolean } {
  if (holding === null || mode === "dry_run") return { left: null, mayExist: false };
  if (holding.id !== null) {
    if (holding.deleted === true) return { left: null, mayExist: false };
    return { left: holding.deleted === null && holding.delete_sent === true ? "unchecked" : "kept", mayExist: false };
  }
  const mayExist =
    failed.some((item) => item.id === "holding" && item.kind === "holding" && isUnverified(item.error)) || in_flight.some((item) => item.id === "holding" && item.kind === "holding");
  return { left: null, mayExist };
}

export const moveHoldingState = (run: FaceMoveRun): ReturnType<typeof holdingState> => holdingState({ ...run, holding: run.unassign ? (run.holding ?? null) : null });

export const facesMayBeHeld = (run: FaceMoveRun): boolean => moveHoldingState(run).left !== null && takenFaces(run).size > 0;

// The backend records a face that its re-read found on a person again as moved and as failed.
export function stillAssigned(run: FaceMoveRun): ReadonlySet<string> {
  if (!run.unassign) return new Set();
  const failed = new Set(run.failed.filter((item) => item.kind === "face").map((item) => item.id));
  return new Set(run.moved.filter((item) => failed.has(item.id)).map((item) => item.id));
}

export const isFaceRun = (run: ActiveRun): run is FaceMoveRun | FaceMoveUndoRun => run.kind === MOVE_KIND || run.kind === MOVE_UNDO_KIND;

const MOVE_HEADLINES: Record<string, string> = {
  completed: "Move completed",
  simulated: "Simulated move completed",
  partial: "Move finished, some faces were left where they are",
  stopped: "Move was stopped before it finished",
  failed: "Move failed",
  interrupted: "Move was interrupted before it finished",
};

const UNDO_HEADLINES: Record<string, string> = {
  completed: "Undo completed",
  simulated: "Simulated undo completed",
  partial: "Undo finished, some faces were left where they are",
  stopped: "Undo was stopped before it finished",
  failed: "Undo failed",
  interrupted: "Undo was interrupted before it finished",
};

// An undo that returned every face and failed only to put the cover picture back.
export const onlyCoverFailed = (run: FaceMoveRun | FaceMoveUndoRun): boolean =>
  run.kind === MOVE_UNDO_KIND && run.cover === "failed" && run.remaining === 0 && run.not_attempted.length === 0 && run.failed.every((item) => item.kind === "feature_face");

export function faceRunHeadline(run: FaceMoveRun | FaceMoveUndoRun): string {
  if (onlyCoverFailed(run) && run.outcome === "partial") return "Undo moved every face back, but the cover picture could not be put back";
  // A move to no person can be partial with every face sent, so "left where they are" would be untrue of it.
  if (run.kind === MOVE_KIND && run.outcome === "partial" && (facesMayBeHeld(run) || stillAssigned(run).size > 0)) return "Move finished, but some faces may not be unassigned";
  const text = (run.kind === MOVE_KIND ? MOVE_HEADLINES : UNDO_HEADLINES)[run.outcome ?? "failed"] ?? "The run ended";
  return run.mode === "dry_run" && !text.startsWith("Simulated") ? `Simulated: ${text.toLowerCase()}` : text;
}

export function faceRunTone(run: FaceMoveRun | FaceMoveUndoRun): Tone {
  return run.outcome === "completed" || run.outcome === "simulated" ? "good" : "attention";
}

export const faceRunDone = (run: FaceMoveRun | FaceMoveUndoRun): number => (run.kind === MOVE_KIND ? run.done.faces_moved : run.done.faces_returned);

export function faceRunCounts(run: FaceMoveRun | FaceMoveUndoRun): string {
  return `${formatCount(faceRunDone(run))} of ${plural(run.totals.faces, "face", "faces")}`;
}

export function faceRunProgress(run: FaceMoveRun | FaceMoveUndoRun): string {
  const verb = run.kind === MOVE_KIND ? (run.mode === "dry_run" ? "Simulating a move" : "Moving") : run.mode === "dry_run" ? "Simulating an undo" : "Undoing";
  return `${verb}: ${faceRunCounts(run)}`;
}

export function faceRunFraction(run: FaceMoveRun | FaceMoveUndoRun): number {
  if (run.totals.faces === 0) return run.state === "done" ? 1 : 0;
  return Math.min(1, faceRunDone(run) / run.totals.faces);
}
