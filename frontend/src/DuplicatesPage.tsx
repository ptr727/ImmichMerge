import { useCallback, useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type MutableRefObject, type ReactNode } from "react";
import {
  DUPLICATES_EXPORT_URL,
  answerDuplicate,
  assetUrl,
  findDuplicates,
  fullAssetUrl,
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
  PASS_MAX,
  QUEUE_LIMIT,
  QUEUE_MAX,
  REFILL_AT,
  answered,
  canPass,
  currentPair,
  dropped,
  exportBlocked,
  foundNothingNew,
  nextPair,
  pairKey,
  panStep,
  passedCount,
  refilled,
  revisited,
  searchPhase,
  skippedNote,
  stepBack,
  stepForward,
  stepNext,
  toggleZoom,
  type DuplicatesMemory,
  type Seen,
} from "./duplicates";
import { useSize, useZoomGestures } from "./hooks";
import { CheckIcon, ChevronLeftIcon, ChevronRightIcon } from "./icons";
import { fitRect } from "./logic";
import { buttonClass } from "./Modal";
import PhotoAnalysis from "./PhotoAnalysis";
import ShortcutHelp from "./ShortcutHelp";
import type { DuplicateChoice, DuplicateResult, DuplicatesDocument } from "./types";
import { useScanRun } from "./useScanPoll";
import { FIT, panBy, placement, zoomAt, type Point, type View } from "./zoom";
import ZoomPicture from "./ZoomPicture";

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

function AnswerLine({ result, label, testId, className = "" }: { result: DuplicateResult; label: string; testId: string; className?: string }) {
  return (
    <div className={`flex flex-wrap gap-x-3 ${className}`} data-testid={testId}>
      <span className="font-semibold">
        {label}: {ANSWER_LABELS[result.answer]}
      </span>
      {result.category !== null && <span>Kind: {result.category}</span>}
      {Object.entries(result.verdicts ?? {}).map(([engine, verdict]) => (
        <span key={engine} className="tabular-nums">
          {engine} engine: {verdict.outcome}, score {verdict.score.toFixed(2)}
        </span>
      ))}
    </div>
  );
}

// Not atomic, and each line is keyed by what it says, so a line that stays is not read out again.
function AnswerStrip({ memory }: { memory: DuplicatesMemory }) {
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
              <AnswerLine key={`own:${pairKey(entry.pair)}:${entry.result.answer}`} result={entry.result} label="This pair's answer" testId="own-answer" />
            ))}
          {last !== null && (
            <AnswerLine
              key={`last:${pairKey(last)}:${last.answer}`}
              result={last}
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

interface ArrowProps {
  label: string;
  shortcuts: string;
  title: string;
  disabled: boolean;
  onPress: () => void;
  children: ReactNode;
}

// As tall as the pair, with the chevron held in view where the stacked photos scroll.
function Arrow({ label, shortcuts, title, disabled, onPress, children }: ArrowProps) {
  return (
    <button
      type="button"
      className={`${buttonClass} flex w-10 shrink-0 flex-col items-center px-0 aria-disabled:cursor-not-allowed aria-disabled:opacity-40`}
      aria-label={label}
      aria-disabled={disabled}
      aria-keyshortcuts={shortcuts}
      title={title}
      onKeyDown={refuseRepeat}
      onClick={onPress}
    >
      <span className="sticky top-4 bottom-4 my-auto">{children}</span>
    </button>
  );
}

function Progress({ doc, running }: { doc: DuplicatesDocument; running: boolean }) {
  const done = doc.same + doc.different + doc.skip;
  const total = done + doc.waiting;
  if (total === 0) return null;
  return (
    <div className="ml-auto flex flex-wrap items-center gap-2 tabular-nums" data-testid="answer-progress">
      <progress aria-label="Pairs answered" value={done} max={total} className="w-40" />
      <span>
        {done} of {total} answered, {doc.waiting} left{running ? ", and more are being found" : ""}
      </span>
    </div>
  );
}

function revisitNote(entry: Seen): string | null {
  if (entry.revised) return "This answer was changed, so the pair is left out of the export.";
  if (entry.result === null || entry.result.answer === "skip") return null;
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
  const [help, setHelp] = useState(false);
  const { data: doc, error: pollError, actionError, running, starting, stopping, start, stop, refresh } = useScanRun<DuplicatesDocument>({
    read: readDuplicates,
    stop: stopDuplicates,
    stopLabel: "Stopping the search",
  });

  const pair = currentPair(memory);
  const key = pair === null ? "" : pairKey(pair);
  const entry = revisited(memory);
  const passed = passedCount(memory);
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
  const wanted = doc === null ? null : [doc.run, doc.done, doc.state, low, memory.queue.length === 0 ? [doc.waiting, memory.back === 0] : "", passed, finished, retry].join("|");
  // The server lists the passed pairs among the waiting ones, so the read reaches past them.
  const limit = Math.min(QUEUE_MAX, QUEUE_LIMIT + passed);
  useEffect(() => {
    if (wanted === null) return;
    const controller = new AbortController();
    readDuplicateQueue(limit, controller.signal).then(
      ({ pairs }) => {
        change((previous) => refilled(previous, pairs));
        setQueueRead({ wanted, error: null });
      },
      (failure: unknown) => {
        if (!isAbort(failure)) setQueueRead({ wanted, error: `Reading the pairs failed: ${messageOf(failure)}` });
      },
    );
    return () => controller.abort();
  }, [wanted, limit, change]);

  const answer = (choice: DuplicateChoice) => {
    if (pair === null || busyRef.current) return;
    // The stored answer again sends nothing, so it moves on even past a picture that cannot be loaded.
    if (entry?.result?.answer === choice) {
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
        if (gone) change((previous) => dropped(previous, key));
        ended(gone ? null : { key, text: `Saving the answer failed: ${messageOf(error)}` });
      },
    );
  };
  const move = (step: (previous: DuplicatesMemory) => DuplicatesMemory) => {
    if (busyRef.current) return;
    setSaves((previous) => ({ ...previous, failure: null }));
    change(step);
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
  const note = entry === null ? null : revisitNote(entry);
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
      <div className="border-b border-line bg-panel px-3 py-2 text-sm">
        <PhotoAnalysis />
      </div>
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
          {running && doc !== null && doc.total > 0 && <progress aria-label="Pairs compared" value={doc.done} max={doc.total} className="w-40" />}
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

      <div className="flex flex-1 gap-2 p-2">
        <Arrow label="Previous pair" shortcuts="B ArrowLeft" title={saving ? "An answer is being saved" : earliest ? "There is no earlier pair" : "Reopen the previous pair (B, Left)"} disabled={saving || earliest} onPress={back}>
          <ChevronLeftIcon className="h-7 w-7" />
        </Arrow>
        {pair === null ? (
          <div className="min-w-0 flex-1 space-y-3 p-2">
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
        {saveError !== null && (
          <p role="alert" className="text-bad-fg" data-testid="answer-error">
            {saveError}
          </p>
        )}
        <div className="flex flex-wrap items-center gap-2">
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
          <AnswerStrip memory={memory} />
          {doc !== null && <Progress doc={doc} running={running} />}
        </div>
      </div>
      {help && <ShortcutHelp duplicates onClose={() => setHelp(false)} />}
    </div>
  );
}
