import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, isAbort, messageOf } from "./api";

export const SCAN_POLL_MS = 2000;
export const SCAN_IDLE_POLL_MS = 60_000;
export const RUNNING_REFRESH_MS = 30_000;

export interface ScanPollOptions<T> {
  read: (signal: AbortSignal) => Promise<T>;
  isRunning: (data: T) => boolean;
  ended: (previous: T, next: T) => boolean;
  onChanged: () => void;
}

export interface ScanPoll<T> {
  data: T | null;
  error: string | null;
  act: (call: () => Promise<T>, conflict?: (known: T) => T) => Promise<unknown>;
}

export function useScanPoll<T>(options: ScanPollOptions<T>): ScanPoll<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [poll, setPoll] = useState(0);
  const previous = useRef<T | null>(null);
  const runningSeen = useRef(false);
  const refreshedAt = useRef(0);
  const inFlight = useRef<AbortController | null>(null);
  const latest = useRef(options);
  useEffect(() => {
    latest.current = options;
  });

  const observe = useCallback((next: T) => {
    const { isRunning, ended, onChanged } = latest.current;
    const running = isRunning(next);
    const now = Date.now();
    if (previous.current !== null && ended(previous.current, next)) {
      onChanged();
      refreshedAt.current = now;
    } else if (running && now - refreshedAt.current >= RUNNING_REFRESH_MS) {
      if (refreshedAt.current !== 0) onChanged();
      refreshedAt.current = now;
    } else if (!running) {
      refreshedAt.current = 0;
    }
    previous.current = next;
    runningSeen.current = running;
    setData(next);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    inFlight.current = controller;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const read = () => {
      latest.current.read(controller.signal).then(
        (next) => {
          if (controller.signal.aborted) return;
          observe(next);
          setError(null);
          timer = setTimeout(read, runningSeen.current ? SCAN_POLL_MS : SCAN_IDLE_POLL_MS);
        },
        (failure: unknown) => {
          if (isAbort(failure) || controller.signal.aborted) return;
          setError(messageOf(failure));
          timer = setTimeout(read, runningSeen.current ? SCAN_POLL_MS : SCAN_IDLE_POLL_MS);
        },
      );
    };
    read();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [poll, observe]);

  const act = useCallback(
    (call: () => Promise<T>, conflict?: (known: T) => T): Promise<unknown> => {
      inFlight.current?.abort();
      return call().then(
        (next) => {
          observe(next);
          setPoll((count) => count + 1);
          return null;
        },
        (failure: unknown) => {
          if (failure instanceof ApiError && failure.status === 409) {
            runningSeen.current = true;
            if (conflict !== undefined) {
              setData((known) => (known === null ? known : conflict(known)));
            }
            setPoll((count) => count + 1);
            return null;
          }
          setPoll((count) => count + 1);
          return failure;
        },
      );
    },
    [observe],
  );

  return { data, error, act };
}
