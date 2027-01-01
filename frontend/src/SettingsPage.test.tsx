import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { FROM_APP, PROXY_REPLIES, proxied } from "./testStubs";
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
  meaning: "How far apart faces may be.",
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
  meaning: "Clears every person.",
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
    settings: [base, second, locked, destructive],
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
  settings: { allow_immich_config_writes: false, dry_run: true, merge_chunk_size: 50, default_distance_cap: 0.6, theme: "dark" },
} as unknown as Status;

const second: FaceSetting = {
  ...base,
  key: "machineLearning.facialRecognition.minScore",
  title: "Minimum face score",
  kind: "float",
  minimum: 0.1,
  maximum: 1,
  value: 0.7,
  default: 0.7,
  meaning: "How sure a detection must be.",
  follow_up: "Run face detection on all photos.",
};

const FACES = "machineLearning.facialRecognition.minFaces";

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
    return Promise.resolve({ headers: FROM_APP, ok: code < 400, status: code, json: () => Promise.resolve(result.body), text: () => Promise.resolve(JSON.stringify(result.body)) });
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

const cardOf = (title: string) => screen.getByRole("heading", { name: title }).closest("section") as HTMLElement;

const edit = (title: string, value: string) => fireEvent.change(within(cardOf(title)).getByLabelText(/^New value for/), { target: { value } });

const previewOf = (changes: { key: string; before: unknown; after: unknown; destructive?: boolean }[]) => () => ({
  body: {
    changes: changes.map((change) => ({
      key: change.key,
      path: change.key,
      before: change.before,
      after: change.after,
      follow_up: "Run it again.",
      destructive_follow_up: change.destructive === true,
    })),
    fingerprints: { admin: "fp1" },
  },
});

const resultOf = (key: string, before: unknown, after: unknown, status = "verified", error: string | null = null) => ({
  key,
  path: key,
  before,
  after,
  change_id: 1,
  status,
  error,
  follow_up: "Run facial recognition on all faces now.",
  destructive_follow_up: false,
});

describe("Settings page", () => {
  it("renders value, default, source badge and the write block reason as a visible notice", async () => {
    stub(document_());
    openSettings();
    const card = (await screen.findByRole("heading", { name: "Maximum face distance" })).closest("section") as HTMLElement;
    expect(within(card).getAllByText("0.5")).toHaveLength(2);
    expect(within(card).getByText("env")).toBeTruthy();
    const notice = within(card).getByRole("note");
    expect(notice.textContent).toContain("Set by an environment variable, so it cannot be changed here.");
    expect(within(card).queryByLabelText(/^New value for/)).toBeNull();
    expect(screen.getByRole("heading", { name: "Immich server (all users)" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Your account" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "This tool" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Recent changes" })).toBeTruthy();
    expect(screen.getAllByText("On").length).toBeGreaterThan(0);
  });

  it("marks only the destructive follow-up", async () => {
    stub(document_());
    openSettings();
    await screen.findByRole("heading", { name: "Reset people" });
    expect(screen.getAllByText("Destructive")).toHaveLength(1);
    expect(within(cardOf("Reset people")).getByText("Destructive")).toBeTruthy();
  });

  it("holds an edit as pending, then previews, confirms and applies the batch", async () => {
    const changes: ChangeRecord[] = [];
    const calls = stub(document_(), {
      "POST /api/face-settings/preview": previewOf([{ key: FACES, before: 3, after: 5 }, { key: second.key, before: 0.7, after: 0.8, destructive: true }]),
      "POST /api/face-settings/apply": () => ({
        body: { results: [resultOf(FACES, 3, 5), resultOf(second.key, 0.7, 0.8)] },
      }),
    }, changes);
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    expect(screen.queryByRole("button", { name: "Apply" })).toBeNull();
    edit("Minimum recognized faces", "5");
    edit("Minimum face score", "0.8");
    const bar = screen.getByRole("region", { name: "Pending changes" });
    expect(within(bar).getByText(/machineLearning\.facialRecognition\.minFaces: 3 -> 5/)).toBeTruthy();
    expect(within(bar).getByText(/machineLearning\.facialRecognition\.minScore: 0\.7 -> 0\.8/)).toBeTruthy();
    expect(calls.some((c) => c.key.startsWith("POST"))).toBe(false);
    fireEvent.click(within(bar).getByRole("button", { name: "Apply" }));
    await within(bar).findByRole("button", { name: "Confirm and apply" });
    expect(calls.find((c) => c.key === "POST /api/face-settings/preview")?.body).toEqual({
      changes: [{ key: FACES, value: 5 }, { key: second.key, value: 0.8 }],
    });
    expect(within(bar).getByText("Destructive")).toBeTruthy();
    expect(calls.some((c) => c.key === "POST /api/face-settings/apply")).toBe(false);
    fireEvent.click(within(bar).getByRole("button", { name: "Confirm and apply" }));
    await screen.findAllByText(/Run facial recognition on all faces now\./);
    expect(calls.find((c) => c.key === "POST /api/face-settings/apply")?.body).toEqual({
      changes: [{ key: FACES, value: 5 }, { key: second.key, value: 0.8 }],
      fingerprints: { admin: "fp1" },
    });
    expect(screen.queryByRole("button", { name: "Discard" })).toBeNull();
    await waitFor(() => expect(calls.filter((c) => c.key === "GET /api/face-settings").length).toBeGreaterThan(1));
    expect(calls.filter((c) => c.key === "GET /api/face-settings/changes").length).toBeGreaterThan(1);
  });

  it("keeps a failed change pending with its error and clears the verified one", async () => {
    stub(document_(), {
      "POST /api/face-settings/preview": previewOf([{ key: FACES, before: 3, after: 5 }, { key: second.key, before: 0.7, after: 0.8 }]),
      "POST /api/face-settings/apply": () => ({
        body: { results: [resultOf(FACES, 3, 5), resultOf(second.key, 0.7, 0.8, "failed", "Immich refused the change: Validation failed")] },
      }),
    });
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    edit("Minimum recognized faces", "5");
    edit("Minimum face score", "0.8");
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm and apply" }));
    await screen.findAllByText(/Validation failed/);
    const bar = screen.getByRole("region", { name: "Pending changes" });
    expect(within(bar).getByText(/minScore: 0\.7 -> 0\.8/)).toBeTruthy();
    expect(within(bar).queryByText(/minFaces: 3 -> 5\s*$/)).toBeNull();
    expect(within(cardOf("Minimum face score")).getByRole("alert").textContent).toContain("Validation failed");
  });

  it("keeps a change Immich silently kept pending, and drops the one that may be in Immich", async () => {
    stub(document_(), {
      "POST /api/face-settings/preview": previewOf([{ key: FACES, before: 3, after: 5 }, { key: second.key, before: 0.7, after: 0.8 }]),
      "POST /api/face-settings/apply": () => ({
        body: {
          results: [
            resultOf(FACES, 3, 5, "unverified", "Check Immich's current value."),
            resultOf(second.key, 0.7, 0.8, "failed", "Immich kept the old value, so the change is not applied."),
          ],
        },
      }),
    });
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    edit("Minimum recognized faces", "5");
    edit("Minimum face score", "0.8");
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm and apply" }));
    await screen.findAllByText(/Immich kept the old value/);
    const bar = screen.getByRole("region", { name: "Pending changes" });
    expect(within(bar).getByText(/minScore: 0\.7 -> 0\.8/)).toBeTruthy();
    expect(within(bar).queryByText(/minFaces: 3 -> 5/)).toBeNull();
    expect(within(bar).getAllByText(/Sent but not confirmed/).length).toBeGreaterThan(0);
  });

  it("labels a bool setting with the value the checkbox holds", async () => {
    const toggle: FaceSetting = { ...base, key: "user.faces.enabled", scope: "user", title: "Face toggle", kind: "bool", value: true, default: true };
    stub(document_({ settings: [toggle] }));
    openSettings();
    const card = cardOf(await screen.findByRole("heading", { name: "Face toggle" }).then((h) => h.textContent ?? ""));
    const box = within(card).getByLabelText(/New value for .*: On/);
    fireEvent.click(box);
    expect(await within(card).findByLabelText(/New value for .*: Off/)).toBe(box);
    expect(within(card).queryByLabelText(/New value for .*: On/)).toBeNull();
    expect(screen.getByText(/user\.faces\.enabled: On -> Off/)).toBeTruthy();
  });

  it("drops the preview and says so on a 409 from apply, leaving the edits pending", async () => {
    stub(document_(), {
      "POST /api/face-settings/preview": previewOf([{ key: FACES, before: 3, after: 4 }]),
      "POST /api/face-settings/apply": () => ({ status: 409, body: { detail: "Immich's settings changed since the preview." } }),
    });
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    edit("Minimum recognized faces", "4");
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm and apply" }));
    const alert = await screen.findByText(/changed since the preview/);
    expect(alert.textContent).toContain("Review the changes again.");
    expect(screen.queryByRole("button", { name: "Confirm and apply" })).toBeNull();
    expect(screen.getByRole("button", { name: "Apply" })).toBeTruthy();
    expect(screen.getByText(/minFaces: 3 -> 4/)).toBeTruthy();
  });

  it("shows the field messages of a 422 from preview", async () => {
    stub(document_(), {
      "POST /api/face-settings/preview": () => ({
        status: 422,
        body: { detail: [{ msg: "Input should be less than or equal to 20" }, { msg: "Value is not a valid integer" }] },
      }),
    });
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    edit("Minimum recognized faces", "99");
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Input should be less than or equal to 20; Value is not a valid integer");
  });

  it("will not preview text that is not a number", async () => {
    stub(document_());
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    edit("Minimum recognized faces", "");
    const apply = screen.getByRole("button", { name: "Apply" }) as HTMLButtonElement;
    expect(apply.disabled).toBe(true);
    expect(screen.getAllByText("Enter a number.").length).toBeGreaterThan(0);
  });

  it("discards every pending edit", async () => {
    const calls = stub(document_());
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    edit("Minimum recognized faces", "9");
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(screen.queryByRole("region", { name: "Pending changes" })).toBeNull();
    expect((within(cardOf("Minimum recognized faces")).getByLabelText(/^New value for/) as HTMLInputElement).value).toBe("3");
    expect(calls.some((c) => c.key.startsWith("POST"))).toBe(false);
  });

  it("sets an edit back to the current value without leaving a pending change", async () => {
    stub(document_());
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    edit("Minimum recognized faces", "9");
    edit("Minimum recognized faces", "3");
    expect(screen.queryByRole("region", { name: "Pending changes" })).toBeNull();
  });

  it("saves the write switch at once and shows the detail of a failure", async () => {
    const calls = stub(document_(), {
      "PUT /api/settings": () => ({ status: 409, body: { detail: "Immich settings changes are unavailable." } }),
    });
    openSettings();
    fireEvent.click(await screen.findByLabelText("Allow this tool to change Immich settings"));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Immich settings changes are unavailable.");
    expect(calls.find((c) => c.key === "PUT /api/settings")?.body).toEqual({ allow_immich_config_writes: true });
    expect(screen.queryByRole("region", { name: "Pending changes" })).toBeNull();
  });

  it.each(PROXY_REPLIES)("says after %s that the write switch is not known to be saved, and reads the settings again", async (_name, reply, reason) => {
    const calls = stub(document_());
    const sent = proxied((_url, init) => init?.method === "PUT", reply);
    openSettings();
    const toggle = await screen.findByLabelText("Allow this tool to change Immich settings");
    const reads = () => calls.filter((c) => c.key === "GET /api/face-settings").length;
    const before = reads();
    fireEvent.click(toggle);
    expect((await screen.findByRole("alert")).textContent).toContain(`Not known to be saved: ${reason}.`);
    expect(sent).toHaveBeenCalled();
    await waitFor(() => expect(reads()).toBeGreaterThan(before));
  });

  // The server takes the write, and a proxy answers in its place.
  const answeredByProxy = (method: string, path: string, reply: () => Response, took: () => void) => {
    const app = globalThis.fetch;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url !== path || init?.method !== method) return app(url, init);
      took();
      return Promise.resolve(reply());
    });
  };

  it.each(PROXY_REPLIES)("says nothing after %s where the write switch reads as sent", async (_name, reply) => {
    let on = false;
    const calls = stub(document_(), { "GET /api/status": () => ({ body: { ...status, settings: { ...status.settings, allow_immich_config_writes: on } } }) });
    answeredByProxy("PUT", "/api/settings", reply, () => (on = !status.settings.allow_immich_config_writes));
    openSettings();
    fireEvent.click(await screen.findByLabelText("Allow this tool to change Immich settings"));
    await waitFor(() => expect(calls.filter((c) => c.key === "GET /api/face-settings").length).toBeGreaterThan(1));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it.each(PROXY_REPLIES)("counts this tool's edits as saved after %s where they read as sent", async (_name, reply) => {
    let chunk = status.settings.merge_chunk_size;
    stub(document_(), { "GET /api/status": () => ({ body: { ...status, settings: { ...status.settings, merge_chunk_size: chunk } } }) });
    answeredByProxy("PUT", "/api/settings", reply, () => (chunk = 100));
    openSettings();
    await screen.findByRole("heading", { name: "Merge chunk size" });
    edit("Merge chunk size", "100");
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    expect(await screen.findByText("This tool's settings were saved.")).toBeTruthy();
    expect(screen.queryByText(/not known/i)).toBeNull();
  });

  it.each(PROXY_REPLIES)("lists after %s what was applied where Immich reads as an apply sent", async (_name, reply) => {
    let applied = false;
    const doc = document_();
    const written = { ...doc, settings: doc.settings.map((setting) => (setting.key === FACES ? { ...setting, value: 5 } : setting)) };
    const calls = stub(doc, {
      "GET /api/face-settings": () => ({ body: applied ? written : doc }),
      "POST /api/face-settings/preview": previewOf([{ key: FACES, before: 3, after: 5 }]),
    });
    answeredByProxy("POST", "/api/face-settings/apply", reply, () => (applied = true));
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    edit("Minimum recognized faces", "5");
    const bar = screen.getByRole("region", { name: "Pending changes" });
    fireEvent.click(within(bar).getByRole("button", { name: "Apply" }));
    fireEvent.click(await within(bar).findByRole("button", { name: "Confirm and apply" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Discard" })).toBeNull());
    expect(calls.filter((c) => c.key === "GET /api/face-settings").length).toBeGreaterThan(1);
    expect(screen.queryByText(/not known/i)).toBeNull();
    const line = screen.getByText(/What to run afterwards:/).closest("li") as HTMLElement;
    expect(line.textContent).toBe(`Applied ${FACES}: 3 -> 5. What to run afterwards: Run it again.`);
  });

  it.each(PROXY_REPLIES)("says after %s that this tool's edits are not known to be saved", async (_name, reply, reason) => {
    stub(document_());
    proxied((_url, init) => init?.method === "PUT", reply);
    openSettings();
    await screen.findByRole("heading", { name: "Merge chunk size" });
    edit("Merge chunk size", "100");
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    expect(await screen.findByText(`This tool's settings are not known to be saved: ${reason}.`, { exact: false })).toBeTruthy();
    expect(screen.queryByText(/were not saved/)).toBeNull();
  });

  it("lists each distinct reason that still blocks edits once", async () => {
    const other: FaceSetting = { ...locked, key: "machineLearning.enabled", title: "Machine learning" };
    stub(document_({ settings: [base, locked, other, destructive] }));
    openSettings();
    const panel = (await screen.findByRole("heading", { name: "Changing Immich settings" })).closest("section") as HTMLElement;
    expect(within(panel).getByText(/Set by an environment variable, so it cannot be changed here\. \(2 settings\)/)).toBeTruthy();
    expect(within(panel).getByText(/Read-only here\. \(1 setting\)/)).toBeTruthy();
  });

  it("says nothing blocks editing when every setting is writable", async () => {
    stub(document_({ settings: [base, second] }));
    openSettings();
    await screen.findByText(/Nothing blocks editing/);
  });

  it("filters by title, key and meaning, and opens a folded section that has a match", async () => {
    stub(document_());
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    fireEvent.click(screen.getByRole("button", { name: /Immich server/ }));
    expect(screen.queryByRole("heading", { name: "Minimum recognized faces" })).toBeNull();
    const search = screen.getByLabelText("Search settings");
    fireEvent.change(search, { target: { value: "make a person" } });
    expect(screen.getByRole("heading", { name: "Minimum recognized faces" })).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Maximum face distance" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Your account" })).toBeNull();
    fireEvent.change(search, { target: { value: "maxdistance" } });
    expect(screen.getByRole("heading", { name: "Maximum face distance" })).toBeTruthy();
    fireEvent.change(search, { target: { value: "merge chunk" } });
    expect(screen.getByRole("heading", { name: "Merge chunk size" })).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Immich server (all users)" })).toBeNull();
    fireEvent.change(search, { target: { value: "zzzz" } });
    expect(screen.getByText(/No setting matches "zzzz"/)).toBeTruthy();
  });

  it("explains each of the tool's own settings", async () => {
    stub(document_());
    openSettings();
    const chunk = cardOf(await screen.findByRole("heading", { name: "Merge chunk size" }).then((h) => h.textContent ?? ""));
    expect(within(chunk).getByText("A whole number, 1 or more")).toBeTruthy();
    expect(within(cardOf("Dry run")).getByText(/an orientation apply or undo is simulated/)).toBeTruthy();
    expect(within(cardOf("Default distance cap")).getByText("More than 0, at most 1")).toBeTruthy();
    expect(within(cardOf("Theme")).getByRole("option", { name: "light" })).toBeTruthy();
  });

  it("saves pending tool edits in one request without a preview", async () => {
    const calls = stub(document_(), {
      "PUT /api/settings": () => ({ body: { dry_run: false, merge_chunk_size: 100 } }),
    });
    openSettings();
    await screen.findByRole("heading", { name: "Dry run" });
    fireEvent.click(within(cardOf("Dry run")).getByLabelText(/New value for .*: On/));
    edit("Merge chunk size", "100");
    const bar = screen.getByRole("region", { name: "Pending changes" });
    expect(within(bar).getByText(/dry_run: On -> Off/)).toBeTruthy();
    expect(within(bar).getByText(/merge_chunk_size: 50 -> 100/)).toBeTruthy();
    fireEvent.click(within(bar).getByRole("button", { name: "Apply" }));
    await screen.findByText(/This tool's settings were saved/);
    expect(calls.find((c) => c.key === "PUT /api/settings")?.body).toEqual({ dry_run: false, merge_chunk_size: 100 });
    expect(calls.some((c) => c.key === "POST /api/face-settings/preview")).toBe(false);
    await waitFor(() => expect(calls.filter((c) => c.key === "GET /api/status").length).toBeGreaterThan(1));
  });

  it("shows the server's message when it refuses a tool setting and keeps the edit pending", async () => {
    stub(document_(), {
      "PUT /api/settings": () => ({ status: 422, body: { detail: "merge_chunk_size: Input should be greater than or equal to 1" } }),
    });
    openSettings();
    await screen.findByRole("heading", { name: "Merge chunk size" });
    edit("Merge chunk size", "0");
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    const alert = await screen.findByText(/Input should be greater than or equal to 1/);
    expect(alert.textContent).toContain("were not saved");
    expect(screen.getByText(/merge_chunk_size: 50 -> 0/)).toBeTruthy();
  });

  it("titles Apply as a save when only the tool's own settings are pending", async () => {
    stub(document_());
    openSettings();
    await screen.findByRole("heading", { name: "Merge chunk size" });
    edit("Merge chunk size", "60");
    expect(screen.getByRole("button", { name: "Apply" }).getAttribute("title")).toBe("Save the pending changes to this tool's own settings");
    edit("Minimum recognized faces", "5");
    expect(screen.getByRole("button", { name: "Apply" }).getAttribute("title")).toBe(
      "Preview every pending change against Immich, then confirm to write them",
    );
  });

  it("sends Immich changes and tool changes in the same apply", async () => {
    const calls = stub(document_(), {
      "POST /api/face-settings/preview": previewOf([{ key: FACES, before: 3, after: 5 }]),
      "POST /api/face-settings/apply": () => ({ body: { results: [resultOf(FACES, 3, 5)] } }),
      "PUT /api/settings": () => ({ body: {} }),
    });
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    edit("Minimum recognized faces", "5");
    fireEvent.change(within(cardOf("Theme")).getByLabelText(/^New value for/), { target: { value: "light" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    const bar = screen.getByRole("region", { name: "Pending changes" });
    await within(bar).findByRole("button", { name: "Confirm and apply" });
    expect(within(bar).getByText(/theme: dark -> light/)).toBeTruthy();
    expect(calls.some((c) => c.key === "PUT /api/settings")).toBe(false);
    fireEvent.click(within(bar).getByRole("button", { name: "Confirm and apply" }));
    await screen.findByText(/This tool's settings were saved/);
    expect(calls.find((c) => c.key === "PUT /api/settings")?.body).toEqual({ theme: "light" });
    expect(calls.some((c) => c.key === "POST /api/face-settings/apply")).toBe(true);
  });

  it("shows a sent but unconfirmed change as such and does not keep it pending", async () => {
    const calls = stub(document_(), {
      "POST /api/face-settings/preview": previewOf([{ key: FACES, before: 3, after: 5 }]),
      "POST /api/face-settings/apply": () => ({
        body: { results: [resultOf(FACES, 3, 5, "unverified", "The change was sent, but Immich could not be read back to check it.")] },
      }),
    });
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    edit("Minimum recognized faces", "5");
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm and apply" }));
    const alert = (await screen.findAllByText(/Sent but not confirmed/))[0];
    expect(alert.textContent).toContain("Check Immich's current value");
    expect(screen.queryByRole("button", { name: "Apply" })).toBeNull();
    expect((within(cardOf("Minimum recognized faces")).getByLabelText(/^New value for/) as HTMLInputElement).value).toBe("3");
    await waitFor(() => expect(calls.filter((c) => c.key === "GET /api/face-settings").length).toBeGreaterThan(1));
  });

  it("reads Immich again after an apply whose answer was lost", async () => {
    const calls = stub(document_(), {
      "POST /api/face-settings/preview": previewOf([{ key: FACES, before: 3, after: 5 }]),
      "POST /api/face-settings/apply": () => ({ status: 502, body: { detail: "Immich is unreachable" } }),
    });
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    edit("Minimum recognized faces", "5");
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm and apply" }));
    await screen.findByText(/Immich is unreachable/);
    await waitFor(() => expect(calls.filter((c) => c.key === "GET /api/face-settings").length).toBeGreaterThan(1));
  });

  // The write switch is on at first. Turning it off makes every setting read-only and the page reads again.
  function switchFixture(extra: Record<string, Handler> = {}) {
    let writes = true;
    const writable = document_();
    const calls = stub(document_(), {
      "PUT /api/settings": (body) => {
        writes = (body as { allow_immich_config_writes: boolean }).allow_immich_config_writes;
        return { body: {} };
      },
      "GET /api/status": () => ({ body: { ...status, settings: { ...status.settings, allow_immich_config_writes: writes } } }),
      "GET /api/face-settings": () => ({
        body: writes
          ? writable
          : { ...writable, settings: writable.settings.map((x) => ({ ...x, writable: false, write_block: "Immich settings writes are turned off in this tool's settings." })) },
      }),
      ...extra,
    });
    return calls;
  }

  it("keeps a pending edit visible and blocked when the write switch goes off, and Remove brings Apply back", async () => {
    const calls = switchFixture();
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    edit("Minimum recognized faces", "5");
    edit("Merge chunk size", "60");
    const before = calls.filter((c) => c.key === "GET /api/face-settings").length;
    const box = (await screen.findByLabelText("Allow this tool to change Immich settings")) as HTMLInputElement;
    await waitFor(() => expect(box.checked).toBe(true));
    fireEvent.click(box);
    const bar = screen.getByRole("region", { name: "Pending changes" });
    await within(bar).findAllByText(/Blocked: Immich settings writes are turned off/);
    expect(calls.find((c) => c.key === "PUT /api/settings")?.body).toEqual({ allow_immich_config_writes: false });
    await waitFor(() => expect(calls.filter((c) => c.key === "GET /api/face-settings").length).toBeGreaterThan(before));
    expect(within(bar).getByText(/minFaces: 3 -> 5/)).toBeTruthy();
    const apply = within(bar).getByRole("button", { name: "Apply" }) as HTMLButtonElement;
    expect(apply.disabled).toBe(true);
    expect(apply.getAttribute("title")).toContain("turned off");
    expect(within(bar).getByRole("status").textContent).toContain("Remove the blocked change or lift the block");
    const removeBlocked = within(bar).getByRole("button", { name: `Remove pending change ${FACES}` });
    expect(removeBlocked.getAttribute("title")).toBe("Drop this pending change");
    fireEvent.click(removeBlocked);
    expect((within(cardOf("Minimum recognized faces")).queryByLabelText(/^New value for/))).toBeNull();
    expect((within(bar).getByRole("button", { name: "Apply" }) as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(within(bar).getByRole("button", { name: "Discard" }));
    expect(screen.queryByRole("region", { name: "Pending changes" })).toBeNull();
  });

  it("removes one edit from a writable field and puts its current value back", async () => {
    stub(document_());
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    const input = within(cardOf("Minimum recognized faces")).getByLabelText(/^New value for/) as HTMLInputElement;
    edit("Minimum recognized faces", "8");
    edit("Minimum face score", "0.9");
    expect(input.value).toBe("8");
    const bar = screen.getByRole("region", { name: "Pending changes" });
    expect(within(bar).getByText(/minFaces: 3 -> 8/)).toBeTruthy();
    fireEvent.click(within(bar).getByRole("button", { name: `Remove pending change ${FACES}` }));
    expect(input.value).toBe("3");
    expect(within(bar).queryByText(/minFaces/)).toBeNull();
    expect(within(bar).getByText(/minScore: 0\.7 -> 0\.9/)).toBeTruthy();
  });

  it("marks a change blocked in the review step and disables Confirm", async () => {
    switchFixture({ "POST /api/face-settings/preview": previewOf([{ key: FACES, before: 3, after: 5 }]) });
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    edit("Minimum recognized faces", "5");
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    const confirm = (await screen.findByRole("button", { name: "Confirm and apply" })) as HTMLButtonElement;
    expect(confirm.disabled).toBe(false);
    const box = (await screen.findByLabelText("Allow this tool to change Immich settings")) as HTMLInputElement;
    await waitFor(() => expect(box.checked).toBe(true));
    fireEvent.click(box);
    const bar = screen.getByRole("region", { name: "Pending changes" });
    await within(bar).findByText(/Blocked: Immich settings writes are turned off/);
    expect((within(bar).getByRole("button", { name: "Confirm and apply" }) as HTMLButtonElement).disabled).toBe(true);
    expect(within(bar).getByRole("status").textContent).toContain("Confirm and apply is off");
  });

  it("disables folding while a search decides which sections are open", async () => {
    stub(document_());
    openSettings();
    const toggle = await screen.findByRole("button", { name: /Immich server/ });
    expect(toggle.getAttribute("aria-controls")).toBe("section-immich-server");
    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(toggle.getAttribute("aria-controls")).toBeNull();
    fireEvent.change(screen.getByLabelText("Search settings"), { target: { value: "minfaces" } });
    const searching = screen.getByRole("button", { name: /Immich server/ }) as HTMLButtonElement;
    expect(searching.disabled).toBe(true);
    expect(searching.getAttribute("title")).toContain("search decides which sections are open");
    expect(searching.getAttribute("aria-expanded")).toBe("true");
  });

  it("gives every option a name that includes its setting", async () => {
    stub(document_());
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    expect(screen.getByLabelText("New value for Minimum recognized faces")).toBeTruthy();
    expect(screen.getByLabelText("New value for Theme")).toBeTruthy();
    expect(screen.getByLabelText("New value for Dry run: On")).toBeTruthy();
  });

  it("shows why an edit is invalid on its card", async () => {
    stub(document_());
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    edit("Minimum recognized faces", "");
    expect(within(cardOf("Minimum recognized faces")).getByText("Enter a number.")).toBeTruthy();
    expect(within(cardOf("Minimum recognized faces")).queryByText(/this is written when/)).toBeNull();
  });

  it("gives every option and action button hover text", async () => {
    stub(document_(), { "POST /api/face-settings/preview": previewOf([{ key: FACES, before: 3, after: 5 }]) });
    openSettings();
    await screen.findByRole("heading", { name: "Minimum recognized faces" });
    expect(screen.getByLabelText("Allow this tool to change Immich settings").getAttribute("title")).toContain("Saved at once");
    expect(screen.getByLabelText("Search settings").getAttribute("title")).toContain("name, key, or meaning");
    expect(screen.getByRole("button", { name: /Immich server/ }).getAttribute("title")).toContain("Fold");
    const faces = within(cardOf("Minimum recognized faces")).getByLabelText(/^New value for/);
    expect(faces.getAttribute("title")).toContain("How many faces make a person.");
    expect(faces.getAttribute("aria-describedby")).toBe(`meaning-${FACES}`);
    expect(document.getElementById(`meaning-${FACES}`)?.textContent).toBe("How many faces make a person.");
    expect(within(cardOf("Theme")).getByLabelText(/^New value for/).getAttribute("title")).toContain("colors");
    expect(within(cardOf("Merge chunk size")).getByLabelText(/^New value for/).getAttribute("title")).toContain("merge request");
    edit("Minimum recognized faces", "5");
    expect(screen.getByRole("button", { name: "Discard" }).getAttribute("title")).toContain("Throw away");
    const apply = screen.getByRole("button", { name: "Apply" });
    expect(apply.getAttribute("title")).toBe("Preview every pending change against Immich, then confirm to write them");
    fireEvent.click(apply);
    const confirm = await screen.findByRole("button", { name: "Confirm and apply" });
    expect(confirm.getAttribute("title")).toContain("Write exactly the changes");
    expect(screen.getByRole("button", { name: "Back" }).getAttribute("title")).toContain("without writing");
    expect(screen.getByText("Open Immich settings").getAttribute("title")).toContain("new tab");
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

  it("shows an unreadable settings file in the writes panel", async () => {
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

  it("lists recent changes and filters them by search", async () => {
    stub(document_(), {}, [{ id: 1, created_at: "2026-01-01T00:00:00Z", path: FACES, before: 3, after: 4, outcome: "verified" }]);
    openSettings();
    await screen.findByText(/\(verified\)/);
    fireEvent.change(screen.getByLabelText("Search settings"), { target: { value: "minfaces" } });
    expect(screen.getByText(/\(verified\)/)).toBeTruthy();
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
