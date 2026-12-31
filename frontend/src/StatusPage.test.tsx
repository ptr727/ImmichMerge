import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { FROM_APP, fetchAnswering, quietPipeline } from "./testStubs";
import type { CheckState, Pipeline, PipelineCheck, Status, StepId } from "./types";

const status = {
  tool: { version: "1.2.3", config_dir: "/config", settings_error: null },
  settings: { dry_run: false, allow_immich_config_writes: false },
  immich: { url: "http://immich-server.example.invalid:2283", external_url: null, reachable: true, version: "4.0.0", error: null },
  key: { present: true, permissions: null, error: null },
  admin_key: { present: false, permissions: null, error: null },
  modes: { merge_enabled: false, settings_readable: false, settings_writable: false },
  version_check: { tested_lowest: "4.0.0", tested_highest: "4.0.0", in_range: true, override: false, merge_allowed: true },
  database: { reachable: true, schema_ok: true, missing: [], counts: {}, error: null },
} as unknown as Status;

afterEach(() => {
  cleanup();
  window.location.hash = "";
  vi.unstubAllGlobals();
});

// A null pipeline leaves that read pending, and a string fails it with that detail.
function serve(value: Status, pipeline: Pipeline | string | null) {
  const answer = fetchAnswering(value);
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string) => {
      if (!url.startsWith("/api/pipeline")) return answer(url);
      if (pipeline === null) return new Promise(() => {});
      const failed = typeof pipeline === "string";
      const body = failed ? { detail: pipeline } : pipeline;
      return Promise.resolve({ headers: FROM_APP, ok: !failed, status: failed ? 500 : 200, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });
    }),
  );
}

async function showStatus(value: Status) {
  window.location.hash = "#/status";
  serve(value, quietPipeline);
  render(<App />);
  await waitFor(() => expect(screen.getByText("Merge refused")).toBeTruthy());
}

describe("Status page smart_search", () => {
  it("names a missing or ungranted smart_search table, and says nothing where it is granted", async () => {
    await showStatus({ ...status, database: { ...status.database, smart_search: "granted" } } as Status);
    expect(screen.queryByText(/smart_search/)).toBeNull();
    cleanup();
    await showStatus({ ...status, database: { ...status.database, smart_search: "missing" } } as Status);
    expect(screen.getByText(/The smart_search table is missing from Immich's database/)).toBeTruthy();
    cleanup();
    await showStatus({ ...status, database: { ...status.database, smart_search: "not_granted" } } as Status);
    expect(screen.getByText(/GRANT SELECT ON smart_search TO peoplemerge_ro;/)).toBeTruthy();
  });
});

describe("Status page merge mode", () => {
  it("gives the permissions reason, not the version message, when the permissions cannot be read", async () => {
    await showStatus(status);
    expect(screen.getByText(/permissions could not be read.*whether it holds person\.merge is unknown/)).toBeTruthy();
    expect(screen.queryByText(/refused on this Immich version/)).toBeNull();
    expect(screen.queryByText(/only simulated/)).toBeNull();
  });

  it("gives the key reason when no key is set", async () => {
    await showStatus({ ...status, key: { present: false, permissions: null, error: null } } as Status);
    expect(screen.getByText(/No API key is set \(set IMMICH_API_KEY or IMMICH_API_KEY_FILE\), so merging is off/)).toBeTruthy();
    expect(screen.queryByText(/refused on this Immich version/)).toBeNull();
  });

  it("gives the key reason first and keeps the version note when both apply", async () => {
    await showStatus({ ...status, version_check: { ...status.version_check, in_range: false, merge_allowed: false } } as Status);
    expect(screen.getByText(/permissions could not be read.*whether it holds person\.merge is unknown/)).toBeTruthy();
    expect(screen.queryByText("Live merges are refused on this Immich version.")).toBeNull();
    const note = screen.getByText(/is outside the range this release was tested on/);
    expect(note.textContent).toContain("Turn dry run on in Settings, This tool, to simulate merges");
  });
});

const check = (key: string, state: CheckState, requiredBy: StepId[], missing: string[] = []): PipelineCheck => ({
  key,
  title: `Title of ${key}`,
  state,
  detail: `Detail of ${key}`,
  needed_by: ["people"],
  required_by: requiredBy,
  fix: state === "pass" ? null : { label: `Fix ${key}`, href: "http://immich.example.invalid/keys" },
  missing,
  use: "",
});

const keyed = { ...status, key: { present: true, permissions: ["user.read"], error: null } } as Status;

const lacking: Pipeline = {
  ...quietPipeline,
  checks: [
    check("passing", "pass", ["people"]),
    check("loose", "fail", [], ["face.update"]),
    check("undo", "fail", [], ["face.update", "person.create"]),
    check("merge", "fail", ["people"], ["person.merge"]),
    { ...check("here", "unknown", []), fix: { label: "Open Status", href: "#/status" } },
  ],
};

const card = (title: string) => within(screen.getByRole("heading", { name: title, level: 2 }).closest("section") as HTMLElement);

describe("Status page setup", () => {
  async function open(value: Status, pipeline: Pipeline | string | null) {
    window.location.hash = "#/status";
    serve(value, pipeline);
    render(<App />);
    await waitFor(() => expect(screen.getByText("Merge mode")).toBeTruthy());
  }

  it("lists every item with its fix, and names optional ones apart from failed ones", async () => {
    await open(keyed, lacking);
    const setup = card("Setup");
    await waitFor(() => expect(setup.getAllByRole("listitem")).toHaveLength(5));
    const item = (key: string) => within(document.querySelector<HTMLElement>(`[data-check="${key}"]`) as HTMLElement);
    expect(item("merge").getByText("Fail")).toBeTruthy();
    expect(item("merge").getByRole("link", { name: "Fix merge" })).toBeTruthy();
    expect(item("loose").getByText("Optional")).toBeTruthy();
    expect(item("passing").getByText("Pass")).toBeTruthy();
    expect(item("here").queryByRole("link")).toBeNull();
  });

  it("says in the key card what the key lacks, required names first and each once", async () => {
    await open(keyed, lacking);
    const key = card("API key");
    await waitFor(() => expect(key.getByText("3 missing").className).toContain("bg-warn-bg"));
    const chips = key.getAllByRole("listitem");
    expect(chips.map((chip) => chip.textContent)).toEqual(["person.merge", "face.update", "person.create", "user.read"]);
    expect(chips.map((chip) => chip.className.includes("bg-warn-bg"))).toEqual([true, true, true, false]);
    expect(key.getByText("Granted").compareDocumentPosition(chips[2]) & Node.DOCUMENT_POSITION_PRECEDING).toBeTruthy();
  });

  it("says all granted where nothing is missing", async () => {
    await open(keyed, { ...quietPipeline, checks: [check("merge", "pass", ["people"])] });
    await waitFor(() => expect(card("API key").getByText("all granted").className).toContain("bg-ok-bg"));
  });

  it("does not say all granted where the key's permissions are unread", async () => {
    await open(status, { ...quietPipeline, checks: [check("merge", "unknown", ["people"])] });
    await waitFor(() => expect(card("Setup").getByRole("list", { name: "Setup items" })).toBeTruthy());
    expect(screen.queryByText("all granted")).toBeNull();
    expect(card("API key").getByText("unknown")).toBeTruthy();
  });

  it("says unknown where the setup document could not read the permissions the status read", async () => {
    await open(keyed, { ...quietPipeline, checks: [check("permissions_merge", "unknown", ["people"])] });
    await waitFor(() => expect(card("Setup").getByRole("list", { name: "Setup items" })).toBeTruthy());
    expect(screen.queryByText("all granted")).toBeNull();
    expect(card("API key").getByText("unknown")).toBeTruthy();
  });

  it("holds the card's place while the document loads", async () => {
    await open(keyed, null);
    expect(card("Setup").getByRole("list", { name: "Loading setup items" })).toBeTruthy();
    expect(card("API key").getByText("checking")).toBeTruthy();
  });

  it("says in the card why the document could not be read", async () => {
    await open(keyed, "The server failed");
    await waitFor(() => expect(card("Setup").getByText(/could not be read: The server failed/)).toBeTruthy());
    expect(card("Setup").queryByRole("list")).toBeNull();
    expect(card("API key").getByText("unknown")).toBeTruthy();
  });

  it("follows the Pipeline page's link to the same item and its fix", async () => {
    serve(keyed, {
      ...lacking,
      steps: [{ id: "setup", title: "Check setup", state: "attention", detail: "1 required item needs attention.", work: null, link: { label: "Open Status for all setup items", href: "#/status" } }],
    });
    render(<App />);
    await waitFor(() => expect(screen.getByRole("link", { name: "Open Status for all setup items" })).toBeTruthy());
    expect(document.querySelector('[data-check="passing"]')).toBeNull();
    fireEvent.click(screen.getByRole("link", { name: "Open Status for all setup items" }));
    await waitFor(() => expect(card("Setup").getByRole("link", { name: "Fix merge" })).toBeTruthy());
  });
});
