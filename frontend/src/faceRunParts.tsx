import { faceUrl } from "./api";
import { usePerson } from "./hooks";
import { CheckIcon, WarnIcon } from "./icons";
import { plural, shortId } from "./merge";
import { faceRunFraction, faceRunHeadline, faceRunProgress, faceRunTone, HOLDING_NAME, writeLabel } from "./moves";
import { ROW_HEIGHT, RowList, RunProgress, Thumbnail } from "./RunParts";
import type { FaceMoveRun, FaceMoveUndoRun, MoveWriteKind, RunPerson } from "./types";

// The parts that the dialogs of a face move and of its undo share.

// Unnamed people are told apart by the tail of the id, and by a picture and a face count where those are read.
export const unnamed = (id: string): string => `an unnamed person (${shortId(id)})`;

// A person as a run recorded them, else as they are read now, else the tail of the id.
export function useRunName(id: string, recorded?: RunPerson | null): string {
  const read = usePerson(id || null);
  const name = recorded ? recorded.name : read?.name;
  if (name) return name;
  return recorded || read ? unnamed(id) : shortId(id);
}

export function UnnamedPerson({ text, face, faces }: { text: string; face: string | null | undefined; faces: number | null }) {
  return (
    <span data-testid="unnamed-person">
      {face && <img src={faceUrl(face, 160)} alt="" width={20} height={20} className="mr-1 inline-block h-5 w-5 rounded object-cover align-text-bottom ring-1 ring-line" />}
      {text}
      {faces !== null && `, ${plural(faces, "face", "faces")}`}
    </span>
  );
}

export function RunName({ id, recorded }: { id: string; recorded?: RunPerson | null }) {
  const read = usePerson(id || null);
  const text = useRunName(id, recorded);
  const name = recorded ? recorded.name : read?.name;
  if (name || (!read && !recorded)) return <>{text}</>;
  return <UnnamedPerson text={text} face={read?.thumbnail_face_id ?? recorded?.feature_face_id} faces={read?.face_count ?? null} />;
}

// Where a move sends its faces, which may be a person it creates.
export function MoveTarget({ run }: { run: FaceMoveRun }) {
  const id = run.target_id ?? "";
  // A move to no person names its holding person as the target, which is not read, being deleted.
  const made = !run.unassign && run.target_created && id !== "";
  const read = usePerson(made ? id : null);
  if (run.unassign) return <>no person</>;
  if (!run.new_person) return <RunName id={id} recorded={run.target} />;
  if (run.new_person.name) return <>a new person, {run.new_person.name}</>;
  if (!made) return <>a new unnamed person</>;
  return <UnnamedPerson text={`a new unnamed person (${shortId(id)})`} face={read?.thumbnail_face_id} faces={read?.face_count ?? null} />;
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

export function HoldingMayExist({ testId }: { testId: string }) {
  return (
    <p role="alert" data-testid={testId} className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
      A hidden person named &quot;{HOLDING_NAME}&quot; may have been created in Immich. Delete it there if it is present.
    </p>
  );
}

export function FaceRunProgress<T extends FaceMoveRun | FaceMoveUndoRun>({ run, onState }: { run: T; onState: (run: T) => void }) {
  const undo = run.kind === "face_move_undo";
  const dry = run.mode === "dry_run";
  const unassigning = run.kind === "face_move" && run.unassign;
  return (
    <RunProgress
      run={run}
      onState={onState}
      title={undo ? (dry ? "Simulating undo" : "Undoing the move") : dry ? "Simulating a move" : "Moving faces"}
      stopLabel="Stop after this group"
      stopTitle={
        dry
          ? "Stop this simulation after the group of faces in progress. Nothing is sent to Immich, so stopping changes nothing."
          : unassigning
            ? "Stop after the group of faces in progress. The run still tries to return the faces already sent to unassigned."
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
