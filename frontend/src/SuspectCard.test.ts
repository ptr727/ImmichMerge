import { describe, expect, it } from "vitest";
import {
  EMPTY_REVIEW,
  SOURCES,
  acceptPlan,
  acceptedEntries,
  angleForKey,
  clearAccepted,
  describeEdits,
  describeSuspect,
  drop,
  otherTurns,
  keyForAngle,
  pick,
  reconcile,
  shownAngle,
  sourceLabel,
  toggleAccept,
} from "./SuspectCard";
import type { Suspect } from "./types";

function suspect(id: string, patch: Partial<Suspect> = {}): Suspect {
  return {
    asset_id: id,
    width: 400,
    height: 300,
    edits: [],
    edits_fingerprint: `fp-${id}`,
    face_count: 0,
    source: "import",
    pair_asset_id: null,
    paired: false,
    proposed_turn: 90,
    proposal_current: true,
    opinions: [],
    confidence: 0.8,
    status: "pending",
    undo: null,
    dismiss_answer: null,
    created_at: "2026-01-01T00:00:00+00:00",
    updated_at: "2026-01-01T00:00:00+00:00",
    ...patch,
  };
}

const a = suspect("a");
const b = suspect("b");

describe("keys", () => {
  it("maps 1 to the current picture and 2 to 4 to the turns", () => {
    expect(["1", "2", "3", "4", "5", "d"].map(angleForKey)).toEqual([0, 90, 180, 270, null, null]);
    expect([0, 90, 180, 270].map((angle) => keyForAngle(angle as 0 | 90 | 180 | 270))).toEqual(["1", "2", "3", "4"]);
  });
});

describe("the review", () => {
  it("picks a turn, and 1 picks the current picture", () => {
    const picked = pick(EMPTY_REVIEW, a, 180);
    expect(shownAngle(picked.get("a"))).toBe(180);
    const current = pick(picked, a, 0);
    expect(current.get("a")).toMatchObject({ turn: 0, accepted: false });
    expect(pick(current, a, 0)).toBe(current);
    expect(pick(EMPTY_REVIEW, a, 0).get("a")).toMatchObject({ turn: 0, accepted: false });
  });

  it("never accepts the current picture, and lists no accepted turn for it", () => {
    const current = pick(EMPTY_REVIEW, a, 0);
    expect(toggleAccept(current, a)).toBe(current);
    expect(acceptedEntries(current)).toEqual([]);
  });

  it("says what Accept does for each pick", () => {
    const plain = (entry: ReturnType<typeof pick>) => acceptPlan(a, entry.get("a"), 2);
    expect(acceptPlan(a, undefined, 2)).toEqual({ label: "Accept", status: "Pick the upright option", kind: "none" });
    expect(plain(pick(EMPTY_REVIEW, a, 0))).toEqual({ label: "Keep as is", status: "Keep as is: dismisses this suspect", kind: "keep" });
    expect(plain(pick(EMPTY_REVIEW, a, 90))).toEqual({ label: "Turn 90°", status: "Turn 90° clockwise: Enter accepts it", kind: "queue" });
    expect(plain(toggleAccept(pick(EMPTY_REVIEW, a, 180), a))).toEqual({ label: "Turn 180° queued", status: "Turn 180° clockwise: queued for apply (2 queued)", kind: "queued" });
    for (const [dismiss_answer, status] of [["upright", "Kept as is"], ["unclear", "Can't tell"], [null, "Dismissed"]] as const) {
      expect(acceptPlan(suspect("a", { status: "dismissed", dismiss_answer }), undefined, 0)).toEqual({ label: "Restore", status, kind: "restore" });
    }
  });

  it("cannot accept a card with no turn picked", () => {
    expect(toggleAccept(EMPTY_REVIEW, a)).toBe(EMPTY_REVIEW);
  });

  it("accepts the picked turn, and Enter again un-accepts it", () => {
    const accepted = toggleAccept(pick(EMPTY_REVIEW, a, 270), a);
    expect(acceptedEntries(accepted).map(({ suspect, turn }) => [suspect.asset_id, turn])).toEqual([["a", 270]]);
    const undone = toggleAccept(accepted, a);
    expect(acceptedEntries(undone)).toEqual([]);
    expect(shownAngle(undone.get("a"))).toBe(270);
  });

  it("drops an acceptance when another turn or the current picture is picked", () => {
    const accepted = toggleAccept(pick(EMPTY_REVIEW, a, 90), a);
    expect(pick(accepted, a, 90)).toBe(accepted);
    expect(acceptedEntries(pick(accepted, a, 180))).toEqual([]);
    expect(acceptedEntries(pick(accepted, a, 0))).toEqual([]);
    expect(shownAngle(pick(accepted, a, 0).get("a"))).toBe(0);
  });

  it("keeps the accepted turns in the order they were accepted", () => {
    let review = pick(pick(EMPTY_REVIEW, a, 90), b, 180);
    review = toggleAccept(review, b);
    review = toggleAccept(review, a);
    expect(acceptedEntries(review).map((entry) => entry.suspect.asset_id)).toEqual(["b", "a"]);
  });

  it("refuses a pick on a suspect that does not show pending", () => {
    for (const status of ["dismissed", "fixed", "partner fixed"] as const) {
      expect(pick(EMPTY_REVIEW, suspect("x", { status }), 90)).toBe(EMPTY_REVIEW);
    }
  });

  it("clears the accepted turns and keeps the picks", () => {
    const review = toggleAccept(pick(pick(EMPTY_REVIEW, a, 90), b, 180), a);
    const cleared = clearAccepted(review);
    expect(acceptedEntries(cleared)).toEqual([]);
    expect(shownAngle(cleared.get("a"))).toBe(0);
    expect(shownAngle(cleared.get("b"))).toBe(180);
  });

  it("drops the picks of dismissed suspects", () => {
    const review = pick(EMPTY_REVIEW, a, 90);
    expect(drop(review, ["b"])).toBe(review);
    expect(drop(review, ["a"]).size).toBe(0);
  });

  it("drops a pick whose suspect no longer shows pending or whose edits changed, and refreshes the rest", () => {
    const review = toggleAccept(pick(pick(pick(EMPTY_REVIEW, a, 90), b, 180), suspect("c"), 270), a);
    const fresh = [suspect("a", { status: "partner fixed" }), suspect("b", { edits_fingerprint: "changed" }), suspect("c", { face_count: 3 })];
    const next = reconcile(review, fresh);
    expect([...next.keys()]).toEqual(["c"]);
    expect(next.get("c")?.suspect.face_count).toBe(3);
    expect(reconcile(review, [suspect("z")])).toBe(review);
  });
});

describe("descriptions", () => {
  it("names the other edits in their order", () => {
    expect(
      describeEdits([
        { action: "crop", parameters: { x: 0, y: 0, width: 10, height: 10 } },
        { action: "rotate", parameters: { angle: 90 } },
        { action: "mirror", parameters: { axis: "horizontal" } },
      ]),
    ).toBe("crop, rotate 90°, mirror horizontal");
  });

  it("describes a card for a screen reader", () => {
    const entry = toggleAccept(pick(EMPTY_REVIEW, a, 180), a).get("a");
    expect(describeSuspect(a, entry)).toBe("Photo a, from imported, confidence 0.80, proposed turn 90°, accepted turn 180°, 0 faces");
    expect(describeSuspect(suspect("b", { proposed_turn: null, confidence: null, status: "dismissed", face_count: 1 }), undefined)).toBe(
      "Photo b, from imported, no proposed turn, 1 face, dismissed",
    );
  });

  it("names a suspect the removed CLIP scan queued, and lists that source last", () => {
    expect(describeSuspect(suspect("c", { source: "clip", proposed_turn: 270 }), undefined)).toBe(
      "Photo c, from clip scan (removed), confidence 0.80, proposed turn 270°, 0 faces",
    );
    expect(sourceLabel("clip")).toBe("CLIP scan (removed)");
    expect(SOURCES[0]).toBe("rotation");
    expect(SOURCES.at(-1)).toBe("clip");
  });

  it("names no turn the removed CLIP scan's opinion gives", () => {
    const opinions = [{ detector: "clip", turn: 180 as const, confidence: 0.6 }];
    expect(otherTurns(suspect("d", { source: "duplicates", opinions })).size).toBe(0);
  });

  it("names the rotation model as Model, and the source in full", () => {
    const opinions = [{ detector: "rotation", turn: 180 as const, confidence: 0.6 }];
    expect([...otherTurns(suspect("m", { opinions }))]).toEqual([[180, "Model says"]]);
    const both = suspect("n", { source: "rotation", opinions: [{ detector: "rotation", turn: 270, confidence: 1 }] });
    expect([...otherTurns(both)]).toEqual([[270, "Model says"]]);
    expect(describeSuspect(both, undefined)).toContain("from rotation model,");
    expect(sourceLabel("rotation")).toBe("Rotation model");
  });

  it.each([
    ["the proposed turn", 90 as const, 90 as const],
    ["upright", 90 as const, 0 as const],
    ["a turn of a card with none proposed", null, 180 as const],
  ])("names nothing for an opinion of %s", (_case, proposed_turn, turn) => {
    expect(otherTurns(suspect("f", { proposed_turn, opinions: [{ detector: "rotation", turn, confidence: null }] })).size).toBe(0);
  });
});
