import { describe, expect, it } from "vitest";
import type { AcceptedEntry } from "./SuspectCard";
import type { Suspect, SuspectQuery } from "./types";
import { advance, answered, arrive, closeReopen, emptyWalk, failAnswer, fromTurned, noteAgain, noteDismissed, noteQueued, removeSeen, reopenSeen, retryAnswer, search, searchFailed, ranShown, showSeen, stepBack, stepNext, stepToOpen, toTurned, visitListed, walkProgress, type Failure, type Pages, type Walk } from "./walk";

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

const no: Failure = { text: "no", from: "pending", save: false };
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
    expect(advance(failed, () => false, "open").at).toBe(0);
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

  it("goes from a photo a run changed to the first one still unanswered, else looks from the top", () => {
    const walk = removeSeen(stepBack(walked(pages, 0, 1, 2)), ["a2"], "open", fixed);
    const after = next(walk);
    expect([ids(after), after.at, after.ran]).toEqual([["a1", "a3"], 0, null]);
    const none = next(removeSeen(walked(pages, 1), ["a2"], "open", fixed));
    expect([ids(none), none.seek, none.from]).toEqual([[], "open", 0]);
    const back = stepBack(walk);
    expect([ids(back), back.at, back.ran]).toEqual([["a1", "a3"], 0, null]);
  });

  it("does not go back to a failed photo while it is tried again", () => {
    const pages = listing(suspect(1), suspect(2), suspect(3));
    const failed = failAnswer(walked(pages, 0, 1), "a1", no);
    expect(advance(failed, open, "open").at).toBe(0);
    const again = retryAnswer(failed, "a1", true);
    expect(advance(again, open, "open").at).not.toBe(0);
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

describe("a photo to be offered again", () => {
  const [a, b, c] = [suspect(1), suspect(2), suspect(3)];
  const pages = listing(a, b, c);
  // Photo 1 was accepted and left, so it counts as answered until a read drops its turn.
  const accepted = () => noteQueued(walked(pages, 0, 1), "a1", true);

  it("is unanswered again, once for each drop, and not where it was never seen", () => {
    const walk = accepted();
    const reopened = reopenSeen(walk, "a1", 1);
    expect([walk.queued.has("a1"), reopened.queued.has("a1"), reopened.reopen.has("a1")]).toEqual([true, false, true]);
    expect(reopenSeen(reopened, "a1", 1)).toBe(reopened);
    expect(reopenSeen(walk, "a3", 1)).toBe(walk);
  });

  it("comes next after an answer, and no longer once it is accepted again or dismissed", () => {
    const reopened = reopenSeen(accepted(), "a1", 1);
    expect(advance(reopened, open, "open").at).toBe(0);
    expect(noteQueued(reopened, "a1", true).reopen.size).toBe(0);
    expect(noteDismissed(reopened, "a1", true).reopen.size).toBe(0);
    expect(closeReopen(reopened, "a1").reopen.size).toBe(0);
  });

  it("is found by the search behind the photo shown, though it was seen", () => {
    const walk = reopenSeen(noteQueued(walked(pages, 0, 1, 2), "a1", true), "a1", 1);
    expect(nextOf(walk, pages, 3)).toBe("a1");
  });
});

describe("stepToOpen", () => {
  const [a, b, c] = [suspect(1), suspect(2), suspect(3)];

  it("goes to the first photo seen with no answer, else looks in the listing from the top", () => {
    const walk = walked(listing(a, b, c), 0, 1);
    expect(stepToOpen(walk, open).at).toBe(0);
    expect(stepToOpen(walk, (item) => item.asset_id === "a2").at).toBe(1);
    expect(stepToOpen(walk, () => false)).toMatchObject({ seek: "open", from: 0 });
  });
});

describe("walkProgress under the compared filter", () => {
  const judged = [{ detector: "clip" }, { detector: "rotation" }] as unknown as Suspect["opinions"];
  const many = (from: number, to: number) => Array.from({ length: to - from }, (_, n) => suspect(from + n, { opinions: judged }));
  const query: SuspectQuery = { source: null, status: "pending", faces: "any", compared: true };
  const turns = (suspects: Suspect[]) => suspects.map((item) => ({ suspect: item, turn: 90 }) as unknown as AcceptedEntry);
  // 300 compared cards on three pages, and one accepted card that both detectors judged and the filter does not list.
  const listed = many(0, 300);
  const stranger = suspect(999, { opinions: judged });
  const pages = (...read: number[]): Pages => new Map(read.map((page) => [page, listed.slice(page * 100, (page + 1) * 100)]));

  it("counts an accepted turn only where the card was read or seen, so what is left is never too low", () => {
    const accepted = turns([...listed.slice(0, 299), stranger]);
    expect(walkProgress(emptyWalk("k"), query, 300, pages(0), accepted)).toEqual({ answered: 100, left: 200 });
    const seen = visitListed(emptyWalk("k"), pages(1), listed[150], 150);
    expect(walkProgress(seen, query, 300, pages(0), accepted)).toEqual({ answered: 101, left: 199 });
  });

  it("is exact once every page is read", () => {
    const accepted = turns([...listed.slice(0, 299), stranger]);
    expect(walkProgress(emptyWalk("k"), query, 300, pages(0, 1, 2), accepted)).toEqual({ answered: 299, left: 1 });
    expect(walkProgress(emptyWalk("k"), query, 300, pages(0, 1, 2), turns(listed))).toEqual({ answered: 300, left: 0 });
  });
});

