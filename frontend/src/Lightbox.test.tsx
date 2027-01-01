import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { cloneElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearJsonCache } from "./hooks";
import Lightbox from "./Lightbox";
import { FROM_APP, serveFlag, sizeImage, sizedObserver } from "./testStubs";
import type { AssetFace, AssetFaces, Box, Candidate } from "./types";

let stageSize = { width: 0, height: 0 };

function serve(asset: AssetFaces | null): void {
  vi.stubGlobal(
    "fetch",
    vi.fn(() =>
      Promise.resolve(
        asset === null
          ? { headers: FROM_APP, ok: false, status: 500, text: () => Promise.resolve('{"detail":"Down"}') }
          : { headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(structuredClone(asset)) },
      ),
    ),
  );
}

function candidate(assetId: string): Candidate {
  return {
    kind: "face",
    id: "before",
    person_id: null,
    name: null,
    is_hidden: false,
    face_count: 1,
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

const lightbox = (assetId: string) => (
  <Lightbox
    candidate={candidate(assetId)}
    position={1}
    total={1}
    zoomed={false}
    selected={false}
    dismissed={false}
    anchorId="anchor"
    onToggleZoom={vi.fn()}
    onToggleSelect={vi.fn()}
    onStep={vi.fn()}
    onClose={vi.fn()}
  />
);

const show = (assetId: string) => render(lightbox(assetId));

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

function boxes(): Record<string, [number, number, number, number]> {
  return Object.fromEntries(
    screen.getAllByTestId("face-box").map((node) => [
      node.dataset.faceId,
      [node.style.left, node.style.top, node.style.width, node.style.height].map((value) => parseFloat(value)),
    ]),
  );
}

beforeEach(() => vi.stubGlobal("ResizeObserver", sizedObserver(() => stageSize)));

afterEach(() => {
  cleanup();
  clearJsonCache();
  vi.unstubAllGlobals();
});

const before: Box = [40, 30, 120, 90];
const edits: [number, Box, number, number][] = [
  [90, [210, 40, 270, 120], 300, 400],
  [180, [280, 210, 360, 270], 400, 300],
  [270, [30, 280, 90, 360], 300, 400],
];

describe("Lightbox on a rotate-edited asset", () => {
  it.each(edits)("shows the edited preview of a %i degree edit with boxes from both spaces on the face", async (angle, after, width, height) => {
    stageSize = { width, height };
    serve({
      asset_id: `asset-${angle}`,
      photo_date: "2020-01-01T00:00:00",
      edited: true,
      edits_key: `k${angle}`,
      faces: [face("before", before, 400, 300, false, after, [width, height]), face("after", after, width, height, true)],
    });
    show(`asset-${angle}`);
    await waitFor(() => expect(screen.getAllByTestId("face-box")).toHaveLength(2));
    const photo = screen.getByTestId("lightbox-photo");
    expect(photo.getAttribute("src")).toBe(`/img/asset/asset-${angle}?size=preview&edited=true&e=k${angle}`);
    expect([parseFloat(photo.style.width), parseFloat(photo.style.height)]).toEqual([width, height]);
    const [x1, y1, x2, y2] = after;
    const expected = [x1, y1, x2 - x1, y2 - y1];
    expect(boxes()).toEqual({ before: expected, after: expected });
  });

  it("shows the unedited preview with the stored box on an asset with no edit", async () => {
    stageSize = { width: 400, height: 300 };
    serve({ asset_id: "plain", photo_date: "2020-01-01T00:00:00", edited: false, edits_key: "", faces: [face("before", before, 400, 300, false)] });
    show("plain");
    await waitFor(() => expect(screen.getAllByTestId("face-box")).toHaveLength(1));
    expect(screen.getByTestId("lightbox-photo").getAttribute("src")).toBe("/img/asset/plain?size=preview");
    expect(boxes()).toEqual({ before: [40, 30, 80, 60] });
  });

  it("falls back to the unedited preview when the asset's faces cannot be read", async () => {
    serve(null);
    show("down");
    await waitFor(() => expect(screen.getByTestId("lightbox-photo").getAttribute("src")).toBe("/img/asset/down?size=preview"));
    expect(screen.queryAllByTestId("face-box")).toHaveLength(0);
  });
});

describe("Lightbox flag", () => {
  const plain: AssetFaces = { asset_id: "plain", photo_date: "2020-01-01T00:00:00", edited: false, edits_key: "", faces: [] };
  const ok = { status: 200, body: { asset_id: "plain", added: true } };
  const flagButton = () => screen.getByRole("button", { name: /Photo is sideways|Flagging/ });

  it("posts the asset id and says the photo is on the tab", async () => {
    stageSize = { width: 400, height: 300 };
    const served = serveFlag(plain, ok);
    show("plain");
    fireEvent.click(flagButton());
    expect((await screen.findByRole("status")).textContent).toBe("Flagged. It is on the Orientation tab.");
    expect(served.posts).toEqual([{ asset_id: "plain" }]);
  });

  it("says an already queued photo had its proposal cleared", async () => {
    stageSize = { width: 400, height: 300 };
    serveFlag(plain, { status: 200, body: { asset_id: "plain", added: false } });
    show("plain");
    fireEvent.click(flagButton());
    expect((await screen.findByRole("status")).textContent).toContain("proposed turn is cleared");
  });

  it("shows the reason when the route rejects the asset, and allows another try", async () => {
    stageSize = { width: 400, height: 300 };
    const served = serveFlag(plain, { status: 422, body: { detail: "A video is not a photo the read admits" } });
    show("plain");
    fireEvent.click(flagButton());
    expect((await screen.findByRole("alert")).textContent).toBe("A video is not a photo the read admits");
    expect(screen.queryByRole("status")).toBeNull();
    expect(flagButton().getAttribute("aria-disabled")).toBe("false");
    fireEvent.click(flagButton());
    await waitFor(() => expect(served.posts).toHaveLength(2));
  });

  it("ignores a second click while the flag is in flight and keeps focus on the button", async () => {
    stageSize = { width: 400, height: 300 };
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
    stageSize = { width: 400, height: 300 };
    const served = serveFlag(plain, ok, true);
    const view = show("a");
    fireEvent.click(flagButton());
    await waitFor(() => expect(served.posts).toHaveLength(1));
    view.rerender(lightbox("b"));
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

describe("Lightbox zoom", () => {
  const asset: AssetFaces = { asset_id: "plain", photo_date: "2020-01-01T00:00:00", edited: false, edits_key: "", faces: [face("before", before, 400, 300, false)] };
  const stage = () => screen.getByTestId("lightbox-stage");
  const photo = () => screen.getByTestId("lightbox-photo");
  const full = () => screen.getByTestId("full-picture");
  const wheel = (deltaY: number, clientX = 200, clientY = 150) => fireEvent.wheel(stage(), { deltaY, clientX, clientY });
  const drag = (from: Element, dx: number) => {
    fireEvent.pointerDown(from, { button: 0, clientX: 200, clientY: 150, pointerId: 1 });
    fireEvent.pointerMove(from, { clientX: 200 + dx, clientY: 150, pointerId: 1 });
    fireEvent.pointerUp(from, { pointerId: 1 });
  };

  async function open(document: AssetFaces = asset, props: { zoomed?: boolean; total?: number } = {}) {
    stageSize = { width: 400, height: 300 };
    serve(document);
    const view = render(cloneElement(lightbox("plain"), props));
    await waitFor(() => expect(screen.getAllByTestId("face-box")).toHaveLength(1));
    return view;
  }

  it("zooms at the pointer and moves the face boxes with the photo", async () => {
    await open();
    wheel(-500, 100, 75);
    const scale = Math.exp(1);
    expect(stage().dataset.scale).toBe(scale.toFixed(2));
    const [x, y, drawn] = photo().style.transform.match(/-?[\d.]+/g)!.map(Number);
    expect(drawn).toBeCloseTo(scale, 3);
    expect(x).toBeCloseTo(100 - 100 * scale, 2);
    expect(y).toBeCloseTo(75 - 75 * scale, 2);
    const overlay = screen.getByTestId("face-box").parentElement!;
    expect(overlay.style.transform).toBe(photo().style.transform);
    expect(Number(overlay.style.getPropertyValue("--s"))).toBeCloseTo(scale, 3);
    expect(photo().className).not.toContain("transition");
  });

  it("takes a wheel turn made the moment the face boxes show", async () => {
    stageSize = { width: 400, height: 300 };
    serve(asset);
    let turned = false;
    const observer = new MutationObserver(() => {
      if (turned || screen.queryByTestId("face-box") === null) return;
      turned = true;
      stage().dispatchEvent(new WheelEvent("wheel", { deltaY: -500, clientX: 200, clientY: 150, bubbles: true, cancelable: true }));
    });
    observer.observe(document.body, { childList: true, subtree: true });
    show("plain");
    await waitFor(() => expect(turned).toBe(true));
    observer.disconnect();
    await waitFor(() => expect(stage().dataset.scale).toBe(Math.exp(1).toFixed(2)));
  });

  it("drags no further than the frame's edge, and not from a button over the photo", async () => {
    await open(asset, { total: 2 });
    wheel(-500);
    const centred = photo().style.transform;
    drag(screen.getByRole("button", { name: /^Next/ }), 50);
    expect(photo().style.transform).toBe(centred);
    drag(stage(), 10_000);
    expect(photo().style.transform).toMatch(/^translate\(0px, /);
  });

  it("leaves no empty margin after the window is resized", async () => {
    const callbacks: ResizeObserverCallback[] = [];
    const Sized = sizedObserver(() => stageSize);
    vi.stubGlobal(
      "ResizeObserver",
      class extends Sized {
        constructor(callback: ResizeObserverCallback) {
          super(callback);
          callbacks.push(callback);
        }
      },
    );
    await open();
    wheel(-500);
    drag(stage(), 10_000);
    expect(photo().style.transform).toMatch(/^translate\(0px, /);
    stageSize = { width: 800, height: 300 };
    act(() => callbacks.forEach((callback) => callback([{ contentRect: stageSize } as ResizeObserverEntry], {} as ResizeObserver)));
    expect(photo().style.left).toBe("200px");
    expect(photo().style.transform).toMatch(/^translate\(-200px, /);
    drag(stage(), -10);
    expect(parseFloat(photo().style.transform.slice("translate(".length))).toBeCloseTo(-210);
  });

  it("zooms a photo with no face to measure it by, once its preview has loaded", async () => {
    stageSize = { width: 400, height: 300 };
    serve({ ...asset, faces: [] });
    render(lightbox("plain"));
    await waitFor(() => expect(photo()).toBeTruthy());
    wheel(-500);
    expect(stage().dataset.scale).toBe("1.00");
    sizeImage(photo(), 500, 375);
    wheel(-500);
    expect(stage().dataset.scale).toBe(Math.exp(1).toFixed(2));
    expect(full().getAttribute("src")).toBe("/img/asset/plain?size=fullsize");
  });

  it("drops the wheel view on Z, for good", async () => {
    const view = await open();
    wheel(-500);
    view.rerender(cloneElement(lightbox("plain"), { zoomed: true }));
    expect(stage().dataset.scale).toBe("1.50");
    expect(photo().className).toContain("transition");
    view.rerender(lightbox("plain"));
    expect(stage().dataset.scale).toBe("1.00");
  });

  it("asks for the full picture once the zoom passes the preview", async () => {
    await open();
    sizeImage(photo(), 500, 375);
    expect(full().getAttribute("src")).toBeNull();
    wheel(-500);
    expect(full().getAttribute("src")).toBe("/img/asset/plain?size=fullsize");
    expect(full().style.transform).toBe(photo().style.transform);
  });

  it("asks for an edited asset's edited full picture", async () => {
    await open({ ...asset, edited: true, edits_key: "k1" }, { zoomed: true });
    sizeImage(photo(), 500, 375);
    expect(full().getAttribute("src")).toBe("/img/asset/plain?size=fullsize&edited=true&e=k1");
  });
});

describe("Lightbox hover text", () => {
  it("says a dismissed candidate cannot be selected, and keeps the button's text and state", () => {
    serve(null);
    render(cloneElement(lightbox("a1"), { dismissed: true }));
    const select = screen.getByRole("button", { name: /^Select/ }) as HTMLButtonElement;
    expect(select.getAttribute("title")).toBe("Dismissed, so it cannot be selected. Close the viewer and press X to clear its dismissal.");
    expect(select.textContent).toBe("Select (Space)");
    expect(select.disabled).toBe(false);
  });

  it("says what each button does, keeps the shortcut keys in view, and says why a step is unavailable", () => {
    serve(null);
    show("a1");
    const title = (name: string | RegExp) => screen.getByRole("button", { name }).getAttribute("title");
    expect(title("Photo is sideways")).toBe("Add this photo to the Orientation tab's queue to be turned. Nothing is changed in Immich, so dry run does not apply.");
    expect(title(/^Select/)).toBe("Add this candidate to the merge selection (Space)");
    expect(title(/^Zoom to face/)).toBe("Zoom in on the face of this candidate (Z)");
    expect(title(/^Close/)).toBe("Close the photo viewer and go back to the grid (Esc)");
    expect(title("Previous candidate (Left arrow)")).toBe("This is the first candidate");
    expect(title("Next candidate (Right arrow)")).toBe("This is the last candidate");
  });
});
