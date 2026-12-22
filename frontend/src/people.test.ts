import { describe, expect, it } from "vitest";
import { DEFAULT_PEOPLE_QUERY, PEOPLE_PAGE, missingPages, modeFrom, pagesForRange, peopleUrl, personAt, presetChips, queryKey, workbenchHash } from "./people";
import type { Person } from "./types";

const person = (id: string): Person => ({ id, name: id, is_hidden: false, face_count: 1, thumbnail_face_id: `f-${id}` });

describe("people paging", () => {
  it("asks for the page that holds an item range, widened by the look-ahead and clamped to the total", () => {
    expect(pagesForRange(0, 20, 1000, 0)).toEqual([0]);
    expect(pagesForRange(90, 110, 1000, 0)).toEqual([0, 1]);
    expect(pagesForRange(150, 160, 1000, 60)).toEqual([0, 1, 2]);
    expect(pagesForRange(950, 999, 1000, 500)).toEqual([4, 5, 6, 7, 8, 9]);
    expect(pagesForRange(0, 5, 0, 10)).toEqual([]);
    expect(pagesForRange(5, 1, 100, 0)).toEqual([]);
  });

  it("skips pages that are loaded or on their way", () => {
    const loaded = new Map([[0, []]]);
    expect(missingPages([0, 1, 2], loaded, new Set([2]))).toEqual([1]);
    expect(missingPages([], loaded, new Set())).toEqual([]);
  });

  it("finds an item in its page and answers null for one not loaded yet", () => {
    const pages = new Map<number, Person[]>([
      [0, Array.from({ length: PEOPLE_PAGE }, (_, i) => person(`a${i}`))],
      [2, [person("c0"), person("c1")]],
    ]);
    expect(personAt(pages, 0)?.id).toBe("a0");
    expect(personAt(pages, PEOPLE_PAGE - 1)?.id).toBe(`a${PEOPLE_PAGE - 1}`);
    expect(personAt(pages, PEOPLE_PAGE)).toBeNull();
    expect(personAt(pages, 2 * PEOPLE_PAGE + 1)?.id).toBe("c1");
    expect(personAt(pages, 2 * PEOPLE_PAGE + 2)).toBeNull();
  });

  it("states every filter in the url and keys a listing by all of them", () => {
    const query = { q: "ann b", named: "named" as const, hidden: false, minFaces: 3, sort: "name" as const };
    const url = new URL(peopleUrl(query, 200, 100), "http://x");
    expect(url.pathname).toBe("/api/people");
    expect(Object.fromEntries(url.searchParams)).toEqual({ q: "ann b", limit: "100", offset: "200", named: "named", hidden: "false", min_faces: "3", sort: "name" });
    const keys = new Set([
      queryKey(DEFAULT_PEOPLE_QUERY),
      queryKey({ ...DEFAULT_PEOPLE_QUERY, q: "x" }),
      queryKey({ ...DEFAULT_PEOPLE_QUERY, named: "unnamed" }),
      queryKey({ ...DEFAULT_PEOPLE_QUERY, hidden: false }),
      queryKey({ ...DEFAULT_PEOPLE_QUERY, minFaces: 2 }),
      queryKey({ ...DEFAULT_PEOPLE_QUERY, sort: "name" }),
    ]);
    expect(keys.size).toBe(6);
    expect(queryKey({ ...DEFAULT_PEOPLE_QUERY })).toBe(queryKey(DEFAULT_PEOPLE_QUERY));
  });
});

describe("the preset in the url", () => {
  it("writes the anchor beside the mode and reads the mode back, defaulting to unknown", () => {
    expect(workbenchHash("p 1", "add")).toBe("#/workbench?anchor=p%201&mode=add");
    expect(workbenchHash("p1")).toBe("#/workbench?anchor=p1&mode=unknown");
    expect(workbenchHash(null, "add")).toBe("#/workbench");
    expect(modeFrom("add")).toBe("add");
    expect(modeFrom("unknown")).toBe("unknown");
    expect(modeFrom(null)).toBe("unknown");
    expect(modeFrom("other")).toBe("unknown");
  });

  it("turns Unnamed only on for tagging unknown faces and off for adding faces", () => {
    expect(presetChips("unknown")).toEqual({ unnamedOnly: true });
    expect(presetChips("add")).toEqual({ unnamedOnly: false });
  });
});
