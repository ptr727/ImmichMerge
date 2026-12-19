import { useVirtualizer } from "@tanstack/react-virtual";
import { useCallback, useRef, useState } from "react";
import { ApiError, messageOf, postJson } from "./api";
import { CheckIcon, WarnIcon } from "./icons";
import { useMergePolling, usePersonName } from "./hooks";
import { formatCount, plural, shortId } from "./merge";
import Modal, { buttonClass, primaryClass } from "./Modal";
import type { MergeRun, UndoRun } from "./types";
import {
  VERSION_ONE_LIMITS,
  anchorStatusText,
  featureStatusText,
  isUndoRunning,
  limitsText,
  reasonText,
  scopeText,
  undoCounts,
  undoFraction,
  undoHeadline,
  undoProgressText,
  undoScope,
  undoTone,
} from "./undo";

const ROW = 40;

interface Props {
  merge: MergeRun | null;
  initialRun: UndoRun | null;
  onClose: (undoId: number | null) => void;
}

function Confirm({ merge, onStarted, onCancel }: { merge: MergeRun; onStarted: (run: UndoRun) => void; onCancel: () => void }) {
  const [sending, setSending] = useState(false);
  const [refusal, setRefusal] = useState<string | null>(null);
  const scope = undoScope(merge);
  const older = (merge.payload_version ?? 2) < 2;
  const send = () => {
    setSending(true);
    setRefusal(null);
    postJson<UndoRun>(`/api/merge/${encodeURIComponent(merge.run_id)}/undo`, {}).then(onStarted, (error: unknown) => {
      setSending(false);
      setRefusal(error instanceof ApiError ? error.detail : messageOf(error));
    });
  };
  return (
    <Modal
      title="Undo this merge"
      onEscape={sending ? undefined : onCancel}
      footer={
        <>
          <button type="button" onClick={onCancel} disabled={sending} className={buttonClass}>
            Cancel
          </button>
          <button type="button" onClick={send} disabled={sending} className={primaryClass}>
            {sending ? "Starting..." : "Undo merge"}
          </button>
        </>
      }
    >
      <p data-testid="undo-summary">
        Undoing will {scopeText(scope)}. A face that was moved or deleted since the merge is left where it is.
      </p>
      <p data-testid="undo-new-ids" className="flex items-start gap-2 rounded bg-warn-bg px-3 py-2 text-warn-fg">
        <WarnIcon className="mt-0.5 h-4 w-4 shrink-0" />
        <span>
          <strong>Restored people get new ids.</strong> Anything outside this tool that pointed at the old ids, such as links or people shared with another user, does not follow.
        </span>
      </p>
      {older && (
        <p data-testid="undo-limits" className="rounded bg-warn-bg px-3 py-2 text-warn-fg">
          This merge was recorded by an older release, so these cannot be restored: {limitsText(VERSION_ONE_LIMITS)}.
        </p>
      )}
      <p className="text-xs text-muted">Each face is its own call to Immich, so an undo is not atomic. A partial undo is recorded and reported.</p>
      {refusal !== null && (
        <p role="alert" data-testid="undo-refusal" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          {refusal}
        </p>
      )}
    </Modal>
  );
}

function Progress({ run, onState }: { run: UndoRun; onState: (run: UndoRun) => void }) {
  const [stopping, setStopping] = useState(false);
  const [stopError, setStopError] = useState<string | null>(null);
  const pollError = useMergePolling<UndoRun>(isUndoRunning(run) ? run.run_id : null, onState);
  const percent = Math.round(undoFraction(run) * 100);
  const stop = () => {
    setStopping(true);
    postJson<UndoRun>(`/api/merge/${encodeURIComponent(run.run_id)}/stop`, {}).then(onState, (error: unknown) => {
      setStopping(false);
      setStopError(messageOf(error));
    });
  };
  return (
    <Modal
      title={run.mode === "dry_run" ? "Simulating undo" : "Undoing merge"}
      footer={
        <button type="button" onClick={stop} disabled={stopping} className={buttonClass}>
          {stopping ? "Stopping..." : "Stop after this step"}
        </button>
      }
    >
      <div role="status" aria-live="polite" data-testid="undo-progress-text">
        {undoProgressText(run)}
      </div>
      <div
        role="progressbar"
        aria-label="Undo progress"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent}
        data-testid="undo-progress-bar"
        className="h-3 overflow-hidden rounded-full bg-raised ring-1 ring-line"
      >
        <div className="h-full bg-accent motion-safe:transition-[width]" style={{ width: `${percent}%` }} />
      </div>
      <p className="text-xs text-muted">The undo keeps running if this page is closed. Stopping ends it after the person or face group in progress. A stopped undo ends this merge's undo, and it cannot be undone again from this tool.</p>
      {(stopError ?? pollError) !== null && (
        <p role="alert" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          {stopError ?? pollError}
        </p>
      )}
    </Modal>
  );
}

interface Row {
  key: string;
  label: string;
  id: string;
  detail: string | null;
}

function ReportList({ title, rows, testId }: { title: string; rows: Row[]; testId: string }) {
  const [scroller, setScroller] = useState<HTMLDivElement | null>(null);
  // eslint-disable-next-line react-hooks/incompatible-library
  const virtualizer = useVirtualizer({ count: rows.length, getScrollElement: () => scroller, estimateSize: () => ROW, overscan: 6 });
  const height = Math.min(rows.length, 5) * ROW;
  return (
    <section aria-label={title} data-testid={testId} data-count={rows.length}>
      <h3 className="mb-1 font-semibold">
        {title} <span className="font-normal text-muted tabular-nums">({formatCount(rows.length)})</span>
      </h3>
      {rows.length === 0 ? (
        <p className="text-xs text-muted">None</p>
      ) : (
        <div ref={setScroller} className="overflow-y-auto rounded border border-line bg-surface" style={{ height }}>
          <div className="relative" style={{ height: virtualizer.getTotalSize() }}>
            {virtualizer.getVirtualItems().map((row) => {
              const item = rows[row.index];
              return (
                <div key={row.key} className="absolute inset-x-0" style={{ top: row.start }}>
                  <div className="flex items-center gap-3 px-2" style={{ height: ROW }} data-testid="undo-item" data-item-id={item.id}>
                    <span className="min-w-0 flex-1 truncate">
                      <span className="font-medium">{item.label}</span> <span className="text-xs text-muted">{shortId(item.id)}</span>
                    </span>
                    {item.detail !== null && (
                      <span className="max-w-[55%] truncate text-xs text-muted" title={item.detail}>
                        {item.detail}
                      </span>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}
    </section>
  );
}

const personLabel = (name: string | null | undefined): string => (name ? name : "Unnamed person");

export function UndoReport({ run, onClose }: { run: UndoRun; onClose: () => void }) {
  const anchorName = usePersonName(run.anchor_id);
  const good = undoTone(run) === "good";
  const restored = run.restored.map((item) => ({
    key: item.old_id,
    id: item.new_id,
    label: personLabel(item.name),
    detail: `was ${shortId(item.old_id)}, ${plural(item.faces_restored, "face", "faces")}, ${featureStatusText(item.feature_face)}`,
  }));
  const skipped = run.skipped.map((item, index) => ({
    key: `${item.id}-${index}`,
    id: item.id,
    label: item.kind === "face" ? "Face" : personLabel(item.name),
    detail: `${reasonText(item.reason)}${item.kind === "face" && item.person_id ? `, of ${shortId(item.person_id)}` : ""}`,
  }));
  const failed = run.failed.map((item, index) => ({ key: `${item.id}-${index}`, id: item.id, label: item.kind, detail: item.error }));
  const notAttempted = run.not_attempted.map((item, index) => ({ key: `${item.id}-${index}`, id: item.id, label: item.kind, detail: reasonText(item.reason) }));
  const inFlight = (run.in_flight ?? []).map((item, index) => ({
    key: `${item.id}-${index}`,
    id: item.id,
    label: item.kind,
    detail: item.name ? `a person named ${item.name} may have been created` : null,
  }));
  const unsent = (run.unsent ?? []).map((item, index) => ({ key: `${item.id}-${index}`, id: item.id, label: item.kind, detail: null }));
  const tone = good ? "bg-ok-bg text-ok-fg" : "bg-warn-bg text-warn-fg";
  const stranded = run.holding.id !== null && run.holding.deleted !== true;
  const unknownDelete = run.holding.deleted === null && run.holding.delete_sent === true;
  const holdingMayExist =
    run.holding.id === null &&
    [...run.failed, ...(run.in_flight ?? [])].some((item) => item.id === "holding" && item.kind === "holding");
  return (
    <Modal
      title="Undo report"
      onEscape={onClose}
      footer={
        <button type="button" onClick={onClose} className={primaryClass}>
          Close
        </button>
      }
    >
      <p role="status" data-testid="undo-headline" data-tone={good ? "good" : "attention"} className={`flex items-center gap-2 rounded px-3 py-2 font-semibold ${tone}`}>
        {good ? <CheckIcon className="h-4 w-4 shrink-0" /> : <WarnIcon className="h-4 w-4 shrink-0" />}
        {undoHeadline(run)}
      </p>
      <p className="text-xs text-muted">
        Undo of merge {run.merge_id} into {anchorName}, started {new Date(run.started_at).toLocaleString()}
        {run.mode === "dry_run" && ", dry run, nothing was sent to Immich"}
      </p>
      {run.error !== null && (
        <p role="alert" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          {run.error}
        </p>
      )}
      {stranded && (
        <p role="alert" data-testid="undo-holding" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          {unknownDelete
            ? `The request to delete the holding person ${run.holding.id} was sent, but whether it took effect could not be checked. Look for that person in Immich, and delete it if it is still there.`
            : `The holding person ${run.holding.id} was not deleted in Immich, so its ${plural(run.holding.faces, "face", "faces")} stay assigned to it. Delete that person in Immich to leave them unassigned.`}
        </p>
      )}
      {holdingMayExist && (
        <p role="alert" data-testid="undo-holding-unknown" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          A hidden person named &quot;ImmichPeopleMerge undo holding&quot; may have been created in Immich. Delete it there if it is present.
        </p>
      )}
      <ReportList title="Restored people" rows={restored} testId="undo-restored" />
      <ReportList title="Left as they are" rows={skipped} testId="undo-skipped" />
      <ReportList title="Failed" rows={failed} testId="undo-failed" />
      {(run.outcome !== "interrupted" || notAttempted.length > 0) && <ReportList title="Not attempted" rows={notAttempted} testId="undo-not-attempted" />}
      {inFlight.length > 0 && <ReportList title={run.mode === "dry_run" ? "In flight when interrupted" : "May already be done in Immich"} rows={inFlight} testId="undo-in-flight" />}
      {unsent.length > 0 && <ReportList title="Not sent to Immich" rows={unsent} testId="undo-unsent" />}
      <section aria-label="Loose faces and the anchor" data-testid="undo-anchor" className="space-y-1 text-xs text-muted">
        <p>
          Loose faces returned to unassigned: {formatCount(run.done.loose_faces_released)} of {formatCount(run.totals.loose_faces)}.
        </p>
        <p>
          The anchor: feature face {anchorStatusText(run.anchor.feature_face)}, name {anchorStatusText(run.anchor.name)}, birth date {anchorStatusText(run.anchor.birth_date)}.
        </p>
      </section>
      {run.limits.length > 0 && (
        <p data-testid="undo-report-limits" className="rounded bg-warn-bg px-3 py-2 text-warn-fg">
          This merge was recorded by an older release, so these could not be restored: {limitsText(run.limits)}.
        </p>
      )}
      <p className="text-xs text-muted" data-testid="undo-journal">
        Journal entry {run.journal_id}, {undoCounts(run)}
      </p>
    </Modal>
  );
}

export default function UndoDialog({ merge, initialRun, onClose }: Props) {
  const [run, setRun] = useState<UndoRun | null>(initialRun);
  const started = useRef<number | null>(null);
  const onState = useCallback((next: UndoRun) => setRun(next), []);
  const begun = useCallback((next: UndoRun) => {
    started.current = next.journal_id;
    setRun(next);
  }, []);
  const finish = () => onClose(started.current);
  if (run === null) {
    if (merge === null) return null;
    return <Confirm merge={merge} onStarted={begun} onCancel={finish} />;
  }
  if (isUndoRunning(run)) return <Progress run={run} onState={onState} />;
  return <UndoReport run={run} onClose={finish} />;
}
