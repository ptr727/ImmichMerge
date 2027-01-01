import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearJsonCache } from "./hooks";
import { workbenchHash } from "./people";
import { FROM_APP, IdleObserver, PROXY_REPLIES, proxied } from "./testStubs";
import type { ActiveRun, Candidate, CandidatesResponse, FaceMoveRun, MergeRun, OrientationRun, Person, Status, StoreStatus } from "./types";
import Workbench, { useRoute } from "./Workbench";

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", IdleObserver);
});

afterEach(() => {
  cleanup();
  window.history.replaceState(null, "", "#");
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  clearJsonCache();
});

// jsdom fires popstate on history.back() asynchronously, so wait for it.
function back(): Promise<void> {
  return new Promise((resolve) => {
    window.addEventListener("popstate", () => resolve(), { once: true });
    window.history.back();
  });
}

describe("useRoute", () => {
  it("follows go() forward and Back across the pushed entry", async () => {
    window.history.replaceState(null, "", "#/workbench");
    const { result } = renderHook(() => useRoute());
    expect(result.current.anchor).toBeNull();

    act(() => result.current.open("person-a", "unknown"));
    expect(result.current.anchor).toBe("person-a");

    await act(() => back());
    expect(result.current.anchor).toBeNull();
    expect(window.location.hash).toBe("#/workbench");
  });

  it("follows a Back that fires only popstate", () => {
    window.history.replaceState(null, "", "#/workbench");
    const { result } = renderHook(() => useRoute());
    act(() => result.current.open("person-a", "unknown"));
    expect(result.current.anchor).toBe("person-a");

    // Traversal between pushState entries is not guaranteed to fire hashchange, so fire popstate alone.
    act(() => {
      window.history.replaceState(null, "", "#/workbench");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    expect(result.current.anchor).toBeNull();
  });
});

const status: Status = {
  tool: { version: "1.2.3", config_dir: "/config", settings_error: null },
  settings: { schema_version: 1, default_distance_cap: 0.6, merge_chunk_size: 50, dry_run: false, theme: "dark", allow_immich_config_writes: false },
  immich: { url: "http://immich-server.example.invalid:2283", external_url: null, reachable: true, version: "4.0.0", error: null },
  key: { present: true, permissions: ["person.merge", "person.read", "face.update"], error: null },
  admin_key: { present: false, permissions: null, error: null },
  modes: { merge_enabled: true, settings_readable: false, settings_writable: false },
  version_check: { tested_lowest: "4.0.0", tested_highest: "4.0.0", in_range: true, override: false, merge_allowed: true },
  database: { reachable: true, schema_ok: true, missing: [], counts: { faces: 100 }, error: null },
};

const store: StoreStatus = { state: "ready", error: null, faces: 100, people: 10, named_people: 3, loose_faces: 5, dimension: 512, assignment_generation: 1, expected_faces: null };

// What the page sends as the origin of a decision made with the slider at its default.
const FOUND_BY = { source: "candidates", cap: 0.4 };

const personOf = (id: string, name: string): Person => ({ id, name, is_hidden: false, face_count: 12, thumbnail_face_id: `${id}-face` });

// Unnamed people, so the preset's Unnamed only chip leaves every card in view, all in one distance band below the slider.
function candidate(id: string, distance: number): Candidate {
  return {
    kind: "person",
    id,
    person_id: id,
    name: null,
    is_hidden: false,
    face_count: 2,
    best_distance: distance,
    best_face: { id: `${id}-face`, asset_id: `${id}-asset`, box: [0, 0, 1, 1] },
    anchor_face_id: "anchor-face",
    in_cap_count: 1,
    photo_date: "2020-01-01T00:00:00",
    co_occurrence: 0,
    in_cap_distances: [distance],
    known_companions: 0,
    also_close_to: null,
  };
}

function result(anchorId: string, ids: readonly string[], dismissed: readonly string[] = []): CandidatesResponse {
  return {
    anchor_id: anchorId,
    cap: 0.6,
    method: "exact",
    anchor_faces: 12,
    candidate_faces: 40,
    survivors: ids.length,
    seconds: 0.1,
    assignment_generation: 1,
    dismissed: dismissed.map((id) => ({ kind: "person" as const, id })),
    candidates: ids.map((id, index) => candidate(id, 0.21 + index * 0.005)),
  };
}

function run(anchorId: string, state: MergeRun["state"], personIds: readonly string[]): MergeRun {
  const done = state === "done";
  return {
    run_id: "run-1",
    journal_id: 1,
    kind: "merge",
    state,
    mode: "live",
    outcome: done ? "completed" : null,
    anchor_id: anchorId,
    totals: { people: personIds.length, faces: 0 },
    done: { people_merged: done ? personIds.length : 0, faces_assigned: 0 },
    chunk: { index: 1, count: 1 },
    merged: done ? personIds.map((id) => ({ id, kind: "person" as const })) : [],
    failed: [],
    not_attempted: [],
    error: null,
    started_at: "2026-01-01T00:00:00+00:00",
    finished_at: done ? "2026-01-01T00:01:00+00:00" : null,
  };
}

function orientationRun(state: OrientationRun["state"]): OrientationRun {
  return {
    run_id: "run-2",
    journal_id: 2,
    kind: "apply",
    state,
    mode: "live",
    outcome: state === "done" ? "completed" : null,
    totals: { assets: 1 },
    done: state === "done" ? 1 : 0,
    items: [{ asset_id: "asset-1", turn: 90, outcome: state === "done" ? "verified" : null, detail: null, change_id: null }],
    dry_run_reason: null,
    error: null,
    started_at: "2026-01-01T00:00:00+00:00",
    finished_at: state === "done" ? "2026-01-01T00:01:00+00:00" : null,
  };
}

const ORIENTATION_NOTE = "An Orientation tab apply run is active, so no merge can start until it ends.";

// Each answer is a fresh copy, as a parsed response is, so a repeated search yields a new result object.
const answer = (code: number, body: unknown) =>
  Promise.resolve({ headers: FROM_APP, ok: code >= 200 && code < 300, status: code, json: () => Promise.resolve(structuredClone(body)), text: () => Promise.resolve(JSON.stringify(body)) });

interface Server {
  people: Record<string, Person>;
  // An anchor missing here answers when its promise in `later` settles, or never, which holds the search for it in flight.
  candidates: Record<string, CandidatesResponse>;
  later?: Record<string, Promise<CandidatesResponse>>;
  current?: ActiveRun;
  polled?: ActiveRun;
  mergeAnswer?: { code: number; body: unknown };
  // Store states answered before the ready store, one per read.
  stores?: StoreStatus[];
  // The answer to a dismissal request, held until its promise settles when one is given.
  dismissAnswer?: { code: number; body: unknown; after?: Promise<void> };
  // A person read waits for its promise to settle.
  peopleLater?: Record<string, Promise<void>>;
  // Decides each dismissal request on its own, given the request and how many came before it.
  dismissReply?: (posted: Posted, before: number) => { code: number; body: unknown; after?: Promise<void> };
}

interface Posted {
  path: string;
  body: unknown;
}

function serve(server: Server): { merges: unknown[]; dismissals: Posted[] } {
  const merges: unknown[] = [];
  const dismissals: Posted[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      const path = url.split("?")[0];
      if (path === "/api/store") {
        const queued = server.stores?.shift();
        // A queued state answers a moment later, as a network read does, so the view commits what it set before the store changes.
        return queued ? new Promise((settle) => setTimeout(settle, 20)).then(() => answer(200, queued)) : answer(200, store);
      }
      if (path === "/api/refresh") return answer(200, store);
      if (path === "/api/merge" && init?.method === "POST") {
        merges.push(JSON.parse(String(init.body)));
        const reply = server.mergeAnswer ?? { code: 409, body: { detail: "A merge is already running." } };
        return answer(reply.code, reply.body);
      }
      if (path === "/api/merge/current") return server.current ? answer(200, server.current) : answer(404, { detail: "No run" });
      if (path.startsWith("/api/merge/") && server.polled) return answer(200, server.polled);
      if (path.startsWith("/api/people/")) {
        const person = server.people[decodeURIComponent(path.slice("/api/people/".length))];
        const held = server.peopleLater?.[decodeURIComponent(path.slice("/api/people/".length))] ?? Promise.resolve();
        return held.then(() => (person ? answer(200, person) : answer(404, { detail: "Unknown person" })));
      }
      if (path === "/api/candidates") {
        const anchor = new URLSearchParams(url.split("?")[1]).get("anchor") ?? "";
        const found = server.candidates[anchor];
        if (found) return answer(200, found);
        const pending = server.later?.[anchor];
        return pending ? pending.then((body) => answer(200, body)) : new Promise(() => undefined);
      }
      if (path.startsWith("/api/dismissals") && init?.method === "POST") {
        dismissals.push({ path, body: JSON.parse(String(init.body)) });
        const posted = dismissals[dismissals.length - 1];
        const reply = server.dismissReply?.(posted, dismissals.length - 1) ?? server.dismissAnswer ?? { code: 200, body: {} };
        return (reply.after ?? Promise.resolve()).then(() => answer(reply.code, reply.body));
      }
      return answer(404, { detail: "Not stubbed" });
    }),
  );
  return { merges, dismissals };
}

const press = (key: string, shiftKey = false) => fireEvent.keyDown(document.body, { key, shiftKey });

function showAnchor(id: string): void {
  act(() => {
    window.history.pushState(null, "", workbenchHash(id, "unknown"));
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
}

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve: (value: T) => void = () => undefined;
  const promise = new Promise<T>((settle) => {
    resolve = settle;
  });
  return { promise, resolve };
}

const shownAnchor = (id: string) => document.querySelector(`div[data-anchor="${id}"]`);

// Anchor A's result is shown with its first card selected, while the URL has moved on to anchor B.
async function mismatch(server: Omit<Server, "people" | "candidates">): Promise<{ merges: unknown[]; server: Server }> {
  const full: Server = {
    ...server,
    people: { "anchor-a": personOf("anchor-a", "Person A"), "anchor-b": personOf("anchor-b", "Person B") },
    candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]) },
  };
  const { merges } = serve(full);
  window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
  render(<Workbench status={status} />);
  await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe("2 candidates"));
  press("ArrowRight", true);
  expect(screen.getByTestId("selected-count").textContent).toBe("1 selected");
  showAnchor("anchor-b");
  await waitFor(() => expect(screen.getByTestId("anchor-notice").textContent).toContain("Showing results for Person A, loading Person B"));
  return { merges, server: full };
}

describe("Workbench while the store loads", () => {
  it.each(PROXY_REPLIES)("keeps the word of a stop that %s answered on the loading panel until the load ends", async (_name, reply, reason) => {
    const loading: StoreStatus = { ...store, state: "loading", faces: 0, expected_faces: 321 };
    serve({ people: {}, candidates: {} });
    const app = globalThis.fetch;
    let now = loading;
    let reads = 0;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url === "/api/store/cancel") return Promise.resolve(reply());
      if (url !== "/api/store") return app(url, init);
      reads += 1;
      return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(now), text: () => Promise.resolve(JSON.stringify(now)) });
    });
    render(<Workbench status={status} />);
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    const said = `Not known whether the stop arrived: ${reason}.`;
    expect((await screen.findByTestId("cancel-error")).textContent).toBe(said);
    const before = reads;
    await waitFor(() => expect(reads).toBeGreaterThan(before), { timeout: 5000 });
    expect(screen.getByTestId("cancel-error").textContent).toBe(said);
    now = { ...loading, state: "cancelled" };
    await waitFor(() => expect(screen.getByTestId("store-panel").textContent).toContain("Loading was cancelled"), { timeout: 5000 });
    expect(screen.queryByTestId("cancel-error")).toBeNull();
    expect(screen.getByTestId("store-panel").textContent).not.toContain("stop arrived");
  });

  it("says why a stop was refused and takes the press again", async () => {
    const loading: StoreStatus = { ...store, state: "loading", faces: 0, expected_faces: 321 };
    serve({ people: {}, candidates: {}, stores: [loading, loading, loading, loading] });
    const app = globalThis.fetch;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) =>
      url === "/api/store/cancel" ? Promise.resolve({ headers: FROM_APP, ok: false, status: 500, text: () => Promise.resolve('{"detail":"The load cannot be stopped"}') }) : app(url, init),
    );
    render(<Workbench status={status} />);
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    expect((await screen.findByTestId("cancel-error")).textContent).toBe("The load cannot be stopped");
    expect((screen.getByRole("button", { name: "Cancel" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("estimates the faces from the load's own count, not the Status page's face count", async () => {
    const loading: StoreStatus = { ...store, state: "loading", faces: 0, expected_faces: 321 };
    serve({ people: {}, candidates: {}, stores: [loading, loading] });
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("store-panel").textContent).toContain("Reading about 321 faces into memory."));
    expect(screen.getByTestId("store-panel").textContent).not.toContain("about 100 faces");
  });
});

describe("AnchorView", () => {
  it("keeps the band the A key selected when a Shift range goes on", async () => {
    serve({ people: { "anchor-a": personOf("anchor-a", "Person A") }, candidates: { "anchor-a": result("anchor-a", ["c0", "c1", "c2", "c3"]) } });
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe("4 candidates"));

    press("ArrowRight", true);
    expect(screen.getByTestId("selected-count").textContent).toBe("1 selected");
    press("a");
    expect(screen.getByTestId("selected-count").textContent).toBe("4 selected");
    press("ArrowRight", true);
    expect(screen.getByTestId("selected-count").textContent).toBe("4 selected");
  });

  it("merges into the anchor of the result on screen while another anchor loads", async () => {
    const { merges } = await mismatch({});
    expect(screen.getByRole("button", { name: /^Merge 1 person -> / }).textContent).toBe("Merge 1 person -> Person A");
    press("m");
    expect(screen.getByTestId("merge-anchor").textContent).toContain("Person A");
    fireEvent.click(await screen.findByRole("button", { name: "Merge 1 person" }));
    await waitFor(() => expect(merges).toHaveLength(1));
    expect(merges[0]).toEqual({ anchor_id: "anchor-a", person_ids: ["c0"], face_ids: [], found_by: FOUND_BY });
  });

  it("keeps a run started in the confirmation across a switch to the faces view and back", async () => {
    const { merges } = await mismatch({ mergeAnswer: { code: 202, body: run("anchor-a", "running", ["c0"]) }, polled: run("anchor-a", "running", ["c0"]) });
    press("m");
    fireEvent.click(await screen.findByRole("button", { name: "Merge 1 person" }));
    await waitFor(() => expect(merges).toHaveLength(1));
    await act(async () => undefined);
    const view = (next: "faces" | "candidates") =>
      act(async () => {
        window.history.pushState(null, "", workbenchHash("anchor-b", "unknown", next));
        window.dispatchEvent(new PopStateEvent("popstate"));
      });
    await view("faces");
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
    await view("candidates");
    expect(screen.queryByTestId("merge-anchor")).toBeNull();
    expect(screen.getByTestId("merge-dialog")).toBeTruthy();
  });

  it("keeps the confirmation's anchor and candidates when the loading anchor's result arrives behind it", async () => {
    const later = deferred<CandidatesResponse>();
    const { merges } = await mismatch({ later: { "anchor-b": later.promise } });
    press("m");
    expect(screen.getByTestId("merge-anchor").textContent).toContain("Person A");

    await act(async () => later.resolve(result("anchor-b", ["c0", "c1"])));
    await waitFor(() => expect(shownAnchor("anchor-b")).not.toBeNull());
    expect(screen.getByTestId("merge-anchor").textContent).toContain("Person A");
    fireEvent.click(await screen.findByRole("button", { name: "Merge 1 person" }));
    await waitFor(() => expect(merges).toHaveLength(1));
    expect(merges[0]).toEqual({ anchor_id: "anchor-a", person_ids: ["c0"], face_ids: [], found_by: FOUND_BY });
  });

  it("reports a run from the confirmation's candidates when another anchor's result arrived behind it", async () => {
    const later = deferred<CandidatesResponse>();
    await mismatch({
      later: { "anchor-b": later.promise },
      mergeAnswer: { code: 202, body: run("anchor-a", "running", ["c0"]) },
      polled: run("anchor-a", "done", ["c0"]),
    });
    press("m");
    await act(async () => later.resolve(result("anchor-b", ["d0", "d1"])));
    await waitFor(() => expect(shownAnchor("anchor-b")).not.toBeNull());
    // jsdom has no layout, so the report's virtual list renders rows only when its scroller reports a size.
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(220);
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(400);
    fireEvent.click(await screen.findByRole("button", { name: "Merge 1 person" }));
    await screen.findByRole("button", { name: "Close" }, { timeout: 3000 });
    const row = screen.getAllByTestId("report-item").find((item) => item.getAttribute("data-item-id") === "c0");
    expect(row?.textContent).toMatch(/^Unnamed/);
  });

  it("keeps the selection through a store reload when the store refuses a merge into the open anchor", async () => {
    const server: Server = {
      people: { "anchor-a": personOf("anchor-a", "Person A") },
      candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]) },
      mergeAnswer: { code: 503, body: { detail: { state: "loading", error: null } } },
    };
    const { merges } = serve(server);
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe("2 candidates"));
    press("ArrowRight", true);
    press("m");
    server.stores = [{ ...store, state: "loading" }];
    fireEvent.click(await screen.findByRole("button", { name: "Merge 1 person" }));
    await waitFor(() => expect(screen.queryByTestId("candidate-count")).toBeNull());
    expect(merges).toHaveLength(1);

    // The reload unmounts the view, so only the carry can bring the selection back to the fresh result.
    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe("2 candidates"), { timeout: 5000 });
    await waitFor(() => expect(screen.getByTestId("selected-count").textContent).toBe("1 selected"));
    expect(screen.getByTestId("merge-note").textContent).toContain("nothing was merged. The selection is kept.");
  });

  it("keeps the confirmation's selection and slider through a store reload when a fresh result arrived behind it", async () => {
    const wide = result("anchor-a", ["c0", "c1"]);
    wide.candidates[1].best_distance = 0.45;
    const server: Server = {
      people: { "anchor-a": personOf("anchor-a", "Person A"), "anchor-b": personOf("anchor-b", "Person B") },
      candidates: { "anchor-a": wide },
      mergeAnswer: { code: 503, body: { detail: { state: "loading", error: null } } },
    };
    const { merges } = serve(server);
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe("1 candidate"));
    fireEvent.change(screen.getByRole("slider"), { target: { value: "0.5" } });
    press("ArrowRight", true);
    press("ArrowRight", true);
    expect(screen.getByTestId("selected-count").textContent).toBe("2 selected");
    showAnchor("anchor-b");
    await waitFor(() => expect(screen.getByTestId("anchor-notice").textContent).toContain("loading Person B"));
    press("m");

    showAnchor("anchor-a");
    await waitFor(() => expect(screen.queryByTestId("anchor-notice")).toBeNull());
    expect(screen.getByTestId("selected-count").textContent).toBe("0 selected");
    server.stores = [{ ...store, state: "loading" }];
    fireEvent.click(await screen.findByRole("button", { name: "Merge 2 people" }));
    await waitFor(() => expect(screen.queryByTestId("candidate-count")).toBeNull());
    expect(merges[0]).toMatchObject({ anchor_id: "anchor-a", found_by: { source: "candidates", cap: 0.5 } });

    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe("2 candidates"), { timeout: 5000 });
    await waitFor(() => expect(screen.getByTestId("selected-count").textContent).toBe("2 selected"));
    expect(screen.getByTestId("slider-value").textContent).toBe("0.50");
  });

  it("gives the confirmation's selection and slider back when the store refuses it and reads ready again", async () => {
    const wide = result("anchor-a", ["c0", "c1"]);
    wide.candidates[1].best_distance = 0.45;
    serve({
      people: { "anchor-a": personOf("anchor-a", "Person A"), "anchor-b": personOf("anchor-b", "Person B") },
      candidates: { "anchor-a": wide },
      mergeAnswer: { code: 503, body: { detail: { state: "loading", error: null } } },
    });
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe("1 candidate"));
    fireEvent.change(screen.getByRole("slider"), { target: { value: "0.5" } });
    press("ArrowRight", true);
    press("ArrowRight", true);
    showAnchor("anchor-b");
    await waitFor(() => expect(screen.getByTestId("anchor-notice").textContent).toContain("loading Person B"));
    press("m");

    showAnchor("anchor-a");
    await waitFor(() => expect(screen.queryByTestId("anchor-notice")).toBeNull());
    expect(screen.getByTestId("selected-count").textContent).toBe("0 selected");
    fireEvent.click(await screen.findByRole("button", { name: "Merge 2 people" }));
    await waitFor(() => expect(screen.getByTestId("merge-note").textContent).toContain("The selection is kept."));
    expect(screen.getByTestId("selected-count").textContent).toBe("2 selected");
    expect(screen.getByTestId("slider-value").textContent).toBe("0.50");
  });

  it("gives the confirmation's selection back only to its own anchor's result when the store refuses it", async () => {
    const server: Server = {
      people: { "anchor-a": personOf("anchor-a", "Person A"), "anchor-b": personOf("anchor-b", "Person B") },
      candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]), "anchor-b": result("anchor-b", ["c0", "c1"]) },
      mergeAnswer: { code: 503, body: { detail: { state: "loading", error: null } } },
    };
    serve(server);
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe("2 candidates"));
    press("ArrowRight", true);
    press("ArrowRight", true);
    press("m");
    showAnchor("anchor-b");
    await waitFor(() => expect(shownAnchor("anchor-b")).not.toBeNull());

    delete server.candidates["anchor-a"];
    showAnchor("anchor-a");
    await waitFor(() => expect(screen.getByTestId("anchor-notice").textContent).toContain("Showing results for Person B, loading Person A"));
    fireEvent.click(await screen.findByRole("button", { name: "Merge 2 people" }));
    await waitFor(() => expect(screen.getByTestId("merge-note").textContent).toContain("The selection is kept."));
    expect(screen.getByTestId("selected-count").textContent).toBe("0 selected");
  });

  it("does not carry a selection to the loading anchor when the store refuses the merge", async () => {
    const later = deferred<CandidatesResponse>();
    await mismatch({ later: { "anchor-b": later.promise }, mergeAnswer: { code: 503, body: { detail: { state: "loading", error: null } } } });
    press("m");
    fireEvent.click(await screen.findByRole("button", { name: "Merge 1 person" }));
    await waitFor(() => expect(screen.getByTestId("merge-note").textContent).toContain("nothing was merged"));
    expect(screen.getByTestId("merge-note").textContent).not.toContain("The selection is kept");
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }));

    await act(async () => later.resolve(result("anchor-b", ["c0", "c1"])));
    await waitFor(() => expect(shownAnchor("anchor-b")).not.toBeNull());
    expect(screen.getByTestId("selected-count").textContent).toBe("0 selected");
  });

  it("does not say the selection is kept when the store refuses a confirmation the loading anchor's result arrived behind", async () => {
    const later = deferred<CandidatesResponse>();
    const stores: StoreStatus[] = [];
    await mismatch({ later: { "anchor-b": later.promise }, mergeAnswer: { code: 503, body: { detail: { state: "loading", error: null } } }, stores });
    press("m");
    await act(async () => later.resolve(result("anchor-b", ["c0", "c1"])));
    await waitFor(() => expect(shownAnchor("anchor-b")).not.toBeNull());
    stores.push({ ...store, state: "loading" });
    fireEvent.click(await screen.findByRole("button", { name: "Merge 1 person" }));
    await waitFor(() => expect(screen.queryByTestId("candidate-count")).toBeNull());

    // The reload mounts the view again, so a carry kept for the open anchor would select its candidate on the fresh result.
    await waitFor(() => expect(shownAnchor("anchor-b")).not.toBeNull(), { timeout: 5000 });
    expect(screen.getByTestId("selected-count").textContent).toBe("0 selected");
    expect(screen.getByTestId("merge-note").textContent).toContain("nothing was merged");
    expect(screen.getByTestId("merge-note").textContent).not.toContain("The selection is kept");
  });

  it("keeps the confirmation's unmerged ids and slider when a fresh result for its anchor arrived behind it", async () => {
    const stopped: MergeRun = {
      ...run("anchor-a", "done", ["c0"]),
      outcome: "stopped",
      totals: { people: 2, faces: 0 },
      not_attempted: [{ id: "c1", kind: "person", reason: "stopped" }],
    };
    const wide = result("anchor-a", ["c0", "c1"]);
    // The unattempted id sits past the default slider, so only the slider the confirmation opened with keeps it in view.
    wide.candidates[1].best_distance = 0.45;
    serve({
      people: { "anchor-a": personOf("anchor-a", "Person A"), "anchor-b": personOf("anchor-b", "Person B") },
      candidates: { "anchor-a": wide },
      mergeAnswer: { code: 202, body: run("anchor-a", "running", ["c0", "c1"]) },
      polled: stopped,
    });
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe("1 candidate"));
    fireEvent.change(screen.getByRole("slider"), { target: { value: "0.5" } });
    expect(screen.getByTestId("candidate-count").textContent).toBe("2 candidates");
    press("ArrowRight", true);
    press("ArrowRight", true);
    expect(screen.getByTestId("selected-count").textContent).toBe("2 selected");
    showAnchor("anchor-b");
    await waitFor(() => expect(screen.getByTestId("anchor-notice").textContent).toContain("loading Person B"));
    press("m");

    showAnchor("anchor-a");
    await waitFor(() => expect(screen.queryByTestId("anchor-notice")).toBeNull());
    expect(screen.getByTestId("selected-count").textContent).toBe("0 selected");
    fireEvent.click(await screen.findByRole("button", { name: "Merge 2 people" }));
    const close = await screen.findByRole("button", { name: "Close" }, { timeout: 3000 });
    fireEvent.click(close);
    await waitFor(() => expect(screen.getByTestId("selected-count").textContent).toBe("1 selected"));
    expect(screen.getByTestId("slider-value").textContent).toBe("0.50");
    expect(screen.getByTestId("merge-banner").textContent).toContain("Merge stopped");
  });

  it("does not carry a selection to the loading anchor from a run a 409 showed", async () => {
    const { server } = await mismatch({});
    // Another tab's run into the loading anchor starts after this page loaded, so only the 409 shows it.
    server.current = run("anchor-b", "running", ["p1"]);
    server.polled = run("anchor-b", "done", ["p1"]);
    press("m");
    fireEvent.click(await screen.findByRole("button", { name: "Merge 1 person" }));
    fireEvent.click(await screen.findByRole("button", { name: "Show the running merge" }));
    const close = await screen.findByRole("button", { name: "Close" }, { timeout: 3000 });
    // The search the run starts again is the first to answer for the loading anchor.
    server.candidates["anchor-b"] = result("anchor-b", ["c0", "c1"]);
    fireEvent.click(close);
    expect(screen.getByTestId("merge-banner").textContent).toContain("into Person B");

    await waitFor(() => expect(shownAnchor("anchor-b")).not.toBeNull());
    expect(screen.getByTestId("selected-count").textContent).toBe("0 selected");
  });

  it("names the run's own anchor in the banner when the run ends while another anchor is open", async () => {
    serve({
      people: { "anchor-x": personOf("anchor-x", "Person X"), "anchor-y": personOf("anchor-y", "Person Y") },
      candidates: { "anchor-y": result("anchor-y", ["c0", "c1"]) },
      current: run("anchor-x", "running", ["p1", "p2"]),
      polled: run("anchor-x", "done", ["p1", "p2"]),
    });
    window.history.replaceState(null, "", workbenchHash("anchor-y", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("merge-headline").textContent).toBe("Merge completed"), { timeout: 3000 });
    fireEvent.click(screen.getByRole("button", { name: "Close" }));

    const banner = await screen.findByTestId("merge-banner");
    expect(banner.getAttribute("data-run-anchor")).toBe("anchor-x");
    await waitFor(() => expect(banner.textContent).toContain("Merged 2 people into Person X"));
    expect(screen.getByTestId("anchor-identity").textContent).toContain("Person Y");
  });

  it("attaches no merge view to an orientation run and holds off merging until it ends", async () => {
    const server: Server = {
      people: { "anchor-y": personOf("anchor-y", "Person Y") },
      candidates: { "anchor-y": result("anchor-y", ["c0", "c1"]) },
      current: orientationRun("running"),
    };
    serve(server);
    window.history.replaceState(null, "", workbenchHash("anchor-y", "unknown"));
    render(<Workbench status={status} />);
    expect((await screen.findByTestId("other-run-note")).textContent).toBe(ORIENTATION_NOTE);
    expect(screen.queryByTestId("merge-headline")).toBeNull();
    expect((screen.getByTitle(ORIENTATION_NOTE) as HTMLButtonElement).disabled).toBe(true);
    server.current = undefined;
    await waitFor(() => expect(screen.queryByTestId("other-run-note")).toBeNull(), { timeout: 3000 });
    expect(screen.queryByTitle(ORIENTATION_NOTE)).toBeNull();
    expect(screen.queryByTestId("merge-headline")).toBeNull();
  });

  it("holds off merging while a face detection request holds the slot, reading the slot again until it is free", async () => {
    const held: ActiveRun = {
      run_id: null,
      journal_id: null,
      held_id: "held-1",
      kind: "detection",
      state: "running",
      mode: "live",
      outcome: null,
      work: "face detection request",
      started_at: "2026-01-01T00:00:00+00:00",
      finished_at: null,
    };
    const server: Server = { people: { "anchor-y": personOf("anchor-y", "Person Y") }, candidates: { "anchor-y": result("anchor-y", ["c0", "c1"]) }, current: held };
    serve(server);
    window.history.replaceState(null, "", workbenchHash("anchor-y", "unknown"));
    render(<Workbench status={status} />);
    const note = "A face detection request is active, so no merge can start until it ends.";
    expect((await screen.findByTestId("other-run-note")).textContent).toBe(note);
    expect((screen.getByTitle(note) as HTMLButtonElement).disabled).toBe(true);
    server.current = undefined;
    await waitFor(() => expect(screen.queryByTestId("other-run-note")).toBeNull(), { timeout: 3000 });
    expect(screen.queryByTitle(note)).toBeNull();
    expect(screen.queryByTestId("merge-headline")).toBeNull();
  });

  it("reopens no merge view over the people browser for an orientation run", async () => {
    serve({ people: {}, candidates: {}, current: orientationRun("running") });
    window.history.replaceState(null, "", "#/workbench");
    render(<Workbench status={status} />);
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url) === "/api/merge/current")).toBe(true));
    await act(async () => new Promise((settle) => setTimeout(settle, 50)));
    expect(screen.queryByTestId("merge-headline")).toBeNull();
    expect(screen.queryByTestId("merge-progress-text")).toBeNull();
  });
});

// Coming back to the tab reads the run slot at once, so a test need not wait for the next poll.
const comeBack = () => act(async () => void document.dispatchEvent(new Event("visibilitychange")));

describe("a run that starts while the workbench is open", () => {
  const button = () => screen.getByRole("button", { name: /^Merge \d/ }) as HTMLButtonElement;
  const note = "A workbench merge is active, so no merge can start until it ends.";

  async function select(server: Server): Promise<void> {
    serve(server);
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe("2 candidates"));
    press("a");
    expect(button().disabled).toBe(false);
  }

  const opened = (): Server => ({ people: { "anchor-a": personOf("anchor-a", "Person A") }, candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]) } });

  it("holds off merging and opens nothing until Show progress is pressed, and lets go when the run ends", async () => {
    const server = opened();
    await select(server);
    server.current = run("anchor-x", "running", ["p1"]);
    await comeBack();
    expect(button().disabled).toBe(true);
    expect(button().title).toBe(note);
    expect(screen.getByTestId("other-run-note").textContent).toContain(note);
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
    press("m");
    expect(screen.queryByTestId("merge-dialog")).toBeNull();

    server.current = undefined;
    await comeBack();
    expect(button().disabled).toBe(false);
    expect(screen.queryByTestId("other-run-note")).toBeNull();

    server.current = run("anchor-x", "running", ["p1"]);
    server.polled = server.current;
    await comeBack();
    fireEvent.click(screen.getByRole("button", { name: "Show progress" }));
    expect(screen.getByTestId("merge-progress-text")).toBeTruthy();
    expect(screen.queryByTestId("other-run-note")).toBeNull();
  });

  async function closeReport(server: Server, ended: MergeRun): Promise<void> {
    server.current = undefined;
    server.polled = ended;
    const close = await screen.findByRole("button", { name: "Close" }, { timeout: 3000 });
    // The search that follows answers with a new result, which starts with no selection of its own.
    server.candidates["anchor-a"] = result("anchor-a", ["c0", "c1", "c2"].filter((id) => !ended.merged.some((item) => item.id === id)));
    fireEvent.click(close);
    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe(`${server.candidates["anchor-a"].candidates.length} candidates`));
  }

  async function showProgress(server: Server, running: MergeRun): Promise<void> {
    server.current = running;
    server.polled = running;
    await comeBack();
    fireEvent.click(screen.getByRole("button", { name: "Show progress" }));
  }

  it("keeps the selection after a run into another person", async () => {
    const server = opened();
    await select(server);
    await showProgress(server, run("anchor-x", "running", ["p1"]));
    await closeReport(server, run("anchor-x", "done", ["p1"]));
    expect(screen.getByTestId("selected-count").textContent).toBe("2 selected");
    expect(button().disabled).toBe(false);
  });

  it("drops only the merged ids after a run started elsewhere into the open person", async () => {
    const server = opened();
    await select(server);
    await showProgress(server, run("anchor-a", "running", ["c0"]));
    await closeReport(server, run("anchor-a", "done", ["c0"]));
    expect(screen.getByTestId("selected-count").textContent).toBe("1 selected");
  });

  it("keeps the confirmation's selection after a run into another person that a 409 showed", async () => {
    const server = opened();
    await select(server);
    press("m");
    const send = await screen.findByRole("button", { name: "Merge 2 people" });
    await waitFor(() => expect((send as HTMLButtonElement).disabled).toBe(false));
    server.current = run("anchor-x", "running", ["p1"]);
    server.polled = server.current;
    fireEvent.click(send);
    fireEvent.click(await screen.findByRole("button", { name: "Show the running merge" }));
    await closeReport(server, run("anchor-x", "done", ["p1"]));
    expect(screen.getByTestId("selected-count").textContent).toBe("2 selected");
  });

  it("says why the run cannot be seen to end, and only while one is named", async () => {
    const server = opened();
    await select(server);
    const answered = vi.mocked(fetch).getMockImplementation()!;
    let failing = true;
    vi.mocked(fetch).mockImplementation((url, init) => (failing && String(url) === "/api/merge/current" ? (answer(500, { detail: "The journal is busy" }) as unknown as Promise<Response>) : answered(url, init)));
    await comeBack();
    expect(screen.queryByTestId("other-run-note")).toBeNull();
    expect(document.body.textContent).not.toContain("The journal is busy");
    expect(button().disabled).toBe(false);

    failing = false;
    server.current = run("anchor-x", "running", ["p1"]);
    await comeBack();
    failing = true;
    await comeBack();
    expect(screen.getByTestId("other-run-note").textContent).toContain("Whether it has ended could not be read: The journal is busy");
    expect(button().disabled).toBe(true);
  });

  it("is not what its own merge is, which leaves merging on as soon as its report closes", async () => {
    const server: Server = { ...opened(), mergeAnswer: { code: 202, body: run("anchor-a", "running", ["c0"]) }, polled: run("anchor-a", "running", ["c0"]) };
    await select(server);
    press("m");
    fireEvent.click(await screen.findByRole("button", { name: "Merge 2 people" }));
    await screen.findByTestId("merge-progress-text");
    // The slot's answer stays behind the run's own, so only the run's end can free the action.
    server.current = run("anchor-a", "running", ["c0"]);
    await comeBack();
    expect(screen.queryByTestId("other-run-note")).toBeNull();
    server.polled = run("anchor-a", "done", ["c0"]);
    fireEvent.click(await screen.findByRole("button", { name: "Close" }, { timeout: 3000 }));
    expect(screen.queryByTestId("other-run-note")).toBeNull();
    expect(button().disabled).toBe(false);
  });
});

describe("Stored dismissals", () => {
  const counted = (text: string) => expect(screen.getByTestId("candidate-count").textContent).toBe(text);
  const chipLabel = () => screen.getByRole("group", { name: "Dismissed candidates" }).querySelector("button")?.textContent;

  async function open(server: Server): Promise<ReturnType<typeof serve>> {
    const served = serve(server);
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).not.toBe("No candidates yet"));
    return served;
  }

  // jsdom has no layout, so the virtual grid renders cards only when its scroller reports a size.
  beforeEach(() => {
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(800);
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(1200);
  });

  const people = { "anchor-a": personOf("anchor-a", "Person A"), "anchor-b": personOf("anchor-b", "Person B") };
  const showChip = () => fireEvent.click(screen.getByRole("button", { name: /dismissed$/ }));

  it("hides stored dismissals and shows them dimmed from the chip", async () => {
    await open({ people, candidates: { "anchor-a": result("anchor-a", ["c0", "c1", "c2"], ["c1"]) } });
    counted("2 candidates");
    expect(chipLabel()).toBe("1 dismissed");
    expect(document.querySelectorAll(".opacity-35")).toHaveLength(0);

    showChip();
    counted("3 candidates");
    expect(document.querySelectorAll(".opacity-35")).toHaveLength(1);
    expect(screen.getByRole("button", { name: /dismissed$/ }).getAttribute("aria-pressed")).toBe("true");

    showChip();
    counted("2 candidates");
  });

  it("counts only the stored dismissals that match a candidate of the result", async () => {
    await open({ people, candidates: { "anchor-a": result("anchor-a", ["c0", "c1"], ["gone-person", "c1"]) } });
    counted("1 candidate");
    expect(chipLabel()).toBe("1 dismissed");
  });

  it("stores a dismissal with X and drops the card from the selection", async () => {
    const { dismissals } = await open({ people, candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]) } });
    press("ArrowRight", true);
    expect(screen.getByTestId("selected-count").textContent).toBe("1 selected");
    press("x");
    await waitFor(() => expect(dismissals).toHaveLength(1));
    expect(dismissals).toEqual([{ path: "/api/dismissals", body: { anchor_id: "anchor-a", kind: "person", id: "c0", found_by: FOUND_BY } }]);
    counted("1 candidate");
    expect(screen.getByTestId("selected-count").textContent).toBe("0 selected");
    expect(chipLabel()).toBe("1 dismissed");
    expect(screen.queryByTestId("dismiss-note")).toBeNull();
  });

  it("says the slider's cap at the time of each dismissal, not the one it moves to before the request goes out", async () => {
    const first = deferred<void>();
    const { dismissals } = await open({
      people,
      candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]) },
      dismissReply: (_posted, before) => ({ code: 200, body: {}, after: before === 0 ? first.promise : undefined }),
    });
    showChip();
    press("ArrowRight");
    press("x");
    press("x");
    fireEvent.change(screen.getByRole("slider"), { target: { value: "0.3" } });
    press("x");
    fireEvent.change(screen.getByRole("slider"), { target: { value: "0.5" } });
    await act(async () => first.resolve());
    await waitFor(() => expect(dismissals).toHaveLength(3));
    const pair = { anchor_id: "anchor-a", kind: "person", id: "c0" };
    expect(dismissals.map((posted) => posted.body)).toEqual([
      { ...pair, found_by: FOUND_BY },
      pair,
      { ...pair, found_by: { source: "candidates", cap: 0.3 } },
    ]);
  });

  it("puts the card back and shows the error when the dismissal is refused", async () => {
    await open({ people, candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]) }, dismissAnswer: { code: 500, body: { detail: "state.db is read-only" } } });
    press("ArrowRight");
    press("x");
    expect((await screen.findByTestId("dismiss-note")).textContent).toContain("The dismissal could not be saved: state.db is read-only");
    counted("2 candidates");
    expect(chipLabel()).toBe("0 dismissed");
  });

  let afterRead = async () => {};
  const lost = async (before: string[], stored: string[] | null, reply: () => Response) => {
    const server: Server = { people, candidates: { "anchor-a": result("anchor-a", ["c0", "c1"], before) } };
    await open(server);
    if (stored === null) delete server.candidates["anchor-a"];
    else server.candidates["anchor-a"] = result("anchor-a", ["c0", "c1"], stored);
    const app = globalThis.fetch;
    let reads = 0;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/candidates")) reads += 1;
      return app(url, init);
    });
    // Waits for the read that follows a lost answer, and for what the page does with it.
    afterRead = async () => {
      await waitFor(() => expect(reads).toBe(1));
      await act(async () => void (await new Promise((done) => setTimeout(done, 0))));
    };
    proxied((url) => url.startsWith("/api/dismissals") || (stored === null && url.startsWith("/api/candidates")), reply);
  };
  const dismissNote = async () => (await screen.findByTestId("dismiss-note")).textContent;

  it.each(PROXY_REPLIES)("says nothing after %s where the read shows the dismissal stored", async (_name, reply) => {
    await lost([], ["c0"], reply);
    press("ArrowRight");
    press("x");
    await afterRead();
    expect(screen.queryByTestId("dismiss-note")).toBeNull();
    counted("1 candidate");
    expect(chipLabel()).toBe("1 dismissed");
  });

  it("puts the card back after a lost answer only where the read finds no dismissal", async () => {
    await lost([], [], PROXY_REPLIES[0][1]);
    press("ArrowRight");
    press("x");
    expect(await dismissNote()).toContain("The dismissal is not known to be saved: something between this page and the tool answered HTTP 504.");
    counted("2 candidates");
    expect(chipLabel()).toBe("0 dismissed");
  });

  it("leaves the card as the press left it where neither the answer nor the read arrives", async () => {
    await lost([], null, PROXY_REPLIES[0][1]);
    press("ArrowRight");
    press("x");
    expect(await dismissNote()).toContain("is not known to be saved");
    counted("1 candidate");
    expect(chipLabel()).toBe("1 dismissed");
  });

  it.each([
    ["cleared", [] as string[], "0 dismissed", null],
    ["kept", ["c0"], "1 dismissed", "The dismissal is not known to be cleared"],
  ])("shows the dismissal the server %s after a lost clear", async (_name, stored, chip, said) => {
    await lost(["c0"], stored, PROXY_REPLIES[1][1]);
    showChip();
    press("ArrowRight");
    press("x");
    await afterRead();
    if (said === null) expect(screen.queryByTestId("dismiss-note")).toBeNull();
    else expect(await dismissNote()).toContain(said);
    expect(chipLabel()).toBe(chip);
  });

  it.each([
    ["cleared", [] as string[], "0 dismissed", null],
    ["kept", ["c0"], "1 dismissed", "The dismissals are not known to be cleared"],
  ])("shows what the server %s after a lost clear of them all", async (_name, stored, chip, said) => {
    await lost(["c0"], stored, PROXY_REPLIES[0][1]);
    fireEvent.click(screen.getByRole("button", { name: "Clear all" }));
    fireEvent.click(screen.getByRole("button", { name: "Clear all dismissals" }));
    await afterRead();
    if (said === null) expect(screen.queryByTestId("dismiss-note")).toBeNull();
    else expect(await dismissNote()).toContain(said);
    expect(chipLabel()).toBe(chip);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("clears a stored dismissal with X on a shown dismissed card", async () => {
    const { dismissals } = await open({ people, candidates: { "anchor-a": result("anchor-a", ["c0", "c1"], ["c0"]) } });
    showChip();
    press("ArrowRight");
    press("x");
    await waitFor(() => expect(dismissals).toHaveLength(1));
    expect(dismissals).toEqual([{ path: "/api/dismissals/clear", body: { anchor_id: "anchor-a", kind: "person", id: "c0" } }]);
    expect(chipLabel()).toBe("0 dismissed");
    expect(document.querySelectorAll(".opacity-35")).toHaveLength(0);
  });

  it("keeps a dismissal when clearing it is refused", async () => {
    await open({ people, candidates: { "anchor-a": result("anchor-a", ["c0", "c1"], ["c0"]) }, dismissAnswer: { code: 500, body: { detail: "nope" } } });
    showChip();
    press("ArrowRight");
    press("x");
    expect((await screen.findByTestId("dismiss-note")).textContent).toContain("could not be cleared: nope");
    expect(chipLabel()).toBe("1 dismissed");
    expect(document.querySelectorAll(".opacity-35")).toHaveLength(1);
  });

  it("asks before clearing all, and clears only on the confirmation", async () => {
    const { dismissals } = await open({ people, candidates: { "anchor-a": result("anchor-a", ["c0", "c1", "c2"], ["c0", "c2"]) } });
    const clearAll = screen.getByRole("button", { name: "Clear all" });
    expect((clearAll as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(clearAll);
    expect(screen.getByRole("dialog", { name: "Clear all dismissals" })).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(dismissals).toEqual([]);
    counted("1 candidate");

    fireEvent.click(screen.getByRole("button", { name: "Clear all" }));
    fireEvent.click(screen.getByRole("button", { name: "Clear all dismissals" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(dismissals).toEqual([{ path: "/api/dismissals/clear-all", body: { anchor_id: "anchor-a" } }]);
    counted("3 candidates");
    expect(chipLabel()).toBe("0 dismissed");
    expect((screen.getByRole("button", { name: "Clear all" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("keeps the dismissals and shows the error when clearing all is refused", async () => {
    await open({ people, candidates: { "anchor-a": result("anchor-a", ["c0", "c1"], ["c0"]) }, dismissAnswer: { code: 500, body: { detail: "nope" } } });
    fireEvent.click(screen.getByRole("button", { name: "Clear all" }));
    fireEvent.click(screen.getByRole("button", { name: "Clear all dismissals" }));
    expect((await screen.findByTestId("dismiss-note")).textContent).toContain("could not be cleared: nope");
    counted("1 candidate");
    expect(chipLabel()).toBe("1 dismissed");
  });

  it("ignores a refused dismissal that answers after another anchor's result is on screen", async () => {
    const refused = deferred<void>();
    await open({
      people,
      candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]), "anchor-b": result("anchor-b", ["c0", "c1"], ["c0"]) },
      dismissAnswer: { code: 500, body: { detail: "late" }, after: refused.promise },
    });
    press("ArrowRight");
    press("x");
    counted("1 candidate");
    showAnchor("anchor-b");
    await waitFor(() => expect(shownAnchor("anchor-b")).not.toBeNull());
    counted("1 candidate");

    await act(async () => refused.resolve());
    await act(async () => new Promise((settle) => setTimeout(settle, 20)));
    counted("1 candidate");
    expect(chipLabel()).toBe("1 dismissed");
    expect(screen.queryByTestId("dismiss-note")).toBeNull();
  });

  it("keeps a card out of the selection when its refused clear puts the dismissal back", async () => {
    const clear = deferred<void>();
    const { dismissals } = await open({
      people,
      candidates: { "anchor-a": result("anchor-a", ["c0", "c1"], ["c0"]) },
      dismissReply: () => ({ code: 500, body: { detail: "nope" }, after: clear.promise }),
    });
    showChip();
    press("ArrowRight");
    press("x");
    await waitFor(() => expect(dismissals).toHaveLength(1));
    press(" ");
    expect(screen.getByTestId("selected-count").textContent).toBe("1 selected");
    await act(async () => clear.resolve());
    await screen.findByTestId("dismiss-note");
    expect(chipLabel()).toBe("1 dismissed");
    expect(screen.getByTestId("selected-count").textContent).toBe("0 selected");
  });

  it("sends the requests for one card in order, the clear after the add settles", async () => {
    const add = deferred<void>();
    const { dismissals } = await open({
      people,
      candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]) },
      dismissReply: (_posted, before) => ({ code: 200, body: {}, after: before === 0 ? add.promise : undefined }),
    });
    showChip();
    press("ArrowRight");
    press("x");
    press("x");
    await act(async () => new Promise((settle) => setTimeout(settle, 20)));
    expect(dismissals.map((posted) => posted.path)).toEqual(["/api/dismissals"]);
    await act(async () => add.resolve());
    await waitFor(() => expect(dismissals.map((posted) => posted.path)).toEqual(["/api/dismissals", "/api/dismissals/clear"]));
  });

  it("leaves the card dismissed when the first of three chained presses fails, as the later two settle in order", async () => {
    const first = deferred<void>();
    const { dismissals } = await open({
      people,
      candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]) },
      dismissReply: (_posted, before) => (before === 0 ? { code: 500, body: { detail: "late" }, after: first.promise } : { code: 200, body: {} }),
    });
    showChip();
    press("ArrowRight");
    press("x");
    press("x");
    press("x");
    await act(async () => first.resolve());
    await waitFor(() => expect(dismissals).toHaveLength(3));
    await act(async () => new Promise((settle) => setTimeout(settle, 20)));
    expect(dismissals.map((posted) => posted.path)).toEqual(["/api/dismissals", "/api/dismissals/clear", "/api/dismissals"]);
    expect(chipLabel()).toBe("1 dismissed");
    expect(screen.queryByTestId("dismiss-note")).toBeNull();
  });

  it("ignores a repeated X keydown", async () => {
    const { dismissals } = await open({ people, candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]) } });
    press("ArrowRight");
    fireEvent.keyDown(document.body, { key: "x", repeat: true });
    expect(dismissals).toEqual([]);
    expect(chipLabel()).toBe("0 dismissed");
  });

  it("keeps the person and anchor a clear-all question opened with when another result arrives", async () => {
    const later = deferred<CandidatesResponse>();
    const { dismissals } = await open({
      people,
      candidates: { "anchor-a": result("anchor-a", ["c0", "c1"], ["c0"]) },
      later: { "anchor-b": later.promise },
    });
    fireEvent.click(screen.getByRole("button", { name: "Clear all" }));
    showAnchor("anchor-b");
    await act(async () => later.resolve(result("anchor-b", ["d0", "d1"])));
    await waitFor(() => expect(shownAnchor("anchor-b")).not.toBeNull());
    const dialog = screen.getByRole("dialog", { name: "Clear all dismissals" });
    expect(dialog.textContent).toContain("Person A");
    expect(dialog.textContent).not.toContain("Person B");
    fireEvent.click(screen.getByRole("button", { name: "Clear all dismissals" }));
    await waitFor(() => expect(dismissals).toHaveLength(1));
    expect(dismissals[0]).toEqual({ path: "/api/dismissals/clear-all", body: { anchor_id: "anchor-a" } });
  });

  it("takes not dismissed as the baseline for a card after a clear-all succeeded", async () => {
    const { dismissals } = await open({
      people,
      candidates: { "anchor-a": result("anchor-a", ["c0", "c1"], ["c0"]) },
      dismissReply: (posted) => (posted.path === "/api/dismissals" ? { code: 500, body: { detail: "nope" } } : { code: 200, body: {} }),
    });
    fireEvent.click(screen.getByRole("button", { name: "Clear all" }));
    fireEvent.click(screen.getByRole("button", { name: "Clear all dismissals" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    counted("2 candidates");
    press("ArrowRight");
    press("x");
    await screen.findByTestId("dismiss-note");
    expect(dismissals.map((posted) => posted.path)).toEqual(["/api/dismissals/clear-all", "/api/dismissals"]);
    expect(chipLabel()).toBe("0 dismissed");
    counted("2 candidates");
  });

  it("says why Cancel and Clear all dismissals are disabled while the dismissals are being cleared", async () => {
    const pending = deferred<void>();
    await open({
      people,
      candidates: { "anchor-a": result("anchor-a", ["c0", "c1"], ["c0"]) },
      dismissReply: () => ({ code: 200, body: {}, after: pending.promise }),
    });
    fireEvent.click(screen.getByRole("button", { name: "Clear all" }));
    fireEvent.click(screen.getByRole("button", { name: "Clear all dismissals" }));
    const dialog = screen.getByRole("dialog", { name: "Clear all dismissals" });
    await waitFor(() => expect(within(dialog).getByRole("button", { name: "Clearing..." }).getAttribute("title")).toBe("The dismissals are being cleared"));
    expect(within(dialog).getByRole("button", { name: "Cancel" }).getAttribute("title")).toBe("The dismissals are being cleared");
    await act(async () => pending.resolve());
  });

  it("says the merge waits on the tool status before it can start", async () => {
    serve({ people: { "anchor-a": personOf("anchor-a", "Person A") }, candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]) } });
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={null} />);
    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe("2 candidates"));
    expect(screen.getByRole("button", { name: /^Merge/ }).getAttribute("title")).toBe("Waiting to read the tool's status before a merge can start");
  });

  it("posts the clear-all only after a pending add settles", async () => {
    const add = deferred<void>();
    const { dismissals } = await open({
      people,
      candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]) },
      dismissReply: (posted) => ({ code: 200, body: {}, after: posted.path === "/api/dismissals" ? add.promise : undefined }),
    });
    press("ArrowRight");
    press("x");
    await waitFor(() => expect(dismissals).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Clear all" }));
    fireEvent.click(screen.getByRole("button", { name: "Clear all dismissals" }));
    await act(async () => new Promise((settle) => setTimeout(settle, 20)));
    expect(dismissals.map((posted) => posted.path)).toEqual(["/api/dismissals"]);
    await act(async () => add.resolve());
    await waitFor(() => expect(dismissals.map((posted) => posted.path)).toEqual(["/api/dismissals", "/api/dismissals/clear-all"]));
  });

  it("fills in the dialog's name when the person read arrives after it opened", async () => {
    const read = deferred<void>();
    await open({ people, candidates: { "anchor-a": result("anchor-a", ["c0", "c1"], ["c0"]) }, peopleLater: { "anchor-a": read.promise } });
    fireEvent.click(screen.getByRole("button", { name: "Clear all" }));
    const dialog = screen.getByRole("dialog", { name: "Clear all dismissals" });
    expect(dialog.textContent).not.toContain("Person A");
    await act(async () => read.resolve());
    await waitFor(() => expect(dialog.textContent).toContain("Person A"));
  });

  it("resets the confirmed state of a card dismissed earlier in the session when a clear-all succeeds", async () => {
    const { dismissals } = await open({
      people,
      candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]) },
      dismissReply: (posted, before) => (posted.path === "/api/dismissals" && before > 0 ? { code: 500, body: { detail: "nope" } } : { code: 200, body: {} }),
    });
    press("ArrowRight");
    press("ArrowRight");
    press("x");
    await waitFor(() => expect(dismissals).toHaveLength(1));
    expect(dismissals[0].body).toEqual({ anchor_id: "anchor-a", kind: "person", id: "c1", found_by: FOUND_BY });
    counted("1 candidate");

    fireEvent.click(screen.getByRole("button", { name: "Clear all" }));
    fireEvent.click(screen.getByRole("button", { name: "Clear all dismissals" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    counted("2 candidates");

    press("ArrowRight");
    press("x");
    await screen.findByTestId("dismiss-note");
    expect(dismissals[2].body).toEqual({ anchor_id: "anchor-a", kind: "person", id: "c1", found_by: FOUND_BY });
    expect(chipLabel()).toBe("0 dismissed");
    counted("2 candidates");
  });
});

describe("the close-to-another chip", () => {
  const sam = { person_id: "sam", name: "Sam", is_hidden: false, distance: 0.23, face_id: "sam-face" };
  function warned(anchorId: string): CandidatesResponse {
    const found = result(anchorId, ["c0", "c1", "c2"]);
    found.candidates = found.candidates.map((each, index) => (index === 0 ? each : { ...each, also_close_to: sam }));
    return found;
  }
  const people = { "anchor-a": personOf("anchor-a", "Person A"), "anchor-b": personOf("anchor-b", "Person B") };
  const chip = () => screen.queryByRole("button", { name: /near others$/ });
  const count = () => screen.getByTestId("candidate-count").textContent;

  beforeEach(() => {
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(800);
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(1200);
  });

  async function open(found: CandidatesResponse): Promise<void> {
    serve({ people, candidates: { "anchor-a": found, "anchor-b": warned("anchor-b") } });
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(count()).toBe("3 candidates"));
  }

  it("is absent when no candidate is warned", async () => {
    await open(result("anchor-a", ["c0", "c1", "c2"]));
    expect(chip()).toBeNull();
  });

  it("stays, counting 0, when the slider is below every warned card", async () => {
    await open(warned("anchor-a"));
    fireEvent.change(screen.getByRole("slider"), { target: { value: "0.2" } });
    expect(count()).toBe("0 candidates");
    expect(chip()?.textContent).toBe("0 near others");
    expect(chip()?.getAttribute("aria-pressed")).toBe("false");
  });

  it("counts what pressing it shows, keeps the other filters, and leaves a hidden selection out of view", async () => {
    await open(warned("anchor-a"));
    expect(chip()?.textContent).toBe("2 near others");
    press("ArrowRight", true);
    expect(screen.getByTestId("selected-count").textContent).toBe("1 selected");

    fireEvent.click(chip() as HTMLElement);
    expect(count()).toBe("2 candidates");
    expect(chip()?.getAttribute("aria-pressed")).toBe("true");
    expect(chip()?.textContent).toBe("2 near others");
    press("Escape");

    fireEvent.change(screen.getByRole("spinbutton", { name: "Min faces" }), { target: { value: "3" } });
    expect(chip()?.textContent).toBe("0 near others");
    fireEvent.change(screen.getByRole("spinbutton", { name: "Min faces" }), { target: { value: "1" } });
    fireEvent.click(chip() as HTMLElement);
    expect(count()).toBe("3 candidates");
  });

  it("starts released again for a new anchor", async () => {
    await open(warned("anchor-a"));
    fireEvent.click(chip() as HTMLElement);
    showAnchor("anchor-b");
    await waitFor(() => expect(count()).toBe("3 candidates"));
    expect(chip()?.getAttribute("aria-pressed")).toBe("false");
  });
});

describe("Workbench hover text", () => {
  it("says what the filters, sort, and sliders do without changing their accessible names", async () => {
    serve({ people: { "anchor-a": personOf("anchor-a", "Person A") }, candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]) } });
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe("2 candidates"));
    const radio = (name: string) => screen.getByRole("radio", { name });
    expect(radio("People").getAttribute("title")).toBe("Show only the candidates that are people");
    expect(radio("Loose faces").getAttribute("title")).toBe("Show only the loose faces, which no person owns");
    expect(radio("Loose faces").textContent).toBe("Loose");
    expect(radio("Small cards").getAttribute("title")).toBe("Show small candidate cards");
    expect(screen.getByRole("button", { name: "Unnamed only" }).getAttribute("title")).toContain("This filters the view only.");
    expect(screen.getByRole("button", { name: "Hidden" }).getAttribute("title")).toBe("Include the candidates hidden in Immich. This filters the view only.");
    expect(screen.getByRole("spinbutton", { name: "Min faces" }).getAttribute("title")).toContain("fewer faces than this");
    expect(screen.getByRole("combobox", { name: "Sort" }).getAttribute("title")).toContain("This changes the view only.");
    expect(screen.getByRole("slider").getAttribute("title")).toContain("This filters the view only.");
    expect(screen.getByRole("button", { name: "Change person" }).getAttribute("title")).toContain("choose another person");
    expect(screen.getByRole("separator", { name: "Resize inspector" }).getAttribute("title")).toContain("resize the inspector");
  });

  it("says the merge button opens a confirmation that says whether dry run applies, and why it waits", async () => {
    serve({ people: { "anchor-a": personOf("anchor-a", "Person A") }, candidates: { "anchor-a": result("anchor-a", ["c0", "c1"]) } });
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe("2 candidates"));
    const merge = () => screen.getByRole("button", { name: /^Merge/ });
    expect(merge().getAttribute("title")).toBe("Select candidates to merge");
    press("ArrowRight", true);
    expect(merge().getAttribute("title")).toBe(
      "Open the merge confirmation for the selected candidates (M). Nothing is sent to Immich until you confirm, and the confirmation says whether dry run applies.",
    );
  });
});

describe("the focus across a new search", () => {
  const people = { "anchor-a": personOf("anchor-a", "Person A"), "anchor-b": personOf("anchor-b", "Person B") };
  const ids = ["c0", "c1", "c2", "c3"];
  const focused = () => document.querySelector('[data-candidate-id][tabindex="0"]')?.getAttribute("data-candidate-id") ?? null;
  const chosen = () => [...document.querySelectorAll('[data-candidate-id][data-selected="true"]')].map((each) => each.getAttribute("data-candidate-id"));
  const order = () => [...document.querySelectorAll("[data-candidate-id]")].map((each) => each.getAttribute("data-candidate-id"));
  const viewer = () => screen.queryByTestId("lightbox");

  beforeEach(() => {
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(800);
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(1200);
  });

  async function openOnThird(): Promise<Server> {
    const server: Server = { people, candidates: { "anchor-a": result("anchor-a", ids) } };
    serve(server);
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(order()).toEqual(ids));
    for (let step = 0; step < 3; step += 1) press("ArrowRight");
    expect(focused()).toBe("c2");
    return server;
  }

  async function searchAgain(server: Server, next: readonly string[]): Promise<void> {
    server.candidates["anchor-a"] = result("anchor-a", next);
    showAnchor("anchor-b");
    showAnchor("anchor-a");
    await waitFor(() => expect(order()).toEqual(next));
  }

  it("stays on its candidate, which Space then selects and the viewer keeps showing", async () => {
    const server = await openOnThird();
    press("Enter");
    expect(viewer()?.textContent).toContain("3 of 4");
    await searchAgain(server, ["c3", "c1", "c0", "c2"]);
    expect(viewer()?.textContent).toContain("4 of 4");
    press("Escape");
    expect(focused()).toBe("c2");
    press(" ");
    expect(chosen()).toEqual(["c2"]);
  });

  it("stays through two results that nothing touched", async () => {
    const server = await openOnThird();
    await searchAgain(server, ["c0", "c1", "c3"]);
    await searchAgain(server, ["c2", "c0", "c1", "c3"]);
    expect(focused()).toBe("c2");
  });

  it("starts a Shift range where the last move began", async () => {
    const server = await openOnThird();
    press("ArrowRight", true);
    await searchAgain(server, [...ids, "c4"]);
    press("ArrowRight", true);
    expect(focused()).toBe("c4");
    expect(chosen()).toEqual(["c2", "c3", "c4"]);
  });

  it("keeps the start of a Shift range that is in view, shrinking as the focus moves back", async () => {
    await openOnThird();
    press("ArrowRight", true);
    press("ArrowLeft", true);
    expect(chosen()).toEqual(["c2"]);
    press("ArrowLeft", true);
    expect(chosen()).toEqual(["c1", "c2"]);
  });

  it("starts a Shift range at the nearest card where the focused one and the range start are gone", async () => {
    const server = await openOnThird();
    await searchAgain(server, ["c0", "c1", "c3", "c4"]);
    press("ArrowRight", true);
    expect(chosen()).toEqual(["c1"]);
    press("ArrowRight", true);
    expect(chosen()).toEqual(["c1", "c3"]);
    press("ArrowRight", true);
    press("ArrowLeft", true);
    expect(chosen()).toEqual(["c1", "c3"]);
  });

  it("starts a Shift range at the nearest card where the slider hides the focused one and the range start", async () => {
    const spread = result("anchor-a", ids);
    spread.candidates[2].best_distance = 0.3;
    spread.candidates[3].best_distance = 0.31;
    serve({ people, candidates: { "anchor-a": spread } });
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(order()).toEqual(ids));
    for (let step = 0; step < 3; step += 1) press("ArrowRight");
    fireEvent.change(screen.getByRole("slider"), { target: { value: "0.25" } });
    expect(order()).toEqual(["c0", "c1"]);
    press("ArrowLeft", true);
    expect(chosen()).toEqual(["c1"]);
    press("ArrowLeft", true);
    expect(chosen()).toEqual(["c0", "c1"]);
    press("ArrowRight", true);
    expect(chosen()).toEqual(["c1"]);
  });

  it.each([
    ["an arrow", false, []],
    ["Shift and an arrow", true, ["c2"]],
  ])("goes to a card it knew, not one only the new search lists, on %s", async (_name, shift, selected) => {
    const server = await openOnThird();
    press("ArrowLeft");
    press("ArrowLeft");
    await searchAgain(server, ["c2", "c3", "n0"]);
    press("ArrowRight", shift);
    expect(focused()).toBe("c2");
    expect(chosen()).toEqual(selected);
  });

  it("keeps the cards an earlier Shift range selected once the slider hides its start", async () => {
    const spread = result("anchor-a", ids);
    spread.candidates[2].best_distance = 0.3;
    serve({ people, candidates: { "anchor-a": spread } });
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(order()).toEqual(["c0", "c1", "c3", "c2"]));
    for (let step = 0; step < 4; step += 1) press("ArrowRight");
    press("ArrowLeft", true);
    press("ArrowLeft", true);
    expect(chosen()).toEqual(["c1", "c3", "c2"]);
    fireEvent.change(screen.getByRole("slider"), { target: { value: "0.25" } });
    press("ArrowLeft", true);
    fireEvent.change(screen.getByRole("slider"), { target: { value: "0.4" } });
    expect(chosen()).toEqual(["c0", "c1", "c3", "c2"]);
  });

  it("shows the first card in the inspector once a merge took the focused one", async () => {
    const server = await openOnThird();
    const inspected = () => screen.getByTestId("inspector").getAttribute("data-candidate");
    press(" ");
    expect(inspected()).toBe("c2");
    server.mergeAnswer = { code: 202, body: run("anchor-a", "running", ["c2"]) };
    server.polled = run("anchor-a", "done", ["c2"]);
    press("m");
    fireEvent.click(await screen.findByRole("button", { name: "Merge 1 person" }));
    const close = await screen.findByRole("button", { name: "Close" }, { timeout: 3000 });
    server.candidates["anchor-a"] = result("anchor-a", ["c0", "c1", "c3"]);
    fireEvent.click(close);
    await waitFor(() => expect(order()).toEqual(["c0", "c1", "c3"]));
    expect(focused()).toBeNull();
    expect(inspected()).toBe("c0");
  });

  it("offers to open the inspector's photo only where a card is focused", async () => {
    const server = await openOnThird();
    const offered = () => screen.queryByRole("button", { name: "Open photo (Enter)" });
    expect(offered()).not.toBeNull();
    await searchAgain(server, ["c0", "c3"]);
    expect(screen.getByTestId("inspector").getAttribute("data-candidate")).toBe("c0");
    expect(offered()).toBeNull();
    press("ArrowRight");
    expect(offered()).not.toBeNull();
  });

  it("leaves the keys nothing to act on where the candidate is gone, until an arrow goes to the nearest card", async () => {
    const server = await openOnThird();
    await searchAgain(server, ["c0", "c3"]);
    expect(focused()).toBeNull();
    press(" ");
    expect(chosen()).toEqual([]);
    press("ArrowLeft");
    expect(focused()).toBe("c3");
  });

  it("closes the viewer where the candidate is gone, and the keys are the grid's again", async () => {
    const server = await openOnThird();
    press("Enter");
    await searchAgain(server, ["c0", "c3"]);
    expect(viewer()).toBeNull();
    press("ArrowLeft");
    expect(focused()).toBe("c3");
    expect(viewer()).toBeNull();
  });

  it("starts at the first card for another person, and again on the way back", async () => {
    const server = await openOnThird();
    server.candidates["anchor-b"] = result("anchor-b", ["p0", "p1", "c2"]);
    showAnchor("anchor-b");
    await waitFor(() => expect(order()).toEqual(["p0", "p1", "c2"]));
    expect(focused()).toBe("p0");
    delete server.candidates["anchor-b"];
    showAnchor("anchor-a");
    await waitFor(() => expect(order()).toEqual(ids));
    expect(focused()).toBe("c0");
  });

  it("stays beside the ids a run left selected", async () => {
    const server = await openOnThird();
    press(" ");
    press("ArrowRight");
    press(" ");
    press("ArrowLeft");
    server.mergeAnswer = { code: 202, body: run("anchor-a", "running", ["c2", "c3"]) };
    server.polled = { ...run("anchor-a", "done", ["c2"]), outcome: "stopped", not_attempted: [{ id: "c3", kind: "person", reason: "stopped" }] };
    press("m");
    fireEvent.click(await screen.findByRole("button", { name: "Merge 2 people" }));
    const close = await screen.findByRole("button", { name: "Close" }, { timeout: 3000 });
    server.candidates["anchor-a"] = result("anchor-a", ["c3", "c0", "c1"]);
    fireEvent.click(close);
    await waitFor(() => expect(order()).toEqual(["c3", "c0", "c1"]));
    expect(chosen()).toEqual(["c3"]);
    expect(focused()).toBeNull();
  });

  it("keeps the viewer open when a face move ends and the candidate sits past the default slider", async () => {
    const wide = result("anchor-a", ["c0", "c1"]);
    wide.candidates[1].best_distance = 0.45;
    const moving: FaceMoveRun = {
      run_id: "7",
      journal_id: 7,
      kind: "face_move",
      state: "running",
      mode: "live",
      outcome: null,
      person_id: "anchor-b",
      target_id: "anchor-a",
      totals: { faces: 1 },
      done: { faces_moved: 0 },
      target_created: false,
      moved: [],
      failed: [],
      not_attempted: [],
      in_flight: [],
      unsent: [],
      error: null,
      started_at: "2026-01-01T00:00:00+00:00",
      finished_at: null,
      undo_run_id: null,
      unfinished_undo_id: null,
    };
    const server: Server = { people, candidates: { "anchor-a": wide }, current: moving, polled: moving };
    serve(server);
    window.history.replaceState(null, "", workbenchHash("anchor-a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe("1 candidate"));
    fireEvent.change(screen.getByRole("slider"), { target: { value: "0.5" } });
    press("ArrowRight");
    press("ArrowRight");
    press("Enter");
    expect(viewer()?.textContent).toContain("2 of 2");
    const next = structuredClone(wide);
    next.candidates.unshift(candidate("c9", 0.2));
    server.candidates["anchor-a"] = next;
    server.current = undefined;
    server.polled = { ...moving, state: "done", outcome: "completed", finished_at: "2026-01-01T00:01:00+00:00" };
    await waitFor(() => expect(viewer()?.textContent).toContain("3 of 3"), { timeout: 4000 });
  });
});
