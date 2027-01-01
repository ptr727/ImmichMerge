import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import FixedList, { detectionNote, errorText, faceCounts, readinessText, reconcileSelection } from "./FixedList";
import { useRunWatch } from "./runWatch";
import { FROM_APP, IdleObserver, PROXY_REPLIES } from "./testStubs";
import type { FixedAsset, FixedPage, JobRequest, Status, StoreState, StoreStatus } from "./types";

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

function row(n: number, assetIds: string[], outcome: JobRequest["outcome"], detail: string | null = null): JobRequest {
  return { id: n, held_id: "held-1", created_at: "2026-01-01T00:00:00+00:00", name: "refresh-faces", asset_ids: assetIds, mode: "live", immich_version: "4.0.0", outcome, detail };
}

const storeStatus: StoreStatus = {
  state: "ready",
  error: null,
  faces: 0,
  people: 0,
  named_people: 0,
  loose_faces: 0,
  dimension: 512,
  assignment_generation: 1,
  expected_faces: null,
};

const status: Status = {
  tool: { version: "1.2.3", config_dir: "/config", settings_error: null },
  settings: { schema_version: 1, default_distance_cap: 0.6, merge_chunk_size: 50, dry_run: true, theme: "dark", allow_immich_config_writes: false },
  immich: { url: "http://immich.example.invalid", external_url: null, reachable: true, version: "4.0.0", error: null },
  key: { present: true, permissions: ["asset.read"], error: null },
  admin_key: { present: false, permissions: null, error: null },
  modes: { merge_enabled: true, settings_readable: false, settings_writable: false },
  version_check: { tested_lowest: "4.0.0", tested_highest: "4.0.0", in_range: true, override: false, merge_allowed: true },
  database: { reachable: true, schema_ok: true, missing: [], counts: {}, error: null },
};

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

describe("the fixed list's words", () => {
  it("counts an asset's faces, named and journaled, and says why one is not ready", () => {
    expect(faceCounts(fixedAsset(1))).toBe("No faces");
    expect(faceCounts(fixedAsset(1, { face_count: 3, named_face_count: 1, journaled_face_count: 2 }))).toBe("3 faces, 1 on named people, 2 from before the fix");
    expect(readinessText(fixedAsset(1))).toBe("Ready for face detection");
    expect(readinessText(fixedAsset(1, { ready: false, ready_at: null }))).toBe("Waiting for Immich to draw the new preview");
    expect(readinessText(fixedAsset(1, { ready: false, redraw_expired: true }))).toMatch(/^Immich's redraw was not seen within a day/);
  });

  it("says what each chunk's outcome did, and which photos no chunk reached", () => {
    expect(detectionNote([row(1, [id(1), id(2)], "simulated")], [id(1), id(2)])).toEqual({
      text: "Face detection was simulated for 2 photos, and nothing was sent to Immich.",
      failed: false,
    });
    const mixed = detectionNote([row(1, [id(1)], "sent"), row(2, [id(2)], "refused", "Immich answered 400: Bad Request"), row(3, [id(3)], "unknown")], [id(1), id(2), id(3), id(4)]);
    expect(mixed.failed).toBe(true);
    expect(mixed.text).toBe(
      [
        "Face detection was requested for 1 photo. Immich runs it in its own time, and Refresh brings the new faces in.",
        "Immich refused the request for 1 photo: Immich answered 400: Bad Request.",
        "Immich did not confirm the request for 1 photo, so its job may be running.",
        "1 photo was not sent, since a chunk Immich did not confirm ended the request.",
      ].join(" "),
    );
  });

  it("keeps a selection the read still shows ready, with the read's own data, and drops one no longer ready or shown", () => {
    const selected = new Map([
      [id(1), fixedAsset(1)],
      [id(2), fixedAsset(2)],
      [id(4), fixedAsset(4)],
    ]);
    const next = reconcileSelection(selected, [fixedAsset(1, { face_count: 4 }), fixedAsset(2, { ready: false }), fixedAsset(3)]);
    expect([...next.keys()]).toEqual([id(1)]);
    expect(next.get(id(1))?.face_count).toBe(4);
    const none = new Map();
    expect(reconcileSelection(none, [fixedAsset(3)])).toBe(none);
  });
});

describe("FixedList", () => {
  function serve(pages: (url: string) => Promise<unknown>, detection: () => Promise<unknown> = () => answer(200, []), store: () => StoreState = () => "ready") {
    const posts: unknown[] = [];
    const reads: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        if (url === "/api/store" || (url === "/api/refresh" && init?.method === "POST")) {
          return answer(200, { ...storeStatus, state: store() });
        }
        if (url.startsWith("/api/orientation/fixed")) {
          reads.push(url);
          return pages(url);
        }
        if (url === "/api/orientation/refresh-faces" && init?.method === "POST") {
          posts.push(JSON.parse(String(init.body)));
          return detection();
        }
        return answer(404, { detail: "not here" });
      }),
    );
    return { posts, reads };
  }

  const page: FixedPage = {
    total: 2,
    assets: [
      fixedAsset(1, {
        faces: [
          { face_id: "face-a", named: true, journaled: true },
          { face_id: "face-b", named: false, journaled: false },
        ],
        face_count: 2,
        named_face_count: 1,
        journaled_face_count: 1,
      }),
      fixedAsset(2, { ready: false, ready_at: null }),
    ],
  };

  it("lists each fixed photo with its faces, offers only a ready one, and sends the confirmed request", async () => {
    const { posts, reads } = serve(
      () => answer(200, page),
      () => answer(200, [row(1, [id(1)], "simulated")]),
    );
    render(<FixedList lead={null} panel={null} status={status} externalUrl="http://immich.example.invalid" refreshKey={0} runBlock={null} runNote={null} />);
    await waitFor(() => expect(screen.getByTestId("fixed-count").textContent).toBe("2 fixed photos"));
    expect(reads[0]).toBe("/api/orientation/fixed?limit=100&offset=0");
    const first = screen.getByRole("article", { name: "Photo 000001" });
    expect(within(first).getByTestId("fixed-counts").textContent).toBe("2 faces, 1 on named people, 1 from before the fix");
    expect(first.querySelectorAll('[data-testid="fixed-face"]')).toHaveLength(2);
    expect(within(first).getByRole("link", { name: "Open in Immich" }).getAttribute("href")).toBe(`http://immich.example.invalid/photos/${id(1)}`);
    const second = screen.getByRole("article", { name: "Photo 000002" });
    expect((within(second).getByRole("checkbox") as HTMLInputElement).disabled).toBe(true);
    expect(within(second).getByTestId("fixed-readiness").textContent).toBe("Waiting for Immich to draw the new preview");

    const detect = screen.getByRole("button", { name: "Detect faces again" }) as HTMLButtonElement;
    expect(detect.disabled).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Select ready" }));
    expect(screen.getByTestId("selected-fixed").textContent).toBe("1 photo selected");
    fireEvent.click(detect);
    const dialog = screen.getByRole("dialog", { name: "Confirm face detection" });
    expect(within(dialog).getByTestId("contact-sheet").dataset.count).toBe("1");
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Each photo above is upright" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Simulate detecting faces on 1 photo" }));
    await waitFor(() => expect(screen.getByTestId("fixed-note").textContent).toBe("Face detection was simulated for 1 photo, and nothing was sent to Immich."));
    expect(posts).toEqual([{ asset_ids: [id(1)] }]);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByTestId("selected-fixed").textContent).toBe("0 photos selected");
    await waitFor(() => expect(reads).toHaveLength(2));
  });

  it("says a live request is off where the key lacks job.create, and holds the request while a run is active", async () => {
    serve(() => answer(200, page));
    render(
      <FixedList lead={null} panel={null} status={{ ...status, settings: { ...status.settings, dry_run: false } }} externalUrl={null} refreshKey={0} runBlock="An apply or undo run is active" runNote={null} />,
    );
    await screen.findByRole("article", { name: "Photo 000001" });
    expect(screen.getByTestId("detection-off").textContent).toContain("The API key lacks job.create");
    fireEvent.click(screen.getByRole("checkbox", { name: "Select Photo 000001" }));
    expect((screen.getByRole("button", { name: "Detect faces again" }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText("Wait until the run ends.")).toBeTruthy();
  });

  it("frees the run slot as soon as its own request is answered, before the slot is read again", async () => {
    let held = false;
    serve(
      () => answer(200, page),
      () => {
        held = false;
        return answer(200, [row(1, [id(1)], "simulated")]);
      },
    );
    const served = vi.mocked(fetch).getMockImplementation()!;
    const current = { run_id: null, held_id: "held-1", kind: "detection", state: "running", work: "face detection request" };
    vi.mocked(fetch).mockImplementation((url, init) => (held && String(url) === "/api/merge/current" ? (answer(200, current) as unknown as Promise<Response>) : served(url, init)));
    const Slot = () => <p data-testid="slot">{useRunWatch().run?.kind ?? "free"}</p>;
    render(<FixedList lead={<Slot />} panel={null} status={status} externalUrl={null} refreshKey={0} runBlock={null} runNote={null} />);
    fireEvent.click(await screen.findByRole("checkbox", { name: "Select Photo 000001" }));
    fireEvent.click(screen.getByRole("button", { name: "Detect faces again" }));
    held = true;
    await act(async () => void document.dispatchEvent(new Event("visibilitychange")));
    await waitFor(() => expect(screen.getByTestId("slot").textContent).toBe("detection"));
    fireEvent.click(screen.getByRole("checkbox", { name: "Each photo above is upright" }));
    fireEvent.click(screen.getByRole("button", { name: "Simulate detecting faces on 1 photo" }));
    await screen.findByTestId("fixed-note");
    expect(screen.getByTestId("slot").textContent).toBe("free");
  });

  it("leaves out the line naming another run behind its own request", async () => {
    serve(() => answer(200, page));
    render(<FixedList lead={null} panel={null} status={status} externalUrl={null} refreshKey={0} runBlock={null} runNote={<p>another run</p>} />);
    fireEvent.click(await screen.findByRole("checkbox", { name: "Select Photo 000001" }));
    expect(screen.getByText("another run")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Detect faces again" }));
    expect(screen.queryByText("another run")).toBeNull();
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }));
    expect(screen.getByText("another run")).toBeTruthy();
  });

  it("waits for a loading face store, reading the list again once it is ready", async () => {
    let state: StoreState = "loading";
    serve(
      () => (state === "ready" ? answer(200, page) : answer(503, { detail: { state, error: null } })),
      undefined,
      () => state,
    );
    render(<FixedList lead={null} panel={null} status={status} externalUrl={null} refreshKey={0} runBlock={null} runNote={null} />);
    await waitFor(() =>
      expect(screen.getByTestId("fixed-error").textContent).toBe("The fixed photos need the face store, which is still loading. The list is read again once it is ready."),
    );
    state = "ready";
    await waitFor(() => expect(screen.getByTestId("fixed-count").textContent).toBe("2 fixed photos"), { timeout: 4000 });
    expect(screen.queryByTestId("fixed-error")).toBeNull();
  });

  it("stops reading the list while a cancelled store waits for Refresh, which loads it again", async () => {
    let state: StoreState = "cancelled";
    const { reads } = serve(
      () => (state === "ready" ? answer(200, page) : answer(503, { detail: { state, error: null } })),
      undefined,
      () => state,
    );
    render(<FixedList lead={null} panel={null} status={status} externalUrl={null} refreshKey={0} runBlock={null} runNote={null} />);
    await waitFor(() => expect(screen.getByTestId("fixed-error").textContent).toBe("The fixed photos need the face store, whose load was cancelled. Refresh loads it again."));
    const settled = reads.length;
    await new Promise((resolve) => setTimeout(resolve, 2000));
    expect(reads).toHaveLength(settled);
    state = "ready";
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByTestId("fixed-count").textContent).toBe("2 fixed photos"));
  });

  it("says why the list cannot be read for each store state", () => {
    expect(errorText({ status: 500, detail: "Boom", storeState: null })).toBe("The fixed photos could not be read: Boom");
    expect(errorText({ status: 503, detail: "Database unreachable", storeState: "error" })).toBe(
      "The fixed photos need the face store, which failed to load: Database unreachable. Refresh loads it again.",
    );
    expect(errorText({ status: 503, detail: "IMMICH_API_KEY is not set", storeState: null })).toBe("The fixed photos cannot be listed: IMMICH_API_KEY is not set");
  });

  it("reads the list again on Refresh while the store loads, without asking for a store refresh", async () => {
    const { reads } = serve(
      () => answer(503, { detail: { state: "loading", error: null } }),
      undefined,
      () => "loading",
    );
    const calls = vi.mocked(fetch).mock.calls;
    render(<FixedList lead={null} panel={null} status={status} externalUrl={null} refreshKey={0} runBlock={null} runNote={null} />);
    await waitFor(() => expect(screen.getByTestId("fixed-error").textContent).toContain("still loading"));
    const before = reads.length;
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(reads.length).toBeGreaterThan(before));
    expect(calls.some(([url]) => url === "/api/refresh")).toBe(false);
    expect(screen.queryByTestId("store-error")).toBeNull();
  });

  it.each(PROXY_REPLIES)("claims no failed read while the store is read again after %s answers a refresh", async (_name, reply, reason) => {
    serve(() => answer(200, page));
    render(<FixedList lead={null} panel={null} status={status} externalUrl={null} refreshKey={0} runBlock={null} runNote={null} />);
    await screen.findByRole("article", { name: "Photo 000001" });
    const fetchMock = vi.mocked(fetch);
    const original = fetchMock.getMockImplementation()!;
    // The store read that follows the lost answer never ends.
    fetchMock.mockImplementation((url, init) => {
      if (url === "/api/refresh") return Promise.resolve(reply());
      return url === "/api/store" ? new Promise(() => {}) : original(url, init);
    });
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect((await screen.findByTestId("store-error")).textContent).toBe(`Not known whether the refresh started: ${reason}.`);
  });

  it("shows a failed store refresh and holds the button while it runs", async () => {
    serve(() => answer(200, page));
    render(<FixedList lead={null} panel={null} status={status} externalUrl={null} refreshKey={0} runBlock={null} runNote={null} />);
    await screen.findByRole("article", { name: "Photo 000001" });
    const fetchMock = vi.mocked(fetch);
    const original = fetchMock.getMockImplementation()!;
    let fail: (value: Response) => void = () => undefined;
    fetchMock.mockImplementation((url, init) =>
      url === "/api/refresh" ? new Promise((resolve) => (fail = resolve)) : original(url, init),
    );
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect((screen.getByRole("button", { name: "Refreshing..." }) as HTMLButtonElement).disabled).toBe(true);
    await act(async () => fail((await answer(502, { detail: "The database read failed" })) as unknown as Response));
    expect((await screen.findByTestId("store-error")).textContent).toBe("The face store could not be refreshed: The database read failed");
  });

  it("reads the store's assignments on Refresh before it reads the list again, and retries a face crop that failed", async () => {
    const { reads } = serve(() => answer(200, page));
    const calls = vi.mocked(fetch).mock.calls;
    render(<FixedList lead={null} panel={null} status={status} externalUrl={null} refreshKey={0} runBlock={null} runNote={null} />);
    await screen.findByRole("article", { name: "Photo 000001" });
    const crop = () => screen.getByRole("article", { name: "Photo 000001" }).querySelector('[data-testid="fixed-face"] img[src*="face-a"]');
    fireEvent.error(crop()!);
    expect(crop()).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(reads).toHaveLength(2));
    const order = calls.map(([url]) => String(url)).filter((url) => url === "/api/refresh" || url.startsWith("/api/orientation/fixed"));
    expect(order).toEqual([reads[0], "/api/refresh", reads[1]]);
    await waitFor(() => expect(crop()).not.toBeNull());
  });

  it("takes a refused refresh during a load that began elsewhere as no failure", async () => {
    let state: StoreState = "ready";
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        if (url === "/api/refresh" && init?.method === "POST") {
          state = "loading";
          return answer(503, { detail: { state, error: null } });
        }
        if (url === "/api/store") return answer(200, { ...storeStatus, state });
        if (url.startsWith("/api/orientation/fixed")) return state === "ready" ? answer(200, page) : answer(503, { detail: { state, error: null } });
        return answer(404, { detail: "not here" });
      }),
    );
    render(<FixedList lead={null} panel={null} status={status} externalUrl={null} refreshKey={0} runBlock={null} runNote={null} />);
    await screen.findByRole("article", { name: "Photo 000001" });
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByTestId("fixed-error").textContent).toContain("still loading"));
    expect(screen.queryByTestId("store-error")).toBeNull();
  });

  it("shows no card of the last page while the next one is read, and drops the last page's selection", async () => {
    let release: (value: unknown) => void = () => undefined;
    const second: FixedPage = { total: 150, assets: [fixedAsset(101)] };
    serve((url) =>
      url.endsWith("offset=0") ? answer(200, { ...page, total: 150 }) : new Promise((resolve) => (release = resolve)).then(() => answer(200, second)),
    );
    render(<FixedList lead={null} panel={null} status={status} externalUrl={null} refreshKey={0} runBlock={null} runNote={null} />);
    await screen.findByRole("article", { name: "Photo 000001" });
    fireEvent.click(screen.getByRole("checkbox", { name: "Select Photo 000001" }));
    expect(screen.getByTestId("selected-fixed").textContent).toBe("1 photo selected");
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.queryByRole("article", { name: "Photo 000001" })).toBeNull();
    expect(screen.getByTestId("selected-fixed").textContent).toBe("0 photos selected");
    await act(async () => release(null));
    await screen.findByRole("article", { name: "Photo 000101" });
  });

  it("steps back to the last page where the shown page empties", async () => {
    let total = 101;
    const { reads } = serve((url) =>
      url.endsWith("offset=0") ? answer(200, { ...page, total }) : answer(200, total > 100 ? { total, assets: [fixedAsset(101)] } : { total, assets: [] }),
    );
    render(<FixedList lead={null} panel={null} status={status} externalUrl={null} refreshKey={0} runBlock={null} runNote={null} />);
    await screen.findByRole("article", { name: "Photo 000001" });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByRole("article", { name: "Photo 000101" });
    total = 100;
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await screen.findByRole("article", { name: "Photo 000001" });
    expect(reads.slice(-2)).toEqual(["/api/orientation/fixed?limit=100&offset=100", "/api/orientation/fixed?limit=100&offset=0"]);
  });

  it("says when no photo is fixed", async () => {
    serve(() => answer(200, { total: 0, assets: [] }));
    render(<FixedList lead={null} panel={null} status={status} externalUrl={null} refreshKey={0} runBlock={null} runNote={null} />);
    expect((await screen.findByTestId("fixed-empty")).textContent).toContain("No fixed photos");
  });

  it("says what each button does, and that a face detection request waits on a confirmation and on the run slot", async () => {
    serve(() => answer(200, page));
    const { rerender } = render(<FixedList lead={null} panel={null} status={status} externalUrl={null} refreshKey={0} runBlock={null} runNote={null} />);
    await waitFor(() => expect(screen.getByTestId("fixed-count").textContent).toBe("2 fixed photos"));
    const title = (name: string) => screen.getByRole("button", { name }).getAttribute("title");
    expect(title("Refresh")).toBe("Reload the face store and read the fixed photos again. Nothing is changed in Immich.");
    expect(title("Select ready")).toBe("Select every photo on this page whose upright preview is ready");
    expect(title("Detect faces again")).toBe("No fixed photo is selected");
    expect(title("Clear")).toBe("No fixed photo is selected");
    fireEvent.click(screen.getByRole("button", { name: "Select ready" }));
    expect(title("Detect faces again")).toContain("the confirmation says whether dry run applies");
    expect(title("Clear")).toBe("Clear the selection of fixed photos");
    expect(screen.getByRole("checkbox", { name: "Select Photo 000002" }).getAttribute("title")).toBe("This photo cannot be selected until its upright preview is ready");
    rerender(<FixedList lead={null} panel={null} status={status} externalUrl={null} refreshKey={0} runBlock="An apply or undo run is active" runNote={null} />);
    expect(title("Detect faces again")).toBe("An apply or undo run is active");
  });
});
