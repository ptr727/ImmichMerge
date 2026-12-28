// @vitest-environment node
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import {
  closerToOther,
  coverText,
  isMoveResumable,
  isMoveUndoable,
  moveMode,
  moveReason,
  otherSentence,
  outliersUrl,
  ownSentence,
  suggestions,
} from "./moves";
import { groupsStatus } from "./testStubs";
import type { FaceMoveReason, FaceMoveRun, OtherPerson, OutlierFace, RestoreStatus, Status } from "./types";

const contract = JSON.parse(readFileSync(fileURLToPath(new URL("../../openapi.json", import.meta.url)), "utf8")) as {
  components: { schemas: Record<string, { enum: string[] }> };
};
const codes = (name: string) => contract.components.schemas[name].enum;

const other = (id: string, typical: number | null = 0.3, distance = 0.2): OtherPerson => ({
  person_id: id,
  name: `Person ${id}`,
  is_hidden: false,
  face_id: `${id}-face`,
  distance,
  typical_distance: typical,
});

const face = (id: string, patch: Partial<OutlierFace> = {}): OutlierFace => ({
  id,
  asset_id: `${id}-asset`,
  box: [0, 0, 1, 1],
  image_width: 100,
  image_height: 100,
  photo_date: "2020-01-01T00:00:00",
  own_distance: 0.5,
  closest_own_face_id: "own",
  confirmed: false,
  other: null,
  ...patch,
});

describe("the sentences of a run", () => {
  it("has a plain sentence for every reason a move or an undo gives", () => {
    for (const code of codes("FaceMoveReason") as FaceMoveReason[]) {
      for (const undo of [false, true]) {
        const sentence = moveReason(code, undo);
        expect(sentence, code).toBeDefined();
        expect(sentence, code).not.toBe(code);
        expect(sentence, code).not.toContain("_");
      }
    }
  });

  it("has a plain sentence for every state a cover picture ends in", () => {
    for (const code of codes("RestoreStatus") as RestoreStatus[]) {
      expect(coverText(code), code).not.toContain("undefined");
      expect(coverText(code), code).not.toContain("_");
    }
  });
});

describe("the two distances", () => {
  it("marks a face only where the typical distance to the other person is below its own", () => {
    expect(closerToOther(face("a", { other: other("x", 0.4) }))).toBe(true);
    expect(closerToOther(face("a", { other: other("x", 0.6, 0.1) }))).toBe(false);
    expect(closerToOther(face("a", { other: other("x", null, 0.1) }))).toBe(false);
    expect(closerToOther(face("a", { own_distance: null, other: other("x", 0.1) }))).toBe(false);
  });

  it("says how many faces a distance is a mean of, and claims no more than there are", () => {
    expect(ownSentence(face("a"), "Person A", 20)).toBe("On average 0.50 from Person A's 20 closest faces.");
    expect(ownSentence(face("a"), "Person A", 1)).toBe("On average 0.50 from Person A's 1 other face.");
    expect(ownSentence(face("a", { own_distance: null }), "Person A", 0)).toBe("Person A has no other face to compare with.");
    expect(ownSentence(face("a", { own_distance: null }), "this person", 0)).toBe("This person has no other face to compare with.");
    expect(otherSentence(other("x", 0.31))).toBe("On average 0.31 from Person x's closest faces.");
    expect(otherSentence(other("x", null, 0.2))).toBe("0.20 from Person x's closest face.");
  });

  it("suggests the people the faces are closest to, the most frequent first", () => {
    const faces = [face("a", { other: other("x") }), face("b", { other: other("y") }), face("c", { other: other("y") }), face("d")];
    expect(suggestions(faces).map((item) => [item.other.person_id, item.count])).toEqual([
      ["y", 2],
      ["x", 1],
    ]);
  });

  it("asks for the order, the page, and the confirmed faces", () => {
    expect(outliersUrl("a b", "closer_to_other", 1000, true)).toBe("/api/people/a%20b/outliers?order=closer_to_other&limit=1000&confirmed=true");
  });
});

describe("what a move may do", () => {
  const status = (patch: Partial<Status["key"]>, dryRun = false): Status => groupsStatus(patch, dryRun);
  const full = ["face.update", "person.create"];

  it("simulates with dry run on, whatever the key holds", () => {
    expect(moveMode(status({ permissions: null }, true), "new")).toEqual({ dryRun: true, blocked: null });
  });

  it("is refused, and never downgraded, naming what is missing", () => {
    const remedy = " Turn dry run on in Settings, This tool, to simulate.";
    expect(moveMode(status({ permissions: ["person.read"] }), "person").blocked).toBe(`The API key lacks face.update, which moving faces needs.${remedy}`);
    expect(moveMode(status({ permissions: ["face.update"] }), "new").blocked).toBe(`The API key lacks person.create, which moving faces needs.${remedy}`);
    expect(moveMode(status({ permissions: [] }), "new").blocked).toBe(`The API key lacks face.update, person.create, which moving faces needs.${remedy}`);
    expect(moveMode(status({ permissions: null }), "person").blocked).toBe(
      "The API key's permissions could not be read, so whether it holds face.update is unknown, so moving faces is off until that is resolved. Turn dry run on in Settings, This tool, to simulate meanwhile.",
    );
    const none = status({ permissions: null });
    expect(moveMode({ ...none, key: { ...none.key, present: false } }, "new").blocked).toContain("No API key is set (set IMMICH_API_KEY or IMMICH_API_KEY_FILE), so moving faces is off");
    expect(moveMode(status({ permissions: full }), "new")).toEqual({ dryRun: false, blocked: null });
  });

  it("needs three permissions for a move to no person, and names each missing one", () => {
    const remedy = " Turn dry run on in Settings, This tool, to simulate.";
    expect(moveMode(status({ permissions: [] }), "none").blocked).toBe(`The API key lacks face.update, person.create, person.delete, which moving faces needs.${remedy}`);
    expect(moveMode(status({ permissions: full }), "none").blocked).toBe(`The API key lacks person.delete, which moving faces needs.${remedy}`);
    expect(moveMode(status({ permissions: null }), "none").blocked).toContain("whether it holds face.update, person.create, and person.delete is unknown");
    expect(moveMode(status({ permissions: [...full, "person.delete"] }), "none")).toEqual({ dryRun: false, blocked: null });
  });

  it("is refused on an untested version", () => {
    const base = status({ permissions: full });
    const untested: Status = {
      ...base,
      immich: { ...base.immich, version: "9.0.0" },
      version_check: { ...base.version_check, tested_lowest: "4.0.0", tested_highest: "4.0.0", merge_allowed: false },
    };
    expect(moveMode(untested, "person").blocked).toBe(
      "Immich 9.0.0 is outside the range this release was tested on (4.0.0 to 4.0.0), so writes to Immich are off. Turn dry run on in Settings, This tool, to simulate, or set IMMICHMERGE_ALLOW_UNTESTED_VERSION=true to write anyway.",
    );
  });
});

describe("what a finished move leaves", () => {
  const run: FaceMoveRun = {
    run_id: "1",
    journal_id: 1,
    kind: "face_move",
    state: "done",
    mode: "live",
    outcome: "partial",
    person_id: "from",
    target_id: "to",
    totals: { faces: 4 },
    done: { faces_moved: 1 },
    target_created: false,
    unassign: false,
    holding: null,
    moved: [{ id: "a", kind: "face" }],
    failed: [{ id: "b", kind: "face", error: "refused" }],
    not_attempted: [{ id: "c", kind: "face", reason: "stopped" }],
    in_flight: [],
    unsent: [{ id: "d", kind: "face" }],
    undo_run_id: null,
    unfinished_undo_id: null,
    error: null,
    started_at: "2026-01-01T00:00:00+00:00",
    finished_at: "2026-01-01T00:01:00+00:00",
  };

  it("offers an undo for what it took, or may have taken, and a resume for one left unfinished", () => {
    expect(isMoveUndoable(run)).toBe(true);
    expect(isMoveResumable(run)).toBe(false);
    expect(isMoveResumable({ ...run, unfinished_undo_id: 2 })).toBe(true);
    expect(isMoveUndoable({ ...run, mode: "dry_run" })).toBe(false);
    expect(isMoveUndoable({ ...run, undo_run_id: 2 })).toBe(false);
    expect(isMoveUndoable({ ...run, moved: [] })).toBe(false);
    expect(isMoveUndoable({ ...run, moved: [], failed: [{ id: "b", kind: "face", error: "unverified: timed out" }] })).toBe(true);
  });
});
