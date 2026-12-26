import { formatCount, plural, reasonText as mergeReasonText, shortId, type Tone } from "./merge";
import type { MergeKind, MergeRun, UndoFlight, UndoRun, UndoSkipped } from "./types";

export const UNDO_KIND = "merge_undo";

export function isUndoable(run: MergeRun): boolean {
  return run.kind === "merge" && run.mode === "live" && run.state === "done" && (run.undo_run_id ?? null) === null;
}

export const isResumable = (run: MergeRun): boolean => isUndoable(run) && (run.unfinished_undo_id ?? null) !== null;

export const leftOnTarget = (run: UndoRun): number => run.skipped.filter((item) => item.kind === "face" && item.reason === "restored_person_gone").length;

const REPEATABLE_KINDS = ["holding", "anchor", "feature_face"];

export function leftToResume(run: UndoRun): boolean {
  if (run.mode !== "live" || run.state !== "done") return false;
  if (run.outcome === "completed") return false;
  if (run.outcome !== "partial") return true;
  return run.failed.some((item) => REPEATABLE_KINDS.includes(item.kind)) || run.skipped.some((item) => item.reason === "maybe_returned");
}

export interface UndoScope {
  people: number;
  faces: number;
  anchorName: boolean;
  anchorHidden: boolean;
}

export const isUnverified = (error: string): boolean => error.startsWith("unverified");

export function undoScope(run: MergeRun): UndoScope {
  const failed = run.failed.filter((item) => item.kind === "person" || isUnverified(item.error));
  const planned = new Map<string, MergeKind>();
  for (const item of [...run.merged, ...(run.in_flight ?? []), ...failed]) planned.set(item.id, item.kind);
  const kinds = [...planned.values()];
  const update = run.anchor_update ?? undefined;
  const reached =
    update !== undefined &&
    (update.status === "sent" ||
      update.status === "unverified" ||
      (update.status === "pending" && (run.in_flight ?? []).some((item) => item.kind === "anchor")));
  const sent = reached ? (update?.sent ?? {}) : {};
  return {
    people: kinds.filter((kind) => kind === "person").length,
    faces: kinds.filter((kind) => kind === "face").length,
    anchorName: Boolean(sent.name),
    anchorHidden: Boolean(sent.hide),
  };
}

const LIMIT_TEXT: Record<string, string> = {
  birth_date: "birth date",
  is_favorite: "favorite flag",
  color: "color",
  feature_face: "feature face",
  anchor_birth_date: "the anchor's own birth date",
};

export function limitsText(codes: readonly string[]): string {
  return codes.map((code) => LIMIT_TEXT[code] ?? code).join(", ");
}

export const VERSION_ONE_LIMITS = Object.keys(LIMIT_TEXT);

export function scopeText(scope: UndoScope): string {
  const parts = [
    scope.people > 0 ? `recreate up to ${plural(scope.people, "person", "people")} and move their faces back` : null,
    scope.faces > 0 ? `return up to ${plural(scope.faces, "loose face", "loose faces")} to unassigned` : null,
    scope.anchorName ? "clear the name it gave the target, if the target still has it" : null,
    scope.anchorHidden ? "unhide the target, if it is still hidden" : null,
  ].filter((part) => part !== null);
  return parts.length === 0 ? "change nothing the merge recorded" : parts.join(" and ");
}

const REASONS: Record<string, string> = {
  not_merged: "Is not this merge's to undo, so it was left alone",
  moved_since: "Was moved since the merge, so it was left where it is",
  maybe_returned: "May never have moved back, or was put back by hand",
  unverifiable: "Could not be placed in Immich, so it was left alone",
  nothing_to_restore: "None of its faces are still on the anchor",
  run_ended: "The run ended before any of its faces moved back",
  already_restored: "An earlier undo already restored it",
  restored_person_gone: "The person its faces go back to was deleted or merged since, so those still on the target were left there",
  gone: "No longer exists",
};

export function reasonText(reason: string): string {
  return REASONS[reason] ?? mergeReasonText(reason);
}

export function skippedText(item: UndoSkipped): string {
  const reason = reasonText(item.reason);
  if (item.kind !== "person") return reason;
  if (item.removed_id) return `${reason}. It was recreated as ${shortId(item.removed_id)} and removed.`;
  return item.reason === "nothing_to_restore" ? `${reason}. It was not recreated.` : reason;
}

const ANCHOR_STATUS: Record<string, string> = {
  restored: "restored",
  unchanged: "unchanged",
  kept: "kept, the anchor had its own before the merge",
  changed_since: "kept, it has changed since the merge",
  later_merge: "kept, a later merge set it too",
  maybe_moved: "left as it is, an earlier undo may have changed it",
  not_restored: "left as Immich set it, no recorded cover is still on the anchor",
  not_recorded: "not restored, the merge's journal did not record it",
  failed: "could not be restored",
  pending: "not reached",
};

export const anchorStatusText = (status: string | undefined): string => (status === undefined ? "unknown" : (ANCHOR_STATUS[status] ?? status));

const FEATURE_STATUS: Record<string, string> = {
  restored: "feature face restored",
  not_restored: "feature face left to Immich, its recorded face was not restored",
  not_recorded: "feature face left to Immich, the journal did not record it",
  failed: "feature face could not be restored",
  unchanged: "feature face unchanged",
  changed_since: "feature face kept, it was changed in Immich since",
  pending: "feature face not reached",
};

export const featureStatusText = (status: string): string => FEATURE_STATUS[status] ?? status;

export const isUndoRunning = (run: UndoRun): boolean => run.state === "running";

const FLIGHT_VERB: Record<string, string> = { create: "created", delete: "deleted", update: "changed" };

export function flightText(item: UndoFlight): string | null {
  const verb = FLIGHT_VERB[item.action ?? (item.name ? "create" : "")];
  if (verb === undefined) return null;
  const subject = item.kind === "holding" ? "the holding person" : item.kind === "person" ? (item.name ? `a person named ${item.name}` : "a person") : "the person's cover or fields";
  return `${subject} may have been ${verb}`;
}

export function undoProgressText(run: UndoRun): string {
  const verb = run.mode === "dry_run" ? "Simulating undo" : "Undoing";
  if (nothingToCount(run)) return verb;
  const { done, totals } = run;
  const parts = [
    `${formatCount(done.people_restored)} of ${plural(totals.people, "person", "people")}`,
    `${formatCount(done.faces_restored)} of ${plural(totals.faces, "face", "faces")}`,
  ];
  if (totals.loose_faces > 0) parts.push(`${formatCount(done.loose_faces_released)} of ${plural(totals.loose_faces, "loose face", "loose faces")}`);
  return `${verb}: ${parts.join(", ")}`;
}

export function undoFraction(run: UndoRun): number {
  const total = run.totals.faces + run.totals.loose_faces;
  if (total === 0) return run.state === "done" ? 1 : 0;
  const failedFaces = run.failed.filter((item) => item.kind === "face").length;
  return Math.min(1, (run.done.faces_restored + run.done.loose_faces_released + failedFaces) / total);
}

const HEADLINES: Record<string, string> = {
  completed: "undo completed",
  simulated: "undo completed",
  partial: "undo finished, some people or faces were left as they are",
  stopped: "undo was stopped before it finished",
  failed: "undo failed",
  interrupted: "undo was interrupted before it finished",
};

const nothingToCount = ({ totals }: UndoRun): boolean => totals.people + totals.faces + totals.loose_faces === 0;

function undoEnding(run: UndoRun): string {
  if (run.outcome === "partial" && nothingToCount(run)) return leftToResume(run) ? "undo left something as it was, and is not finished" : "undo finished, something was left as it was";
  if (run.outcome === "partial" && leftToResume(run)) return "undo left some people or faces as they are, and is not finished";
  return HEADLINES[run.outcome ?? "failed"] ?? "undo ended";
}

export function undoHeadline(run: UndoRun): string {
  const text = undoEnding(run);
  return run.mode === "dry_run" ? `Simulated ${text}` : `${text.charAt(0).toUpperCase()}${text.slice(1)}`;
}

export function undoTone(run: UndoRun): Tone {
  return run.outcome === "completed" || run.outcome === "simulated" ? "good" : "attention";
}

export function undoCounts(run: UndoRun): string {
  if (nothingToCount(run)) return "";
  const { done, totals } = run;
  return [
    `${formatCount(done.people_restored)} of ${plural(totals.people, "person", "people")}`,
    totals.loose_faces > 0 ? `${formatCount(done.loose_faces_released)} of ${plural(totals.loose_faces, "loose face", "loose faces")}` : null,
  ]
    .filter((part) => part !== null)
    .join(", ");
}
