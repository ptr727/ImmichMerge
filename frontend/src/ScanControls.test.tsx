import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import AutomaticScans from "./AutomaticScans";
import DuplicatesPage from "./DuplicatesPage";
import PhotoAnalysis from "./PhotoAnalysis";
import RotationScan from "./RotationScan";
import { SETTLE_MS } from "./ScanControls";
import { ANALYSIS_IDLE, FROM_APP, PROXY_REPLIES, ROTATION_IDLE, proxied, sizedObserver } from "./testStubs";
import type { RotationScanState } from "./types";
import { ACTION_TIMEOUT_MS, SCAN_POLL_MS, START_TIMEOUT_MS } from "./useScanPoll";

const IDLE: RotationScanState = ROTATION_IDLE;
const RUNNING: RotationScanState = { ...IDLE, run: "one", state: "running", phase: "library", done: 0, total: 1000, started_by: "person" };

function serve(initial: object) {
  const server = {
    document: initial,
    posts: [] as string[],
    bodies: [] as string[],
    signals: [] as AbortSignal[],
    refusal: null as { status: number; detail: string } | "lost" | "hung" | null,
    reads: "answered" as "answered" | "hung" | "lost",
    late: null as ((body: object) => void) | null,
  };
  const answer = (status: number, body: unknown) => Promise.resolve({ headers: FROM_APP, ok: status < 400, status, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      if (init?.method !== "POST") {
        if (url === "/api/analysis" && "queued" in server.document) return answer(200, ANALYSIS_IDLE);
        if (url.startsWith("/api/duplicates/queue")) return answer(200, { pairs: [] });
        if (server.reads === "hung") return new Promise(() => undefined);
        return server.reads === "lost" ? Promise.reject(new TypeError("Failed to fetch")) : answer(200, server.document);
      }
      server.posts.push(url);
      server.bodies.push(String(init.body));
      if (init.signal != null) server.signals.push(init.signal);
      if (server.refusal === "hung") {
        return new Promise((resolve) => {
          server.late = (body) => resolve(answer(200, body));
        });
      }
      if (server.refusal === "lost") return Promise.reject(new TypeError("Failed to fetch"));
      if (server.refusal !== null) return answer(server.refusal.status, { detail: server.refusal.detail });
      if (!url.endsWith("/stop")) server.document = RUNNING;
      return answer(200, server.document);
    }),
  );
  return server;
}

const DUPLICATES = { run: null, state: "idle", done: 0, total: 0, queued: 0, skipped: {}, error: null, started_at: null, ended_at: null, limit: 300, same: 0, different: 0, skip: 0, revised: 0, exportable: 0, waiting: 0 };
const SCHEDULE = { interval_hours: 6, next_run_at: null, running: false, last: null };

// Every row that has a button: what it draws, the document it reads, its press, and how long that press may take.
const ROWS = [
  ["rotation scan", () => <RotationScan onChanged={vi.fn()} />, ROTATION_IDLE, "Start rotation scan", START_TIMEOUT_MS],
  ["photo analysis", () => <PhotoAnalysis />, ANALYSIS_IDLE, "Start photo analysis", START_TIMEOUT_MS],
  ["duplicate search", () => <DuplicatesPage externalUrl={null} />, DUPLICATES, "Find pairs", START_TIMEOUT_MS],
  ["automatic scans", () => <AutomaticScans onChanged={vi.fn()} />, SCHEDULE, "Scan now", ACTION_TIMEOUT_MS],
] as const;

const button = () => screen.getByRole("button", { name: /(Start|Stop) rotation scan/ });
// The accessible name leaves out the other label, which the button holds unseen to keep its width.
const named = (name: "Start rotation scan" | "Stop rotation scan") => screen.queryByRole("button", { name }) !== null;
const off = () => button().getAttribute("aria-disabled") === "true";
const later = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.stubGlobal("ResizeObserver", sizedObserver(() => ({ width: 400, height: 300 })));
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function idle() {
  const server = serve(IDLE);
  render(<RotationScan onChanged={vi.fn()} />);
  await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("Idle"));
  return server;
}

async function running() {
  const server = serve(RUNNING);
  render(<RotationScan onChanged={vi.fn()} />);
  await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("running, the library"));
  await later(SETTLE_MS);
  return server;
}

describe("the scan row's button", () => {
  it("starts on a press, takes no second one at once, and stops on a later one, keeping the focus", async () => {
    const server = await idle();
    const own = button();
    own.focus();
    fireEvent.click(own);
    expect(off()).toBe(true);
    fireEvent.click(own);
    await waitFor(() => expect(named("Stop rotation scan")).toBe(true));
    fireEvent.click(own);
    expect(server.posts).toEqual(["/api/orientation/rotation"]);
    expect(off()).toBe(true);
    expect(own.title).toContain("only just changed");
    expect(screen.getByTestId("scan-spinner")).toBeTruthy();
    expect(screen.getByRole<HTMLProgressElement>("progressbar", { name: "Rotation scan progress" }).max).toBe(1000);
    await later(SETTLE_MS);
    expect(off()).toBe(false);
    fireEvent.click(own);
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("Stopping"));
    fireEvent.click(own);
    expect(server.posts).toEqual(["/api/orientation/rotation", "/api/orientation/rotation/stop"]);
    expect(button()).toBe(own);
    expect(document.activeElement).toBe(own);
  });

  it("does not repeat for a held key", async () => {
    await idle();
    expect(fireEvent.keyDown(button(), { key: "Enter", repeat: true })).toBe(false);
    expect(fireEvent.keyDown(button(), { key: " ", repeat: true })).toBe(false);
    expect(fireEvent.keyDown(button(), { key: "Enter" })).toBe(true);
    expect(fireEvent.keyDown(button(), { key: "Tab", repeat: true })).toBe(true);
    expect(fireEvent.keyDown(button(), { key: "PageDown", repeat: true })).toBe(true);
  });

  it("takes no second click of a double click on Stop, where the run ends at once", async () => {
    const server = await running();
    server.document = { ...IDLE, run: "one", state: "stopped" };
    fireEvent.click(button());
    await waitFor(() => expect(named("Start rotation scan")).toBe(true));
    await later(150);
    fireEvent.click(button());
    expect(server.posts).toEqual(["/api/orientation/rotation/stop"]);
  });

  it("takes no press as a poll turns it from Stop into Start, then takes one", async () => {
    const server = await running();
    server.document = { ...IDLE, run: "one", state: "finished" };
    await waitFor(() => expect(named("Start rotation scan")).toBe(true), { timeout: SCAN_POLL_MS * 2 });
    expect(off()).toBe(true);
    fireEvent.click(button());
    expect(server.posts).toEqual([]);
    await later(SETTLE_MS);
    fireEvent.click(button());
    expect(server.posts).toEqual(["/api/orientation/rotation"]);
  });

  it("names the run it shows in a stop", async () => {
    const server = await running();
    fireEvent.click(button());
    expect(server.bodies).toEqual([JSON.stringify({ run: "one" })]);
  });

  it("gives up a stop that gets no answer, reads again, and ignores the late answer", async () => {
    const server = await running();
    server.refusal = "hung";
    fireEvent.click(button());
    await later(ACTION_TIMEOUT_MS - 1000);
    expect(off()).toBe(true);
    await later(1000);
    expect(server.signals[0].aborted).toBe(true);
    await waitFor(() => expect(screen.getByTestId("rotation-request-error").textContent).toBe("Not known whether the stop arrived: the server did not answer."));
    expect(off()).toBe(false);
    expect(named("Stop rotation scan")).toBe(true);
    await act(async () => server.late?.(RUNNING));
    expect(screen.getByTestId("rotation-state").textContent).toBe("running, the library");
    server.document = { ...IDLE, run: "one", state: "stopped" };
    await later(SCAN_POLL_MS);
    expect(screen.getByTestId("rotation-state").textContent).toBe("stopped");
    expect(screen.queryByTestId("rotation-request-error")).toBeNull();
  });

  it("gives up a start that gets no answer, and follows what the next read says", async () => {
    const server = await idle();
    server.refusal = "hung";
    fireEvent.click(button());
    server.document = RUNNING;
    await later(START_TIMEOUT_MS);
    await waitFor(() => expect(named("Stop rotation scan")).toBe(true));
    expect(screen.getByTestId("rotation-state").textContent).toBe("running, the library");
    expect(screen.queryByTestId("rotation-request-error")).toBeNull();
    await act(async () => server.late?.(IDLE));
    expect(screen.getByTestId("rotation-state").textContent).toBe("running, the library");
  });

  it.each(ROWS)("gives up a press on the %s row that gets no answer, and keeps saying so", async (_row, draw, document, name, limit) => {
    const server = serve(document);
    render(draw());
    const own = await screen.findByRole("button", { name });
    await waitFor(() => expect(own.getAttribute("aria-disabled")).toBe("false"));
    server.refusal = "hung";
    fireEvent.click(own);
    await later(limit - 1000);
    expect(own.getAttribute("aria-disabled")).toBe("true");
    expect(screen.queryByText(/did not answer/)).toBeNull();
    await later(1000);
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("the server did not answer"));
    expect(server.signals[0].aborted).toBe(true);
    await later(SCAN_POLL_MS);
    await later(SCAN_POLL_MS);
    expect(own.getAttribute("aria-disabled")).toBe("false");
    expect(screen.getByRole("alert").textContent).toContain("the server did not answer");
  });

  it.each(ROWS)("notes why a press on the %s row was refused with 409", async (_row, draw, document, name) => {
    const server = serve(document);
    render(draw());
    const own = await screen.findByRole("button", { name });
    await waitFor(() => expect(own.getAttribute("aria-disabled")).toBe("false"));
    server.refusal = { status: 409, detail: "Something else is running" };
    server.reads = "hung";
    fireEvent.click(own);
    await waitFor(() => expect(screen.getByText("Something else is running")).toBeTruthy());
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("fails a read that never answers, so the estimate goes and the error shows, and reads again", async () => {
    const server = await running();
    await timed(server, RUNNING);
    expect(screen.queryByTestId("rotation-left")).not.toBeNull();
    server.reads = "hung";
    await later(SCAN_POLL_MS);
    await later(ACTION_TIMEOUT_MS);
    expect(screen.getByTestId("rotation-poll-error").textContent).toBe("the server did not answer");
    expect(screen.queryByTestId("rotation-left")).toBeNull();
    server.reads = "answered";
    await later(SCAN_POLL_MS);
    expect(screen.queryByTestId("rotation-poll-error")).toBeNull();
  });

  it.each(PROXY_REPLIES)("says after %s that a start and a stop are not known to have arrived", async (_name, reply, reason) => {
    await idle();
    const stub = proxied((_url, init) => init?.method === "POST", reply);
    const read = () => stub.mock.calls.filter(([, init]) => init?.method !== "POST").length;
    const before = read();
    fireEvent.click(button());
    await waitFor(() => expect(screen.getByTestId("rotation-request-error").textContent).toBe(`Not known whether the rotation scan started: ${reason}.`));
    await waitFor(() => expect(read()).toBeGreaterThan(before));
    cleanup();
    await running();
    proxied((_url, init) => init?.method === "POST", reply);
    fireEvent.click(button());
    await waitFor(() => expect(screen.getByTestId("rotation-request-error").textContent).toBe(`Not known whether the stop arrived: ${reason}.`));
  });

  it("shows why a start was lost and gives the button back", async () => {
    const server = await idle();
    server.refusal = "lost";
    fireEvent.click(button());
    await waitFor(() => expect(screen.getByTestId("rotation-request-error").textContent).toBe("Not known whether the rotation scan started: the server did not answer."));
    expect(named("Start rotation scan")).toBe(true);
    expect(off()).toBe(false);
  });

  it("shows why a stop was lost and gives the button back", async () => {
    const server = await running();
    server.refusal = "lost";
    fireEvent.click(button());
    await waitFor(() => expect(screen.getByTestId("rotation-request-error").textContent).toBe("Not known whether the stop arrived: the server did not answer."));
    expect(named("Stop rotation scan")).toBe(true);
    expect(off()).toBe(false);
  });

  it.each([
    ["Start rotation scan", IDLE, "A rotation scan is already running", RUNNING],
    ["Stop rotation scan", RUNNING, "No rotation scan is running", { ...IDLE, run: "one", state: "finished" }],
  ] as const)("notes why a press of %s was refused, with no alert, until the next read", async (name, first, why, then) => {
    const server = serve(first);
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(named(name)).toBe(true));
    await later(SETTLE_MS);
    server.refusal = { status: 409, detail: why };
    server.reads = "hung";
    fireEvent.click(button());
    await waitFor(() => expect(screen.getByTestId("rotation-request-note").textContent).toBe(why));
    expect(screen.queryByRole("alert")).toBeNull();
    cleanup();
    server.reads = "answered";
    server.refusal = null;
    server.document = first;
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(named(name)).toBe(true));
    await later(SETTLE_MS);
    server.refusal = { status: 409, detail: why };
    server.document = then;
    fireEvent.click(button());
    await later(SCAN_POLL_MS);
    // The poll loop that the refusal restarts is set up as the first wait ends.
    await later(SCAN_POLL_MS);
    expect(server.posts).toHaveLength(2);
    expect(screen.queryByTestId("rotation-request-note")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps the note of a stop refused for another run for as long as that run is read running", async () => {
    const server = await running();
    server.refusal = { status: 409, detail: "Another rotation scan is running" };
    server.document = { ...RUNNING, run: "two" };
    fireEvent.click(button());
    await later(SCAN_POLL_MS);
    // The poll loop that the refusal restarts is set up as the first wait ends.
    await later(SCAN_POLL_MS);
    expect(screen.getByTestId("rotation-state").textContent).toBe("running, the library");
    expect(screen.getByTestId("rotation-request-note").textContent).toBe("Another rotation scan is running");
    server.document = { ...IDLE, run: "two", state: "finished" };
    await later(SCAN_POLL_MS);
    expect(screen.queryByTestId("rotation-request-note")).toBeNull();
  });
});

async function timed(server: ReturnType<typeof serve>, document: object) {
  for (let poll = 1; poll <= 15; poll += 1) {
    server.document = { ...document, done: poll * 2 };
    await later(SCAN_POLL_MS);
  }
}

describe("the scan row's time left", () => {
  it("goes while the stop is being finished", async () => {
    const server = await running();
    await timed(server, RUNNING);
    expect(screen.queryByTestId("rotation-left")).not.toBeNull();
    fireEvent.click(button());
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("Stopping"));
    expect(screen.queryByTestId("rotation-left")).toBeNull();
  });

  it("goes while the polls fail", async () => {
    const server = await running();
    await timed(server, RUNNING);
    expect(screen.queryByTestId("rotation-left")).not.toBeNull();
    server.reads = "lost";
    await later(SCAN_POLL_MS);
    expect(screen.getByTestId("rotation-poll-error")).toBeTruthy();
    expect(screen.queryByTestId("rotation-left")).toBeNull();
  });

  it("shows for the photo analysis", async () => {
    const document = { ...ANALYSIS_IDLE, run: "one", state: "running", total: 1000 };
    const server = serve(document);
    render(<PhotoAnalysis />);
    await waitFor(() => expect(screen.getByTestId("analysis-state").textContent).toBe("Running"));
    await timed(server, document);
    expect(screen.getByTestId("analysis-left").textContent).toBe("about 15 minutes left");
  });
});

describe("the scan row's words", () => {
  it("shows a scan that was running as the page opened, who started it, and its time left", async () => {
    const server = serve({ ...RUNNING, started_by: "schedule" });
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("rotation-by").textContent).toBe("Started automatically"));
    expect(named("Stop rotation scan")).toBe(true);
    expect(screen.getByTestId("scan-spinner")).toBeTruthy();
    expect(screen.queryByTestId("rotation-left")).toBeNull();
    for (let poll = 1; poll <= 15; poll += 1) {
      server.document = { ...RUNNING, started_by: "schedule", done: poll * 2 };
      await later(SCAN_POLL_MS);
    }
    expect(screen.getByTestId("rotation-left").textContent).toBe("about 15 minutes left");
  });

  it("names no one for a scan a person started", async () => {
    serve(RUNNING);
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("running, the library"));
    expect(screen.queryByTestId("rotation-by")).toBeNull();
  });

  it.each(["finished", "stopped", "failed"] as const)("says how long ago a %s run ended", async (state) => {
    const ended = new Date(Date.now() - 12.5 * 60_000).toISOString();
    serve({ ...IDLE, run: "one", state, ended_at: ended, error: state === "failed" ? "Immich failed" : null });
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("rotation-ended").textContent).toBe("12 minutes ago"));
    expect(screen.getByTestId("rotation-state").textContent).toBe(state);
    expect(screen.queryByTestId("scan-spinner")).toBeNull();
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  it("shows a finished scan with no alert, and a failed one with an alert", async () => {
    serve({ ...IDLE, run: "one", state: "finished" });
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("finished"));
    expect(screen.queryByRole("alert")).toBeNull();
    cleanup();
    serve({ ...ROTATION_IDLE, run: "two", state: "failed", error: "Immich failed: refused" });
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe("Immich failed: refused"));
  });
});
