import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import PipelinePage from "./PipelinePage";
import { blockerFor, sortedChecks } from "./pipeline";
import { FROM_APP, IdleObserver, quietPipeline } from "./testStubs";
import type { CheckState, Pipeline, PipelineCheck, PipelineQueue, StepId } from "./types";

const check = (key: string, state: CheckState, neededBy: StepId[] = ["people"], requiredBy: StepId[] = neededBy): PipelineCheck => ({
  key,
  title: `Title of ${key}`,
  state,
  detail: `Detail of ${key}`,
  needed_by: neededBy,
  required_by: requiredBy,
  fix: state === "pass" ? null : { label: `Fix ${key}`, href: "#/status" },
  missing: [],
  use: "",
});

const queue = (name: string, busy: boolean): PipelineQueue => ({ name, active: busy ? 2 : 0, waiting: busy ? 1234 : 0, held: 0, paused: false, busy });

const pipeline: Pipeline = {
  checks: [check("passing", "pass"), check("photo", "later", ["duplicates"]), check("unread", "unknown"), check("broken", "fail", ["orientation"])],
  queues: [queue("thumbnailGeneration", false), queue("faceDetection", true)],
  queues_error: null,
  queues_url: "http://immich.example.invalid/admin/queues",
  steps: [
    { id: "setup", title: "Check setup", state: "attention", detail: "1 item needs attention.", work: null, link: { label: "Open Status for all setup items", href: "#/status" } },
    { id: "jobs", title: "Wait for Immich's jobs", state: "busy", detail: "1 queue has work left.", work: null, link: null },
    { id: "analyze", title: "Analyze the library", state: "busy", detail: "The photo analysis is running.", work: "12 photos to analyze", link: { label: "Open Duplicates", href: "#/duplicates" } },
    { id: "orientation", title: "Fix orientation", state: "attention", detail: "Setup items need attention.", work: "3 queued photos to review", link: { label: "Open Orientation", href: "#/orientation" } },
    { id: "duplicates", title: "Merge duplicate photos", state: "not_built", detail: "Not built yet.", work: null, link: null },
    { id: "people", title: "Merge people", state: "unknown", detail: "Unread.", work: null, link: { label: "Open the workbench", href: "#/workbench" } },
  ],
};

// Only the pipeline and the store answer with anything a page can use. Every other read stays pending.
function serve(answer: () => { ok: boolean; body: unknown }) {
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string) => {
      if (!url.startsWith("/api/pipeline")) return new Promise(() => {});
      const { ok, body } = answer();
      return Promise.resolve({ headers: FROM_APP, ok, status: ok ? 200 : 500, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });
    }),
  );
}

afterEach(() => {
  cleanup();
  window.location.hash = "";
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("the Orientation step's link", () => {
  const counts = (clip: number) => ({ source: { duplicates: 0, clip, rotation: 0, import: 0, search: 0, flag: 0 }, status: { pending: 0, dismissed: clip, fixed: 0, "partner fixed": 0 } });

  it.each([
    ["opens the Find photos panel when no scan has found a photo", 0, "#/orientation?find"],
    ["stays plain once a scan has found one", 2, "#/orientation"],
  ])("%s", async (_, found, href) => {
    const asked: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => {
        const body = url.startsWith("/api/pipeline") ? pipeline : url.startsWith("/api/orientation/suspects") ? { total: 0, counts: counts(found), suspects: [] } : null;
        if (body === null) return new Promise(() => {});
        asked.push(url);
        return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });
      }),
    );
    render(<PipelinePage />);
    const link = await screen.findByRole("link", { name: "Open Orientation" });
    await waitFor(() => expect(asked.some((url) => url.startsWith("/api/orientation/suspects"))).toBe(true));
    await act(async () => {});
    expect(link.getAttribute("href")).toBe(href);
  });
});

describe("blockerFor", () => {
  const with_ = (checks: PipelineCheck[], queues: PipelineQueue[] | null = []): Pipeline => ({ ...quietPipeline, checks, queues });

  it("names setup before the jobs, and only for a failed item the page's step needs", () => {
    const both = with_([check("a", "fail", ["people"]), check("b", "fail", ["people"])], [queue("smartSearch", true)]);
    expect(blockerFor(both, "people")).toBe("Step 1, Check setup, is not ready: Title of a failed and 1 more.");
    expect(blockerFor(both, "orientation")).toBe("Step 2, Wait for Immich's jobs, is not ready: Smart search still has work.");
  });

  it("ignores a failed item the page's step uses but does not require", () => {
    const optional = with_([check("a", "fail", ["orientation"], [])]);
    expect(blockerFor(optional, "orientation")).toBeNull();
    const required = with_([check("a", "fail", ["orientation"], []), check("b", "fail", ["orientation"])]);
    expect(blockerFor(required, "orientation")).toBe("Step 1, Check setup, is not ready: Title of b failed.");
  });

  it("names two busy queues in the plural", () => {
    const busy = [queue("thumbnailGeneration", true), queue("faceDetection", true)];
    expect(blockerFor(with_([], busy), "people")).toContain("Thumbnails, Face detection still have work.");
  });

  it("ignores unknown and later items, unread queues, and idle ones", () => {
    const quiet = [check("a", "unknown"), check("b", "later"), check("c", "pass")];
    expect(blockerFor(with_(quiet, null), "people")).toBeNull();
    expect(blockerFor(with_(quiet, [queue("faceDetection", false)]), "people")).toBeNull();
  });

  it("puts failing checks first", () => {
    expect(sortedChecks(pipeline.checks).map((item) => item.key)).toEqual(["broken", "unread", "photo", "passing"]);
  });
});

describe("Pipeline page", () => {
  it("is the landing page, with six numbered steps whose states are words", async () => {
    serve(() => ({ ok: true, body: pipeline }));
    render(<App />);
    await waitFor(() => expect(screen.getAllByRole("heading", { level: 3 })).toHaveLength(6));
    expect(screen.getByRole("link", { name: "Pipeline" }).getAttribute("aria-current")).toBe("page");
    expect(screen.getAllByRole("heading", { level: 3 }).map((heading) => heading.textContent)).toEqual([
      "1. Check setup",
      "2. Wait for Immich's jobs",
      "3. Analyze the library",
      "4. Fix orientation",
      "5. Merge duplicate photos",
      "6. Merge people",
    ]);
    const step = (id: string) => within(document.querySelector<HTMLElement>(`[data-step="${id}"]`) as HTMLElement);
    expect(step("setup").getByText("Needs attention")).toBeTruthy();
    expect(step("jobs").getByText("Busy")).toBeTruthy();
    expect(step("analyze").getByText("Busy")).toBeTruthy();
    expect(step("analyze").getByTestId("step-work").textContent).toBe("12 photos to analyze");
    expect(step("analyze").getByRole("link", { name: "Open Duplicates" }).getAttribute("href")).toBe("#/duplicates");
    expect(step("duplicates").getByText("Not built yet")).toBeTruthy();
    expect(step("people").getByText("Unknown")).toBeTruthy();
    expect(step("orientation").getByTestId("step-work").textContent).toBe("3 queued photos to review");
    expect(step("people").getByRole("link", { name: "Open the workbench" }).getAttribute("href")).toBe("#/workbench");

    const items = step("setup").getAllByRole("listitem");
    expect(items.map((item) => item.getAttribute("data-check"))).toEqual(["broken", "unread"]);
    expect(within(items[0]).getByText("Fail")).toBeTruthy();
    expect(within(items[0]).getByRole("link", { name: "Fix broken" }).getAttribute("href")).toBe("#/status");
    expect(within(items[1]).getByText("Unknown")).toBeTruthy();

    const row = step("jobs").getByRole("link", { name: "Face detection" });
    expect(row.getAttribute("href")).toBe("http://immich.example.invalid/admin/queues");
    expect(row.closest("tr")?.textContent).toBe("Face detection21,2340");
    // The page is the thing that would show the banner's news, so it shows no banner of its own.
    expect(screen.queryByTestId("step-banner")).toBeNull();
  });

  it("shows no setup list where no item failed or is unread", async () => {
    serve(() => ({ ok: true, body: { ...pipeline, checks: [check("passing", "pass"), check("photo", "later", ["duplicates"])] } }));
    render(<App />);
    await waitFor(() => expect(screen.getByRole("link", { name: "Open Status for all setup items" })).toBeTruthy());
    expect(screen.queryByRole("list", { name: "Setup items" })).toBeNull();
  });

  it("lists queues as plain text where no external URL is set", async () => {
    serve(() => ({ ok: true, body: { ...pipeline, queues_url: null } }));
    render(<App />);
    await waitFor(() => expect(screen.getByText("Face detection")).toBeTruthy());
    expect(screen.queryByRole("link", { name: "Face detection" })).toBeNull();
  });

  it("says why the document could not be read", async () => {
    serve(() => ({ ok: false, body: { detail: "The server failed" } }));
    render(<App />);
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("The server failed"));
    expect(screen.queryByRole("list")).toBeNull();
  });
});

describe("Step banner", () => {
  const banner = () => screen.queryByTestId("step-banner");
  const settle = () => act(async () => new Promise((done) => setTimeout(done, 20)));

  it.each(["#/workbench", "#/groups"])("names the failed setup item's step on %s", async (hash) => {
    window.location.hash = hash;
    serve(() => ({ ok: true, body: { ...quietPipeline, checks: [check("merge", "fail", ["people"])] } }));
    render(<App />);
    await waitFor(() => expect(banner()?.textContent).toContain("Title of merge failed"));
    expect(within(banner() as HTMLElement).getByRole("link", { name: "Open Pipeline" }).getAttribute("href")).toBe("#/");
  });

  it("shows none on Orientation for an optional failure, and one for a required failure", async () => {
    window.location.hash = "#/orientation";
    vi.stubGlobal("ResizeObserver", IdleObserver);
    serve(() => ({ ok: true, body: { ...quietPipeline, checks: [check("detect", "fail", ["orientation"], [])] } }));
    render(<App />);
    await settle();
    expect(banner()).toBeNull();
    expect(fetch).toHaveBeenCalledWith("/api/pipeline?work=false", expect.anything());

    cleanup();
    serve(() => ({ ok: true, body: { ...quietPipeline, checks: [check("rotate", "fail", ["orientation"])] } }));
    render(<App />);
    await waitFor(() => expect(banner()?.textContent).toContain("Title of rotate failed"));
  });

  it.each(["#/orientation", "#/duplicates"])("names a busy queue on %s", async (hash) => {
    window.location.hash = hash;
    vi.stubGlobal("ResizeObserver", IdleObserver);
    serve(() => ({ ok: true, body: { ...quietPipeline, checks: [check("merge", "fail", ["people"])], queues: [queue("faceDetection", true)] } }));
    render(<App />);
    await waitFor(() => expect(banner()?.textContent).toContain("Face detection still has work"));
  });

  it.each(["#/status", "#/settings"])("shows none on %s", async (hash) => {
    window.location.hash = hash;
    serve(() => ({ ok: true, body: { ...quietPipeline, queues: [queue("faceDetection", true)] } }));
    render(<App />);
    await settle();
    expect(banner()).toBeNull();
  });

  it("shows none while the document has not loaded, and drops it when a later read fails", async () => {
    vi.useFakeTimers();
    window.location.hash = "#/workbench";
    let ok = false;
    serve(() => (ok ? { ok, body: { ...quietPipeline, queues: [queue("faceDetection", true)] } } : { ok, body: { detail: "no" } }));
    render(<App />);
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(banner()).toBeNull();
    ok = true;
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    expect(banner()).not.toBeNull();
    ok = false;
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    expect(banner()).toBeNull();
  });
});
