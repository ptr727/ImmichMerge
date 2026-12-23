import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { sizeImage } from "./testStubs";
import ZoomPicture from "./ZoomPicture";

const picture = (name: string, drawnWidth: number) => <ZoomPicture src={`/${name}-preview`} fullSrc={`/${name}-full`} drawnWidth={drawnWidth} alt="Photo" />;
const preview = () => screen.getByAltText("Photo");
const full = () => screen.getByTestId("full-picture");
const note = () => screen.queryByRole("status")?.textContent;

beforeEach(() => vi.stubGlobal("devicePixelRatio", 2));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function zoomed(): ReturnType<typeof render> {
  const view = render(picture("a", 900));
  sizeImage(preview(), 1440, 1080);
  return view;
}

describe("ZoomPicture", () => {
  it("asks for the full picture only past the preview's own pixels, and keeps it on zooming out", () => {
    const view = render(picture("a", 720));
    sizeImage(preview(), 1440, 1080);
    expect(full().getAttribute("src")).toBeNull();
    view.rerender(picture("a", 721));
    expect(full().getAttribute("src")).toBe("/a-full");
    expect(full().style.opacity).toBe("0");
    sizeImage(full(), 4000, 3000);
    expect(full().style.opacity).toBe("1");
    view.rerender(picture("a", 100));
    expect(full().getAttribute("src")).toBe("/a-full");
    expect(full().style.opacity).toBe("1");
    expect(note()).toBeUndefined();
  });

  it("drops the full picture with the photo, and waits for the next preview", () => {
    const view = zoomed();
    sizeImage(full(), 4000, 3000);
    view.rerender(picture("b", 900));
    expect(full().getAttribute("src")).toBeNull();
    expect(full().style.opacity).toBe("0");
    sizeImage(preview(), 1440, 1080);
    expect(full().getAttribute("src")).toBe("/b-full");
    expect(full().style.opacity).toBe("0");
  });

  it("shows no full picture of another shape", () => {
    zoomed();
    sizeImage(full(), 3000, 4000);
    expect(full().getAttribute("src")).toBeNull();
    expect(full().style.opacity).toBe("0");
    expect(note()).toBeUndefined();
  });

  it("takes a shape within 2 percent, and a picture no larger than the preview", () => {
    zoomed();
    sizeImage(full(), 1440, 1090);
    expect(full().style.opacity).toBe("1");
    expect(note()).toBeUndefined();
  });

  it("keeps the preview and says so where the full picture fails", () => {
    zoomed();
    fireEvent.error(full());
    expect(full().getAttribute("src")).toBeNull();
    expect(preview().getAttribute("src")).toBe("/a-preview");
    expect(note()).toBe("Full resolution could not be loaded, so this is the preview. The API key may lack asset.download.");
  });
});
