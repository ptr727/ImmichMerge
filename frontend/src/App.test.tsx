import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App, { pageFromHash } from "./App";
import { FROM_APP, IdleObserver, TurnsServer, fetchAnswering, quietPipeline, sizedObserver } from "./testStubs";
import type { Status, Suspect } from "./types";

const status: Status = {
  tool: { version: "1.2.3", config_dir: "/config", settings_error: null },
  settings: {
    schema_version: 1,
    default_distance_cap: 0.6,
    merge_chunk_size: 50,
    dry_run: true,
    theme: "dark",
    allow_immich_config_writes: false,
  },
  immich: {
    url: "http://immich-server.example.invalid:2283",
    external_url: null,
    reachable: true,
    version: "4.0.0",
    error: null,
  },
  key: { present: true, permissions: ["person.merge", "person.read"], error: null },
  admin_key: { present: false, permissions: null, error: null },
  modes: { merge_enabled: false, settings_readable: false, settings_writable: false },
  version_check: { tested_lowest: "4.0.0", tested_highest: "4.0.0", in_range: true, override: false, merge_allowed: true },
  database: {
    reachable: true,
    schema_ok: false,
    missing: ["asset_face.personGroupId"],
    counts: { faces: 1234567 },
    error: null,
  },
};

afterEach(() => {
  cleanup();
  window.location.hash = "";
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("Status page", () => {
  it("renders cards from the status endpoint", async () => {
    window.location.hash = "#/status";
    vi.stubGlobal("fetch", fetchAnswering(status));
    render(<App />);
    await waitFor(() => expect(screen.getByText("4.0.0")).toBeTruthy());
    expect(screen.getByText("person.merge")).toBeTruthy();
    expect(screen.getByText("1,234,567")).toBeTruthy();
    expect(screen.getByText("asset_face.personGroupId")).toBeTruthy();
    expect(screen.getByText("Settings unavailable")).toBeTruthy();
    expect(screen.getAllByText("Dry-run").length).toBeGreaterThan(0);
  });

  it("tells a version-gated refusal apart from dry run", async () => {
    window.location.hash = "#/status";
    const gated: Status = {
      ...status,
      settings: { ...status.settings, dry_run: false },
      immich: { ...status.immich, version: "9.9.9" },
      version_check: { ...status.version_check, in_range: false, merge_allowed: false },
    };
    vi.stubGlobal("fetch", fetchAnswering(gated));
    render(<App />);
    await waitFor(() => expect(screen.getByText("Merge refused")).toBeTruthy());
    expect(screen.queryByText(/only simulated/)).toBeNull();
    expect(screen.getByText("Live merges are refused on this Immich version.")).toBeTruthy();
    const notes = screen.getAllByText(/Immich 9\.9\.9 is outside the range this release was tested on/);
    expect(notes.length).toBe(1);
    expect(notes[0].textContent).toContain("Turn dry run on in Settings, This tool, to simulate merges");
  });

  it("keeps the dry-run badge and the version note when dry run is on and the version is untested", async () => {
    window.location.hash = "#/status";
    const gated: Status = {
      ...status,
      immich: { ...status.immich, version: "9.9.9" },
      version_check: { ...status.version_check, in_range: false, merge_allowed: false },
    };
    vi.stubGlobal("fetch", fetchAnswering(gated));
    render(<App />);
    await waitFor(() => expect(screen.getByText(/Immich 9\.9\.9 is outside the range this release was tested on/)).toBeTruthy());
    expect(screen.getByText(/so live merging is refused\. Set IMMICHMERGE_ALLOW_UNTESTED_VERSION=true/)).toBeTruthy();
    expect(screen.queryByText("Merge refused")).toBeNull();
    expect(screen.getByText(/Dry run is on in Settings, This tool/)).toBeTruthy();
  });

  it("names a refused full-access key and an unreadable version", async () => {
    window.location.hash = "#/status";
    const gated: Status = {
      ...status,
      settings: { ...status.settings, dry_run: false },
      key: { present: true, permissions: ["all"], error: null },
      immich: { ...status.immich, version: null },
      version_check: { ...status.version_check, in_range: false, merge_allowed: false },
    };
    vi.stubGlobal("fetch", fetchAnswering(gated));
    render(<App />);
    await waitFor(() => expect(screen.getByText("Merge refused")).toBeTruthy());
    expect(screen.getByText(/version could not be read/)).toBeTruthy();
  });

  const settingsGated = (allowWrites: boolean, adminPermissions: string[]): Status => ({
    ...status,
    settings: { ...status.settings, allow_immich_config_writes: allowWrites },
    immich: { ...status.immich, version: "9.9.9" },
    admin_key: { present: true, permissions: adminPermissions, error: null },
    modes: { ...status.modes, settings_readable: true, settings_writable: false },
    version_check: { ...status.version_check, in_range: false, merge_allowed: false },
  });

  it("names the version gate as the reason readable settings cannot be changed", async () => {
    window.location.hash = "#/status";
    const gated = settingsGated(true, ["adminConfig.read", "adminConfig.update"]);
    vi.stubGlobal("fetch", fetchAnswering(gated));
    render(<App />);
    await waitFor(() => expect(screen.getByText("Settings read-only")).toBeTruthy());
    expect(screen.getByText("Immich settings can be read, but changes are refused on this Immich version.")).toBeTruthy();
    const notes = screen.getAllByText(/Immich 9\.9\.9 is outside/);
    expect(notes.length).toBe(1);
    expect(notes[0].textContent).toBe(
      "Immich 9.9.9 is outside the range this release was tested on (4.0.0 to 4.0.0), so live merging and settings changes are refused. Set IMMICHMERGE_ALLOW_UNTESTED_VERSION=true to lift this.",
    );
  });

  it("puts the writes toggle and the missing permission ahead of the version gate", async () => {
    window.location.hash = "#/status";
    const toggledOff = settingsGated(false, ["adminConfig.read", "adminConfig.update"]);
    vi.stubGlobal("fetch", fetchAnswering(toggledOff));
    render(<App />);
    await waitFor(() => expect(screen.getByText(/changes are turned off in this tool's settings/)).toBeTruthy());
    expect(screen.queryByText(/settings changes are refused/)).toBeNull();
    cleanup();
    const readOnlyKey = settingsGated(true, ["adminConfig.read"]);
    vi.stubGlobal("fetch", fetchAnswering(readOnlyKey));
    render(<App />);
    await waitFor(() => expect(screen.getByText("Immich settings can be read but not changed.")).toBeTruthy());
    expect(screen.queryByText(/settings changes are refused/)).toBeNull();
  });

  it("shows an error banner when the request fails", async () => {
    window.location.hash = "#/status";
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve("{}") }));
    render(<App />);
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("HTTP 502"));
  });
});

describe("Routing", () => {
  it("maps hashes to pages and defaults to the pipeline", () => {
    expect(pageFromHash("")).toBe("pipeline");
    expect(pageFromHash("#/")).toBe("pipeline");
    expect(pageFromHash("#/nowhere")).toBe("pipeline");
    expect(pageFromHash("#/nowhere?anchor=abc")).toBe("pipeline");
    expect(pageFromHash("#/workbench")).toBe("workbench");
    expect(pageFromHash("#/workbench?anchor=abc&mode=add")).toBe("workbench");
    expect(pageFromHash("#/status")).toBe("status");
    expect(pageFromHash("#/settings")).toBe("settings");
    expect(pageFromHash("#/orientation")).toBe("orientation");
  });

  it("shows the Orientation tab, with the setting an unconfigured queue names", async () => {
    window.location.hash = "#/orientation";
    vi.stubGlobal("ResizeObserver", IdleObserver);
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) =>
        Promise.resolve(
          url.startsWith("/api/orientation/")
            ? { headers: FROM_APP, ok: false, status: 503, text: () => Promise.resolve('{"detail":"IMMICHMERGE_DATABASE_URL is not set"}') }
            : { headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(url.startsWith("/api/pipeline") ? quietPipeline : status) },
        ),
      ),
    );
    render(<App />);
    expect(screen.getByRole("link", { name: "Orientation" }).getAttribute("aria-current")).toBe("page");
    await waitFor(() => expect(screen.getByTestId("suspects-error").textContent).toContain("IMMICHMERGE_DATABASE_URL is not set"));
  });

  it("opens the apply confirmation from the Orientation tab with the accepted turns, and starts the run there", async () => {
    window.location.hash = "#/orientation";
    vi.stubGlobal(
      "ResizeObserver",
      sizedObserver(() => ({ width: 600, height: 900 })),
    );
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(900);
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(600);
    vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(900);
    vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(600);
    const pending: Suspect = {
      asset_id: "00000000-0000-4000-8000-000000000001",
      width: 400,
      height: 300,
      edits: [],
      edits_fingerprint: "fp-1",
      face_count: 0,
      source: "import",
      pair_asset_id: null,
      paired: false,
      proposed_turn: 90,
      opinions: [],
      confidence: 0.9,
      status: "pending",
      undo: null,
      dismiss_answer: null,
      created_at: "2026-01-01T00:00:00+00:00",
      updated_at: "2026-01-01T00:00:00+00:00",
    };
    const counts = { source: { duplicates: 0, clip: 0, import: 1, search: 0, flag: 0, rotation: 0 }, status: { pending: 1, dismissed: 0, fixed: 0, "partner fixed": 0 } };
    const started = {
      run_id: "5",
      journal_id: 5,
      kind: "apply",
      state: "done",
      mode: "dry_run",
      outcome: "simulated",
      totals: { assets: 1 },
      done: 1,
      items: [{ asset_id: pending.asset_id, outcome: "simulated", detail: null, change_id: 1 }],
      dry_run_reason: "The dry run setting is on.",
      error: null,
      started_at: "2026-01-01T00:00:00+00:00",
      finished_at: "2026-01-01T00:00:01+00:00",
    };
    const posts: { url: string; body: unknown }[] = [];
    const turns = new TurnsServer(() => [pending]);
    const reply = (code: number, body: unknown) =>
      Promise.resolve({ headers: FROM_APP, ok: code < 300, status: code, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        const stored = turns.answer(url, init);
        if (stored !== null) return stored;
        if (init?.method === "POST") {
          posts.push({ url, body: JSON.parse(String(init.body)) });
          return reply(202, started);
        }
        if (url.startsWith("/api/orientation/suspects")) return reply(200, { total: 1, counts, suspects: [pending] });
        if (url === "/api/orientation/schedule") return reply(200, { interval_hours: 6, next_run_at: null, running: false, last: null });
        if (url.startsWith("/api/merges")) return reply(200, []);
        if (url.startsWith("/api/merge/")) return reply(404, { detail: "No run is active" });
        if (url === "/api/face-settings") return reply(200, { queues: null });
        if (url.startsWith("/api/pipeline")) return reply(200, quietPipeline);
        return reply(200, status);
      }),
    );
    render(<App />);
    const card = await waitFor(() => {
      const found = document.querySelector<HTMLElement>(`[data-asset-id="${pending.asset_id}"]`);
      expect(found).not.toBeNull();
      return found as HTMLElement;
    });
    fireEvent.keyDown(card, { key: "2" });
    fireEvent.keyDown(card, { key: "Enter" });
    await waitFor(() => expect((screen.getByRole("button", { name: "Apply 1 accepted" }) as HTMLButtonElement).disabled).toBe(false));
    // A confirmation left open by going back in the browser's history is gone on return.
    fireEvent.click(screen.getByRole("button", { name: "Apply 1 accepted" }));
    expect(screen.getByRole("dialog", { name: "Confirm turns" })).toBeTruthy();
    act(() => {
      window.location.hash = "#/status";
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    act(() => {
      window.location.hash = "#/orientation";
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    });
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply 1 accepted" })).toBeTruthy());
    expect(screen.queryByRole("dialog")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Apply 1 accepted" }));
    const dialog = screen.getByRole("dialog", { name: "Confirm turns" });
    expect(within(dialog).getByTestId("edit-mode").dataset.mode).toBe("dry_run");
    fireEvent.click(await within(dialog).findByRole("button", { name: "Simulate 1 turn" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(posts).toEqual([{ url: "/api/orientation/apply", body: { items: [{ asset_id: pending.asset_id, turn: 90, edits_fingerprint: "fp-1" }] } }]);
    expect(screen.getByTestId("run-headline").textContent).toBe("Simulated turning the photo, nothing was sent to Immich");
    // A dry run sent nothing, so the accepted turn stays for a live apply.
    expect(screen.getByTestId("accepted-count").textContent).toBe("1 turn accepted");

    // The card's own apply opens the compact confirmation, which Esc cancels without sending or losing the accepted turn.
    posts.length = 0;
    const current = () => document.querySelector<HTMLElement>(`[data-asset-id="${pending.asset_id}"]`) as HTMLElement;
    fireEvent.click(within(current()).getByRole("button", { name: "Apply this turn" }));
    expect(screen.getByRole("dialog", { name: "Confirm this turn" })).toBeTruthy();
    fireEvent.keyDown(document, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(posts).toEqual([]);
    expect(screen.getByTestId("accepted-count").textContent).toBe("1 turn accepted");
    // Enter confirms it, and starts the one-item run through the same route.
    fireEvent.click(within(current()).getByRole("button", { name: "Apply this turn" }));
    const compact = screen.getByRole("dialog", { name: "Confirm this turn" });
    await waitFor(() => expect((within(compact).getByRole("button", { name: "Simulate 1 turn" }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.keyDown(compact, { key: "Enter" });
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toEqual({ url: "/api/orientation/apply", body: { items: [{ asset_id: pending.asset_id, turn: 90, edits_fingerprint: "fp-1" }] } });
  });

  it("shows the workbench at its address and applies the theme from the settings", async () => {
    window.location.hash = "#/workbench";
    const light = { ...status, settings: { ...status.settings, theme: "light" as const } };
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) =>
        Promise.resolve({
          headers: FROM_APP,
          ok: true,
          status: 200,
          json: () =>
            Promise.resolve(
              url === "/api/store"
                ? {
                    state: "unconfigured",
                    error: "No face source",
                    faces: 0,
                    people: 0,
                    named_people: 0,
                    loose_faces: 0,
                    dimension: 0,
                    assignment_generation: 0,
                    expected_faces: null,
                  }
                : url.startsWith("/api/pipeline")
                  ? quietPipeline
                  : light,
            ),
        }),
      ),
    );
    render(<App />);
    await waitFor(() => expect(screen.getByText("The face store is not configured")).toBeTruthy());
    expect(screen.getByText("No face source")).toBeTruthy();
    await waitFor(() => expect(document.documentElement.classList.contains("dark")).toBe(false));
  });

  it("follows the browser's color scheme under the system theme, and stops listening when it goes", async () => {
    let scheme = false;
    const listeners = new Set<() => void>();
    vi.stubGlobal("matchMedia", (media: string) => ({
      media,
      get matches() {
        return scheme;
      },
      addEventListener: (_type: string, listener: () => void) => listeners.add(listener),
      removeEventListener: (_type: string, listener: () => void) => listeners.delete(listener),
    }));
    const system = { ...status, settings: { ...status.settings, theme: "system" as const } };
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(url.startsWith("/api/pipeline") ? quietPipeline : system) })),
    );
    window.location.hash = "#/";
    const view = render(<App />);
    const dark = () => document.documentElement.classList.contains("dark");
    await waitFor(() => expect(listeners.size).toBe(1));
    expect(dark()).toBe(false);
    for (const next of [true, false]) {
      scheme = next;
      act(() => listeners.forEach((listener) => listener()));
      expect(dark()).toBe(next);
    }
    view.unmount();
    expect(listeners.size).toBe(0);
  });

  it("follows a popstate that changes the page", async () => {
    window.location.hash = "#/status";
    const unconfigured = {
      state: "unconfigured",
      error: "No face source",
      faces: 0,
      people: 0,
      named_people: 0,
      loose_faces: 0,
      dimension: 0,
      assignment_generation: 0,
      expected_faces: null,
    };
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) =>
        Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(url === "/api/store" ? unconfigured : url.startsWith("/api/pipeline") ? quietPipeline : status) }),
      ),
    );
    render(<App />);
    expect(screen.getByRole("link", { name: "Status" }).getAttribute("aria-current")).toBe("page");
    act(() => {
      window.history.replaceState(null, "", "#/workbench");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    expect(screen.getByRole("link", { name: "Workbench" }).getAttribute("aria-current")).toBe("page");
    await waitFor(() => expect(screen.getByText("The face store is not configured")).toBeTruthy());
  });

  it("says what each page link opens, without changing the link's name", () => {
    window.location.hash = "#/status";
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<App />);
    expect(screen.getAllByRole("link")[0].textContent).toBe("Pipeline");
    expect(screen.getByRole("link", { name: "Pipeline" }).getAttribute("href")).toBe("#/");
    expect(screen.getByRole("link", { name: "Workbench" }).getAttribute("href")).toBe("#/workbench");
    expect(screen.getByRole("link", { name: "Workbench" }).getAttribute("title")).toBe("Find the people and loose faces that look like one person, and merge them");
    expect(screen.getByRole("link", { name: "Orientation" }).getAttribute("title")).toBe("Find photos shown sideways or upside down, and turn them");
    expect(screen.getByRole("link", { name: "Status" }).getAttribute("title")).toContain("whether merging is allowed");
    expect(screen.getByRole("link", { name: "Settings" }).getAttribute("title")).toContain("face recognition settings");
  });
});
