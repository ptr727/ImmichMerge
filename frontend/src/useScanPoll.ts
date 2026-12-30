import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, messageOf } from "./api";
import { usePollLoop } from "./hooks";
import { sampled, secondsLeft, type Reading, type Samples } from "./timeLeft";

export const SCAN_POLL_MS = 2000;
export const SCAN_IDLE_POLL_MS = 60_000;
export const RUNNING_REFRESH_MS = 30_000;

export type ScanRefresh = "running" | "ended";

export interface ScanPollOptions<T> {
  read: (signal: AbortSignal) => Promise<T>;
  isRunning: (data: T) => boolean;
  ended: (previous: T, next: T) => boolean;
  onChanged: (kind: ScanRefresh) => void;
  observed?: (data: T) => void;
  // Shows the reason of a start or a stop refused with 409, which is otherwise left to the next poll.
  reportRefusals?: boolean;
}

export interface ScanPoll<T> {
  data: T | null;
  readAt: number;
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
  const [readAt, setReadAt] = useState(0);
  const previous = useRef<T | null>(null);
  const runningSeen = useRef(false);
  // The running state that ends an action's message, null until the first read after a refusal says it.
  const errorEnds = useRef<boolean | null>(false);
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
    if (errorEnds.current === null) errorEnds.current = !running;
    else if (running === errorEnds.current) setActionError(null);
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
    (call: () => Promise<T>, label: string, starts: boolean, conflict?: (known: T) => T): Promise<unknown> => {
      setActionError(null);
      setPending((count) => count + 1);
      return call().then(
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
            if (latest.current.reportRefusals === true) {
              errorEnds.current = null;
              setActionError(`${label} failed: ${messageOf(failure)}`);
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

  return { data, readAt, error, actionError, acting: pending > 0, act, refresh };
}

export interface ScanRunOptions<T> {
  read: (signal: AbortSignal) => Promise<T>;
  stop: () => Promise<T>;
  stopLabel: string;
  onChanged?: (kind: ScanRefresh) => void;
  reading?: (data: T) => Reading;
  reportRefusals?: boolean;
}

export interface ScanRun<T> extends Omit<ScanPoll<T>, "act" | "acting"> {
  running: boolean;
  starting: boolean;
  stopping: boolean;
  start: (call: () => Promise<T>, label: string) => void;
  stop: () => void;
  secondsLeft: number | null;
}

const ignoreChange = () => undefined;

export function useScanRun<T extends { state: string; run: string | null }>({ read, stop: request, stopLabel, onChanged = ignoreChange, reading, reportRefusals }: ScanRunOptions<T>): ScanRun<T> {
  const [stopSent, setStopSent] = useState(false);
  const [stoppedRun, setStoppedRun] = useState<string | null>(null);
  const [samples, setSamples] = useState<Samples | null>(null);
  const observed = (next: T) => {
    const now = performance.now();
    const read = next.state === "running" && reading !== undefined ? reading(next) : null;
    setSamples((held) => sampled(held, read, now));
  };
  const { act, acting, ...poll } = useScanPoll<T>({
    read,
    observed,
    reportRefusals,
    isRunning: (next) => next.state === "running",
    ended: (before, next) => next.state !== "running" && (before.state === "running" || next.run !== before.run),
    onChanged,
  });
  const running = poll.data?.state === "running";
  const start = (call: () => Promise<T>, label: string) => {
    setStopSent(false);
    void act(call, label, true);
  };
  const stop = () => {
    setStopSent(true);
    const call = async () => {
      const accepted = await request();
      setStoppedRun(accepted.run);
      return accepted;
    };
    void act(call, stopLabel, false);
  };
  const stopping = running && ((acting && stopSent) || (stoppedRun !== null && poll.data?.run === stoppedRun));
  return { ...poll, running, starting: acting && !stopSent, stopping, start, stop, secondsLeft: secondsLeft(samples) };
}
