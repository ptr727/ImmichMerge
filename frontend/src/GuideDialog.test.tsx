import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { FROM_APP, groupsStatus, quietPipeline } from "./testStubs";
import type { Pipeline } from "./types";
import { forgetGuideLoad } from "./useGuide";
import { POLL_MS } from "./usePolled";

const KEY = "immichmerge.guideClosed";

const pipelineWith = (setup: "ready" | "attention", work: string | null = null): Pipeline => ({
  ...quietPipeline,
  steps: [
    { id: "setup", title: "Check setup", state: setup, detail: "", work: null, link: null },
    { id: "orientation", title: "Fix orientation", state: "ready", detail: "", work, link: null },
  ],
});

const suspects = (counts: Partial<Record<"pending" | "dismissed" | "fixed" | "partner fixed", number>> = {}) => ({
  total: 0,
  counts: { source: { duplicate: 0 }, status: { pending: 0, dismissed: 0, fixed: 0, "partner fixed": 0, ...counts } },
  suspects: [],
});

const answered = (same = 0, different = 0, skip = 0) => ({ same, different, skip });

// A journal row as the recent list draws it, with the fields the guide reads set by the caller.
const run = (mode: "live" | "dry_run", people_merged: number, faces_assigned = 0) => ({
  run_id: "1",
  journal_id: 1,
  kind: "merge",
  state: "done",
  mode,
  outcome: "completed",
  anchor_id: "00000000-0000-0000-0000-000000000001",
  totals: { people: 1, faces: 0 },
  done: { people_merged, faces_assigned },
  merged: [],
  failed: [],
  not_attempted: [],
  error: null,
  started_at: "2026-01-01T00:00:00Z",
  finished_at: "2026-01-01T00:00:01Z",
});

// A path with no answer here fails, as a read the server refuses does.
function serve(answers: Record<string, unknown>, dryRun = true) {
  const all: Record<string, unknown> = { "/api/status": groupsStatus({}, dryRun), "/api/pipeline": quietPipeline, ...answers };
  const fetch = vi.fn((url: string) => {
    // The Status page's recent list also reads the other run kinds, which hold nothing here.
    const body = url.includes("kind=") ? [] : all[url.split("?")[0]];
    return Promise.resolve({ headers: FROM_APP, ok: body !== undefined, status: body === undefined ? 503 : 200, json: () => Promise.resolve(body ?? {}) });
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

const UNUSED = { "/api/merges": [], "/api/orientation/suspects": suspects(), "/api/duplicates": answered(), "/api/orientation/turns": { turns: [] }, "/api/decisions": { decisions: [], newest: 0 } };

const guide = () => screen.queryByRole("dialog", { name: "Getting started" });
const button = () => screen.getByRole("button", { name: "Getting started" });
const step = (number: number) => guide()!.querySelector<HTMLElement>(`[data-guide-step="${number}"]`)!;
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 20))));

beforeEach(() => {
  window.localStorage.clear();
  window.location.hash = "#/status";
  forgetGuideLoad();
});

afterEach(() => {
  cleanup();
  window.location.hash = "";
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("the guide's steps", () => {
  const openByButton = async () => {
    window.localStorage.setItem(KEY, "1");
    render(<App />);
    fireEvent.click(button());
    await settle();
  };

  it("says Done where a step's read shows it", async () => {
    serve({ "/api/pipeline": pipelineWith("ready", "12 photos wait for an answer."), "/api/merges": [run("live", 1), run("dry_run", 1)] }, false);
    await openByButton();
    for (const number of [1, 2, 4, 5]) await waitFor(() => expect(within(step(number)).getByText("Done")).toBeTruthy());
    expect(within(step(3)).getByTestId("guide-work").textContent).toBe("12 photos wait for an answer.");
    expect(within(step(3)).queryByText(/done/i)).toBeNull();
  });

  it("says Not done yet where a read shows nothing done", async () => {
    serve({ "/api/pipeline": pipelineWith("attention"), "/api/merges": [] });
    await openByButton();
    for (const number of [1, 2, 4, 5]) await waitFor(() => expect(within(step(number)).getByText("Not done yet")).toBeTruthy());
    expect(within(step(3)).queryByTestId("guide-work")).toBeNull();
  });

  const mark = (number: number) => within(step(number)).queryByText(/^(Done|Not done yet)$/)?.textContent ?? null;

  it.each([
    ["a simulation", [run("dry_run", 3)], "Done", "Not done yet"],
    ["a simulation that only moved faces", [run("dry_run", 0, 2)], "Done", "Not done yet"],
    ["a simulation that merged nothing", [run("dry_run", 0)], "Not done yet", "Not done yet"],
    ["a live run that merged nothing", [run("live", 0)], "Not done yet", "Not done yet"],
    ["a live merge and no simulation", [run("live", 1)], null, "Done"],
    ["a live run that only moved faces", [run("live", 0, 2)], null, "Done"],
    ["one run short of a full history", Array(499).fill(run("live", 0)), "Not done yet", "Not done yet"],
    ["a full history that shows neither", Array(500).fill(run("live", 0)), null, null],
    ["a full history that holds a simulation", [...Array(499).fill(run("live", 0)), run("dry_run", 1)], "Done", null],
  ])("marks the merge steps for %s", async (_name, held, second, fifth) => {
    const fetch = serve({ "/api/merges": held });
    await openByButton();
    expect(fetch.mock.calls.map(([url]) => url)).toContain("/api/merges?limit=500");
    // Step 4 shows the status has answered, so the reads of this load have too.
    await waitFor(() => expect(mark(4)).not.toBeNull());
    await settle();
    await waitFor(() => expect([mark(2), mark(5)]).toEqual([second, fifth]));
  });

  it("shows no status for a step whose read failed", async () => {
    serve({ "/api/pipeline": undefined, "/api/status": undefined, "/api/merges": undefined });
    await openByButton();
    for (const number of [1, 2, 4, 5]) expect(within(step(number)).queryByText(/done/i)).toBeNull();
  });

  it("takes a step's status away once a later read of it fails", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      serve({ "/api/pipeline": pipelineWith("ready"), "/api/merges": [run("live", 1), run("dry_run", 1)] }, false);
      await openByButton();
      for (const number of [1, 2, 4, 5]) await waitFor(() => expect(within(step(number)).getByText("Done")).toBeTruthy());
      serve({ "/api/pipeline": undefined, "/api/status": undefined, "/api/merges": undefined });
      await act(() => vi.advanceTimersByTimeAsync(POLL_MS));
      for (const number of [1, 2, 4, 5]) await waitFor(() => expect(within(step(number)).queryByText(/done/i)).toBeNull());
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    ["carries ?find where no scan has found a photo", 0, "#/orientation?find"],
    ["lacks ?find where a scan has found one", 1, "#/orientation"],
  ])("has a link to Orientation that %s", async (_name, found, href) => {
    const page = suspects();
    const fetch = serve({ "/api/orientation/suspects": { ...page, counts: { ...page.counts, source: { duplicate: found } } } });
    await openByButton();
    expect(fetch.mock.calls.some(([url]) => url.startsWith("/api/orientation/suspects"))).toBe(true);
    await waitFor(() => expect(within(step(3)).getByRole("link", { name: "Open Orientation" }).getAttribute("href")).toBe(href));
  });
});

describe("opening by itself", () => {
  const load = async (answers: Record<string, unknown>) => {
    const fetch = serve(answers);
    render(<App />);
    await settle();
    return fetch;
  };

  it("opens on a tool nobody has used", async () => {
    await load(UNUSED);
    await waitFor(() => expect(guide()).not.toBeNull());
  });

  it.each([
    ["a merge was run", { "/api/merges": [run("dry_run", 1)] }],
    ["a suspect was dismissed", { "/api/orientation/suspects": suspects({ dismissed: 1 }) }],
    ["a suspect was fixed", { "/api/orientation/suspects": suspects({ fixed: 1 }) }],
    ["a suspect's partner was fixed", { "/api/orientation/suspects": suspects({ "partner fixed": 1 }) }],
    ["a pair was the same", { "/api/duplicates": answered(1) }],
    ["a pair was different", { "/api/duplicates": answered(0, 1) }],
    ["a pair was skipped", { "/api/duplicates": answered(0, 0, 1) }],
    ["a turn was accepted", { "/api/orientation/turns": { turns: [{ turn: 90, suspect: {} }] } }],
    ["a decision was recorded", { "/api/decisions": { decisions: [], newest: 7 } }],
    ["the turns read failed", { "/api/orientation/turns": undefined }],
    ["the decisions read failed", { "/api/decisions": undefined }],
    ["the merges read failed", { "/api/merges": undefined }],
    ["the suspects read failed", { "/api/orientation/suspects": undefined }],
    ["the duplicates read failed", { "/api/duplicates": undefined }],
  ])("stays closed where %s", async (_name, answers) => {
    await load({ ...UNUSED, ...answers });
    expect(guide()).toBeNull();
  });

  it("stays closed once it was closed, and reads nothing for it", async () => {
    window.localStorage.setItem(KEY, "1");
    const fetch = await load(UNUSED);
    expect(guide()).toBeNull();
    expect(fetch.mock.calls.filter(([url]) => url.startsWith("/api/duplicates"))).toEqual([]);
  });

  it.each([
    ["pressed", () => fireEvent.pointerDown(document.body)],
    ["typed", () => fireEvent.keyDown(document.body, { key: "a" })],
  ])("stays closed after the user has %s", async (_name, act_) => {
    serve(UNUSED);
    render(<App />);
    act_();
    await settle();
    expect(guide()).toBeNull();
  });

  it("stays closed over another dialog", async () => {
    const other = document.body.appendChild(document.createElement("div"));
    other.setAttribute("aria-modal", "true");
    await load(UNUSED);
    expect(guide()).toBeNull();
    other.remove();
  });
});

describe("closing the guide", () => {
  const opened = async () => {
    serve(UNUSED);
    const view = render(<App />);
    await waitFor(() => expect(guide()).not.toBeNull());
    return view;
  };

  it.each([
    ["the Close button", () => fireEvent.click(within(guide()!).getByRole("button", { name: "Close" }))],
    ["Escape", () => fireEvent.keyDown(guide()!, { key: "Escape" })],
    ["a step's link", () => fireEvent.click(within(step(2)).getByRole("link", { name: "Open Workbench" }))],
  ])("by %s stores the key", async (_name, close) => {
    await opened();
    expect(window.localStorage.getItem(KEY)).toBeNull();
    close();
    expect(guide()).toBeNull();
    expect(window.localStorage.getItem(KEY)).toBe("1");
  });

  it("does not open again in the same load where storage is refused, and the button still opens it", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("refused");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("refused");
    });
    const view = await opened();
    fireEvent.click(within(guide()!).getByRole("button", { name: "Close" }));
    view.unmount();
    render(<App />);
    await settle();
    expect(guide()).toBeNull();
    fireEvent.click(button());
    expect(guide()).not.toBeNull();
  });

  it("keeps its keys from the window's listeners", async () => {
    await opened();
    const heard = vi.fn();
    window.addEventListener("keydown", heard);
    fireEvent.keyDown(guide()!, { key: "m" });
    window.removeEventListener("keydown", heard);
    expect(heard).not.toHaveBeenCalled();
  });
});
