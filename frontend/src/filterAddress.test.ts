import { describe, expect, it } from "vitest";
import { filtersFromHash, filtersHash } from "./filterAddress";
import { DEFAULT_SUSPECT_QUERY } from "./SuspectCard";
import type { SuspectQuery } from "./types";

const plain = DEFAULT_SUSPECT_QUERY;

describe("the filters' address", () => {
  it.each<[string, Partial<SuspectQuery>]>([
    ["#/orientation", {}],
    ["#/orientation?source=rotation", { source: "rotation" }],
    ["#/orientation?status=dismissed", { status: "dismissed" }],
    ["#/orientation?status=partner+fixed", { status: "partner fixed" }],
    ["#/orientation?status=all&faces=none", { status: null, faces: "none" }],
    ["#/orientation?source=clip&faces=at-most-one", { source: "clip", faces: "at-most-one" }],
  ])("writes %s and reads it back", (hash, patch) => {
    const query = { ...plain, ...patch };
    expect(filtersHash(query)).toBe(hash);
    expect(filtersFromHash(hash)).toEqual(hash === "#/orientation" ? null : query);
  });

  it("gives a filter with an unknown value its default, and ignores an unknown name", () => {
    expect(filtersFromHash("#/orientation?source=nothing&status=gone&faces=two&colour=red")).toEqual(plain);
    expect(filtersFromHash("#/orientation?find&colour=red")).toBeNull();
    expect(filtersFromHash("#/orientation?colour=red&source=clip")).toEqual({ ...plain, source: "clip" });
  });

  it("ignores the removed compared filter, and reads no other page's address", () => {
    expect(filtersFromHash("#/orientation?compared=true")).toBeNull();
    expect(filtersFromHash("#/orientation?compared=true&status=dismissed")).toEqual({ ...plain, status: "dismissed" });
    expect(filtersFromHash("#/workbench?source=clip")).toBeNull();
  });
});
