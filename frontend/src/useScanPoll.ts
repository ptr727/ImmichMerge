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
  acting: boolean;
  act: (call: () => Promise<T>, label: string, starts: boolean, conflict?: (known: T) => T) => Promise<unknown>;
  refresh: () => void;
}

export function useScanPoll<T>(options: ScanPollOptions<T>): ScanPoll<T> {
  const [data, setData] = useState<T | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [pending, setPending] = useState(0);
  const [round, setRound] = useState(0);
  const previous = useRef<T | null>(null);
  const runningSeen = useRef(false);
  const errorStarts = useRef(false);
  const latest = useRef(options);
  useEffect(() => {
    latest.current = options;
  });

  const observe = useCallback((next: T) => {
    const { isRunning, ended, onChanged } = latest.current;
    const running = isRunning(next);
    if (previous.current !== null && ended(previous.current, next)) onChanged("ended");
    else if (running) onChanged("running");
    if (running === errorStarts.current) setActionError(null);
    previous.current = next;
    runningSeen.current = running;
    setData(next);
  }, []);

  const delay = useCallback(() => (runningSeen.current ? SCAN_POLL_MS : SCAN_IDLE_POLL_MS), []);

  const read = useCallback((_key: string, signal: AbortSignal) => latest.current.read(signal), []);

  const onAnswer = useCallback(
    (next: T) => {
      observe(next);
      return delay();
    },
    [observe, delay],
  );

  const error = usePollLoop(pending > 0 ? null : `scan-${round}`, { read, onAnswer, onMissing: null, firstMs: 0, retryMs: delay });

  const act = useCallback(
    (call: () => Promise<T>, label: string, starts: boolean, conflict?: (known: T) => T): Promise<unknown> => {
      setActionError(null);
      setPending((count) => count + 1);
      return call().then(
        (next) => {
          observe(next);
          setPending((count) => count - 1);
          return null;
        },
        (failure: unknown) => {
          setPending((count) => count - 1);
          if (failure instanceof ApiError && failure.status === 409) {
            if (!starts) return failure;
            runningSeen.current = true;
            if (conflict !== undefined) {
              setData((known) => (known === null ? known : conflict(known)));
            }
            return null;
          }
          errorStarts.current = starts;
          setActionError(`${label} failed: ${messageOf(failure)}`);
          return failure;
        },
      );
    },
    [observe],
  );

  const refresh = useCallback(() => setRound((previous) => previous + 1), []);

  return { data, error, actionError, acting: pending > 0, act, refresh };
}
