import { describe, expect, it } from "vitest";
import {
  EMPTY_MEMORY,
  PASS_MAX,
  answered,
  canPass,
  carded,
  currentPair as shownOf,
  dropped,
  filled,
  passedCount,
  stepNext,
  currentPair,
  exportBlocked,
  foundNothingNew,
  nextPair,
  refilled,
  searchCompared,
  searchPhase,
  skippedNote,
  standing,
  stepBack,
  stepForward,
  toggleZoom,
  type Sent,
} from "./duplicates";
import type { DuplicatePair, DuplicateResult, DuplicatesDocument } from "./types";
import { FIT, clampToFrame, clampView, panBy, placement, zoomAt } from "./zoom";

const pair = (n: number): DuplicatePair => ({ first: `a${n}`, second: `b${n}`, first_size: [400, 300], second_size: [400, 300] });
const result = (n: number, answer: DuplicateResult["answer"]): DuplicateResult => ({ first: `a${n}`, second: `b${n}`, answer, category: null, verdicts: null, superseded_by: null });
const doc = (patch: Partial<DuplicatesDocument> = {}): DuplicatesDocument => ({
  run: null,
  state: "idle",
  done: 0,
  total: 0,
  queued: 0,
  skipped: {},
  error: null,
  started_at: null,
  ended_at: null,
  limit: 300,
  same: 0,
  different: 0,
  skip: 0,
  revised: 0,
  exportable: 0,
  waiting: 0,
  ...patch,
});

describe("the page's place", () => {
  const start = refilled(EMPTY_MEMORY, [pair(1), pair(2), pair(3)]);

  it("keeps the pair on screen first when the queue is read again in another order", () => {
    const next = refilled(start, [pair(3), pair(1), pair(4)]);
    expect(next.queue.map((item) => item.first)).toEqual(["a1", "a3", "a4"]);
  });

  it("moves an answered pair to the trail, and never queues it again", () => {
    const next = answered(start, result(1, "same"));
    expect(currentPair(next)?.first).toBe("a2");
    expect(refilled(next, [pair(1), pair(2)]).queue.map((item) => item.first)).toEqual(["a2"]);
  });

  it("steps back through the trail and forward again, no further than its ends", () => {
    const next = answered(answered(start, result(1, "same")), result(2, "skip"));
    const one = stepBack(next);
    expect(currentPair(one)?.first).toBe("a2");
    expect(nextPair(one)?.first).toBe("a3");
    const two = stepBack(stepBack(one));
    expect(two.back).toBe(2);
    expect(currentPair(two)?.first).toBe("a1");
    expect(nextPair(two)?.first).toBe("a2");
    expect(stepForward(stepForward(stepForward(two))).back).toBe(0);
  });

  it("passes up to one pair short of the server's largest answer", () => {
    const many = Array.from({ length: PASS_MAX + 1 }, (_, index) => pair(index + 1));
    let memory = refilled(EMPTY_MEMORY, many);
    for (let count = 0; count < PASS_MAX; count += 1) memory = stepNext(memory);
    expect(passedCount(memory)).toBe(PASS_MAX);
    expect(currentPair(memory)?.first).toBe(`a${PASS_MAX + 1}`);
    expect(canPass(memory)).toBe(false);
    expect(stepNext(memory)).toBe(memory);
    const next = refilled(answered(memory, result(PASS_MAX + 1, "same")), many.slice(0, PASS_MAX));
    expect(currentPair(next)?.first).toBe("a1");
    expect(canPass(next)).toBe(true);
    expect(currentPair(stepNext(next))).toBeNull();
    expect(currentPair(refilled(stepNext(next), many.slice(0, PASS_MAX)))?.first).toBe("a2");
  });

  it("marks a changed same or different answer revised for good, and a changed skip not", () => {
    const given = answered(answered(start, result(1, "same")), result(2, "skip"));
    const skipped = answered(stepBack(given), result(2, "different"));
    expect(skipped.trail[1].revised).toBe(false);
    expect(skipped.back).toBe(0);
    const changed = answered(stepBack(stepBack(given)), result(1, "different"));
    expect(changed.trail[0].revised).toBe(true);
    expect(changed.back).toBe(1);
    const restored = answered(stepBack(changed), result(1, "same"));
    expect(restored.trail[0].revised).toBe(true);
  });
});

describe("the synced view", () => {
  const frame = { width: 400, height: 300 };
  const shown = { width: 400, height: 300 };

  it("draws the fitted picture where it is, and holds its middle while it fits", () => {
    expect(placement(FIT, frame, shown)).toEqual({ left: 0, top: 0, width: 400, height: 300 });
    expect(clampView({ scale: 1, x: 0.9, y: 0.1 })).toEqual(FIT);
  });

  it("keeps the point under the pointer in place while zooming", () => {
    const zoomed = zoomAt(FIT, frame, shown, { x: 100, y: 75 }, 2);
    const drawn = placement(zoomed, frame, shown);
    expect(drawn.left + 0.25 * drawn.width).toBeCloseTo(100);
    expect(drawn.top + 0.25 * drawn.height).toBeCloseTo(75);
    expect(zoomAt(zoomed, frame, shown, { x: 100, y: 75 }, 1000).scale).toBe(12);
    expect(zoomAt(zoomed, frame, shown, { x: 100, y: 75 }, 0.001)).toEqual(FIT);
  });

  it("leaves no empty margin in one frame, and centers a picture smaller than it", () => {
    const wide = { width: 1000, height: 800 };
    const picture = { width: 400, height: 200 };
    expect(clampToFrame({ scale: 2, x: 0.1, y: 0.9 }, wide, picture)).toEqual({ scale: 2, x: 0.5, y: 0.5 });
    expect(clampToFrame({ scale: 5, x: 0, y: 1 }, wide, picture)).toEqual({ scale: 5, x: 0.25, y: 0.6 });
  });

  it("drags no further than the picture's edge", () => {
    const zoomed = toggleZoom(FIT);
    expect(zoomed.scale).toBe(3);
    expect(panBy(zoomed, shown, 10_000, 0).x).toBeCloseTo(1 / 6);
    expect(toggleZoom(zoomed)).toEqual(FIT);
  });
});

describe("the strip's words", () => {
  it("words the progress and the failed pairs", () => {
    const failed = { done: 5, total: 5, queued: 3, skipped: { "undecodable preview": 2 } };
    expect(searchPhase(doc())).toBe("");
    expect(searchPhase(doc({ state: "running" }))).toBe("Choosing pairs");
    expect(searchPhase(doc({ state: "running", done: 2, total: 6 }))).toBe("Comparing pairs");
    expect(searchPhase(doc({ state: "stopped", done: 2, total: 6 }))).toBe("Stopped");
    expect(searchPhase(doc({ state: "failed" }))).toBe("Failed");
    expect(searchPhase(doc({ state: "finished" }))).toBe("Finished");
    expect(searchCompared(doc({ state: "running" }))).toBe("");
    expect(searchCompared(doc({ state: "running", done: 2, total: 6 }))).toBe("2 of 6 pairs compared");
    expect(searchCompared(doc({ state: "finished", done: 850, total: 2000 }))).toBe("850 pairs compared");
    expect(searchCompared(doc({ state: "running", ...failed }))).toBe("3 of 5 pairs compared");
    expect(searchCompared(doc({ state: "finished", ...failed }))).toBe("3 pairs compared");
    expect(skippedNote({})).toBe("");
    expect(skippedNote({ "undecodable preview": 2 })).toBe("Pairs not compared: 2 (undecodable preview)");
  });

  it("finds nothing new only where a finished search queued no pair", () => {
    expect(foundNothingNew(doc({ state: "finished", done: 40, total: 40 }))).toBe(true);
    expect(foundNothingNew(doc({ state: "finished", done: 40, total: 40, queued: 1 }))).toBe(false);
    expect(foundNothingNew(doc({ state: "stopped" }))).toBe(false);
  });

  it("says why there is nothing to export", () => {
    expect(exportBlocked(doc())).toBe("There are no answers to export yet");
    expect(exportBlocked(doc({ skip: 1 }))).toContain("skip or was changed");
    expect(exportBlocked(doc({ same: 1, exportable: 1 }))).toBeNull();
  });
});

describe("a save that lands after the page moved", () => {
  const start = refilled(EMPTY_MEMORY, [pair(1), pair(2), pair(3)]);

  it("leaves the pair on screen where the press was made elsewhere", () => {
    const shown = answered(start, result(1, "same"), pair(1), false);
    expect(shownOf(shown)?.first).toBe("a1");
    expect(shown.back).toBe(1);
    const other = answered(start, result(2, "same"), pair(2), false);
    expect(shownOf(other)?.first).toBe("a1");
    expect(other.queue.map((item) => item.first)).toEqual(["a1", "a3"]);
  });

  it("keeps an answer for a pair the queue no longer holds", () => {
    expect(answered(start, result(7, "same"), pair(7), false).trail.map((entry) => entry.pair.first)).toEqual(["a7"]);
  });

  it("drops a pair off screen without a word on the one shown", () => {
    const next = dropped(start, "a2:b2", false, true);
    expect(next.queue.map((item) => item.first)).toEqual(["a1", "a3"]);
    expect(next.gone).toBe(false);
    expect(dropped(start, "a1:b1", false, true)).toBe(start);
    expect(dropped(start, "a1:b1", false, false).queue.map((item) => item.first)).toEqual(["a2", "a3"]);
  });

  it("fills the grid to its size, at the end, without the answered pairs", () => {
    const many = Array.from({ length: 25 }, (_, index) => pair(index + 1));
    const first = filled(answered(start, result(1, "same")), many.slice(0, 3));
    expect(first.batch.map((item) => item.first)).toEqual(["a2", "a3"]);
    const full = filled(first, [pair(9), ...many]);
    expect(full.batch).toHaveLength(20);
    expect(full.batch.slice(0, 3).map((item) => item.first)).toEqual(["a2", "a3", "a9"]);
    expect(filled(full, many)).toBe(full);
  });

  it("gives a pair from outside a full grid the place of its first answered card that is settled", () => {
    const many = Array.from({ length: 20 }, (_, index) => pair(index + 1));
    const keys = (memory: { batch: DuplicatePair[] }) => memory.batch.map((item) => item.first);
    const full = [3, 5, 6].reduce((memory, n) => answered(memory, result(n, "same"), pair(n), false), filled(EMPTY_MEMORY, many));
    const joined = carded(full, pair(30), new Set(["a3:b3"]));
    expect(keys(joined)).toEqual(keys(full).with(4, "a30"));
    expect(carded(joined, pair(30), new Set())).toBe(joined);
    expect(keys(carded({ ...full, batch: many.slice(0, 19) }, pair(30), new Set()))).toEqual([...keys({ batch: many.slice(0, 19) }), "a30"]);
  });

  it("puts it on top where no card is answered, in place of an earlier one there", () => {
    const many = Array.from({ length: 20 }, (_, index) => pair(index + 1));
    const over = carded(carded(filled(EMPTY_MEMORY, many), pair(30), new Set()), pair(31), new Set());
    expect(over.batch).toEqual([...many, pair(31)]);
  });
});

describe("what a pair's requests say of its stored answer", () => {
  const sent = (...all: [Sent["choice"], Sent["outcome"]][]) => standing(all.map(([choice, outcome], index) => ({ press: index + 1, choice, outcome })));

  it.each(["open", "lost"] as const)("does not know the stored answer while a later one is %s", (outcome) => {
    expect(sent(["same", "stored"], ["skip", outcome], ["different", "unstored"])).toEqual({ unknown: ["skip"], revised: false, doubtful: false });
    expect(sent(["skip", outcome], ["same", "stored"]).unknown).toEqual([]);
    expect(standing()).toEqual({ unknown: [], revised: false, doubtful: false });
  });

  it("tells a changed answer from one that may have been changed", () => {
    expect(sent(["same", "stored"], ["skip", "stored"]).revised).toBe(true);
    expect(sent(["skip", "stored"], ["same", "stored"])).toEqual({ unknown: [], revised: false, doubtful: false });
    expect(sent(["same", "unstored"], ["skip", "stored"]).doubtful).toBe(false);
    expect(sent(["same", "lost"], ["different", "stored"])).toEqual({ unknown: [], revised: false, doubtful: true });
    expect(sent(["same", "lost"], ["same", "stored"]).doubtful).toBe(false);
    expect(sent(["skip", "lost"], ["same", "stored"]).doubtful).toBe(false);
    // Neither lost one changes the stored answer by itself.
    expect(sent(["same", "lost"], ["skip", "lost"], ["same", "stored"]).doubtful).toBe(true);
    expect(sent(["same", "stored"], ["different", "stored"], ["skip", "lost"], ["different", "stored"])).toEqual({ unknown: [], revised: true, doubtful: false });
  });
});
