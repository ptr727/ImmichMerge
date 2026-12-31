import { plural } from "./merge";

export interface Reading {
  key: string;
  done: number;
  total: number;
  // A second way the run can end: how much more it may produce, and how much it has produced.
  cap: { room: number; made: number } | null;
}

interface Sample {
  at: number;
  clock: number;
  done: number;
  made: number | null;
}

export interface Samples {
  key: string;
  total: number;
  room: number | null;
  samples: Sample[];
}

export const WINDOW_MS = 90_000;
export const MIN_SPAN_MS = 20_000;
export const MIN_ADVANCES = 3;
export const STALL_MS = 30_000;
export const GAP_MS = 30_000;
export const DRIFT_MS = 5000;
export const CAP_MINIMUM = 5;

// `at` is a monotonic time and `clock` the wall clock, which alone advances while a computer sleeps.
export function sampled(held: Samples | null, reading: Reading | null, at: number, clock: number): Samples | null {
  if (reading === null) return null;
  const { key, total, done, cap } = reading;
  const sample = { at, clock, done, made: cap?.made ?? null };
  const last = held?.samples[held.samples.length - 1];
  const goesOn =
    held !== null && last !== undefined && held.key === key && held.total === total && done >= last.done && at >= last.at && at - last.at <= GAP_MS && clock - last.clock <= GAP_MS && Math.abs(clock - last.clock - (at - last.at)) <= DRIFT_MS;
  const samples = goesOn ? [...held.samples.filter((each) => at - each.at <= WINDOW_MS), sample] : [sample];
  return { key, total, room: cap?.room ?? (goesOn ? held.room : null), samples };
}

export function secondsLeft(held: Samples | null): number | null {
  if (held === null || held.total <= 0) return null;
  const { samples } = held;
  const first = samples[0];
  const last = samples[samples.length - 1];
  const span = last.at - first.at;
  const advances = samples.filter((each, index) => index > 0 && each.done > samples[index - 1].done);
  if (span < MIN_SPAN_MS || advances.length < MIN_ADVANCES || last.at - advances[advances.length - 1].at > STALL_MS) return null;
  const atEnd = (Math.max(0, held.total - last.done) * span) / (last.done - first.done);
  return Math.min(atEnd, millisecondsToCap(held)) / 1000;
}

function millisecondsToCap({ room, samples }: Samples): number {
  const counted = samples.flatMap(({ at, made }) => (made === null ? [] : [{ at, made }]));
  if (room === null || counted.length === 0) return Infinity;
  const first = counted[0];
  const last = counted[counted.length - 1];
  const made = last.made - first.made;
  return made >= CAP_MINIMUM ? (room * (last.at - first.at)) / made : Infinity;
}

export function aboutLeft(seconds: number): string {
  if (seconds < 60) return "less than a minute";
  const minutes = Math.round(seconds / 60);
  if (minutes <= 10) return `about ${plural(minutes, "minute", "minutes")}`;
  const fives = Math.round(seconds / 300) * 5;
  if (fives < 60) return `about ${fives} minutes`;
  const halves = Math.round(seconds / 1800);
  if (halves <= 10) return `about ${halves / 2} ${halves === 2 ? "hour" : "hours"}`;
  return `about ${Math.round(seconds / 3600)} hours`;
}

export function agoText(endedAt: string, now: number): string {
  const seconds = (now - Date.parse(endedAt)) / 1000;
  // A server clock ahead of the browser's gives a time still to come.
  if (!(seconds >= 60)) return "just now";
  if (seconds < 3600) return `${plural(Math.floor(seconds / 60), "minute", "minutes")} ago`;
  if (seconds < 86_400) return `${plural(Math.floor(seconds / 3600), "hour", "hours")} ago`;
  return `${plural(Math.floor(seconds / 86_400), "day", "days")} ago`;
}
