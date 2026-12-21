import { useEffect, useState } from "react";
import { getJson, isAbort, messageOf } from "./api";
import { usePersonName } from "./hooks";
import MergeDialog from "./MergeDialog";
import { outcomeLabel, runCounts, toneOf } from "./merge";
import { Card } from "./ui";
import type { Candidate, MergeRun, UndoRun } from "./types";
import UndoDialog from "./UndoDialog";
import { UNDO_KIND, undoCounts, undoTone } from "./undo";

const NO_LOOKUP: ReadonlyMap<string, Candidate> = new Map();
const SHOWN = 10;

type Listed = MergeRun | UndoRun;

function Anchor({ id }: { id: string }) {
  return <span title={id}>{usePersonName(id)}</span>;
}

const modeText = (run: Listed): string => (run.mode === "dry_run" ? "Dry run" : run.mode === "live" ? "Live" : "Unknown mode");

const toneText = (run: Listed): string => ((run.kind === "merge" ? toneOf(run) : undoTone(run)) === "good" ? "text-ok-fg" : "text-warn-fg");

const newest = (merges: readonly Listed[], undos: readonly Listed[]): Listed[] =>
  [...merges, ...undos].sort((a, b) => b.journal_id - a.journal_id).slice(0, SHOWN);

export default function RecentMerges() {
  const [runs, setRuns] = useState<Listed[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState<Listed | null>(null);
  const [opening, setOpening] = useState<string | null>(null);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    Promise.all([
      getJson<MergeRun[]>(`/api/merges?limit=${SHOWN}`, controller.signal),
      getJson<UndoRun[]>(`/api/merges?limit=${SHOWN}&kind=${UNDO_KIND}`, controller.signal),
    ]).then(
      ([merges, undos]) => setRuns(newest(merges, undos)),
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
      <Card title="Recent merges">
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
                  title={
                    opening !== null
                      ? "Another run is being opened"
                      : run.kind === "merge"
                        ? "Open the report of this merge. Opening it sends nothing to Immich."
                        : "Open the report of this undo. Opening it sends nothing to Immich."
                  }
                  data-kind={run.kind}
                  className="flex w-full flex-wrap items-center gap-x-4 gap-y-1 rounded px-2 py-2 text-left hover:bg-raised focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
                >
                  <time dateTime={run.started_at} className="w-44 shrink-0 tabular-nums">
                    {new Date(run.started_at).toLocaleString()}
                  </time>
                  <span className="min-w-0 flex-1 truncate font-medium">
                    {run.kind === "merge_undo" && <span className="mr-2 rounded bg-raised px-1.5 text-xs text-muted">Undo of merge {run.merge_id}</span>}
                    <Anchor id={run.anchor_id} />
                  </span>
                  <span className="text-muted">{modeText(run)}</span>
                  <span className={toneText(run)}>{outcomeLabel(run)}</span>
                  <span className="text-muted tabular-nums">{run.kind === "merge" ? runCounts(run) : undoCounts(run)}</span>
                </button>
              </li>
            ))}
          </ul>
        )}
      </Card>
      {open !== null && open.kind === "merge" && (
        <MergeDialog
          confirm={null}
          initialRun={open}
          readOnly
          lookup={NO_LOOKUP}
          onClose={() => setOpen(null)}
          onUndone={() => setReload((count) => count + 1)}
        />
      )}
      {open !== null && open.kind === "merge_undo" && <UndoDialog merge={null} initialRun={open} onClose={() => setOpen(null)} />}
    </div>
  );
}
