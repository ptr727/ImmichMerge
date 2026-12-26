import { useCallback, useRef, useState } from "react";
import { ApiError, messageOf, postJson } from "./api";
import { CheckIcon, WarnIcon } from "./icons";
import { usePersonName } from "./hooks";
import { formatCount, isUpdateOnly, isUpdateOnlyUndo, plural, shortId, updateOnlyUndoText } from "./merge";
import Modal, { buttonClass, primaryClass } from "./Modal";
import { ROW_HEIGHT, RowList, RunProgress } from "./RunParts";
import type { MergeRun, UndoRun } from "./types";
import {
  VERSION_ONE_LIMITS,
  isUnverified,
  skippedText,
  anchorStatusText,
  featureStatusText,
  flightText,
  isResumable,
  isUndoRunning,
  leftOnTarget,
  leftToResume,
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
  const resuming = isResumable(merge);
  const changeOnly = isUpdateOnly(merge);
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
      title={resuming ? "Resume this undo" : "Undo this merge"}
      onEscape={sending ? undefined : onCancel}
      footer={
        <>
          <button type="button" onClick={onCancel} disabled={sending} title={sending ? "The undo is being started, so this dialog cannot be closed" : "Close this dialog without undoing anything (Esc)"} className={buttonClass}>
            Cancel
          </button>
          <button
            type="button"
            onClick={send}
            disabled={sending}
            title={
              sending
                ? "The undo is being started"
                : resuming
                  ? "Restore what it can of what the earlier undo left, in Immich. When dry run is on in Settings, the undo is only simulated and nothing is sent to Immich."
                  : `${changeOnly ? "Undo this change" : "Restore the people this merge absorbed, in Immich"}. When dry run is on in Settings, the undo is only simulated and nothing is sent to Immich.`
            }
            className={primaryClass}
          >
            {sending ? "Starting..." : resuming ? "Resume undo" : "Undo merge"}
          </button>
        </>
      }
    >
      {resuming ? (
        <p data-testid="undo-summary">
          Undo run {merge.unfinished_undo_id} did not finish. Resuming restores what it can of the rest. A person that is already recreated takes the rest of its faces and is not created again. What you changed in Immich since then is left as it is.
        </p>
      ) : (
        <p data-testid="undo-summary">
          Undoing will {scopeText(scope)}.{!changeOnly && " A face that was moved or deleted since the merge is left where it is."}
        </p>
      )}
      {!changeOnly && (
        <p data-testid="undo-new-ids" className="flex items-start gap-2 rounded bg-warn-bg px-3 py-2 text-warn-fg">
          <WarnIcon className="mt-0.5 h-4 w-4 shrink-0" />
          <span>
            <strong>Recreated people get new ids.</strong> Anything outside this tool that pointed at the old ids, such as links or people shared with another user, does not follow.
          </span>
        </p>
      )}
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
  const anchorName = usePersonName(run.anchor_id);
  return (
    <RunProgress
      run={run}
      onState={onState}
      title={run.mode === "dry_run" ? "Simulating undo" : "Undoing merge"}
      stopLabel="Stop after this step"
      stopTitle={
        run.mode === "dry_run"
          ? "Stop this simulated undo after the person or face group in progress. Nothing is sent to Immich, so stopping changes nothing."
          : "Stop the undo after the person or face group in progress. The merge's report then offers to resume the undo and restore the rest."
      }
      testPrefix="undo"
      label="Undo progress"
      text={isUpdateOnlyUndo(run) ? updateOnlyUndoText(run, anchorName) : undoProgressText(run)}
      fraction={undoFraction(run)}
      note={
        run.mode === "dry_run"
          ? "The undo keeps running if this page is closed. Stopping ends it after the person or face group in progress. Nothing is sent to Immich, so stopping changes nothing."
          : "The undo keeps running if this page is closed. Stopping ends it after the person or face group in progress. The merge's report then offers to resume the undo and restore the rest."
      }
    />
  );
}

interface Row {
  key: string;
  label: string;
  id: string;
  detail: string | null;
}

function ReportList({ title, rows, testId }: { title: string; rows: Row[]; testId: string }) {
  return (
    <RowList title={title} items={rows} testId={testId}>
      {(item) => (
        <div className="flex items-center gap-3 px-2" style={{ height: ROW_HEIGHT }} data-testid="undo-item" data-item-id={item.id}>
          <span className="min-w-0 flex-1 truncate">
            <span className="font-medium">{item.label}</span> <span className="text-xs text-muted">{shortId(item.id)}</span>
          </span>
          {item.detail !== null && (
            <span className="max-w-[55%] truncate text-xs text-muted" title={item.detail}>
              {item.detail}
            </span>
          )}
        </div>
      )}
    </RowList>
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
    detail: `${item.new_id === item.old_id ? "never deleted by Immich" : `was ${shortId(item.old_id)}`}, ${item.resumed ? "recreated by an earlier undo, " : ""}${plural(item.faces_restored, "face", "faces")}, ${featureStatusText(item.feature_face)}`,
  }));
  const skipped = run.skipped.map((item, index) => ({
    key: `${item.id}-${index}`,
    id: item.id,
    label: item.kind === "face" ? "Face" : personLabel(item.name),
    detail: `${skippedText(item)}${item.kind === "face" && item.person_id ? `, of ${shortId(item.person_id)}` : ""}`,
  }));
  const failed = run.failed.map((item, index) => ({ key: `${item.id}-${index}`, id: item.id, label: item.kind, detail: item.error }));
  const notAttempted = run.not_attempted.map((item, index) => ({ key: `${item.id}-${index}`, id: item.id, label: item.kind, detail: reasonText(item.reason) }));
  const inFlight = (run.in_flight ?? []).map((item, index) => ({
    key: `${item.id}-${index}`,
    id: item.id,
    label: item.kind,
    detail: flightText(item),
  }));
  const unsent = (run.unsent ?? []).map((item, index) => ({ key: `${item.id}-${index}`, id: item.id, label: item.kind, detail: null }));
  const tone = good ? "bg-ok-bg text-ok-fg" : "bg-warn-bg text-warn-fg";
  const live = run.mode !== "dry_run";
  const stranded = live && run.holding.id !== null && run.holding.deleted !== true;
  const unknownDelete = run.holding.deleted === null && run.holding.delete_sent === true;
  const holdingMayExist =
    live &&
    run.holding.id === null &&
    (run.failed.some((item) => item.id === "holding" && item.kind === "holding" && isUnverified(item.error)) ||
      (run.in_flight ?? []).some((item) => item.id === "holding" && item.kind === "holding"));
  const resent = run.faces_resent ?? 0;
  const orphans = leftOnTarget(run);
  const doubted = run.skipped.filter((item) => item.reason === "maybe_returned");
  const one = doubted.length === 1;
  const doubtedOfPeople = doubted.some((item) => item.person_id !== null);
  return (
    <Modal
      title="Undo report"
      onEscape={onClose}
      footer={
        <button type="button" onClick={onClose} title="Close this report (Esc)" className={primaryClass}>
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
            ? `The request to delete the holding person ${run.holding.id} was sent, but whether it took effect could not be checked. Look for that person in Immich, and delete it if it is still there. Resuming the undo also deletes it.`
            : `The holding person ${run.holding.id} was not deleted in Immich, so its ${plural(run.holding.faces, "face", "faces")} stay assigned to it. Resume the undo, or delete that person in Immich, to leave them unassigned.`}
        </p>
      )}
      {holdingMayExist && (
        <p role="alert" data-testid="undo-holding-unknown" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          A hidden person whose name ends in &quot;undo holding&quot; may have been created in Immich. Delete it there if it is present.
        </p>
      )}
      {leftToResume(run) && (
        <p data-testid="undo-left" className="rounded bg-warn-bg px-3 py-2 text-warn-fg">
          This undo left something to restore. Unless a later undo finished it, the report of merge {run.merge_id} offers to undo the rest.
        </p>
      )}
      {orphans > 0 && (
        <p data-testid="undo-left-on-target" className="rounded bg-warn-bg px-3 py-2 text-warn-fg">
          {plural(orphans, "face was", "faces were")} left on {anchorName}. The person {orphans === 1 ? "it goes" : "they go"} back to was deleted or merged since, so this undo did not create another. Each face is listed under Left as they are. To move {orphans === 1 ? "it" : "them"}, reassign {orphans === 1 ? "it" : "them"} in Immich.
        </p>
      )}
      {live && doubted.length > 0 && (
        <p data-testid="undo-maybe-returned" className="rounded bg-warn-bg px-3 py-2 text-warn-fg">
          {plural(doubted.length, "face", "faces")} may never have moved back, or {one ? "was" : "were"} put back by hand, so {one ? "it was" : "they were"} left on {anchorName} and this undo stays open. To finish it, move {one ? "it" : "them"} off {anchorName} with Move to..., then resume the undo.
          {doubtedOfPeople && ` Or, where you moved a face to the restored person in Immich by hand, put that face back on ${anchorName} in Immich, not with Move to..., and resume the undo.`}
        </p>
      )}
      {resent > 0 && (
        <p data-testid="undo-resent" className="text-xs text-muted">
          {plural(resent, "face was", "faces were")} on the way when the earlier undo ended, and still on the target, so this undo sent {resent === 1 ? "it" : "them"} again.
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
          The anchor: feature face {anchorStatusText(run.anchor.feature_face)}, name {anchorStatusText(run.anchor.name)}, birth date {anchorStatusText(run.anchor.birth_date)}
          {run.anchor.hidden !== undefined && `, hidden ${anchorStatusText(run.anchor.hidden)}`}.
        </p>
      </section>
      {run.limits.length > 0 && (
        <p data-testid="undo-report-limits" className="rounded bg-warn-bg px-3 py-2 text-warn-fg">
          This merge was recorded by an older release, so these could not be restored: {limitsText(run.limits)}.
        </p>
      )}
      <p className="text-xs text-muted" data-testid="undo-journal">
        Journal entry {run.journal_id}, {isUpdateOnlyUndo(run) ? updateOnlyUndoText(run, anchorName) : undoCounts(run)}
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
