import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import GridNote, { NOTE_MS } from "./GridNote";

beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const wait = (ms: number) => act(() => vi.advanceTimersByTime(ms));
const box = () => screen.getByTestId("grid-note");
const close = () => screen.getByRole("button", { name: "Close the note" });

describe("GridNote", () => {
  it("goes by itself after a while, and by its Close button at once", () => {
    const onGone = vi.fn();
    const onClose = vi.fn();
    render(<GridNote note="Saved" said={{}} onGone={onGone} onClose={onClose} />);
    wait(NOTE_MS - 1);
    expect(onGone).not.toHaveBeenCalled();
    wait(1);
    expect(onGone).toHaveBeenCalledTimes(1);
    fireEvent.click(close());
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("stays while the pointer or the focus is on it, and as long again after", () => {
    const onGone = vi.fn();
    render(<GridNote note="Saved" said={{}} onGone={onGone} onClose={() => {}} />);
    fireEvent.pointerEnter(box());
    wait(NOTE_MS * 2);
    fireEvent.pointerLeave(box());
    act(() => close().focus());
    wait(NOTE_MS * 2);
    expect(onGone).not.toHaveBeenCalled();
    act(() => close().blur());
    wait(NOTE_MS);
    expect(onGone).toHaveBeenCalledTimes(1);
  });

  it("starts over for the same words said again", () => {
    const onGone = vi.fn();
    const view = render(<GridNote note="Saved" said={{}} onGone={onGone} onClose={() => {}} />);
    wait(NOTE_MS - 1);
    view.rerender(<GridNote note="Saved" said={{}} onGone={onGone} onClose={() => {}} />);
    wait(NOTE_MS - 1);
    expect(onGone).not.toHaveBeenCalled();
  });
});
