import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearJsonCache } from "./hooks";
import Inspector from "./Inspector";
import { FROM_APP, PROXY_REPLIES, proxied, serveFlag, sizedObserver } from "./testStubs";
import type { AssetFace, AssetFaces, Box, Candidate } from "./types";

let frameSize = { width: 0, height: 0 };

function serve(asset: AssetFaces | null): void {
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string) => {
      if (url.startsWith("/api/assets/")) {
        return Promise.resolve(
          asset === null
            ? { headers: FROM_APP, ok: false, status: 500, text: () => Promise.resolve('{"detail":"Down"}') }
            : { headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(structuredClone(asset)) },
        );
      }
      return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve({ person_id: "anchor", total: 0, faces: [] }) });
    }),
  );
}

function candidate(assetId: string): Candidate {
  return {
    kind: "face",
    id: "before",
    person_id: null,
    name: null,
    is_hidden: false,
    face_count: 2,
    best_distance: 0.2,
    best_face: { id: "before", asset_id: assetId, box: [0, 0, 1, 1] },
    anchor_face_id: "anchor-face",
    in_cap_count: 1,
    photo_date: "2020-01-01T00:00:00",
    co_occurrence: 0,
    in_cap_distances: [0.2],
    known_companions: 0,
    also_close_to: null,
  };
}

const inspector = (assetId: string) => (
  <Inspector candidate={candidate(assetId)} anchor={null} anchorId="anchor" externalUrl={null} maxDistance={0.5} onOpenLightbox={vi.fn()} />
);

const show = (assetId: string) => render(inspector(assetId));

const face = (id: string, box: Box, width: number, height: number, boxEdited: boolean, viewBox: Box | null = box, viewSize: [number, number] = [width, height]): AssetFace => ({
  id,
  box,
  image_width: width,
  image_height: height,
  person_id: null,
  name: null,
  is_hidden: false,
  box_edited: boxEdited,
  view_box: viewBox,
  view_width: viewSize[0],
  view_height: viewSize[1],
});

const photo = () => within(screen.getByTestId("photo-frame")).queryByRole("img", { name: "Source photo" });

beforeEach(() => vi.stubGlobal("ResizeObserver", sizedObserver(() => frameSize)));

afterEach(() => {
  cleanup();
  clearJsonCache();
  vi.unstubAllGlobals();
});

describe("Inspector close to another person", () => {
  const box = (distance: number, is_hidden = false) => {
    serve(null);
    const found = { ...candidate("a"), also_close_to: { person_id: "s", name: "Sam", is_hidden, distance, face_id: "sam-face" } };
    render(<Inspector candidate={found} anchor={null} anchorId="anchor" externalUrl={null} maxDistance={0.5} />);
    return screen.getByRole("note");
  };

  it("names the person, both distances, and shows their matched face", () => {
    const note = box(0.23);
    expect(note.textContent).toBe("Also close to Sam (0.23), nearly as close as to the anchor (0.20).");
    expect(within(note).getByRole("img", { name: "Matched Sam face" }).getAttribute("src")).toContain("/img/face/sam-face?s=160");
  });

  it("says closer where the other person is closer than the anchor, and that they are hidden", () => {
    expect(box(0.11, true).textContent).toBe("Closer to Sam (0.11) than to the anchor (0.20), so it may be Sam. Sam is hidden in Immich.");
  });

  it("has no box where the candidate is not warned", () => {
    serve(null);
    render(<Inspector candidate={candidate("a")} anchor={null} anchorId="anchor" externalUrl={null} maxDistance={0.5} />);
    expect(screen.queryByRole("note")).toBeNull();
  });
});

describe("Inspector source photo", () => {
  it("shows the edited preview of an edited asset with the server's boxes from both spaces on the face", async () => {
    frameSize = { width: 300, height: 400 };
    serve({
      asset_id: "turned",
      photo_date: "2020-01-01T00:00:00",
      edited: true,
      edits_key: "k90",
      faces: [face("before", [40, 30, 120, 90], 400, 300, false, [210, 40, 270, 120], [300, 400]), face("after", [210, 40, 270, 120], 300, 400, true)],
    });
    show("turned");
    await waitFor(() => expect(screen.getAllByTestId("face-box")).toHaveLength(2));
    expect(photo()?.getAttribute("src")).toBe("/img/asset/turned?size=preview&edited=true&e=k90");
    const rects = screen.getAllByTestId("face-box").map((node) => [node.style.left, node.style.top, node.style.width, node.style.height].map((value) => parseFloat(value)));
    expect(rects).toEqual([
      [210, 40, 60, 80],
      [210, 40, 60, 80],
    ]);
  });

  it("falls back to the unedited preview with no boxes when the asset's faces cannot be read", async () => {
    serve(null);
    show("down");
    await waitFor(() => expect(photo()?.getAttribute("src")).toBe("/img/asset/down?size=preview"));
    expect(screen.queryAllByTestId("face-box")).toHaveLength(0);
  });
});

describe("Inspector flag", () => {
  const plain: AssetFaces = { asset_id: "plain", photo_date: "2020-01-01T00:00:00", edited: false, edits_key: "", faces: [] };
  const ok = { status: 200, body: { asset_id: "plain", added: true } };
  const flagButton = () => screen.getByRole("button", { name: /Photo is sideways|Flagging/ });

  it("posts the asset id and says the photo is on the tab", async () => {
    frameSize = { width: 400, height: 300 };
    const served = serveFlag(plain, ok);
    show("plain");
    fireEvent.click(flagButton());
    expect((await screen.findByRole("status")).textContent).toBe("Flagged. It is on the Orientation tab.");
    expect(served.posts).toEqual([{ asset_id: "plain" }]);
  });

  it("says an already queued photo had its proposal cleared", async () => {
    frameSize = { width: 400, height: 300 };
    serveFlag(plain, { status: 200, body: { asset_id: "plain", added: false } });
    show("plain");
    fireEvent.click(flagButton());
    expect((await screen.findByRole("status")).textContent).toContain("proposed turn is cleared");
  });

  it("shows the reason when the route rejects the asset, and allows another try", async () => {
    frameSize = { width: 400, height: 300 };
    const served = serveFlag(plain, { status: 422, body: { detail: "A video is not a photo the read admits" } });
    show("plain");
    fireEvent.click(flagButton());
    expect((await screen.findByRole("alert")).textContent).toBe("A video is not a photo the read admits");
    expect(screen.queryByRole("status")).toBeNull();
    expect(flagButton().getAttribute("aria-disabled")).toBe("false");
    fireEvent.click(flagButton());
    await waitFor(() => expect(served.posts).toHaveLength(2));
  });

  it.each(PROXY_REPLIES)("says after %s that the flag is not known to be saved", async (_name, reply, reason) => {
    frameSize = { width: 400, height: 300 };
    serveFlag(plain, ok);
    proxied((url) => url === "/api/orientation/flags", reply);
    show("plain");
    fireEvent.click(flagButton());
    expect((await screen.findByRole("alert")).textContent).toBe(`Not known to be saved: ${reason}.`);
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("ignores a second click while the flag is in flight and keeps focus on the button", async () => {
    frameSize = { width: 400, height: 300 };
    const served = serveFlag(plain, ok, true);
    show("plain");
    flagButton().focus();
    fireEvent.click(flagButton());
    await waitFor(() => expect(screen.getByRole("button", { name: "Flagging..." }).getAttribute("aria-disabled")).toBe("true"));
    fireEvent.click(screen.getByRole("button", { name: "Flagging..." }));
    expect(served.posts).toHaveLength(1);
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Flagging..." }));
    served.release();
    await screen.findByRole("status");
  });

  it("keeps the result off the next photo, and drops a late answer for the previous one", async () => {
    frameSize = { width: 400, height: 300 };
    const served = serveFlag(plain, ok, true);
    const view = show("a");
    fireEvent.click(flagButton());
    await waitFor(() => expect(served.posts).toHaveLength(1));
    view.rerender(inspector("b"));
    expect(flagButton().textContent).toBe("Photo is sideways");
    fireEvent.click(flagButton());
    await waitFor(() => expect(served.posts).toHaveLength(2));
    served.release(1);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(flagButton().textContent).toBe("Flagging...");
    expect(screen.queryByRole("status")).toBeNull();
    served.release();
    await screen.findByRole("status");
    expect(flagButton().textContent).toBe("Photo is sideways");
  });
});

describe("Inspector hover text", () => {
  it("says the sideways flag only queues the photo in this tool, and what Open photo does", () => {
    serve(null);
    show("a1");
    expect(screen.getByRole("button", { name: "Photo is sideways" }).getAttribute("title")).toBe(
      "Add this photo to the Orientation tab's queue to be turned. Nothing is changed in Immich, so dry run does not apply.",
    );
    expect(screen.getByRole("button", { name: "Open photo (Enter)" }).getAttribute("title")).toBe("Open this photo in the photo viewer, zoomed to the face (Enter)");
  });
});

describe("Inspector face rows", () => {
  const rows = ["Other faces of this candidate", "Anchor faces nearest in date"];
  const of = (id: string): Candidate => ({ ...candidate("photo"), kind: "person", id, person_id: id });
  const shown = (id: string) => <Inspector candidate={of(id)} anchor={null} anchorId="anchor" externalUrl={null} maxDistance={0.5} />;
  const row = (name: string) => screen.getByRole("region", { name });
  const placeholders = (name: string) => row(name).querySelectorAll(".skeleton").length;

  function serveRows(down: () => boolean): void {
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) =>
        Promise.resolve(
          down() && url.startsWith("/api/people/")
            ? { headers: FROM_APP, ok: false, status: 404, text: () => Promise.resolve('{"detail":"Not found"}') }
            : { headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve({ person_id: "p", total: 0, faces: [], asset_id: "photo", edited: false }) },
        ),
      ),
    );
  }

  it("says when a row's faces could not be loaded, and clears it once a retry reads them", async () => {
    let down = true;
    serveRows(() => down);
    render(shown("one"));
    for (const name of rows) await waitFor(() => expect(row(name).textContent).toContain("Faces could not be loaded: Not found"));
    for (const name of rows) expect(placeholders(name)).toBe(0);
    down = false;
    act(() => clearJsonCache());
    for (const name of rows) await waitFor(() => expect(placeholders(name) === 0 && !row(name).textContent?.includes("could not be loaded")).toBe(true));
    expect(row(rows[0]!).textContent).toContain("No other faces.");
  });

  it("drops the failure when another candidate is shown", async () => {
    let down = true;
    serveRows(() => down);
    const { rerender } = render(shown("one"));
    for (const name of rows) await waitFor(() => expect(row(name).textContent).toContain("could not be loaded"));
    down = false;
    rerender(shown("two"));
    expect(row(rows[0]!).textContent).not.toContain("could not be loaded");
    expect(placeholders(rows[0]!)).toBe(6);
    await waitFor(() => expect(row(rows[0]!).textContent).toContain("No other faces."));
  });
});
