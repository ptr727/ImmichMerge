import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ClipScan, { CLIP_REMEDY } from "./ClipScan";
import { SETTLE_MS } from "./ScanControls";
import type { ClipScanState } from "./types";
import { ACTION_TIMEOUT_MS, SCAN_IDLE_POLL_MS as CLIP_IDLE_POLL_MS, SCAN_POLL_MS as CLIP_POLL_MS } from "./useScanPoll";

function document(patch: Partial<ClipScanState> = {}): ClipScanState {
  return {
    run: patch.state === undefined || patch.state === "idle" ? null : "run-1",
    state: "idle",
    phase: null,
    done: 0,
    total: 0,
    added: 0,
    updated: 0,
    kept: 0,
    unscored: 0,
    error: null,
    note: null,
    started_at: null,
    ended_at: null,
    started_by: null,
    classifier: null,
    model_check: null,
    ...patch,
  };
}

const PASSED = { answers: 20, median_cosine: 0.995, below_floor_share: 0 };

function serve(initial: ClipScanState) {
  let current = initial;
  let refusal: { status: number; detail: string | null } | null = null;
  const calls: string[] = [];
  const bodies: string[] = [];
  let holding = false;
  let holdingPost = false;
  let releasePost: ((refused?: { status: number; detail: string }) => void) | null = null;
  let release: ((late: ClipScanState) => void) | null = null;
  const answer = (status: number, body: unknown) => Promise.resolve({ ok: status < 400, status, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      calls.push(`${method} ${url}`);
      if (method === "POST") bodies.push(String(init?.body));
      if (method === "POST" && holdingPost) {
        holdingPost = false;
        return new Promise((resolve) => {
          releasePost = (refused) => resolve(refused === undefined ? answer(200, document({ state: "running", phase: "checking" })) : answer(refused.status, { detail: refused.detail }));
        });
      }
      if (method === "POST" && refusal !== null) {
        if (refusal.detail !== null) return answer(refusal.status, { detail: refusal.detail });
        return Promise.resolve({ ok: false, status: refusal.status, text: () => Promise.resolve("Internal Server Error") });
      }
      if (method === "POST" && !url.endsWith("/stop")) {
        current = { ...current, state: "running", phase: current.phase ?? "checking" };
        return answer(200, document({ state: "running", phase: "checking" }));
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
    hold: () => {
      holding = true;
    },
    holdPost: () => {
      holdingPost = true;
    },
    landPost: (refused?: { status: number; detail: string }) => releasePost?.(refused),
    land: (late: ClipScanState) => release?.(late),
    set: (next: ClipScanState) => {
      current = next;
    },
    refuse: (status: number, detail: string | null) => {
      refusal = { status, detail };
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

const button = (name: string) => screen.getByRole("button", { name }) as HTMLButtonElement;
const off = (element: HTMLElement) => element.getAttribute("aria-disabled") === "true";

describe("ClipScan", () => {
  it("starts a scan with an empty body and shows its state, phase, progress, and counts", async () => {
    const server = serve(document());
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(server.calls).toEqual(["GET /api/orientation/clip"]));
    expect(screen.queryByRole("button", { name: "Stop CLIP scan" })).toBeNull();
    server.set(document({ state: "running", phase: "confirming", done: 40, total: 100, added: 3, updated: 1, kept: 2, unscored: 4, model_check: PASSED }));
    fireEvent.click(button("Start CLIP scan"));
    await waitFor(() => expect(screen.getByTestId("clip-state").textContent).toContain("running, confirming"));
    expect(screen.getByTestId("clip-counts").textContent).toBe("3 added, 1 updated, 2 kept, 4 unscored");
    expect(server.calls).toContain("POST /api/orientation/clip");
    expect(server.bodies).toEqual(["{}"]);
    await waitFor(() => expect(off(button("Stop CLIP scan"))).toBe(false));
  });

  it("shows Starting and disables Start while a start is pending, so a second click sends nothing", async () => {
    const server = serve(document());
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(server.calls.length).toBe(1));
    server.holdPost();
    const region = screen.getByRole("status");
    fireEvent.click(button("Start CLIP scan"));
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("Starting"));
    expect(screen.getByRole("status")).toBe(region);
    expect(off(button("Start CLIP scan"))).toBe(true);
    fireEvent.click(button("Start CLIP scan"));
    expect(server.bodies).toEqual(["{}"]);
    server.set(document({ state: "running", phase: "checking" }));
    await act(async () => server.landPost());
    await waitFor(() => expect(screen.getByTestId("clip-state").textContent).not.toBe("Starting"));
    expect(screen.getByRole("status")).toBe(region);
    expect(screen.getByTestId("clip-state").textContent).toContain("running");
  });

  it("shows a scan a tick started as running at once where a start is refused with 409, and polls at the running cadence", async () => {
    const server = serve(document());
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(server.calls.length).toBe(1));
    server.set(document({ state: "running", phase: "training", model_check: PASSED }));
    server.refuse(409, "A CLIP scan is already running");
    fireEvent.click(button("Start CLIP scan"));
    await waitFor(() => expect(screen.getByTestId("clip-state").textContent).toContain("running"));
    expect(button("Stop CLIP scan")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    server.set(document({ state: "running", phase: "scoring", done: 3, total: 9, model_check: PASSED }));
    await act(() => vi.advanceTimersByTimeAsync(CLIP_POLL_MS + 10));
    expect(screen.getByTestId("clip-progress").textContent).toContain("3 of 9");
  });

  it("keeps a failed stop's message across a poll that still shows the scan running", async () => {
    const server = serve(document({ state: "running", phase: "training", model_check: PASSED }));
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(off(button("Stop CLIP scan"))).toBe(false));
    server.refuse(500, null);
    fireEvent.click(button("Stop CLIP scan"));
    await waitFor(() => expect(screen.getByTestId("clip-request-error").textContent).toBe("Stopping the CLIP scan failed: The server answered HTTP 500"));
    await act(() => vi.advanceTimersByTimeAsync(CLIP_POLL_MS + 10));
    expect(screen.getByTestId("clip-request-error").textContent).toBe("Stopping the CLIP scan failed: The server answered HTTP 500");
    expect(off(button("Stop CLIP scan"))).toBe(false);
  });

  it("treats a stop refused with 409 as no scan running, so a scan started later shows no Stopping", async () => {
    const server = serve(document({ state: "running", phase: "training", model_check: PASSED }));
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(off(button("Stop CLIP scan"))).toBe(false));
    server.refuse(409, "No CLIP scan is running");
    fireEvent.click(button("Stop CLIP scan"));
    await waitFor(() => expect(server.bodies).toEqual(['{"run":"run-1"}']));
    server.set(document({ state: "running", phase: "checking" }));
    await act(() => vi.advanceTimersByTimeAsync(CLIP_POLL_MS + 10));
    expect(screen.getByTestId("clip-state").textContent).toBe("running, checking");
    expect(screen.getByTestId("clip-state").textContent).not.toBe("Stopping");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByTestId("clip-request-note")).toBeNull();
    expect(off(button("Stop CLIP scan"))).toBe(false);
  });

  it("stops a running scan", async () => {
    const server = serve(document({ state: "running", phase: "training", model_check: PASSED }));
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(off(button("Stop CLIP scan"))).toBe(false));
    fireEvent.click(button("Stop CLIP scan"));
    await waitFor(() => expect(screen.getByTestId("clip-state").textContent).toBe("Stopping"));
    expect(server.calls).toContain("POST /api/orientation/clip/stop");
    expect(server.bodies).toEqual(['{"run":"run-1"}']);
    expect(off(button("Stop CLIP scan"))).toBe(true);
    await act(() => vi.advanceTimersByTimeAsync(CLIP_POLL_MS));
    expect(screen.getByTestId("clip-state").textContent).toBe("Stopping");
    server.set(document({ state: "stopped", phase: "training", model_check: PASSED }));
    await act(() => vi.advanceTimersByTimeAsync(CLIP_POLL_MS));
    expect(screen.getByTestId("clip-state").textContent).not.toBe("Stopping");
    expect(screen.getByTestId("clip-state").textContent).toContain("stopped");
    await act(() => vi.advanceTimersByTimeAsync(SETTLE_MS));
    expect(off(button("Start CLIP scan"))).toBe(false);
  });

  it("shows no Stopping for a scan that started before any poll saw the stopped one end", async () => {
    const server = serve(document({ state: "running", phase: "training", model_check: PASSED }));
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(off(button("Stop CLIP scan"))).toBe(false));
    fireEvent.click(button("Stop CLIP scan"));
    await waitFor(() => expect(screen.getByTestId("clip-state").textContent).toBe("Stopping"));
    server.set(document({ run: "run-2", state: "running", phase: "checking" }));
    await act(() => vi.advanceTimersByTimeAsync(CLIP_POLL_MS + 10));
    expect(screen.getByTestId("clip-state").textContent).toBe("running, checking");
    expect(off(button("Stop CLIP scan"))).toBe(false);
  });

  it("ignores a poll answer that lands after a stop's answer", async () => {
    const server = serve(document({ state: "running", phase: "training", model_check: PASSED }));
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(off(button("Stop CLIP scan"))).toBe(false));
    server.hold();
    await act(() => vi.advanceTimersByTimeAsync(CLIP_POLL_MS));
    fireEvent.click(button("Stop CLIP scan"));
    await waitFor(() => expect(screen.getByTestId("clip-state").textContent).toBe("Stopping"));
    await act(async () => server.land(document({ state: "finished", phase: "confirming", done: 5, total: 5, model_check: PASSED })));
    await act(() => vi.advanceTimersByTimeAsync(10));
    expect(screen.getByTestId("clip-state").textContent).toBe("Stopping");
    expect(off(button("Stop CLIP scan"))).toBe(true);
    expect(screen.getByTestId("clip-state").textContent).toBe("Stopping");
  });

  it("pauses polling while an action is pending, so a poll answer cannot land before the action's", async () => {
    const server = serve(document({ state: "running", phase: "training", model_check: PASSED }));
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(off(button("Stop CLIP scan"))).toBe(false));
    server.hold();
    await act(() => vi.advanceTimersByTimeAsync(CLIP_POLL_MS));
    server.holdPost();
    fireEvent.click(button("Stop CLIP scan"));
    await act(async () => server.land(document({ state: "finished", phase: "confirming", done: 5, total: 5, model_check: PASSED })));
    await act(() => vi.advanceTimersByTimeAsync(10));
    expect(screen.getByTestId("clip-state").textContent).toBe("Stopping");
    await act(async () => server.landPost());
    expect(screen.getByTestId("clip-state").textContent).toBe("Stopping");
  });

  it("sends no read while a start is pending, resumes after it, and fires no end after a refusal", async () => {
    const server = serve(document());
    const onChanged = vi.fn();
    render(<ClipScan onChanged={onChanged} />);
    await waitFor(() => expect(server.calls).toEqual(["GET /api/orientation/clip"]));
    server.holdPost();
    fireEvent.click(button("Start CLIP scan"));
    await act(() => vi.advanceTimersByTimeAsync(ACTION_TIMEOUT_MS - 1000));
    expect(server.calls).toEqual(["GET /api/orientation/clip", "POST /api/orientation/clip"]);
    await act(async () => server.landPost({ status: 503, detail: "The admin API key is missing" }));
    await waitFor(() => expect(screen.getByTestId("clip-request-error").textContent).toBe("Starting the CLIP scan failed: The admin API key is missing"));
    await waitFor(() => expect(server.calls.filter((call) => call.startsWith("GET")).length).toBe(2));
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("polls while running, and refreshes the grid when the scan ends", async () => {
    const server = serve(document({ state: "running", phase: "scoring", done: 1, total: 10, model_check: PASSED }));
    const onChanged = vi.fn();
    render(<ClipScan onChanged={onChanged} />);
    await waitFor(() => expect(screen.getByTestId("clip-progress")).toBeTruthy());
    server.set(document({ state: "running", phase: "scoring", done: 5, total: 10, model_check: PASSED }));
    await act(() => vi.advanceTimersByTimeAsync(CLIP_POLL_MS));
    expect(screen.getByTestId("clip-progress").textContent).toContain("5 of 10");
    expect(onChanged.mock.calls.every(([kind]) => kind === "running")).toBe(true);
    server.set(document({ state: "finished", phase: "confirming", done: 10, total: 10, added: 2, model_check: PASSED }));
    await act(() => vi.advanceTimersByTimeAsync(CLIP_POLL_MS));
    expect(onChanged.mock.calls.filter(([kind]) => kind === "ended")).toHaveLength(1);
    const reads = server.calls.length;
    await act(() => vi.advanceTimersByTimeAsync(CLIP_POLL_MS * 5));
    expect(server.calls.length).toBe(reads);
    await act(() => vi.advanceTimersByTimeAsync(CLIP_IDLE_POLL_MS));
    expect(server.calls.length).toBe(reads + 1);
  });

  it("asks for a running refresh on every poll while a scan runs", async () => {
    serve(document({ state: "running", phase: "scoring", done: 1, total: 10, model_check: PASSED }));
    const onChanged = vi.fn();
    render(<ClipScan onChanged={onChanged} />);
    await waitFor(() => expect(screen.getByTestId("clip-progress")).toBeTruthy());
    await act(() => vi.advanceTimersByTimeAsync(CLIP_POLL_MS * 3 + 10));
    expect(onChanged.mock.calls.length).toBeGreaterThanOrEqual(4);
    expect(onChanged.mock.calls.every(([kind]) => kind === "running")).toBe(true);
  });

  it("shows the stored classifier accuracy on an idle document", async () => {
    serve(document({ classifier: { model: "ViT-B-32__openai", version: "v2.1.0", holdout_accuracy: 0.9876 } }));
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("clip-classifier").textContent).toBe("Classifier ViT-B-32__openai, trained under Immich v2.1.0, held-out accuracy 98.8%"));
    expect(screen.queryByTestId("clip-progress")).toBeNull();
    expect(screen.getByTestId("clip-state").textContent).toBe("Idle");
  });

  it("shows the reason of a refused start, which names what is missing", async () => {
    const server = serve(document());
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(server.calls.length).toBe(1));
    server.refuse(503, "The CLIP scan needs the admin API key with adminConfig.read");
    fireEvent.click(button("Start CLIP scan"));
    await waitFor(() => expect(screen.getByTestId("clip-request-error").textContent).toBe("Starting the CLIP scan failed: The CLIP scan needs the admin API key with adminConfig.read"));
    expect(off(button("Start CLIP scan"))).toBe(false);
    await act(() => vi.advanceTimersByTimeAsync(CLIP_IDLE_POLL_MS));
    expect(screen.getByTestId("clip-request-error").textContent).toContain("adminConfig.read");
    server.set(document({ state: "running", phase: "checking" }));
    await act(() => vi.advanceTimersByTimeAsync(CLIP_IDLE_POLL_MS));
    expect(screen.queryByTestId("clip-request-error")).toBeNull();
  });

  it("shows the remedy where some checked assets fall below the floor, even on a scan that passed", async () => {
    serve(document({ state: "finished", phase: "confirming", done: 20, total: 20, model_check: { answers: 20, median_cosine: 0.995, below_floor_share: 0.15 } }));
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("clip-below-floor").textContent).toContain("15.0%"));
    expect(screen.getByTestId("clip-remedy").textContent).toBe(CLIP_REMEDY);
    expect(CLIP_REMEDY).toContain("running smart search again on all assets");
    expect(screen.getByTestId("clip-scan").textContent?.split("smart search again").length).toBe(2);
  });

  it("shows no remedy where no checked asset falls below the floor", async () => {
    serve(document({ state: "finished", phase: "confirming", done: 20, total: 20, model_check: { answers: 20, median_cosine: 1, below_floor_share: 0 } }));
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("clip-progress")).toBeTruthy());
    expect(screen.queryByTestId("clip-remedy")).toBeNull();
    expect(screen.queryByTestId("clip-below-floor")).toBeNull();
  });

  it("shows the remedy twice on a failed mismatch, once in the error and once beside the share", async () => {
    const error = "Model mismatch: the median cosine is 0.500, below 0.98. Run smart search again on all assets in Immich to renew the stored embeddings.";
    serve(document({ state: "failed", phase: "checking", done: 20, total: 20, error, model_check: { answers: 20, median_cosine: 0.5, below_floor_share: 0.6 } }));
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("clip-error").textContent).toBe(error));
    expect(screen.getByTestId("clip-below-floor").textContent).toContain("60.0%");
    expect(screen.getByTestId("clip-state").textContent).toBe("failed");
    expect(screen.getByTestId("clip-done").textContent).toBe("20 of 20");
    expect(screen.getByRole("status").textContent).toBe("failed");
    expect(screen.getByTestId("clip-remedy").textContent).toBe(CLIP_REMEDY);
    expect(screen.getByTestId("clip-scan").textContent?.split("smart search again").length).toBe(3);
  });

  it("shows the remedy once on a scan that failed in the check, where its error does not name it", async () => {
    serve(document({ state: "failed", phase: "checking", done: 2, total: 5, error: "The machine-learning service failed: timed out", model_check: { answers: 20, median_cosine: 0.99, below_floor_share: 0.05 } }));
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("clip-error").textContent).toBe("The machine-learning service failed: timed out"));
    expect(screen.getByTestId("clip-done").textContent).toBe("2 of 5");
    expect(screen.getByTestId("clip-remedy").textContent).toBe(CLIP_REMEDY);
    expect(screen.getByTestId("clip-scan").textContent?.split("smart search again").length).toBe(2);
  });

  it("shows the remedy once on a scan that failed in training, where its error does not name it", async () => {
    serve(document({ state: "failed", phase: "training", error: "Immich failed: HTTP 500", model_check: { answers: 20, median_cosine: 0.99, below_floor_share: 0.05 } }));
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("clip-error").textContent).toBe("Immich failed: HTTP 500"));
    expect(screen.getByTestId("clip-remedy").textContent).toBe(CLIP_REMEDY);
    expect(screen.getByTestId("clip-scan").textContent?.split("smart search again").length).toBe(2);
  });

  it("shows a finished scan's error as a plain note, and a failed scan's as an alert", async () => {
    serve(document({ state: "finished", phase: "checking", note: "Nothing to score" }));
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("clip-note").textContent).toBe("Nothing to score"));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByTestId("clip-error")).toBeNull();
    cleanup();
    serve(document({ state: "failed", phase: "checking", error: "Immich answered HTTP 500" }));
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe("Immich answered HTTP 500"));
    expect(screen.queryByTestId("clip-note")).toBeNull();
  });
});
