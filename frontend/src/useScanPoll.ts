import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, messageOf } from "./api";
import { usePollLoop } from "./hooks";
import { sampled, secondsLeft, type Reading, type Samples } from "./timeLeft";

export const SCAN_POLL_MS = 2000;
export const SCAN_IDLE_POLL_MS = 60_000;
export const RUNNING_REFRESH_MS = 30_000;

export const ACTION_TIMEOUT_MS = 15_000;

export type ScanRefresh = "running" | "ended";

type Call<T> = (signal?: AbortSignal) => Promise<T>;

function bounded<T>(call: Call<T>): Promise<T> {
  const controller = new AbortController();
  return new Promise<T>((resolve, reject) => {
    const timer = setTimeout(() => {
      reject(new Error("the server did not answer"));
      controller.abort();
    }, ACTION_TIMEOUT_MS);
    void call(controller.signal)
      .finally(() => clearTimeout(timer))
      .then(resolve, reject);
  });
}

export interface ScanPollOptions<T> {
  read: (signal: AbortSignal) => Promise<T>;
  isRunning: (data: T) => boolean;
  ended: (previous: T, next: T) => boolean;
  onChanged: (kind: ScanRefresh) => void;
  observed?: (data: T) => void;
  // For a row whose one button must never stick: bounds each request, and notes why a 409 refused it.
  rowActions?: boolean;
}

export interface ScanPoll<T> {
  data: T | null;
  readAt: number;
  error: string | null;
  actionError: string | null;
  // Why a request was refused because of what runs, which the next read usually shows.
  note: string | null;
  acting: boolean;
  act: (call: Call<T>, label: string, starts: boolean, conflict?: (known: T) => T) => Promise<unknown>;
  refresh: () => void;
}

export function useScanPoll<T>(options: ScanPollOptions<T>): ScanPoll<T> {
  const [data, setData] = useState<T | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [pending, setPending] = useState(0);
  const [round, setRound] = useState(0);
  const [readAt, setReadAt] = useState(0);
  const previous = useRef<T | null>(null);
  const runningSeen = useRef(false);
  const errorEnds = useRef(false);
  // Set while the note names a run that a read can still show running.
  const noteStands = useRef(false);
  const startTaken = useRef(false);
  const latest = useRef(options);
  useEffect(() => {
    latest.current = options;
  });

  const observe = useCallback((next: T) => {
    const { isRunning, ended, onChanged, observed } = latest.current;
    const running = isRunning(next);
    const over = previous.current === null ? startTaken.current && !running : ended(previous.current, next);
    if (over) onChanged("ended");
    else if (running) onChanged("running");
    if (running === errorEnds.current) setActionError(null);
    if (!running || !noteStands.current) setNote(null);
    previous.current = next;
    runningSeen.current = running;
    setData(next);
    setReadAt(Date.now());
    observed?.(next);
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
    (call: Call<T>, label: string, starts: boolean, conflict?: (known: T) => T): Promise<unknown> => {
      setActionError(null);
      setNote(null);
      setPending((count) => count + 1);
      return (latest.current.rowActions === true ? bounded(call) : call()).then(
        (next) => {
          if (starts) startTaken.current = true;
          observe(next);
          setPending((count) => count - 1);
          return null;
        },
        (failure: unknown) => {
          setPending((count) => count - 1);
          const refused = failure instanceof ApiError && failure.status !== 409;
          if (starts && !refused) startTaken.current = true;
          if (failure instanceof ApiError && failure.status === 409) {
            if (latest.current.rowActions === true) {
              noteStands.current = !starts && failure.detail.startsWith("Another ");
              setNote(failure.detail);
            }
            if (!starts) return failure;
            runningSeen.current = true;
            if (conflict !== undefined) {
              setData((known) => (known === null ? known : conflict(known)));
            }
            return null;
          }
          errorEnds.current = starts;
          setActionError(`${label} failed: ${messageOf(failure)}`);
          return failure;
        },
      );
    },
    [observe],
  );

  const refresh = useCallback(() => setRound((previous) => previous + 1), []);

  return { data, readAt, error, actionError, note, acting: pending > 0, act, refresh };
}

export interface ScanRunOptions<T> {
  read: (signal: AbortSignal) => Promise<T>;
  stop: (signal?: AbortSignal, run?: string) => Promise<T>;
  stopLabel: string;
  onChanged?: (kind: ScanRefresh) => void;
  reading?: (data: T) => Reading;
  rowActions?: boolean;
}

export interface ScanRun<T> extends Omit<ScanPoll<T>, "act" | "acting"> {
  running: boolean;
  starting: boolean;
  stopping: boolean;
  start: (call: Call<T>, label: string) => void;
  stop: () => void;
  secondsLeft: number | null;
}

const ignoreChange = () => undefined;

export function useScanRun<T extends { state: string; run: string | null }>({ read, stop: request, stopLabel, onChanged = ignoreChange, reading, rowActions }: ScanRunOptions<T>): ScanRun<T> {
  const [stopSent, setStopSent] = useState(false);
  const [stoppedRun, setStoppedRun] = useState<string | null>(null);
  const [samples, setSamples] = useState<Samples | null>(null);
  const observed = (next: T) => {
    const at = performance.now();
    const clock = Date.now();
    const read = next.state === "running" && reading !== undefined ? reading(next) : null;
    setSamples((held) => sampled(held, read, at, clock));
  };
  const { act, acting, ...poll } = useScanPoll<T>({
    read,
    observed,
    rowActions,
    isRunning: (next) => next.state === "running",
    ended: (before, next) => next.state !== "running" && (before.state === "running" || next.run !== before.run),
    onChanged,
  });
  const running = poll.data?.state === "running";
  const start = (call: Call<T>, label: string) => {
    setStopSent(false);
    void act(call, label, true);
  };
  const stop = () => {
    setStopSent(true);
    const shownRun = poll.data?.run ?? undefined;
    const call = async (signal?: AbortSignal) => {
      const accepted = await request(signal, shownRun);
      if (signal?.aborted !== true) setStoppedRun(accepted.run);
      return accepted;
    };
    void act(call, stopLabel, false);
  };
  const stopping = running && ((acting && stopSent) || (stoppedRun !== null && poll.data?.run === stoppedRun));
  return { ...poll, running, starting: acting && !stopSent, stopping, start, stop, secondsLeft: secondsLeft(samples) };
}
