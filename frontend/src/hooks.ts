import { useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type PointerEvent as ReactPointerEvent, type RefObject } from "react";
import { ApiError, failureText, getJson, isAbort, isLostAnswer, isNotFound, messageOf, postJson } from "./api";
import { isCurrentResponse } from "./logic";
import { shortId } from "./merge";
import { PEOPLE_PAGE, missingPages, pagesForRange, peopleUrl, queryKey } from "./people";
import { noteEnded } from "./runWatch";
import type { ActiveRun, CandidatesResponse, MergeRun, PeoplePage, PeopleQuery, Person, StoreStatus } from "./types";
import type { Point } from "./zoom";

export const STORE_POLL_MS = 1500;
export const MERGE_POLL_MS = 500;

export interface RefreshResult {
  status: StoreStatus | null;
  error: string | null;
  // The answer to the refresh was lost, so `error` says it is not known whether it started.
  lost: boolean;
}

export interface StoreState {
  data: StoreStatus | null;
  error: string | null;
  errorLost: boolean;
  // Why the last stop of the load did not go through, or that it is not known to have, until the load ends.
  cancelError: string | null;
  // A refresh request is in flight.
  refreshing: boolean;
  // A cancel of the load was sent and the store has not reported cancelled yet.
  cancelling: boolean;
  refresh: () => Promise<RefreshResult>;
  recheck: () => void;
  cancelRefresh: () => void;
  cancelLoad: () => void;
}

// Polling stops once the store is ready, because a ready store only changes through an explicit refresh.
export function useStore(): StoreState {
  const [state, setState] = useState<{ data: StoreStatus | null; error: string | null; refreshError: { text: string; lost: boolean } | null }>({ data: null, error: null, refreshError: null });
  const [round, setRound] = useState(0);
  const settled = state.data?.state === "ready";

  const readStore = useCallback(
    (active: () => boolean = () => true): Promise<StoreStatus | null> =>
      getJson<StoreStatus>("/api/store").then(
        (data) => {
          if (!active()) return null;
          const past = data.state === "loading" || data.state === "ready";
          setState((previous) => ({ data, error: null, refreshError: past ? null : previous.refreshError }));
          return data;
        },
        (error: unknown) => {
          if (!active()) return null;
          setState((previous) => ({ ...previous, error: messageOf(error), refreshError: previous.data?.state === "ready" ? null : previous.refreshError }));
          return null;
        },
      ),
    [],
  );

  useEffect(() => {
    if (settled) return;
    let active = true;
    const load = () => void readStore(() => active);
    load();
    const timer = setInterval(load, STORE_POLL_MS);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, [settled, round, readStore]);

  const [refreshing, setRefreshing] = useState(false);
  const [cancelSent, setCancelSent] = useState(false);
  const [cancelError, setCancelError] = useState<string | null>(null);
  const refreshAbort = useRef<AbortController | null>(null);

  const reread = useCallback(
    (): Promise<StoreStatus | null> =>
      readStore().then((status) => {
        if (status !== null) setRound((previous) => previous + 1);
        return status;
      }),
    [readStore],
  );

  const recheck = useCallback(() => void reread(), [reread]);

  const refresh = useCallback((): Promise<RefreshResult> => {
    const controller = new AbortController();
    refreshAbort.current = controller;
    setRefreshing(true);
    setState((previous) => ({ ...previous, refreshError: null }));
    setCancelSent(false);
    setCancelError(null);
    return postJson<StoreStatus>("/api/refresh", {}, controller.signal)
      .then(
        (data): RefreshResult => {
          setState({ data, error: null, refreshError: null });
          setRound((previous) => previous + 1);
          return { status: data, error: null, lost: false };
        },
        (error: unknown): RefreshResult | Promise<RefreshResult> => {
          if (isAbort(error)) return { status: null, error: null, lost: false };
          const message = failureText(error, "whether the refresh started");
          const lost = isLostAnswer(error);
          setState((previous) => ({ ...previous, refreshError: { text: message, lost } }));
          return reread().then((status) => ({ status, error: message, lost }));
        },
      )
      .finally(() => {
        if (refreshAbort.current === controller) setRefreshing(false);
      });
  }, [reread]);

  // The server may already have the refresh.
  // Cancelling only stops waiting for its answer, and the poll reports the state.
  const cancelRefresh = useCallback(() => {
    refreshAbort.current?.abort();
    refreshAbort.current = null;
    setRefreshing(false);
    setRound((previous) => previous + 1);
  }, []);

  const loading = state.data?.state === "loading";
  if (cancelError !== null && state.data !== null && !loading) setCancelError(null);

  const cancelLoad = useCallback(() => {
    setCancelSent(true);
    setCancelError(null);
    setState((previous) => ({ ...previous, refreshError: null }));
    postJson("/api/store/cancel", {})
      .catch((error: unknown) => {
        // A 409 means the load already ended, which the poll shows.
        if (error instanceof ApiError && error.status === 409) return;
        if (isLostAnswer(error)) setCancelSent(false);
        setCancelError(failureText(error, "whether the stop arrived"));
      });
  }, []);

  const cancelling = cancelSent && loading;
  return { data: state.data, error: state.refreshError?.text ?? state.error, errorLost: state.refreshError?.lost === true, cancelError, refreshing, cancelling, refresh, recheck, cancelRefresh, cancelLoad };
}

export interface CandidatesState {
  data: CandidatesResponse | null;
  error: string | null;
  loading: boolean;
  retry: () => void;
}

// One request per anchor, never refetched by the controls.
// The previous result stays until its replacement arrives.
export function useCandidates(anchor: string | null, onNotReady?: () => void): CandidatesState {
  const [state, setState] = useState<{ data: CandidatesResponse | null; error: string | null; settled: string | null }>({
    data: null,
    error: null,
    settled: null,
  });
  const [attempt, setAttempt] = useState(0);
  const current = useRef<string | null>(anchor);

  useEffect(() => {
    current.current = anchor;
    if (anchor === null) return;
    const controller = new AbortController();
    getJson<CandidatesResponse>(`/api/candidates?anchor=${encodeURIComponent(anchor)}`, controller.signal).then(
      (data) => {
        if (isCurrentResponse(data.anchor_id, current.current)) setState({ data, error: null, settled: anchor });
      },
      (error: unknown) => {
        if (isAbort(error) || current.current !== anchor) return;
        setState((previous) => ({ data: previous.data, error: messageOf(error), settled: anchor }));
        if (error instanceof ApiError && error.status === 503) onNotReady?.();
      },
    );
    return () => controller.abort();
  }, [anchor, attempt, onNotReady]);

  const retry = useCallback(() => {
    setState((previous) => ({ ...previous, error: null, settled: null }));
    setAttempt((previous) => previous + 1);
  }, []);

  const loading = anchor !== null && state.settled !== anchor;
  return { data: state.data, error: loading ? null : state.error, loading, retry };
}

export interface JsonState<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
}

const cache = new Map<string, unknown>();
export const CACHE_LIMIT = 400;
let epoch = 0;
const listeners = new Set<() => void>();
const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => listeners.delete(listener);
};
const currentEpoch = () => epoch;

// Answers for a url are kept, so stepping back to a card shows its inspector at once.
// A cache clear bumps the epoch, which makes every mounted caller fetch again.
export function useJson<T>(url: string | null): JsonState<T> {
  const generation = useSyncExternalStore(subscribe, currentEpoch);
  const [state, setState] = useState<{ url: string | null; epoch: number; data: T | null; error: string | null }>({
    url: null,
    epoch: -1,
    data: null,
    error: null,
  });

  useEffect(() => {
    if (url === null || cache.has(url)) return;
    const controller = new AbortController();
    getJson<T>(url, controller.signal).then(
      (data) => {
        if (cache.size >= CACHE_LIMIT) cache.delete(cache.keys().next().value as string);
        cache.set(url, data);
        setState({ url, epoch: generation, data, error: null });
      },
      (error: unknown) => {
        if (!isAbort(error)) setState({ url, epoch: generation, data: null, error: messageOf(error) });
      },
    );
    return () => controller.abort();
  }, [url, generation]);

  if (url === null) return { data: null, error: null, loading: false };
  if (cache.has(url)) {
    const cached = cache.get(url) as T;
    if (state.url !== url || state.epoch !== generation || state.data !== cached) setState({ url, epoch: generation, data: cached, error: null });
    return { data: cached, error: null, loading: false };
  }
  if (state.url === url && state.epoch === generation) {
    return { data: state.data, error: state.error, loading: state.error === null && state.data === null };
  }
  return { data: null, error: null, loading: true };
}

export function usePerson(id: string | null): Person | null {
  return useJson<Person>(id === null ? null : `/api/people/${encodeURIComponent(id)}`).data;
}

export function personName(person: Person): string {
  return person.name || "Unnamed";
}

// A person's name, and the id's tail until the person is read or when it cannot be.
export function personLabel(person: Person | null, id: string): string {
  return person ? personName(person) : shortId(id);
}

export function usePersonName(id: string): string {
  return personLabel(usePerson(id), id);
}

export function useDebounced<T>(value: T, delayMs: number): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const timer = setTimeout(() => setDebounced(value), delayMs);
    return () => clearTimeout(timer);
  }, [value, delayMs]);
  return debounced;
}

export interface Size {
  width: number;
  height: number;
}

export function useSize(element: HTMLElement | null): Size {
  const [size, setSize] = useState<Size>({ width: 0, height: 0 });
  useLayoutEffect(() => {
    if (element === null) return;
    const keep = ({ width, height }: Size) => setSize((previous) => (previous.width === width && previous.height === height ? previous : { width, height }));
    // What the observer reports is drawn one paint late, so the first size is read here.
    const style = getComputedStyle(element);
    const side = (value: string) => parseFloat(value) || 0;
    keep({
      width: Math.max(0, element.clientWidth - side(style.paddingLeft) - side(style.paddingRight)),
      height: Math.max(0, element.clientHeight - side(style.paddingTop) - side(style.paddingBottom)),
    });
    const observer = new ResizeObserver(([entry]) => keep(entry.contentRect));
    observer.observe(element);
    return () => observer.disconnect();
  }, [element]);
  return size;
}

export function useSteadyBottom(frame: RefObject<HTMLElement | null>, dialog: RefObject<HTMLElement | null>): void {
  useLayoutEffect(() => {
    let next = 0;
    const hold = () => {
      if (frame.current === null || dialog.current === null) return;
      const { style } = frame.current;
      const below = frame.current.getBoundingClientRect().bottom - dialog.current.getBoundingClientRect().bottom;
      style.alignItems = "flex-end";
      style.paddingBottom = `${below}px`;
    };
    const center = () => {
      if (frame.current === null) return;
      const { style } = frame.current;
      style.alignItems = "";
      style.paddingBottom = "";
      cancelAnimationFrame(next);
      // A tile sheet takes its new height one paint after a resize, so the dialog is held from the frame after that.
      next = requestAnimationFrame(() => {
        next = requestAnimationFrame(hold);
      });
    };
    // The content that sizes itself does so after this effect and before the first paint.
    next = requestAnimationFrame(hold);
    window.addEventListener("resize", center);
    return () => {
      cancelAnimationFrame(next);
      window.removeEventListener("resize", center);
    };
  }, [frame, dialog]);
}

export function useZoomGestures(frame: HTMLElement | null, onZoom: (pointer: Point, factor: number) => void, onPan: (dx: number, dy: number) => void) {
  const drag = useRef<Point | null>(null);

  // React's wheel listener is passive, so it cannot keep the page from scrolling.
  useLayoutEffect(() => {
    if (frame === null) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const bounds = frame.getBoundingClientRect();
      onZoom({ x: event.clientX - bounds.left, y: event.clientY - bounds.top }, Math.exp(-event.deltaY * 0.002));
    };
    frame.addEventListener("wheel", onWheel, { passive: false });
    return () => frame.removeEventListener("wheel", onWheel);
  }, [frame, onZoom]);

  const end = () => {
    drag.current = null;
  };
  return {
    onPointerDown: (event: ReactPointerEvent<HTMLElement>) => {
      if (event.button !== 0 || (event.target as Element).closest("button, a") !== null) return;
      drag.current = { x: event.clientX, y: event.clientY };
      event.currentTarget.setPointerCapture?.(event.pointerId);
    },
    onPointerMove: (event: ReactPointerEvent<HTMLElement>) => {
      const from = drag.current;
      if (from === null) return;
      drag.current = { x: event.clientX, y: event.clientY };
      onPan(event.clientX - from.x, event.clientY - from.y);
    },
    onPointerUp: end,
    onPointerCancel: end,
  };
}

export function clearJsonCache(): void {
  cache.clear();
  epoch += 1;
  listeners.forEach((listener) => listener());
}

const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select, textarea, [tabindex]:not([tabindex="-1"])';

// Focuses the overlay on open, keeps Tab inside it, and gives focus back to whatever had it before.
export function useFocusTrap(ref: RefObject<HTMLElement | null>): void {
  useEffect(() => {
    const overlay = ref.current;
    if (overlay === null) return;
    const opener = document.activeElement;
    overlay.focus();
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Tab") return;
      const items = [...overlay.querySelectorAll<HTMLElement>(FOCUSABLE)];
      if (items.length === 0) {
        event.preventDefault();
        return;
      }
      const first = items[0];
      const last = items[items.length - 1];
      const active = document.activeElement;
      if (event.shiftKey && (active === first || active === overlay)) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && active === last) {
        event.preventDefault();
        first.focus();
      } else if (!overlay.contains(active)) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("keydown", onKey);
      if (opener instanceof HTMLElement) opener.focus({ preventScroll: true });
    };
  }, [ref]);
}

interface Listing {
  key: string;
  total: number | null;
  pages: Map<number, Person[]>;
  error: string | null;
}

const emptyListing = (key: string): Listing => ({ key, total: null, pages: new Map(), error: null });

export interface PeopleListing {
  total: number | null;
  pages: ReadonlyMap<number, readonly Person[]>;
  error: string | null;
  // Fetches the pages holding items first to last, and `ahead` items beyond each end, that are not loaded yet.
  ensure: (first: number, last: number, ahead?: number) => void;
}

// A listing for one query, loaded page by page.
// A new query starts over, and its first page gives the total.
export function usePeople(query: PeopleQuery, epoch = 0): PeopleListing {
  const key = `${queryKey(query)}#${epoch}`;
  const [state, setState] = useState<Listing>(() => emptyListing(""));
  const inflight = useRef(new Set<number>());
  const abort = useRef<AbortController | null>(null);
  const latest = useRef({ key, query });
  useEffect(() => {
    latest.current = { key, query };
  });

  const fetchPage = useCallback((page: number, forKey: string, forQuery: PeopleQuery, signal: AbortSignal) => {
    inflight.current.add(page);
    getJson<PeoplePage>(peopleUrl(forQuery, page * PEOPLE_PAGE, PEOPLE_PAGE), signal)
      .then(
        (data) =>
          setState((previous) => {
            // An answer for a query that is no longer current belongs to nothing.
            if (forKey !== latest.current.key) return previous;
            const base = previous.key === forKey ? previous : emptyListing(forKey);
            return { key: forKey, total: data.total, pages: new Map(base.pages).set(page, data.people), error: null };
          }),
        (error: unknown) => {
          if (isAbort(error) || forKey !== latest.current.key) return;
          setState((previous) => ({ ...(previous.key === forKey ? previous : emptyListing(forKey)), error: messageOf(error) }));
        },
      )
      .finally(() => inflight.current.delete(page));
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    abort.current = controller;
    inflight.current = new Set();
    fetchPage(0, latest.current.key, latest.current.query, controller.signal);
    return () => controller.abort();
  }, [key, fetchPage]);

  const current = state.key === key ? state : emptyListing(key);
  const { total, pages } = current;
  const ensure = useCallback(
    (first: number, last: number, ahead = 0) => {
      const controller = abort.current;
      if (total === null || controller === null) return;
      for (const page of missingPages(pagesForRange(first, last, total, ahead), pages, inflight.current)) {
        fetchPage(page, latest.current.key, latest.current.query, controller.signal);
      }
    },
    [total, pages, fetchPage],
  );
  return { total, pages, error: current.error, ensure };
}

// Whether the component is still mounted, for an answer that may arrive after it is gone.
export function useHere(): RefObject<boolean> {
  const here = useRef(true);
  useEffect(() => {
    here.current = true;
    return () => {
      here.current = false;
    };
  }, []);
  return here;
}

// Polls a run's state until the caller passes null, and stops with the component.
// A failed poll is reported and retried.
export function useMergePolling<T extends { state: string } = MergeRun>(
  runId: string | null,
  onState: (run: T) => void,
  { firstMs = MERGE_POLL_MS, onMissing = null }: Partial<Pick<PollLoop<T>, "firstMs" | "onMissing">> = {},
): string | null {
  const onAnswer = useCallback(
    (run: T) => {
      const running = run.state === "running";
      if (!running && runId !== null) noteEnded(runId);
      onState(run);
      return running ? MERGE_POLL_MS : null;
    },
    [runId, onState],
  );
  return usePollLoop(runId === null ? null : `/api/merge/${encodeURIComponent(runId)}`, { onAnswer, onMissing, firstMs, retryMs: mergeRetry });
}

export interface PollLoop<T> {
  read?: (url: string, signal: AbortSignal) => Promise<T>;
  onAnswer: (value: T) => number | null;
  onMissing: (() => void) | null;
  firstMs: number;
  retryMs: () => number;
}

export function usePollLoop<T>(url: string | null, loop: PollLoop<T>): string | null {
  const { read = getJson<T>, onAnswer, onMissing, firstMs, retryMs } = loop;
  const [error, setError] = useState<string | null>(null);
  const [polled, setPolled] = useState(url);
  if (polled !== url) {
    setPolled(url);
    setError(null);
  }
  useEffect(() => {
    if (url === null) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const controller = new AbortController();
    const tick = () => {
      read(url, controller.signal).then(
        (value) => {
          if (!active) return;
          setError(null);
          const delay = onAnswer(value);
          if (delay !== null) timer = setTimeout(tick, delay);
        },
        (failure: unknown) => {
          if (!active || isAbort(failure)) return;
          if (onMissing !== null && isNotFound(failure)) {
            setError(null);
            onMissing();
            return;
          }
          setError(messageOf(failure));
          timer = setTimeout(tick, retryMs());
        },
      );
    };
    timer = setTimeout(tick, firstMs);
    return () => {
      active = false;
      clearTimeout(timer);
      controller.abort();
    };
  }, [url, read, onAnswer, onMissing, firstMs, retryMs]);
  return error;
}

const mergeRetry = () => MERGE_POLL_MS;

export function useCurrentRunPolling(active: boolean, onCurrent: (run: ActiveRun | null) => void): string | null {
  const onAnswer = useCallback(
    (run: ActiveRun) => {
      onCurrent(run);
      return MERGE_POLL_MS;
    },
    [onCurrent],
  );
  const onMissing = useCallback(() => onCurrent(null), [onCurrent]);
  return usePollLoop(active ? "/api/merge/current" : null, { onAnswer, onMissing, firstMs: MERGE_POLL_MS, retryMs: mergeRetry });
}

// Calls the handler on each hashchange or popstate.
// Calling pushState fires no event, and a Back or Forward may fire only popstate.
export function useLocationChange(handler: () => void): void {
  useLayoutEffect(() => {
    window.addEventListener("hashchange", handler);
    window.addEventListener("popstate", handler);
    return () => {
      window.removeEventListener("hashchange", handler);
      window.removeEventListener("popstate", handler);
    };
  }, [handler]);
}
