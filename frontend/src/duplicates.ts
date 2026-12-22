import type { DuplicatePair, DuplicateResult, DuplicatesDocument } from "./types";

export const QUEUE_LIMIT = 20;
export const REFILL_AT = 3;
export const MAX_SCALE = 8;
export const KEY_SCALE = 3;
const PAN_STEP = 0.1;

export interface Answered {
  pair: DuplicatePair;
  result: DuplicateResult;
  revised: boolean;
}

export interface DuplicatesMemory {
  queue: DuplicatePair[];
  trail: Answered[];
  back: number;
  gone: boolean;
}

export const EMPTY_MEMORY: DuplicatesMemory = { queue: [], trail: [], back: 0, gone: false };

export const pairKey = (pair: { first: string; second: string }): string => `${pair.first}:${pair.second}`;

export const revisited = (memory: DuplicatesMemory): Answered | null => (memory.back > 0 ? (memory.trail[memory.trail.length - memory.back] ?? null) : null);

export const currentPair = (memory: DuplicatesMemory): DuplicatePair | null => revisited(memory)?.pair ?? memory.queue[0] ?? null;

export function nextPair(memory: DuplicatesMemory): DuplicatePair | null {
  if (memory.back === 0) return memory.queue[1] ?? null;
  return memory.back === 1 ? (memory.queue[0] ?? null) : memory.trail[memory.trail.length - memory.back + 1].pair;
}

export function refilled(memory: DuplicatesMemory, pairs: readonly DuplicatePair[]): DuplicatesMemory {
  const held = memory.queue.slice(0, 1);
  const known = new Set([...held, ...memory.trail.map((entry) => entry.pair)].map(pairKey));
  return { ...memory, queue: [...held, ...pairs.filter((pair) => !known.has(pairKey(pair)))] };
}

export const stepForward = (memory: DuplicatesMemory): DuplicatesMemory => ({ ...memory, back: Math.max(0, memory.back - 1), gone: false });

export const stepBack = (memory: DuplicatesMemory): DuplicatesMemory => ({ ...memory, back: Math.min(memory.trail.length, memory.back + 1), gone: false });

export function answered(memory: DuplicatesMemory, result: DuplicateResult): DuplicatesMemory {
  const key = pairKey(result);
  const at = memory.trail.findIndex((entry) => pairKey(entry.pair) === key);
  if (at >= 0) {
    const before = memory.trail[at];
    const revised = before.revised || (before.result.answer !== "skip" && before.result.answer !== result.answer);
    return stepForward({ ...memory, trail: memory.trail.map((entry, index) => (index === at ? { ...entry, result, revised } : entry)) });
  }
  const pair = memory.queue.find((waiting) => pairKey(waiting) === key);
  if (pair === undefined) return memory;
  return { ...memory, queue: memory.queue.filter((waiting) => waiting !== pair), trail: [...memory.trail, { pair, result, revised: false }], gone: false };
}

export function dropped(memory: DuplicatesMemory, lost: DuplicatePair): DuplicatesMemory {
  const key = pairKey(lost);
  const trail = memory.trail.filter((entry) => pairKey(entry.pair) !== key);
  if (trail.length < memory.trail.length) return { ...memory, trail, back: 0, gone: true };
  return { ...memory, queue: [], gone: true };
}

export interface View {
  scale: number;
  x: number;
  y: number;
}

export const FIT: View = { scale: 1, x: 0.5, y: 0.5 };

export interface Box {
  width: number;
  height: number;
}

const between = (value: number, low: number, high: number) => Math.min(high, Math.max(low, value));

export function clampView({ scale, x, y }: View): View {
  const held = between(scale, 1, MAX_SCALE);
  const edge = 0.5 / held;
  return { scale: held, x: between(x, edge, 1 - edge), y: between(y, edge, 1 - edge) };
}

export const toggleZoom = (view: View): View => (view.scale > 1 ? FIT : clampView({ ...view, scale: KEY_SCALE }));

export function zoomAt(view: View, frame: Box, shown: Box, pointer: { x: number; y: number }, factor: number): View {
  if (shown.width <= 0 || shown.height <= 0) return view;
  const scale = between(view.scale * factor, 1, MAX_SCALE);
  const dx = pointer.x - frame.width / 2;
  const dy = pointer.y - frame.height / 2;
  const u = view.x + dx / (shown.width * view.scale);
  const v = view.y + dy / (shown.height * view.scale);
  return clampView({ scale, x: u - dx / (shown.width * scale), y: v - dy / (shown.height * scale) });
}

export function panBy(view: View, shown: Box, dx: number, dy: number): View {
  if (shown.width <= 0 || shown.height <= 0) return view;
  return clampView({ ...view, x: view.x - dx / (shown.width * view.scale), y: view.y - dy / (shown.height * view.scale) });
}

export const panStep = (view: View, across: number, down: number): View =>
  clampView({ ...view, x: view.x + (across * PAN_STEP) / view.scale, y: view.y + (down * PAN_STEP) / view.scale });

export function placement(view: View, frame: Box, shown: Box): { left: number; top: number; width: number; height: number } {
  const width = shown.width * view.scale;
  const height = shown.height * view.scale;
  return { left: frame.width / 2 - view.x * width, top: frame.height / 2 - view.y * height, width, height };
}

export function searchPhase(doc: DuplicatesDocument): string {
  if (doc.state === "idle") return "";
  const compared = doc.total > 0 ? `${doc.done} of ${doc.total} pairs compared` : "";
  if (doc.state === "running") return compared === "" ? "Choosing pairs" : compared;
  const ended = { finished: "Finished", stopped: "Stopped", failed: "Failed" }[doc.state];
  return compared === "" ? ended : `${ended}, ${compared}`;
}

export function skippedNote(skipped: Record<string, number>): string {
  const reasons = Object.entries(skipped);
  return reasons.length === 0 ? "" : `Pairs not compared: ${reasons.map(([reason, count]) => `${count} (${reason})`).join(", ")}`;
}

export function exportBlocked(doc: DuplicatesDocument | null): string | null {
  if (doc === null) return "The answers are not read yet";
  if (doc.exportable > 0) return null;
  if (doc.same + doc.different + doc.skip === 0) return "There are no answers to export yet";
  return "Every answer so far is a skip or was changed, and the export leaves those out";
}
