import { describe, expect, it } from "vitest";
import type { Suspect } from "./types";
import { advance, emptyWalk, failAnswer, fromTurned, noteDismissed, removeSeen, search, stepBack, stepNext, toTurned, visitListed, walkFor, walkProgress, type Pages, type Walk } from "./walk";

const suspect = (n: number, patch: Partial<Suspect> = {}): Suspect => ({
  asset_id: `a${n}`,
  width: 400,
  height: 300,
  edits: [],
  edits_fingerprint: `fp-${n}`,
  face_count: 1,
  source: "clip",
  pair_asset_id: null,
  paired: false,
  proposed_turn: 90,
  proposal_current: true,
  opinions: [],
  confidence: 0.5,
  status: "pending",
  undo: null,
  dismiss_answer: null,
  created_at: "",
  updated_at: "",
  ...patch,
});

const listing = (...suspects: Suspect[]): Pages => new Map([[0, suspects]]);
const open = (item: Suspect) => item.status === "pending";
const ids = (walk: Walk) => walk.trail.map((entry) => entry.suspect.asset_id);

const walked = (pages: Pages, ...places: number[]): Walk => places.reduce((walk, place) => visitListed(walk, pages, pages.get(0)![place], place), emptyWalk("k"));

const nextOf = (walk: Walk, pages: Pages, total: number) => {
  const found = search(walk, pages, total, open, "open");
  return found.kind === "found" ? found.seen.suspect.asset_id : found.kind;
};

describe("search", () => {
  const [a, b, c] = [suspect(1), suspect(2), suspect(3)];

  it("takes the one after the photo shown, however a read moved it", () => {
    const walk = walked(listing(a, b, c), 1);
    expect(nextOf(walk, listing(suspect(9), a, b, c), 4)).toBe("a3");
  });

  it("finds the place after a photo that left the listing by the ones that followed it", () => {
    const walk = walked(listing(a, b, c), 1);
    expect(nextOf(walk, listing(suspect(9), a, c), 3)).toBe("a3");
  });

  it("comes round to an unanswered photo, and never to an answered or a seen one", () => {
    const pages = listing(a, suspect(2, { status: "dismissed" }), c);
    expect(nextOf(walked(pages, 2), pages, 3)).toBe("a1");
    expect(nextOf(walked(pages, 0, 2), pages, 3)).toBe("none");
  });

  it("asks for a page that is not loaded, and takes the photo there once it is", () => {
    const first = Array.from({ length: 100 }, (_, n) => suspect(n + 1));
    const walk = walked(new Map([[0, first]]), 99);
    expect(search(walk, new Map([[0, first]]), 101, open, "open")).toEqual({ kind: "load", index: 100 });
    expect(nextOf(walk, new Map([[0, first], [1, [suspect(101)]]]), 101)).toBe("a101");
  });
});

describe("the walk", () => {
  const pages = listing(suspect(1), suspect(2), suspect(3));

  it("walks back over the photos seen and forward to where it was", () => {
    let walk = walked(pages, 0, 1, 2);
    walk = stepBack(stepBack(walk));
    expect(walk.at).toBe(0);
    expect(stepBack(walk)).toBe(walk);
    walk = stepNext(stepNext(walk, "open"), "open");
    expect([walk.at, walk.seek]).toEqual([2, null]);
    expect(stepNext(walk, "open").seek).toBe("open");
    expect(stepBack(stepNext(walk, "open"))).toEqual(walk);
  });

  it("goes on from an earlier photo to the next one seen with no answer", () => {
    const walk = stepBack(stepBack(walked(pages, 0, 1, 2)));
    expect(advance(walk, (item) => item.asset_id === "a3").at).toBe(2);
    expect(advance(walk, () => false).seek).toBe("open");
  });

  it("goes back to a photo whose answer was not saved, before any new one", () => {
    const failed = failAnswer(walked(pages, 0, 1, 2), "a1", "no");
    expect([failed.at, failed.errors.get("a1")]).toEqual([0, "no"]);
    expect(advance(stepNext(stepNext(failed, "open"), "open"), () => false).at).toBe(0);
    expect(failAnswer(failed, "a9", "no")).toBe(failed);
  });

  it("drops the photos a run changed, and looks for another where the one shown went", () => {
    const walk = walked(pages, 0, 1);
    const removed = removeSeen(walk, ["a2"], 7);
    expect(ids(removed)).toEqual(["a1"]);
    expect([removed.seek, removed.hold, removed.from]).toEqual(["open", 7, 1]);
    const kept = removeSeen(walk, ["a1"], 7);
    expect([ids(kept), kept.at, kept.seek]).toEqual([["a2"], 0, null]);
  });

  it("starts over under another filter", () => {
    const walk = walked(pages, 0);
    expect(walkFor(walk, "k")).toBe(walk);
    expect(walkFor(walk, "other").trail).toEqual([]);
  });
});

describe("walkProgress", () => {
  it("counts the accepted turns and this visit's dismissals as answered, under the filter", () => {
    const pages = listing(suspect(1), suspect(2), suspect(3, { status: "dismissed" }));
    const accepted = [
      { suspect: suspect(1), turn: 90 as const, accepted: true as const },
      { suspect: suspect(8, { source: "search" }), turn: 90 as const, accepted: true as const },
      { suspect: suspect(9, { face_count: 2 }), turn: 90 as const, accepted: true as const },
    ];
    const walk = noteDismissed(emptyWalk("k"), "a3", true);
    expect(walkProgress(walk, { source: "clip", status: "pending", faces: "at-most-one" }, 3, pages, accepted)).toEqual({ answered: 2, left: 1 });
  });
});

describe("turned views", () => {
  it("moves a point of the photo into the turned frame and back", () => {
    const view = { scale: 3, x: 0.2, y: 0.3 };
    // A clockwise quarter turn takes the left edge to the top.
    expect(toTurned(view, 90)).toEqual({ scale: 3, x: 0.7, y: 0.2 });
    for (const angle of [0, 90, 180, 270] as const) {
      const back = fromTurned(toTurned(view, angle), angle);
      expect([back.x.toFixed(6), back.y.toFixed(6)]).toEqual(["0.200000", "0.300000"]);
    }
  });
});
