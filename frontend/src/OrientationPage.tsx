import { useVirtualizer } from "@tanstack/react-virtual";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type Dispatch, type MutableRefObject, type MouseEvent as ReactMouseEvent, type SetStateAction } from "react";
import { LayoutSwitch, useStoredLayout, type Layout } from "./answerParts";
import { getJson, isAbort, messageOf, postJson, readTurns } from "./api";
import ApplyBar from "./ApplyBar";
import BulkAccept, { BULK_SOURCE, skipNote } from "./BulkAccept";
import Busy from "./Busy";
import { GAP, PAD } from "./CandidateGrid";
import { field, Segmented } from "./controls";
import { filtersFromHash, writeFilters } from "./filterAddress";
import FiltersMenu, { FilterChips } from "./FiltersMenu";
import FindPhotos from "./FindPhotos";
import { CardSizeControl, useStoredDensity } from "./gridControls";
import { RefreshIcon } from "./icons";
import GridNote from "./GridNote";
import PageMessages, { type PageMessage } from "./PageMessages";
import { ScanRow } from "./ScanControls";
import { useScanRow } from "./scanPanel";
import type { Density } from "./CandidateGrid";
import { useLocationChange, useSize } from "./hooks";
import { cardRows, columnsFor, moveFocus, rowIndexOf, stretchedSize, toggled, withIds, withoutIds, type MoveKey } from "./logic";
import { activeRunName, plural, scanNote, searchNote } from "./merge";
import Modal, { buttonClass, primaryClass } from "./Modal";
import FixedList from "./FixedList";
import AutomaticScans from "./AutomaticScans";
import ClipScan from "./ClipScan";
import RotationScan from "./RotationScan";
import { RUNNING_REFRESH_MS, type ScanRefresh } from "./useScanPoll";
import { RunPanel, isOrientationRun, outcomeLabel, runningRun, spentTurns } from "./OrientationDialog";
import OneAtATime from "./OneAtATime";
import OtherRunNote from "./OtherRunNote";
import { readNow, useRunWatch } from "./runWatch";
import ShortcutHelp from "./ShortcutHelp";
import SuspectCard, {
  DEFAULT_SUSPECT_QUERY,
  SOURCES,
  STATUSES,
  SUSPECT_SIZES,
  SUSPECTS_PAGE,
  acceptedEntries,
  angleForKey,
  cardHeight,
  canTurn,
  heldTurn,
  heldTurnHint,
  shownPick,
  clearAccepted,
  listingUrl,
  photoLabel,
  pick,
  queryKey,
  statusLabel,
  statusTitle,
  toggleAccept,
  type BulkResult,
  type AcceptedEntry,
} from "./SuspectCard";
import { missingPages, pagesForRange } from "./people";
import { useAcceptedTurns, type AcceptedTurns } from "./useAcceptedTurns";
import type {
  DismissAnswer,
  OrientationRun,
  ScanResult,
  SearchResult,
  Status,
  StatusChange,
  Suspect,
  SuspectQuery,
  SuspectStatus,
  SuspectsPage,
  Turn,
  UnpairResult,
} from "./types";
import { answered, clearError, currentSeen, emptyWalk, failAnswer, listedIndex, noteDismissed, noteGone, noteQueued, noteRepicked, noteSending, ranShown, patchSeen, removeSeen, reopenSeen, suspectAt, visitListed, type RunResult, type Walk, failureNow, retryAnswer } from "./walk";

const AHEAD = 40;
// The room under the grid's last row for the apply bar, which a wrapped bar or a message can raise up to the second figure.
const APPLY_ROOM = 56;
const APPLY_ROOM_MOST = 220;
const NARROW = "(max-width: 639px)";

// Whether the screen is under Tailwind's sm width, where the Review row has to be shorter.
function useNarrow(): boolean {
  const [narrow, setNarrow] = useState(() => window.matchMedia?.(NARROW).matches === true);
  useEffect(() => {
    const query = window.matchMedia?.(NARROW);
    if (query === undefined) return;
    const follow = () => setNarrow(query.matches);
    query.addEventListener("change", follow);
    return () => query.removeEventListener("change", follow);
  }, []);
  return narrow;
}
export const SEARCH_PRESETS = ["a photo rotated sideways", "an upside-down photo"] as const;
// Immich's smart search answers at most this many results, and the route refuses a larger limit.
export const SEARCH_LIMIT_MAX = 1000;
export const SEARCH_LIMIT_DEFAULT = 100;

export type OrientationView = "suspects" | "fixed";

const NO_SELECTION: ReadonlySet<string> = new Set();

interface AcceptedNote {
  id: string;
  // Null where the note says the turn was removed.
  turn: 0 | Turn | null;
}

// The accepted turns on the selected cards, in the order they were accepted.
export const selectedEntries = (accepted: readonly AcceptedEntry[], selected: ReadonlySet<string>): AcceptedEntry[] => accepted.filter((entry) => selected.has(entry.suspect.asset_id));

// What was asked of a photo, which is what a success has to match to end its message.
export type Asked = "answer" | "restore" | "unpair";

// An answer that was not saved, and the status its photo showed when it was sent.
export interface Unsaved {
  text: string;
  from: SuspectStatus | null;
  asked: Asked;
  retrying?: boolean;
  // The status a listing last showed the photo with, which the message keeps saying under a filter that leaves it out.
  shows?: SuspectStatus;
  // The photos a bulk accept could not store, on its own message alone.
  ids?: readonly string[];
}

const NO_UNSAVED: ReadonlyMap<string, Unsaved> = new Map();
// The key of the message a bulk accept leaves, which is about no one photo.
const BULK = "bulk";
const UNANSWERED = "Its answer is removed, and it is unanswered again.";

// What a saved answer takes away: its photo's message, and its photo from the bulk accept's.
// A restore or an unpair takes only its own failure.
function withoutSaved(held: ReadonlyMap<string, Unsaved>, assetId: string, saved: Asked): ReadonlyMap<string, Unsaved> {
  const own = held.get(assetId);
  const bulk = saved === "answer" ? held.get(BULK) : undefined;
  const ends = own !== undefined && (saved === "answer" || own.asked === saved);
  if (!ends && bulk?.ids?.includes(assetId) !== true) return held;
  const next = new Map(held);
  if (ends) next.delete(assetId);
  if (bulk?.ids?.includes(assetId) === true) {
    const ids = bulk.ids.filter((id) => id !== assetId);
    if (ids.length > 0) next.set(BULK, { ...bulk, ids });
    else next.delete(BULK);
  }
  return next;
}

// A message says it is being tried again only while what it is about is what was sent.
function withRetrying(held: ReadonlyMap<string, Unsaved>, assetId: string, retrying: boolean, asked: Asked | null): ReadonlyMap<string, Unsaved> {
  const own = held.get(assetId);
  if (own === undefined || (own.retrying === true) === retrying || (retrying && own.asked !== asked)) return held;
  return new Map(held).set(assetId, { ...own, retrying });
}

// What the tab keeps across a visit to another tab lives in the app: its filters, its place in the grid, and its turns.
// A reload of the page drops all of it but the filters, which its address holds, and the accepted turns, which the server stores.
export interface OrientationSession {
  // Kept until each is saved or closed, so a later message never takes its place.
  unsaved: ReadonlyMap<string, Unsaved>;
  setUnsaved: Dispatch<SetStateAction<ReadonlyMap<string, Unsaved>>>;
  // Whether the user opened the Find photos panel or closed it, and null until a press.
  panel: boolean | null;
  setPanel: (open: boolean) => void;
  density: Density;
  setDensity: (density: Density) => void;
  note: string | null;
  // New with every note, the same words included.
  noteSaid: object | null;
  // A note saying a turn is accepted goes once that turn stops being accepted.
  setNote: (note: string | null, accepted?: AcceptedNote) => void;
  // Ends what a saved answer of this photo ends, on the page and in the walk.
  saved: (assetId: string, asked: Asked) => void;
  setRetrying: (assetId: string, retrying: boolean, asked?: Asked) => void;
  query: SuspectQuery;
  setQuery: (patch: Partial<SuspectQuery>) => void;
  // Takes the filters the address names, and writes those on back to it.
  followAddress: () => void;
  turns: AcceptedTurns;
  focusIndex: number;
  setFocusIndex: (index: number) => void;
  // The grid's scroll offset, so coming back finds the same place.
  scroll: MutableRefObject<number>;
  // The tab's apply or undo run, running or ended, until the user closes its results.
  run: OrientationRun | null;
  setRun: Dispatch<SetStateAction<OrientationRun | null>>;
  view: OrientationView;
  setView: (view: OrientationView) => void;
  // The bulk accept threshold the user typed, empty until then.
  threshold: string;
  setThreshold: (text: string) => void;
  // The cards selected for "Apply N selected", by asset, kept like the review so a visit to another tab does not lose them.
  selected: ReadonlySet<string>;
  setSelected: Dispatch<SetStateAction<ReadonlySet<string>>>;
  layout: Layout;
  setLayout: (layout: Layout) => void;
  walk: Walk;
  setWalk: Dispatch<SetStateAction<Walk>>;
}

export function useOrientationSession(): OrientationSession {
  const [query, setQueryState] = useState<SuspectQuery>(() => filtersFromHash(window.location.hash) ?? DEFAULT_SUSPECT_QUERY);
  const [focusIndex, setFocusIndex] = useState(0);
  const [run, setRun] = useState<OrientationRun | null>(null);
  const [view, setView] = useState<OrientationView>("suspects");
  const [threshold, setThreshold] = useState("");
  const [selected, setSelected] = useState<ReadonlySet<string>>(NO_SELECTION);
  const [unsaved, setUnsaved] = useState(NO_UNSAVED);
  const [panel, setPanel] = useState<boolean | null>(null);
  const [density, setDensity] = useStoredDensity("immichmerge.orientationCardSize");
  // A card leaves the selection with its dropped turn.
  const deselect = useCallback((ids: readonly string[]) => setSelected((previous) => (ids.some((id) => previous.has(id)) ? withoutIds(previous, ids) : previous)), []);
  const [walk, setWalk] = useState<Walk>(() => emptyWalk(queryKey(query)));
  const saved = useCallback((assetId: string, asked: Asked) => {
    setUnsaved((previous) => withoutSaved(previous, assetId, asked));
    setWalk((previous) => clearError(previous, assetId));
  }, []);
  const setRetrying = useCallback((assetId: string, retrying: boolean, asked: Asked | null = null) => {
    setUnsaved((previous) => withRetrying(previous, assetId, retrying, asked));
    setWalk((previous) => retryAnswer(previous, assetId, retrying));
  }, []);
  const onSaved = useCallback(
    (ids: readonly string[], stored: boolean) => {
      for (const id of ids) {
        if (stored) saved(id, "answer");
        else setRetrying(id, false);
      }
    },
    [saved, setRetrying],
  );
  const turns = useAcceptedTurns(deselect, onSaved);
  const scroll = useRef(0);
  const queryRef = useRef(query);
  const [layout, setLayout] = useStoredLayout("immichmerge.orientationLayout", "grid");
  const setQuery = useCallback((patch: Partial<SuspectQuery>) => {
    const next = { ...queryRef.current, ...patch };
    // Only a pending card is compared, so the switch and the status follow each other.
    if (patch.compared === true) next.status = "pending";
    else if (patch.status !== undefined && patch.status !== "pending") next.compared = false;
    // A click on the option already checked changes nothing, so the place in the grid is kept.
    if (queryKey(next) === queryKey(queryRef.current)) return;
    queryRef.current = next;
    // A different listing starts at its top.
    scroll.current = 0;
    setFocusIndex(0);
    setWalk(emptyWalk(queryKey(next)));
    setQueryState(next);
    writeFilters(next);
  }, []);
  const followAddress = useCallback(() => {
    const asked = filtersFromHash(window.location.hash);
    if (asked !== null) setQuery(asked);
    writeFilters(queryRef.current);
  }, [setQuery]);
  // What the page last said of an answer, held here so a failure is still told after another tab was visited.
  const [said, setSaid] = useState<{ text: string; accepted?: AcceptedNote } | null>(null);
  const setNote = useCallback((text: string | null, accepted?: AcceptedNote) => setSaid(text === null ? null : { text, accepted }), []);
  const claimed = said?.accepted === undefined ? undefined : turns.review.get(said.accepted.id);
  const untrue = said?.accepted !== undefined && (said.accepted.turn === null ? claimed?.accepted === true : !(claimed?.accepted === true && claimed.turn === said.accepted.turn));
  // A removal that failed leaves no note to come back once the turn leaves for another reason.
  if (untrue && said?.accepted?.turn === null) setSaid(null);
  const note = said === null || untrue ? null : said.text;
  return { unsaved, setUnsaved, saved, setRetrying, noteSaid: said, panel, setPanel, density, setDensity, note, setNote, query, setQuery, followAddress, turns, focusIndex, setFocusIndex, scroll, run, setRun, view, setView, threshold, setThreshold, selected, setSelected, layout, setLayout, walk, setWalk };
}

interface Listing {
  key: string;
  // The version of the last read that ended, answered or failed, and -1 before the first.
  version: number;
  // The version of the last read that succeeded with every page held from it.
  goodVersion: number;
  total: number | null;
  counts: SuspectsPage["counts"] | null;
  pages: Map<number, Suspect[]>;
  error: string | null;
}

const emptyListing = (key: string): Listing => ({ key, version: -1, goodVersion: -1, total: null, counts: null, pages: new Map(), error: null });

export interface SuspectListing {
  total: number | null;
  counts: SuspectsPage["counts"] | null;
  pages: ReadonlyMap<number, readonly Suspect[]>;
  error: string | null;
  // The version of the last read that ended, so a caller can wait for the read its change asked for.
  readVersion: number;
  goodVersion: number;
  ensure: (first: number, last: number, ahead?: number) => void;
  // Shows a status the server has already answered with, until the read after it lands.
  patch: (assetId: string, status: SuspectStatus, answer: DismissAnswer | null) => void;
}

// The queue for one filter, loaded page by page.
// A new `version` reads page 0 and the loaded pages near the view again, drops the rest,
// and keeps showing the old pages until all those answers arrive,
// so a dismiss or a source's answer never blanks the grid, and no card shows from two reads at once.
export function useSuspects(query: SuspectQuery, version: number): SuspectListing {
  const key = queryKey(query);
  const [state, setState] = useState<Listing>(() => emptyListing(""));
  const inflight = useRef(new Set<number>());
  // Set while the pages are read again, when a page read on its own would mix two reads.
  const rereading = useRef(false);
  // The pages the grid last asked for, so a read again covers the pages near the view rather than every page ever loaded.
  const asked = useRef<{ low: number; high: number } | null>(null);
  const abort = useRef<AbortController | null>(null);
  const latest = useRef({ key, version, query });
  const loaded = useRef<Listing>(state);
  useEffect(() => {
    latest.current = { key, version, query };
    loaded.current = state;
  });

  const isCurrent = (forKey: string, forVersion: number) => forKey === latest.current.key && forVersion === latest.current.version;
  const readPage = (page: number, forQuery: SuspectQuery, signal: AbortSignal) => getJson<SuspectsPage>(listingUrl(forQuery, page * SUSPECTS_PAGE, SUSPECTS_PAGE), signal);

  const fail = useCallback((error: unknown, forKey: string, forVersion: number) => {
    if (isAbort(error) || !isCurrent(forKey, forVersion)) return;
    setState((previous) => ({ ...(previous.key === forKey ? previous : emptyListing(forKey)), version: forVersion, error: messageOf(error) }));
  }, []);

  const fetchPage = useCallback(
    (page: number, forKey: string, forVersion: number, forQuery: SuspectQuery, signal: AbortSignal) => {
      inflight.current.add(page);
      readPage(page, forQuery, signal)
        .then(
          (data) =>
            setState((previous) => {
              // An answer for a filter or a version that is no longer current belongs to nothing.
              if (!isCurrent(forKey, forVersion)) return previous;
              const pages = new Map(previous.key === forKey ? previous.pages : []);
              pages.set(page, data.suspects);
              for (const held of [...pages.keys()]) if (held * SUSPECTS_PAGE >= Math.max(data.total, 1)) pages.delete(held);
              // A page added after a failed read leaves the others stale, so the failure stands.
              const stale = previous.key === forKey && previous.pages.size > 0 && previous.goodVersion < forVersion;
              return { key: forKey, version: forVersion, goodVersion: stale ? previous.goodVersion : forVersion, total: data.total, counts: data.counts, pages, error: stale ? previous.error : null };
            }),
          (error: unknown) => fail(error, forKey, forVersion),
        )
        .finally(() => inflight.current.delete(page));
    },
    [fail],
  );

  const readAll = useCallback(
    (held: number[], forKey: string, forVersion: number, forQuery: SuspectQuery, signal: AbortSignal) => {
      rereading.current = true;
      for (const page of held) inflight.current.add(page);
      Promise.all(held.map((page) => readPage(page, forQuery, signal).then((data) => [page, data] as const)))
        .then(
          (answers) =>
            setState((previous) => {
              if (!isCurrent(forKey, forVersion)) return previous;
              const first = answers[0][1];
              const pages = new Map<number, Suspect[]>();
              for (const [page, data] of answers) if (page * SUSPECTS_PAGE < Math.max(first.total, 1)) pages.set(page, data.suspects);
              return { key: forKey, version: forVersion, goodVersion: forVersion, total: first.total, counts: first.counts, pages, error: null };
            }),
          (error: unknown) => fail(error, forKey, forVersion),
        )
        .finally(() => {
          if (signal.aborted) return;
          rereading.current = false;
          for (const page of held) inflight.current.delete(page);
        });
    },
    [fail],
  );

  useEffect(() => {
    abort.current?.abort();
    const controller = new AbortController();
    abort.current = controller;
    inflight.current = new Set();
    rereading.current = false;
    const { key: forKey, version: forVersion, query: forQuery } = latest.current;
    if (loaded.current.key !== forKey) asked.current = null;
    const near = asked.current;
    const held =
      loaded.current.key === forKey ? [...loaded.current.pages.keys()].filter((page) => page > 0 && (near === null || (page >= near.low - 1 && page <= near.high + 1))) : [];
    // A read again goes through readAll even for page 0 alone, since it also drops the far pages it does not read.
    if (loaded.current.key !== forKey || loaded.current.pages.size === 0) fetchPage(0, forKey, forVersion, forQuery, controller.signal);
    else readAll([0, ...held.sort((a, b) => a - b)], forKey, forVersion, forQuery, controller.signal);
    return () => controller.abort();
  }, [key, version, fetchPage, readAll]);

  const current = state.key === key ? state : emptyListing(key);
  const { total, pages } = current;
  const ensure = useCallback(
    (first: number, last: number, ahead = 0) => {
      const controller = abort.current;
      if (total === null || controller === null || rereading.current) return;
      const { key: forKey, version: forVersion, query: forQuery } = latest.current;
      const wanted = pagesForRange(first, last, total, ahead, SUSPECTS_PAGE);
      if (wanted.length > 0) asked.current = { low: wanted[0], high: wanted[wanted.length - 1] };
      for (const page of missingPages(wanted, pages, inflight.current)) {
        fetchPage(page, forKey, forVersion, forQuery, controller.signal);
      }
    },
    [total, pages, fetchPage],
  );
  const patch = useCallback((assetId: string, status: SuspectStatus, answer: DismissAnswer | null) => {
    setState((previous) => {
      const pages = new Map([...previous.pages].map(([page, held]) => [page, held.map((suspect) => (suspect.asset_id === assetId ? { ...suspect, status, dismiss_answer: answer } : suspect))]));
      return { ...previous, pages };
    });
  }, []);
  return { total, counts: current.counts, pages, error: current.error, readVersion: current.version, goodVersion: current.goodVersion, ensure, patch };
}

type SourceName = "duplicates" | "search";
type Running = { source: SourceName; label: string; controller: AbortController } | null;

interface SourcesProps {
  // Called after a source answered, so the grid reads the queue again.
  onChanged: () => void;
}

export function OrientationSources({ onChanged }: SourcesProps) {
  const [running, setRunning] = useState<Running>(null);
  const [note, setNote] = useState<{ source: SourceName; text: string; failed: boolean } | null>(null);
  const [dialog, setDialog] = useState<"search" | null>(null);
  const [prompt, setPrompt] = useState<string>(SEARCH_PRESETS[0]);
  // The field's own text, so a cleared field stays empty and invalid rather than becoming 0.
  const [limitText, setLimitText] = useState(String(SEARCH_LIMIT_DEFAULT));
  const limit = Number(limitText);
  const [dialogError, setDialogError] = useState<string | null>(null);

  async function run<T>(source: SourceName, label: string, url: string, body: unknown, describe: (result: T) => string, inDialog: boolean): Promise<T | null> {
    const controller = new AbortController();
    setRunning({ source, label, controller });
    setNote(null);
    setDialogError(null);
    try {
      const result = await postJson<T>(url, body, controller.signal);
      setNote({ source, text: describe(result), failed: false });
      onChanged();
      return result;
    } catch (error) {
      const text = isAbort(error) ? `Stopped waiting. ${label} may still finish on the server, and Refresh then shows what it added.` : `${label} failed: ${messageOf(error)}`;
      if (inDialog && !isAbort(error)) setDialogError(text);
      else setNote({ source, text, failed: !isAbort(error) });
      return null;
    } finally {
      setRunning(null);
    }
  }

  const scan = () => void run<ScanResult>("duplicates", "The duplicate scan", "/api/orientation/scan", { source: "duplicates" }, scanNote, false);

  const search = async () => {
    const result = await run<SearchResult>("search", "The smart search", "/api/orientation/search", { prompt: prompt.trim(), limit }, searchNote, true);
    if (result !== null) setDialog(null);
  };

  const closeDialog = () => {
    running?.controller.abort();
    setDialog(null);
    setDialogError(null);
  };

  const openDialog = (which: "search") => {
    setDialog(which);
    setDialogError(null);
  };

  const busy = running !== null;
  const limitValid = limitText.trim() !== "" && Number.isInteger(limit) && limit >= 1 && limit <= SEARCH_LIMIT_MAX;
  const summary = (source: SourceName, name: string) => ({
    running: running?.source === source,
    run: null,
    name,
    detail: "running",
    progress: null,
    failures: note?.source === source && note.failed ? [note.text] : [],
    notes: [],
  });
  useScanRow("duplicates", summary("duplicates", "Duplicate scan"));
  useScanRow("search", summary("search", "Smart search"));
  const feedback = (source: SourceName) => (
    <>
      {running?.source === source && dialog === null && <Busy label={`${running.label} is running`} onCancel={() => running.controller.abort()} cancelTitle="Stop waiting for it. It may still finish on the server." />}
      {note?.source === source && running === null && (
        <p role="status" data-testid="source-note" className={`text-sm ${note.failed ? "text-bad-fg" : "text-muted"}`}>
          {note.text}
        </p>
      )}
    </>
  );

  return (
    <>
      <ScanRow
        testId="duplicates-source"
        label="Duplicates"
        about="Finds copies in Immich's duplicate groups that are turned differently."
        running={running?.source === "duplicates"}
        button={
          <button
            type="button"
            className={buttonClass}
            disabled={busy}
            title={busy ? "A source is running" : "Look through Immich's duplicate photos for ones turned differently, and add them to the suspects. It changes nothing in Immich, so dry run does not apply."}
            onClick={scan}
          >
            Scan duplicates
          </button>
        }
      >
        {feedback("duplicates")}
      </ScanRow>
      <ScanRow
        testId="search-source"
        label="Smart search"
        about="Finds the photos Immich's smart search ranks first for a prompt."
        running={running?.source === "search"}
        button={
          <button
            type="button"
            className={buttonClass}
            disabled={busy}
            title={busy ? "A source is running" : "Open a dialog to queue the photos Immich's smart search ranks first for a prompt. It changes nothing in Immich, so dry run does not apply."}
            onClick={() => openDialog("search")}
          >
            Smart search
          </button>
        }
      >
        {feedback("search")}
      </ScanRow>

      {dialog === "search" && (
        <Modal
          title="Smart search"
          onEscape={closeDialog}
          footer={
            <>
              <button
                type="button"
                className={buttonClass}
                title={busy ? "Close this dialog and stop waiting. The search may still finish on the server and add suspects (Esc)" : "Close this dialog without searching (Esc)"}
                onClick={closeDialog}
              >
                Cancel
              </button>
              <button
                type="button"
                className={primaryClass}
                disabled={busy || prompt.trim() === "" || !limitValid}
                title={
                  busy
                    ? "A source is running"
                    : prompt.trim() === ""
                      ? "Write a prompt first"
                      : !limitValid
                        ? `Set a result limit from 1 to ${SEARCH_LIMIT_MAX}`
                        : "Ask Immich's smart search for this prompt and add the photos it ranks first to the suspects. It changes nothing in Immich, so dry run does not apply."
                }
                onClick={() => void search()}
              >
                Search
              </button>
            </>
          }
        >
          <p className="text-muted">
            Queues the photos Immich's smart search ranks first for a prompt. A result proposes no turn, so you pick one on each card. This source is weak and noisy, but it needs
            nothing beyond the API.
          </p>
          <div className="flex flex-wrap gap-2" role="group" aria-label="Presets">
            {SEARCH_PRESETS.map((preset) => (
              <button
                key={preset}
                type="button"
                aria-pressed={prompt === preset}
                title="Fill the prompt with this text. Nothing is searched until you press Search."
                className={`${buttonClass} ${prompt === preset ? "ring-2 ring-accent" : ""}`}
                onClick={() => setPrompt(preset)}
              >
                {preset}
              </button>
            ))}
          </div>
          <label className="flex flex-col gap-1">
            <span className="text-muted">Prompt</span>
            <input type="text" value={prompt} maxLength={1000} title="The text Immich's smart search ranks the photos by" onChange={(event) => setPrompt(event.target.value)} className={`${field} w-full`} />
          </label>
          <label className="flex items-center gap-2">
            <span className="text-muted">Result limit</span>
            <input
              type="number"
              min={1}
              max={SEARCH_LIMIT_MAX}
              value={limitText}
              title="How many of the top-ranked photos to add"
              aria-describedby="search-limit-range"
              onChange={(event) => setLimitText(event.target.value)}
              className={`${field} w-24 tabular-nums`}
            />
            <span id="search-limit-range" className="text-xs text-muted">
              1 to {SEARCH_LIMIT_MAX}
            </span>
          </label>
          {running !== null && <Busy label={`${running.label} is running`} onCancel={() => running.controller.abort()} cancelTitle="Stop waiting for the search. It may still finish on the server." />}
          {dialogError !== null && (
            <p role="alert" className="text-bad-fg">
              {dialogError}
            </p>
          )}
        </Modal>
      )}
    </>
  );
}

interface Props {
  session: OrientationSession;
  externalUrl: string | null;
  status: Status | null;
  // Opens the apply confirmation with the accepted turns, in the order they were accepted.
  // `compact` is one card's own apply, which shows the photo before and after rather than a contact sheet.
  onApply: (accepted: AcceptedEntry[], compact?: boolean) => void;
  // Opens the undo confirmation for a fixed suspect.
  onUndo: (suspect: Suspect) => void;
  // Whether either confirmation is open. The run it starts can be seen before its start is answered.
  confirming: boolean;
}

// Whether at least half of the card is in the grid's window. A grid with no size, as a test's has, shows all of it.
function inSight(card: HTMLElement, grid: HTMLElement): boolean {
  const window = grid.getBoundingClientRect();
  const box = card.getBoundingClientRect();
  return window.height === 0 || Math.min(box.bottom, window.bottom) - Math.max(box.top, window.top) >= box.height / 2;
}

// Up to three photos by name, with a count of the rest.
const namesOf = (ids: readonly string[]): string => `${ids.slice(0, 3).map((id) => photoLabel({ asset_id: id })).join(", ")}${ids.length > 3 ? ` and ${ids.length - 3} more` : ""}`;

// The suspect as the queue holds it under a status, or null where it is not listed so or cannot be read.
async function storedSuspect(suspect: Suspect, status: "pending" | "dismissed"): Promise<Suspect | null> {
  const query: SuspectQuery = { source: suspect.source, status, faces: "any" };
  try {
    for (let offset = 0; ; offset += SUSPECTS_PAGE) {
      const page = await getJson<SuspectsPage>(listingUrl(query, offset, SUSPECTS_PAGE));
      const found = page.suspects.find((item) => item.asset_id === suspect.asset_id);
      if (found !== undefined) return found;
      if (offset + SUSPECTS_PAGE >= page.total) return null;
    }
  } catch {
    return null;
  }
}

// The largest page the listing route answers.
const LOOKUP_PAGE = 500;

// Which of these photos the queue lists as pending under the query, from as many pages as it takes to find them.
async function pendingAmong(assetIds: readonly string[], query: SuspectQuery, signal: AbortSignal): Promise<Suspect[]> {
  const wanted = new Set(assetIds);
  const found: Suspect[] = [];
  for (let offset = 0; wanted.size > 0; offset += LOOKUP_PAGE) {
    const page = await getJson<SuspectsPage>(listingUrl({ ...query, status: "pending" }, offset, LOOKUP_PAGE), signal);
    for (const suspect of page.suspects) if (wanted.delete(suspect.asset_id)) found.push(suspect);
    if (offset + LOOKUP_PAGE >= page.total) break;
  }
  return found;
}

const NONE_FOUND: { version: number; ids: ReadonlySet<string> } = { version: -1, ids: new Set() };

export default function OrientationPage({ session, externalUrl, status, onApply, onUndo, confirming }: Props) {
  const { unsaved, setUnsaved, saved, setRetrying, panel, setPanel, density, setDensity, note, noteSaid, setNote, query, setQuery, followAddress, turns, focusIndex: wantedFocus, setFocusIndex, scroll, run, setRun, view, setView, threshold, setThreshold, selected, setSelected, layout, setLayout, walk, setWalk } = session;
  const single = layout === "single";
  const narrow = useNarrow();
  const filterKey = queryKey(query);
  const { review, current: currentReview, edit, match, forget, storeBulk, read: readStored, settled, send: sendTurnWrite, keep: keepTurn, failed, bulkFailed, retrying, dismissFailed, dropped, closeDropped } = turns;
  const runActive = runningRun(run);
  // The run the panel follows is this page's own, whichever tab started it, and any other holds the actions off too.
  const { run: activeRun, error: slotError } = useRunWatch();
  const otherRun = runActive ? null : activeRun;
  const otherTurnRun = otherRun !== null && isOrientationRun(otherRun) ? otherRun : null;
  const [version, setVersion] = useState(0);
  // The read the one-at-a-time view waits for after a run, counted like `version` and dropped with it.
  const [hold, setHold] = useState(0);
  const refreshedAt = useRef(0);
  useEffect(() => {
    refreshedAt.current = Date.now();
  }, []);
  const refresh = useCallback(() => {
    refreshedAt.current = Date.now();
    setVersion((previous) => previous + 1);
  }, []);
  const refreshForScan = useCallback(
    (kind: ScanRefresh) => {
      if (kind === "running" && Date.now() - refreshedAt.current < RUNNING_REFRESH_MS) return;
      refresh();
    },
    [refresh],
  );
  const listing = useSuspects(query, version);
  const { total, counts, pages, ensure, patch, readVersion } = listing;
  const [scrollEl, setScrollEl] = useState<HTMLDivElement | null>(null);
  const [help, setHelp] = useState(false);
  const [bulk, setBulk] = useState(false);
  // The panel chooses once, on arrival: open while no photo waits under any filter.
  // After that only a press changes it, so a read never moves what lies under it.
  const [arrived, setArrived] = useState<boolean | null>(null);
  if (counts !== null && arrived === null) setArrived(counts.status.pending === 0);
  const panelOpen = panel ?? arrived === true;
  // The Pipeline page's link asks for the panel, which counts as a press. It is read before the address is rewritten.
  useLayoutEffect(() => {
    if (/[?&]find\b/.test(window.location.hash)) setPanel(true);
  }, [setPanel]);
  useLayoutEffect(followAddress, [followAddress]);
  useLocationChange(followAddress);
  const [busyIds, setBusyIds] = useState<ReadonlySet<string>>(new Set());
  // Read by the handlers, so a key pressed again before the answer is refused rather than sent twice.
  const busyRef = useRef(busyIds);
  const pendingFocus = useRef<number | null>(null);
  // The cards whose dismiss or restore was answered while they held the focus, by asset, each with its index then,
  // since several can wait for one read.
  // `last` is the latest of them, the one the focus was on.
  // `until` is the version of the read that answers which of them left.
  const refocusAt = useRef<{ cards: Map<string, number>; last: string; until: number } | null>(null);
  // A card stays busy after its dismiss or restore is answered, until the read that shows the new status lands.
  const holds = useRef(new Map<string, number>());
  const versionRef = useRef(version);
  const restored = useRef(false);
  useLayoutEffect(() => {
    busyRef.current = busyIds;
    versionRef.current = version;
  });

  // A fresh read drops the picks of suspects that no longer show pending or whose edits changed.
  useEffect(() => match([...pages.values()].flat()), [pages, match]);

  // Every read of the queue reads the stored turns too, which another browser may have changed.
  useEffect(() => void readStored(), [version, readStored]);

  // A run started before this visit, or before a reload, is followed here too.
  const runRef = useRef(run);
  useEffect(() => {
    runRef.current = run;
  });
  useEffect(() => {
    if (runRef.current !== null) return;
    let here = true;
    readNow().then(
      (found) => {
        if (here && found !== null && isOrientationRun(found)) setRun((previous) => previous ?? found);
      },
      // The read failed, so there is nothing to follow.
      () => undefined,
    );
    return () => {
      here = false;
    };
  }, [setRun]);

  // An apply or undo run that was only named here changed the queue too, once it has ended.
  const namedTurnRun = useRef<string | null>(null);
  useEffect(() => {
    const before = namedTurnRun.current;
    namedTurnRun.current = otherTurnRun?.run_id ?? null;
    if (before !== null && before !== activeRun?.run_id) refresh();
  }, [activeRun, otherTurnRun, refresh]);

  // A run that ends changed the queue, so the grid reads it again.
  // A live apply's spent turns leave the review then, since a read under a status filter may never show those photos again.
  const pendingRef = useRef(query.status === "pending");
  useLayoutEffect(() => {
    pendingRef.current = query.status === "pending";
  });
  const runState = run === null ? null : `${run.run_id}:${run.state}`;
  const seenRunState = useRef(runState);
  useEffect(() => {
    const before = seenRunState.current;
    seenRunState.current = runState;
    if (runState === null || runState === before || !runState.endsWith(":done")) return;
    const ended = runRef.current;
    if (ended !== null) {
      const spent = spentTurns(ended);
      if (spent.length > 0) forget(spent);
      // The one-at-a-time view holds photos the filter may never list again, so it drops those the run changed.
      const changed = ended.kind === "undo" && ended.mode === "live" ? ended.items.map((item) => item.asset_id) : spent;
      if (changed.length > 0) {
        setHold(versionRef.current + 1);
        const mode = pendingRef.current ? "open" : "any";
        const after = (assetId: string): RunResult => {
          const item = ended.items.find((found) => found.asset_id === assetId);
          if (item?.outcome !== "verified") {
            const what = item === undefined ? "The run that just ended included this photo" : `The run that just ended, for this photo: ${outcomeLabel(item, ended.kind)}`;
            return { patch: { undo: null }, turn: 0, text: what };
          }
          return ended.kind === "apply"
            ? { patch: { status: "fixed", undo: null }, turn: item.turn ?? 0, text: "The run that just ended fixed this photo" }
            : { patch: { status: "pending", undo: null }, turn: 0, text: "The run that just ended undid this photo's fix" };
        };
        setWalk((previous) => removeSeen(previous, changed, mode, after));
      }
    }
    refresh();
  }, [runState, refresh, forget, setWalk]);

  const { width } = useSize(scrollEl);
  const columns = width > 0 ? columnsFor(width - PAD * 2, SUSPECT_SIZES[density], GAP) : 4;
  const cardWidth = stretchedSize(width - PAD * 2, SUSPECT_SIZES[density], GAP, columns);
  const count = total ?? 0;
  const rows = useMemo(() => cardRows(count, columns), [count, columns]);
  const focusIndex = Math.min(wantedFocus, Math.max(0, count - 1));
  const focusRow = rowIndexOf(rows, focusIndex);

  // A button that leaves with what it acted on hands the focus to the card or the view, whose keys then work.
  // Where the card is out of sight the grid takes it instead, and nothing scrolls either way.
  const quietFocus = useRef(false);
  const focusPage = useCallback(() => {
    if (scrollEl === null) {
      document.querySelector<HTMLElement>('[data-testid="single-view"]')?.focus({ preventScroll: true });
      return;
    }
    const card = scrollEl.querySelector<HTMLElement>(`[data-index="${focusIndex}"]`);
    quietFocus.current = true;
    (card !== null && inSight(card, scrollEl) ? card : scrollEl).focus({ preventScroll: true });
    quietFocus.current = false;
  }, [scrollEl, focusIndex]);
  // A press in the grid's own gaps focuses it too, which moves nothing.
  const pressing = useRef(false);

  // Starting or attaching a run disables the button that opened its confirmation, and closing a run's panel removes the
  // button that closed it, so either way the focus lands on the page. A run started elsewhere can disable the button
  // too, before its confirmation is closed. The grid's focused card takes the focus instead, so the keys keep working.
  const runId = run?.run_id ?? null;
  const seenRunId = useRef(runId);
  const wasConfirming = useRef(confirming);
  useEffect(() => {
    const closed = wasConfirming.current && !confirming;
    wasConfirming.current = confirming;
    if (runId === seenRunId.current && !closed) return;
    seenRunId.current = runId;
    if (document.activeElement !== document.body) return;
    focusPage();
  }, [runId, confirming, focusPage]);

  // A closed dialog hands the focus back to its button, where Enter would open it again rather than answer.
  useEffect(() => {
    if (!single) return;
    const modal = () => document.querySelector('[aria-modal="true"]') !== null;
    let open = modal();
    const watch = new MutationObserver(() => {
      const now = modal();
      if (open && !now) {
        setTimeout(() => {
          if (!modal()) document.querySelector<HTMLElement>('[data-testid="single-view"]')?.focus({ preventScroll: true });
        });
      }
      open = now;
    });
    watch.observe(document.body, { childList: true, subtree: true });
    return () => watch.disconnect();
  }, [single]);

  // The stack over the grid's bottom edge holds the messages and the apply bar, so no card moves when it comes or goes.
  // The grid keeps room under its last row for the tallest it has been, since a shorter scroll range would move them.
  // So the last card's buttons can always be scrolled clear of it.
  const [stack, setStack] = useState<HTMLDivElement | null>(null);
  const stackHeight = useSize(stack).height === 0 ? 0 : (stack?.offsetHeight ?? 0);
  const [room, setRoom] = useState(APPLY_ROOM);
  if (stackHeight > room) setRoom(stackHeight);
  // eslint-disable-next-line react-hooks/incompatible-library
  const virtualizer = useVirtualizer({
    count: rows.length,
    getScrollElement: () => scrollEl,
    estimateSize: () => cardHeight(cardWidth) + GAP,
    overscan: 2,
    paddingStart: PAD,
    paddingEnd: PAD + room,
    // A card the keys move to comes to rest above the bar.
    scrollPaddingEnd: Math.min(stackHeight, APPLY_ROOM_MOST),
  });
  useLayoutEffect(() => {
    virtualizer.measure();
  }, [virtualizer, cardWidth]);
  const sized = useRef(density);
  useLayoutEffect(() => {
    if (sized.current === density || scrollEl === null) return;
    // A frame later, since the grid has its new height only then, and a scroll stops at the old one.
    const frame = requestAnimationFrame(() => {
      sized.current = density;
      virtualizer.scrollToIndex(Math.max(0, focusRow), { align: "center" });
    });
    return () => cancelAnimationFrame(frame);
  }, [density, scrollEl, focusRow, virtualizer]);

  useEffect(() => {
    if (view === "fixed" || single) restored.current = false;
  }, [view, single]);

  useLayoutEffect(() => {
    if (restored.current || scrollEl === null || total === null) return;
    restored.current = true;
    scrollEl.scrollTop = scroll.current;
  }, [scrollEl, total, scroll]);

  const reveal = useRef<number | null>(null);
  useLayoutEffect(() => {
    if (reveal.current === null || scrollEl === null || total === null || width <= 0) return;
    pendingFocus.current = reveal.current;
    virtualizer.scrollToIndex(Math.max(0, rowIndexOf(rows, reveal.current)), { align: "auto" });
    reveal.current = null;
  }, [scrollEl, total, width, rows, virtualizer]);

  const items = virtualizer.getVirtualItems();
  const firstShown = items.length > 0 && rows[items[0].index] ? rows[items[0].index].first : 0;
  const lastShown = items.length > 0 && rows[items[items.length - 1].index] ? rows[items[items.length - 1].index].last : 0;
  useEffect(() => {
    if (items.length > 0) ensure(firstShown, lastShown, AHEAD);
  }, [ensure, firstShown, lastShown, items.length]);

  // A card that a filter no longer lists leaves the grid with the focus, which goes to the card now in its place.
  // It is decided once the read the dismiss or restore started lands, by whether that read still lists the card.
  useEffect(() => {
    const target = refocusAt.current;
    if (target === null || scrollEl === null) return;
    const active = document.activeElement;
    const lost = active === null || active === document.body;
    if (readVersion < target.until) {
      // The focus moved to another control meanwhile, which keeps it.
      if (!lost && !scrollEl.contains(active)) refocusAt.current = null;
      return;
    }
    refocusAt.current = null;
    const listed = new Set([...pages.values()].flatMap((held) => held.map((suspect) => suspect.asset_id)));
    // The place to fill is the last card's, moved up by each card before it that left too.
    const at = target.cards.get(target.last);
    if (!lost || at === undefined || listed.has(target.last) || count === 0) return;
    const before = [...target.cards].filter(([id, index]) => id !== target.last && index < at && !listed.has(id)).length;
    // Only a card already drawn takes the focus, so no request is left pending to take it later from another control.
    const next = Math.min(at - before, count - 1);
    if (scrollEl.querySelector(`[data-index="${next}"]`)) pendingFocus.current = next;
  });

  const release = useCallback((id: string) => {
    const next = new Set(busyRef.current);
    next.delete(id);
    busyRef.current = next;
    setBusyIds((previous) => {
      const left = new Set(previous);
      left.delete(id);
      return left;
    });
  }, []);

  useEffect(() => {
    for (const [id, until] of [...holds.current]) {
      if (readVersion < until) continue;
      holds.current.delete(id);
      release(id);
    }
  }, [readVersion, release]);

  // Runs after every render because the card to focus may only exist once its page has loaded.
  useEffect(() => {
    if (pendingFocus.current === null) return;
    const element = scrollEl?.querySelector<HTMLElement>(`[data-index="${pendingFocus.current}"]`);
    if (element) {
      element.focus({ preventScroll: true });
      pendingFocus.current = null;
    }
  });

  useLayoutEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      if (help) {
        if (event.key === "Escape" || event.key === "?") {
          event.preventDefault();
          setHelp(false);
        }
        return;
      }
      const target = event.target instanceof HTMLElement ? event.target : document.body;
      if (target.closest("input, textarea, select, [contenteditable=true]")) return;
      if (document.querySelector('[aria-modal="true"]')) return;
      if (event.key === "?" && view === "suspects") {
        event.preventDefault();
        setHelp(true);
      } else if (event.key === "Escape" && view === "suspects" && !single && selectedRef.current.size > 0) {
        // A dialog or the help closes first, since each takes its own Esc before this listener sees it.
        event.preventDefault();
        range.current = null;
        selectedRef.current = NO_SELECTION;
        setSelected(NO_SELECTION);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [help, view, single, setSelected]);

  // A note about one photo names it, since the view may have gone on by the time it lands.
  const say = useCallback((suspect: Pick<Suspect, "asset_id">, text: string, accepted?: AcceptedNote) => setNote(`${photoLabel(suspect)}: ${text}`, accepted), [setNote]);
  const sayFailed = useCallback(
    (id: string, text: string, from: SuspectStatus, asked: Asked) => setUnsaved((previous) => new Map(previous).set(id, { text, from, asked })),
    [setUnsaved],
  );
  const closeUnsaved = useCallback(
    (id: string) => {
      setUnsaved((previous) => new Map([...previous].filter(([other]) => other !== id)));
      setWalk((previous) => clearError(previous, id));
    },
    [setUnsaved, setWalk],
  );

  // A read that lands after a failure says what its photo shows now, and takes no message away.
  useEffect(() => {
    const listedNow = [...pages.values()].flat();
    setUnsaved((previous) => {
      const moved = listedNow.filter((item) => previous.has(item.asset_id) && previous.get(item.asset_id)!.shows !== item.status);
      if (moved.length === 0) return previous;
      const next = new Map(previous);
      for (const item of moved) next.set(item.asset_id, { ...next.get(item.asset_id)!, shows: item.status });
      return next;
    });
  }, [pages, setUnsaved]);

  // A card whose dismiss, restore, or unpair is still settling takes no turn, accept, or dismiss key, and the note says why.
  const refusedWhileBusy = useCallback((suspect: Suspect) => {
    if (!busyRef.current.has(suspect.asset_id)) return false;
    say(suspect, "Wait until the dismiss, restore, correction, or unpair is answered and the queue is read again.");
    return true;
  }, [say]);

  const onPick = useCallback(
    (suspect: Suspect, angle: 0 | Turn) => {
      if (refusedWhileBusy(suspect)) return;
      if (!canTurn(suspect)) {
        const shown = statusLabel(suspect.status).toLowerCase();
        if (angle !== 0) say(suspect, `A suspect showing ${shown} cannot be turned.`);
        else say(suspect, `A suspect showing ${shown} cannot be picked.${suspect.status === "dismissed" ? " Enter restores it." : ""}`);
        return;
      }
      setNote(null);
      edit([suspect.asset_id], (previous) => pick(previous, suspect, angle));
      // Not through onWalk, which is made below this.
      setWalk((previous) => noteRepicked(previous, suspect.asset_id));
    },
    [edit, refusedWhileBusy, say, setNote, setWalk],
  );

  const keyRef = useRef(filterKey);
  useLayoutEffect(() => {
    keyRef.current = filterKey;
  });
  // An answer that lands under another filter than it was sent under says nothing about that one's walk.
  // The walk's own key tells, since this page may be gone by then.
  const onWalk = useCallback((change: (previous: Walk) => Walk, sentUnder?: string) => setWalk((previous) => (sentUnder === undefined || previous.key === sentUnder ? change(previous) : previous)), [setWalk]);

  // The one-at-a-time view corrects a dismissed photo in place, where a card restores it first.
  const nextStep = single ? "Pick a picture to change the answer." : "Enter or D restores it first.";

  // Sends one card's dismiss, restore, correction, or unpair. The card stays busy until the read that shows the answer lands, and
  // a focused card the answer takes out of the grid hands the focus to the card that takes its place.
  const sendForCard = useCallback(
    <T,>(
      id: string,
      statusFrom: SuspectStatus,
      url: string,
      action: "Dismiss" | "Restore" | "Correction" | "Unpair",
      onAnswer: (result: T) => void | Promise<void>,
      extra?: { answer: DismissAnswer },
      own?: { body: object; failed: (error: unknown) => Promise<void> },
    ) => {
      busyRef.current = new Set(busyRef.current).add(id);
      setBusyIds((previous) => new Set(previous).add(id));
      setNote(null);
      const sentUnder = keyRef.current;
      const from = statusFrom;
      const asked: Asked = action === "Restore" ? "restore" : action === "Unpair" ? "unpair" : "answer";
      // A retry's message stays where it is, and says so.
      setRetrying(id, true, asked);
      // The card's own accept may still be on its way, and reaches the server first.
      // A correction counts for the leave prompt from the press on, since leaving would lose it.
      const sent = own === undefined ? settled().then(() => postJson<T>(url, { asset_ids: [id], ...extra })) : sendTurnWrite([id], () => postJson<T>(url, own.body));
      sent
        .then(
          async (result) => {
            await onAnswer(result);
            // The read that refresh() below starts, the first one to show the answered status.
            const until = versionRef.current + 1;
            // The card is found by its asset, since a read that landed while the request was out can have moved it.
            const drawn = scrollEl?.querySelector<HTMLElement>(`[data-asset-id="${id}"]`);
            if (drawn?.contains(document.activeElement)) {
              // A second request answered before the first one's read lands joins it, and the later read decides both.
              const cards = new Map(refocusAt.current?.cards ?? []);
              cards.set(id, Number(drawn.dataset.index));
              refocusAt.current = { cards, last: id, until };
            }
            holds.current.set(id, until);
            refresh();
          },
          (error: unknown) => {
            if (own !== undefined) return own.failed(error);
            const text = `${action === "Restore" && single ? "Remove answer" : action} failed: ${messageOf(error)}`;
            sayFailed(id, text, from, asked);
            onWalk((previous) => failAnswer(previous, id, { text, from, save: false }), sentUnder);
          },
        )
        .finally(() => {
          setRetrying(id, false);
          onWalk((previous) => noteSending(previous, id, false), sentUnder);
          if (!holds.current.has(id)) release(id);
        });
    },
    [single, refresh, release, scrollEl, settled, sendTurnWrite, onWalk, sayFailed, setNote, setRetrying],
  );

  // What the server said to a dismiss or a restore of one photo.
  const takeStatus = useCallback(
    (suspect: Suspect, restoring: boolean, answer: DismissAnswer, result: StatusChange, sentUnder: string) => {
      const id = suspect.asset_id;
      const asked: Asked = restoring ? "restore" : "answer";
      const taken = () => {
        patch(id, restoring ? "pending" : "dismissed", restoring ? null : answer);
        const at = Date.now();
        onWalk((previous) => {
          const patched = noteDismissed(patchSeen(previous, id, { status: restoring ? "pending" : "dismissed", dismiss_answer: restoring ? null : answer }), id, !restoring);
          return answered(patched, id, at);
        }, sentUnder);
        forget([id]);
        saved(id, asked);
        if (restoring) say(suspect, single ? UNANSWERED : "Restored to pending.");
        else say(suspect, single ? "Dismissed. Previous goes back to it." : "Dismissed. The dismissed filter can restore it.");
      };
      const notTaken = (text: string, change: Partial<Suspect>) => {
        const from = change.status ?? suspect.status;
        sayFailed(id, text, from, asked);
        onWalk((previous) => failAnswer(patchSeen(previous, id, change), id, { text, from, save: false }), sentUnder);
      };
      if (result.changed.includes(id)) return taken();
      const shown = result.skipped.find((item) => item.asset_id === id)?.status ?? null;
      // A photo dismissed already may hold another answer, so only the same one, read back, counts as stored.
      if (!restoring && shown === "dismissed") {
        return storedSuspect(suspect, "dismissed").then((stored) => {
          const held = stored?.dismiss_answer ?? null;
          if (held === answer) return taken();
          const as = held === "upright" ? " as already upright" : held === "unclear" ? " as Can't tell" : "";
          notTaken(`Not changed: it was already dismissed${as}. ${nextStep}`, { status: "dismissed", dismiss_answer: held });
        });
      }
      const text =
        shown === null
          ? "Not changed: the photo is no longer in the queue."
          : shown === suspect.status
            ? "Not changed: the photo or its pair partner changed while the request was out. Try again once the queue is read again."
            : `Not changed: it shows ${statusLabel(shown).toLowerCase()} now.`;
      // A restore of a photo that shows pending already needs no answer.
      if (restoring && shown === "pending") {
        saved(id, asked);
        say(suspect, text);
        onWalk((previous) => patchSeen(previous, id, { status: shown }), sentUnder);
        return;
      }
      notTaken(text, shown === null ? {} : { status: shown });
    },
    [forget, patch, onWalk, say, sayFailed, saved, nextStep, single],
  );

  // Dismisses a pending card with what the user says of the photo, or restores a dismissed one.
  const onDismiss = useCallback(
    (suspect: Suspect, answer: DismissAnswer = "upright") => {
      if (refusedWhileBusy(suspect)) return false;
      const restoring = suspect.status === "dismissed";
      if (!restoring && suspect.status !== "pending") {
        say(suspect, `A suspect showing ${statusLabel(suspect.status).toLowerCase()} cannot be dismissed.`);
        return false;
      }
      const id = suspect.asset_id;
      const sentUnder = keyRef.current;
      if (!restoring) onWalk((previous) => noteSending(previous, id, true), sentUnder);
      sendForCard<StatusChange>(
        id,
        suspect.status,
        `/api/orientation/${restoring ? "restore" : "dismiss"}`,
        restoring ? "Restore" : "Dismiss",
        (result) => takeStatus(suspect, restoring, answer, result, sentUnder),
        !restoring && answer === "unclear" ? { answer } : undefined,
      );
      // A restore leaves the photo to be answered.
      return !restoring;
    },
    [refusedWhileBusy, sendForCard, onWalk, say, takeStatus],
  );

  // Replaces the answer of a dismissed photo, with a picture of it or "unclear".
  const onCorrect = useCallback(
    (suspect: Suspect, next: 0 | Turn | "unclear") => {
      if (refusedWhileBusy(suspect)) return false;
      const id = suspect.asset_id;
      const sentUnder = keyRef.current;
      const answer = next === 0 ? "upright" : next;
      const taken = async () => {
        if (typeof answer === "string") return takeStatus(suspect, false, answer, { changed: [id], skipped: [] }, sentUnder);
        keepTurn({ ...suspect, status: "pending", dismiss_answer: null }, answer);
        patch(id, "pending", null);
        const at = Date.now();
        onWalk((previous) => answered(noteQueued(noteDismissed(patchSeen(previous, id, { status: "pending", dismiss_answer: null }), id, false), id, true), id, at), sentUnder);
        saved(id, "answer");
        say(suspect, `Turn ${answer}° accepted in place of the earlier answer.`, { id, turn: answer });
      };
      const failed = async (error: unknown) => {
        const why = messageOf(error);
        const tell = (end: string, change: Partial<Suspect>) => {
          const text = `Correction failed: ${why}${/[.!?]$/.test(why) ? "" : "."} ${end}`;
          const from = change.status ?? "dismissed";
          sayFailed(id, text, from, "answer");
          onWalk((previous) => failAnswer(patchSeen(previous, id, change), id, { text, from, save: false }), sentUnder);
        };
        // The reply can be lost after the server stored the answer, which only a read can tell.
        tell("The new answer may not have been saved.", { dismiss_answer: null });
        refresh();
        if (typeof answer === "number") {
          // Where the turns cannot be read, nothing tells whether this one is stored.
          const held = await readTurns().catch(() => null);
          if (held === null) return;
          if (held.turns.some((each) => each.suspect.asset_id === id && each.turn === answer && !each.bulk)) return taken();
        }
        const dismissed = await storedSuspect(suspect, "dismissed");
        if (dismissed !== null) {
          if (dismissed.dismiss_answer === answer) return taken();
          return tell("The new answer was not saved, and the old one stands.", dismissed);
        }
        const pending = await storedSuspect(suspect, "pending");
        if (pending !== null) tell("The new answer was not saved.", pending);
      };
      onWalk((previous) => noteSending(previous, id, true), sentUnder);
      sendForCard<unknown>(id, suspect.status, "/api/orientation/correct", "Correction", taken, undefined, {
        body: { asset_id: id, answer, edits_fingerprint: suspect.edits_fingerprint },
        failed,
      });
      return true;
    },
    [refusedWhileBusy, sendForCard, onWalk, takeStatus, keepTurn, patch, saved, say, sayFailed, refresh],
  );

  // Accept does what the card's pick calls for.
  // The current picture keeps the photo as is, which dismisses the suspect at once.
  // A picked turn is queued, or taken out of the queue when it is already queued.
  // A dismissed suspect is restored.
  const onAccept = useCallback(
    (suspect: Suspect) => {
      if (refusedWhileBusy(suspect)) return false;
      if (suspect.status === "dismissed") return onDismiss(suspect);
      if (!canTurn(suspect)) {
        say(suspect, `A suspect showing ${statusLabel(suspect.status).toLowerCase()} cannot be accepted.`);
        return false;
      }
      const entry = shownPick(currentReview().get(suspect.asset_id));
      if (entry === undefined) {
        say(suspect, "Pick the upright option first, with 1, 2, 3, or 4.");
        return false;
      }
      if (entry.turn === 0) return onDismiss(suspect);
      setNote(null);
      // A failure's message stays until this turn is stored.
      if (!entry.accepted) setRetrying(suspect.asset_id, true, "answer");
      edit([suspect.asset_id], (previous) => toggleAccept(previous, suspect));
      onWalk((previous) => noteQueued(previous, suspect.asset_id, !entry.accepted));
      // The view goes on at once, so it says what it recorded. A card in the grid shows that itself.
      if (single && entry.accepted) say(suspect, UNANSWERED, { id: suspect.asset_id, turn: null });
      else if (single) say(suspect, `Turn ${entry.turn}° accepted.`, { id: suspect.asset_id, turn: entry.turn });
      return !entry.accepted;
    },
    [single, edit, currentReview, refusedWhileBusy, onDismiss, onWalk, setRetrying, say, setNote],
  );

  useEffect(() => {
    for (const id of walk.queued) {
      const why = failed.get(id);
      if (why === undefined || review.get(id)?.accepted === true) continue;
      onWalk((previous) => noteQueued(failAnswer(previous, id, { text: `Saving the turn failed: ${why}`, from: "pending", save: true }), id, false));
    }
  }, [walk.queued, failed, review, onWalk]);

  // A save's error goes once the turns say it failed no longer: a save that landed, or a read that shows it stored.
  useEffect(() => {
    for (const [id, failure] of walk.errors) {
      if (failure.save && !failed.has(id)) onWalk((previous) => clearError(previous, id));
    }
  }, [walk.errors, failed, onWalk]);

  useEffect(() => {
    for (const [id, lost] of dropped) onWalk((previous) => reopenSeen(previous, id, lost.drop));
  }, [dropped, walk.trail, onWalk]);

  const onCannotTell = useCallback((suspect: Suspect) => onDismiss(suspect, "unclear"), [onDismiss]);

  const onUpright = useCallback((suspect: Suspect) => onDismiss(suspect), [onDismiss]);

  const onUnpair = useCallback(
    (suspect: Suspect) => {
      if (refusedWhileBusy(suspect)) return;
      const id = suspect.asset_id;
      sendForCard<UnpairResult>(id, suspect.status, "/api/orientation/unpair", "Unpair", (result) => {
        if (result.changed.includes(id)) onWalk((previous) => patchSeen(previous, id, { status: "pending", paired: false, pair_asset_id: null }));
        if (result.changed.includes(id)) saved(id, "unpair");
        if (result.changed.includes(id)) say(suspect, "Unpaired. Both copies show pending unless one has a fix, so this one can be turned.");
        else say(suspect, "Not changed: it has no pair link now.");
      });
    },
    [refusedWhileBusy, sendForCard, onWalk, say, saved],
  );

  const moveTo = useCallback(
    (next: number) => {
      pendingFocus.current = next;
      setFocusIndex(next);
      const row = rowIndexOf(rows, next);
      if (row >= 0) virtualizer.scrollToIndex(row, { align: "auto" });
      ensure(next, next, AHEAD);
    },
    [rows, setFocusIndex, virtualizer, ensure],
  );

  // The selection follows the workbench's: a toggle starts a new range at its card, and Shift extends a range from there.
  // A range is the selection as it was before the range began, plus every loaded card from its start to its end.
  // The range's start is a suspect, held with the filter it was made under, since an index moves with a read or a filter.
  const range = useRef<{ id: string; key: string; base: ReadonlySet<string> | null } | null>(null);
  const selectedRef = useRef(selected);
  const pagesRef = useRef(pages);
  useLayoutEffect(() => {
    selectedRef.current = selected;
    pagesRef.current = pages;
  });
  const anchorAt = useCallback((index: number, base: ReadonlySet<string> | null) => {
    const suspect = suspectAt(pagesRef.current, index);
    return suspect === null ? null : { id: suspect.asset_id, key: keyRef.current, base };
  }, []);
  // Where the held range starts now, or -1 where its card left the listing or the filter changed.
  const anchorIndex = useCallback(() => {
    const held = range.current;
    if (held === null || held.key !== keyRef.current) return -1;
    return listedIndex(pagesRef.current, held.id) ?? -1;
  }, []);
  const changeSelection = useCallback(
    (next: ReadonlySet<string>) => {
      selectedRef.current = next;
      setSelected(next);
    },
    [setSelected],
  );
  const toggleCard = useCallback(
    (index: number) => {
      const suspect = suspectAt(pagesRef.current, index);
      if (suspect === null) return;
      range.current = anchorAt(index, null);
      changeSelection(toggled(selectedRef.current, suspect.asset_id));
    },
    [changeSelection, anchorAt],
  );
  // `start` is where the range begins when none is under way, which is the card the focus was on.
  const extendTo = useCallback(
    (index: number, start: number) => {
      const held = anchorIndex();
      const from = held >= 0 ? held : start;
      const base = (held >= 0 ? range.current?.base : null) ?? selectedRef.current;
      const ids: string[] = [];
      for (let at = Math.min(from, index); at <= Math.max(from, index); at += 1) {
        const suspect = suspectAt(pagesRef.current, at);
        if (suspect !== null) ids.push(suspect.asset_id);
      }
      range.current = anchorAt(from, base);
      changeSelection(withIds(base, ids));
    },
    [changeSelection, anchorAt, anchorIndex],
  );
  const focusRef = useRef(focusIndex);
  useLayoutEffect(() => {
    focusRef.current = focusIndex;
  });
  const onSelect = useCallback((index: number, shift: boolean) => (shift ? extendTo(index, focusRef.current) : toggleCard(index)), [extendTo, toggleCard]);
  const clearSelection = useCallback(() => {
    range.current = null;
    changeSelection(NO_SELECTION);
  }, [changeSelection]);
  // Selects the loaded cards of the current filter, which is every card a scroll has read.
  const selectVisible = () => {
    const shown = [...pages.keys()].sort((a, b) => a - b).flatMap((page) => (pages.get(page) ?? []).map((suspect) => suspect.asset_id));
    range.current = null;
    changeSelection(withIds(selected, shown));
    setNote(shown.length < count ? `Selected the ${plural(shown.length, "suspect", "suspects")} read so far, of ${count}. Scroll to read more, then select again.` : null);
  };

  const onKey = useCallback(
    (event: React.KeyboardEvent, index: number, suspect: Suspect) => {
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      const angle = angleForKey(event.key);
      if (event.key === " ") {
        event.preventDefault();
        toggleCard(index);
      } else if (angle !== null) {
        event.preventDefault();
        onPick(suspect, angle);
      } else if (event.key === "Enter") {
        event.preventDefault();
        onAccept(suspect);
      } else if (event.key === "d" || event.key === "D") {
        event.preventDefault();
        const held = heldTurn(suspect, currentReview().get(suspect.asset_id));
        if (held !== null && !busyRef.current.has(suspect.asset_id)) say(suspect, heldTurnHint(held));
        else onDismiss(suspect);
      } else if (event.key === "x" || event.key === "X") {
        event.preventDefault();
        onCannotTell(suspect);
      } else if (["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) {
        event.preventDefault();
        const next = moveFocus(rows, count, index, event.key as MoveKey);
        moveTo(next);
        if (event.shiftKey) extendTo(next, index);
        // A move without Shift starts the next range where the focus lands.
        else range.current = anchorAt(next, null);
      }
    },
    [onPick, onAccept, onDismiss, onCannotTell, currentReview, say, moveTo, rows, count, toggleCard, extendTo, anchorAt],
  );
  const onFocus = useCallback(
    (index: number) => {
      // With no range under way, the card the focus leaves is where a Shift click's range begins.
      if (range.current === null || range.current.key !== keyRef.current) range.current = anchorAt(focusRef.current, null);
      setFocusIndex(index);
    },
    [setFocusIndex, anchorAt],
  );

  const dismissFailure = () => {
    dismissFailed();
    focusPage();
  };
  // A pointer's press on a control above the one-at-a-time view hands it the focus, so Enter answers again.
  // A control that opens a dialog keeps it.
  const focusView = (event: ReactMouseEvent) => {
    const pressed = event.target instanceof Element ? event.target.closest("button") : null;
    // A press in the panel keeps the focus there, where no key answers the photo under it.
    if (pressed?.closest("#find-photos-rows")) return;
    if (!single || event.detail === 0 || pressed === null) return;
    setTimeout(() => {
      if (document.querySelector('[aria-modal="true"]')) return;
      const active = document.activeElement;
      if (active === pressed || active === document.body) document.querySelector<HTMLElement>('[data-testid="single-view"]')?.focus({ preventScroll: true });
    });
  };
  // The pressed button leaves with its filter, so the view takes the focus, in the grid once the new listing is read.
  const cleared = useRef(false);
  useEffect(() => {
    if (!cleared.current || total === null) return;
    cleared.current = false;
    if (document.activeElement === document.body) focusPage();
  }, [total, filterKey, focusPage]);
  const clearFilter = (patch: Partial<SuspectQuery>) => {
    setQuery(patch);
    if (single) focusPage();
    else cleared.current = true;
  };
  const chips = <FilterChips query={query} onClear={clearFilter} />;
  const accepted = acceptedEntries(review);
  const selectedAccepted = selectedEntries(accepted, selected);
  // Selected cards the loaded list does not hold stay selected and are counted apart.
  const listed = [...pages.values()].flat();
  const whole = total !== null && listed.length === total;
  const hiddenSelected = selected.size - listed.filter((item) => selected.has(item.asset_id)).length;

  // A photo to be offered again, or to be gone back to, that no loaded page holds is looked up once for each read.
  const [found, setFound] = useState(NONE_FOUND);
  const lookable = single && total !== null && !whole && readVersion === version && (query.status === null || query.status === "pending");
  // Next goes back to a passed photo from one a run changed, or one answered again after a failure.
  const goingBack = query.status === "pending" && (ranShown(walk) || (walk.again !== null && walk.again.id === currentSeen(walk)?.suspect.asset_id));
  const passed = goingBack ? walk.trail.filter((entry) => entry.suspect.status === "pending").map((entry) => entry.suspect.asset_id) : [];
  const unknown = lookable ? [...new Set([...walk.reopen, ...passed])].filter((id) => !walk.gone.has(id) && listedIndex(pages, id) === null).join() : "";
  const lookedUnder = useRef(query);
  useEffect(() => {
    lookedUnder.current = query;
  });
  useEffect(() => {
    if (unknown === "") return;
    const controller = new AbortController();
    pendingAmong(unknown.split(","), lookedUnder.current, controller.signal).then(
      (held) => {
        if (controller.signal.aborted) return;
        const ids = new Set(held.map((suspect) => suspect.asset_id));
        setFound({ version: readVersion, ids });
        const missing = unknown.split(",").filter((id) => !ids.has(id));
        setWalk((previous) => held.reduce((next, suspect) => patchSeen(next, suspect.asset_id, suspect), noteGone(previous, missing)));
      },
      // A photo nobody can say is pending is not offered.
      () => undefined,
    );
    return () => controller.abort();
  }, [unknown, readVersion, setWalk]);
  // Open to the walk: pending, unanswered, and listed, or looked up as pending while part of the list is unread.
  const isOpen = useCallback(
    (suspect: Suspect) =>
      suspect.status === "pending" &&
      !busyRef.current.has(suspect.asset_id) &&
      currentReview().get(suspect.asset_id)?.accepted !== true &&
      (listedIndex(pages, suspect.asset_id) !== null || (!whole && found.version === readVersion && found.ids.has(suspect.asset_id))),
    [currentReview, pages, whole, found, readVersion],
  );
  // Bulk accept only queues, so the turns it takes join the accepted ones and the apply controls send them.
  const onBulkResult = async (result: BulkResult) => {
    const taken = await storeBulk(result);
    if (result.accepted === 0) return;
    setBulk(false);
    setNote(`Accepted ${plural(taken.accepted, "turn", "turns")} in bulk.${skipNote(taken.skipped)}`);
    const passed = taken.passed ?? [];
    if (passed.length === 0) return;
    setUnsaved((previous) => new Map(previous).set(BULK, { text: "", from: null, asked: "answer", ids: [...new Set([...(previous.get(BULK)?.ids ?? []), ...passed])] }));
  };
  // One card's own apply, from its button, over the turn the card has accepted.
  const onApplyCard = useCallback(
    (suspect: Suspect) => {
      if (refusedWhileBusy(suspect)) return;
      const entry = currentReview().get(suspect.asset_id);
      if (entry === undefined || !entry.accepted || entry.turn === 0) return;
      onApply([{ ...entry, turn: entry.turn, accepted: true }], true);
    },
    [onApply, currentReview, refusedWhileBusy],
  );
  const sourceTotal = counts === null ? null : SOURCES.reduce((sum, source) => sum + counts.source[source], 0);
  const withCount = (label: string, value: number | undefined) => (value === undefined ? label : `${label} ${value}`);
  const focusRendered = items.some((item) => item.index === focusRow);
  const noMatch = total === 0;

  const statusOptions: { value: SuspectStatus | "all"; label: string; title: string }[] = [
    ...STATUSES.map((status) => ({ value: status, label: withCount(statusLabel(status), counts?.status[status]), title: statusTitle(status) })),
    { value: "all" as const, label: withCount("All", sourceTotal ?? undefined), title: "Show the suspects of every status. This filters the view only." },
  ];
  const viewSwitch = (
    <Segmented<OrientationView>
      label="View"
      value={view}
      onChange={setView}
      options={[
        { value: "suspects", label: "Suspects", title: "Show the photos that may be turned, with their proposed turns" },
        { value: "fixed", label: "Fixed photos", title: "Show the photos already fixed, to detect their faces again" },
      ]}
    />
  );
  const changeLayout = (next: Layout) => {
    if (next === layout) return;
    if (next === "single") {
      const focused = suspectAt(pages, focusIndex);
      setNote(null);
      if (focused !== null && focused.asset_id !== walk.parked) onWalk((previous) => ({ ...visitListed(previous, pages, focused, focusIndex), parked: null }));
    } else {
      const seen = currentSeen(walk);
      if (seen !== null && count > 0) {
        const index = listedIndex(pages, seen.suspect.asset_id) ?? Math.min(seen.index, count - 1);
        setFocusIndex(index);
        reveal.current = index;
        const parked = suspectAt(pages, index)?.asset_id ?? null;
        onWalk((previous) => ({ ...previous, parked }));
      }
    }
    setLayout(next);
  };
  const runPanel = run !== null && <RunPanel key={run.run_id} run={run} externalUrl={externalUrl} onState={setRun} onClose={() => setRun(null)} />;

  const otherText = otherRun === null ? null : `${activeRunName(otherRun)} is active, so ${view === "fixed" ? "face detection cannot be requested" : "no photo can be turned"} until it ends.`;
  const runBlock = runActive ? "An apply or undo run is active" : otherText;
  // A bulk accept sends nothing to Immich, so only a run that spends accepted turns holds it off.
  const bulkBlock = runActive || otherTurnRun !== null ? "An apply or undo run is active" : busyIds.size > 0 ? "A card is still settling a dismiss, restore, or unpair" : null;
  const runNote = otherText !== null && !confirming && <OtherRunNote text={otherText} error={slotError} onShow={otherTurnRun === null ? null : () => setRun(otherTurnRun)} />;

  const select = {
    disabled: count === 0,
    title: total === null ? "The suspects have not been read" : count === 0 ? "The current filter shows no suspect" : "Select every suspect the current filter shows, to apply the accepted turns on them",
    run: selectVisible,
  };
  const barShown = view === "suspects" && !single && (selected.size > 0 || accepted.length > 0);
  // The bar leaving takes the focus of the button pressed in it, which goes to the card.
  const bar = useRef<HTMLDivElement>(null);
  const barWasShown = useRef(barShown);
  useEffect(() => {
    const was = barWasShown.current;
    barWasShown.current = barShown;
    if (!was || barShown || single || view !== "suspects") return;
    if (document.activeElement === document.body || bar.current?.contains(document.activeElement)) focusPage();
  }, [barShown, single, view, focusPage]);

  // A turn the run that is going spends is dropped by its reads too, which the run's own results say.
  const running = runActive ? new Set((run?.items ?? []).map((item) => item.asset_id)) : null;
  // Why it was dropped is read from the listing, so the message waits for the read that goes with the turns.
  const why = (id: string, fingerprint: string): string => {
    const found = [...pages.values()].flat().find((item) => item.asset_id === id);
    if (found === undefined && !whole) return "it changed elsewhere, or the photo is not in what has been read of the list";
    if (found === undefined) return "the photo is no longer listed here, so it was answered, edited, or taken out of the queue";
    if (found.status !== "pending") return `the photo shows ${statusLabel(found.status).toLowerCase()} now`;
    return found.edits_fingerprint !== fingerprint ? "the photo's edits changed" : "the turn was taken back in another browser";
  };
  // The one-at-a-time view alerts a failed answer on its own photo, and this list takes it over once that is left.
  const shownDrops = [...dropped].filter(([id]) => running?.has(id) !== true && readVersion === version);
  const droppedIds = shownDrops.map(([id]) => id);
  const droppedText =
    shownDrops.length === 1
      ? `${photoLabel({ asset_id: droppedIds[0] })}: its accepted ${shownDrops[0][1].turn}° turn was dropped, since ${why(droppedIds[0], shownDrops[0][1].fingerprint)}.`
      : `${shownDrops.length} accepted turns were dropped, of ${namesOf(droppedIds)}, since each photo was answered, edited, or changed elsewhere.`;
  const messages: PageMessage[] = [
    ...[...unsaved]
      .filter(([id]) => !(single && walk.errors.has(id)))
      .map(([id, failure]) => ({
        key: `unsaved-${id}`,
        failed: true,
        retrying: failure.retrying === true,
        text:
          failure.ids !== undefined
            ? `The bulk accept did not store the turn of ${namesOf(failure.ids)}, since each changed while it was sent.`
            : `${photoLabel({ asset_id: id })}: ${failureNow(failure, failure.shows)}`,
        name: id === BULK ? "the bulk accept" : photoLabel({ asset_id: id }),
        close: () => {
          closeUnsaved(id);
          focusPage();
        },
      })),
    ...(shownDrops.length === 0
      ? []
      : [
          {
            key: "dropped",
            failed: false,
            text: droppedText,
            name: shownDrops.length === 1 ? photoLabel({ asset_id: droppedIds[0] }) : "the dropped turns",
            close: () => {
              closeDropped(droppedIds);
              focusPage();
            },
          },
        ]),
  ];
  const turnsFailed = (failed.size > 0 || bulkFailed !== null) && (
    <div data-testid="turns-failed" className="flex flex-wrap items-center gap-2 rounded bg-bad-bg px-2 py-1 text-sm text-bad-fg">
      <div role="alert" className="flex min-w-0 flex-wrap gap-x-2">
        {failed.size > 0 && (
          <span>
            {failed.size === 1 ? `The turn of ${photoLabel({ asset_id: [...failed.keys()][0] })}` : `The turns of ${namesOf([...failed.keys()])}`} could not be saved, so what shows is the server&apos;s last answer:{" "}
            {[...failed.values()].pop()}
          </span>
        )}
        {bulkFailed !== null && <span>The turns of the last bulk accept could not be saved: {bulkFailed}</span>}
      </div>
      {retrying.size > 0 && <span data-testid="retrying">Trying again...</span>}
      <button type="button" className={buttonClass} title="Hide this message" onClick={dismissFailure}>
        Dismiss
      </button>
    </div>
  );
  const anyFailed = failed.size > 0 || bulkFailed !== null;
  const clearTurns = () => edit(accepted.map((entry) => entry.suspect.asset_id), clearAccepted);
  const question = view === "suspects" && (
    <span className="flex min-w-0 items-center gap-2 text-sm">
      <span className="min-w-0 font-medium max-sm:text-xs sm:truncate">Which way up should the photo be?</span>
      <button type="button" className="rounded text-accent underline focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none" title="Show the keyboard shortcuts and how to answer (?)" onClick={() => setHelp(true)}>
        Keys
      </button>
    </span>
  );

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="orientation-page">
      <div className="contents" onClick={focusView}>
        <FindPhotos open={panelOpen} onPress={setPanel} aside={question || undefined}>
          <OrientationSources onChanged={refresh} />
          <ClipScan onChanged={refreshForScan} />
          <RotationScan onChanged={refreshForScan} />
          <AutomaticScans onChanged={refreshForScan} />
        </FindPhotos>
      </div>
      {view === "fixed" ? (
        <div className="min-h-0 flex-1">
          <FixedList lead={viewSwitch} panel={runPanel} status={status} externalUrl={externalUrl} refreshKey={version} runBlock={runBlock} runNote={runNote} />
        </div>
      ) : (
        <>
          <div className="contents" onClick={focusView}>
            <div className="space-y-1 border-b border-line bg-panel px-3 py-1" data-testid="review-bar">
              <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1" data-testid="review-row">
                {viewSwitch}
                {narrow ? (
                  <select
                    aria-label="Status"
                    value={query.status ?? "all"}
                    title="Show only the suspects of one status. This filters the view only."
                    onChange={(event) => setQuery({ status: event.target.value === "all" ? null : (event.target.value as SuspectStatus) })}
                    className={field}
                  >
                    {statusOptions.map((option) => (
                      <option key={option.value} value={option.value}>
                        {option.label}
                      </option>
                    ))}
                  </select>
                ) : null}
                <LayoutSwitch value={layout} onChange={changeLayout} />
                {!narrow && <Segmented<SuspectStatus | "all"> label="Status" value={query.status ?? "all"} onChange={(value) => setQuery({ status: value === "all" ? null : value })} options={statusOptions} />}
                <FiltersMenu query={query} setQuery={setQuery} counts={counts} select={single ? null : select} />
                {!single && <CardSizeControl value={density} onChange={setDensity} noun="suspect" />}
                <div className="ml-auto flex min-w-0 flex-wrap items-center justify-end gap-x-2 gap-y-1">
                {!single && chips}
                <p className="text-sm tabular-nums" aria-live="polite">
                  <span data-testid="suspect-count" className="font-semibold">
                    {total !== null ? (
                      <>
                        {total}
                        {/* The number alone keeps the row on two lines of a phone. */}
                        <span className="max-sm:sr-only">{total === 1 ? " suspect" : " suspects"}</span>
                      </>
                    ) : listing.error !== null ? (
                      "Suspects unavailable"
                    ) : (
                      "Loading suspects"
                    )}
                  </span>
                </p>
                </div>
                <button type="button" className={`${buttonClass} inline-flex h-8 items-center px-2`} aria-label="Refresh" title="Read the suspects again, to show what the scans and other sources added. Nothing is changed in Immich." onClick={refresh}>
                  <RefreshIcon />
                </button>
                {query.source === BULK_SOURCE && query.compared !== true && (
                  // A card still settling a dismiss or restore could be read as pending, so the action waits for it.
                  <button
                    type="button"
                    className={`${buttonClass} py-1`}
                    disabled={bulkBlock !== null}
                    title={bulkBlock ?? "Accept the proposed turn of every pending CLIP suspect at or above a confidence you set. Nothing is sent until you apply."}
                    onClick={() => setBulk(true)}
                  >
                    Accept all proposed turns at or above...
                  </button>
                )}
              </div>
              {single && <PageMessages messages={messages} />}
              {single && turnsFailed}
              {turns.readError !== null && total !== null && (
                <p role="alert" data-testid="turns-error" className="text-sm text-bad-fg">
                  The accepted turns could not be read ({turns.readError}), so some may be missing here. Refresh to try again.
                </p>
              )}
              {listing.error !== null && total !== null && (
                <p role="alert" data-testid="suspects-error" className="text-sm text-bad-fg">
                  Some suspects could not be read ({listing.error}), so the grid may show an earlier read or empty places. Refresh to try again.
                </p>
              )}
            </div>
            {runNote}
            {runPanel}
          </div>
      {single && (
        <>
          {listing.error !== null && total === null && (
            <div role="alert" className="m-6 max-w-xl rounded-lg border border-bad-fg bg-bad-bg p-4 text-sm text-bad-fg" data-testid="suspects-error">
              The suspects could not be loaded: {listing.error}
            </div>
          )}
          <OneAtATime
            walk={walk}
            setWalk={setWalk}
            listing={listing}
            query={query}
            start={focusIndex}
            hold={hold}
            onRetry={refresh}
            review={review}
            accepted={accepted}
            isOpen={isOpen}
            busyIds={busyIds}
            runBlock={runBlock}
            externalUrl={externalUrl}
            note={note}
            chips={chips}
            narrow={narrow}
            onClearAccepted={clearTurns}
            onApplyAccepted={() => onApply(accepted)}
            onPick={onPick}
            onAccept={onAccept}
            onDismiss={onUpright}
            onCannotTell={onCannotTell}
            onCorrect={onCorrect}
            refusedWhileBusy={refusedWhileBusy}
            onApplyCard={onApplyCard}
            onUndo={onUndo}
            onUnpair={onUnpair}
          />
        </>
      )}
      {!single && (
      <div className="relative min-h-0 flex-1">
        <div ref={setStack} className="pointer-events-none absolute inset-x-0 bottom-0 z-20" data-testid="bottom-stack">
          {note !== null && noteSaid !== null && (
            <GridNote
              note={note}
              said={noteSaid}
              onGone={() => setNote(null)}
              onClose={() => {
                setNote(null);
                focusPage();
              }}
            />
          )}
          {(messages.length > 0 || anyFailed) && (
            <div className="pointer-events-auto space-y-1 px-3 pb-1">
              <PageMessages messages={messages} />
              {turnsFailed}
            </div>
          )}
          <div className="pointer-events-auto">
            <ApplyBar
              ref={bar}
              shown={barShown}
              select={select}
              selected={selected.size}
              hiddenSelected={hiddenSelected}
              wholeList={whole}
              onClearSelection={clearSelection}
              accepted={accepted.length}
              selectedAccepted={selectedAccepted.length}
              onClearAccepted={clearTurns}
              onApplySelected={() => onApply(selectedAccepted)}
              onApplyAccepted={() => onApply(accepted)}
              runBlock={runBlock}
            />
          </div>
        </div>
        {listing.error !== null && total === null && (
          <div role="alert" className="m-6 max-w-xl rounded-lg border border-bad-fg bg-bad-bg p-4 text-sm text-bad-fg" data-testid="suspects-error">
            The suspects could not be loaded: {listing.error}
          </div>
        )}
        {noMatch && (
          <div className="flex h-full items-center justify-center p-6 text-center" data-testid="suspects-empty">
            <div className="max-w-md space-y-1">
              <h2 className="text-lg font-semibold">No suspect matches</h2>
              <p className="text-sm text-muted">Change the filters, or find suspects with a scan or a smart search.</p>
            </div>
          </div>
        )}
        <div
          ref={setScrollEl}
          role="grid"
          aria-label="Suspects"
          aria-rowcount={rows.length}
          aria-colcount={columns}
          tabIndex={focusRendered ? -1 : 0}
          data-testid="suspect-grid"
          hidden={noMatch}
          onScroll={(event) => {
            scroll.current = event.currentTarget.scrollTop;
          }}
          onPointerDown={() => {
            pressing.current = true;
          }}
          onPointerUp={() => {
            pressing.current = false;
          }}
          onPointerCancel={() => {
            pressing.current = false;
          }}
          onKeyDown={() => {
            pressing.current = false;
          }}
          onFocus={(event) => {
            // Only the keyboard's way into the grid goes to the focused card.
            if (event.target === event.currentTarget && count > 0 && !quietFocus.current && !pressing.current) {
              pendingFocus.current = focusIndex;
              virtualizer.scrollToIndex(Math.max(0, focusRow), { align: "auto" });
            }
          }}
          className="absolute inset-0 overflow-y-auto overscroll-contain outline-none"
        >
          <div style={{ height: virtualizer.getTotalSize(), position: "relative", width: "100%" }}>
            {items.map((item) => {
              const row = rows[item.index];
              if (row === undefined) return null;
              return (
                <div
                  key={item.key}
                  role="row"
                  aria-rowindex={item.index + 1}
                  className="flex"
                  style={{ position: "absolute", top: 0, left: 0, width: "100%", height: item.size, transform: `translateY(${item.start}px)`, paddingInline: PAD, gap: GAP }}
                >
                  {Array.from({ length: row.last - row.first + 1 }, (_, offset) => {
                    const index = row.first + offset;
                    const suspect = suspectAt(pages, index);
                    if (suspect === null) {
                      return (
                        <div
                          key={`pending-${index}`}
                          role="gridcell"
                          aria-hidden="true"
                          className="shrink-0 rounded-lg bg-raised"
                          style={{ width: cardWidth, height: cardHeight(cardWidth) }}
                        />
                      );
                    }
                    return (
                      <SuspectCard
                        key={suspect.asset_id}
                        suspect={suspect}
                        index={index}
                        width={cardWidth}
                        entry={review.get(suspect.asset_id)}
                        queued={accepted.length}
                        focused={index === focusIndex}
                        selected={selected.has(suspect.asset_id)}
                        onSelect={onSelect}
                        onApplyCard={onApplyCard}
                        busy={busyIds.has(suspect.asset_id)}
                        externalUrl={externalUrl}
                        onPick={onPick}
                        onAccept={onAccept}
                        onCannotTell={onCannotTell}
                        onUndo={onUndo}
                        onUnpair={onUnpair}
                        runBlock={runBlock}
                        onFocus={onFocus}
                        onKey={onKey}
                      />
                    );
                  })}
                </div>
              );
            })}
          </div>
        </div>
      </div>
      )}
        </>
      )}
      {bulk && (
        <BulkAccept
          faces={query.faces}
          threshold={threshold}
          onThreshold={setThreshold}
          review={currentReview}
          onResult={onBulkResult}
          onClose={() => setBulk(false)}
        />
      )}
      {help && <ShortcutHelp orientation single={single} onClose={() => setHelp(false)} />}
    </div>
  );
}
