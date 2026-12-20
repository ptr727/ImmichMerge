import type { FaceSetting, Settings } from "./types";

// A field's edit is held as the text or checkbox state the user typed, until it is applied or discarded.
export type Draft = string | boolean;

export type Parsed = { ok: true; value: unknown } | { ok: false; error: string };

export type ToolKey = "dry_run" | "merge_chunk_size" | "default_distance_cap" | "theme";

export interface ToolField {
  key: ToolKey;
  title: string;
  kind: "bool" | "int" | "float" | "choice";
  options?: readonly string[];
  minimum: number | null;
  maximum: number | null;
  range: string;
  default: unknown;
  meaning: string;
  effect: string;
}

// The largest distance cap a search accepts.
// The server's MAX_DISTANCE_CAP is the authority.
export const MAX_DISTANCE_CAP = 1;
// The largest merge chunk the server accepts.
// The server's MAX_MERGE_CHUNK_SIZE is the authority.
export const MAX_MERGE_CHUNK_SIZE = 500;

const START_NOTE = "A run in progress keeps the value it started with, so a change affects only runs that start after it.";

export const TOOL_FIELDS: readonly ToolField[] = [
  {
    key: "dry_run",
    title: "Dry run",
    kind: "bool",
    minimum: null,
    maximum: null,
    range: "On or off",
    default: true,
    meaning: "Whether this tool only simulates its writes to Immich or sends them.",
    effect:
      "On: a merge is checked and journaled but nothing is sent to Immich, an undo of a merge is simulated the same way, " +
      "and an orientation apply or undo is simulated with nothing sent. Off: those runs write to Immich, provided the key's " +
      `permissions and the Immich version allow it. ${START_NOTE}`,
  },
  {
    key: "merge_chunk_size",
    title: "Merge chunk size",
    kind: "int",
    minimum: 1,
    maximum: MAX_MERGE_CHUNK_SIZE,
    range: `A whole number from 1 to ${MAX_MERGE_CHUNK_SIZE}`,
    default: 50,
    meaning: "How many people one merge request to Immich carries.",
    effect: `A merge of many people is sent in chunks of this size, each verified before the next. Smaller chunks give finer progress and a smaller loss if one fails. ${START_NOTE}`,
  },
  {
    key: "default_distance_cap",
    title: "Default distance cap",
    kind: "float",
    minimum: 0,
    maximum: MAX_DISTANCE_CAP,
    range: `More than 0, at most ${MAX_DISTANCE_CAP}`,
    default: 0.6,
    meaning: "How far from the chosen person the candidate search looks, as a face-embedding distance.",
    effect: "A higher cap lists more candidates, and more of them are wrong. A lower cap lists fewer. It applies to the next search.",
  },
  {
    key: "theme",
    title: "Theme",
    kind: "choice",
    options: ["dark", "light"],
    minimum: null,
    maximum: null,
    range: "Dark or light",
    default: "dark",
    meaning: "The colors of this tool's pages.",
    effect: "Applies to every page as soon as it is saved.",
  },
];

export function initialDraft(kind: "bool" | "int" | "float" | "str" | "choice", value: unknown): Draft {
  if (kind === "bool") return value === true;
  return value === null || value === undefined ? "" : String(value);
}

export function parseDraft(kind: "bool" | "int" | "float" | "str" | "choice", draft: Draft): Parsed {
  if (kind === "bool") return { ok: true, value: draft === true };
  if (kind === "str" || kind === "choice") return { ok: true, value: String(draft).trim() };
  const text = String(draft).trim();
  const number = Number(text);
  if (text === "" || !Number.isFinite(number)) return { ok: false, error: "Enter a number." };
  if (kind === "int" && !Number.isInteger(number)) return { ok: false, error: "Enter a whole number." };
  return { ok: true, value: number };
}

// An edit that leaves the current value as it is changes nothing, so it is no pending change.
export function isChanged(kind: "bool" | "int" | "float" | "str" | "choice", draft: Draft, current: unknown): boolean {
  const parsed = parseDraft(kind, draft);
  return !parsed.ok || parsed.value !== current;
}

export function toolValue(settings: Settings, key: ToolKey): unknown {
  return settings[key];
}

export function matchesQuery(query: string, ...texts: string[]): boolean {
  const needle = query.trim().toLowerCase();
  return needle === "" || texts.some((text) => text.toLowerCase().includes(needle));
}

export function settingMatches(query: string, setting: FaceSetting): boolean {
  return matchesQuery(query, setting.title, setting.key, setting.meaning);
}

export function toolMatches(query: string, field: ToolField): boolean {
  return matchesQuery(query, field.title, field.key, field.meaning);
}

// What still stops edits, one entry per distinct reason with the number of settings it stops.
export function blockers(settings: readonly FaceSetting[]): { reason: string; count: number }[] {
  const counts = new Map<string, number>();
  for (const setting of settings) {
    if (setting.write_block !== null) counts.set(setting.write_block, (counts.get(setting.write_block) ?? 0) + 1);
  }
  return [...counts].map(([reason, count]) => ({ reason, count }));
}
