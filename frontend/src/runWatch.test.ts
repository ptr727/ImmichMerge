import { act, cleanup, render, renderHook } from "@testing-library/react";
import { createElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { noteEnded, readNow, RUN_ACTIVE_POLL_MS, RUN_IDLE_POLL_MS, useRunWatch, type RunWatch } from "./runWatch";
import { FROM_APP } from "./testStubs";
import type { ActiveRun } from "./types";

const running = (id = "7") => ({ run_id: id, kind: "merge", state: "running" }) as unknown as ActiveRun;

interface Read {
  signal: AbortSignal | undefined;
  answer: (code: number, body?: unknown) => Promise<void>;
}

let reads: Read[] = [];
let visibility: DocumentVisibilityState = "visible";

beforeEach(() => {
  vi.useFakeTimers();
  reads = [];
  visibility = "visible";
  vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visibility);
  vi.stubGlobal(
    "fetch",
    vi.fn(
      (_url: string, init?: RequestInit) =>
        new Promise((resolve) => {
          reads.push({
            signal: init?.signal ?? undefined,
            answer: (code, body = { detail: "No run" }) =>
              act(async () => resolve({ headers: FROM_APP, ok: code < 300, status: code, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) })),
          });
        }),
    ),
  );
});

afterEach(async () => {
  cleanup();
  await Promise.resolve();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const last = () => reads[reads.length - 1];
const wait = (ms: number) => act(async () => void vi.advanceTimersByTime(ms));
const show = (next: DocumentVisibilityState) =>
  act(async () => {
    visibility = next;
    document.dispatchEvent(new Event("visibilitychange"));
  });
const watch = () => renderHook(() => useRunWatch());

describe("the run watch", () => {
  it("sends one request for several subscribers, and gives them one answer", async () => {
    const first = watch();
    const second = watch();
    expect(reads).toHaveLength(1);
    await last().answer(200, running());
    expect(first.result.current.run?.run_id).toBe("7");
    expect(second.result.current).toBe(first.result.current);
    await wait(RUN_ACTIVE_POLL_MS);
    expect(reads).toHaveLength(2);
  });

  it("polls a free slot less often than a held one, and keeps its answer while nothing changes", async () => {
    const { result } = watch();
    await last().answer(404);
    const free = result.current;
    await wait(RUN_IDLE_POLL_MS - 1);
    expect(reads).toHaveLength(1);
    await wait(1);
    expect(reads).toHaveLength(2);
    await last().answer(404);
    expect(result.current).toBe(free);

    await wait(RUN_IDLE_POLL_MS);
    await last().answer(200, running());
    const held = result.current;
    await wait(RUN_ACTIVE_POLL_MS);
    expect(reads).toHaveLength(4);
    await last().answer(200, running());
    expect(result.current).toBe(held);
  });

  it("keeps its answer while a run only makes progress, and changes it for another run", async () => {
    const { result } = watch();
    await last().answer(200, { ...running(), merged: [] });
    const first = result.current;
    await wait(RUN_ACTIVE_POLL_MS);
    await last().answer(200, { ...running(), merged: ["a", "b"] });
    expect(result.current).toBe(first);
    await wait(RUN_ACTIVE_POLL_MS);
    await last().answer(200, running("8"));
    expect(result.current.run?.run_id).toBe("8");
  });

  it("tells a request that holds the slot from a free slot, and from the next request", async () => {
    const held = (id: string) => ({ run_id: null, held_id: id, kind: "detection", state: "running", work: "face detection request", started_at: "2026-01-01T00:00:00Z" });
    const { result } = watch();
    await last().answer(200, held("a"));
    const first = result.current;
    expect(first.run?.kind).toBe("detection");
    await wait(RUN_ACTIVE_POLL_MS);
    await last().answer(200, held("b"));
    expect(result.current).not.toBe(first);
    await wait(RUN_ACTIVE_POLL_MS);
    await last().answer(404);
    expect(result.current.run).toBeNull();
  });

  it("does not poll while the page is hidden, and reads at once when it shows again", async () => {
    watch();
    await last().answer(404);
    await show("hidden");
    await wait(RUN_IDLE_POLL_MS * 3);
    expect(reads).toHaveLength(1);
    await show("visible");
    expect(reads).toHaveLength(2);
  });

  it("starts no poll on a page that opens hidden", async () => {
    visibility = "hidden";
    watch();
    await wait(RUN_IDLE_POLL_MS * 3);
    expect(reads).toHaveLength(0);
    await show("visible");
    expect(reads).toHaveLength(1);
  });

  it("takes a 404 as a free slot and clears the error", async () => {
    const { result } = watch();
    await last().answer(500, { detail: "The journal is busy" });
    expect(result.current).toEqual({ run: null, error: "The journal is busy" });
    await wait(RUN_IDLE_POLL_MS);
    await last().answer(404);
    expect(result.current).toEqual({ run: null, error: null });
  });

  it("keeps the last known run through a failure, and reads again", async () => {
    const { result } = watch();
    await last().answer(200, running());
    await wait(RUN_ACTIVE_POLL_MS);
    await last().answer(500, { detail: "The journal is busy" });
    expect(result.current.run?.run_id).toBe("7");
    expect(result.current.error).toBe("The journal is busy");
    await wait(RUN_ACTIVE_POLL_MS);
    expect(reads).toHaveLength(3);
  });

  it("stops, aborts its read, and forgets everything when the last subscriber leaves", async () => {
    const first = watch();
    const second = watch();
    await last().answer(200, running());
    noteEnded("6");
    const sent = last();
    first.unmount();
    expect(sent.signal?.aborted).toBe(false);
    await act(async () => second.unmount());
    expect(sent.signal?.aborted).toBe(true);
    await sent.answer(200, running("6"));
    const count = reads.length;
    await wait(RUN_IDLE_POLL_MS * 3);
    expect(reads).toHaveLength(count);

    const again = watch();
    expect(again.result.current).toEqual({ run: null, error: null });
    await last().answer(200, running("6"));
    expect(again.result.current.run?.run_id).toBe("6");
  });

  it("keeps its answer and its read for a subscriber that takes over in the same commit", async () => {
    const seen: RunWatch[] = [];
    function Watcher() {
      seen.push(useRunWatch());
      return null;
    }
    const view = render(createElement(Watcher, { key: 0 }));
    await last().answer(200, running());
    const answer = seen[seen.length - 1];
    const takeOver = (key: number) => act(async () => view.rerender(createElement(Watcher, { key })));

    await takeOver(1);
    expect(seen[seen.length - 1]).toBe(answer);
    expect(reads).toHaveLength(2);
    await takeOver(2);
    expect(reads).toHaveLength(2);
    expect(last().signal?.aborted).toBe(false);

    await last().answer(200, running());
    await show("hidden");
    await show("visible");
    expect(reads).toHaveLength(3);
  });

  it("joins a read on its way, and takes the fresh answer it asks for", async () => {
    const { result } = watch();
    const joined = readNow();
    expect(reads).toHaveLength(1);
    await last().answer(404);
    await expect(joined).resolves.toBeNull();

    let fresh: Promise<ActiveRun | null> = Promise.resolve(null);
    await act(async () => void (fresh = readNow()));
    expect(reads).toHaveLength(2);
    await last().answer(200, running());
    await expect(fresh).resolves.toEqual(running());
    expect(result.current.run?.run_id).toBe("7");
  });

  it("drops a late answer for a face detection request this tab saw end, and names another tab's request at once", async () => {
    const held = (id: string) => ({ run_id: null, held_id: id, kind: "detection", state: "running", work: "face detection request" });
    const { result } = watch();
    await last().answer(200, held("mine"));
    await wait(RUN_ACTIVE_POLL_MS);
    act(() => noteEnded("mine"));
    expect(result.current.run).toBeNull();
    await last().answer(200, held("mine"));
    expect(result.current.run).toBeNull();
    await wait(0);
    await last().answer(200, held("theirs"));
    expect(result.current.run).toMatchObject({ held_id: "theirs" });
  });

  it("names another tab's face detection request from a read on its way when this tab's own ended", async () => {
    const theirs = { run_id: null, held_id: "theirs", kind: "detection", state: "running", work: "face detection request" };
    const { result } = watch();
    act(() => noteEnded("mine"));
    await last().answer(200, theirs);
    expect(result.current.run).toMatchObject({ held_id: "theirs" });
  });

  it("never names a run again that this tab saw end, whatever a late answer says", async () => {
    const { result } = watch();
    await last().answer(200, running());
    await wait(RUN_ACTIVE_POLL_MS);
    const late = last();
    await act(async () => noteEnded("7"));
    expect(result.current.run).toBeNull();
    await late.answer(200, running());
    expect(result.current.run).toBeNull();
    await wait(0);
    expect(reads).toHaveLength(3);
  });

  it("reads at once when told of an end between polls", async () => {
    watch();
    await last().answer(404);
    await act(async () => noteEnded("7"));
    expect(reads).toHaveLength(2);
  });

  it("does nothing about an end while nobody watches", async () => {
    noteEnded("7");
    expect(reads).toHaveLength(0);
    const { result } = watch();
    await last().answer(200, running());
    expect(result.current.run?.run_id).toBe("7");
  });
});
