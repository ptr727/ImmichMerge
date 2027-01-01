import { describe, expect, it } from "vitest";
import type { Suspect } from "./types";
import {
  advance,
  answered,
  arrive,
  currentSeen,
  emptyWalk,
  failAnswer,
  fromTurned,
  listedIndex,
  noteAgain,
  noteDismissed,
  noteRound,
  patchSeen,
  refreshSeen,
  removeSeen,
  retryAnswer,
  search,
  searchFailed,
  ranShown,
  showSeen,
  stepBack,
  stepNext,
  toTurned,
  visitListed,
  walkProgress,
  type Failure,
  type Found,
  type Pages,
  type Walk,
} from "./walk";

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

const no: Failure = { text: "no", from: "pending", save: false, unknown: false };
const next = (walk: Walk, mode: "open" | "any" = "open") => stepNext(walk, open, mode);
const fixed = () => ({ patch: { status: "fixed" as const }, turn: 90 as const, text: "ran" });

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

  it("comes round to a photo never seen, then to the waiting one shown longest ago, and never to an answered one", () => {
    const pages = listing(a, suspect(2, { status: "dismissed" }), c, suspect(4));
    expect(nextOf(walked(pages, 2, 3), pages, 4)).toBe("a1");
    expect(nextOf(walked(pages, 3, 0, 2), pages, 4)).toBe("a4");
    expect(nextOf(walked(pages, 0, 1), listing(a, suspect(2, { status: "dismissed" })), 2)).toBe("a1");
    expect(nextOf(walked(pages, 1, 0), listing(a, suspect(2, { status: "dismissed" })), 2)).toBe("none");
  });

  it("goes back to the photo it left only where no other one waits, and to the one on screen never", () => {
    const pages = listing(a, b);
    const leaving = (walk: Walk): Walk => ({ ...walk, seek: "open" });
    expect(nextOf(leaving(walked(pages, 0, 1)), pages, 2)).toBe("a1");
    expect(nextOf(leaving(walked(listing(a), 0)), listing(a), 1)).toBe("a1");
    expect(nextOf(walked(listing(a), 0), listing(a), 1)).toBe("none");
  });

  it("asks for a page that was let go before it takes a seen photo", () => {
    const page = (n: number) => Array.from({ length: 100 }, (_, at) => suspect(n * 100 + at + 1));
    const walk = { ...walked(listing(...page(0)), ...Array.from({ length: 100 }, (_, at) => at)), seek: "open" as const };
    expect(search(walk, new Map([[0, page(0)], [2, [suspect(201)]]]), 201, (item) => item.asset_id === "a7", "open")).toEqual({ kind: "load", index: 100 });
    expect(nextOf(walk, new Map([[0, page(0)], [1, page(1)]]), 200)).toBe("a101");
  });

  it("ends where a loaded page holds fewer photos than the total says", () => {
    expect(nextOf(walked(listing(a), 0), listing(a), 3)).toBe("none");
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
    walk = next(next(walk));
    expect([walk.at, walk.seek]).toEqual([2, null]);
    expect(next(walk).seek).toBe("open");
    expect(stepBack(next(walk))).toEqual(walk);
  });

  it("goes on from an earlier photo to the next one seen with no answer, or any under another filter", () => {
    const walk = stepBack(stepBack(walked(pages, 0, 1, 2)));
    expect(advance(walk, (item) => item.asset_id === "a3", "open").at).toBe(2);
    expect(advance(walk, () => false, "open").seek).toBe("open");
    expect(advance(walk, () => false, "any").at).toBe(1);
  });

  it("stays on its photo when a save fails, and offers that one first after the next answer", () => {
    const failed = failAnswer(walked(pages, 0, 1, 2), "a1", no);
    expect([failed.at, failed.errors.get("a1")]).toEqual([2, no]);
    const after = advance(failed, () => false, "open");
    expect([ids(after), after.at]).toEqual([["a2", "a3", "a1"], 2]);
    expect(showSeen(failed, "a1").at).toBe(0);
    expect(failAnswer(failed, "a9", no)).toBe(failed);
  });

  it("marks a photo answered again as saved, without going on, until the wait ends", () => {
    const start = walked(pages, 0, 1);
    const sent = noteAgain(start, "a2");
    expect(answered(sent, "a2", 5)).toEqual({ ...start, again: { id: "a2", saved: 5 } });
    expect(answered(sent, "a1", 5)).toBe(sent);
    const failed = failAnswer(sent, "a2", no);
    expect(failed.again).toBeNull();
    expect(answered(failed, "a2", 5)).toBe(failed);
    // Reached by going back, it becomes the last one, so Next does not go back over the trail.
    const back = noteAgain(stepBack(start), "a1");
    expect([ids(back), back.at]).toEqual([["a2", "a1"], 1]);
    expect(showSeen(sent, "a1").again).toBeNull();
    expect(failAnswer(sent, "a1", no).again).toEqual(sent.again);
  });

  it("keeps a search that found nothing from looking again, and keeps a listed photo on screen under another filter", () => {
    const pending = searchFailed(next(walked(pages, 2)), pages);
    expect([pending.ended, pending.seek]).toEqual([true, "open"]);
    expect(next(pending).ended).toBe(false);
    expect(searchFailed(next(walked(pages, 2), "any"), pages).seek).toBeNull();
  });

  it("takes a seen photo again under another filter, once no other is left", () => {
    const walk = next(walked(pages, 0, 1, 2), "any");
    const found = search(walk, pages, 3, open, "any");
    expect(found.kind === "found" && found.seen.suspect.asset_id).toBe("a1");
    if (found.kind === "found") expect(ids(arrive(walk, found.seen))).toEqual(["a2", "a3", "a1"]);
  });

  it("drops the photos a run changed and their errors, and keeps the one on screen in its new state", () => {
    const walk = failAnswer(failAnswer(stepBack(walked(pages, 2, 0)), "a1", no), "a3", no);
    const removed = removeSeen(walk, ["a1"], "open", fixed);
    expect([ids(removed), removed.at, [...removed.errors.keys()], ranShown(removed)]).toEqual([["a3"], 0, ["a3"], false]);
    const kept = removeSeen(walk, ["a3"], "open", fixed);
    expect([ids(kept), kept.at, kept.ran, [...kept.errors.keys()]]).toEqual([["a3", "a1"], 0, { id: "a3", turn: 90, text: "ran", edits: "fp-3" }, ["a1"]]);
    expect(kept.trail[0].suspect.status).toBe("fixed");
  });

  it("goes on from a photo a run changed the way it went back, else looks from the top", () => {
    const walk = removeSeen(stepBack(walked(pages, 0, 1, 2)), ["a2"], "open", fixed);
    const after = next(walk);
    expect([ids(after), after.at, after.ran, after.from]).toEqual([["a1", "a3"], 1, null, null]);
    const none = next(removeSeen(walked(pages, 1), ["a2"], "open", fixed));
    expect([ids(none), none.seek, none.from]).toEqual([[], "open", 0]);
    const back = stepBack(walk);
    expect([ids(back), back.at, back.ran]).toEqual([["a1", "a3"], 0, null]);
  });

  it("does not go back to a failed photo while it is tried again", () => {
    const pages = listing(suspect(1), suspect(2), suspect(3));
    const failed = failAnswer(walked(pages, 0, 1), "a1", no);
    expect(advance(failed, open, "open").seek).toBeNull();
    const again = retryAnswer(failed, "a1", true);
    expect(advance(again, open, "open").seek).toBe("open");
  });
});

// Drives the walk as the view does, over a queue whose pages a read lets go.
class Visit {
  walk: Walk = { ...emptyWalk("k"), seek: "open" };
  ahead: Found | null = null;
  pages = new Map<number, Suspect[]>();
  asked = 0;

  constructor(
    public queue: Suspect[],
    public held: Set<string>,
  ) {
    this.read();
  }

  open = (item: Suspect) => item.status === "pending" && !this.held.has(item.asset_id);
  listed = (item: Suspect) => this.open(item) && listedIndex(this.pages, item.asset_id) !== null;
  shown = () => currentSeen(this.walk)?.suspect.asset_id ?? null;
  waiting = () => this.queue.filter(this.open).map((item) => item.asset_id);
  load = (page: number) => this.pages.set(page, this.queue.slice(page * 100, (page + 1) * 100));

  read(kept: number[] = [0]) {
    this.pages.clear();
    kept.forEach(this.load);
    this.settle();
  }

  settle() {
    for (let step = 0; step < 100; step += 1) {
      this.walk = refreshSeen(this.walk, this.pages);
      const { walk } = this;
      const seeking = walk.seek !== null && !walk.ended;
      const found = search(walk, this.pages, this.queue.length, this.open, "open");
      this.ahead = seeking ? null : found;
      if (found.kind === "load") {
        this.asked += 1;
        this.load(Math.floor(found.index / 100));
        continue;
      }
      this.walk = noteRound(walk, found);
      if (seeking) this.walk = found.kind === "found" ? arrive(this.walk, found.seen) : searchFailed(this.walk, this.pages);
      if (this.walk === walk) return;
    }
    throw new Error("the walk does not settle");
  }

  right() {
    if (this.ahead?.kind !== "found") return;
    this.walk = stepNext(this.walk, this.listed, "open");
    this.settle();
  }

  dismiss() {
    const id = this.shown();
    if (id === null) return;
    this.queue = this.queue.filter((item) => item.asset_id !== id);
    this.walk = advance(patchSeen(this.walk, id, { status: "dismissed" }), this.listed, "open");
  }

  accept() {
    const id = this.shown();
    if (id === null) return;
    this.held.add(id);
    this.walk = advance(this.walk, this.listed, "open");
  }
}

describe("a visit to the waiting photos", () => {
  const many = (from: number, count: number) => Array.from({ length: count }, (_, at) => suspect(from + at));
  const heldBut = (queue: Suspect[], ...open: string[]) => new Set(queue.map((item) => item.asset_id).filter((id) => !open.includes(id)));

  it("comes back to a photo that moved to a page not loaded", () => {
    const queue = many(1, 250);
    const visit = new Visit(queue, heldBut(queue, "a2", "a3", "a201"));
    for (let press = 0; press < 4; press += 1) visit.right();
    // An answer elsewhere moves the last photo of the third page to the second.
    visit.queue = visit.queue.filter((item) => item.asset_id !== "a150");
    visit.read([0, 2]);
    const shown = [visit.shown()];
    for (let press = 0; press < 6; press += 1) {
      visit.right();
      shown.push(visit.shown());
    }
    expect(shown).toEqual(["a3", "a2", "a201", "a3", "a2", "a201", "a3"]);
  });

  it("asks for no page again while the list stays as it is", () => {
    const queue = many(1, 350);
    const visit = new Visit(queue, heldBut(queue, "a2", "a120", "a340"));
    for (let press = 0; press < 3; press += 1) visit.right();
    const { asked } = visit;
    for (let press = 0; press < 9; press += 1) visit.right();
    expect([asked, visit.asked]).toEqual([3, 3]);
  });

  it("shows every waiting photo before long, and ends only where no other waits, whatever changes", () => {
    let state = 20261231;
    const random = (below: number) => {
      state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
      return Math.floor((state / 2 ** 32) * below);
    };
    let ends = 0;
    for (let run = 0; run < 20; run += 1) {
      const queue = many(1, 100 + random(250));
      const visit = new Visit(queue, heldBut(queue, ...Array.from({ length: 1 + random(6) }, () => queue[random(queue.length)].asset_id)));
      const check = () => {
        if (visit.ahead?.kind !== "none") return;
        ends += 1;
        expect(visit.waiting().filter((id) => id !== visit.shown())).toEqual([]);
      };
      check();
      for (let step = 0; step < 40; step += 1) {
        const act = random(10);
        if (act < 5) {
          visit.right();
          check();
          continue;
        }
        if (act === 5) visit.dismiss();
        else if (act === 6) visit.accept();
        else if (act === 7) visit.held.delete([...visit.held][random(visit.held.size)]);
        else if (act === 8) visit.queue = visit.queue.toSpliced(random(visit.queue.length + 1), 0, suspect(1000 * (run + 1) + step));
        else visit.queue = visit.queue.toSpliced(random(visit.queue.length), 1);
        visit.read([0, random(Math.ceil(visit.queue.length / 100))]);
        check();
      }
      const waiting = visit.waiting();
      const shown = new Set([visit.shown()]);
      for (let press = 0; press <= 2 * waiting.length; press += 1) {
        visit.right();
        shown.add(visit.shown());
        check();
      }
      expect(waiting.filter((id) => !shown.has(id))).toEqual([]);
    }
    expect(ends).toBeGreaterThan(0);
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
