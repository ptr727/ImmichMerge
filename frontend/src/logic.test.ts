import { describe, expect, it } from "vitest";
import {
  bandIndex,
  applyRange,
  bandLabel,
  boxRect,
  buildRows,
  columnsFor,
  filterCandidates,
  firstMatching,
  nearestVisible,
  fitRect,
  histogram,
  immichMarker,
  isCurrentResponse,
  labelWidth,
  placeLabels,
  stretchedSize,
  moveFocus,
  rangeIds,
  selectionCounts,
  sliderBounds,
  sortCandidates,
  sortLabel,
  matchingCount,
  cardRows,
  toggled,
  uprightFaces,
  verifyPhoto,
  withIds,
  withoutIds,
  faceView,
  type Filters,
  type Rect,
} from "./logic";
import type { AssetFaces, Candidate, FaceSetting, FaceSettingsDocument } from "./types";
import { placement } from "./zoom";

function candidate(id: string, distance: number, extra: Partial<Candidate> = {}): Candidate {
  return {
    kind: "person",
    id,
    person_id: id,
    name: null,
    is_hidden: false,
    face_count: 1,
    best_distance: distance,
    best_face: { id: `f-${id}`, asset_id: `a-${id}`, box: [0, 0, 10, 10] },
    anchor_face_id: "anchor-face",
    in_cap_count: 1,
    photo_date: "2020-01-01T00:00:00",
    co_occurrence: 0,
    in_cap_distances: [distance],
    known_companions: 0,
    also_close_to: null,
    ...extra,
  };
}

const open: Filters = { kind: "both", unnamedOnly: false, closeOnly: false, includeHidden: true, minFaces: 1, maxDistance: 1 };

describe("banding", () => {
  it("puts an exact band edge in the upper band and labels the band", () => {
    expect(bandIndex(0.3)).toBe(6);
    expect(bandIndex(0.35)).toBe(7);
    expect(bandIndex(0.349)).toBe(6);
    expect(bandLabel(6)).toBe("0.30 to 0.35");
  });

  it("emits a header per band followed by card rows of the column count", () => {
    const visible = [0.31, 0.32, 0.33, 0.36].map((d, i) => candidate(`c${i}`, d));
    const rows = buildRows(visible, "distance", 2);
    expect(rows).toEqual([
      { type: "band", band: 6, count: 3, first: 0, last: 2 },
      { type: "cards", first: 0, last: 1 },
      { type: "cards", first: 2, last: 2 },
      { type: "band", band: 7, count: 1, first: 3, last: 3 },
      { type: "cards", first: 3, last: 3 },
    ]);
  });

  it("uses one header-less list for a non-distance sort", () => {
    const visible = [0.31, 0.41, 0.51].map((d, i) => candidate(`c${i}`, d));
    expect(buildRows(visible, "faces", 2)).toEqual([
      { type: "cards", first: 0, last: 1 },
      { type: "cards", first: 2, last: 2 },
    ]);
    expect(buildRows([], "distance", 3)).toEqual([]);
  });

  it("derives the column count from the width and keeps at least one", () => {
    expect(columnsFor(1000, 100, 8)).toBe(9);
    expect(columnsFor(50, 100, 8)).toBe(1);
  });
});

describe("filtering and sorting", () => {
  const list = [
    candidate("a", 0.2),
    candidate("b", 0.3, { name: "Named" }),
    candidate("c", 0.35, { is_hidden: true, face_count: 5 }),
    candidate("d", 0.5, { kind: "face", person_id: null }),
  ];

  it("applies the distance, kind, name, hidden, and face-count filters", () => {
    expect(filterCandidates(list, { ...open, maxDistance: 0.3 }).map((c) => c.id)).toEqual(["a", "b"]);
    expect(filterCandidates(list, { ...open, kind: "face" }).map((c) => c.id)).toEqual(["d"]);
    expect(filterCandidates(list, { ...open, unnamedOnly: true }).map((c) => c.id)).toEqual(["a", "c", "d"]);
    expect(filterCandidates(list, { ...open, includeHidden: false }).map((c) => c.id)).toEqual(["a", "b", "d"]);
    expect(filterCandidates(list, { ...open, minFaces: 2 }).map((c) => c.id)).toEqual(["c"]);
  });

  it("keeps only the candidates also close to another person, with every other filter still applied", () => {
    const other = { person_id: "s", name: "Sam", is_hidden: false, distance: 0.3, face_id: "s-face" };
    const warned = [candidate("w", 0.3, { also_close_to: other }), candidate("h", 0.3, { also_close_to: other, is_hidden: true }), candidate("p", 0.3)];
    expect(filterCandidates(warned, { ...open, closeOnly: true }).map((c) => c.id)).toEqual(["w", "h"]);
    expect(filterCandidates(warned, { ...open, closeOnly: true, includeHidden: false }).map((c) => c.id)).toEqual(["w"]);
    expect(filterCandidates(warned, { ...open, closeOnly: true, maxDistance: 0.2 })).toEqual([]);
  });

  it("keeps a candidate exactly at the slider value", () => {
    expect(filterCandidates([candidate("x", 0.3)], { ...open, maxDistance: 0.3 })).toHaveLength(1);
  });

  it("sorts by distance, face count, and date without mutating the input", () => {
    const before = list.map((c) => c.id);
    expect(sortCandidates(list, "faces")[0].id).toBe("c");
    const dated = [
      candidate("o", 0.2, { photo_date: "2010-01-01T00:00:00" }),
      candidate("n", 0.4, { photo_date: "2022-01-01T00:00:00" }),
    ];
    expect(sortCandidates(dated, "date").map((c) => c.id)).toEqual(["n", "o"]);
    expect(sortCandidates([...list].reverse(), "distance").map((c) => c.id)).toEqual(before);
    expect(list.map((c) => c.id)).toEqual(before);
  });
});

describe("focus movement", () => {
  const visible = [0.31, 0.32, 0.33, 0.36, 0.37].map((d, i) => candidate(`c${i}`, d));
  const rows = buildRows(visible, "distance", 2);

  it("moves along a row and across rows keeping the column", () => {
    expect(moveFocus(rows, 5, 0, "ArrowRight")).toBe(1);
    expect(moveFocus(rows, 5, 0, "ArrowDown")).toBe(2);
    expect(moveFocus(rows, 5, 1, "ArrowDown")).toBe(2);
    expect(moveFocus(rows, 5, 2, "ArrowUp")).toBe(0);
  });

  it("steps over a band header and clamps at the edges", () => {
    expect(moveFocus(rows, 5, 2, "ArrowDown")).toBe(3);
    expect(moveFocus(rows, 5, 4, "ArrowUp")).toBe(2);
    expect(moveFocus(rows, 5, 0, "ArrowLeft")).toBe(0);
    expect(moveFocus(rows, 5, 4, "ArrowRight")).toBe(4);
    expect(moveFocus(rows, 5, 4, "ArrowDown")).toBe(4);
    expect(moveFocus(rows, 5, -1, "ArrowRight")).toBe(0);
    expect(moveFocus([], 0, -1, "ArrowRight")).toBe(-1);
  });
});

describe("selection", () => {
  const visible = ["a", "b", "c", "d"].map((id, i) => candidate(id, 0.3 + i / 100));

  it("selects a range in either direction and skips dismissed cards", () => {
    expect(rangeIds(visible, 0, 2, new Set())).toEqual(["a", "b", "c"]);
    expect(rangeIds(visible, 3, 1, new Set(["c"]))).toEqual(["b", "d"]);
    expect(rangeIds(visible, -4, 99, new Set())).toHaveLength(4);
  });

  it("toggles and edits without mutating the source set", () => {
    const base = new Set(["a"]);
    expect([...toggled(base, "b")]).toEqual(["a", "b"]);
    expect([...toggled(base, "a")]).toEqual([]);
    expect([...withIds(base, ["b", "c"])]).toEqual(["a", "b", "c"]);
    expect([...withoutIds(new Set(["a", "b"]), ["a"])]).toEqual(["b"]);
    expect([...base]).toEqual(["a"]);
  });

  it("counts selected cards that the slider hides apart from the visible ones", () => {
    const counts = selectionCounts(new Set(["a", "d", "gone"]), visible.slice(0, 2));
    expect(counts.visible.map((c) => c.id)).toEqual(["a"]);
    expect(counts.outOfView).toBe(2);
  });
});

describe("slider and histogram", () => {
  it("floors the smallest distance to a band and defaults to 0.40 or the cap", () => {
    const list = [candidate("a", 0.237), candidate("b", 0.5)];
    expect(sliderBounds(list, 0.6, null)).toEqual({ min: 0.2, max: 0.6, initial: 0.4 });
    expect(sliderBounds(list, 0.35, null).initial).toBe(0.35);
  });

  it("keeps a nonempty track when the smallest distance reaches the cap", () => {
    expect(sliderBounds([candidate("a", 0.3)], 0.3, null)).toEqual({ min: 0.25, max: 0.3, initial: 0.3 });
    expect(sliderBounds([], 0.6, null).min).toBe(0);
  });

  it("counts best distances in 0.01 bins", () => {
    const bins = histogram([candidate("a", 0.2), candidate("b", 0.205), candidate("c", 0.211)], 0.2, 0.25);
    expect(bins).toHaveLength(5);
    expect(bins.slice(0, 2)).toEqual([2, 1]);
  });
});

describe("stale responses", () => {
  it("accepts only a response for the current anchor", () => {
    expect(isCurrentResponse("a", "a")).toBe(true);
    expect(isCurrentResponse("a", "b")).toBe(false);
    expect(isCurrentResponse("a", null)).toBe(false);
  });
});

describe("photo geometry", () => {
  it("fits a landscape image into a frame and letterboxes it", () => {
    expect(fitRect(400, 400, 4000, 2000)).toEqual({ x: 0, y: 100, w: 400, h: 200 });
    expect(fitRect(0, 400, 4000, 2000)).toEqual({ x: 0, y: 0, w: 0, h: 0 });
  });

  it("scales a box by the rendered size over the image size", () => {
    const shown = fitRect(400, 400, 4000, 2000);
    expect(boxRect([1000, 500, 2000, 1500], 4000, 2000, shown)).toEqual({ x: 100, y: 150, w: 100, h: 100 });
  });

  const view = { view_box: null, view_width: 300, view_height: 400 };
  const stored = { person_id: null, name: null, is_hidden: false, box_edited: false, image_width: 400, image_height: 300 };

  it("puts every face on the preview the server placed it on, and skips a face the edits cut away", () => {
    const asset: AssetFaces = {
      asset_id: "asset",
      photo_date: "2020-01-01T00:00:00",
      edited: true,
      edits_key: "k",
      faces: [
        { ...stored, ...view, id: "before", box: [40, 30, 120, 90], view_box: [210, 40, 270, 120] },
        { ...stored, ...view, id: "after", box: [210, 40, 270, 120], box_edited: true, image_width: 300, image_height: 400, view_box: [210, 40, 270, 120] },
        { ...stored, ...view, id: "cut", box: [0, 0, 10, 10] },
      ],
    };
    expect(uprightFaces(asset).map(({ id, box, image_width, image_height }) => ({ id, box, image_width, image_height }))).toEqual([
      { id: "before", box: [210, 40, 270, 120], image_width: 300, image_height: 400 },
      { id: "after", box: [210, 40, 270, 120], image_width: 300, image_height: 400 },
    ]);
  });

  it("waits for the asset's faces before naming a photo, and falls back to the unedited preview when they fail", () => {
    const asset: AssetFaces = { asset_id: "a", photo_date: "2020-01-01T00:00:00", edited: true, edits_key: "ab 12", faces: [] };
    expect(verifyPhoto("a", asset, false)).toEqual({ src: "/img/asset/a?size=preview&edited=true&e=ab%2012", faces: [] });
    expect(verifyPhoto("a", { ...asset, edited: false, edits_key: "" }, false).src).toBe("/img/asset/a?size=preview");
    expect(verifyPhoto("a", null, false)).toEqual({ src: null, faces: null });
    expect(verifyPhoto("a", null, true)).toEqual({ src: "/img/asset/a?size=preview", faces: null });
  });

  it("gives a crop or mirror change a new preview URL through the edits key", () => {
    const first = verifyPhoto("a", { asset_id: "a", photo_date: "", edited: true, edits_key: "one", faces: [] }, false).src;
    const second = verifyPhoto("a", { asset_id: "a", photo_date: "", edited: true, edits_key: "two", faces: [] }, false).src;
    expect(first).not.toBe(second);
  });

  const zoomTransform = (view: { width: number; height: number }, shown: Rect, face: Rect) => {
    const zoomed = faceView(view, shown, face);
    const drawn = placement(zoomed, view, { width: shown.w, height: shown.h });
    return { scale: zoomed.scale, x: drawn.left - shown.x, y: drawn.top - shown.y };
  };

  it("centres the zoomed face in the viewport when the photo has room", () => {
    const shown = { x: 0, y: 0, w: 2000, h: 1600 };
    const face = { x: 900, y: 700, w: 200, h: 200 };
    const view = { width: 1000, height: 800 };
    const { scale, x, y } = zoomTransform(view, shown, face);
    expect(scale).toBeCloseTo(1.6);
    expect(x + 1000 * scale).toBeCloseTo(500);
    expect(y + 800 * scale).toBeCloseTo(400);
  });

  it("keeps the zoomed photo covering the viewport at an edge and centres a small one", () => {
    const shown = { x: 0, y: 100, w: 400, h: 200 };
    const view = { width: 1000, height: 800 };
    const edge = zoomTransform(view, shown, { x: 0, y: 100, w: 100, h: 100 });
    expect(edge.x).toBeCloseTo(0);
    expect(zoomTransform(view, shown, { x: 0, y: 100, w: 400, h: 200 })).toEqual({ scale: 1, x: 300, y: 200 });
  });
});

describe("range selection", () => {
  const visible = ["a", "b", "c", "d", "e"].map((id, i) => candidate(id, 0.3 + i / 100));

  it("grows and shrinks with the focus because it is recomputed from the base", () => {
    const base = new Set(["e"]);
    expect([...applyRange(base, visible, 1, 3, new Set())].sort()).toEqual(["b", "c", "d", "e"]);
    expect([...applyRange(base, visible, 1, 2, new Set())].sort()).toEqual(["b", "c", "e"]);
    expect([...applyRange(base, visible, 1, 1, new Set())].sort()).toEqual(["b", "e"]);
  });
});

describe("hidden focus", () => {
  const sorted = ["a", "b", "c", "d", "e"].map((id, i) => candidate(id, 0.3 + i / 100));

  it("moves to the visible card nearest the hidden one", () => {
    expect(nearestVisible(sorted, [sorted[0], sorted[1]], "e")).toBe(1);
    expect(nearestVisible(sorted, [sorted[0], sorted[4]], "b")).toBe(0);
    expect(nearestVisible(sorted, [], "b")).toBe(-1);
  });

  it("passes over a card the old order does not list, unless it lists none of them", () => {
    const order = [{ id: "a" }, { id: "b" }, { id: "c" }];
    expect(nearestVisible(order, [{ id: "c" }, { id: "n" }], "a")).toBe(0);
    expect(nearestVisible(order, [{ id: "n" }, { id: "c" }], "a")).toBe(1);
    expect(nearestVisible(order, [{ id: "n" }, { id: "m" }], "b")).toBe(0);
  });

  it("finds the default inspector card without looking at the slider", () => {
    expect(firstMatching(sorted, open)?.id).toBe("a");
    expect(firstMatching(sorted, { ...open, minFaces: 9 })).toBeNull();
  });
});

describe("stretchedSize", () => {
  it("fills the width exactly when it divides evenly", () => {
    expect(stretchedSize(8 * 108 + 7 * 8, 108, 8, 8)).toBe(108);
    expect(stretchedSize(3 * 120 + 2 * 8, 108, 8, 3)).toBe(120);
  });

  it("never lets columns and gaps exceed the width just below the next column", () => {
    const width = 9 * 108 + 8 * 8 - 1;
    const columns = columnsFor(width, 108, 8);
    expect(columns).toBe(8);
    const size = stretchedSize(width, 108, 8, columns);
    expect(size).toBeGreaterThan(108);
    expect(size * columns + 8 * (columns - 1)).toBeLessThanOrEqual(width);
    expect((size + 1) * columns + 8 * (columns - 1)).toBeGreaterThan(width);
  });

  it("stretches a single column across the width", () => {
    expect(stretchedSize(150, 108, 8, 1)).toBe(150);
    expect(stretchedSize(90, 108, 8, 1)).toBe(108);
  });

  it("keeps the density size when the width is unmeasured", () => {
    expect(stretchedSize(0, 108, 8, 8)).toBe(108);
    expect(stretchedSize(-24, 108, 8, 8)).toBe(108);
    expect(stretchedSize(Number.NaN, 108, 8, 8)).toBe(108);
  });
});

describe("sliderBounds marker", () => {
  it("extends the track down to the marker when the smallest distance is above it", () => {
    expect(sliderBounds([candidate("a", 0.42)], 0.6, 0.3).min).toBe(0.3);
  });

  it("keeps the band floor when the smallest distance is below the marker", () => {
    expect(sliderBounds([candidate("a", 0.12)], 0.6, 0.3).min).toBe(0.1);
  });

  it("keeps the band floor when the cap is at or below the marker", () => {
    expect(sliderBounds([candidate("a", 0.22)], 0.3, 0.3).min).toBe(0.2);
    expect(sliderBounds([candidate("a", 0.26)], 0.28, 0.3).min).toBe(0.25);
  });

  it("floors a marker between steps so the rounded track still reaches it", () => {
    expect(sliderBounds([candidate("a", 0.52)], 0.6, 0.425).min).toBe(0.42);
  });

  it("leaves the track alone while the marker is unknown", () => {
    expect(sliderBounds([candidate("a", 0.52)], 0.6, null).min).toBe(0.5);
  });
});

describe("immichMarker", () => {
  const setting = (key: string, value: unknown, readable = true): FaceSetting => ({
    key,
    scope: "admin",
    kind: "float",
    minimum: 0.1,
    maximum: 2,
    title: "",
    meaning: "",
    effect: "",
    follow_up: "",
    destructive_follow_up: false,
    readable,
    value,
    default: 0.5,
    source: "database",
    writable: false,
    write_block: null,
  });
  const document = (settings: FaceSetting[]): FaceSettingsDocument => ({
    settings,
    queues: null,
    recognition_running: false,
    links: null,
    errors: [],
  });
  const key = "machineLearning.facialRecognition.maxDistance";

  it("labels the library's configured maxDistance as the Immich setting", () => {
    expect(immichMarker(document([setting("machineLearning.facialRecognition.minFaces", 3), setting(key, 0.35)]))).toEqual({
      distance: 0.35,
      label: "Immich setting 0.35",
    });
  });

  it("falls back to Immich's 0.5 default when the setting cannot be read", () => {
    const fallback = { distance: 0.5, label: "Immich default 0.50" };
    expect(immichMarker(null)).toEqual(fallback);
    expect(immichMarker(document([]))).toEqual(fallback);
    expect(immichMarker(document([setting(key, null, false)]))).toEqual(fallback);
    expect(immichMarker(document([setting(key, "0.35")]))).toEqual(fallback);
  });
});

describe("placeLabels", () => {
  const frame = { width: 400, height: 300 };
  const box = (id: string, x: number, y: number, w: number, h: number, width = 60) => ({ id, rect: { x, y, w, h }, width });
  const area = (spot: { x: number; y: number }, width: number) => ({ x: spot.x, y: spot.y, w: width, h: 16 });
  const clash = (a: ReturnType<typeof area>, b: ReturnType<typeof area>) =>
    a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;

  it("gives two overlapping boxes labels that do not overlap", () => {
    const boxes = [box("a", 100, 100, 80, 80), box("b", 110, 108, 80, 80)];
    const spots = placeLabels(boxes, ["a", "b"], frame);
    const a = spots.get("a");
    const b = spots.get("b");
    if (a === undefined || a === "hidden" || b === undefined || b === "hidden") throw new Error("both labels should be shown");
    expect(clash(area(a, 60), area(b, 60))).toBe(false);
  });

  it("flips a label below a box at the frame's top edge", () => {
    const spots = placeLabels([box("a", 50, 0, 80, 80)], ["a"], frame);
    expect(spots.get("a")).toEqual({ x: 50, y: 80 });
  });

  it("keeps the first spot for the first label in the order", () => {
    const boxes = [box("a", 100, 100, 80, 80), box("t", 100, 100, 80, 80)];
    const spots = placeLabels(boxes, ["t", "a"], frame);
    expect(spots.get("t")).toEqual({ x: 100, y: 84 });
    expect(spots.get("a")).not.toEqual({ x: 100, y: 84 });
  });

  it("hides the lowest-priority label when no spot is free", () => {
    // Four identical boxes in a frame only as tall as the box leave the fifth spot, one label's worth, to the first label.
    const tight = { width: 80, height: 32 };
    const boxes = ["a", "b", "c", "d"].map((id) => box(id, 0, 8, 80, 16, 80));
    const spots = placeLabels(boxes, ["a", "b", "c", "d"], tight);
    expect(spots.get("a")).not.toBe("hidden");
    expect(spots.get("d")).toBe("hidden");
  });

  it("always shows the target label even when every spot is taken", () => {
    const boxes = [box("a", 0, 8, 80, 16, 80), box("t", 0, 8, 80, 16, 80)];
    const spots = placeLabels(boxes, ["t", "a"], { width: 80, height: 32 });
    expect(spots.get("t")).not.toBe("hidden");
  });

  it("never places a label outside the frame", () => {
    const boxes = [box("a", -20, -10, 50, 40), box("b", 380, 290, 60, 40), box("c", 350, 5, 60, 30, 160)];
    const spots = placeLabels(boxes, ["a", "b", "c"], frame);
    for (const [id, spot] of spots) {
      if (spot === "hidden") continue;
      const width = boxes.find((entry) => entry.id === id)?.width ?? 0;
      expect(spot.x).toBeGreaterThanOrEqual(0);
      expect(spot.y).toBeGreaterThanOrEqual(0);
      expect(spot.x + width).toBeLessThanOrEqual(frame.width);
      expect(spot.y + 16).toBeLessThanOrEqual(frame.height);
    }
  });

  it("estimates a label width from its text, capped at 160", () => {
    expect(labelWidth("Ann")).toBeLessThan(labelWidth("Anchor: Annabelle"));
    expect(labelWidth("x".repeat(100))).toBe(160);
  });
});

describe("matching faces", () => {
  const many = candidate("m", 0.2, { in_cap_distances: [0.2, 0.25, 0.31, 0.4, 0.55], face_count: 9, in_cap_count: 5 });

  it("counts the in-cap distances at or below the slider, edge included", () => {
    expect(matchingCount(many, 0.1)).toBe(0);
    expect(matchingCount(many, 0.2)).toBe(1);
    expect(matchingCount(many, 0.3)).toBe(2);
    expect(matchingCount(many, 0.31)).toBe(3);
    expect(matchingCount(many, 0.6)).toBe(5);
    expect(matchingCount(candidate("e", 0.2, { in_cap_distances: [] }), 1)).toBe(0);
  });

  it("orders by that count descending, ties by best distance, then id, and follows the slider", () => {
    const list = [
      many,
      candidate("a", 0.22, { in_cap_distances: [0.22, 0.23, 0.24] }),
      candidate("b", 0.21, { in_cap_distances: [0.21, 0.5, 0.52] }),
      candidate("c", 0.1),
      candidate("d", 0.1),
    ];
    const ids = (limit: number) => sortCandidates(list, "matching", limit).map((c) => c.id);
    expect(ids(0.6)).toEqual(["m", "b", "a", "c", "d"]);
    // At 0.3 the candidate with three tight faces overtakes the one with five spread out.
    expect(ids(0.3)).toEqual(["a", "m", "c", "d", "b"]);
  });

  it("re-sorts a large list by matching count, ties by best distance", () => {
    const big = Array.from({ length: 20_000 }, (_, i) =>
      candidate(`p${i}`, 0.2 + (i % 97) / 500, { in_cap_distances: [0.2, 0.3, 0.4, 0.5].slice(0, 1 + (i % 4)) }),
    );
    for (let step = 0; step < 3; step += 1) {
      const limit = 0.25 + step * 0.03;
      const sorted = sortCandidates(big, "matching", limit);
      expect(sorted).toHaveLength(big.length);
      const counts = sorted.map((c) => matchingCount(c, limit));
      for (let i = 1; i < counts.length; i += 1) {
        expect(counts[i]).toBeLessThanOrEqual(counts[i - 1]);
        if (counts[i] === counts[i - 1]) expect(sorted[i].best_distance).toBeGreaterThanOrEqual(sorted[i - 1].best_distance);
      }
    }
  });
});

describe("known people in photo", () => {
  it("orders by known companions descending with ties by best distance", () => {
    const list = [
      candidate("a", 0.3, { known_companions: 1 }),
      candidate("b", 0.4, { known_companions: 3 }),
      candidate("c", 0.2, { known_companions: 1 }),
      candidate("d", 0.5, { known_companions: 0 }),
    ];
    expect(sortCandidates(list, "companions").map((c) => c.id)).toEqual(["b", "c", "a", "d"]);
  });
});

describe("the footer value", () => {
  it("shows what the active sort orders by and nothing for distance", () => {
    const one = candidate("x", 0.2, { in_cap_distances: [0.2, 0.3, 0.5], known_companions: 4, face_count: 6 });
    expect(sortLabel(one, "distance", 0.4)).toBeNull();
    expect(sortLabel(one, "matching", 0.4)).toBe("2 matching");
    expect(sortLabel(one, "matching", 0.6)).toBe("3 matching");
    expect(sortLabel(one, "companions", 0.4)).toBe("4 known");
    expect(sortLabel(one, "faces", 0.4)).toBe("6 faces");
    expect(sortLabel(one, "date", 0.4)).toBe("2020-01-01");
  });
});

describe("card rows", () => {
  it("fills rows of the column count with a short last row", () => {
    expect(cardRows(5, 2)).toEqual([
      { type: "cards", first: 0, last: 1 },
      { type: "cards", first: 2, last: 3 },
      { type: "cards", first: 4, last: 4 },
    ]);
    expect(cardRows(0, 3)).toEqual([]);
  });

  it("moves focus over them like the candidate grid", () => {
    const rows = cardRows(5, 2);
    expect(moveFocus(rows, 5, 1, "ArrowDown")).toBe(3);
    expect(moveFocus(rows, 5, 3, "ArrowDown")).toBe(4);
    expect(moveFocus(rows, 5, 4, "ArrowDown")).toBe(4);
    expect(moveFocus(rows, 5, 2, "ArrowUp")).toBe(0);
  });
});
