import { useEffect, useState } from "react";
import { MoveTarget, RunName } from "./faceRunParts";
import { DismissIcon } from "./icons";
import MoveDialog from "./MoveDialog";
import { faceRunCounts, faceRunHeadline, faceRunTone } from "./moves";
import { useRunOwner, type MoveRuns, type StartedRun } from "./moveRuns";
import MoveUndoDialog from "./MoveUndoDialog";
import { RunBanner } from "./RunParts";
import { buttonClass } from "./Modal";
import type { FaceMoveRun, FaceMoveUndoRun, Status } from "./types";

// What is told about a face move outside its person's faces view, and the banner that view shares.

interface BannerProps {
  onReport: () => void;
  onDismiss: () => void;
}

function bannerHeadline(run: FaceMoveRun): string {
  if (run.undo_run_id !== null) return "Move undone";
  return run.unfinished_undo_id !== null ? "Move partly undone" : faceRunHeadline(run);
}

export function MoveBanner({ run, onReport, onDismiss }: BannerProps & { run: FaceMoveRun }) {
  const good = run.undo_run_id !== null || (run.unfinished_undo_id === null && faceRunTone(run) === "good");
  return (
    <RunBanner good={good} testId="move-banner" reportTitle="Open the report of this move. Nothing is sent to Immich by opening it." onReport={onReport} onDismiss={onDismiss}>
      {bannerHeadline(run)}: {faceRunCounts(run)} from <RunName id={run.person_id} recorded={run.person} /> to <MoveTarget run={run} />
    </RunBanner>
  );
}

function UndoBanner({ run, onReport, onDismiss }: BannerProps & { run: FaceMoveUndoRun }) {
  return (
    <RunBanner good={faceRunTone(run) === "good"} testId="move-banner" reportTitle="Open the report of this undo. Nothing is sent to Immich by opening it." onReport={onReport} onDismiss={onDismiss}>
      {faceRunHeadline(run)}: {faceRunCounts(run)} back to <RunName id={run.person_id} /> from {run.unassign ? "no person" : <RunName id={run.target_id} />}
    </RunBanner>
  );
}

// One person's ended run, told by a banner over whatever the user is doing.
function Notice({ personId, started, runs, status, onDialog }: { personId: string; started: StartedRun; runs: MoveRuns; status: Status | null; onDialog: (open: boolean) => void }) {
  const [open, show] = useState(false);
  useEffect(() => {
    if (!open) return;
    onDialog(true);
    return () => onDialog(false);
  }, [open, onDialog]);
  const owner = useRunOwner(runs, personId);
  const { move, undo } = started;
  const { tell } = runs;
  const latest = undo?.state === "done" ? undo.run_id : (move?.run_id ?? null);
  useEffect(() => {
    if (latest !== null) tell(latest);
  }, [latest, tell]);
  const dismiss = () => {
    if (latest !== null) runs.close(personId, latest);
  };
  return (
    <>
      {/* No banner while the undo runs, since dismissing it would drop the undo before its end. */}
      {undo?.state === "running" ? null : undo?.state === "done" ? (
        <UndoBanner run={undo} onReport={() => show(true)} onDismiss={dismiss} />
      ) : (
        move !== null && <MoveBanner run={move} onReport={() => show(true)} onDismiss={dismiss} />
      )}
      {open && undo !== null && <MoveUndoDialog move={null} initialRun={undo} owner={owner} onClose={() => show(false)} />}
      {open && undo === null && move !== null && <MoveDialog request={null} initialRun={move} status={status} owner={owner} onClose={() => show(false)} />}
    </>
  );
}

interface NoticesProps {
  runs: MoveRuns;
  status: Status | null;
  // The person whose faces view is on screen, which tells its own runs, else null.
  shown: string | null;
  // Whether a running or ended run also tells itself in a dialog, so that no banner is drawn for it.
  attached: boolean;
  onDialog: (open: boolean) => void;
}

export function MoveNotices({ runs, status, shown, attached, onDialog }: NoticesProps) {
  const ended = attached ? [] : [...runs.runs].filter(([personId, each]) => personId !== shown && (each.move?.state === "done" || each.undo?.state === "done"));
  return (
    <>
      {[...runs.refused]
        .filter(([personId]) => personId !== shown)
        .map(([personId, detail]) => (
          <p key={personId} role="alert" data-testid="move-not-started" className="flex items-center gap-3 border-b border-line bg-bad-bg px-3 py-1.5 text-sm text-bad-fg">
            <span className="flex-1">
              <RunName id={personId} />: {detail}
            </span>
            <button type="button" title="Close this message" aria-label="Dismiss" onClick={() => runs.dismissRefusal(personId)} className={`${buttonClass} flex items-center px-2`}>
              <DismissIcon />
            </button>
          </p>
        ))}
      {ended.map(([personId, started]) => (
        <Notice key={personId} personId={personId} started={started} runs={runs} status={status} onDialog={onDialog} />
      ))}
    </>
  );
}

// Over the people browser a move or undo that is running or has just ended shows its progress and report, as a merge does.
export function AttachedMove({ runs, status }: { runs: MoveRuns; status: Status | null }) {
  const first = [...runs.runs].find(([, each]) => {
    const latest = each.undo ?? each.move;
    return latest !== null && (latest.state === "running" || !runs.told.has(latest.run_id));
  });
  return first === undefined ? null : <Attached key={first[0]} personId={first[0]} started={first[1]} runs={runs} status={status} />;
}

function Attached({ personId, started, runs, status }: { personId: string; started: StartedRun; runs: MoveRuns; status: Status | null }) {
  const owner = useRunOwner(runs, personId);
  const { move, undo } = started;
  const close = (run: { run_id: string }) => runs.close(personId, run.run_id);
  if (undo !== null) return <MoveUndoDialog key={undo.run_id} move={null} initialRun={undo} owner={owner} onClose={() => close(undo)} />;
  if (move === null) return null;
  return <MoveDialog key={move.run_id} request={null} initialRun={move} status={status} owner={owner} unreported onClose={() => close(move)} />;
}
