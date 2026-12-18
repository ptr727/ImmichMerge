import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import DetectionConfirm, { detectionLabel, detectionMode, detectionWarnings } from "./DetectionDialog";
import { IdleObserver } from "./testStubs";
import type { FixedAsset, JobRequest, Status } from "./types";

function status(patch: { dryRun?: boolean; permissions?: string[] | null; present?: boolean; version?: string | null; allowed?: boolean } = {}): Status {
  return {
    tool: { version: "1.2.3", config_dir: "/config", settings_error: null },
    settings: { schema_version: 1, default_distance_cap: 0.6, merge_chunk_size: 50, dry_run: patch.dryRun ?? false, theme: "dark", allow_immich_config_writes: false },
    immich: { url: "http://immich.example.invalid", external_url: null, reachable: true, version: patch.version === undefined ? "3.4.2" : patch.version, error: null },
    key: { present: patch.present ?? true, permissions: patch.permissions === undefined ? ["asset.read", "job.create"] : patch.permissions, error: null },
    admin_key: { present: false, permissions: null, error: null },
    modes: { merge_enabled: true, settings_readable: false, settings_writable: false },
    version_check: { tested_lowest: "3.4.2", tested_highest: "4.0.0", in_range: patch.allowed ?? true, override: false, merge_allowed: patch.allowed ?? true },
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
  Promise.resolve({ ok: code < 300, status: code, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });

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
      reason: "dry_run is true in config/settings.json.",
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
    const [deleted] = detectionWarnings([fixedAsset(1, { named_face_count: 2 }), fixedAsset(2), fixedAsset(3, { named_face_count: 1 })], "4.0.0");
    expect(deleted.key).toBe("deleted");
    expect(deleted.text).toContain("Every other machine-learning face on these photos is deleted with its person assignment. Up to 3 faces on named people are at risk.");
    expect(deleted.items).toEqual(["Photo 000001 (2 named)", "Photo 000003 (1 named)"]);
    expect(detectionWarnings([fixedAsset(1, { named_face_count: 1 })], "4.0.0")[0].text).toContain("Up to 1 face on named people is at risk.");
    expect(detectionWarnings([fixedAsset(1)], "4.0.0")[0].text).toContain("No face on these photos sits on a named person.");
  });

  it("warns below 4.0.0, or where the version is unread, that faces are lost and a fix leaving any edit cannot be undone while it stays there", () => {
    expect(detectionWarnings([fixedAsset(1)], "4.0.0").map((item) => item.key)).toEqual(["deleted"]);
    const below = detectionWarnings([fixedAsset(1)], "3.4.2");
    expect(below.map((item) => item.key)).toEqual(["deleted", "below-4", "undo"]);
    expect(below[1].text).toMatch(/^Immich 3\.4\.2 is below 4\.0\.0\. .*most or all existing machine-learning faces on these photos are deleted\. Immich's own views also draw the new boxes off their faces\.$/);
    expect(below[2].text).toBe(
      "Afterwards, while Immich is below 4.0.0, a fix on a photo that keeps a crop, rotate, or mirror edit cannot be undone once Immich detects new faces on it, since they are in an edited space. A fix that leaves the photo with no edit, or edits that cancel out, can still be undone.",
    );
    expect(detectionWarnings([fixedAsset(1)], null)[1].text).toMatch(/^The Immich version could not be read, so it is taken as below 4\.0\.0\. /);
  });

  it("scopes the below 4.0.0 warning to the photos that still have an edit", () => {
    const keys = (assets: FixedAsset[], version: string | null) => detectionWarnings(assets, version).map((item) => item.key);
    const none = [fixedAsset(1, { edited: false }), fixedAsset(2, { edited: false })];
    expect(keys(none, "3.4.2")).toEqual(["deleted", "undo"]);
    expect(keys(none, null)).toEqual(["deleted", "undo"]);
    expect(keys(none, "4.0.0")).toEqual(["deleted"]);
    expect(detectionWarnings(none, null)[1].text).toMatch(/^The Immich version could not be read, so it is taken as below 4\.0\.0\. Afterwards, /);
    expect(detectionWarnings(none, "3.4.2")[1].text).toMatch(/^Immich 3\.4\.2 is below 4\.0\.0\. Afterwards, /);
    expect(detectionWarnings([fixedAsset(1)], "3.4.2")[2].text).toMatch(/^Afterwards, /);
    const all = detectionWarnings([fixedAsset(1), fixedAsset(2)], "3.4.2");
    expect(all.map((item) => item.key)).toEqual(["deleted", "below-4", "undo"]);
    expect(all[1].text).not.toContain("that still have an edit");
    const mixed = detectionWarnings([fixedAsset(1), fixedAsset(2, { edited: false }), fixedAsset(3)], "3.4.2");
    expect(mixed.map((item) => item.key)).toEqual(["deleted", "below-4", "undo"]);
    expect(mixed[1].text).toContain("This holds for the 2 of 3 photos that still have an edit, and not for the others.");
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
      { id: 1, created_at: "2026-01-01T00:00:00+00:00", name: "refresh-faces", asset_ids: [id(1), id(2)], mode: "live", immich_version: "3.4.2", outcome: "sent", detail: null },
    ];
    const posts = serve(() => answer(200, rows));
    const onDone = vi.fn();
    render(<DetectionConfirm assets={[fixedAsset(1, { named_face_count: 1 }), fixedAsset(2)]} status={status()} onDone={onDone} onCancel={vi.fn()} />);
    const dialog = screen.getByRole("dialog", { name: "Confirm face detection" });
    expect(within(dialog).getByTestId("detection-mode").dataset.mode).toBe("live");
    expect(within(dialog).getByTestId("contact-sheet").dataset.count).toBe("2");
    expect(dialog.querySelector('[data-warning="undo"]')).not.toBeNull();
    const send = within(dialog).getByRole("button", { name: "Detect faces on 2 photos" }) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Each photo above is upright" }));
    expect(send.disabled).toBe(false);
    fireEvent.click(send);
    await waitFor(() => expect(onDone).toHaveBeenCalledWith(rows, [id(1), id(2)]));
    expect(posts).toEqual([{ asset_ids: [id(1), id(2)] }]);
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
});
