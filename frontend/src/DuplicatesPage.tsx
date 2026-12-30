import { useCallback, useEffect, useLayoutEffect, useRef, useState, type MouseEvent as ReactMouseEvent } from "react";
import { ARROWS, Arrow, Kbd, LayoutSwitch, Progress, answerButton, refuseRepeat, useStoredLayout, type Layout } from "./answerParts";
import { DUPLICATES_EXPORT_URL, ApiError, detailText, answerDuplicate, assetUrl, findDuplicates, fullAssetUrl, immichLink, isAbort, isNotFound, messageOf, readDuplicateQueue, readDuplicates, stopDuplicates } from "./api";
import {
  EMPTY_MEMORY,
  PASS_MAX,
  QUEUE_LIMIT,
  QUEUE_MAX,
  REFILL_AT,
  answered,
  canPass,
  carded,
  currentPair,
  dropped,
  exportBlocked,
  filled,
  foundNothingNew,
  nextOpen,
  nextPair,
  pairKey,
  panStep,
  passedCount,
  placed,
  refilled,
  revisitNote,
  revisited,
  searchCompared,
  searchPhase,
  searchReading,
  skippedNote,
  stepBack,
  stepForward,
  stepNext,
  toggleZoom,
  uncarded,
  type DuplicatesMemory,
} from "./duplicates";
import type { Density } from "./CandidateGrid";
import DuplicateCard, { AnswerLine, CARD_WIDTHS, CHOICES, HOW_TO_ASK, MAYBE_REVISED, NOT_SETTLED, useStoredSize } from "./DuplicateCard";
import { CardSizeControl } from "./gridControls";
import { useSize, useZoomGestures } from "./hooks";
import { CheckIcon, ChevronLeftIcon, ChevronRightIcon } from "./icons";
import { cardRows, columnsFor, fitRect, moveFocus, type MoveKey } from "./logic";
import { shortId } from "./merge";
import { buttonClass } from "./Modal";
import PhotoAnalysis from "./PhotoAnalysis";
import ShortcutHelp from "./ShortcutHelp";
import type { DuplicateChoice, DuplicatePair, DuplicateResult, DuplicatesDocument } from "./types";
import ScanControls from "./ScanControls";
import { ACTION_TIMEOUT_MS, useScanRun } from "./useScanPoll";
import { FIT, panBy, placement, zoomAt, type Point, type View } from "./zoom";
import ZoomPicture from "./ZoomPicture";

const CARD_GAP = 8;
// Within this long of a move between the views, a second click is the tail of the press that made it.
const DOUBLE_CLICK_MS = 600;
// Within this long of a move of the cards that no scroll made up for, a pointer's press on one is not taken.
const SHIFT_MS = 600;
const HINT_MS = 4000;
// How long after a save is given up on its answer is still listened for.
const LATE_MS = 60_000;
const NOT_KNOWN = "Not known to be saved: the server did not answer. Press an answer again.";

const STILL_SAVING = "This answer is still being saved.";
const NOT_TAKEN_SAVING = "Not taken: this pair's answer is still being saved.";
const NOT_TAKEN_PICTURES = "Not taken: wait for both pictures to load.";

// Whether a failed request says nothing of what was stored: no reply, or a gateway's answer in the app's place.
const unheard = (error: unknown) => !(error instanceof ApiError) || ([502, 503, 504].includes(error.status) && error.detail === detailText(null, error.status));

// A press of an answer on its way to the server.
export interface Press {
  pair: DuplicatePair;
  choice: DuplicateChoice;
  // Pressed in One at a time, which then goes on from the pair.
  advance: boolean;
  // Pressed on a card, or on a pair opened from one, so its result waits for the grid's.
  hold: boolean;
  // Sends a confirmed answer once more, which leaves the pair's failure on screen.
  again?: boolean;
}

// An answer that was not stored.
export interface Unsaved {
  pair: DuplicatePair;
  text: string;
  // The server no longer proposes the pair.
  gone: boolean;
  // Its notice was dismissed. Its card stays marked.
  dismissed: boolean;
  // The page's own resend failed: the same answer is sent again, and the mark stays until one is confirmed.
  resent?: boolean;
}

// What the saves have come to, which a page mounted while one was under way has to hear of too.
export interface Saves {
  pending: readonly Press[];
  finished: number;
  // The requests given up on that are still open.
  open: number;
  failures: ReadonlyMap<string, Unsaved>;
  // The answers given up on that have had no reply.
  unconfirmed: ReadonlyMap<string, readonly DuplicateChoice[]>;
  // The pairs whose stored answer may have been changed by another one, which leaves them out of the export.
  doubtful: ReadonlySet<string>;
  // The pairs whose results the grid shows, and those no view shows yet.
  shown: ReadonlySet<string>;
  withheld: ReadonlySet<string>;
}

const NO_SAVES: Saves = { pending: [], finished: 0, open: 0, failures: new Map(), unconfirmed: new Map(), doubtful: new Set(), shown: new Set(), withheld: new Set() };

// One request for a pair.
interface Flight {
  press: Press;
  order: number;
  // The answers of older requests whose replies came after it was sent, so either may have been stored last.
  overtaken: DuplicateChoice[];
  // No longer waited for, with what it stored unknown.
  givenUp: boolean;
  replied: boolean;
  // No reply can come any more.
  lost: boolean;
}

// Every verdict waits until no card waits for an answer, since the queue's order would tell the last one.
function revealed(memory: DuplicatesMemory, saves: Saves): Saves | null {
  const answeredSet = new Set(memory.trail.filter((entry) => entry.result !== null).map((entry) => pairKey(entry.pair)));
  // A skip had no result to show, so what it is changed to waits like any new answer.
  const resulted = memory.trail.filter((entry) => entry.result !== null && entry.result.answer !== "skip").map((entry) => pairKey(entry.pair));
  if (memory.batch.length === 0 || !memory.batch.every((card) => answeredSet.has(pairKey(card)) || saves.failures.get(pairKey(card))?.gone)) return null;
  if (saves.withheld.size === 0 && resulted.every((key) => saves.shown.has(key))) return null;
  return { ...saves, shown: new Set([...saves.shown, ...resulted]), withheld: new Set() };
}

function without<T>(map: ReadonlyMap<string, T>, keys: Iterable<string>): ReadonlyMap<string, T> {
  const left = new Map(map);
  for (const key of keys) left.delete(key);
  return left;
}

export interface DuplicatesSession {
  memory: DuplicatesMemory;
  change: (update: (previous: DuplicatesMemory) => DuplicatesMemory) => void;
  saves: Saves;
  setSaves: (update: (previous: Saves) => Saves) => void;
  // Saves go one at a time, in the order of the presses.
  send: (press: Press) => void;
  // The presses not yet answered by the server, read at the moment of a new one.
  queued: () => readonly Press[];
  layout: Layout;
  setLayout: (layout: Layout) => void;
  size: Density;
  setSize: (size: Density) => void;
  // The grid's card in focus, by pair.
  focus: string | null;
  setFocus: (key: string | null) => void;
  // The card whose pair is open in One at a time, to return to.
  opened: string | null;
  setOpened: (key: string | null) => void;
}

// The app holds this above the page, so it outlives a visit to another page.
export function useDuplicatesSession(): DuplicatesSession {
  const [memory, change] = useState<DuplicatesMemory>(EMPTY_MEMORY);
  const [saves, setSaves] = useState<Saves>(NO_SAVES);
  const [layout, setLayout] = useStoredLayout("immichmerge.duplicatesLayout", "single");
  const [size, setSize] = useStoredSize("immichmerge.duplicatesCardSize");
  const [focus, setFocus] = useState<string | null>(null);
  const [opened, setOpened] = useState<string | null>(null);

  const showsSingle = useRef(true);
  useLayoutEffect(() => {
    showsSingle.current = layout === "single" || opened !== null;
  });

  const queue = useRef<readonly Press[]>([]);
  // Every request sent for each pair, and the newest one the server confirmed.
  const flights = useRef(new Map<string, Flight[]>());
  const held = useRef(new Map<string, Flight>());
  const sends = useRef(0);
  // The newest press whose answer stands as the last one.
  const lastTold = useRef(0);
  const queued = useCallback(() => queue.current, []);
  const send = useCallback((press: Press) => {
    function enqueue(wanted: Press): boolean {
      const key = pairKey(wanted.pair);
      if (queue.current.some((other) => pairKey(other.pair) === key)) return false;
      queue.current = [...queue.current, wanted];
      const pending = queue.current;
      setSaves((previous) => ({
        ...previous,
        pending,
        failures: wanted.again || previous.failures.get(key)?.resent ? previous.failures : without(previous.failures, [key]),
        withheld: wanted.hold && !previous.shown.has(key) ? new Set(previous.withheld).add(key) : previous.withheld,
      }));
      if (pending.length === 1) next();
      return true;
    }

    function next() {
      const sent = queue.current[0];
      const key = pairKey(sent.pair);
      const known = flights.current.get(key) ?? [];
      const outstanding = () => (flights.current.get(key) ?? []).filter((other) => other.givenUp && !other.replied).map((other) => other.press.choice);
      const flight: Flight = { press: sent, order: ++sends.current, overtaken: [], givenUp: false, replied: false, lost: false };
      flights.current.set(key, [...known, flight]);

      const settledBy = (previous: Saves): Pick<Saves, "unconfirmed"> => {
        const left = outstanding();
        return { unconfirmed: left.length === 0 ? without(previous.unconfirmed, [key]) : new Map(previous.unconfirmed).set(key, left) };
      };
      const doubt = () => setSaves((previous) => ({ ...previous, doubtful: new Set(previous.doubtful).add(key) }));
      // A lost save may have been handled on either side of another, which the server then marks as changed.
      const doubtLost = () => {
        const all = flights.current.get(key) ?? [];
        if (held.current.has(key) && all.some((gone) => gone.lost && all.some((other) => other.press.choice !== gone.press.choice))) doubt();
      };
      // Sends the confirmed answer again where an older request may have been stored over it.
      const repair = () => {
        const newest = held.current.get(key);
        if (newest === undefined || !newest.overtaken.some((choice) => choice !== newest.press.choice)) return;
        doubt();
        if (enqueue({ pair: sent.pair, choice: newest.press.choice, advance: false, hold: false, again: true })) newest.overtaken = [];
      };
      const ended = (failure: Unsaved | null) => {
        queue.current = queue.current.slice(1);
        const left = queue.current;
        setSaves((previous) => {
          const resent = previous.failures.get(key)?.resent === true;
          let after = previous.failures;
          if (failure === null) after = resent ? without(after, [key]) : after;
          else after = new Map(after).set(key, { ...failure, resent: (resent || sent.again === true) && !failure.gone });
          return { ...previous, ...settledBy(previous), pending: left, finished: previous.finished + 1, failures: after };
        });
        if (left.length > 0) next();
      };

      const cancel = new AbortController();
      let last: ReturnType<typeof setTimeout> | undefined;
      const patience = setTimeout(() => {
        flight.givenUp = true;
        last = setTimeout(() => cancel.abort(), LATE_MS);
        setSaves((previous) => ({ ...previous, open: previous.open + 1 }));
        ended({ pair: sent.pair, gone: false, dismissed: false, text: NOT_KNOWN });
        repair();
      }, ACTION_TIMEOUT_MS);
      // A reply, a refusal, or the abort ends the request.
      const settled = () => {
        clearTimeout(patience);
        clearTimeout(last);
        if (flight.givenUp) setSaves((previous) => ({ ...previous, open: previous.open - 1 }));
      };
      const stored = (result: DuplicateResult) => {
        flight.replied = true;
        const newest = held.current.get(key);
        const newer = newest !== undefined && newest.order > flight.order;
        if (!newer) held.current.set(key, flight);
        doubtLost();
        const latest = !sent.again && flight.order > lastTold.current;
        if (latest) lastTold.current = flight.order;
        if (!flight.givenUp) {
          const advance = sent.advance && showsSingle.current;
          change((previous) => answered(previous, result, sent.pair, advance, latest));
          ended(null);
        } else {
          const sentSince = (flights.current.get(key) ?? []).filter((other) => other.order > flight.order);
          for (const other of sentSince) other.overtaken.push(flight.press.choice);
          // It was stored after all. A newer press that failed keeps its message beside it.
          if (!newer) change((previous) => answered(previous, result, sent.pair, false, latest));
          setSaves((previous) => ({
            ...previous,
            ...settledBy(previous),
            finished: previous.finished + 1,
            failures: sentSince.length === 0 ? without(previous.failures, [key]) : previous.failures,
          }));
        }
        repair();
      };
      answerDuplicate(sent.pair, sent.choice, cancel.signal).then(
        (result) => {
          settled();
          stored(result);
        },
        (error: unknown) => {
          settled();
          if (flight.givenUp) {
            // A refusal says nothing was stored, where a lost connection says nothing at all.
            if (unheard(error)) {
              flight.lost = true;
              doubtLost();
              return;
            }
            flight.replied = true;
            setSaves((previous) => ({ ...previous, ...settledBy(previous), finished: previous.finished + 1 }));
            repair();
            return;
          }
          if (unheard(error)) {
            flight.givenUp = true;
            flight.lost = true;
            ended({ pair: sent.pair, gone: false, dismissed: false, text: NOT_KNOWN });
            doubtLost();
            repair();
            return;
          }
          flight.replied = true;
          // A newer engine or search dropped the pair, so keeping it on screen would hold the user there.
          const gone = isNotFound(error);
          const showing = showsSingle.current;
          const advance = sent.advance && showing;
          if (gone) change((previous) => dropped(previous, key, advance, showing));
          // The strip under the pair says it where One at a time drops the pair itself.
          ended({ pair: sent.pair, gone, dismissed: gone && advance, text: gone ? "That pair is no longer proposed, so nothing was saved." : `Saving the answer failed: ${messageOf(error)}` });
          if (!gone) repair();
        },
      );
    }

    enqueue(press);
  }, []);

  // A reload would lose an answer still on its way, so the browser asks first.
  const unsent = saves.pending.length > 0 || saves.open > 0;
  useEffect(() => {
    if (!unsent) return;
    const ask = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener("beforeunload", ask);
    return () => window.removeEventListener("beforeunload", ask);
  }, [unsent]);

  return { memory, change, saves, setSaves, send, queued, layout, setLayout, size, setSize, focus, setFocus, opened, setOpened };
}

interface PaneProps {
  label: string;
  assetId: string;
  size: [number, number];
  view: View;
  onView: (update: (previous: View) => View) => void;
  onLoaded: (assetId: string) => void;
  externalUrl: string | null;
  // What the user can do where the picture cannot be loaded.
  advice: string;
}

const cardElement = (key: string) => document.querySelector<HTMLElement>(`[data-card="${key}"]`);

// Whether less than half of a card's photos shows, after a scroll took them away.
function outOfView(card: HTMLElement | null, grid: HTMLElement | null): boolean {
  const photo = card?.querySelector("figure button");
  if (!photo || grid === null) return false;
  const box = photo.getBoundingClientRect();
  const frame = grid.getBoundingClientRect();
  const shown = Math.min(box.bottom, frame.bottom, window.innerHeight) - Math.max(box.top, frame.top, 0);
  return box.height > 0 && shown < Math.min(box.height, frame.height) / 2;
}

function Pane({ label, assetId, size, view, onView, onLoaded, externalUrl, advice }: PaneProps) {
  const [frame, setFrame] = useState<HTMLDivElement | null>(null);
  const [failed, setFailed] = useState(false);
  const box = useSize(frame);
  const fitted = fitRect(box.width, box.height, size[0], size[1]);
  const shown = { width: fitted.w, height: fitted.h };
  const drawn = placement(view, box, shown);
  const link = immichLink(externalUrl, `/photos/${encodeURIComponent(assetId)}`);
  const gestures = useZoomGestures(
    frame,
    (pointer: Point, factor: number) => onView((previous) => zoomAt(previous, box, shown, pointer, factor)),
    (dx, dy) => onView((previous) => panBy(previous, shown, dx, dy)),
  );

  return (
    <section aria-label={label} className="flex min-h-0 min-w-0 flex-col gap-1">
      <div className="flex flex-wrap items-baseline gap-x-3 text-sm">
        <h3 className="font-semibold">{label}</h3>
        <span className="text-muted tabular-nums" data-testid="pair-size">
          {size[0]} x {size[1]} pixels
        </span>
        {link !== null && (
          <a
            href={link}
            target="_blank"
            rel="noreferrer"
            title="Open this photo in Immich, in a new tab"
            className="rounded text-accent underline focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
          >
            Open in Immich
          </a>
        )}
      </div>
      <div
        ref={setFrame}
        data-testid="pair-frame"
        data-scale={view.scale.toFixed(2)}
        {...gestures}
        className={`relative min-h-56 flex-1 touch-none overflow-hidden rounded border border-line bg-raised ${view.scale > 1 ? "cursor-grab" : ""}`}
      >
        <ZoomPicture
          src={assetUrl(assetId)}
          fullSrc={fullAssetUrl(assetId)}
          drawnWidth={shown.width * view.scale}
          alt={`${label} of the pair`}
          draggable={false}
          onLoad={() => onLoaded(assetId)}
          onError={() => setFailed(true)}
          className="absolute max-w-none object-contain select-none"
          style={drawn}
        />
        {failed && (
          <p role="alert" className="absolute inset-x-0 top-0 bg-bad-bg px-3 py-2 text-sm text-bad-fg">
            This picture could not be loaded. {advice}
          </p>
        )}
      </div>
    </section>
  );
}

// Not atomic, and each line is keyed by what it says, so a line that stays is not read out again.
function AnswerStrip({ memory, withheld }: { memory: DuplicatesMemory; withheld: ReadonlySet<string> }) {
  const entry = revisited(memory);
  const { latest, gone } = memory;
  const last = latest !== null && (entry === null || pairKey(latest) !== pairKey(entry.pair)) ? latest : null;
  return (
    <div role="status" aria-atomic="false" className="flex min-w-0 flex-col gap-1 pl-2" data-testid="last-answer">
      {gone ? (
        <span>That pair is no longer proposed, so nothing was saved.</span>
      ) : (
        <>
          {entry !== null &&
            (entry.result === null ? (
              <div key={`own:${pairKey(entry.pair)}`} className="font-semibold" data-testid="own-answer">
                This pair is not answered yet.
              </div>
            ) : (
              <AnswerLine
                key={`own:${pairKey(entry.pair)}:${entry.result.answer}:${withheld.has(pairKey(entry.pair))}`}
                result={entry.result}
                held={withheld.has(pairKey(entry.pair))}
                label="This pair's answer"
                testId="own-answer"
              />
            ))}
          {last !== null && (
            <AnswerLine
              key={`last:${pairKey(last)}:${last.answer}:${withheld.has(pairKey(last))}`}
              result={last}
              held={withheld.has(pairKey(last))}
              label="Last answer"
              testId="latest-answer"
              className={entry === null ? "" : "border-t border-line pt-1 text-muted"}
            />
          )}
        </>
      )}
    </div>
  );
}

interface Props {
  externalUrl: string | null;
  session?: DuplicatesSession;
}

export default function DuplicatesPage({ externalUrl, session }: Props) {
  const own = useDuplicatesSession();
  const { memory, change, saves, setSaves, send, queued, layout, setLayout, size, setSize, focus, setFocus, opened, setOpened } = session ?? own;
  const { pending, finished, failures, unconfirmed, doubtful, shown, withheld } = saves;
  const saving = pending.length > 0;
  const grid = layout === "grid" && opened === null;
  const [help, setHelp] = useState(false);
  const scan = useScanRun<DuplicatesDocument>({
    read: readDuplicates,
    stop: stopDuplicates,
    stopLabel: "Stopping the search",
    reading: searchReading,
  });
  const { data: doc, running, starting, start, refresh } = scan;

  const pair = currentPair(memory);
  const key = pair === null ? "" : pairKey(pair);
  const entry = revisited(memory);
  const passed = passedCount(memory);
  const upcoming = nextPair(memory);

  const onScreen = grid ? "grid" : key;
  const [shownKey, setShownKey] = useState(onScreen);
  const [view, setView] = useState<View>(FIT);
  const [loaded, setLoaded] = useState<readonly string[]>([]);
  if (shownKey !== onScreen) {
    setShownKey(onScreen);
    setView(FIT);
    setLoaded([]);
  }
  const held = failures.get(key);
  const saveFailure = held !== undefined && !held.dismissed ? held : null;
  useEffect(() => {
    if (finished > 0) refresh();
  }, [finished, refresh]);
  const onLoaded = useCallback((assetId: string) => setLoaded((previous) => [...previous, assetId]), []);
  const seen = pair !== null && loaded.includes(pair.first) && loaded.includes(pair.second);

  const cards = memory.batch;
  const cardKeys = cards.map(pairKey);
  const tabKey = focus !== null && cardKeys.includes(focus) ? focus : (cardKeys[0] ?? null);
  const entries = new Map(memory.trail.map((item) => [pairKey(item.pair), item]));
  const [cardPictures, setCardPictures] = useState<ReadonlySet<string>>(new Set());
  const [notices, setNotices] = useState<ReadonlyMap<string, string>>(new Map());
  // An object, so the same words said again last as long again.
  const [hinted, setHinted] = useState<{ text: string } | null>(null);
  const hint = hinted?.text ?? null;
  const setHint = useCallback((text: string | null) => setHinted(text === null ? null : { text }), []);
  useEffect(() => {
    if (hinted === null) return;
    const timer = setTimeout(() => setHinted(null), HINT_MS);
    return () => clearTimeout(timer);
  }, [hinted]);
  const [more, setMore] = useState(0);
  const [gridElement, setGridElement] = useState<HTMLDivElement | null>(null);
  const { width } = useSize(gridElement);
  const columns = width > 0 ? columnsFor(width, CARD_WIDTHS[size], CARD_GAP) : 1;
  const [header, setHeader] = useState<HTMLDivElement | null>(null);
  const shifted = useRef(Number.NEGATIVE_INFINITY);
  useLayoutEffect(() => {
    if (header === null || gridElement === null) return;
    let height = header.offsetHeight;
    const observer = new ResizeObserver(() => {
      const by = header.offsetHeight - height;
      if (by === 0) return;
      height += by;
      const before = gridElement.scrollTop;
      gridElement.scrollTop = before + by;
      if (Math.abs(gridElement.scrollTop - before - by) >= 1) shifted.current = Date.now();
    });
    observer.observe(header);
    return () => observer.disconnect();
  }, [header, gridElement]);
  const onCardPicture = useCallback((cardKey: string, assetId: string) => setCardPictures((previous) => new Set(previous).add(`${cardKey}:${assetId}`)), []);
  const cardSeen = (card: DuplicatePair) => cardPictures.has(`${pairKey(card)}:${card.first}`) && cardPictures.has(`${pairKey(card)}:${card.second}`);

  // A card's notice goes when what it says stops being true.
  const stale = cards.filter((card) => {
    const cardKey = pairKey(card);
    const notice = notices.get(cardKey);
    if (notice === NOT_TAKEN_PICTURES) return cardSeen(card);
    return (notice === STILL_SAVING || notice === NOT_TAKEN_SAVING) && !pending.some((press) => pairKey(press.pair) === cardKey);
  });
  if (stale.length > 0) setNotices((previous) => without(previous, stale.map(pairKey)));

  // The time of the last move between the views, for the second click of a double click.
  const switched = useRef(0);
  // The card to take the focus once it is on screen, or the one Tab reaches where `key` is null.
  const wantedFocus = useRef<{ key: string | null; scroll: boolean } | null>({ key: null, scroll: true });
  const tabRef = useRef(tabKey);
  useLayoutEffect(() => {
    tabRef.current = tabKey;
  });
  const focusCard = (cardKey: string, scroll: boolean) => {
    setFocus(cardKey);
    const element = cardElement(cardKey);
    if (element === null) {
      wantedFocus.current = { key: cardKey, scroll };
      return;
    }
    element.focus({ preventScroll: true });
    if (scroll) element.scrollIntoView?.({ block: "nearest" });
  };
  useEffect(() => {
    const wanted = wantedFocus.current;
    const cardKey = wanted?.key ?? tabKey;
    if (!grid || wanted === null || cardKey === null) return;
    const element = cardElement(cardKey);
    if (element === null || document.querySelector('[aria-modal="true"]') || document.activeElement?.closest("input, textarea, select")) return;
    element.focus({ preventScroll: true });
    if (wanted.scroll) element.scrollIntoView?.({ block: "nearest" });
    wantedFocus.current = null;
  });
  // A press of the user's own says where the focus goes, so nothing still waiting moves it.
  useEffect(() => {
    const let_be = () => {
      wantedFocus.current = null;
    };
    window.addEventListener("keydown", let_be, true);
    window.addEventListener("pointerdown", let_be, true);
    return () => {
      window.removeEventListener("keydown", let_be, true);
      window.removeEventListener("pointerdown", let_be, true);
    };
  }, []);

  const clearNotice = (cardKey: string) => setNotices((previous) => without(previous, [cardKey]));
  const forget = (dropKeys: Iterable<string>) => setSaves((previous) => ({ ...previous, failures: without(previous.failures, dropKeys) }));
  const isOpen = (card: DuplicatePair) => {
    const cardKey = pairKey(card);
    return (entries.get(cardKey)?.result ?? null) === null && !failures.get(cardKey)?.gone && !queued().some((press) => pairKey(press.pair) === cardKey);
  };
  const open = (card: DuplicatePair) => {
    const cardKey = pairKey(card);
    if (failures.get(cardKey)?.gone) return;
    switched.current = Date.now();
    change((previous) => placed(previous, card));
    setFocus(cardKey);
    setOpened(cardKey);
  };

  const answerCard = (card: DuplicatePair, choice: DuplicateChoice, pointer: boolean) => {
    const cardKey = pairKey(card);
    // A press by pointer leaves the focus on its card, and a key moves it on to the next unanswered one.
    if (pointer) focusCard(cardKey, false);
    const note = (text: string) => setNotices((previous) => new Map(previous).set(cardKey, text));
    const goOn = () => {
      clearNotice(cardKey);
      if (pointer) return;
      const next = nextOpen(cards.length, cardKeys.indexOf(cardKey), (index) => isOpen(cards[index]));
      focusCard(next < 0 ? cardKey : cardKeys[next], true);
    };
    if (failures.get(cardKey)?.gone) return;
    const sending = queued().find((press) => pairKey(press.pair) === cardKey);
    if (sending !== undefined) {
      note(sending.choice === choice ? STILL_SAVING : NOT_TAKEN_SAVING);
      return;
    }
    if (entries.get(cardKey)?.result?.answer === choice && !unconfirmed.has(cardKey) && !failures.get(cardKey)?.resent) {
      setHint(null);
      forget([cardKey]);
      goOn();
      return;
    }
    // A repeat of the stored answer was given with the pictures on screen.
    if (choice !== "skip" && entries.get(cardKey)?.result?.answer !== choice && !cardSeen(card)) {
      note(NOT_TAKEN_PICTURES);
      return;
    }
    setHint(null);
    send({ pair: card, choice, advance: false, hold: (entries.get(cardKey)?.result?.answer ?? "skip") === "skip" });
    goOn();
  };

  const [queueRead, setQueueRead] = useState<{ wanted: string; error: string | null } | null>(null);
  const backToGrid = () => {
    switched.current = Date.now();
    wantedFocus.current = { key: opened, scroll: true };
    setFocus(opened);
    setOpened(null);
    setCardPictures(new Set());
    setQueueRead(null);
  };
  const changeLayout = (next: Layout) => {
    if (opened !== null) {
      if (next === "grid") backToGrid();
      else {
        setOpened(null);
        setLayout("single");
      }
      return;
    }
    if (next === layout) return;
    setQueueRead(null);
    if (next === "grid") {
      if (pair !== null) {
        change((previous) => carded(previous, pair));
        setFocus(key);
      }
      setCardPictures(new Set());
      wantedFocus.current = { key: pair === null ? null : key, scroll: true };
    } else {
      const focused = cards.find((card) => pairKey(card) === tabKey);
      if (focused !== undefined && !failures.get(pairKey(focused))?.gone) change((previous) => placed(previous, focused));
    }
    setLayout(next);
  };

  // A card that is finished with leaves at "Show more pairs", and one whose answer was not stored stays.
  const finishedCards = new Set(
    cardKeys.filter((cardKey) => failures.get(cardKey)?.gone || ((entries.get(cardKey)?.result ?? null) !== null && !failures.has(cardKey) && !pending.some((press) => pairKey(press.pair) === cardKey))),
  );
  const showMore = () => {
    if (finishedCards.size === 0) return;
    const first = cards.find((card) => !finishedCards.has(pairKey(card)) && isOpen(card));
    const firstKey = first === undefined ? null : pairKey(first);
    wantedFocus.current = { key: firstKey, scroll: true };
    setFocus(firstKey);
    change((previous) => uncarded(previous, finishedCards));
    forget(finishedCards);
    setNotices((previous) => without(previous, finishedCards));
    setMore((previous) => previous + 1);
  };

  const [retry, setRetry] = useState(0);
  const low = memory.queue.length <= REFILL_AT;
  // A change of any of these can mean there are pairs the held queue lacks.
  const wanted = doc === null ? null : [doc.run, doc.done, doc.state, low, memory.queue.length === 0 ? [doc.waiting, memory.back === 0] : "", passed, finished, retry, grid, more].join("|");
  // The server lists the passed pairs among the waiting ones, so the read reaches past them.
  const limit = Math.min(QUEUE_MAX, QUEUE_LIMIT + passed);
  useEffect(() => {
    if (wanted === null) return;
    const controller = new AbortController();
    readDuplicateQueue(limit, controller.signal).then(
      ({ pairs }) => {
        change((previous) => {
          const next = refilled(previous, pairs);
          return grid ? filled(next, pairs) : next;
        });
        setQueueRead({ wanted, error: null });
      },
      (failure: unknown) => {
        if (!isAbort(failure)) setQueueRead({ wanted, error: `Reading the pairs failed: ${messageOf(failure)}` });
      },
    );
    return () => controller.abort();
  }, [wanted, limit, grid, change]);

  // Until the grid's read of the queue lands, its cards may be only some of those waiting.
  const readThrough = grid && wanted !== null && queueRead?.wanted === wanted && queueRead.error === null;
  useLayoutEffect(() => {
    if (readThrough) setSaves((previous) => revealed(memory, previous) ?? previous);
  }, [readThrough, memory, saves, setSaves]);

  const answer = (choice: DuplicateChoice) => {
    if (pair === null || queued().length > 0) return;
    // The stored answer again sends nothing, so it moves on even past a picture that cannot be loaded.
    if (entry?.result?.answer === choice && !unconfirmed.has(key) && !failures.get(key)?.resent) {
      forget([key]);
      change(stepForward);
      return;
    }
    if (choice !== "skip" && entry?.result?.answer !== choice && !seen) return;
    send({ pair, choice, advance: true, hold: opened !== null && (entry?.result?.answer ?? "skip") === "skip" });
  };
  const move = (step: (previous: DuplicatesMemory) => DuplicatesMemory) => {
    if (queued().length === 0) change(step);
  };
  // A press on a disabled arrow goes nowhere, so it must leave a save's error on screen.
  const earliest = memory.back >= memory.trail.length;
  const nothingAhead = memory.back === 0 && !canPass(memory);
  const back = () => {
    if (!earliest) move(stepBack);
  };
  const forward = () => {
    if (!nothingAhead) move(stepNext);
  };

  const closeHelp = () => {
    setHelp(false);
    if (grid) wantedFocus.current = { key: null, scroll: false };
  };
  const gridKey = (event: KeyboardEvent, target: HTMLElement) => {
    if (event.shiftKey) return;
    const inside = target.closest<HTMLElement>("[data-card]")?.dataset.card ?? null;
    if (ARROWS[event.key] !== undefined) {
      if (tabKey === null) return;
      event.preventDefault();
      if (inside === null) {
        focusCard(tabKey, true);
        return;
      }
      const next = moveFocus(cardRows(cards.length, columns), cards.length, cardKeys.indexOf(inside), event.key as MoveKey);
      focusCard(cardKeys[next], true);
      return;
    }
    if (event.repeat) return;
    const pressed = event.key.toLowerCase();
    const choice = CHOICES.find((item) => item.key.toLowerCase() === pressed);
    if (choice === undefined && pressed !== "z") return;
    event.preventDefault();
    // The answer is for the card the focus is in, never for one the focus does not show.
    const card = cards.find((item) => pairKey(item) === inside);
    if (card === undefined) {
      if (tabKey !== null) setHint("No card has the focus, so nothing was done. Press an arrow key or a card first.");
    } else if (outOfView(cardElement(pairKey(card)), gridElement)) {
      cardElement(pairKey(card))?.scrollIntoView?.({ block: "nearest" });
      setHint("Nothing was done, since the focused card was out of view. Press the key again.");
    } else if (choice === undefined) open(card);
    else answerCard(card, choice.choice, false);
  };
  const keys = useRef<(event: KeyboardEvent) => void>(() => undefined);
  useLayoutEffect(() => {
    keys.current = (event) => {
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      if (help) {
        if (event.key === "Escape" || event.key === "?") {
          event.preventDefault();
          closeHelp();
        }
        return;
      }
      const target = event.target instanceof HTMLElement ? event.target : document.body;
      if (target.closest("input, textarea, select, [contenteditable=true]")) return;
      if (document.querySelector('[aria-modal="true"]')) return;
      if (event.key === "?") {
        event.preventDefault();
        setHelp(true);
        return;
      }
      if (grid) {
        gridKey(event, target);
        return;
      }
      if (event.key === "Escape" && opened !== null) {
        event.preventDefault();
        backToGrid();
        return;
      }
      if (event.shiftKey || pair === null) {
        if (!event.shiftKey && !event.repeat && (event.key.toLowerCase() === "b" || event.key === "ArrowLeft")) back();
        return;
      }
      const arrow = ARROWS[event.key];
      if (arrow !== undefined) {
        if (view.scale > 1) {
          event.preventDefault();
          setView((previous) => panStep(previous, ...arrow));
          return;
        }
        if (arrow[0] === 0) return;
        event.preventDefault();
        if (event.repeat) return;
        if (arrow[0] < 0) back();
        else forward();
        return;
      }
      if (event.repeat) return;
      const pressed = event.key.toLowerCase();
      const choice = CHOICES.find((item) => item.key.toLowerCase() === pressed);
      if (choice !== undefined) answer(choice.choice);
      else if (pressed === "b") back();
      else if (pressed === "z") setView(toggleZoom);
      else return;
      event.preventDefault();
    };
  });
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => keys.current(event);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const find = () => start(findDuplicates, "Finding pairs");

  const blocked = exportBlocked(doc);
  const skipped = doc === null ? "" : skippedNote(doc.skipped);
  // Whether an answer given up on, and not yet replied to, differs from the one shown.
  const unsettled = (cardKey: string, choice: DuplicateChoice | undefined) => choice !== undefined && (unconfirmed.get(cardKey)?.some((other) => other !== choice) ?? false);
  // A later save's failure says nothing of an older one, which the server may still have stored.
  const told = (cardKey: string, failure: Unsaved) => (unconfirmed.has(cardKey) && !failure.gone && failure.text !== NOT_KNOWN ? `${failure.text.replace(/\.$/, "")}. An earlier answer may have been stored.` : failure.text);
  const note = entry === null ? null : unsettled(key, entry.result?.answer) ? NOT_SETTLED : doubtful.has(key) && !entry.revised ? MAYBE_REVISED : revisitNote(entry, withheld.has(key));
  const advice = entry?.result == null || entry.result.answer === "skip" ? "Skip the pair." : "Press the same answer again to move on.";
  const nextTitle = saving
    ? "An answer is being saved"
    : memory.back > 0
      ? memory.back === 1 && memory.queue.length === 0
        ? "Leave this pair, changing nothing (Right)"
        : "Go to the newer pair, changing nothing (Right)"
      : !nothingAhead
        ? "Go to the next pair and leave this one waiting (Right)"
        : passed >= PASS_MAX
          ? `${PASS_MAX} pairs are passed over. Answer or skip this one to go on.`
          : "No other pair is waiting";
  const answeredSome = doc !== null && doc.same + doc.different + doc.skip > 0;
  const emptyText =
    doc === null
      ? "Reading the duplicate search..."
      : running
        ? "Finding pairs. The first one appears here as soon as it is queued."
        : doc.waiting > 0 || queueRead?.wanted !== wanted
          ? "Reading the pairs..."
          : answeredSome
            ? foundNothingNew(doc)
              ? "The search found no new pair, and every earlier one is answered."
              : "Every proposed pair is answered. Another search proposes others."
            : doc.state === "idle"
              ? "No pairs yet. Press Find pairs to propose some."
              : doc.state === "failed"
                ? "The search failed, so there are no pairs to answer."
                : "The search found no pair to answer.";

  const untold = [...failures].filter(([failedKey, failure]) => !failure.dismissed && (grid || failedKey !== key));
  const unsaved = untold.length > 0 && (
    <ul className="max-h-24 space-y-1 overflow-y-auto" data-testid="unsaved">
      {untold.map(([failedKey, failure]) => (
        <li key={failedKey} className="flex flex-wrap items-center gap-2">
          <span role="alert" className="text-bad-fg">
            Photos {shortId(failure.pair.first)} and {shortId(failure.pair.second)}: {told(failedKey, failure)}
          </span>
          {!failure.gone && (
            <button
              type="button"
              className={`${buttonClass} aria-disabled:opacity-60`}
              aria-disabled={saving}
              title={saving ? "An answer is being saved" : "Go to this pair"}
              onClick={() => {
                move((previous) => placed(previous, failure.pair));
              }}
            >
              Show that pair
            </button>
          )}
          <button type="button" className={buttonClass} title="Hide this message" onClick={() => dismiss(failedKey, failure)}>
            Dismiss
          </button>
        </li>
      ))}
    </ul>
  );
  const skippedLine = skipped !== "" && (
    <p className="text-muted" data-testid="duplicates-skipped">
      {skipped}
    </p>
  );
  const readFailed = queueRead?.error != null && (
    <div className="flex flex-wrap items-center gap-3">
      <p role="alert" className="text-bad-fg">
        {queueRead.error}
      </p>
      <button type="button" className={buttonClass} title="Read the waiting pairs again" onClick={() => setRetry((previous) => previous + 1)}>
        Retry
      </button>
    </div>
  );
  const [named, setNamed] = useState<string | null>(null);
  const namedAt = Math.max(0, untold.findIndex(([failedKey]) => failedKey === named));
  const notice = untold[namedAt];
  // Each press of it goes on to the next notice, and the line names the one it went to.
  const showNext = () => {
    const [nextKey, failure] = untold[notice[0] === named ? (namedAt + 1) % untold.length : namedAt];
    setNamed(nextKey);
    change((previous) => carded(previous, failure.pair));
    focusCard(nextKey, true);
  };
  const dismiss = (failedKey: string, failure: Unsaved) => setSaves((previous) => ({ ...previous, failures: new Map(previous.failures).set(failedKey, { ...failure, dismissed: true }) }));
  const gridLine =
    notice !== undefined ? (
      <div className="flex min-w-0 items-center gap-2" data-testid="unsaved">
        <span role="alert" className="line-clamp-3 min-w-0 text-xs leading-4 text-bad-fg sm:line-clamp-2 sm:text-sm" title={`Photos ${shortId(notice[1].pair.first)} and ${shortId(notice[1].pair.second)}: ${told(...notice)}`}>
          {untold.length > 1 && `${namedAt + 1} of ${untold.length} not saved. `}Photos {shortId(notice[1].pair.first)} and {shortId(notice[1].pair.second)}: {told(...notice)}
        </span>
        <button type="button" className={`${buttonClass} shrink-0`} title="Go to this pair, and from it to the next one not saved" onClick={showNext}>
          Show that pair
        </button>
        <button type="button" className={`${buttonClass} shrink-0`} title="Hide this message" onClick={() => dismiss(...notice)}>
          Dismiss
        </button>
      </div>
    ) : queueRead?.error != null ? (
      <p role="alert" className="line-clamp-2 min-w-0 leading-4 text-bad-fg" title={queueRead.error}>
        {queueRead.error}
      </p>
    ) : (
      <p className="min-w-0 truncate text-muted" data-testid="duplicates-skipped" title={skipped}>
        {skipped}
      </p>
    );
  const nothing = (
    <>
      <p className="text-sm text-muted" data-testid="duplicates-empty">
        {emptyText}
      </p>
      {!running && answeredSome && doc.waiting === 0 && (
        <button type="button" className={buttonClass} disabled={starting} title="Run another search, which proposes pairs not yet asked about" onClick={find}>
          Find more pairs
        </button>
      )}
    </>
  );
  const progress = doc !== null && <Progress noun="Pairs" done={doc.same + doc.different + doc.skip} left={doc.waiting} note={running ? ", and more are being found" : ""} />;

  // A pointer's press on a control outside the cards hands the focus back to one, so the keys keep working.
  const focusBack = (event: ReactMouseEvent) => {
    const pressed = event.target instanceof Element ? event.target.closest("button, a") : null;
    if (!grid || event.detail === 0 || pressed === null || pressed.closest("[data-card]") !== null) return;
    setTimeout(() => {
      if (tabRef.current !== null && !document.querySelector('[aria-modal="true"]')) cardElement(tabRef.current)?.focus({ preventScroll: true });
    });
  };
  // The second click of a double click that changed the view lands on whatever now stands there.
  const ignoreStrayPress = (event: ReactMouseEvent) => {
    const second = event.detail > 1 && Date.now() - switched.current < DOUBLE_CLICK_MS;
    const moved = grid && event.detail > 0 && Date.now() - shifted.current < SHIFT_MS && event.target instanceof Element && event.target.closest("[data-card]") !== null;
    if (!second && !moved) return;
    event.preventDefault();
    event.stopPropagation();
    if (moved) setHint("The cards had just moved, so that press was not taken. Press again.");
  };

  return (
    <div className="flex h-full min-h-0 flex-col overflow-y-auto" data-testid="duplicates-page" onClickCapture={ignoreStrayPress} onClick={focusBack}>
      <div ref={setHeader} className="shrink-0">
        <div className="border-b border-line bg-panel px-3 py-2 text-sm">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
            <LayoutSwitch value={grid ? "grid" : "single"} onChange={changeLayout} noun="pair" />
            {opened !== null && (
              <button type="button" className={buttonClass} title="Return to the card this pair was opened from (Esc)" onClick={backToGrid}>
                Back to the grid
              </button>
            )}
            {grid && <CardSizeControl value={size} onChange={setSize} noun="pair" />}
            <PhotoAnalysis className="min-w-0 flex-1 basis-96" />
          </div>
        </div>
        <div className="space-y-1 border-b border-line bg-panel px-3 py-2 text-sm">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
            <h2 className="sr-only">Duplicates</h2>
            <ScanControls
              id="duplicates"
              label="Duplicate search"
              name="search"
              startLabel="Find pairs"
              titles={{ start: "Propose pairs of photos that may be copies. It reads Immich and changes nothing in it.", stop: "Stop the running search. The pairs it found stay." }}
              scan={scan}
              onStart={find}
              phase={searchPhase}
              done={searchCompared}
              counts={(shown) => `${shown.queued} queued`}
              countsId="duplicates-queued"
              progressLabel="Pairs compared"
              className="min-w-0"
            />
            <div className="ml-auto flex flex-wrap items-center gap-x-3 gap-y-2">
              {doc !== null && (
                <dl className="flex flex-wrap gap-x-3 tabular-nums" data-testid="duplicates-counts">
                  {(
                    [
                      ["Waiting", doc.waiting],
                      ["Same", doc.same],
                      ["Different", doc.different],
                      ["Skipped", doc.skip],
                      ["Revised", doc.revised],
                    ] as const
                  ).map(([name, count]) => (
                    <div key={name} className="flex gap-1">
                      <dt className="text-muted">{name}</dt>
                      <dd data-testid={`count-${name.toLowerCase()}`}>{count}</dd>
                    </div>
                  ))}
                </dl>
              )}
              {blocked === null ? (
                <a href={DUPLICATES_EXPORT_URL} download className={buttonClass} title="Download the answered pairs as JSON Lines. Skipped and changed answers are left out.">
                  Export
                </a>
              ) : (
                <button type="button" className={buttonClass} disabled title={blocked}>
                  Export
                </button>
              )}
              <button type="button" className={buttonClass} title="Show the keyboard shortcuts (?)" onClick={() => setHelp(true)}>
                Keys
              </button>
            </div>
          </div>
          {!grid && skippedLine}
          {!grid && readFailed}
        </div>
      </div>

      {grid ? (
        <>
          <div ref={setGridElement} className="min-h-72 flex-1 overflow-y-auto p-3" data-testid="duplicate-grid">
            {cards.length === 0 ? (
              <div className="space-y-3">{nothing}</div>
            ) : (
              <div className="grid items-start gap-2" style={{ gridTemplateColumns: `repeat(${columns}, minmax(0, 1fr))` }}>
                {cards.map((card, index) => {
                  const cardKey = pairKey(card);
                  const failure = failures.get(cardKey);
                  return (
                    <DuplicateCard
                      key={cardKey}
                      pair={card}
                      number={index + 1}
                      tabStop={cardKey === tabKey}
                      entry={entries.get(cardKey) ?? null}
                      pending={pending.find((press) => pairKey(press.pair) === cardKey)?.choice ?? null}
                      failure={failure === undefined ? null : told(cardKey, failure)}
                      gone={failure?.gone ?? false}
                      notice={notices.get(cardKey) ?? null}
                      doubtful={doubtful.has(cardKey)}
                      unsettled={unsettled(cardKey, entries.get(cardKey)?.result?.answer)}
                      held={!shown.has(cardKey)}
                      seen={cardSeen(card)}
                      onLoaded={onCardPicture}
                      onFocus={(focused) => {
                        setFocus(focused);
                        setHint(null);
                      }}
                      onAnswer={answerCard}
                      onOpen={open}
                    />
                  );
                })}
              </div>
            )}
          </div>
          <div className="h-40 shrink-0 overflow-hidden border-t border-line bg-panel px-3 py-2 text-sm sm:h-24" data-testid="grid-bar">
            <div className="flex h-12 items-center gap-2 sm:h-9">
              <p role="status" className={hint === null ? "sr-only" : "line-clamp-2 min-w-0 leading-4"} title={hint ?? undefined} data-testid="grid-hint">
                {hint}
              </p>
              {hint === null && gridLine}
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-2 sm:flex-nowrap">
              <span className="min-w-0 flex-1 text-xs leading-4 font-semibold sm:flex-none sm:text-sm">{HOW_TO_ASK}</span>
              <button
                type="button"
                className={`${answerButton} shrink-0`}
                aria-disabled={finishedCards.size === 0}
                title={finishedCards.size === 0 ? "No card here is answered yet" : "Take the answered cards away and show the next waiting pairs"}
                onKeyDown={refuseRepeat}
                onClick={showMore}
              >
                Show more pairs
              </button>
              {queueRead?.error != null && (
                <button type="button" className={`${buttonClass} shrink-0`} title={queueRead.error} onClick={() => setRetry((previous) => previous + 1)}>
                  Retry
                </button>
              )}
              <div className="flex w-full min-w-0 justify-end text-right text-xs leading-4 sm:w-auto sm:flex-1 xl:text-sm [&_progress]:hidden xl:[&_progress]:inline-block">{progress}</div>
            </div>
          </div>
        </>
      ) : (
        <>
          <div className="flex flex-1 gap-2 p-2">
            <Arrow label="Previous pair" shortcuts="B ArrowLeft" title={saving ? "An answer is being saved" : earliest ? "There is no earlier pair" : "Reopen the previous pair (B, Left)"} disabled={saving || earliest} onPress={back}>
              <ChevronLeftIcon className="h-7 w-7" />
            </Arrow>
            {pair === null ? (
              <div className="min-w-0 flex-1 space-y-3 p-2">{nothing}</div>
            ) : (
              <div className="grid min-w-0 flex-1 grid-cols-1 gap-3 py-1 md:auto-rows-fr md:grid-cols-2" data-testid="pair" data-pair={key}>
                <Pane key={`${key}:first`} label="Photo A" assetId={pair.first} size={pair.first_size} view={view} onView={setView} onLoaded={onLoaded} externalUrl={externalUrl} advice={advice} />
                <Pane key={`${key}:second`} label="Photo B" assetId={pair.second} size={pair.second_size} view={view} onView={setView} onLoaded={onLoaded} externalUrl={externalUrl} advice={advice} />
              </div>
            )}
            <Arrow label="Next pair" shortcuts="ArrowRight" title={nextTitle} disabled={saving || nothingAhead} onPress={forward}>
              <ChevronRightIcon className="h-7 w-7" />
            </Arrow>
          </div>
          {upcoming !== null &&
            [upcoming.first, upcoming.second].map((assetId) => <img key={assetId} src={assetUrl(assetId)} alt="" aria-hidden="true" data-testid="preload" className="hidden" />)}

          <div className="space-y-2 border-t border-line bg-panel px-3 py-2 text-sm" data-testid="answer-bar">
            {note !== null && <p data-testid="revisit-note">{note}</p>}
            {unsaved}
            {pending.some((press) => !press.advance) && <p data-testid="grid-saving">Other answers are still being saved, so no press is taken here until they are.</p>}
            {saveFailure !== null && (
              <p role="alert" className="text-bad-fg" data-testid="answer-error">
                {told(key, saveFailure)}
              </p>
            )}
            <div className="flex flex-wrap items-center gap-2">
              <span className="mr-1 font-semibold">{HOW_TO_ASK}</span>
              {CHOICES.map(({ choice, label, key: letter, title }) => {
                const marked = entry?.result?.answer === choice;
                const waiting = choice !== "skip" && !seen && !marked;
                return (
                  <button
                    key={choice}
                    type="button"
                    className={answerButton}
                    aria-disabled={pair === null || saving || waiting}
                    aria-pressed={entry?.result == null ? undefined : marked}
                    aria-keyshortcuts={letter}
                    title={saving ? "An answer is being saved" : pair !== null && waiting ? "Wait for both pictures to load" : title}
                    onKeyDown={refuseRepeat}
                    onClick={() => answer(choice)}
                  >
                    {marked && <CheckIcon />}
                    {label}
                    <Kbd>{letter}</Kbd>
                  </button>
                );
              })}
              <button
                type="button"
                className={answerButton}
                aria-disabled={pair === null}
                aria-keyshortcuts="Z"
                title="Toggle between the whole photos and zoomed (Z). The wheel zooms and a drag moves both photos."
                onClick={() => pair !== null && setView(toggleZoom)}
              >
                Zoom
                <Kbd>Z</Kbd>
              </button>
              <AnswerStrip memory={memory} withheld={withheld} />
              {progress}
            </div>
          </div>
        </>
      )}
      {help && <ShortcutHelp duplicates grid={grid} onClose={closeHelp} />}
    </div>
  );
}
