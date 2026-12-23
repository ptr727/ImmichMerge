import { useCallback, useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type MutableRefObject, type PointerEvent as ReactPointerEvent } from "react";
import {
  DUPLICATES_EXPORT_URL,
  answerDuplicate,
  duplicateImageUrl,
  findDuplicates,
  immichLink,
  isAbort,
  isNotFound,
  messageOf,
  readDuplicateQueue,
  readDuplicates,
  stopDuplicates,
} from "./api";
import {
  EMPTY_MEMORY,
  FIT,
  QUEUE_LIMIT,
  REFILL_AT,
  answered,
  currentPair,
  dropped,
  exportBlocked,
  foundNothingNew,
  nextPair,
  pairKey,
  panBy,
  panStep,
  placement,
  refilled,
  revisited,
  searchPhase,
  skippedNote,
  stepBack,
  stepForward,
  toggleZoom,
  zoomAt,
  type Answered,
  type DuplicatesMemory,
  type View,
} from "./duplicates";
import { useSize } from "./hooks";
import { CheckIcon } from "./icons";
import { fitRect } from "./logic";
import { buttonClass } from "./Modal";
import ShortcutHelp from "./ShortcutHelp";
import type { DuplicateChoice, DuplicatesDocument } from "./types";
import { useScanPoll } from "./useScanPoll";

// What the saves have come to, which a page mounted while one was under way has to hear of too.
export interface Saves {
  saving: boolean;
  finished: number;
  failure: { key: string; text: string } | null;
}

export interface DuplicatesSession {
  memory: DuplicatesMemory;
  change: (update: (previous: DuplicatesMemory) => DuplicatesMemory) => void;
  saves: Saves;
  setSaves: (update: (previous: Saves) => Saves) => void;
  busyRef: MutableRefObject<boolean>;
}

// The app holds this above the page, so it outlives a visit to another page.
export function useDuplicatesSession(): DuplicatesSession {
  const [memory, change] = useState<DuplicatesMemory>(EMPTY_MEMORY);
  const [saves, setSaves] = useState<Saves>({ saving: false, finished: 0, failure: null });
  const busyRef = useRef(false);
  return { memory, change, saves, setSaves, busyRef };
}

const answerButton =
  `${buttonClass} inline-flex items-center gap-2 aria-disabled:cursor-not-allowed aria-disabled:opacity-60 aria-pressed:ring-2 aria-pressed:ring-accent`;

const CHOICES: { choice: DuplicateChoice; label: string; key: string; title: string }[] = [
  { choice: "same", label: "Same", key: "S", title: "The two photos are the same photo (S)" },
  { choice: "different", label: "Different", key: "D", title: "The two photos are different photos (D)" },
  { choice: "skip", label: "Skip", key: "K", title: "Leave this pair out, without saying which it is (K)" },
];

const ANSWER_LABELS: Record<DuplicateChoice, string> = { same: "Same", different: "Different", skip: "Skipped" };

const ARROWS: Record<string, [number, number]> = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };

function Kbd({ children }: { children: string }) {
  return <kbd className="rounded border border-line bg-surface px-1 font-mono text-xs">{children}</kbd>;
}

// A held Enter or Space would press the focused button over and over.
const refuseRepeat = (event: ReactKeyboardEvent) => {
  if (event.repeat) event.preventDefault();
};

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

function Pane({ label, assetId, size, view, onView, onLoaded, externalUrl, advice }: PaneProps) {
  const [frame, setFrame] = useState<HTMLDivElement | null>(null);
  const [failed, setFailed] = useState(false);
  const box = useSize(frame);
  const fitted = fitRect(box.width, box.height, size[0], size[1]);
  const shown = { width: fitted.w, height: fitted.h };
  const drawn = placement(view, box, shown);
  const drag = useRef<{ x: number; y: number } | null>(null);
  const link = immichLink(externalUrl, `/photos/${encodeURIComponent(assetId)}`);

  // React's wheel listener is passive, so it cannot keep the page from scrolling.
  useEffect(() => {
    if (frame === null) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const bounds = frame.getBoundingClientRect();
      const pointer = { x: event.clientX - bounds.left, y: event.clientY - bounds.top };
      onView((previous) => zoomAt(previous, box, { width: fitted.w, height: fitted.h }, pointer, Math.exp(-event.deltaY * 0.002)));
    };
    frame.addEventListener("wheel", onWheel, { passive: false });
    return () => frame.removeEventListener("wheel", onWheel);
  }, [frame, box, fitted.w, fitted.h, onView]);

  const startDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    drag.current = { x: event.clientX, y: event.clientY };
    event.currentTarget.setPointerCapture?.(event.pointerId);
  };
  const moveDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    const from = drag.current;
    if (from === null) return;
    drag.current = { x: event.clientX, y: event.clientY };
    onView((previous) => panBy(previous, shown, event.clientX - from.x, event.clientY - from.y));
  };
  const endDrag = () => {
    drag.current = null;
  };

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
        onPointerDown={startDrag}
        onPointerMove={moveDrag}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
        className={`relative min-h-56 flex-1 touch-none overflow-hidden rounded border border-line bg-raised ${view.scale > 1 ? "cursor-grab" : ""}`}
      >
        <img
          src={duplicateImageUrl(assetId)}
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

function LastAnswer({ entry, again }: { entry: Answered; again: boolean }) {
  const { result } = entry;
  return (
    <>
      <span className="font-semibold">
        {again ? "This pair's answer" : "Last answer"}: {ANSWER_LABELS[result.answer]}
      </span>
      {result.category !== null && <span>Kind: {result.category}</span>}
      {Object.entries(result.verdicts ?? {}).map(([engine, verdict]) => (
        <span key={engine} className="tabular-nums">
          {engine} engine: {verdict.outcome}, score {verdict.score.toFixed(2)}
        </span>
      ))}
    </>
  );
}

function revisitNote(entry: Answered): string | null {
  if (entry.revised) return "This answer was changed, so the pair is left out of the export.";
  if (entry.result.answer === "skip") return null;
  return "Changing this answer keeps the new one, but leaves the pair out of the export, since the engines' verdicts have been shown.";
}

interface Props {
  externalUrl: string | null;
  session?: DuplicatesSession;
}

export default function DuplicatesPage({ externalUrl, session }: Props) {
  const own = useDuplicatesSession();
  const { memory, change, saves, setSaves, busyRef } = session ?? own;
  const { saving, finished, failure } = saves;
  const [stopAsked, setStopAsked] = useState(false);
  const [stoppedRun, setStoppedRun] = useState<string | null>(null);
  const [help, setHelp] = useState(false);
  const { data: doc, error: pollError, actionError, acting, act, refresh } = useScanPoll<DuplicatesDocument>({
    read: readDuplicates,
    isRunning: (next) => next.state === "running",
    ended: (before, next) => before.state === "running" && next.state !== "running",
    onChanged: () => undefined,
  });

  const pair = currentPair(memory);
  const key = pair === null ? "" : pairKey(pair);
  const entry = revisited(memory);
  const last = entry ?? memory.trail[memory.trail.length - 1] ?? null;
  const upcoming = nextPair(memory);

  const [shownKey, setShownKey] = useState(key);
  const [view, setView] = useState<View>(FIT);
  const [loaded, setLoaded] = useState<readonly string[]>([]);
  if (shownKey !== key) {
    setShownKey(key);
    setView(FIT);
    setLoaded([]);
  }
  const saveError = failure !== null && failure.key === key ? failure.text : null;
  useEffect(() => {
    if (finished > 0) refresh();
  }, [finished, refresh]);
  const onLoaded = useCallback((assetId: string) => setLoaded((previous) => [...previous, assetId]), []);
  const seen = pair !== null && loaded.includes(pair.first) && loaded.includes(pair.second);

  const [retry, setRetry] = useState(0);
  const [queueRead, setQueueRead] = useState<{ wanted: string; error: string | null } | null>(null);
  const low = memory.queue.length <= REFILL_AT;
  // A change of any of these can mean there are pairs the held queue lacks.
  const wanted = doc === null ? null : [doc.run, doc.done, doc.state, low, memory.queue.length === 0 ? doc.waiting : "", finished, retry].join("|");
  useEffect(() => {
    if (wanted === null) return;
    const controller = new AbortController();
    readDuplicateQueue(QUEUE_LIMIT, controller.signal).then(
      ({ pairs }) => {
        change((previous) => refilled(previous, pairs));
        setQueueRead({ wanted, error: null });
      },
      (failure: unknown) => {
        if (!isAbort(failure)) setQueueRead({ wanted, error: `Reading the pairs failed: ${messageOf(failure)}` });
      },
    );
    return () => controller.abort();
  }, [wanted, change]);

  const answer = (choice: DuplicateChoice) => {
    if (pair === null || busyRef.current) return;
    // The stored answer again sends nothing, so it moves on even past a picture that cannot be loaded.
    if (entry !== null && entry.result.answer === choice) {
      change(stepForward);
      return;
    }
    if (choice !== "skip" && !seen) return;
    busyRef.current = true;
    setSaves((previous) => ({ ...previous, saving: true, failure: null }));
    const ended = (failed: Saves["failure"]) => {
      busyRef.current = false;
      setSaves((previous) => ({ saving: false, finished: previous.finished + 1, failure: failed }));
    };
    answerDuplicate(pair, choice).then(
      (result) => {
        change((previous) => answered(previous, result));
        ended(null);
      },
      (error: unknown) => {
        // A newer engine or search dropped the pair, so keeping it on screen would hold the user there.
        const gone = isNotFound(error);
        if (gone) change(dropped);
        ended(gone ? null : { key, text: `Saving the answer failed: ${messageOf(error)}` });
      },
    );
  };
  const back = () => {
    if (busyRef.current) return;
    setSaves((previous) => ({ ...previous, failure: null }));
    change(stepBack);
  };

  const keys = useRef<(event: KeyboardEvent) => void>(() => undefined);
  useLayoutEffect(() => {
    keys.current = (event) => {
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
        return;
      }
      if (event.shiftKey || pair === null) {
        if (!event.shiftKey && !event.repeat && event.key.toLowerCase() === "b") back();
        return;
      }
      const arrow = ARROWS[event.key];
      if (arrow !== undefined) {
        if (view.scale === 1) return;
        event.preventDefault();
        setView((previous) => panStep(previous, ...arrow));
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

  const running = doc?.state === "running";
  const stopping = running && ((acting && stopAsked) || (stoppedRun !== null && doc.run === stoppedRun));
  const starting = acting && !stopAsked;
  const find = () => {
    setStopAsked(false);
    void act(findDuplicates, "Finding pairs", true);
  };
  const stop = () => {
    setStopAsked(true);
    const call = async () => {
      const accepted = await stopDuplicates();
      setStoppedRun(accepted.run);
      return accepted;
    };
    void act(call, "Stopping the search", false);
  };

  const blocked = exportBlocked(doc);
  const skipped = doc === null ? "" : skippedNote(doc.skipped);
  const note = entry === null ? null : revisitNote(entry);
  const advice = entry === null || entry.result.answer === "skip" ? "Skip the pair." : "Press the same answer again to move on.";
  const answeredSome = doc !== null && doc.same + doc.different + doc.skip > 0;
  const emptyText =
    doc === null
      ? "Reading the duplicate search..."
      : running
        ? "Finding pairs. The first one appears here as soon as it is compared."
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

  return (
    <div className="flex h-full min-h-0 flex-col overflow-y-auto" data-testid="duplicates-page">
      <div className="space-y-1 border-b border-line bg-panel px-3 py-2 text-sm">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <h2 className="sr-only">Duplicates</h2>
          <button
            type="button"
            className={buttonClass}
            disabled={running || starting}
            title={
              starting
                ? "The search is being started"
                : running
                  ? "A search is already running"
                  : "Propose pairs of photos that may be copies. It reads Immich and changes nothing in it."
            }
            onClick={find}
          >
            Find pairs
          </button>
          <button
            type="button"
            className={buttonClass}
            disabled={!running || stopping}
            title={stopping ? "The stop was requested and the search is finishing its current step" : running ? "Stop the running search. The pairs it found stay." : "No search is running"}
            onClick={stop}
          >
            Stop
          </button>
          <span role="status" className="text-muted" data-testid="duplicates-state">
            {starting ? "Starting" : stopping ? "Stopping" : doc === null ? "" : searchPhase(doc)}
          </span>
          {running && doc.total > 0 && <progress aria-label="Pairs compared" value={doc.done} max={doc.total} className="w-40" />}
          {doc !== null && (
            <dl className="ml-auto flex flex-wrap gap-x-3 tabular-nums" data-testid="duplicates-counts">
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
        {skipped !== "" && (
          <p className="text-muted" data-testid="duplicates-skipped">
            {skipped}
          </p>
        )}
        {doc?.error != null && (
          <p role="alert" className="text-bad-fg" data-testid="duplicates-error">
            {doc.error}
          </p>
        )}
        {[actionError, pollError].map(
          (message) =>
            message !== null && (
              <p key={message} role="alert" className="text-bad-fg">
                {message}
              </p>
            ),
        )}
        {queueRead?.error != null && (
          <div className="flex flex-wrap items-center gap-3">
            <p role="alert" className="text-bad-fg">
              {queueRead.error}
            </p>
            <button type="button" className={buttonClass} title="Read the waiting pairs again" onClick={() => setRetry((previous) => previous + 1)}>
              Retry
            </button>
          </div>
        )}
      </div>

      {pair === null ? (
        <div className="min-h-0 flex-1 space-y-3 p-4">
          <p className="text-sm text-muted" data-testid="duplicates-empty">
            {emptyText}
          </p>
          {!running && answeredSome && doc.waiting === 0 && (
            <button type="button" className={buttonClass} disabled={starting} title="Run another search, which proposes pairs not yet asked about" onClick={find}>
              Find more pairs
            </button>
          )}
        </div>
      ) : (
        <div className="grid flex-1 grid-cols-1 gap-3 p-3 md:min-h-0 md:auto-rows-fr md:grid-cols-2" data-testid="pair" data-pair={key}>
          <Pane key={`${key}:first`} label="Photo A" assetId={pair.first} size={pair.first_size} view={view} onView={setView} onLoaded={onLoaded} externalUrl={externalUrl} advice={advice} />
          <Pane key={`${key}:second`} label="Photo B" assetId={pair.second} size={pair.second_size} view={view} onView={setView} onLoaded={onLoaded} externalUrl={externalUrl} advice={advice} />
        </div>
      )}
      {upcoming !== null &&
        [upcoming.first, upcoming.second].map((assetId) => <img key={assetId} src={duplicateImageUrl(assetId)} alt="" aria-hidden="true" data-testid="preload" className="hidden" />)}

      <div className="space-y-2 border-t border-line bg-panel px-3 py-2 text-sm" data-testid="answer-bar">
        {note !== null && <p data-testid="revisit-note">{note}</p>}
        {saveError !== null && (
          <p role="alert" className="text-bad-fg" data-testid="answer-error">
            {saveError}
          </p>
        )}
        <div className="flex flex-wrap items-center gap-2">
          {CHOICES.map(({ choice, label, key: letter, title }) => {
            const marked = entry?.result.answer === choice;
            const waiting = choice !== "skip" && !seen && !marked;
            return (
              <button
                key={choice}
                type="button"
                className={answerButton}
                aria-disabled={pair === null || saving || waiting}
                aria-pressed={entry === null ? undefined : marked}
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
            aria-disabled={saving || memory.back >= memory.trail.length}
            aria-keyshortcuts="B"
            title={memory.back >= memory.trail.length ? "There is no earlier pair" : "Reopen the previous pair (B)"}
            onKeyDown={refuseRepeat}
            onClick={back}
          >
            Back
            <Kbd>B</Kbd>
          </button>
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
          <div role="status" className="flex flex-wrap gap-x-3 pl-2" data-testid="last-answer">
            {memory.gone ? <span>That pair is no longer proposed, so nothing was saved.</span> : last !== null && <LastAnswer entry={last} again={entry !== null} />}
          </div>
        </div>
      </div>
      {help && <ShortcutHelp duplicates onClose={() => setHelp(false)} />}
    </div>
  );
}
