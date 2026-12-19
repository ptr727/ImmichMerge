import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import type { ChangeRecord, FaceSetting, FaceSettingsDocument, Status } from "./types";

const base: FaceSetting = {
  key: "machineLearning.facialRecognition.minFaces",
  scope: "admin",
  kind: "int",
  minimum: 1,
  maximum: 20,
  title: "Minimum recognized faces",
  meaning: "How many faces make a person.",
  effect: "Fewer faces means more people.",
  follow_up: "Run facial recognition on all faces.",
  destructive_follow_up: false,
  readable: true,
  value: 3,
  default: 3,
  source: "database",
  writable: true,
  write_block: null,
};

const locked: FaceSetting = {
  ...base,
  key: "machineLearning.facialRecognition.maxDistance",
  title: "Maximum face distance",
  kind: "float",
  value: 0.5,
  default: 0.5,
  source: "env",
  writable: false,
  write_block: "Set by an environment variable, so it cannot be changed here.",
};

const destructive: FaceSetting = {
  ...base,
  key: "user.faces.reset",
  scope: "user",
  title: "Reset people",
  follow_up: "Reset all people.",
  destructive_follow_up: true,
  value: true,
  default: false,
  kind: "bool",
  writable: false,
  write_block: "Read-only here.",
};

function document_(overrides: Partial<FaceSettingsDocument> = {}): FaceSettingsDocument {
  return {
    settings: [base, locked, destructive],
    queues: [
      { name: "faceDetection", active: 1, waiting: 2, paused: false, running: false },
      { name: "facialRecognition", active: 0, waiting: 4, paused: false, running: false },
    ],
    recognition_running: false,
    links: { settings: "http://immich.example.invalid/admin/system-settings", queues: "http://immich.example.invalid/admin/queues" },
    errors: [],
    ...overrides,
  };
}

const status = {
  tool: { settings_error: null },
  settings: { allow_immich_config_writes: false },
} as unknown as Status;

type Handler = (body: unknown) => { status?: number; body: unknown };

function stub(doc: FaceSettingsDocument, handlers: Record<string, Handler> = {}, changes: ChangeRecord[] = []) {
  const calls: { key: string; body: unknown }[] = [];
  const fetchMock = vi.fn((url: string, init?: { method?: string; body?: string }) => {
    const key = `${init?.method ?? "GET"} ${url}`;
    const body: unknown = init?.body === undefined ? undefined : JSON.parse(init.body);
    calls.push({ key, body });
    let result: { status?: number; body: unknown };
    if (handlers[key] !== undefined) result = handlers[key](body);
    else if (key === "GET /api/face-settings") result = { body: doc };
    else if (key === "GET /api/face-settings/changes") result = { body: changes };
    else if (key === "GET /api/status") result = { body: status };
    else result = { status: 404, body: { detail: `unexpected ${key}` } };
    const code = result.status ?? 200;
    return Promise.resolve({ ok: code < 400, status: code, json: () => Promise.resolve(result.body), text: () => Promise.resolve(JSON.stringify(result.body)) });
  });
  vi.stubGlobal("fetch", fetchMock);
  return calls;
}

function openSettings() {
  window.location.hash = "#/settings";
  render(<App />);
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.location.hash = "";
});

describe("Settings page", () => {
  it("renders value, default, source badge and the write block reason", async () => {
    stub(document_());
    openSettings();
    const card = (await screen.findByRole("heading", { name: "Maximum face distance" })).closest("section") as HTMLElement;
    expect(within(card).getAllByText("0.5")).toHaveLength(2);
    expect(within(card).getByText("env")).toBeTruthy();
    expect(within(card).getByText("Set by an environment variable, so it cannot be changed here.")).toBeTruthy();
    expect(within(card).queryByRole("button", { name: "Preview change" })).toBeNull();
    expect(screen.getByRole("heading", { name: "Immich server (all users)" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Your account" })).toBeTruthy();
    expect(screen.getAllByText("On").length).toBeGreaterThan(0);
  });

  it("marks only the destructive follow-up", async () => {
    stub(document_());
    openSettings();
    await screen.findByRole("heading", { name: "Reset people" });
    expect(screen.getAllByText("Destructive")).toHaveLength(1);
    const card = screen.getByRole("heading", { name: "Reset people" }).closest("section") as HTMLElement;
    expect(within(card).getByText("Destructive")).toBeTruthy();
  });

  it("previews, then applies with the fingerprint and shows the follow-up", async () => {
    const changes: ChangeRecord[] = [];
    const calls = stub(document_(), {
      "POST /api/face-settings/preview": () => ({
        body: { key: base.key, value: 5, changes: [{ path: "machineLearning.facialRecognition.minFaces", before: 3, after: 5 }], fingerprint: "fp1" },
      }),
      "POST /api/face-settings/apply": () => ({
        body: { key: base.key, before: 3, after: 5, change_id: 1, follow_up: "Run facial recognition on all faces now." },
      }),
    }, changes);
    openSettings();
    const input = await screen.findByLabelText("New value");
    expect(screen.queryByRole("button", { name: "Apply" })).toBeNull();
    fireEvent.change(input, { target: { value: "5" } });
    fireEvent.click(screen.getByRole("button", { name: "Preview change" }));
    await screen.findByText(/machineLearning\.facialRecognition\.minFaces: 3 -> 5/);
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    await screen.findByText(/Run facial recognition on all faces now\./);
    const apply = calls.find((c) => c.key === "POST /api/face-settings/apply");
    expect(apply?.body).toEqual({ key: base.key, value: 5, fingerprint: "fp1" });
    await waitFor(() => expect(calls.filter((c) => c.key === "GET /api/face-settings").length).toBeGreaterThan(1));
    expect(calls.filter((c) => c.key === "GET /api/face-settings/changes").length).toBeGreaterThan(1);
  });

  it("labels a bool setting with the value the checkbox holds", async () => {
    const toggle: FaceSetting = { ...base, key: "user.faces.enabled", scope: "user", title: "Face toggle", kind: "bool", value: true, default: true };
    stub(document_({ settings: [toggle] }));
    openSettings();
    const box = await screen.findByLabelText("New value: On");
    fireEvent.click(box);
    expect(await screen.findByLabelText("New value: Off")).toBe(box);
    expect(screen.queryByLabelText("New value: On")).toBeNull();
  });

  it("shows the detail of a 409 from apply", async () => {
    stub(document_(), {
      "POST /api/face-settings/preview": () => ({ body: { key: base.key, value: 4, changes: [], fingerprint: "fp2" } }),
      "POST /api/face-settings/apply": () => ({ status: 409, body: { detail: "Setting changed since preview." } }),
    });
    openSettings();
    fireEvent.change(await screen.findByLabelText("New value"), { target: { value: "4" } });
    fireEvent.click(screen.getByRole("button", { name: "Preview change" }));
    fireEvent.click(await screen.findByRole("button", { name: "Apply" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Setting changed since preview.");
    expect(screen.queryByRole("button", { name: "Apply" })).toBeNull();
  });

  it("shows the field messages of a 422 from preview", async () => {
    stub(document_(), {
      "POST /api/face-settings/preview": () => ({
        status: 422,
        body: { detail: [{ msg: "Input should be less than or equal to 20" }, { msg: "Value is not a valid integer" }] },
      }),
    });
    openSettings();
    fireEvent.change(await screen.findByLabelText("New value"), { target: { value: "99" } });
    fireEvent.click(screen.getByRole("button", { name: "Preview change" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Input should be less than or equal to 20; Value is not a valid integer");
  });

  it("shows the detail of a failed tool settings toggle", async () => {
    stub(document_(), {
      "PUT /api/settings": () => ({ status: 409, body: { detail: "Immich settings changes are unavailable." } }),
    });
    openSettings();
    fireEvent.click(await screen.findByLabelText("Allow this tool to change Immich settings"));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Immich settings changes are unavailable.");
  });

  it("warns about a running queue only when recognition_running is true", async () => {
    stub(document_({ recognition_running: true }));
    openSettings();
    const warning = await screen.findByText(/Merging now can race with it/);
    expect(warning.getAttribute("role")).toBe("status");
    cleanup();
    stub(document_({ recognition_running: false }));
    openSettings();
    await screen.findByText("Face detection");
    expect(screen.queryByText(/Merging now can race with it/)).toBeNull();
  });

  it("shows an unreadable settings file in the tool settings", async () => {
    const broken = { ...status, tool: { settings_error: "settings.json could not be read" } } as unknown as Status;
    stub(document_(), { "GET /api/status": () => ({ body: broken }) });
    openSettings();
    expect((await screen.findByText("settings.json could not be read")).getAttribute("role")).toBe("alert");
  });

  it("says when the queue status could not be read", async () => {
    stub(document_({ queues: null, links: null }));
    openSettings();
    await screen.findByText("The queue status could not be read.");
    expect(screen.queryByText("Open Immich settings")).toBeNull();
  });
});

describe("Navigation", () => {
  it("switches pages by hash and marks the current one", async () => {
    stub(document_());
    window.location.hash = "#/status";
    render(<App />);
    expect(screen.getByRole("link", { name: "Status" }).getAttribute("aria-current")).toBe("page");
    expect(screen.getByRole("link", { name: "Settings" }).getAttribute("aria-current")).toBeNull();
    window.location.hash = "#/settings";
    fireEvent(window, new HashChangeEvent("hashchange"));
    await screen.findByRole("heading", { name: "Queue status" });
    expect(screen.getByRole("link", { name: "Settings" }).getAttribute("aria-current")).toBe("page");
    expect(screen.getByRole("link", { name: "Status" }).getAttribute("aria-current")).toBeNull();
  });
});
