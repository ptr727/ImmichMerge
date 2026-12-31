import { fireEvent } from "@testing-library/react";
import { vi } from "vitest";
import { APP_HEADER } from "./api";
import type { GroupingResult, GroupingStatus, PersonGroup, PhotoAnalysisState, Pipeline, RotationScanState, Status, StoredTurn, StoreStatus, Suspect, Turn } from "./types";

export const FROM_APP = new Headers({ [APP_HEADER]: "app" });

// The two replies of a proxy that a write has to take as a lost answer, each with the reason the page then gives.
export const PROXY_REPLIES = [
  ["a gateway timeout", () => new Response("<html>Gateway Timeout</html>", { status: 504 }), "something between this page and the tool answered HTTP 504"],
  ["a JSON 200", () => new Response("{}", { status: 200 }), "something between this page and the tool answered HTTP 200"],
] as const;

export function proxied(matches: (url: string, init?: RequestInit) => boolean, reply: () => Response) {
  const app = globalThis.fetch;
  const fetch = vi.fn((url: string, init?: RequestInit) => (matches(url, init) ? Promise.resolve(reply()) : app(url, init)));
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

export class IdleObserver {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

export interface ReportedSize {
  width: number;
  height: number;
}

// A ResizeObserver that reports what `size` returns when an element is observed.
// A layout that waits for a measured box then renders in jsdom.
// A test changes the size it reports by returning a different value.
export function sizedObserver(size: () => ReportedSize): typeof ResizeObserver {
  return class SizedObserver {
    private readonly callback: ResizeObserverCallback;
    constructor(callback: ResizeObserverCallback) {
      this.callback = callback;
    }
    observe(): void {
      this.callback([{ contentRect: size() } as ResizeObserverEntry], this as unknown as ResizeObserver);
    }
    unobserve(): void {}
    disconnect(): void {}
  };
}

export function sizeImage(image: Element, width: number, height: number): void {
  Object.defineProperty(image, "naturalWidth", { value: width, configurable: true });
  Object.defineProperty(image, "naturalHeight", { value: height, configurable: true });
  fireEvent.load(image);
}

export interface FlagServer {
  posts: unknown[];
  // Answers the oldest `count` held flag posts, or every one, in the order they came.
  release: (count?: number) => void;
}

// Stubs fetch with an asset read that answers `asset`, and the flags route answering `answer`.
// With `hold`, a flags post waits for `release`.
export function serveFlag(asset: unknown, answer: { status: number; body: unknown }, hold = false): FlagServer {
  const posts: unknown[] = [];
  const held: (() => void)[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      if (url === "/api/orientation/flags") {
        posts.push(JSON.parse(String(init?.body)));
        const reply = { headers: FROM_APP, ok: answer.status < 400, status: answer.status, json: () => Promise.resolve(answer.body), text: () => Promise.resolve(JSON.stringify(answer.body)) };
        return hold ? new Promise((resolve) => held.push(() => resolve(reply))) : Promise.resolve(reply);
      }
      if (url.startsWith("/api/assets/")) return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(structuredClone(asset)) });
      return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve({ person_id: "anchor", total: 0, faces: [] }) });
    }),
  );
  return { posts, release: (count) => held.splice(0, count ?? held.length).forEach((resolve) => resolve()) };
}

export const ANALYSIS_IDLE: PhotoAnalysisState = {
  run: null,
  state: "idle",
  done: 0,
  total: 0,
  unchanged: null,
  skipped: 0,
  waiting_for: [],
  error: null,
  started_at: null,
  ended_at: null,
};

export const ROTATION_IDLE: RotationScanState = {
  run: null,
  state: "idle",
  phase: null,
  done: 0,
  total: 0,
  added: 0,
  updated: 0,
  kept: 0,
  unscored: 0,
  error: null,
  started_at: null,
  ended_at: null,
  started_by: null,
  unavailable: null,
};

export function fetchAnswering(body: unknown) {
  const answer = (url: string) => {
    if (url.startsWith("/api/merges")) return [];
    return url.startsWith("/api/pipeline") ? quietPipeline : body;
  };
  return vi.fn((url: string) => Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(answer(url)) }));
}

export const groupsStore: StoreStatus = {
  state: "ready",
  error: null,
  faces: 100,
  people: 10,
  named_people: 0,
  loose_faces: 0,
  dimension: 512,
  assignment_generation: 1,
  expected_faces: null,
};

export function groupsStatus(patch: Partial<Status["key"]> = {}, dryRun = false): Status {
  return {
    tool: { version: "1.2.3", config_dir: "/config", settings_error: null },
    settings: { schema_version: 1, default_distance_cap: 0.6, merge_chunk_size: 50, dry_run: dryRun, theme: "dark", allow_immich_config_writes: false },
    immich: { url: "http://immich-server.example.invalid:2283", external_url: null, reachable: true, version: "4.0.0", error: null },
    key: { present: true, permissions: ["person.merge", "person.update", "face.update"], error: null, ...patch },
    admin_key: { present: false, permissions: null, error: null },
    modes: { merge_enabled: true, settings_readable: false, settings_writable: false },
    version_check: { tested_lowest: "4.0.0", tested_highest: "4.0.0", in_range: true, override: false, merge_allowed: true },
    database: { reachable: true, schema_ok: true, missing: [], counts: { faces: 100 }, error: null },
  };
}

export function groupingStatus(patch: Partial<GroupingStatus> = {}): GroupingStatus {
  return { run: null, state: "idle", cap: null, method: null, assignment_generation: null, done: 0, total: 0, seconds: 0, error: null, groups: null, ...patch };
}

export function personGroup(members: readonly (readonly [string, number])[], maxDistance = 0.28): PersonGroup {
  return {
    target_id: members[0][0],
    total_faces: members.reduce((sum, [, faces]) => sum + faces, 0),
    max_distance: maxDistance,
    people: members.map(([id, faces]) => ({ id, face_count: faces, face: { id: `${id}-face`, asset_id: `${id}-asset`, box: [0, 0, 1, 1] as [number, number, number, number] } })),
  };
}

export function groupingResult(groups: PersonGroup[], cap = 0.3): GroupingResult {
  return { cap, method: "majority", assignment_generation: 1, eligible_people: 40, eligible_faces: 300, links: 12, seconds: 0.2, groups };
}

export interface GroupsServer {
  status: GroupingStatus;
  result: GroupingResult | null;
  current?: unknown;
  polled?: unknown;
  mergeAnswer?: { code: number; body: unknown };
  people?: Record<string, unknown>;
  posts: { path: string; body: unknown }[];
  stopAnswer?: { code: number; body: unknown };
}

const reply = (code: number, body: unknown) =>
  Promise.resolve({ headers: FROM_APP, ok: code >= 200 && code < 300, status: code, json: () => Promise.resolve(structuredClone(body)), text: () => Promise.resolve(JSON.stringify(body)) });

// Starting a grouping makes the status running at the requested cap, and stopping makes it cancelled.
export function serveGroups(server: GroupsServer): GroupsServer {
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      const path = url.split("?")[0];
      const post = init?.method === "POST";
      if (post) server.posts.push({ path, body: JSON.parse(String(init?.body ?? "null")) });
      if (path === "/api/store") return reply(200, groupsStore);
      if (path === "/api/refresh") return reply(200, groupsStore);
      if (path === "/api/groups/status") return reply(200, server.status);
      if (path === "/api/groups/stop" && post) {
        if (server.stopAnswer !== undefined) return reply(server.stopAnswer.code, server.stopAnswer.body);
        if (server.status.state !== "error") server.status = { ...server.status, state: "cancelled" };
        return reply(200, server.status);
      }
      if (path === "/api/groups" && post) {
        const { cap } = server.posts[server.posts.length - 1].body as { cap: number };
        server.status = groupingStatus({ state: "running", cap, assignment_generation: 1 });
        return reply(202, server.status);
      }
      if (path === "/api/groups") return server.result === null ? reply(404, { detail: "no grouping result for this cap, method, and library state" }) : reply(200, server.result);
      if (path === "/api/merge" && post) {
        if (server.mergeAnswer === undefined) return reply(409, { detail: "A merge is already running." });
        const live = (server.mergeAnswer.body as { mode?: string }).mode === "live";
        if (server.mergeAnswer.code < 300 && live) {
          server.status = groupingStatus();
          server.result = null;
        }
        return reply(server.mergeAnswer.code, server.mergeAnswer.body);
      }
      if (path.startsWith("/api/merge/") && path !== "/api/merge/current" && !post && server.polled !== undefined) return reply(200, server.polled);
      if (path === "/api/merge/current") return server.current === undefined ? reply(404, { detail: "No run" }) : reply(200, server.current);
      if (path.startsWith("/api/people/") && !path.endsWith("/faces")) {
        const person = server.people?.[decodeURIComponent(path.slice("/api/people/".length))];
        return person === undefined ? reply(404, { detail: "Unknown person" }) : reply(200, person);
      }
      return reply(404, { detail: "Not stubbed" });
    }),
  );
  return server;
}

interface TurnItem {
  asset_id: string;
  turn: Turn;
  edits_fingerprint: string;
}

// The accepted turn routes over the suspects `queue` returns, holding the turns as the server stores them.
export class TurnsServer {
  held: TurnItem[] = [];
  writes: { url: string; body: unknown }[] = [];
  // Each write waits for this before it is stored, while it is set.
  gate: Promise<void> | null = null;
  // A write answers 409, and a read 502, with this detail while it is set.
  refuse: string | null = null;
  failReads: string | null = null;
  private readonly queue: () => readonly Suspect[];

  constructor(queue: () => readonly Suspect[]) {
    this.queue = queue;
  }

  // The answer to a turn route's request, or null for any other route.
  answer(url: string, init?: RequestInit): Promise<unknown> | null {
    if (!url.startsWith("/api/orientation/turns")) return null;
    if (init?.method !== "POST") return this.failReads === null ? reply(200, this.document()) : reply(502, { detail: this.failReads });
    const body: unknown = JSON.parse(String(init.body));
    this.writes.push({ url, body });
    return (this.gate ?? Promise.resolve()).then(() => (this.refuse === null ? reply(200, this.write(url, body)) : reply(409, { detail: this.refuse })));
  }

  private find(item: TurnItem): Suspect | undefined {
    return this.queue().find((suspect) => suspect.asset_id === item.asset_id && suspect.status === "pending" && suspect.edits_fingerprint === item.edits_fingerprint);
  }

  private document(): { turns: StoredTurn[] } {
    this.held = this.held.filter((item) => this.find(item) !== undefined);
    return { turns: this.held.map((item) => ({ turn: item.turn, suspect: this.find(item)! })) };
  }

  private write(url: string, body: unknown): unknown {
    const gone = url.endsWith("/remove") ? (body as { asset_ids: string[] }).asset_ids : [(body as TurnItem).asset_id];
    this.held = this.held.filter((item) => !gone.includes(item.asset_id));
    if (!url.endsWith("/remove")) this.held.push(body as TurnItem);
    return {};
  }
}

export const quietPipeline: Pipeline = { checks: [], queues: [], queues_error: null, queues_url: null, steps: [] };
