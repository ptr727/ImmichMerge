import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import Busy from "./Busy";
import CandidateGrid, { DENSITIES, GAP, PAD, type Density } from "./CandidateGrid";
import DistanceSlider from "./DistanceSlider";
import { cardKey, helpKey, lightboxKey, movedCursor, useDwell, useLightboxSteps, useReveal } from "./cardMechanics";
import { useFacesStore, type FacesStore } from "./facesSession";
import { AttachedMove, MoveNotices } from "./moveNotices";
import { isFaceRun } from "./moves";
import { useMoveRuns, type MoveRuns } from "./moveRuns";
import FacesView, { type FacesKept } from "./FacesView";
import { Chip, Segmented, chip } from "./controls";
import { afterLead, clearDismissals, dismissCandidate, failureText, getJson, isLostAnswer, messageOf, restoreCandidate } from "./api";
import { CardSizeControl, InspectorPanel, InspectorToggle } from "./gridControls";
import Inspector from "./Inspector";
import Lightbox from "./Lightbox";
import MergeBanner from "./MergeBanner";
import MergeDialog, { otherRunText, type ConfirmInfo } from "./MergeDialog";
import OtherRunNote from "./OtherRunNote";
import { readNow, useRunWatch } from "./runWatch";
import Modal, { buttonClass, primaryClass } from "./Modal";
import { formatCount, mergeLabel, mergeMode, plural, pruneMerged, readsQueue } from "./merge";
import PeopleBrowser, { usePeopleBrowser } from "./PeopleBrowser";
import PersonIdentity, { ViewSwitch } from "./PersonIdentity";
import { modeFrom, presetChips, viewFrom, workbenchHash, type OpenMode, type WorkbenchView } from "./people";
import ShortcutHelp from "./ShortcutHelp";
import StorePanel from "./StorePanel";
import { clearJsonCache, personLabel, personName, useCandidates, useJson, useLocationChange, usePerson, useSize, useStore, type RefreshResult } from "./hooks";
import {
  bandRange,
  buildRows,
  columnsFor,
  stretchedSize,
  filterCandidates,
  firstMatching,
  histogram,
  immichMarker,
  rangeIds,
  selectionCounts,
  sliderBounds,
  sortCandidates,
  withIds,
  withoutIds,
  type Filters,
  type KindFilter,
  type Row,
  type SortKey,
} from "./logic";
import type { ActiveRun, Candidate, CandidatesResponse, FaceMoveRun, FaceMoveUndoRun, FaceSettingsDocument, MergeRun, Person, Status } from "./types";

const EMPTY_BOUNDS = { min: 0, max: 0.6, initial: 0.4 };
const EMPTY_BINS = new Array<number>(60).fill(0);

// The selection belongs to one result, identified by the response object.
// The focus is carried to the next result of the same person.
interface Selection {
  owner: CandidatesResponse | null;
  selected: Set<string>;
  dismissed: Set<string>;
  focusId: string | null;
  last: Candidate | null;
  rangeId: string | null;
  rangeBase: Set<string> | null;
}

// The stored dismissals arrive with the result, and this set is edited ahead of the server and reverted if the server refuses.
const emptySelection = (owner: CandidatesResponse | null): Selection => ({
  owner,
  selected: new Set(),
  dismissed: new Set(owner?.dismissed.map((entry) => entry.id)),
  focusId: null,
  last: null,
  rangeId: null,
  rangeBase: null,
});

function refocused(fresh: Selection, previous: Selection): Selection {
  const { owner } = fresh;
  if (owner === null || previous.owner?.anchor_id !== owner.anchor_id) return fresh;
  const last = owner.candidates.find((candidate) => candidate.id === previous.focusId) ?? null;
  return { ...fresh, focusId: previous.focusId, last, rangeId: previous.rangeId };
}

// Every selection edit outside a Shift range drops the range's base, so the next range adds to the edited selection.
const withSelected = (base: Selection, selected: Set<string>): Selection => ({ ...base, selected, rangeBase: null });

// What a finished run leaves of the selection, applied to the first result that follows it.
interface Carry {
  anchorId: string;
  ids: Set<string>;
  // The result on screen when the run ended, which the carry must not bind to.
  base: CandidatesResponse | null;
  owner: CandidatesResponse | null;
  view: View;
}

interface OwnerRequests {
  cards: Map<string, { generation: number; confirmed: boolean; tail: Promise<void> }>;
  // The dismissed ids the tool was last known to hold, which the result listed until a clear-all or a read changed them.
  known: ReadonlySet<string>;
}

// The dismissals the tool holds for a person, or null where they cannot be read.
const readDismissed = (anchorId: string): Promise<ReadonlySet<string> | null> =>
  getJson<CandidatesResponse>(`/api/candidates?anchor=${encodeURIComponent(anchorId)}`).then(
    (answer) => new Set(answer.dismissed.map((entry) => entry.id)),
    () => null,
  );

interface View {
  slider: number;
  kind: KindFilter;
  unnamedOnly: boolean;
  closeOnly: boolean;
  includeHidden: boolean;
  minFaces: number;
  sort: SortKey;
}

type Banner = { anchorId: string; run: MergeRun | null; note: string | null };

interface RunEnd {
  carry: Carry | null;
  banner: Banner | null;
}

// The confirmation keeps the target, the candidates, and the view it opened with, so a result that arrives behind it cannot change what it sends,
// or hide the ids a stopped run leaves selected.
type ConfirmTarget = Pick<ConfirmInfo, "anchorId" | "chosen" | "hiddenSelected"> & { view: View };
type Dialog = { kind: "confirm"; target: ConfirmTarget; started?: MergeRun } | { kind: "run"; run: MergeRun; readOnly: boolean };
const targetIds = (target: ConfirmTarget): Set<string> => new Set([...target.chosen, ...target.hiddenSelected].map((candidate) => candidate.id));
const NO_LOOKUP: ReadonlyMap<string, Candidate> = new Map();

const nameOf = (person: Person | null): string => (person ? personName(person) : "...");

export function readRoute(): { anchor: string | null; mode: OpenMode; view: WorkbenchView } {
  const params = new URLSearchParams(window.location.hash.split("?")[1] ?? "");
  return { anchor: params.get("anchor"), mode: modeFrom(params.get("mode")), view: viewFrom(params.get("view")) };
}

interface Route {
  anchor: string | null;
  mode: OpenMode;
  view: WorkbenchView;
  open: (id: string, mode: OpenMode, view?: WorkbenchView) => void;
  close: () => void;
}

// The anchor and its preset live in the URL hash, so a reload keeps them. Opening and closing add history entries.
export function useRoute(): Route {
  const [route, setRoute] = useState(readRoute);
  const onChange = useCallback(() => setRoute(readRoute()), []);
  useLocationChange(onChange);
  const go = useCallback((hash: string) => {
    window.history.pushState(null, "", hash);
    setRoute(readRoute());
  }, []);
  const open = useCallback((id: string, mode: OpenMode, view?: WorkbenchView) => go(workbenchHash(id, mode, view)), [go]);
  const close = useCallback(() => go(workbenchHash(null)), [go]);
  return { ...route, open, close };
}

interface AnchorViewProps {
  status: Status | null;
  anchorId: string;
  mode: OpenMode;
  // Whether this view is the one on screen. While it is not, it keeps its state and draws and handles nothing.
  active: boolean;
  // A dialog over this view, not its own, holds the keys.
  blocked: boolean;
  // A face move found running is handed to whoever follows it.
  onFaceRun: (run: FaceMoveRun | FaceMoveUndoRun) => void;
  // Counts the store reads that followed a live face move, after which the candidates are searched again.
  revision: number;
  onView: (view: WorkbenchView) => void;
  // Back to the people browser, abandoning a search that is still running.
  onChangePerson: () => void;
  // A live run moved people, so the browser's listing is out of date.
  onMerged: () => void;
  refresh: () => Promise<RefreshResult>;
  recheck: () => void;
  kept: RunEnd | null;
  onKeep: (kept: RunEnd | null) => void;
}

function AnchorView({ status, anchorId, mode, active, blocked, revision, onFaceRun, onView, onChangePerson, onMerged, refresh, recheck, kept, onKeep }: AnchorViewProps) {
  const fetched = useCandidates(anchorId, recheck);
  const { error, loading, retry } = fetched;
  const data = fetched.data;
  // The header follows the URL, and everything tied to the grid follows the result that the grid shows.
  const resultAnchor = data?.anchor_id ?? null;
  const pending = usePerson(anchorId);
  const anchor = usePerson(resultAnchor);
  const mismatch = data !== null && anchorId !== resultAnchor;
  const externalUrl = status?.immich.external_url ?? null;

  // The chips start at the preset the person card chose, and a new anchor or preset starts them again.
  const presetKey = `${anchorId}|${mode}`;
  const [restored] = useState<View | null>(() => (kept?.carry?.anchorId === anchorId ? kept.carry.view : null));
  const preset = { key: presetKey, kind: "both" as KindFilter, closeOnly: false, ...presetChips(mode) };
  const [chips, setChips] = useState<{ key: string; kind: KindFilter; unnamedOnly: boolean; closeOnly: boolean }>(() =>
    restored === null ? preset : { key: presetKey, kind: restored.kind, unnamedOnly: restored.unnamedOnly, closeOnly: restored.closeOnly },
  );
  const live = chips.key === presetKey ? chips : preset;
  const { kind, unnamedOnly, closeOnly } = live;
  const setKind = (value: KindFilter) => setChips({ ...live, kind: value });
  const setUnnamedOnly = (update: (previous: boolean) => boolean) => setChips({ ...live, unnamedOnly: update(live.unnamedOnly) });
  const setCloseOnly = (update: (previous: boolean) => boolean) => setChips({ ...live, closeOnly: update(live.closeOnly) });
  const [includeHidden, setIncludeHidden] = useState(restored?.includeHidden ?? true);
  const [minFaces, setMinFaces] = useState(restored?.minFaces ?? 1);
  const [sort, setSort] = useState<SortKey>(restored?.sort ?? "distance");
  const [density, setDensity] = useState<Density>("medium");
  const [override, setOverride] = useState<{ owner: CandidatesResponse; value: number } | null>(null);
  const [inspectorOpen, setInspectorOpen] = useState(true);
  const [fraction, setFraction] = useState(0.35);
  const [sel, setSel] = useState<Selection>(() => emptySelection(null));
  const [hoverState, setHoverState] = useState<{ owner: CandidatesResponse; candidate: Candidate } | null>(null);
  const [lightbox, setLightbox] = useState<{ zoomed: boolean } | null>(null);
  const [help, setHelp] = useState(false);
  const [showDismissed, setShowDismissed] = useState(false);
  const [clearAsk, setClearAsk] = useState<{ owner: CandidatesResponse; busy: boolean } | null>(null);
  const [dismissError, setDismissError] = useState<{ anchorId: string; text: string } | null>(null);
  const { reveal, setReveal, doReveal } = useReveal();
  const [dialog, setDialog] = useState<Dialog | null>(null);
  const [banner, setBanner] = useState<Banner | null>(() => (kept?.banner?.anchorId === anchorId ? kept.banner : null));
  const [carry, setCarry] = useState<Carry | null>(() => (kept?.carry?.anchorId === anchorId ? kept.carry : null));
  useEffect(() => onKeep({ carry: carry?.owner === null ? carry : null, banner }), [carry, banner, onKeep]);

  const [gridEl, setGridEl] = useState<HTMLDivElement | null>(null);
  // Nothing transient is left to come back to: a viewer, a preview, or a pending reveal that would take the focus.
  if (!active && (reveal !== null || lightbox !== null || help || hoverState !== null)) {
    setReveal(null);
    setLightbox(null);
    setHelp(false);
    setHoverState(null);
  }
  // The grid is a new element after a switch of view, so its scroll position is carried over to it.
  const scrolled = useRef({ top: 0, restore: false });
  useEffect(() => {
    if (!active) scrolled.current.restore = true;
  }, [active]);
  useEffect(() => {
    if (gridEl === null) return;
    // jsdom has no element scrolling, so the call is optional.
    if (scrolled.current.restore) gridEl.scrollTo?.({ top: scrolled.current.top });
    scrolled.current.restore = false;
    const save = () => {
      scrolled.current.top = gridEl.scrollTop;
    };
    gridEl.addEventListener("scroll", save, { passive: true });
    return () => gridEl.removeEventListener("scroll", save);
  }, [gridEl]);

  const faceSettings = useJson<FaceSettingsDocument>("/api/face-settings");
  const marker = useMemo(() => (faceSettings.loading ? null : immichMarker(faceSettings.data)), [faceSettings.loading, faceSettings.data]);
  const bounds = useMemo(() => (data ? sliderBounds(data.candidates, data.cap, marker?.distance ?? null) : EMPTY_BOUNDS), [data, marker]);
  const sliderValue = data && override?.owner === data ? override.value : bounds.initial;
  const view = useMemo<View>(() => ({ slider: sliderValue, kind, unnamedOnly, closeOnly, includeHidden, minFaces, sort }), [sliderValue, kind, unnamedOnly, closeOnly, includeHidden, minFaces, sort]);
  const seed = useCallback(
    (previous: Selection): Selection => {
      const fresh = refocused(emptySelection(data), previous);
      if (data === null || carry === null || carry.owner !== data) return fresh;
      const present = new Set(data.candidates.map((candidate) => candidate.id));
      return { ...fresh, selected: new Set([...carry.ids].filter((id) => present.has(id) && !fresh.dismissed.has(id))) };
    },
    [data, carry],
  );
  const scoped = useMemo(() => (sel.owner === data ? sel : seed(sel)), [sel, data, seed]);
  if (data !== null && sel.owner !== null && sel.owner.anchor_id !== data.anchor_id) setSel(emptySelection(null));
  const carryBinding = carry !== null && carry.owner === null && data !== null && data !== carry.base && data.anchor_id === carry.anchorId;
  if (carry !== null && carry.anchorId !== anchorId) setCarry(null);
  else if (carryBinding) {
    setCarry({ ...carry, owner: data });
    setOverride({ owner: data, value: override !== null && override.owner === carry.base ? override.value : carry.view.slider });
  }
  if (banner !== null && banner.anchorId !== anchorId) setBanner(null);
  const hover = hoverState !== null && hoverState.owner === data ? hoverState.candidate : null;

  const chipFilters = useMemo<Filters>(
    () => ({ kind, unnamedOnly, closeOnly, includeHidden, minFaces, maxDistance: Number.POSITIVE_INFINITY, hide: showDismissed ? undefined : scoped.dismissed }),
    [kind, unnamedOnly, closeOnly, includeHidden, minFaces, showDismissed, scoped.dismissed],
  );
  // Only the dismissals that match a candidate of this result count, since a stored pair for a person or face that is gone matches nothing.
  const dismissedCount = useMemo(() => (data ? data.candidates.filter((candidate) => scoped.dismissed.has(candidate.id)).length : 0), [data, scoped.dismissed]);
  // Only the matching sort follows the slider, so every other sort is computed once per result.
  const sortBound = sort === "matching" ? sliderValue : Number.POSITIVE_INFINITY;
  const sorted = useMemo(() => (data ? sortCandidates(data.candidates, sort, sortBound) : []), [data, sort, sortBound]);
  const bins = useMemo(
    () => (data ? histogram(filterCandidates(data.candidates, chipFilters), bounds.min, bounds.max) : EMPTY_BINS),
    [data, chipFilters, bounds],
  );
  const visible = useMemo(() => filterCandidates(sorted, { ...chipFilters, maxDistance: sliderValue }), [sorted, chipFilters, sliderValue]);
  const anyClose = useMemo(() => data?.candidates.some((candidate) => candidate.also_close_to !== null) ?? false, [data]);
  const closeCount = useMemo(() => visible.filter((candidate) => candidate.also_close_to !== null).length, [visible]);

  const { size: cardSize } = DENSITIES[density];
  const { width: gridWidth } = useSize(gridEl);
  // Until the grid is measured a typical column count keeps the first paint close to the final one.
  const columns = gridWidth > 0 ? columnsFor(gridWidth - PAD * 2, cardSize, GAP) : 8;
  const stretched = stretchedSize(gridWidth - PAD * 2, cardSize, GAP, columns);
  const rows = useMemo(() => buildRows(visible, sort, columns), [visible, sort, columns]);

  const focusedAt = scoped.focusId === null ? -1 : visible.findIndex((candidate) => candidate.id === scoped.focusId);
  // A focused card that the slider hides leaves no focus, and the keys that act on a card do nothing until it moves.
  const focusHidden = scoped.focusId !== null && focusedAt < 0;
  const focusIndex = focusHidden ? -1 : focusedAt >= 0 ? focusedAt : visible.length > 0 ? 0 : -1;
  const focused = focusIndex >= 0 ? visible[focusIndex] : null;
  if (lightbox !== null && focused === null && !carryBinding) setLightbox(null);
  const ranked = useRef<readonly Candidate[]>([]);
  useLayoutEffect(() => {
    if (sorted.some((candidate) => candidate.id === scoped.focusId)) ranked.current = sorted;
  }, [sorted, scoped.focusId]);
  const resting = useMemo(() => firstMatching(sorted, chipFilters), [sorted, chipFilters]);
  // The inspector never follows the slider: a hidden focus keeps its last card, and no focus shows the first card.
  const inspected = hover ?? (scoped.focusId === null ? resting : (focused ?? scoped.last ?? resting));
  const counts = useMemo(() => selectionCounts(scoped.selected, visible), [scoped.selected, visible]);
  const anchorName = nameOf(anchor);

  const update = useCallback(
    (change: (base: Selection) => Selection) => {
      setSel((previous) => change(previous.owner === data ? previous : seed(previous)));
    },
    [data, seed],
  );

  const bandIds = useCallback((band: { first: number; last: number }) => rangeIds(visible, band.first, band.last, scoped.dismissed), [visible, scoped.dismissed]);
  const allSelected = useCallback((ids: readonly string[]) => ids.length > 0 && ids.every((id) => scoped.selected.has(id)), [scoped.selected]);
  const bandAllSelected = useCallback((row: Extract<Row, { type: "band" }>) => allSelected(bandIds(row)), [allSelected, bandIds]);

  const { onCardMove, cancelDwell } = useDwell((index) => {
    const candidate = visible[index];
    if (data !== null && candidate !== undefined) setHoverState({ owner: data, candidate });
  });

  const focusCard = useCallback(
    (index: number, options: { range?: boolean; toggle?: boolean; revealCard?: boolean }) => {
      const candidate = visible[index];
      if (candidate === undefined) return;
      cancelDwell();
      setHoverState(null);
      update((base) => ({ ...base, ...movedCursor(base, visible, index, options, focusIndex, base.dismissed) }));
      if (options.revealCard) doReveal(index, true);
    },
    [visible, update, focusIndex, doReveal, cancelDwell],
  );

  const toggleBand = useCallback(
    (row: Extract<Row, { type: "band" }>) => {
      const ids = bandIds(row);
      const all = allSelected(ids);
      update((base) => withSelected(base, all ? withoutIds(base.selected, ids) : withIds(base.selected, ids)));
    },
    [bandIds, allSelected, update],
  );

  // X stores the dismissal, or clears a stored one, and the card changes at once.
  // A refused request puts the card back, but only while the result it was made on is still on screen.
  const requests = useRef(new WeakMap<CandidatesResponse, OwnerRequests>());
  const requestsOf = useCallback((owner: CandidatesResponse): OwnerRequests => {
    let held = requests.current.get(owner);
    if (held === undefined) {
      held = { cards: new Map(), known: new Set(owner.dismissed.map((entry) => entry.id)) };
      requests.current.set(owner, held);
    }
    return held;
  }, []);
  const dismiss = useCallback(
    (index: number) => {
      const candidate = visible[index];
      const owner = data;
      if (candidate === undefined || owner === null) return;
      const restoring = scoped.dismissed.has(candidate.id);
      const neighbor = visible[index + 1] ?? visible[index - 1];
      setDismissError(null);
      update((base) => {
        const dismissed = new Set(base.dismissed);
        if (restoring) {
          dismissed.delete(candidate.id);
          return { ...base, dismissed, rangeBase: null };
        }
        dismissed.add(candidate.id);
        const next = withSelected(base, withoutIds(base.selected, [candidate.id]));
        // A card that leaves the grid hands the focus to its neighbor.
        return showDismissed || neighbor === undefined ? { ...next, dismissed } : { ...next, dismissed, focusId: neighbor.id, last: neighbor, rangeId: neighbor.id };
      });
      const pair = { anchor_id: owner.anchor_id, kind: candidate.kind, id: candidate.id };
      const { cards, known } = requestsOf(owner);
      const key = `${candidate.kind}|${candidate.id}`;
      let card = cards.get(key);
      if (card === undefined) {
        card = { generation: 0, confirmed: known.has(candidate.id), tail: Promise.resolve() };
        cards.set(key, card);
      }
      const entry = card;
      entry.generation += 1;
      const generation = entry.generation;
      const wanted = !restoring;
      entry.tail = entry.tail.then(async () => {
        try {
          await (wanted ? dismissCandidate(pair, { source: "candidates", cap: sliderValue }) : restoreCandidate(pair));
          entry.confirmed = wanted;
        } catch (failure) {
          // After a lost answer only a read says what is stored, and without one the card stays as the press left it.
          const lost = isLostAnswer(failure);
          const stored = lost ? await readDismissed(owner.anchor_id) : null;
          if (stored !== null) entry.confirmed = stored.has(candidate.id);
          if (entry.generation !== generation) return;
          if (!lost || stored !== null) {
            setSel((previous) => {
              if (previous.owner !== owner) return previous;
              const dismissed = new Set(previous.dismissed);
              if (entry.confirmed) dismissed.add(candidate.id);
              else dismissed.delete(candidate.id);
              const reverted = { ...previous, dismissed };
              return entry.confirmed ? withSelected(reverted, withoutIds(previous.selected, [candidate.id])) : reverted;
            });
          }
          const done = wanted ? "saved" : "cleared";
          // The read shows the change made, so there is nothing to say.
          if (stored !== null && stored.has(candidate.id) === wanted) return;
          setDismissError({ anchorId: owner.anchor_id, text: failureText(failure, `to be ${done}`, `The dismissal could not be ${done}: ${messageOf(failure)}`, "The dismissal is not known") });
        }
      });
    },
    [visible, data, scoped.dismissed, showDismissed, sliderValue, update, requestsOf],
  );

  const { stepLightbox, closeLightbox } = useLightboxSteps(visible.length, focusIndex, focusCard, doReveal, setLightbox);

  const latest = useRef({ visible, focusCard, data, seed });
  useLayoutEffect(() => {
    latest.current = { visible, focusCard, data, seed };
  });

  const clearAll = useCallback(() => {
    if (clearAsk === null || clearAsk.busy) return;
    const owner = clearAsk.owner;
    setClearAsk({ ...clearAsk, busy: true });
    setDismissError(null);
    const held = requestsOf(owner);
    // A result that arrived behind the question carries the server's own set, so only the result asked about is changed.
    const show = (stored: ReadonlySet<string>) => {
      held.known = stored;
      for (const [key, card] of held.cards) card.confirmed = stored.has(key.slice(key.indexOf("|") + 1));
      setSel((previous) => {
        const shown = previous.owner === owner ? previous : latest.current.data === owner ? latest.current.seed(previous) : null;
        return shown === null ? previous : withSelected({ ...shown, dismissed: new Set(stored) }, withoutIds(shown.selected, [...stored]));
      });
    };
    void Promise.all([...held.cards.values()].map((card) => card.tail)).then(async () => {
      try {
        await clearDismissals(owner.anchor_id);
        setClearAsk(null);
        show(new Set());
      } catch (failure) {
        const stored = isLostAnswer(failure) ? await readDismissed(owner.anchor_id) : null;
        setClearAsk(null);
        if (stored !== null) show(stored);
        if (stored?.size === 0) return;
        setDismissError({ anchorId: owner.anchor_id, text: failureText(failure, "to be cleared", `The dismissals could not be cleared: ${messageOf(failure)}`, "The dismissals are not known") });
      }
    });
  }, [clearAsk, requestsOf]);
  const onCardClick = useCallback((index: number, shift: boolean) => {
    latest.current.focusCard(index, shift ? { range: true } : { toggle: true });
  }, []);
  // Tab and programmatic focus land here without changing the selection.
  const onCardFocus = useCallback(
    (index: number) => {
      const id = latest.current.visible[index]?.id;
      if (id === undefined) return;
      cancelDwell();
      setHoverState(null);
      const candidate = latest.current.visible[index];
      update((base) => (base.focusId === id ? base : { ...base, focusId: id, last: candidate, rangeId: id, rangeBase: null }));
    },
    [update, cancelDwell],
  );
  // Leaving a card only cancels a pending dwell. The preview stays until a dwell on another card replaces it.
  const onCardLeave = cancelDwell;
  useEffect(() => {
    if (!active) cancelDwell();
  }, [active, cancelDwell]);

  // A run that holds the slot holds off every merge.
  const { run: activeRun, error: slotError } = useRunWatch();
  const mergeInfo = status ? mergeMode(status) : null;
  const canMerge = counts.visible.length > 0 && mergeInfo !== null && activeRun === null;
  // The merge target is the anchor of the result on screen, never the URL's, so no result means no merge.
  const openConfirm = useCallback(() => {
    if (!canMerge || data === null) return;
    const shown = new Set(visible.map((candidate) => candidate.id));
    const hiddenSelected = data.candidates.filter((candidate) => scoped.selected.has(candidate.id) && !shown.has(candidate.id));
    setDialog({ kind: "confirm", target: { anchorId: data.anchor_id, chosen: counts.visible, hiddenSelected, view } });
  }, [canMerge, data, visible, scoped.selected, counts.visible, view]);

  // A merge run that is still going when the page loads gets its progress view back, whatever anchor is open.
  // A run that starts later, or is of another kind, gets no view unasked.
  useEffect(() => {
    if (!active) return;
    let here = true;
    // A failed read leaves the workbench as it is.
    readNow().then(
      (run) => {
        if (!here || run === null) return;
        if (isFaceRun(run)) onFaceRun(run);
        else if (run.kind === "merge") setDialog((previous) => previous ?? { kind: "run", run, readOnly: false });
      },
      () => undefined,
    );
    return () => {
      here = false;
    };
  }, [onFaceRun, active]);
  // The run this page's own dialog shows is not another one.
  const showing = dialog !== null && (dialog.kind === "run" || dialog.started !== undefined);
  const namedRun = showing ? null : activeRun;
  // A run started in the confirmation is kept here, so the dialog reopens on it after a switch of view.
  const keepStarted = useCallback((run: MergeRun) => {
    setDialog((previous) => (previous?.kind === "confirm" ? { ...previous, started: run } : previous));
  }, []);

  const lookup = useMemo(() => (data ? new Map(data.candidates.map((candidate) => [candidate.id, candidate])) : NO_LOOKUP), [data]);
  // A run started from the confirmation reports on the candidates it held, which a result that arrived behind it may not list.
  const confirmLookup = useMemo(
    () => (dialog?.kind === "confirm" ? new Map([...dialog.target.chosen, ...dialog.target.hiddenSelected].map((candidate) => [candidate.id, candidate])) : NO_LOOKUP),
    [dialog],
  );
  const clearId = clearAsk?.owner.anchor_id ?? null;
  const clearName = personLabel(usePerson(clearId), clearId ?? "");
  const confirmTarget = dialog?.kind === "confirm" ? dialog.target : null;
  const confirmAnchor = usePerson(confirmTarget?.anchorId ?? null);
  const confirmInfo: ConfirmInfo | null =
    confirmTarget === null || mergeInfo === null
      ? null
      : {
          ...confirmTarget,
          anchorName: personLabel(confirmAnchor, confirmTarget.anchorId),
          anchorFaces: confirmAnchor?.face_count ?? null,
          anchorFace: confirmAnchor?.thumbnail_face_id ?? null,
          mode: mergeInfo,
          readsQueue: status !== null && readsQueue(status),
          foundBy: { source: "candidates", cap: confirmTarget.view.slider },
        };

  // After a run the merged ids leave the selection, the store re-reads Immich, and the search runs again for the anchor.
  // Whatever anchor the run had, the open anchor keeps only ids chosen for it: the confirmation's, which a result that arrived behind it
  // no longer holds, or else the selection on screen. While another anchor's result is still on screen there are none.
  const afterRun = (run: MergeRun, keepFor: string, selected: ReadonlySet<string>, keptView: View) => {
    const kept = pruneMerged(selected, run);
    update((base) => withSelected(base, pruneMerged(base.selected, run)));
    setCarry({ anchorId: keepFor, ids: kept, base: data, owner: null, view: keptView });
    setBanner({ anchorId, run, note: null });
    if (run.mode === "live") onMerged();
    void refresh().then(({ status: store, error: problem, lost }) => {
      if (store !== null && store.state !== "ready") return;
      clearJsonCache();
      if (problem !== null) setBanner((previous) => (previous === null ? previous : { ...previous, note: afterLead("Candidates were not refreshed", problem, lost) }));
      retry();
    });
  };
  // A selection belongs to the result it was made on, so the confirmation's selection is kept only when its anchor is the open one.
  const notReadyBeforeRun = () => {
    const target = dialog?.kind === "confirm" ? dialog.target : null;
    const keep = target !== null && target.anchorId === anchorId;
    if (keep) {
      const ids = targetIds(target);
      setCarry({ anchorId, ids, base: data, owner: null, view: target.view });
      // The carry restores the selection after a store reload; without one, a result for the anchor that arrived behind the confirmation gets it back here.
      if (data !== null && data.anchor_id === target.anchorId) {
        const present = new Set(data.candidates.map((candidate) => candidate.id));
        update((base) => withSelected(base, new Set([...ids].filter((id) => present.has(id)))));
        setOverride({ owner: data, value: target.view.slider });
      }
    }
    const note = "The merge did not start because the face store was not ready, so nothing was merged.";
    setBanner({ anchorId, run: null, note: keep ? `${note} The selection is kept.` : note });
    recheck();
  };
  const afterUndo = () => {
    onMerged();
    void refresh().then(({ status: store }) => {
      if (store !== null && store.state !== "ready") return;
      clearJsonCache();
      retry();
    });
  };
  const closeDialog = (finished: MergeRun | null) => {
    setDialog(null);
    if (finished === null) return;
    const target = dialog?.kind === "confirm" && dialog.target.anchorId === anchorId ? dialog.target : null;
    if (target !== null) afterRun(finished, anchorId, targetIds(target), target.view);
    else if (data?.anchor_id === anchorId) afterRun(finished, anchorId, scoped.selected, view);
    else afterRun(finished, finished.anchor_id, new Set<string>(), view);
  };

  useLayoutEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (!active || blocked || dialog !== null || clearAsk !== null) return;
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      const target = event.target instanceof HTMLElement ? event.target : document.body;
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
      if (event.key === "?") {
        event.preventDefault();
        setHelp(true);
        return;
      }
      if (event.key === "m" || event.key === "M") {
        event.preventDefault();
        openConfirm();
        return;
      }
      if (event.key === "Escape") {
        // Esc clears the selection first, and with nothing selected it goes back to the people browser.
        if (scoped.selected.size > 0) update((base) => withSelected(base, new Set()));
        else onChangePerson();
        return;
      }
      const onCard = target === document.body || target === gridEl || target.hasAttribute("data-index");
      if (!onCard || visible.length === 0) return;
      const key = event.key;
      if (focusHidden && focusIndex < 0 && ["a", "A", "x", "X"].includes(key)) {
        event.preventDefault();
        return;
      }
      if (cardKey(event, { target, rows, cards: ranked.current, visible, focusId: scoped.focusId, focusIndex, focusCard, open: () => setLightbox({ zoomed: true }) })) return;
      if (key === "a" || key === "A") {
        const band = bandRange(rows, focusIndex);
        if (band !== null) {
          event.preventDefault();
          const ids = bandIds(band);
          update((base) => withSelected(base, withIds(base.selected, ids)));
        }
      } else if (key === "x" || key === "X") {
        event.preventDefault();
        if (!event.repeat) dismiss(focusIndex);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [active, blocked, dialog, clearAsk, help, lightbox, gridEl, visible, sorted, rows, focusIndex, focusHidden, scoped, update, bandIds, focusCard, dismiss, stepLightbox, closeLightbox, openConfirm, onChangePerson]);

  // A face move read the store again, so the search runs again and the selection is kept, as after a merge.
  const [searched, setSearched] = useState(revision);
  const [first] = useState(revision);
  if (searched !== revision) {
    setSearched(revision);
    // A result of the person opened before has a selection that is not this person's.
    if (data?.anchor_id === anchorId) setCarry({ anchorId, ids: scoped.selected, base: data, owner: null, view });
  }
  useEffect(() => {
    if (searched !== first) retry();
  }, [searched, first, retry]);

  const merge = mergeLabel(counts.visible, anchorName);
  const dataReady = data !== null;
  const empty = dataReady && data.candidates.length === 0;
  const filteredAway = dataReady && !empty && visible.length === 0;
  const lightboxCandidate = lightbox !== null && focused !== null ? focused : null;

  if (!active) return null;

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="space-y-2 border-b border-line bg-panel px-3 py-2">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-2">
          <PersonIdentity person={pending} onChangePerson={onChangePerson}>
            <ViewSwitch view="candidates" onView={onView} />
          </PersonIdentity>
          <Segmented
            label="Show"
            value={kind}
            onChange={setKind}
            options={[
              { value: "person", label: "People", title: "Show only the candidates that are people" },
              { value: "face", label: "Loose", name: "Loose faces", title: "Show only the loose faces, which no person owns" },
              { value: "both", label: "Both", title: "Show people and loose faces together" },
            ]}
          />
          <Chip pressed={unnamedOnly} onClick={() => setUnnamedOnly((previous) => !previous)} title="Show only the candidates that have no name. This filters the view only.">
            Unnamed only
          </Chip>
          <Chip pressed={includeHidden} onClick={() => setIncludeHidden((previous) => !previous)} title="Include the candidates hidden in Immich. This filters the view only.">
            Hidden
          </Chip>
          {(anyClose || closeOnly) && (
            <Chip pressed={closeOnly} onClick={() => setCloseOnly((previous) => !previous)} title="Show only the candidates that are also close to another named person. This filters the view only.">
              {`${formatCount(closeCount)} near others`}
            </Chip>
          )}
          <span className="inline-flex items-center gap-1" role="group" aria-label="Dismissed candidates">
            <Chip
              pressed={showDismissed}
              onClick={() => setShowDismissed((previous) => !previous)}
              title={showDismissed ? "Hide the candidates dismissed for this person again" : "Show the candidates dismissed for this person, dimmed. X on one clears its dismissal"}
            >
              {`${formatCount(dismissedCount)} dismissed`}
            </Chip>
            <button
              type="button"
              disabled={dismissedCount === 0 || data === null || clearAsk !== null}
              title={dismissedCount === 0 ? "No candidate in this result is dismissed" : "Clear every stored dismissal for this person, after a confirmation"}
              onClick={() => data !== null && setClearAsk({ owner: data, busy: false })}
              className={`${chip} border-line text-fg hover:bg-raised disabled:cursor-not-allowed disabled:opacity-45`}
            >
              Clear all
            </button>
          </span>
          <label className="flex items-center gap-2 text-sm">
            <span className="text-muted">Min faces</span>
            <input
              type="number"
              min={1}
              title="Hide the candidates that have fewer faces than this. This filters the view only."
              value={minFaces}
              onChange={(event) => setMinFaces(Math.max(1, Math.floor(Number(event.target.value)) || 1))}
              className="h-8 w-16 rounded border border-line bg-surface px-2 text-sm tabular-nums focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
            />
          </label>
          <label className="flex items-center gap-2 text-sm">
            <span className="text-muted">Sort</span>
            <select
              title="Choose what the candidates are ordered by. This changes the view only."
              value={sort}
              onChange={(event) => setSort(event.target.value as SortKey)}
              className="h-8 rounded border border-line bg-surface px-2 text-sm focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
            >
              <option value="distance">Distance</option>
              <option value="matching">Matching faces</option>
              <option value="companions">Known people in photo</option>
              <option value="faces">Face count</option>
              <option value="date">Date</option>
            </select>
          </label>
          <CardSizeControl value={density} onChange={setDensity} noun="candidate" />
          <InspectorToggle open={inspectorOpen} onToggle={() => setInspectorOpen((previous) => !previous)} />
        </div>
        <div className="flex flex-wrap items-center gap-x-5 gap-y-2">
          <div className="flex w-full sm:w-auto sm:min-w-md sm:flex-1">
            <DistanceSlider bounds={bounds} value={sliderValue} bins={bins} marker={marker} onChange={(value) => data && setOverride({ owner: data, value })} />
          </div>
          <p className="text-sm tabular-nums" aria-live="polite">
            <span data-testid="candidate-count" className="font-semibold">
              {dataReady ? plural(visible.length, "candidate", "candidates") : "No candidates yet"}
            </span>
            <span data-testid="selected-count" className="ml-4 font-semibold">
              {formatCount(counts.visible.length)} selected
            </span>
            {counts.outOfView > 0 && <span className="text-muted">, {formatCount(counts.outOfView)} out of view</span>}
          </p>
          <button
            type="button"
            onClick={openConfirm}
            disabled={!canMerge}
            title={
              canMerge
                ? "Open the merge confirmation for the selected candidates (M). Nothing is sent to Immich until you confirm, and the confirmation says whether dry run applies."
                : activeRun !== null
                  ? otherRunText(activeRun)
                  : mergeInfo === null
                    ? "Waiting to read the tool's status before a merge can start"
                    : "Select candidates to merge"
            }
            className="h-9 rounded-md bg-accent px-4 text-sm font-semibold text-on-accent focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-panel focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-45"
          >
            {merge}
          </button>
        </div>
      </div>
      {dismissError !== null && dismissError.anchorId === anchorId && (
        <p role="alert" className="flex items-center gap-3 border-b border-line bg-bad-bg px-3 py-1.5 text-sm text-bad-fg" data-testid="dismiss-note">
          <span className="flex-1">{dismissError.text}</span>
          <button
            type="button"
            title="Close this message"
            onClick={() => setDismissError(null)}
            className="rounded bg-raised px-2.5 py-1 font-medium text-fg hover:bg-line focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
          >
            Dismiss
          </button>
        </p>
      )}
      {namedRun !== null && <OtherRunNote text={otherRunText(namedRun)} error={slotError} onShow={namedRun.kind === "merge" ? () => setDialog({ kind: "run", run: namedRun, readOnly: false }) : null} />}
      {banner !== null && (
        <>
          {banner.run !== null && (
            <MergeBanner
              run={banner.run}
              onReport={() => banner.run !== null && setDialog({ kind: "run", run: banner.run, readOnly: true })}
              onDismiss={() => setBanner(null)}
            />
          )}
          {banner.note !== null && (
            <p role="alert" className="flex items-center gap-3 border-b border-line bg-bad-bg px-3 py-1.5 text-sm text-bad-fg" data-testid="merge-note">
              <span className="flex-1">{banner.note}</span>
              {banner.run === null && (
                <button type="button" onClick={() => setBanner(null)} title="Hide this message" className="rounded bg-raised px-2.5 py-1 font-medium text-fg hover:bg-line focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none">
                  Dismiss
                </button>
              )}
            </p>
          )}
        </>
      )}

      <div className="flex min-h-0 flex-1">
        <div className="relative min-w-0 flex-1" data-anchor={data?.anchor_id ?? ""}>
          <div className="absolute inset-0">
            {!dataReady && !error && (
              <div className="flex h-full items-center justify-center p-6" data-testid="candidates-busy">
                <Busy label={`Finding candidates for ${nameOf(pending)}`} onCancel={onChangePerson} cancelTitle="Stop finding candidates and go back to choosing a person" />
              </div>
            )}
            {!dataReady && error && (
              <div className="flex h-full items-center justify-center p-6">
                <div role="alert" className="max-w-md space-y-3 rounded-lg border border-bad-fg bg-bad-bg p-4 text-sm text-bad-fg" data-testid="candidates-error">
                  <p className="font-semibold">Candidates could not be loaded</p>
                  <p>{error}</p>
                  <button type="button" onClick={retry} title="Find the candidates again" className="rounded bg-raised px-3 py-1.5 font-medium text-fg hover:bg-line focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none">
                    Retry
                  </button>
                </div>
              </div>
            )}
            {empty && (
              <div className="flex h-full items-center justify-center p-6 text-center" data-testid="empty">
                <div className="max-w-md space-y-2">
                  <h2 className="text-lg font-semibold">No candidates within {data.cap.toFixed(2)}</h2>
                  <p className="text-sm text-muted">
                    Raise the default distance cap in{" "}
                    <a href="#/settings" title="Open the Settings page" className="text-accent underline">
                      Settings, This tool
                    </a>{" "}
                    to search further out.
                  </p>
                </div>
              </div>
            )}
            {filteredAway && (
              <div className="flex h-full items-center justify-center p-6 text-center" data-testid="filtered-away">
                <div className="max-w-md space-y-2">
                  <h2 className="text-lg font-semibold">No candidate matches the filters</h2>
                  <p className="text-sm text-muted">
                    {formatCount(data.candidates.length)} candidates lie within {data.cap.toFixed(2)}. Raise the distance, or relax the chips.
                    {dismissedCount > 0 && !showDismissed && ` ${formatCount(dismissedCount)} dismissed ${dismissedCount === 1 ? "candidate is" : "candidates are"} hidden.`}
                  </p>
                </div>
              </div>
            )}
            {dataReady && !empty && !filteredAway && (
              <CandidateGrid
                scrollEl={gridEl}
                setScrollEl={setGridEl}
                rows={rows}
                visible={visible}
                density={density}
                columns={columns}
                cardSize={stretched}
                selected={scoped.selected}
                dismissed={scoped.dismissed}
                sort={sort}
                footerBound={sort === "matching" ? sliderValue : 0}
                focusIndex={focusIndex}
                reveal={reveal}
                bandAllSelected={bandAllSelected}
                onCardClick={onCardClick}
                onCardMove={onCardMove}
                onCardLeave={onCardLeave}
                onCardFocus={onCardFocus}
                onBandToggle={toggleBand}
              />
            )}
            {dataReady && loading && (
              <div className="pointer-events-none absolute inset-x-0 top-0 z-10" data-testid="anchor-notice">
                <div className="pointer-events-auto m-3 inline-block rounded border border-line bg-panel px-3 py-2 shadow">
                  <Busy label={`Finding candidates for ${nameOf(pending)}`} onCancel={onChangePerson} cancelTitle="Stop finding candidates and go back to choosing a person" />
                </div>
                {mismatch && (
                  <p className="mx-3 inline-block rounded border border-line bg-panel px-3 py-1 text-sm shadow">
                    Showing results for <strong>{nameOf(anchor)}</strong>, loading <strong>{nameOf(pending)}</strong>
                  </p>
                )}
              </div>
            )}
            {dataReady && error && (
              <div
                role="alert"
                className="absolute inset-x-3 top-3 z-10 flex items-center gap-3 rounded border border-bad-fg bg-bad-bg px-3 py-2 text-sm text-bad-fg"
                data-testid="candidates-error"
              >
                <span className="flex-1">
                  {mismatch ? (
                    <>
                      <strong>{nameOf(pending)}</strong> failed to load, showing <strong>{nameOf(anchor)}</strong>.{" "}
                    </>
                  ) : null}
                  {error}
                </span>
                <button type="button" onClick={retry} title="Find the candidates again" className="rounded bg-raised px-2.5 py-1 font-medium text-fg hover:bg-line focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none">
                  Retry
                </button>
              </div>
            )}
          </div>
        </div>
        {inspectorOpen ? (
          <InspectorPanel fraction={fraction} onFraction={setFraction}>
            {resultAnchor !== null && (
              <Inspector candidate={inspected} anchor={anchor} anchorId={resultAnchor} externalUrl={externalUrl} maxDistance={sliderValue} onOpenLightbox={focused === null ? undefined : () => setLightbox({ zoomed: true })} />
            )}
            {resultAnchor === null && (
              <p className="p-6 text-center text-sm text-muted" data-testid="inspector-empty">
                The inspector compares a candidate with the anchor once candidates are shown.
              </p>
            )}
          </InspectorPanel>
        ) : null}
      </div>

      {lightboxCandidate && resultAnchor !== null && (
        <Lightbox
          candidate={lightboxCandidate}
          position={focusIndex + 1}
          total={visible.length}
          zoomed={lightbox?.zoomed ?? true}
          selected={scoped.selected.has(lightboxCandidate.id)}
          dismissed={scoped.dismissed.has(lightboxCandidate.id)}
          anchorId={resultAnchor}
          onToggleZoom={() => setLightbox((previous) => (previous === null ? null : { zoomed: !previous.zoomed }))}
          onToggleSelect={() => focusCard(focusIndex, { toggle: true })}
          onStep={stepLightbox}
          onClose={closeLightbox}
        />
      )}
      {help && <ShortcutHelp onClose={() => setHelp(false)} />}
      {clearAsk !== null && (
        <Modal
          title="Clear all dismissals"
          onEscape={clearAsk.busy ? undefined : () => setClearAsk(null)}
          footer={
            <>
              <button type="button" title={clearAsk.busy ? "The dismissals are being cleared" : "Keep the dismissals"} disabled={clearAsk.busy} onClick={() => setClearAsk(null)} className={buttonClass}>
                Cancel
              </button>
              <button type="button" title={clearAsk.busy ? "The dismissals are being cleared" : "Clear every stored dismissal for this person"} disabled={clearAsk.busy} onClick={clearAll} className={primaryClass}>
                {clearAsk.busy ? "Clearing..." : "Clear all dismissals"}
              </button>
            </>
          }
        >
          <p>
            Clear every stored dismissal for <strong>{clearName}</strong>?
          </p>
          <p className="text-muted">
            The dismissed candidates show in the grid again, in this and every later session. A person dismissed from the other side shows again too.
            Stored dismissals that match no candidate in this result are cleared as well.
          </p>
        </Modal>
      )}
      {dialog !== null && (
        <MergeDialog
          confirm={dialog.kind === "confirm" ? confirmInfo : null}
          initialRun={dialog.kind === "run" ? dialog.run : (dialog.started ?? null)}
          onStarted={keepStarted}
          readOnly={dialog.kind === "run" && dialog.readOnly}
          lookup={dialog.kind === "confirm" ? confirmLookup : lookup}
          onClose={closeDialog}
          onNotReady={notReadyBeforeRun}
          onUndone={afterUndo}
        />
      )}
    </div>
  );
}

// With no anchor open a merge run that is still going reopens its progress view over the people browser.
// The people browser offers no merge, so a run of another kind attaches nothing there.
function AttachedRun({ onMerged, refresh, onFaceRun }: { onMerged: () => void; refresh: () => Promise<RefreshResult>; onFaceRun: (run: FaceMoveRun | FaceMoveUndoRun) => void }) {
  const [run, setRun] = useState<MergeRun | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    getJson<ActiveRun>("/api/merge/current", controller.signal).then(
      (found) => {
        if (found.kind === "merge") setRun(found);
        else if (isFaceRun(found) && found.state === "running") onFaceRun(found);
      },
      () => undefined,
    );
    return () => controller.abort();
  }, [onFaceRun]);
  if (run === null) return null;
  return (
    <MergeDialog
      confirm={null}
      initialRun={run}
      lookup={NO_LOOKUP}
      onClose={(finished) => {
        setRun(null);
        if (finished === null) return;
        onMerged();
        void refresh().then(() => clearJsonCache());
      }}
    />
  );
}

interface ReadyProps {
  status: Status | null;
  refresh: () => Promise<RefreshResult>;
  recheck: () => void;
  kept: RunEnd | null;
  onKeep: (kept: RunEnd | null) => void;
  keptFaces: FacesKept | null;
  onKeepFaces: (kept: FacesKept | null) => void;
  facesStore: FacesStore;
  runs: MoveRuns;
}

function Ready({ status, refresh, recheck, kept, onKeep, keptFaces, onKeepFaces, facesStore, runs }: ReadyProps) {
  const route = useRoute();
  const browser = usePeopleBrowser();
  const { anchor, mode, view, open, close } = route;
  // The person whose candidate view was opened, which stays mounted beside the faces view so it keeps its state.
  const [visited, setVisited] = useState<string | null>(null);
  const wanted = view === "candidates" ? anchor : anchor === null ? null : visited;
  if (wanted !== visited) setVisited(wanted);
  useEffect(() => {
    if (anchor !== null) return;
    onKeep(null);
    onKeepFaces(null);
  }, [anchor, onKeep, onKeepFaces]);
  // A live face move or undo that ended is followed by one read of the store, whatever is on screen.
  const [revision, setRevision] = useState(0);
  const [failure, setFailure] = useState<string | null>(null);
  const [noticeOpen, setNoticeOpen] = useState(false);
  const { ended, settle, record } = runs;
  const moved = ended.some((run) => run.mode === "live");
  // The hidden candidate view's result is then out of date, so it is dropped and searched for again when next opened.
  if (moved && view !== "candidates" && visited !== null) setVisited(null);
  const invalidate = browser.invalidate;
  useEffect(() => {
    if (ended.length === 0) return;
    ended.forEach(settle);
    if (!moved) return;
    invalidate();
    void refresh().then(({ status: store, error, lost }) => {
      if (store !== null && store.state !== "ready") return;
      clearJsonCache();
      invalidate();
      setFailure(error === null ? null : afterLead("The faces and candidates were not refreshed", error, lost));
      setRevision((previous) => previous + 1);
    });
  }, [ended, moved, settle, invalidate, refresh]);
  const onView = (next: WorkbenchView) => anchor !== null && open(anchor, mode, next);
  return (
    <div className="flex h-full min-h-0 flex-col">
      {failure !== null && (
        <p role="alert" data-testid="move-refresh-note" className="flex items-center gap-3 border-b border-line bg-bad-bg px-3 py-1.5 text-sm text-bad-fg">
          <span className="flex-1">{failure}</span>
          <button type="button" onClick={() => setFailure(null)} title="Hide this message" className="rounded bg-raised px-2.5 py-1 font-medium text-fg hover:bg-line focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none">
            Dismiss
          </button>
        </p>
      )}
      <MoveNotices runs={runs} status={status} shown={view === "faces" ? anchor : null} attached={anchor === null} onDialog={setNoticeOpen} />
      <div className="min-h-0 flex-1">
        {anchor === null ? (
          <>
            <PeopleBrowser session={browser} onOpen={(person, preset) => open(person.id, preset)} />
            <AttachedRun onMerged={browser.invalidate} refresh={refresh} onFaceRun={record} />
            <AttachedMove runs={runs} status={status} />
          </>
        ) : (
          <>
            {(view === "candidates" || visited === anchor) && (
              <AnchorView
                status={status}
                anchorId={anchor}
                mode={mode}
                active={view === "candidates"}
                blocked={noticeOpen}
                revision={revision}
                onFaceRun={record}
                onView={onView}
                onChangePerson={close}
                onMerged={browser.invalidate}
                refresh={refresh}
                recheck={recheck}
                kept={kept}
                onKeep={onKeep}
              />
            )}
            {view === "faces" && (
              <FacesView
                key={anchor}
                status={status}
                personId={anchor}
                blocked={noticeOpen}
                revision={revision}
                runs={runs}
                onView={onView}
                onChangePerson={close}
                onOpenPerson={(id) => open(id, mode, "faces")}
                recheck={recheck}
                kept={keptFaces}
                onKeep={onKeepFaces}
                store={facesStore}
              />
            )}
          </>
        )}
      </div>
    </div>
  );
}

export default function Workbench({ status }: { status: Status | null }) {
  const store = useStore();
  const [kept, setKept] = useState<RunEnd | null>(null);
  const [keptFaces, setKeptFaces] = useState<FacesKept | null>(null);
  const facesStore = useFacesStore();
  const runs = useMoveRuns();
  const ready = store.data?.state === "ready";
  useEffect(() => {
    if (ready) clearJsonCache();
  }, [ready]);
  if (!ready) {
    return (
      <StorePanel
        store={store.data}
        fetchError={store.error}
        refreshing={store.refreshing}
        cancelling={store.cancelling}
        onRetry={store.refresh}
        onCancelRefresh={store.cancelRefresh}
        fetchLost={store.errorLost}
        cancelError={store.cancelError}
        onCancelLoad={store.cancelLoad}
      />
    );
  }
  return <Ready status={status} refresh={store.refresh} recheck={store.recheck} kept={kept} onKeep={setKept} keptFaces={keptFaces} onKeepFaces={setKeptFaces} facesStore={facesStore} runs={runs} />;
}
