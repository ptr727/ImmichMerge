import { describe, expect, it } from "vitest";
import { analysisReading } from "./PhotoAnalysis";
import { rotationReading } from "./RotationScan";
import { aboutLeft, agoText, DRIFT_MS, GAP_MS, sampled, secondsLeft, type Reading, type Samples } from "./timeLeft";
import { ANALYSIS_IDLE, ROTATION_IDLE } from "./testStubs";

const reading = (done: number, patch: Partial<Reading> = {}): Reading => ({ key: "run|phase", done, total: 1000, cap: null, ...patch });

function polls(count: number, at: (poll: number) => Reading | null, from: Samples | null = null, start = 0): Samples | null {
  let held = from;
  for (let poll = 0; poll < count; poll += 1) held = sampled(held, at(poll), start + poll * 2000, start + poll * 2000);
  return held;
}

const steady = (rate: number, patch: Partial<Reading> = {}) => (poll: number) => reading(poll * rate, patch);

describe("the time left", () => {
  it("says nothing before twenty seconds and three samples of progress", () => {
    expect(secondsLeft(polls(10, steady(2)))).toBeNull();
    expect(secondsLeft(polls(11, steady(2)))).toBe(980);
    const twice = polls(11, (poll) => reading(poll < 4 ? 0 : poll < 8 ? 1 : 2));
    expect(secondsLeft(twice)).toBeNull();
  });

  it("follows the recent rate where the rate changes", () => {
    const slow = polls(60, steady(1));
    expect(secondsLeft(slow)).toBeCloseTo((1000 - 59) * 2);
    const fast = polls(60, (poll) => reading(59 + (poll + 1) * 5), slow, 120_000);
    expect(secondsLeft(fast)).toBeCloseTo(((1000 - 359) * 2) / 5);
  });

  it("starts over for another phase, run, or total, and where done goes back", () => {
    const held = polls(20, steady(2));
    for (const next of [reading(40, { key: "run|other" }), reading(40, { total: 50 }), reading(0)]) {
      expect(sampled(held, next, 40_000, 40_000)?.samples).toHaveLength(1);
    }
    expect(secondsLeft(sampled(held, reading(0), 40_000, 40_000))).toBeNull();
    expect(sampled(held, null, 40_000, 40_000)).toBeNull();
  });

  it("stops saying it for a run that stalls", () => {
    const moving = polls(20, steady(2));
    const still = polls(15, () => reading(38), moving, 40_000);
    expect(secondsLeft(still)).not.toBeNull();
    expect(secondsLeft(polls(5, () => reading(38), still, 70_000))).toBeNull();
  });

  it("starts over after a gap, and where the clock goes back", () => {
    const held = polls(20, steady(2));
    const late = 38_000 + GAP_MS + 1;
    expect(sampled(held, reading(40), late, late)?.samples).toHaveLength(1);
    expect(sampled(held, reading(40), 1000, 1000)?.samples).toHaveLength(1);
    expect(sampled(held, reading(40), 40_000, 40_000)?.samples).toHaveLength(21);
  });

  it("starts over after a sleep, which only the wall clock counts", () => {
    const held = polls(20, steady(2));
    expect(sampled(held, reading(40), 40_000, 3_600_000)?.samples).toHaveLength(1);
    expect(sampled(held, reading(40), 40_000, 40_000 + DRIFT_MS + 1)?.samples).toHaveLength(1);
    expect(sampled(held, reading(40), 40_000, 40_000 - DRIFT_MS - 1)?.samples).toHaveLength(1);
    expect(sampled(held, reading(40), 40_000, 40_000 + DRIFT_MS)?.samples).toHaveLength(21);
  });

  it("says nothing for a total of zero", () => {
    expect(secondsLeft(polls(20, steady(2, { total: 0 })))).toBeNull();
    expect(secondsLeft(null)).toBeNull();
  });

  it("takes the sooner of the end and the limit, once the limit has moved enough", () => {
    const capped = (room: number, per: number) => (poll: number) => reading(poll * 2, { cap: { room, made: Math.floor(poll * per) } });
    expect(secondsLeft(polls(11, capped(10, 1)))).toBe(20);
    expect(secondsLeft(polls(11, capped(10_000, 1)))).toBe(980);
    expect(secondsLeft(polls(11, capped(1, 0.4)))).toBe(980);
    expect(secondsLeft(polls(11, capped(1, 0.5)))).toBe(4);
  });

  it.each([0, 5, 10])("leaves a poll without the limit, here poll %i, out of the limit's rate", (without) => {
    const held = polls(11, (poll) => reading(poll * 2, { cap: poll === without ? null : { room: 10, made: 150 + poll } }));
    expect(secondsLeft(held)).toBeCloseTo(20);
  });

  it("counts the rotation scan's limit only in the library", () => {
    const running = { ...ROTATION_IDLE, run: "one", state: "running" as const, done: 5, total: 100, added: 3, updated: 2, waiting: 290 };
    expect(rotationReading({ ...running, phase: "library" }).cap).toEqual({ room: 10, made: 5 });
    expect(rotationReading({ ...running, phase: "queued" }).cap).toBeNull();
    expect(rotationReading({ ...running, phase: "library", waiting: null }).cap).toBeNull();
    expect(rotationReading({ ...running, phase: "queued" }).key).not.toBe(rotationReading({ ...running, phase: "library" }).key);
  });

  it("starts the photo analysis over after a wait for Immich", () => {
    const running = { ...ANALYSIS_IDLE, run: "one", state: "running" as const };
    expect(analysisReading({ ...running, waiting_for: ["smartSearch"] }).key).not.toBe(analysisReading(running).key);
  });

  it("rounds more coarsely the longer it is", () => {
    expect(aboutLeft(59)).toBe("less than a minute");
    expect(aboutLeft(60)).toBe("about 1 minute");
    expect(aboutLeft(7 * 60 + 20)).toBe("about 7 minutes");
    expect(aboutLeft(13 * 60)).toBe("about 15 minutes");
    expect(aboutLeft(57 * 60)).toBe("about 55 minutes");
    expect(aboutLeft(58 * 60)).toBe("about 1 hour");
    expect(aboutLeft(80 * 60)).toBe("about 1.5 hours");
    expect(aboutLeft(130 * 60)).toBe("about 2 hours");
    expect(aboutLeft(7 * 3600 + 600)).toBe("about 7 hours");
  });

  it("says how long ago a run ended", () => {
    const now = Date.parse("2026-01-02T12:00:00+00:00");
    const ago = (seconds: number) => agoText(new Date(now - seconds * 1000).toISOString(), now);
    expect(ago(-90)).toBe("just now");
    expect(ago(59)).toBe("just now");
    expect(ago(60)).toBe("1 minute ago");
    expect(ago(12 * 60 + 30)).toBe("12 minutes ago");
    expect(ago(3600)).toBe("1 hour ago");
    expect(ago(50 * 3600)).toBe("2 days ago");
  });
});
