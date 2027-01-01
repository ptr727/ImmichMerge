import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { failureText, getJson, isLostAnswer, messageOf, postJson } from "./api";
import Busy from "./Busy";
import { DENSITIES, type Density } from "./CandidateGrid";
import { Chip, chip } from "./controls";
import FaceGrid from "./FaceGrid";
import FaceInspector from "./FaceInspector";
import type { FacesStore } from "./facesSession";
import { cardKey, helpKey, lightboxKey, movedCursor, useDwell, useLightboxSteps, useReveal, type Cursor, type FocusOptions } from "./cardMechanics";
import { CardSizeControl, InspectorPanel, InspectorToggle } from "./gridControls";
import { usePerson, useSize } from "./hooks";
import { PhotoViewer } from "./Lightbox";
import { columnsFor, stretchedSize, withIds, withoutIds, type Row } from "./logic";
import { activeRunName, formatCount, plural } from "./merge";
import MoveDialog, { type MoveRequest } from "./MoveDialog";
import { CONFIRM_CHUNK, isFaceRun, MOVE_MAX, OUTLIER_MAX, OUTLIER_PAGE, otherDistance, outliersUrl } from "./moves";
import MoveUndoDialog from "./MoveUndoDialog";
import { MoveBanner } from "./moveNotices";
import { useRunOwner, type MoveRuns, type StartedRun } from "./moveRuns";
import PersonIdentity, { ViewSwitch } from "./PersonIdentity";
import type { WorkbenchView } from "./people";
import { readNow, useRunWatch } from "./runWatch";
import ShortcutHelp from "./ShortcutHelp";
import type { FaceMoveRun, FaceMoveUndoRun, OutlierFace, OutlierOrder, OutliersAnswer, Status } from "./types";
import { useOutliers } from "./useOutliers";
import { GAP, PAD } from "./VirtualGrid";

const NONE: ReadonlySet<string> = new Set();

// What outlives this view, across a switch of view and the store reload after a move.
export interface FacesKept {
  personId: string;
  order: OutlierOrder;
  showConfirmed: boolean;
  limit: number;
  selected: ReadonlySet<string>;
  focusId: string | null;
  last: OutlierFace | null;
  // The faces as they were ranked while the focused one was among them.
  ranked: readonly OutlierFace[];
  banner: FaceMoveRun | null;
}

type Dialog = { kind: "move"; request: MoveRequest } | { kind: "run"; run: FaceMoveRun; readOnly: boolean } | { kind: "undo"; run: FaceMoveUndoRun };

// The dialog of a run whose report is still to be closed.
function reopened({ move, undo }: StartedRun): Dialog | null {
  if (undo) return { kind: "undo", run: undo };
  return move ? { kind: "run", run: move, readOnly: false } : null;
}

interface Props {
  status: Status | null;
  personId: string;
  onView: (view: WorkbenchView) => void;
  onChangePerson: () => void;
  onOpenPerson: (id: string) => void;
  // A dialog over this view, not its own, holds the keys.
  blocked: boolean;
  // Counts the store reads that followed a live move, after which the faces are ranked again.
  revision: number;
  runs: MoveRuns;
  recheck: () => void;
  kept: FacesKept | null;
  onKeep: (kept: FacesKept) => void;
  store: FacesStore;
}

export default function FacesView({ status, personId, onView, onChangePerson, onOpenPerson, blocked, revision, runs, recheck, kept, onKeep, store }: Props) {
  const [restored] = useState(() => (kept?.personId === personId ? kept : null));
  const [order, setOrder] = useState<OutlierOrder>(restored?.order ?? "unlike");
  const [showConfirmed, setShowConfirmed] = useState(restored?.showConfirmed ?? false);
  const [limit, setLimit] = useState(restored?.limit ?? OUTLIER_PAGE);
  const [banner, setBanner] = useState<FaceMoveRun | null>(restored?.banner ?? null);
  const { session, overrides, setOverrides, refusals, refuse, dismissRefusals } = store;
  const started = runs.runs.get(personId);
  const { record } = runs;
  const owner = useRunOwner(runs, personId);
  const [sel, setSel] = useState<Cursor<OutlierFace>>(() => ({
    selected: new Set([...(restored?.selected ?? []), ...session.owedTo(personId)]),
    focusId: restored?.focusId ?? null,
    last: restored?.last ?? null,
    rangeId: null,
    rangeBase: null,
  }));
  const [density, setDensity] = useState<Density>("medium");
  const [inspectorOpen, setInspectorOpen] = useState(true);
  const [fraction, setFraction] = useState(0.35);
  const [hover, setHover] = useState<OutlierFace | null>(null);
  const [lightbox, setLightbox] = useState<{ zoomed: boolean } | null>(null);
  const [help, setHelp] = useState(false);
  const [dialog, setDialog] = useState<Dialog | null>(null);
  // A run started here and not reported yet opens its dialog, however late its start was answered.
  if (dialog === null && started !== undefined) setDialog(reopened(started));
  const [problem, setProblem] = useState<string | null>(null);
  const { reveal, doReveal } = useReveal();
  const [gridEl, setGridEl] = useState<HTMLDivElement | null>(null);
  const ranked = useRef<readonly OutlierFace[]>(restored?.ranked ?? []);

  const person = usePerson(personId);
  const name = person === null ? "this person" : person.name || "this person";
  const externalUrl = status?.immich.external_url ?? null;
  const { data, sequence, stale, error, sent, reload } = useOutliers(outliersUrl(personId, order, limit, showConfirmed), recheck);

  const pending = useMemo(
    () => new Map([...overrides].filter(([, each]) => each.personId === personId && (each.storedAt === null || sequence <= each.storedAt))),
    [overrides, sequence, personId],
  );
  const faces = useMemo(
    () =>
      (data?.faces ?? []).map((face) => {
        const held = pending.get(face.id);
        return held === undefined || held.value === face.confirmed ? face : { ...face, confirmed: held.value };
      }),
    [data, pending],
  );
  const visible = useMemo(() => faces.filter((face) => showConfirmed || !face.confirmed), [faces, showConfirmed]);
  const confirmedCount = useMemo(() => {
    if (data === null) return 0;
    const read = new Map(data.faces.map((face) => [face.id, face.confirmed]));
    let count = data.confirmed;
    for (const [id, each] of pending) if (each.value !== (read.get(id) ?? !each.value)) count += each.value ? 1 : -1;
    return count;
  }, [data, pending]);
  // How many faces the grid could hold with every one loaded.
  const reviewable = data === null ? 0 : showConfirmed ? data.total : data.total - confirmedCount;

  const { size: cardSize } = DENSITIES[density];
  const { width: gridWidth } = useSize(gridEl);
  const columns = gridWidth > 0 ? columnsFor(gridWidth - PAD * 2, cardSize, GAP) : 8;
  const stretched = stretchedSize(gridWidth - PAD * 2, cardSize, GAP, columns);
  const rows = useMemo<Row[]>(
    () => Array.from({ length: Math.ceil(visible.length / columns) }, (_, row) => ({ type: "cards", first: row * columns, last: Math.min(visible.length, (row + 1) * columns) - 1 })),
    [visible.length, columns],
  );

  const found = sel.focusId === null ? -1 : visible.findIndex((face) => face.id === sel.focusId);
  // A focused face that left the grid leaves no focus, so no key acts on a face that nobody focused.
  const focusIndex = sel.focusId !== null ? found : visible.length > 0 ? 0 : -1;
  const focused = focusIndex >= 0 ? visible[focusIndex] : null;
  const inspected = (hover && visible.find((face) => face.id === hover.id)) ?? (sel.focusId === null ? focused : (visible.find((face) => face.id === sel.focusId) ?? sel.last));
  const chosen = useMemo(() => visible.filter((face) => sel.selected.has(face.id)), [visible, sel.selected]);
  const outOfView = sel.selected.size - chosen.length;
  // What `C` and its button act on: the selected faces in view, else the focused one.
  const answered = chosen.length > 0 ? chosen : focused !== null ? [focused] : [];
  const takingBack = answered.length > 0 && answered.every((face) => face.confirmed);
  // The faces a live move took leave the selection, and every other selected face stays.
  const taken = runs.taken.get(personId);
  if (taken !== undefined && taken.some((id) => sel.selected.has(id))) setSel({ ...sel, selected: withoutIds(sel.selected, taken), rangeBase: null });
  const { dropTaken } = runs;
  useEffect(() => {
    if (taken !== undefined && !taken.some((id) => sel.selected.has(id))) dropTaken(personId);
  }, [taken, sel.selected, dropTaken, personId]);
  // The viewer shows the focused face, and closes where there is none.
  if (lightbox !== null && focused === null) setLightbox(null);
  useLayoutEffect(() => {
    if (faces.some((face) => face.id === sel.focusId)) ranked.current = faces;
    onKeep({ personId, order, showConfirmed, limit, selected: sel.selected, focusId: sel.focusId, last: sel.last, ranked: ranked.current, banner });
  }, [faces, personId, order, showConfirmed, limit, sel.selected, sel.focusId, sel.last, banner, onKeep]);

  const { onCardMove, cancelDwell } = useDwell((index) => {
    const face = visible[index];
    if (face !== undefined) setHover(face);
  });
  const focusCard = useCallback(
    (index: number, options: FocusOptions) => {
      if (visible[index] === undefined) return;
      cancelDwell();
      setHover(null);
      setSel((base) => movedCursor(base, visible, index, options, focusIndex, NONE));
      if (options.revealCard) doReveal(index, true);
    },
    [visible, focusIndex, cancelDwell, doReveal, setHover, setSel],
  );

  const latest = useRef({ visible, focusCard });
  useLayoutEffect(() => {
    latest.current = { visible, focusCard };
  });
  const onCardClick = useCallback((index: number, shift: boolean) => {
    latest.current.focusCard(index, shift ? { range: true } : { toggle: true });
  }, []);
  const onCardFocus = useCallback(
    (index: number) => {
      const face = latest.current.visible[index];
      if (face === undefined) return;
      cancelDwell();
      setHover(null);
      setSel((base) => (base.focusId === face.id ? base : { ...base, focusId: face.id, last: face, rangeId: face.id, rangeBase: null }));
    },
    [cancelDwell, setHover, setSel],
  );

  const select = useCallback((ids: readonly string[]) => setSel((base) => ({ ...base, selected: withIds(base.selected, ids), rangeBase: null })), [setSel]);
  useLayoutEffect(() => session.show({ personId, reload, select }), [session, personId, reload, select]);

  const answer = () => {
    if (answered.length === 0) return;
    const value = !takingBack;
    const targets = answered.filter((face) => face.confirmed !== value);
    const ids = targets.map((face) => face.id);
    const wasSelected = ids.filter((id) => sel.selected.has(id));
    const { generations } = session;
    const taken = new Map(ids.map((id) => [id, (generations.get(id) ?? 0) + 1]));
    for (const [id, generation] of taken) generations.set(id, generation);
    setProblem(null);
    setHover(null);
    setOverrides((previous) => new Map([...previous, ...ids.map((id) => [id, { value, storedAt: null, personId }] as const)]));
    if (value && !showConfirmed) {
      const gone = new Set(ids);
      const first = visible.findIndex((face) => gone.has(face.id));
      const neighbor = visible.slice(first).find((face) => !gone.has(face.id)) ?? visible.slice(0, first).findLast((face) => !gone.has(face.id));
      // Only a focused face that leaves the grid hands the focus to its neighbor.
      const moving = focused !== null && gone.has(focused.id);
      setSel((base) => {
        const selected = withoutIds(base.selected, ids);
        return moving ? { selected, focusId: neighbor?.id ?? null, last: neighbor ?? null, rangeId: neighbor?.id ?? null, rangeBase: null } : { ...base, selected, rangeBase: null };
      });
      if (moving && neighbor !== undefined) doReveal(visible.filter((face) => !gone.has(face.id)).indexOf(neighbor), true);
    }
    const url = value ? "/api/confirmations" : "/api/confirmations/clear";
    // Whether the person's faces, the confirmed ones included, show each of these with the answer sent.
    const confirmedAs = (faceIds: readonly string[], wanted: boolean): Promise<boolean> =>
      getJson<OutliersAnswer>(outliersUrl(personId, order, OUTLIER_MAX, true))
        .then((read) => {
          const held = new Map(read.faces.map((face) => [face.id, face.confirmed]));
          return faceIds.every((id) => held.get(id) === wanted);
        })
        .catch(() => false);
    session.send(async () => {
      for (let start = 0; start < ids.length; start += CONFIRM_CHUNK) {
        const chunk = ids.slice(start, start + CONFIRM_CHUNK);
        try {
          await postJson(url, { person_id: personId, face_ids: chunk });
          const storedAt = sent();
          setOverrides((previous) => new Map([...previous, ...chunk.filter((id) => generations.get(id) === taken.get(id)).map((id) => [id, { value, storedAt, personId }] as const)]));
        } catch (failure) {
          // The faces no later press has taken over, worked out again after the read, which such a press can overtake.
          const standing = () => ids.slice(start).filter((id) => generations.get(id) === taken.get(id));
          const asked = standing();
          // After a lost answer only a read says what is stored.
          const held = isLostAnswer(failure) && asked.length > 0 && (await confirmedAs(asked, value));
          const rest = standing();
          if (held) {
            const storedAt = sent();
            setOverrides((previous) => new Map([...previous, ...rest.map((id) => [id, { value, storedAt, personId }] as const)]));
            break;
          }
          setOverrides((previous) => new Map([...previous].filter(([id]) => !rest.includes(id))));
          const again = rest.filter((id) => wasSelected.includes(id));
          session.select(personId, again);
          refuse(personId, failureText(failure, "to be saved", `${value ? "The answer could not be stored" : "The answer could not be taken back"}: ${messageOf(failure)}`, "The answer is not known"));
          break;
        }
      }
      // The view on screen reads again, which may be one opened since the answer was sent.
      session.reload(personId);
    });
  };

  // A run of another kind, or on another person, holds the run slot, so no move starts until it ends.
  const { run: activeRun } = useRunWatch();
  const own = activeRun !== null && isFaceRun(activeRun) && [started?.move?.run_id, started?.undo?.run_id].includes(activeRun.run_id);
  const otherRun = own ? null : activeRun;
  useEffect(() => {
    let here = true;
    readNow().then(
      (run) => {
        if (here && run !== null && isFaceRun(run)) record(run);
      },
      () => undefined,
    );
    return () => {
      here = false;
    };
  }, [record, personId]);
  // The faces are ranked again once a run that was named here has ended.
  const named = useRef<string | null>(null);
  useEffect(() => {
    const before = named.current;
    named.current = otherRun?.run_id ?? null;
    if (before !== null && before !== activeRun?.run_id) reload();
  }, [activeRun, otherRun, reload]);
  // Behind this view's own dialog, and while its own start is unanswered, the run is not yet known to be another one.
  const namedRun = runs.sending.size > 0 || (dialog !== null && (dialog.kind !== "move" || started !== undefined)) ? null : otherRun;

  const moveBlock =
    runs.sending.size > 0
      ? "A move is being started"
      : otherRun !== null
      ? `${activeRunName(otherRun)} is active, so no faces can move until it ends.`
      : chosen.length === 0
        ? "Select the faces to move"
        : chosen.length > MOVE_MAX
          ? `At most ${formatCount(MOVE_MAX)} faces can be moved at once, and ${formatCount(chosen.length)} are selected.`
          : person === null
            ? "Waiting to read this person before a move can start"
            : null;
  const openMove = () => {
    if (moveBlock !== null || person === null) return;
    setDialog({ kind: "move", request: { person, faces: chosen } });
  };

  const readRun = useCallback((runId: string) => getJson<FaceMoveRun>(`/api/merge/${encodeURIComponent(runId)}`), []);
  // The banner holds the run as it ended, and an undo since then changes what it says.
  const readBanner = useCallback(
    (runId: string) => {
      readRun(runId).then(
        (read) => setBanner((previous) => (previous?.run_id === runId ? read : previous)),
        () => undefined,
      );
    },
    [readRun],
  );
  const bannerId = banner?.run_id ?? null;
  useEffect(() => {
    if (bannerId !== null) readBanner(bannerId);
  }, [bannerId, revision, readBanner]);
  // A view opened after the store read is new enough, so only a later read is one to rank again after.
  const [opened] = useState(revision);
  useEffect(() => {
    if (revision !== opened) reload();
  }, [revision, opened, reload]);
  const closeMove = (finished: FaceMoveRun | null, undone: boolean) => {
    // A dialog that was only asking, or only reading an old report, has no run of its own to close.
    const reported = dialog?.kind === "run" && !dialog.readOnly;
    const shown = finished ?? (dialog?.kind === "run" ? dialog.run : null);
    setDialog(null);
    const last = undone && started?.undo?.move_id === shown?.journal_id ? started?.undo : shown;
    if ((finished !== null || reported || undone) && last) runs.close(personId, last.run_id);
    if (finished !== null) setBanner(finished);
  };
  const closeUndo = () => {
    const move = started?.move ?? null;
    setDialog(null);
    if (dialog?.kind !== "undo") return;
    runs.close(personId, dialog.run.run_id);
    if (move !== null && move.journal_id === dialog.run.move_id) setBanner(move);
  };
  const openReport = (run: FaceMoveRun) => {
    readRun(run.run_id).then(
      (read) => {
        setBanner((previous) => (previous?.run_id === read.run_id ? read : previous));
        // An answer that comes late never replaces a dialog opened meanwhile.
        setDialog((previous) => previous ?? { kind: "run", run: read, readOnly: true });
      },
      (failure: unknown) => setProblem(`The report could not be read: ${messageOf(failure)}`),
    );
  };

  const { stepLightbox, closeLightbox } = useLightboxSteps(visible.length, focusIndex, focusCard, doReveal, setLightbox);

  useLayoutEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (dialog !== null || blocked) return;
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      const target = event.target instanceof HTMLElement ? event.target : document.body;
      const key = event.key;
      if (help) {
        helpKey(event, () => setHelp(false));
        return;
      }
      if (lightbox !== null) {
        lightboxKey(event, {
          step: stepLightbox,
          toggle: () => focusCard(focusIndex, { toggle: true }),
          close: closeLightbox,
          help: () => setHelp(true),
          zoom: () => setLightbox({ zoomed: !lightbox.zoomed }),
        });
        return;
      }
      if (target.closest("input, textarea, select, [role=combobox], [contenteditable=true]")) return;
      if (key === "?") {
        event.preventDefault();
        setHelp(true);
      } else if (key === "c" || key === "C") {
        event.preventDefault();
        if (!event.repeat) answer();
      } else if (key === "m" || key === "M") {
        event.preventDefault();
        openMove();
      } else if (key === "Escape") {
        if (sel.selected.size > 0) setSel((base) => ({ ...base, selected: new Set(), rangeBase: null }));
        else onChangePerson();
      } else {
        const onCard = target === document.body || target === gridEl || target.hasAttribute("data-index");
        if (!onCard || visible.length === 0) return;
        cardKey(event, { target, rows, cards: ranked.current, visible, focusId: sel.focusId, focusIndex, focusCard, open: () => setLightbox({ zoomed: true }) });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  const lightboxFace = lightbox !== null ? focused : null;
  const busyLabel = `Ranking the faces of ${name}`;
  // The button stays once there is more than a page, so loading the last faces leaves the keyboard on it.
  const paged = data !== null && data.total > OUTLIER_PAGE;
  const noMore =
    data === null || data.faces.length >= reviewable ? "Every face is loaded" : limit >= OUTLIER_MAX ? `At most ${formatCount(OUTLIER_MAX)} faces are loaded` : stale ? "The faces are being read" : null;
  const refused = [...(refusals.get(personId) ?? []), ...(runs.refused.has(personId) ? [runs.refused.get(personId)] : [])];
  const shownProblem = [...(problem === null ? [] : [problem]), ...refused].join(" ") || null;

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="faces-view">
      <div className="space-y-2 border-b border-line bg-panel px-3 py-2">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-2">
          <PersonIdentity person={person} onChangePerson={onChangePerson}>
            <ViewSwitch view="faces" onView={onView} />
          </PersonIdentity>
          <label className="flex items-center gap-2 text-sm">
            <span className="text-muted">Order</span>
            <select
              title="Choose which faces come first. This changes the view only."
              value={order}
              onChange={(event) => {
                setOrder(event.target.value as OutlierOrder);
                setSel((base) => ({ ...base, focusId: null, last: null, rangeId: null, rangeBase: null }));
              }}
              className="h-8 rounded border border-line bg-surface px-2 text-sm focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
            >
              <option value="unlike">Most unlike</option>
              <option value="closer_to_other">Closer to someone else</option>
            </select>
          </label>
          <Chip
            pressed={showConfirmed}
            onClick={() => setShowConfirmed((previous) => !previous)}
            title={showConfirmed ? "Hide the faces confirmed as this person again" : "Show the faces confirmed as this person, dimmed. C on one takes the answer back"}
          >
            {`${formatCount(confirmedCount)} confirmed`}
          </Chip>
          <CardSizeControl value={density} onChange={setDensity} noun="face" />
          <InspectorToggle open={inspectorOpen} onToggle={() => setInspectorOpen((previous) => !previous)} />
        </div>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
          <p className="text-sm tabular-nums" aria-live="polite">
            <span data-testid="face-count" className="font-semibold">
              {data === null ? "No faces yet" : `${formatCount(visible.length)} of ${plural(reviewable, "face", "faces")} shown`}
            </span>
          </p>
          {paged && (
            <button
              type="button"
              aria-disabled={noMore !== null}
              title={noMore ?? `Load ${formatCount(OUTLIER_PAGE)} more faces`}
              onClick={() => noMore === null && setLimit(Math.min(OUTLIER_MAX, limit + OUTLIER_PAGE))}
              className={`${chip} border-line text-fg hover:bg-raised aria-disabled:cursor-not-allowed aria-disabled:opacity-45`}
            >
              Load more
            </button>
          )}
          <p className="flex-1 text-sm tabular-nums">
            <span data-testid="selected-count" className="font-semibold">
              {formatCount(chosen.length)} selected
            </span>
            {outOfView > 0 && <span className="text-muted">, {formatCount(outOfView)} out of view</span>}
          </p>
          <button
            type="button"
            onClick={answer}
            disabled={answered.length === 0}
            title={
              answered.length === 0
                ? "No face is focused or selected"
                : takingBack
                  ? "Take back the answer that these faces are this person (C). Nothing is written to Immich."
                  : "Store that these faces are this person, which hides them here (C). Nothing is written to Immich."
            }
            className="h-9 rounded-md border border-line px-4 text-sm font-semibold hover:bg-raised focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-45"
          >
            {takingBack ? "Take back (C)" : "This is them (C)"}
          </button>
          <button
            type="button"
            onClick={openMove}
            disabled={moveBlock !== null}
            title={moveBlock ?? "Choose who the selected faces belong to (M). Nothing is sent to Immich until you confirm."}
            className="h-9 rounded-md bg-accent px-4 text-sm font-semibold text-on-accent focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-panel focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-45"
          >
            Move to... (M)
          </button>
        </div>
        {chosen.length > MOVE_MAX && (
          <p className="text-sm text-warn-fg" data-testid="move-limit">
            {moveBlock}
          </p>
        )}
      </div>
      {shownProblem !== null && (
        <p role="alert" data-testid="faces-problem" className="flex items-center gap-3 border-b border-line bg-bad-bg px-3 py-1.5 text-sm text-bad-fg">
          <span className="flex-1">{shownProblem}</span>
          <button
            type="button"
            title="Close this message"
            onClick={() => {
              setProblem(null);
              dismissRefusals(personId);
              runs.dismissRefusal(personId);
            }} className="rounded bg-raised px-2.5 py-1 font-medium text-fg hover:bg-line focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none">
            Dismiss
          </button>
        </p>
      )}
      {namedRun !== null && (
        <p role="status" className="border-b border-line bg-warn-bg px-3 py-1.5 text-sm text-warn-fg" data-testid="other-run-note">
          {activeRunName(namedRun)} is active, so no faces can move until it ends.
        </p>
      )}
      {banner !== null && <MoveBanner run={banner} onReport={() => openReport(banner)} onDismiss={() => setBanner(null)} />}

      <div className="flex min-h-0 flex-1">
        <div className="relative min-w-0 flex-1">
          <div className="absolute inset-0">
            {data === null && error === null && (
              <div className="flex h-full items-center justify-center p-6" data-testid="faces-busy">
                <Busy label={busyLabel} onCancel={onChangePerson} cancelTitle="Stop ranking and go back to choosing a person" />
              </div>
            )}
            {data === null && error !== null && (
              <div className="flex h-full items-center justify-center p-6">
                <div role="alert" className="max-w-md space-y-3 rounded-lg border border-bad-fg bg-bad-bg p-4 text-sm text-bad-fg" data-testid="faces-error">
                  <p className="font-semibold">The faces could not be loaded</p>
                  <p>{error}</p>
                  <button type="button" onClick={reload} title="Read the faces again" className="rounded bg-raised px-3 py-1.5 font-medium text-fg hover:bg-line focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none">
                    Retry
                  </button>
                </div>
              </div>
            )}
            {data !== null && visible.length === 0 && (
              <div className="flex h-full items-center justify-center p-6 text-center" data-testid="faces-empty">
                <div className="max-w-md space-y-2">
                  <h2 className="text-lg font-semibold">{reviewable > 0 ? "Load more to see further faces" : "No face left to check"}</h2>
                  <p className="text-sm text-muted">
                    {confirmedCount > 0 && !showConfirmed ? `${plural(confirmedCount, "face is", "faces are")} confirmed as ${name} and hidden. The chip above shows them.` : "Nothing to show."}
                  </p>
                </div>
              </div>
            )}
            {data !== null && visible.length > 0 && (
              <FaceGrid
                scrollEl={gridEl}
                setScrollEl={setGridEl}
                rows={rows}
                faces={visible}
                density={density}
                columns={columns}
                cardSize={stretched}
                selected={sel.selected}
                focusIndex={focusIndex}
                reveal={reveal}
                onCardClick={onCardClick}
                onCardMove={onCardMove}
                onCardLeave={cancelDwell}
                onCardFocus={onCardFocus}
              />
            )}
            {data !== null && stale && error === null && (
              <div className="pointer-events-none absolute inset-x-0 top-0 z-10">
                <div className="pointer-events-auto m-3 inline-block rounded border border-line bg-panel px-3 py-2 shadow">
                  <Busy label={busyLabel} onCancel={onChangePerson} cancelTitle="Stop ranking and go back to choosing a person" />
                </div>
              </div>
            )}
            {data !== null && error !== null && (
              <div role="alert" data-testid="faces-error" className="absolute inset-x-3 top-3 z-10 flex items-center gap-3 rounded border border-bad-fg bg-bad-bg px-3 py-2 text-sm text-bad-fg">
                <span className="flex-1">{error}</span>
                <button type="button" onClick={reload} title="Read the faces again" className="rounded bg-raised px-2.5 py-1 font-medium text-fg hover:bg-line focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none">
                  Retry
                </button>
              </div>
            )}
          </div>
        </div>
        {inspectorOpen && (
          <InspectorPanel fraction={fraction} onFraction={setFraction}>
            <FaceInspector face={inspected} personId={personId} personName={name} k={data?.k ?? 0} externalUrl={externalUrl} onOpenLightbox={focused === null ? undefined : () => setLightbox({ zoomed: true })} />
          </InspectorPanel>
        )}
      </div>

      {lightboxFace !== null && (
        <PhotoViewer
          viewId={lightboxFace.id}
          faceId={lightboxFace.id}
          assetId={lightboxFace.asset_id}
          anchorId={personId}
          tagAnchor={false}
          heading={
            <>
              {lightboxFace.own_distance !== null && <span className="font-semibold tabular-nums">{lightboxFace.own_distance.toFixed(2)}</span>}
              <span className="mx-2 text-white/60">{lightboxFace.other === null ? name : `${name}, ${lightboxFace.other.name} at ${otherDistance(lightboxFace.other).toFixed(2)}`}</span>
            </>
          }
          position={focusIndex + 1}
          total={visible.length}
          noun="face"
          zoomed={lightbox?.zoomed ?? true}
          selected={sel.selected.has(lightboxFace.id)}
          selectTitle={sel.selected.has(lightboxFace.id) ? "Take this face out of the selection (Space)" : "Add this face to the selection (Space)"}
          onToggleZoom={() => setLightbox((previous) => (previous === null ? null : { zoomed: !previous.zoomed }))}
          onToggleSelect={() => focusCard(focusIndex, { toggle: true })}
          onStep={stepLightbox}
          onClose={closeLightbox}
        />
      )}
      {help && <ShortcutHelp faces onClose={() => setHelp(false)} />}
      {dialog !== null && dialog.kind !== "undo" && (
        <MoveDialog
          // A dialog that closed is never reused for another run.
          key={dialog.kind === "run" ? `${dialog.readOnly}-${dialog.run.run_id}` : "confirm"}
          request={dialog.kind === "move" ? dialog.request : null}
          initialRun={dialog.kind === "run" ? dialog.run : null}
          status={status}
          onClose={closeMove}
          onOpenPerson={onOpenPerson}
          onNotReady={recheck}
          owner={owner}
          unreported={dialog.kind === "run" && !dialog.readOnly}
        />
      )}
      {dialog?.kind === "undo" && (
        <MoveUndoDialog
          key={dialog.run.run_id}
          move={null}
          initialRun={dialog.run}
          owner={owner}
          onClose={closeUndo}
        />
      )}
    </div>
  );
}
