import type { Reading } from "./timeLeft";
import type { DuplicateChoice, DuplicatePair, DuplicateResult, DuplicatesDocument } from "./types";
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

// One request for a pair, with the number of its press.
export interface Sent {
  press: number;
  choice: DuplicateChoice;
  // Neither an open one, given up on with its reply still to come, nor a lost one says whether it was stored.
  outcome: "awaited" | "open" | "lost" | "stored" | "unstored";
}

export interface Standing {
  // The answers after the newest stored one that may have replaced it.
  unknown: readonly DuplicateChoice[];
  // The stored answer replaced another one, which leaves the pair out of the export, or may have.
  revised: boolean;
  doubtful: boolean;
}

const revises = (sent: readonly Sent[]) => sent.some((one, at) => one.choice !== "skip" && at + 1 < sent.length && sent[at + 1].choice !== one.choice);

// What a pair's requests, in the order of their presses, say of its stored answer.
// The server ignores an answer older than one it stored, so an older one can only have been replaced.
export function standing(sent: readonly Sent[] = []): Standing {
  const stored = (one: Sent) => one.outcome === "stored";
  const unknown = (one: Sent) => one.outcome === "open" || one.outcome === "lost";
  const end = sent.findLastIndex(stored) + 1;
  const until = sent.slice(0, end);
  const revised = revises(until.filter(stored));
  return {
    unknown: sent.slice(end).filter(unknown).map((one) => one.choice),
    revised,
    doubtful: !revised && revises(until.filter((one) => stored(one) || unknown(one))),
  };
}

export interface DuplicatesMemory {
  queue: DuplicatePair[];
  trail: Seen[];
  latest: DuplicateResult | null;
  back: number;
  gone: boolean;
  // The grid's cards, where an answered one stays until the user asks for more.
  batch: DuplicatePair[];
}

export const EMPTY_MEMORY: DuplicatesMemory = { queue: [], trail: [], latest: null, back: 0, gone: false, batch: [] };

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

function keeping(memory: DuplicatesMemory, shown: DuplicatePair | null): DuplicatesMemory {
  const at = shown === null ? -1 : memory.trail.findIndex((entry) => pairKey(entry.pair) === pairKey(shown));
  return { ...memory, back: at < 0 ? 0 : memory.trail.length - at };
}

// `advance` says the press was made in One at a time, which goes on only while it still shows that pair.
// `latest` is false for a reply about an older press, which the last answer does not go back to.
export function answered(memory: DuplicatesMemory, result: DuplicateResult, sent?: DuplicatePair, advance = true, latest = true): DuplicatesMemory {
  const key = pairKey(result);
  const at = memory.trail.findIndex((entry) => pairKey(entry.pair) === key);
  const pair = at >= 0 ? memory.trail[at].pair : (memory.queue.find((waiting) => pairKey(waiting) === key) ?? sent);
  if (pair === undefined) return memory;
  const before = at >= 0 ? memory.trail[at] : null;
  const revised = before !== null && (before.revised || (before.result !== null && before.result.answer !== "skip" && before.result.answer !== result.answer));
  const entry: Seen = { pair, result, revised };
  const next: DuplicatesMemory = {
    ...memory,
    queue: memory.queue.filter((waiting) => pairKey(waiting) !== key),
    trail: at >= 0 ? memory.trail.map((held, index) => (index === at ? entry : held)) : [...memory.trail, entry],
    latest: latest || (memory.latest !== null && pairKey(memory.latest) === key) ? result : memory.latest,
  };
  const shown = currentPair(memory);
  if (advance && shown !== null && pairKey(shown) === key) return at >= 0 ? stepForward(next) : { ...next, gone: false };
  return keeping(next, shown);
}

// A reopened passed pair leaves the trail too, or the page would stay on it.
// `showing` says One at a time is on screen, and `advance` that the press was made there.
export function dropped(memory: DuplicatesMemory, key: string, advance = true, showing = true): DuplicatesMemory {
  const shown = currentPair(memory);
  const unanswered = (entry: Seen) => entry.result === null && pairKey(entry.pair) === key;
  const onScreen = shown !== null && pairKey(shown) === key;
  if (onScreen && showing) {
    // A press made elsewhere takes nothing from the screen.
    if (!advance) return memory;
    const reopened = revisited(memory)?.result === null;
    return { ...memory, queue: [], trail: memory.trail.filter((entry) => !unanswered(entry)), back: reopened ? memory.back - 1 : memory.back, gone: true };
  }
  const next = { ...memory, queue: memory.queue.filter((pair) => pairKey(pair) !== key), trail: memory.trail.filter((entry) => !unanswered(entry)) };
  return keeping(next, onScreen ? null : shown);
}

export function placed(memory: DuplicatesMemory, pair: DuplicatePair): DuplicatesMemory {
  const key = pairKey(pair);
  if (memory.trail.some((entry) => pairKey(entry.pair) === key)) return { ...keeping(memory, pair), gone: false };
  return { ...memory, queue: [pair, ...memory.queue.filter((waiting) => pairKey(waiting) !== key)], back: 0, gone: false };
}

// Adds waiting pairs at the end of the grid, never in between, up to its size.
export function filled(memory: DuplicatesMemory, pairs: readonly DuplicatePair[]): DuplicatesMemory {
  const known = new Set([...memory.batch, ...memory.trail.filter((entry) => entry.result !== null).map((entry) => entry.pair)].map(pairKey));
  const added = pairs.filter((pair) => !known.has(pairKey(pair))).slice(0, Math.max(0, QUEUE_LIMIT - memory.batch.length));
  return added.length === 0 ? memory : { ...memory, batch: [...memory.batch, ...added] };
}

// Gives a pair its card.
// In a full grid it takes the place of the first answered card not in `kept`, so no other card moves.
// Where there is none, it comes on top of the grid's size, in place of an earlier one there.
export function carded(memory: DuplicatesMemory, pair: DuplicatePair, kept: ReadonlySet<string>): DuplicatesMemory {
  if (memory.batch.some((held) => pairKey(held) === pairKey(pair))) return memory;
  if (memory.batch.length < QUEUE_LIMIT) return { ...memory, batch: [...memory.batch, pair] };
  const done = new Set(memory.trail.filter((entry) => entry.result !== null).map((entry) => pairKey(entry.pair)));
  const first = memory.batch.findIndex((held) => done.has(pairKey(held)) && !kept.has(pairKey(held)));
  const at = first < 0 ? QUEUE_LIMIT : first;
  return { ...memory, batch: [...memory.batch.slice(0, at), pair, ...memory.batch.slice(at + 1)] };
}

export const uncarded = (memory: DuplicatesMemory, keys: ReadonlySet<string>): DuplicatesMemory => ({ ...memory, batch: memory.batch.filter((pair) => !keys.has(pairKey(pair))) });

export function nextOpen(count: number, from: number, open: (index: number) => boolean): number {
  for (let step = 1; step < count; step += 1) {
    const index = (from + step) % count;
    if (open(index)) return index;
  }
  return -1;
}

export function revisitNote(entry: Seen, held = false): string | null {
  if (entry.revised) return "This answer was changed, so the pair is left out of the export.";
  if (entry.result === null || entry.result.answer === "skip") return null;
  const since = held ? "" : ", since the engines' verdicts have been shown";
  return `Changing this answer keeps the new one, but leaves the pair out of the export${since}.`;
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
