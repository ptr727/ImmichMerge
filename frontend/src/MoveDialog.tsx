import { useCallback, useId, useRef, useState } from "react";
import { ApiError, faceUrl, getJson, isLostAnswer, messageOf, postJson, readCurrentRun } from "./api";
import { followStart, inMode, sameItems } from "./lostStart";
import { TILE, TileSheet } from "./ContactSheet";
import { FaceRunProgress, Headline, HoldingMayExist, MoveTarget, RunError, RunName, UnnamedPerson, unnamed, useRunName, WriteList } from "./faceRunParts";
import { useDebounced, useHere, useJson } from "./hooks";
import { WarnIcon } from "./icons";
import { activeRunName, DRY_RUN_REASON, formatCount, plural } from "./merge";
import Modal, { buttonClass, primaryClass } from "./Modal";
import { facesMayBeHeld, HOLDING_NAME, isMoveResumable, isMoveUndoable, isUnverified, moveHoldingState, moveMode, moveReason, stillAssigned, suggestions } from "./moves";
import { newer } from "./moveRuns";
import MoveUndoDialog from "./MoveUndoDialog";
import { flightText } from "./undo";
import { peopleUrl, SEARCH_DEBOUNCE_MS } from "./people";
import type { ActiveRun, FaceMoveRun, FaceMoveUndoRun, OutlierFace, PeoplePage, Person, Status } from "./types";
import { SteadyLabel } from "./ui";

const SEARCH_LIMIT = 20;

export interface MoveRequest {
  // The person the faces leave.
  person: Person;
  faces: readonly OutlierFace[];
}

interface Chosen {
  kind: "person";
  id: string;
  name: string;
  face: string;
  // The person's face count, where the list it was chosen from gives it.
  faces: number | null;
}

type Target = Chosen | { kind: "new" } | { kind: "none" };

// Who a dialog tells about its runs, so that they are followed after it is gone.
export interface RunOwner {
  send: (request: Promise<FaceMoveRun | FaceMoveUndoRun>) => void;
  record: (run: FaceMoveRun | FaceMoveUndoRun) => void;
  // A refusal that arrived after the dialog was gone.
  refuse: (detail: string) => void;
}

const nameOf = (person: Person): string => person.name || unnamed(person.id);

const holdsOffMoves = (run: ActiveRun): string => `${activeRunName(run)} is active, so no faces can move until it ends.`;

const faceKey = (face: OutlierFace): string => face.id;
const faceTile = (face: OutlierFace) => <img src={faceUrl(face.id, 160)} alt="Face to move" width={TILE} height={TILE} decoding="async" draggable={false} className="block h-full w-full object-cover" />;

interface ChoiceProps {
  group: string;
  id: string;
  face: string;
  name: string;
  note: string;
  checked: boolean;
  onChoose: () => void;
}

function Choice({ group, id, face, name, note, checked, onChoose }: ChoiceProps) {
  return (
    <label className="flex cursor-pointer items-center gap-3 rounded px-2 py-1 hover:bg-raised has-focus-visible:ring-2 has-focus-visible:ring-accent has-checked:bg-raised" data-testid="move-choice" data-person={id}>
      <input type="radio" name={group} checked={checked} onChange={onChoose} />
      <img src={faceUrl(face, 160)} alt="" width={32} height={32} className="h-8 w-8 shrink-0 rounded object-cover ring-1 ring-line" />
      <span className="min-w-0 flex-1 truncate font-medium">{name}</span>
      <span className="shrink-0 text-xs text-muted">{note}</span>
    </label>
  );
}

interface ConfirmProps {
  request: MoveRequest;
  status: Status | null;
  owner?: RunOwner;
  onStarted: (run: FaceMoveRun) => void;
  onCancel: () => void;
  onNotReady?: () => void;
}

function Confirm({ request, status, owner, onStarted, onCancel, onNotReady }: ConfirmProps) {
  const here = useHere();
  const { person, faces } = request;
  const group = useId();
  const [target, setTarget] = useState<Target | null>(null);
  const [newName, setNewName] = useState("");
  const [search, setSearch] = useState("");
  const [sending, setSending] = useState(false);
  const [openedBeforeStatus] = useState(status === null);
  const [refusal, setRefusal] = useState<string | null>(null);
  const query = useDebounced(search.trim(), SEARCH_DEBOUNCE_MS);
  const found = useJson<PeoplePage>(`${peopleUrl({ q: query, named: "all", hidden: true, minFaces: 1, sort: "faces" }, 0, SEARCH_LIMIT)}&holding=false`);
  const suggested = suggestions(faces);
  const listed = new Set([person.id, ...suggested.map((item) => item.other.person_id)]);
  const results = (found.data?.people ?? []).filter((each) => !listed.has(each.id));
  // A person chosen from the search stays in its list, checked, whatever is typed afterwards.
  const pinned = target?.kind === "person" && !listed.has(target.id) && !results.some((each) => each.id === target.id) ? target : null;
  const mode = status === null ? null : moveMode(status, target?.kind ?? "person");
  const count = plural(faces.length, "face", "faces");
  const targetName = target?.kind === "person" ? target.name : newName.trim() === "" ? "a new unnamed person" : newName.trim();
  const ready = target !== null && mode !== null && mode.blocked === null && !sending;

  const send = () => {
    if (target === null) return;
    setSending(true);
    setRefusal(null);
    const body = {
      person_id: person.id,
      face_ids: faces.map(faceKey),
      ...(target.kind === "person" ? { target_id: target.id } : target.kind === "new" ? { new_person: { name: newName.trim() === "" ? null : newName.trim() } } : { unassign: true }),
    };
    const asked = (run: ActiveRun): boolean => {
      if (run.kind !== "face_move" || run.person_id !== body.person_id || !inMode(run, mode?.dryRun === true)) return false;
      if (!sameItems([run.moved, run.failed, run.not_attempted, run.in_flight, run.unsent], body.face_ids)) return false;
      if (target.kind === "none") return run.unassign === true;
      if (run.unassign === true) return false;
      if (target.kind === "person") return run.new_person == null && run.target_id === target.id;
      return run.new_person != null && run.new_person.name === (newName.trim() === "" ? null : newName.trim());
    };
    const sent = followStart(postJson<FaceMoveRun>("/api/face-moves", body), "the move", asked, holdsOffMoves);
    owner?.send(sent);
    sent.then(onStarted, (error: unknown) => {
      setSending(false);
      const detail = error instanceof ApiError ? error.detail : messageOf(error);
      setRefusal(detail);
      if (!here.current) owner?.refuse(isLostAnswer(error) ? detail : `The move did not start: ${detail}`);
      if (!(error instanceof ApiError)) return;
      if (error.status === 503) onNotReady?.();
      // A held run slot is named, since its refusal does not say what holds it.
      if (error.status === 409) {
        readCurrentRun().then(
          (run) => {
            if (run !== null) setRefusal(`${detail}. ${holdsOffMoves(run)}`);
          },
          () => undefined,
        );
      }
    });
  };

  const liveVerb = target === null ? `Move ${count}` : target.kind === "none" ? `Return ${count} to unassigned` : `Move ${count} to ${targetName}`;
  const verb = mode?.dryRun ? "Simulate move" : mode?.blocked ? `Move ${count}` : liveVerb;
  const title = mode === null
    ? "Waiting to read the tool's status before a move can start"
    : mode.blocked !== null
      ? mode.blocked
      : target === null
        ? "Choose where the faces go first"
        : sending
          ? "The move is being started"
          : mode.dryRun
            ? "Simulate this move. Nothing is sent to Immich, and the run is only recorded."
            : "Send this move to Immich. Dry run is off.";

  return (
    <Modal
      title={`Move ${count}`}
      onEscape={sending ? undefined : onCancel}
      footer={
        <>
          <button type="button" onClick={onCancel} disabled={sending} title={sending ? "The move is being started, so this dialog cannot be closed" : "Close this dialog without moving anything (Esc)"} className={buttonClass}>
            Cancel
          </button>
          <button type="button" onClick={send} disabled={!ready} title={title} className={primaryClass} data-testid="move-send">
            <SteadyLabel label={sending ? "Starting..." : verb} reserve={openedBeforeStatus ? ["Simulate move", liveVerb] : []} />
          </button>
        </>
      }
    >
      <div className="flex items-center gap-3">
        <img src={faceUrl(person.thumbnail_face_id, 160)} alt="" width={48} height={48} className="h-12 w-12 shrink-0 rounded object-cover ring-1 ring-line" />
        <div className="min-w-0">
          <p className="text-xs text-muted">From</p>
          <p className="truncate font-semibold first-letter:uppercase">{nameOf(person)}</p>
          <p className="text-xs text-muted tabular-nums">{formatCount(person.face_count)} faces</p>
        </div>
      </div>
      {mode !== null && mode.blocked !== null ? (
        <p role="alert" data-testid="move-blocked" className="flex items-start gap-2 rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          <WarnIcon className="mt-0.5 h-4 w-4 shrink-0" />
          <span>
            <strong>Moving is off.</strong> {mode.blocked}
          </span>
        </p>
      ) : mode?.dryRun ? (
        <p role="note" data-testid="move-mode" className="flex items-start gap-2 rounded bg-warn-bg px-3 py-2 text-warn-fg">
          <WarnIcon className="mt-0.5 h-4 w-4 shrink-0" />
          <span>
            <strong>Simulation only.</strong> {DRY_RUN_REASON} Nothing is sent to Immich, and the run is only recorded.
          </span>
        </p>
      ) : (
        mode !== null && (
          <p data-testid="move-mode" className="text-muted">
            This move is sent to Immich.
          </p>
        )
      )}
      <TileSheet items={faces} keyOf={faceKey} tile={faceTile} fit />
      {suggested.length > 0 && (
        <fieldset data-testid="move-suggested">
          <legend className="mb-1 font-semibold">Suggested</legend>
          {suggested.map(({ other, count: closest }) => (
            <Choice
              key={other.person_id}
              group={`${group}-suggested`}
              id={other.person_id}
              face={other.face_id}
              name={other.name}
              note={`closest for ${plural(closest, "face", "faces")}`}
              checked={target?.kind === "person" && target.id === other.person_id}
              onChoose={() => setTarget({ kind: "person", id: other.person_id, name: other.name, face: other.face_id, faces: null })}
            />
          ))}
        </fieldset>
      )}
      <fieldset data-testid="move-search">
        <legend className="mb-1 font-semibold">Everyone else</legend>
        <input
          type="search"
          aria-label="Search all people"
          placeholder="Search all people by name or id"
          title="Find a person by name or id, unnamed people too. The people with the most faces are listed first."
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          className="mb-1 h-8 w-full rounded border border-line bg-surface px-2 focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
        />
        <div className="h-44 overflow-y-auto">
          {pinned !== null && (
            <Choice
              key={pinned.id}
              group={`${group}-search`}
              id={pinned.id}
              face={pinned.face}
              name={pinned.name}
              note={pinned.faces === null ? "" : plural(pinned.faces, "face", "faces")}
              checked
              onChoose={() => setTarget(pinned)}
            />
          )}
          {results.map((each) => (
            <Choice
              key={each.id}
              group={`${group}-search`}
              id={each.id}
              face={each.thumbnail_face_id}
              name={nameOf(each)}
              note={plural(each.face_count, "face", "faces")}
              checked={target?.kind === "person" && target.id === each.id}
              onChoose={() => setTarget({ kind: "person", id: each.id, name: nameOf(each), face: each.thumbnail_face_id, faces: each.face_count })}
            />
          ))}
          {found.loading && <p className="px-2 text-muted">Searching...</p>}
          {found.error !== null && (
            <p role="alert" className="px-2 text-bad-fg">
              The people could not be read: {found.error}
            </p>
          )}
          {found.data !== null && results.length === 0 && pinned === null && <p className="px-2 text-muted">No other person matches.</p>}
          {found.data !== null && found.data.total > SEARCH_LIMIT && <p className="px-2 text-muted">Type more of a name to narrow the list.</p>}
        </div>
      </fieldset>
      <div className="flex flex-wrap items-center gap-3 px-2">
        <label className="flex cursor-pointer items-center gap-3 font-medium">
          <input type="radio" name={`${group}-new`} checked={target?.kind === "new"} onChange={() => setTarget({ kind: "new" })} />
          New person
        </label>
        <input
          type="text"
          aria-label="Name of the new person"
          placeholder="Name, optional"
          title="The new person's name. Left empty, the person is unnamed."
          value={newName}
          onChange={(event) => {
            setNewName(event.target.value);
            setTarget({ kind: "new" });
          }}
          className="h-8 min-w-48 flex-1 rounded border border-line bg-surface px-2 focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
        />
      </div>
      <div className="px-2">
        <label className="flex cursor-pointer items-center gap-3 font-medium">
          <input type="radio" name={`${group}-none`} checked={target?.kind === "none"} onChange={() => setTarget({ kind: "none" })} aria-describedby={`${group}-none-note`} />
          No person
        </label>
        {/* Always laid out, so that choosing it moves nothing below. */}
        <p id={`${group}-none-note`} data-testid="move-none-note" className={`pl-6 text-muted ${target?.kind === "none" ? "" : "invisible"}`}>
          The faces are left on no person. Immich&apos;s face recognition can put them on a person again, this one included, the next time it runs.
        </p>
      </div>
      <p role="status" data-testid="move-to">
        To:{" "}
        <span className="font-semibold">
          {target === null ? (
            "nothing chosen yet"
          ) : target.kind === "none" ? (
            "no person"
          ) : target.kind === "person" ? (
            target.name === unnamed(target.id) ? (
              <UnnamedPerson text={target.name} face={target.face} faces={target.faces} />
            ) : (
              target.name
            )
          ) : newName.trim() === "" ? (
            "a new unnamed person"
          ) : (
            `a new person, ${newName.trim()}`
          )}
        </span>
      </p>
      {refusal !== null && (
        <p role="alert" data-testid="move-refusal" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          {refusal}
        </p>
      )}
    </Modal>
  );
}

interface ReportProps {
  run: FaceMoveRun;
  onClose: () => void;
  onUndo: (() => void) | null;
  onOpenPerson?: (id: string) => void;
}

function Report({ run, onClose, onUndo, onOpenPerson }: ReportProps) {
  // A move to no person has no person to read or to open: its target is the holding person.
  const target = run.unassign ? null : run.target_id;
  const readName = useRunName(target ?? "", run.target);
  const to = run.new_person ? run.new_person.name || "the new person" : readName;
  const holding = moveHoldingState(run);
  const held = run.undo_run_id === null && facesMayBeHeld(run) ? holding.left : null;
  // A create that was interrupted or unanswered may have made the person, which no face was then sent to.
  const maybeMade =
    !run.target_created && run.mode === "live" && [...run.in_flight, ...run.failed.filter((item) => isUnverified(item.error))].some((item) => item.kind === "new_person");
  const rows = (items: readonly { id: string }[]) => items.map((item) => ({ id: item.id, kind: "face" as const, detail: null }));
  const failed = run.failed.map((item) => ({ id: item.id, kind: item.kind, detail: item.error }));
  const notAttempted = run.not_attempted.map((item) => ({ id: item.id, kind: item.kind, detail: moveReason(item.reason) }));
  const inFlight = [
    ...run.in_flight.filter((item) => item.kind !== "new_person" && item.kind !== "holding").map((item) => ({ id: item.id, kind: item.kind, detail: null })),
    ...failed.filter((item) => item.kind === "face" && isUnverified(item.detail)),
  ];
  const dry = run.mode === "dry_run";
  const returned = run.unassign === true && (dry || run.holding?.deleted === true);
  const moved = !run.unassign ? "Moved" : returned ? "Returned to unassigned" : "Taken off the person";
  const assigned = returned ? stillAssigned(run) : null;
  return (
    <Modal
      title="Move report"
      onEscape={onClose}
      footer={
        <>
          {onUndo !== null && (
            <button type="button" onClick={onUndo} title="Open the undo dialog for this move, which asks you to confirm before anything is sent to Immich" className={buttonClass} data-testid="move-undo-open">
              {isMoveResumable(run) ? "Resume undo" : "Undo this move"}
            </button>
          )}
          <button type="button" onClick={onClose} title="Close this report (Esc)" className={primaryClass}>
            Close
          </button>
        </>
      }
    >
      <Headline run={run} />
      <p className="text-muted" data-testid="move-people">
        From <RunName id={run.person_id} recorded={run.person} /> to <MoveTarget run={run} />, started {new Date(run.started_at).toLocaleString()}
        {dry && ", dry run, nothing was sent to Immich"}
      </p>
      {dry && (
        <p data-testid="move-simulated" className="rounded bg-warn-bg px-3 py-2 text-warn-fg">
          A simulation sends nothing to Immich, so there is nothing to undo{run.new_person ? ", and no new person was created to open" : ""}.
        </p>
      )}
      {!dry && target !== null && onOpenPerson && (
        <p>
          <a
            href={`#/workbench?anchor=${encodeURIComponent(target)}&view=faces`}
            onClick={(event) => {
              event.preventDefault();
              onOpenPerson(target);
            }}
            title="Show this person's faces in the Workbench"
            className="text-accent underline"
          >
            Open {to} in the Workbench
          </a>
        </p>
      )}
      <RunError run={run} />
      {maybeMade && (
        <p data-testid="move-maybe-made" className="rounded bg-warn-bg px-3 py-2 text-warn-fg first-letter:uppercase">
          {flightText({ id: "", kind: "person", action: "create", name: run.new_person?.name ?? undefined })}. It has no faces, and Immich removes such a person at night.
        </p>
      )}
      {held !== null && (
        <p role="alert" data-testid="move-holding" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          {run.unfinished_undo_id !== null
            ? `Faces that are not back on the person may still be on a hidden person named "${HOLDING_NAME}" in Immich. Resume the undo to put them back, or delete that person in Immich to leave them unassigned.`
            : held === "unchecked"
            ? `The request to delete the hidden person named "${HOLDING_NAME}" was sent, but whether it took effect could not be checked. Look for that person in Immich. If it is there, undo this move to put the faces back, or delete that person to leave them unassigned.`
            : `The faces taken off the person ${run.holding?.faces ? "are" : "may be"} on a hidden person named "${HOLDING_NAME}" in Immich. Undo this move to put them back, or delete that person in Immich to leave them unassigned.`}
        </p>
      )}
      {holding.mayExist && <HoldingMayExist testId="move-holding-unknown" />}
      <WriteList title={moved} rows={rows(run.moved.filter((item) => !assigned?.has(item.id)))} testId="move-moved" />
      <WriteList title="Failed" rows={failed} testId="move-failed" />
      <WriteList title="Not attempted" rows={notAttempted} testId="move-not-attempted" />
      {inFlight.length > 0 && <WriteList title={dry ? "In flight when interrupted" : "May have moved"} rows={inFlight} testId="move-in-flight" />}
      {run.unsent.length > 0 && <WriteList title="Not sent to Immich" rows={rows(run.unsent)} testId="move-unsent" />}
      <p className="text-xs text-muted">Run {run.journal_id}</p>
      {run.undo_run_id !== null && (
        <p className="text-muted" data-testid="move-undone">
          This move was undone by run {run.undo_run_id}.
        </p>
      )}
      {isMoveResumable(run) && (
        <p data-testid="move-unfinished-undo" className="rounded bg-warn-bg px-3 py-2 text-warn-fg">
          Undo run {run.unfinished_undo_id} did not finish, so this move may be only partly undone. Resume undo moves the rest back.
        </p>
      )}
    </Modal>
  );
}

interface Props {
  // Set to ask for confirmation first. Without it the dialog opens on `initialRun`.
  request: MoveRequest | null;
  initialRun: FaceMoveRun | null;
  status: Status | null;
  // `finished` is a run that ran while the dialog was open, and `undone` whether an undo was started in it.
  onClose: (finished: FaceMoveRun | null, undone: boolean) => void;
  onOpenPerson?: (id: string) => void;
  onNotReady?: () => void;
  owner?: RunOwner;
  // Set where the run has not been reported yet, so that closing it reports it to the caller.
  unreported?: boolean;
}

export default function MoveDialog({ request, initialRun, status, onClose, onOpenPerson, onNotReady, owner, unreported = false }: Props) {
  const [run, setRun] = useState<FaceMoveRun | null>(initialRun);
  const [undoing, setUndoing] = useState(false);
  const [undone, setUndone] = useState(false);
  const closed = useRef(false);
  // A report opened on a finished run changes nothing by closing, unlike one that ran here.
  const ran = useRef(unreported || initialRun === null || initialRun.state === "running");
  const onState = useCallback(
    (next: FaceMoveRun) => {
      owner?.record(next);
      setRun((held) => newer(held, next));
    },
    [owner],
  );
  const finish = () => {
    if (closed.current) return;
    closed.current = true;
    onClose(ran.current && run !== null && run.state === "done" ? run : null, undone);
  };
  if (run === null) {
    if (request === null) return null;
    return <Confirm request={request} status={status} owner={owner} onStarted={setRun} onCancel={finish} onNotReady={onNotReady} />;
  }
  if (run.state === "running") return <FaceRunProgress run={run} onState={onState} />;
  if (undoing) {
    return (
      <MoveUndoDialog
        move={run}
        initialRun={null}
        owner={owner}
        onStarted={() => setUndone(true)}
        onClose={(undoId) => {
          setUndoing(false);
          if (undoId === null) return;
          getJson<FaceMoveRun>(`/api/merge/${encodeURIComponent(run.run_id)}`).then(setRun, () => null);
        }}
      />
    );
  }
  return (
    <Report
      run={run}
      onClose={finish}
      onUndo={isMoveUndoable(run) ? () => setUndoing(true) : null}
      onOpenPerson={
        onOpenPerson &&
        ((id) => {
          finish();
          onOpenPerson(id);
        })
      }
    />
  );
}
