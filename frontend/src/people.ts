import type { PeopleQuery, Person } from "./types";

export const PEOPLE_PAGE = 100;
export const SEARCH_DEBOUNCE_MS = 200;
export const DEFAULT_PEOPLE_QUERY: PeopleQuery = { q: "", named: "all", hidden: true, minFaces: 1, sort: "faces" };

export function peopleUrl(query: PeopleQuery, offset: number, limit: number): string {
  const params = new URLSearchParams({
    q: query.q,
    limit: String(limit),
    offset: String(offset),
    named: query.named,
    hidden: String(query.hidden),
    min_faces: String(query.minFaces),
    sort: query.sort,
  });
  return `/api/people?${params.toString()}`;
}

// Two queries with the same key list the same people in the same order, so pages fetched for one belong to the other.
export function queryKey(query: PeopleQuery): string {
  return JSON.stringify([query.q, query.named, query.hidden, query.minFaces, query.sort]);
}

// The pages that hold items first to last, widened by `ahead` items on each side, and never past the total.
export function pagesForRange(first: number, last: number, total: number, ahead = 0, pageSize = PEOPLE_PAGE): number[] {
  if (total <= 0 || last < first) return [];
  const low = Math.max(0, first - ahead);
  const high = Math.min(total - 1, last + ahead);
  const pages: number[] = [];
  for (let page = Math.floor(low / pageSize); page <= Math.floor(high / pageSize); page += 1) pages.push(page);
  return pages;
}

export function personAt(pages: ReadonlyMap<number, readonly Person[]>, index: number, pageSize = PEOPLE_PAGE): Person | null {
  return pages.get(Math.floor(index / pageSize))?.[index % pageSize] ?? null;
}

// The pages of a range that have not been fetched and are not on their way.
export function missingPages(wanted: readonly number[], loaded: ReadonlyMap<number, unknown>, inflight: ReadonlySet<number>): number[] {
  return wanted.filter((page) => !loaded.has(page) && !inflight.has(page));
}

// The preset a person card opens the workbench with.
// A URL with no mode keeps the workbench's long-standing default.
export type OpenMode = "add" | "unknown";

export function modeFrom(value: string | null): OpenMode {
  return value === "add" ? "add" : "unknown";
}

export function presetChips(mode: OpenMode): { unnamedOnly: boolean } {
  return { unnamedOnly: mode === "unknown" };
}

// What the workbench shows of the open person: the candidates for it, or its own faces.
export type WorkbenchView = "candidates" | "faces";

export const viewFrom = (value: string | null): WorkbenchView => (value === "faces" ? "faces" : "candidates");

export function workbenchHash(anchor: string | null, mode: OpenMode = "unknown", view: WorkbenchView = "candidates"): string {
  if (anchor === null) return "#/workbench";
  return `#/workbench?anchor=${encodeURIComponent(anchor)}&mode=${mode}${view === "faces" ? "&view=faces" : ""}`;
}
