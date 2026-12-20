import { vi } from "vitest";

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
        const reply = { ok: answer.status < 400, status: answer.status, json: () => Promise.resolve(answer.body), text: () => Promise.resolve(JSON.stringify(answer.body)) };
        return hold ? new Promise((resolve) => held.push(() => resolve(reply))) : Promise.resolve(reply);
      }
      if (url.startsWith("/api/assets/")) return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(structuredClone(asset)) });
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ person_id: "anchor", total: 0, faces: [] }) });
    }),
  );
  return { posts, release: (count) => held.splice(0, count ?? held.length).forEach((resolve) => resolve()) };
}

export function fetchAnswering(body: unknown) {
  return vi.fn((url: string) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(url.startsWith("/api/merges") ? [] : body) }));
}
