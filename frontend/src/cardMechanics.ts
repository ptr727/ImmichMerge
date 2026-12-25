import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { applyRange, moveFocus, nearestVisible, toggled, type MoveKey, type Row } from "./logic";
import type { Reveal } from "./VirtualGrid";

// How the two card grids of a person move their focus, preview a card, and step through the large viewer.

export const HOVER_DWELL_MS = 300;

export function useReveal() {
  const [reveal, setReveal] = useState<Reveal | null>(null);
  const nonce = useRef(0);
  const doReveal = useCallback((index: number, focus: boolean) => {
    nonce.current += 1;
    setReveal({ index, nonce: nonce.current, focus });
  }, []);
  return { reveal, setReveal, doReveal };
}

export function useDwell(onDwell: (index: number) => void) {
  const dwell = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pointer = useRef<{ x: number; y: number } | null>(null);
  const latest = useRef(onDwell);
  useLayoutEffect(() => {
    latest.current = onDwell;
  });
  const cancelDwell = useCallback(() => {
    if (dwell.current !== null) clearTimeout(dwell.current);
    dwell.current = null;
  }, []);
  useEffect(() => cancelDwell, [cancelDwell]);
  useEffect(() => {
    const record = (event: PointerEvent) => {
      pointer.current = { x: event.clientX, y: event.clientY };
    };
    window.addEventListener("pointermove", record, { passive: true });
    return () => window.removeEventListener("pointermove", record);
  }, []);
  // The dwell starts only on a pointer that really moved, so a scroll under a resting pointer never swaps the inspector.
  const onCardMove = useCallback(
    (index: number, event: React.PointerEvent) => {
      const last = pointer.current;
      if (event.pointerType !== "mouse" || (last !== null && last.x === event.clientX && last.y === event.clientY)) return;
      cancelDwell();
      dwell.current = setTimeout(() => latest.current(index), HOVER_DWELL_MS);
    },
    [cancelDwell],
  );
  return { onCardMove, cancelDwell };
}

export interface Cursor<T> {
  selected: ReadonlySet<string>;
  focusId: string | null;
  last: T | null;
  rangeId: string | null;
  rangeBase: ReadonlySet<string> | null;
}

export interface FocusOptions {
  range?: boolean;
  toggle?: boolean;
  revealCard?: boolean;
}

// The cursor after the focus moved to a card, extending or toggling the selection as asked.
export function movedCursor<T extends { id: string }>(
  base: Cursor<T>,
  visible: readonly T[],
  index: number,
  options: FocusOptions,
  focusIndex: number,
  dismissed: ReadonlySet<string>,
): Cursor<T> & { selected: Set<string>; rangeBase: Set<string> | null } {
  const card = visible[index];
  let selected = base.selected as Set<string>;
  let rangeId: string | null = card.id;
  let rangeBase: Set<string> | null = null;
  if (options.range) {
    const from = base.rangeId === null ? -1 : visible.findIndex((each) => each.id === base.rangeId);
    const start = from >= 0 ? from : focusIndex >= 0 ? focusIndex : index;
    rangeBase = (from >= 0 ? (base.rangeBase as Set<string> | null) : null) ?? new Set(base.selected);
    selected = applyRange(rangeBase, visible, start, index, dismissed);
    rangeId = visible[start].id;
  } else if (options.toggle && !dismissed.has(card.id)) {
    selected = toggled(selected, card.id);
  }
  return { selected, focusId: card.id, last: card, rangeId, rangeBase };
}

export function useLightboxSteps(
  count: number,
  focusIndex: number,
  focusCard: (index: number, options: FocusOptions) => void,
  doReveal: (index: number, focus: boolean) => void,
  setLightbox: (lightbox: null) => void,
) {
  const stepLightbox = useCallback(
    (delta: number) => {
      const next = Math.min(count - 1, Math.max(0, focusIndex + delta));
      focusCard(next, { revealCard: false });
      doReveal(next, false);
    },
    [count, focusIndex, focusCard, doReveal],
  );
  const closeLightbox = useCallback(() => {
    setLightbox(null);
    doReveal(Math.max(0, focusIndex), true);
  }, [focusIndex, doReveal, setLightbox]);
  return { stepLightbox, closeLightbox };
}

export function helpKey(event: KeyboardEvent, close: () => void): void {
  if (event.key !== "Escape" && event.key !== "?") return;
  event.preventDefault();
  close();
}

interface LightboxActions {
  step: (delta: number) => void;
  toggle: () => void;
  close: () => void;
  help: () => void;
  zoom: () => void;
}

export function lightboxKey(event: KeyboardEvent, actions: LightboxActions): void {
  if (!["ArrowLeft", "ArrowRight", " ", "z", "Z", "Escape", "?"].includes(event.key)) return;
  event.preventDefault();
  if (event.key === "ArrowLeft") actions.step(-1);
  else if (event.key === "ArrowRight") actions.step(1);
  else if (event.key === " ") actions.toggle();
  else if (event.key === "Escape") actions.close();
  else if (event.key === "?") actions.help();
  else actions.zoom();
}

interface CardKeys<T> {
  target: HTMLElement;
  rows: readonly Row[];
  // Every card in order, those out of view included.
  cards: readonly T[];
  visible: readonly T[];
  focusId: string | null;
  // -1 while the focused card is out of view, which leaves Space and Enter nothing to act on.
  focusIndex: number;
  focusCard: (index: number, options: FocusOptions) => void;
  open: () => void;
}

// The arrows, Space, and Enter on a grid of cards, answering whether the key was one of them.
export function cardKey<T extends { id: string }>(event: KeyboardEvent, keys: CardKeys<T>): boolean {
  const { key } = event;
  const arrow = key === "ArrowLeft" || key === "ArrowRight" || key === "ArrowUp" || key === "ArrowDown";
  if (!arrow && key !== " " && key !== "Enter") return false;
  event.preventDefault();
  const { visible, focusId, focusIndex, focusCard } = keys;
  if (arrow) {
    if (focusIndex < 0 && focusId !== null) focusCard(nearestVisible(keys.cards, visible, focusId), { range: event.shiftKey, revealCard: true });
    else {
      const from = keys.target === document.body && focusId === null ? -1 : focusIndex;
      focusCard(moveFocus(keys.rows, visible.length, from, key as MoveKey), { range: event.shiftKey, revealCard: true });
    }
  } else if (focusIndex >= 0) {
    if (key === " ") focusCard(focusIndex, { toggle: true, revealCard: true });
    else keys.open();
  }
  return true;
}
