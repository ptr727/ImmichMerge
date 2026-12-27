import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { faceUrl } from "./api";
import CandidateGrid, { DENSITIES, GAP, PAD, type Reveal } from "./CandidateGrid";
import { GROUP_CARD_HINT, groupCandidates, groupSummary, groupTarget } from "./groups";
import { personLabel, usePerson, useSize } from "./hooks";
import Inspector from "./Inspector";
import Lightbox from "./Lightbox";
import { applyRange, buildRows, columnsFor, moveFocus, sortCandidates, stretchedSize, toggled, type MoveKey } from "./logic";
import MergeDialog, { otherRunText, type ConfirmInfo } from "./MergeDialog";
import OtherRunNote from "./OtherRunNote";
import { changeBlock, formatCount, mergeMode, plural, pruneMerged, readsQueue, type AnchorChange } from "./merge";
import { buttonClass } from "./Modal";
import { readNow, useRunWatch } from "./runWatch";
import type { Candidate, MergeRun, PersonGroup, Status } from "./types";

export const HOVER_DWELL_MS = 300;
const NO_LOOKUP: ReadonlyMap<string, Candidate> = new Map();
const NO_IDS: ReadonlySet<string> = new Set();
const SIZE = DENSITIES.medium;

type Dialog = { kind: "confirm"; change: AnchorChange | undefined; chosen: Candidate[]; started?: boolean } | { kind: "run"; run: MergeRun };

interface Selection {
  selected: Set<string>;
  focusId: string | null;
  rangeId: string | null;
  rangeBase: Set<string> | null;
}

const actionClass =
  "h-9 rounded-md border border-line bg-raised px-3 text-sm font-semibold focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-45";
const primaryAction =
  "h-9 rounded-md bg-accent px-4 text-sm font-semibold text-on-accent focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-panel focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-45";

interface Props {
  group: PersonGroup;
  // The distance cap of the grouping that found the group.
  cap: number;
  status: Status | null;
  externalUrl: string | null;
  onBack: () => void;
  // `changed` says the run merged into one of this group's people or merged one of them away.
  onFinished: (run: MergeRun, changed: boolean) => void;
  onUndone: () => void;
}

export default function GroupView({ group, cap, status, externalUrl, onBack, onFinished, onUndone }: Props) {
  const target = groupTarget(group);
  const candidates = useMemo(() => groupCandidates(group), [group]);
  const visible = useMemo(() => sortCandidates(candidates, "faces"), [candidates]);
  const [sel, setSel] = useState<Selection>(() => ({ selected: new Set(candidates.map((candidate) => candidate.id)), focusId: null, rangeId: null, rangeBase: null }));
  const [hover, setHover] = useState<Candidate | null>(null);
  const [lightbox, setLightbox] = useState<{ zoomed: boolean } | null>(null);
  const [reveal, setReveal] = useState<Reveal | null>(null);
  const [dialog, setDialog] = useState<Dialog | null>(null);
  const [name, setName] = useState("");
  const [gridEl, setGridEl] = useState<HTMLDivElement | null>(null);
  const dwell = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pointer = useRef<{ x: number; y: number } | null>(null);
  const nonce = useRef(0);

  const targetPerson = usePerson(target.id);
  const targetName = personLabel(targetPerson, target.id);
  const { width: gridWidth } = useSize(gridEl);
  const columns = gridWidth > 0 ? columnsFor(gridWidth - PAD * 2, SIZE.size, GAP) : 8;
  const stretched = stretchedSize(gridWidth - PAD * 2, SIZE.size, GAP, columns);
  const rows = useMemo(() => buildRows(visible, "faces", columns), [visible, columns]);

  const focusedAt = sel.focusId === null ? -1 : visible.findIndex((candidate) => candidate.id === sel.focusId);
  const focusIndex = focusedAt >= 0 ? focusedAt : visible.length > 0 ? 0 : -1;
  const focused = focusIndex >= 0 ? visible[focusIndex] : null;
  const inspected = hover ?? focused;
  const chosen = useMemo(() => visible.filter((candidate) => sel.selected.has(candidate.id)), [visible, sel.selected]);

  const cancelDwell = useCallback(() => {
    if (dwell.current !== null) clearTimeout(dwell.current);
    dwell.current = null;
  }, []);
  useEffect(() => cancelDwell, [cancelDwell]);
  const doReveal = useCallback((index: number, focus: boolean) => {
    nonce.current += 1;
    setReveal({ index, nonce: nonce.current, focus });
  }, []);

  const focusCard = useCallback(
    (index: number, options: { range?: boolean; toggle?: boolean; revealCard?: boolean }) => {
      const candidate = visible[index];
      if (candidate === undefined) return;
      cancelDwell();
      setHover(null);
      setSel((base) => {
        let selected = base.selected;
        let rangeId: string | null = candidate.id;
        let rangeBase: Set<string> | null = null;
        if (options.range) {
          const from = base.rangeId === null ? -1 : visible.findIndex((item) => item.id === base.rangeId);
          const start = from >= 0 ? from : Math.max(0, focusIndex);
          rangeBase = base.rangeBase ?? new Set(base.selected);
          selected = applyRange(rangeBase, visible, start, index, new Set());
          rangeId = base.rangeId ?? visible[start].id;
        } else if (options.toggle) {
          selected = toggled(selected, candidate.id);
        }
        return { selected, focusId: candidate.id, rangeId, rangeBase };
      });
      if (options.revealCard) doReveal(index, true);
    },
    [visible, focusIndex, cancelDwell, doReveal],
  );

  const latest = useRef({ visible, focusCard });
  useLayoutEffect(() => {
    latest.current = { visible, focusCard };
  });
  const onCardClick = useCallback((index: number, shift: boolean) => latest.current.focusCard(index, shift ? { range: true } : { toggle: true }), []);
  const onCardMove = useCallback(
    (index: number, event: React.PointerEvent) => {
      const last = pointer.current;
      if (event.pointerType !== "mouse" || (last !== null && last.x === event.clientX && last.y === event.clientY)) return;
      cancelDwell();
      dwell.current = setTimeout(() => {
        const candidate = latest.current.visible[index];
        if (candidate !== undefined) setHover(candidate);
      }, HOVER_DWELL_MS);
    },
    [cancelDwell],
  );
  useEffect(() => {
    const record = (event: PointerEvent) => {
      pointer.current = { x: event.clientX, y: event.clientY };
    };
    window.addEventListener("pointermove", record, { passive: true });
    return () => window.removeEventListener("pointermove", record);
  }, []);
  const onCardFocus = useCallback(
    (index: number) => {
      const candidate = latest.current.visible[index];
      if (candidate === undefined) return;
      cancelDwell();
      setHover(null);
      setSel((base) => (base.focusId === candidate.id ? base : { ...base, focusId: candidate.id, rangeId: candidate.id, rangeBase: null }));
    },
    [cancelDwell],
  );
  const noBand = useCallback(() => false, []);
  const noop = useCallback(() => undefined, []);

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
  }, [focusIndex, doReveal, setLightbox]);

  // A run that holds the slot holds off every action here, and only one found as the page opens gets its progress view unasked.
  const { run: activeRun, error: slotError } = useRunWatch();
  useEffect(() => {
    let here = true;
    readNow().then(
      (run) => {
        if (here && run?.kind === "merge") setDialog((previous) => previous ?? { kind: "run", run });
      },
      () => undefined,
    );
    return () => {
      here = false;
    };
  }, []);
  // The run this page's own dialog shows is not another one.
  const showing = dialog !== null && (dialog.kind === "run" || dialog.started === true);
  const namedRun = showing ? null : activeRun;
  const keepStarted = useCallback(() => {
    setDialog((previous) => (previous?.kind === "confirm" ? { ...previous, started: true } : previous));
  }, [setDialog]);

  const mergeInfo = status ? mergeMode(status) : null;
  const refused = status !== null && mergeInfo !== null ? changeBlock(status, mergeInfo) : null;
  const trimmed = name.trim();
  const offFor = (needsChange: boolean): string | null => {
    if (activeRun !== null) return otherRunText(activeRun);
    if (dialog !== null) return "A merge confirmation or report is open";
    if (mergeInfo === null) return "Waiting to read the tool's status before a merge can start";
    if (chosen.length === 0) return "Select the people to merge first";
    return needsChange ? refused : null;
  };
  const open = (change: AnchorChange | undefined) => setDialog({ kind: "confirm", change, chosen });
  const mergeOff = offFor(false);
  const nameOff = offFor(true) ?? (trimmed === "" ? "Type the name first" : null);
  const hideOff = offFor(true);

  useLayoutEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (dialog !== null) return;
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      if (lightbox !== null) {
        const handled = ["ArrowLeft", "ArrowRight", " ", "z", "Z", "Escape"];
        if (!handled.includes(event.key)) return;
        event.preventDefault();
        if (event.key === "ArrowLeft") stepLightbox(-1);
        else if (event.key === "ArrowRight") stepLightbox(1);
        else if (event.key === " ") focusCard(focusIndex, { toggle: true });
        else if (event.key === "Escape") closeLightbox();
        else setLightbox({ zoomed: !lightbox.zoomed });
        return;
      }
      const el = event.target instanceof HTMLElement ? event.target : document.body;
      if (el.closest("input, textarea, select, [contenteditable=true]")) return;
      if (event.key === "Escape") {
        onBack();
        return;
      }
      const onCard = el === document.body || el === gridEl || el.hasAttribute("data-index");
      if (!onCard || visible.length === 0) return;
      const key = event.key;
      if (key === "ArrowLeft" || key === "ArrowRight" || key === "ArrowUp" || key === "ArrowDown") {
        event.preventDefault();
        const next = moveFocus(rows, visible.length, el === document.body && sel.focusId === null ? -1 : focusIndex, key as MoveKey);
        focusCard(next, { range: event.shiftKey, revealCard: true });
      } else if (key === " ") {
        event.preventDefault();
        focusCard(focusIndex, { toggle: true, revealCard: true });
      } else if (key === "Enter") {
        event.preventDefault();
        setLightbox({ zoomed: true });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [dialog, lightbox, gridEl, visible, rows, focusIndex, sel.focusId, focusCard, stepLightbox, closeLightbox, onBack]);

  const closeDialog = (finished: MergeRun | null) => {
    setDialog(null);
    if (finished === null) return;
    const members = new Set([target.id, ...candidates.map((candidate) => candidate.id)]);
    onFinished(finished, members.has(finished.anchor_id) || pruneMerged(members, finished).size < members.size);
  };

  const confirmInfo: ConfirmInfo | null =
    dialog?.kind !== "confirm" || mergeInfo === null
      ? null
      : {
          anchorId: target.id,
          anchorName: targetName,
          anchorFaces: targetPerson?.face_count ?? target.face_count,
          anchorFace: targetPerson?.thumbnail_face_id ?? target.face.id,
          chosen: dialog.chosen,
          hiddenSelected: [],
          mode: mergeInfo,
          readsQueue: status !== null && readsQueue(status),
          change: dialog.change,
          foundBy: { source: "groups", cap },
        };
  const confirmLookup = useMemo(() => (dialog?.kind === "confirm" ? new Map(dialog.chosen.map((candidate) => [candidate.id, candidate])) : NO_LOOKUP), [dialog]);
  const lookup = useMemo(() => new Map(candidates.map((candidate) => [candidate.id, candidate])), [candidates]);

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="group-view" data-target={target.id}>
      <div className="space-y-2 border-b border-line bg-panel px-3 py-2">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <button type="button" onClick={onBack} title="Go back to the list of groups (Esc). The group stays as it was found." className={buttonClass}>
            All groups
          </button>
          <div className="flex items-center gap-2" data-testid="group-target">
            <img src={faceUrl(targetPerson?.thumbnail_face_id ?? target.face.id, 160)} alt="" width={32} height={32} className="h-8 w-8 shrink-0 rounded object-cover ring-1 ring-line" />
            <span className="text-sm font-medium">Target {targetName}</span>
            <span className="text-xs text-muted tabular-nums">{formatCount(target.face_count)} faces</span>
          </div>
          <p className="text-sm tabular-nums" aria-live="polite">
            <span data-testid="group-size" className="font-semibold">
              {groupSummary(group)}
            </span>
            <span data-testid="group-distance" className="ml-4 text-muted" title="The widest distance between two linked people in this group. The target is the person with the most faces.">
              all within {group.max_distance.toFixed(2)}
            </span>
            <span data-testid="selected-count" className="ml-4 font-semibold">
              {formatCount(chosen.length)} of {plural(candidates.length, "other person", "other people")} selected
            </span>
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <button
            type="button"
            disabled={mergeOff !== null}
            onClick={() => open(undefined)}
            title={mergeOff ?? "Open the merge confirmation for the selected people. Nothing is sent to Immich until you confirm, and the confirmation says whether dry run applies."}
            className={primaryAction}
          >
            Merge
          </button>
          <label className="flex items-center gap-2 text-sm">
            <span className="text-muted">Name</span>
            <input
              type="text"
              value={name}
              onChange={(event) => setName(event.target.value)}
              title="The name the merged person is given in Immich. Only Merge and name sends it, and Immich refuses it for a target or a source that already has a name."
              className="h-8 w-56 rounded border border-line bg-surface px-2 text-sm focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
            />
          </label>
          <button
            type="button"
            disabled={nameOff !== null}
            onClick={() => open({ name: trimmed, hide: false })}
            title={nameOff ?? "Open the merge confirmation, which also names the target with the name typed here once the merge is done. Nothing is sent to Immich until you confirm."}
            className={actionClass}
          >
            Merge and name
          </button>
          <button
            type="button"
            disabled={hideOff !== null}
            onClick={() => open({ name: null, hide: true })}
            title={hideOff ?? "Open the merge confirmation, which also hides the target in Immich once the merge is done. Nothing is sent to Immich until you confirm."}
            className={actionClass}
          >
            Merge and hide
          </button>
        </div>
      </div>
      {namedRun !== null && <OtherRunNote text={otherRunText(namedRun)} error={slotError} onShow={namedRun.kind === "merge" ? () => setDialog({ kind: "run", run: namedRun }) : null} />}
      <div className="flex min-h-0 flex-1">
        <div className="relative min-w-0 flex-1">
          <div className="absolute inset-0">
            {candidates.length === 0 ? (
              <p className="p-6 text-center text-sm text-muted" data-testid="group-empty">
                This group holds no person besides its target.
              </p>
            ) : (
              <CandidateGrid
                scrollEl={gridEl}
                setScrollEl={setGridEl}
                rows={rows}
                visible={visible}
                density="medium"
                columns={columns}
                cardSize={stretched}
                selected={sel.selected}
                dismissed={NO_IDS}
                sort="faces"
                footerBound={0}
                focusIndex={focusIndex}
                reveal={reveal}
                bandAllSelected={noBand}
                onCardClick={onCardClick}
                onCardMove={onCardMove}
                onCardLeave={cancelDwell}
                onCardFocus={onCardFocus}
                onBandToggle={noop}
                cardHint={GROUP_CARD_HINT}
                showDistance={false}
              />
            )}
          </div>
        </div>
        <aside aria-label="Inspector" className="w-[35%] shrink-0 overflow-y-auto bg-panel" data-testid="inspector-panel">
          <Inspector candidate={inspected} anchor={targetPerson} anchorId={target.id} externalUrl={externalUrl} maxDistance={group.max_distance} onOpenLightbox={() => setLightbox({ zoomed: true })} showDistance={false} />
        </aside>
      </div>
      {lightbox !== null && focused !== null && (
        <Lightbox
          candidate={focused}
          position={focusIndex + 1}
          total={visible.length}
          zoomed={lightbox.zoomed}
          selected={sel.selected.has(focused.id)}
          dismissed={false}
          anchorId={target.id}
          onToggleZoom={() => setLightbox({ zoomed: !lightbox.zoomed })}
          onToggleSelect={() => focusCard(focusIndex, { toggle: true })}
          onStep={stepLightbox}
          onClose={closeLightbox}
          showDistance={false}
        />
      )}
      {dialog !== null && (
        <MergeDialog
          confirm={dialog.kind === "confirm" ? confirmInfo : null}
          initialRun={dialog.kind === "run" ? dialog.run : null}
          lookup={dialog.kind === "confirm" ? confirmLookup : lookup}
          onClose={closeDialog}
          onStarted={keepStarted}
          onUndone={onUndone}
        />
      )}
    </div>
  );
}
