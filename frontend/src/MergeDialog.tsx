import { useVirtualizer } from "@tanstack/react-virtual";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, faceUrl, getJson, isAbort, messageOf, postJson, readCurrentRun, readDetection } from "./api";
import ContactSheet from "./ContactSheet";
import { CheckIcon, WarnIcon } from "./icons";
import { useCurrentRunPolling, useMergePolling, usePersonName } from "./hooks";
import {
  buildRequest,
  confirmLabel,
  detectionWarning,
  formatCount,
  heldRunName,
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
  type ListedWarning,
  type MergeModeInfo,
} from "./merge";
import Modal, { buttonClass, primaryClass } from "./Modal";
import type { ActiveRun, Candidate, DetectionState, MergeRun, OtherRun, RunPerson } from "./types";
import UndoDialog from "./UndoDialog";
import { isUndoable } from "./undo";
import { WarningList } from "./ui";

const ROW = 44;

// The merge views attach only to a merge run, so a run of another kind is named and holds off every merge.
const otherRunName = (run: OtherRun): string => {
  if (isHeldRun(run)) return heldRunName(run);
  return run.kind === "merge_undo" ? "A merge undo run" : `An Orientation tab ${run.kind} run`;
};

export const otherRunText = (run: OtherRun): string => `${otherRunName(run)} is active, so no merge can start until it ends.`;

export interface ConfirmInfo {
  anchorId: string;
  anchorName: string;
  anchorFaces: number | null;
  anchorFace: string | null;
  chosen: readonly Candidate[];
  hiddenSelected: readonly Candidate[];
  mode: MergeModeInfo;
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
  const detectionItem = detectionWarning(detection.state);
  const warnings: ListedWarning[] = detectionItem === null ? mergeWarnings(chosen, info.hiddenSelected, mode) : [detectionItem, ...mergeWarnings(chosen, info.hiddenSelected, mode)];

  const send = () => {
    setSending(true);
    setRefusal(null);
    setHeld(false);
    postJson<MergeRun>("/api/merge", buildRequest(info.anchorId, chosen, mode)).then(onStarted, (error: unknown) => {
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
          <button type="button" onClick={onCancel} disabled={sending} className={buttonClass}>
            Cancel
          </button>
          <button type="button" onClick={send} disabled={sending || mode.blocked !== null || !detection.read} className={primaryClass}>
            {sending ? "Starting..." : mode.blocked === null && !detection.read ? "Reading the queue..." : confirmLabel(mode, chosen)}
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
            <button type="button" onClick={showRunning} className={buttonClass}>
              Show the running merge
            </button>
          )}
        </div>
      )}
    </Modal>
  );
}

function Progress({ run, onState }: { run: MergeRun; onState: (run: MergeRun) => void }) {
  const [stopping, setStopping] = useState(false);
  const [stopError, setStopError] = useState<string | null>(null);
  const pollError = useMergePolling(isRunning(run) ? run.run_id : null, onState);
  const percent = Math.round(progressFraction(run) * 100);
  const stop = () => {
    setStopping(true);
    postJson<MergeRun>(`/api/merge/${encodeURIComponent(run.run_id)}/stop`, {}).then(onState, (error: unknown) => {
      setStopping(false);
      setStopError(messageOf(error));
    });
  };
  return (
    <Modal
      title={run.mode === "dry_run" ? "Simulating merge" : "Merging"}
      footer={
        <button type="button" onClick={stop} disabled={stopping} className={buttonClass}>
          {stopping ? "Stopping..." : "Stop after this chunk"}
        </button>
      }
    >
      <div role="status" aria-live="polite" data-testid="merge-progress-text">
        {progressText(run)}
      </div>
      <div
        role="progressbar"
        aria-label="Merge progress"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent}
        data-testid="merge-progress-bar"
        className="h-3 overflow-hidden rounded-full bg-raised ring-1 ring-line"
      >
        <div className="h-full bg-accent motion-safe:transition-[width]" style={{ width: `${percent}%` }} />
      </div>
      <p className="text-xs text-muted">The merge keeps running if this page is closed. Stopping ends it after the chunk or face group in progress.</p>
      {(stopError ?? pollError) !== null && (
        <p role="alert" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          {stopError ?? pollError}
        </p>
      )}
    </Modal>
  );
}

interface Item {
  id: string;
  kind: "person" | "face";
  detail: string | null;
}

function Thumbnail({ face }: { face: string | null }) {
  const [broken, setBroken] = useState(false);
  // A face that no longer exists answers 404, and the placeholder stands in for the broken image.
  if (face === null || broken) return <span className="h-8 w-8 shrink-0 rounded bg-raised ring-1 ring-line" aria-hidden="true" data-testid="report-placeholder" />;
  return <img src={faceUrl(face, 160)} alt="" width={32} height={32} onError={() => setBroken(true)} className="h-8 w-8 shrink-0 rounded object-cover ring-1 ring-line" />;
}

function ItemRow({ item, lookup, recorded }: { item: Item; lookup: ReadonlyMap<string, Candidate>; recorded: readonly RunPerson[] | undefined }) {
  const { label, face } = reportEntry(item.id, item.kind, lookup, recorded);
  return (
    <div className="flex items-center gap-3 px-2" style={{ height: ROW }} data-testid="report-item" data-item-id={item.id}>
      <Thumbnail face={face} />
      <span className="min-w-0 flex-1 truncate">
        <span className="font-medium">{label}</span> <span className="text-xs text-muted">{shortId(item.id)}</span>
      </span>
      {item.detail !== null && <span className="max-w-[55%] truncate text-xs text-muted" title={item.detail}>{item.detail}</span>}
    </div>
  );
}

function ItemList({ title, items, lookup, recorded, testId }: { title: string; items: Item[]; lookup: ReadonlyMap<string, Candidate>; recorded: readonly RunPerson[] | undefined; testId: string }) {
  const [scroller, setScroller] = useState<HTMLDivElement | null>(null);
  // eslint-disable-next-line react-hooks/incompatible-library
  const virtualizer = useVirtualizer({ count: items.length, getScrollElement: () => scroller, estimateSize: () => ROW, overscan: 6 });
  const height = Math.min(items.length, 5) * ROW;
  return (
    <section aria-label={title} data-testid={testId} data-count={items.length}>
      <h3 className="mb-1 font-semibold">
        {title} <span className="font-normal text-muted tabular-nums">({formatCount(items.length)})</span>
      </h3>
      {items.length === 0 ? (
        <p className="text-xs text-muted">None</p>
      ) : (
        <div ref={setScroller} className="overflow-y-auto rounded border border-line bg-surface" style={{ height }}>
          <div className="relative" style={{ height: virtualizer.getTotalSize() }}>
            {virtualizer.getVirtualItems().map((row) => (
              <div key={row.key} className="absolute inset-x-0" style={{ top: row.start }}>
                <ItemRow item={items[row.index]} lookup={lookup} recorded={recorded} />
              </div>
            ))}
          </div>
        </div>
      )}
    </section>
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
  const tone = good ? "bg-ok-bg text-ok-fg" : "bg-warn-bg text-warn-fg";
  return (
    <Modal
      title="Merge report"
      onEscape={onClose}
      footer={
        <>
          {onUndo !== null && (
            <button type="button" onClick={onUndo} className={buttonClass} data-testid="undo-open">
              Undo this merge
            </button>
          )}
          <button type="button" onClick={onClose} className={primaryClass}>
            Close
          </button>
        </>
      }
    >
      <p role="status" data-testid="merge-headline" data-tone={good ? "good" : "attention"} className={`flex items-center gap-2 rounded px-3 py-2 font-semibold ${tone}`}>
        {good ? <CheckIcon className="h-4 w-4 shrink-0" /> : <WarnIcon className="h-4 w-4 shrink-0" />}
        {headline(run)}
      </p>
      <p className="text-xs text-muted">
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
      <p className="text-xs text-muted" data-testid="report-journal">
        Journal entry {run.journal_id}
      </p>
      {(run.undo_run_id ?? null) !== null && (
        <p className="text-xs text-muted" data-testid="report-undone">
          This merge was undone by run {run.undo_run_id}.
        </p>
      )}
    </Modal>
  );
}

export default function MergeDialog({ confirm, initialRun, readOnly = false, lookup, onClose, onNotReady, onUndone }: Props) {
  const [run, setRun] = useState<MergeRun | null>(initialRun);
  const [undoing, setUndoing] = useState(false);
  const closed = useRef(false);
  const onState = useCallback((next: MergeRun) => setRun(next), []);
  const finish = () => {
    if (closed.current) return;
    closed.current = true;
    onClose(!readOnly && run !== null && !isRunning(run) ? run : null);
  };
  if (run === null) {
    if (confirm === null) return null;
    return <Confirm info={confirm} onStarted={setRun} onCancel={finish} onNotReady={onNotReady} />;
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
