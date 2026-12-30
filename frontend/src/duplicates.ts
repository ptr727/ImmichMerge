import type { Reading } from "./timeLeft";
import type { DuplicatePair, DuplicateResult, DuplicatesDocument } from "./types";
import { FIT, clampView, type View } from "./zoom";

export const QUEUE_LIMIT = 20;
export const QUEUE_MAX = 200;
// One below the most the server answers, so a waiting pair not passed over is always within reach.
export const PASS_MAX = QUEUE_MAX - 1;
export const REFILL_AT = 3;
export const KEY_SCALE = 3;
const PAN_STEP = 0.1;

export interface Seen {
  pair: DuplicatePair;
  // Null where the pair was passed over and still waits.
  result: DuplicateResult | null;
  revised: boolean;
}

export interface DuplicatesMemory {
  queue: DuplicatePair[];
  trail: Seen[];
  latest: DuplicateResult | null;
  back: number;
  gone: boolean;
}

export const EMPTY_MEMORY: DuplicatesMemory = { queue: [], trail: [], latest: null, back: 0, gone: false };

export const pairKey = (pair: { first: string; second: string }): string => `${pair.first}:${pair.second}`;

export const revisited = (memory: DuplicatesMemory): Seen | null => (memory.back > 0 ? (memory.trail[memory.trail.length - memory.back] ?? null) : null);

export const currentPair = (memory: DuplicatesMemory): DuplicatePair | null => revisited(memory)?.pair ?? memory.queue[0] ?? null;

export const passedCount = (memory: DuplicatesMemory): number => memory.trail.filter((entry) => entry.result === null).length;

export const canPass = (memory: DuplicatesMemory): boolean => {
  const passed = passedCount(memory);
  return memory.back === 0 && memory.queue.length > 0 && passed < PASS_MAX && (memory.queue.length > 1 || passed > 0);
};

export function nextPair(memory: DuplicatesMemory): DuplicatePair | null {
  if (memory.back > 1) return memory.trail[memory.trail.length - memory.back + 1].pair;
  const ahead = memory.queue[memory.back === 0 ? 1 : 0];
  if (ahead !== undefined) return ahead;
  const shown = currentPair(memory);
  return memory.trail.find((entry) => entry.result === null && entry.pair !== shown)?.pair ?? null;
}

// Passed pairs come up again, oldest first, only once the server lists no other waiting pair.
export function refilled(memory: DuplicatesMemory, pairs: readonly DuplicatePair[]): DuplicatesMemory {
  const held = memory.queue.slice(0, 1);
  const known = new Set([...held, ...memory.trail.map((entry) => entry.pair)].map(pairKey));
  const queue = [...held, ...pairs.filter((pair) => !known.has(pairKey(pair)))];
  if (queue.length > 0 || memory.back > 0) return { ...memory, queue };
  const listed = new Set(pairs.map(pairKey));
  const oldest = memory.trail.find((entry) => entry.result === null && listed.has(pairKey(entry.pair)));
  if (oldest === undefined) return { ...memory, queue };
  return { ...memory, queue: [oldest.pair], trail: memory.trail.filter((entry) => entry !== oldest) };
}

export const stepForward = (memory: DuplicatesMemory): DuplicatesMemory => ({ ...memory, back: Math.max(0, memory.back - 1), gone: false });

export const stepBack = (memory: DuplicatesMemory): DuplicatesMemory => ({ ...memory, back: Math.min(memory.trail.length, memory.back + 1), gone: false });

export function stepNext(memory: DuplicatesMemory): DuplicatesMemory {
  if (memory.back > 0) return stepForward(memory);
  if (!canPass(memory)) return memory;
  const [pair, ...queue] = memory.queue;
  return { ...memory, queue, trail: [...memory.trail, { pair, result: null, revised: false }], gone: false };
}

export function answered(memory: DuplicatesMemory, result: DuplicateResult): DuplicatesMemory {
  const key = pairKey(result);
  const at = memory.trail.findIndex((entry) => pairKey(entry.pair) === key);
  if (at >= 0) {
    const before = memory.trail[at];
    const revised = before.revised || (before.result !== null && before.result.answer !== "skip" && before.result.answer !== result.answer);
    return stepForward({ ...memory, latest: result, trail: memory.trail.map((entry, index) => (index === at ? { ...entry, result, revised } : entry)) });
  }
  const pair = memory.queue.find((waiting) => pairKey(waiting) === key);
  if (pair === undefined) return memory;
  return { ...memory, queue: memory.queue.filter((waiting) => waiting !== pair), trail: [...memory.trail, { pair, result, revised: false }], latest: result, gone: false };
}

// A reopened passed pair leaves the trail too, or the page would stay on it.
export function dropped(memory: DuplicatesMemory, key: string): DuplicatesMemory {
  const shown = revisited(memory);
  const reopened = shown !== null && shown.result === null && pairKey(shown.pair) === key;
  return {
    ...memory,
    queue: [],
    trail: memory.trail.filter((entry) => entry.result !== null || pairKey(entry.pair) !== key),
    back: reopened ? memory.back - 1 : memory.back,
    gone: true,
  };
}

export const foundNothingNew = (doc: DuplicatesDocument): boolean => doc.state === "finished" && doc.queued === 0;

export const toggleZoom = (view: View): View => (view.scale > 1 ? FIT : clampView({ ...view, scale: KEY_SCALE }));

export const panStep = (view: View, across: number, down: number): View =>
  clampView({ ...view, x: view.x + (across * PAN_STEP) / view.scale, y: view.y + (down * PAN_STEP) / view.scale });

export function searchPhase(doc: DuplicatesDocument): string {
  if (doc.state === "idle") return "";
  if (doc.state === "running") return doc.total > 0 ? "Comparing pairs" : "Choosing pairs";
  return doc.state.charAt(0).toUpperCase() + doc.state.slice(1);
}

export function searchCompared(doc: DuplicatesDocument): string {
  if (doc.total === 0) return "";
  const done = doc.done - Object.values(doc.skipped).reduce((sum, count) => sum + count, 0);
  return doc.state === "finished" ? `${done} pairs compared` : `${done} of ${doc.total} pairs compared`;
}

// The search also ends once it has queued its limit of pairs.
export function searchReading(doc: DuplicatesDocument): Reading {
  return { key: `${doc.run}`, done: doc.done, total: doc.total, cap: { room: Math.max(0, doc.limit - doc.queued), made: doc.queued } };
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
