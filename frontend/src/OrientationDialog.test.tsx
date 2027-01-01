import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  EditConfirm,
  RESULTS_SHOWN,
  shownNote,
  RunPanel,
  confirmLabel,
  confirmTitle,
  editMode,
  editWarnings,
  outcomeCounts,
  outcomeDetail,
  outcomeLabel,
  requestBody,
  runHeadline,
  shownItems,
  spentTurns,
  type EditRequest,
} from "./OrientationDialog";
import { MERGE_POLL_MS } from "./hooks";
import { FROM_APP, IdleObserver, PROXY_REPLIES, proxied } from "./testStubs";
import type { OrientationRun, OrientationRunItem, Status, Suspect } from "./types";

const EDITS = ["asset.edit.get", "asset.edit.create", "asset.edit.delete"];

function status(patch: { dryRun?: boolean; permissions?: string[] | null; present?: boolean; version?: string | null; allowed?: boolean } = {}): Status {
  return {
    tool: { version: "1.2.3", config_dir: "/config", settings_error: null },
    settings: { schema_version: 1, default_distance_cap: 0.6, merge_chunk_size: 50, dry_run: patch.dryRun ?? false, theme: "dark", allow_immich_config_writes: false },
    immich: { url: "http://immich.example.invalid", external_url: null, reachable: true, version: patch.version === undefined ? "4.0.0" : patch.version, error: null },
    key: { present: patch.present ?? true, permissions: patch.permissions === undefined ? ["asset.read", ...EDITS] : patch.permissions, error: null },
    admin_key: { present: false, permissions: null, error: null },
    modes: { merge_enabled: true, settings_readable: false, settings_writable: false },
    version_check: { tested_lowest: "4.0.0", tested_highest: "4.0.0", in_range: patch.allowed ?? true, override: false, merge_allowed: patch.allowed ?? true },
    database: { reachable: true, schema_ok: true, missing: [], counts: {}, error: null },
  };
}

const id = (n: number): string => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;

function suspect(n: number, patch: Partial<Suspect> = {}): Suspect {
  return {
    asset_id: id(n),
    width: 400,
    height: 300,
    edits: [],
    edits_fingerprint: `fp-${n}`,
    face_count: 0,
    source: "import",
    pair_asset_id: null,
    paired: false,
    proposed_turn: 90,
    opinions: [],
    confidence: 0.8,
    status: "pending",
    undo: null,
    dismiss_answer: null,
    created_at: "2026-01-01T00:00:00+00:00",
    updated_at: "2026-01-01T00:00:00+00:00",
    ...patch,
  };
}

const applying = (...suspects: Suspect[]): EditRequest => ({ kind: "apply", entries: suspects.map((item) => ({ suspect: item, turn: 90, accepted: true })) });

function item(n: number, outcome: string | null, detail: string | null = null): OrientationRunItem {
  return { asset_id: id(n), outcome, detail, change_id: outcome === null ? null : n };
}

function run(patch: Partial<OrientationRun> = {}): OrientationRun {
  const items = patch.items ?? [item(1, "verified"), item(2, "verified")];
  return {
    run_id: "7",
    journal_id: 7,
    kind: "apply",
    state: "done",
    mode: "live",
    outcome: "completed",
    totals: { assets: items.length },
    done: items.length,
    items,
    dry_run_reason: null,
    error: null,
    started_at: "2026-01-01T00:00:00+00:00",
    finished_at: "2026-01-01T00:00:01+00:00",
    ...patch,
  };
}

const answer = (status: number, body: unknown) =>
  Promise.resolve({ headers: FROM_APP, ok: status < 300, status, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", IdleObserver);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("editMode", () => {
  it("is live with every edit permission on a tested version", () => {
    expect(editMode(status())).toEqual({ dryRun: false, reason: null, blocked: null });
  });

  it("names the setting before the key, and the key's missing permissions after it", () => {
    expect(editMode(status({ dryRun: true, permissions: [] }))).toEqual({ dryRun: true, reason: "Dry run is on in Settings, This tool.", blocked: null });
    const missing = editMode(status({ permissions: ["asset.edit.get", "asset.edit.create"] }));
    expect(missing.dryRun).toBe(true);
    expect(missing.reason).toBe("The API key lacks asset.edit.delete. Without it a fix to a photo with no edits could never be undone, so no fix is made live.");
    expect(editMode(status({ permissions: ["asset.edit.delete"] })).reason).toBe("The API key lacks asset.edit.get and asset.edit.create.");
    expect(editMode(status({ permissions: ["all"] })).dryRun).toBe(false);
  });

  it("refuses a live run where the key is unknown or the version untested, and never a dry run", () => {
    expect(editMode(status({ permissions: null })).blocked).toMatch(
      /^The API key's permissions could not be read, so whether it holds asset.edit.get, asset.edit.create, and asset.edit.delete is unknown/,
    );
    expect(editMode(status({ present: false, permissions: null })).blocked).toMatch(/^No API key is set/);
    expect(editMode(status({ allowed: false, version: "5.0.0" })).blocked).toMatch(
      /^Immich 5.0.0 is outside the range this release was tested on \(4.0.0 to 4.0.0\), so turning photos is off\./,
    );
    expect(editMode(status({ dryRun: true, permissions: null, allowed: false })).blocked).toBeNull();
  });
});

describe("editWarnings", () => {
  const live = { dryRun: false, reason: null, blocked: null };

  it("warns about other edits, and about both copies of a pair only on a live run", () => {
    const first = suspect(1, { pair_asset_id: id(2), edits: [{ action: "crop", parameters: {} }] });
    const second = suspect(2, { pair_asset_id: id(1) });
    const found = editWarnings(applying(first, second), live, null);
    expect(found.map((warning) => warning.key)).toEqual(["edits", "pair"]);
    expect(found[0].text).toBe("1 photo has other edits in Immich. The turn is added to them rather than replacing them.");
    expect(found[0].items).toEqual(["Photo 000001 (crop)"]);
    expect(found[1].items).toEqual(["Photo 000002"]);
    expect(editWarnings(applying(first, second), { ...live, dryRun: true }, null).map((warning) => warning.key)).toEqual(["edits"]);
  });

  it("warns about both copies of a pair in either order where only one row holds the link", () => {
    const linking = suspect(1, { pair_asset_id: id(2), paired: true });
    const unlinked = suspect(2, { paired: true });
    const pairItems = (...suspects: Suspect[]) => editWarnings(applying(...suspects), live, null).map((warning) => [warning.key, warning.items]);
    expect(pairItems(linking, unlinked)).toEqual([["pair", ["Photo 000002"]]]);
    expect(pairItems(unlinked, linking)).toEqual([["pair", ["Photo 000001"]]]);
    expect(pairItems(linking, suspect(3))).toEqual([]);
  });

  it("warns while face detection runs, and about faces on an edited photo", () => {
    const rotated = suspect(3, { edits: [{ action: "rotate", parameters: { angle: 90 } }], face_count: 2, status: "fixed" });
    const undo: EditRequest = { kind: "undo", suspects: [rotated] };
    expect(editWarnings(undo, live, "running").map((warning) => warning.key)).toEqual(["detection", "edited-faces"]);
    expect(editWarnings(undo, live, "unread").map((warning) => warning.key)).toEqual(["detection-unread", "edited-faces"]);
    expect(editWarnings(undo, live, null).map((warning) => warning.key)).toEqual(["edited-faces"]);
    const cropped = suspect(4, { edits: [{ action: "crop", parameters: { x: 0, y: 0, width: 10, height: 20 } }], face_count: 1, status: "fixed" });
    expect(editWarnings({ kind: "undo", suspects: [cropped] }, live, null).map((warning) => warning.key)).toEqual(["edited-faces"]);
    expect(editWarnings({ kind: "undo", suspects: [suspect(5, { face_count: 1, status: "fixed" })] }, live, null)).toEqual([]);
  });
});

describe("requests and labels", () => {
  it("sends each accepted turn with the fingerprint its card showed, and an undo's asset ids", () => {
    expect(requestBody(applying(suspect(1)))).toEqual({ items: [{ asset_id: id(1), turn: 90, edits_fingerprint: "fp-1" }] });
    expect(requestBody({ kind: "undo", suspects: [suspect(2)] })).toEqual({ asset_ids: [id(2)] });
    const mode = editMode(status());
    expect(confirmLabel(applying(suspect(1), suspect(2)), mode)).toBe("Apply 2 turns");
    expect(confirmLabel({ kind: "undo", suspects: [suspect(2)] }, { ...mode, dryRun: true })).toBe("Simulate undoing 1 fix");
  });
});

describe("run results", () => {
  it("says what the run did, in words for each outcome", () => {
    expect(runHeadline(run())).toBe("Turned all 2 photos");
    expect(runHeadline(run({ kind: "undo", items: [item(1, "verified")] }))).toBe("Undid the fix of the photo");
    expect(runHeadline(run({ mode: "dry_run", outcome: "simulated", items: [item(1, "simulated")] }))).toBe("Simulated turning the photo, nothing was sent to Immich");
    const partial = run({ outcome: "partial", items: [item(1, "verified"), item(2, "partner fixed", "Its pair partner has a fix"), item(3, "not attempted", "stopped")] });
    expect(runHeadline(partial)).toBe("Turned 1 of 3 photos, 2 need a look");
    expect(outcomeCounts(partial)).toBe("1 turned, 1 partner fixed, 1 not attempted");
    // A name inside a label keeps its capital.
    expect(outcomeCounts(run({ items: [item(1, "refused", "Immich answered 400"), item(2, "pending redraw")] }))).toBe("1 refused by Immich, 1 waiting for Immich's redraw");
    expect(outcomeCounts(run({ items: [item(1, "mismatch")] }))).toBe("1 Immich holds other edits");
    // A label holds no comma, so the summary's commas only part the outcomes.
    expect(outcomeCounts(run({ items: [item(1, "verified"), item(2, "unknown"), item(3, "interrupted")] }))).toBe(
      "1 turned, 1 unknown (may have landed), 1 interrupted (may have landed)",
    );
    expect(outcomeDetail(partial.items[2])).toBe("Not reached, the run was stopped");
    expect(outcomeDetail(item(4, "not attempted", "earlier_failure"))).toBe("Not reached, an earlier photo failed");
    expect(outcomeDetail(item(5, "not attempted", "interrupted"))).toBe("Not reached, the app stopped during the run");
    expect(runHeadline(run({ state: "running", outcome: null, done: 1, items: [item(1, "verified"), item(2, null)] }))).toBe("Turning photos: 1 of 2 photos");
    expect(runHeadline(run({ outcome: "stopped", items: [item(1, "verified"), item(2, "not attempted", "stopped")] }))).toBe("Stopped: turned 1 of 2 photos");
    expect(runHeadline(run({ outcome: "failed", items: [item(1, "verified"), item(2, "read failed"), item(3, "unknown")] }))).toBe("Failed: turned 1 of 3 photos");
    expect(outcomeLabel(item(1, "something new"), "apply")).toBe("something new");
    // A live apply that ended spends the turns that landed or found their card out of date, and keeps the ones to try again.
    const ended = run({
      outcome: "partial",
      items: [item(1, "verified"), item(2, "changed"), item(3, "read failed"), item(4, "not attempted", "stopped"), item(5, "partner fixed"), item(6, "not applied")],
    });
    expect(spentTurns(ended)).toEqual([id(1), id(2), id(5)]);
    expect(spentTurns({ ...ended, mode: "dry_run" })).toEqual([]);
    expect(spentTurns({ ...ended, state: "running" })).toEqual([]);
  });

  it("names the turns taken back during the run without counting them as a failure or as spent", () => {
    const completed = run({ items: [item(1, "taken back", "You took this turn back"), item(2, "verified")] });
    expect(runHeadline(completed)).toBe("Turned 1 of 2 photos, 1 taken back during the run");
    expect(outcomeCounts(completed)).toBe("1 taken back during the run, 1 turned");
    expect(outcomeDetail(completed.items[0])).toBe("You took this turn back");
    expect(spentTurns(completed)).toEqual([id(2)]);
    const partial = run({ outcome: "partial", items: [item(1, "taken back"), item(2, "verified"), item(3, "changed")] });
    expect(runHeadline(partial)).toBe("Turned 1 of 3 photos, 1 taken back during the run, 1 needs a look");
    expect(shownItems(partial).map((entry) => entry.asset_id)).toEqual([id(3), id(1), id(2)]);
    const none = run({ items: [item(1, "taken back"), item(2, "taken back")] });
    expect(runHeadline(none)).toBe("Turned 0 of 2 photos, 2 taken back during the run");
    expect(outcomeCounts(none)).toBe("2 taken back during the run");
    expect(spentTurns(none)).toEqual([]);
    expect(runHeadline({ ...none, mode: "dry_run", outcome: "simulated" })).toBe("Simulated turning 0 of 2 photos, nothing was sent to Immich, 2 taken back during the run");
  });

  it("lists the photos needing a look first once the run ended, and caps the list", () => {
    const ended = run({ outcome: "partial", items: [item(1, "verified"), item(2, "changed")] });
    expect(shownItems(ended).map((entry) => entry.asset_id)).toEqual([id(2), id(1)]);
    expect(shownItems({ ...ended, state: "running" }).map((entry) => entry.asset_id)).toEqual([id(1), id(2)]);
    const many = run({ items: Array.from({ length: RESULTS_SHOWN + 5 }, (_, n) => item(n + 1, "verified")) });
    expect(shownItems(many)).toHaveLength(RESULTS_SHOWN);
    expect(shownNote(many)).toBe("500 of 505 photos are listed, the ones needing a look first.");
    expect(shownNote({ ...many, state: "running" })).toBe("The first 500 photos are listed.");
    expect(shownNote(run({ items: [item(1, "verified")] }))).toBeNull();
  });
});

describe("EditConfirm", () => {
  const turns = { settled: () => Promise.resolve(), read: vi.fn(() => Promise.resolve()) };

  function serve(handler: (url: string, init?: RequestInit) => Promise<unknown> | null) {
    const calls: { url: string; body: unknown }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        calls.push({ url, body: init?.body === undefined ? undefined : JSON.parse(String(init.body)) });
        const handled = handler(url, init);
        if (handled !== null) return handled;
        if (url === "/api/face-settings") return answer(200, { queues: [{ name: "faceDetection", active: 1, waiting: 0, paused: false, running: true }] });
        return answer(404, { detail: "not here" });
      }),
    );
    return calls;
  }

  it("shows the mode, the warnings, and a tile per photo, and starts the run with what was accepted", async () => {
    const calls = serve((url) => (url === "/api/orientation/apply" ? answer(202, run({ state: "running", outcome: null })) : null));
    const onStarted = vi.fn();
    render(
      <EditConfirm
        request={applying(suspect(1, { edits: [{ action: "crop", parameters: {} }] }), suspect(2))}
        status={status()}
        turns={turns}
        onStarted={onStarted}
        onCancel={vi.fn()}
      />,
    );
    const dialog = screen.getByRole("dialog", { name: "Confirm turns" });
    expect(within(dialog).getByTestId("edit-mode").dataset.mode).toBe("live");
    expect(within(dialog).getByTestId("edit-summary").textContent).toBe("2 photos will be turned by the turn each card shows.");
    expect(within(dialog).getByTestId("contact-sheet").dataset.count).toBe("2");
    await waitFor(() => expect(dialog.querySelector('[data-warning="detection"]')).not.toBeNull());
    expect(dialog.querySelector('[data-warning="edits"]')).not.toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: "Apply 2 turns" }));
    await waitFor(() => expect(onStarted).toHaveBeenCalledTimes(1));
    expect(calls.find((call) => call.url === "/api/orientation/apply")?.body).toEqual({
      items: [
        { asset_id: id(1), turn: 90, edits_fingerprint: "fp-1" },
        { asset_id: id(2), turn: 90, edits_fingerprint: "fp-2" },
      ],
    });
  });

  describe("after a start whose answer is lost", () => {
    const onLost = vi.fn();
    beforeEach(() => onLost.mockClear());
    const start = async (current: OrientationRun | null, reply: () => Response) => {
      serve((url) => (url === "/api/merge/current" && current !== null ? answer(200, current) : null));
      proxied((url) => url === "/api/orientation/apply", reply);
      const onStarted = vi.fn();
      render(<EditConfirm request={applying(suspect(1), suspect(2))} status={status()} turns={turns} onStarted={onStarted} onLost={onLost} onCancel={vi.fn()} />);
      const apply = await screen.findByRole("button", { name: "Apply 2 turns" });
      await act(async () => fireEvent.click(apply));
      return onStarted;
    };
    const sent = (n: number, patch: Partial<OrientationRunItem> = {}): OrientationRunItem => ({ ...item(n, null), turn: 90, edits_fingerprint: `fp-${n}`, ...patch });
    const going = (patch: Partial<OrientationRun> = {}) => run({ state: "running", outcome: null, items: [sent(1), sent(2)], ...patch });

    it.each(PROXY_REPLIES)("follows the run asked for after %s", async (_name, reply) => {
      const onStarted = await start(going(), reply);
      await waitFor(() => expect(onStarted).toHaveBeenCalledWith(going()));
      expect(screen.queryByTestId("edit-refusal")).toBeNull();
    });

    it.each(PROXY_REPLIES)("says after %s that it is not known whether the run started", async (_name, reply, reason) => {
      const onStarted = await start(null, reply);
      await waitFor(() => expect(screen.getByTestId("edit-refusal").textContent).toBe(`Not known whether the apply run started: ${reason}. Check Fixed photos before you try again.`));
      expect(onStarted).not.toHaveBeenCalled();
      expect(onLost).toHaveBeenCalledOnce();
    });

    it.each(PROXY_REPLIES)("says after %s that a lost dry run can be started again", async (_name, reply, reason) => {
      serve(() => null);
      proxied((url) => url === "/api/orientation/apply", reply);
      render(<EditConfirm request={applying(suspect(1), suspect(2))} status={status({ dryRun: true })} turns={turns} onStarted={vi.fn()} onCancel={vi.fn()} />);
      const simulate = await screen.findByRole("button", { name: "Simulate 2 turns" });
      await act(async () => fireEvent.click(simulate));
      await waitFor(() => expect(screen.getByTestId("edit-refusal").textContent).toBe(`Not known whether the apply run started: ${reason}. This was a dry run, which changes nothing in Immich, so it can be started again.`));
    });

    it.each<[string, Partial<OrientationRun>]>([
      ["another turn", { items: [sent(1), sent(2, { turn: 180 })] }],
      ["other edits", { items: [sent(1), sent(2, { edits_fingerprint: "fp-other" })] }],
      ["one photo less", { items: [sent(1)] }],
      ["the other mode", { mode: "dry_run" }],
    ])("does not follow a run of the same kind with %s", async (_name, other) => {
      const onStarted = await start(going(other), PROXY_REPLIES[0][1]);
      await waitFor(() => expect(screen.getByTestId("edit-refusal").textContent).toContain("Not known whether the apply run started"));
      expect(onStarted).not.toHaveBeenCalled();
    });

    it("does not take a run of other photos for the one asked for", async () => {
      const onStarted = await start(going({ items: [sent(1), sent(3)] }), PROXY_REPLIES[0][1]);
      await waitFor(() => expect(screen.getByTestId("edit-refusal").textContent).toContain("Not known whether the apply run started"));
      expect(onStarted).not.toHaveBeenCalled();
    });
  });

  describe("compact", () => {
    const compactly = (...suspects: Suspect[]): EditRequest => ({ ...(applying(...suspects) as Extract<EditRequest, { kind: "apply" }>), compact: true });

    it("shows the photo before and after the turn with the mode and warnings, and starts the run on Enter", async () => {
      const calls = serve((url) => (url === "/api/orientation/apply" ? answer(202, run({ state: "running", outcome: null })) : null));
      const onStarted = vi.fn();
      render(<EditConfirm request={compactly(suspect(1, { edits: [{ action: "crop", parameters: {} }], face_count: 2 }))} turns={turns} status={status({ dryRun: true })} onStarted={onStarted} onCancel={vi.fn()} />);
      const dialog = screen.getByRole("dialog", { name: "Confirm this turn" });
      expect(within(dialog).getByTestId("edit-mode").dataset.mode).toBe("dry_run");
      const tiles = within(dialog).getByTestId("before-after").querySelectorAll<HTMLElement>('[data-testid="sheet-tile"] img');
      expect([...tiles].map((image) => image.style.transform)).toEqual(["rotate(0deg)", "rotate(90deg)"]);
      expect(within(dialog).queryByTestId("contact-sheet")).toBeNull();
      await waitFor(() => expect(dialog.querySelector('[data-warning="detection"]')).not.toBeNull());
      expect(dialog.querySelector('[data-warning="edits"]')).not.toBeNull();
      expect(dialog.querySelector('[data-warning="edited-faces"]')).not.toBeNull();
      fireEvent.keyDown(dialog, { key: "Enter" });
      await waitFor(() => expect(onStarted).toHaveBeenCalledTimes(1));
      expect(calls.find((call) => call.url === "/api/orientation/apply")?.body).toEqual({ items: [{ asset_id: id(1), turn: 90, edits_fingerprint: "fp-1" }] });
    });

    it("takes an Enter pressed the moment the confirm button is enabled", async () => {
      const calls = serve((url) => (url === "/api/orientation/apply" ? answer(202, run({ state: "running", outcome: null })) : null));
      render(<EditConfirm request={compactly(suspect(1))} turns={turns} status={status()} onStarted={vi.fn()} onCancel={vi.fn()} />);
      const dialog = screen.getByRole("dialog", { name: "Confirm this turn" });
      const confirm = screen.getByRole("button", { name: "Reading the queue..." }) as HTMLButtonElement;
      let pressed = false;
      const observer = new MutationObserver(() => {
        if (pressed || confirm.disabled) return;
        pressed = true;
        dialog.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
      });
      observer.observe(confirm, { attributes: true });
      await waitFor(() => expect(pressed).toBe(true));
      observer.disconnect();
      await waitFor(() => expect(calls.filter((call) => call.url === "/api/orientation/apply")).toHaveLength(1));
    });

    it("sends nothing on Esc, and Enter waits for the mode and the queue read", async () => {
      const calls = serve(() => null);
      const onCancel = vi.fn();
      render(<EditConfirm request={compactly(suspect(1))} turns={turns} status={null} onStarted={vi.fn()} onCancel={onCancel} />);
      const dialog = screen.getByRole("dialog", { name: "Confirm this turn" });
      fireEvent.keyDown(dialog, { key: "Enter" });
      expect(calls.filter((call) => call.url === "/api/orientation/apply")).toEqual([]);
      fireEvent.keyDown(document, { key: "Escape" });
      expect(onCancel).toHaveBeenCalledTimes(1);
      expect(calls.filter((call) => call.url === "/api/orientation/apply")).toEqual([]);
    });
  });

  it("holds the confirmation back while the mode is unknown or a live run is refused", async () => {
    serve(() => null);
    const { rerender } = render(<EditConfirm request={applying(suspect(1))} turns={turns} status={null} onStarted={vi.fn()} onCancel={vi.fn()} />);
    expect((screen.getByRole("button", { name: "Reading the mode..." }) as HTMLButtonElement).disabled).toBe(true);
    rerender(<EditConfirm request={applying(suspect(1))} turns={turns} status={status({ allowed: false })} onStarted={vi.fn()} onCancel={vi.fn()} />);
    expect(screen.getByTestId("edit-blocked").textContent).toContain("Turning photos is off.");
    expect((screen.getByRole("button", { name: "Reading the queue..." }) as HTMLButtonElement).disabled).toBe(true);
    await waitFor(() => expect((screen.getByRole("button", { name: "Apply 1 turn" }) as HTMLButtonElement).disabled).toBe(true));
  });

  it("waits for the queue read, so a running detection is warned of before the run starts", async () => {
    serve(() => null);
    render(<EditConfirm request={applying(suspect(1))} turns={turns} status={status()} onStarted={vi.fn()} onCancel={vi.fn()} />);
    expect((screen.getByRole("button", { name: "Reading the queue..." }) as HTMLButtonElement).disabled).toBe(true);
    await waitFor(() => expect((screen.getByRole("button", { name: "Apply 1 turn" }) as HTMLButtonElement).disabled).toBe(false));
    expect(document.querySelector('[data-warning="detection"]')).not.toBeNull();
  });

  it("says a queue it could not read, and nothing where no key can read it", async () => {
    const admin = (permissions: string[]): Status => ({ ...status(), admin_key: { present: true, permissions, error: null } });
    const unread = () => document.querySelector('[data-warning="detection-unread"]');
    const shown = async (current: Status, settings: Promise<unknown>) => {
      serve((url) => (url === "/api/face-settings" ? settings : null));
      render(<EditConfirm request={applying(suspect(1))} turns={turns} status={current} onStarted={vi.fn()} onCancel={vi.fn()} />);
      expect(unread()).toBeNull();
      await waitFor(() => expect((screen.getByRole("button", { name: "Apply 1 turn" }) as HTMLButtonElement).disabled).toBe(false));
      const found = unread() !== null;
      cleanup();
      return found;
    };
    expect(await shown(admin(["queue.read"]), Promise.reject(new TypeError("Failed to fetch")))).toBe(true);
    expect(await shown(status(), Promise.reject(new TypeError("Failed to fetch")))).toBe(false);
    expect(await shown(admin(["queue.read"]), answer(200, { queues: null }))).toBe(true);
    expect(await shown(admin(["queue.read"]), answer(200, { queues: [] }))).toBe(false);
    expect(await shown(admin(["adminConfig.read"]), answer(200, { queues: null }))).toBe(false);
    expect(await shown(status(), answer(200, { queues: null }))).toBe(false);
  });

  it("names the run that holds the slot, and follows an Orientation tab run instead", async () => {
    const active = run({ kind: "undo", state: "running", outcome: null });
    serve((url) => (url === "/api/orientation/undo" ? answer(409, { detail: "A undo run is active" }) : url === "/api/merge/current" ? answer(200, active) : null));
    const onAttach = vi.fn();
    render(<EditConfirm request={{ kind: "undo", suspects: [suspect(1, { status: "fixed" })] }} turns={turns} status={status()} onStarted={onAttach} onCancel={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "Undo 1 fix" }));
    await waitFor(() => expect(screen.getByTestId("edit-refusal").textContent).toContain("An Orientation tab undo run is active"));
    fireEvent.click(screen.getByRole("button", { name: "Show its progress" }));
    expect(onAttach).toHaveBeenCalledWith(active);
  });

  it("names a held face detection request, and reads the slot again until it is free", async () => {
    const held = { run_id: null, journal_id: null, held_id: "held-1", kind: "detection", state: "running", mode: "live", outcome: null, work: "face detection request", started_at: "2026-01-01T00:00:00+00:00", finished_at: null };
    let holding = true;
    serve((url) =>
      url === "/api/orientation/apply"
        ? answer(409, { detail: "A face detection request is active" })
        : url === "/api/merge/current"
          ? holding
            ? answer(200, held)
            : answer(404, { detail: "No run is active" })
          : null,
    );
    render(<EditConfirm request={applying(suspect(1))} turns={turns} status={status()} onStarted={vi.fn()} onCancel={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "Apply 1 turn" }));
    await waitFor(() => expect(screen.getByTestId("edit-refusal").textContent).toBe("A face detection request is active, so no photo can be turned until it ends."));
    expect(screen.queryByRole("button", { name: "Show its progress" })).toBeNull();
    holding = false;
    await waitFor(() => expect(screen.getByTestId("edit-refusal").textContent).toBe("The run that held the slot has ended, so confirming again may start this one."), {
      timeout: MERGE_POLL_MS * 6,
    });
  });

  it("says a workbench merge holds the slot, and shows any other refusal in the server's words", async () => {
    let refusal = 409;
    serve((url) =>
      url === "/api/orientation/apply"
        ? answer(refusal, { detail: refusal === 409 ? "A merge run is active" : "Immich 9.0.0 is untested" })
        : url === "/api/merge/current"
          ? answer(200, { kind: "merge" })
          : null,
    );
    const onCancel = vi.fn();
    render(<EditConfirm request={applying(suspect(1))} turns={turns} status={status()} onStarted={vi.fn()} onCancel={onCancel} />);
    fireEvent.click(await screen.findByRole("button", { name: "Apply 1 turn" }));
    await waitFor(() => expect(screen.getByTestId("edit-refusal").textContent).toBe("A workbench merge is running, so no photo can be turned until it ends."));
    expect(screen.queryByRole("button", { name: "Show its progress" })).toBeNull();
    refusal = 403;
    fireEvent.click(screen.getByRole("button", { name: "Apply 1 turn" }));
    await waitFor(() => expect(screen.getByTestId("edit-refusal").textContent).toBe("Immich 9.0.0 is untested"));
    // The refusal text can commit before the effect that re-binds Esc to onCancel runs, so press until a press lands.
    await waitFor(() => {
      fireEvent.keyDown(document, { key: "Escape" });
      expect(onCancel).toHaveBeenCalledTimes(1);
    });
  });

  it("waits for the accepted turns to be stored before it starts the run, and reads them again when it is refused", async () => {
    const calls = serve((url) => (url === "/api/orientation/apply" ? answer(422, { detail: "The accepted turns changed, so no run was started." }) : null));
    let store = () => {};
    const stored = new Promise<void>((resolve) => (store = resolve));
    const read = vi.fn(() => Promise.resolve());
    render(<EditConfirm request={applying(suspect(1))} turns={{ settled: () => stored, read }} status={status()} onStarted={vi.fn()} onCancel={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "Apply 1 turn" }));
    await act(async () => Promise.resolve());
    expect(calls.filter((call) => call.url === "/api/orientation/apply")).toEqual([]);
    store();
    await waitFor(() => expect(screen.getByTestId("edit-refusal").textContent).toBe("The accepted turns changed, so no run was started."));
    expect(read).toHaveBeenCalledTimes(1);
  });
});

describe("RunPanel", () => {
  it("polls a running run, stops it, and offers Close once it ended", async () => {
    vi.useFakeTimers();
    const started = run({ state: "running", outcome: null, done: 0, items: [item(1, null), item(2, null)] });
    const ended = run({ outcome: "stopped", items: [item(1, "verified"), item(2, "not attempted", "stopped")] });
    const posts: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        if (init?.method === "POST") {
          posts.push(url);
          return answer(200, { ...started, done: 1, items: [item(1, "verified"), item(2, null)] });
        }
        return answer(200, ended);
      }),
    );
    const onState = vi.fn();
    const onClose = vi.fn();
    const { rerender } = render(<RunPanel run={started} externalUrl="http://immich.example.invalid" onState={onState} onClose={onClose} />);
    expect(screen.getByTestId("run-headline").textContent).toBe("Turning photos: 0 of 2 photos");
    expect(screen.getAllByTestId("run-item").map((row) => row.dataset.outcome)).toEqual(["", ""]);
    fireEvent.click(screen.getByRole("button", { name: "Stop after this photo" }));
    await act(async () => {
      await Promise.resolve();
    });
    expect(posts).toEqual(["/api/merge/7/stop"]);
    expect(onState).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(MERGE_POLL_MS);
    });
    expect(onState).toHaveBeenLastCalledWith(ended);
    rerender(<RunPanel run={ended} externalUrl="http://immich.example.invalid" onState={onState} onClose={onClose} />);
    expect(screen.getByTestId("run-headline").textContent).toBe("Stopped: turned 1 of 2 photos");
    const rows = screen.getAllByTestId("run-item");
    expect(rows[0].textContent).toContain("Not reached, the run was stopped");
    expect(within(rows[0]).getByRole("link", { name: "Open in Immich" }).getAttribute("href")).toBe(`http://immich.example.invalid/photos/${id(2)}`);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("says what Stop and Close do as hover text", () => {
    const started = run({ state: "running", outcome: null, done: 0, items: [item(1, null), item(2, null)] });
    const { rerender } = render(<RunPanel run={started} externalUrl={null} onState={vi.fn()} onClose={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Stop after this photo" }).getAttribute("title")).toBe("Stop this run after the photo in progress. Photos already done stay done.");
    rerender(<RunPanel run={{ ...started, mode: "dry_run" }} externalUrl={null} onState={vi.fn()} onClose={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Stop after this photo" }).getAttribute("title")).toBe("Stop this simulated run after the photo in progress. Nothing is sent to Immich, so stopping changes nothing.");
    rerender(<RunPanel run={run()} externalUrl={null} onState={vi.fn()} onClose={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Close" }).getAttribute("title")).toBe("Close the report of this run");
  });
});

describe("confirmTitle", () => {
  const live = { dryRun: false, reason: null, blocked: null };
  const dry = { dryRun: true, reason: "r", blocked: null };

  it("says a live apply writes to Immich and a dry run sends nothing, and puts a refusal or a wait first", () => {
    const apply = applying(suspect(1));
    expect(confirmTitle(apply, live, false, true, false)).toBe("Send each turn to Immich as a rotate edit. Dry run is off. The original files are never changed.");
    expect(confirmTitle(apply, dry, false, true, false)).toBe("Simulate turns. Nothing is sent to Immich, and the run is only recorded.");
    expect(confirmTitle({ kind: "undo", suspects: [suspect(1)] }, live, false, true, false)).toBe("Send each photo's earlier edits back to Immich. Dry run is off.");
    expect(confirmTitle({ kind: "undo", suspects: [suspect(1)] }, dry, false, true, false)).toBe("Simulate undoing the fixes. Nothing is sent to Immich, and the run is only recorded.");
    expect(confirmTitle(apply, live, false, true, true)).toMatch(/\(Enter\)$/);
    expect(confirmTitle(apply, { dryRun: false, reason: null, blocked: "Turning photos is off." }, false, true, false)).toBe("Turning photos is off.");
    expect(confirmTitle(apply, null, false, true, false)).toBe("Waiting to read whether this run is live or a dry run");
    expect(confirmTitle(apply, live, false, false, false)).toBe("Waiting to read the queue before the run can start");
    expect(confirmTitle(apply, live, true, true, false)).toBe("The run is being started");
  });
});
