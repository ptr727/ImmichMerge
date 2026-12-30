// The Orientation tab's one-at-a-time view: one suspect in its four turns, or in one, with its answers under it.
import { useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type MouseEvent as ReactMouseEvent, type PointerEvent as ReactPointerEvent } from "react";
import { Arrow, Kbd, Progress, answerButton, refuseRepeat } from "./answerParts";
import { fullAssetUrl, immichLink, suspectImageUrl } from "./api";
import { panStep, toggleZoom } from "./duplicates";
import { useSize, useZoomGestures } from "./hooks";
import { CheckIcon, ChevronLeftIcon, ChevronRightIcon } from "./icons";
import { fitRect } from "./logic";
import { plural } from "./merge";
import { buttonClass } from "./Modal";
import {
  ANGLES,
  SETTLING_TITLE,
  acceptPlan,
  angleForKey,
  canTurn,
  describeEdits,
  describeSuspect,
  formatConfidence,
  keyForAngle,
  otherTurns,
  photoLabel,
  rotation,
  shownAngle,
  sourceLabel,
  statusLabel,
  suspectActions,
  type AcceptedEntry,
  type Review,
  type SuspectHandlers,
} from "./SuspectCard";
import type { Suspect, SuspectQuery, Turn } from "./types";
import {
  advance,
  canStepBack,
  clearError,
  currentSeen,
  fromTurned,
  listedIndex,
  refreshSeen,
  search,
  stepBack,
  stepNext,
  toTurned,
  walkFor,
  walkProgress,
  type Pages,
  type SeekMode,
  type Walk,
} from "./walk";
import { FIT, panBy, placement, zoomAt, type Point, type View } from "./zoom";
import ZoomPicture from "./ZoomPicture";

const AHEAD = 40;
// A press that moved further than this dragged the photo, and picks nothing.
const DRAG_SLACK = 4;
const ARROWS: Record<string, [number, number]> = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };

type Size = { width: number; height: number };
type Held = { key: string; view: View; natural: Size | null; loaded: boolean; failed: boolean };

interface TileProps {
  suspect: Suspect;
  angle: 0 | Turn;
  natural: Size;
  view: View;
  onView: (update: (previous: View) => View) => void;
  onNatural: (size: Size) => void;
  picked: boolean;
  turnable: boolean;
  // Why the photo cannot be answered yet, or null once it can.
  waiting: string | null;
  busy: boolean;
  other: string | undefined;
  onPick: () => void;
  onLoaded: () => void;
  onFailed: () => void;
  failed: boolean;
}

function Tile({ suspect, angle, natural, view, onView, onNatural, picked, turnable, waiting, busy, other, onPick, onLoaded, onFailed, failed }: TileProps) {
  const [frame, setFrame] = useState<HTMLDivElement | null>(null);
  const pressed = useRef<Point | null>(null);
  const box = useSize(frame);
  const sideways = angle === 90 || angle === 270;
  const footprint = sideways ? { width: natural.height, height: natural.width } : natural;
  const fitted = fitRect(box.width, box.height, footprint.width, footprint.height);
  const shown = { width: fitted.w, height: fitted.h };
  const drawn = placement(toTurned(view, angle), box, shown);
  // The picture is laid out unturned and turned about its middle, so its sides are swapped where the turn is a quarter.
  const width = sideways ? drawn.height : drawn.width;
  const height = sideways ? drawn.width : drawn.height;
  const style: CSSProperties = { left: drawn.left + (drawn.width - width) / 2, top: drawn.top + (drawn.height - height) / 2, width, height, transform: rotation(angle) };
  const change = (move: (turned: View) => View) => onView((previous) => fromTurned(move(toTurned(previous, angle)), angle));
  const gestures = useZoomGestures(
    frame,
    (pointer: Point, factor: number) => change((turned) => zoomAt(turned, box, shown, pointer, factor)),
    (dx, dy) => change((turned) => panBy(turned, shown, dx, dy)),
  );
  const proposed = angle !== 0 && angle === suspect.proposed_turn;
  return (
    <div
      ref={setFrame}
      role="button"
      tabIndex={-1}
      aria-pressed={picked}
      aria-disabled={!turnable || waiting !== null}
      aria-label={angle === 0 ? "Current picture (key 1)" : `Turn ${angle}° clockwise (key ${keyForAngle(angle)})`}
      title={turnable && waiting !== null ? waiting : busy ? SETTLING_TITLE : !turnable ? "Only a pending suspect can be turned" : angle === 0 ? "1: the current picture" : `${keyForAngle(angle)}: turn ${angle}° clockwise`}
      data-testid="turn-tile"
      data-angle={angle}
      data-scale={view.scale.toFixed(2)}
      {...gestures}
      onPointerDown={(event: ReactPointerEvent<HTMLDivElement>) => {
        pressed.current = { x: event.clientX, y: event.clientY };
        gestures.onPointerDown(event);
      }}
      onClick={(event) => {
        const from = pressed.current;
        pressed.current = null;
        if (from !== null && Math.hypot(event.clientX - from.x, event.clientY - from.y) > DRAG_SLACK) return;
        onPick();
      }}
      className={`relative min-h-0 min-w-0 touch-none overflow-hidden rounded bg-raised outline-none ${view.scale > 1 ? "cursor-grab" : ""}`}
    >
      <ZoomPicture
        src={suspectImageUrl(suspect)}
        fullSrc={fullAssetUrl(suspect.asset_id, { edited: suspect.edits.length > 0, edits_key: suspect.edits_fingerprint })}
        drawnWidth={width}
        alt=""
        draggable={false}
        onLoad={(event) => {
          const { naturalWidth, naturalHeight } = event.currentTarget;
          if (naturalWidth > 0 && naturalHeight > 0) onNatural({ width: naturalWidth, height: naturalHeight });
          onLoaded();
        }}
        onError={onFailed}
        className={`absolute max-w-none object-contain select-none ${angle !== 0 && !turnable ? "opacity-50" : ""}`}
        style={style}
      />
      {/* Drawn over the pictures, whose full one would cover a ring on the frame. */}
      {picked && <span aria-hidden="true" className="pointer-events-none absolute inset-0 rounded ring-4 ring-accent ring-inset" />}
      <span className="absolute top-1 left-1 rounded bg-black/75 px-1.5 py-px text-xs leading-4 font-semibold text-white tabular-nums">
        {keyForAngle(angle)}
        <span className="font-normal"> {angle === 0 ? "as is" : `${angle}°`}</span>
      </span>
      {proposed && (
        <span data-testid="proposed-mark" className="absolute right-1 bottom-1 rounded bg-accent px-1.5 py-px text-xs leading-4 font-semibold text-on-accent">
          Proposed
        </span>
      )}
      {other !== undefined && (
        <span data-testid="other-mark" className="absolute right-1 bottom-1 rounded border border-accent bg-black/75 px-1.5 text-xs leading-4 font-semibold text-white">
          {other}
        </span>
      )}
      {failed && (
        <p role="alert" className="absolute inset-x-0 top-7 bg-bad-bg px-2 py-1 text-xs text-bad-fg">
          This picture could not be loaded, so it cannot be answered here.
        </p>
      )}
    </div>
  );
}

interface Listing {
  total: number | null;
  pages: Pages;
  readVersion: number;
  ensure: (first: number, last: number, ahead?: number) => void;
}

export interface OneAtATimeProps extends Omit<SuspectHandlers, "onAccept" | "onCannotTell"> {
  walk: Walk;
  setWalk: (update: (previous: Walk) => Walk) => void;
  listing: Listing;
  query: SuspectQuery;
  filterKey: string;
  start: number;
  review: Review;
  accepted: readonly AcceptedEntry[];
  // Whether a photo still has no answer, read at the moment of the call.
  isOpen: (suspect: Suspect) => boolean;
  busyIds: ReadonlySet<string>;
  runBlock: string | null;
  externalUrl: string | null;
  note: string | null;
  // Each says whether it answered the photo, which is when the view goes on.
  onPick: (suspect: Suspect, angle: 0 | Turn) => void;
  onAccept: (suspect: Suspect) => boolean;
  onDismiss: (suspect: Suspect) => boolean;
  onCannotTell: (suspect: Suspect) => boolean;
}

export default function OneAtATime(props: OneAtATimeProps) {
  const { setWalk, listing, query, filterKey, start, review, accepted, isOpen, busyIds, runBlock, externalUrl, note } = props;
  const walk = walkFor(props.walk, filterKey);
  const { total, pages, readVersion, ensure } = listing;
  const mode: SeekMode = query.status === "pending" ? "open" : "any";
  const current = currentSeen(walk);
  const suspect = current?.suspect ?? null;
  const id = suspect?.asset_id ?? null;

  const unstarted = props.walk.key !== filterKey || (walk.seek === null && walk.trail.length === 0);
  useEffect(() => {
    if (unstarted) setWalk((previous) => ({ ...walkFor(previous, filterKey), seek: mode, from: start }));
  }, [unstarted, filterKey, mode, start, setWalk]);

  useEffect(() => setWalk((previous) => refreshSeen(previous, pages)), [pages, setWalk]);

  const open = (item: Suspect) => item.status === "pending" && !busyIds.has(item.asset_id) && review.get(item.asset_id)?.accepted !== true;
  const ready = total !== null && readVersion >= walk.hold;
  const found = walk.seek !== null && ready ? search(walk, pages, total, open, walk.seek) : null;
  useEffect(() => {
    if (found?.kind === "found") setWalk((previous) => (previous.seek === null ? previous : { ...previous, seek: null, trail: [...previous.trail, found.seen], at: previous.trail.length }));
    else if (found?.kind === "load") ensure(found.index, found.index);
  });

  // The photo that Next would show, when it is not one already seen.
  const ahead = current !== null && walk.at === walk.trail.length - 1 && total !== null ? search(walk, pages, total, open, mode) : null;
  const aheadIndex = ahead?.kind === "load" ? ahead.index : null;
  const listed = id === null ? null : listedIndex(pages, id);
  useEffect(() => {
    if (listed !== null) ensure(listed, listed, AHEAD);
    if (aheadIndex !== null) ensure(aheadIndex, aheadIndex);
  }, [ensure, listed, aheadIndex]);
  const upcoming = current !== null && walk.at < walk.trail.length - 1 ? walk.trail[walk.at + 1].suspect : ahead?.kind === "found" ? ahead.seen.suspect : null;

  const entry = id === null ? undefined : review.get(id);
  const lead: 0 | Turn = entry?.turn ?? suspect?.proposed_turn ?? 0;

  const [alone, setAlone] = useState(false);
  const shownKey = suspect === null ? "" : `${suspect.asset_id}:${suspect.edits_fingerprint}`;
  const fresh = (key: string): Held => ({ key, view: FIT, natural: null, loaded: false, failed: false });
  const [held, setHeld] = useState<Held>(() => fresh(shownKey));
  if (held.key !== shownKey) setHeld(fresh(shownKey));
  const settle = (patch: Partial<Held>) => setHeld((previous) => (previous.key === shownKey ? { ...previous, ...patch } : previous));
  const loaded = held.key === shownKey && held.loaded;
  const failed = held.key === shownKey && held.failed;
  // An answer is ground truth, so none is taken on a photo nobody has seen. A restore judges nothing, so it does not wait.
  const waiting = suspect === null || suspect.status !== "pending" || loaded ? null : failed ? "This picture could not be loaded, so it cannot be answered here" : "Wait for the picture to load";
  const view = held.key === shownKey ? held.view : FIT;
  const setView = (update: (previous: View) => View) => setHeld((previous) => (previous.key === shownKey ? { ...previous, view: update(previous.view) } : previous));
  const onNatural = (size: Size) =>
    setHeld((previous) => (previous.key !== shownKey || (previous.natural?.width === size.width && previous.natural.height === size.height) ? previous : { ...previous, natural: size }));
  // The preview's own size once it has loaded, since the recorded size can be missing.
  const natural: Size = held.natural ?? (suspect !== null && suspect.width > 0 && suspect.height > 0 ? { width: suspect.width, height: suspect.height } : { width: 1, height: 1 });

  const root = useRef<HTMLDivElement>(null);
  useEffect(() => root.current?.focus({ preventScroll: true }), []);

  const busy = id !== null && busyIds.has(id);
  const goOn = (answered: boolean) => {
    if (answered) setWalk((previous) => advance(previous, isOpen));
  };
  const actions =
    suspect === null
      ? null
      : suspectActions(suspect, entry, accepted.length, busy, runBlock, {
          onAccept: (item) => goOn(props.onAccept(item)),
          onCannotTell: (item) => goOn(props.onCannotTell(item)),
          onApplyCard: props.onApplyCard,
          onUndo: props.onUndo,
          onUnpair: props.onUnpair,
        });
  const pick = (angle: 0 | Turn) => {
    if (suspect !== null && waiting === null) props.onPick(suspect, angle);
  };
  const accept = () => {
    if (suspect !== null && waiting === null) goOn(props.onAccept(suspect));
  };
  const upright = () => {
    if (suspect !== null && waiting === null) goOn(props.onDismiss(suspect));
  };
  const cannotTell = () => {
    if (suspect !== null && waiting === null) goOn(props.onCannotTell(suspect));
  };

  const earliest = !canStepBack(walk);
  const nothingAhead = walk.seek !== null || total === null || (walk.at >= walk.trail.length - 1 && ahead?.kind === "none");
  // Stepping off a photo says its error was seen, so an answer no longer comes back to it.
  const leave = (previous: Walk) => (id === null ? previous : clearError(previous, id));
  const back = () => {
    if (!earliest) setWalk((previous) => stepBack(leave(previous)));
  };
  const forward = () => {
    if (!nothingAhead) setWalk((previous) => stepNext(leave(previous), mode));
  };
  const zoom = () => {
    if (suspect !== null) setView(toggleZoom);
  };

  const keys = useRef<(event: KeyboardEvent) => void>(() => undefined);
  useLayoutEffect(() => {
    keys.current = (event) => {
      if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
      const target = event.target instanceof HTMLElement ? event.target : document.body;
      if (target.closest("input, textarea, select, [contenteditable=true]")) return;
      if (document.querySelector('[aria-modal="true"]')) return;
      if (event.key === "Enter" && target.closest("button, a") !== null) return;
      const arrow = ARROWS[event.key];
      if (arrow !== undefined) {
        if (view.scale > 1 && suspect !== null) {
          event.preventDefault();
          setView((previous) => fromTurned(panStep(toTurned(previous, lead), ...arrow), lead));
          return;
        }
        if (arrow[0] === 0) return;
        event.preventDefault();
        if (event.repeat) return;
        if (arrow[0] < 0) back();
        else forward();
        return;
      }
      if (event.repeat) {
        if (event.key === "Enter") event.preventDefault();
        return;
      }
      const pressed = event.key.toLowerCase();
      const angle = angleForKey(event.key);
      if (pressed === "b") back();
      else if (suspect === null) return;
      else if (angle !== null) pick(angle);
      else if (event.key === "Enter") accept();
      else if (pressed === "d") upright();
      else if (pressed === "x") cannotTell();
      else if (pressed === "f") setAlone((previous) => !previous);
      else if (pressed === "z") zoom();
      else return;
      event.preventDefault();
    };
  });
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => keys.current(event);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // A second click of a double click would answer the next photo, which the user has not seen.
  const once = (run: () => void) => (event: ReactMouseEvent) => {
    if (event.detail <= 1) run();
    event.currentTarget.closest<HTMLElement>('[data-testid="single-view"]')?.focus({ preventScroll: true });
  };

  const others = suspect === null ? null : otherTurns(suspect);
  const progress = mode === "open" && total !== null ? walkProgress(walk, query, total, pages, accepted) : null;
  const position = total === null || total === 0 ? null : current === null ? null : Math.min((listed ?? current.index) + 1, total);
  const emptyText =
    total === null
      ? "Reading the suspects..."
      : walk.seek !== null && found?.kind !== "none"
        ? "Reading the next suspects..."
        : total === 0 && walk.trail.length === 0
          ? "No suspect matches. Change the filters, or find suspects with a scan or a smart search."
          : mode === "any"
            ? "No other suspect is listed under this filter."
            : progress !== null && progress.left > 0
              ? `Nothing further is left to answer. ${plural(progress.left, "suspect", "suspects")} passed over: Previous walks back.`
              : "Nothing is left to answer.";
  const error = id === null ? undefined : walk.errors.get(id);
  const link = suspect === null ? null : immichLink(externalUrl, `/photos/${suspect.asset_id}`);
  const plan = suspect === null ? null : acceptPlan(suspect, entry, accepted.length);
  const confidence = suspect === null ? null : formatConfidence(suspect.confidence);
  const angles: readonly (0 | Turn)[] = alone ? [entry === undefined ? (suspect?.proposed_turn ?? 0) : shownAngle(entry)] : ANGLES;
  // A slot with no button for this status keeps its place, so no button moves under the pointer.
  const slot = (shown: boolean) => (shown ? "" : "invisible");

  return (
    <div ref={root} tabIndex={-1} className="flex min-h-[32rem] flex-1 flex-col outline-none sm:min-h-72" data-testid="single-view">
      <div className="flex min-h-0 flex-1 gap-2 p-2">
        <Arrow label="Previous photo" shortcuts="B ArrowLeft" title={earliest ? "There is no earlier photo" : "Go to the photo before (B, Left)"} disabled={earliest} onPress={back}>
          <ChevronLeftIcon className="h-7 w-7" />
        </Arrow>
        {suspect === null ? (
          <p className="min-w-0 flex-1 p-2 text-sm text-muted" data-testid="single-empty">
            {emptyText}
          </p>
        ) : (
          <div
            role="group"
            aria-label={describeSuspect(suspect, entry)}
            className={`grid min-h-0 min-w-0 flex-1 gap-1 ${alone ? "grid-cols-1 grid-rows-1" : "grid-cols-2 grid-rows-2"}`}
            data-testid="single-photo"
            data-asset-id={suspect.asset_id}
            data-status={suspect.status}
          >
            {angles.map((angle) => (
              <Tile
                key={`${shownKey}:${alone ? "alone" : angle}`}
                suspect={suspect}
                angle={angle}
                natural={natural}
                view={view}
                onView={setView}
                onNatural={onNatural}
                picked={entry !== undefined && angle === shownAngle(entry)}
                turnable={canTurn(suspect) && !busy}
                waiting={waiting}
                busy={busy}
                other={angle === 0 ? undefined : others?.get(angle)}
                onPick={() => pick(angle)}
                onLoaded={() => settle({ loaded: true, failed: false })}
                onFailed={() => settle({ failed: true })}
                failed={failed}
              />
            ))}
          </div>
        )}
        <Arrow label="Next photo" shortcuts="ArrowRight" title={nothingAhead ? "No other photo is waiting" : "Go to the next photo, recording nothing (Right)"} disabled={nothingAhead} onPress={forward}>
          <ChevronRightIcon className="h-7 w-7" />
        </Arrow>
      </div>
      {upcoming !== null && <img src={suspectImageUrl(upcoming)} alt="" aria-hidden="true" data-testid="preload" className="hidden" />}

      <div className="space-y-1 border-t border-line bg-panel px-3 py-2 text-sm" data-testid="answer-bar">
        {error !== undefined && (
          <p role="alert" className="text-bad-fg" data-testid="answer-error">
            {error}
          </p>
        )}
        <div className="flex min-h-5 flex-wrap items-center gap-x-3 sm:h-5 sm:flex-nowrap sm:overflow-hidden sm:whitespace-nowrap" data-testid="single-facts">
          {suspect !== null && (
            <>
              <span className="font-semibold">{photoLabel(suspect)}</span>
              <span>
                {sourceLabel(suspect.source)}
                {confidence !== null && <span className="text-muted tabular-nums"> {confidence}</span>}
                {suspect.paired && <span className="text-muted"> pair</span>}
              </span>
              <span className="text-muted tabular-nums">{plural(suspect.face_count, "face", "faces")}</span>
              {suspect.status !== "pending" && (
                <span data-testid="suspect-status" className="rounded bg-warn-bg px-1.5 font-medium text-warn-fg">
                  {statusLabel(suspect.status)}
                </span>
              )}
              {suspect.undo === null && (suspect.status === "pending" || suspect.status === "dismissed") && plan !== null && (
                <span data-testid="accept-status" className="truncate">
                  {plan.status}
                </span>
              )}
              <span className="truncate text-muted">{suspect.edits.length > 0 ? `Edits: ${describeEdits(suspect.edits)}` : "No edits"}</span>
            </>
          )}
          {note !== null && error === undefined && (
            <p role="status" data-testid="orientation-note" className="truncate text-muted sm:ml-auto" title={note}>
              {note}
            </p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            className={`${answerButton} min-w-48 justify-center`}
            aria-disabled={actions === null || actions.primary.disabled || (actions.primary.kind === "accept" && waiting !== null)}
            aria-pressed={actions?.primary.pressed}
            aria-keyshortcuts={actions !== null && actions.primary.kind !== "accept" ? undefined : "Enter"}
            title={actions?.primary.kind === "accept" && waiting !== null ? waiting : actions?.primary.title}
            onKeyDown={refuseRepeat}
            onClick={once(() => {
              if (actions === null || actions.primary.disabled) return;
              if (actions.primary.kind !== "accept" || waiting === null) actions.primary.run();
            })}
          >
            {actions?.primary.pressed === true && <CheckIcon />}
            {actions?.primary.label ?? "Accept"}
            {(actions === null || actions.primary.kind === "accept") && <Kbd>Enter</Kbd>}
          </button>
          <button
            type="button"
            className={`${answerButton} ${slot(suspect === null || suspect.status === "pending")}`}
            aria-disabled={suspect === null || busy || waiting !== null}
            aria-keyshortcuts="D"
            title={waiting ?? (busy ? SETTLING_TITLE : "The photo is already upright, so keep it as is (D)")}
            onKeyDown={refuseRepeat}
            onClick={once(() => {
              if (!busy) upright();
            })}
          >
            Upright
            <Kbd>D</Kbd>
          </button>
          <button
            type="button"
            className={`${answerButton} ${slot(actions === null || actions.cannotTell !== null)}`}
            aria-disabled={actions?.cannotTell?.disabled !== false || waiting !== null}
            aria-keyshortcuts="X"
            title={waiting ?? actions?.cannotTell?.title}
            onKeyDown={refuseRepeat}
            onClick={once(() => {
              if (actions?.cannotTell?.disabled === false) cannotTell();
            })}
          >
            Can&apos;t tell
            <Kbd>X</Kbd>
          </button>
          <button
            type="button"
            className={`${answerButton} ${slot(actions !== null && actions.apply !== null)}`}
            aria-disabled={actions?.apply?.disabled !== false}
            aria-label="Apply this turn"
            title={actions?.apply?.title}
            onKeyDown={refuseRepeat}
            onClick={once(() => {
              if (actions?.apply?.disabled === false) actions.apply.run();
            })}
          >
            Apply
          </button>
          {link !== null && (
            <a href={link} target="_blank" rel="noreferrer" title="Open this photo in Immich, in a new tab" className="rounded text-accent underline focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none">
              Open in Immich
            </a>
          )}
          <button
            type="button"
            className={buttonClass}
            aria-pressed={alone}
            aria-keyshortcuts="F"
            title="Switch between the four turns and one turn alone (F)"
            onClick={once(() => setAlone((previous) => !previous))}
          >
            One turn <Kbd>F</Kbd>
          </button>
          <button type="button" className={buttonClass} disabled={suspect === null} aria-keyshortcuts="Z" title="Toggle between the whole photo and zoomed (Z). The wheel zooms and a drag moves it." onClick={once(zoom)}>
            Zoom <Kbd>Z</Kbd>
          </button>
          {progress !== null ? (
            <Progress noun="Photos" done={progress.answered} left={progress.left} />
          ) : (
            position !== null && (
              <span className="ml-auto tabular-nums" data-testid="answer-progress">
                Photo {position} of {total}
              </span>
            )
          )}
        </div>
      </div>
    </div>
  );
}
