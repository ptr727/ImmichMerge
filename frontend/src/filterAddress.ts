import { FACE_FILTERS, SOURCES, STATUSES } from "./SuspectCard";
import type { SuspectQuery } from "./types";

const PATH = "#/orientation";
const NAMES = ["compared", "source", "status", "faces"];
const EVERY = "all";

export function filtersFromHash(hash: string): SuspectQuery | null {
  const [path, search = ""] = hash.split("?");
  const params = new URLSearchParams(search);
  if (path !== PATH || !NAMES.some((name) => params.has(name))) return null;
  const source = SOURCES.find((value) => value === params.get("source")) ?? null;
  const faces = FACE_FILTERS.find((option) => option.value === params.get("faces"))?.value ?? "any";
  const compared = params.get("compared") === "true";
  const status = params.get("status") === EVERY ? null : (STATUSES.find((value) => value === params.get("status")) ?? "pending");
  return { source, faces, compared, status: compared ? "pending" : status };
}

export function filtersHash({ source, status, faces, compared }: SuspectQuery): string {
  const params = new URLSearchParams();
  if (compared === true) params.set("compared", "true");
  if (source !== null) params.set("source", source);
  if (status !== "pending") params.set("status", status ?? EVERY);
  if (faces !== "any") params.set("faces", faces);
  const search = params.toString();
  return search === "" ? PATH : `${PATH}?${search}`;
}

export function writeFilters(query: SuspectQuery): void {
  if (window.location.hash.split("?")[0] !== PATH) return;
  const hash = filtersHash(query);
  if (window.location.hash !== hash) window.history.replaceState(window.history.state, "", hash);
}
