import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import DetectionConfirm, { detectionLabel, detectionMode, detectionWarnings } from "./DetectionDialog";
import { FROM_APP, IdleObserver, PROXY_REPLIES, proxied } from "./testStubs";
import type { FixedAsset, JobRequest, Status } from "./types";

function status(patch: { dryRun?: boolean; permissions?: string[] | null; present?: boolean; version?: string | null; allowed?: boolean } = {}): Status {
  return {
    tool: { version: "1.2.3", config_dir: "/config", settings_error: null },
    settings: { schema_version: 1, default_distance_cap: 0.6, merge_chunk_size: 50, dry_run: patch.dryRun ?? false, theme: "dark", allow_immich_config_writes: false },
    immich: { url: "http://immich.example.invalid", external_url: null, reachable: true, version: patch.version === undefined ? "4.0.0" : patch.version, error: null },
    key: { present: patch.present ?? true, permissions: patch.permissions === undefined ? ["asset.read", "job.create"] : patch.permissions, error: null },
    admin_key: { present: false, permissions: null, error: null },
    modes: { merge_enabled: true, settings_readable: false, settings_writable: false },
    version_check: { tested_lowest: "4.0.0", tested_highest: "4.0.0", in_range: patch.allowed ?? true, override: false, merge_allowed: patch.allowed ?? true },
    database: { reachable: true, schema_ok: true, missing: [], counts: {}, error: null },
  };
}

const id = (n: number): string => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;

function fixedAsset(n: number, patch: Partial<FixedAsset> = {}): FixedAsset {
  return {
    asset_id: id(n),
    width: 300,
    height: 400,
    edits_fingerprint: `fp-${n}`,
    edited: true,
    change_id: n,
    current_change_id: n,
    ready_at: "2026-01-01T00:00:00+00:00",
    redraw_expired: false,
    ready: true,
    faces: [],
    face_count: 0,
    named_face_count: 0,
    journaled_face_count: 0,
    ...patch,
  };
}

const answer = (code: number, body: unknown) =>
  Promise.resolve({ headers: FROM_APP, ok: code < 300, status: code, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", IdleObserver);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("detectionMode", () => {
  it("is live with job.create on a tested version, and a dry run whatever the key holds", () => {
    expect(detectionMode(status())).toEqual({ dryRun: false, reason: null, blocked: null });
    expect(detectionMode(status({ dryRun: true, permissions: [], allowed: false }))).toEqual({
      dryRun: true,
      reason: "Dry run is on in Settings, This tool.",
      blocked: null,
    });
  });

  it("refuses a live request where the key is unknown, lacks job.create, or the version is untested", () => {
    expect(detectionMode(status({ permissions: null })).blocked).toMatch(/^The API key's permissions could not be read, so whether it holds job\.create is unknown/);
    expect(detectionMode(status({ present: false })).blocked).toMatch(/^No API key is set/);
    const lacking = detectionMode(status({ permissions: ["asset.read"] })).blocked ?? "";
    expect(lacking).toContain("The API key lacks job.create, which the face detection request needs.");
    expect(lacking).toContain("Each photo's menu in Immich holds the same action");
    expect(detectionMode(status({ permissions: ["all"] })).blocked).toBeNull();
    expect(detectionMode(status({ allowed: false, version: "9.0.0" })).blocked).toMatch(/^Immich 9\.0\.0 is outside the range .*so face detection cannot be requested\./);
  });
});

describe("detectionWarnings", () => {
  it("counts the faces on named people at risk, and names the photos holding them", () => {
    const [deleted] = detectionWarnings([fixedAsset(1, { named_face_count: 2 }), fixedAsset(2), fixedAsset(3, { named_face_count: 1 })]);
    expect(deleted.key).toBe("deleted");
    expect(deleted.text).toContain("Every other machine-learning face on these photos is deleted with its person assignment. Up to 3 faces on named people are at risk.");
    expect(deleted.items).toEqual(["Photo 000001 (2 named)", "Photo 000003 (1 named)"]);
    expect(detectionWarnings([fixedAsset(1, { named_face_count: 1 })])[0].text).toContain("Up to 1 face on named people is at risk.");
    expect(detectionWarnings([fixedAsset(1)])[0].text).toContain("No face on these photos sits on a named person.");
  });

  it("labels the confirmation by the mode", () => {
    expect(detectionLabel(1, detectionMode(status()))).toBe("Detect faces on 1 photo");
    expect(detectionLabel(2, detectionMode(status({ dryRun: true })))).toBe("Simulate detecting faces on 2 photos");
  });
});

describe("DetectionConfirm", () => {
  function serve(reply: () => Promise<unknown>) {
    const posts: unknown[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        if (url === "/api/orientation/refresh-faces" && init?.method === "POST") {
          posts.push(JSON.parse(String(init.body)));
          return reply();
        }
        return answer(404, { detail: "not here" });
      }),
    );
    return posts;
  }

  it("shows each photo's preview, sends only once they are confirmed upright, and hands back the journal rows", async () => {
    const rows: JobRequest[] = [
      { id: 1, held_id: "held-1", created_at: "2026-01-01T00:00:00+00:00", name: "refresh-faces", asset_ids: [id(1), id(2)], mode: "live", immich_version: "4.0.0", outcome: "sent", detail: null },
    ];
    const posts = serve(() => answer(200, rows));
    const onDone = vi.fn();
    render(<DetectionConfirm assets={[fixedAsset(1, { named_face_count: 1 }), fixedAsset(2)]} status={status()} onDone={onDone} onCancel={vi.fn()} />);
    const dialog = screen.getByRole("dialog", { name: "Confirm face detection" });
    expect(within(dialog).getByTestId("detection-mode").dataset.mode).toBe("live");
    expect(within(dialog).getByTestId("contact-sheet").dataset.count).toBe("2");
    expect(dialog.querySelector('[data-warning="deleted"]')).not.toBeNull();
    const send = within(dialog).getByRole("button", { name: "Detect faces on 2 photos" }) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Each photo above is upright" }));
    expect(send.disabled).toBe(false);
    fireEvent.click(send);
    await waitFor(() => expect(onDone).toHaveBeenCalledWith(rows, [id(1), id(2)]));
    expect(posts).toEqual([{ asset_ids: [id(1), id(2)] }]);
  });

  it.each(PROXY_REPLIES)("says after %s that it is not known whether detection started, and asks for a read", async (_name, reply, reason) => {
    serve(() => answer(200, []));
    proxied((url) => url === "/api/orientation/refresh-faces", reply);
    const onDone = vi.fn();
    const onUnknown = vi.fn();
    render(<DetectionConfirm assets={[fixedAsset(1)]} status={status({ dryRun: true })} onDone={onDone} onUnknown={onUnknown} onCancel={vi.fn()} />);
    fireEvent.click(screen.getByRole("checkbox", { name: "Each photo above is upright" }));
    fireEvent.click(screen.getByRole("button", { name: "Simulate detecting faces on 1 photo" }));
    await waitFor(() => expect(screen.getByTestId("detection-refusal").textContent).toBe(`Not known whether face detection started: ${reason}.`));
    expect(onUnknown).toHaveBeenCalledTimes(1);
    expect(onDone).not.toHaveBeenCalled();
  });

  it("shows a refusal in the server's words and stays open", async () => {
    const detail = `Face detection is sent only for fixed photos whose new edited preview Immich has drawn, and these are not: ${id(1)} (pending redraw)`;
    serve(() => answer(409, { detail }));
    const onDone = vi.fn();
    render(<DetectionConfirm assets={[fixedAsset(1)]} status={status({ dryRun: true })} onDone={onDone} onCancel={vi.fn()} />);
    expect(screen.getByTestId("detection-mode").dataset.mode).toBe("dry_run");
    fireEvent.click(screen.getByRole("checkbox", { name: "Each photo above is upright" }));
    fireEvent.click(screen.getByRole("button", { name: "Simulate detecting faces on 1 photo" }));
    await waitFor(() => expect(screen.getByTestId("detection-refusal").textContent).toBe(detail));
    expect(onDone).not.toHaveBeenCalled();
  });

  it("offers no send while the mode is unknown or a live request is refused", () => {
    const posts = serve(() => answer(200, []));
    const { rerender } = render(<DetectionConfirm assets={[fixedAsset(1)]} status={null} onDone={vi.fn()} onCancel={vi.fn()} />);
    expect((screen.getByRole("button", { name: "Reading the mode..." }) as HTMLButtonElement).disabled).toBe(true);
    rerender(<DetectionConfirm assets={[fixedAsset(1)]} status={status({ permissions: ["asset.read"] })} onDone={vi.fn()} onCancel={vi.fn()} />);
    expect(screen.getByTestId("detection-blocked").textContent).toContain("Face detection is off.");
    fireEvent.click(screen.getByRole("checkbox", { name: "Each photo above is upright" }));
    const send = screen.getByRole("button", { name: "Detect faces on 1 photo" }) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    fireEvent.click(send);
    expect(posts).toEqual([]);
  });

  it("gives the buttons and the checkbox hover text that follows the mode and the checkbox", () => {
    const { unmount } = render(<DetectionConfirm assets={[fixedAsset(1)]} status={status()} onDone={vi.fn()} onCancel={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Cancel" }).getAttribute("title")).toBe("Close this dialog without requesting face detection (Esc)");
    expect(screen.getByRole("checkbox", { name: "Each photo above is upright" }).getAttribute("title")).toContain("every photo shown is the right way up");
    const send = screen.getByRole("button", { name: "Detect faces on 1 photo" });
    expect(send.getAttribute("title")).toBe("Tick that each photo is upright first");
    fireEvent.click(screen.getByRole("checkbox", { name: "Each photo above is upright" }));
    expect(send.getAttribute("title")).toBe("Ask Immich to detect faces on these photos again. Dry run is off.");
    unmount();

    render(<DetectionConfirm assets={[fixedAsset(1)]} status={status({ dryRun: true })} onDone={vi.fn()} onCancel={vi.fn()} />);
    fireEvent.click(screen.getByRole("checkbox", { name: "Each photo above is upright" }));
    expect(screen.getByRole("button", { name: "Simulate detecting faces on 1 photo" }).getAttribute("title")).toBe(
      "Simulate the request. Nothing is sent to Immich, and the request is only recorded.",
    );
  });

  it("says why Cancel and the checkbox are disabled while the request is being sent", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<DetectionConfirm assets={[fixedAsset(1)]} status={status()} onDone={vi.fn()} onCancel={vi.fn()} />);
    fireEvent.click(screen.getByRole("checkbox", { name: "Each photo above is upright" }));
    fireEvent.click(screen.getByRole("button", { name: "Detect faces on 1 photo" }));
    expect((screen.getByRole("button", { name: "Cancel" }) as HTMLButtonElement).getAttribute("title")).toBe("The detection request is being sent, so this dialog cannot be closed");
    expect(screen.getByRole("checkbox", { name: "Each photo above is upright" }).getAttribute("title")).toBe("The detection request is being sent, so this cannot be changed");
  });

  it("gives the blocked reason as the hover text of a send that cannot go", () => {
    render(<DetectionConfirm assets={[fixedAsset(1)]} status={status({ permissions: ["asset.read"] })} onDone={vi.fn()} onCancel={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Detect faces on 1 photo" }).getAttribute("title")).toContain("The API key lacks job.create");
  });
});
