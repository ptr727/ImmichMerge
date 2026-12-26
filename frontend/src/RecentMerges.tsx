import { useEffect, useState } from "react";
import { getJson, isAbort, messageOf } from "./api";
import { usePersonName } from "./hooks";
import MergeDialog from "./MergeDialog";
import { isUpdateOnly, outcomeLabel, runCounts, toneOf, updateOnlyText, updateOnlyUndoText } from "./merge";
import MoveDialog from "./MoveDialog";
import { faceRunCounts, faceRunTone, isFaceRun, MOVE_KIND, MOVE_UNDO_KIND } from "./moves";
import MoveUndoDialog from "./MoveUndoDialog";
import { Card } from "./ui";
import type { Candidate, FaceMoveRun, FaceMoveUndoRun, MergeRun, UndoRun } from "./types";
import UndoDialog from "./UndoDialog";
import { UNDO_KIND, undoCounts, undoTone } from "./undo";

const NO_LOOKUP: ReadonlyMap<string, Candidate> = new Map();
const SHOWN = 10;

type Listed = MergeRun | UndoRun | FaceMoveRun | FaceMoveUndoRun;

const KINDS = ["merge", UNDO_KIND, MOVE_KIND, MOVE_UNDO_KIND];

function Anchor({ id }: { id: string }) {
  return <span title={id}>{usePersonName(id)}</span>;
}

// The people a run is about: a merge's anchor, or the two ends of a move.
function Subject({ run }: { run: Listed }) {
  if (run.kind === "merge" || run.kind === "merge_undo") return <Anchor id={run.anchor_id} />;
  return (
    <>
      <Anchor id={run.person_id} /> to {run.target_id === null ? "a new person" : <Anchor id={run.target_id} />}
    </>
  );
}

const modeText = (run: Listed): string => (run.mode === "dry_run" ? "Dry run" : run.mode === "live" ? "Live" : "Unknown mode");

function toneText(run: Listed): string {
  const tone = isFaceRun(run) ? faceRunTone(run) : run.kind === "merge" ? toneOf(run) : undoTone(run);
  return tone === "good" ? "text-ok-fg" : "text-warn-fg";
}

const counts = (run: Listed): string => (isFaceRun(run) ? faceRunCounts(run) : run.kind === "merge" ? runCounts(run) : undoCounts(run));

// An undo with nothing to recreate or release is the undo of a run that only named or hid its anchor.
const changesOnly = (run: Listed): run is MergeRun | UndoRun =>
  (run.kind === "merge" && isUpdateOnly(run)) || (run.kind === "merge_undo" && run.totals.people + run.totals.faces + run.totals.loose_faces === 0);

function Change({ run }: { run: MergeRun | UndoRun }) {
  const name = usePersonName(run.anchor_id);
  return <>{run.kind === "merge" ? updateOnlyText(run, name) : updateOnlyUndoText(run, name)}</>;
}

const NOUNS: Record<Listed["kind"], string> = { merge: "merge", merge_undo: "undo", face_move: "move", face_move_undo: "undo" };

const newest = (runs: readonly Listed[]): Listed[] => [...runs].sort((a, b) => b.journal_id - a.journal_id).slice(0, SHOWN);

export default function RecentMerges() {
  const [runs, setRuns] = useState<Listed[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState<Listed | null>(null);
  const [opening, setOpening] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const again = () => setReload((count) => count + 1);

  useEffect(() => {
    const controller = new AbortController();
    Promise.all(KINDS.map((kind) => getJson<Listed[]>(`/api/merges?limit=${SHOWN}${kind === "merge" ? "" : `&kind=${kind}`}`, controller.signal))).then(
      (lists) => setRuns(newest(lists.flat())),
      (failure: unknown) => {
        if (!isAbort(failure)) setError(messageOf(failure));
      },
    );
    return () => controller.abort();
  }, [reload]);

  const show = (run: Listed) => {
    setOpening(run.run_id);
    setError(null);
    getJson<Listed>(`/api/merge/${encodeURIComponent(run.run_id)}`).then(
      (full) => {
        setOpening(null);
        setOpen(full);
      },
      (failure: unknown) => {
        setOpening(null);
        setError(messageOf(failure));
      },
    );
  };

  return (
    <div className="md:col-span-2">
      <Card title="Recent merges and moves">
        {error !== null && <p role="alert" className="text-bad-fg">{error}</p>}
        {runs !== null && runs.length === 0 && <p className="text-muted">No merge has run yet.</p>}
        {runs !== null && runs.length > 0 && (
          <ul className="divide-y divide-line" data-testid="recent-merges">
            {runs.map((run) => (
              <li key={run.run_id}>
                <button
                  type="button"
                  onClick={() => show(run)}
                  disabled={opening !== null}
                  title={opening !== null ? "Another run is being opened" : `Open the report of this ${NOUNS[run.kind]}. Opening it sends nothing to Immich.`}
                  data-kind={run.kind}
                  className="flex w-full flex-wrap items-center gap-x-4 gap-y-1 rounded px-2 py-2 text-left hover:bg-raised focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
                >
                  <time dateTime={run.started_at} className="w-44 shrink-0 tabular-nums">
                    {new Date(run.started_at).toLocaleString()}
                  </time>
                  <span className="min-w-0 flex-1 truncate font-medium">
                    {run.kind === "merge_undo" && <span className="mr-2 rounded bg-raised px-1.5 text-xs text-muted">Undo of merge {run.merge_id}</span>}
                    {run.kind === "face_move" && <span className="mr-2 rounded bg-raised px-1.5 text-xs text-muted">Move {run.journal_id}</span>}
                    {run.kind === "face_move_undo" && <span className="mr-2 rounded bg-raised px-1.5 text-xs text-muted">Undo of move {run.move_id}</span>}
                    <Subject run={run} />
                  </span>
                  <span className="text-muted">{modeText(run)}</span>
                  <span className={toneText(run)}>{outcomeLabel(run)}</span>
                  <span className="text-muted tabular-nums">{changesOnly(run) ? <Change run={run} /> : counts(run)}</span>
                </button>
              </li>
            ))}
          </ul>
        )}
      </Card>
      {open !== null && open.kind === "merge" && (
        <MergeDialog confirm={null} initialRun={open} readOnly lookup={NO_LOOKUP} onClose={() => setOpen(null)} onUndone={again} />
      )}
      {open !== null && open.kind === "merge_undo" && <UndoDialog merge={null} initialRun={open} onClose={() => setOpen(null)} />}
      {open !== null && open.kind === "face_move" && (
        <MoveDialog
          request={null}
          initialRun={open}
          status={null}
          onClose={(finished, undone) => {
            setOpen(null);
            if (finished !== null || undone) again();
          }}
        />
      )}
      {open !== null && open.kind === "face_move_undo" && (
        <MoveUndoDialog
          move={null}
          initialRun={open}
          onClose={() => {
            setOpen(null);
            if (open.state === "running") again();
          }}
        />
      )}
    </div>
  );
}
