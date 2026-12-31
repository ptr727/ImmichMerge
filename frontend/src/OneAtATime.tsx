import { useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type ReactNode, type MouseEvent as ReactMouseEvent, type PointerEvent as ReactPointerEvent } from "react";
import { ARROWS, Arrow, Kbd, Progress, answerButton, refuseRepeat } from "./answerParts";
import { fullAssetUrl, immichLink, suspectImageUrl } from "./api";
import { panStep, toggleZoom } from "./duplicates";
import { useSize, useZoomGestures } from "./hooks";
import { CheckIcon, ChevronLeftIcon, ChevronRightIcon } from "./icons";
import { fitRect } from "./logic";
import { plural } from "./merge";
import { buttonClass, primaryClass } from "./Modal";
import { SETTLE_MS } from "./ScanControls";
import {
  ANGLES,
  SETTLING_TITLE,
  acceptPlan,
  angleForKey,
  canTurn,
  describeEdits,
  describeSuspect,
  formatConfidence,
  heldTurn,
  heldTurnHint,
  keyForAngle,
  otherTurns,
  photoLabel,
  rotation,
  shownAngle,
  shownPick,
  CurrentMark,
  sourceLabel,
  statusLabel,
  suspectActions,
  type SuspectActions,
  type AcceptedEntry,
  type Review,
  type SuspectHandlers,
} from "./SuspectCard";
import type { Suspect, SuspectQuery, Turn } from "./types";
import {
  advance,
  arrive,
  noteAgain,
  canStepBack,
  clearError,
  noteRepicked,
  currentSeen,
  failureNow,
  fromTurned,
  listedIndex,
  noteDropped,
  noteRound,
  ranShown,
  refreshSeen,
  search,
  searchFailed,
  showSeen,
  stepBack,
  stepNext,
  toTurned,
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
  // Outlined while the button that answers about this picture is under the pointer or the focus.
  named: boolean;
  turnable: boolean;
  waiting: string | null;
  busy: boolean;
  other: string | undefined;
  onPick: (event: ReactMouseEvent) => void;
  // A drag ended on the picture, which is no click on it.
  onDrag: () => void;
  onLoaded: () => void;
  onFailed: () => void;
  failed: boolean;
}

function Tile({ suspect, angle, natural, view, onView, onNatural, picked, named, turnable, waiting, busy, other, onPick, onDrag, onLoaded, onFailed, failed }: TileProps) {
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
        if (from !== null && Math.hypot(event.clientX - from.x, event.clientY - from.y) > DRAG_SLACK) onDrag();
        else onPick(event);
      }}
      className={`relative min-h-0 min-w-0 touch-none select-none overflow-hidden rounded bg-raised outline-none ${view.scale > 1 ? "cursor-grab" : ""}`}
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
      {named && (
        // Black dashes on solid white, which shows on a photo of any shade.
        <span aria-hidden="true" data-testid="named-outline" className="pointer-events-none absolute inset-1 border-4 border-white">
          <span className="absolute -inset-1 border-4 border-dashed border-black" />
        </span>
      )}
      <span className="absolute top-1 left-1 rounded bg-black/75 px-1.5 py-px text-xs leading-4 font-semibold text-white tabular-nums">
        {keyForAngle(angle)}
        <span className="font-normal"> {angle === 0 ? "as is" : `${angle}°`}</span>
      </span>
      {angle === 0 && <CurrentMark />}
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
  // The version of the last read that succeeded, with every page held from it.
  goodVersion: number;
  error: string | null;
  ensure: (first: number, last: number, ahead?: number) => void;
}

export interface OneAtATimeProps extends Omit<SuspectHandlers, "onAccept" | "onCannotTell"> {
  walk: Walk;
  setWalk: (update: (previous: Walk) => Walk) => void;
  listing: Listing;
  query: SuspectQuery;
  start: number;
  hold: number;
  onRetry: () => void;
  review: Review;
  accepted: readonly AcceptedEntry[];
  // Whether a photo still has no answer, read at the moment of the call.
  isOpen: (suspect: Suspect) => boolean;
  busyIds: ReadonlySet<string>;
  // The photos of a run that is going, which wait for no answer.
  runningIds: ReadonlySet<string>;
  runBlock: string | null;
  externalUrl: string | null;
  note: string | null;
  // The filters that are on.
  chips: ReactNode;
  narrow: boolean;
  // Each says whether it answered the photo, which is when the view goes on.
  onPick: (suspect: Suspect, angle: 0 | Turn) => void;
  onAccept: (suspect: Suspect) => boolean;
  onDismiss: (suspect: Suspect) => boolean;
  onCannotTell: (suspect: Suspect) => boolean;
  // Replaces a dismissed photo's answer.
  onCorrect: (suspect: Suspect, next: 0 | Turn | "unclear") => boolean;
  // Says why where the photo takes no answer yet.
  refusedWhileBusy: (suspect: Suspect) => boolean;
  // Takes every accepted turn out of the queue, and opens their apply confirmation.
  onClearAccepted: () => void;
  onApplyAccepted: () => void;
}

const SAVED_WAIT = "The answer was only just saved, so it waits a moment";

export default function OneAtATime(props: OneAtATimeProps) {
  const { walk, setWalk, listing, query, start, hold, review, accepted, isOpen, busyIds, runningIds, runBlock, externalUrl, note, chips, narrow } = props;
  const { total, pages, readVersion, goodVersion, ensure } = listing;
  const mode: SeekMode = query.status === "pending" ? "open" : "any";
  const current = currentSeen(walk);
  const suspect = current?.suspect ?? null;
  const id = suspect?.asset_id ?? null;

  const unstarted = walk.seek === null && walk.trail.length === 0;
  useEffect(() => {
    if (unstarted) setWalk((previous) => ({ ...previous, seek: mode, from: start }));
  }, [unstarted, mode, start, setWalk]);

  useEffect(() => setWalk((previous) => refreshSeen(previous, pages)), [pages, setWalk]);

  const open = (item: Suspect) => item.status === "pending" && !busyIds.has(item.asset_id) && !runningIds.has(item.asset_id) && review.get(item.asset_id)?.accepted !== true;
  // A read that failed after a run leaves the pages as they were before it.
  const ready = total !== null && goodVersion >= hold;
  const found = walk.seek !== null && !walk.ended && ready ? search(walk, pages, total, open, walk.seek) : null;
  const atEnd = walk.ended || (current !== null && walk.at === walk.trail.length - 1);
  const ahead = atEnd && ready ? search(walk, pages, total, open, mode) : null;
  const searched = found ?? ahead;
  useEffect(() => {
    if (noteRound(walk, searched) !== walk) setWalk((previous) => noteRound(previous, searched));
    if (found?.kind === "found") setWalk((previous) => arrive(previous, found.seen));
    else if (found?.kind === "none") setWalk((previous) => searchFailed(previous, pages));
  });
  const aheadIndex = ahead?.kind === "load" ? ahead.index : null;
  const wantedIndex = found?.kind === "load" ? found.index : aheadIndex;
  const listed = id === null ? null : listedIndex(pages, id);
  // A read that failed is tried again only at the user's press, never by these effects.
  const readFailed = listing.error !== null;
  useEffect(() => {
    if (listed !== null && !readFailed) ensure(listed, listed, AHEAD);
  }, [ensure, listed, readFailed]);
  useEffect(() => {
    if (wantedIndex !== null && !readFailed) ensure(wantedIndex, wantedIndex);
  }, [ensure, wantedIndex, readFailed]);
  const stuck = listing.error !== null && (total === null || (!ready && readVersion >= hold) || wantedIndex !== null);
  const upcoming = current !== null && walk.at < walk.trail.length - 1 ? walk.trail[walk.at + 1].suspect : ahead?.kind === "found" ? ahead.seen.suspect : null;

  const entry = shownPick(id === null ? undefined : review.get(id));
  const ran = ranShown(walk) ? walk.ran : null;
  const busy = id !== null && busyIds.has(id);
  // A dismissed photo takes a new answer. Its stored one is picture 1, "unclear", or unknown.
  const correctable = suspect !== null && suspect.status === "dismissed" && ran === null;
  const stored = suspect?.dismiss_answer === "upright" ? 0 : suspect?.dismiss_answer === "unclear" ? "unclear" : null;
  const shownKey = suspect === null ? "" : `${suspect.asset_id}:${suspect.edits_fingerprint}`;
  const fresh = (key: string): Held => ({ key, view: FIT, natural: null, loaded: false, failed: false });
  const [held, setHeld] = useState<Held>(() => fresh(shownKey));
  if (held.key !== shownKey) setHeld(fresh(shownKey));
  const settle = (patch: Partial<Held>) => setHeld((previous) => (previous.key === shownKey ? { ...previous, ...patch } : previous));
  // A new answer picked on an answered photo. It goes once an answer is sent, or the photo or its stored answer changes.
  const answerKey = `${shownKey}:${stored}`;
  const [repick, setRepick] = useState<{ key: string; angle: 0 | Turn } | null>(null);
  if (repick !== null && (repick.key !== answerKey || busy)) setRepick(null);
  const correction = correctable && !busy && repick?.key === answerKey ? repick.angle : undefined;
  const differs = correction !== undefined && correction !== stored;
  // The turn the photo was answered with, where it was, and else the one picked or proposed.
  // A pending photo is busy only while its dismissal is on its way.
  const given: 0 | Turn | null =
    ran !== null
      ? ran.edits === suspect?.edits_fingerprint
        ? ran.turn
        : 0
      : correction !== undefined
        ? correction
        : suspect !== null && (suspect.status !== "pending" || busy)
          ? 0
          : entry !== undefined
            ? shownAngle(entry)
            : null;
  const shownAlone: 0 | Turn = given ?? suspect?.proposed_turn ?? 0;

  const [alone, setAlone] = useState(false);
  // Whether the pointer or the focus is on the button that names picture 1.
  const [over, setOver] = useState(false);
  const [onButton, setOnButton] = useState(false);
  const lead: 0 | Turn = alone ? shownAlone : (correction ?? entry?.turn ?? suspect?.proposed_turn ?? 0);
  const loaded = held.key === shownKey && held.loaded;
  const failed = held.key === shownKey && held.failed;
  // An answer is ground truth, so none is taken on a photo nobody has seen. Removing one judges nothing, so it does not wait.
  const answerable = suspect !== null && (correctable || (suspect.status === "pending" && ran === null));
  const waiting = !answerable || loaded ? null : failed ? "This picture could not be loaded, so it cannot be answered here" : "Wait for the picture to load";
  const view = held.key === shownKey ? held.view : FIT;
  const setView = (update: (previous: View) => View) => setHeld((previous) => (previous.key === shownKey ? { ...previous, view: update(previous.view) } : previous));
  const onNatural = (size: Size) =>
    setHeld((previous) => (previous.key !== shownKey || (previous.natural?.width === size.width && previous.natural.height === size.height) ? previous : { ...previous, natural: size }));
  // The preview's own size once it has loaded, since the recorded size can be missing.
  const natural: Size = held.natural ?? (suspect !== null && suspect.width > 0 && suspect.height > 0 ? { width: suspect.width, height: suspect.height } : { width: 1, height: 1 });

  const root = useRef<HTMLDivElement>(null);
  // Whether the last thing focused was outside this view, which stands once that control goes and the focus with it.
  const outside = useRef(false);
  useEffect(() => {
    const onFocus = (event: FocusEvent) => {
      outside.current = !(event.target instanceof Node && root.current?.contains(event.target));
    };
    document.addEventListener("focusin", onFocus);
    root.current?.focus({ preventScroll: true });
    return () => document.removeEventListener("focusin", onFocus);
  }, []);

  // When the reply to a photo answered again landed.
  // A press meant for the save may still be on its way, so the answer keys wait a moment.
  const savedAt = walk.again !== null && walk.again.id === id && (suspect?.status === "dismissed" || entry?.accepted === true) ? walk.again.saved : null;
  const [settledAt, setSettledAt] = useState<number | null>(null);
  useEffect(() => {
    if (savedAt === null) return;
    const timer = setTimeout(() => setSettledAt(savedAt), Math.max(0, savedAt + SETTLE_MS - Date.now()));
    return () => clearTimeout(timer);
  }, [savedAt]);
  const settling = savedAt !== null && settledAt !== savedAt;
  // The photo an answer key was refused on, for as long as the reason holds.
  const [hinted, setHinted] = useState<string | null>(null);

  // A photo answered again after a failure may hold another answer, so the view stays on it.
  const goOn = (send: () => boolean, dismisses: boolean) => {
    if (settling) {
      setHinted(shownKey);
      return;
    }
    const again = dismisses && id !== null && walk.errors.has(id);
    if (!send()) return;
    setWalk((previous) => (again && id !== null ? noteAgain(previous, id) : advance(previous, isOpen, mode)));
  };
  const keeps = entry === undefined || entry.turn === 0;
  // Upright says so of the unturned picture, so it is taken only while that one is on screen.
  const unturnedHidden = alone && ran === null && (suspect?.status === "pending" || correctable) && shownAlone !== 0;
  const queued = ran === null && suspect?.status === "pending" && entry?.accepted === true;
  const answered = correctable || queued;
  // A queued turn here has no button that undoes it, so the hint names what does.
  const turnHint = (held: NonNullable<ReturnType<typeof heldTurn>>) => (held.accepted ? `Turn ${held.turn}° is accepted. Pick another picture, or use Remove answer.` : heldTurnHint(held));
  const turned = suspect === null || ran !== null || busy ? null : correction !== undefined && correction !== 0 ? { turn: correction, accepted: false } : heldTurn(suspect, entry);
  // A pick not yet accepted, which going on records. One whose save failed is passed as it is while its error shows, unless picked again.
  const stale = id !== null && walk.errors.has(id) && walk.errors.get(id)?.repicked !== true;
  const picked = suspect !== null && suspect.status === "pending" && ran === null && !busy && entry?.accepted !== true ? entry?.turn : correction;
  const unsent = failed || stale ? undefined : picked;
  // The photo Right was refused on, since the focus was outside the view.
  const [stranded, setStranded] = useState<string | null>(null);
  if (stranded !== null && !(stranded === shownKey && unsent !== undefined)) setStranded(null);
  if (hinted !== null && !(hinted === shownKey && (turned !== null || unturnedHidden || ran !== null || waiting !== null || settling))) setHinted(null);
  const [told, setTold] = useState<{ key: string; text: string } | null>(null);
  // What was said of a stored answer goes with that answer.
  if (told !== null && !(told.key === answerKey && correctable)) setTold(null);
  const refused = () => {
    if (ran === null && waiting === null) return false;
    setHinted(shownKey);
    return true;
  };
  // D and X on an answer they equal drop a new pick, send nothing, and say so.
  const alreadySo = (assetId: string, text: string) => {
    if (settling) {
      setHinted(shownKey);
      return;
    }
    setRepick(null);
    setWalk((previous) => clearError(previous, assetId));
    setTold({ key: answerKey, text });
  };
  const correct = (next: 0 | Turn | "unclear") => {
    if (suspect !== null) goOn(() => props.onCorrect(suspect, next), true);
  };
  const listedActions =
    suspect === null || ran !== null
      ? null
      : suspectActions(suspect, entry, accepted.length, busy, runBlock, {
          onAccept: (item) => goOn(() => props.onAccept(item), keeps),
          onCannotTell: (item) => goOn(() => props.onCannotTell(item), true),
          onApplyCard: props.onApplyCard,
          onUndo: props.onUndo,
          onUnpair: props.onUnpair,
        });
  // The main button and Enter save an answer or go on, and never withdraw one.
  const mainButton = (listed: SuspectActions["primary"]): SuspectActions["primary"] => {
    const run = () => accept();
    if (correction !== undefined) {
      const title = differs ? "Enter: replace the stored answer with this pick" : "Enter: keep the stored answer and go on";
      return { kind: "accept", label: correction === 0 ? "Keep as is" : `Turn ${correction}°`, title, disabled: false, run };
    }
    if (correctable) return { kind: "accept", label: "Accept", title: "Pick a picture to change the answer", disabled: true, pressed: false, run };
    return queued ? { ...listed, title: "Enter: go on, and the turn stays queued", run } : listed;
  };
  const actions = listedActions === null ? null : { ...listedActions, primary: mainButton(listedActions.primary) };
  // Says whether the picture took the pick.
  const pick = (angle: 0 | Turn): boolean => {
    if (suspect === null || refused()) return false;
    if (correctable && !busy) {
      setTold(null);
      setRepick({ key: answerKey, angle });
      setWalk((previous) => noteRepicked(previous, suspect.asset_id));
      return true;
    }
    const before = entry;
    if (before?.accepted === true && before.turn !== 0 && before.turn !== angle) {
      const { turn } = before;
      setWalk((previous) => noteDropped(previous, suspect.asset_id, turn));
    }
    props.onPick(suspect, angle);
    return canTurn(suspect) && !busy;
  };
  // A pick equal to the stored answer records nothing, and goes on as an answer does.
  const keep = () => {
    if (settling) setHinted(shownKey);
    else setWalk((previous) => advance(leave(previous), isOpen, mode));
  };
  const accept = () => {
    if (suspect === null || refused()) return;
    if (differs) correct(correction);
    else if (correction !== undefined || queued) keep();
    else if (!correctable) goOn(() => props.onAccept(suspect), keeps);
    else if (settling) setHinted(shownKey);
    else if (props.refusedWhileBusy(suspect)) setTold(null);
    else setTold({ key: answerKey, text: "Already answered. Pick a picture to change it." });
  };
  const upright = () => {
    if (suspect === null || refused()) return;
    if (turned !== null || unturnedHidden) setHinted(shownKey);
    else if (!correctable) goOn(() => props.onDismiss(suspect), true);
    else if (stored === 0 && !props.refusedWhileBusy(suspect)) alreadySo(suspect.asset_id, "Already answered: 1 is upright.");
    else correct(0);
  };
  const cannotTell = () => {
    if (suspect === null || refused()) return;
    if (!correctable) goOn(() => props.onCannotTell(suspect), true);
    else if (stored === "unclear" && !props.refusedWhileBusy(suspect)) alreadySo(suspect.asset_id, "Already answered: Can't tell.");
    else correct("unclear");
  };

  const earliest = !canStepBack(walk);
  const nothingAhead =
    walk.seek !== null
      ? !walk.ended || ahead === null || ahead.kind === "none"
      : total === null || (ran === null && walk.at >= walk.trail.length - 1 && ahead?.kind === "none");
  // Stepping off a photo says its error was seen, so an answer no longer comes back to it.
  const leave = (previous: Walk) => (id === null ? previous : { ...clearError(previous, id), again: null });
  const back = () => {
    if (earliest) return;
    setWalk((previous) => stepBack(leave(previous)));
  };
  // `record` is false where the press may not answer, and the view then stays with its pick.
  const forward = (record: boolean) => {
    if (unsent !== undefined) {
      if (!record || suspect === null || refused()) return;
      accept();
      return;
    }
    if (nothingAhead) return;
    setWalk((previous) => stepNext(leave(previous), isOpen, mode));
  };
  const zoom = () => {
    if (suspect !== null) setView(toggleZoom);
  };

  // The first click of the latest burst on a picture. A second one on the same picture goes on, as Next photo does.
  // A burst that began on another photo does nothing on this one, so a fast third click picks nothing there.
  const burst = useRef<{ key: string; angle: 0 | Turn; picked: boolean } | null>(null);
  const clickPicture = (angle: 0 | Turn, count: number) => {
    if (count <= 1) {
      burst.current = { key: shownKey, angle, picked: pick(angle) };
      return;
    }
    const first = burst.current;
    if (first?.key !== shownKey) return;
    if (count === 2 && first.picked && first.angle === angle && view.scale === 1) {
      burst.current = null;
      forward(true);
    } else pick(angle);
  };

  // Hands the focus back to the view, so Enter or Space cannot press a button the focus was left on.
  const home = () => root.current?.focus({ preventScroll: true });

  const keys = useRef<(event: KeyboardEvent) => void>(() => undefined);
  useLayoutEffect(() => {
    keys.current = (event) => {
      if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
      const target = event.target instanceof HTMLElement ? event.target : document.body;
      if (target.closest("input, textarea, select, [contenteditable=true]")) return;
      if (document.querySelector('[aria-modal="true"]')) return;
      if (event.key === "Enter" && target.closest("button, a") !== null) return;
      const take = () => {
        event.preventDefault();
        if (root.current?.contains(target)) home();
      };
      const arrow = ARROWS[event.key];
      if (arrow !== undefined) {
        if (view.scale > 1 && suspect !== null) {
          take();
          setView((previous) => fromTurned(panStep(toTurned(previous, lead), ...arrow), lead));
          return;
        }
        if (arrow[0] === 0) return;
        take();
        if (event.repeat) return;
        if (arrow[0] < 0) back();
        else if (unsent !== undefined && (target === document.body ? outside.current : !root.current?.contains(target))) setStranded(shownKey);
        else forward(true);
        return;
      }
      if (event.repeat) {
        if (event.key === "Enter") event.preventDefault();
        return;
      }
      const letter = event.key.toLowerCase();
      const angle = angleForKey(event.key);
      if (letter === "b") {
        back();
        take();
        return;
      }
      if (suspect === null) return;
      // A key pressed in the panel, a menu, or any other control outside the view answers nothing.
      const away = target === document.body ? outside.current : !root.current?.contains(target);
      if (away && (angle !== null || event.key === "Enter" || letter === "d" || letter === "x")) return;
      if (angle !== null) pick(angle);
      else if (event.key === "Enter") accept();
      else if (letter === "d") upright();
      else if (letter === "x") cannotTell();
      else if (letter === "f") setAlone((previous) => !previous);
      else if (letter === "z") zoom();
      else return;
      take();
    };
  });
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => keys.current(event);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // A pointer's press hands the focus back to the view, so its keys work. A keyboard's press leaves it on the button.
  const pressed = (run: () => void) => (event: ReactMouseEvent) => {
    run();
    if (event.detail > 0) home();
  };
  // A second click of a double click would answer the next photo, which the user has not seen.
  const once = (run: () => void) => (event: ReactMouseEvent) =>
    pressed(() => {
      if (event.detail <= 1) run();
    })(event);

  const others = suspect === null ? null : otherTurns(suspect);
  const progress = mode === "open" && total !== null ? walkProgress(walk, query, total, pages, accepted) : null;
  const position = total === null || total === 0 ? null : current === null ? null : Math.min((listed ?? current.index) + 1, total);
  const emptyText =
    stuck
      ? `The next suspects could not be read: ${listing.error}`
      : total === null || !walk.ended || ahead?.kind === "load"
        ? total === null
          ? "Reading the suspects..."
          : "Reading the next suspects..."
        : total === 0 && (mode === "any" || walk.trail.length === 0)
          ? "No suspect matches. Change the filters, or find suspects with a scan or a smart search."
          : !nothingAhead
            ? "There is another suspect now: Next shows it."
            : "Nothing is left to answer.";
  const failure = id === null ? undefined : walk.errors.get(id);
  const error = failure === undefined ? undefined : failureNow(failure, suspect?.status);
  const unsaved = [...walk.errors].filter(([other]) => other !== id);
  const droppedTurn = id !== null && entry?.accepted !== true && suspect?.status === "pending" ? walk.dropped.get(id) : undefined;
  const hint =
    stranded === shownKey
      ? "Click the picked picture first, then press Right."
      : told?.key === answerKey
      ? told.text
      : hinted !== shownKey
        ? null
        : ran !== null
          ? "It takes no answer now. Press Right for another photo."
          : waiting !== null
            ? waiting
            : settling
              ? SAVED_WAIT
              : turned !== null
                ? turnHint(turned)
                : unturnedHidden
                  ? "Press 1 to see the photo as it is first"
                  : null;
  const said = hint ?? note;
  const link = suspect === null ? null : immichLink(externalUrl, `/photos/${suspect.asset_id}`);
  const plan = suspect === null ? null : acceptPlan(suspect, entry, accepted.length);
  const answer = stored === 0 ? "1 is upright" : stored === "unclear" ? "Can't tell" : "dismissed";
  const facts = correctable ? `Answered: ${answer}${differs ? `. New: ${correction === 0 ? "1 is upright" : `turn ${correction}°`}` : ""}` : plan?.status;
  const confidence = suspect === null ? null : formatConfidence(suspect.confidence);
  const angles: readonly (0 | Turn)[] = alone ? [shownAlone] : ANGLES;
  // A photo answered again after a failure is stayed on, to show what was stored.
  const stays = id !== null && walk.errors.has(id) && (correction === undefined ? unsent === 0 : differs);
  const nextTitle =
    unsent === undefined
      ? nothingAhead
        ? "No other photo is waiting"
        : "Go to the next photo, recording nothing (Right)"
      : (waiting ?? `${unsent === 0 ? "Keep the photo as is" : `Accept the ${unsent}° turn`}${nothingAhead || stays ? "" : " and go to the next photo"} (Right)`);
  // A slot with no button for this status keeps its place, so no button moves under the pointer.
  const slot = (shown: boolean) => (shown ? "" : "invisible");

  return (
    <div ref={root} tabIndex={-1} onFocus={() => setStranded(null)} className="flex min-h-[32rem] flex-1 flex-col outline-none sm:min-h-72" data-testid="single-view">
      <div className="flex min-h-0 flex-1 gap-2 p-2">
        <Arrow label="Previous photo" shortcuts="B ArrowLeft" title={earliest ? "There is no earlier photo" : "Go to the photo before (B, Left)"} disabled={earliest} onPress={pressed(back)}>
          <ChevronLeftIcon className="h-7 w-7" />
        </Arrow>
        {suspect === null ? (
          <div className="min-w-0 flex-1 space-y-2 p-2 text-sm">
            <p className={stuck ? "text-bad-fg" : "text-muted"} role={stuck ? "alert" : undefined} data-testid="single-empty">
              {emptyText}
            </p>
            {stuck && (
              <button type="button" className={buttonClass} title="Read the suspects again" onClick={pressed(props.onRetry)}>
                Retry
              </button>
            )}
          </div>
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
                picked={ran !== null || correction !== undefined || shownPick(entry) !== undefined ? angle === given : false}
                named={angle === 0 && (over || onButton)}
                turnable={(canTurn(suspect) || correctable) && !busy && ran === null}
                waiting={waiting}
                busy={busy}
                other={angle === 0 ? undefined : others?.get(angle)}
                onPick={(event) => pressed(() => clickPicture(angle, event.detail))(event)}
                onDrag={() => {
                  burst.current = { key: shownKey, angle, picked: false };
                }}
                onLoaded={() => settle({ loaded: true, failed: false })}
                onFailed={() => settle({ failed: true })}
                failed={failed}
              />
            ))}
          </div>
        )}
        <Arrow
          label="Next photo"
          shortcuts="ArrowRight"
          title={nextTitle}
          disabled={nothingAhead && unsent === undefined}
          // The second click of a double click records nothing, since the photo it lands on was not seen.
          onPress={(event) => pressed(() => forward(event.detail <= 1))(event)}
        >
          <ChevronRightIcon className="h-7 w-7" />
        </Arrow>
      </div>
      {upcoming !== null && <img src={suspectImageUrl(upcoming)} alt="" aria-hidden="true" data-testid="preload" className="hidden" />}

      {/* The second column is as wide for any number of accepted turns, so none of them moves an answer. */}
      <div className="flex flex-col gap-1 border-t border-line bg-panel px-3 py-2 text-sm sm:grid sm:grid-cols-[minmax(0,1fr)_21rem] sm:gap-x-3 xl:grid-cols-[minmax(0,1fr)_22.5rem] 2xl:grid-cols-[minmax(0,1fr)_27rem]" data-testid="answer-bar" style={{ "--answers": (unsaved.length > 0 ? 1 : 0) + (error !== undefined ? 1 : 0) + 2 } as CSSProperties}>
        {unsaved.length > 0 && (
          <div role="alert" className="col-span-full flex flex-wrap items-center gap-2 text-bad-fg" data-testid="unsaved">
            <span>
              {photoLabel({ asset_id: unsaved[0][0] })}
              {unsaved[0][1].text.startsWith("Not known ") ? ": " : " was not saved. "}
              {failureNow(unsaved[0][1], walk.trail.find((item) => item.suspect.asset_id === unsaved[0][0])?.suspect.status)}
              {unsaved.length > 1 && ` (${unsaved.length - 1} more)`}
            </span>
            <button type="button" className={buttonClass} title={unsaved[0][1].text.startsWith("Not known ") ? "Go to the photo whose answer is not known to be saved" : "Go to the photo whose answer was not saved"} onClick={pressed(() => setWalk((previous) => showSeen(previous, unsaved[0][0])))}>
              Show that photo
            </button>
          </div>
        )}
        {error !== undefined && (
          <p className="col-span-full text-bad-fg">
            <span role="alert" data-testid="answer-error">
              {error}
            </span>
            {failure?.retrying === true && <span data-testid="retrying"> Trying again...</span>}
          </p>
        )}
        <div className="flex min-h-5 flex-wrap items-center gap-x-3 sm:col-start-1 sm:-my-0.5 sm:h-6 sm:flex-nowrap sm:overflow-hidden sm:whitespace-nowrap" data-testid="single-facts">
          {suspect !== null && (
            <>
              <span className="truncate font-semibold">{photoLabel(suspect)}</span>
              <span className="shrink-[999] truncate">
                {sourceLabel(suspect.source)}
                {confidence !== null && <span className="text-muted tabular-nums"> {confidence}</span>}
                {suspect.paired && <span className="text-muted"> pair</span>}
              </span>
              <span className="shrink-[999] truncate text-muted tabular-nums">{plural(suspect.face_count, "face", "faces")}</span>
              {suspect.status !== "pending" && (
                <span data-testid="suspect-status" className="shrink-[999] truncate rounded bg-warn-bg px-1.5 font-medium text-warn-fg">
                  {statusLabel(suspect.status)}
                </span>
              )}
              {ran !== null && (
                <span data-testid="ran-status" className="font-medium text-warn-fg">
                  {ran.text}
                </span>
              )}
              {ran === null && savedAt !== null && (
                <span data-testid="saved-status" className="font-medium text-warn-fg">
                  {nothingAhead ? "Saved" : "Saved. Right goes on."}
                </span>
              )}
              {ran === null && suspect.undo === null && (suspect.status === "pending" || suspect.status === "dismissed") && plan !== null && (
                <span data-testid="accept-status" className="truncate">
                  {facts}
                </span>
              )}
              {answered && !busy && !settling && (
                <button
                  // One button for each photo, so the focus never carries over to the next one.
                  key={shownKey}
                  type="button"
                  className="relative -my-0.5 shrink-0 rounded py-0.5 text-accent underline focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none focus-visible:ring-inset"
                  title="Take back this photo's answer, so it is unanswered again"
                  onKeyDown={refuseRepeat}
                  // A press released off the button makes no click, so it must take no focus.
                  onMouseDown={(event) => event.preventDefault()}
                  onClick={once(() => props.onAccept(suspect))}
                >
                  Remove answer
                </button>
              )}
              <span className="truncate text-muted sm:max-w-max sm:grow sm:basis-0">{suspect.edits.length > 0 ? `Edits: ${describeEdits(suspect.edits)}` : "No edits"}</span>
            </>
          )}
          {droppedTurn !== undefined && (
            <span data-testid="dropped-turn" className="text-warn-fg">
              The accepted {droppedTurn}° turn is dropped until you accept again
            </span>
          )}
          {said !== null && (
            <p role="status" data-testid="orientation-note" className="truncate text-muted sm:ml-auto sm:max-w-max sm:grow-[999999] sm:basis-0" title={said}>
              {said}
            </p>
          )}
          {/* In this line's fixed height, so a filter moves no button and no picture. */}
          {!narrow && <div className={`flex shrink-0 empty:hidden ${said === null ? "ml-auto" : ""}`}>{chips}</div>}
        </div>
        <div className="flex flex-wrap items-center gap-2 sm:col-start-1 sm:row-start-[var(--answers)]">
          <button
            type="button"
            className={`${answerButton} min-w-48 justify-center`}
            aria-disabled={actions === null || actions.primary.disabled || settling || (actions.primary.kind === "accept" && waiting !== null)}
            aria-pressed={actions?.primary.pressed}
            aria-keyshortcuts={actions !== null && actions.primary.kind !== "accept" ? undefined : "Enter"}
            aria-label={actions?.primary.pressed === true ? actions.primary.label : undefined}
            title={actions?.primary.kind === "accept" && waiting !== null ? waiting : settling ? SAVED_WAIT : actions?.primary.title}
            onKeyDown={refuseRepeat}
            onClick={once(() => {
              if (actions === null || actions.primary.disabled) return;
              if (actions.primary.kind !== "accept" || waiting === null) actions.primary.run();
            })}
          >
            {actions?.primary.pressed === true && <CheckIcon />}
            {actions?.primary.pressed === true ? actions.primary.label.replace("Turn ", "") : (actions?.primary.label ?? "Accept")}
            {(actions === null || actions.primary.kind === "accept") && <Kbd>Enter</Kbd>}
          </button>
          <button
            type="button"
            className={`${answerButton} ${slot(suspect === null || suspect.status === "pending" || ran !== null || correctable)}`}
            aria-disabled={suspect === null || ran !== null || busy || waiting !== null || turned !== null || unturnedHidden}
            aria-keyshortcuts="D"
            title={waiting ?? (turned !== null ? turnHint(turned) : unturnedHidden ? "Press 1 to see the photo as it is first" : busy ? SETTLING_TITLE : "Picture 1 is already upright, so keep it as is (D)")}
            onPointerEnter={() => setOver(true)}
            onPointerLeave={() => setOver(false)}
            onFocus={() => setOnButton(true)}
            onBlur={() => setOnButton(false)}
            onKeyDown={refuseRepeat}
            onClick={once(() => {
              if (!busy) upright();
            })}
          >
            1 is already upright
            <Kbd>D</Kbd>
          </button>
          <button
            type="button"
            className={`${answerButton} ${slot(actions === null || actions.cannotTell !== null || correctable)}`}
            aria-disabled={(correctable ? busy : actions?.cannotTell?.disabled !== false) || waiting !== null}
            aria-keyshortcuts="X"
            title={waiting ?? (correctable ? "Say there is no clear way up, in place of the stored answer (X)" : actions?.cannotTell?.title)}
            onKeyDown={refuseRepeat}
            onClick={once(() => {
              if (correctable ? !busy : actions?.cannotTell?.disabled === false) cannotTell();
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
            <a href={link} target="_blank" rel="noreferrer" onClick={pressed(() => undefined)} title="Open this photo in Immich, in a new tab" className="rounded text-accent underline focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none">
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
        </div>
        {/* One line on a phone, so the accepted turns cost the photo no height. */}
        <div className="flex items-center justify-between gap-2 sm:contents">
          <div className="ml-auto flex min-w-0 flex-col items-end justify-center max-sm:h-8 max-sm:flex-1 max-sm:text-xs max-sm:leading-3.5 max-sm:[&_progress]:hidden sm:col-start-2 sm:ml-0 sm:whitespace-nowrap sm:[&_progress]:min-w-0 sm:[&>div]:max-w-full sm:[&>div]:flex-nowrap">
            {progress !== null ? (
              <Progress noun="Photos" done={progress.answered} left={progress.left} />
            ) : (
              position !== null && (
                <span className="tabular-nums" data-testid="answer-progress">
                  Photo {position} of {total}
                </span>
              )
            )}
          </div>
          {/* Beside the buttons on a wider screen, and reserved while empty, so nothing moves when the first turn is accepted. */}
          <div className={`flex items-center justify-end gap-2 max-sm:order-first max-sm:shrink-0 sm:col-start-2 sm:row-start-[var(--answers)] ${accepted.length === 0 ? "invisible max-sm:w-0 max-sm:overflow-hidden max-sm:whitespace-nowrap" : ""}`} data-testid="accepted-bar">
            {/* Wrapped out of sight as a whole where it has no room, since a number cut short reads as another one. */}
            <span className="flex h-5 min-w-0 flex-1 flex-wrap justify-end overflow-hidden max-sm:sr-only">
              <span className="h-5" />
              <span data-testid="accepted-count" className="font-semibold whitespace-nowrap tabular-nums">
                {plural(accepted.length, "turn", "turns")} accepted
              </span>
            </span>
            <button
              type="button"
              className={`${buttonClass} max-sm:px-2`}
              disabled={accepted.length === 0}
              title={accepted.length === 0 ? "No turn has been accepted yet" : "Take every accepted turn out of the queue"}
              onClick={pressed(props.onClearAccepted)}
            >
              Clear
            </button>
            <button
              type="button"
              className={`${primaryClass} max-sm:px-2`}
              disabled={accepted.length === 0 || runBlock !== null}
              title={
                runBlock ??
                (accepted.length === 0
                  ? "No turn has been accepted yet"
                  : "Apply every accepted turn from every filter in Immich, after a confirmation that says whether dry run applies")
              }
              onClick={props.onApplyAccepted}
            >
              Apply {accepted.length} accepted
            </button>
          </div>
        </div>
        {/* A line of its own on a phone, since more accepted turns leave less room beside their buttons. */}
        {narrow && <div className="flex h-6 justify-end empty:hidden [&_button]:leading-6">{chips}</div>}
      </div>
    </div>
  );
}
