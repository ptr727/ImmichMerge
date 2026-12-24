import { useState } from "react";
import { faceUrl } from "./api";
import { personLabel, usePerson } from "./hooks";
import { CheckIcon, WarnIcon } from "./icons";
import { shortId } from "./merge";
import { faceRunFraction, faceRunHeadline, faceRunProgress, faceRunTone, writeLabel } from "./moves";
import { ROW_HEIGHT, RowList, RunProgress } from "./RunParts";
import type { FaceMoveRun, FaceMoveUndoRun, MoveWriteKind, RunPerson } from "./types";

// The parts that the dialogs of a face move and of its undo share.

// A person as a run recorded them, else as they are read now.
export function useRunName(id: string, recorded?: RunPerson | null): string {
  const read = usePerson(id || null);
  if (!recorded) return personLabel(read, id);
  return recorded.name || "Unnamed";
}

function Thumbnail({ face }: { face: string | null }) {
  const [broken, setBroken] = useState(false);
  if (face === null || broken) return <span className="h-8 w-8 shrink-0 rounded bg-raised ring-1 ring-line" aria-hidden="true" />;
  return <img src={faceUrl(face, 160)} alt="" width={32} height={32} onError={() => setBroken(true)} className="h-8 w-8 shrink-0 rounded object-cover ring-1 ring-line" />;
}

export interface WriteRow {
  id: string;
  kind: MoveWriteKind;
  detail: string | null;
}

export function WriteList({ title, rows, testId }: { title: string; rows: WriteRow[]; testId: string }) {
  return (
    <RowList title={title} items={rows} testId={testId}>
      {(item) => (
        <div className="flex items-center gap-3 px-2" style={{ height: ROW_HEIGHT }} data-testid="run-face" data-item-id={item.id}>
          <Thumbnail face={item.kind === "face" ? item.id : null} />
          <span className="min-w-0 flex-1 truncate">
            <span className="font-medium">{writeLabel(item.kind)}</span>
            {item.kind === "face" && <span className="text-xs text-muted"> {shortId(item.id)}</span>}
          </span>
          {item.detail !== null && (
            <span className="max-w-[65%] truncate text-xs text-muted" title={item.detail}>
              {item.detail}
            </span>
          )}
        </div>
      )}
    </RowList>
  );
}

export function Headline({ run }: { run: FaceMoveRun | FaceMoveUndoRun }) {
  const good = faceRunTone(run) === "good";
  return (
    <p
      role="status"
      data-testid="face-run-headline"
      data-tone={good ? "good" : "attention"}
      className={`flex items-center gap-2 rounded px-3 py-2 font-semibold ${good ? "bg-ok-bg text-ok-fg" : "bg-warn-bg text-warn-fg"}`}
    >
      {good ? <CheckIcon className="h-4 w-4 shrink-0" /> : <WarnIcon className="h-4 w-4 shrink-0" />}
      {faceRunHeadline(run)}
    </p>
  );
}

export function RunError({ run }: { run: FaceMoveRun | FaceMoveUndoRun }) {
  if (run.error === null) return null;
  return (
    <p role="alert" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
      {run.error}
    </p>
  );
}

export function FaceRunProgress<T extends FaceMoveRun | FaceMoveUndoRun>({ run, onState }: { run: T; onState: (run: T) => void }) {
  const undo = run.kind === "face_move_undo";
  const dry = run.mode === "dry_run";
  return (
    <RunProgress
      run={run}
      onState={onState}
      title={undo ? (dry ? "Simulating undo" : "Undoing the move") : dry ? "Simulating a move" : "Moving faces"}
      stopLabel="Stop after this group"
      stopTitle={
        dry
          ? "Stop this simulation after the group of faces in progress. Nothing is sent to Immich, so stopping changes nothing."
          : "Stop after the group of faces in progress. What was already sent stays where it went."
      }
      testPrefix="face-run"
      label={undo ? "Undo progress" : "Move progress"}
      text={faceRunProgress(run)}
      fraction={faceRunFraction(run)}
      note="The run keeps going if this page is closed. Stopping ends it after the group of faces in progress."
    />
  );
}
