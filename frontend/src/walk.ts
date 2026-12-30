// Which photo the one-at-a-time view shows and which comes next, its progress, and the zoom its four turns share.
// A photo is held by its asset id, never by its place, since a read moves the cards.
import { SUSPECTS_PAGE, type AcceptedEntry } from "./SuspectCard";
import type { Suspect, SuspectQuery, Turn } from "./types";
import type { View } from "./zoom";

export type Pages = ReadonlyMap<number, readonly Suspect[]>;

// "open" takes only a photo with no answer yet, and "any" every listed one.
export type SeekMode = "open" | "any";

// How many of the photos listed after one are remembered, to find the place again once it has left the listing.
const AFTER = 5;

export interface Seen {
  suspect: Suspect;
  index: number;
  after: readonly string[];
}

export interface Walk {
  key: string;
  trail: readonly Seen[];
  at: number;
  // Set while a photo not yet seen is wanted, when none is shown. `trail[at]` stays the one the search starts after.
  seek: SeekMode | null;
  from: number;
  // No new photo is taken before the read of this version lands.
  hold: number;
  errors: ReadonlyMap<string, string>;
  // The photos dismissed under this filter in this visit.
  dismissed: ReadonlySet<string>;
  // The card the grid was given when the layout changed, so going back with the focus unmoved keeps the photo.
  parked: string | null;
}

export const emptyWalk = (key: string): Walk => ({ key, trail: [], at: 0, seek: null, from: 0, hold: 0, errors: new Map(), dismissed: new Set(), parked: null });

export const walkFor = (walk: Walk, key: string): Walk => (walk.key === key ? walk : emptyWalk(key));

export const currentSeen = (walk: Walk): Seen | null => (walk.seek === null ? (walk.trail[walk.at] ?? null) : null);

const listedAt = (pages: Pages, index: number): Suspect | null => pages.get(Math.floor(index / SUSPECTS_PAGE))?.[index % SUSPECTS_PAGE] ?? null;

export function listedIndex(pages: Pages, assetId: string): number | null {
  for (const [page, suspects] of pages) {
    const at = suspects.findIndex((suspect) => suspect.asset_id === assetId);
    if (at >= 0) return page * SUSPECTS_PAGE + at;
  }
  return null;
}

function seenAt(pages: Pages, suspect: Suspect, index: number): Seen {
  const after: string[] = [];
  for (let next = index + 1; next <= index + AFTER; next += 1) {
    const found = listedAt(pages, next);
    if (found !== null) after.push(found.asset_id);
  }
  return { suspect, index, after };
}

export type Found = { kind: "found"; seen: Seen } | { kind: "load"; index: number } | { kind: "none" };

// The next photo not seen: after the one the walk is at, then from the top of the listing.
export function search(walk: Walk, pages: Pages, total: number, open: (suspect: Suspect) => boolean, mode: SeekMode): Found {
  if (total === 0) return { kind: "none" };
  const seen = new Set(walk.trail.map((entry) => entry.suspect.asset_id));
  const anchor = walk.trail[walk.at];
  let start = walk.from;
  if (anchor !== undefined) {
    const listed = listedIndex(pages, anchor.suspect.asset_id);
    const next = anchor.after.map((id) => listedIndex(pages, id)).find((index) => index !== null);
    start = listed !== null ? listed + 1 : (next ?? anchor.index);
  }
  start = Math.min(Math.max(0, start), total);
  for (let step = 0; step < total; step += 1) {
    const index = (start + step) % total;
    const suspect = listedAt(pages, index);
    if (suspect === null) return { kind: "load", index };
    if (!seen.has(suspect.asset_id) && (mode === "any" || open(suspect))) return { kind: "found", seen: seenAt(pages, suspect, index) };
  }
  return { kind: "none" };
}

export function visit(walk: Walk, seen: Seen): Walk {
  const held = walk.trail.findIndex((entry) => entry.suspect.asset_id === seen.suspect.asset_id);
  if (held >= 0) return { ...walk, at: held, seek: null };
  return { ...walk, trail: [...walk.trail, seen], at: walk.trail.length, seek: null };
}

export const visitListed = (walk: Walk, pages: Pages, suspect: Suspect, index: number): Walk => visit(walk, seenAt(pages, suspect, index));

export function stepBack(walk: Walk): Walk {
  if (walk.seek !== null) return walk.trail.length === 0 ? walk : { ...walk, seek: null };
  return walk.at > 0 ? { ...walk, at: walk.at - 1 } : walk;
}

export const canStepBack = (walk: Walk): boolean => (walk.seek !== null ? walk.trail.length > 0 : walk.at > 0);

export function stepNext(walk: Walk, mode: SeekMode): Walk {
  if (walk.seek !== null) return walk;
  return walk.at < walk.trail.length - 1 ? { ...walk, at: walk.at + 1 } : { ...walk, seek: mode };
}

// After an answer a failed photo comes first, then a seen one with no answer, then a new one.
export function advance(walk: Walk, open: (suspect: Suspect) => boolean): Walk {
  if (walk.seek !== null) return walk;
  const failed = walk.trail.findIndex((entry, index) => index !== walk.at && walk.errors.has(entry.suspect.asset_id));
  if (failed >= 0) return { ...walk, at: failed };
  const later = walk.trail.findIndex((entry, index) => index > walk.at && open(entry.suspect));
  return later >= 0 ? { ...walk, at: later } : { ...walk, seek: "open" };
}

export function failAnswer(walk: Walk, assetId: string, text: string): Walk {
  const at = walk.trail.findIndex((entry) => entry.suspect.asset_id === assetId);
  if (at < 0) return walk;
  return { ...walk, at, seek: null, errors: new Map(walk.errors).set(assetId, text) };
}

export function clearError(walk: Walk, assetId: string): Walk {
  if (!walk.errors.has(assetId)) return walk;
  const errors = new Map(walk.errors);
  errors.delete(assetId);
  return { ...walk, errors };
}

export function patchSeen(walk: Walk, assetId: string, patch: Partial<Suspect>): Walk {
  if (!walk.trail.some((entry) => entry.suspect.asset_id === assetId)) return walk;
  return { ...walk, trail: walk.trail.map((entry) => (entry.suspect.asset_id === assetId ? { ...entry, suspect: { ...entry.suspect, ...patch } } : entry)) };
}

export function noteDismissed(walk: Walk, assetId: string, dismissed: boolean): Walk {
  if (walk.dismissed.has(assetId) === dismissed) return walk;
  const next = new Set(walk.dismissed);
  if (dismissed) next.add(assetId);
  else next.delete(assetId);
  return { ...walk, dismissed: next };
}

const sameList = (a: readonly string[], b: readonly string[]) => a.length === b.length && a.every((id, index) => b[index] === id);

// A photo the read does not list is kept as it was.
export function refreshSeen(walk: Walk, pages: Pages): Walk {
  let changed = false;
  const trail = walk.trail.map((entry) => {
    const index = listedIndex(pages, entry.suspect.asset_id);
    if (index === null) return entry;
    const next = seenAt(pages, listedAt(pages, index)!, index);
    if (next.suspect === entry.suspect && next.index === entry.index && sameList(next.after, entry.after)) return entry;
    changed = true;
    return next;
  });
  return changed ? { ...walk, trail } : walk;
}

// Drops the photos a run changed, which the listing may still show as they were until the read of `hold` lands.
export function removeSeen(walk: Walk, assetIds: readonly string[], hold: number): Walk {
  const gone = new Set(assetIds);
  if (!walk.trail.some((entry) => gone.has(entry.suspect.asset_id))) return walk;
  const shown = walk.trail[walk.at];
  const trail = walk.trail.filter((entry) => !gone.has(entry.suspect.asset_id));
  const before = walk.trail.slice(0, walk.at).filter((entry) => !gone.has(entry.suspect.asset_id)).length;
  if (shown !== undefined && !gone.has(shown.suspect.asset_id)) return { ...walk, trail, at: before };
  return { ...walk, trail, at: Math.max(0, before - 1), seek: walk.seek ?? "open", from: shown?.index ?? 0, hold };
}

function matches(suspect: Suspect, query: SuspectQuery): boolean {
  if (query.source !== null && suspect.source !== query.source) return false;
  return query.faces === "any" || suspect.face_count <= (query.faces === "none" ? 0 : 1);
}

// An accepted turn is an answer, and so is a dismissal made in this visit.
export function walkProgress(walk: Walk, query: SuspectQuery, total: number, pages: Pages, accepted: readonly AcceptedEntry[]): { answered: number; left: number } {
  const queued = accepted.filter((entry) => matches(entry.suspect, query)).length;
  // A dismissal is shown before the read that drops its card lands.
  const settled = [...pages.values()].flat().filter((suspect) => suspect.status !== "pending").length;
  return { answered: queued + walk.dismissed.size, left: Math.max(0, total - queued - settled) };
}

// The view with its point moved from the photo's own frame to the frame of the photo turned clockwise by `angle`.
export function toTurned(view: View, angle: 0 | Turn): View {
  if (angle === 90) return { scale: view.scale, x: 1 - view.y, y: view.x };
  if (angle === 180) return { scale: view.scale, x: 1 - view.x, y: 1 - view.y };
  if (angle === 270) return { scale: view.scale, x: view.y, y: 1 - view.x };
  return view;
}

export const fromTurned = (view: View, angle: 0 | Turn): View => toTurned(view, angle === 90 ? 270 : angle === 270 ? 90 : angle);
