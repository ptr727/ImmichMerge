import { describe, expect, it } from "vitest";
import type { MergeRun, UndoRun } from "./types";
import {
    VERSION_ONE_LIMITS,
    anchorStatusText,
    featureStatusText,
    flightText,
    isUndoable,
    isUnverified,
    limitsText,
    reasonText,
    scopeText,
    skippedText,
    undoCounts,
    undoFraction,
    undoHeadline,
    undoProgressText,
    undoScope,
    undoTone,
} from "./undo";

const merge: MergeRun = {
    run_id: "4",
    journal_id: 4,
    kind: "merge",
    state: "done",
    mode: "live",
    outcome: "completed",
    anchor_id: "anchor",
    totals: { people: 2, faces: 1 },
    done: { people_merged: 2, faces_assigned: 1 },
    chunk: { index: 1, count: 1 },
    merged: [
        { id: "p1", kind: "person" },
        { id: "p2", kind: "person" },
        { id: "f1", kind: "face" },
    ],
    failed: [],
    not_attempted: [],
    error: null,
    started_at: "2026-01-01T00:00:00+00:00",
    finished_at: "2026-01-01T00:01:00+00:00",
};

const undo: UndoRun = {
    run_id: "5",
    journal_id: 5,
    kind: "merge_undo",
    state: "done",
    mode: "live",
    outcome: "completed",
    merge_id: 4,
    anchor_id: "anchor",
    totals: { people: 2, faces: 10, loose_faces: 3 },
    done: { people_restored: 2, faces_restored: 10, loose_faces_released: 3 },
    restored: [],
    skipped: [],
    failed: [],
    not_attempted: [],
    anchor: {},
    holding: { id: null, faces: 0, deleted: null },
    limits: [],
    error: null,
    started_at: "2026-01-01T00:02:00+00:00",
    finished_at: "2026-01-01T00:03:00+00:00",
};

describe("flightText", () => {
    it("words each in-flight write from its action", () => {
        expect(
            flightText({
                id: "a",
                kind: "person",
                action: "create",
                name: "Ada",
            }),
        ).toBe("a person named Ada may have been created");
        expect(
            flightText({
                id: "a",
                kind: "person",
                action: "delete",
                name: "Ada",
            }),
        ).toBe("a person named Ada may have been deleted");
        expect(
            flightText({
                id: "h",
                kind: "holding",
                action: "delete",
                name: "Holding",
            }),
        ).toBe("the holding person may have been deleted");
        expect(flightText({ id: "h", kind: "holding", action: "create" })).toBe(
            "the holding person may have been created",
        );
        expect(flightText({ id: "a", kind: "anchor", action: "update" })).toBe(
            "the person's cover or fields may have been changed",
        );
        expect(flightText({ id: "n", kind: "person", action: "create" })).toBe(
            "a person may have been created",
        );
        expect(flightText({ id: "o", kind: "person", name: "Old" })).toBe(
            "a person named Old may have been created",
        );
        expect(flightText({ id: "f", kind: "face" })).toBeNull();
    });
});

describe("isUndoable", () => {
    it("accepts only a finished live merge with no undo yet", () => {
        expect(isUndoable(merge)).toBe(true);
        expect(isUndoable({ ...merge, undo_run_id: null })).toBe(true);
        expect(isUndoable({ ...merge, undo_run_id: 5 })).toBe(false);
        expect(isUndoable({ ...merge, mode: "dry_run" })).toBe(false);
        expect(isUndoable({ ...merge, mode: null })).toBe(false);
        expect(isUndoable({ ...merge, state: "running", outcome: null })).toBe(
            false,
        );
    });

    it("counts the people and loose faces the merge moved", () => {
        expect(undoScope(merge)).toEqual({
            people: 2,
            faces: 1,
            anchorName: false,
            anchorHidden: false,
        });
        expect(undoScope({ ...merge, merged: [] })).toEqual({
            people: 0,
            faces: 0,
            anchorName: false,
            anchorHidden: false,
        });
    });

    it("counts people and faces in flight or failed as unverified too, once each", () => {
        const run: MergeRun = {
            ...merge,
            merged: [{ id: "p1", kind: "person" }],
            in_flight: [
                { id: "p1", kind: "person" },
                { id: "f1", kind: "face" },
            ],
            failed: [
                {
                    id: "p2",
                    kind: "person",
                    error: "unverified: Immich is unreachable",
                },
                { id: "f2", kind: "face", error: "Immich answered HTTP 400" },
            ],
        };
        expect(undoScope(run)).toEqual({
            people: 2,
            faces: 1,
            anchorName: false,
            anchorHidden: false,
        });
    });

    it("counts a sent anchor name and hide, and nothing for an update that did not take effect", () => {
        const update = { name: "Alex", hide: true, status: "sent" as const };
        const only: MergeRun = { ...merge, merged: [], anchor_update: update };
        expect(undoScope(only)).toEqual({
            people: 0,
            faces: 0,
            anchorName: true,
            anchorHidden: true,
        });
        expect(
            undoScope({
                ...only,
                anchor_update: { ...update, sent: { hide: true } },
            }),
        ).toEqual({
            people: 0,
            faces: 0,
            anchorName: false,
            anchorHidden: true,
        });
        expect(
            undoScope({
                ...only,
                anchor_update: { ...update, status: "unverified", sent: null },
            }).anchorName,
        ).toBe(false);
        expect(
            undoScope({
                ...only,
                anchor_update: { ...update, status: "failed" },
            }).anchorHidden,
        ).toBe(false);
    });

    it("plans every failed person whatever its error, and a failed face only when unverified", () => {
        const run: MergeRun = {
            ...merge,
            merged: [],
            failed: [
                {
                    id: "p3",
                    kind: "person",
                    error: "verification failed: the person still exists",
                },
                {
                    id: "f3",
                    kind: "face",
                    error: "verification failed: the face is not on the anchor",
                },
            ],
        };
        expect(undoScope(run)).toEqual({
            people: 1,
            faces: 0,
            anchorName: false,
            anchorHidden: false,
        });
    });

    it("reads an error as unverified by its prefix", () => {
        expect(isUnverified("unverified: Immich is unreachable")).toBe(true);
        expect(
            isUnverified("verification failed: the face is not on the anchor"),
        ).toBe(false);
    });
});

describe("the confirmation text", () => {
    it("names the counts, and says nothing was recorded for an empty scope", () => {
        expect(
            scopeText({
                people: 2,
                faces: 1,
                anchorName: false,
                anchorHidden: false,
            }),
        ).toBe(
            "recreate up to 2 people and move their faces back and return up to 1 loose face to unassigned",
        );
        expect(
            scopeText({
                people: 1,
                faces: 0,
                anchorName: false,
                anchorHidden: false,
            }),
        ).toBe("recreate up to 1 person and move their faces back");
        expect(
            scopeText({
                people: 0,
                faces: 0,
                anchorName: true,
                anchorHidden: true,
            }),
        ).toBe("clear the name it gave the target and unhide the target");
        expect(
            scopeText({
                people: 0,
                faces: 3,
                anchorName: false,
                anchorHidden: false,
            }),
        ).toBe("return up to 3 loose faces to unassigned");
        expect(
            scopeText({
                people: 0,
                faces: 0,
                anchorName: false,
                anchorHidden: false,
            }),
        ).toBe("change nothing the merge recorded");
    });

    it("lists what an older journal could not record", () => {
        expect(limitsText(VERSION_ONE_LIMITS)).toBe(
            "birth date, favorite flag, color, feature face, the anchor's own birth date",
        );
        expect(limitsText(["unknown_code"])).toBe("unknown_code");
    });
});

describe("the report words", () => {
    it("states each skip reason in plain words, falling back to the merge's reasons", () => {
        expect(reasonText("moved_since")).toContain("moved to another person");
        expect(reasonText("unverifiable")).toContain("Could not be placed");
        expect(reasonText("run_ended")).toContain(
            "run ended before any of its faces moved back",
        );
        expect(reasonText("not_merged")).toContain("never merged");
        expect(reasonText("nothing_to_restore")).toBe(
            "None of its faces are still on the anchor",
        );
        expect(
            skippedText({
                id: "p1",
                kind: "person",
                reason: "nothing_to_restore",
            }),
        ).toBe(
            "None of its faces are still on the anchor. It was not recreated.",
        );
        expect(
            skippedText({ id: "f1", kind: "face", reason: "moved_since" }),
        ).toBe(reasonText("moved_since"));
        expect(reasonText("gone")).toBe("No longer exists");
        expect(reasonText("stopped")).toBe("Not reached, the run was stopped");
        expect(reasonText("other")).toBe("other");
    });

    it("states the anchor and feature face outcomes", () => {
        expect(anchorStatusText("restored")).toBe("restored");
        expect(anchorStatusText("changed_since")).toContain("changed since");
        expect(anchorStatusText("custom")).toBe("custom");
        expect(anchorStatusText(undefined)).toBe("unknown");
        expect(featureStatusText("restored")).toBe("feature face restored");
        expect(featureStatusText("custom")).toBe("custom");
    });

    it("heads a report by its outcome and tones it", () => {
        expect(undoHeadline(undo)).toBe("Undo completed");
        expect(undoHeadline({ ...undo, outcome: "partial" })).toBe(
            "Undo finished, some people or faces were left as they are",
        );
        expect(undoHeadline({ ...undo, outcome: null })).toBe("Undo failed");
        expect(
            undoHeadline({ ...undo, outcome: "simulated", mode: "dry_run" }),
        ).toBe("Simulated undo completed");
        expect(undoHeadline({ ...undo, outcome: "stopped" })).toBe(
            "Undo was stopped before it finished",
        );
        expect(undoTone(undo)).toBe("good");
        expect(undoTone({ ...undo, outcome: "simulated" })).toBe("good");
        expect(undoTone({ ...undo, outcome: "failed" })).toBe("attention");
    });

    it("counts progress by faces, and a finished undo of nothing is whole", () => {
        expect(
            undoProgressText({
                ...undo,
                state: "running",
                outcome: null,
                done: {
                    people_restored: 1,
                    faces_restored: 4,
                    loose_faces_released: 0,
                },
            }),
        ).toBe("Undoing: 1 of 2 people, 4 of 10 faces, 0 of 3 loose faces");
        expect(
            undoProgressText({
                ...undo,
                mode: "dry_run",
                totals: { people: 1, faces: 1, loose_faces: 0 },
            }),
        ).toBe("Simulating undo: 2 of 1 person, 10 of 1 face");
        expect(
            undoFraction({
                ...undo,
                done: {
                    people_restored: 1,
                    faces_restored: 4,
                    loose_faces_released: 1,
                },
            }),
        ).toBeCloseTo(5 / 13);
        const failed = [
            { id: "p1", kind: "person", error: "Immich answered HTTP 500" },
            {
                id: "anchor",
                kind: "anchor",
                error: "verification failed: the name was not cleared",
            },
            { id: "f1", kind: "face", error: "Immich answered HTTP 400" },
        ];
        expect(
            undoFraction({
                ...undo,
                failed,
                done: {
                    people_restored: 1,
                    faces_restored: 4,
                    loose_faces_released: 1,
                },
            }),
        ).toBeCloseTo(6 / 13);
        expect(
            undoFraction({
                ...undo,
                totals: { people: 0, faces: 0, loose_faces: 0 },
            }),
        ).toBe(1);
        expect(
            undoFraction({
                ...undo,
                state: "running",
                totals: { people: 0, faces: 0, loose_faces: 0 },
            }),
        ).toBe(0);
        expect(
            undoFraction({
                ...undo,
                done: {
                    people_restored: 2,
                    faces_restored: 99,
                    loose_faces_released: 3,
                },
            }),
        ).toBe(1);
        expect(undoCounts(undo)).toBe("2 of 2 people, 3 of 3 loose faces");
        expect(
            undoCounts({
                ...undo,
                totals: { people: 1, faces: 1, loose_faces: 0 },
            }),
        ).toBe("2 of 1 person");
    });
});
