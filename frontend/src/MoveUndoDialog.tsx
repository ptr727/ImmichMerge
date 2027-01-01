import { useCallback, useRef, useState } from "react";
import { ApiError, isLostAnswer, messageOf, postJson } from "./api";
import { followStart } from "./lostStart";
import { FaceRunProgress, Headline, RunError, RunName, useRunName, WriteList } from "./faceRunParts";
import { formatCount, plural } from "./merge";
import Modal, { buttonClass, primaryClass } from "./Modal";
import type { RunOwner } from "./MoveDialog";
import { useHere } from "./hooks";
import { coverText, HOLDING_NAME, moveReason, onlyCoverFailed, takenFaces } from "./moves";
import { newer } from "./moveRuns";
import type { FaceMoveRun, FaceMoveUndoRun } from "./types";

function MoveSource({ move }: { move: FaceMoveRun }) {
  return move.unassign ? <>no person</> : <RunName id={move.target_id ?? ""} recorded={move.target} />;
}

function Confirm({ move, owner, onStarted, onCancel }: { move: FaceMoveRun; owner?: RunOwner; onStarted: (run: FaceMoveUndoRun) => void; onCancel: () => void }) {
  const here = useHere();
  const [sending, setSending] = useState(false);
  const [refusal, setRefusal] = useState<string | null>(null);
  const from = useRunName(move.person_id, move.person);
  const resuming = move.unfinished_undo_id !== null;
  const took = takenFaces(move).size;
  const send = () => {
    setSending(true);
    setRefusal(null);
    const request = postJson<FaceMoveUndoRun>(`/api/face-moves/${encodeURIComponent(move.run_id)}/undo`, {});
    const sent = followStart(request, "the undo", (run) => run.kind === "face_move_undo" && run.move_id === move.journal_id);
    owner?.send(sent);
    sent.then(onStarted, (error: unknown) => {
      setSending(false);
      const detail = error instanceof ApiError ? error.detail : messageOf(error);
      setRefusal(detail);
      if (!here.current) owner?.refuse(isLostAnswer(error) ? detail : `The undo did not start: ${detail}`);
    });
  };
  return (
    <Modal
      title={resuming ? "Resume this undo" : "Undo this move"}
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
            title={sending ? "The undo is being started" : "Move the faces back in Immich. When dry run is on in Settings, the undo is only simulated and nothing is sent to Immich."}
            className={primaryClass}
          >
            {sending ? "Starting..." : resuming ? "Resume undo" : "Undo move"}
          </button>
        </>
      }
    >
      <p data-testid="move-undo-summary">
        {resuming
          ? `Undo run ${move.unfinished_undo_id} did not finish. Resuming moves what is left back to `
          : `Undoing moves up to ${plural(took, "face", "faces")} back to `}
        <RunName id={move.person_id} recorded={move.person} /> from <MoveSource move={move} />.
      </p>
      <ul className="list-disc space-y-1 pl-5 text-muted">
        {move.unassign ? (
          <li>A face that Immich or somebody has put on another person since is left there, and so is one that cannot be checked.</li>
        ) : (
          <li>A face that was moved since, or that cannot be checked, is left where it is. Use Move to... to move it back.</li>
        )}
        <li>Where the move took the face that was {from}&apos;s cover picture, the cover is put back if nothing changed it since.</li>
        {!move.unassign && move.target_created && <li>The person the move created is not deleted. Where this leaves it with no face, Immich removes it at night.</li>}
        <li>An undo that stops or fails can be run again, and does what is left.</li>
      </ul>
      {refusal !== null && (
        <p role="alert" data-testid="move-undo-refusal" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          {refusal}
        </p>
      )}
    </Modal>
  );
}

function Report({ run, onClose }: { run: FaceMoveUndoRun; onClose: () => void }) {
  const to = useRunName(run.unassign ? "" : run.target_id);
  const rows = (items: readonly { id: string }[], detail: string | null) => items.map((item) => ({ id: item.id, kind: "face" as const, detail }));
  const skipped = run.skipped.map((item) => ({ id: item.id, kind: item.kind, detail: moveReason(item.reason, true, run.unassign) }));
  const notAttempted = run.not_attempted.map((item) => ({ id: item.id, kind: item.kind, detail: moveReason(item.reason, true, run.unassign) }));
  const failed = run.failed.map((item) => ({ id: item.id, kind: item.kind, detail: item.error }));
  const inFlight = run.in_flight.map((item) => ({ id: item.id, kind: item.kind, detail: null }));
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
      <Headline run={run} />
      <p className="text-muted">
        Undo of move {run.move_id}, back to <RunName id={run.person_id} /> from {run.unassign ? "no person" : <RunName id={run.target_id} />}, started {new Date(run.started_at).toLocaleString()}
        {run.mode === "dry_run" && ", dry run, nothing was sent to Immich"}
      </p>
      <RunError run={run} />
      <WriteList title="Moved back" rows={rows(run.returned, null)} testId="undo-returned" />
      <WriteList title="Left as they are" rows={skipped} testId="undo-skipped" />
      <WriteList title="Failed" rows={failed} testId="undo-failed" />
      <WriteList title="Not attempted" rows={notAttempted} testId="undo-not-attempted" />
      {inFlight.length > 0 && <WriteList title={run.mode === "dry_run" ? "In flight when interrupted" : "May have moved"} rows={inFlight} testId="undo-in-flight" />}
      {run.unsent.length > 0 && <WriteList title="Not sent to Immich" rows={rows(run.unsent, null)} testId="undo-unsent" />}
      {/* A simulation answers that the cover needed no change, whatever a live undo would do. */}
      {run.mode !== "dry_run" && (
        <p className="text-muted" data-testid="undo-cover">
          {coverText(run.cover)}
        </p>
      )}
      {onlyCoverFailed(run) && (
        <p data-testid="undo-cover-retry" className="rounded bg-warn-bg px-3 py-2 text-warn-fg">
          The undo can be run again to put the cover picture back, from the move&apos;s report or from Recent merges and moves on the Status page.
        </p>
      )}
      {run.mode !== "dry_run" && run.remaining > 0 && (
        <p data-testid="undo-remaining" className="rounded bg-warn-bg px-3 py-2 text-warn-fg">
          {plural(run.remaining, "face the move took is", "faces the move took are")} not back. The undo can be run again, from the move&apos;s report or from Recent merges and moves on the
          Status page.
        </p>
      )}
      {run.target_emptied && (
        <p data-testid="undo-emptied" className="rounded bg-warn-bg px-3 py-2 text-warn-fg first-letter:uppercase">
          {run.unassign ? `The hidden person named "${HOLDING_NAME}"` : to} now has no face, and Immich removes such a person at night.
        </p>
      )}
      <p className="text-muted">
        Run {run.journal_id}, {formatCount(run.done.faces_returned)} of {plural(run.totals.faces, "face", "faces")} moved back
      </p>
    </Modal>
  );
}

interface Props {
  // Set to ask for confirmation first. Without it the dialog opens on `initialRun`.
  move: FaceMoveRun | null;
  initialRun: FaceMoveUndoRun | null;
  // The undo started inside this dialog, else null.
  onClose: (undoId: number | null) => void;
  onStarted?: (undo: FaceMoveUndoRun) => void;
  owner?: RunOwner;
}

export default function MoveUndoDialog({ move, initialRun, onClose, onStarted, owner }: Props) {
  const [run, setRun] = useState<FaceMoveUndoRun | null>(initialRun);
  const started = useRef<number | null>(null);
  const onState = useCallback(
    (next: FaceMoveUndoRun) => {
      owner?.record(next);
      setRun((held) => newer(held, next));
    },
    [owner],
  );
  const begun = useCallback((next: FaceMoveUndoRun) => {
    started.current = next.journal_id;
    onStarted?.(next);
    setRun(next);
  }, [onStarted]);
  const finish = () => onClose(started.current);
  if (run === null) return move === null ? null : <Confirm move={move} owner={owner} onStarted={begun} onCancel={finish} />;
  if (run.state === "running") return <FaceRunProgress run={run} onState={onState} />;
  return <Report run={run} onClose={finish} />;
}
