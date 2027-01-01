import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, faceUrl, getJson, isAbort, messageOf, postJson, readCurrentRun, readDetection } from "./api";
import ContactSheet from "./ContactSheet";
import { CheckIcon, WarnIcon } from "./icons";
import { useCurrentRunPolling, usePersonName } from "./hooks";
import { followStart, inMode, sameItems } from "./lostStart";
import {
  buildRequest,
  changeText,
  confirmLabel,
  confirmTitle,
  detectionWarning,
  formatCount,
  activeRunName,
  anchorUpdateText,
  headline,
  isHeldRun,
  isRunning,
  mergeWarnings,
  progressFraction,
  progressText,
  reportEntry,
  reasonText,
  requestSummary,
  shortId,
  toneOf,
  type AnchorChange,
  type ListedWarning,
  type MergeModeInfo,
} from "./merge";
import Modal, { buttonClass, primaryClass } from "./Modal";
import type { ActiveRun, Candidate, DetectionState, FoundBy, MergeKind, MergeRun, RunPerson } from "./types";
import UndoDialog from "./UndoDialog";
import { isResumable, isUndoable } from "./undo";
import { ROW_HEIGHT, Thumbnail, RowList, RunProgress } from "./RunParts";
import { SteadyLabel, WarningList } from "./ui";

// A run that holds the slot is named, and holds off every merge.
export const otherRunText = (run: ActiveRun): string => `${activeRunName(run)} is active, so no merge can start until it ends.`;

export interface ConfirmInfo {
  anchorId: string;
  anchorName: string;
  anchorFaces: number | null;
  anchorFace: string | null;
  chosen: readonly Candidate[];
  hiddenSelected: readonly Candidate[];
  mode: MergeModeInfo;
  // Whether a queue status with no answer is a failed read, as `readsQueue` says.
  readsQueue: boolean;
  // The name or hide the groups view asks for, sent with the merge.
  change?: AnchorChange;
  foundBy?: FoundBy;
}

interface Props {
  // Set to ask for confirmation first. Without it the dialog opens on `initialRun`.
  confirm: ConfirmInfo | null;
  initialRun: MergeRun | null;
  // A report opened from history or the banner changes nothing when it closes.
  readOnly?: boolean;
  lookup: ReadonlyMap<string, Candidate>;
  // The run that finished inside this dialog, else null.
  onClose: (finished: MergeRun | null) => void;
  // The run the confirmation started, which a caller that may unmount the dialog keeps to open it again.
  onStarted?: (run: MergeRun) => void;
  onNotReady?: () => void;
  onUndone?: () => void;
}

function Confirm({ info, onStarted, onCancel, onNotReady }: { info: ConfirmInfo; onStarted: (run: MergeRun) => void; onCancel: () => void; onNotReady?: () => void }) {
  const { chosen, mode } = info;
  const [sending, setSending] = useState(false);
  const [refusal, setRefusal] = useState<{ status: number | null; detail: string } | null>(null);
  const [detection, setDetection] = useState<{ state: DetectionState | null; read: boolean }>({ state: null, read: false });
  useEffect(() => {
    const controller = new AbortController();
    readDetection(controller.signal).then(
      (state) => setDetection({ state, read: true }),
      (error: unknown) => {
        if (!isAbort(error)) setDetection({ state: null, read: true });
      },
    );
    return () => controller.abort();
  }, []);
  const changeNote = changeText(info.change, mode.dryRun);
  const detectionItem = detection.read ? detectionWarning(detection.state, info.readsQueue) : null;
  const warnings: ListedWarning[] = detectionItem === null ? mergeWarnings(chosen, info.hiddenSelected, mode) : [detectionItem, ...mergeWarnings(chosen, info.hiddenSelected, mode)];

  const send = () => {
    setSending(true);
    setRefusal(null);
    setHeld(false);
    const request = buildRequest(info.anchorId, chosen, mode, info.change, info.foundBy);
    const sent = postJson<MergeRun>("/api/merge", request);
    const asked = (run: ActiveRun): boolean =>
      run.kind === "merge" &&
      run.anchor_id === request.anchor_id &&
      inMode(run, mode.dryRun) &&
      sameItems([run.merged, run.failed, run.not_attempted, run.in_flight, run.unsent], [...request.person_ids, ...request.face_ids]) &&
      (run.anchor_update?.name ?? null) === (request.name ?? null) &&
      (run.anchor_update?.hide ?? false) === (request.hide ?? false);
    followStart(sent, "the merge", asked, otherRunText).then(onStarted, (error: unknown) => {
      setSending(false);
      setRefusal(error instanceof ApiError ? { status: error.status, detail: error.detail } : { status: null, detail: messageOf(error) });
      if (error instanceof ApiError && error.status === 503) onNotReady?.();
      if (error instanceof ApiError && error.status === 409) {
        readCurrentRun().then((run) => {
          if (run === null || run.kind !== "merge") onCurrent(run);
        }, () => undefined);
      }
    });
  };
  // Only a merge run opens the merge progress view; a run of another kind is named instead, and offers no view.
  const [held, setHeld] = useState(false);
  const onCurrent = useCallback(
    (run: ActiveRun | null) => {
      setHeld(run !== null && isHeldRun(run));
      if (run === null) setRefusal({ status: null, detail: "The run that held the slot has ended, so confirming again may start this merge." });
      else if (run.kind === "merge") onStarted(run);
      else setRefusal({ status: null, detail: otherRunText(run) });
    },
    [onStarted],
  );
  const slotError = useCurrentRunPolling(held, onCurrent);
  const showRunning = () => {
    readCurrentRun().then(onCurrent, (error: unknown) => setRefusal({ status: null, detail: messageOf(error) }));
  };

  return (
    <Modal
      title="Confirm merge"
      onEscape={sending ? undefined : onCancel}
      footer={
        <>
          <button type="button" onClick={onCancel} disabled={sending} title={sending ? "The merge is being started, so this dialog cannot be closed" : "Close this dialog without merging anything (Esc)"} className={buttonClass}>
            Cancel
          </button>
          <button
            type="button"
            onClick={send}
            disabled={sending || mode.blocked !== null || !detection.read}
            title={confirmTitle(mode.blocked, mode.dryRun, sending, detection.read)}
            className={primaryClass}
          >
            <SteadyLabel
              label={sending ? "Starting..." : mode.blocked === null && !detection.read ? "Reading the queue..." : confirmLabel(mode, chosen)}
              reserve={["Reading the queue...", confirmLabel(mode, chosen)]}
            />
          </button>
        </>
      }
    >
      <div className="flex items-center gap-3" data-testid="merge-anchor">
        {info.anchorFace !== null && <img src={faceUrl(info.anchorFace, 160)} alt="" width={48} height={48} className="h-12 w-12 shrink-0 rounded object-cover ring-1 ring-line" />}
        <div className="min-w-0">
          <p className="text-xs text-muted">Merge into</p>
          <p className="truncate font-semibold">{info.anchorName}</p>
          {info.anchorFaces !== null && <p className="text-xs text-muted tabular-nums">{formatCount(info.anchorFaces)} faces</p>}
        </div>
      </div>
      <p data-testid="merge-summary">
        {mode.blocked !== null ? (
          <>
            Selected to merge into this person: <span className="font-semibold">{requestSummary(chosen)}</span>.
          </>
        ) : (
          <>
            <span className="font-semibold">{requestSummary(chosen)}</span> will be {mode.dryRun ? "simulated as merged" : "merged"} into this person.
          </>
        )}
      </p>
      {changeNote !== null && (
        <p data-testid="merge-change" className="font-medium">
          {changeNote}
        </p>
      )}
      {mode.blocked !== null ? (
        <p role="alert" data-testid="merge-blocked" className="flex items-start gap-2 rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          <WarnIcon className="mt-0.5 h-4 w-4 shrink-0" />
          <span>
            <strong>Merging is off.</strong> {mode.blocked}
          </span>
        </p>
      ) : mode.dryRun ? (
        <p role="note" data-testid="merge-mode" className="flex items-start gap-2 rounded bg-warn-bg px-3 py-2 text-warn-fg">
          <WarnIcon className="mt-0.5 h-4 w-4 shrink-0" />
          <span>
            <strong>Simulation only.</strong> {mode.reason} Nothing is sent to Immich, and the run is only recorded.
          </span>
        </p>
      ) : (
        <p data-testid="merge-mode" className="text-muted">
          This merge is sent to Immich.
        </p>
      )}
      <WarningList warnings={warnings} testId="merge-warnings" />
      <ContactSheet candidates={chosen} />
      {refusal !== null && (
        <div role="alert" data-testid="merge-refusal" className="space-y-2 rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          <p>
            {refusal.detail}
            {held && slotError !== null && ` Whether it has ended could not be read: ${slotError}`}
          </p>
          {refusal.status === 409 && (
            <button type="button" onClick={showRunning} title="Open the progress of the merge that is already running" className={buttonClass}>
              Show the running merge
            </button>
          )}
        </div>
      )}
    </Modal>
  );
}

function Progress({ run, onState }: { run: MergeRun; onState: (run: MergeRun) => void }) {
  const anchorName = usePersonName(run.anchor_id);
  return (
    <RunProgress
      run={run}
      onState={onState}
      title={run.mode === "dry_run" ? "Simulating merge" : "Merging"}
      stopLabel="Stop after this chunk"
      stopTitle={
        run.mode === "dry_run"
          ? "Stop this simulated merge after the chunk or face group in progress. Nothing is sent to Immich, so stopping changes nothing."
          : "Stop this merge after the chunk or face group in progress. What was already merged stays merged."
      }
      testPrefix="merge"
      label="Merge progress"
      text={progressText(run, anchorName)}
      fraction={progressFraction(run)}
      note="The merge keeps running if this page is closed. Stopping ends it after the chunk or face group in progress."
    />
  );
}

interface Item {
  id: string;
  kind: MergeKind;
  detail: string | null;
}

function ItemRow({ item, lookup, recorded }: { item: Item; lookup: ReadonlyMap<string, Candidate>; recorded: readonly RunPerson[] | undefined }) {
  const { label, face } = reportEntry(item.id, item.kind, lookup, recorded);
  return (
    <div className="flex items-center gap-3 px-2" style={{ height: ROW_HEIGHT }} data-testid="report-item" data-item-id={item.id}>
      <Thumbnail face={face} />
      <span className="min-w-0 flex-1 truncate">
        <span className="font-medium">{label}</span> <span className="text-xs text-muted">{shortId(item.id)}</span>
      </span>
      {item.detail !== null && <span className="max-w-[55%] truncate text-xs text-muted" title={item.detail}>{item.detail}</span>}
    </div>
  );
}

function ItemList({ title, items, lookup, recorded, testId }: { title: string; items: Item[]; lookup: ReadonlyMap<string, Candidate>; recorded: readonly RunPerson[] | undefined; testId: string }) {
  return (
    <RowList title={title} items={items} testId={testId}>
      {(item) => <ItemRow item={item} lookup={lookup} recorded={recorded} />}
    </RowList>
  );
}

function Report({ run, lookup, onClose, onUndo }: { run: MergeRun; lookup: ReadonlyMap<string, Candidate>; onClose: () => void; onUndo: (() => void) | null }) {
  const anchorName = usePersonName(run.anchor_id);
  const good = toneOf(run) === "good";
  const merged = run.merged.map((item) => ({ ...item, detail: null }));
  const failed = run.failed.map((item) => ({ id: item.id, kind: item.kind, detail: item.error }));
  const notAttempted = run.not_attempted.map((item) => ({ id: item.id, kind: item.kind, detail: reasonText(item.reason) }));
  const inFlight = (run.in_flight ?? []).map((item) => ({ ...item, detail: null }));
  const unsent = (run.unsent ?? []).map((item) => ({ ...item, detail: null }));
  const anchorUpdate = anchorUpdateText(run);
  const tone = good ? "bg-ok-bg text-ok-fg" : "bg-warn-bg text-warn-fg";
  return (
    <Modal
      title="Merge report"
      onEscape={onClose}
      footer={
        <>
          {onUndo !== null && (
            <button
              type="button"
              onClick={onUndo}
              title={
                isResumable(run)
                  ? "Open the dialog that resumes the undo of this merge, which asks you to confirm before anything is sent to Immich"
                  : "Open the undo dialog for this merge, which asks you to confirm before anything is sent to Immich"
              }
              className={buttonClass}
              data-testid="undo-open"
            >
              {isResumable(run) ? "Resume undo" : "Undo this merge"}
            </button>
          )}
          <button type="button" onClick={onClose} title="Close this report (Esc)" className={primaryClass}>
            Close
          </button>
        </>
      }
    >
      <p role="status" data-testid="merge-headline" data-tone={good ? "good" : "attention"} className={`flex items-center gap-2 rounded px-3 py-2 font-semibold ${tone}`}>
        {good ? <CheckIcon className="h-4 w-4 shrink-0" /> : <WarnIcon className="h-4 w-4 shrink-0" />}
        {headline(run, anchorName)}
      </p>
      <p className="text-muted">
        Into {anchorName}, started {new Date(run.started_at).toLocaleString()}
        {run.mode === "dry_run" && ", dry run, nothing was sent to Immich"}
      </p>
      {run.error !== null && (
        <p role="alert" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          {run.error}
        </p>
      )}
      <ItemList title="Merged" items={merged} lookup={lookup} recorded={run.people} testId="report-merged" />
      <ItemList title="Failed" items={failed} lookup={lookup} recorded={run.people} testId="report-failed" />
      <ItemList title="Not attempted" items={notAttempted} lookup={lookup} recorded={run.people} testId="report-not-attempted" />
      {inFlight.length > 0 && <ItemList title={run.mode === "dry_run" ? "In flight when interrupted" : "May already be merged in Immich"} items={inFlight} lookup={lookup} recorded={run.people} testId="report-in-flight" />}
      {unsent.length > 0 && <ItemList title="Not sent to Immich" items={unsent} lookup={lookup} recorded={run.people} testId="report-unsent" />}
      {anchorUpdate !== null && (
        <p className="text-muted" data-testid="report-anchor-update">
          {anchorUpdate}
        </p>
      )}
      <p className="text-muted" data-testid="report-journal">
        Journal entry {run.journal_id}
      </p>
      {(run.undo_run_id ?? null) !== null && (
        <p className="text-muted" data-testid="report-undone">
          This merge was undone by run {run.undo_run_id}.
        </p>
      )}
      {isResumable(run) && (
        <p className="rounded bg-warn-bg px-3 py-2 text-warn-fg" data-testid="report-unfinished-undo">
          Undo run {run.unfinished_undo_id} did not finish, so this merge may be only partly undone. Resume undo restores what it can of the rest.
        </p>
      )}
    </Modal>
  );
}

export default function MergeDialog({ confirm, initialRun, readOnly = false, lookup, onClose, onStarted, onNotReady, onUndone }: Props) {
  const [run, setRun] = useState<MergeRun | null>(initialRun);
  const [undoing, setUndoing] = useState(false);
  const closed = useRef(false);
  const onState = useCallback((next: MergeRun) => setRun(next), []);
  const started = useCallback(
    (next: MergeRun) => {
      onStarted?.(next);
      setRun(next);
    },
    [onStarted],
  );
  const finish = () => {
    if (closed.current) return;
    closed.current = true;
    onClose(!readOnly && run !== null && !isRunning(run) ? run : null);
  };
  if (run === null) {
    if (confirm === null) return null;
    return <Confirm info={confirm} onStarted={started} onCancel={finish} onNotReady={onNotReady} />;
  }
  if (isRunning(run)) return <Progress run={run} onState={onState} />;
  if (undoing) {
    return (
      <UndoDialog
        merge={run}
        initialRun={null}
        onClose={(undoId) => {
          setUndoing(false);
          if (undoId === null) return;
          getJson<MergeRun>(`/api/merge/${encodeURIComponent(run.run_id)}`).then(setRun, () => null);
          onUndone?.();
        }}
      />
    );
  }
  return <Report run={run} lookup={lookup} onClose={finish} onUndo={isUndoable(run) ? () => setUndoing(true) : null} />;
}
