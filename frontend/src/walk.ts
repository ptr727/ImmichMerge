// A photo is held by its asset id, never by its place, since a read moves the cards.
import { withIds, withoutIds, withoutKeys } from "./logic";
import { statusLabel, SUSPECTS_PAGE, type AcceptedEntry } from "./SuspectCard";
import type { Suspect, SuspectQuery, SuspectStatus, Turn } from "./types";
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

// Why a photo's answer was not saved, with the status the photo showed when it was sent.
export interface Failure {
  text: string;
  from: SuspectStatus;
  retrying?: boolean;
  // Set once the user picks a picture of the photo again, which going on then records.
  repicked?: boolean;
  // A turn's save, which the accepted turns keep track of too.
  save: boolean;
}

// What a failure says, with what the photo shows now where that has changed since.
export function failureNow({ text, from }: { text: string; from: SuspectStatus | null }, now: SuspectStatus | undefined): string {
  if (from === null || now === undefined || now === from) return text;
  return `${text}${/[.!?]$/.test(text) ? "" : "."} It shows ${statusLabel(now).toLowerCase()} now.`;
}

export function noteRepicked(walk: Walk, assetId: string): Walk {
  const held = walk.errors.get(assetId);
  if (held === undefined || held.repicked === true) return walk;
  return { ...walk, errors: new Map(walk.errors).set(assetId, { ...held, repicked: true }) };
}

export function noteCorrecting(walk: Walk, assetId: string, turn: 0 | Turn): Walk {
  return noteRepicked({ ...walk, repicks: new Map(walk.repicks).set(assetId, turn) }, assetId);
}

export function dropRepick(walk: Walk, assetId: string): Walk {
  return walk.repicks.has(assetId) ? { ...walk, repicks: withoutKeys(walk.repicks, [assetId]) } : walk;
}

export function retryAnswer(walk: Walk, assetId: string, retrying: boolean): Walk {
  const held = walk.errors.get(assetId);
  if (held === undefined || (held.retrying === true) === retrying) return walk;
  return { ...walk, errors: new Map(walk.errors).set(assetId, { ...held, retrying }) };
}

// The photo on screen when a live run changed it, with the turn the run applied to it.
export interface Ran {
  id: string;
  turn: 0 | Turn;
  edits: string;
  // What the run did to it, as the facts row says it.
  text: string;
}

export interface Walk {
  key: string;
  // Oldest first.
  trail: readonly Seen[];
  at: number;
  // Set while another photo is wanted, when none is shown. `trail[at]` stays the one the search starts after.
  seek: SeekMode | null;
  // The search found nothing, so only the user's press looks again.
  ended: boolean;
  // Where the search starts, in place of after `trail[at]`.
  from: number | null;
  errors: ReadonlyMap<string, Failure>;
  // Set until the user leaves that photo, which takes no answer meanwhile.
  ran: Ran | null;
  // A photo answered again after a failure, which the view stays on, and when the server's reply landed.
  again: { id: string; saved: number | null } | null;
  dismissed: ReadonlySet<string>;
  // The dismissals sent and not yet answered, which the progress counts already.
  sending: ReadonlySet<string>;
  queued: ReadonlySet<string>;
  repicks: ReadonlyMap<string, 0 | Turn>;
  unanswered: ReadonlySet<string>;
  // The accepted turn a new pick dropped, by asset.
  dropped: ReadonlyMap<string, Turn>;
  // The photos seen whose accepted turn a read dropped, which are offered again, and which drop of each was taken up.
  reopen: ReadonlySet<string>;
  offered: ReadonlyMap<string, number>;
  // The photos a lookup of the pending ones did not find, until one is listed or dropped again.
  gone: ReadonlySet<string>;
  // The card the grid was given when the layout changed, so going back with the focus unmoved keeps the photo.
  parked: string | null;
}

export const emptyWalk = (key: string): Walk => ({
  key,
  trail: [],
  at: 0,
  seek: null,
  ended: false,
  from: null,
  errors: new Map(),
  ran: null,
  again: null,
  dismissed: new Set(),
  sending: new Set(),
  queued: new Set(),
  repicks: new Map(),
  unanswered: new Set(),
  dropped: new Map(),
  reopen: new Set(),
  offered: new Map(),
  gone: new Set(),
  parked: null,
});

export const currentSeen = (walk: Walk): Seen | null => (walk.seek === null ? (walk.trail[walk.at] ?? null) : null);

export const suspectAt = (pages: Pages, index: number): Suspect | null => pages.get(Math.floor(index / SUSPECTS_PAGE))?.[index % SUSPECTS_PAGE] ?? null;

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
    const found = suspectAt(pages, next);
    if (found !== null) after.push(found.asset_id);
  }
  return { suspect, index, after };
}

export type Found = { kind: "found"; seen: Seen } | { kind: "load"; index: number } | { kind: "none" };

// The next photo not seen: after the one the walk is at, then from the top of the listing.
// With "any", a seen one is taken where no other is left, so only a listing of nothing else finds none.
export function search(walk: Walk, pages: Pages, total: number, open: (suspect: Suspect) => boolean, mode: SeekMode): Found {
  if (total === 0) return { kind: "none" };
  const anchor = walk.trail[walk.at];
  // A photo to be offered again counts as not seen.
  const seen = new Set(walk.trail.map((entry) => entry.suspect.asset_id).filter((id) => id === anchor?.suspect.asset_id || !walk.reopen.has(id)));
  let start = walk.from ?? 0;
  if (walk.from === null && anchor !== undefined) {
    const listed = listedIndex(pages, anchor.suspect.asset_id);
    const next = anchor.after.map((id) => listedIndex(pages, id)).find((index) => index !== null);
    start = listed !== null ? listed + 1 : (next ?? anchor.index);
  }
  start = Math.min(Math.max(0, start), total);
  const scan = (takes: (suspect: Suspect) => boolean): Found => {
    for (let step = 0; step < total; step += 1) {
      const index = (start + step) % total;
      const suspect = suspectAt(pages, index);
      if (suspect === null) return { kind: "load", index };
      if (takes(suspect)) return { kind: "found", seen: seenAt(pages, suspect, index) };
    }
    return { kind: "none" };
  };
  const unseen = scan((suspect) => !seen.has(suspect.asset_id) && (mode === "any" || open(suspect)));
  if (unseen.kind !== "none" || mode === "open") return unseen;
  return scan((suspect) => suspect.asset_id !== anchor?.suspect.asset_id);
}

const placeIn = (walk: Walk, assetId: string): number => walk.trail.findIndex((entry) => entry.suspect.asset_id === assetId);

export const ranShown = (walk: Walk): boolean => walk.ran !== null && currentSeen(walk)?.suspect.asset_id === walk.ran.id;

// The photo a run changed leaves the walk once another is shown.
function left(walk: Walk): Walk {
  if (walk.ran === null || walk.seek !== null || ranShown(walk)) return walk;
  const index = placeIn(walk, walk.ran.id);
  if (index < 0) return { ...walk, ran: null };
  return { ...walk, ran: null, trail: walk.trail.filter((_, place) => place !== index), at: index < walk.at ? walk.at - 1 : walk.at };
}

export function visit(walk: Walk, seen: Seen): Walk {
  const held = placeIn(walk, seen.suspect.asset_id);
  const shown = { ...walk, seek: null, ended: false, from: null };
  if (held >= 0) return left({ ...shown, at: held });
  return left({ ...shown, trail: [...walk.trail, seen], at: walk.trail.length });
}

export const visitListed = (walk: Walk, pages: Pages, suspect: Suspect, index: number): Walk => visit(walk, seenAt(pages, suspect, index));

export function arrive(walk: Walk, seen: Seen): Walk {
  if (walk.seek === null) return walk;
  const trail = [...walk.trail.filter((entry) => entry.suspect.asset_id !== seen.suspect.asset_id), seen];
  return { ...walk, trail, at: trail.length - 1, seek: null, ended: false, from: null };
}

// A search that found nothing ends here.
// A listed photo stays on screen under "any", where there is no other to go to.
export function searchFailed(walk: Walk, pages: Pages): Walk {
  if (walk.seek === null || walk.ended) return walk;
  const anchor = walk.trail[walk.at];
  if (walk.seek === "any" && anchor !== undefined && listedIndex(pages, anchor.suspect.asset_id) !== null) return { ...walk, seek: null };
  return { ...walk, ended: true };
}

export function stepBack(walk: Walk): Walk {
  if (walk.seek !== null) return walk.trail.length === 0 ? walk : left({ ...walk, seek: null, ended: false, from: null });
  return walk.at > 0 ? left({ ...walk, at: walk.at - 1 }) : walk;
}

export const canStepBack = (walk: Walk): boolean => (walk.seek !== null ? walk.trail.length > 0 : walk.at > 0);

// Next from a photo a run changed goes to the first one still unanswered, so none is passed over.
function stepPast(walk: Walk, open: (suspect: Suspect) => boolean, mode: SeekMode): Walk {
  const shown = walk.trail[walk.at];
  const trail = walk.trail.filter((_, place) => place !== walk.at);
  const rest = { ...walk, ran: null, trail, at: Math.max(0, walk.at - 1) };
  const unanswered = mode === "open" ? trail.findIndex((entry) => open(entry.suspect)) : -1;
  if (unanswered >= 0) return { ...rest, at: unanswered };
  return { ...rest, seek: mode, from: mode === "open" ? 0 : shown.index };
}

export function stepNext(walk: Walk, open: (suspect: Suspect) => boolean, mode: SeekMode): Walk {
  if (walk.seek !== null) return walk.ended ? { ...walk, seek: mode, ended: false } : walk;
  if (ranShown(walk)) return stepPast(walk, open, mode);
  return walk.at < walk.trail.length - 1 ? { ...walk, at: walk.at + 1 } : { ...walk, seek: mode };
}

// After a retried answer, Next goes to the first photo with no answer, as it does after a run.
export function stepToOpen(walk: Walk, open: (suspect: Suspect) => boolean): Walk {
  const unanswered = walk.trail.findIndex((entry) => open(entry.suspect));
  return unanswered >= 0 ? { ...walk, at: unanswered } : { ...walk, seek: "open", from: 0 };
}

// A read dropped this photo's accepted turn, so it is offered again where it was seen.
export function reopenSeen(walk: Walk, assetId: string, drop: number): Walk {
  if (placeIn(walk, assetId) < 0 || walk.offered.get(assetId) === drop) return walk;
  const queued = new Set(walk.queued);
  queued.delete(assetId);
  const gone = new Set(walk.gone);
  gone.delete(assetId);
  return { ...walk, queued, gone, reopen: new Set(walk.reopen).add(assetId), offered: new Map(walk.offered).set(assetId, drop) };
}

export function closeReopen(walk: Walk, assetId: string): Walk {
  if (!walk.reopen.has(assetId)) return walk;
  const reopen = new Set(walk.reopen);
  reopen.delete(assetId);
  return { ...walk, reopen };
}

// A photo a lookup did not find is not asked for again, and no longer waits to be offered.
export function noteGone(walk: Walk, assetIds: readonly string[]): Walk {
  if (assetIds.length === 0) return walk;
  const reopen = new Set(walk.reopen);
  for (const id of assetIds) reopen.delete(id);
  return { ...walk, reopen, gone: new Set([...walk.gone, ...assetIds]) };
}

// After an answer a photo whose answer was not saved comes first, and then one to be offered again.
export function advance(walk: Walk, open: (suspect: Suspect) => boolean, mode: SeekMode): Walk {
  if (walk.seek !== null) return walk;
  // One whose answer is on its way again needs nothing more.
  const failed = walk.trail.findIndex((entry, index) => {
    const failure = walk.errors.get(entry.suspect.asset_id);
    return index !== walk.at && failure !== undefined && failure.retrying !== true;
  });
  if (failed >= 0) return { ...walk, at: failed };
  const again = walk.trail.findIndex((entry, index) => index !== walk.at && walk.reopen.has(entry.suspect.asset_id) && open(entry.suspect));
  if (again >= 0) return { ...walk, at: again };
  const later = walk.trail.findIndex((entry, index) => index > walk.at && (mode === "any" || open(entry.suspect)));
  return later >= 0 ? { ...walk, at: later } : { ...walk, seek: mode };
}

export function failAnswer(walk: Walk, assetId: string, failure: Failure): Walk {
  if (placeIn(walk, assetId) < 0) return walk;
  return { ...walk, errors: new Map(walk.errors).set(assetId, failure), again: walk.again?.id === assetId ? null : walk.again };
}

// The server has the answer the view stayed for.
// The view does not go on by itself, since a press may be on its way.
export function answered(walk: Walk, assetId: string, at: number): Walk {
  return walk.again?.id === assetId ? { ...walk, again: { id: assetId, saved: at } } : walk;
}

export function showSeen(walk: Walk, assetId: string): Walk {
  const at = placeIn(walk, assetId);
  return at < 0 ? walk : left({ ...walk, at, seek: null, ended: false, from: null, again: null });
}

export function clearError(walk: Walk, assetId: string): Walk {
  return walk.errors.has(assetId) ? { ...walk, errors: withoutKeys(walk.errors, [assetId]) } : walk;
}

export const noteDropped = (walk: Walk, assetId: string, turn: Turn): Walk => ({ ...walk, dropped: new Map(walk.dropped).set(assetId, turn) });

export function noteQueued(walk: Walk, assetId: string, queued: boolean): Walk {
  const next = new Set(walk.queued);
  if (queued) next.add(assetId);
  else next.delete(assetId);
  return { ...(queued ? closeReopen(walk, assetId) : walk), queued: next, dropped: withoutKeys(walk.dropped, [assetId]) };
}

export const noteAgain = (walk: Walk, assetId: string): Walk => ({ ...walk, again: { id: assetId, saved: null } });

export function patchSeen(walk: Walk, assetId: string, patch: Partial<Suspect>): Walk {
  if (placeIn(walk, assetId) < 0) return walk;
  return { ...walk, trail: walk.trail.map((entry) => (entry.suspect.asset_id === assetId ? { ...entry, suspect: { ...entry.suspect, ...patch } } : entry)) };
}

export function noteDismissed(walk: Walk, assetId: string, dismissed: boolean): Walk {
  if (walk.dismissed.has(assetId) === dismissed) return walk;
  const next = new Set(walk.dismissed);
  if (dismissed) next.add(assetId);
  else next.delete(assetId);
  return { ...(dismissed ? closeReopen(walk, assetId) : walk), dismissed: next };
}

export function noteSending(walk: Walk, assetId: string, sending: boolean): Walk {
  if (walk.sending.has(assetId) === sending) return walk;
  return { ...walk, sending: (sending ? withIds : withoutIds)(walk.sending, [assetId]) };
}

const sameList = (a: readonly string[], b: readonly string[]) => a.length === b.length && a.every((id, index) => b[index] === id);

export function refreshSeen(walk: Walk, pages: Pages): Walk {
  let changed = false;
  const trail = walk.trail.map((entry) => {
    const index = listedIndex(pages, entry.suspect.asset_id);
    if (index === null) return entry;
    const next = seenAt(pages, suspectAt(pages, index)!, index);
    if (next.suspect === entry.suspect && next.index === entry.index && sameList(next.after, entry.after)) return entry;
    changed = true;
    return next;
  });
  const gone = [...walk.gone].filter((id) => listedIndex(pages, id) === null);
  if (gone.length < walk.gone.size) return { ...walk, trail, gone: new Set(gone) };
  return changed ? { ...walk, trail } : walk;
}

export interface RunResult {
  patch: Partial<Suspect>;
  turn: 0 | Turn;
  text: string;
}

// Drops the photos a run changed, but for the one on screen, which stays in its new state until the user leaves it.
export function removeSeen(walk: Walk, assetIds: readonly string[], mode: SeekMode, after: (assetId: string) => RunResult): Walk {
  const changed = new Set(assetIds);
  const onScreen = currentSeen(walk)?.suspect ?? null;
  const stays = onScreen !== null && changed.has(onScreen.asset_id) ? onScreen : null;
  if (!walk.trail.some((entry) => changed.has(entry.suspect.asset_id))) return walk;
  const kept = (entry: Seen) => !changed.has(entry.suspect.asset_id) || entry.suspect.asset_id === stays?.asset_id;
  const anchor = walk.trail[walk.at];
  const trail = walk.trail.filter(kept);
  const before = walk.trail.slice(0, walk.at).filter(kept).length;
  const errors = new Map([...walk.errors].filter(([id]) => !changed.has(id)));
  const repicks = withoutKeys(walk.repicks, assetIds);
  const rest = { ...walk, trail, errors, repicks, at: Math.max(0, before - 1) };
  if (anchor === undefined) return rest;
  if (stays !== null) {
    const { patch, turn, text } = after(stays.asset_id);
    return patchSeen({ ...rest, at: before, ran: { id: stays.asset_id, turn, text, edits: stays.edits_fingerprint } }, stays.asset_id, patch);
  }
  if (kept(anchor)) return { ...rest, at: before };
  return { ...rest, from: mode === "open" ? 0 : anchor.index };
}

function matches(suspect: Suspect, query: SuspectQuery): boolean {
  if (query.source !== null && suspect.source !== query.source) return false;
  return query.faces === "any" || suspect.face_count <= (query.faces === "none" ? 0 : 1);
}

// An accepted turn is an answer, and so is a dismissal made in this visit, from the moment it is sent.
export function walkProgress(walk: Walk, query: SuspectQuery, total: number, pages: Pages, accepted: readonly AcceptedEntry[]): { answered: number; left: number } {
  const whole = [...pages.values()].reduce((sum, page) => sum + page.length, 0) === total;
  // Which cards are compared only the listing says.
  // While part of it is unread, a card seen in it counts too.
  // So the count left may be too high until then, and is never too low.
  const compared = (suspect: Suspect) => listedIndex(pages, suspect.asset_id) !== null || (!whole && walk.trail.some((entry) => entry.suspect.asset_id === suspect.asset_id));
  const turned = accepted.filter((entry) => matches(entry.suspect, query) && (query.compared !== true || compared(entry.suspect)));
  const queued = turned.length;
  // A dismissal is shown before the read that drops its card lands.
  const listed = [...pages.values()].flat();
  const settled = listed.filter((suspect) => suspect.status !== "pending").length;
  // One whose turn is accepted is counted with the turns until it is answered.
  const queuedIds = new Set(turned.map((entry) => entry.suspect.asset_id));
  const sending = new Set([...walk.sending].filter((id) => !queuedIds.has(id)));
  const unsettled = listed.filter((suspect) => suspect.status === "pending" && sending.has(suspect.asset_id)).length;
  return { answered: queued + new Set([...walk.dismissed, ...sending]).size, left: Math.max(0, total - queued - settled - unsettled) };
}

// The view with its point moved from the photo's own frame to the frame of the photo turned clockwise by `angle`.
export function toTurned(view: View, angle: 0 | Turn): View {
  if (angle === 90) return { scale: view.scale, x: 1 - view.y, y: view.x };
  if (angle === 180) return { scale: view.scale, x: 1 - view.x, y: 1 - view.y };
  if (angle === 270) return { scale: view.scale, x: view.y, y: 1 - view.x };
  return view;
}

export const fromTurned = (view: View, angle: 0 | Turn): View => toTurned(view, angle === 90 ? 270 : angle === 270 ? 90 : angle);
