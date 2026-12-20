import { assetUrl } from "./api";
import type { AssetFace, AssetFaces, Candidate, FaceSettingsDocument } from "./types";

export const BAND_WIDTH = 0.05;
export const IMMICH_DEFAULT_DISTANCE = 0.5;
export const MAX_DISTANCE_KEY = "machineLearning.facialRecognition.maxDistance";
export const DEFAULT_SLIDER = 0.4;

export type KindFilter = "both" | "person" | "face";
export type SortKey = "distance" | "matching" | "companions" | "faces" | "date";

export interface Filters {
  kind: KindFilter;
  unnamedOnly: boolean;
  includeHidden: boolean;
  minFaces: number;
  maxDistance: number;
  hide?: ReadonlySet<string>;
}

export type Row =
  | { type: "band"; band: number; count: number; first: number; last: number }
  | { type: "cards"; first: number; last: number };

// The epsilon keeps a distance of exactly 0.30 in the 0.30 band despite binary rounding.
export function bandIndex(distance: number): number {
  return Math.floor(distance / BAND_WIDTH + 1e-9);
}

export function bandLabel(band: number): string {
  const low = (band * BAND_WIDTH).toFixed(2);
  const high = ((band + 1) * BAND_WIDTH).toFixed(2);
  return `${low} to ${high}`;
}

export function isNamed(candidate: Candidate): boolean {
  return candidate.name !== null && candidate.name !== "";
}

export function filterCandidates(candidates: readonly Candidate[], filters: Filters): Candidate[] {
  return candidates.filter(
    (candidate) =>
      candidate.best_distance <= filters.maxDistance + 1e-9 &&
      !(filters.hide?.has(candidate.id) ?? false) &&
      (filters.kind === "both" || candidate.kind === filters.kind) &&
      (!filters.unnamedOnly || !isNamed(candidate)) &&
      (filters.includeHidden || !candidate.is_hidden) &&
      candidate.face_count >= filters.minFaces,
  );
}

// How many of a candidate's in-cap faces lie at or below the slider value.
// The distances ascend, so a binary search finds it.
export function matchingCount(candidate: Candidate, maxDistance: number): number {
  const distances = candidate.in_cap_distances;
  const limit = maxDistance + 1e-9;
  let low = 0;
  let high = distances.length;
  while (low < high) {
    const middle = (low + high) >> 1;
    if (distances[middle] <= limit) low = middle + 1;
    else high = middle;
  }
  return low;
}

// What a card's footer shows for the active sort: the value it orders by.
// Distance has its own badge, so it shows nothing.
export function sortLabel(candidate: Candidate, sort: SortKey, maxDistance: number): string | null {
  if (sort === "matching") return `${matchingCount(candidate, maxDistance)} matching`;
  if (sort === "companions") return `${candidate.known_companions} known`;
  if (sort === "faces") return `${candidate.face_count} ${candidate.face_count === 1 ? "face" : "faces"}`;
  if (sort === "date") return candidate.photo_date.slice(0, 10);
  return null;
}

// Ties break on best distance, then id, so the order is stable across renders.
// Only the matching sort reads maxDistance.
// It sorts by counts computed once per call, so a slider step stays cheap.
export function sortCandidates(candidates: readonly Candidate[], sort: SortKey, maxDistance = Number.POSITIVE_INFINITY): Candidate[] {
  const byDistance = (a: Candidate, b: Candidate) => a.best_distance - b.best_distance;
  const finish = (a: Candidate, b: Candidate) => a.id.localeCompare(b.id);
  if (sort === "matching") {
    const counts = new Map<Candidate, number>();
    for (const candidate of candidates) counts.set(candidate, matchingCount(candidate, maxDistance));
    return [...candidates].sort((a, b) => (counts.get(b) ?? 0) - (counts.get(a) ?? 0) || byDistance(a, b) || finish(a, b));
  }
  const compare: Record<Exclude<SortKey, "matching">, (a: Candidate, b: Candidate) => number> = {
    distance: byDistance,
    companions: (a, b) => b.known_companions - a.known_companions || byDistance(a, b),
    faces: (a, b) => b.face_count - a.face_count || byDistance(a, b),
    date: (a, b) => b.photo_date.localeCompare(a.photo_date) || byDistance(a, b),
  };
  const order = compare[sort];
  return [...candidates].sort((a, b) => order(a, b) || finish(a, b));
}

// Rows index into the visible list, which is already in grid order.
export function buildRows(visible: readonly Candidate[], sort: SortKey, columns: number): Row[] {
  const rows: Row[] = [];
  const perRow = Math.max(1, columns);
  const pushCards = (first: number, last: number) => {
    for (let start = first; start <= last; start += perRow) {
      rows.push({ type: "cards", first: start, last: Math.min(last, start + perRow - 1) });
    }
  };
  if (visible.length === 0) return rows;
  if (sort !== "distance") {
    pushCards(0, visible.length - 1);
    return rows;
  }
  let first = 0;
  while (first < visible.length) {
    const band = bandIndex(visible[first].best_distance);
    let last = first;
    while (last + 1 < visible.length && bandIndex(visible[last + 1].best_distance) === band) last += 1;
    rows.push({ type: "band", band, count: last - first + 1, first, last });
    pushCards(first, last);
    first = last + 1;
  }
  return rows;
}

// Rows of plain cards with no band headers, for a grid whose items are not candidates.
export function cardRows(count: number, columns: number): Row[] {
  const perRow = Math.max(1, columns);
  const rows: Row[] = [];
  for (let first = 0; first < count; first += perRow) rows.push({ type: "cards", first, last: Math.min(count - 1, first + perRow - 1) });
  return rows;
}

export function columnsFor(width: number, cardSize: number, gap: number): number {
  return Math.max(1, Math.floor((width + gap) / (cardSize + gap)));
}

// The card size that makes `columns` cards and their gaps fill the width exactly, never below the density's size.
export function stretchedSize(width: number, cardSize: number, gap: number, columns: number): number {
  if (!(width > 0) || columns < 1) return cardSize;
  return Math.max(cardSize, Math.floor((width - gap * (columns - 1)) / columns));
}

export type MoveKey = "ArrowLeft" | "ArrowRight" | "ArrowUp" | "ArrowDown";

// Up and down keep the column and step over band headers into the neighboring band, clamping at the ends.
export function moveFocus(rows: readonly Row[], count: number, index: number, key: MoveKey): number {
  if (count === 0) return -1;
  if (index < 0) return 0;
  if (key === "ArrowLeft") return Math.max(0, index - 1);
  if (key === "ArrowRight") return Math.min(count - 1, index + 1);
  const at = rows.findIndex((row) => row.type === "cards" && index >= row.first && index <= row.last);
  if (at < 0) return index;
  const here = rows[at];
  const column = index - here.first;
  const step = key === "ArrowDown" ? 1 : -1;
  for (let next = at + step; next >= 0 && next < rows.length; next += step) {
    const row = rows[next];
    if (row.type === "cards") return Math.min(row.first + column, row.last);
  }
  return index;
}

export function rowIndexOf(rows: readonly Row[], index: number): number {
  return rows.findIndex((row) => row.type === "cards" && index >= row.first && index <= row.last);
}

export function bandRange(rows: readonly Row[], index: number): { first: number; last: number } | null {
  for (const row of rows) {
    if (row.type === "band" && index >= row.first && index <= row.last) return row;
  }
  return null;
}

export function rangeIds(
  visible: readonly Candidate[],
  from: number,
  to: number,
  dismissed: ReadonlySet<string>,
): string[] {
  const low = Math.max(0, Math.min(from, to));
  const high = Math.min(visible.length - 1, Math.max(from, to));
  const ids: string[] = [];
  for (let i = low; i <= high; i += 1) {
    if (!dismissed.has(visible[i].id)) ids.push(visible[i].id);
  }
  return ids;
}

// A Shift range is the selection as it was before the range began, plus every card from its start to the focus.
// Recomputing from that base lets the range shrink when the focus moves back.
export function applyRange(
  base: ReadonlySet<string>,
  visible: readonly Candidate[],
  from: number,
  to: number,
  dismissed: ReadonlySet<string>,
): Set<string> {
  return withIds(base, rangeIds(visible, from, to, dismissed));
}

export function firstMatching(sorted: readonly Candidate[], filters: Filters): Candidate | null {
  return filterCandidates(sorted, filters)[0] ?? null;
}

// The visible card closest in sorted order to a candidate that the slider or a chip has hidden.
export function nearestVisible(sorted: readonly Candidate[], visible: readonly Candidate[], id: string): number {
  if (visible.length === 0) return -1;
  const position = new Map(sorted.map((candidate, index) => [candidate.id, index]));
  const target = position.get(id) ?? 0;
  let best = 0;
  let distance = Number.POSITIVE_INFINITY;
  visible.forEach((candidate, index) => {
    const gap = Math.abs((position.get(candidate.id) ?? 0) - target);
    if (gap < distance) {
      distance = gap;
      best = index;
    }
  });
  return best;
}

export function toggled(selected: ReadonlySet<string>, id: string): Set<string> {
  const next = new Set(selected);
  if (!next.delete(id)) next.add(id);
  return next;
}

export function withIds(selected: ReadonlySet<string>, ids: readonly string[]): Set<string> {
  const next = new Set(selected);
  for (const id of ids) next.add(id);
  return next;
}

export function withoutIds(selected: ReadonlySet<string>, ids: readonly string[]): Set<string> {
  const next = new Set(selected);
  for (const id of ids) next.delete(id);
  return next;
}

// Selected cards the slider or a filter hides stay selected and are counted apart from the visible ones.
export function selectionCounts(
  selected: ReadonlySet<string>,
  visible: readonly Candidate[],
): { visible: Candidate[]; outOfView: number } {
  const shown = visible.filter((candidate) => selected.has(candidate.id));
  return { visible: shown, outOfView: selected.size - shown.length };
}

export interface Bounds {
  min: number;
  max: number;
  initial: number;
}

export interface Marker {
  distance: number;
  label: string;
}

export function immichMarker(settings: FaceSettingsDocument | null): Marker {
  const setting = settings?.settings.find((entry) => entry.key === MAX_DISTANCE_KEY);
  const value = setting?.readable ? setting.value : null;
  if (typeof value === "number") return { distance: value, label: `Immich setting ${value.toFixed(2)}` };
  return { distance: IMMICH_DEFAULT_DISTANCE, label: `Immich default ${IMMICH_DEFAULT_DISTANCE.toFixed(2)}` };
}

export function sliderBounds(candidates: readonly Candidate[], cap: number, marker: number | null): Bounds {
  let smallest = Number.POSITIVE_INFINITY;
  for (const candidate of candidates) smallest = Math.min(smallest, candidate.best_distance);
  const floored = Number.isFinite(smallest) ? Math.floor(smallest / BAND_WIDTH + 1e-9) * BAND_WIDTH : 0;
  let min = floored < cap ? floored : Math.max(0, cap - BAND_WIDTH);
  if (marker !== null && cap > marker) min = Math.min(min, Math.floor(marker * 100 + 1e-9) / 100);
  return { min: round2(min), max: round2(cap), initial: round2(Math.min(cap, DEFAULT_SLIDER)) };
}

export function round2(value: number): number {
  return Math.round(value * 100) / 100;
}

export function histogram(candidates: readonly Candidate[], min: number, max: number): number[] {
  const bins = Math.max(1, Math.round((max - min) * 100));
  const counts = new Array<number>(bins).fill(0);
  for (const candidate of candidates) {
    const bin = Math.floor((candidate.best_distance - min) * 100 + 1e-9);
    if (bin >= 0 && bin < bins) counts[bin] += 1;
    else if (bin >= bins) counts[bins - 1] += 1;
  }
  return counts;
}

// A response belongs to the anchor that is current when it arrives, never to the one that asked.
export function isCurrentResponse(responseAnchor: string, currentAnchor: string | null): boolean {
  return responseAnchor === currentAnchor;
}

export interface Rect {
  x: number;
  y: number;
  w: number;
  h: number;
}

// The rendered rectangle of an image shown with object-fit: contain inside a frame.
export function fitRect(frameWidth: number, frameHeight: number, imageWidth: number, imageHeight: number): Rect {
  if (frameWidth <= 0 || frameHeight <= 0 || imageWidth <= 0 || imageHeight <= 0) return { x: 0, y: 0, w: 0, h: 0 };
  const scale = Math.min(frameWidth / imageWidth, frameHeight / imageHeight);
  const w = imageWidth * scale;
  const h = imageHeight * scale;
  return { x: (frameWidth - w) / 2, y: (frameHeight - h) / 2, w, h };
}

export function uprightFaces(asset: AssetFaces): AssetFace[] {
  return asset.faces.flatMap((face) =>
    face.view_box === null ? [] : [{ ...face, box: face.view_box, image_width: face.view_width, image_height: face.view_height }],
  );
}

export function verifyPhoto(assetId: string, asset: AssetFaces | null, failed: boolean): { src: string | null; faces: AssetFace[] | null } {
  if (asset !== null) return { src: assetUrl(assetId, asset), faces: uprightFaces(asset) };
  return { src: failed ? assetUrl(assetId) : null, faces: null };
}

// Maps a stored box, in the original image's pixels, to a rectangle over the rendered image.
export function boxRect(box: readonly [number, number, number, number], imageWidth: number, imageHeight: number, shown: Rect): Rect {
  const [x1, y1, x2, y2] = box;
  return {
    x: shown.x + (x1 / imageWidth) * shown.w,
    y: shown.y + (y1 / imageHeight) * shown.h,
    w: ((x2 - x1) / imageWidth) * shown.w,
    h: ((y2 - y1) / imageHeight) * shown.h,
  };
}

// Scales so the face fills about 0.4 of the viewport's short side (at most 12x, at least 1x), and centers it.
export function zoomTransform(
  viewport: { width: number; height: number },
  shown: Rect,
  face: Rect,
): { scale: number; x: number; y: number } {
  const longest = Math.max(face.w, face.h, 1);
  const scale = Math.min(12, Math.max(1, (Math.min(viewport.width, viewport.height) * 0.4) / longest));
  const cx = face.x + face.w / 2;
  const cy = face.y + face.h / 2;
  const axis = (view: number, origin: number, length: number, centre: number) => {
    const scaled = length * scale;
    // A photo larger than the viewport never leaves an empty margin, and a smaller one stays centered.
    if (scaled <= view) return (view - scaled) / 2 - origin;
    const wanted = view / 2 - origin - (centre - origin) * scale;
    return Math.min(-origin, Math.max(view - scaled - origin, wanted));
  };
  return { scale, x: axis(viewport.width, shown.x, shown.w, cx), y: axis(viewport.height, shown.y, shown.h, cy) };
}

export const LABEL_HEIGHT = 16;
const LABEL_CHAR_WIDTH = 7;
const LABEL_PADDING = 8;
const LABEL_MAX_WIDTH = 160;

// A per-character estimate for the 10 px semibold label font plus padding, capped at the label's max width.
export function labelWidth(text: string): number {
  return Math.min(LABEL_MAX_WIDTH, text.length * LABEL_CHAR_WIDTH + LABEL_PADDING);
}

export interface LabelBox {
  id: string;
  rect: Rect;
  width: number;
}

export interface LabelSpot {
  x: number;
  y: number;
}

function overlaps(a: Rect, b: Rect): boolean {
  return a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;
}

// Places each label at its first spot inside the frame that clears the labels placed before it, else hides it.
// The first id in `order` is the target, whose label is always shown, at its first in-frame spot.
export function placeLabels(
  boxes: readonly LabelBox[],
  order: readonly string[],
  frame: { width: number; height: number },
  height: number = LABEL_HEIGHT,
): Map<string, LabelSpot | "hidden"> {
  const byId = new Map(boxes.map((box) => [box.id, box]));
  const placed: Rect[] = [];
  const result = new Map<string, LabelSpot | "hidden">();
  order.forEach((id, position) => {
    const box = byId.get(id);
    if (box === undefined) return;
    const { rect, width } = box;
    const clampX = (x: number) => Math.max(0, Math.min(x, frame.width - width));
    const clampY = (y: number) => Math.max(0, Math.min(y, frame.height - height));
    const raw: LabelSpot[] = [
      { x: rect.x, y: rect.y - height },
      { x: rect.x, y: rect.y + rect.h },
      { x: rect.x + rect.w - width, y: rect.y - height },
      { x: rect.x + rect.w - width, y: rect.y + rect.h },
      { x: rect.x, y: rect.y },
    ];
    // A spot that would leave the frame vertically is skipped, so a box at the top edge puts its label below.
    const inside = raw.filter((spot) => spot.y >= 0 && spot.y + height <= frame.height);
    const spots = (inside.length > 0 ? inside : raw).map((spot) => ({ x: clampX(spot.x), y: clampY(spot.y) }));
    const free = spots.find((spot) => !placed.some((other) => overlaps({ x: spot.x, y: spot.y, w: width, h: height }, other)));
    const chosen = free ?? (position === 0 ? spots[0] : undefined);
    if (chosen === undefined) {
      result.set(id, "hidden");
      return;
    }
    placed.push({ x: chosen.x, y: chosen.y, w: width, h: height });
    result.set(id, chosen);
  });
  return result;
}
