import { useCallback, useMemo, useState } from "react";
import { useMergePolling } from "./hooks";
import type { RunOwner } from "./MoveDialog";
import { MOVE_KIND } from "./moves";
import type { FaceMoveRun, FaceMoveUndoRun } from "./types";

// The one owner of the face moves and undos under way, which outlives both views of a person and the people browser.

export type AnyMoveRun = FaceMoveRun | FaceMoveUndoRun;

// A person's move, and its undo where one started, until their report is closed or their banner dismissed.
export interface StartedRun {
  move: FaceMoveRun | null;
  undo: FaceMoveUndoRun | null;
}

interface Held {
  runs: ReadonlyMap<string, StartedRun>;
  // How many start requests of each person are unanswered.
  sending: ReadonlyMap<string, number>;
  // Why a start was refused after the view that asked for it was left.
  refused: ReadonlyMap<string, string>;
  // The faces a live move took, until the person's view has dropped them from its selection.
  taken: ReadonlyMap<string, readonly string[]>;
  // The ids of the runs whose end was acted on.
  settled: ReadonlySet<string>;
  // The ids of the ended runs a banner has told, which the people browser then leaves alone.
  told: ReadonlySet<string>;
}

const NOTHING: Held = { runs: new Map(), sending: new Map(), refused: new Map(), taken: new Map(), settled: new Set(), told: new Set() };

function without<V>(map: ReadonlyMap<string, V>, key: string): ReadonlyMap<string, V> {
  if (!map.has(key)) return map;
  const next = new Map(map);
  next.delete(key);
  return next;
}

// An answer that says a run is running never replaces one that says it ended.
export const newer = <T extends AnyMoveRun>(held: T | null | undefined, run: T): T => (held?.run_id === run.run_id && held.state === "done" ? held : run);

function recorded(previous: Held, run: AnyMoveRun): Held {
  // A late answer to Stop is of a run that has ended, whose report may be closed.
  if (previous.settled.has(run.run_id)) return previous;
  const held = previous.runs.get(run.person_id);
  const next: StartedRun =
    run.kind === MOVE_KIND
      ? { move: newer(held?.move, run), undo: held?.move?.run_id === run.run_id ? held.undo : null }
      : { move: held?.move ?? null, undo: newer(held?.undo, run) };
  if (held && held.move === next.move && held.undo === next.undo) return previous;
  return { ...previous, runs: new Map(previous.runs).set(run.person_id, next) };
}

function counted(sending: ReadonlyMap<string, number>, personId: string, delta: number): ReadonlyMap<string, number> {
  const count = (sending.get(personId) ?? 0) + delta;
  return count > 0 ? new Map(sending).set(personId, count) : without(sending, personId);
}

export function useMoveRuns() {
  const [held, setHeld] = useState(NOTHING);
  const record = useCallback((run: AnyMoveRun) => setHeld((previous) => recorded(previous, run)), []);
  // Takes a start request as it is sent, so its answer is kept whatever is on screen by then.
  const send = useCallback((personId: string, request: Promise<AnyMoveRun>) => {
    setHeld((previous) => ({ ...previous, sending: counted(previous.sending, personId, 1), refused: without(previous.refused, personId) }));
    const answered = (previous: Held): Held => ({ ...previous, sending: counted(previous.sending, personId, -1) });
    request.then(
      (run) => setHeld((previous) => answered(recorded(previous, run))),
      () => setHeld(answered),
    );
  }, []);
  const refuse = useCallback((personId: string, detail: string) => setHeld((previous) => ({ ...previous, refused: new Map(previous.refused).set(personId, detail) })), []);
  const dismissRefusal = useCallback((personId: string) => setHeld((previous) => ({ ...previous, refused: without(previous.refused, personId) })), []);
  const close = useCallback(
    (personId: string, runId: string) =>
      setHeld((previous) => {
        const each = previous.runs.get(personId);
        return (each?.undo ?? each?.move)?.run_id === runId ? { ...previous, runs: without(previous.runs, personId) } : previous;
      }),
    [],
  );
  const settle = useCallback(
    (run: AnyMoveRun) =>
      setHeld((previous) => {
        const settled = new Set(previous.settled).add(run.run_id);
        if (run.kind !== MOVE_KIND || run.mode !== "live") return { ...previous, settled };
        const faces = [...(previous.taken.get(run.person_id) ?? []), ...run.moved.map((item) => item.id)];
        return { ...previous, settled, taken: new Map(previous.taken).set(run.person_id, faces) };
      }),
    [],
  );
  const tell = useCallback((runId: string) => setHeld((previous) => (previous.told.has(runId) ? previous : { ...previous, told: new Set(previous.told).add(runId) })), []);
  const dropTaken = useCallback((personId: string) => setHeld((previous) => ({ ...previous, taken: without(previous.taken, personId) })), []);

  // One run holds the run slot at a time, and it is followed to its end whether or not a dialog shows it.
  const running = [...held.runs.values()].flatMap((each) => [each.undo, each.move]).find((run) => run?.state === "running");
  useMergePolling<AnyMoveRun>(running?.run_id ?? null, record);

  const ended = [...held.runs.values()]
    .flatMap((each) => [each.move, each.undo])
    .filter((run): run is AnyMoveRun => run !== null && run.state === "done" && !held.settled.has(run.run_id));

  return { runs: held.runs, sending: held.sending, refused: held.refused, taken: held.taken, told: held.told, ended, record, send, refuse, dismissRefusal, close, settle, tell, dropTaken };
}

export type MoveRuns = ReturnType<typeof useMoveRuns>;

// What a dialog on a person's runs tells the owner.
export function useRunOwner({ send, record, refuse }: MoveRuns, personId: string): RunOwner {
  return useMemo(() => ({ send: (request: Promise<AnyMoveRun>) => send(personId, request), record, refuse: (detail: string) => refuse(personId, detail) }), [send, record, refuse, personId]);
}
