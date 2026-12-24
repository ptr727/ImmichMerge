import { useCallback, useId, useRef, useState } from "react";
import { ApiError, faceUrl, getJson, messageOf, postJson, readCurrentRun } from "./api";
import { TILE, TileSheet } from "./ContactSheet";
import { FaceRunProgress, Headline, RunError, useRunName, WriteList } from "./faceRunParts";
import { personName, useDebounced, useJson } from "./hooks";
import { WarnIcon } from "./icons";
import { activeRunName, DRY_RUN_REASON, formatCount, plural } from "./merge";
import Modal, { buttonClass, primaryClass } from "./Modal";
import { isMoveResumable, isMoveUndoable, isUnverified, moveMode, moveReason, suggestions } from "./moves";
import MoveUndoDialog from "./MoveUndoDialog";
import { peopleUrl, SEARCH_DEBOUNCE_MS } from "./people";
import type { FaceMoveRun, OutlierFace, PeoplePage, Person, Status } from "./types";

const SEARCH_LIMIT = 20;

export interface MoveRequest {
  // The person the faces leave.
  person: Person;
  faces: readonly OutlierFace[];
}

type Target = { kind: "person"; id: string; name: string } | { kind: "new" };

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

function Confirm({ request, status, onStarted, onCancel, onNotReady }: { request: MoveRequest; status: Status | null; onStarted: (run: FaceMoveRun) => void; onCancel: () => void; onNotReady?: () => void }) {
  const { person, faces } = request;
  const group = useId();
  const [target, setTarget] = useState<Target | null>(null);
  const [newName, setNewName] = useState("");
  const [search, setSearch] = useState("");
  const [sending, setSending] = useState(false);
  const [refusal, setRefusal] = useState<string | null>(null);
  const query = useDebounced(search.trim(), SEARCH_DEBOUNCE_MS);
  const found = useJson<PeoplePage>(peopleUrl({ q: query, named: "all", hidden: true, minFaces: 1, sort: "faces" }, 0, SEARCH_LIMIT));
  const suggested = suggestions(faces);
  const listed = new Set([person.id, ...suggested.map((item) => item.other.person_id)]);
  const results = (found.data?.people ?? []).filter((each) => !listed.has(each.id));
  const mode = status === null ? null : moveMode(status, target?.kind === "new");
  const count = plural(faces.length, "face", "faces");
  const targetName = target === null ? null : target.kind === "new" ? newName.trim() || "Unnamed" : target.name;
  const ready = target !== null && mode !== null && mode.blocked === null && !sending;

  const send = () => {
    if (target === null) return;
    setSending(true);
    setRefusal(null);
    const body = {
      person_id: person.id,
      face_ids: faces.map(faceKey),
      ...(target.kind === "new" ? { new_person: { name: newName.trim() === "" ? null : newName.trim() } } : { target_id: target.id }),
    };
    postJson<FaceMoveRun>("/api/face-moves", body).then(onStarted, (error: unknown) => {
      setSending(false);
      const detail = error instanceof ApiError ? error.detail : messageOf(error);
      setRefusal(detail);
      if (!(error instanceof ApiError)) return;
      if (error.status === 503) onNotReady?.();
      // A held run slot is named, since its refusal does not say what holds it.
      if (error.status === 409) {
        readCurrentRun().then(
          (run) => {
            if (run !== null) setRefusal(`${detail}. ${activeRunName(run)} is active, so no faces can move until it ends.`);
          },
          () => undefined,
        );
      }
    });
  };

  const verb = mode?.dryRun ? "Simulate move" : targetName === null || mode?.blocked ? `Move ${count}` : `Move ${count} to ${targetName}`;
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
            {sending ? "Starting..." : verb}
          </button>
        </>
      }
    >
      <div className="flex items-center gap-3">
        <img src={faceUrl(person.thumbnail_face_id, 160)} alt="" width={48} height={48} className="h-12 w-12 shrink-0 rounded object-cover ring-1 ring-line" />
        <div className="min-w-0">
          <p className="text-xs text-muted">From</p>
          <p className="truncate font-semibold">{personName(person)}</p>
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
      <TileSheet items={faces} keyOf={faceKey} tile={faceTile} />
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
              onChoose={() => setTarget({ kind: "person", id: other.person_id, name: other.name })}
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
        <div className="max-h-44 overflow-y-auto">
          {results.map((each) => (
            <Choice
              key={each.id}
              group={`${group}-search`}
              id={each.id}
              face={each.thumbnail_face_id}
              name={personName(each)}
              note={plural(each.face_count, "face", "faces")}
              checked={target?.kind === "person" && target.id === each.id}
              onChoose={() => setTarget({ kind: "person", id: each.id, name: personName(each) })}
            />
          ))}
          {found.loading && <p className="px-2 text-xs text-muted">Searching...</p>}
          {found.error !== null && (
            <p role="alert" className="px-2 text-bad-fg">
              The people could not be read: {found.error}
            </p>
          )}
          {found.data !== null && results.length === 0 && <p className="px-2 text-xs text-muted">No other person matches.</p>}
          {found.data !== null && found.data.total > SEARCH_LIMIT && <p className="px-2 text-xs text-muted">Type more of a name to narrow the list.</p>}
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
      <p role="status" data-testid="move-to">
        To: <span className="font-semibold">{targetName === null ? "nothing chosen yet" : target?.kind === "new" ? `a new person, ${targetName}` : targetName}</span>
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
  const from = useRunName(run.person_id, run.person);
  const readName = useRunName(run.target_id ?? "", run.target);
  const to = run.target_created ? run.new_person?.name || readName : run.new_person ? run.new_person.name || "Unnamed" : readName;
  const rows = (items: readonly { id: string }[]) => items.map((item) => ({ id: item.id, kind: "face" as const, detail: null }));
  const failed = run.failed.map((item) => ({ id: item.id, kind: item.kind, detail: item.error }));
  const notAttempted = run.not_attempted.map((item) => ({ id: item.id, kind: item.kind, detail: moveReason(item.reason) }));
  const inFlight = [
    ...run.in_flight.map((item) => ({ id: item.id, kind: item.kind, detail: null })),
    ...failed.filter((item) => item.kind === "face" && isUnverified(item.detail)),
  ];
  const dry = run.mode === "dry_run";
  const target = run.target_id;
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
      <p className="text-xs text-muted" data-testid="move-people">
        From {from} to {run.new_person ? `a new person, ${to}` : to}, started {new Date(run.started_at).toLocaleString()}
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
      <WriteList title="Moved" rows={rows(run.moved)} testId="move-moved" />
      <WriteList title="Failed" rows={failed} testId="move-failed" />
      <WriteList title="Not attempted" rows={notAttempted} testId="move-not-attempted" />
      {inFlight.length > 0 && <WriteList title={dry ? "In flight when interrupted" : "May have moved"} rows={inFlight} testId="move-in-flight" />}
      {run.unsent.length > 0 && <WriteList title="Not sent to Immich" rows={rows(run.unsent)} testId="move-unsent" />}
      <p className="text-xs text-muted">Journal entry {run.journal_id}</p>
      {run.undo_run_id !== null && (
        <p className="text-xs text-muted" data-testid="move-undone">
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
}

export default function MoveDialog({ request, initialRun, status, onClose, onOpenPerson, onNotReady }: Props) {
  const [run, setRun] = useState<FaceMoveRun | null>(initialRun);
  const [undoing, setUndoing] = useState(false);
  const [undone, setUndone] = useState(false);
  const closed = useRef(false);
  // A report opened on a finished run changes nothing by closing, unlike one that ran here.
  const ran = useRef(initialRun === null || initialRun.state === "running");
  const onState = useCallback((next: FaceMoveRun) => setRun(next), []);
  const finish = () => {
    if (closed.current) return;
    closed.current = true;
    onClose(ran.current && run !== null && run.state === "done" ? run : null, undone);
  };
  if (run === null) {
    if (request === null) return null;
    return <Confirm request={request} status={status} onStarted={setRun} onCancel={finish} onNotReady={onNotReady} />;
  }
  if (run.state === "running") return <FaceRunProgress run={run} onState={onState} />;
  if (undoing) {
    return (
      <MoveUndoDialog
        move={run}
        initialRun={null}
        onClose={(undoId) => {
          setUndoing(false);
          if (undoId === null) return;
          setUndone(true);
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
