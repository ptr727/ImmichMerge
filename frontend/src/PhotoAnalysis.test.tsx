import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import PhotoAnalysis from "./PhotoAnalysis";
import { ANALYSIS_IDLE, FROM_APP } from "./testStubs";
import type { PhotoAnalysisState } from "./types";

function serve(initial: PhotoAnalysisState) {
  const server = { document: initial, calls: [] as string[], refusal: null as { status: number; detail: string } | null };
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      server.calls.push(`${init?.method ?? "GET"} ${url}`);
      const status = server.refusal?.status ?? 200;
      const body = server.refusal === null ? server.document : { detail: server.refusal.detail };
      return Promise.resolve({ headers: FROM_APP, ok: status === 200, status, json: () => Promise.resolve(structuredClone(body)), text: () => Promise.resolve(JSON.stringify(body)) });
    }),
  );
  return server;
}

const button = (name: string) => screen.getByRole<HTMLButtonElement>("button", { name });
const off = (element: HTMLElement) => element.getAttribute("aria-disabled") === "true";
const text = (id: string) => screen.getByTestId(`analysis-${id}`).textContent;
const says = (state: string) => waitFor(() => expect(text("state")).toBe(state));
const running = (run: string, patch: Partial<PhotoAnalysisState> = {}): PhotoAnalysisState => ({ ...ANALYSIS_IDLE, run, state: "running", done: 3, total: 9, unchanged: 4, skipped: 1, ...patch });

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("PhotoAnalysis", () => {
  it("says what it does, and shows no progress before any run", async () => {
    serve(ANALYSIS_IDLE);
    render(<PhotoAnalysis />);
    await says("Idle");
    const title = screen.getByText("Photo analysis").getAttribute("title");
    expect(title).toContain("changes nothing in Immich");
    expect(title).toContain("Nothing uses the result yet");
    expect(screen.queryByTestId("analysis-progress")).toBeNull();
    expect(off(button("Start photo analysis"))).toBe(false);
    expect(screen.queryByRole("button", { name: "Stop photo analysis" })).toBeNull();
  });

  it("starts a run and shows how far it is", async () => {
    const server = serve(ANALYSIS_IDLE);
    render(<PhotoAnalysis />);
    await says("Idle");
    server.document = running("one");
    fireEvent.click(button("Start photo analysis"));
    await says("Running");
    expect(text("done")).toBe("3 of 9");
    expect(text("counts")).toBe("4 already analyzed, 1 skipped");
    expect(server.calls).toContain("POST /api/analysis");
    expect(button("Stop photo analysis")).toBeTruthy();
  });

  it("names the queues it waits for", async () => {
    serve(running("one", { done: 0, total: 0, unchanged: null, skipped: 0, waiting_for: ["thumbnailGeneration", "smartSearch"] }));
    render(<PhotoAnalysis />);
    await says("Waiting for Immich: Thumbnails, Smart search");
    expect(text("done")).toBe("");
    expect(text("counts")).toBe("");
    await waitFor(() => expect(off(button("Stop photo analysis"))).toBe(false));
  });

  it.each([
    ["stopped", "Stopped"],
    ["failed", "Failed"],
  ] as const)("shows no counts for a run that %s before it read the library", async (state, shown) => {
    serve({ ...ANALYSIS_IDLE, run: "one", state });
    render(<PhotoAnalysis />);
    await says(shown);
    expect(text("counts")).toBe("");
  });

  it("follows a run that was going on when the page loaded, and then a second one that replaces it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const server = serve(running("one"));
    render(<PhotoAnalysis />);
    await says("Running");
    server.document = running("two", { done: 1, total: 2, unchanged: 12 });
    await vi.advanceTimersByTimeAsync(2000);
    await waitFor(() => expect(text("done")).toBe("1 of 2"));
    expect(text("counts")).toBe("12 already analyzed, 1 skipped");
  });

  it("stops a run and starts the next one", async () => {
    const server = serve(running("one"));
    render(<PhotoAnalysis />);
    await says("Running");
    server.document = { ...running("one"), state: "stopped" };
    await waitFor(() => expect(off(button("Stop photo analysis"))).toBe(false));
    fireEvent.click(button("Stop photo analysis"));
    await says("Stopped");
    expect(server.calls).toContain("POST /api/analysis/stop");
    server.document = running("two", { done: 0 });
    fireEvent.click(button("Start photo analysis"));
    await says("Running");
    expect(button("Stop photo analysis")).toBeTruthy();
    expect(text("done")).toBe("0 of 9");
  });

  it("shows why a run failed", async () => {
    serve({ ...running("one"), state: "failed", error: "Immich failed: Connection refused" });
    render(<PhotoAnalysis />);
    await says("Failed");
    expect(screen.getByRole("alert").textContent).toBe("Immich failed: Connection refused");
  });

  it("shows why it is not configured", async () => {
    const server = serve(ANALYSIS_IDLE);
    server.refusal = { status: 503, detail: "DATABASE_URL is not set" };
    render(<PhotoAnalysis />);
    await waitFor(() => expect(screen.getByTestId("analysis-poll-error").textContent).toContain("DATABASE_URL is not set"));
    expect(text("state")).toBe("");
    fireEvent.click(button("Start photo analysis"));
    await waitFor(() => expect(screen.getByTestId("analysis-request-error").textContent).toBe("Starting the photo analysis failed: DATABASE_URL is not set"));
  });
});
