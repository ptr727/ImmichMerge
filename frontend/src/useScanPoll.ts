import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, messageOf } from "./api";
import { usePollLoop } from "./hooks";

export const SCAN_POLL_MS = 2000;
export const SCAN_IDLE_POLL_MS = 60_000;
export const RUNNING_REFRESH_MS = 30_000;

export type ScanRefresh = "running" | "ended";

export interface ScanPollOptions<T> {
  read: (signal: AbortSignal) => Promise<T>;
  isRunning: (data: T) => boolean;
  ended: (previous: T, next: T) => boolean;
  onChanged: (kind: ScanRefresh) => void;
}

export interface ScanPoll<T> {
  data: T | null;
  error: string | null;
  actionError: string | null;
  act: (call: () => Promise<T>, label: string, conflict?: (known: T) => T) => Promise<unknown>;
}

export function useScanPoll<T>(options: ScanPollOptions<T>): ScanPoll<T> {
  const [data, setData] = useState<T | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [paused, setPaused] = useState(false);
  const previous = useRef<T | null>(null);
  const runningSeen = useRef(false);
  const latest = useRef(options);
  useEffect(() => {
    latest.current = options;
  });

  const observe = useCallback((next: T) => {
    const { isRunning, ended, onChanged } = latest.current;
    const running = isRunning(next);
    if (previous.current !== null && ended(previous.current, next)) onChanged("ended");
    else if (running) onChanged("running");
    if (running) setActionError(null);
    previous.current = next;
    runningSeen.current = running;
    setData(next);
  }, []);

  const delay = useCallback(() => (runningSeen.current ? SCAN_POLL_MS : SCAN_IDLE_POLL_MS), []);

  const read = useCallback((_key: string, signal: AbortSignal) => {
    const own = new AbortController();
    const follow = () => own.abort();
    signal.addEventListener("abort", follow, { once: true });
    return latest.current
      .read(own.signal)
      .then((next) => {
        if (own.signal.aborted) throw new DOMException("The read was replaced", "AbortError");
        return next;
      })
      .finally(() => signal.removeEventListener("abort", follow));
  }, []);

  const onAnswer = useCallback(
    (next: T) => {
      observe(next);
      return delay();
    },
    [observe, delay],
  );

  const error = usePollLoop(paused ? null : "scan", { read, onAnswer, onMissing: null, firstMs: 0, retryMs: delay });

  const act = useCallback(
    (call: () => Promise<T>, label: string, conflict?: (known: T) => T): Promise<unknown> => {
      setActionError(null);
      setPaused(true);
      return call().then(
        (next) => {
          observe(next);
          setPaused(false);
          return null;
        },
        (failure: unknown) => {
          setPaused(false);
          if (failure instanceof ApiError && failure.status === 409) {
            runningSeen.current = true;
            if (conflict !== undefined) {
              setData((known) => (known === null ? known : conflict(known)));
            }
            return null;
          }
          setActionError(`${label} failed: ${messageOf(failure)}`);
          return failure;
        },
      );
    },
    [observe],
  );

  return { data, error, actionError, act };
}
