// The Orientation tab's apply and undo confirmations, and the panel that follows their run (ARCHITECTURE.md section 14, Apply).
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { ApiError, immichLink, messageOf, postJson, readCurrentRun, suspectImageUrl, turnItem } from "./api";
import { TILE, TileBadge, TileSheet } from "./ContactSheet";
import { useCurrentRunPolling } from "./hooks";
import { CheckIcon, WarnIcon } from "./icons";
import { followStart, inMode, UnknownStart } from "./lostStart";
import { DETECTION_UNREAD, DRY_RUN_REASON, formatCount, grants, activeRunName, isHeldRun, keyUnknown, listedWarning, plural, readsQueue, reasonText, shortId, unknownKeyBlock, untestedReason, type ListedWarning } from "./merge";
import Modal, { buttonClass, primaryClass } from "./Modal";
import { useStoppableRun } from "./RunParts";
import { describeEdits, photoLabel, rotation, type AcceptedEntry } from "./SuspectCard";
import type { AcceptedTurns } from "./useAcceptedTurns";
import { useFaceSettings } from "./useFaceSettings";
import type { ActiveRun, OrientationRun, OrientationRunItem, Status, Suspect, Turn } from "./types";
import { SteadyLabel, WarningList } from "./ui";

export const EDIT_PERMISSIONS = ["asset.edit.get", "asset.edit.create", "asset.edit.delete"] as const;
// Rows of a run's results drawn at once, the ones needing attention first.
export const RESULTS_SHOWN = 500;

// What a confirmation is asked for: the accepted turns, or the fixes to undo.
// A `compact` apply is one card's own, shown as the photo before and after the turn rather than as a contact sheet.
export type EditRequest = { kind: "apply"; entries: readonly AcceptedEntry[]; compact?: boolean } | { kind: "undo"; suspects: readonly Suspect[] };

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
  if (settingsDryRun) reason = DRY_RUN_REASON;
  else if (missing.length > 0) {
    reason = `The API key lacks ${listOf(missing)}.`;
    if (missing.includes("asset.edit.delete")) reason += " Without it a fix to a photo with no edits could never be undone, so no fix is made live.";
  }
  let blocked: string | null = null;
  if (unknown) {
    blocked = unknownKeyBlock(status, listOf(EDIT_PERMISSIONS), "turning photos is off");
  } else if (!dryRun && !status.version_check.merge_allowed) {
    const remedy = "Turn dry run on in Settings, This tool, to simulate, or set IMMICHMERGE_ALLOW_UNTESTED_VERSION=true to turn photos anyway.";
    blocked = untestedReason(status.immich.version, status.version_check, "turning photos is off", remedy);
  }
  return { dryRun, reason, blocked };
}

export type EditWarning = ListedWarning<"edits" | "pair" | "detection" | "detection-unread" | "edited-faces">;

// What Immich's queue status says of face detection: running, or unread where a read of it failed.
// Null is neither, so there is nothing to warn of.
export type DetectionRead = "running" | "unread" | null;

export function editWarnings(request: EditRequest, mode: EditModeInfo, detection: DetectionRead): EditWarning[] {
  const suspects = requestSuspects(request);
  const found: EditWarning[] = [];
  if (request.kind === "apply") {
    const edited = suspects.filter((suspect) => suspect.edits.length > 0);
    if (edited.length > 0) {
      found.push(
        listedWarning(
          "edits",
          `${plural(edited.length, "photo has", "photos have")} other edits in Immich. The turn is added to them rather than replacing them.`,
          edited.map((suspect) => `${photoLabel(suspect)} (${describeEdits(suspect.edits)})`),
        ),
      );
    }
    // A live run turns the first copy of a pair, then refuses the second as partner fixed.
    // Either copy's row may be the only one holding the link, so the links of the copies already seen count too.
    const seen = new Set<string>();
    const linked = new Set<string>();
    const seconds = suspects.filter((suspect) => {
      const second = linked.has(suspect.asset_id) || (suspect.pair_asset_id !== null && seen.has(suspect.pair_asset_id));
      seen.add(suspect.asset_id);
      if (suspect.pair_asset_id !== null) linked.add(suspect.pair_asset_id);
      return second;
    });
    if (seconds.length > 0 && !mode.dryRun) {
      found.push(
        listedWarning(
          "pair",
          `Both copies are accepted for ${plural(seconds.length, "duplicate pair", "duplicate pairs")}. The run turns the first copy and refuses the second as partner fixed. Where both copies are wrong, unpair the second once the first is fixed, then turn it.`,
          seconds.map(photoLabel),
        ),
      );
    }
  }
  const untracked = "A detection started from Immich's own menu is not tracked here, so the run cannot hold a photo back from it.";
  if (detection === "running") {
    found.push(listedWarning("detection", `Immich's queue status shows face detection running. ${untracked} Waiting until the queue is idle is safest.`));
  } else if (detection === "unread") {
    found.push(listedWarning("detection-unread", `${DETECTION_UNREAD} ${untracked} Checking the job queues in Immich first is safest.`));
  }
  const edited = suspects.filter((suspect) => suspect.edits.length > 0 && suspect.face_count > 0);
  if (edited.length > 0) {
    found.push(
      listedWarning(
        "edited-faces",
        `${plural(edited.length, "photo holds", "photos hold")} a crop, rotate, or mirror edit and faces. On a library upgraded from Immich 3.x, a face 3.x detected after that edit keeps its box in the edited photo, so its crop can be wrong after this change. The change still goes ahead.`,
        edited.map(photoLabel),
      ),
    );
  }
  return found;
}

export function confirmLabel(request: EditRequest, mode: Pick<EditModeInfo, "dryRun">): string {
  const count = requestIds(request).length;
  if (request.kind === "apply") return `${mode.dryRun ? "Simulate" : "Apply"} ${plural(count, "turn", "turns")}`;
  return `${mode.dryRun ? "Simulate undoing" : "Undo"} ${plural(count, "fix", "fixes")}`;
}

// The hover text of the confirm button: what the click does, or why it cannot be clicked.
export function confirmTitle(request: EditRequest, mode: EditModeInfo | null, sending: boolean, queueRead: boolean, compact: boolean): string {
  if (sending) return "The run is being started";
  if (mode === null) return "Waiting to read whether this run is live or a dry run";
  if (mode.blocked !== null) return mode.blocked;
  if (!queueRead) return "Waiting to read the queue before the run can start";
  const enter = compact ? " (Enter)" : "";
  if (mode.dryRun) {
    const what = request.kind === "apply" ? "turns" : "undoing the fixes";
    return `Simulate ${what}. Nothing is sent to Immich, and the run is only recorded.${enter}`;
  }
  if (request.kind === "apply") return `Send each turn to Immich as a rotate edit. Dry run is off. The original files are never changed.${enter}`;
  return `Send each photo's earlier edits back to Immich. Dry run is off.${enter}`;
}

export function requestBody(request: EditRequest): unknown {
  if (request.kind === "undo") return { asset_ids: requestIds(request) };
  return { items: request.entries.map(turnItem) };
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
  if (isHeldRun(run)) return { text: `${activeRunName(run)} is active, so no photo can be turned until it ends.`, attach: null, held: true };
  return { text: `${activeRunName(run)} is running, so no photo can be turned until it ends.`, attach: null, held: false };
}

// Names the run that holds the slot, from `GET /api/merge/current`, and hands an Orientation tab run to `onAttach`.
async function activeRunText(onAttach: (run: OrientationRun) => void): Promise<SlotRefusal> {
  try {
    return slotRefusal(await readCurrentRun(), onAttach);
  } catch (error) {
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
  // The stored turns, whose writes a run waits for, and which are read again when a run is refused.
  turns: Pick<AcceptedTurns, "settled" | "read">;
  // The run to follow: the one the request started, or an Orientation tab run that already held the slot.
  onStarted: (run: OrientationRun) => void;
  // Called where a start's answer is lost, so the page reads again what a run may have changed.
  onLost?: () => void;
  onCancel: () => void;
}

export function EditConfirm({ request, status, turns, onStarted, onLost, onCancel }: ConfirmProps) {
  const [sending, setSending] = useState(false);
  const [refusal, setRefusal] = useState<SlotRefusal | null>(null);
  const onCurrent = useCallback((run: ActiveRun | null) => setRefusal(slotRefusal(run, onStarted)), [onStarted]);
  const slotError = useCurrentRunPolling(refusal?.held === true, onCurrent);
  const settings = useFaceSettings();
  const queues = settings.data?.queues ?? null;
  const running = queues !== null && queues.some((queue) => queue.name === "faceDetection" && queue.running);
  const unread = status !== null && readsQueue(status) && (settings.error !== null || (settings.data !== null && queues === null));
  const detection: DetectionRead = running ? "running" : unread ? "unread" : null;
  // The queue read decides the detection warning, so the run waits for it to answer or fail.
  const queueRead = settings.data !== null || settings.error !== null;
  const mode = status === null ? null : editMode(status);
  const count = requestIds(request).length;
  const apply = request.kind === "apply";

  const warnings = mode === null ? [] : editWarnings(request, mode, detection);
  const send = () => {
    setSending(true);
    setRefusal(null);
    const sentItems = new Map(request.kind === "apply" ? request.entries.map(turnItem).map((item) => [item.asset_id, item]) : requestIds(request).map((id) => [id, null]));
    const asked = (run: ActiveRun): boolean =>
      isOrientationRun(run) &&
      run.kind === request.kind &&
      inMode(run, mode?.dryRun === true) &&
      run.items.length === sentItems.size &&
      run.items.every((item) => {
        const sent = sentItems.get(item.asset_id);
        return sent === null || (sent !== undefined && item.turn === sent.turn && item.edits_fingerprint === sent.edits_fingerprint);
      });
    const check = mode?.dryRun === true ? "This was a dry run, which changes nothing in Immich, so it can be started again." : "Check Fixed photos before you try again.";
    const started = turns
      .settled()
      .then(() => followStart(postJson<OrientationRun>(`/api/orientation/${request.kind}`, requestBody(request)), `the ${request.kind} run`, asked, (run) => slotRefusal(run, onStarted).text, check));
    started.then(onStarted, (error: unknown) => {
      void turns.read();
      if (error instanceof ApiError && error.status === 409) {
        void activeRunText(onStarted).then((found) => {
          setSending(false);
          setRefusal(found);
        });
        return;
      }
      setSending(false);
      if (error instanceof UnknownStart) onLost?.();
      const active = error instanceof UnknownStart ? error.active : null;
      setRefusal({ text: messageOf(error), attach: active === null ? null : slotRefusal(active, onStarted).attach, held: false });
    });
  };
  const sheet: { suspect: Suspect; turn: 0 | Turn }[] = apply
    ? request.entries.map((entry) => ({ suspect: entry.suspect, turn: entry.turn }))
    : request.suspects.map((suspect) => ({ suspect, turn: 0 }));
  const what = plural(count, "photo", "photos");
  const compact = request.kind === "apply" && request.compact === true && request.entries.length === 1;
  const confirmable = !sending && mode !== null && mode.blocked === null && queueRead;
  const sendRef = useRef(send);
  const confirmableRef = useRef(confirmable);
  // A layout effect, so an Enter pressed as soon as the button is enabled finds it enabled here too.
  useLayoutEffect(() => {
    sendRef.current = send;
    confirmableRef.current = confirmable;
  });
  // A compact confirmation takes Enter as its confirm, unless a button holds the focus, which Enter presses itself.
  useEffect(() => {
    if (!compact) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Enter" || event.repeat || event.defaultPrevented) return;
      if (event.target instanceof HTMLElement && event.target.closest("button, a, input, select, textarea")) return;
      event.preventDefault();
      if (confirmableRef.current) sendRef.current();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [compact]);

  return (
    <Modal
      title={compact ? "Confirm this turn" : apply ? "Confirm turns" : "Confirm undo"}
      onEscape={sending ? undefined : onCancel}
      footer={
        <>
          <button type="button" onClick={onCancel} disabled={sending} title={sending ? "The run is being started, so this dialog cannot be closed" : "Close this dialog and change nothing (Esc)"} className={buttonClass}>
            Cancel
          </button>
          <button
            type="button"
            onClick={send}
            disabled={sending || mode === null || mode.blocked !== null || !queueRead}
            title={confirmTitle(request, mode, sending, queueRead, compact)}
            className={primaryClass}
          >
            <SteadyLabel
              label={sending ? "Starting..." : mode === null ? "Reading the mode..." : !queueRead ? "Reading the queue..." : confirmLabel(request, mode)}
              reserve={["Reading the mode...", "Reading the queue...", confirmLabel(request, { dryRun: true }), confirmLabel(request, { dryRun: false })]}
            />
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
      <WarningList warnings={warnings} testId="edit-warnings" />
      {compact ? (
        <div data-testid="before-after" className="flex gap-3">
          {(["Before", "After"] as const).map((label, position) => (
            <figure key={label} className="m-0 space-y-1">
              <div data-testid="sheet-tile" className="relative overflow-hidden rounded bg-raised ring-1 ring-line" style={{ width: TILE * 2, height: TILE * 2 }}>
                <SheetTile suspect={sheet[0].suspect} turn={position === 0 ? 0 : sheet[0].turn} />
              </div>
              <figcaption className="text-xs text-muted">{label}</figcaption>
            </figure>
          ))}
        </div>
      ) : (
        <TileSheet items={sheet} keyOf={sheetKey} tile={sheetTile} />
      )}
      {refusal !== null && (
        <div role="alert" data-testid="edit-refusal" className="space-y-2 rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          <p>
            {refusal.text}
            {refusal.held && slotError !== null && ` Whether it has ended could not be read: ${slotError}`}
          </p>
          {refusal.attach !== null && (
            <button type="button" onClick={refusal.attach} title="Open the progress of the run that is already active" className={buttonClass}>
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
  "partner fixed": "Partner fixed",
  "detection pending": "Face detection pending",
  changed: "Edits changed",
  "read failed": "Read failed",
  "not attempted": "Not attempted",
  "taken back": "Taken back during the run",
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
// The user took its turn back while the run was going, so it is neither done nor a failure.
const isTakenBack = (item: OrientationRunItem): boolean => item.outcome === "taken back";
const needsLook = (item: OrientationRunItem): boolean => !isGood(item) && !isTakenBack(item);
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
  const back = run.items.filter(isTakenBack).length;
  const skipped = back === 0 ? "" : `, ${formatCount(back)} taken back during the run`;
  const did = simulated ? (apply ? "Simulated turning" : "Simulated undoing the fix of") : apply ? "Turned" : "Undid the fix of";
  const sent = simulated ? ", nothing was sent to Immich" : "";
  switch (run.outcome) {
    case "completed":
    case "simulated":
      if (back > 0) return `${did} ${formatCount(good)} of ${plural(total, "photo", "photos")}${sent}${skipped}`;
      return `${did} ${total === 1 ? "the photo" : `all ${plural(total, "photo", "photos")}`}${sent}`;
    case "stopped":
      return `Stopped: ${did.toLowerCase()} ${formatCount(good)} of ${plural(total, "photo", "photos")}${sent}`;
    case "interrupted":
      return `Interrupted: ${did.toLowerCase()} ${formatCount(good)} of ${plural(total, "photo", "photos")}${sent}`;
    case "failed":
      return `Failed: ${did.toLowerCase()} ${formatCount(good)} of ${plural(total, "photo", "photos")}${sent}`;
    default:
      return `${did} ${formatCount(good)} of ${plural(total, "photo", "photos")}${sent}${skipped}, ${plural(total - good - back, "needs", "need")} a look`;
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

// The outcomes that leave the card's accepted turn as it is: nothing was written, and its card is still current.
// A turn taken back may have another accepted in its place, which the server holds.
const UNSPENT = new Set(["taken back", "read failed", "pending redraw", "detection pending", "not attempted", "refused", "not applied"]);

// The assets whose accepted turn a live apply that ended has spent, by landing or by finding the card out of date.
export function spentTurns(run: OrientationRun): string[] {
  if (run.kind !== "apply" || run.mode !== "live" || run.state !== "done") return [];
  return run.items.filter((item) => item.outcome === null || !UNSPENT.has(item.outcome)).map((item) => item.asset_id);
}

// The items to list: those needing attention first once the run ended, in run order within each.
export function shownItems(run: OrientationRun): OrientationRunItem[] {
  const items = run.state === "running" ? run.items : [...run.items.filter(needsLook), ...run.items.filter((item) => !needsLook(item))];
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
  const running = run.state === "running";
  const onPolled = useCallback(
    (next: ActiveRun) => {
      if (isOrientationRun(next)) onState(next);
    },
    [onState],
  );
  const { stopping, stop, error: stopOrPollError } = useStoppableRun<ActiveRun>(run, onPolled);
  const percent = run.totals.assets === 0 ? 100 : Math.round((Math.min(run.done, run.totals.assets) / run.totals.assets) * 100);
  const good = !running && (run.outcome === "completed" || run.outcome === "simulated");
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
            <button
              type="button"
              onClick={stop}
              disabled={stopping}
              title={
                stopping
                  ? "The stop was requested and the run is finishing its current photo"
                  : run.mode === "dry_run"
                    ? "Stop this simulated run after the photo in progress. Nothing is sent to Immich, so stopping changes nothing."
                    : "Stop this run after the photo in progress. Photos already done stay done."
              }
              className={buttonClass}
            >
              {stopping ? "Stopping..." : "Stop after this photo"}
            </button>
          ) : (
            <button type="button" onClick={onClose} title="Close the report of this run" className={buttonClass}>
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
        <p data-testid="run-dry-run" className="text-sm text-muted">
          Dry run: {run.dry_run_reason} Nothing is sent to Immich.
        </p>
      )}
      {running && <p className="text-sm text-muted">The run keeps going if this page is closed. Stopping ends it after the photo in progress.</p>}
      {(run.error ?? stopOrPollError) !== null && (
        <p role="alert" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          {run.error ?? stopOrPollError}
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
                    isGood(item) ? "bg-ok-bg text-ok-fg" : isSettled(item) && needsLook(item) ? "bg-warn-bg text-warn-fg" : "bg-raised text-muted"
                  }`}
                >
                  {outcomeLabel(item, run.kind)}
                </span>
                <span className="min-w-0 flex-1 text-sm break-words">{detail}</span>
                {link !== null && (
                  <a
                    href={link}
                    target="_blank"
                    rel="noreferrer"
                    title="Open this photo in Immich, in a new tab"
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
      {note !== null && <p className="text-sm text-muted">{note}</p>}
    </section>
  );
}
