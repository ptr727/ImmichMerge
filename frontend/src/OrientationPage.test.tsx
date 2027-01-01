import { SCAN_POLL_MS } from "./useScanPoll";
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DEFAULT_SUSPECT_QUERY, type ReviewEntry } from "./SuspectCard";
import OrientationPage, { useOrientationSession, useSuspects } from "./OrientationPage";
import { suspectAt } from "./walk";
import { FROM_APP, PROXY_REPLIES, ROTATION_IDLE, TurnsServer, proxied, sizeImage, sizedObserver } from "./testStubs";
import type { ActiveRun, OrientationRun, Suspect, SuspectSource, SuspectStatus } from "./types";

function suspect(n: number, patch: Partial<Suspect> = {}): Suspect {
  return {
    asset_id: `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`,
    width: 400,
    height: 300,
    edits: [],
    edits_fingerprint: `fp-${n}`,
    face_count: 1,
    source: "import",
    pair_asset_id: null,
    paired: false,
    proposed_turn: 90,
    opinions: [],
    confidence: 0.9 - n / 100,
    status: "pending",
    undo: null,
    dismiss_answer: null,
    created_at: "2026-01-01T00:00:00+00:00",
    updated_at: "2026-01-01T00:00:00+00:00",
    ...patch,
  };
}

// A dismiss body for the photos as their cards showed them.
const carded = (...ns: number[]) => ({ items: ns.map((n) => ({ asset_id: suspect(n).asset_id, edits_fingerprint: suspect(n).edits_fingerprint })) });

interface Server {
  queue: Suspect[];
  gets: URL[];
  posts: { url: string; body: unknown }[];
  // A listing read answers 502 with this detail while it is set.
  failReads: string | null;
  // A listing read waits for this before it answers, while it is set.
  gate: Promise<void> | null;
  // A dismiss or restore waits for this before it answers, while it is set.
  postGate: Promise<void> | null;
  // A dismiss or restore changes nothing and reports each suspect's current status, while it is set.
  refuse: boolean;
  // What `GET /api/merge/current` and the run's own read answer, and 404 while it is null.
  run: ActiveRun | null;
  // What a run that is over answers to a read of it.
  ended: OrientationRun | null;
  rotation: object;
  schedule: Record<string, unknown>;
  turns: TurnsServer;
}

const IDLE_SCHEDULE = { interval_hours: 6, next_run_at: null, running: false, last: null };

// The server's own words where a correction finds that its photo moved on.
const MOVED_ON = "The photo's answer was not changed, since the photo moved on.";

function serve(queue: Suspect[]): Server {
  const server: Server = { queue, gets: [], posts: [], failReads: null, gate: null, postGate: null, refuse: false, run: null, ended: null, rotation: ROTATION_IDLE, schedule: IDLE_SCHEDULE, turns: new TurnsServer(() => server.queue) };
  const answer = (body: unknown) => Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      const parsed = new URL(url, "http://app.example.invalid");
      const stored = server.turns.answer(url, init);
      if (stored !== null) return stored;
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { asset_ids: string[]; answer?: "upright" | "unclear" };
        server.posts.push({ url: parsed.pathname, body });
        if (parsed.pathname === "/api/orientation/correct") {
          const correct = () => {
            const sent = body as unknown as { asset_id: string; answer: "upright" | "unclear" | 90 | 180 | 270; edits_fingerprint: string };
            const { asset_id, answer: next, edits_fingerprint } = sent;
            if (server.queue.some((item) => item.asset_id === asset_id && item.edits_fingerprint !== edits_fingerprint)) {
              return Promise.resolve({ headers: FROM_APP, ok: false, status: 409, json: () => Promise.resolve({ detail: MOVED_ON }), text: () => Promise.resolve(JSON.stringify({ detail: MOVED_ON })) });
            }
            const status: SuspectStatus = typeof next === "number" ? "pending" : "dismissed";
            server.queue = server.queue.map((item) => (item.asset_id === asset_id ? { ...item, status, dismiss_answer: typeof next === "number" ? null : next } : item));
            if (typeof next === "number") server.turns.held.push({ asset_id, turn: next, edits_fingerprint });
            return answer({ asset_id, answer: next });
          };
          return server.postGate === null ? correct() : server.postGate.then(correct);
        }
        if (parsed.pathname.endsWith("/stop")) return answer(server.run);
        if (parsed.pathname === "/api/orientation/unpair") {
          const changed = body.asset_ids.filter((id) => server.queue.some((item) => item.asset_id === id && item.pair_asset_id !== null));
          server.queue = server.queue.map((item) => (changed.includes(item.asset_id) ? { ...item, pair_asset_id: null, status: "pending" } : item));
          return answer({ changed, skipped: body.asset_ids.filter((id) => !changed.includes(id)) });
        }
        const answerPost = () => {
          const target: SuspectStatus = parsed.pathname.endsWith("/dismiss") ? "dismissed" : "pending";
          // A dismissal names the edits each card showed, and one of other edits is skipped.
          const items = (body as unknown as { items?: { asset_id: string; edits_fingerprint: string }[] }).items;
          const ids = items?.map((item) => item.asset_id) ?? body.asset_ids;
          const statusOf = (id: string) => ({ asset_id: id, status: server.queue.find((item) => item.asset_id === id)?.status ?? null });
          if (server.refuse) return answer({ changed: [], skipped: ids.map(statusOf) });
          const moved = (id: string) => items?.some((sent) => sent.asset_id === id && server.queue.some((item) => item.asset_id === id && item.edits_fingerprint !== sent.edits_fingerprint));
          const changed = ids.filter((id) => server.queue.some((item) => item.asset_id === id) && !moved(id));
          server.queue = server.queue.map((item) => (changed.includes(item.asset_id) ? { ...item, status: target, dismiss_answer: target === "dismissed" ? (body.answer ?? "upright") : null } : item));
          return answer({ changed, skipped: ids.filter((id) => !changed.includes(id)).map(statusOf) });
        };
        return server.postGate === null ? answerPost() : server.postGate.then(answerPost);
      }
      if (server.ended !== null && parsed.pathname === `/api/merge/${server.ended.run_id}`) return answer(server.ended);
      if (parsed.pathname.startsWith("/api/merge/")) {
        return server.run === null ? Promise.resolve({ headers: FROM_APP, ok: false, status: 404, text: () => Promise.resolve('{"detail":"No run is active"}') }) : answer(server.run);
      }
      if (parsed.pathname === "/api/orientation/fixed") return answer({ total: 0, assets: [] });
      if (parsed.pathname === "/api/orientation/rotation") return answer(server.rotation);
      if (parsed.pathname === "/api/orientation/schedule") return answer(server.schedule);
      server.gets.push(parsed);
      if (server.gate !== null) {
        const held = server.gate;
        return held.then(() => answerRead(parsed));
      }
      return answerRead(parsed);
    }),
  );
  const answerRead = (parsed: URL) => {
    if (server.failReads !== null) return Promise.resolve({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve(JSON.stringify({ detail: server.failReads })) });
    const status = parsed.searchParams.get("status");
    const source = parsed.searchParams.get("source");
    const chosen = server.queue.filter((item) => (status === null || item.status === status) && (source === null || item.source === source));
    const offset = Number(parsed.searchParams.get("offset"));
    const limit = Number(parsed.searchParams.get("limit"));
    const count = <K extends string>(names: K[], of: (item: Suspect) => K) =>
      Object.fromEntries(names.map((name) => [name, server.queue.filter((item) => of(item) === name).length]));
    return answer({
      total: chosen.length,
      counts: {
        source: count<SuspectSource>(["duplicates", "clip", "rotation", "import", "search", "flag"], (item) => item.source),
        status: count<SuspectStatus>(["pending", "dismissed", "fixed", "partner fixed"], (item) => item.status),
      },
      suspects: chosen.slice(offset, offset + limit),
    });
  };
  return server;
}

function Harness({ onApply = () => {}, onUndo = () => {}, shown = true, confirming = false, lostStarts = 0 }: { onApply?: (accepted: ReviewEntry[]) => void; onUndo?: (suspect: Suspect) => void; shown?: boolean; confirming?: boolean; lostStarts?: number }) {
  const session = useOrientationSession();
  return shown ? <OrientationPage session={session} externalUrl="http://immich.example.invalid" status={null} onApply={onApply} onUndo={onUndo} confirming={confirming} lostStarts={lostStarts} /> : <p>elsewhere</p>;
}

function Toggle() {
  const [shown, setShown] = useState(true);
  return (
    <>
      <button type="button" onClick={() => setShown((previous) => !previous)}>
        toggle
      </button>
      <Harness shown={shown} />
    </>
  );
}

const card = (n: number) => document.querySelector<HTMLElement>(`[data-asset-id="${suspect(n).asset_id}"]`)!;
const press = (n: number, key: string) => fireEvent.keyDown(card(n), { key });

// The source and the faces are chosen in the Filters menu.
function openFilters(): HTMLElement {
  fireEvent.click(screen.getByRole("button", { name: /^Filters/ }));
  return screen.getByRole("dialog", { name: "Filters" });
}
const closeFilters = () => fireEvent.click(within(screen.getByRole("dialog", { name: "Filters" })).getByRole("button", { name: "Close" }));
function filterBy(name: string | RegExp) {
  fireEvent.click(within(openFilters()).getByRole("radio", { name }));
  closeFilters();
}
function openPanel() {
  const button = screen.getByRole("button", { name: "Find photos" });
  if (button.getAttribute("aria-expanded") === "false") fireEvent.click(button);
}
const failureText = () => screen.getByTestId("answer-failure").querySelector("span")!.textContent;

beforeEach(() => {
  vi.stubGlobal(
    "ResizeObserver",
    sizedObserver(() => ({ width: 600, height: 900 })),
  );
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(900);
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(600);
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(900);
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(600);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  window.localStorage.clear();
});

describe("useSuspects", () => {
  it("swaps every loaded page at once when it reads them again, so no card shows from two reads", async () => {
    const server = serve(Array.from({ length: 150 }, (_, n) => suspect(n + 1)));
    const { result, rerender } = renderHook(({ version }) => useSuspects(DEFAULT_SUSPECT_QUERY, version), { initialProps: { version: 0 } });
    await waitFor(() => expect(result.current.total).toBe(150));
    act(() => result.current.ensure(0, 149));
    await waitFor(() => expect(result.current.pages.size).toBe(2));
    expect(result.current.readVersion).toBe(0);

    server.queue = server.queue.slice(1);
    let open = () => {};
    const gate = new Promise<void>((resolve) => {
      open = resolve;
    });
    let first = true;
    server.gate = gate;
    const realFetch = globalThis.fetch;
    // Page 0 answers at once, page 1 waits, which is the order that once showed one suspect at two places.
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        const offset = new URL(url, "http://app.example.invalid").searchParams.get("offset");
        if (offset === "0" && first) {
          first = false;
          server.gate = null;
          const answered = realFetch(url, init);
          server.gate = gate;
          return answered;
        }
        return realFetch(url, init);
      }),
    );
    rerender({ version: 1 });
    await act(async () => {
      await Promise.resolve();
    });
    expect(suspectAt(result.current.pages, 99)?.asset_id).toBe(suspect(100).asset_id);
    expect(suspectAt(result.current.pages, 100)?.asset_id).toBe(suspect(101).asset_id);
    expect(result.current.readVersion).toBe(0);
    await act(async () => {
      open();
      await Promise.resolve();
    });
    await waitFor(() => expect(result.current.readVersion).toBe(1));
    expect(result.current.total).toBe(149);
    expect(suspectAt(result.current.pages, 99)?.asset_id).toBe(suspect(101).asset_id);
    expect(suspectAt(result.current.pages, 100)?.asset_id).toBe(suspect(102).asset_id);
  });
});

describe("useSuspects reading again", () => {
  it("reads again only the pages near the ones the grid last asked for", async () => {
    const server = serve(Array.from({ length: 350 }, (_, n) => suspect(n + 1)));
    const { result, rerender } = renderHook(({ version }) => useSuspects(DEFAULT_SUSPECT_QUERY, version), { initialProps: { version: 0 } });
    await waitFor(() => expect(result.current.total).toBe(350));
    act(() => result.current.ensure(0, 349));
    await waitFor(() => expect(result.current.pages.size).toBe(4));
    act(() => result.current.ensure(0, 10));
    server.gets = [];
    rerender({ version: 1 });
    await waitFor(() => expect(result.current.readVersion).toBe(1));
    expect(server.gets.map((url) => url.searchParams.get("offset")).sort()).toEqual(["0", "100"]);
    expect([...result.current.pages.keys()].sort()).toEqual([0, 1]);
  });

  it("counts no page added after a failed read as a good read, and keeps the failure", async () => {
    serve(Array.from({ length: 250 }, (_, n) => suspect(n + 1)));
    const { result, rerender } = renderHook(({ version }) => useSuspects(DEFAULT_SUSPECT_QUERY, version), { initialProps: { version: 0 } });
    await waitFor(() => expect(result.current.total).toBe(250));
    const real = globalThis.fetch;
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve('{"detail":"Away"}') })));
    rerender({ version: 1 });
    await waitFor(() => expect(result.current.error).toBe("Away"));
    vi.stubGlobal("fetch", real);
    act(() => result.current.ensure(200, 200));
    await waitFor(() => expect(result.current.pages.has(2)).toBe(true));
    expect([result.current.readVersion, result.current.goodVersion, result.current.error]).toEqual([1, 0, "Away"]);
    rerender({ version: 2 });
    await waitFor(() => expect(result.current.goodVersion).toBe(2));
    expect(result.current.error).toBeNull();
  });

  it("drops a far page on a read again even when no page near the view but the first is loaded", async () => {
    const server = serve(Array.from({ length: 350 }, (_, n) => suspect(n + 1)));
    const { result, rerender } = renderHook(({ version }) => useSuspects(DEFAULT_SUSPECT_QUERY, version), { initialProps: { version: 0 } });
    await waitFor(() => expect(result.current.total).toBe(350));
    act(() => result.current.ensure(300, 349));
    await waitFor(() => expect(result.current.pages.has(3)).toBe(true));
    act(() => result.current.ensure(0, 10));
    server.queue = server.queue.slice(1);
    rerender({ version: 1 });
    await waitFor(() => expect(result.current.readVersion).toBe(1));
    expect([...result.current.pages.keys()]).toEqual([0]);
    expect(result.current.total).toBe(349);
  });
});

describe("useOrientationSession", () => {
  it("keeps the place in the grid when a filter is set to the value it already has", () => {
    const { result } = renderHook(() => useOrientationSession());
    act(() => result.current.setFocusIndex(3));
    result.current.scroll.current = 200;
    act(() => result.current.setQuery({ status: "pending" }));
    expect(result.current.focusIndex).toBe(3);
    expect(result.current.scroll.current).toBe(200);
    act(() => result.current.setQuery({ status: null }));
    expect(result.current.query.status).toBeNull();
    expect(result.current.focusIndex).toBe(0);
    expect(result.current.scroll.current).toBe(0);
  });
});

describe("OrientationPage", () => {
  it("shows the import source filter while imported proposals remain", async () => {
    serve([suspect(1), suspect(2, { source: "search", proposed_turn: null, confidence: null })]);
    render(<Harness />);
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("2 suspects"));
    openFilters();
    expect(screen.getByRole("radio", { name: "Imported 1" })).toBeTruthy();
  });

  it("hides the import source filter once no imported proposals remain", async () => {
    serve([suspect(1, { source: "search", proposed_turn: null, confidence: null })]);
    render(<Harness />);
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("1 suspect"));
    openFilters();
    expect(screen.getByRole("radio", { name: "Search 1" })).toBeTruthy();
    expect(screen.queryByRole("radio", { name: /^Imported/ })).toBeNull();
  });

  it("shows the automatic scans area beside the manual source actions", async () => {
    serve([suspect(1)]);
    render(<Harness />);
    await waitFor(() => expect(screen.getByTestId("schedule-interval").textContent).toBe("every 6 hours"));
    openPanel();
    expect(screen.getByRole("button", { name: "Scan now" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Scan duplicates" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Smart search" })).toBeTruthy();
  });

  it("skips a running scan refresh within 30 seconds of a refresh, and never skips an end refresh", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const server = serve([suspect(1)]);
      server.rotation = { ...ROTATION_IDLE, run: "run-1", state: "running", phase: "library" };
      // The 30 seconds are counted on a clock only the test moves, since a loaded machine adds real time to the fake one.
      let now = Date.now();
      vi.spyOn(Date, "now").mockImplementation(() => now);
      const pass = async (ms: number) => {
        now += ms;
        await act(() => vi.advanceTimersByTimeAsync(ms));
      };
      render(<Harness />);
      await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("running, the library"));
      const reads = () => server.gets.filter((url) => url.searchParams.get("offset") === "0").length;
      await waitFor(() => expect(reads()).toBe(1));
      await pass(10_000);
      expect(reads()).toBe(1);
      fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
      await waitFor(() => expect(reads()).toBe(2));
      await pass(25_000);
      expect(reads()).toBe(2);
      await pass(6000);
      await waitFor(() => expect(reads()).toBe(3));
      server.rotation = { ...ROTATION_IDLE, run: "run-1", state: "finished" };
      await pass(2100);
      await waitFor(() => expect(reads()).toBe(4));
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows the pending suspects with their counts and the proposed turn marked", async () => {
    const server = serve([suspect(1), suspect(2, { source: "search", proposed_turn: null, confidence: null }), suspect(3, { status: "dismissed" })]);
    render(<Harness />);
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("2 suspects"));
    expect(server.gets[0].searchParams.get("status")).toBe("pending");
    openFilters();
    expect(screen.getByRole("radio", { name: "Imported 2" })).toBeTruthy();
    closeFilters();
    expect(screen.getByRole("radio", { name: "Dismissed 1" })).toBeTruthy();
    await waitFor(() => expect(card(1)).toBeTruthy());
    expect(within(card(1)).getAllByTestId("proposed-mark")).toHaveLength(1);
    expect(
      within(card(1))
        .getByRole("button", { name: "Turn 90° clockwise (key 2)" })
        .contains(within(card(1)).getByTestId("proposed-mark")),
    ).toBe(true);
    expect(within(card(2)).queryByTestId("proposed-mark")).toBeNull();
    expect(within(card(1)).getByRole("link", { name: "Open in Immich" }).getAttribute("href")).toBe(`http://immich.example.invalid/photos/${suspect(1).asset_id}`);
  });

  it("marks the turn the rotation model gives beside the proposed one on its own tile", async () => {
    serve([suspect(1, { source: "duplicates", opinions: [{ detector: "rotation", turn: 180, confidence: 0.6 }] })]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    const mark = within(card(1)).getByTestId("other-mark");
    expect(mark.textContent).toBe("Model says");
    expect(within(card(1)).getByRole("button", { name: "Turn 180° clockwise (key 3)" }).contains(mark)).toBe(true);
    expect(within(card(1)).getAllByTestId("proposed-mark")).toHaveLength(1);
  });

  it("picks a turn with 2 to 4, picks the current picture with 1, and accepts and un-accepts with Enter", async () => {
    const server = serve([suspect(1)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    const accept = () => within(card(1)).getByRole("button", { name: /^(Accept|Keep as is|Turn \d+°( queued)?)$/ }) as HTMLButtonElement;
    expect(accept().textContent).toBe("Accept");
    expect(accept().disabled).toBe(true);
    expect(within(card(1)).getByTestId("accept-status").textContent).toBe("Pick the upright option");
    press(1, "Enter");
    expect(screen.getByTestId("orientation-note").textContent).toBe("Photo 000001: Pick the upright option first, with 1, 2, 3, or 4.");
    expect(card(1).dataset.accepted).toBe("false");
    expect(server.posts).toEqual([]);

    press(1, "2");
    expect(accept().disabled).toBe(false);
    expect(accept().textContent).toBe("Turn 90°");
    expect(accept().title).not.toBe("");
    expect(within(card(1)).getByTestId("accept-status").textContent).toBe("Turn 90° clockwise: Enter accepts it");
    press(1, "1");
    expect(card(1).dataset.shownTurn).toBe("0");
    expect(card(1).dataset.accepted).toBe("false");
    expect(accept().textContent).toBe("Keep as is");
    expect(within(card(1)).getByTestId("accept-status").textContent).toBe("Keep as is: dismisses this suspect");
    expect(server.posts).toEqual([]);

    press(1, "3");
    expect(card(1).dataset.shownTurn).toBe("180");
    press(1, "Enter");
    expect(card(1).dataset.accepted).toBe("true");
    expect(accept().textContent).toBe("Turn 180° queued");
    expect(within(card(1)).getByTestId("accept-status").textContent).toBe("Turn 180° clockwise: queued for apply (1 queued)");
    expect(screen.getByTestId("accepted-count").textContent).toBe("1 turn accepted");
    press(1, "Enter");
    expect(card(1).dataset.accepted).toBe("false");
    press(1, "3");
    press(1, "Enter");
    expect(card(1).dataset.accepted).toBe("true");
    press(1, "4");
    expect(card(1).dataset.shownTurn).toBe("270");
    expect(card(1).dataset.accepted).toBe("false");
    // Picking the current picture drops the queued turn.
    press(1, "Enter");
    press(1, "1");
    expect(card(1).dataset.shownTurn).toBe("0");
    expect(card(1).dataset.accepted).toBe("false");
    expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted");
    expect(server.posts).toEqual([]);
  });

  it("keeps the photo as is on Enter or the button with the current picture picked, dismissing it through the route", async () => {
    const server = serve([suspect(1), suspect(2)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    press(1, "1");
    press(1, "Enter");
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("1 suspect"));
    expect(server.posts).toEqual([{ url: "/api/orientation/dismiss", body: carded(1) }]);
    expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted");
    expect(screen.getByTestId("orientation-note").textContent).toBe("Photo 000001: Dismissed. The dismissed filter can restore it.");

    press(2, "1");
    fireEvent.click(within(card(2)).getByRole("button", { name: "Keep as is" }));
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("0 suspects"));
    expect(server.posts[1]).toEqual({ url: "/api/orientation/dismiss", body: carded(2) });
  });

  it.each(PROXY_REPLIES)("says after %s that a dismissal is not known to be saved, and reads the queue again", async (_name, reply, reason) => {
    const server = serve([suspect(1), suspect(2)]);
    proxied((url) => url === "/api/orientation/dismiss", reply);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    const reads = server.gets.length;
    press(1, "1");
    press(1, "Enter");
    await waitFor(() => expect(failureText()).toContain(`Not known to be saved: ${reason}.`));
    await waitFor(() => expect(server.gets.length).toBeGreaterThan(reads));
  });

  // The server takes the request, and a proxy answers in its place.
  const answeredByProxy = (path: string) => {
    const app = globalThis.fetch;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => (url === path ? app(url, init).then(PROXY_REPLIES[0][1]) : app(url, init)));
  };

  it("counts a dismissal as made where the row read back after a lost answer shows it", async () => {
    const server = serve([suspect(1), suspect(2)]);
    answeredByProxy("/api/orientation/dismiss");
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    press(1, "1");
    press(1, "Enter");
    await waitFor(() => expect(screen.getByTestId("orientation-note").textContent).toBe("Photo 000001: Dismissed. The dismissed filter can restore it."));
    expect(screen.queryByTestId("answer-failure")).toBeNull();
    expect(server.queue[0].status).toBe("dismissed");
  });

  it.each([
    ["gives the focus to the card taking its place where the row read back shows it made", "stored", 2],
    ["leaves the focus on the card where the row read back shows it unchanged", "unchanged", 1],
    ["leaves the focus on the card where the row cannot be read back", "unread", 1],
  ])("after a lost dismissal, %s", async (_name, outcome, focused) => {
    const server = serve([suspect(1), suspect(2)]);
    if (outcome === "stored") answeredByProxy("/api/orientation/dismiss");
    else proxied((url) => url === "/api/orientation/dismiss", PROXY_REPLIES[0][1]);
    const sends = vi.spyOn(globalThis, "fetch");
    const dismisses = () => sends.mock.calls.filter(([url]) => url === "/api/orientation/dismiss").length;
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    if (outcome === "unread") server.failReads = "Bad gateway";
    const reads = server.gets.length;
    act(() => card(1).focus());
    press(1, "d");
    await waitFor(() => expect(server.gets.length).toBeGreaterThan(reads));
    await waitFor(() => expect(document.activeElement).toBe(card(focused)));
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(document.activeElement).toBe(card(focused));
    expect(screen.queryByTestId("answer-failure") === null).toBe(outcome === "stored");
    // A card that stayed takes a key again, which a busy one refuses.
    if (outcome === "stored") return;
    press(1, "d");
    await waitFor(() => expect(dismisses()).toBe(2));
  });

  it.each([
    ["counts an unpair as made where the row read back after a lost answer shows the link gone", true],
    ["keeps a lost unpair's message where the row still shows the link", false],
  ])("%s", async (_name, stored) => {
    const server = serve([suspect(1, { status: "fixed", undo: { change_id: 4 } }), suspect(3, { status: "partner fixed", paired: true, pair_asset_id: suspect(1).asset_id })]);
    if (stored) answeredByProxy("/api/orientation/unpair");
    else proxied((url) => url === "/api/orientation/unpair", PROXY_REPLIES[0][1]);
    const app = globalThis.fetch;
    // The app shows a row with no pair link as unpaired.
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      server.queue = server.queue.map((item) => ({ ...item, paired: item.pair_asset_id !== null }));
      return app(url, init);
    });
    render(<Harness />);
    fireEvent.click(within(await screen.findByRole("radiogroup", { name: "Status" })).getByRole("radio", { name: /^All/ }));
    await waitFor(() => expect(card(3)).toBeTruthy());
    const reads = server.gets.length;
    fireEvent.click(within(card(3)).getByRole("button", { name: "Unpair" }));
    await waitFor(() => expect(server.gets.length).toBeGreaterThan(reads));
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    if (!stored) return expect(failureText()).toContain("Not known to be saved");
    expect(screen.queryByTestId("answer-failure")).toBeNull();
    expect(screen.getByTestId("orientation-note").textContent).toBe("Photo 000003: Unpaired. This photo shows pending now, so it can be turned.");
  });

  it.each([
    ["answered", false],
    ["lost", true],
  ])("says that a photo dismissed before stays dismissed where its unpair was %s", async (_name, lost) => {
    const server = serve([suspect(1, { status: "fixed", undo: { change_id: 4 } }), suspect(3, { status: "partner fixed", paired: true, pair_asset_id: suspect(1).asset_id })]);
    const app = globalThis.fetch;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url !== "/api/orientation/unpair") return app(url, init);
      // Without its link the photo shows the answer it had before its partner was fixed.
      const answered = app(url, init).then((response) => {
        server.queue = server.queue.map((item, n) => (n === 1 ? { ...item, status: "dismissed", paired: false, dismiss_answer: "upright" } : item));
        return response;
      });
      return lost ? answered.then(PROXY_REPLIES[0][1]) : answered;
    });
    render(<Harness />);
    fireEvent.click(within(await screen.findByRole("radiogroup", { name: "Status" })).getByRole("radio", { name: /^All/ }));
    await waitFor(() => expect(card(3)).toBeTruthy());
    fireEvent.click(within(card(3)).getByRole("button", { name: "Unpair" }));
    await waitFor(() => expect(screen.getByTestId("orientation-note").textContent).toBe("Photo 000003: Unpaired. It is still dismissed. Enter or D restores it first."));
    // The card shows it once the queue is read again.
    await waitFor(() => expect(card(3).dataset.status).toBe("dismissed"));
    expect(screen.queryByTestId("answer-failure")).toBeNull();
  });

  it("counts a restore as made where the row read back after a lost answer shows it", async () => {
    const server = serve([suspect(1, { status: "dismissed", dismiss_answer: "upright" }), suspect(2)]);
    answeredByProxy("/api/orientation/restore");
    render(<Harness />);
    fireEvent.click(within(screen.getByRole("radiogroup", { name: "Status" })).getByRole("radio", { name: /^All/ }));
    await waitFor(() => expect(card(1)?.dataset.status).toBe("dismissed"));
    press(1, "Enter");
    await waitFor(() => expect(screen.getByTestId("orientation-note").textContent).toBe("Photo 000001: Restored to pending."));
    expect(screen.queryByTestId("answer-failure")).toBeNull();
    expect(server.queue[0].status).toBe("pending");
  });

  it("has no Dismiss button, and a dismissed card offers Restore in place of Accept, naming Kept as is", async () => {
    const server = serve([suspect(1, { status: "dismissed", dismiss_answer: "upright" }), suspect(2)]);
    render(<Harness />);
    await waitFor(() => expect(card(2)).toBeTruthy());
    expect(screen.queryByRole("button", { name: "Dismiss" })).toBeNull();
    fireEvent.click(screen.getByRole("radio", { name: "Dismissed 1" }));
    await waitFor(() => expect(card(1)?.dataset.status).toBe("dismissed"));
    expect(within(card(1)).getByTestId("accept-status").textContent).toBe("Kept as is");
    expect(within(card(1)).queryByRole("button", { name: "Accept" })).toBeNull();
    const restore = within(card(1)).getByRole("button", { name: "Restore" }) as HTMLButtonElement;
    expect(restore.disabled).toBe(false);
    expect(restore.title).not.toBe("");
    fireEvent.click(restore);
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("0 suspects"));
    expect(server.posts).toEqual([{ url: "/api/orientation/restore", body: { asset_ids: [suspect(1).asset_id] } }]);
  });

  it("restores a dismissed card with Enter", async () => {
    const server = serve([suspect(1, { status: "dismissed" })]);
    render(<Harness />);
    fireEvent.click(await screen.findByRole("radio", { name: "Dismissed 1" }));
    await waitFor(() => expect(card(1)?.dataset.status).toBe("dismissed"));
    press(1, "Enter");
    await waitFor(() => expect(server.posts).toEqual([{ url: "/api/orientation/restore", body: { asset_ids: [suspect(1).asset_id] } }]));
  });

  it("marks a card as a pair where only the partner's row links the two", async () => {
    serve([suspect(1, { paired: true }), suspect(2)]);
    render(<Harness />);
    await waitFor(() => expect(card(2)).toBeTruthy());
    expect(card(1).textContent).toContain("pair");
    expect(card(2).textContent).not.toContain("pair");
  });

  it("marks no turn for an opinion the removed CLIP scan left", async () => {
    serve([suspect(1, { source: "duplicates", opinions: [{ detector: "clip", turn: 180, confidence: 0.6 }] })]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    expect(within(card(1)).queryByTestId("other-mark")).toBeNull();
  });

  it.each(["the button", "x", "X"])("dismisses as Can't tell with %s, and the dismissed card says so", async (how) => {
    const server = serve([suspect(1), suspect(2)]);
    render(<Harness />);
    await waitFor(() => expect(card(2)).toBeTruthy());
    const button = within(card(2)).getByRole("button", { name: "Can't tell" }) as HTMLButtonElement;
    expect(button.title).toBe("X: the photo has no clear way up, such as a floor or the sky.");
    if (how === "the button") fireEvent.click(button);
    else press(2, how);
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("1 suspect"));
    expect(server.posts).toEqual([{ url: "/api/orientation/dismiss", body: { ...carded(2), answer: "unclear" } }]);

    fireEvent.click(screen.getByRole("radio", { name: "Dismissed 1" }));
    await waitFor(() => expect(card(2)?.dataset.status).toBe("dismissed"));
    expect(within(card(2)).getByTestId("accept-status").textContent).toBe("Can't tell");
    expect(within(card(2)).queryByRole("button", { name: "Can't tell" })).toBeNull();
    press(2, "x");
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("0 suspects"));
    expect(server.posts[1]).toEqual({ url: "/api/orientation/restore", body: { asset_ids: [suspect(2).asset_id] } });
  });

  it("takes the Can't tell button off a queued card, where X still dismisses it", async () => {
    const server = serve([suspect(1)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    press(1, "2");
    press(1, "Enter");
    expect(screen.getByTestId("accepted-count").textContent).toBe("1 turn accepted");
    expect(within(card(1)).queryByRole("button", { name: "Can't tell" })).toBeNull();
    press(1, "x");
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("0 suspects"));
    expect(server.posts).toEqual([{ url: "/api/orientation/dismiss", body: { ...carded(1), answer: "unclear" } }]);
    expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted");
    // The dismiss route drops the stored turn, so the page sends no removal of its own, which would record a second answer.
    expect(server.turns.writes.map((write) => write.url)).toEqual(["/api/orientation/turns"]);
  });

  it("marks picture 1 of each card as the current one, and leaves D off while a turn is picked or accepted", async () => {
    const server = serve([suspect(1), suspect(2)]);
    render(<Harness />);
    await waitFor(() => expect(card(2)).toBeTruthy());
    const marks = within(card(1)).getAllByTestId("current-mark");
    expect(marks).toHaveLength(1);
    expect(marks[0].closest("button")!.getAttribute("aria-label")).toBe("Current picture (key 1)");
    const note = () => screen.getByTestId("orientation-note").textContent;
    press(1, "3");
    press(1, "d");
    expect(note()).toBe("Photo 000001: Turn 180° is picked. Enter accepts it, or pick 1.");
    press(1, "Enter");
    press(1, "d");
    expect(note()).toBe("Photo 000001: Turn 180° is accepted. Its button undoes it, or pick 1.");
    expect(server.posts).toEqual([]);
    // Taking it back leaves no picture picked, so D answers again.
    press(1, "Enter");
    const picked = () => within(card(1)).queryAllByRole("button", { pressed: true }).filter((tile) => tile.getAttribute("aria-label")?.startsWith("Turn"));
    expect(picked()).toEqual([]);
    press(1, "3");
    expect(picked()).toHaveLength(1);
    press(1, "1");
    press(1, "d");
    await waitFor(() => expect(server.posts).toEqual([{ url: "/api/orientation/dismiss", body: carded(1) }]));
  });

  it("dismisses with D with no turn picked, as a shortcut for Keep as is", async () => {
    const server = serve([suspect(1), suspect(2)]);
    render(<Harness />);
    await waitFor(() => expect(card(2)).toBeTruthy());
    press(2, "d");
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("1 suspect"));
    expect(server.posts).toEqual([{ url: "/api/orientation/dismiss", body: carded(2) }]);
  });

  it("dismisses with X, dropping the card's acceptance, and restores from the dismissed filter", async () => {
    const server = serve([suspect(1), suspect(2)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    press(1, "2");
    press(1, "Enter");
    expect(screen.getByTestId("accepted-count").textContent).toBe("1 turn accepted");
    press(1, "x");
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("1 suspect"));
    expect(server.posts).toEqual([{ url: "/api/orientation/dismiss", body: { ...carded(1), answer: "unclear" } }]);
    expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted");

    fireEvent.click(screen.getByRole("radio", { name: "Dismissed 1" }));
    await waitFor(() => expect(card(1)?.dataset.status).toBe("dismissed"));
    press(1, "2");
    expect(card(1).dataset.shownTurn).toBe("0");
    press(1, "D");
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("0 suspects"));
    expect(server.posts[1]).toEqual({ url: "/api/orientation/restore", body: { asset_ids: [suspect(1).asset_id] } });
  });

  it("sends one dismiss for a doubled D, refuses keys while it runs, and gives the focus to the card taking its place", async () => {
    const server = serve([suspect(1), suspect(2)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    act(() => card(1).focus());
    press(1, "d");
    press(1, "D");
    press(1, "2");
    press(1, "Enter");
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("1 suspect"));
    expect(server.posts).toHaveLength(1);
    expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted");
    await waitFor(() => expect(document.activeElement).toBe(card(2)));
  });

  it("keeps a card busy after its dismiss is answered until the read that shows it lands", async () => {
    const server = serve([suspect(1), suspect(2)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    let open = () => {};
    server.gate = new Promise<void>((resolve) => {
      open = resolve;
    });
    press(1, "d");
    await waitFor(() => expect(card(1).dataset.status).toBe("dismissed"));
    press(1, "D");
    press(1, "2");
    expect(server.posts).toHaveLength(1);
    expect(card(1).dataset.shownTurn).toBe("0");
    expect(screen.getByTestId("orientation-note").textContent).toBe("Photo 000001: Wait until the dismiss, restore, correction, or unpair is answered and the queue is read again.");
    expect((within(card(1)).getByRole("button", { name: "Turn 90° clockwise (key 2)" }) as HTMLButtonElement).disabled).toBe(true);
    server.gate = null;
    await act(async () => {
      open();
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("1 suspect"));
    press(2, "2");
    expect(card(2).dataset.shownTurn).toBe("90");
    expect(screen.queryByTestId("orientation-note")).toBeNull();
  });

  it("waits for the read a dismiss's answer starts, not one started while it was sent, to move the focus on", async () => {
    const server = serve([suspect(1), suspect(2)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    let answerPost = () => {};
    server.postGate = new Promise<void>((resolve) => {
      answerPost = resolve;
    });
    act(() => card(1).focus());
    press(1, "d");
    // The Refresh read shows a new suspect ahead of the dismissed one, so the test sees it land and the card moves.
    server.queue = [suspect(3), ...server.queue];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(card(3)).toBeTruthy());
    // The move can redraw the card, so the test puts the focus back on it, as a user still on it would.
    act(() => card(1).focus());
    let openRead = () => {};
    server.gate = new Promise<void>((resolve) => {
      openRead = resolve;
    });
    server.postGate = null;
    await act(async () => {
      answerPost();
      await Promise.resolve();
    });
    await waitFor(() => expect(card(1).dataset.status).toBe("dismissed"));
    press(1, "D");
    expect(server.posts).toHaveLength(1);
    server.gate = null;
    await act(async () => {
      openRead();
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("2 suspects"));
    await waitFor(() => expect(document.activeElement).toBe(card(2)));
  });

  it("says a refused dismiss came while the photo changed when it still shows the same status", async () => {
    const server = serve([suspect(1)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    server.refuse = true;
    press(1, "d");
    await waitFor(() =>
      expect(failureText()).toBe(
        "Photo 000001: Not saved: the photo or its pair partner changed. Answer again once it shows as it is now.",
      ),
    );
    await waitFor(() => expect(card(1).dataset.status).toBe("pending"));
  });

  const changedPhoto = "Photo 000001: Not saved: the photo or its pair partner changed. Answer again once it shows as it is now.";
  const dismissOf = (fingerprint: string) => ({ url: "/api/orientation/dismiss", body: { items: [{ asset_id: suspect(1).asset_id, edits_fingerprint: fingerprint }] } });

  it("reads a photo again that changed since its card showed it, and dismisses it on the next press", async () => {
    const server = serve([suspect(1), suspect(2)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    server.queue = server.queue.map((item, n) => (n === 0 ? { ...item, edits_fingerprint: "turned" } : item));
    let openRead = () => {};
    server.gate = new Promise<void>((resolve) => (openRead = resolve));
    press(1, "d");
    await waitFor(() => expect(server.posts).toHaveLength(1));
    // Until the row is read back, the card takes no second press and no message shows.
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    press(1, "d");
    expect(server.posts).toHaveLength(1);
    expect(screen.queryByTestId("answer-failure")).toBeNull();
    server.gate = null;
    await act(async () => {
      openRead();
      await Promise.resolve();
    });
    await waitFor(() => expect(failureText()).toBe(changedPhoto));
    await waitFor(() => expect(card(1).dataset.status).toBe("pending"));
    await waitFor(() => {
      press(1, "d");
      expect(server.posts).toEqual([dismissOf("fp-1"), dismissOf("turned")]);
    });
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("1 suspect"));
    expect(screen.queryByTestId("answer-failure")).toBeNull();
  });

  it("takes no stored answer for this one where the dismissed photo has other edits than its card", async () => {
    const server = serve([suspect(1)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    server.queue = server.queue.map((item) => ({ ...item, status: "dismissed", dismiss_answer: "upright", edits_fingerprint: "turned" }));
    press(1, "d");
    await waitFor(() =>
      expect(failureText()).toBe("Photo 000001: Not saved: the photo changed since its card showed it, and it was already dismissed as already upright. Enter or D restores it first."),
    );
  });

  it("gives the focus on when a refused dismiss's read no longer lists the card", async () => {
    const server = serve([suspect(1), suspect(2)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    act(() => card(1).focus());
    server.queue = server.queue.map((item) => (item.asset_id === suspect(1).asset_id ? { ...item, status: "fixed" } : item));
    server.refuse = true;
    press(1, "d");
    await waitFor(() => expect(failureText()).toBe("Photo 000001: Not changed: it shows fixed now."));
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("1 suspect"));
    await waitFor(() => expect(document.activeElement).toBe(card(2)));
  });

  it("gives the focus to the first place two dismisses answered before their read leave", async () => {
    const server = serve([suspect(1), suspect(2), suspect(3), suspect(4)]);
    render(<Harness />);
    await waitFor(() => expect(card(2)).toBeTruthy());
    let openRead = () => {};
    server.gate = new Promise<void>((resolve) => {
      openRead = resolve;
    });
    act(() => card(1).focus());
    press(1, "d");
    await waitFor(() => expect(card(1).dataset.status).toBe("dismissed"));
    act(() => card(2).focus());
    press(2, "d");
    await waitFor(() => expect(card(2).dataset.status).toBe("dismissed"));
    server.gate = null;
    await act(async () => {
      openRead();
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("2 suspects"));
    await waitFor(() => expect(document.activeElement).toBe(card(3)));
  });

  it("fills only the place of a card that left when a refused dismiss and a changed one share a read", async () => {
    const server = serve([suspect(1), suspect(2), suspect(3)]);
    render(<Harness />);
    await waitFor(() => expect(card(3)).toBeTruthy());
    let openRead = () => {};
    server.gate = new Promise<void>((resolve) => {
      openRead = resolve;
    });
    server.refuse = true;
    act(() => card(1).focus());
    press(1, "d");
    await waitFor(() => expect(server.posts).toHaveLength(1));
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    server.refuse = false;
    act(() => card(2).focus());
    press(2, "d");
    await waitFor(() => expect(card(2).dataset.status).toBe("dismissed"));
    server.gate = null;
    await act(async () => {
      openRead();
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("2 suspects"));
    await waitFor(() => expect(document.activeElement).toBe(card(3)));
  });

  it("gives the focus to the card in the last dismissed one's place when two apart leave together", async () => {
    const server = serve([suspect(1), suspect(2), suspect(3), suspect(4)]);
    render(<Harness />);
    await waitFor(() => expect(card(4)).toBeTruthy());
    let openRead = () => {};
    server.gate = new Promise<void>((resolve) => {
      openRead = resolve;
    });
    act(() => card(1).focus());
    press(1, "d");
    await waitFor(() => expect(card(1).dataset.status).toBe("dismissed"));
    act(() => card(3).focus());
    press(3, "d");
    await waitFor(() => expect(card(3).dataset.status).toBe("dismissed"));
    server.gate = null;
    await act(async () => {
      openRead();
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("2 suspects"));
    await waitFor(() => expect(document.activeElement).toBe(card(4)));
  });

  it("leaves no focus request behind when a dismiss empties the grid", async () => {
    const server = serve([suspect(1)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    act(() => card(1).focus());
    press(1, "d");
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("0 suspects"));
    server.queue = [...server.queue, suspect(2)];
    const refreshButton = screen.getByRole("button", { name: "Refresh" });
    act(() => refreshButton.focus());
    fireEvent.click(refreshButton);
    await waitFor(() => expect(card(2)).toBeTruthy());
    expect(document.activeElement).toBe(refreshButton);
  });

  it("says the suspects have not been read, not that the filter is empty, when the first read failed", async () => {
    const server = serve([suspect(1)]);
    server.failReads = "Immich did not answer";
    render(<Harness />);
    await screen.findByText("Suspects unavailable");
    openFilters();
    expect(screen.getByRole("button", { name: "Select visible" }).getAttribute("title")).toBe("The suspects have not been read");
  });

  it("says a failed read again over the grid it keeps showing", async () => {
    const server = serve([suspect(1)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    server.failReads = "Immich did not answer";
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() =>
      expect(screen.getByTestId("suspects-error").textContent).toBe(
        "Some suspects could not be read (Immich did not answer), so the grid may show an earlier read or empty places. Refresh to try again.",
      ),
    );
    expect(card(1)).toBeTruthy();
    server.failReads = null;
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.queryByTestId("suspects-error")).toBeNull());
  });

  it("leaves a fixed or partner-fixed card unturnable and undismissable", async () => {
    const server = serve([suspect(1, { status: "fixed" }), suspect(2, { status: "partner fixed" })]);
    render(<Harness />);
    fireEvent.click(within(await screen.findByRole("radiogroup", { name: "Status" })).getByRole("radio", { name: /^All/ }));
    await waitFor(() => expect(card(2)).toBeTruthy());
    for (const [n, shown] of [
      [1, "fixed"],
      [2, "partner fixed"],
    ] as const) {
      press(n, "2");
      expect(card(n).dataset.shownTurn).toBe("0");
      expect(screen.getByTestId("orientation-note").textContent).toBe(`Photo 00000${n}: A suspect showing ${shown} cannot be turned.`);
      press(n, "d");
    }
    expect(server.posts).toEqual([]);
    expect(screen.getByTestId("orientation-note").textContent).toBe("Photo 000002: A suspect showing partner fixed cannot be dismissed.");
    expect(within(card(1)).getByTestId("suspect-status").textContent).toBe("Fixed");
  });

  it("refuses key 1 on a dismissed, fixed, or partner-fixed card, and disables its tiles", async () => {
    const server = serve([suspect(1, { status: "dismissed" }), suspect(2, { status: "fixed" }), suspect(3, { status: "partner fixed" })]);
    render(<Harness />);
    fireEvent.click(within(await screen.findByRole("radiogroup", { name: "Status" })).getByRole("radio", { name: /^All/ }));
    await waitFor(() => expect(card(3)).toBeTruthy());
    for (const [n, shown, extra] of [
      [1, "dismissed", " Enter restores it."],
      [2, "fixed", ""],
      [3, "partner fixed", ""],
    ] as const) {
      press(n, "1");
      expect(screen.getByTestId("orientation-note").textContent).toBe(`Photo 00000${n}: A suspect showing ${shown} cannot be picked.${extra}`);
      expect((within(card(n)).getByRole("button", { name: "Current picture (key 1)" }) as HTMLButtonElement).disabled).toBe(true);
      expect(card(n).dataset.accepted).toBe("false");
      // The current picture stays at full strength, so the photo as it is stays visible, while the turns are dimmed.
      expect(within(card(n)).getByRole("button", { name: "Current picture (key 1)" }).className).not.toContain("disabled:opacity-50");
      expect(within(card(n)).getByRole("button", { name: "Turn 90° clockwise (key 2)" }).className).toContain("disabled:opacity-50");
    }
    expect(server.posts).toEqual([]);
  });

  it("marks a tile pressed only once it is picked, so a fresh card shows none", async () => {
    serve([suspect(1)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    const tile = () => within(card(1)).getByRole("button", { name: "Current picture (key 1)" });
    expect(tile().getAttribute("aria-pressed")).toBe("false");
    press(1, "1");
    expect(tile().getAttribute("aria-pressed")).toBe("true");
    press(1, "2");
    expect(tile().getAttribute("aria-pressed")).toBe("false");
  });

  it("keeps the apply action disabled until a turn is accepted, then hands it the accepted turns", async () => {
    serve([suspect(1), suspect(2)]);
    const onApply = vi.fn();
    render(<Harness onApply={onApply} />);
    await waitFor(() => expect(card(2)).toBeTruthy());
    const apply = () => screen.getByRole("button", { name: /^Apply \d+ accepted$/ });
    expect(screen.queryByRole("button", { name: /^Apply \d+ accepted$/ })).toBeNull();
    press(2, "4");
    press(2, "Enter");
    press(1, "2");
    press(1, "Enter");
    fireEvent.click(apply());
    const entries = onApply.mock.calls[0][0] as ReviewEntry[];
    expect(entries.map((entry) => [entry.suspect.asset_id, entry.turn])).toEqual([
      [suspect(2).asset_id, 270],
      [suspect(1).asset_id, 90],
    ]);
  });

  describe("applying one card or the selected cards", () => {
    const accept = (n: number, key: string) => {
      press(n, key);
      press(n, "Enter");
    };
    const selected = () => [1, 2, 3, 4].filter((n) => card(n)?.getAttribute("aria-selected") === "true");

    it("offers Apply this turn on an accepted card only, and opens the compact confirmation for that card alone", async () => {
      serve([suspect(1), suspect(2)]);
      const onApply = vi.fn();
      render(<Harness onApply={onApply} />);
      await waitFor(() => expect(card(2)).toBeTruthy());
      expect(screen.queryByRole("button", { name: "Apply this turn" })).toBeNull();
      accept(1, "3");
      accept(2, "4");
      expect(within(card(1)).getByRole("button", { name: "Apply this turn" }).getAttribute("title")).toContain("180°");
      fireEvent.click(within(card(2)).getByRole("button", { name: "Apply this turn" }));
      expect(onApply).toHaveBeenCalledTimes(1);
      const [entries, compact] = onApply.mock.calls[0] as [ReviewEntry[], boolean];
      expect(entries.map((entry) => [entry.suspect.asset_id, entry.turn])).toEqual([[suspect(2).asset_id, 270]]);
      expect(compact).toBe(true);
      // The turn stays accepted, so cancelling the confirmation loses nothing.
      expect(screen.getByTestId("accepted-count").textContent).toBe("2 turns accepted");
    });

    it("toggles a card with Space or a click on its body, and leaves the tiles and buttons to do their own work", async () => {
      serve([suspect(1), suspect(2)]);
      render(<Harness />);
      await waitFor(() => expect(card(2)).toBeTruthy());
      press(1, " ");
      expect(selected()).toEqual([1]);
      expect(card(1).getAttribute("aria-selected")).toBe("true");
      expect(within(card(1)).getByTestId("selected-mark")).toBeTruthy();
      press(1, " ");
      expect(selected()).toEqual([]);
      fireEvent.click(within(card(2)).getByText("Imported"));
      expect(selected()).toEqual([2]);
      fireEvent.click(within(card(1)).getByRole("button", { name: "Turn 90° clockwise (key 2)" }));
      expect(selected()).toEqual([2]);
      expect(card(1).dataset.shownTurn).toBe("90");
    });

    it("selects a range with Shift and the arrows or a Shift click, and shrinks it when the focus moves back", async () => {
      serve([1, 2, 3, 4].map((n) => suspect(n)));
      render(<Harness />);
      await waitFor(() => expect(card(4)).toBeTruthy());
      press(1, " ");
      fireEvent.keyDown(card(1), { key: "ArrowRight", shiftKey: true });
      fireEvent.keyDown(card(2), { key: "ArrowRight", shiftKey: true });
      expect(selected()).toEqual([1, 2, 3]);
      fireEvent.keyDown(card(3), { key: "ArrowLeft", shiftKey: true });
      expect(selected()).toEqual([1, 2]);
      press(4, " ");
      fireEvent.click(within(card(2)).getByText("Imported"), { shiftKey: true });
      expect(selected()).toEqual([1, 2, 3, 4]);
    });

    it("clears the selection with Esc, but lets the help take the Esc first", async () => {
      serve([suspect(1), suspect(2)]);
      render(<Harness />);
      await waitFor(() => expect(card(2)).toBeTruthy());
      press(1, " ");
      press(2, " ");
      fireEvent.keyDown(document.body, { key: "?" });
      expect(screen.getByRole("dialog", { name: "Keyboard shortcuts" })).toBeTruthy();
      fireEvent.keyDown(document.body, { key: "Escape" });
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(selected()).toEqual([1, 2]);
      fireEvent.keyDown(document.body, { key: "Escape" });
      expect(selected()).toEqual([]);
      expect(screen.getByTestId("selected-count").textContent).toBe("0 selected");
    });

    it("drops a card from the selection when keeping it as is dismisses it, and when D restores it", async () => {
      serve([suspect(1), suspect(2, { status: "dismissed" })]);
      render(<Harness />);
      await waitFor(() => expect(card(1)).toBeTruthy());
      press(1, " ");
      press(1, "1");
      press(1, "Enter");
      await waitFor(() => expect(screen.getByTestId("selected-count").textContent).toBe("0 selected"));
      fireEvent.click(within(await screen.findByRole("radiogroup", { name: "Status" })).getByRole("radio", { name: /^Dismissed/ }));
      await waitFor(() => expect(card(2)).toBeTruthy());
      press(2, " ");
      expect(screen.getByTestId("selected-count").textContent).toBe("1 selected");
      press(2, "d");
      await waitFor(() => expect(screen.getByTestId("selected-count").textContent).toBe("0 selected"));
    });

    it("drops a card from the selection when a fresh read changes its edits", async () => {
      const server = serve([suspect(1), suspect(2)]);
      render(<Harness />);
      await waitFor(() => expect(card(2)).toBeTruthy());
      press(1, "2");
      press(1, " ");
      press(2, " ");
      expect(screen.getByTestId("selected-count").textContent).toBe("2 selected");
      server.queue = [suspect(1, { edits_fingerprint: "other" }), suspect(2)];
      fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
      await waitFor(() => expect(screen.getByTestId("selected-count").textContent).toBe("1 selected"));
      expect(card(2).getAttribute("aria-selected")).toBe("true");
    });

    it("counts selected cards the filter hides apart from the shown ones", async () => {
      serve([suspect(1, { source: "rotation" }), suspect(2, { source: "duplicates" })]);
      render(<Harness />);
      await waitFor(() => expect(card(2)).toBeTruthy());
      press(1, " ");
      press(2, " ");
      expect(screen.getByTestId("selected-count").textContent).toBe("2 selected");
      filterBy(/^Rotation model/);
      await waitFor(() => expect(screen.getByTestId("selected-count").textContent).toBe("2 selected, 1 hidden by the filter"));
    });

    it("starts a Shift click's range at the focused card after the filter changed", async () => {
      serve([suspect(1), suspect(2, { source: "rotation" }), suspect(3, { source: "rotation" }), suspect(4, { source: "rotation" })]);
      render(<Harness />);
      await waitFor(() => expect(card(4)).toBeTruthy());
      press(3, " ");
      filterBy(/^Rotation model/);
      await waitFor(() => expect(card(1)).toBeNull());
      fireEvent.click(within(card(3)).getByText("Rotation model"), { shiftKey: true });
      expect(selected()).toEqual([2, 3]);
    });

    it("selects what the filter shows, and clears it with the button", async () => {
      serve([suspect(1), suspect(2), suspect(3, { status: "dismissed" })]);
      render(<Harness />);
      await waitFor(() => expect(card(2)).toBeTruthy());
      fireEvent.click(within(openFilters()).getByRole("button", { name: "Select visible" }));
      expect(selected()).toEqual([1, 2]);
      expect(screen.getByTestId("selected-count").textContent).toBe("2 selected");
      fireEvent.click(screen.getByRole("button", { name: "Clear selection" }));
      expect(selected()).toEqual([]);
    });

    it("applies the accepted turns on the selected cards only, in acceptance order, and disables the action at zero", async () => {
      serve([1, 2, 3, 4].map((n) => suspect(n)));
      const onApply = vi.fn();
      render(<Harness onApply={onApply} />);
      await waitFor(() => expect(card(4)).toBeTruthy());
      const some = () => screen.getByRole<HTMLButtonElement>("button", { name: /^Apply \d+ selected$/ });
      expect(screen.queryByRole("button", { name: /^Apply \d+ selected$/ })).toBeNull();
      accept(3, "2");
      accept(1, "4");
      accept(4, "3");
      press(2, " ");
      expect(some().disabled).toBe(true);
      press(1, " ");
      press(3, " ");
      press(2, "2");
      expect(some().textContent).toBe("Apply 2 selected");
      fireEvent.click(some());
      expect(onApply).toHaveBeenCalledTimes(1);
      const [entries, compact] = onApply.mock.calls[0] as [ReviewEntry[], boolean | undefined];
      expect(entries.map((entry) => [entry.suspect.asset_id, entry.turn])).toEqual([
        [suspect(3).asset_id, 90],
        [suspect(1).asset_id, 270],
      ]);
      expect(compact).toBeUndefined();
      // Apply N accepted still takes every accepted turn from every card.
      fireEvent.click(screen.getByRole("button", { name: "Apply 3 accepted" }));
      expect((onApply.mock.calls[1][0] as ReviewEntry[]).map((entry) => entry.suspect.asset_id)).toEqual([suspect(3).asset_id, suspect(1).asset_id, suspect(4).asset_id]);
    });
  });
  it("offers undo on a fixed card, and unpairs a partner-fixed card", async () => {
    const server = serve([
      suspect(1, { status: "fixed", undo: { change_id: 4 } }),
      suspect(3, { status: "partner fixed", pair_asset_id: suspect(1).asset_id }),
    ]);
    const onUndo = vi.fn();
    render(<Harness onUndo={onUndo} />);
    fireEvent.click(within(await screen.findByRole("radiogroup", { name: "Status" })).getByRole("radio", { name: /^All/ }));
    await waitFor(() => expect(card(3)).toBeTruthy());
    fireEvent.click(within(card(1)).getByRole("button", { name: "Undo fix" }));
    expect(onUndo).toHaveBeenCalledWith(server.queue[0]);

    // The focused card's own control is reached with Tab, and the others' are not.
    expect(within(card(1)).getByRole("button", { name: "Undo fix" }).tabIndex).toBe(0);
    // Enter on the control is left to press it, rather than being taken as the card's accept key.
    const before = screen.queryByTestId("orientation-note")?.textContent ?? null;
    expect(fireEvent.keyDown(within(card(1)).getByRole("button", { name: "Undo fix" }), { key: "Enter" })).toBe(true);
    expect(screen.queryByTestId("orientation-note")?.textContent ?? null).toBe(before);
    expect(within(card(3)).getByRole("button", { name: "Unpair" }).tabIndex).toBe(-1);
    fireEvent.click(within(card(3)).getByRole("button", { name: "Unpair" }));
    // The button turns disabled while the unpair is out, so its card takes the focus.
    expect(document.activeElement).toBe(card(3));
    await waitFor(() => expect(screen.getByTestId("orientation-note").textContent).toBe("Photo 000003: Unpaired. This photo shows pending now, so it can be turned."));
    expect(server.posts).toEqual([{ url: "/api/orientation/unpair", body: { asset_ids: [suspect(3).asset_id] } }]);
    await waitFor(() => expect(card(3).dataset.status).toBe("pending"));
  });

  it("follows a run that is active when the tab opens, holds the apply action meanwhile, and reads the queue again when it ends", async () => {
    const server = serve([suspect(1), suspect(2, { status: "fixed", undo: { change_id: 4 } })]);
    const running: OrientationRun = {
      run_id: "3",
      journal_id: 3,
      kind: "apply",
      state: "running",
      mode: "live",
      outcome: null,
      totals: { assets: 1 },
      done: 0,
      items: [{ asset_id: suspect(1).asset_id, outcome: null, detail: null, change_id: null }],
      dry_run_reason: null,
      error: null,
      started_at: "2026-01-01T00:00:00+00:00",
      finished_at: null,
    };
    server.run = running;
    render(<Harness onApply={vi.fn()} onUndo={vi.fn()} />);
    fireEvent.click(within(await screen.findByRole("radiogroup", { name: "Status" })).getByRole("radio", { name: /^All/ }));
    await waitFor(() => expect(card(2)).toBeTruthy());
    await waitFor(() => expect(screen.getByTestId("orientation-run").dataset.state).toBe("running"));
    press(1, "2");
    press(1, "Enter");
    expect((screen.getByRole("button", { name: "Apply 1 accepted" }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText("Wait until the run ends.")).toBeTruthy();
    expect((within(card(2)).getByRole("button", { name: "Undo fix" }) as HTMLButtonElement).disabled).toBe(true);

    const reads = server.gets.length;
    server.queue = [suspect(1, { status: "fixed", undo: { change_id: 6 } }), server.queue[1]];
    server.run = { ...running, state: "done", outcome: "completed", done: 1, items: [{ ...running.items[0], outcome: "verified", change_id: 6 }] };
    await waitFor(() => expect(screen.getByTestId("orientation-run").dataset.state).toBe("done"), { timeout: 3000 });
    await waitFor(() => expect(server.gets.length).toBeGreaterThan(reads));
    await waitFor(() => expect(card(1).dataset.status).toBe("fixed"));
    // A fresh read that shows the photo fixed drops its accepted turn.
    expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted");
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByTestId("orientation-run")).toBeNull();
  });

  it("drops the turns a live apply spent once it ends, though the pending filter no longer shows those photos", async () => {
    const server = serve([suspect(1), suspect(2)]);
    const running: OrientationRun = {
      run_id: "4",
      journal_id: 4,
      kind: "apply",
      state: "running",
      mode: "live",
      outcome: null,
      totals: { assets: 2 },
      done: 0,
      items: [suspect(1), suspect(2)].map((item) => ({ asset_id: item.asset_id, outcome: null, detail: null, change_id: null })),
      dry_run_reason: null,
      error: null,
      started_at: "2026-01-01T00:00:00+00:00",
      finished_at: null,
    };
    server.run = running;
    render(<Harness />);
    await waitFor(() => expect(card(2)).toBeTruthy());
    for (const n of [1, 2]) {
      press(n, "2");
      press(n, "Enter");
    }
    expect(screen.getByTestId("accepted-count").textContent).toBe("2 turns accepted");
    server.queue = [suspect(1, { status: "fixed", undo: { change_id: 7 } }), server.queue[1]];
    server.run = {
      ...running,
      state: "done",
      outcome: "partial",
      done: 1,
      items: [
        { ...running.items[0], outcome: "verified", change_id: 7 },
        { ...running.items[1], outcome: "read failed", detail: "Fetching its edited preview: HTTP 404 Not Found" },
      ],
    };
    await waitFor(() => expect(screen.getByTestId("orientation-run").dataset.state).toBe("done"), { timeout: 3000 });
    // The turned photo leaves the review, and the one the run could not read keeps its turn to try again.
    await waitFor(() => expect(screen.getByTestId("accepted-count").textContent).toBe("1 turn accepted"));
    await waitFor(() => expect(document.querySelector(`[data-asset-id="${suspect(1).asset_id}"]`)).toBeNull());
    expect(card(2).dataset.accepted).toBe("true");
  });

  it("keeps the picked and accepted turns while another page is shown", async () => {
    serve([suspect(1)]);
    render(<Toggle />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    press(1, "3");
    press(1, "Enter");
    fireEvent.click(screen.getByRole("button", { name: "toggle" }));
    expect(screen.getByText("elsewhere")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "toggle" }));
    await waitFor(() => expect(card(1)?.dataset.accepted).toBe("true"));
    expect(card(1).dataset.shownTurn).toBe("180");
  });

  it("shows the accepted turns again after a reload, and hands them to the apply action in order", async () => {
    const server = serve([suspect(1), suspect(2), suspect(3)]);
    const { unmount } = render(<Harness />);
    await waitFor(() => expect(card(3)).toBeTruthy());
    for (const n of [3, 1]) {
      press(n, "4");
      press(n, "Enter");
    }
    press(2, "2");
    await waitFor(() => expect(server.turns.held).toHaveLength(2));
    unmount();
    const onApply = vi.fn();
    render(<Harness onApply={onApply} />);
    fireEvent.click(await screen.findByRole("button", { name: "Apply 2 accepted" }));
    expect((onApply.mock.calls[0][0] as ReviewEntry[]).map((entry) => entry.suspect.asset_id)).toEqual([suspect(3).asset_id, suspect(1).asset_id]);
    expect(card(1).dataset.accepted).toBe("true");
    expect(card(2).dataset.shownTurn).toBe("0");
  });

  it("reads the queue again after a run start lost its answer", async () => {
    serve([suspect(1)]);
    const app = globalThis.fetch;
    let reads = 0;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/orientation/suspects")) reads += 1;
      return app(url, init);
    });
    const view = render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    const before = reads;
    view.rerender(<Harness lostStarts={1} />);
    await waitFor(() => expect(reads).toBeGreaterThan(before));
  });

  it.each(PROXY_REPLIES)("says after %s that a turn is not known to be saved", async (_name, reply, reason) => {
    serve([suspect(1)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    proxied((url, init) => url.startsWith("/api/orientation/turns") && init?.method === "POST", reply);
    press(1, "2");
    press(1, "Enter");
    await screen.findByTestId("turns-failed");
    expect(within(screen.getByTestId("turns-failed")).getByRole("alert").textContent).toBe(`What shows for the turn of Photo 000001 is the server's last answer. Not known to be saved: ${reason}.`);
  });

  it("says a turn could not be saved, un-accepts its card, and gives the focus back when the message is dismissed", async () => {
    const server = serve([suspect(1)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    server.turns.refuse = "The photo no longer shows pending.";
    press(1, "2");
    press(1, "Enter");
    expect(card(1).dataset.accepted).toBe("true");
    const message = await screen.findByTestId("turns-failed");
    expect(message.textContent).toContain("could not be saved, so what shows is the server's last answer: The photo no longer shows pending.");
    expect(card(1).dataset.accepted).toBe("false");
    fireEvent.click(within(message).getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByTestId("turns-failed")).toBeNull();
    expect(document.activeElement).toBe(card(1));
  });

  it("sends a card's dismiss only after its accept is answered", async () => {
    const server = serve([suspect(1)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    let open = () => {};
    server.turns.gate = new Promise((resolve) => (open = resolve));
    press(1, "2");
    press(1, "Enter");
    press(1, "x");
    await act(async () => Promise.resolve());
    expect(server.turns.writes).toHaveLength(1);
    expect(server.posts).toEqual([]);
    open();
    await waitFor(() => expect(server.posts).toHaveLength(1));
    await waitFor(() => expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted"));
  });

  it("says the accepted turns could not be read over the grid it shows", async () => {
    const server = serve([suspect(1)]);
    server.turns.failReads = "the database is away";
    render(<Harness />);
    expect((await screen.findByTestId("turns-error")).textContent).toContain("the database is away");
  });

  it("switches to the fixed photos and back, keeping the view and the accepted turns while another page is shown", async () => {
    serve([suspect(1)]);
    render(<Toggle />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    press(1, "3");
    press(1, "Enter");
    fireEvent.click(screen.getByRole("radio", { name: "Fixed photos" }));
    expect(await screen.findByTestId("fixed-empty")).toBeTruthy();
    expect(screen.queryByTestId("suspect-grid")).toBeNull();
    fireEvent.keyDown(window, { key: "?" });
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "toggle" }));
    fireEvent.click(screen.getByRole("button", { name: "toggle" }));
    expect(await screen.findByTestId("fixed-list")).toBeTruthy();
    fireEvent.click(screen.getByRole("radio", { name: "Suspects" }));
    await waitFor(() => expect(card(1)?.dataset.accepted).toBe("true"));
    expect(screen.getByTestId("accepted-count").textContent).toBe("1 turn accepted");
  });

  it("drops a pick when a fresh read shows the suspect's edits changed", async () => {
    const server = serve([suspect(1)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    press(1, "2");
    press(1, "Enter");
    server.queue = [suspect(1, { edits_fingerprint: "changed" })];
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted"));
    expect(card(1).dataset.shownTurn).toBe("0");
  });
});

// The page reads the active run again when it is shown again.
const comeBack = () => act(async () => void document.dispatchEvent(new Event("visibilitychange")));

describe("a run started elsewhere while the Orientation page is open", () => {
  const merge = { run_id: "8", kind: "merge", state: "running", started_at: "2026-01-01T00:00:00+00:00" } as unknown as ActiveRun;
  const turning: OrientationRun = {
    run_id: "9",
    journal_id: 9,
    kind: "apply",
    state: "running",
    mode: "live",
    outcome: null,
    totals: { assets: 1 },
    done: 0,
    items: [{ asset_id: suspect(1).asset_id, outcome: null, detail: null, change_id: null }],
    dry_run_reason: null,
    error: null,
    started_at: "2026-01-01T00:00:00+00:00",
    finished_at: null,
  };
  const button = (name: string | RegExp) => screen.getByRole("button", { name }) as HTMLButtonElement;
  const note = () => screen.queryByTestId("other-run-note");
  const mergeText = "A workbench merge is active, so no photo can be turned until it ends.";
  const turnText = "An Orientation tab apply run is active, so no photo can be turned until it ends.";

  // Two rotation suspects, the first with an accepted turn and selected, and a fixed photo, all listed.
  async function open(props: Parameters<typeof Harness>[0] = {}) {
    const server = serve([suspect(1, { source: "rotation" }), suspect(2, { source: "rotation" }), suspect(3, { source: "rotation", status: "fixed", undo: { change_id: 4 } })]);
    const view = render(<Harness {...props} />);
    fireEvent.click(within(await screen.findByRole("radiogroup", { name: "Status" })).getByRole("radio", { name: /^All/ }));
    filterBy(/^Rotation model/);
    await waitFor(() => expect(card(3)).toBeTruthy());
    press(1, "2");
    press(1, "Enter");
    press(1, " ");
    return { server, view };
  }
  const writes = () => [button("Apply 1 accepted"), button("Apply 1 selected"), within(card(1)).getByRole<HTMLButtonElement>("button", { name: "Apply this turn" }), within(card(3)).getByRole<HTMLButtonElement>("button", { name: "Undo fix" })];

  it("turns off every action that takes the run slot and names the run, and lets go when it ends", async () => {
    const { server } = await open();
    expect(writes().map((item) => item.disabled)).toEqual([false, false, false, false]);
    expect(note()).toBeNull();

    server.run = merge;
    await comeBack();
    await waitFor(() => expect(note()?.textContent).toBe(mergeText));
    expect(writes().map((item) => item.disabled)).toEqual([true, true, true, true]);
    expect(writes().map((item) => item.title)).toEqual([mergeText, mergeText, mergeText, mergeText]);
    expect(screen.queryByTestId("orientation-run")).toBeNull();

    server.run = null;
    await comeBack();
    await waitFor(() => expect(note()).toBeNull());
    expect(writes().map((item) => item.disabled)).toEqual([false, false, false, false]);
  });

  it("says in the fixed view that face detection cannot be requested", async () => {
    const { server } = await open();
    server.run = merge;
    await comeBack();
    fireEvent.click(screen.getByRole("radio", { name: "Fixed photos" }));
    const text = "A workbench merge is active, so face detection cannot be requested until it ends.";
    await waitFor(() => expect(note()?.textContent).toBe(text));
    expect(button("Detect faces again").disabled).toBe(true);
    expect(button("Detect faces again").title).toBe(text);
  });

  it("names a turn run it did not start, and reads the queue again when that run ends", async () => {
    const { server } = await open();
    server.run = turning;
    await comeBack();
    await waitFor(() => expect(note()?.textContent).toContain(turnText));
    expect(screen.queryByTestId("orientation-run")).toBeNull();
    expect(writes().map((item) => item.disabled)).toEqual([true, true, true, true]);

    const reads = server.gets.length;
    server.queue = [{ ...server.queue[0], status: "fixed", undo: { change_id: 6 } }, server.queue[1], server.queue[2]];
    server.run = null;
    await comeBack();
    await waitFor(() => expect(card(1).dataset.status).toBe("fixed"));
    expect(server.gets.length).toBeGreaterThan(reads);
  });

  it("goes to no photo one at a time that a run it did not start is changing, or has changed since the last read", async () => {
    window.localStorage.setItem("immichmerge.orientationLayout", "single");
    const server = serve([suspect(1), suspect(2), suspect(3)]);
    render(<Harness />);
    const shown = () => screen.queryByTestId("single-photo")?.dataset.assetId ?? null;
    await waitFor(() => expect(shown()).toBe(suspect(1).asset_id));
    server.run = turning;
    await comeBack();
    await waitFor(() => expect(note()?.textContent).toContain(turnText));
    for (const n of [2, 3]) {
      fireEvent.keyDown(document.body, { key: "ArrowRight" });
      expect(shown()).toBe(suspect(n).asset_id);
    }
    fireEvent.keyDown(document.body, { key: "ArrowRight" });
    expect(shown()).toBe(suspect(2).asset_id);

    let release = () => {};
    server.gate = new Promise<void>((resolve) => (release = resolve));
    server.queue = [{ ...server.queue[0], status: "fixed" }, ...server.queue.slice(1)];
    server.run = null;
    await comeBack();
    await waitFor(() => expect(note()).toBeNull());
    fireEvent.keyDown(document.body, { key: "ArrowRight" });
    expect(shown()).toBeNull();
    server.gate = null;
    await act(async () => release());
    await waitFor(() => expect(shown()).toBe(suspect(3).asset_id));
  });

  describe("that spends an accepted turn", () => {
    // What each outcome leaves of photo 1, or null where it leaves the queue.
    const cases: [string, Partial<Suspect> | null, string][] = [
      ["changed", { edits_fingerprint: "elsewhere" }, "the photo's edits changed"],
      ["mismatch", { edits_fingerprint: "elsewhere" }, "the photo's edits changed"],
      ["partner fixed", { status: "partner fixed" }, "the photo shows partner fixed now"],
      ["unknown", { status: "fixed", edits_fingerprint: "turned" }, "the photo shows fixed now"],
      ["interrupted", { status: "fixed", edits_fingerprint: "turned" }, "the photo shows fixed now"],
      ["unknown", {}, "the turn was taken back in another browser, or a run used it"],
      ["not a suspect", null, "the photo is no longer listed here"],
    ];
    const verified: [string, Partial<Suspect> | null] = ["verified", { status: "fixed", edits_fingerprint: "turned" }];
    const end = async (server: Server, outcome: string, left: Partial<Suspect> | null) => {
      server.queue = [...(left === null ? [] : [{ ...server.queue[0], ...left }]), ...server.queue.slice(1)];
      server.run = null;
      if (outcome === "unknown") server.turns.held.length = 0;
      server.ended = { ...turning, state: "done", outcome: "partial", done: 1, items: [{ ...turning.items[0], turn: 90, edits_fingerprint: suspect(1).edits_fingerprint, outcome }] };
      await comeBack();
      await waitFor(() => expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted"), { timeout: 3000 });
    };
    const dropped = () => screen.queryByTestId("turn-dropped")?.textContent;
    // A read while the run goes on finds the turn gone already.
    const readMeanwhile = async (server: Server, left: Partial<Suspect> | null) => {
      const reads = server.gets.length;
      server.queue = [...(left === null ? [] : [{ ...server.queue[0], ...left }]), ...server.queue.slice(1)];
      fireEvent.click(button("Refresh"));
      await waitFor(() => expect(server.gets.length).toBeGreaterThan(reads));
      await waitFor(() => expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted"));
      expect(dropped()).toBeUndefined();
    };

    it.each(cases)("says that the turn is gone where the outcome is %s", async (outcome, left, why) => {
      const { server } = await open();
      await waitFor(() => expect(server.turns.held).toHaveLength(1));
      server.run = turning;
      await comeBack();
      await waitFor(() => expect(note()).not.toBeNull());
      await end(server, outcome, left);
      await waitFor(() => expect(dropped()).toContain(`Photo 000001: its accepted 90° turn was dropped, since ${why}`));
    });

    it("holds that message back while the run goes on, and gives it at the end", async () => {
      const { server } = await open();
      await waitFor(() => expect(server.turns.held).toHaveLength(1));
      server.run = turning;
      await comeBack();
      await waitFor(() => expect(note()).not.toBeNull());
      await readMeanwhile(server, { edits_fingerprint: "elsewhere" });
      await end(server, "changed", {});
      await waitFor(() => expect(dropped()).toContain("since the photo's edits changed"));
    });

    it.each([false, true])("says nothing of a turn that landed, with a read before the end: %s", async (early) => {
      const { server } = await open();
      await waitFor(() => expect(server.turns.held).toHaveLength(1));
      server.run = turning;
      await comeBack();
      await waitFor(() => expect(note()).not.toBeNull());
      if (early) await readMeanwhile(server, verified[1]);
      const reads = server.gets.length;
      await end(server, ...verified);
      await waitFor(() => expect(server.gets.length).toBeGreaterThan(reads));
      await waitFor(() => expect(card(1).dataset.status).toBe("fixed"));
      await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
      expect(dropped()).toBeUndefined();
    });

    it("leaves it to the panel for the run it follows", async () => {
      const { server } = await open();
      await waitFor(() => expect(server.turns.held).toHaveLength(1));
      server.run = turning;
      await comeBack();
      fireEvent.click(await screen.findByRole("button", { name: "Show progress" }));
      await end(server, "changed", { edits_fingerprint: "elsewhere" });
      await waitFor(() => expect(screen.getByTestId("run-summary").textContent).toContain("edits changed"));
      await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
      expect(dropped()).toBeUndefined();
    });
  });

  describe("that changes photos seen one at a time", () => {
    const shown = () => screen.queryByTestId("single-photo")?.dataset.assetId ?? null;
    const items = (outcome: string | null) => [1, 2].map((n) => ({ asset_id: suspect(n).asset_id, turn: 90 as const, edits_fingerprint: suspect(n).edits_fingerprint, outcome, detail: null, change_id: null }));
    const running: OrientationRun = { ...turning, totals: { assets: 2 }, items: items(null) };
    const over: OrientationRun = { ...running, state: "done", outcome: "completed", done: 2, items: items("verified") };

    // The view on photo 2, gone to from photo 1, while a run that holds both is only named.
    async function named() {
      window.localStorage.setItem("immichmerge.orientationLayout", "single");
      const server = serve([suspect(1), suspect(2), suspect(3), suspect(4)]);
      render(<Toggle />);
      await waitFor(() => expect(shown()).toBe(suspect(1).asset_id));
      fireEvent.keyDown(document.body, { key: "ArrowRight" });
      expect(shown()).toBe(suspect(2).asset_id);
      server.run = running;
      await comeBack();
      await waitFor(() => expect(note()?.textContent).toContain(turnText));
      return server;
    }
    const end = (server: Server) => {
      server.queue = server.queue.map((item, n) => (n < 2 ? { ...item, status: "fixed" } : item));
      server.run = null;
      server.ended = over;
    };
    const settled = async (server: Server) => {
      await waitFor(() => expect(screen.getByTestId("ran-status").textContent).toBe("The run that just ended fixed this photo"));
      expect(shown()).toBe(suspect(2).asset_id);
      expect(note()).toBeNull();
      act(() => screen.getAllByTestId("turn-tile").forEach((tile) => void fireEvent.load(tile.querySelector("img")!)));
      for (const key of ["2", "Enter", "d", "x"]) fireEvent.keyDown(document.body, { key });
      expect(server.posts).toEqual([]);
      expect(shown()).toBe(suspect(2).asset_id);
      expect(button("Previous photo").getAttribute("aria-disabled")).toBe("true");
      await waitFor(() => {
        fireEvent.keyDown(document.body, { key: "ArrowRight" });
        expect(shown()).toBe(suspect(3).asset_id);
      });
    };

    it("leaves the photo on screen fixed and taking no answer, and drops the other", async () => {
      const server = await named();
      end(server);
      await comeBack();
      await settled(server);
    });

    const followed = async () => fireEvent.click(await screen.findByRole("button", { name: "Show progress" }));
    const answerWith = (server: Server, kind: "apply" | "undo", outcome: string) => {
      server.run = null;
      server.ended = { ...over, kind, items: items(outcome) };
    };

    it.each(["named", "followed"])("rings only the current picture where a read already showed the photo turned, for a run that is %s", async (how) => {
      const server = await named();
      fireEvent.click(within(screen.getByRole("radiogroup", { name: "Status" })).getByRole("radio", { name: /^All/ }));
      await waitFor(() => expect(shown()).toBe(suspect(1).asset_id));
      server.queue = server.queue.map((item, n) => (n < 2 ? { ...item, status: "fixed", edits_fingerprint: "turned" } : item));
      fireEvent.click(button("Refresh"));
      await waitFor(() => expect(screen.getByTestId("single-photo").dataset.status).toBe("fixed"));
      if (how === "followed") await followed();
      answerWith(server, "apply", "verified");
      if (how === "named") await comeBack();
      await waitFor(() => expect(screen.getByTestId("ran-status").textContent).toBe("The run that just ended fixed this photo"), { timeout: 3000 });
      const ringed = screen.getAllByTestId("turn-tile").filter((tile) => tile.getAttribute("aria-pressed") === "true");
      expect(ringed.map((tile) => tile.dataset.angle)).toEqual(["0"]);
    });

    it.each([
      ["apply", "fixed", "The run that just ended fixed this photo"],
      ["undo", "dismissed", "The run that just ended undid this photo's fix"],
    ] as const)("shows a photo dismissed during a live %s as %s", async (kind, status, text) => {
      const server = await named();
      act(() => screen.getAllByTestId("turn-tile").forEach((tile) => void fireEvent.load(tile.querySelector("img")!)));
      fireEvent.keyDown(document.body, { key: "d" });
      await waitFor(() => expect(server.queue[1].status).toBe("dismissed"));
      await waitFor(() => expect(shown()).toBe(suspect(3).asset_id));
      fireEvent.keyDown(document.body, { key: "ArrowLeft" });
      expect(shown()).toBe(suspect(2).asset_id);
      expect(screen.getByTestId("single-photo").dataset.status).toBe("dismissed");
      answerWith(server, kind, "verified");
      await comeBack();
      await waitFor(() => expect(screen.getByTestId("ran-status").textContent).toBe(text));
      expect(screen.getByTestId("single-photo").dataset.status).toBe(status);
    });

    it("does so on coming back, where it ended while another tab was open", async () => {
      const server = await named();
      fireEvent.click(screen.getByRole("button", { name: "toggle" }));
      end(server);
      fireEvent.click(screen.getByRole("button", { name: "toggle" }));
      await settled(server);
    });

    it("keeps naming the run, and says why, until how it ended can be read", async () => {
      const server = await named();
      const real = globalThis.fetch;
      let away = true;
      vi.stubGlobal(
        "fetch",
        vi.fn((url: string, init?: RequestInit) =>
          away && url.endsWith("/api/merge/9") ? Promise.resolve({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve('{"detail":"The database is away"}') }) : real(url, init),
        ),
      );
      end(server);
      await comeBack();
      await waitFor(() => expect(note()?.textContent).toContain("Whether it has ended could not be read: The database is away"));
      expect(note()?.textContent).toContain(turnText);
      expect(screen.queryByTestId("ran-status")).toBeNull();
      away = false;
      await settled(server);
    });
  });

  it("does not read the queue again when a merge ends", async () => {
    const { server } = await open();
    server.run = merge;
    await comeBack();
    await waitFor(() => expect(note()).not.toBeNull());
    const reads = server.gets.length;
    server.run = null;
    await comeBack();
    await waitFor(() => expect(note()).toBeNull());
    expect(server.gets.length).toBe(reads);
  });

  it("follows a turn run from its Show progress button, and does not name it any more", async () => {
    const { server } = await open();
    server.run = turning;
    await comeBack();
    fireEvent.click(await screen.findByRole("button", { name: "Show progress" }));
    expect(screen.getByTestId("orientation-run").dataset.state).toBe("running");
    expect(note()).toBeNull();
    expect(button("Apply 1 accepted").title).toBe("An apply or undo run is active");

    server.run = { ...turning, state: "done", outcome: "completed", done: 1, items: [{ ...turning.items[0], outcome: "verified", change_id: 6 }] };
    await waitFor(() => expect(screen.getByTestId("orientation-run").dataset.state).toBe("done"), { timeout: 3000 });
    expect(note()).toBeNull();
    // The actions come back with the run's own end, before the slot is read again.
    expect(within(card(3)).getByRole<HTMLButtonElement>("button", { name: "Undo fix" }).disabled).toBe(false);
  });

  it("lets go of its own run when the answer to its stop says it has ended", async () => {
    const { server } = await open();
    server.run = turning;
    await comeBack();
    fireEvent.click(await screen.findByRole("button", { name: "Show progress" }));
    server.run = { ...turning, state: "done", outcome: "completed", done: 1, items: [{ ...turning.items[0], outcome: "verified", change_id: 6 }] };
    fireEvent.click(button("Stop after this photo"));
    await waitFor(() => expect(screen.getByTestId("orientation-run").dataset.state).toBe("done"));
    expect(note()).toBeNull();
    expect(within(card(3)).getByRole<HTMLButtonElement>("button", { name: "Undo fix" }).disabled).toBe(false);
  });

  it("gives the focus to the grid when a run disabled the button that opened a confirmation, and otherwise leaves it", async () => {
    const { server, view } = await open();
    button("Refresh").focus();
    view.rerender(<Harness confirming />);
    view.rerender(<Harness />);
    expect(document.activeElement).toBe(button("Refresh"));

    view.rerender(<Harness confirming />);
    server.run = merge;
    await comeBack();
    await waitFor(() => expect(button("Apply 1 accepted").disabled).toBe(true));
    act(() => (document.activeElement as HTMLElement).blur());
    view.rerender(<Harness />);
    expect(document.activeElement).toBe(card(1));
  });

  it("names no run behind the page's own confirmation, whose run may be the one it sees", async () => {
    const { server, view } = await open();
    view.rerender(<Harness confirming />);
    server.run = turning;
    await comeBack();
    await waitFor(() => expect(button("Apply 1 accepted").disabled).toBe(true));
    expect(note()).toBeNull();
    view.rerender(<Harness />);
    expect(note()?.textContent).toContain(turnText);
  });
});

describe("OrientationPage hover text", () => {
  const titleOf = (name: string | RegExp) => screen.getByRole("button", { name }).getAttribute("title");

  it("says what each source, filter, and view option does, without changing its accessible name", async () => {
    serve([suspect(1), suspect(2, { source: "search", proposed_turn: null, confidence: null })]);
    render(<Harness />);
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("2 suspects"));
    const radio = (group: string, name: string | RegExp) => within(screen.getByRole("radiogroup", { name: group })).getByRole("radio", { name });
    openFilters();
    expect(radio("View", "Fixed photos").getAttribute("title")).toBe("Show the photos already fixed, to detect their faces again");
    expect(radio("Source", "Imported 1").getAttribute("title")).toBe("Show only the suspects the imported source found. This filters the view only.");
    expect(radio("Status", /^Pending/).getAttribute("title")).toBe("Show only the pending suspects. This filters the view only.");
    expect(radio("Faces", "At most one").getAttribute("title")).toBe("Show only the suspects whose photo has one face or none");
    expect(radio("Faces", "At most one").getAttribute("aria-label")).toBeNull();
  });

  it("says the scans add suspects and change nothing in Immich, so dry run does not apply", async () => {
    serve([suspect(1)]);
    render(<Harness />);
    await waitFor(() => expect(screen.getByTestId("schedule-interval").textContent).toBe("every 6 hours"));
    openPanel();
    for (const name of ["Scan duplicates", "Smart search", "Start rotation scan", "Scan now"]) {
      expect(titleOf(name)).toContain("dry run does not apply");
    }
  });

  it("says the apply buttons write to Immich after a confirmation that says whether dry run applies, or why they wait", async () => {
    serve([suspect(1), suspect(2)]);
    render(<Harness />);
    await waitFor(() => expect(card(2)).toBeTruthy());
    press(1, "2");
    press(1, "Enter");
    expect(titleOf(/^Apply \d+ accepted$/)).toBe("Apply every accepted turn from every filter in Immich, after a confirmation that says whether dry run applies");
    expect(titleOf(/^Apply \d+ selected$/)).toBe("No selected card has an accepted turn");
    press(1, " ");
    expect(titleOf(/^Apply \d+ selected$/)).toContain("whether dry run applies");
    expect(titleOf("Refresh")).toContain("Nothing is changed in Immich");
    expect(within(card(1)).getByRole("button", { name: "Apply this turn" }).getAttribute("title")).toContain("The confirmation says whether dry run applies.");
  });

  it("says only a pending suspect can be turned on the tiles and the accept button of a fixed card, and names the empty apply bar buttons", async () => {
    serve([suspect(1, { status: "fixed" })]);
    render(<Harness />);
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("0 suspects"));
    openFilters();
    expect(titleOf("Select visible")).toBe("The current filter shows no suspect");
    closeFilters();
    expect(screen.queryByRole("button", { name: "Clear selection" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Apply/ })).toBeNull();
    fireEvent.click(within(await screen.findByRole("radiogroup", { name: "Status" })).getByRole("radio", { name: /^All/ }));
    await waitFor(() => expect(card(1)).toBeTruthy());
    expect(within(card(1)).getByRole("button", { name: /^Turn 90° clockwise/ }).getAttribute("title")).toBe("Only a pending suspect can be turned");
    openFilters();
    expect(titleOf("Select visible")).toContain("Select every suspect");
  });

  it("gives the apply buttons the run-active reason while a run holds the slot", async () => {
    const server = serve([suspect(1), suspect(2, { status: "fixed", undo: { change_id: 4 } })]);
    server.run = {
      run_id: "3",
      journal_id: 3,
      kind: "apply",
      state: "running",
      mode: "live",
      outcome: null,
      totals: { assets: 1 },
      done: 0,
      items: [{ asset_id: suspect(1).asset_id, outcome: null, detail: null, change_id: null }],
      dry_run_reason: null,
      error: null,
      started_at: "2026-01-01T00:00:00+00:00",
      finished_at: null,
    };
    render(<Harness />);
    fireEvent.click(within(await screen.findByRole("radiogroup", { name: "Status" })).getByRole("radio", { name: /^All/ }));
    await waitFor(() => expect(card(2)).toBeTruthy());
    await waitFor(() => expect(screen.getByTestId("orientation-run").dataset.state).toBe("running"));
    press(1, "2");
    press(1, "Enter");
    expect(titleOf(/^Apply \d+ accepted$/)).toBe("An apply or undo run is active");
    expect(within(card(2)).getByRole("button", { name: "Undo fix" }).getAttribute("title")).toBe("An apply or undo run is active");
    expect(screen.getByRole("button", { name: "Stop after this photo" }).getAttribute("title")).toContain("Stop this run after the photo in progress");
  });
});

describe("one photo at a time", () => {
  const id = (n: number) => suspect(n).asset_id;
  const photo = () => screen.queryByTestId("single-photo");
  const shown = () => photo()?.dataset.assetId ?? null;
  const press = (name: string, init: KeyboardEventInit = {}) => fireEvent.keyDown(document.body, { key: name, ...init });
  // The answers wait for the picture, which jsdom never loads by itself.
  const load = () => act(() => screen.queryAllByTestId("turn-tile").forEach((tile) => void fireEvent.load(tile.querySelector("img")!)));
  const key = (name: string, init: KeyboardEventInit = {}) => {
    load();
    press(name, init);
  };
  const button = (name: RegExp) => within(screen.getByTestId("answer-bar")).getByRole("button", { name }) as HTMLButtonElement;
  const off = (name: RegExp) => button(name).getAttribute("aria-disabled") === "true";
  const arrow = (name: "Previous photo" | "Next photo") => screen.getByRole("button", { name });
  const progress = () => screen.getByTestId("answer-progress").textContent;
  const queue = (count: number, patch: Partial<Suspect> = {}) => Array.from({ length: count }, (_, n) => suspect(n + 1, patch));

  async function open(suspects: Suspect[]) {
    window.localStorage.setItem("immichmerge.orientationLayout", "single");
    const server = serve(suspects);
    render(<Harness />);
    await waitFor(() => expect(screen.queryByTestId("single-photo") ?? screen.getByTestId("single-empty")).toBeTruthy());
    if (suspects.length > 0) await waitFor(() => expect(photo()).toBeTruthy());
    return server;
  }

  const hold = (server: ReturnType<typeof serve>) => {
    let release = () => {};
    server.gate = new Promise<void>((resolve) => (release = resolve));
    return () => {
      server.gate = null;
      release();
    };
  };

  it("reads a photo again that changed since its card showed it, and takes the answer on the next press", async () => {
    const server = await open(queue(3));
    server.queue = server.queue.map((item, n) => (n === 0 ? { ...item, edits_fingerprint: "turned" } : item));
    key("d");
    await waitFor(() => expect(shown()).toBe(id(2)));
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("Not saved: the photo or its pair partner changed."));
    fireEvent.click(arrow("Previous photo"));
    expect(shown()).toBe(id(1));
    await waitFor(() => {
      key("d");
      expect(server.posts).toHaveLength(2);
    });
    expect(server.posts.map((post) => post.body)).toEqual(["fp-1", "turned"].map((edits_fingerprint) => ({ items: [{ asset_id: id(1), edits_fingerprint }] })));
    await waitFor(() => expect(server.queue[0].status).toBe("dismissed"));
  });

  const ringed = () => screen.getByRole("button", { name: "Turn 90° clockwise (key 2)" }).getAttribute("aria-pressed");

  it("reads back the row of a refused dismissal whose page no listing read covers any more, and drops its old pick", async () => {
    const server = await open(queue(302));
    const turned = { edits: [{ action: "rotate" as const, parameters: { angle: 90 } }], edits_fingerprint: "turned" };
    key("2");
    expect(ringed()).toBe("true");
    // Changed, and listed pages away from the walk.
    server.queue = [...server.queue.slice(1), { ...server.queue[0], ...turned }];
    key("x");
    await waitFor(() => expect(shown()).not.toBe(id(1)));
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("Not saved: the photo or its pair partner changed."));
    fireEvent.click(arrow("Previous photo"));
    expect(shown()).toBe(id(1));
    expect(photo()!.querySelector("img")!.getAttribute("src")).toContain("turned");
    expect(ringed()).toBe("false");
    key("Enter");
    expect(shown()).toBe(id(1));
    expect(server.posts).toHaveLength(1);
    await waitFor(() => {
      key("d");
      expect(server.posts).toHaveLength(2);
    });
    expect(server.posts[1].body).toEqual({ items: [{ asset_id: id(1), edits_fingerprint: "turned" }] });
    await waitFor(() => expect(server.queue[301].status).toBe("dismissed"));
  });

  it("shows the grid until the layout is changed, keeps the choice, and keeps the photo in focus both ways", async () => {
    serve(queue(3));
    render(<Harness />);
    await waitFor(() => expect(card(2)).toBeTruthy());
    expect(photo()).toBeNull();
    act(() => card(2).focus());
    fireEvent.keyDown(card(2), { key: " " });
    fireEvent.keyDown(card(2), { key: "3" });
    fireEvent.click(screen.getByRole("radio", { name: "One at a time" }));
    await waitFor(() => expect(shown()).toBe(id(2)));
    expect(window.localStorage.getItem("immichmerge.orientationLayout")).toBe("single");
    expect(screen.getByRole("button", { name: "Turn 180° clockwise (key 3)" }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.queryByRole("button", { name: "Select visible" })).toBeNull();
    expect(screen.queryByRole("button", { name: /selected$/ })).toBeNull();
    expect(screen.getByRole("button", { name: "Apply 0 accepted" })).toBeTruthy();
    key("Escape");
    key("ArrowRight");
    await waitFor(() => expect(shown()).toBe(id(3)));
    fireEvent.click(screen.getByRole("radio", { name: "Grid" }));
    await waitFor(() => expect(card(3).getAttribute("tabindex")).toBe("0"));
    expect(card(2).dataset.shownTurn).toBe("180");
    expect(card(2).dataset.selected).toBe("true");
  });

  it("shows no photo and says why where there is no suspect", async () => {
    await open([]);
    await waitFor(() => expect(screen.getByTestId("single-empty").textContent).toContain("No suspect matches"));
    expect(arrow("Previous photo").getAttribute("aria-disabled")).toBe("true");
    expect(arrow("Next photo").getAttribute("aria-disabled")).toBe("true");
    expect(off(/^1 is already upright/)).toBe(true);
    key("d");
    key("Enter");
  });

  it("keeps the photo on screen when a read inserts, reorders, or removes cards, and answers that photo", async () => {
    const server = await open(queue(3));
    expect(shown()).toBe(id(1));
    server.queue = [suspect(9), suspect(3), suspect(1), suspect(2)];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("4 suspects"));
    expect(shown()).toBe(id(1));
    server.queue = [suspect(9), suspect(2), suspect(1, { status: "dismissed" })];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("2 suspects"));
    expect(shown()).toBe(id(1));
    key("d");
    await waitFor(() => expect(server.posts).toEqual([{ url: "/api/orientation/dismiss", body: carded(1) }]));
    expect(shown()).toBe(id(2));
  });

  it("sends quick answers each to its own photo before any read lands, skipping and repeating none", async () => {
    const server = await open(queue(4));
    hold(server);
    key("d");
    expect(shown()).toBe(id(2));
    key("2");
    key("Enter");
    expect(shown()).toBe(id(3));
    key("x");
    expect(shown()).toBe(id(4));
    key("d", { repeat: true });
    expect(shown()).toBe(id(4));
    await waitFor(() => expect(server.posts).toHaveLength(2));
    expect(server.posts.map((post) => post.body)).toEqual([carded(1), { ...carded(3), answer: "unclear" }]);
    await waitFor(() => expect(server.turns.held.map((turn) => turn.asset_id)).toEqual([id(2)]));
  });

  it("goes on with a picked turn only once Enter queues it, and not when Remove answer takes it back", async () => {
    await open(queue(2));
    key("Enter");
    expect(shown()).toBe(id(1));
    expect(screen.getByTestId("orientation-note").textContent).toBe("Photo 000001: Pick the upright option first, with 1, 2, 3, or 4.");
    key("2");
    key("Enter");
    expect(shown()).toBe(id(2));
    key("b");
    expect(shown()).toBe(id(1));
    expect(button(/queued/).getAttribute("aria-label")).toBe("Turn 90° queued");
    fireEvent.click(button(/^Remove answer/), { detail: 1 });
    expect(shown()).toBe(id(1));
    expect(button(/^Accept/).getAttribute("aria-disabled")).toBe("true");
  });

  it.each([
    ["counts a dismissal whose answer was lost where the row shows it stored", true],
    ["keeps a lost dismissal's message where the row shows none", false],
  ])("%s", async (_name, stored) => {
    const server = await open(queue(3));
    const real = globalThis.fetch;
    const sent = vi.fn();
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (!url.endsWith("/dismiss")) return real(url, init);
      sent();
      return stored ? real(url, init).then(PROXY_REPLIES[0][1]) : Promise.resolve(PROXY_REPLIES[0][1]());
    });
    key("d");
    await waitFor(() => expect(sent).toHaveBeenCalled());
    if (stored) {
      await waitFor(() => expect(screen.getByTestId("answer-progress").textContent).toContain("1 of 3 answered"));
      await waitFor(() => expect(screen.queryByTestId("unsaved")).toBeNull());
      expect(server.queue[0].status).toBe("dismissed");
    } else {
      await waitFor(() => expect(screen.getByTestId("unsaved").textContent).toContain("Photo 000001: Not known to be saved: something between this page and the tool answered HTTP 504."));
      expect(server.queue[0].status).toBe("pending");
    }
  });

  it("stays on its photo when a dismiss fails, names the failed one, and offers it first after the next answer", async () => {
    const server = await open(queue(3));
    const real = globalThis.fetch;
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) =>
        url.endsWith("/dismiss") ? Promise.resolve({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve('{"detail":"Immich is away"}') }) : real(url, init),
      ),
    );
    key("d");
    expect(shown()).toBe(id(2));
    await waitFor(() => expect(screen.getByTestId("unsaved").textContent).toContain("Photo 000001 was not saved. Dismiss failed: Immich is away"));
    expect(shown()).toBe(id(2));
    expect(screen.queryByTestId("orientation-note")).toBeNull();
    vi.stubGlobal("fetch", real);
    key("2");
    key("Enter");
    expect(shown()).toBe(id(1));
    expect(screen.getByTestId("answer-error").textContent).toBe("Dismiss failed: Immich is away");
    expect(server.posts).toEqual([]);
    // Stepping off the photo says the error was seen.
    key("ArrowRight");
    expect(shown()).toBe(id(3));
    expect(screen.queryByTestId("unsaved")).toBeNull();
  });

  it("stays on its photo when an accept fails, and shows the failed one at a press", async () => {
    await open(queue(3));
    const real = globalThis.fetch;
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) =>
        init?.method !== undefined && url.includes("/turns") ? Promise.resolve({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve('{"detail":"The store is busy"}') }) : real(url, init),
      ),
    );
    key("2");
    key("Enter");
    expect(shown()).toBe(id(2));
    await waitFor(() => expect(screen.getByTestId("unsaved").textContent).toContain("Photo 000001 was not saved. Saving the turn failed: The store is busy"));
    expect(shown()).toBe(id(2));
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    expect(shown()).toBe(id(1));
    expect(screen.getByTestId("answer-error").textContent).toBe("Saving the turn failed: The store is busy");
    expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted");
  });

  it("reaches a dismissed photo with Previous, removes its answer, takes a turn, and returns to where it was", async () => {
    const server = await open(queue(3));
    key("d");
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("2 suspects"));
    expect(shown()).toBe(id(2));
    expect(progress()).toContain("1 of 3 answered, 2 left");
    fireEvent.click(arrow("Previous photo"));
    expect(shown()).toBe(id(1));
    expect(photo()!.dataset.status).toBe("dismissed");
    expect(off(/^Accept/)).toBe(true);
    fireEvent.click(button(/^Remove answer/), { detail: 1 });
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("3 suspects"));
    await waitFor(() => expect(button(/^Accept/)).toBeTruthy());
    expect(shown()).toBe(id(1));
    expect(progress()).toContain("0 of 3 answered, 3 left");
    key("3");
    key("Enter");
    expect(shown()).toBe(id(2));
    expect(server.posts.map((post) => post.url)).toEqual(["/api/orientation/dismiss", "/api/orientation/restore"]);
  });

  it("says nothing is left after the last answer, without going back to an answered one", async () => {
    await open(queue(2));
    key("2");
    key("Enter");
    key("d");
    await waitFor(() => expect(screen.getByTestId("single-empty").textContent).toBe("Nothing is left to answer."));
    expect(photo()).toBeNull();
    expect(progress()).toContain("2 of 2 answered, 0 left");
    expect(arrow("Next photo").getAttribute("aria-disabled")).toBe("true");
    key("b");
    expect(shown()).toBe(id(2));
  });

  it("records nothing on Next, and shows the photo it passed again before the list ends", async () => {
    const server = await open(queue(2));
    key("ArrowRight");
    expect(shown()).toBe(id(2));
    key("2");
    key("Enter");
    expect(shown()).toBe(id(1));
    expect(arrow("Next photo").getAttribute("aria-disabled")).toBe("true");
    expect(server.posts).toEqual([]);
  });

  it("reads the next page of the listing when Next or an answer needs it", async () => {
    window.localStorage.setItem("immichmerge.orientationLayout", "single");
    const server = serve(queue(101, { status: "dismissed" }));
    render(<Harness />);
    await waitFor(() => expect(screen.getByTestId("single-empty").textContent).toContain("No suspect matches"));
    fireEvent.click(screen.getByRole("radio", { name: /^Dismissed/ }));
    await waitFor(() => expect(shown()).toBe(id(1)));
    for (let step = 0; step < 100; step += 1) key("ArrowRight");
    await waitFor(() => expect(shown()).toBe(id(101)));
    expect(progress()).toBe("Photo 101 of 101");
    expect(server.gets.some((url) => url.searchParams.get("offset") === "100")).toBe(true);
  });

  it("starts at the top of another filter, and says the place rather than the progress there", async () => {
    await open([suspect(1), suspect(2, { status: "dismissed" }), suspect(3)]);
    key("ArrowRight");
    expect(shown()).toBe(id(3));
    fireEvent.click(screen.getByRole("radio", { name: /^All 3/, checked: false }));
    await waitFor(() => expect(progress()).toBe("Photo 1 of 3"));
    expect(shown()).toBe(id(1));
    expect(arrow("Previous photo").getAttribute("aria-disabled")).toBe("true");
  });

  it("switches to one turn alone, showing the proposed turn, and picks in place", async () => {
    await open(queue(1, { proposed_turn: 180 }));
    expect(screen.getAllByTestId("turn-tile")).toHaveLength(4);
    const angle = () => screen.getAllByTestId("turn-tile").map((tile) => tile.dataset.angle);
    key("f");
    expect(angle()).toEqual(["180"]);
    key("2");
    expect(angle()).toEqual(["90"]);
    expect(screen.getByTestId("turn-tile").getAttribute("aria-pressed")).toBe("true");
    key("1");
    expect(angle()).toEqual(["0"]);
    key("f");
    expect(angle()).toEqual(["0", "90", "180", "270"]);
  });

  it("zooms every turn together, pans with the arrows while zoomed, and does nothing on Space", async () => {
    const server = await open(queue(2, { edits: [{ action: "rotate", parameters: { angle: 90 } }] }));
    const scales = () => screen.getAllByTestId("turn-tile").map((tile) => tile.dataset.scale);
    key(" ");
    key("z");
    expect(scales()).toEqual(["3.00", "3.00", "3.00", "3.00"]);
    key("ArrowRight");
    expect(shown()).toBe(id(1));
    key("z");
    expect(scales()).toEqual(["1.00", "1.00", "1.00", "1.00"]);
    expect(server.posts).toEqual([]);
    const preview = screen.getByTestId("single-photo").querySelector("img")!;
    expect(preview.getAttribute("src")).toContain("size=preview&edited=true");
  });

  it("draws a photo with no recorded size by its preview's own size", async () => {
    await open(queue(1, { width: 0, height: 0 }));
    const image = () => screen.getAllByTestId("turn-tile")[1].querySelector("img")!;
    const size = () => [parseFloat(image().style.width), parseFloat(image().style.height)];
    expect(size()[0]).toBe(size()[1]);
    sizeImage(image(), 800, 400);
    const [width, height] = size();
    expect(width).toBeCloseTo(height * 2);
    // Turned a quarter, the long side lies along the tile's height.
    expect(width).toBeCloseTo(900);
  });

  it("answers nothing until the picture has loaded, by key or by click, and then answers once", async () => {
    const server = await open(queue(2));
    const tile = () => screen.getByRole("button", { name: "Turn 90° clockwise (key 2)" });
    for (const name of ["2", "Enter", "d", "x"]) press(name);
    fireEvent.click(button(/^1 is already upright/));
    fireEvent.click(button(/^Can't tell/));
    fireEvent.click(tile());
    expect(tile().getAttribute("aria-pressed")).toBe("false");
    expect(screen.getByTestId("orientation-note").textContent).toBe("Wait for the picture to load");
    expect(off(/^1 is already upright/)).toBe(true);
    expect(button(/^1 is already upright/).disabled).toBe(false);
    expect(button(/^1 is already upright/).title).toBe("Wait for the picture to load");
    expect(server.posts).toEqual([]);
    expect(shown()).toBe(id(1));
    load();
    expect(off(/^1 is already upright/)).toBe(false);
    fireEvent.click(button(/^1 is already upright/));
    await waitFor(() => expect(server.posts).toEqual([{ url: "/api/orientation/dismiss", body: carded(1) }]));
    expect(shown()).toBe(id(2));
    expect(off(/^1 is already upright/)).toBe(true);
    press("d");
    expect(shown()).toBe(id(2));
  });

  it("takes no answer for a picture that failed to load, and lets Next pass it", async () => {
    const server = await open(queue(2));
    fireEvent.error(screen.getAllByTestId("turn-tile")[0].querySelector("img")!);
    expect(screen.getAllByRole("alert")[0].textContent).toBe("This picture could not be loaded, so it cannot be answered here.");
    press("2");
    press("d");
    press("x");
    expect(off(/^1 is already upright/)).toBe(true);
    expect(server.posts).toEqual([]);
    press("ArrowRight");
    expect(shown()).toBe(id(2));
  });

  it("removes a dismissed photo's answer without waiting for its picture", async () => {
    const server = await open(queue(2));
    key("d");
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("1 suspect"));
    press("b");
    expect(shown()).toBe(id(1));
    fireEvent.click(button(/^Remove answer/), { detail: 1 });
    await waitFor(() => expect(server.posts.map((post) => post.url)).toEqual(["/api/orientation/dismiss", "/api/orientation/restore"]));
  });

  const press1 = (element: Element) => fireEvent.click(element, { detail: 1 });
  const tiles = () => screen.getAllByTestId("turn-tile");
  const off2 = () => off(/^1 is already upright/);

  it("takes D in one turn alone only while the unturned picture is shown", async () => {
    const server = await open(queue(2, { proposed_turn: 180 }));
    key("f");
    expect(tiles()[0].dataset.angle).toBe("180");
    key("d");
    expect(off2()).toBe(true);
    expect(button(/^1 is already upright/).title).toBe("Press 1 to see the photo as it is first");
    expect(screen.getByTestId("orientation-note").textContent).toBe("Press 1 to see the photo as it is first");
    press1(button(/^1 is already upright/));
    // Enter takes no turn that is only proposed.
    key("Enter");
    expect(server.posts).toEqual([]);
    expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted");
    expect(shown()).toBe(id(1));
    key("1");
    expect(off2()).toBe(false);
    key("d");
    await waitFor(() => expect(server.posts).toHaveLength(1));
  });

  it("gives the focus back to the view after a pointer's press, and leaves it after a keyboard's", async () => {
    await open(queue(3));
    const view = screen.getByTestId("single-view");
    for (const press of [() => arrow("Next photo"), () => button(/^One turn/), () => button(/^Zoom/), () => screen.getByRole("link", { name: "Open in Immich" })]) {
      act(() => press().focus());
      press1(press());
      expect(document.activeElement).toBe(view);
    }
    act(() => arrow("Previous photo").focus());
    fireEvent.click(arrow("Previous photo"), { detail: 0 });
    expect(document.activeElement).toBe(arrow("Previous photo"));
  });

  it("says that another turn drops an accepted one until it is accepted again", async () => {
    await open(queue(2));
    key("2");
    key("Enter");
    key("b");
    expect(screen.queryByTestId("dropped-turn")).toBeNull();
    key("3");
    expect(screen.getByTestId("dropped-turn").textContent).toBe("The accepted 90° turn is dropped until you accept again");
    key("Enter");
    expect(screen.queryByTestId("dropped-turn")).toBeNull();
  });

  it("tries a failed page read again only at the user's press, and lets Previous work", async () => {
    await open(queue(101));
    const real = globalThis.fetch;
    let reads = 0;
    let away = true;
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        if (!url.includes("offset=100")) return real(url, init);
        reads += 1;
        return away ? Promise.resolve({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve('{"detail":"Immich is away"}') }) : real(url, init);
      }),
    );
    for (let step = 0; step < 99; step += 1) key("ArrowRight");
    await waitFor(() => expect(shown()).toBe(id(100)));
    await waitFor(() => expect(reads).toBeGreaterThan(0));
    key("ArrowRight");
    await waitFor(() => expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy());
    const before = reads;
    await act(() => new Promise((resolve) => setTimeout(resolve, 100)));
    expect(reads).toBe(before);
    expect(arrow("Previous photo").getAttribute("aria-disabled")).toBe("false");
    key("b");
    expect(shown()).toBe(id(100));
    key("ArrowRight");
    away = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(shown()).toBe(id(101)));
  });

  it("goes to the next listed photo after an answer under another filter, and stays on a restored one", async () => {
    await open(queue(1));
    const server = serve(queue(4, { status: "dismissed" }));
    fireEvent.click(screen.getByRole("radio", { name: /^Dismissed/ }));
    await waitFor(() => expect(shown()).toBe(id(1)));
    fireEvent.click(button(/^Remove answer/), { detail: 1 });
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("3 suspects"));
    expect(shown()).toBe(id(1));
    await waitFor(() => expect(button(/^Accept/)).toBeTruthy());
    key("2");
    key("Enter");
    await waitFor(() => expect(shown()).toBe(id(2)));
    expect(server.posts.map((post) => post.url)).toEqual(["/api/orientation/restore"]);
  });

  it("waits again for the picture of a photo whose edits changed", async () => {
    const server = await open(queue(1));
    load();
    expect(off(/^1 is already upright/)).toBe(false);
    server.queue = [suspect(1, { edits: [{ action: "rotate", parameters: { angle: 90 } }], edits_fingerprint: "changed" })];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(tiles()[0].querySelector("img")!.getAttribute("src")).toContain("f=changed"));
    expect(off(/^1 is already upright/)).toBe(true);
  });

  it("answers one photo for a double click", async () => {
    const server = await open(queue(3));
    load();
    fireEvent.click(button(/^1 is already upright/), { detail: 1 });
    load();
    fireEvent.click(button(/^1 is already upright/), { detail: 2 });
    expect(shown()).toBe(id(2));
    await waitFor(() => expect(server.posts).toHaveLength(1));
  });

  it("picks the turn a press lands on, and none where the press dragged the photo", async () => {
    await open(queue(1));
    load();
    // jsdom holds no pointer for a fired event, so its capture throws.
    for (const tile of tiles()) tile.setPointerCapture = vi.fn();
    const turn = (name: string) => screen.getByRole("button", { name });
    const half = () => turn("Turn 180° clockwise (key 3)");
    fireEvent.pointerDown(half(), { button: 0, clientX: 10, clientY: 10 });
    fireEvent.pointerUp(half(), { clientX: 60, clientY: 10 });
    fireEvent.click(half(), { detail: 1, clientX: 60, clientY: 10 });
    expect(half().getAttribute("aria-pressed")).toBe("false");
    fireEvent.pointerDown(half(), { button: 0, clientX: 10, clientY: 10 });
    fireEvent.click(half(), { detail: 1, clientX: 11, clientY: 10 });
    expect(half().getAttribute("aria-pressed")).toBe("true");
  });

  it("keeps its photo through the grid where the focus there is not moved", async () => {
    await open(queue(3));
    key("d");
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("2 suspects"));
    key("b");
    expect(shown()).toBe(id(1));
    fireEvent.click(screen.getByRole("radio", { name: "Grid" }));
    await waitFor(() => expect(card(2)).toBeTruthy());
    fireEvent.click(screen.getByRole("radio", { name: "One at a time" }));
    expect(shown()).toBe(id(1));
  });

  it("shows an unpair on the photo it holds", async () => {
    window.localStorage.setItem("immichmerge.orientationLayout", "single");
    serve([suspect(1, { status: "partner fixed", pair_asset_id: id(2), paired: true })]);
    render(<Harness />);
    fireEvent.click(screen.getByRole("radio", { name: /^Partner fixed/ }));
    await waitFor(() => expect(photo()?.dataset.status).toBe("partner fixed"));
    fireEvent.click(button(/^Unpair/));
    await waitFor(() => expect(photo()?.dataset.status).toBe("pending"));
  });

  it("shows an answered unpair on the photo it holds where its row cannot be read", async () => {
    window.localStorage.setItem("immichmerge.orientationLayout", "single");
    serve([suspect(1, { status: "partner fixed", pair_asset_id: id(2), paired: true })]);
    const app = globalThis.fetch;
    // The read of the row fails, while the queue under the filter is read and no longer lists the photo.
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) =>
      /[?&]status=(pending|dismissed)\b/.test(url) ? Promise.resolve({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve('{"detail":"The database is away"}') }) : app(url, init),
    );
    render(<Harness />);
    fireEvent.click(screen.getByRole("radio", { name: /^Partner fixed/ }));
    await waitFor(() => expect(photo()?.dataset.status).toBe("partner fixed"));
    fireEvent.click(button(/^Unpair/));
    await waitFor(() => expect(screen.getByTestId("orientation-note").textContent).toBe("Photo 000001: Unpaired."));
    expect(photo()?.dataset.status).toBe("pending");
    expect(screen.queryByRole("button", { name: /^Unpair/ })).toBeNull();
  });

  describe("after a live run", () => {
    const applied = (n: number, outcome: string, kind: "apply" | "undo"): OrientationRun =>
      ({
        run_id: "run-1",
        journal_id: 1,
        kind,
        state: "done",
        mode: "live",
        started_at: "2026-01-01T00:00:00+00:00",
        finished_at: "2026-01-01T00:00:01+00:00",
        totals: { assets: 1 },
        items: [{ asset_id: id(n), turn: 90, edits_fingerprint: suspect(n).edits_fingerprint, outcome, detail: null }],
      }) as unknown as OrientationRun;

    function Runs({ n, outcome, kind }: { n: number; outcome: string; kind: "apply" | "undo" }) {
      const session = useOrientationSession();
      const [here, setHere] = useState(true);
      return (
        <>
          <button type="button" onClick={() => session.setRun(applied(n, outcome, kind))}>
            end run
          </button>
          <button type="button" onClick={() => setHere((previous) => !previous)}>
            other tab
          </button>
          {here && <OrientationPage session={session} externalUrl={null} status={null} onApply={() => {}} onUndo={() => {}} confirming={false} />}
        </>
      );
    }

    async function start(n: number, outcome = "verified", kind: "apply" | "undo" = "apply") {
      window.localStorage.setItem("immichmerge.orientationLayout", "single");
      const server = serve(queue(4));
      render(<Runs n={n} outcome={outcome} kind={kind} />);
      await waitFor(() => expect(shown()).toBe(id(1)));
      return server;
    }

    const endRun = () => fireEvent.click(screen.getByRole("button", { name: "end run" }));

    it("says no removal after an apply spends a turn whose removal had failed", async () => {
      const server = await start(1);
      key("2");
      key("Enter");
      await waitFor(() => expect(server.turns.held).toHaveLength(1));
      key("b");
      const real = globalThis.fetch;
      vi.stubGlobal("fetch", (url: string, init?: RequestInit) =>
        url.endsWith("/turns/remove") ? Promise.resolve({ headers: FROM_APP, ok: false, status: 502, json: () => Promise.resolve({ detail: "Lost" }), text: () => Promise.resolve('{"detail":"Lost"}') }) : real(url, init),
      );
      fireEvent.click(screen.getByRole("button", { name: "Remove answer" }));
      await screen.findByTestId("turns-failed");
      server.queue = server.queue.filter((item) => item.asset_id !== id(1));
      server.turns.held.length = 0;
      endRun();
      await waitFor(() => expect(screen.getByTestId("ran-status")).toBeTruthy());
      await waitFor(() => expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted"));
      expect(screen.queryByText(/Its answer is removed/)).toBeNull();
    });

    it("keeps the photo on screen, fixed and taking no answer, until the user moves on", async () => {
      const server = await start(2);
      key("2");
      key("Enter");
      expect(shown()).toBe(id(2));
      key("ArrowRight");
      expect(shown()).toBe(id(3));
      key("b");
      server.queue = server.queue.filter((item) => item.asset_id !== id(2));
      endRun();
      await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("3 suspects"));
      expect(shown()).toBe(id(2));
      expect(screen.getByTestId("ran-status").textContent).toBe("The run that just ended fixed this photo");
      load();
      for (const name of [/^Accept/, /^1 is already upright/, /^Can't tell/]) expect(off(name)).toBe(true);
      for (const pressed of ["1", "3", "Enter", "d", "x"]) key(pressed);
      expect(screen.getByTestId("orientation-note").textContent).toBe("It takes no answer now. Press Right for another photo.");
      expect(shown()).toBe(id(2));
      expect(server.posts).toEqual([]);
      // The turn the run applied, on the picture from before it.
      key("f");
      expect(tiles()[0].dataset.angle).toBe("90");
      key("f");
      // Right comes back the way Previous went, so none is passed over.
      key("ArrowRight");
      expect(shown()).toBe(id(3));
      key("b");
      expect(shown()).toBe(id(1));
      expect(arrow("Previous photo").getAttribute("aria-disabled")).toBe("true");
    });

    it("shows the fixed picture unturned where the read lists it with its new edits", async () => {
      const server = await start(1);
      fireEvent.click(within(screen.getByRole("radiogroup", { name: "Status" })).getByRole("radio", { name: /^All/ }));
      await waitFor(() => expect(shown()).toBe(id(1)));
      key("2");
      server.queue = [suspect(1, { status: "fixed", edits_fingerprint: "turned" }), ...server.queue.slice(1)];
      endRun();
      await waitFor(() => expect(tiles()[0].querySelector("img")!.getAttribute("src")).toContain("f=turned"));
      key("f");
      expect(tiles()[0].dataset.angle).toBe("0");
      load();
      for (const pressed of ["1", "Enter", "d", "x"]) key(pressed);
      expect(server.posts).toEqual([]);
    });

    it("takes no answer on a photo the run included and did not fix, and says what happened", async () => {
      const server = await start(1, "mismatch");
      fireEvent.click(screen.getByRole("button", { name: "end run" }));
      await waitFor(() => expect(screen.getByTestId("ran-status").textContent).toBe("The run that just ended, for this photo: Immich holds other edits"));
      load();
      for (const pressed of ["1", "2", "Enter", "d", "x"]) key(pressed);
      expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted");
      expect(server.posts).toEqual([]);
    });

    it.each([
      ["not attempted", "The run that just ended, for this photo: Not attempted"],
      ["verified", "The run that just ended undid this photo's fix"],
    ])("says what an undo did to the photo it ended on, where the outcome is %s", async (outcome, text) => {
      await start(1, outcome, "undo");
      fireEvent.click(screen.getByRole("button", { name: "end run" }));
      await waitFor(() => expect(screen.getByTestId("ran-status").textContent).toBe(text));
    });

    it("waits for a read that succeeded after the run, however many fail", async () => {
      const server = await start(1);
      const real = globalThis.fetch;
      let away = true;
      let reads = 0;
      vi.stubGlobal(
        "fetch",
        vi.fn((url: string, init?: RequestInit) => {
          if (!away || !url.includes("/suspects?")) return real(url, init);
          reads += 1;
          return Promise.resolve({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve('{"detail":"Immich is away"}') });
        }),
      );
      server.queue = server.queue.slice(1);
      endRun();
      await waitFor(() => expect(reads).toBe(1));
      key("ArrowRight");
      const retry = await screen.findByRole("button", { name: "Retry" });
      fireEvent.click(retry);
      await waitFor(() => expect(reads).toBe(2));
      await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
      expect(photo()).toBeNull();
      expect(screen.getByTestId("single-empty").textContent).toContain("could not be read");
      away = false;
      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
      await waitFor(() => expect(shown()).toBe(id(2)));
    });

    it("still shows photos after a visit to another tab", async () => {
      const server = await start(1);
      server.queue = server.queue.slice(1);
      fireEvent.click(screen.getByRole("button", { name: "end run" }));
      await waitFor(() => expect(screen.getByTestId("ran-status")).toBeTruthy());
      fireEvent.click(screen.getByRole("button", { name: "other tab" }));
      fireEvent.click(screen.getByRole("button", { name: "other tab" }));
      await waitFor(() => expect(shown()).toBe(id(1)));
      key("ArrowRight");
      await waitFor(() => expect(shown()).toBe(id(2)));
    });
  });

  it("shows no new photo by itself once nothing was left, whatever a later read lists", async () => {
    const server = await open(queue(1));
    key("d");
    await waitFor(() => expect(screen.getByTestId("single-empty").textContent).toBe("Nothing is left to answer."));
    server.queue = [...server.queue, suspect(2)];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByTestId("single-empty").textContent).toBe("There is another suspect now: Next shows it."));
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(photo()).toBeNull();
    key("ArrowRight");
    expect(shown()).toBe(id(2));
  });

  it("keeps an answer that fails under another filter than it was sent under out of that one's walk", async () => {
    await open(queue(2));
    const real = globalThis.fetch;
    let fail = () => {};
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) =>
        url.endsWith("/dismiss")
          ? new Promise((resolve) => {
              fail = () => resolve({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve('{"detail":"Immich is away"}') });
            })
          : real(url, init),
      ),
    );
    key("d");
    fireEvent.click(screen.getByRole("radio", { name: /^All \d/, checked: false }));
    await waitFor(() => expect(shown()).toBe(id(1)));
    await act(async () => fail());
    await waitFor(() => expect(failureText()).toBe("Photo 000001: Dismiss failed: Immich is away"));
    expect(screen.queryByTestId("answer-error")).toBeNull();
    expect(screen.queryByTestId("unsaved")).toBeNull();
  });

  it("still tells a grid dismiss that failed after another tab was visited", async () => {
    serve(queue(2));
    const real = globalThis.fetch;
    let fail = () => {};
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) =>
        url.endsWith("/dismiss")
          ? new Promise((resolve) => {
              fail = () => resolve({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve('{"detail":"Immich is away"}') });
            })
          : real(url, init),
      ),
    );
    function Tabs() {
      const session = useOrientationSession();
      const [here, setHere] = useState(true);
      return (
        <>
          <button type="button" onClick={() => setHere((previous) => !previous)}>
            other tab
          </button>
          {here && <OrientationPage session={session} externalUrl={null} status={null} onApply={() => {}} onUndo={() => {}} confirming={false} />}
        </>
      );
    }
    render(<Tabs />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    fireEvent.keyDown(card(1), { key: "d" });
    await act(() => new Promise((resolve) => setTimeout(resolve, 5)));
    fireEvent.click(screen.getByRole("button", { name: "other tab" }));
    await act(async () => fail());
    fireEvent.click(screen.getByRole("button", { name: "other tab" }));
    await screen.findByTestId("answer-failure");
    expect(failureText()).toBe("Photo 000001: Dismiss failed: Immich is away");
  });

  it.each([
    ["the filter is changed after a visit to another tab", () => fireEvent.click(within(screen.getByRole("radiogroup", { name: "Status" })).getByRole("radio", { name: /^All/ }))],
    ["the layout is changed after a visit to another tab", () => fireEvent.click(screen.getByRole("radio", { name: "Grid" }))],
  ])("tells a dismiss that fails after %s", async (_, change) => {
    const fail = await heldDismiss();
    fireEvent.click(screen.getByRole("button", { name: "toggle" }));
    fireEvent.click(screen.getByRole("button", { name: "toggle" }));
    await waitFor(() => expect(shown()).toBe(id(2)));
    change();
    await act(async () => fail());
    await waitFor(() => expect(failureText()).toBe("Photo 000001: Dismiss failed: Immich is away"));
    expect(screen.queryByTestId("unsaved")).toBeNull();
  });

  it("names a dismiss that fails while another tab is open, on return", async () => {
    const fail = await heldDismiss();
    fireEvent.click(screen.getByRole("button", { name: "toggle" }));
    await act(async () => fail());
    fireEvent.click(screen.getByRole("button", { name: "toggle" }));
    expect((await screen.findByTestId("unsaved")).textContent).toContain("Photo 000001 was not saved. Dismiss failed: Immich is away");
    // The view's own alert tells it, so the page does not tell it twice.
    expect(screen.queryByTestId("answer-failure")).toBeNull();
  });

  it("leaves a dismiss that fails after the return to the photo's own alert", async () => {
    const fail = await heldDismiss();
    fireEvent.click(screen.getByRole("button", { name: "toggle" }));
    fireEvent.click(screen.getByRole("button", { name: "toggle" }));
    await waitFor(() => expect(shown()).toBe(id(2)));
    await act(async () => fail());
    await waitFor(() => expect(screen.getByTestId("unsaved").textContent).toContain("Dismiss failed: Immich is away"));
    expect(screen.queryByTestId("orientation-note")).toBeNull();
  });

  // Answers photo 1 in the one-at-a-time view with a dismiss that fails only once told to.
  async function heldDismiss() {
    window.localStorage.setItem("immichmerge.orientationLayout", "single");
    serve(queue(3));
    const real = globalThis.fetch;
    let fail = () => {};
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) =>
        url.endsWith("/dismiss")
          ? new Promise((resolve) => {
              fail = () => resolve({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve('{"detail":"Immich is away"}') });
            })
          : real(url, init),
      ),
    );
    render(<Toggle />);
    await waitFor(() => expect(photo()).toBeTruthy());
    key("d");
    await act(() => new Promise((resolve) => setTimeout(resolve, 5)));
    return () => fail();
  }

  // The server stores a dismissal as upright and its answer is lost, so the view still shows the photo pending.
  async function lostUpright({ behind = 0, reply: gate = Promise.resolve() }: { behind?: number; reply?: Promise<void> } = {}) {
    const server = await open(queue(3));
    const real = globalThis.fetch;
    const stored = suspect(1, { status: "dismissed", dismiss_answer: "upright" });
    let sent = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        const reply = (status: number, body: unknown) => Promise.resolve({ headers: FROM_APP, ok: status < 300, status, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });
        if (url.endsWith("/dismiss")) {
          sent += 1;
          return sent === 1 ? reply(502, { detail: "Lost" }) : gate.then(() => reply(200, { changed: [], skipped: [{ asset_id: id(1), status: "dismissed" }] }));
        }
        if (url.includes("/suspects?") && url.includes("status=dismissed")) {
          // `behind` others are listed before the stored one.
          const listed = [...Array.from({ length: behind }, (_, n) => suspect(n + 10, { status: "dismissed" })), stored];
          const offset = Number(new URL(url, "http://app.example.invalid").searchParams.get("offset"));
          return reply(200, { total: listed.length, suspects: listed.slice(offset, offset + 100), counts: { source: {}, status: {} } });
        }
        return real(url, init);
      }),
    );
    key("d");
    await waitFor(() => expect(screen.getByTestId("unsaved")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    load();
    expect(shown()).toBe(id(1));
    return server;
  }

  it("stays on a photo dismissed already with another answer, and says which", async () => {
    await lostUpright();
    key("x");
    expect(shown()).toBe(id(1));
    await waitFor(() => expect(screen.getByTestId("answer-error").textContent).toBe("Not changed: it was already dismissed as already upright. Pick a picture to change the answer."));
    expect(shown()).toBe(id(1));
    expect(screen.getByTestId("suspect-status")).toBeTruthy();
    expect(button(/Enter$/).title).toBe("Pick a picture to change the answer");
  });

  it("stays on a photo answered again once it is saved, and offers no removal for a moment", async () => {
    const server = await lostUpright();
    // The pending listing no longer holds it once the server has the dismissal.
    server.queue = server.queue.slice(1);
    key("d");
    expect(screen.queryByTestId("saved-status")).toBeNull();
    await waitFor(() => expect(screen.getByTestId("saved-status").textContent).toBe("Saved. Right goes on."));
    expect(shown()).toBe(id(1));
    for (const name of ["x", "Enter", "d"]) {
      key(name);
      expect(screen.getByTestId("orientation-note").textContent).toBe("The answer was only just saved, so it waits a moment");
    }
    expect(screen.queryByRole("button", { name: "Remove answer" })).toBeNull();
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(server.posts).toEqual([]);
    expect(shown()).toBe(id(1));
    await screen.findByRole("button", { name: "Remove answer" }, { timeout: 2000 });
    expect(screen.getByTestId("orientation-note").textContent).toBe("Photo 000001: Dismissed. Previous goes back to it.");
    press1(button(/^Remove answer/));
    await waitFor(() => expect(server.posts).toEqual([{ url: "/api/orientation/restore", body: { asset_ids: [id(1)] } }]));
    await waitFor(() => expect(screen.queryByTestId("saved-status")).toBeNull());
    expect(shown()).toBe(id(1));
  });

  it("goes on from a saved retry to the first photo still unanswered", async () => {
    const server = await open(queue(3));
    const real = globalThis.fetch;
    let sent = 0;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url.endsWith("/dismiss") && sent++ === 0) return Promise.resolve({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve('{"detail":"Lost"}') });
      return real(url, init);
    });
    key("ArrowRight");
    key("d");
    await waitFor(() => expect(screen.getByTestId("unsaved")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    key("d");
    await waitFor(() => expect(server.posts).toHaveLength(1));
    expect(shown()).toBe(id(2));
    await waitFor(() => expect(screen.getByTestId("saved-status")).toBeTruthy());
    key("ArrowRight");
    await waitFor(() => expect(shown()).toBe(id(1)));
  });

  it("forgets the wait once the user leaves a photo answered again", async () => {
    let release = () => {};
    const server = await lostUpright({ reply: new Promise<void>((resolve) => (release = resolve)) });
    server.queue = server.queue.slice(1);
    key("d");
    key("ArrowRight");
    expect(shown()).toBe(id(3));
    await act(async () => release());
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(shown()).toBe(id(3));
    fireEvent.click(arrow("Previous photo"));
    expect(shown()).toBe(id(1));
    expect(photo()!.dataset.status).toBe("dismissed");
    expect(screen.queryByTestId("saved-status")).toBeNull();
  });

  it("finds the same stored answer on a later page of the dismissed photos", async () => {
    await lostUpright({ behind: 100 });
    key("d");
    await waitFor(() => expect(screen.getByTestId("saved-status")).toBeTruthy());
    expect(screen.queryByTestId("answer-error")).toBeNull();
    expect(screen.queryByTestId("unsaved")).toBeNull();
    expect(screen.getByTestId("orientation-note").textContent).toBe("Photo 000001: Dismissed. Previous goes back to it.");
  });

  it("gives the focus to the view when a dialog closes, and leaves it in an open one", async () => {
    await open(queue(2));
    const view = screen.getByTestId("single-view");
    const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 5)));
    fireEvent.click(screen.getByRole("button", { name: "Find photos" }));
    const opener = screen.getByRole("button", { name: /smart search/i });
    act(() => opener.focus());
    press1(opener);
    await settle();
    const dialog = screen.getByRole("dialog");
    const preset = within(dialog).getAllByRole("button")[0];
    act(() => preset.focus());
    press1(preset);
    await settle();
    expect(document.activeElement).toBe(preset);
    press1(within(dialog).getByRole("button", { name: "Cancel" }));
    await settle();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(view);
  });

  it("keeps a failed dismiss once a read shows the photo answered, and says what it shows", async () => {
    const server = await open(queue(2));
    fireEvent.click(within(screen.getByRole("radiogroup", { name: "Status" })).getByRole("radio", { name: /^All/ }));
    await waitFor(() => expect(shown()).toBe(id(1)));
    const real = globalThis.fetch;
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) =>
        url.endsWith("/dismiss") ? Promise.resolve({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve('{"detail":"Lost"}') }) : real(url, init),
      ),
    );
    key("d");
    await waitFor(() => expect(screen.getByTestId("unsaved")).toBeTruthy());
    server.queue = [suspect(1, { status: "dismissed", dismiss_answer: "upright" }), suspect(2)];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByTestId("unsaved").textContent).toContain("Dismiss failed: Lost. It shows dismissed now."));
    expect(screen.queryByTestId("orientation-note")).toBeNull();
  });

  it("takes back the alert of a turn the server stored but whose answer was lost", async () => {
    await open(queue(2));
    const real = globalThis.fetch;
    let deliver = () => {};
    vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
      if (init?.method !== "POST" || !url.startsWith("/api/orientation/turns")) return real(url, init);
      await real(url, init);
      await new Promise<void>((resolve) => (deliver = resolve));
      throw new Error("lost");
    });
    key("2");
    key("Enter");
    expect(shown()).toBe(id(2));
    await act(() => new Promise((resolve) => setTimeout(resolve, 5)));
    await act(async () => deliver());
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(screen.queryByTestId("unsaved")).toBeNull();
    expect(screen.queryByTestId("turns-failed")).toBeNull();
    expect(screen.getByTestId("accepted-count").textContent).toBe("1 turn accepted");
  });

  it("takes the alert back at a later read, where the read after the lost answer failed", async () => {
    await open(queue(2));
    const real = globalThis.fetch;
    let away = false;
    vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
      if (!url.startsWith("/api/orientation/turns")) return real(url, init);
      if (init?.method !== "POST") return away ? { headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve('{"detail":"Away"}') } : real(url, init);
      await real(url, init);
      away = true;
      throw new Error("lost");
    });
    key("2");
    key("Enter");
    await waitFor(() => expect(screen.getByTestId("unsaved")).toBeTruthy());
    away = false;
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.queryByTestId("unsaved")).toBeNull());
    expect(screen.getByTestId("accepted-count").textContent).toBe("1 turn accepted");
  });

  it("shows the unturned picture in one turn for a photo answered upright", async () => {
    await open(queue(2, { proposed_turn: 180 }));
    key("d");
    key("b");
    key("f");
    expect(tiles()[0].dataset.angle).toBe("0");
  });

  it("gives the focus to the view after a pointer's press on the page's controls above it", async () => {
    await open(queue(2));
    const view = screen.getByTestId("single-view");
    const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 5)));
    for (const name of ["Refresh", "Find photos"]) {
      const control = screen.getByRole("button", { name });
      act(() => control.focus());
      press1(control);
      await settle();
      expect(document.activeElement).toBe(view);
      act(() => control.focus());
      fireEvent.click(control, { detail: 0 });
      await settle();
      expect(document.activeElement).toBe(control);
    }
    openPanel();
    const opener = screen.getByRole("button", { name: /smart search/i });
    act(() => opener.focus());
    press1(opener);
    await settle();
    expect(document.activeElement).not.toBe(view);
  });

  it("opens the help for this layout's keys", async () => {
    await open(queue(1));
    key("?");
    expect(within(screen.getByRole("dialog", { name: "Keyboard shortcuts" })).getByText("Switch between the four turns and one turn alone")).toBeTruthy();
    key("d");
    expect(shown()).toBe(id(1));
  });

  const dismissal = (n: number) => ({ url: "/api/orientation/dismiss", body: carded(n) });
  const held = (server: ReturnType<typeof serve>) => server.turns.held.map((item) => [item.asset_id, item.turn]);
  const note = () => screen.queryByTestId("orientation-note")?.textContent;
  const next = () => arrow("Next photo");
  const tile = (name: string) => screen.getByRole("button", { name });
  const picked = () => tiles().filter((item) => item.getAttribute("aria-pressed") === "true").map((item) => item.dataset.angle);
  const click = (element: Element, detail = 1) => {
    load();
    fireEvent.click(element, { detail });
  };

  it("marks picture 1 as the current one, and outlines it while the button naming it is pointed at or focused", async () => {
    await open(queue(1));
    expect(within(tiles()[0]).getByTestId("current-mark").textContent).toBe("Current");
    expect(screen.getAllByTestId("current-mark")).toHaveLength(1);
    const upright = button(/^1 is already upright/);
    const outlined = () => screen.queryAllByTestId("named-outline").map((item) => item.closest<HTMLElement>('[data-testid="turn-tile"]')!.dataset.angle);
    expect(outlined()).toEqual([]);
    fireEvent.pointerEnter(upright);
    expect(outlined()).toEqual(["0"]);
    fireEvent.pointerLeave(upright);
    expect(outlined()).toEqual([]);
    act(() => upright.focus());
    expect(outlined()).toEqual(["0"]);
    act(() => upright.blur());
    expect(outlined()).toEqual([]);
  });

  it.each([
    ["no pick", []],
    ["1 picked", ["1"]],
  ])("records the photo as upright on D with %s", async (_, keys) => {
    const server = await open(queue(2));
    for (const name of keys) key(name);
    key("d");
    await waitFor(() => expect(server.posts).toEqual([dismissal(1)]));
    expect(shown()).toBe(id(2));
  });

  it("records nothing on D with a turn picked or accepted, and says what to press", async () => {
    const server = await open(queue(2));
    key("3");
    const upright = () => button(/^1 is already upright/);
    const picked180 = "Turn 180° is picked. Enter accepts it, or pick 1.";
    expect(off(/^1 is already upright/)).toBe(true);
    expect(upright().title).toBe(picked180);
    key("d");
    expect(note()).toBe(picked180);
    click(upright());
    expect(shown()).toBe(id(1));
    key("Enter");
    key("b");
    const accepted = "Turn 180° is accepted. Pick another picture, or use Remove answer.";
    key("d");
    expect(note()).toBe(accepted);
    expect(upright().title).toBe(accepted);
    click(upright());
    expect(shown()).toBe(id(1));
    expect(server.posts).toEqual([]);
    await waitFor(() => expect(held(server)).toEqual([[id(1), 180]]));
  });

  it("goes on with Right and records nothing where no picture is picked", async () => {
    const server = await open(queue(2));
    expect(next().title).toBe("Go to the next photo, recording nothing (Right)");
    key("ArrowRight");
    expect(shown()).toBe(id(2));
    expect(server.posts).toEqual([]);
    expect(server.turns.writes).toEqual([]);
  });

  it.each([
    ["key", () => key("ArrowRight")],
    ["click", () => click(arrow("Next photo"))],
  ])("records the picture picked by a press when going on by %s, with the count and the note", async (_, goOn) => {
    const server = await open(queue(3));
    const release = hold(server);
    let answer = () => {};
    server.postGate = new Promise((resolve) => (answer = resolve));
    click(tile("Turn 180° clockwise (key 3)"));
    expect(next().title).toBe("Accept the 180° turn and go to the next photo (Right)");
    goOn();
    expect(shown()).toBe(id(2));
    expect(note()).toBe("Photo 000001: Turn 180° accepted.");
    expect(progress()).toContain("1 of 3 answered, 2 left");
    click(tile("Current picture (key 1)"));
    expect(next().title).toBe("Keep the photo as is and go to the next photo (Right)");
    goOn();
    expect(shown()).toBe(id(3));
    // The dismissal counts before the server has answered it.
    expect(progress()).toContain("2 of 3 answered, 1 left");
    answer();
    release();
    await waitFor(() => expect(server.posts).toEqual([dismissal(2)]));
    await waitFor(() => expect(note()).toBe("Photo 000002: Dismissed. Previous goes back to it."));
    expect(held(server)).toEqual([[id(1), 180]]);
    expect(progress()).toContain("2 of 3 answered, 1 left");
  });

  it("takes a dismissal back out of the count where the server refuses it", async () => {
    const server = await open(queue(2));
    server.refuse = true;
    key("d");
    expect(progress()).toContain("1 of 2 answered, 1 left");
    await waitFor(() => expect(screen.getByTestId("unsaved")).toBeTruthy());
    expect(progress()).toContain("0 of 2 answered, 2 left");
  });

  it("records an open pick with Next on the last photo", async () => {
    const server = await open(queue(1));
    expect(next().getAttribute("aria-disabled")).toBe("true");
    key("2");
    expect(next().getAttribute("aria-disabled")).toBe("false");
    expect(next().title).toBe("Accept the 90° turn (Right)");
    click(next());
    await waitFor(() => expect(held(server)).toEqual([[id(1), 90]]));
  });

  it("records nothing on Previous, B, or an arrow while zoomed, and keeps the pick", async () => {
    const server = await open(queue(3));
    key("ArrowRight");
    key("2");
    key("z");
    key("ArrowRight");
    expect(shown()).toBe(id(2));
    key("z");
    key("ArrowLeft");
    expect(shown()).toBe(id(1));
    key("ArrowRight");
    click(arrow("Previous photo"));
    key("ArrowRight");
    key("b");
    expect(shown()).toBe(id(1));
    expect(server.turns.writes).toEqual([]);
    key("ArrowRight");
    expect(picked()).toEqual(["90"]);
  });

  it("records at most one photo for a held Right key", async () => {
    const server = await open(queue(3));
    key("2");
    key("ArrowRight");
    key("ArrowRight", { repeat: true });
    key("ArrowRight", { repeat: true });
    expect(shown()).toBe(id(2));
    await waitFor(() => expect(held(server)).toEqual([[id(1), 90]]));
  });

  it("records nothing for the second click of a double click on Next", async () => {
    const server = await open(queue(2));
    key("2");
    click(next(), 2);
    expect(shown()).toBe(id(1));
    expect(server.turns.writes).toEqual([]);
  });

  it("records nothing on Right with the focus outside the view, and stays", async () => {
    const server = await open(queue(2));
    key("2");
    const refresh = screen.getByRole("button", { name: "Refresh" });
    act(() => refresh.focus());
    fireEvent.keyDown(refresh, { key: "ArrowRight" });
    expect(shown()).toBe(id(1));
    expect(server.turns.writes).toEqual([]);
    expect(note()).toBe("Click the picked picture first, then press Right.");
    act(() => screen.getByTestId("single-view").focus());
    expect(note()).toBeUndefined();
  });

  it("does not record a grid pick before its picture has loaded", async () => {
    const server = serve(queue(2));
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    act(() => card(1).focus());
    fireEvent.keyDown(card(1), { key: "2" });
    fireEvent.click(screen.getByRole("radio", { name: "One at a time" }));
    await waitFor(() => expect(shown()).toBe(id(1)));
    act(() => screen.getByTestId("single-view").focus());
    press("ArrowRight");
    expect(shown()).toBe(id(1));
    expect(note()).toBe("Wait for the picture to load");
    expect(server.turns.writes).toEqual([]);
    key("ArrowRight");
    expect(shown()).toBe(id(2));
    await waitFor(() => expect(held(server)).toEqual([[id(1), 90]]));
  });

  it("never records a turn that was taken back, until it is picked again", async () => {
    const server = await open(queue(3));
    key("2");
    key("Enter");
    key("b");
    // Accepted already, so Right only goes on.
    expect(next().title).toBe("Go to the next photo, recording nothing (Right)");
    key("ArrowRight");
    expect(shown()).toBe(id(2));
    await waitFor(() => expect(server.turns.writes).toHaveLength(1));
    key("b");
    fireEvent.click(button(/^Remove answer/), { detail: 1 });
    expect(shown()).toBe(id(1));
    await waitFor(() => expect(server.turns.writes).toHaveLength(2));
    expect(picked()).toEqual([]);
    expect(next().title).toBe("Go to the next photo, recording nothing (Right)");
    key("ArrowRight");
    expect(shown()).toBe(id(2));
    expect(held(server)).toEqual([]);
    expect(server.turns.writes).toHaveLength(2);
    key("b");
    key("2");
    expect(picked()).toEqual(["90"]);
    key("ArrowRight");
    await waitFor(() => expect(held(server)).toEqual([[id(1), 90]]));
  });

  it("never records a turn that a read dropped", async () => {
    const server = await open(queue(3));
    key("2");
    key("Enter");
    await waitFor(() => expect(held(server)).toEqual([[id(1), 90]]));
    key("b");
    server.turns.held = [];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted"));
    expect(picked()).toEqual([]);
    key("ArrowRight");
    expect(server.turns.writes).toHaveLength(1);
    expect(server.posts).toEqual([]);
  });

  it("passes a photo showing a failed answer with Right, recording nothing", async () => {
    const server = await open(queue(3));
    server.turns.refuse = "The store is busy";
    key("2");
    key("Enter");
    await waitFor(() => expect(screen.getByTestId("unsaved")).toBeTruthy());
    expect(note()).toBeUndefined();
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    expect(screen.getByTestId("answer-error")).toBeTruthy();
    expect(next().title).toBe("Go to the next photo, recording nothing (Right)");
    key("ArrowRight");
    expect(shown()).toBe(id(2));
    expect(server.turns.writes).toHaveLength(1);
  });

  it("records a pick made after a failed save, and passes the failed one with the failure still told", async () => {
    const server = await open(queue(3));
    server.turns.refuse = "The store is busy";
    key("2");
    key("Enter");
    await waitFor(() => expect(screen.getByTestId("unsaved")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    server.turns.refuse = null;
    key("4");
    expect(next().title).toBe("Accept the 270° turn and go to the next photo (Right)");
    key("ArrowRight");
    await waitFor(() => expect(held(server)).toEqual([[id(1), 270]]));
    expect(shown()).toBe(id(2));
  });

  it("promises no next photo where a dismissal tried again keeps the view", async () => {
    const server = await open(queue(2));
    server.refuse = true;
    key("d");
    await waitFor(() => expect(screen.getByTestId("unsaved")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    key("1");
    expect(next().title).toBe("Keep the photo as is (Right)");
  });

  it("says a failed pick was not saved once Right passes it", async () => {
    const server = await open(queue(3));
    server.turns.refuse = "The store is busy";
    key("2");
    key("Enter");
    await waitFor(() => expect(screen.getByTestId("unsaved")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    key("ArrowRight");
    expect(shown()).toBe(id(2));
    expect(screen.getByTestId("turns-failed").textContent).toContain("The turn of Photo 000001 could not be saved");
  });

  it("counts a taken-back turn as no pick, so Enter accepts nothing until it is picked again", async () => {
    const server = await open(queue(2));
    key("2");
    key("Enter");
    key("b");
    click(button(/^Remove answer/));
    await waitFor(() => expect(server.turns.writes).toHaveLength(2));
    const accept = () => button(/^Accept/);
    expect(accept().textContent).toBe("AcceptEnter");
    expect(accept().getAttribute("aria-disabled")).toBe("true");
    expect(screen.getByTestId("accept-status").textContent).toBe("Pick the upright option");
    key("Enter");
    click(accept());
    expect(shown()).toBe(id(1));
    expect(server.turns.writes).toHaveLength(2);
    click(tile("Turn 90° clockwise (key 2)"));
    key("Enter");
    await waitFor(() => expect(held(server)).toEqual([[id(1), 90]]));
  });

  it.each([
    ["Clear", async () => fireEvent.click(screen.getByRole("button", { name: "Clear" }))],
    [
      "a read that drops it",
      async (server: ReturnType<typeof serve>) => {
        await waitFor(() => expect(held(server)).toHaveLength(1));
        server.turns.held = [];
        fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
      },
    ],
  ])("withdraws the accepted note after %s", async (_, undo) => {
    const server = await open(queue(2));
    key("3");
    key("ArrowRight");
    expect(note()).toBe("Photo 000001: Turn 180° accepted.");
    await undo(server);
    await waitFor(() => expect(note()).toBeUndefined());
  });

  it("withdraws the accepted note where the save fails after a filter change", async () => {
    const server = await open(queue(2));
    server.turns.refuse = "away";
    let release = () => {};
    server.turns.gate = new Promise((resolve) => (release = resolve));
    key("2");
    key("ArrowRight");
    expect(note()).toBe("Photo 000001: Turn 90° accepted.");
    fireEvent.click(screen.getByRole("radio", { name: /^All/ }));
    release();
    await waitFor(() => expect(screen.getByTestId("turns-failed")).toBeTruthy());
    expect(note()).toBeUndefined();
  });
});

describe("the Find photos panel", () => {
  const toggle = () => screen.getByRole("button", { name: "Find photos" });
  const expanded = () => toggle().getAttribute("aria-expanded");
  const running = { ...ROTATION_IDLE, run: "1", state: "running", phase: "library", done: 5, total: 10 };
  const listed = () => waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toMatch(/^\d+ suspects?$/));
  const wait = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

  it("is closed while a suspect waits, and open while none does", async () => {
    serve([suspect(1)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    expect(expanded()).toBe("false");
    expect(screen.queryByRole("button", { name: "Scan duplicates" })).toBeNull();
    cleanup();

    serve([suspect(1, { status: "dismissed" })]);
    render(<Harness />);
    await listed();
    expect(expanded()).toBe("true");
    expect(screen.getByRole("button", { name: "Scan duplicates" })).toBeTruthy();
  });

  it("opens for the link that asks for it", async () => {
    window.location.hash = "#/orientation?find";
    try {
      serve([suspect(1)]);
      render(<Harness />);
      await waitFor(() => expect(card(1)).toBeTruthy());
      expect(expanded()).toBe("true");
    } finally {
      window.location.hash = "";
    }
  });

  it("opens for that link followed while the tab is already open", async () => {
    window.location.hash = "#/orientation";
    try {
      serve([suspect(1)]);
      render(<Harness />);
      await waitFor(() => expect(card(1)).toBeTruthy());
      expect(expanded()).toBe("false");
      window.location.hash = "#/orientation?find";
      await waitFor(() => expect(expanded()).toBe("true"));
    } finally {
      window.location.hash = "";
    }
  });

  it("keeps the user's press over a later read and a layout change", async () => {
    const server = serve([suspect(1), suspect(2)]);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    fireEvent.click(toggle());
    fireEvent.click(screen.getByRole("radio", { name: "One at a time" }));
    expect(expanded()).toBe("true");
    fireEvent.click(toggle());
    server.queue = [suspect(1, { status: "dismissed" })];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("0 suspects"));
    fireEvent.click(screen.getByRole("radio", { name: "Grid" }));
    expect(expanded()).toBe("false");
  });

  it("shows a running scan and a failed one while closed, and reads the queue once when it ends", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const server = serve([suspect(1)]);
      server.rotation = running;
      render(<Harness />);
      await waitFor(() => expect(screen.getByTestId("find-running").textContent).toContain("Rotation model"));
      expect(expanded()).toBe("false");
      expect(screen.getByTestId("find-status").textContent).toBe("Running: Rotation model");
      await waitFor(() => expect(card(1)).toBeTruthy());

      const reads = server.gets.length;
      server.rotation = { ...ROTATION_IDLE, run: "1", state: "failed", error: "The rotation model failed" };
      await wait(SCAN_POLL_MS);
      await waitFor(() => expect(screen.getByTestId("find-failure").textContent).toContain("The rotation model failed"));
      expect(screen.queryByTestId("find-running")).toBeNull();
      expect(screen.getByTestId("find-status").textContent).toBe("Ended: Rotation model");
      expect(server.gets).toHaveLength(reads + 1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("reads the rotation scan at the running pace while the schedule runs, since it may start it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const server = serve([suspect(1)]);
      server.schedule = { ...IDLE_SCHEDULE, running: true };
      render(<Harness />);
      await waitFor(() => expect(screen.getByTestId("find-running").textContent).toContain("Automatic scans"));
      server.rotation = { ...ROTATION_IDLE, run: "1", state: "running", phase: "library", done: 5, total: 10, started_by: "schedule" };
      await wait(SCAN_POLL_MS * 2);
      await waitFor(() => expect(screen.getByTestId("find-status").textContent).toContain("Rotation model"));
    } finally {
      vi.useRealTimers();
    }
  });

  it("makes the other rows read at once when one of them starts a scan", async () => {
    const server = serve([suspect(1)]);
    const real = globalThis.fetch;
    let scheduleReads = 0;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url === "/api/orientation/schedule") scheduleReads += 1;
      if (url === "/api/orientation/rotation" && init?.method === "POST") {
        server.rotation = running;
        return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(running), text: () => Promise.resolve(JSON.stringify(running)) });
      }
      return real(url, init);
    });
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    await waitFor(() => expect(scheduleReads).toBe(1));
    fireEvent.click(toggle());
    fireEvent.click(screen.getByRole("button", { name: "Start rotation scan" }));
    await waitFor(() => expect(scheduleReads).toBeGreaterThan(1));
  });
});

describe("the Filters menu", () => {
  const button = () => screen.getByRole("button", { name: /^Filters/ });
  const dialog = () => screen.queryByRole("dialog", { name: "Filters" });

  async function open(queue: Suspect[]) {
    const server = serve(queue);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    return server;
  }

  it("takes the focus, holds off the page's keys, and gives the focus back on Esc", async () => {
    const server = await open([suspect(1)]);
    act(() => button().focus());
    fireEvent.click(button());
    expect(dialog()!.contains(document.activeElement)).toBe(true);
    fireEvent.keyDown(document.activeElement!, { key: "d" });
    fireEvent.keyDown(document.activeElement!, { key: "?" });
    expect(screen.queryByRole("dialog", { name: "Keyboard shortcuts" })).toBeNull();
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    expect(dialog()).toBeNull();
    expect(document.activeElement).toBe(button());
    expect(server.posts).toEqual([]);
  });

  it("names the filters set beside the count, keeps its own label, and clears them all with one press", async () => {
    await open([suspect(1, { source: "rotation", face_count: 0 }), suspect(2, { source: "search" })]);
    expect(button().textContent).toBe("Filters");
    filterBy(/^Rotation model/);
    await waitFor(() => expect(screen.getByRole("button", { name: "Clear the filter: Rotation model" })).toBeTruthy());
    expect(button().textContent).toBe("Filters");
    openFilters();
    fireEvent.click(screen.getByRole("radio", { name: "None" }));
    expect(screen.getAllByRole("button", { name: /^Clear the filter:/ })).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(screen.queryByTestId("filter-chips")).toBeNull();
  });

  it("offers the removed CLIP scan's source last, and only while a card still has it", async () => {
    await open([suspect(1, { source: "search" })]);
    const sources = () => within(within(openFilters()).getByRole("radiogroup", { name: "Source" })).getAllByRole("radio").map((radio) => radio.closest("label")!.textContent);
    expect(sources().join()).not.toContain("CLIP");
    cleanup();
    await open([suspect(1, { source: "search" }), suspect(2, { source: "clip" })]);
    expect(sources().at(-1)).toBe("CLIP scan (removed) 1");
    fireEvent.click(screen.getByRole("radio", { name: "CLIP scan (removed) 1" }));
    closeFilters();
    expect(screen.getByRole("button", { name: "Clear the filter: CLIP scan (removed)" })).toBeTruthy();
    await waitFor(() => expect(card(1)).toBeNull());
    expect(within(card(2)).getByText("CLIP scan (removed)")).toBeTruthy();
  });
});

describe("the apply bar, card size, and messages", () => {
  const bar = () => screen.getByTestId("accepted-bar");
  const messages = () => screen.queryAllByTestId("answer-failure");

  async function open(queue: Suspect[]) {
    const server = serve(queue);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    return server;
  }

  it("shows the bar only with a selected card or an accepted turn, and leaves the focus on a card when it goes", async () => {
    await open([suspect(1)]);
    expect(bar().hidden).toBe(true);
    press(1, " ");
    expect(bar().hidden).toBe(false);
    const clear = screen.getByRole("button", { name: "Clear selection" });
    act(() => clear.focus());
    fireEvent.click(clear);
    expect(bar().hidden).toBe(true);
    expect(document.activeElement).toBe(card(1));
  });

  it.each([
    ["the card, where it fills at least half of the grid", 0, "card"],
    ["the card, at exactly half of the grid", 170, "card"],
    ["the grid, where the card fills less than half of it", 200, "grid"],
  ])("gives the focus in a grid shorter than its cards to %s", async (_, top, to) => {
    await open([suspect(1)]);
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      return this.dataset.assetId === undefined ? new DOMRect(0, 0, 1366, 340) : new DOMRect(0, top, 474, 758);
    });
    press(1, " ");
    const clear = screen.getByRole("button", { name: "Clear selection" });
    act(() => clear.focus());
    fireEvent.click(clear);
    expect(document.activeElement).toBe(to === "card" ? card(1) : screen.getByTestId("suspect-grid"));
  });

  it("keeps the chosen card size for the next visit", async () => {
    await open([suspect(1)]);
    fireEvent.click(screen.getByRole("radio", { name: "Large cards" }));
    cleanup();
    await open([suspect(1)]);
    expect(screen.getByRole("radio", { name: "Large cards" }).getAttribute("aria-checked")).toBe("true");
  });

  it("keeps a failed answer's message over another answer and a filter change, until it is closed", async () => {
    const server = await open([suspect(1), suspect(2)]);
    server.refuse = true;
    press(1, "d");
    await waitFor(() => expect(messages()).toHaveLength(1));
    server.refuse = false;
    press(2, "d");
    await waitFor(() => expect(card(2)).toBeNull());
    fireEvent.click(screen.getByRole("radio", { name: /^All/ }));
    await waitFor(() => expect(card(2)).toBeTruthy());
    expect(messages()).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Close the message about Photo 000001" }));
    expect(messages()).toHaveLength(0);
  });

  it("takes a failed answer's message back once the answer is saved", async () => {
    const server = await open([suspect(1), suspect(2)]);
    server.refuse = true;
    press(1, "d");
    await waitFor(() => expect(messages()).toHaveLength(1));
    await waitFor(() => expect(card(1).dataset.status).toBe("pending"));
    server.refuse = false;
    await waitFor(() => {
      press(1, "d");
      expect(card(1).dataset.status).toBe("dismissed");
    });
    await waitFor(() => expect(messages()).toHaveLength(0));
  });

  it("says when a read drops an accepted turn, and offers that photo again one at a time", async () => {
    window.localStorage.setItem("immichmerge.orientationLayout", "single");
    const server = serve([suspect(1), suspect(2), suspect(3)]);
    render(<Harness />);
    const shown = () => screen.queryByTestId("single-photo")?.dataset.assetId;
    const load = () => act(() => screen.queryAllByTestId("turn-tile").forEach((tile) => void fireEvent.load(tile.querySelector("img")!)));
    const key = (name: string) => {
      load();
      fireEvent.keyDown(document.body, { key: name });
    };
    await waitFor(() => expect(shown()).toBe(suspect(1).asset_id));
    key("2");
    key("Enter");
    await waitFor(() => expect(shown()).toBe(suspect(2).asset_id));
    server.queue = [suspect(1, { edits_fingerprint: "changed" }), suspect(2), suspect(3)];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByTestId("turn-dropped").textContent).toContain("Photo 000001"));
    expect(shown()).toBe(suspect(2).asset_id);
    key("d");
    await waitFor(() => expect(shown()).toBe(suspect(3).asset_id));
    key("d");
    await waitFor(() => expect(shown()).toBe(suspect(1).asset_id));
  });
});

describe("what a read or a late reply may change", () => {
  const id = (n: number) => suspect(n).asset_id;
  const shown = () => screen.queryByTestId("single-photo")?.dataset.assetId ?? null;
  const load = () => act(() => screen.queryAllByTestId("turn-tile").forEach((tile) => void fireEvent.load(tile.querySelector("img")!)));
  const key = (name: string, target: Element = document.body) => {
    load();
    fireEvent.keyDown(target, { key: name });
  };
  const refreshNow = () => fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  const count = (text: string) => waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe(text));
  const status = (name: RegExp) => fireEvent.click(within(screen.getByRole("radiogroup", { name: "Status" })).getByRole("radio", { name }));
  const failures = () => screen.queryAllByTestId("answer-failure");
  const many = (n: number, patch: Partial<Suspect> = {}) => Array.from({ length: n }, (_, at) => suspect(at + 1, patch));

  async function grid(queue: Suspect[]) {
    const server = serve(queue);
    render(<Harness />);
    await waitFor(() => expect(card(1)).toBeTruthy());
    return server;
  }

  async function single(queue: Suspect[]) {
    window.localStorage.setItem("immichmerge.orientationLayout", "single");
    const server = serve(queue);
    render(<Harness />);
    await waitFor(() => expect(shown()).toBe(queue[0].asset_id));
    return server;
  }

  it.each([/^All/, /^Pending/, /^Dismissed/, /^Fixed/, /^Partner fixed/])("keeps a failed answer under the %s status, whatever a read then lists", async (name) => {
    const server = await grid([suspect(1), suspect(2)]);
    status(/^All/);
    await waitFor(() => expect(card(2)).toBeTruthy());
    const real = globalThis.fetch;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => (url.endsWith("/dismiss") ? Promise.reject(new Error("Lost")) : real(url, init)));
    press(1, "d");
    await waitFor(() => expect(failures()).toHaveLength(1));
    server.queue = [suspect(1, { status: "fixed" }), suspect(2)];
    refreshNow();
    await waitFor(() => expect(card(1).dataset.status).toBe("fixed"));
    status(name);
    refreshNow();
    await act(() => new Promise((resolve) => setTimeout(resolve, 30)));
    expect(failureText()).toBe("Photo 000001: Not known to be saved: the server did not answer. It shows fixed now.");
  });

  it("adds what a failed photo shows now to its message", async () => {
    const server = await grid([suspect(1), suspect(2)]);
    status(/^All/);
    await waitFor(() => expect(card(2)).toBeTruthy());
    const real = globalThis.fetch;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => (url.endsWith("/dismiss") ? Promise.reject(new Error("Lost")) : real(url, init)));
    press(1, "d");
    await waitFor(() => expect(failures()).toHaveLength(1));
    server.queue = [suspect(1, { status: "partner fixed" }), suspect(2)];
    refreshNow();
    await waitFor(() => expect(card(1).dataset.status).toBe("partner fixed"));
    await act(() => new Promise((resolve) => setTimeout(resolve, 30)));
    expect(failureText()).toBe("Photo 000001: Not known to be saved: the server did not answer. It shows partner fixed now.");
  });

  it("keeps a failed answer in place while it is tried again, and says so without a second alert", async () => {
    const server = await grid([suspect(1), suspect(2)]);
    server.refuse = true;
    press(1, "d");
    await waitFor(() => expect(failures()).toHaveLength(1));
    await waitFor(() => expect(card(1).dataset.status).toBe("pending"));
    server.refuse = false;
    let answer = () => {};
    server.postGate = new Promise<void>((resolve) => (answer = resolve));
    await waitFor(() => {
      press(1, "d");
      expect(screen.getByTestId("retrying").textContent).toContain("Trying again");
    });
    expect(failures()).toHaveLength(1);
    expect(within(failures()[0]).getAllByRole("alert")).toHaveLength(1);
    answer();
    await waitFor(() => expect(failures()).toHaveLength(0));
  });

  it("keeps the alert of a photo retried one at a time in the answer bar, and raises none above", async () => {
    const server = await single(many(2));
    server.refuse = true;
    key("d");
    await waitFor(() => expect(screen.getByTestId("unsaved")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    server.refuse = false;
    let answer = () => {};
    server.postGate = new Promise<void>((resolve) => (answer = resolve));
    const alert = screen.getByTestId("answer-error");
    await waitFor(() => {
      key("d");
      expect(screen.getByTestId("retrying")).toBeTruthy();
    });
    expect(screen.getByTestId("answer-error")).toBe(alert);
    expect(failures()).toHaveLength(0);
    answer();
    await waitFor(() => expect(screen.queryByTestId("answer-error")).toBeNull());
  });

  it.each([/^Pending/, /^All/])("does not offer a dropped photo again once a whole listing under %s settles it", async (name) => {
    const server = await single(many(3));
    status(name);
    await waitFor(() => expect(shown()).toBe(id(1)));
    key("2");
    key("Enter");
    await waitFor(() => expect(shown()).toBe(id(2)));
    server.queue = [suspect(1, { status: "fixed" }), suspect(2), suspect(3)];
    refreshNow();
    await waitFor(() => expect(screen.getByTestId("turn-dropped")).toBeTruthy());
    key("d");
    await waitFor(() => expect(shown()).toBe(id(3)));
    await act(() => new Promise((resolve) => setTimeout(resolve, 30)));
    expect(shown()).toBe(id(3));
  });

  it("counts a selected card the loaded pages do not hold", async () => {
    await grid([suspect(1, { source: "search" }), ...Array.from({ length: 149 }, (_, n) => suspect(n + 2, { source: "rotation" }))]);
    press(1, " ");
    filterBy(/^Rotation model/);
    await count("149 suspects");
    expect(screen.getByTestId("selected-count").textContent).toBe("1 selected, 1 not in the loaded list");
  });

  it("gives several dropped turns one message with a count, the names, and one Close", async () => {
    const server = await grid(many(5));
    for (const n of [1, 2, 3, 4]) {
      press(n, "2");
      press(n, "Enter");
    }
    await waitFor(() => expect(server.turns.held).toHaveLength(4));
    server.queue = many(5).map((item) => ({ ...item, edits_fingerprint: "changed" }));
    refreshNow();
    await waitFor(() => expect(screen.getByTestId("turn-dropped").textContent).toContain("4 accepted turns were dropped, of Photo 000001, Photo 000002, Photo 000003 and 1 more"));
    expect(screen.getAllByTestId("turn-dropped")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Close the message about the dropped turns" }));
    expect(screen.queryByTestId("turn-dropped")).toBeNull();
  });

  it("takes a dropped turn's message back once a read brings the turn back", async () => {
    const server = await grid(many(2));
    press(1, "2");
    press(1, "Enter");
    await waitFor(() => expect(server.turns.held).toHaveLength(1));
    const held = server.turns.held;
    server.turns.held = [];
    refreshNow();
    await waitFor(() => expect(screen.getByTestId("turn-dropped")).toBeTruthy());
    server.turns.held = held;
    refreshNow();
    await waitFor(() => expect(screen.getByTestId("accepted-count").textContent).toBe("1 turn accepted"));
    // The message is held back while the listing is read, so it is looked for once that read has landed.
    await act(() => new Promise((resolve) => setTimeout(resolve, 30)));
    expect(screen.queryByTestId("turn-dropped")).toBeNull();
  });

  it("holds back the dropped message of a photo the run that is going applies", async () => {
    const server = await grid(many(2));
    for (const n of [1, 2]) {
      press(n, "2");
      press(n, "Enter");
    }
    await waitFor(() => expect(server.turns.held).toHaveLength(2));
    cleanup();
    const items = [{ asset_id: id(1), turn: 90, outcome: "pending", detail: null }];
    const run = { run_id: "run-1", journal_id: 1, kind: "apply", state: "running", mode: "live", started_at: "2026-01-01T00:00:00+00:00", finished_at: null, totals: { assets: 1 }, items };
    function Running() {
      const session = useOrientationSession();
      return (
        <>
          <button type="button" onClick={() => session.setRun(run as unknown as OrientationRun)}>
            start run
          </button>
          <OrientationPage session={session} externalUrl={null} status={null} onApply={() => {}} onUndo={() => {}} confirming={false} />
        </>
      );
    }
    render(<Running />);
    await waitFor(() => expect(card(1)?.dataset.accepted).toBe("true"));
    fireEvent.click(screen.getByRole("button", { name: "start run" }));
    server.queue = many(2).map((item) => ({ ...item, edits_fingerprint: "changed" }));
    refreshNow();
    await waitFor(() => expect(screen.getByTestId("turn-dropped").textContent).toContain("Photo 000002"));
    expect(screen.getByTestId("turn-dropped").textContent).not.toContain("Photo 000001");
    expect(screen.getByTestId("turn-dropped").textContent).not.toContain("2 accepted turns");
  });

  it("chooses whether the panel is open once, on arrival, so no later read moves the cards", async () => {
    const server = await grid([suspect(1)]);
    const expanded = () => screen.getByRole("button", { name: "Find photos" }).getAttribute("aria-expanded");
    status(/^All/);
    await waitFor(() => expect(card(1)).toBeTruthy());
    press(1, "d");
    await waitFor(() => expect(card(1).dataset.status).toBe("dismissed"));
    await act(() => new Promise((resolve) => setTimeout(resolve, 30)));
    expect(expanded()).toBe("false");
    cleanup();
    server.queue = [suspect(1, { status: "dismissed" })];
    render(<Harness />);
    await waitFor(() => expect(expanded()).toBe("true"));
    server.queue = [suspect(1, { status: "dismissed" }), suspect(2)];
    refreshNow();
    await count("1 suspect");
    expect(expanded()).toBe("true");
  });

  it("answers nothing by key while the focus is in the panel, or where a control there left it", async () => {
    const server = await single(many(2));
    openPanel();
    const scan = await screen.findByRole("button", { name: "Scan duplicates" });
    act(() => scan.focus());
    for (const name of ["d", "x", "2", "Enter"]) key(name, scan);
    act(() => scan.blur());
    for (const name of ["d", "x"]) key(name);
    expect(server.posts).toEqual([]);
    expect(shown()).toBe(id(1));
    act(() => screen.getByTestId("single-view").focus());
    key("d");
    await waitFor(() => expect(server.posts).toHaveLength(1));
  });

  it("lets no key in the Filters menu answer or move the photo one at a time", async () => {
    const server = await single(many(2));
    const close = within(openFilters()).getByRole("button", { name: "Close" });
    act(() => close.focus());
    for (const name of ["ArrowRight", "d", "x"]) key(name, close);
    expect(shown()).toBe(id(1));
    expect(server.posts).toEqual([]);
  });

  it("keeps Next on after a saved retry of the last photo seen, while an earlier one waits", async () => {
    const server = await single(many(2));
    key("ArrowRight");
    await waitFor(() => expect(shown()).toBe(id(2)));
    server.refuse = true;
    key("d");
    await waitFor(() => expect(screen.getByTestId("unsaved")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    server.refuse = false;
    await waitFor(() => {
      key("d");
      expect(screen.getByTestId("saved-status")).toBeTruthy();
    });
    await count("1 suspect");
    expect(shown()).toBe(id(2));
    key("ArrowRight");
    await waitFor(() => expect(shown()).toBe(id(1)));
  });

  it("ends a turn's failed save once the photo's answer is saved another way", async () => {
    const server = await grid(many(2));
    server.turns.refuse = "away";
    press(1, "2");
    press(1, "Enter");
    await waitFor(() => expect(screen.getByTestId("turns-failed")).toBeTruthy());
    press(1, "x");
    await waitFor(() => expect(card(1).dataset.status).toBe("dismissed"));
    expect(screen.queryByTestId("turns-failed")).toBeNull();
  });

  it("takes back no answer on D pressed twice where the view stays on the photo", async () => {
    const server = await single([suspect(1)]);
    status(/^All/);
    await waitFor(() => expect(shown()).toBe(id(1)));
    key("d");
    await waitFor(() => expect(screen.getByTestId("suspect-status").textContent).toBe("Dismissed"));
    await act(() => new Promise((resolve) => setTimeout(resolve, 30)));
    key("d");
    expect(screen.getByTestId("orientation-note").textContent).toBe("Already answered: 1 is upright.");
    expect(server.posts).toHaveLength(1);
  });

  it("takes back no turn on Enter pressed twice", async () => {
    await single([suspect(1)]);
    status(/^All/);
    await waitFor(() => expect(shown()).toBe(id(1)));
    key("2");
    key("Enter");
    await act(() => new Promise((resolve) => setTimeout(resolve, 30)));
    expect(shown()).toBe(id(1));
    key("Enter");
    await act(() => new Promise((resolve) => setTimeout(resolve, 30)));
    expect(screen.getByTestId("accepted-count").textContent).toBe("1 turn accepted");
  });

  const settle = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 30)));

  // The next write of a turn answers 502, at once or when the returned call releases it.
  function failNextTurn(store: boolean) {
    const real = globalThis.fetch;
    const failure = { headers: FROM_APP, ok: false, status: 502, json: () => Promise.resolve({ detail: "Lost" }), text: () => Promise.resolve('{"detail":"Lost"}') };
    let release = () => {};
    let taken = false;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (taken || init?.method !== "POST" || !url.startsWith("/api/orientation/turns")) return real(url, init);
      taken = true;
      if (store) return real(url, init).then(() => failure);
      return new Promise((resolve) => (release = () => resolve(failure)));
    });
    return () => release();
  }

  it("ends Trying again with the write it was about, where the turn was taken back meanwhile", async () => {
    const server = await grid(many(2));
    server.refuse = true;
    press(1, "d");
    await waitFor(() => expect(failures()).toHaveLength(1));
    await settle();
    const fail = failNextTurn(false);
    press(1, "2");
    press(1, "Enter");
    await waitFor(() => expect(screen.getByTestId("retrying")).toBeTruthy());
    press(1, "Enter");
    await act(async () => fail());
    await settle();
    expect(screen.queryByTestId("retrying")).toBeNull();
    expect(failures()).toHaveLength(1);
  });

  it("ends a failed answer once a read shows its turn stored", async () => {
    const server = await grid(many(2));
    server.refuse = true;
    press(1, "d");
    await waitFor(() => expect(failures()).toHaveLength(1));
    await settle();
    failNextTurn(true);
    press(1, "2");
    press(1, "Enter");
    await waitFor(() => expect(failures()).toHaveLength(0));
    expect(screen.getByTestId("accepted-count").textContent).toBe("1 turn accepted");
  });

  it("ends a failed restore once a restore saves it", async () => {
    const server = serve([suspect(1, { status: "dismissed" })]);
    render(<Harness />);
    status(/^All/);
    await waitFor(() => expect(card(1)?.dataset.status).toBe("dismissed"));
    server.refuse = true;
    press(1, "d");
    await waitFor(() => expect(failures()).toHaveLength(1));
    await settle();
    server.refuse = false;
    press(1, "d");
    await waitFor(() => expect(failures()).toHaveLength(0));
  });

  it("keeps a failed answer where an unpair of its photo succeeds", async () => {
    const server = await grid([suspect(1), suspect(2)]);
    status(/^All/);
    await waitFor(() => expect(card(2)).toBeTruthy());
    server.refuse = true;
    press(1, "d");
    await waitFor(() => expect(failures()).toHaveLength(1));
    await settle();
    server.refuse = false;
    server.queue = [suspect(1, { status: "partner fixed", paired: true, pair_asset_id: id(2) }), suspect(2)];
    refreshNow();
    await waitFor(() => expect(card(1).dataset.status).toBe("partner fixed"));
    fireEvent.click(within(card(1)).getByRole("button", { name: "Unpair" }));
    await waitFor(() => expect(card(1).dataset.status).toBe("pending"));
    await settle();
    expect(failures()).toHaveLength(1);
  });

  it("takes back nothing on Enter after Previous, where the photo was the last one Enter answered", async () => {
    const server = await single(many(2));
    key("d");
    await waitFor(() => expect(shown()).toBe(id(2)));
    key("1");
    key("Enter");
    await waitFor(() => expect(shown()).toBeNull());
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Previous photo" }));
    await waitFor(() => expect(shown()).toBe(id(2)));
    await settle();
    const sent = server.posts.length;
    key("Enter");
    await settle();
    expect(screen.getByTestId("orientation-note").textContent).toBe("Already answered. Pick a picture to change it.");
    expect(server.posts).toHaveLength(sent);
  });
});

describe("the photos that still wait, one at a time", () => {
  const id = (n: number) => suspect(n).asset_id;
  const shown = () => screen.queryByTestId("single-photo")?.dataset.assetId ?? null;
  const load = () => act(() => screen.queryAllByTestId("turn-tile").forEach((tile) => void fireEvent.load(tile.querySelector("img")!)));
  const key = (name: string) => {
    load();
    fireEvent.keyDown(document.body, { key: name });
  };
  const settle = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 30)));
  const many = (n: number) => Array.from({ length: n }, (_, at) => suspect(at + 1));
  const some = (...numbers: number[]) => numbers.map((n) => suspect(n));
  const next = () => screen.getByRole("button", { name: "Next photo" });
  const nextOff = () => next().getAttribute("aria-disabled") === "true";
  const ended = () => screen.queryByTestId("single-empty")?.textContent ?? null;
  const END = "Nothing is left to answer.";

  async function start(queue: Suspect[]) {
    window.localStorage.setItem("immichmerge.orientationLayout", "single");
    const server = serve(queue);
    render(<Harness />);
    await waitFor(() => expect(shown()).toBe(queue[0].asset_id));
    return server;
  }

  async function read(server: Server, queue: Suspect[]) {
    server.queue = queue;
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe(`${queue.length} ${queue.length === 1 ? "suspect" : "suspects"}`));
    await settle();
  }

  // Accepts the photo on screen, and has a later read find its turn gone.
  async function acceptAndDrop(server: Server, after: Suspect[]) {
    key("2");
    key("Enter");
    await waitFor(() => expect(server.turns.held).toHaveLength(1));
    server.turns.held = [];
    await read(server, after);
  }

  it("goes round the passed photos, oldest first, and ends where only the one on screen waits", async () => {
    const server = await start(many(3));
    for (const n of [2, 3, 1, 2, 3]) {
      expect(nextOff()).toBe(false);
      key("ArrowRight");
      await waitFor(() => expect(shown()).toBe(id(n)));
    }
    expect(server.posts).toEqual([]);
    key("d");
    expect(shown()).toBe(id(1));
    key("d");
    expect(shown()).toBe(id(2));
    await settle();
    expect(nextOff()).toBe(true);
    expect(next().title).toBe("No other photo is waiting");
    key("ArrowRight");
    expect(shown()).toBe(id(2));
    key("d");
    await waitFor(() => expect(ended()).toBe(END));
    await settle();
    expect([ended(), nextOff(), server.posts.length]).toEqual([END, true, 3]);
  });

  it("goes to a photo never seen before one that was passed or dropped", async () => {
    const server = await start(many(5));
    key("ArrowRight");
    await acceptAndDrop(server, many(5));
    expect(shown()).toBe(id(3));
    key("d");
    expect(shown()).toBe(id(4));
    key("ArrowRight");
    expect(shown()).toBe(id(5));
    for (const n of [1, 2, 4]) {
      key("d");
      expect(shown()).toBe(id(n));
    }
  });

  it("comes back the way it went after Previous", async () => {
    await start(many(4));
    key("ArrowRight");
    key("ArrowRight");
    key("b");
    key("b");
    expect(shown()).toBe(id(1));
    key("ArrowRight");
    expect(shown()).toBe(id(2));
    key("ArrowRight");
    expect(shown()).toBe(id(3));
    key("ArrowRight");
    expect(shown()).toBe(id(4));
  });

  it.each(["Show that photo", "Previous"])("never lands on an answered photo after a retry reached by %s, while one waits", async (by) => {
    const server = await start(many(4));
    const real = globalThis.fetch;
    let fail = () => {};
    let sent = 0;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (!url.endsWith("/dismiss") || sent++ > 0) return real(url, init);
      return new Promise((resolve) => (fail = () => resolve({ headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve('{"detail":"Lost"}') })));
    });
    for (const answered of [1, 2, 3]) {
      key("d");
      expect(shown()).toBe(id(answered + 1));
    }
    await waitFor(() => expect(server.posts).toHaveLength(2));
    await act(async () => fail());
    await waitFor(() => expect(screen.getByTestId("unsaved")).toBeTruthy());
    if (by === "Previous") for (let step = 0; step < 3; step += 1) key("b");
    else fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    expect(shown()).toBe(id(1));
    await settle();
    key("d");
    await waitFor(() => expect(screen.getByTestId("saved-status").textContent).toBe("Saved. Right goes on."));
    key("ArrowRight");
    expect(shown()).toBe(id(4));
  });

  it("offers a dropped photo a read missed at first, once a later one lists it", async () => {
    const server = await start(many(150));
    await acceptAndDrop(server, many(150).slice(1));
    await read(server, some(2, 1));
    key("d");
    await waitFor(() => expect(shown()).toBe(id(1)));
  });

  it("offers a photo again each time its turn is dropped", async () => {
    const server = await start(many(3));
    await acceptAndDrop(server, many(3));
    key("d");
    key("d");
    await waitFor(() => expect(shown()).toBe(id(1)));
    await waitFor(() => expect(server.posts).toHaveLength(2));
    await acceptAndDrop(server, [suspect(1)]);
    expect(ended()).toBe("There is another suspect now: Next shows it.");
    key("ArrowRight");
    expect(shown()).toBe(id(1));
    await settle();
    expect(nextOff()).toBe(true);
  });

  it("comes back to a photo Right went past while the list was still being read", async () => {
    const server = await start(many(150));
    key("ArrowRight");
    server.refuse = true;
    key("d");
    await waitFor(() => expect(screen.getByTestId("unsaved")).toBeTruthy());
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    server.refuse = false;
    // Photo 1 moves to the last page, whose read has not answered when Right is pressed.
    server.queue = [...server.queue.slice(1), suspect(1)];
    key("d");
    await waitFor(() => expect(screen.getByTestId("saved-status")).toBeTruthy());
    let release = () => {};
    server.gate = new Promise<void>((resolve) => (release = resolve));
    key("ArrowRight");
    server.gate = null;
    await act(async () => release());
    await waitFor(() => expect(shown()).toBe(id(4)));
    await read(server, some(4, 3, 1));
    key("d");
    await waitFor(() => expect(shown()).toBe(id(1)));
  });

  it("comes back to a photo an answer after Previous went past, where its page was not loaded", async () => {
    const server = await start(many(150));
    key("ArrowRight");
    key("ArrowRight");
    key("b");
    key("b");
    await read(server, [suspect(1), ...many(150).slice(3), suspect(2), suspect(3)]);
    key("d");
    await waitFor(() => expect(shown()).toBe(id(4)));
    await waitFor(() => expect(server.posts).toHaveLength(1));
    await read(server, some(4, 2, 3));
    for (const n of [2, 3]) {
      key("d");
      await waitFor(() => expect(shown()).toBe(id(n)));
    }
  });

  it("comes back to a photo whose loaded page was let go, and reads no page over and over", async () => {
    window.localStorage.setItem("immichmerge.orientationLayout", "single");
    const server = serve(many(350));
    // Every other photo is answered with a turn, which leaves it in the list.
    server.turns.held = many(350)
      .filter((item) => ![id(150), id(350)].includes(item.asset_id))
      .map((item) => ({ asset_id: item.asset_id, turn: 90, edits_fingerprint: item.edits_fingerprint }));
    render(<Harness />);
    await waitFor(() => expect(screen.getByTestId("accepted-count").textContent).toBe("348 turns accepted"));
    if (shown() === id(1)) key("ArrowRight");
    await waitFor(() => expect(shown()).toBe(id(150)));
    key("ArrowRight");
    await waitFor(() => expect(shown()).toBe(id(350)));
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await settle();
    await waitFor(() => expect(nextOff()).toBe(false));
    const reads = server.gets.length;
    await settle();
    await settle();
    expect(server.gets).toHaveLength(reads);
    key("ArrowRight");
    await waitFor(() => expect(shown()).toBe(id(150)));
    key("d");
    await waitFor(() => expect(shown()).toBe(id(350)));
    key("d");
    await waitFor(() => expect(ended()).toBe(END));
  });

  // Photos 150, 250, and 350 of a long list are seen and passed, and all others are answered.
  async function passedInLongList() {
    window.localStorage.setItem("immichmerge.orientationLayout", "single");
    const server = serve(many(450));
    server.turns.held = many(450)
      .filter((item) => ![id(150), id(250), id(350)].includes(item.asset_id))
      .map((item) => ({ asset_id: item.asset_id, turn: 90, edits_fingerprint: item.edits_fingerprint }));
    render(<Harness />);
    await waitFor(() => expect(screen.getByTestId("accepted-count").textContent).toBe("447 turns accepted"));
    if (shown() === id(1)) key("ArrowRight");
    for (const n of [150, 250, 350]) {
      await waitFor(() => expect(shown()).toBe(id(n)));
      if (n !== 350) key("ArrowRight");
    }
    await waitFor(() => expect(offsets(server)).toEqual(["0", "100", "200", "300", "400"]));
    await settle();
    server.gets.length = 0;
    return server;
  }
  const offsets = (server: Server) => [...new Set(server.gets.map((url) => url.searchParams.get("offset")!))].sort();

  it("goes on between seen photos without reading every page again, but reads them all before the list ends", async () => {
    const server = await passedInLongList();
    key("d");
    await waitFor(() => expect(shown()).toBe(id(150)));
    await settle();
    expect(server.gets.length).toBeLessThan(5);
    key("d");
    await waitFor(() => expect(shown()).toBe(id(250)));
    await settle();
    await waitFor(() => expect(nextOff()).toBe(true));
    expect(offsets(server)).toEqual(["0", "100", "200", "300", "400"]);
    key("d");
    await waitFor(() => expect(ended()).toBe(END));
  });

  it("shows a photo added while others are answered before the list ends, though the list grew no longer", async () => {
    const server = await passedInLongList();
    server.queue = [...server.queue.slice(0, -1), suspect(999)];
    server.queue = server.queue.filter((item) => item.asset_id !== id(449));
    for (const n of [150, 250, 999]) {
      key("d");
      await waitFor(() => expect(shown()).toBe(id(n)));
      await settle();
    }
    key("d");
    await waitFor(() => expect(ended()).toBe(END));
  });

  it("goes to added photos once those that waited before them have come up, however short the list has become", async () => {
    const server = await start(many(6));
    for (const n of [2, 3, 4, 5, 6, 1]) {
      key("ArrowRight");
      await waitFor(() => expect(shown()).toBe(id(n)));
    }
    for (const n of [2, 3, 4]) {
      key("d");
      await waitFor(() => expect(shown()).toBe(id(n)));
      await settle();
    }
    await read(server, some(4, 5, 6, 101, 102));
    for (const n of [5, 101, 102, 6, 4, 5, 101]) {
      key("ArrowRight");
      await waitFor(() => expect(shown()).toBe(id(n)));
      await settle();
    }
  });

  it("goes to a photo whose turn a read dropped once those that waited before it have come up", async () => {
    const server = await start(many(4));
    for (const n of [2, 3, 4, 1]) {
      key("ArrowRight");
      await waitFor(() => expect(shown()).toBe(id(n)));
    }
    await acceptAndDrop(server, many(4));
    expect(shown()).toBe(id(2));
    for (const n of [3, 4, 1, 2]) {
      key("ArrowRight");
      await waitFor(() => expect(shown()).toBe(id(n)));
      await settle();
    }
  });

  it("offers a photo whose turn is dropped while another page is read", async () => {
    window.localStorage.setItem("immichmerge.orientationLayout", "single");
    const server = serve(many(150));
    server.turns.held = many(149)
      .slice(1)
      .map((item) => ({ asset_id: item.asset_id, turn: 90, edits_fingerprint: item.edits_fingerprint }));
    render(<Harness />);
    await waitFor(() => expect(screen.getByTestId("accepted-count").textContent).toBe("148 turns accepted"));
    await waitFor(() => expect(shown()).toBe(id(1)));
    let release = () => {};
    server.gate = new Promise<void>((resolve) => (release = resolve));
    key("2");
    key("Enter");
    await waitFor(() => expect(server.turns.held).toHaveLength(149));
    server.turns.held = server.turns.held.filter((turn) => turn.asset_id !== id(1));
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByTestId("accepted-count").textContent).toBe("148 turns accepted"));
    server.gate = null;
    await act(async () => release());
    await waitFor(() => expect(shown()).toBe(id(150)));
    key("d");
    await waitFor(() => expect(shown()).toBe(id(1)));
  });

  it("offers the last photo again where a read drops its turn after the list ended", async () => {
    const server = await start(many(1));
    key("2");
    key("Enter");
    await waitFor(() => expect(ended()).toBe(END));
    await waitFor(() => expect(server.turns.held).toHaveLength(1));
    server.turns.held = [];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(ended()).toBe("There is another suspect now: Next shows it."));
    key("ArrowRight");
    await waitFor(() => expect(shown()).toBe(id(1)));
  });

  it("goes to no photo whose answer is on its way, though a read still lists it", async () => {
    const server = await start(many(2));
    let release = () => {};
    server.postGate = new Promise<void>((resolve) => (release = resolve));
    key("d");
    key("d");
    await waitFor(() => expect(ended()).toBe(END));
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await settle();
    expect([ended(), nextOff(), shown()]).toEqual([END, true, null]);
    server.postGate = null;
    await act(async () => release());
    await settle();
    expect([ended(), nextOff(), server.posts.length]).toEqual([END, true, 2]);
  });

  it("goes to no photo that a run is changing", async () => {
    window.localStorage.setItem("immichmerge.orientationLayout", "single");
    const server = serve(many(3));
    const items = [{ asset_id: id(1), turn: 90, outcome: "pending", detail: null }];
    const run = { run_id: "run-1", journal_id: 1, kind: "apply", state: "running", mode: "live", started_at: "2026-01-01T00:00:00+00:00", finished_at: null, totals: { assets: 1 }, items };
    function Running() {
      const session = useOrientationSession();
      return (
        <>
          <button type="button" onClick={() => session.setRun(run as unknown as OrientationRun)}>
            start run
          </button>
          <OrientationPage session={session} externalUrl={null} status={null} onApply={() => {}} onUndo={() => {}} confirming={false} />
        </>
      );
    }
    render(<Running />);
    await waitFor(() => expect(shown()).toBe(id(1)));
    key("2");
    key("Enter");
    await waitFor(() => expect(server.turns.held).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "start run" }));
    // The run spends the turn before a read lists the photo as fixed.
    server.turns.held = [];
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByTestId("accepted-count").textContent).toBe("0 turns accepted"));
    key("d");
    await waitFor(() => expect(shown()).toBe(id(3)));
    key("d");
    await waitFor(() => expect(ended()).toBe(END));
    await settle();
    expect([ended(), nextOff()]).toEqual([END, true]);
  });
});

describe("the filters in the address", () => {
  const queue = () => [suspect(1, { source: "rotation", face_count: 0 }), suspect(2, { source: "search" }), suspect(3, { source: "rotation", status: "dismissed" })];
  const chip = (name: string) => screen.queryByRole("button", { name: `Clear the filter: ${name}` });
  const chips = () => screen.queryByTestId("filter-chips");
  const lastRead = (server: Server) => server.gets[server.gets.length - 1].searchParams;
  const visit = (hash: string) => {
    window.history.replaceState(null, "", hash);
    act(() => void window.dispatchEvent(new HashChangeEvent("hashchange")));
  };

  afterEach(() => window.history.replaceState(null, "", "/"));

  async function open(hash: string, layout: "grid" | "single" = "grid") {
    window.localStorage.setItem("immichmerge.orientationLayout", layout);
    window.history.replaceState(null, "", hash);
    const server = serve(queue());
    render(<Toggle />);
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toMatch(/\d/));
    return server;
  }

  it.each<["grid" | "single"]>([["grid"], ["single"]])("shows nothing with no filter on, in the %s layout", async (layout) => {
    await open("#/orientation", layout);
    expect(chips()).toBeNull();
    expect(window.location.hash).toBe("#/orientation");
  });

  it.each([
    ["source=rotation", "source", "rotation", "Rotation model"],
    ["faces=none", "faces", "none", "No face"],
    ["status=dismissed", "status", "dismissed", null],
  ])("opens with %s on after a reload, and names it", async (search, name, value, label) => {
    const server = await open(`#/orientation?${search}`);
    expect(lastRead(server).get(name)).toBe(value);
    expect(server.gets.filter((url) => url.pathname === "/api/orientation/suspects").every((url) => url.searchParams.get(name) === value)).toBe(true);
    if (label !== null) expect(chip(label)).toBeTruthy();
    else expect(screen.getByRole("radio", { name: /^Dismissed/, checked: true })).toBeTruthy();
    expect(window.location.hash).toBe(`#/orientation?${search}`);
  });

  it("opens with the default for an unknown value", async () => {
    const server = await open("#/orientation?source=nothing");
    expect(lastRead(server).get("source")).toBeNull();
    expect(window.location.hash).toBe("#/orientation");
  });

  it.each([
    ["compared=true", "#/orientation"],
    ["compared=true&status=dismissed", "#/orientation?status=dismissed"],
  ])("ignores the removed filter in an old address, %s", async (search, written) => {
    const server = await open(`#/orientation?${search}`);
    expect(lastRead(server).get("compared")).toBeNull();
    expect(chips()).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(window.location.hash).toBe(written);
  });

  it("writes a change into the address with no history entry, and follows an address changed while open", async () => {
    const server = await open("#/orientation");
    const entries = window.history.length;
    filterBy(/^Rotation model/);
    fireEvent.click(screen.getByRole("radio", { name: /^All/, checked: false }));
    expect(window.location.hash).toBe("#/orientation?source=rotation&status=all");
    expect(window.history.length).toBe(entries);
    visit("#/orientation?source=search");
    await waitFor(() => expect(chip("Search")).toBeTruthy());
    expect(lastRead(server).get("source")).toBe("search");
    expect(lastRead(server).get("status")).toBe("pending");
    expect(chip("Rotation model")).toBeNull();
  });

  it("keeps the filters over a visit to another page and over the header's link", async () => {
    const server = await open("#/orientation?faces=none");
    window.history.replaceState(null, "", "#/status");
    fireEvent.click(screen.getByRole("button", { name: "toggle" }));
    window.history.replaceState(null, "", "#/orientation");
    fireEvent.click(screen.getByRole("button", { name: "toggle" }));
    await waitFor(() => expect(chip("No face")).toBeTruthy());
    expect(window.location.hash).toBe("#/orientation?faces=none");
    visit("#/orientation");
    expect(window.location.hash).toBe("#/orientation?faces=none");
    expect(chip("No face")).toBeTruthy();
    expect(lastRead(server).get("faces")).toBe("none");
  });

  it.each<["grid" | "single"]>([["grid"], ["single"]])("clears one filter at a press and keeps the others, in the %s layout", async (layout) => {
    const server = await open("#/orientation?faces=none&source=rotation", layout);
    const home = layout === "single" ? () => screen.getByTestId("answer-bar") : () => screen.getByTestId("review-bar");
    expect(home().contains(chip("Rotation model"))).toBe(true);
    act(() => chip("Rotation model")!.focus());
    fireEvent.click(chip("Rotation model")!, { detail: 1 });
    await waitFor(() => expect(window.location.hash).toBe("#/orientation?faces=none"));
    expect(chip("Rotation model")).toBeNull();
    expect(chip("No face")).toBeTruthy();
    await waitFor(() => expect(document.activeElement).toBe(layout === "single" ? screen.getByTestId("single-view") : card(1)));
    expect(lastRead(server).get("source")).toBeNull();
    fireEvent.click(chip("No face")!);
    await waitFor(() => expect(chips()).toBeNull());
    expect(window.location.hash).toBe("#/orientation");
    expect(server.posts).toEqual([]);
  });

  it("hands the focus to the grid where a filter is cleared in the moment a read lands", async () => {
    window.localStorage.setItem("immichmerge.orientationLayout", "grid");
    window.history.replaceState(null, "", "#/orientation?source=rotation");
    const server = serve(queue());
    let release = () => {};
    server.gate = new Promise<void>((resolve) => (release = resolve));
    render(<Toggle />);
    act(() => chip("Rotation model")!.focus());
    // It runs as soon as the page has changed, before the effects of that render that wait for a paint.
    const observer = new MutationObserver(() => {
      if (!/\d/.test(screen.getByTestId("suspect-count").textContent!)) return;
      observer.disconnect();
      fireEvent.click(chip("Rotation model")!, { detail: 1 });
    });
    observer.observe(document.body, { subtree: true, childList: true, characterData: true });
    release();
    await waitFor(() => expect(chips()).toBeNull());
    await waitFor(() => expect(document.activeElement).toBe(card(1)));
  });
});

describe("correcting an answer one at a time", () => {
  const id = (n: number) => suspect(n).asset_id;
  const shown = () => screen.queryByTestId("single-photo")?.dataset.assetId ?? null;
  const load = () => act(() => screen.queryAllByTestId("turn-tile").forEach((tile) => void fireEvent.load(tile.querySelector("img")!)));
  const key = (name: string) => {
    load();
    fireEvent.keyDown(document.body, { key: name });
  };
  const button = (name: RegExp) => within(screen.getByTestId("answer-bar")).getByRole("button", { name }) as HTMLButtonElement;
  const press = (name: RegExp) => {
    load();
    fireEvent.click(button(name), { detail: 1 });
  };
  const tile = (number: number) => screen.getByRole("button", { name: new RegExp(`key ${number}\\)$`) });
  const pickByMouse = (number: number) => {
    load();
    fireEvent.click(tile(number), { detail: 1 });
  };
  const next = () => fireEvent.click(screen.getByRole("button", { name: "Next photo" }), { detail: 1 });
  const back = () => fireEvent.click(screen.getByRole("button", { name: "Previous photo" }), { detail: 1 });
  const facts = () => screen.getByTestId("accept-status").textContent;
  const settle = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 20)));
  const offered = () => screen.queryByRole("button", { name: "Remove answer" }) !== null;
  const main = () => button(/Enter$|queued/);
  const already = "Already answered. Pick a picture to change it.";
  const removed = "Photo 000001: Its answer is removed, and it is unanswered again.";
  const note = () => screen.getByTestId("orientation-note").textContent;
  const posts = (server: Server) => server.posts.map((post) => [post.url.replace("/api/orientation/", ""), post.body]);
  const stored = (server: Server) => server.turns.held.map((turn) => [turn.asset_id, turn.turn]);

  type Kind = "upright" | "unclear" | "turn";
  type By = "mouse" | "key";

  async function open(count = 2) {
    window.localStorage.setItem("immichmerge.orientationLayout", "single");
    const server = serve(Array.from({ length: count }, (_, n) => suspect(n + 1)));
    render(<Harness />);
    await waitFor(() => expect(shown()).toBe(id(1)));
    return server;
  }

  // Answers the first photo, and goes back to it once the answer is stored.
  async function answeredAs(kind: Kind) {
    const server = await open();
    if (kind === "upright") key("d");
    else if (kind === "unclear") key("x");
    else {
      key("2");
      key("Enter");
    }
    await waitFor(() => expect(kind === "turn" ? server.turns.held.length : server.posts.length).toBe(1));
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe(kind === "turn" ? "2 suspects" : "1 suspect"));
    back();
    expect(shown()).toBe(id(1));
    server.posts.length = 0;
    return server;
  }

  const answer = (kind: Kind, by: By, turn: 2 | 3) => {
    if (kind === "unclear") {
      if (by === "key") key("x");
      else press(/^Can't tell/);
      return;
    }
    if (by === "key") key(kind === "upright" ? "1" : String(turn));
    else pickByMouse(kind === "upright" ? 1 : turn);
    if (by === "key") key("ArrowRight");
    else next();
  };

  const correction = (next: "upright" | "unclear" | number) => ["correct", { asset_id: id(1), answer: next, edits_fingerprint: suspect(1).edits_fingerprint }];

  const corrections: [Kind, Kind, By][] = (["upright", "unclear", "turn"] as const).flatMap((from) =>
    (["upright", "unclear", "turn"] as const).filter((to) => to !== from || from === "turn").flatMap((to) => (["mouse", "key"] as const).map((by): [Kind, Kind, By] => [from, to, by])),
  );

  it.each(corrections)("corrects %s to %s by %s", async (from, to, by) => {
    const server = await answeredAs(from);
    answer(to, by, from === "turn" ? 3 : 2);
    const turn = from === "turn" ? 180 : 90;
    const dismissal = ["dismiss", { ...carded(1), ...(to === "unclear" && { answer: "unclear" }) }];
    const sent = from === "turn" ? (to === "turn" ? [] : [dismissal]) : [correction(to === "turn" ? turn : to)];
    await waitFor(() => expect(posts(server)).toEqual(sent));
    await waitFor(() => expect(stored(server)).toEqual(to === "turn" ? [[id(1), turn]] : []));
    await waitFor(() => expect(server.queue[0].status).toBe(to === "turn" ? "pending" : "dismissed"));
    expect(shown()).toBe(id(2));
    await waitFor(() => expect(screen.getByTestId("answer-progress").textContent).toContain("1 of 2 answered, 1 left"));
    expect(screen.queryByTestId("unsaved")).toBeNull();
  });

  it.each<[Kind, By]>([
    ["upright", "mouse"],
    ["upright", "key"],
    ["unclear", "mouse"],
    ["unclear", "key"],
  ])("sends nothing on going on from a photo answered %s with no new pick, by %s", async (kind, by) => {
    const server = await answeredAs(kind);
    expect(facts()).toBe(`Answered: ${kind === "upright" ? "1 is upright" : "Can't tell"}`);
    if (by === "key") key("ArrowRight");
    else next();
    expect(shown()).toBe(id(2));
    expect(server.posts).toEqual([]);
  });

  const same = (kind: Kind, by: By) => {
    if (kind === "upright") {
      if (by === "key") key("d");
      else press(/^1 is already upright/);
    } else if (by === "key") key("x");
    else press(/^Can't tell/);
  };

  const goingOn: [string, () => void][] = [
    ["Enter", () => key("Enter")],
    ["Right", () => key("ArrowRight")],
    ["Next photo", next],
    ["Keep as is", () => press(/^Keep as is/)],
  ];
  const ringed = () => [1, 2, 3, 4].filter((number) => tile(number).getAttribute("aria-pressed") === "true").length;

  it.each((["upright", "unclear"] as const).flatMap((kind) => (["mouse", "key"] as const).map((by): [Kind, By] => [kind, by])))(
    "sends nothing on the answer a photo answered %s holds already, by %s, says so, and picks nothing",
    async (kind, by) => {
      const server = await answeredAs(kind);
      same(kind, by);
      expect(note()).toBe(kind === "upright" ? "Already answered: 1 is upright." : "Already answered: Can't tell.");
      expect(shown()).toBe(id(1));
      expect(ringed()).toBe(0);
      expect(offered()).toBe(true);
      // With the focus outside the view, nothing waits to be recorded, so Right asks for no click.
      screen.getByRole("button", { name: /Find photos/ }).focus();
      fireEvent.keyDown(document.activeElement!, { key: "ArrowRight" });
      expect(shown()).toBe(id(2));
      expect(screen.queryByText("Click the picked picture first, then press Right.")).toBeNull();
      expect(server.posts).toEqual([]);
    },
  );

  it.each(goingOn)("keeps a photo answered upright where picture 1 is picked, going on by %s with nothing sent", async (_, go) => {
    const server = await answeredAs("upright");
    pickByMouse(1);
    expect(tile(1).getAttribute("aria-pressed")).toBe("true");
    expect(facts()).toBe("Answered: 1 is upright");
    go();
    expect(shown()).toBe(id(2));
    back();
    expect(tile(1).getAttribute("aria-pressed")).toBe("false");
    expect(offered()).toBe(true);
    expect(server.posts).toEqual([]);
  });

  it("shows the stored answer beside a new pick until it is recorded, and records it on Enter", async () => {
    const server = await answeredAs("unclear");
    pickByMouse(3);
    expect(facts()).toBe("Answered: Can't tell. New: turn 180°");
    expect(tile(3).getAttribute("aria-pressed")).toBe("true");
    expect(server.posts).toEqual([]);
    // D with a turn picked records nothing, as on a photo not yet answered.
    key("d");
    expect(note()).toBe("Turn 180° is picked. Enter accepts it, or pick 1.");
    // X is the stored answer, so it takes the place of the pick.
    key("x");
    expect(facts()).toBe("Answered: Can't tell");
    expect(tile(3).getAttribute("aria-pressed")).toBe("false");
    expect(server.posts).toEqual([]);
    key("3");
    key("Enter");
    await waitFor(() => expect(stored(server)).toEqual([[id(1), 180]]));
    expect(posts(server)).toEqual([correction(180)]);
  });

  it.each<[string, () => void]>([
    ["Previous", back],
    ["Left", () => key("ArrowLeft")],
  ])("drops a pick left by %s, so going on past the photo again records nothing", async (_, leave) => {
    const server = await open(3);
    key("d");
    await waitFor(() => expect(shown()).toBe(id(2)));
    key("d");
    await waitFor(() => expect(shown()).toBe(id(3)));
    await waitFor(() => expect(server.posts.length).toBe(2));
    back();
    server.posts.length = 0;
    pickByMouse(2);
    leave();
    expect(shown()).toBe(id(1));
    key("ArrowRight");
    expect(shown()).toBe(id(2));
    expect(facts()).toBe("Answered: 1 is upright");
    expect(tile(2).getAttribute("aria-pressed")).toBe("false");
    key("ArrowRight");
    expect(shown()).toBe(id(3));
    expect(server.posts).toEqual([]);
  });

  const gated = () => {
    let release = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    return { gate, release };
  };

  it("takes no D or X while a correction is on its way, and drops what it said of the old answer", async () => {
    const server = await answeredAs("upright");
    const { gate, release } = gated();
    server.postGate = gate;
    key("d");
    expect(note()).toBe("Already answered: 1 is upright.");
    pickByMouse(2);
    next();
    back();
    for (const name of ["d", "x"]) {
      key(name);
      expect(note()).toBe("Photo 000001: Wait until the dismiss, restore, correction, or unpair is answered and the queue is read again.");
    }
    release();
    await waitFor(() => expect(stored(server)).toEqual([[id(1), 90]]));
    expect(posts(server)).toEqual([correction(90)]);
    expect(screen.queryByText(/Already answered/)).toBeNull();
  });

  it.each<[Kind, () => void]>([
    ["turn", () => pickByMouse(2)],
    ["unclear", () => key("x")],
  ])("asks before the page is left while a correction to %s is on its way", async (kind, pick) => {
    const server = await answeredAs("upright");
    const leaving = () => !fireEvent(window, new Event("beforeunload", { cancelable: true }));
    expect(leaving()).toBe(false);
    const { gate, release } = gated();
    server.postGate = gate;
    pick();
    if (kind === "turn") next();
    expect(leaving()).toBe(true);
    release();
    await waitFor(() => expect(leaving()).toBe(false));
  });

  // Answers each correction with a failure, before the server stores it or after.
  const failing = (after: boolean, readsToo = false) => {
    const real = globalThis.fetch;
    const lost = () => Promise.resolve({ headers: FROM_APP, ok: false, status: 502, json: () => Promise.resolve({ detail: "Lost" }), text: () => Promise.resolve('{"detail":"Lost"}') });
    let failed = false;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url.endsWith("/correct")) {
        failed = true;
        return after ? real(url, init).then(lost) : lost();
      }
      return readsToo && failed ? lost() : real(url, init);
    });
    return () => vi.stubGlobal("fetch", real);
  };
  const notSaved = "Photo 000001 was not saved. Correction failed: Lost. The new answer was not saved, and the old one stands.";
  const unsaved = () => screen.getByTestId("unsaved").textContent;

  it.each<[Kind, Kind]>([
    ["upright", "unclear"],
    ["upright", "turn"],
    ["unclear", "upright"],
    ["unclear", "turn"],
  ])("says a correction of %s to %s was not saved, keeps the old answer, and takes it again", async (from, to) => {
    const server = await answeredAs(from);
    const mend = failing(false);
    answer(to, "key", 2);
    await waitFor(() => expect(unsaved()).toContain(notSaved));
    expect(server.queue[0].dismiss_answer).toBe(from);
    mend();
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    expect(shown()).toBe(id(1));
    expect(facts()).toBe(`Answered: ${from === "upright" ? "1 is upright" : "Can't tell"}`);
    expect(ringed()).toBe(0);
    server.posts.length = 0;
    answer(to, "key", 2);
    await waitFor(() => expect(posts(server)).toEqual([correction(to === "turn" ? 90 : to)]));
  });

  it.each<[Kind]>([["unclear"], ["turn"]])("says nothing was lost where only the reply to a correction to %s was", async (to) => {
    const server = await answeredAs("upright");
    failing(true);
    answer(to, "key", 2);
    await waitFor(() => expect(server.queue[0].status).toBe(to === "turn" ? "pending" : "dismissed"));
    await waitFor(() => expect(screen.queryByTestId("unsaved")).toBeNull());
    await waitFor(() => expect(screen.getByTestId("answer-progress").textContent).toContain("1 of 2 answered, 1 left"));
    back();
    expect(shown()).toBe(id(1));
    expect(facts()).toBe(to === "turn" ? "Turn 90° clockwise: queued for apply (1 queued)" : "Answered: Can't tell");
    expect(screen.queryByTestId("answer-error")).toBeNull();
    expect(server.posts.length).toBe(1);
  });

  it.each(PROXY_REPLIES)("says after %s that a correction is not known to be saved, and shows the stored answer", async (_name, reply, reason) => {
    const server = await answeredAs("upright");
    const app = globalThis.fetch;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => (url.endsWith("/correct") ? Promise.resolve(reply()) : app(url, init)));
    answer("unclear", "key", 2);
    await waitFor(() => expect(unsaved()).toContain(`Photo 000001: Not known to be saved: ${reason}.`));
    expect(unsaved()).not.toContain("Correction failed");
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    expect(facts()).toBe("Answered: 1 is upright");
    expect(server.queue[0].dismiss_answer).toBe("upright");
  });

  // The photo's edits move on, and another write leaves the same answer on it for the new ones.
  const answeredElsewhere = (server: Server, to: "unclear" | "turn") => {
    const status: SuspectStatus = to === "turn" ? "pending" : "dismissed";
    server.queue = server.queue.map((item, n) => (n === 0 ? { ...item, edits_fingerprint: "moved", status, dismiss_answer: to === "turn" ? null : to } : item));
    if (to === "turn") server.turns.held.push({ asset_id: id(1), turn: 90, edits_fingerprint: "moved" });
  };

  it.each<[Kind & ("unclear" | "turn")]>([["unclear"], ["turn"]])("does not count a refused correction to %s as stored by the same answer for other edits", async (to) => {
    const server = await answeredAs("upright");
    answeredElsewhere(server, to);
    answer(to, "key", 2);
    const told = `Photo 000001 was not saved. Correction failed: ${MOVED_ON} The photo changed since its card showed it, and it now holds that answer.`;
    await waitFor(() => expect(screen.getByTestId("unsaved").querySelector("span")!.textContent).toBe(told));
  });

  it.each<[Kind & ("unclear" | "turn")]>([["unclear"], ["turn"]])("does not count a lost correction to %s as stored by the same answer for other edits", async (to) => {
    const server = await answeredAs("upright");
    answeredElsewhere(server, to);
    const app = globalThis.fetch;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => (url.endsWith("/correct") ? Promise.resolve(PROXY_REPLIES[0][1]()) : app(url, init)));
    const reads = server.gets.length;
    answer(to, "key", 2);
    await waitFor(() => expect(server.gets.length).toBeGreaterThan(reads));
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(unsaved()).toContain(`Photo 000001: Not known to be saved: ${PROXY_REPLIES[0][2]}.`);
  });

  it("claims no stored answer where the list cannot be read after a failure", async () => {
    const server = await answeredAs("upright");
    failing(false, true);
    answer("unclear", "key", 2);
    await waitFor(() => expect(unsaved()).toContain("Correction failed: Lost. The new answer may not have been saved."));
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    expect(facts()).toBe("Answered: dismissed");
    expect(server.queue[0].dismiss_answer).toBe("upright");
  });

  it.each<[string, () => void]>([
    ["D", () => key("d")],
    ["X", () => key("x")],
    [
      "a turn",
      () => {
        key("3");
        key("Enter");
      },
    ],
  ])("stays on a photo answered again by %s after a failed correction", async (name, again) => {
    const server = await answeredAs(name === "X" ? "upright" : "unclear");
    const mend = failing(false);
    answer("turn", "key", 2);
    await waitFor(() => expect(unsaved()).toContain("not saved"));
    mend();
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    server.posts.length = 0;
    again();
    await waitFor(() => expect(server.posts.length).toBe(1));
    await waitFor(() => expect(screen.queryByTestId("answer-error")).toBeNull());
    expect(shown()).toBe(id(1));
  });

  // A photo whose correction to a turn failed, shown again, where an answer then stays on screen.
  async function failedOnce(from: Kind) {
    const server = await answeredAs(from);
    const mend = failing(false);
    answer("turn", "key", 2);
    await waitFor(() => expect(unsaved()).toContain(notSaved));
    mend();
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    expect(shown()).toBe(id(1));
    server.posts.length = 0;
    return server;
  }
  const saved = () => screen.queryByTestId("saved-status")?.textContent;

  it.each<[number, "x" | "d", "upright" | "unclear"]>([
    [1, "x", "upright"],
    [2, "x", "upright"],
    [3, "x", "upright"],
    [4, "x", "upright"],
    [1, "d", "unclear"],
  ])("drops the pick of picture %s once %s is sent, so Right records nothing after it", async (number, name, from) => {
    const server = await failedOnce(from);
    pickByMouse(number);
    key(name);
    await waitFor(() => expect(saved()).toBe("Saved. Right goes on."));
    expect(shown()).toBe(id(1));
    expect(ringed()).toBe(0);
    expect(facts()).toBe(`Answered: ${name === "x" ? "Can't tell" : "1 is upright"}`);
    key("ArrowRight");
    expect(shown()).toBe(id(2));
    expect(server.posts.length).toBe(1);
  });

  it.each([2, 3, 4])("records nothing by D where the turn of picture %s is picked", async (number) => {
    const server = await failedOnce("unclear");
    pickByMouse(number);
    key("d");
    expect(note()).toContain("is picked. Enter accepts it, or pick 1.");
    expect(ringed()).toBe(1);
    expect(server.posts).toEqual([]);
  });

  it.each<[string, () => void]>([
    ["the button", () => press(/^Turn 90/)],
    ["Enter", () => key("Enter")],
    ["Right", () => key("ArrowRight")],
  ])("keeps a turn just saved by %s on screen, and takes no Enter for a moment", async (_, send) => {
    const server = await failedOnce("unclear");
    pickByMouse(2);
    send();
    await waitFor(() => expect(saved()).toBe("Saved. Right goes on."));
    key("Enter");
    expect(note()).toBe("The answer was only just saved, so it waits a moment");
    expect(shown()).toBe(id(1));
    expect(stored(server)).toEqual([[id(1), 90]]);
    expect(server.turns.writes).toEqual([]);
  });

  const sentence = (end: string) => `Photo 000001 was not saved. Correction failed: ${MOVED_ON} ${end}`;

  it.each<["upright" | "unclear", string, "upright" | "unclear" | 180, () => void]>([
    ["upright", "a turn", 180, () => answer("turn", "mouse", 3)],
    ["upright", "X", "unclear", () => key("x")],
    ["unclear", "D", "upright", () => key("d")],
  ])("shows a photo edited since its answer of %s as it is now, and corrects it by %s on the next try", async (from, _, to, send) => {
    const server = await answeredAs(from);
    server.queue = server.queue.map((item, n) => (n === 0 ? { ...item, edits_fingerprint: "moved" } : item));
    let release = () => {};
    server.gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    send();
    // The exact sentence, before the read is back and after it.
    await waitFor(() => expect(screen.getByTestId("unsaved").querySelector("span")!.textContent).toBe(sentence("The new answer may not have been saved.")));
    server.gate = null;
    release();
    await waitFor(() => expect(screen.getByTestId("unsaved").querySelector("span")!.textContent).toBe(sentence("The new answer was not saved, and the old one stands.")));
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    expect(shown()).toBe(id(1));
    expect(ringed()).toBe(0);
    server.posts.length = 0;
    send();
    await waitFor(() => expect(posts(server)).toEqual([["correct", { asset_id: id(1), answer: to, edits_fingerprint: "moved" }]]));
    await waitFor(() => expect(to === 180 ? stored(server) : server.queue[0].dismiss_answer).toEqual(to === 180 ? [[id(1), 180]] : to));
  });

  it("tells of a failed correction in the grid too", async () => {
    await answeredAs("upright");
    failing(false);
    answer("turn", "mouse", 2);
    fireEvent.click(screen.getByRole("radio", { name: "Grid" }));
    await waitFor(() => expect(document.body.textContent).toContain("The new answer was not saved, and the old one stands."));
    expect(document.body.textContent).toContain("Photo 000001");
  });

  it("takes no pick, D, or X on an answered photo until its picture has loaded, while Remove answer does not wait", async () => {
    const server = await answeredAs("upright");
    for (const name of ["2", "x"]) fireEvent.keyDown(document.body, { key: name });
    fireEvent.click(tile(2), { detail: 1 });
    expect(note()).toBe("Wait for the picture to load");
    expect(tile(2).getAttribute("aria-pressed")).toBe("false");
    expect(server.posts).toEqual([]);
    fireEvent.click(button(/^Remove answer/), { detail: 1 });
    await waitFor(() => expect(posts(server)).toEqual([["restore", { asset_ids: [id(1)] }]]));
  });

  const pressMain = (by: By) => {
    if (by === "key") key("Enter");
    else {
      load();
      fireEvent.click(main(), { detail: 1 });
    }
  };

  it.each<[By]>([["mouse"], ["key"]])("keeps the stored answer where a correction failed twice and it is sent again, by %s", async (by) => {
    const server = await answeredAs("upright");
    failing(false);
    pickByMouse(2);
    pressMain(by);
    await waitFor(() => expect(unsaved()).toContain(notSaved));
    fireEvent.click(screen.getByRole("button", { name: "Show that photo" }));
    pickByMouse(2);
    pressMain(by);
    await waitFor(() => expect(screen.getByTestId("answer-error").textContent).toContain("Correction failed"));
    await waitFor(() => expect(main().textContent).toBe("AcceptEnter"));
    await settle();
    expect(shown()).toBe(id(1));
    expect(main().getAttribute("aria-disabled")).toBe("true");
    pressMain(by);
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    if (by === "key") expect(note()).toBe(already);
    expect(server.posts).toEqual([]);
    expect(server.queue[0].dismiss_answer).toBe("upright");
  });

  it.each<[By]>([["mouse"], ["key"]])("keeps the stored answer where a pick was refused before the picture loaded, by %s", async (by) => {
    const server = await answeredAs("upright");
    const unloaded = () => (by === "key" ? fireEvent.keyDown(document.body, { key: "Enter" }) : fireEvent.click(main(), { detail: 1 }));
    fireEvent.keyDown(document.body, { key: "3" });
    unloaded();
    expect(note()).toBe("Wait for the picture to load");
    pressMain(by);
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    if (by === "key") expect(note()).toBe(already);
    expect(server.posts).toEqual([]);
    expect(server.queue[0].dismiss_answer).toBe("upright");
  });

  it.each((["upright", "unclear"] as const).flatMap((kind) => (["mouse", "key"] as const).map((by): [Kind, By] => [kind, by])))(
    "changes nothing on the main answer of a photo answered %s with no pick, by %s, also after the same answer again",
    async (kind, by) => {
      const server = await answeredAs(kind);
      for (const again of [false, true]) {
        if (again) same(kind, by);
        expect(main().textContent).toBe("AcceptEnter");
        expect(main().getAttribute("aria-disabled")).toBe("true");
        pressMain(by);
        if (by === "key") expect(note()).toBe(already);
      }
      await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
      expect(shown()).toBe(id(1));
      expect(server.posts).toEqual([]);
      expect(server.queue[0].dismiss_answer).toBe(kind);
    },
  );

  it.each<[By]>([["mouse"], ["key"]])("goes on from a queued turn and keeps it, by %s", async (by) => {
    const server = await answeredAs("turn");
    const writes = server.turns.writes.length;
    expect(main().getAttribute("aria-pressed")).toBe("true");
    pressMain(by);
    expect(shown()).toBe(id(2));
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(server.turns.writes).toHaveLength(writes);
    expect(stored(server)).toEqual([[id(1), 90]]);
  });

  it.each<[Kind]>([["upright"], ["unclear"], ["turn"]])("removes the answer of a photo answered %s with its own button", async (kind) => {
    const server = await answeredAs(kind);
    expect(offered()).toBe(true);
    press(/^Remove answer/);
    expect(offered()).toBe(false);
    await waitFor(() => expect(note()).toBe(removed));
    await waitFor(() => expect(stored(server)).toEqual([]));
    await waitFor(() => expect(server.queue[0].status).toBe("pending"));
    expect(posts(server)).toEqual(kind === "turn" ? [] : [["restore", { asset_ids: [id(1)] }]]);
    expect(shown()).toBe(id(1));
    expect(offered()).toBe(false);
  });

  const lose = (end: string) => {
    const real = globalThis.fetch;
    const lost = () => Promise.resolve({ headers: FROM_APP, ok: false, status: 502, json: () => Promise.resolve({ detail: "Lost" }), text: () => Promise.resolve('{"detail":"Lost"}') });
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => (url.endsWith(end) && init?.method === "POST" ? lost() : real(url, init)));
  };

  it("takes back that a queued turn's answer is removed where the removal fails", async () => {
    const server = await answeredAs("turn");
    lose("/turns/remove");
    press(/^Remove answer/);
    await screen.findByTestId("turns-failed");
    await waitFor(() => expect(main().getAttribute("aria-pressed")).toBe("true"));
    expect(screen.queryByText(removed)).toBeNull();
    expect(stored(server)).toEqual([[id(1), 90]]);
  });

  it("names Remove answer in the failure of a dismissed photo's removal", async () => {
    await answeredAs("upright");
    lose("/restore");
    press(/^Remove answer/);
    await screen.findByText(/Remove answer failed: Lost/);
    expect(screen.queryByText(removed)).toBeNull();
    expect(screen.queryByText(/Restore failed/)).toBeNull();
  });

  const wait = "Photo 000001: Wait until the dismiss, restore, correction, or unpair is answered and the queue is read again.";

  it.each(["removal", "correction"])("gives Enter the same reason as D and X while a %s is on its way", async (what) => {
    const server = await answeredAs("upright");
    key("Enter");
    expect(note()).toBe(already);
    server.postGate = new Promise<void>(() => {});
    if (what === "removal") press(/^Remove answer/);
    else {
      pickByMouse(3);
      key("Enter");
      back();
    }
    expect(shown()).toBe(id(1));
    key("Enter");
    expect(note()).toBe(wait);
    for (const name of ["x", "d"]) {
      key(name);
      expect(note()).toBe(wait);
    }
  });

  it("gives each photo its own Remove answer button, so the focus carries over to none", async () => {
    await answeredAs("upright");
    key("ArrowRight");
    key("d");
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("0 suspects"));
    back();
    const first = await screen.findByRole("button", { name: "Remove answer" });
    first.focus();
    fireEvent.click(screen.getByRole("button", { name: "Previous photo" }));
    const second = await screen.findByRole("button", { name: "Remove answer" });
    expect(second).not.toBe(first);
    expect(document.activeElement).not.toBe(second);
  });

  it("offers no removal on an unanswered photo", async () => {
    await open();
    load();
    expect(offered()).toBe(false);
  });
});

describe("a double click on a picture, one at a time", () => {
  const id = (n: number) => suspect(n).asset_id;
  const shown = () => screen.queryByTestId("single-photo")?.dataset.assetId ?? null;
  const load = () => act(() => screen.queryAllByTestId("turn-tile").forEach((tile) => void fireEvent.load(tile.querySelector("img")!)));
  const tile = (number: number) => screen.getByRole("button", { name: new RegExp(`key ${number}\\)$`) });
  const click = (number: number, detail: number) => fireEvent.click(tile(number), { detail });
  const double = (number: number) => {
    load();
    click(number, 1);
    click(number, 2);
  };
  const posts = (server: Server) => server.posts.map((post) => post.url.replace("/api/orientation/", ""));
  const stored = (server: Server) => server.turns.held.map((turn) => [turn.asset_id, turn.turn]);
  const quiet = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 20)));

  async function open(count = 3) {
    window.localStorage.setItem("immichmerge.orientationLayout", "single");
    const server = serve(Array.from({ length: count }, (_, n) => suspect(n + 1)));
    render(<Harness />);
    await waitFor(() => expect(shown()).toBe(id(1)));
    return server;
  }

  it("keeps the photo as is on picture 1, and goes on", async () => {
    const server = await open();
    double(1);
    expect(shown()).toBe(id(2));
    await waitFor(() => expect(posts(server)).toEqual(["dismiss"]));
    expect(stored(server)).toEqual([]);
  });

  it.each([
    [2, 90],
    [3, 180],
    [4, 270],
  ])("accepts the turn of picture %s, and goes on", async (number, turn) => {
    const server = await open();
    double(number);
    expect(shown()).toBe(id(2));
    await waitFor(() => expect(stored(server)).toEqual([[id(1), turn]]));
    expect(server.posts).toEqual([]);
  });

  it("picks on a single click at once, and records nothing by it", async () => {
    const server = await open();
    load();
    click(2, 1);
    expect(tile(2).getAttribute("aria-pressed")).toBe("true");
    await quiet();
    expect(shown()).toBe(id(1));
    expect(stored(server)).toEqual([]);
  });

  it("does nothing on the next photo with a third click of the same burst", async () => {
    const server = await open();
    double(2);
    load();
    click(1, 3);
    click(1, 4);
    expect(shown()).toBe(id(2));
    expect(tile(1).getAttribute("aria-pressed")).toBe("false");
    await quiet();
    expect(server.posts).toEqual([]);
    expect(stored(server)).toEqual([[id(1), 90]]);
  });

  it("records nothing for two quick clicks on two pictures, and picks the second", async () => {
    const server = await open();
    load();
    click(2, 1);
    click(3, 2);
    expect(tile(3).getAttribute("aria-pressed")).toBe("true");
    await quiet();
    expect(shown()).toBe(id(1));
    expect(stored(server)).toEqual([]);
  });

  it("records nothing where the first click came before the picture had loaded", async () => {
    const server = await open();
    click(1, 1);
    load();
    click(1, 2);
    await quiet();
    expect(shown()).toBe(id(1));
    expect(server.posts).toEqual([]);
  });

  it("records nothing while zoomed, after a drag, or by another mouse button", async () => {
    const server = await open();
    load();
    fireEvent.keyDown(document.body, { key: "z" });
    double(2);
    expect(shown()).toBe(id(1));
    fireEvent.keyDown(document.body, { key: "z" });
    // jsdom captures no pointer.
    Object.assign(tile(1), { setPointerCapture: () => {} });
    click(1, 1);
    fireEvent.pointerDown(tile(1), { clientX: 0, clientY: 0, button: 0 });
    fireEvent.click(tile(1), { clientX: 50, clientY: 0, detail: 1 });
    click(1, 2);
    fireEvent.contextMenu(tile(3));
    fireEvent(tile(3), new MouseEvent("auxclick", { bubbles: true, button: 1, detail: 2 }));
    await quiet();
    expect(shown()).toBe(id(1));
    expect(server.posts).toEqual([]);
    expect(stored(server)).toEqual([]);
  });

  it("goes on from an accepted turn's own picture and changes nothing", async () => {
    const server = await open();
    double(2);
    await waitFor(() => expect(stored(server)).toEqual([[id(1), 90]]));
    fireEvent.click(screen.getByRole("button", { name: "Previous photo" }));
    expect(shown()).toBe(id(1));
    const writes = server.turns.writes.length;
    double(2);
    expect(shown()).toBe(id(2));
    await quiet();
    expect(server.turns.writes).toHaveLength(writes);
    expect(stored(server)).toEqual([[id(1), 90]]);
  });

  it("corrects a dismissed photo's answer", async () => {
    const server = await open();
    double(1);
    await waitFor(() => expect(screen.getByTestId("suspect-count").textContent).toBe("2 suspects"));
    fireEvent.click(screen.getByRole("button", { name: "Previous photo" }));
    double(3);
    await waitFor(() => expect(stored(server)).toEqual([[id(1), 180]]));
    expect(posts(server)).toEqual(["dismiss", "correct"]);
  });
});
