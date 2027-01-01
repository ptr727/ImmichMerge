import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import RotationScan from "./RotationScan";
import { SETTLE_MS } from "./ScanControls";
import { FROM_APP, ROTATION_IDLE } from "./testStubs";
import type { RotationScanState } from "./types";
import { SCAN_IDLE_POLL_MS, SCAN_POLL_MS, START_TIMEOUT_MS } from "./useScanPoll";

function document(patch: Partial<RotationScanState> = {}): RotationScanState {
  return { ...ROTATION_IDLE, run: patch.state === undefined || patch.state === "idle" ? null : "run-1", ...patch };
}

function serve(initial: RotationScanState) {
  let current = initial;
  let refusal: { status: number; detail: string | null } | null = null;
  const calls: string[] = [];
  const bodies: string[] = [];
  const faults = { readFails: false, startLost: false };
  let holding = false;
  let holdingPost = false;
  let releasePost: ((refused?: { status: number; detail: string }) => void) | null = null;
  let release: ((late: RotationScanState) => void) | null = null;
  const answer = (status: number, body: unknown) => Promise.resolve({ headers: FROM_APP, ok: status < 400, status, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      calls.push(`${method} ${url}`);
      if (method === "POST") bodies.push(String(init?.body));
      if (method === "POST" && faults.startLost) return Promise.reject(new TypeError("Failed to fetch"));
      if (method === "GET" && faults.readFails) return Promise.resolve({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve("Bad Gateway") });
      if (method === "POST" && holdingPost) {
        holdingPost = false;
        return new Promise((resolve) => {
          releasePost = (refused) => resolve(refused === undefined ? answer(200, document({ state: "running", phase: "queued" })) : answer(refused.status, { detail: refused.detail }));
        });
      }
      if (method === "POST" && refusal !== null) {
        if (refusal.detail !== null) return answer(refusal.status, { detail: refusal.detail });
        return Promise.resolve({ headers: FROM_APP, ok: false, status: refusal.status, text: () => Promise.resolve("Internal Server Error") });
      }
      if (method === "GET" && holding) {
        holding = false;
        return new Promise((resolve) => {
          release = (late) => resolve(answer(200, late));
        });
      }
      return answer(200, current);
    }),
  );
  return {
    calls,
    bodies,
    faults,
    hold: () => {
      holding = true;
    },
    holdPost: () => {
      holdingPost = true;
    },
    landPost: (refused?: { status: number; detail: string }) => releasePost?.(refused),
    land: (late: RotationScanState) => release?.(late),
    set: (next: RotationScanState) => {
      current = next;
    },
    refuse: (status: number, detail: string | null) => {
      refusal = { status, detail };
    },
  };
}

const button = (name: string) => screen.getByRole<HTMLButtonElement>("button", { name });
const off = (element: HTMLElement) => element.getAttribute("aria-disabled") === "true";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("RotationScan", () => {
  it("starts a scan and shows its progress", async () => {
    const server = serve(ROTATION_IDLE);
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("Idle"));
    server.set({ ...ROTATION_IDLE, run: "one", state: "running", phase: "library", done: 3, total: 9, added: 2, unscored: 1 });
    fireEvent.click(button("Start rotation scan"));
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("running, the library"));
    expect(screen.getByTestId("rotation-done").textContent).toBe("3 of 9");
    expect(screen.getByTestId("rotation-counts").textContent).toBe("2 added, 0 updated, 0 kept, 1 unscored");
    expect(server.calls).toContain("POST /api/orientation/rotation");
    await waitFor(() => expect(off(button("Stop rotation scan"))).toBe(false));
    fireEvent.click(button("Stop rotation scan"));
    await waitFor(() => expect(server.calls).toContain("POST /api/orientation/rotation/stop"));
  });

  it("reads the suspects again for a scan that ended before Start answered", async () => {
    const server = serve(ROTATION_IDLE);
    const changed = vi.fn();
    render(<RotationScan onChanged={changed} />);
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("Idle"));
    server.set({ ...ROTATION_IDLE, run: "one", state: "finished", done: 2, total: 2, added: 1 });
    fireEvent.click(button("Start rotation scan"));
    await waitFor(() => expect(changed).toHaveBeenCalledWith("ended"));
    expect(changed).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["takes the message of a lost start away where the next read shows that the scan ran and ended", "lost", "ran", false],
    ["keeps the message of a lost start where the next read shows nothing new", "lost", "unchanged", true],
    ["keeps the message of a refused start where the next read shows that a scan ran and ended", "refused", "ran", true],
  ])("%s", async (_name, start, after, kept) => {
    const server = serve(ROTATION_IDLE);
    const changed = vi.fn();
    render(<RotationScan onChanged={changed} />);
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("Idle"));
    if (start === "lost") server.faults.startLost = true;
    else server.refuse(503, "The model file is missing");
    if (after === "ran") server.set({ ...ROTATION_IDLE, run: "one", state: "finished", done: 2, total: 2, added: 1 });
    const reads = () => server.calls.filter((call) => call.startsWith("GET")).length;
    const before = reads();
    fireEvent.click(button("Start rotation scan"));
    await waitFor(() => expect(reads()).toBeGreaterThan(before));
    await act(async () => {});
    expect(changed.mock.calls.length).toBe(after === "ran" ? 1 : 0);
    expect(screen.queryByTestId("rotation-request-error") !== null).toBe(kept);
  });

  describe("where Start is clicked before any read has succeeded", () => {
    const FINISHED: RotationScanState = { ...ROTATION_IDLE, run: "one", state: "finished", done: 2, total: 2, added: 1 };

    async function unread() {
      const server = serve(ROTATION_IDLE);
      const changed = vi.fn();
      server.faults.readFails = true;
      render(<RotationScan onChanged={changed} />);
      await waitFor(() => expect(screen.getByTestId("rotation-poll-error").textContent).toContain("502"));
      expect(screen.getByTestId("rotation-state").textContent).toBe("");
      return { server, changed };
    }

    it("reads the suspects again for a scan that ended before Start answered", async () => {
      const { server, changed } = await unread();
      server.set(FINISHED);
      fireEvent.click(button("Start rotation scan"));
      await waitFor(() => expect(changed).toHaveBeenCalledWith("ended"));
      server.faults.readFails = false;
      await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("finished"));
      expect(changed).toHaveBeenCalledTimes(1);
    });

    it.each(["refused as already running", "lost"])("reads the suspects again where the start was %s and the scan has ended by the next read", async (kind) => {
      const { server, changed } = await unread();
      server.faults.startLost = kind === "lost";
      server.refuse(409, "A rotation model scan is already running");
      server.faults.readFails = false;
      server.set(FINISHED);
      fireEvent.click(button("Start rotation scan"));
      await waitFor(() => expect(changed).toHaveBeenCalledWith("ended"));
      expect(changed).toHaveBeenCalledTimes(1);
      // With no read before the press, this one cannot show that the scan it names is the one sent.
      if (kind === "lost") expect(screen.getByTestId("rotation-request-error").textContent).toContain("Not known whether the rotation scan started");
    });

    it("reports no end where the start was refused", async () => {
      const { server, changed } = await unread();
      server.refuse(503, "The model file is missing");
      server.faults.readFails = false;
      server.set(FINISHED);
      fireEvent.click(button("Start rotation scan"));
      await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("finished"));
      expect(changed).not.toHaveBeenCalled();
    });
  });

  it("says that the schedule started a scan, and names no one for one a person started", async () => {
    serve({ ...ROTATION_IDLE, run: "one", state: "running", phase: "library", total: 9, started_by: "schedule" });
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("rotation-by").textContent).toBe("Started automatically"));
    cleanup();
    serve({ ...ROTATION_IDLE, run: "two", state: "running", phase: "library", total: 9, started_by: "person" });
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("running, the library"));
    expect(screen.queryByTestId("rotation-by")).toBeNull();
  });

  it("says where the model file is missing and offers no start", async () => {
    const unavailable = "The rotation model is unavailable, since IMMICHMERGE_ROTATION_MODEL is not set";
    serve({ ...ROTATION_IDLE, unavailable });
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("rotation-unavailable").textContent).toBe(unavailable));
    expect(off(button("Start rotation scan"))).toBe(true);
    expect(button("Start rotation scan").title).toBe(unavailable);
  });

});

describe("the rotation row's requests and reads", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("starts a scan with an empty body and shows its state, phase, progress, and counts", async () => {
    const server = serve(document());
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(server.calls).toEqual(["GET /api/orientation/rotation"]));
    expect(screen.queryByRole("button", { name: "Stop rotation scan" })).toBeNull();
    server.set(document({ state: "running", phase: "library", done: 40, total: 100, added: 3, updated: 1, kept: 2, unscored: 4 }));
    server.holdPost();
    fireEvent.click(button("Start rotation scan"));
    await act(async () => server.landPost());
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toContain("running, the library"));
    expect(screen.getByTestId("rotation-counts").textContent).toBe("3 added, 1 updated, 2 kept, 4 unscored");
    expect(server.calls).toContain("POST /api/orientation/rotation");
    expect(server.bodies).toEqual(["{}"]);
    await waitFor(() => expect(off(button("Stop rotation scan"))).toBe(false));
  });

  it("shows Starting and disables Start while a start is pending, so a second click sends nothing", async () => {
    const server = serve(document());
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(server.calls.length).toBe(1));
    server.holdPost();
    const region = screen.getByRole("status");
    fireEvent.click(button("Start rotation scan"));
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("Starting"));
    expect(screen.getByRole("status")).toBe(region);
    expect(off(button("Start rotation scan"))).toBe(true);
    fireEvent.click(button("Start rotation scan"));
    expect(server.bodies).toEqual(["{}"]);
    server.set(document({ state: "running", phase: "queued" }));
    await act(async () => server.landPost());
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).not.toBe("Starting"));
    expect(screen.getByRole("status")).toBe(region);
    expect(screen.getByTestId("rotation-state").textContent).toContain("running");
  });

  it("shows a scan a tick started as running at once where a start is refused with 409, and polls at the running cadence", async () => {
    const server = serve(document());
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(server.calls.length).toBe(1));
    server.set(document({ state: "running", phase: "library" }));
    server.refuse(409, "A rotation scan is already running");
    fireEvent.click(button("Start rotation scan"));
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toContain("running"));
    expect(button("Stop rotation scan")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    server.set(document({ state: "running", phase: "library", done: 3, total: 9 }));
    await act(() => vi.advanceTimersByTimeAsync(SCAN_POLL_MS + 10));
    expect(screen.getByTestId("rotation-progress").textContent).toContain("3 of 9");
  });

  it("keeps a failed stop's message across a poll that still shows the scan running", async () => {
    const server = serve(document({ state: "running", phase: "library" }));
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(off(button("Stop rotation scan"))).toBe(false));
    server.refuse(500, null);
    fireEvent.click(button("Stop rotation scan"));
    await waitFor(() => expect(screen.getByTestId("rotation-request-error").textContent).toBe("Stopping the rotation scan failed: The server answered HTTP 500"));
    await act(() => vi.advanceTimersByTimeAsync(SCAN_POLL_MS + 10));
    expect(screen.getByTestId("rotation-request-error").textContent).toBe("Stopping the rotation scan failed: The server answered HTTP 500");
    expect(off(button("Stop rotation scan"))).toBe(false);
  });

  it("treats a stop refused with 409 as no scan running, so a scan started later shows no Stopping", async () => {
    const server = serve(document({ state: "running", phase: "library" }));
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(off(button("Stop rotation scan"))).toBe(false));
    server.refuse(409, "No rotation scan is running");
    fireEvent.click(button("Stop rotation scan"));
    await waitFor(() => expect(server.bodies).toEqual(['{"run":"run-1"}']));
    server.set(document({ state: "running", phase: "queued" }));
    await act(() => vi.advanceTimersByTimeAsync(SCAN_POLL_MS + 10));
    expect(screen.getByTestId("rotation-state").textContent).toBe("running, queued photos");
    expect(screen.getByTestId("rotation-state").textContent).not.toBe("Stopping");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByTestId("rotation-request-note")).toBeNull();
    expect(off(button("Stop rotation scan"))).toBe(false);
  });

  it("stops a running scan", async () => {
    const server = serve(document({ state: "running", phase: "library" }));
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(off(button("Stop rotation scan"))).toBe(false));
    fireEvent.click(button("Stop rotation scan"));
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("Stopping"));
    expect(server.calls).toContain("POST /api/orientation/rotation/stop");
    expect(server.bodies).toEqual(['{"run":"run-1"}']);
    expect(off(button("Stop rotation scan"))).toBe(true);
    await act(() => vi.advanceTimersByTimeAsync(SCAN_POLL_MS));
    expect(screen.getByTestId("rotation-state").textContent).toBe("Stopping");
    server.set(document({ state: "stopped", phase: "library" }));
    await act(() => vi.advanceTimersByTimeAsync(SCAN_POLL_MS));
    expect(screen.getByTestId("rotation-state").textContent).not.toBe("Stopping");
    expect(screen.getByTestId("rotation-state").textContent).toContain("stopped");
    await act(() => vi.advanceTimersByTimeAsync(SETTLE_MS));
    expect(off(button("Start rotation scan"))).toBe(false);
  });

  it("shows no Stopping for a scan that started before any poll saw the stopped one end", async () => {
    const server = serve(document({ state: "running", phase: "library" }));
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(off(button("Stop rotation scan"))).toBe(false));
    fireEvent.click(button("Stop rotation scan"));
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("Stopping"));
    server.set(document({ run: "run-2", state: "running", phase: "queued" }));
    await act(() => vi.advanceTimersByTimeAsync(SCAN_POLL_MS + 10));
    expect(screen.getByTestId("rotation-state").textContent).toBe("running, queued photos");
    expect(off(button("Stop rotation scan"))).toBe(false);
  });

  it("ignores a poll answer that lands after a stop's answer", async () => {
    const server = serve(document({ state: "running", phase: "library" }));
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(off(button("Stop rotation scan"))).toBe(false));
    server.hold();
    await act(() => vi.advanceTimersByTimeAsync(SCAN_POLL_MS));
    fireEvent.click(button("Stop rotation scan"));
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("Stopping"));
    await act(async () => server.land(document({ state: "finished", phase: "library", done: 5, total: 5 })));
    await act(() => vi.advanceTimersByTimeAsync(10));
    expect(screen.getByTestId("rotation-state").textContent).toBe("Stopping");
    expect(off(button("Stop rotation scan"))).toBe(true);
    expect(screen.getByTestId("rotation-state").textContent).toBe("Stopping");
  });

  it("pauses polling while an action is pending, so a poll answer cannot land before the action's", async () => {
    const server = serve(document({ state: "running", phase: "library" }));
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(off(button("Stop rotation scan"))).toBe(false));
    server.hold();
    await act(() => vi.advanceTimersByTimeAsync(SCAN_POLL_MS));
    server.holdPost();
    fireEvent.click(button("Stop rotation scan"));
    await act(async () => server.land(document({ state: "finished", phase: "library", done: 5, total: 5 })));
    await act(() => vi.advanceTimersByTimeAsync(10));
    expect(screen.getByTestId("rotation-state").textContent).toBe("Stopping");
    await act(async () => server.landPost());
    expect(screen.getByTestId("rotation-state").textContent).toBe("Stopping");
  });

  it("sends no read while a start is pending, resumes after it, and fires no end after a refusal", async () => {
    const server = serve(document());
    const onChanged = vi.fn();
    render(<RotationScan onChanged={onChanged} />);
    await waitFor(() => expect(server.calls).toEqual(["GET /api/orientation/rotation"]));
    server.holdPost();
    fireEvent.click(button("Start rotation scan"));
    await act(() => vi.advanceTimersByTimeAsync(START_TIMEOUT_MS - 1000));
    expect(server.calls).toEqual(["GET /api/orientation/rotation", "POST /api/orientation/rotation"]);
    await act(async () => server.landPost({ status: 503, detail: "The admin API key is missing" }));
    await waitFor(() => expect(screen.getByTestId("rotation-request-error").textContent).toBe("Starting the rotation scan failed: The admin API key is missing"));
    await waitFor(() => expect(server.calls.filter((call) => call.startsWith("GET")).length).toBe(2));
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("polls while running, and refreshes the grid when the scan ends", async () => {
    const server = serve(document({ state: "running", phase: "library", done: 1, total: 10 }));
    const onChanged = vi.fn();
    render(<RotationScan onChanged={onChanged} />);
    await waitFor(() => expect(screen.getByTestId("rotation-progress")).toBeTruthy());
    server.set(document({ state: "running", phase: "library", done: 5, total: 10 }));
    await act(() => vi.advanceTimersByTimeAsync(SCAN_POLL_MS));
    expect(screen.getByTestId("rotation-progress").textContent).toContain("5 of 10");
    expect(onChanged.mock.calls.every(([kind]) => kind === "running")).toBe(true);
    server.set(document({ state: "finished", phase: "library", done: 10, total: 10, added: 2 }));
    await act(() => vi.advanceTimersByTimeAsync(SCAN_POLL_MS));
    expect(onChanged.mock.calls.filter(([kind]) => kind === "ended")).toHaveLength(1);
    const reads = server.calls.length;
    await act(() => vi.advanceTimersByTimeAsync(SCAN_POLL_MS * 5));
    expect(server.calls.length).toBe(reads);
    await act(() => vi.advanceTimersByTimeAsync(SCAN_IDLE_POLL_MS));
    expect(server.calls.length).toBe(reads + 1);
  });

  it("asks for a running refresh on every poll while a scan runs", async () => {
    serve(document({ state: "running", phase: "library", done: 1, total: 10 }));
    const onChanged = vi.fn();
    render(<RotationScan onChanged={onChanged} />);
    await waitFor(() => expect(screen.getByTestId("rotation-progress")).toBeTruthy());
    await act(() => vi.advanceTimersByTimeAsync(SCAN_POLL_MS * 3 + 10));
    expect(onChanged.mock.calls.length).toBeGreaterThanOrEqual(4);
    expect(onChanged.mock.calls.every(([kind]) => kind === "running")).toBe(true);
  });

  it("shows the reason of a refused start, which names what is missing", async () => {
    const server = serve(document());
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(server.calls.length).toBe(1));
    server.refuse(503, "The rotation model could not be loaded");
    fireEvent.click(button("Start rotation scan"));
    await waitFor(() => expect(screen.getByTestId("rotation-request-error").textContent).toBe("Starting the rotation scan failed: The rotation model could not be loaded"));
    expect(off(button("Start rotation scan"))).toBe(false);
    await act(() => vi.advanceTimersByTimeAsync(SCAN_IDLE_POLL_MS));
    expect(screen.getByTestId("rotation-request-error").textContent).toContain("could not be loaded");
    server.set(document({ state: "running", phase: "queued" }));
    await act(() => vi.advanceTimersByTimeAsync(SCAN_IDLE_POLL_MS));
    expect(screen.queryByTestId("rotation-request-error")).toBeNull();
  });
});
