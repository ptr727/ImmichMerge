import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import AutomaticScans, { intervalText, tickHeadline, tickLines } from "./AutomaticScans";
import { FROM_APP, ROTATION_IDLE } from "./testStubs";
import type { Schedule, Tick } from "./types";
import { SCAN_IDLE_POLL_MS as SCHEDULE_IDLE_POLL_MS, SCAN_POLL_MS as SCHEDULE_POLL_MS } from "./useScanPoll";

const TICK: Tick = {
  started_at: "2026-01-01T12:00:00+00:00",
  finished_at: "2026-01-01T12:01:00+00:00",
  outcome: "ran",
  reason: null,
  busy_check: false,
  steps: {
    duplicates: { pairs: 2, added: 4, updated: 0, kept: 0, unscored: 0, error: null },
    search: [
      { prompt: "a photo rotated sideways", results: 10, rejected: 1, added: 3, updated: 1, kept: 5 },
      { prompt: "an upside-down photo", results: 1, rejected: 0, added: 0, updated: 0, kept: 1 },
    ],
  },
};

function schedule(patch: Partial<Schedule> = {}): Schedule {
  return { interval_hours: 6, next_run_at: "2026-01-01T18:01:00+00:00", running: false, last: null, ...patch };
}

function serve(initial: Schedule): {
  gets: () => number;
  posts: string[];
  set: (next: Schedule) => void;
  refuse: (detail: string) => void;
  failGets: (on: boolean) => void;
  failPosts: (on: boolean) => void;
} {
  let current = initial;
  let failing = false;
  let postFailing = false;
  let refusal: string | null = null;
  let gets = 0;
  const posts: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        posts.push(url);
        if (postFailing) return Promise.resolve({ headers: FROM_APP, ok: false, status: 500, text: () => Promise.resolve("Internal Server Error") });
        if (refusal !== null) {
          return Promise.resolve({ headers: FROM_APP, ok: false, status: 409, text: () => Promise.resolve(JSON.stringify({ detail: refusal })) });
        }
        current = { ...current, running: true };
        return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(current) });
      }
      gets += 1;
      if (failing) return Promise.resolve({ headers: FROM_APP, ok: false, status: 500, text: () => Promise.resolve("{}") });
      return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(current) });
    }),
  );
  return {
    gets: () => gets,
    posts,
    set: (next) => {
      current = next;
    },
    refuse: (detail) => {
      refusal = detail;
    },
    failGets: (on) => {
      failing = on;
    },
    failPosts: (on) => {
      postFailing = on;
    },
  };
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("AutomaticScans", () => {
  it("says off for an interval of 0 and the hours otherwise", () => {
    expect(intervalText(0)).toBe("off");
    expect(intervalText(1)).toBe("every 1 hour");
    expect(intervalText(6)).toBe("every 6 hours");
  });

  it("words the last run with its outcome, its reason, and each step's counts", () => {
    expect(tickLines(TICK)).toEqual([
      "Duplicate scan: 2 pairs, 4 added, 0 updated, 0 kept.",
      'Smart search "a photo rotated sideways": 10 results, 3 added, 1 updated, 5 kept, 1 is not an image the tab can turn.',
      'Smart search "an upside-down photo": 1 result, 0 added, 0 updated, 1 kept, 0 are not images the tab can turn.',
    ]);
    const skipped: Tick = { ...TICK, outcome: "skipped", reason: "Immich is busy: smartSearch", busy_check: true, steps: {} };
    expect(tickHeadline(skipped)).toContain(", skipped: Immich is busy: smartSearch");
    expect(tickLines({ ...TICK, steps: { duplicates: { skipped: "A duplicate scan is already running" } } })).toEqual(["Duplicate scan skipped: A duplicate scan is already running"]);
  });

  it("shows the rotation step as skipped, finished, or failed with its error", () => {
    const line = (rotation: NonNullable<Tick["steps"]["rotation"]>) => tickLines({ ...TICK, steps: { rotation } });
    expect(line({ skipped: "The rotation scan is not configured" })).toEqual(["Rotation scan skipped: The rotation scan is not configured"]);
    expect(line({ ...ROTATION_IDLE, state: "finished", phase: "library", done: 9, total: 9, added: 3, updated: 2, kept: 1, unscored: 4 })).toEqual([
      "Rotation scan finished, 3 added, 2 updated, 1 kept, 4 unscored",
    ]);
    expect(line({ ...ROTATION_IDLE, state: "failed", error: "Immich failed: refused" })).toEqual([
      "Rotation scan failed, 0 added, 0 updated, 0 kept: Immich failed: refused",
    ]);
  });

  it("words the pairs left unscored and the first failure of the duplicate step", () => {
    const failed: Tick = { ...TICK, steps: { duplicates: { pairs: 5, added: 1, updated: 0, kept: 0, unscored: 2, error: "Immich refused the read" } } };
    expect(tickLines(failed)).toEqual([
      "Duplicate scan: 5 pairs, 1 added, 0 updated, 0 kept. Not scored, so no proposed turn: 2 pairs. First failure: Immich refused the read",
    ]);
  });

  it("shows the interval, the next run, and the last run", async () => {
    serve(schedule({ last: TICK }));
    render(<AutomaticScans onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("schedule-interval").textContent).toBe("every 6 hours"));
    expect(screen.getByText(/^next /)).toBeTruthy();
    expect(screen.getByTestId("schedule-last").textContent).toContain("Last run");
    expect(screen.getByTestId("schedule-last").textContent).toContain("Duplicate scan: 2 pairs, 4 added, 0 updated, 0 kept.");
    expect(screen.getByTestId("schedule-last").textContent).not.toContain("..");
  });

  it("shows off with no next run when the interval is 0", async () => {
    serve(schedule({ interval_hours: 0, next_run_at: null }));
    render(<AutomaticScans onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("schedule-interval").textContent).toBe("off"));
    expect(screen.queryByText(/^next /)).toBeNull();
  });

  it("starts a scan, polls while it runs, and asks for a fresh grid read when it ends", async () => {
    const server = serve(schedule());
    const onChanged = vi.fn();
    render(<AutomaticScans onChanged={onChanged} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Scan now" })).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Scan now" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Scan now" }).getAttribute("aria-disabled")).toBe("true"));
    expect(server.posts).toEqual(["/api/orientation/schedule/run"]);
    expect(screen.getByRole("status").textContent).toBe("A scan is running");
    const before = server.gets();
    server.set(schedule({ running: false, last: TICK }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SCHEDULE_POLL_MS + 10);
    });
    await waitFor(() => expect(screen.getByTestId("schedule-last")).toBeTruthy());
    expect(server.gets()).toBeGreaterThan(before);
    expect(onChanged.mock.calls.filter(([kind]) => kind === "ended")).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Scan now" }).getAttribute("aria-disabled")).toBe("false");
  });

  it("sends one POST for a double click on Scan now", async () => {
    const server = serve(schedule());
    render(<AutomaticScans onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Scan now" })).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Scan now" }));
    fireEvent.click(screen.getByRole("button", { name: "Scan now" }));
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("A scan is running"));
    expect(server.posts).toEqual(["/api/orientation/schedule/run"]);
  });

  it("takes the message of a lost Scan now away where the next read shows that the run ended", async () => {
    const server = serve(schedule());
    render(<AutomaticScans onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Scan now" })).toBeTruthy());
    await waitFor(() => expect(server.gets()).toBe(1));
    const app = globalThis.fetch;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (init?.method !== "POST") return app(url, init);
      return Promise.reject(new TypeError("Failed to fetch"));
    });
    fireEvent.click(screen.getByRole("button", { name: "Scan now" }));
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("Not known whether the scan started"));
    server.set(schedule({ last: TICK }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SCHEDULE_IDLE_POLL_MS + 10);
    });
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows a Scan now failure and a later poll failure together, and clears the first once a scan runs", async () => {
    const server = serve(schedule());
    render(<AutomaticScans onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Scan now" })).toBeTruthy());
    server.failPosts(true);
    fireEvent.click(screen.getByRole("button", { name: "Scan now" }));
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe("Scan now failed: The server answered HTTP 500"));
    server.failGets(true);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SCHEDULE_IDLE_POLL_MS + 10);
    });
    await waitFor(() => expect(screen.getAllByRole("alert")).toHaveLength(2));
    expect(screen.getAllByRole("alert")[0].textContent).toBe("Scan now failed: The server answered HTTP 500");
    server.failGets(false);
    server.set(schedule({ running: true }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SCHEDULE_IDLE_POLL_MS + 10);
    });
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("A scan is running"));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows a scan already running as running and polls, and says why Scan now was refused", async () => {
    const server = serve(schedule());
    server.refuse("A scheduled scan is already running");
    const onChanged = vi.fn();
    render(<AutomaticScans onChanged={onChanged} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Scan now" })).toBeTruthy());
    server.set(schedule({ running: true }));
    fireEvent.click(screen.getByRole("button", { name: "Scan now" }));
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("A scan is running"));
    expect(screen.queryByRole("alert")).toBeNull();
    server.set(schedule({ running: false, last: TICK }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SCHEDULE_POLL_MS + 10);
    });
    await waitFor(() => expect(onChanged.mock.calls.filter(([kind]) => kind === "ended")).toHaveLength(1));
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("asks for a running refresh on every poll while a tick runs", async () => {
    serve(schedule({ running: true }));
    const onChanged = vi.fn();
    render(<AutomaticScans onChanged={onChanged} />);
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("A scan is running"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SCHEDULE_POLL_MS * 3 + 10);
    });
    expect(onChanged.mock.calls.length).toBeGreaterThanOrEqual(4);
    expect(onChanged.mock.calls.every(([kind]) => kind === "running")).toBe(true);
  });

  it("sees a tick that ran in the background by polling every minute, and refreshes the grid once", async () => {
    const server = serve(schedule());
    const onChanged = vi.fn();
    render(<AutomaticScans onChanged={onChanged} />);
    await waitFor(() => expect(screen.getByTestId("schedule-interval")).toBeTruthy());
    expect(onChanged).not.toHaveBeenCalled();
    server.set(schedule({ last: TICK }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SCHEDULE_IDLE_POLL_MS + 10);
    });
    await waitFor(() => expect(screen.getByTestId("schedule-last")).toBeTruthy());
    expect(onChanged).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SCHEDULE_IDLE_POLL_MS + 10);
    });
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it("shows a failed first read with the Scan now button and keeps retrying every minute", async () => {
    const server = serve(schedule({ last: TICK }));
    server.failGets(true);
    render(<AutomaticScans onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe("The server answered HTTP 500"));
    expect(screen.getByRole("button", { name: "Scan now" }).getAttribute("aria-disabled")).toBe("false");
    server.failGets(false);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SCHEDULE_IDLE_POLL_MS + 10);
    });
    await waitFor(() => expect(screen.getByTestId("schedule-interval").textContent).toBe("every 6 hours"));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps polling at the running cadence after a failed read while a scan ran", async () => {
    const server = serve(schedule({ running: true }));
    render(<AutomaticScans onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByRole("status")).toBeTruthy());
    server.failGets(true);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SCHEDULE_POLL_MS + 10);
    });
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe("The server answered HTTP 500"));
    server.failGets(false);
    server.set(schedule({ last: TICK }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SCHEDULE_POLL_MS + 10);
    });
    await waitFor(() => expect(screen.getByTestId("schedule-last")).toBeTruthy());
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
