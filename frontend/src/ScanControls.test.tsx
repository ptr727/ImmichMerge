import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ClipScan from "./ClipScan";
import RotationScan from "./RotationScan";
import { SETTLE_MS } from "./ScanControls";
import { ROTATION_IDLE } from "./testStubs";
import type { ClipScanState } from "./types";
import { SCAN_POLL_MS } from "./useScanPoll";

const IDLE: ClipScanState = {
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
  note: null,
  started_at: null,
  ended_at: null,
  started_by: null,
  classifier: null,
  model_check: null,
};
const RUNNING: ClipScanState = { ...IDLE, run: "one", state: "running", phase: "scoring", done: 0, total: 1000, started_by: "person" };

function serve(initial: object) {
  const server = { document: initial, posts: [] as string[], refusal: null as { status: number; detail: string } | "lost" | null };
  const answer = (status: number, body: unknown) => Promise.resolve({ ok: status < 400, status, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      if (init?.method !== "POST") return answer(200, server.document);
      server.posts.push(url);
      if (server.refusal === "lost") return Promise.reject(new TypeError("Failed to fetch"));
      if (server.refusal !== null) return answer(server.refusal.status, { detail: server.refusal.detail });
      if (!url.endsWith("/stop")) server.document = RUNNING;
      return answer(200, server.document);
    }),
  );
  return server;
}

const button = () => screen.getByRole("button", { name: /(Start|Stop) CLIP scan/ });
const off = () => button().getAttribute("aria-disabled") === "true";
const later = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function idle() {
  const server = serve(IDLE);
  render(<ClipScan onChanged={vi.fn()} />);
  await waitFor(() => expect(screen.getByTestId("clip-state").textContent).toBe("Idle"));
  return server;
}

describe("the scan row's button", () => {
  it("starts on a press, takes no second one at once, and stops on a later one, keeping the focus", async () => {
    const server = await idle();
    const own = button();
    own.focus();
    fireEvent.click(own);
    // While the start is pending a press does nothing.
    expect(off()).toBe(true);
    fireEvent.click(own);
    await waitFor(() => expect(own.textContent).toContain("Stop CLIP scan"));
    // The second click of a double click lands on Stop.
    fireEvent.click(own);
    expect(server.posts).toEqual(["/api/orientation/clip"]);
    expect(off()).toBe(true);
    expect(own.title).toContain("only just started");
    expect(screen.getByTestId("scan-spinner")).toBeTruthy();
    expect(screen.getByRole<HTMLProgressElement>("progressbar", { name: "CLIP scan progress" }).max).toBe(1000);
    await later(SETTLE_MS);
    expect(off()).toBe(false);
    fireEvent.click(own);
    await waitFor(() => expect(screen.getByTestId("clip-state").textContent).toBe("Stopping"));
    fireEvent.click(own);
    expect(server.posts).toEqual(["/api/orientation/clip", "/api/orientation/clip/stop"]);
    expect(button()).toBe(own);
    expect(document.activeElement).toBe(own);
  });

  it("does not repeat for a held key", async () => {
    await idle();
    expect(fireEvent.keyDown(button(), { key: "Enter", repeat: true })).toBe(false);
    expect(fireEvent.keyDown(button(), { key: " ", repeat: true })).toBe(false);
    expect(fireEvent.keyDown(button(), { key: "Enter" })).toBe(true);
  });

  it.each([
    [{ status: 409, detail: "A CLIP scan is already running" }, "A CLIP scan is already running"],
    ["lost", "Failed to fetch"],
  ] as const)("shows why a start was refused and gives the button back: %o", async (refusal, why) => {
    const server = await idle();
    server.refusal = refusal;
    fireEvent.click(button());
    await waitFor(() => expect(screen.getByTestId("clip-request-error").textContent).toContain(why));
    await waitFor(() => expect(off()).toBe(false));
    expect(button().textContent).toContain("Start CLIP scan");
  });

  it.each([
    [{ status: 409, detail: "No CLIP scan is running" }, "No CLIP scan is running"],
    ["lost", "Failed to fetch"],
  ] as const)("shows why a stop was refused and gives the button back: %o", async (refusal, why) => {
    const server = serve(RUNNING);
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("clip-state").textContent).toBe("running, scoring"));
    await later(SETTLE_MS);
    server.refusal = refusal;
    fireEvent.click(button());
    await waitFor(() => expect(screen.getByTestId("clip-request-error").textContent).toContain(why));
    await waitFor(() => expect(off()).toBe(false));
    expect(button().textContent).toContain("Stop CLIP scan");
  });
});

describe("the scan row's words", () => {
  it("shows a scan that was running as the page opened, who started it, and its time left", async () => {
    const server = serve({ ...RUNNING, started_by: "schedule" });
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("clip-by").textContent).toBe("Started automatically"));
    expect(button().textContent).toContain("Stop CLIP scan");
    expect(screen.getByTestId("scan-spinner")).toBeTruthy();
    expect(screen.queryByTestId("clip-left")).toBeNull();
    for (let poll = 1; poll <= 15; poll += 1) {
      server.document = { ...RUNNING, started_by: "schedule", done: poll * 2 };
      await later(SCAN_POLL_MS);
    }
    expect(screen.getByTestId("clip-left").textContent).toBe("about 15 minutes left in this step");
  });

  it("names no one for a scan a person started", async () => {
    serve(RUNNING);
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("clip-state").textContent).toBe("running, scoring"));
    expect(screen.queryByTestId("clip-by")).toBeNull();
  });

  it.each(["finished", "stopped", "failed"] as const)("says how long ago a %s run ended", async (state) => {
    const ended = new Date(Date.now() - 12.5 * 60_000).toISOString();
    serve({ ...IDLE, run: "one", state, ended_at: ended, error: state === "failed" ? "Immich failed" : null });
    render(<ClipScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("clip-ended").textContent).toBe("12 minutes ago"));
    expect(screen.getByTestId("clip-state").textContent).toBe(state);
    expect(screen.queryByTestId("scan-spinner")).toBeNull();
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  it("shows a paused rotation scan with a note and no alert, and a failed one with an alert", async () => {
    const note = "Paused: 300 of its proposals wait for an answer.";
    serve({ ...ROTATION_IDLE, run: "one", state: "finished", note });
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("rotation-note").textContent).toBe(note));
    expect(screen.queryByRole("alert")).toBeNull();
    cleanup();
    serve({ ...ROTATION_IDLE, run: "two", state: "failed", error: "Immich failed: refused" });
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe("Immich failed: refused"));
  });
});
