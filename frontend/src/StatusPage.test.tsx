import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import type { Status } from "./types";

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

async function showStatus(value: Status) {
  window.location.hash = "#/status";
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, status: 200, json: () => Promise.resolve(value) }));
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
    expect(note.textContent).toContain("Set dry_run to true in config/settings.json to simulate merges");
  });
});
