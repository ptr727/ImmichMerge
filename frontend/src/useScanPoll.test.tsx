import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SCAN_IDLE_POLL_MS, useScanPoll } from "./useScanPoll";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("useScanPoll", () => {
  it("takes each read's listener off the poll loop's signal once the read is answered", async () => {
    vi.useFakeTimers();
    const added = vi.spyOn(AbortSignal.prototype, "addEventListener");
    const removed = vi.spyOn(AbortSignal.prototype, "removeEventListener");
    const read = vi.fn(() => Promise.resolve("idle"));
    renderHook(() => useScanPoll({ read, isRunning: () => false, ended: () => false, onChanged: () => {} }));
    const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
    await pass(1);
    await pass(SCAN_IDLE_POLL_MS);
    await pass(SCAN_IDLE_POLL_MS);
    expect(read).toHaveBeenCalledTimes(3);
    expect(added).toHaveBeenCalledTimes(3);
    expect(removed.mock.calls.map((call) => call[1])).toEqual(added.mock.calls.map((call) => call[1]));
  });
});
