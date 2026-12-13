// The Orientation tab's apply and undo confirmations, and the panel that follows their run (docs/DESIGN.md section 14, Apply).
import { useCallback, useState, type ReactNode } from "react";
import { ApiError, getJsonDetailed, immichLink, messageOf, postJson, suspectImageUrl } from "./api";
import { TILE, TileBadge, TileSheet } from "./ContactSheet";
import { useCurrentRunPolling, useMergePolling } from "./hooks";
import { CheckIcon, WarnIcon } from "./icons";
import { formatCount, grants, heldRunName, isHeldRun, keyUnknown, plural, reasonText, shortId, untestedReason } from "./merge";
import Modal, { buttonClass, primaryClass } from "./Modal";
import { describeEdits, photoLabel, rotation, type ReviewEntry } from "./SuspectCard";
import { useFaceSettings } from "./useFaceSettings";
import type { ActiveRun, OrientationRun, OrientationRunItem, Status, Suspect, Turn } from "./types";

export const EDIT_PERMISSIONS = ["asset.edit.get", "asset.edit.create", "asset.edit.delete"] as const;
const SHOWN_ITEMS = 5;
// Rows of a run's results drawn at once, the ones needing attention first.
export const RESULTS_SHOWN = 500;

// What a confirmation is asked for: the accepted turns, or the fixes to undo.
export type EditRequest = { kind: "apply"; entries: readonly ReviewEntry[] } | { kind: "undo"; suspects: readonly Suspect[] };

const requestSuspects = (request: EditRequest): Suspect[] => (request.kind === "apply" ? request.entries.map((entry) => entry.suspect) : [...request.suspects]);

export const requestIds = (request: EditRequest): string[] => requestSuspects(request).map((suspect) => suspect.asset_id);

export interface EditModeInfo {
  dryRun: boolean;
  // Why the run is a dry run, else null.
  reason: string | null;
  // Why a live run is refused, else null.
  // A dry run is never blocked, since it sends nothing to Immich.
  blocked: string | null;
}

const listOf = (names: readonly string[]): string => (names.length < 3 ? names.join(" and ") : `${names.slice(0, -1).join(", ")}, and ${names[names.length - 1]}`);

// The server decides the mode at the start of a run, by the same rules, so this only announces it.
export function editMode(status: Status): EditModeInfo {
  const settingsDryRun = status.settings.dry_run;
  const unknown = !settingsDryRun && keyUnknown(status);
  const missing = unknown ? [] : EDIT_PERMISSIONS.filter((permission) => !grants(status.key.permissions, permission));
  const dryRun = settingsDryRun || missing.length > 0;
  let reason: string | null = null;
  if (settingsDryRun) reason = "dry_run is true in config/settings.json.";
  else if (missing.length > 0) {
    reason = `The API key lacks ${listOf(missing)}.`;
    if (missing.includes("asset.edit.delete")) reason += " Without it a fix to a photo with no edits could never be undone, so no fix is made live.";
  }
  let blocked: string | null = null;
  if (unknown) {
    const cause = status.key.present
      ? `The API key's permissions could not be read, so whether it holds ${listOf(EDIT_PERMISSIONS)} is unknown`
      : "No API key is set (set IMMICH_API_KEY or IMMICH_API_KEY_FILE)";
    blocked = `${cause}, so turning photos is off until that is resolved. Set dry_run to true in config/settings.json to simulate meanwhile.`;
  } else if (!dryRun && !status.version_check.merge_allowed) {
    const remedy = "Set dry_run to true in config/settings.json to simulate, or set PEOPLEMERGE_ALLOW_UNTESTED_VERSION=true to turn photos anyway.";
    blocked = untestedReason(status.immich.version, status.version_check, "turning photos is off", remedy);
  }
  return { dryRun, reason, blocked };
}

// Whether the Immich version is 4.0.0 or later, where faces detected on an edited photo are stored in its unedited space.
// A version that cannot be read as major.minor.patch counts as earlier, the side that refuses, as the run takes it.
export function editedSpaceStored(version: string | null): boolean {
  const major = version === null ? null : /^\s*v?(\d+)\.\d+\.\d+\s*$/.exec(version);
  return major !== null && Number(major[1]) >= 4;
}

const holdsRotate = (suspect: Suspect): boolean => suspect.edits.some((edit) => edit.action === "rotate");

export interface EditWarning {
  key: "edits" | "pair" | "detection" | "edited-faces";
  text: string;
  items: string[];
  more: number;
}

function warning(key: EditWarning["key"], text: string, labels: readonly string[]): EditWarning {
  return { key, text, items: labels.slice(0, SHOWN_ITEMS), more: Math.max(0, labels.length - SHOWN_ITEMS) };
}

// `detection` is whether Immich's queue status shows face detection running, and null where it cannot be read.
export function editWarnings(request: EditRequest, mode: EditModeInfo, detection: boolean | null, version: string | null): EditWarning[] {
  const suspects = requestSuspects(request);
  const found: EditWarning[] = [];
  if (request.kind === "apply") {
    const edited = suspects.filter((suspect) => suspect.edits.length > 0);
    if (edited.length > 0) {
      found.push(
        warning(
          "edits",
          `${plural(edited.length, "photo has", "photos have")} other edits in Immich. The turn is added to them rather than replacing them.`,
          edited.map((suspect) => `${photoLabel(suspect)} (${describeEdits(suspect.edits)})`),
        ),
      );
    }
    // A live run turns the first copy of a pair, then refuses the second as partner fixed.
    const seen = new Set<string>();
    const seconds = suspects.filter((suspect) => {
      seen.add(suspect.asset_id);
      return suspect.pair_asset_id !== null && seen.has(suspect.pair_asset_id);
    });
    if (seconds.length > 0 && !mode.dryRun) {
      found.push(
        warning(
          "pair",
          `Both copies are accepted for ${plural(seconds.length, "duplicate pair", "duplicate pairs")}. The run turns the first copy and refuses the second as partner fixed. Where both copies are wrong, unpair the second once the first is fixed, then turn it.`,
          seconds.map(photoLabel),
        ),
      );
    }
  }
  if (detection === true) {
    found.push(
      warning(
        "detection",
        "Immich's queue status shows face detection running. A detection started from Immich's own menu is not tracked here, so the run cannot hold a photo back from it. Waiting until the queue is idle is safest.",
        [],
      ),
    );
  }
  if (editedSpaceStored(version)) {
    const rotated = suspects.filter((suspect) => holdsRotate(suspect) && suspect.face_count > 0);
    if (rotated.length > 0) {
      found.push(
        warning(
          "edited-faces",
          `${plural(rotated.length, "photo holds", "photos hold")} a rotate edit and faces. Any face Immich detected after that edit was detected on the edited photo. On Immich 4.0 and later the change still goes ahead.`,
          rotated.map(photoLabel),
        ),
      );
    }
  }
  return found;
}

export function confirmLabel(request: EditRequest, mode: EditModeInfo): string {
  const count = requestIds(request).length;
  if (request.kind === "apply") return `${mode.dryRun ? "Simulate" : "Apply"} ${plural(count, "turn", "turns")}`;
  return `${mode.dryRun ? "Simulate undoing" : "Undo"} ${plural(count, "fix", "fixes")}`;
}

export function requestBody(request: EditRequest): unknown {
  if (request.kind === "undo") return { asset_ids: requestIds(request) };
  return { items: request.entries.map((entry) => ({ asset_id: entry.suspect.asset_id, turn: entry.turn, edits_fingerprint: entry.suspect.edits_fingerprint })) };
}

export const isOrientationRun = (run: ActiveRun): run is OrientationRun => run.kind === "apply" || run.kind === "undo";

export interface SlotRefusal {
  text: string;
  attach: (() => void) | null;
  held: boolean;
}

export function slotRefusal(run: ActiveRun | null, onAttach: (run: OrientationRun) => void): SlotRefusal {
  if (run === null) return { text: "The run that held the slot has ended, so confirming again may start this one.", attach: null, held: false };
  if (isOrientationRun(run)) return { text: `An Orientation tab ${run.kind} run is active, so no other can start until it ends.`, attach: () => onAttach(run), held: false };
  if (isHeldRun(run)) return { text: `${heldRunName(run)} is active, so no photo can be turned until it ends.`, attach: null, held: true };
  return { text: "A workbench merge is running, so no photo can be turned until it ends.", attach: null, held: false };
}

// Names the run that holds the slot, from `GET /api/merge/current`, and hands an Orientation tab run to `onAttach`.
async function activeRunText(onAttach: (run: OrientationRun) => void): Promise<SlotRefusal> {
  try {
    return slotRefusal(await getJsonDetailed<ActiveRun>("/api/merge/current"), onAttach);
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return slotRefusal(null, onAttach);
    return { text: `The active run could not be read: ${messageOf(error)}`, attach: null, held: false };
  }
}

function SheetTile({ suspect, turn }: { suspect: Suspect; turn: 0 | Turn }) {
  return (
    <>
      <img
        src={suspectImageUrl(suspect)}
        alt={turn === 0 ? photoLabel(suspect) : `${photoLabel(suspect)} turned ${turn}° clockwise`}
        width={TILE}
        height={TILE}
        decoding="async"
        draggable={false}
        className="block h-full w-full object-contain"
        style={{ transform: rotation(turn) }}
      />
      {turn !== 0 && <TileBadge>{turn}°</TileBadge>}
    </>
  );
}

const sheetKey = (entry: { suspect: Suspect }): string => entry.suspect.asset_id;
const sheetTile = (entry: { suspect: Suspect; turn: 0 | Turn }): ReactNode => <SheetTile suspect={entry.suspect} turn={entry.turn} />;

interface ConfirmProps {
  request: EditRequest;
  // Null while the status is still being read, which holds the confirmation back.
  status: Status | null;
  // The run to follow: the one the request started, or an Orientation tab run that already held the slot.
  onStarted: (run: OrientationRun) => void;
  onCancel: () => void;
}

export function EditConfirm({ request, status, onStarted, onCancel }: ConfirmProps) {
  const [sending, setSending] = useState(false);
  const [refusal, setRefusal] = useState<SlotRefusal | null>(null);
  const onCurrent = useCallback((run: ActiveRun | null) => setRefusal(slotRefusal(run, onStarted)), [onStarted]);
  useCurrentRunPolling(refusal?.held === true, onCurrent);
  const settings = useFaceSettings();
  const queues = settings.data?.queues ?? null;
  const detection = queues === null ? null : queues.some((queue) => queue.name === "faceDetection" && queue.running);
  // The queue read decides the detection warning, so the run waits for it to answer or fail.
  const queueRead = settings.data !== null || settings.error !== null;
  const mode = status === null ? null : editMode(status);
  const count = requestIds(request).length;
  const apply = request.kind === "apply";

  const warnings = mode === null ? [] : editWarnings(request, mode, detection, status?.immich.version ?? null);
  const send = () => {
    setSending(true);
    setRefusal(null);
    postJson<OrientationRun>(`/api/orientation/${request.kind}`, requestBody(request)).then(onStarted, (error: unknown) => {
      if (error instanceof ApiError && error.status === 409) {
        void activeRunText(onStarted).then((found) => {
          setSending(false);
          setRefusal(found);
        });
        return;
      }
      setSending(false);
      setRefusal({ text: messageOf(error), attach: null, held: false });
    });
  };
  const sheet: { suspect: Suspect; turn: 0 | Turn }[] = apply
    ? request.entries.map((entry) => ({ suspect: entry.suspect, turn: entry.turn }))
    : request.suspects.map((suspect) => ({ suspect, turn: 0 }));
  const what = plural(count, "photo", "photos");

  return (
    <Modal
      title={apply ? "Confirm turns" : "Confirm undo"}
      onEscape={sending ? undefined : onCancel}
      footer={
        <>
          <button type="button" onClick={onCancel} disabled={sending} className={buttonClass}>
            Cancel
          </button>
          <button type="button" onClick={send} disabled={sending || mode === null || mode.blocked !== null || !queueRead} className={primaryClass}>
            {sending ? "Starting..." : mode === null ? "Reading the mode..." : !queueRead ? "Reading the queue..." : confirmLabel(request, mode)}
          </button>
        </>
      }
    >
      <p data-testid="edit-summary">
        {mode === null || mode.blocked !== null ? (
          <>
            {apply ? "Accepted to turn" : "Chosen to undo"}: <span className="font-semibold">{what}</span>.
          </>
        ) : apply ? (
          <>
            <span className="font-semibold">{what}</span> will be {mode.dryRun ? "simulated as turned" : "turned"} by the turn each card shows.
          </>
        ) : (
          <>
            The fix of <span className="font-semibold">{what}</span> will be {mode.dryRun ? "simulated as undone" : "undone"}, writing back the edits each had before it.
          </>
        )}
      </p>
      {mode === null ? (
        <p data-testid="edit-mode" className="text-muted">
          Reading whether this run is live or a dry run.
        </p>
      ) : mode.blocked !== null ? (
        <p role="alert" data-testid="edit-blocked" className="flex items-start gap-2 rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          <WarnIcon className="mt-0.5 h-4 w-4 shrink-0" />
          <span>
            <strong>Turning photos is off.</strong> {mode.blocked}
          </span>
        </p>
      ) : mode.dryRun ? (
        <p role="note" data-testid="edit-mode" data-mode="dry_run" className="flex items-start gap-2 rounded bg-warn-bg px-3 py-2 text-warn-fg">
          <WarnIcon className="mt-0.5 h-4 w-4 shrink-0" />
          <span>
            <strong>Dry run.</strong> {mode.reason} Nothing is sent to Immich, and the run is only recorded.
          </span>
        </p>
      ) : (
        <p data-testid="edit-mode" data-mode="live" className="text-muted">
          {apply ? "Each turn is sent to Immich as a rotate edit. The original files are never changed." : "Each photo's edits are sent to Immich as they were before its fix."}
        </p>
      )}
      {warnings.length > 0 && (
        <ul className="space-y-2" aria-label="Warnings" data-testid="edit-warnings">
          {warnings.map((item) => (
            <li key={item.key} data-warning={item.key} className="rounded bg-warn-bg px-3 py-2 text-warn-fg">
              <p className="flex items-start gap-2">
                <WarnIcon className="mt-0.5 h-4 w-4 shrink-0" />
                <span>{item.text}</span>
              </p>
              {item.items.length > 0 && (
                <p className="mt-1 pl-6 text-xs">
                  {item.items.join(", ")}
                  {item.more > 0 && `, and ${formatCount(item.more)} more`}
                </p>
              )}
            </li>
          ))}
        </ul>
      )}
      <TileSheet items={sheet} keyOf={sheetKey} tile={sheetTile} />
      {refusal !== null && (
        <div role="alert" data-testid="edit-refusal" className="space-y-2 rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          <p>{refusal.text}</p>
          {refusal.attach !== null && (
            <button type="button" onClick={refusal.attach} className={buttonClass}>
              Show its progress
            </button>
          )}
        </div>
      )}
    </Modal>
  );
}

// What each outcome of a run's item is called, by the run's kind where the two differ.
const OUTCOMES: Record<string, string> = {
  simulated: "Simulated",
  sent: "Sending",
  refused: "Refused by Immich",
  "not applied": "Not applied",
  unknown: "Unknown (may have landed)",
  mismatch: "Immich holds other edits",
  interrupted: "Interrupted (may have landed)",
  "pending redraw": "Waiting for Immich's redraw",
  "not a suspect": "Not a suspect",
  "no fix": "No fix to undo",
  "edited-space faces": "Faces in an edited space",
  "partner fixed": "Partner fixed",
  "detection pending": "Face detection pending",
  changed: "Edits changed",
  "read failed": "Read failed",
  "not attempted": "Not attempted",
};

export function outcomeLabel(item: OrientationRunItem, kind: OrientationRun["kind"]): string {
  if (item.outcome === null) return "Waiting";
  if (item.outcome === "verified") return kind === "apply" ? "Turned" : "Undone";
  return OUTCOMES[item.outcome] ?? item.outcome;
}

// Why a photo was not attempted. The run shares the merge run's reason codes, so a failure is named as a photo's, not a merge's.
const NOT_ATTEMPTED: Record<string, string> = {
  earlier_failure: "Not reached, an earlier photo failed",
  interrupted: "Not reached, the app stopped during the run",
};

export const outcomeDetail = (item: OrientationRunItem): string | null =>
  item.detail === null ? null : item.outcome === "not attempted" ? (NOT_ATTEMPTED[item.detail] ?? reasonText(item.detail)) : item.detail;

const isGood = (item: OrientationRunItem): boolean => item.outcome === "verified" || item.outcome === "simulated";
const isSettled = (item: OrientationRunItem): boolean => item.outcome !== null && item.outcome !== "sent";

export const runningRun = (run: OrientationRun | null): boolean => run !== null && run.state === "running";

export function runHeadline(run: OrientationRun): string {
  const total = run.totals.assets;
  const apply = run.kind === "apply";
  const simulated = run.mode === "dry_run";
  if (run.state === "running") {
    const verb = apply ? (simulated ? "Simulating turns" : "Turning photos") : simulated ? "Simulating undo" : "Undoing fixes";
    return `${verb}: ${formatCount(run.done)} of ${plural(total, "photo", "photos")}`;
  }
  const good = run.items.filter(isGood).length;
  const did = simulated ? (apply ? "Simulated turning" : "Simulated undoing the fix of") : apply ? "Turned" : "Undid the fix of";
  const sent = simulated ? ", nothing was sent to Immich" : "";
  switch (run.outcome) {
    case "completed":
    case "simulated":
      return `${did} ${total === 1 ? "the photo" : `all ${plural(total, "photo", "photos")}`}${sent}`;
    case "stopped":
      return `Stopped: ${did.toLowerCase()} ${formatCount(good)} of ${plural(total, "photo", "photos")}${sent}`;
    case "interrupted":
      return `Interrupted: ${did.toLowerCase()} ${formatCount(good)} of ${plural(total, "photo", "photos")}${sent}`;
    case "failed":
      return `Failed: ${did.toLowerCase()} ${formatCount(good)} of ${plural(total, "photo", "photos")}${sent}`;
    default:
      return `${did} ${formatCount(good)} of ${plural(total, "photo", "photos")}${sent}, ${plural(total - good, "needs", "need")} a look`;
  }
}

// "1 turned, 1 partner fixed": each outcome the run reached, with its count, in the order first reached.
export function outcomeCounts(run: OrientationRun): string {
  const counts = new Map<string, number>();
  for (const item of run.items) {
    if (!isSettled(item)) continue;
    const label = outcomeLabel(item, run.kind);
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  // A label is lowercased to run on in the sentence, except where it starts with the name Immich.
  const phrase = (label: string): string => (label.startsWith("Immich") ? label : `${label.charAt(0).toLowerCase()}${label.slice(1)}`);
  return [...counts].map(([label, count]) => `${formatCount(count)} ${phrase(label)}`).join(", ");
}

// The outcomes after which an accepted turn can be sent again as it stands: nothing was written, and its card is still current.
const RETRYABLE = new Set(["read failed", "pending redraw", "detection pending", "not attempted", "refused", "not applied"]);

// The assets whose accepted turn a live apply that ended has spent, by landing or by finding the card out of date.
export function spentTurns(run: OrientationRun): string[] {
  if (run.kind !== "apply" || run.mode !== "live" || run.state !== "done") return [];
  return run.items.filter((item) => item.outcome === null || !RETRYABLE.has(item.outcome)).map((item) => item.asset_id);
}

// The items to list: those needing attention first once the run ended, in run order within each.
export function shownItems(run: OrientationRun): OrientationRunItem[] {
  const items = run.state === "running" ? run.items : [...run.items.filter((item) => !isGood(item)), ...run.items.filter(isGood)];
  return items.slice(0, RESULTS_SHOWN);
}

// The note under a list shownItems cut short, saying which photos it holds.
export function shownNote(run: OrientationRun): string | null {
  const shown = Math.min(run.items.length, RESULTS_SHOWN);
  if (shown === run.items.length) return null;
  if (run.state === "running") return `The first ${formatCount(shown)} photos are listed.`;
  return `${formatCount(shown)} of ${plural(run.items.length, "photo", "photos")} are listed, the ones needing a look first.`;
}

interface PanelProps {
  run: OrientationRun;
  externalUrl: string | null;
  onState: (run: OrientationRun) => void;
  onClose: () => void;
}

// The tab's view of its apply or undo run: progress and Stop while it runs, then each photo's outcome.
export function RunPanel({ run, externalUrl, onState, onClose }: PanelProps) {
  const [stopping, setStopping] = useState(false);
  const [stopError, setStopError] = useState<string | null>(null);
  const running = run.state === "running";
  const onPolled = useCallback(
    (next: ActiveRun) => {
      if (isOrientationRun(next)) onState(next);
    },
    [onState],
  );
  const pollError = useMergePolling(running ? run.run_id : null, onPolled);
  const percent = run.totals.assets === 0 ? 100 : Math.round((Math.min(run.done, run.totals.assets) / run.totals.assets) * 100);
  const good = !running && (run.outcome === "completed" || run.outcome === "simulated");
  const stop = () => {
    setStopping(true);
    postJson<ActiveRun>(`/api/merge/${encodeURIComponent(run.run_id)}/stop`, {}).then(onPolled, (error: unknown) => {
      setStopping(false);
      setStopError(messageOf(error));
    });
  };
  const items = shownItems(run);
  const note = shownNote(run);
  const summary = outcomeCounts(run);
  const tone = running ? "text-fg" : good ? "bg-ok-bg text-ok-fg" : "bg-warn-bg text-warn-fg";
  return (
    <section
      aria-label="Orientation run"
      data-testid="orientation-run"
      data-state={run.state}
      data-kind={run.kind}
      data-outcome={run.outcome ?? ""}
      className="space-y-2 border-b border-line bg-panel px-3 py-2 text-sm"
    >
      <div className="flex flex-wrap items-center gap-3">
        <p role="status" aria-live="polite" data-testid="run-headline" className={`flex items-center gap-2 rounded px-2 py-1 font-semibold ${tone}`}>
          {!running && (good ? <CheckIcon className="h-4 w-4 shrink-0" /> : <WarnIcon className="h-4 w-4 shrink-0" />)}
          {runHeadline(run)}
        </p>
        {summary !== "" && (
          <p data-testid="run-summary" className="text-muted">
            {summary}
          </p>
        )}
        <div className="ml-auto flex items-center gap-2">
          {running ? (
            <button type="button" onClick={stop} disabled={stopping} className={buttonClass}>
              {stopping ? "Stopping..." : "Stop after this photo"}
            </button>
          ) : (
            <button type="button" onClick={onClose} className={buttonClass}>
              Close
            </button>
          )}
        </div>
      </div>
      {running && (
        <div
          role="progressbar"
          aria-label="Run progress"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={percent}
          data-testid="run-progress-bar"
          className="h-2 overflow-hidden rounded-full bg-raised ring-1 ring-line"
        >
          <div className="h-full bg-accent motion-safe:transition-[width]" style={{ width: `${percent}%` }} />
        </div>
      )}
      {run.mode === "dry_run" && run.dry_run_reason !== null && (
        <p data-testid="run-dry-run" className="text-xs text-muted">
          Dry run: {run.dry_run_reason} Nothing is sent to Immich.
        </p>
      )}
      {running && <p className="text-xs text-muted">The run keeps going if this page is closed. Stopping ends it after the photo in progress.</p>}
      {(run.error ?? stopError ?? pollError) !== null && (
        <p role="alert" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          {run.error ?? stopError ?? pollError}
        </p>
      )}
      {items.length > 0 && (
        <ul aria-label="Photos of the run" data-testid="run-items" className="max-h-48 divide-y divide-line overflow-y-auto rounded border border-line bg-surface">
          {items.map((item) => {
            const detail = outcomeDetail(item);
            const link = immichLink(externalUrl, `/photos/${item.asset_id}`);
            return (
              <li key={item.asset_id} data-testid="run-item" data-run-asset={item.asset_id} data-outcome={item.outcome ?? ""} className="flex items-start gap-3 px-2 py-1.5">
                <span className="w-20 shrink-0 font-mono text-xs text-muted" title={item.asset_id}>
                  {shortId(item.asset_id)}
                </span>
                <span
                  className={`shrink-0 rounded px-1.5 text-xs font-medium ${
                    isGood(item) ? "bg-ok-bg text-ok-fg" : isSettled(item) ? "bg-warn-bg text-warn-fg" : "bg-raised text-muted"
                  }`}
                >
                  {outcomeLabel(item, run.kind)}
                </span>
                <span className="min-w-0 flex-1 text-xs break-words">{detail}</span>
                {link !== null && (
                  <a
                    href={link}
                    target="_blank"
                    rel="noreferrer"
                    className="shrink-0 rounded px-1 text-xs font-medium text-accent hover:underline focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
                  >
                    Open in Immich
                  </a>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {note !== null && <p className="text-xs text-muted">{note}</p>}
    </section>
  );
}
