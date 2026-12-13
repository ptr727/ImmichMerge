import { useVirtualizer } from "@tanstack/react-virtual";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type Dispatch, type MutableRefObject, type SetStateAction } from "react";
import { getJsonDetailed, isAbort, messageOf, postJson, suspectsUrl } from "./api";
import Busy from "./Busy";
import { GAP, PAD } from "./CandidateGrid";
import { Segmented } from "./controls";
import { useSize } from "./hooks";
import { cardRows, columnsFor, moveFocus, rowIndexOf, stretchedSize, type MoveKey } from "./logic";
import { plural } from "./merge";
import Modal, { buttonClass, primaryClass } from "./Modal";
import FixedList from "./FixedList";
import { RunPanel, isOrientationRun, runningRun, spentTurns } from "./OrientationDialog";
import ShortcutHelp from "./ShortcutHelp";
import SuspectCard, {
  CARD_WIDTH,
  DEFAULT_SUSPECT_QUERY,
  EMPTY_REVIEW,
  FACE_FILTERS,
  SOURCES,
  STATUSES,
  SUSPECTS_PAGE,
  acceptedEntries,
  angleForKey,
  cardHeight,
  canTurn,
  clearAccepted,
  drop,
  pick,
  queryKey,
  reconcile,
  sourceLabel,
  statusLabel,
  toggleAccept,
  type Review,
  type ReviewEntry,
} from "./SuspectCard";
import { missingPages, pagesForRange } from "./people";
import type {
  ActiveRun,
  FaceFilter,
  ImportResult,
  OrientationRun,
  ScanResult,
  SearchResult,
  Status,
  StatusChange,
  Suspect,
  SuspectQuery,
  SuspectSource,
  SuspectStatus,
  SuspectsPage,
  Turn,
  UnpairResult,
} from "./types";

const AHEAD = 40;
export const SEARCH_PRESETS = ["a photo rotated sideways", "an upside-down photo"] as const;
// Immich's smart search answers at most this many results, and the route refuses a larger limit.
export const SEARCH_LIMIT_MAX = 1000;
export const SEARCH_LIMIT_DEFAULT = 100;

export type OrientationView = "suspects" | "fixed";

// What the tab keeps across a visit to another tab lives in the app: its filters, its place in the grid, and its turns.
// The picked and accepted turns are held here and nowhere else, so a reload of the page drops them, and nothing was sent.
export interface OrientationSession {
  query: SuspectQuery;
  setQuery: (patch: Partial<SuspectQuery>) => void;
  review: Review;
  setReview: Dispatch<SetStateAction<Review>>;
  focusIndex: number;
  setFocusIndex: (index: number) => void;
  // The grid's scroll offset, so coming back finds the same place.
  scroll: MutableRefObject<number>;
  // The tab's apply or undo run, running or ended, until the user closes its results.
  run: OrientationRun | null;
  setRun: Dispatch<SetStateAction<OrientationRun | null>>;
  view: OrientationView;
  setView: (view: OrientationView) => void;
}

export function useOrientationSession(): OrientationSession {
  const [query, setQueryState] = useState<SuspectQuery>(DEFAULT_SUSPECT_QUERY);
  const [review, setReview] = useState<Review>(EMPTY_REVIEW);
  const [focusIndex, setFocusIndex] = useState(0);
  const [run, setRun] = useState<OrientationRun | null>(null);
  const [view, setView] = useState<OrientationView>("suspects");
  const scroll = useRef(0);
  const queryRef = useRef(query);
  const setQuery = useCallback((patch: Partial<SuspectQuery>) => {
    const next = { ...queryRef.current, ...patch };
    // A click on the option already checked changes nothing, so the place in the grid is kept.
    if (queryKey(next) === queryKey(queryRef.current)) return;
    queryRef.current = next;
    // A different listing starts at its top.
    scroll.current = 0;
    setFocusIndex(0);
    setQueryState(next);
  }, []);
  return { query, setQuery, review, setReview, focusIndex, setFocusIndex, scroll, run, setRun, view, setView };
}

interface Listing {
  key: string;
  // The version of the last read that ended, answered or failed, and -1 before the first.
  version: number;
  total: number | null;
  counts: SuspectsPage["counts"] | null;
  pages: Map<number, Suspect[]>;
  error: string | null;
}

const emptyListing = (key: string): Listing => ({ key, version: -1, total: null, counts: null, pages: new Map(), error: null });

export interface SuspectListing {
  total: number | null;
  counts: SuspectsPage["counts"] | null;
  pages: ReadonlyMap<number, readonly Suspect[]>;
  error: string | null;
  // The version of the last read that ended, so a caller can wait for the read its change asked for.
  readVersion: number;
  ensure: (first: number, last: number, ahead?: number) => void;
  // Shows a status the server has already answered with, until the read after it lands.
  patch: (assetId: string, status: SuspectStatus) => void;
}

export function suspectAt(pages: ReadonlyMap<number, readonly Suspect[]>, index: number): Suspect | null {
  return pages.get(Math.floor(index / SUSPECTS_PAGE))?.[index % SUSPECTS_PAGE] ?? null;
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
  const readPage = (page: number, forQuery: SuspectQuery, signal: AbortSignal) => getJsonDetailed<SuspectsPage>(suspectsUrl(forQuery, page * SUSPECTS_PAGE, SUSPECTS_PAGE), signal);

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
              return { key: forKey, version: forVersion, total: data.total, counts: data.counts, pages, error: null };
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
              return { key: forKey, version: forVersion, total: first.total, counts: first.counts, pages, error: null };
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
  const patch = useCallback((assetId: string, status: SuspectStatus) => {
    setState((previous) => {
      const pages = new Map([...previous.pages].map(([page, held]) => [page, held.map((suspect) => (suspect.asset_id === assetId ? { ...suspect, status } : suspect))]));
      return { ...previous, pages };
    });
  }, []);
  return { total, counts: current.counts, pages, error: current.error, readVersion: current.version, ensure, patch };
}

// What a source did to the queue, in the words of its answer.
export function queueChange(result: { added: number; updated: number; kept: number }): string {
  return `${result.added} added, ${result.updated} updated, ${result.kept} kept`;
}

export function scanNote(result: ScanResult): string {
  const parts = [`Duplicate scan: ${plural(result.pairs, "pair", "pairs")}, ${queueChange(result)}.`];
  if (result.unscored > 0) parts.push(`Not scored, so no proposed turn: ${plural(result.unscored, "pair", "pairs")}.`);
  if (result.error !== null) parts.push(`First failure: ${result.error}`);
  return parts.join(" ");
}

export function searchNote(result: SearchResult): string {
  return `Smart search: ${plural(result.results, "result", "results")}, ${queueChange(result)}, ${result.rejected} ${result.rejected === 1 ? "is not an image" : "are not images"} the tab can turn.`;
}

export function importNote(result: ImportResult): string {
  return `Import: ${queueChange(result)}, ${plural(result.rejected.length, "row", "rows")} rejected.`;
}

// Shown rows of an import's rejections.
// The count above them says how many there are in all.
const REJECTED_SHOWN = 200;

type Running = { label: string; controller: AbortController } | null;

const field = "h-8 rounded border border-line bg-surface px-2 text-sm focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none";

interface SourcesProps {
  // Called after a source answered, so the grid reads the queue again.
  onChanged: () => void;
}

// The tab's source actions: the duplicate scan, smart search, and an import of an external detector's proposals.
// None runs at startup, so each is the user's to start.
export function OrientationSources({ onChanged }: SourcesProps) {
  const [running, setRunning] = useState<Running>(null);
  const [note, setNote] = useState<{ text: string; failed: boolean } | null>(null);
  const [dialog, setDialog] = useState<"search" | "import" | null>(null);
  const [prompt, setPrompt] = useState<string>(SEARCH_PRESETS[0]);
  // The field's own text, so a cleared field stays empty and invalid rather than becoming 0.
  const [limitText, setLimitText] = useState(String(SEARCH_LIMIT_DEFAULT));
  const limit = Number(limitText);
  const [csv, setCsv] = useState("");
  const [imported, setImported] = useState<ImportResult | null>(null);
  const [dialogError, setDialogError] = useState<string | null>(null);

  async function run<T>(label: string, url: string, body: unknown, describe: (result: T) => string, inDialog: boolean): Promise<T | null> {
    const controller = new AbortController();
    setRunning({ label, controller });
    setNote(null);
    setDialogError(null);
    try {
      const result = await postJson<T>(url, body, controller.signal);
      setNote({ text: describe(result), failed: false });
      onChanged();
      return result;
    } catch (error) {
      const text = isAbort(error) ? `Stopped waiting. ${label} may still finish on the server, and Refresh then shows what it added.` : `${label} failed: ${messageOf(error)}`;
      if (inDialog && !isAbort(error)) setDialogError(text);
      else setNote({ text, failed: !isAbort(error) });
      return null;
    } finally {
      setRunning(null);
    }
  }

  const scan = () => void run<ScanResult>("The duplicate scan", "/api/orientation/scan", { source: "duplicates" }, scanNote, false);

  const search = async () => {
    const result = await run<SearchResult>("The smart search", "/api/orientation/search", { prompt: prompt.trim(), limit }, searchNote, true);
    if (result !== null) setDialog(null);
  };

  const importCsv = async () => {
    const result = await run<ImportResult>("The import", "/api/orientation/import", { csv }, importNote, true);
    if (result !== null) setImported(result);
  };

  const closeDialog = () => {
    running?.controller.abort();
    setDialog(null);
    setImported(null);
    setDialogError(null);
  };

  const openDialog = (which: "search" | "import") => {
    setDialog(which);
    setImported(null);
    setDialogError(null);
  };

  const busy = running !== null;
  const limitValid = limitText.trim() !== "" && Number.isInteger(limit) && limit >= 1 && limit <= SEARCH_LIMIT_MAX;

  return (
    <div className="flex flex-wrap items-center gap-2">
      <span className="text-sm text-muted">Find suspects</span>
      <button type="button" className={buttonClass} disabled={busy} onClick={scan}>
        Scan duplicates
      </button>
      <button type="button" className={buttonClass} disabled={busy} onClick={() => openDialog("search")}>
        Smart search
      </button>
      <button type="button" className={buttonClass} disabled={busy} onClick={() => openDialog("import")}>
        Import CSV
      </button>
      {running !== null && dialog === null && <Busy label={`${running.label} is running`} onCancel={() => running.controller.abort()} />}
      {note !== null && running === null && (
        <p role="status" data-testid="source-note" className={`text-sm ${note.failed ? "text-bad-fg" : "text-muted"}`}>
          {note.text}
        </p>
      )}

      {dialog === "search" && (
        <Modal
          title="Smart search"
          onEscape={closeDialog}
          footer={
            <>
              <button type="button" className={buttonClass} onClick={closeDialog}>
                Cancel
              </button>
              <button type="button" className={primaryClass} disabled={busy || prompt.trim() === "" || !limitValid} onClick={() => void search()}>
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
                className={`${buttonClass} ${prompt === preset ? "ring-2 ring-accent" : ""}`}
                onClick={() => setPrompt(preset)}
              >
                {preset}
              </button>
            ))}
          </div>
          <label className="flex flex-col gap-1">
            <span className="text-muted">Prompt</span>
            <input type="text" value={prompt} maxLength={1000} onChange={(event) => setPrompt(event.target.value)} className={`${field} w-full`} />
          </label>
          <label className="flex items-center gap-2">
            <span className="text-muted">Result limit</span>
            <input type="number" min={1} max={SEARCH_LIMIT_MAX} value={limitText} onChange={(event) => setLimitText(event.target.value)} className={`${field} w-24 tabular-nums`} />
            <span className="text-xs text-muted">1 to {SEARCH_LIMIT_MAX}</span>
          </label>
          {running !== null && <Busy label={`${running.label} is running`} onCancel={() => running.controller.abort()} />}
          {dialogError !== null && (
            <p role="alert" className="text-bad-fg">
              {dialogError}
            </p>
          )}
        </Modal>
      )}

      {dialog === "import" && (
        <Modal
          title="Import proposals"
          onEscape={closeDialog}
          footer={
            imported === null ? (
              <>
                <button type="button" className={buttonClass} onClick={closeDialog}>
                  Cancel
                </button>
                <button type="button" className={primaryClass} disabled={busy || csv.trim() === ""} onClick={() => void importCsv()}>
                  Import
                </button>
              </>
            ) : (
              <button type="button" className={primaryClass} onClick={closeDialog}>
                Close
              </button>
            )
          }
        >
          {imported === null ? (
            <>
              <p className="text-muted">
                Paste or choose a CSV with the header <code className="font-mono">asset_id,turn,confidence</code>. A turn is 90, 180, or 270 clockwise, making the unedited photo
                upright as Immich draws it. The confidence is optional, from 0 to 1.
              </p>
              <label className="flex flex-col gap-1">
                <span className="text-muted">CSV</span>
                <textarea
                  value={csv}
                  rows={8}
                  spellCheck={false}
                  onChange={(event) => setCsv(event.target.value)}
                  className="w-full rounded border border-line bg-surface p-2 font-mono text-xs focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
                />
              </label>
              <label className="flex items-center gap-2">
                <span className="text-muted">Or choose a file</span>
                <input
                  type="file"
                  accept=".csv,text/csv"
                  onChange={(event) => {
                    const chosen = event.target.files?.[0];
                    if (chosen) void chosen.text().then(setCsv, (error: unknown) => setDialogError(`The file could not be read: ${messageOf(error)}`));
                  }}
                  className="text-sm"
                />
              </label>
              {running !== null && <Busy label={`${running.label} is running`} onCancel={() => running.controller.abort()} />}
              {dialogError !== null && (
                <p role="alert" className="text-bad-fg">
                  {dialogError}
                </p>
              )}
            </>
          ) : (
            <>
              <p data-testid="import-summary">{importNote(imported)}</p>
              {imported.rejected.length > 0 && (
                <table className="w-full text-xs" aria-label="Rejected rows">
                  <thead>
                    <tr className="text-left text-muted">
                      <th className="py-1 pr-2 font-medium">Line</th>
                      <th className="py-1 pr-2 font-medium">Asset</th>
                      <th className="py-1 font-medium">Reason</th>
                    </tr>
                  </thead>
                  <tbody>
                    {imported.rejected.slice(0, REJECTED_SHOWN).map((row) => (
                      <tr key={`${row.line}-${row.asset_id}`} className="border-t border-line align-top">
                        <td className="py-1 pr-2 tabular-nums">{row.line}</td>
                        <td className="py-1 pr-2 font-mono break-all">{row.asset_id}</td>
                        <td className="py-1">{row.reason}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
              {imported.rejected.length > REJECTED_SHOWN && <p className="text-muted">The first {REJECTED_SHOWN} rejected rows are shown.</p>}
            </>
          )}
        </Modal>
      )}
    </div>
  );
}

interface Props {
  session: OrientationSession;
  externalUrl: string | null;
  status: Status | null;
  // Opens the apply confirmation with the accepted turns, in the order they were accepted.
  onApply: (accepted: ReviewEntry[]) => void;
  // Opens the undo confirmation for a fixed suspect.
  onUndo: (suspect: Suspect) => void;
}

export default function OrientationPage({ session, externalUrl, status, onApply, onUndo }: Props) {
  const { query, setQuery, review, setReview, focusIndex: wantedFocus, setFocusIndex, scroll, run, setRun, view, setView } = session;
  const runActive = runningRun(run);
  const [version, setVersion] = useState(0);
  const refresh = useCallback(() => setVersion((previous) => previous + 1), []);
  const listing = useSuspects(query, version);
  const { total, counts, pages, ensure, patch, readVersion } = listing;
  const [scrollEl, setScrollEl] = useState<HTMLDivElement | null>(null);
  const [help, setHelp] = useState(false);
  const [note, setNote] = useState<string | null>(null);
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
  // The callbacks read the review through this, so a pick does not hand every card new ones.
  const reviewRef = useRef(review);
  useEffect(() => {
    reviewRef.current = review;
    busyRef.current = busyIds;
    versionRef.current = version;
  });

  // A fresh read drops the picks of suspects that no longer show pending or whose edits changed.
  useEffect(() => {
    const read = [...pages.values()].flat();
    if (read.length > 0) setReview((previous) => reconcile(previous, read));
  }, [pages, setReview]);

  // A run started before this visit, or before a reload, is followed here too.
  const runRef = useRef(run);
  useEffect(() => {
    runRef.current = run;
  });
  useEffect(() => {
    if (runRef.current !== null) return;
    const controller = new AbortController();
    getJsonDetailed<ActiveRun>("/api/merge/current", controller.signal).then(
      (found) => {
        if (isOrientationRun(found)) setRun((previous) => previous ?? found);
      },
      // No run is active, or the read failed, and either way there is nothing to follow.
      () => undefined,
    );
    return () => controller.abort();
  }, [setRun]);

  // A run that ends changed the queue, so the grid reads it again.
  // A live apply's spent turns leave the review then, since a read under a status filter may never show those photos again.
  const runState = run === null ? null : `${run.run_id}:${run.state}`;
  const seenRunState = useRef(runState);
  useEffect(() => {
    const before = seenRunState.current;
    seenRunState.current = runState;
    if (runState === null || runState === before || !runState.endsWith(":done")) return;
    const ended = runRef.current;
    if (ended !== null) {
      const spent = spentTurns(ended);
      if (spent.length > 0) setReview((previous) => drop(previous, spent));
    }
    refresh();
  }, [runState, refresh, setReview]);

  const { width } = useSize(scrollEl);
  const columns = width > 0 ? columnsFor(width - PAD * 2, CARD_WIDTH, GAP) : 4;
  const cardWidth = stretchedSize(width - PAD * 2, CARD_WIDTH, GAP, columns);
  const count = total ?? 0;
  const rows = useMemo(() => cardRows(count, columns), [count, columns]);
  const focusIndex = Math.min(wantedFocus, Math.max(0, count - 1));
  const focusRow = rowIndexOf(rows, focusIndex);

  // Starting or attaching a run disables the button that opened its confirmation, and closing a run's panel removes the
  // button that closed it, so either way the focus lands on the page. The grid's focused card takes it instead, so the
  // keys keep working.
  const runId = run?.run_id ?? null;
  const seenRunId = useRef(runId);
  useEffect(() => {
    if (runId === seenRunId.current) return;
    seenRunId.current = runId;
    if (document.activeElement !== document.body) return;
    const card = scrollEl?.querySelector<HTMLElement>(`[data-index="${focusIndex}"]`);
    (card ?? scrollEl)?.focus({ preventScroll: true });
  }, [runId, scrollEl, focusIndex]);

  // eslint-disable-next-line react-hooks/incompatible-library
  const virtualizer = useVirtualizer({
    count: rows.length,
    getScrollElement: () => scrollEl,
    estimateSize: () => cardHeight(cardWidth) + GAP,
    overscan: 2,
    paddingStart: PAD,
    paddingEnd: PAD,
  });
  useLayoutEffect(() => {
    virtualizer.measure();
  }, [virtualizer, cardWidth]);

  useEffect(() => {
    if (view === "fixed") restored.current = false;
  }, [view]);

  useLayoutEffect(() => {
    if (restored.current || scrollEl === null || total === null) return;
    restored.current = true;
    scrollEl.scrollTop = scroll.current;
  }, [scrollEl, total, scroll]);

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

  useEffect(() => {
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
      if (event.key === "?") {
        event.preventDefault();
        setHelp(true);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [help]);

  // A card whose dismiss, restore, or unpair is still settling takes no turn, accept, or dismiss key, and the note says why.
  const refusedWhileBusy = useCallback((suspect: Suspect) => {
    if (!busyRef.current.has(suspect.asset_id)) return false;
    setNote("Wait until the dismiss, restore, or unpair is answered and the queue is read again.");
    return true;
  }, []);

  const onPick = useCallback(
    (suspect: Suspect, angle: 0 | Turn) => {
      if (refusedWhileBusy(suspect)) return;
      if (angle !== 0 && !canTurn(suspect)) {
        setNote(`A suspect showing ${statusLabel(suspect.status).toLowerCase()} cannot be turned.`);
        return;
      }
      setNote(null);
      setReview((previous) => pick(previous, suspect, angle));
    },
    [setReview, refusedWhileBusy],
  );

  const onAccept = useCallback(
    (suspect: Suspect) => {
      if (refusedWhileBusy(suspect)) return;
      if (!canTurn(suspect)) {
        setNote(`A suspect showing ${statusLabel(suspect.status).toLowerCase()} cannot be accepted.`);
        return;
      }
      if (!reviewRef.current.has(suspect.asset_id)) {
        setNote("Pick a turn first, with 2, 3, or 4.");
        return;
      }
      setNote(null);
      setReview((previous) => toggleAccept(previous, suspect));
    },
    [setReview, refusedWhileBusy],
  );

  // Sends one card's dismiss, restore, or unpair. The card stays busy until the read that shows the answer lands, and
  // a focused card the answer takes out of the grid hands the focus to the card that takes its place.
  const sendForCard = useCallback(
    <T,>(id: string, url: string, action: string, onAnswer: (result: T) => void) => {
      busyRef.current = new Set(busyRef.current).add(id);
      setBusyIds((previous) => new Set(previous).add(id));
      setNote(null);
      postJson<T>(url, { asset_ids: [id] })
        .then(
          (result) => {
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
            onAnswer(result);
            holds.current.set(id, until);
            refresh();
          },
          (error: unknown) => setNote(`${action} failed: ${messageOf(error)}`),
        )
        .finally(() => {
          if (!holds.current.has(id)) release(id);
        });
    },
    [refresh, release, scrollEl],
  );

  const onDismiss = useCallback(
    (suspect: Suspect) => {
      if (refusedWhileBusy(suspect)) return;
      const restoring = suspect.status === "dismissed";
      if (!restoring && suspect.status !== "pending") {
        setNote(`A suspect showing ${statusLabel(suspect.status).toLowerCase()} cannot be dismissed.`);
        return;
      }
      const id = suspect.asset_id;
      sendForCard<StatusChange>(id, `/api/orientation/${restoring ? "restore" : "dismiss"}`, restoring ? "Restore" : "Dismiss", (result) => {
        if (result.changed.includes(id)) {
          patch(id, restoring ? "pending" : "dismissed");
          setReview((previous) => drop(previous, [id]));
          setNote(restoring ? "Restored to pending." : "Dismissed. The dismissed filter can restore it.");
          return;
        }
        const shown = result.skipped.find((item) => item.asset_id === id)?.status ?? null;
        setNote(
          shown === null
            ? "Not changed: the photo is no longer in the queue."
            : shown === suspect.status
              ? "Not changed: the photo or its pair partner changed while the request was out. Try again once the queue is read again."
              : `Not changed: it shows ${statusLabel(shown).toLowerCase()} now.`,
        );
      });
    },
    [setReview, patch, refusedWhileBusy, sendForCard],
  );

  const onUnpair = useCallback(
    (suspect: Suspect) => {
      if (refusedWhileBusy(suspect)) return;
      const id = suspect.asset_id;
      sendForCard<UnpairResult>(id, "/api/orientation/unpair", "Unpair", (result) =>
        setNote(result.changed.includes(id) ? "Unpaired. Both copies show pending unless one has a fix, so this one can be turned." : "Not changed: it has no pair link now."),
      );
    },
    [refusedWhileBusy, sendForCard],
  );

  const onExplainUndo = useCallback((suspect: Suspect) => {
    const refused = suspect.undo?.refused ?? null;
    if (refused !== null) setNote(`Undo is refused. ${refused}`);
  }, []);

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

  const onKey = useCallback(
    (event: React.KeyboardEvent, index: number, suspect: Suspect) => {
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      const angle = angleForKey(event.key);
      if (angle !== null) {
        event.preventDefault();
        onPick(suspect, angle);
      } else if (event.key === "Enter") {
        event.preventDefault();
        onAccept(suspect);
      } else if (event.key === "d" || event.key === "D") {
        event.preventDefault();
        onDismiss(suspect);
      } else if (["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) {
        event.preventDefault();
        moveTo(moveFocus(rows, count, index, event.key as MoveKey));
      }
    },
    [onPick, onAccept, onDismiss, moveTo, rows, count],
  );
  const onFocus = useCallback((index: number) => setFocusIndex(index), [setFocusIndex]);

  const accepted = acceptedEntries(review);
  const sourceTotal = counts === null ? null : SOURCES.reduce((sum, source) => sum + counts.source[source], 0);
  const withCount = (label: string, value: number | undefined) => (value === undefined ? label : `${label} ${value}`);
  const focusRendered = items.some((item) => item.index === focusRow);
  const noMatch = total === 0;

  const viewSwitch = (
    <Segmented<OrientationView>
      label="View"
      value={view}
      onChange={setView}
      options={[
        { value: "suspects", label: "Suspects" },
        { value: "fixed", label: "Fixed photos" },
      ]}
    />
  );
  const runPanel = run !== null && <RunPanel key={run.run_id} run={run} externalUrl={externalUrl} onState={setRun} onClose={() => setRun(null)} />;

  if (view === "fixed") {
    return (
      <div className="flex h-full min-h-0 flex-col" data-testid="orientation-page">
        <FixedList lead={viewSwitch} panel={runPanel} status={status} externalUrl={externalUrl} refreshKey={version} runActive={runActive} />
        {help && <ShortcutHelp orientation onClose={() => setHelp(false)} />}
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="orientation-page">
      <div className="space-y-2 border-b border-line bg-panel px-3 py-2">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          {viewSwitch}
          <Segmented<SuspectSource | "all">
            label="Source"
            value={query.source ?? "all"}
            onChange={(value) => setQuery({ source: value === "all" ? null : value })}
            options={[
              { value: "all", label: withCount("All", sourceTotal ?? undefined) },
              ...SOURCES.map((source) => ({ value: source, label: withCount(sourceLabel(source), counts?.source[source]) })),
            ]}
          />
          <Segmented<SuspectStatus | "all">
            label="Status"
            value={query.status ?? "all"}
            onChange={(value) => setQuery({ status: value === "all" ? null : value })}
            options={[
              ...STATUSES.map((status) => ({ value: status, label: withCount(statusLabel(status), counts?.status[status]) })),
              { value: "all", label: withCount("All", sourceTotal ?? undefined) },
            ]}
          />
          <span className="flex items-center gap-2 text-sm">
            <span className="text-muted">Faces</span>
            <Segmented<FaceFilter> label="Faces" value={query.faces} onChange={(faces) => setQuery({ faces })} options={FACE_FILTERS} />
          </span>
          <button type="button" className={buttonClass} onClick={refresh}>
            Refresh
          </button>
          <p className="ml-auto text-sm tabular-nums" aria-live="polite">
            <span data-testid="suspect-count" className="font-semibold">
              {total !== null ? plural(total, "suspect", "suspects") : listing.error !== null ? "Suspects unavailable" : "Loading suspects"}
            </span>
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
          <OrientationSources onChanged={refresh} />
          <div className="ml-auto flex items-center gap-2 text-sm" data-testid="accepted-bar">
            <span data-testid="accepted-count" className="font-semibold tabular-nums">
              {plural(accepted.length, "turn", "turns")} accepted
            </span>
            <button type="button" className={buttonClass} disabled={accepted.length === 0} onClick={() => setReview((previous) => clearAccepted(previous))}>
              Clear
            </button>
            <button
              type="button"
              className={primaryClass}
              disabled={accepted.length === 0 || runActive}
              aria-describedby={runActive ? "apply-unavailable" : undefined}
              onClick={() => onApply(accepted)}
            >
              Apply {plural(accepted.length, "turn", "turns")}
            </button>
            {runActive && (
              <span id="apply-unavailable" className="text-xs text-muted">
                Wait until the run ends.
              </span>
            )}
          </div>
        </div>
        {note !== null && (
          <p role="status" data-testid="orientation-note" className="text-sm text-muted">
            {note}
          </p>
        )}
        {listing.error !== null && total !== null && (
          <p role="alert" data-testid="suspects-error" className="text-sm text-bad-fg">
            Some suspects could not be read ({listing.error}), so the grid may show an earlier read or empty places. Refresh to try again.
          </p>
        )}
      </div>
      {runPanel}
      <div className="relative min-h-0 flex-1">
        {listing.error !== null && total === null && (
          <div role="alert" className="m-6 max-w-xl rounded-lg border border-bad-fg bg-bad-bg p-4 text-sm text-bad-fg" data-testid="suspects-error">
            The suspects could not be loaded: {listing.error}
          </div>
        )}
        {noMatch && (
          <div className="flex h-full items-center justify-center p-6 text-center" data-testid="suspects-empty">
            <div className="max-w-md space-y-1">
              <h2 className="text-lg font-semibold">No suspect matches</h2>
              <p className="text-sm text-muted">Change the filters, or find suspects with a scan, a smart search, or an import.</p>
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
          onFocus={(event) => {
            if (event.target === event.currentTarget && count > 0) {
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
                        focused={index === focusIndex}
                        busy={busyIds.has(suspect.asset_id)}
                        externalUrl={externalUrl}
                        onPick={onPick}
                        onAccept={onAccept}
                        onDismiss={onDismiss}
                        onUndo={onUndo}
                        onExplainUndo={onExplainUndo}
                        onUnpair={onUnpair}
                        runActive={runActive}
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
      {help && <ShortcutHelp orientation onClose={() => setHelp(false)} />}
    </div>
  );
}
