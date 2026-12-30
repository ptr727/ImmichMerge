import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { acceptProposals, acceptedEntries, clearAccepted, pick, toggleAccept } from "./SuspectCard";
import { TurnsServer } from "./testStubs";
import type { Suspect, Turn } from "./types";
import { useAcceptedTurns, type AcceptedTurns } from "./useAcceptedTurns";

const suspect = (id: string, patch: Partial<Suspect> = {}): Suspect => ({
  asset_id: id,
  width: 400,
  height: 300,
  edits: [],
  edits_fingerprint: `fp-${id}`,
  face_count: 0,
  source: "clip",
  pair_asset_id: null,
  paired: false,
  proposed_turn: 90,
  proposal_current: true,
  opinions: [],
  confidence: 0.9,
  status: "pending",
  undo: null,
  dismiss_answer: null,
  created_at: "2026-01-01T00:00:00+00:00",
  updated_at: "2026-01-01T00:00:00+00:00",
  ...patch,
});

const [a, b, c] = ["a", "b", "c"].map((id) => suspect(id));
let queue: Suspect[];
let server: TurnsServer;
let dropped: string[];

const onDropped = (ids: readonly string[]) => void dropped.push(...ids);
const browser = () => renderHook(() => useAcceptedTurns(onDropped)).result;
type Browser = ReturnType<typeof browser>;

const accept = (at: Browser, item: Suspect, turn: Turn) =>
  act(() => {
    at.current.edit([item.asset_id], (review) => pick(review, item, turn));
    at.current.edit([item.asset_id], (review) => toggleAccept(review, item));
  });
const toggle = (at: Browser, item: Suspect) => act(() => at.current.edit([item.asset_id], (review) => toggleAccept(review, item)));
const settle = (at: Browser) => act(() => at.current.settled());
const read = (at: Browser) => act(() => at.current.read());
const shown = (turns: AcceptedTurns) => acceptedEntries(turns.review).map((entry) => [entry.suspect.asset_id, entry.turn, entry.bulk === true]);
const held = () => server.held.map(({ item, bulk }) => [item.asset_id, item.turn, bulk]);

function gate(): () => void {
  let open = () => {};
  server.gate = new Promise((resolve) => (open = resolve));
  return () => {
    server.gate = null;
    open();
  };
}

beforeEach(() => {
  queue = [a, b, c];
  server = new TurnsServer(() => queue);
  dropped = [];
  vi.stubGlobal("fetch", vi.fn((url: string, init?: RequestInit) => server.answer(url, init)));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("useAcceptedTurns", () => {
  it("shows an accept before the server answers, and sends each change in the order it was made", async () => {
    const at = browser();
    const open = gate();
    accept(at, b, 180);
    accept(at, a, 90);
    toggle(at, b);
    accept(at, b, 270);
    expect(shown(at.current)).toEqual([
      ["a", 90, false],
      ["b", 270, false],
    ]);
    await act(async () => Promise.resolve());
    expect(server.writes).toHaveLength(1);
    open();
    await settle(at);
    expect(server.writes.map(({ url, body }) => [url.split("/").pop(), (body as { turn?: Turn }).turn])).toEqual([
      ["turns", 180],
      ["turns", 90],
      ["remove", undefined],
      ["turns", 270],
    ]);
    expect(held()).toEqual(shown(at.current));
  });

  it("gives a second browser the stored turns in order, and takes away the one it removes on the next read", async () => {
    const first = browser();
    accept(first, b, 180);
    accept(first, a, 90);
    await settle(first);
    const second = browser();
    await read(second);
    expect(shown(second.current)).toEqual(shown(first.current));
    toggle(second, b);
    await settle(second);
    expect(shown(first.current)).toHaveLength(2);
    await read(first);
    expect(shown(first.current)).toEqual([["a", 90, false]]);
    expect(dropped).toEqual(["b"]);
    expect(held()).toEqual([["a", 90, false]]);
  });

  it("keeps a pick that is not accepted through a read, and never sends it", async () => {
    const at = browser();
    act(() => at.current.edit(["a"], (review) => pick(review, a, 180)));
    await read(at);
    expect(at.current.review.get("a")).toMatchObject({ turn: 180, accepted: false });
    expect(server.writes).toEqual([]);
  });

  it("takes a refused accept back and says why, until the card's next write is stored", async () => {
    const at = browser();
    server.refuse = "it changed";
    accept(at, a, 90);
    expect(shown(at.current)).toHaveLength(1);
    await settle(at);
    await waitFor(() => expect(at.current.failed.get("a")).toBe("it changed"));
    expect(at.current.review.get("a")).toMatchObject({ turn: 90, accepted: false });
    server.refuse = null;
    toggle(at, a);
    await settle(at);
    await waitFor(() => expect(at.current.failed.size).toBe(0));
    expect(held()).toEqual([["a", 90, false]]);
  });

  it("shows a turn accepted again where its removal was refused", async () => {
    const at = browser();
    accept(at, a, 90);
    await settle(at);
    server.refuse = "away";
    server.failReads = "away";
    act(() => at.current.edit(["a"], clearAccepted));
    expect(shown(at.current)).toEqual([]);
    await settle(at);
    await waitFor(() => expect(shown(at.current)).toEqual([["a", 90, false]]));
    await waitFor(() => expect(at.current.readError).toBe("away"));
  });

  it("lets a later write for the card decide what a failed one leaves", async () => {
    const stub = globalThis.fetch;
    vi.stubGlobal("fetch", vi.fn((url: string, init?: RequestInit) => stub(url, init)).mockRejectedValueOnce(new Error("away")));
    const at = browser();
    accept(at, a, 90);
    act(() => at.current.edit(["a"], (review) => pick(review, a, 180)));
    toggle(at, a);
    await settle(at);
    expect(shown(at.current)).toEqual([["a", 180, false]]);
    expect(held()).toEqual([["a", 180, false]]);
    expect(at.current.failed.size).toBe(0);
  });

  // The server stores the write and its answer is lost.
  const loseAnswers = () => {
    const real = globalThis.fetch;
    vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
      const answer = await real(url, init);
      if (init?.method === "POST") throw new Error("lost");
      return answer;
    });
    return () => vi.stubGlobal("fetch", real);
  };

  it("takes back a failure once a read shows that the write was stored, an accept or a removal", async () => {
    const at = browser();
    const restore = loseAnswers();
    accept(at, a, 90);
    await settle(at);
    await waitFor(() => expect(at.current.failed.size).toBe(0));
    expect(shown(at.current)).toEqual([["a", 90, false]]);
    act(() => at.current.edit(["a"], clearAccepted));
    await settle(at);
    await waitFor(() => expect(at.current.readError).toBeNull());
    await waitFor(() => expect(at.current.failed.size).toBe(0));
    expect(held()).toEqual([]);
    restore();
  });

  it("keeps a failure where a read that started before the write lands late, or shows another turn", async () => {
    server.held = [{ item: { asset_id: "a", turn: 90, edits_fingerprint: a.edits_fingerprint }, bulk: false }];
    const early = await server.answer("/api/orientation/turns");
    server.held = [];
    const at = browser();
    let open = () => {};
    const gated = new Promise<void>((resolve) => (open = resolve));
    const real = globalThis.fetch;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => (init?.method === "POST" ? real(url, init) : gated.then(() => early)));
    const reading = at.current.read();
    vi.stubGlobal("fetch", real);
    server.refuse = "away";
    server.failReads = "away";
    accept(at, a, 90);
    await settle(at);
    await waitFor(() => expect(at.current.failed.get("a")).toBe("away"));
    await act(async () => {
      open();
      await reading;
    });
    expect(at.current.failed.get("a")).toBe("away");
    server.failReads = null;
    server.held = [{ item: { asset_id: "a", turn: 180, edits_fingerprint: a.edits_fingerprint }, bulk: false }];
    await read(at);
    expect(at.current.failed.get("a")).toBe("away");
    server.held = [{ item: { asset_id: "a", turn: 90, edits_fingerprint: a.edits_fingerprint }, bulk: false }];
    await read(at);
    expect(at.current.failed.size).toBe(0);
  });

  it("keeps an earlier failure while the card is saved again, and drops it once that is stored", async () => {
    const at = browser();
    server.refuse = "away";
    accept(at, a, 90);
    await settle(at);
    await waitFor(() => expect(at.current.failed.size).toBe(1));
    server.refuse = null;
    const open = gate();
    toggle(at, a);
    expect(at.current.failed.size).toBe(1);
    expect(at.current.retrying.size).toBe(1);
    open();
    await settle(at);
    await waitFor(() => expect(at.current.failed.size).toBe(0));
    expect(at.current.retrying.size).toBe(0);
  });

  it("ignores what a read started before a change says about that card", async () => {
    server.held = [a, b].map((item) => ({ item: { asset_id: item.asset_id, turn: 90, edits_fingerprint: item.edits_fingerprint }, bulk: false }));
    const at = browser();
    await read(at);
    let open = () => {};
    const held = new Promise<void>((resolve) => (open = resolve));
    const stale = await server.answer("/api/orientation/turns");
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => (init === undefined || init.method === undefined ? held.then(() => stale) : server.answer(url, init)));
    const reading = at.current.read();
    accept(at, c, 270);
    toggle(at, a);
    await settle(at);
    act(() => at.current.forget(["b"]));
    await act(async () => {
      open();
      await reading;
    });
    expect(shown(at.current)).toEqual([["c", 270, false]]);
  });

  it("narrows only its own turns when a bulk accept runs again after a reload", async () => {
    const first = browser();
    accept(first, a, 270);
    await act(() => first.current.storeBulk(acceptProposals(first.current.current(), [a, b, c])).then(() => undefined));
    expect(shown(first.current)).toEqual([
      ["a", 270, false],
      ["b", 90, true],
      ["c", 90, true],
    ]);
    act(() => first.current.edit(["b"], (review) => pick(review, b, 90)));
    await settle(first);
    const second = browser();
    await read(second);
    const again = await act(() => second.current.storeBulk(acceptProposals(second.current.current(), [])));
    expect(again.accepted).toBe(0);
    expect(shown(second.current).map(([id]) => id).sort()).toEqual(["a", "b"]);
    expect(held()).toEqual(shown(second.current));
  });

  it("counts what the server passed over in a bulk accept, and changes nothing where it fails", async () => {
    const other = browser();
    accept(other, a, 180);
    await settle(other);
    const at = browser();
    const taken = await act(() => at.current.storeBulk(acceptProposals(at.current.current(), [a, b])));
    expect(taken).toMatchObject({ accepted: 1, skipped: { picked: 1, changed: 0 } });
    server.refuse = "away";
    await act(() => expect(at.current.storeBulk(acceptProposals(at.current.current(), []))).rejects.toThrow("away"));
    expect(shown(at.current)).toEqual([
      ["a", 180, false],
      ["b", 90, true],
    ]);
  });

  it("asks before the page is left only while a write is unanswered", async () => {
    const at = browser();
    const leave = () => !window.dispatchEvent(new Event("beforeunload", { cancelable: true }));
    expect(leave()).toBe(false);
    const open = gate();
    accept(at, a, 90);
    expect(leave()).toBe(true);
    open();
    await settle(at);
    expect(leave()).toBe(false);
  });

  it("keeps what a read dropped until the card is accepted again or the message is closed, and nothing the user removed", async () => {
    const at = browser();
    accept(at, a, 90);
    accept(at, b, 180);
    await settle(at);
    toggle(at, b);
    await settle(at);
    expect(at.current.dropped.size).toBe(0);

    act(() => at.current.match([suspect("a", { edits_fingerprint: "changed" })]));
    expect([...at.current.dropped.keys()]).toEqual(["a"]);
    expect(at.current.dropped.get("a")).toMatchObject({ turn: 90, fingerprint: "fp-a" });
    act(() => at.current.closeDropped(["a"]));
    expect(at.current.dropped.size).toBe(0);

    accept(at, c, 90);
    await settle(at);
    act(() => at.current.match([suspect("c", { status: "fixed" })]));
    expect([...at.current.dropped.keys()]).toEqual(["c"]);
    accept(at, c, 270);
    expect(at.current.dropped.size).toBe(0);
  });
});
