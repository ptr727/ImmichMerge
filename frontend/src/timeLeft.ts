import { plural } from "./merge";

export interface Reading {
  // A new key or total starts the samples over, as another run or another phase does.
  key: string;
  done: number;
  total: number;
  // A second way the run can end: how much more it may produce, and how much it has produced.
  cap: { room: number; made: number } | null;
}

interface Sample {
  at: number;
  done: number;
  made: number;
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
// Polls this far apart say nothing about the rate between them, as after a computer slept.
export const GAP_MS = 30_000;
export const CAP_MINIMUM = 5;

export function sampled(held: Samples | null, reading: Reading | null, at: number): Samples | null {
  if (reading === null) return null;
  const { key, total, done, cap } = reading;
  const sample = { at, done, made: cap?.made ?? 0 };
  const last = held?.samples[held.samples.length - 1];
  const goesOn = held !== null && last !== undefined && held.key === key && held.total === total && done >= last.done && at >= last.at && at - last.at <= GAP_MS;
  const samples = goesOn ? [...held.samples.filter((each) => at - each.at <= WINDOW_MS), sample] : [sample];
  return { key, total, room: cap?.room ?? null, samples };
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
  const made = last.made - first.made;
  const atCap = held.room !== null && made >= CAP_MINIMUM ? (held.room * span) / made : Infinity;
  return Math.min(atEnd, atCap) / 1000;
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
