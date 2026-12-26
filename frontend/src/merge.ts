import { isNamed } from "./logic";
import type { ActiveRun, Candidate, DetectionState, FoundBy, HeldRun, MergeKind, MergeOutcome, MergeRequest, MergeRun, RunPerson, ScanResult, SearchResult, Status, UndoRun } from "./types";

const number = new Intl.NumberFormat("en-US");
const SHOWN_ITEMS = 5;

export function formatCount(count: number): string {
  return number.format(count);
}

export function plural(count: number, one: string, many: string): string {
  return `${formatCount(count)} ${count === 1 ? one : many}`;
}

export function queueChange(result: { added: number; updated: number; kept: number }): string {
  return `${result.added} added, ${result.updated} updated, ${result.kept} kept`;
}

export function scanNote(result: ScanResult): string {
  const parts = [`Duplicate scan: ${plural(result.pairs, "pair", "pairs")}, ${queueChange(result)}.`];
  if (result.unscored > 0) parts.push(`Not scored, so no proposed turn: ${plural(result.unscored, "pair", "pairs")}.`);
  if (result.error !== null) parts.push(`First failure: ${result.error}`);
  return parts.join(" ");
}

export function searchNote(result: SearchResult, label = "Smart search"): string {
  return `${label}: ${plural(result.results, "result", "results")}, ${queueChange(result)}, ${result.rejected} ${result.rejected === 1 ? "is not an image" : "are not images"} the tab can turn.`;
}

export function peopleAndFaces(people: number, faces: number): string {
  return [people > 0 ? plural(people, "person", "people") : null, faces > 0 ? plural(faces, "face", "faces") : null].filter((part) => part !== null).join(" and ");
}

export interface Chosen {
  people: Candidate[];
  faces: Candidate[];
}

export function split(chosen: readonly Candidate[]): Chosen {
  return { people: chosen.filter((candidate) => candidate.kind === "person"), faces: chosen.filter((candidate) => candidate.kind === "face") };
}

// "N people (F faces) and L loose faces", where F is every face the people hold.
export function requestSummary(chosen: readonly Candidate[]): string {
  const { people, faces } = split(chosen);
  const held = people.reduce((sum, candidate) => sum + candidate.face_count, 0);
  const parts = [
    people.length > 0 ? `${plural(people.length, "person", "people")} (${plural(held, "face", "faces")})` : null,
    faces.length > 0 ? plural(faces.length, "loose face", "loose faces") : null,
  ].filter((part) => part !== null);
  return parts.join(" and ");
}

export interface MergeModeInfo {
  dryRun: boolean;
  // Why the run is a dry run, else null.
  reason: string | null;
  // Whether a live run can assign loose faces.
  // A dry run needs no permission.
  canAssignFaces: boolean;
  // Why a live merge is refused, else null.
  // A dry run is never blocked, since it sends nothing to Immich.
  blocked: string | null;
}

export const grants = (permissions: readonly string[] | null, permission: string): boolean =>
  permissions !== null && (permissions.includes("all") || permissions.includes(permission));

function versionSubject(version: string | null): string {
  return version === null ? "The Immich version could not be read, so it cannot be checked against" : `Immich ${version} is outside`;
}

export function untestedReason(version: string | null, check: Status["version_check"], consequence: string, remedy: string): string {
  const range = `${check.tested_lowest} to ${check.tested_highest}`;
  return `${versionSubject(version)} the range this release was tested on (${range}), so ${consequence}. ${remedy}`;
}

export const keyUnknown = (status: Status): boolean => !status.key.present || status.key.permissions === null;

export const DRY_RUN_REASON = "Dry run is on in Settings, This tool.";

export function unknownKeyBlock(status: Status, permissions: string, consequence: string): string {
  const cause = status.key.present
    ? `The API key's permissions could not be read, so whether it holds ${permissions} is unknown`
    : "No API key is set (set IMMICH_API_KEY or IMMICH_API_KEY_FILE)";
  return `${cause}, so ${consequence} until that is resolved. Turn dry run on in Settings, This tool, to simulate meanwhile.`;
}

// The server decides the mode at the start of a run, so this only announces it in advance.
// It blocks where the key is unknown with dry run off, since a re-read of the permissions at run start may then run live.
export function mergeMode(status: Status): MergeModeInfo {
  const { permissions } = status.key;
  const settingsDryRun = status.settings.dry_run;
  const unknown = !settingsDryRun && keyUnknown(status);
  const dryRun = settingsDryRun || (!unknown && !grants(permissions, "person.merge"));
  let reason: string | null = null;
  if (settingsDryRun) reason = DRY_RUN_REASON;
  else if (dryRun) reason = "The API key lacks person.merge.";
  const check = status.version_check;
  const remedy = "Turn dry run on in Settings, This tool, to simulate, or set IMMICHMERGE_ALLOW_UNTESTED_VERSION=true to merge anyway.";
  let blocked: string | null = null;
  if (unknown) {
    blocked = unknownKeyBlock(status, "person.merge", "merging is off");
  } else if (!dryRun && !check.merge_allowed) {
    blocked = untestedReason(status.immich.version, check, "merging is off", remedy);
  }
  return { dryRun, reason, canAssignFaces: dryRun || unknown || grants(permissions, "face.update"), blocked };
}

// The button text.
// Loose faces the key cannot assign are not part of what it promises.
export function confirmLabel(mode: MergeModeInfo, chosen: readonly Candidate[]): string {
  if (mode.dryRun) return "Simulate merge";
  if (mode.blocked !== null) return "Merge";
  const { people, faces } = split(chosen);
  const what = peopleAndFaces(people.length, mode.canAssignFaces ? faces.length : 0);
  return what === "" ? "Merge" : `Merge ${what}`;
}

export function confirmTitle(blocked: string | null, dryRun: boolean, sending: boolean, detectionRead: boolean): string {
  if (blocked !== null) return blocked;
  if (sending) return "The merge is being started";
  if (!detectionRead) return "Waiting to read the face detection queue before the merge can start";
  if (dryRun) return "Simulate this merge. Nothing is sent to Immich, and the run is only recorded.";
  return "Send this merge to Immich. Dry run is off.";
}

export function mergeLabel(chosen: readonly Candidate[], anchorName: string): string {
  if (chosen.length === 0) return "Merge selected";
  const { people, faces } = split(chosen);
  return `Merge ${peopleAndFaces(people.length, faces.length)} -> ${anchorName}`;
}

export interface AnchorChange {
  name: string | null;
  hide: boolean;
}

export function buildRequest(anchorId: string, chosen: readonly Candidate[], mode: MergeModeInfo, change?: AnchorChange, foundBy?: FoundBy): MergeRequest {
  const { people, faces } = split(chosen);
  const request: MergeRequest = {
    anchor_id: anchorId,
    person_ids: people.map((candidate) => candidate.id),
    face_ids: mode.canAssignFaces ? faces.map((candidate) => candidate.id) : [],
  };
  const name = change?.name?.trim() ?? "";
  if (name !== "") request.name = name;
  if (change?.hide === true) request.hide = true;
  if (foundBy !== undefined) request.found_by = foundBy;
  return request;
}

export function changeText(change: AnchorChange | undefined, dryRun: boolean): string | null {
  const name = change?.name?.trim() ?? "";
  const parts = [...(name !== "" ? [`named "${name}"`] : []), ...(change?.hide === true ? ["hidden in Immich too"] : [])];
  if (parts.length === 0) return null;
  return dryRun ? `Simulated: afterwards the target would be ${parts.join(" and ")}.` : `Afterwards the target will be ${parts.join(" and ")}.`;
}

// A dry run sends nothing, and an unreadable key is already reported by the merge's own refusal.
export function changeBlock(status: Status, mode: MergeModeInfo): string | null {
  if (mode.dryRun || mode.blocked !== null || grants(status.key.permissions, "person.update")) return null;
  return "The API key lacks person.update, which naming or hiding the target needs.";
}

// The tail of an id, which tells ids apart where the head is a shared prefix.
export function shortId(id: string): string {
  return id.slice(-6);
}

export function candidateLabel(candidate: Candidate): string {
  if (candidate.kind === "face") return "Loose face";
  return isNamed(candidate) ? (candidate.name ?? "") : "Unnamed person";
}

// What a report row shows for an id: the label and the face behind the thumbnail, or null for none.
// The grid's candidate answers first, as in a live run; the person the run recorded answers when the grid has none.
export function reportEntry(
  id: string,
  kind: MergeKind,
  lookup: ReadonlyMap<string, Candidate>,
  recorded: readonly RunPerson[] | undefined,
): { label: string; face: string | null } {
  if (kind === "face") return { label: "Loose face", face: id };
  if (kind === "anchor") return { label: "Naming or hiding the anchor", face: null };
  const candidate = lookup.get(id);
  if (candidate) return { label: candidateLabel(candidate), face: candidate.best_face.id };
  const person = recorded?.find((item) => item.id === id);
  if (person) return { label: person.name ? person.name : "Unnamed person", face: person.feature_face_id };
  return { label: "Person", face: null };
}

export interface ListedWarning<K extends string = string> {
  key: K;
  text: string;
  // The first few labels, for the reviewer to recognize them.
  items: string[];
  more: number;
}

export function listedWarning<K extends string>(key: K, text: string, labels: readonly string[] = []): ListedWarning<K> {
  return { key, text, items: labels.slice(0, SHOWN_ITEMS), more: Math.max(0, labels.length - SHOWN_ITEMS) };
}

export interface MergeWarning extends ListedWarning<"co-occurrence" | "close-to-other" | "named" | "hidden" | "out-of-view" | "no-face-update"> {
  count: number;
}

const itemLabel = (candidate: Candidate): string => `${candidateLabel(candidate)} (${shortId(candidate.id)})`;

function warning(
  key: MergeWarning["key"],
  text: (count: number) => string,
  found: readonly Candidate[],
  label: (candidate: Candidate) => string = itemLabel,
): MergeWarning | null {
  if (found.length === 0) return null;
  const labels = found.map(label);
  return { ...listedWarning(key, text(found.length), labels), count: found.length };
}

// `hiddenSelected` holds the selected candidates that the slider or a filter hides, which a merge leaves out.
export function mergeWarnings(chosen: readonly Candidate[], hiddenSelected: readonly Candidate[], mode: MergeModeInfo): MergeWarning[] {
  const { people, faces } = split(chosen);
  const found = [
    warning(
      "co-occurrence",
      (count) => `${plural(count, "selected candidate shares", "selected candidates share")} a photo with the anchor, so they may be a different person.`,
      chosen.filter((candidate) => candidate.co_occurrence > 0),
    ),
    warning(
      "close-to-other",
      (count) => `${plural(count, "selected candidate is", "selected candidates are")} also close to another named person, so they may be that person.`,
      chosen.filter((candidate) => candidate.also_close_to !== null),
      (candidate) => `${itemLabel(candidate)}, also close to ${candidate.also_close_to?.name}`,
    ),
    warning(
      "named",
      (count) =>
        `${plural(count, "named person is", "named people are")} among the sources. Immich keeps the anchor's name and copies a source's name only where the anchor has none.`,
      people.filter(isNamed),
    ),
    warning(
      "hidden",
      (count) => `${plural(count, "selected candidate is", "selected candidates are")} hidden in Immich.`,
      chosen.filter((candidate) => candidate.is_hidden),
    ),
    warning(
      "out-of-view",
      (count) => `${plural(count, "selected candidate is", "selected candidates are")} hidden by the slider or a filter and not included. They stay selected.`,
      hiddenSelected,
    ),
  ];
  if (!mode.canAssignFaces) {
    found.push(
      warning(
        "no-face-update",
        (count) => `${plural(count, "loose face", "loose faces")} cannot be assigned with this API key, which lacks face.update. Confirming merges the people only.`,
        faces,
      ),
    );
  }
  return found.filter((item) => item !== null);
}

export function detectionWarning(state: DetectionState | null): ListedWarning<"detection"> | null {
  if (state === null || !state.warn) return null;
  const deletes = "A detection deletes every machine-learning face on a photo that a new box does not overlap, which can include faces this merge moves.";
  const text =
    state.running === true
      ? `Immich's queue status shows face detection running. ${deletes} Waiting until the queue is idle is safest.`
      : `The admin key cannot read Immich's queues, and this tool last requested face detection ${state.last_request_at === null ? "within the hour" : `at ${new Date(state.last_request_at).toLocaleString()}`}, so it may still be running. ${deletes} Waiting an hour after the request is safest.`;
  return listedWarning("detection", text);
}

export const isHeldRun = (run: ActiveRun): run is HeldRun => run.run_id === null;

export const heldRunName = (run: HeldRun): string => `${/^[aeiou]/i.test(run.work) ? "An" : "A"} ${run.work}`;

export function activeRunName(run: ActiveRun): string {
  if (isHeldRun(run)) return heldRunName(run);
  if (run.kind === "merge") return "A workbench merge";
  if (run.kind === "merge_undo") return "A merge undo run";
  if (run.kind === "face_move") return "A face move";
  if (run.kind === "face_move_undo") return "A face move undo";
  return `An Orientation tab ${run.kind} run`;
}

const REASONS: Record<string, string> = {
  gone: "No longer exists",
  assigned_since: "Was given to a person since the search",
  stopped: "Not reached, the run was stopped",
  anchor_gone: "The anchor person no longer exists",
  earlier_failure: "Not reached, an earlier merge failed",
};

export function reasonText(reason: string): string {
  return REASONS[reason] ?? reason;
}

export function anchorUpdateText(run: MergeRun): string | null {
  const update = run.anchor_update;
  if (update === null || update === undefined) return null;
  const name = update.sent ? update.sent.name : update.name;
  const hide = update.sent ? update.sent.hide : update.hide;
  const past = [...(name ? [`named "${name}"`] : []), ...(hide ? ["hidden in Immich"] : [])].join(" and ");
  const noun = name && hide ? "Naming and hiding" : name ? "Naming" : "Hiding";
  const dropped = (update.dropped ?? []).map((item) => DROPPED[item.reason] ?? `The ${item.field} was left out.`);
  const main = ((): string => {
    switch (update.status) {
      case "sent":
        return `The anchor was ${past}.`;
      case "would_send":
        return `Simulated: the anchor would be ${past}.`;
      case "unchanged":
        return "Nothing was sent to the anchor.";
      case "failed":
        return `${noun} the anchor failed, so it was not changed.`;
      case "unverified":
        if (update.sent === null) return "Immich accepted the update, but reading the anchor back shows none of it took effect, so the anchor was not changed.";
        return `${noun} the anchor was sent, but it may or may not have been applied. Look at the anchor in Immich.`;
      case "not_attempted":
        return "The anchor was not named or hidden, the run ended before it.";
      case "pending":
        return run.state === "running" ? `The anchor will be ${past || "updated"} after the merge.` : "The anchor may or may not have been updated, the run was interrupted. Look at it in Immich.";
    }
  })();
  return [main, ...dropped].join(" ");
}

const DROPPED: Record<string, string> = {
  named_since: "The name was left out, the anchor was named in Immich after the merge began.",
  hidden_since: "Hiding was left out, the anchor was hidden in Immich after the merge began.",
  already_hidden: "Hiding was left out, the anchor was hidden already.",
};

// A run with no people and no faces only names or hides its anchor.
export const isUpdateOnly = (run: MergeRun): boolean => run.totals.people === 0 && run.totals.faces === 0 && Boolean(run.anchor_update);

// The undo of such a run has nothing to recreate or release.
export const isUpdateOnlyUndo = (run: UndoRun): boolean => run.totals.people + run.totals.faces + run.totals.loose_faces === 0;

// What such a run does or did, in place of the counts of a merge.
export function updateOnlyText(run: MergeRun, anchorName: string): string {
  const update = run.anchor_update;
  if (!update) return "";
  const { name, hide } = update.sent ?? update;
  const who = name || anchorName;
  const both = Boolean(name && hide);
  const done = both ? `Named and hid ${who}` : name ? `Named ${who}` : `Hid ${who}`;
  const past = both ? "named and hidden" : name ? "named" : "hidden";
  const verb = both ? "name and hide" : name ? "name" : "hide";
  const simulated = run.mode === "dry_run";
  const text = ((): string => {
    switch (update.status) {
      case "sent":
        return done;
      case "would_send":
        return `${who} would be ${past}`;
      case "unchanged":
        return simulated ? `nothing would be changed on ${who}` : `Nothing was changed on ${who}`;
      case "failed":
        return `Could not ${verb} ${who}`;
      case "unverified":
        return update.sent === null ? `Could not ${verb} ${who}` : `${who} may or may not have been ${past}`;
      case "not_attempted":
        return `${who} was not ${both ? "named or hidden" : past}`;
      case "pending":
        if (run.state !== "running") return `${who} may or may not have been ${past}`;
        return `${both ? "Naming and hiding" : name ? "Naming" : "Hiding"} ${who}`;
    }
  })();
  return simulated ? `Simulated: ${text}` : text;
}

// What the undo of such a run did, which its totals cannot say.
export function updateOnlyUndoText(run: UndoRun, anchorName: string): string {
  const { name, hidden } = run.anchor;
  const simulated = run.mode === "dry_run";
  const text = ((): string => {
    if (run.state === "running") return `Undoing the change to ${anchorName}`;
    if (name === "failed" || hidden === "failed") return `Could not undo the change to ${anchorName}`;
    if (name === "pending" || hidden === "pending") return `The change to ${anchorName} was not fully undone`;
    const cleared = name === "restored";
    const shown = hidden === "restored";
    if (simulated) {
      if (cleared && shown) return `the name of ${anchorName} would be cleared and the person unhidden`;
      if (cleared) return `the name of ${anchorName} would be cleared`;
      return shown ? `${anchorName} would be unhidden` : `nothing would be changed on ${anchorName}`;
    }
    if (cleared && shown) return `Cleared the name and unhid ${anchorName}`;
    if (cleared) return `Cleared the name of ${anchorName}`;
    return shown ? `Unhid ${anchorName}` : `Nothing was changed on ${anchorName}`;
  })();
  return simulated ? `Simulated: ${text}` : text;
}

export function isRunning(run: MergeRun): boolean {
  return run.state === "running";
}

const verb = (run: MergeRun): string => (run.mode === "dry_run" ? "Simulating" : "Merging");

export function runCounts(run: MergeRun, allFaces = false): string {
  const { done, totals } = run;
  return [
    `${formatCount(done.people_merged)} of ${plural(totals.people, "person", "people")}`,
    allFaces || totals.faces > 0 ? `${formatCount(done.faces_assigned)} of ${plural(totals.faces, "face", "faces")}` : null,
  ]
    .filter((part) => part !== null)
    .join(", ");
}

// "Merging chunk 2 of 3: 50 of 120 people, 0 of 12 faces".
export function progressText(run: MergeRun, anchorName: string): string {
  if (isUpdateOnly(run)) return updateOnlyText(run, anchorName);
  const { chunk } = run;
  const where = chunk.count > 0 && chunk.index > 0 ? ` chunk ${chunk.index} of ${chunk.count}` : "";
  return `${verb(run)}${where}: ${runCounts(run, true)}`;
}

// Settled ids over all ids, so a failed id moves the bar like a merged one.
export function progressFraction(run: MergeRun): number {
  const total = run.totals.people + run.totals.faces;
  if (total === 0) return 1;
  return Math.min(1, (run.merged.length + run.failed.length) / total);
}

export type Tone = "good" | "attention";

const HEADLINES: Record<string, string> = {
  completed: "merge completed",
  simulated: "merge completed",
  partial: "merge finished, some people or faces were left out",
  stopped: "merge was stopped before it finished",
  failed: "merge failed",
  interrupted: "merge was interrupted before it finished",
};

export function headline(run: MergeRun, anchorName: string): string {
  if (isUpdateOnly(run)) return updateOnlyText(run, anchorName);
  const text = HEADLINES[run.outcome ?? "failed"] ?? "merge ended";
  return run.mode === "dry_run" ? `Simulated ${text}` : `${text.charAt(0).toUpperCase()}${text.slice(1)}`;
}

export function toneOf(run: MergeRun): Tone {
  return run.outcome === "completed" || run.outcome === "simulated" ? "good" : "attention";
}

// The one line above the grid after a run.
export function bannerText(run: MergeRun, anchorName: string): string {
  if (isUpdateOnly(run)) return updateOnlyText(run, anchorName);
  const { done } = run;
  const simulated = run.mode === "dry_run";
  if (run.outcome === "completed" || run.outcome === "simulated") {
    const what = peopleAndFaces(done.people_merged, done.faces_assigned) || "nothing";
    return simulated ? `Simulated: ${what} would be merged into ${anchorName}` : `Merged ${what} into ${anchorName}`;
  }
  const leads: Record<string, string> = { partial: "Merge finished with problems", stopped: "Merge stopped", interrupted: "Merge interrupted" };
  const lead = leads[run.outcome ?? "failed"] ?? "Merge failed";
  return `${simulated ? "Simulated: " : ""}${lead}: ${runCounts(run)} ${simulated ? "simulated" : "merged"}`;
}

// A live run moved ids, so the merged ones leave the selection.
// A dry run moved nothing and keeps it.
export function pruneMerged(selected: ReadonlySet<string>, run: MergeRun): Set<string> {
  const next = new Set(selected);
  if (run.mode !== "live") return next;
  for (const item of run.merged) next.delete(item.id);
  return next;
}

const OUTCOMES: Record<string, string> = {
  completed: "Completed",
  simulated: "Simulated",
  partial: "Partial",
  stopped: "Stopped",
  failed: "Failed",
  interrupted: "Interrupted",
};

// The outcome word alone, for a list of runs.
export function outcomeLabel(run: { outcome: MergeOutcome | null }): string {
  return run.outcome === null ? "Running" : (OUTCOMES[run.outcome] ?? run.outcome);
}
