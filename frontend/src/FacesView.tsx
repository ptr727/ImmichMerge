import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { getJson, messageOf, postJson, readCurrentRun } from "./api";
import Busy from "./Busy";
import { DENSITIES, type Density } from "./CandidateGrid";
import { Chip, chip } from "./controls";
import FaceGrid from "./FaceGrid";
import FaceInspector from "./FaceInspector";
import { useRunName } from "./faceRunParts";
import { CardSizeControl, InspectorPanel, InspectorToggle } from "./gridControls";
import { clearJsonCache, useCurrentRunPolling, useMergePolling, usePerson, useSize, type RefreshResult } from "./hooks";
import { CheckIcon, DismissIcon, WarnIcon } from "./icons";
import { PhotoViewer } from "./Lightbox";
import { applyRange, columnsFor, moveFocus, stretchedSize, toggled, withIds, withoutIds, type MoveKey, type Row } from "./logic";
import { activeRunName, formatCount, isHeldRun, plural } from "./merge";
import { buttonClass } from "./Modal";
import MoveDialog, { type MoveRequest } from "./MoveDialog";
import { CONFIRM_CHUNK, faceRunCounts, faceRunHeadline, faceRunTone, MOVE_KIND, MOVE_MAX, MOVE_UNDO_KIND, OUTLIER_MAX, OUTLIER_PAGE, otherDistance, outliersUrl, untakenFaces } from "./moves";
import MoveUndoDialog from "./MoveUndoDialog";
import PersonIdentity, { ViewSwitch } from "./PersonIdentity";
import type { WorkbenchView } from "./people";
import ShortcutHelp from "./ShortcutHelp";
import type { ActiveRun, FaceMoveRun, FaceMoveUndoRun, OutlierFace, OutlierOrder, Status } from "./types";
import { useOutliers } from "./useOutliers";
import { GAP, PAD, type Reveal } from "./VirtualGrid";

const HOVER_DWELL_MS = 300;

// What outlives this view, across a switch of view and the store reload after a move.
export interface FacesKept {
  personId: string;
  order: OutlierOrder;
  showConfirmed: boolean;
  limit: number;
  selected: ReadonlySet<string>;
  banner: FaceMoveRun | null;
}

// A confirmation that the grid shows ahead of the server's answer.
interface Override {
  value: boolean;
  // The last request sent when the server took it, after which an answer holds it, else null.
  storedAt: number | null;
}

type Dialog = { kind: "move"; request: MoveRequest } | { kind: "run"; run: FaceMoveRun; readOnly: boolean } | { kind: "undo"; run: FaceMoveUndoRun };

interface Selection {
  selected: ReadonlySet<string>;
  focusId: string | null;
  last: OutlierFace | null;
  rangeId: string | null;
  rangeBase: ReadonlySet<string> | null;
}

function MoveBanner({ run, onReport, onDismiss }: { run: FaceMoveRun; onReport: () => void; onDismiss: () => void }) {
  const from = useRunName(run.person_id, run.person);
  const readTo = useRunName(run.target_id ?? "", run.target);
  const to = run.new_person ? `a new person, ${run.new_person.name || "Unnamed"}` : readTo;
  const good = faceRunTone(run) === "good";
  return (
    <div role="status" data-testid="move-banner" className={`flex items-center gap-3 border-b border-line px-3 py-2 text-sm ${good ? "bg-ok-bg text-ok-fg" : "bg-warn-bg text-warn-fg"}`}>
      {good ? <CheckIcon className="h-4 w-4 shrink-0" /> : <WarnIcon className="h-4 w-4 shrink-0" />}
      <span className="min-w-0 flex-1 font-medium">
        {faceRunHeadline(run)}: {faceRunCounts(run)} from {from} to {to}
      </span>
      <button type="button" onClick={onReport} title="Open the report of this move. Nothing is sent to Immich by opening it." className={buttonClass}>
        View report
      </button>
      <button type="button" onClick={onDismiss} aria-label="Dismiss" title="Hide this line" className={`${buttonClass} flex items-center px-2`}>
        <DismissIcon />
      </button>
    </div>
  );
}

interface Props {
  status: Status | null;
  personId: string;
  onView: (view: WorkbenchView) => void;
  onChangePerson: () => void;
  onOpenPerson: (id: string) => void;
  // Faces moved, so the people browser's listing is out of date.
  onMoved: () => void;
  refresh: () => Promise<RefreshResult>;
  recheck: () => void;
  kept: FacesKept | null;
  onKeep: (kept: FacesKept) => void;
}

export default function FacesView({ status, personId, onView, onChangePerson, onOpenPerson, onMoved, refresh, recheck, kept, onKeep }: Props) {
  const [restored] = useState(() => (kept?.personId === personId ? kept : null));
  const [order, setOrder] = useState<OutlierOrder>(restored?.order ?? "unlike");
  const [showConfirmed, setShowConfirmed] = useState(restored?.showConfirmed ?? false);
  const [limit, setLimit] = useState(restored?.limit ?? OUTLIER_PAGE);
  const [banner, setBanner] = useState<FaceMoveRun | null>(restored?.banner ?? null);
  const [sel, setSel] = useState<Selection>(() => ({ selected: restored?.selected ?? new Set(), focusId: null, last: null, rangeId: null, rangeBase: null }));
  const [overrides, setOverrides] = useState<ReadonlyMap<string, Override>>(new Map());
  const [density, setDensity] = useState<Density>("medium");
  const [inspectorOpen, setInspectorOpen] = useState(true);
  const [fraction, setFraction] = useState(0.35);
  const [hover, setHover] = useState<OutlierFace | null>(null);
  const [lightbox, setLightbox] = useState<{ zoomed: boolean } | null>(null);
  const [help, setHelp] = useState(false);
  const [dialog, setDialog] = useState<Dialog | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [reveal, setReveal] = useState<Reveal | null>(null);
  const [gridEl, setGridEl] = useState<HTMLDivElement | null>(null);
  useEffect(() => onKeep({ personId, order, showConfirmed, limit, selected: sel.selected, banner }), [personId, order, showConfirmed, limit, sel.selected, banner, onKeep]);

  const person = usePerson(personId);
  const name = person === null ? "this person" : person.name || "this person";
  const externalUrl = status?.immich.external_url ?? null;
  const { data, sequence, stale, error, sent, reload } = useOutliers(outliersUrl(personId, order, limit, showConfirmed), recheck);

  const pending = useMemo(() => new Map([...overrides].filter(([, each]) => each.storedAt === null || sequence <= each.storedAt)), [overrides, sequence]);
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
  const focusIndex = found >= 0 ? found : visible.length > 0 ? 0 : -1;
  const focused = focusIndex >= 0 ? visible[focusIndex] : null;
  const inspected = (hover && visible.find((face) => face.id === hover.id)) ?? (sel.focusId === null ? focused : (visible.find((face) => face.id === sel.focusId) ?? sel.last));
  const chosen = useMemo(() => visible.filter((face) => sel.selected.has(face.id)), [visible, sel.selected]);
  const outOfView = sel.selected.size - chosen.length;
  // What `C` and its button act on: the selected faces in view, else the focused one.
  const answered = chosen.length > 0 ? chosen : focused !== null ? [focused] : [];
  const takingBack = answered.length > 0 && answered.every((face) => face.confirmed);

  const nonce = useRef(0);
  const doReveal = useCallback((index: number, focus: boolean) => {
    nonce.current += 1;
    setReveal({ index, nonce: nonce.current, focus });
  }, []);
  const dwell = useRef<ReturnType<typeof setTimeout> | null>(null);
  const cancelDwell = useCallback(() => {
    if (dwell.current !== null) clearTimeout(dwell.current);
    dwell.current = null;
  }, []);
  useEffect(() => cancelDwell, [cancelDwell]);

  const focusCard = useCallback(
    (index: number, options: { range?: boolean; toggle?: boolean; revealCard?: boolean }) => {
      const face = visible[index];
      if (face === undefined) return;
      cancelDwell();
      setHover(null);
      setSel((base) => {
        let { selected } = base;
        let rangeId: string | null = face.id;
        let rangeBase: ReadonlySet<string> | null = null;
        if (options.range) {
          const from = base.rangeId === null ? -1 : visible.findIndex((each) => each.id === base.rangeId);
          const start = from >= 0 ? from : Math.max(0, focusIndex);
          rangeBase = base.rangeBase ?? base.selected;
          selected = applyRange(rangeBase, visible, start, index, new Set());
          rangeId = base.rangeId ?? visible[start].id;
        } else if (options.toggle) {
          selected = toggled(selected, face.id);
        }
        return { selected, focusId: face.id, last: face, rangeId, rangeBase };
      });
      if (options.revealCard) doReveal(index, true);
    },
    [visible, focusIndex, cancelDwell, doReveal],
  );

  const latest = useRef({ visible, focusCard });
  useLayoutEffect(() => {
    latest.current = { visible, focusCard };
  });
  const onCardClick = useCallback((index: number, shift: boolean) => {
    latest.current.focusCard(index, shift ? { range: true } : { toggle: true });
  }, []);
  // The dwell starts only on a pointer that really moved, so a scroll under a resting pointer never swaps the inspector.
  const pointer = useRef<{ x: number; y: number } | null>(null);
  useEffect(() => {
    const record = (event: PointerEvent) => {
      pointer.current = { x: event.clientX, y: event.clientY };
    };
    window.addEventListener("pointermove", record, { passive: true });
    return () => window.removeEventListener("pointermove", record);
  }, []);
  const onCardMove = useCallback(
    (index: number, event: React.PointerEvent) => {
      const last = pointer.current;
      if (event.pointerType !== "mouse" || (last !== null && last.x === event.clientX && last.y === event.clientY)) return;
      cancelDwell();
      dwell.current = setTimeout(() => {
        const face = latest.current.visible[index];
        if (face !== undefined) setHover(face);
      }, HOVER_DWELL_MS);
    },
    [cancelDwell],
  );
  const onCardFocus = useCallback(
    (index: number) => {
      const face = latest.current.visible[index];
      if (face === undefined) return;
      cancelDwell();
      setHover(null);
      setSel((base) => (base.focusId === face.id ? base : { ...base, focusId: face.id, last: face, rangeId: face.id, rangeBase: null }));
    },
    [cancelDwell],
  );

  // The answers go out one after another, so a take-back never overtakes the answer it takes back.
  const queue = useRef<Promise<void>>(Promise.resolve());
  const generations = useRef(new Map<string, number>());
  const answer = () => {
    if (answered.length === 0) return;
    const value = !takingBack;
    const targets = answered.filter((face) => face.confirmed !== value);
    const ids = targets.map((face) => face.id);
    const wasSelected = ids.filter((id) => sel.selected.has(id));
    const taken = new Map(ids.map((id) => [id, (generations.current.get(id) ?? 0) + 1]));
    for (const [id, generation] of taken) generations.current.set(id, generation);
    setProblem(null);
    setHover(null);
    setOverrides((previous) => new Map([...previous, ...ids.map((id) => [id, { value, storedAt: null }] as const)]));
    if (value && !showConfirmed) {
      const gone = new Set(ids);
      const first = visible.findIndex((face) => gone.has(face.id));
      const neighbor = visible.slice(first).find((face) => !gone.has(face.id)) ?? visible.slice(0, first).findLast((face) => !gone.has(face.id));
      setSel((base) => ({ selected: withoutIds(base.selected, ids),focusId: neighbor?.id ?? null, last: neighbor ?? null, rangeId: neighbor?.id ?? null, rangeBase: null }));
      if (neighbor !== undefined) doReveal(visible.filter((face) => !gone.has(face.id)).indexOf(neighbor), true);
    }
    const url = value ? "/api/confirmations" : "/api/confirmations/clear";
    queue.current = queue.current.then(async () => {
      for (let start = 0; start < ids.length; start += CONFIRM_CHUNK) {
        const chunk = ids.slice(start, start + CONFIRM_CHUNK);
        try {
          await postJson(url, { person_id: personId, face_ids: chunk });
          const storedAt = sent();
          setOverrides((previous) => new Map([...previous, ...chunk.filter((id) => generations.current.get(id) === taken.get(id)).map((id) => [id, { value, storedAt }] as const)]));
        } catch (failure) {
          const rest = ids.slice(start).filter((id) => generations.current.get(id) === taken.get(id));
          setOverrides((previous) => new Map([...previous].filter(([id]) => !rest.includes(id))));
          setSel((base) => ({ ...base, selected: withIds(base.selected, rest.filter((id) => wasSelected.includes(id))), rangeBase: null }));
          setProblem(`${value ? "The answer could not be stored" : "The answer could not be taken back"}: ${messageOf(failure)}`);
          break;
        }
      }
      reload();
    });
  };

  // A run of another kind, or on another person, holds the run slot, so no move starts until it ends.
  const [otherRun, setOtherRun] = useState<ActiveRun | null>(null);
  const onOtherState = useCallback(
    (run: ActiveRun) => {
      setOtherRun(run.state === "running" ? run : null);
      if (run.state !== "running") reload();
    },
    [reload],
  );
  useMergePolling<ActiveRun>(otherRun?.run_id ?? null, onOtherState);
  const onCurrent = useCallback((run: ActiveRun | null) => setOtherRun(run !== null && run.state === "running" ? run : null), []);
  useCurrentRunPolling(otherRun !== null && isHeldRun(otherRun), onCurrent);
  useEffect(() => {
    const controller = new AbortController();
    readCurrentRun(controller.signal).then(
      (run) => {
        if (run === null || run.state !== "running") return;
        if (run.kind === MOVE_KIND && run.person_id === personId) setDialog({ kind: "run", run, readOnly: false });
        else if (run.kind === MOVE_UNDO_KIND && run.person_id === personId) setDialog({ kind: "undo", run });
        else setOtherRun(run);
      },
      () => undefined,
    );
    return () => controller.abort();
  }, [personId]);

  const moveBlock =
    otherRun !== null
      ? `${activeRunName(otherRun)} is active, so no faces can move until it ends.`
      : chosen.length === 0
        ? "Select the faces to move"
        : chosen.length > MOVE_MAX
          ? `At most ${formatCount(MOVE_MAX)} faces can be moved at once, and ${formatCount(chosen.length)} are selected.`
          : person === null
            ? "Waiting to read this person before a move can start"
            : null;
  const openMove = useCallback(() => {
    if (moveBlock !== null || person === null) return;
    setDialog({ kind: "move", request: { person, faces: chosen } });
  }, [moveBlock, person, chosen]);

  // After a run the store reads Immich again, as after a merge, and the faces are ranked again.
  const afterRun = () => {
    onMoved();
    void refresh().then(({ status: store, error: failure }) => {
      if (store !== null && store.state !== "ready") return;
      clearJsonCache();
      if (failure !== null) setProblem(`The faces were not refreshed: ${failure}`);
      reload();
    });
  };
  const closeMove = (finished: FaceMoveRun | null, undone: boolean) => {
    setDialog(null);
    if (finished !== null) {
      setBanner(finished);
      setSel((base) => ({ ...base, selected: new Set(untakenFaces(finished)), rangeBase: null }));
    }
    if (finished !== null || undone) afterRun();
  };
  // The banner holds the run as it ended, and an undo since then changes what its report offers.
  const openReport = (run: FaceMoveRun) => {
    getJson<FaceMoveRun>(`/api/merge/${encodeURIComponent(run.run_id)}`).then(
      (read) => setDialog({ kind: "run", run: read, readOnly: true }),
      (failure: unknown) => setProblem(`The report could not be read: ${messageOf(failure)}`),
    );
  };

  const stepLightbox = useCallback(
    (delta: number) => {
      const next = Math.min(visible.length - 1, Math.max(0, focusIndex + delta));
      focusCard(next, { revealCard: false });
      doReveal(next, false);
    },
    [visible.length, focusIndex, focusCard, doReveal],
  );
  const closeLightbox = useCallback(() => {
    setLightbox(null);
    doReveal(Math.max(0, focusIndex), true);
  }, [focusIndex, doReveal]);

  useLayoutEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (dialog !== null) return;
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      const target = event.target instanceof HTMLElement ? event.target : document.body;
      const key = event.key;
      if (help) {
        if (key === "Escape" || key === "?") {
          event.preventDefault();
          setHelp(false);
        }
        return;
      }
      if (lightbox !== null) {
        if (!["ArrowLeft", "ArrowRight", " ", "z", "Z", "Escape", "?"].includes(key)) return;
        event.preventDefault();
        if (key === "ArrowLeft") stepLightbox(-1);
        else if (key === "ArrowRight") stepLightbox(1);
        else if (key === " ") focusCard(focusIndex, { toggle: true });
        else if (key === "Escape") closeLightbox();
        else if (key === "?") setHelp(true);
        else setLightbox({ zoomed: !lightbox.zoomed });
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
        if (key === "ArrowLeft" || key === "ArrowRight" || key === "ArrowUp" || key === "ArrowDown") {
          event.preventDefault();
          const next = moveFocus(rows, visible.length, target === document.body && sel.focusId === null ? -1 : focusIndex, key as MoveKey);
          focusCard(next, { range: event.shiftKey, revealCard: true });
        } else if (key === " ") {
          event.preventDefault();
          focusCard(focusIndex, { toggle: true, revealCard: true });
        } else if (key === "Enter") {
          event.preventDefault();
          setLightbox({ zoomed: true });
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  const lightboxFace = lightbox !== null ? focused : null;
  const busyLabel = `Ranking the faces of ${name}`;
  const more = data !== null && data.faces.length < reviewable && !stale;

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
          {more && (
            <button
              type="button"
              disabled={limit >= OUTLIER_MAX}
              title={limit >= OUTLIER_MAX ? `At most ${formatCount(OUTLIER_MAX)} faces are loaded` : `Load ${formatCount(OUTLIER_PAGE)} more faces`}
              onClick={() => setLimit(Math.min(OUTLIER_MAX, limit + OUTLIER_PAGE))}
              className={`${chip} border-line text-fg hover:bg-raised disabled:cursor-not-allowed disabled:opacity-45`}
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
                ? "No face is in view"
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
      {problem !== null && (
        <p role="alert" data-testid="faces-problem" className="flex items-center gap-3 border-b border-line bg-bad-bg px-3 py-1.5 text-sm text-bad-fg">
          <span className="flex-1">{problem}</span>
          <button type="button" title="Close this message" onClick={() => setProblem(null)} className="rounded bg-raised px-2.5 py-1 font-medium text-fg hover:bg-line focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none">
            Dismiss
          </button>
        </p>
      )}
      {otherRun !== null && (
        <p role="status" className="border-b border-line bg-warn-bg px-3 py-1.5 text-sm text-warn-fg" data-testid="other-run-note">
          {activeRunName(otherRun)} is active, so no faces can move until it ends.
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
            <FaceInspector face={inspected} personId={personId} personName={name} k={data?.k ?? 0} externalUrl={externalUrl} onOpenLightbox={() => setLightbox({ zoomed: true })} />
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
          request={dialog.kind === "move" ? dialog.request : null}
          initialRun={dialog.kind === "run" ? dialog.run : null}
          status={status}
          onClose={closeMove}
          onOpenPerson={onOpenPerson}
          onNotReady={recheck}
        />
      )}
      {dialog?.kind === "undo" && (
        <MoveUndoDialog
          move={null}
          initialRun={dialog.run}
          onClose={() => {
            setDialog(null);
            afterRun();
          }}
        />
      )}
    </div>
  );
}
