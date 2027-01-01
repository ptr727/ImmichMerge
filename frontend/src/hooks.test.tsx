import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { useLayoutEffect } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CACHE_LIMIT, MERGE_POLL_MS, clearJsonCache, useCandidates, useCurrentRunPolling, useJson, useLocationChange, useMergePolling, usePeople, useStore, type RefreshResult } from "./hooks";
import { DEFAULT_PEOPLE_QUERY, PEOPLE_PAGE } from "./people";
import { FROM_APP, PROXY_REPLIES, proxied } from "./testStubs";
import type { CandidatesResponse, PeopleQuery, Person } from "./types";

function response(anchor: string): CandidatesResponse {
  return { anchor_id: anchor, cap: 0.6, method: "exact", anchor_faces: 1, candidate_faces: 0, survivors: 0, seconds: 0, assignment_generation: 0, dismissed: [], candidates: [] };
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("useCandidates", () => {
  it("applies a late answer for an earlier anchor to nothing, even when the request ignores its abort", async () => {
    const pending = new Map<string, (value: unknown) => void>();
    const requests: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => {
        requests.push(url);
        return new Promise((resolve) => pending.set(url, resolve));
      }),
    );
    const answer = (anchor: string) =>
      pending.get(`/api/candidates?anchor=${anchor}`)?.({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(response(anchor)) });

    const { result, rerender } = renderHook(({ anchor }) => useCandidates(anchor), { initialProps: { anchor: "a" } });
    rerender({ anchor: "b" });
    expect(requests).toEqual(["/api/candidates?anchor=a", "/api/candidates?anchor=b"]);
    await act(async () => answer("b"));
    await waitFor(() => expect(result.current.data?.anchor_id).toBe("b"));
    await act(async () => answer("a"));
    expect(result.current.data?.anchor_id).toBe("b");
  });

  it("keeps the previous result while the next anchor loads and makes one request per anchor", async () => {
    const fetchMock = vi.fn((url: string) => {
      const anchor = new URL(url, "http://x").searchParams.get("anchor") ?? "";
      return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(response(anchor)) });
    });
    vi.stubGlobal("fetch", fetchMock);
    const { result, rerender } = renderHook(({ anchor }) => useCandidates(anchor), { initialProps: { anchor: "a" } });
    await waitFor(() => expect(result.current.data?.anchor_id).toBe("a"));
    rerender({ anchor: "b" });
    expect(result.current.loading).toBe(true);
    expect(result.current.data?.anchor_id).toBe("a");
    await waitFor(() => expect(result.current.data?.anchor_id).toBe("b"));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("reports the server's reason for a failure and retries", async () => {
    let fail = true;
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(fail ? { headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve('{"detail":"Immich\'s database is down"}') } : { headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(response("a")) }),
      ),
    );
    const { result } = renderHook(() => useCandidates("a"));
    await waitFor(() => expect(result.current.error).toBe("Immich's database is down"));
    fail = false;
    act(() => result.current.retry());
    await waitFor(() => expect(result.current.data?.anchor_id).toBe("a"));
    expect(result.current.error).toBeNull();
  });
});

describe("useCandidates when the store is not ready", () => {
  it("asks for the store's state on a 503 and on no other failure", async () => {
    let status = 503;
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve({ headers: FROM_APP, ok: false, status, text: () => Promise.resolve("{}") })));
    const onNotReady = vi.fn();
    const { result } = renderHook(() => useCandidates("a", onNotReady));
    await waitFor(() => expect(result.current.error).toContain("HTTP 503"));
    expect(onNotReady).toHaveBeenCalledTimes(1);
    status = 500;
    act(() => result.current.retry());
    await waitFor(() => expect(result.current.error).toContain("HTTP 500"));
    expect(onNotReady).toHaveBeenCalledTimes(1);
  });
});

describe("useJson after a cache clear", () => {
  it("fetches again in a child whose parent clears the cache in its effect", async () => {
    const { clearJsonCache, useJson } = await import("./hooks");
    const { useEffect } = await import("react");
    const { render, screen } = await import("@testing-library/react");
    const fetchMock = vi.fn(() => Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve({ name: "x" }) }));
    vi.stubGlobal("fetch", fetchMock);
    // Warm the cache so the child's first effect finds an answer and skips its fetch.
    const warm = renderHook(() => useJson<{ name: string }>("/api/warm"));
    await waitFor(() => expect(warm.result.current.data?.name).toBe("x"));
    warm.unmount();
    fetchMock.mockClear();

    function Child() {
      const state = useJson<{ name: string }>("/api/warm");
      return <p>{state.loading ? "loading" : (state.data?.name ?? "none")}</p>;
    }
    function Parent() {
      useEffect(() => clearJsonCache(), []);
      return <Child />;
    }
    render(<Parent />);
    await waitFor(() => expect(screen.getByText("x")).toBeTruthy());
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

function peoplePage(total: number, offset: number): { total: number; people: Person[] } {
  const count = Math.max(0, Math.min(PEOPLE_PAGE, total - offset));
  return {
    total,
    people: Array.from({ length: count }, (_, i) => ({ id: `p${offset + i}`, name: null, is_hidden: false, face_count: 1, thumbnail_face_id: `f${offset + i}` })),
  };
}

describe("usePeople", () => {
  const listFetch = (total: (url: URL) => number) =>
    vi.fn((url: string) => {
      const parsed = new URL(url, "http://x");
      return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(peoplePage(total(parsed), Number(parsed.searchParams.get("offset")))) });
    });

  it("loads the first page for the total and the others only when asked, each once", async () => {
    const fetchMock = listFetch(() => 350);
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(({ query }) => usePeople(query), { initialProps: { query: DEFAULT_PEOPLE_QUERY } });
    await waitFor(() => expect(result.current.total).toBe(350));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    act(() => result.current.ensure(210, 230));
    act(() => result.current.ensure(210, 230));
    await waitFor(() => expect(result.current.pages.has(2)).toBe(true));
    expect(fetchMock.mock.calls.map(([url]) => new URL(url, "http://x").searchParams.get("offset"))).toEqual(["0", "200"]);
    act(() => result.current.ensure(0, 5, 400));
    await waitFor(() => expect(result.current.pages.size).toBe(4));
    expect([...result.current.pages.keys()].sort()).toEqual([0, 1, 2, 3]);
  });

  it("starts over when the query changes and drops what the earlier query loaded", async () => {
    vi.stubGlobal("fetch", listFetch((url) => (url.searchParams.get("named") === "named" ? 7 : 350)));
    const { result, rerender } = renderHook(({ query }) => usePeople(query), { initialProps: { query: DEFAULT_PEOPLE_QUERY } });
    await waitFor(() => expect(result.current.total).toBe(350));
    const named: PeopleQuery = { ...DEFAULT_PEOPLE_QUERY, named: "named" };
    rerender({ query: named });
    expect(result.current.total).toBeNull();
    expect(result.current.pages.size).toBe(0);
    await waitFor(() => expect(result.current.total).toBe(7));
    expect(result.current.pages.size).toBe(1);
  });

  it("ignores a late answer for a query that is no longer current", async () => {
    const pending = new Map<string, (value: unknown) => void>();
    vi.stubGlobal("fetch", vi.fn((url: string) => new Promise((resolve) => pending.set(new URL(url, "http://x").searchParams.get("q") ?? "", resolve))));
    const answer = (q: string, total: number) => pending.get(q)?.({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(peoplePage(total, 0)) });
    const { result, rerender } = renderHook(({ query }) => usePeople(query), { initialProps: { query: { ...DEFAULT_PEOPLE_QUERY, q: "a" } } });
    rerender({ query: { ...DEFAULT_PEOPLE_QUERY, q: "b" } });
    await act(async () => answer("b", 5));
    await waitFor(() => expect(result.current.total).toBe(5));
    await act(async () => answer("a", 99));
    expect(result.current.total).toBe(5);
  });

  it("reports a failed first page", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve({ headers: FROM_APP, ok: false, status: 500, text: () => Promise.resolve("{}") })));
    const { result } = renderHook(() => usePeople(DEFAULT_PEOPLE_QUERY));
    await waitFor(() => expect(result.current.error).toContain("HTTP 500"));
    expect(result.current.total).toBeNull();
  });
});

const storeBody = (state: string) => ({ state, error: null, faces: 0, people: 0, named_people: 0, loose_faces: 0, dimension: 0, assignment_generation: 0, expected_faces: null });

describe("useStore cancel and refresh", () => {
  it("posts an empty JSON object to cancel and waits for the store to report cancelled", async () => {
    let state = "loading";
    const fetchMock = vi.fn((url: string, init?: RequestInit) => {
      if (url === "/api/store/cancel") {
        state = "cancelled";
        return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(storeBody("loading")) });
      }
      void init;
      return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(storeBody(state)) });
    });
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useStore());
    await waitFor(() => expect(result.current.data?.state).toBe("loading"));
    expect(result.current.cancelling).toBe(false);
    act(() => result.current.cancelLoad());
    expect(result.current.cancelling).toBe(true);
    const call = fetchMock.mock.calls.find(([url]) => url === "/api/store/cancel");
    expect(call?.[1]).toMatchObject({ method: "POST", body: "{}", headers: { "Content-Type": "application/json" } });
    await waitFor(() => expect(result.current.data?.state).toBe("cancelled"), { timeout: 4000 });
    expect(result.current.cancelling).toBe(false);
    expect(result.current.error).toBeNull();
  });

  it("aborts a refresh that is waiting and stops showing it as in progress", async () => {
    let signal: AbortSignal | undefined;
    let refreshInit: RequestInit | undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        if (url === "/api/refresh") {
          refreshInit = init;
          signal = init?.signal ?? undefined;
          return new Promise((_resolve, reject) => signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError"))));
        }
        return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(storeBody("cancelled")) });
      }),
    );
    const { result } = renderHook(() => useStore());
    await waitFor(() => expect(result.current.data?.state).toBe("cancelled"));
    let outcome: Promise<RefreshResult> | undefined;
    act(() => {
      outcome = result.current.refresh();
    });
    expect(result.current.refreshing).toBe(true);
    expect(refreshInit).toMatchObject({ method: "POST", body: "{}", headers: { "Content-Type": "application/json" } });
    act(() => result.current.cancelRefresh());
    expect(signal?.aborted).toBe(true);
    expect(result.current.refreshing).toBe(false);
    expect(result.current.error).toBeNull();
    await expect(outcome).resolves.toEqual({ status: null, error: null, lost: false });
  });

  it("polls again after a refresh that answers loading, until the store is ready", async () => {
    let polled = "ready";
    const fetchMock = vi.fn((url: string) => {
      if (url === "/api/refresh") {
        polled = "loading";
        return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(storeBody("loading")) });
      }
      return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(storeBody(polled)) });
    });
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useStore());
    await waitFor(() => expect(result.current.data?.state).toBe("ready"));
    const polls = () => fetchMock.mock.calls.filter(([url]) => url === "/api/store").length;
    const before = polls();

    let outcome: RefreshResult | undefined;
    await act(async () => {
      outcome = await result.current.refresh();
    });
    expect(outcome?.status?.state).toBe("loading");
    expect(outcome?.error).toBeNull();
    expect(result.current.data?.state).toBe("loading");
    await waitFor(() => expect(polls()).toBeGreaterThan(before));
    polled = "ready";
    await waitFor(() => expect(result.current.data?.state).toBe("ready"), { timeout: 4000 });
  });

  it("returns the error of a failed refresh with the state the store reports", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) =>
        Promise.resolve(
          url === "/api/refresh"
            ? { headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve("{}") }
            : { headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(storeBody("ready")) },
        ),
      ),
    );
    const { result } = renderHook(() => useStore());
    await waitFor(() => expect(result.current.data?.state).toBe("ready"));
    let outcome: RefreshResult | undefined;
    await act(async () => {
      outcome = await result.current.refresh();
    });
    expect(outcome?.status?.state).toBe("ready");
    expect(outcome?.error).toContain("502");
    expect(result.current.data?.state).toBe("ready");
    expect(result.current.error).toBeNull();
  });

  it("polls again after a refresh refused with 503 because a re-read is reloading the store", async () => {
    let polled = "ready";
    const fetchMock = vi.fn((url: string) => {
      if (url === "/api/refresh") {
        polled = "loading";
        return Promise.resolve({ headers: FROM_APP, ok: false, status: 503, text: () => Promise.resolve(JSON.stringify({ detail: { state: "loading", error: null } })) });
      }
      return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(storeBody(polled)) });
    });
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useStore());
    await waitFor(() => expect(result.current.data?.state).toBe("ready"));
    const polls = () => fetchMock.mock.calls.filter(([url]) => url === "/api/store").length;
    const before = polls();

    let outcome: RefreshResult | undefined;
    await act(async () => {
      outcome = await result.current.refresh();
    });
    expect(outcome?.status?.state).toBe("loading");
    expect(outcome?.error).toContain("503");
    expect(result.current.data?.state).toBe("loading");
    await waitFor(() => expect(polls()).toBeGreaterThan(before + 1), { timeout: 4000 });
    polled = "ready";
    await waitFor(() => expect(result.current.data?.state).toBe("ready"), { timeout: 4000 });
  });

  it("polls again after a recheck finds the store reloading", async () => {
    let polled = "ready";
    const fetchMock = vi.fn(() => Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(storeBody(polled)) }));
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useStore());
    await waitFor(() => expect(result.current.data?.state).toBe("ready"));
    polled = "loading";
    act(() => result.current.recheck());
    await waitFor(() => expect(result.current.data?.state).toBe("loading"));
    const before = fetchMock.mock.calls.length;
    await waitFor(() => expect(fetchMock.mock.calls.length).toBeGreaterThan(before), { timeout: 4000 });
    polled = "ready";
    await waitFor(() => expect(result.current.data?.state).toBe("ready"), { timeout: 4000 });
    expect(result.current.error).toBeNull();
  });

  it("keeps a failed retry's message while the poll of a store in error goes on, until the next refresh", async () => {
    let refreshOk = false;
    let polled = "error";
    const fetchMock = vi.fn((url: string) => {
      if (url === "/api/refresh") {
        if (refreshOk) polled = "loading";
        return Promise.resolve(
          refreshOk
            ? { headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(storeBody("loading")) }
            : { headers: FROM_APP, ok: false, status: 500, text: () => Promise.resolve(JSON.stringify({ detail: "the source is unreachable" })) },
        );
      }
      return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(storeBody(polled)) });
    });
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useStore());
    await waitFor(() => expect(result.current.data?.state).toBe("error"));

    await act(async () => {
      await result.current.refresh();
    });
    expect(result.current.error).toBe("the source is unreachable");
    const polls = () => fetchMock.mock.calls.filter(([url]) => url === "/api/store").length;
    const before = polls();
    await waitFor(() => expect(polls()).toBeGreaterThan(before + 1), { timeout: 4000 });
    expect(result.current.data?.state).toBe("error");
    expect(result.current.error).toBe("the source is unreachable");

    refreshOk = true;
    await act(async () => {
      await result.current.refresh();
    });
    expect(result.current.error).toBeNull();
    expect(result.current.data?.state).toBe("loading");
  });

  it("drops a failed refresh's message once the store reads ready, so a later failed store does not show it", async () => {
    let polled = "ready";
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) =>
        Promise.resolve(
          url === "/api/refresh" ? { headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve("{}") } : { headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(storeBody(polled)) },
        ),
      ),
    );
    const { result } = renderHook(() => useStore());
    await waitFor(() => expect(result.current.data?.state).toBe("ready"));
    await act(async () => {
      await result.current.refresh();
    });
    expect(result.current.error).toBeNull();
    polled = "error";
    act(() => result.current.recheck());
    await waitFor(() => expect(result.current.data?.state).toBe("error"));
    expect(result.current.error).toBeNull();
  });

  it("keeps the store it had and reports the store's failure when neither the refresh nor the store answers", async () => {
    let up = true;
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) =>
        Promise.resolve(
          up
            ? { headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(storeBody("ready")) }
            : { headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve(JSON.stringify({ detail: url === "/api/refresh" ? "the refresh failed" : "the store read failed" })) },
        ),
      ),
    );
    const { result } = renderHook(() => useStore());
    await waitFor(() => expect(result.current.data?.state).toBe("ready"));
    up = false;
    let outcome: RefreshResult | undefined;
    await act(async () => {
      outcome = await result.current.refresh();
    });
    expect(outcome?.status).toBeNull();
    expect(outcome?.error).toBe("the refresh failed");
    expect(result.current.data?.state).toBe("ready");
    expect(result.current.error).toBe("the store read failed");
  });
});

describe("useMergePolling", () => {
  const doc = (state: "running" | "done") => ({ run_id: "7", state });

  it("polls until the run is done and then stops", async () => {
    vi.useFakeTimers();
    let answers = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(() => {
        answers += 1;
        return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(doc(answers >= 3 ? "done" : "running")) });
      }),
    );
    const seen: string[] = [];
    renderHook(() => useMergePolling("7", (run) => seen.push(run.state)));
    for (let tick = 0; tick < 6; tick += 1) await act(() => vi.advanceTimersByTimeAsync(MERGE_POLL_MS));
    expect(seen).toEqual(["running", "running", "done"]);
    expect(answers).toBe(3);
    vi.useRealTimers();
  });

  it("stops polling when the component unmounts", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn(() => Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(doc("running")) }));
    vi.stubGlobal("fetch", fetchMock);
    const { unmount } = renderHook(() => useMergePolling("7", () => undefined));
    await act(() => vi.advanceTimersByTimeAsync(MERGE_POLL_MS * 2));
    const before = fetchMock.mock.calls.length;
    expect(before).toBeGreaterThan(0);
    unmount();
    await act(() => vi.advanceTimersByTimeAsync(MERGE_POLL_MS * 5));
    expect(fetchMock.mock.calls.length).toBe(before);
    vi.useRealTimers();
  });

  it("reads at once where the first wait is 0, and ends at a run not found where that is asked for", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn(() => Promise.resolve({ headers: FROM_APP, ok: false, status: 404, text: () => Promise.resolve("{}") }));
    vi.stubGlobal("fetch", fetchMock);
    const onMissing = vi.fn();
    const { result } = renderHook(() => useMergePolling("7", () => undefined, { firstMs: 0, onMissing }));
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(onMissing).toHaveBeenCalledTimes(1);
    await act(() => vi.advanceTimersByTimeAsync(MERGE_POLL_MS * 5));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(result.current).toBeNull();
    vi.useRealTimers();
  });

  it("reports a failed poll and keeps polling", async () => {
    vi.useFakeTimers();
    let fail = true;
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(fail ? { headers: FROM_APP, ok: false, status: 500, text: () => Promise.resolve("{}") } : { headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(doc("running")) })),
    );
    const { result } = renderHook(() => useMergePolling("7", () => undefined));
    await act(() => vi.advanceTimersByTimeAsync(MERGE_POLL_MS));
    expect(result.current).toContain("HTTP 500");
    fail = false;
    await act(() => vi.advanceTimersByTimeAsync(MERGE_POLL_MS));
    expect(result.current).toBeNull();
    vi.useRealTimers();
  });
});

describe("useJson when the cache drops a served url", () => {
  it("keeps the value a hook was served from the cache", async () => {
    clearJsonCache();
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve({ url }) })),
    );
    const first = renderHook(() => useJson<{ url: string }>("/x/0"));
    await waitFor(() => expect(first.result.current.data?.url).toBe("/x/0"));
    const served = renderHook(() => useJson<{ url: string }>("/x/0"));
    expect(served.result.current.data?.url).toBe("/x/0");
    // Fill the cache past its limit so the first url is evicted.
    for (let index = 1; index <= CACHE_LIMIT; index += 1) {
      const filler = renderHook(() => useJson<{ url: string }>(`/x/${index}`));
      await act(async () => {});
      expect(filler.result.current.data).not.toBeNull();
      filler.unmount();
    }
    const evicted = renderHook(() => useJson<{ url: string }>("/x/0"));
    expect(evicted.result.current.loading).toBe(true);
    evicted.unmount();
    served.rerender();
    expect(served.result.current.data?.url).toBe("/x/0");
    expect(served.result.current.loading).toBe(false);
    clearJsonCache();
  }, 30000);
});

describe("useCurrentRunPolling", () => {
  it("drops a failed read's error once its poll stops, so a restarted poll does not show it", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve({ headers: FROM_APP, ok: false, status: 500, text: () => Promise.resolve("{}") })),
    );
    const onCurrent = vi.fn();
    const polled = renderHook(({ active }) => useCurrentRunPolling(active, onCurrent), { initialProps: { active: true } });
    await waitFor(() => expect(polled.result.current).toBe("The server answered HTTP 500"), { timeout: 3000 });
    polled.rerender({ active: false });
    expect(polled.result.current).toBeNull();
    polled.rerender({ active: true });
    expect(polled.result.current).toBeNull();
  });
});

describe("useLocationChange", () => {
  it("hears a change that comes as soon as the page is on screen", () => {
    const handler = vi.fn();
    renderHook(() => {
      useLocationChange(handler);
      useLayoutEffect(() => {
        window.dispatchEvent(new PopStateEvent("popstate"));
      }, []);
    });
    expect(handler).toHaveBeenCalledOnce();
  });
});

describe("useStore after a write whose answer is lost", () => {
  const loading = async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(storeBody("loading")) })));
    const hook = renderHook(() => useStore());
    await waitFor(() => expect(hook.result.current.data?.state).toBe("loading"));
    return hook.result;
  };

  it.each(PROXY_REPLIES)("says after %s that the refresh is not known to have started", async (_name, reply, reason) => {
    const result = await loading();
    proxied((url) => url === "/api/refresh", reply);
    let answered: RefreshResult | undefined;
    await act(async () => void (answered = await result.current.refresh()));
    expect(answered?.error).toBe(`Not known whether the refresh started: ${reason}.`);
  });

  it.each(PROXY_REPLIES)("offers the stop of a load again after %s", async (_name, reply, reason) => {
    const result = await loading();
    proxied((url) => url === "/api/store/cancel", reply);
    act(() => result.current.cancelLoad());
    await waitFor(() => expect(result.current.cancelError).toBe(`Not known whether the stop arrived: ${reason}.`));
    expect(result.current.cancelling).toBe(false);
  });
});
