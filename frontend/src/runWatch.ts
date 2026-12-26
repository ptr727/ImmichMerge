import { useSyncExternalStore } from "react";
import { messageOf, readCurrentRun } from "./api";
import { isHeldRun } from "./merge";
import type { ActiveRun } from "./types";

export const RUN_IDLE_POLL_MS = 3000;
export const RUN_ACTIVE_POLL_MS = 1000;

export interface RunWatch {
  run: ActiveRun | null;
  error: string | null;
}

const FREE: RunWatch = { run: null, error: null };

let snapshot = FREE;
const listeners = new Set<() => void>();
const ended = new Set<string>();
let timer: ReturnType<typeof setTimeout> | undefined;
let reading: { answer: Promise<ActiveRun | null>; controller: AbortController; detectionEnded: boolean } | null = null;
let again = false;

const hidden = () => document.visibilityState === "hidden";
const ignore = () => undefined;
const poll = () => void readNow().catch(ignore);

const sameRun = (a: ActiveRun | null, b: ActiveRun | null): boolean => a?.run_id === b?.run_id && a?.started_at === b?.started_at;

function publish(run: ActiveRun | null, error: string | null): void {
  if (error === snapshot.error && sameRun(run, snapshot.run)) return;
  snapshot = run === null && error === null ? FREE : { run, error };
  listeners.forEach((listener) => listener());
}

function schedule(): void {
  clearTimeout(timer);
  if (listeners.size === 0 || hidden()) return;
  const delay = again ? 0 : snapshot.run === null ? RUN_IDLE_POLL_MS : RUN_ACTIVE_POLL_MS;
  again = false;
  timer = setTimeout(poll, delay);
}

export function readNow(): Promise<ActiveRun | null> {
  if (reading !== null) return reading.answer;
  clearTimeout(timer);
  const controller = new AbortController();
  const settle = (run: ActiveRun | null, error: string | null) => {
    if (reading?.controller !== controller) return;
    reading = null;
    publish(run, error);
    schedule();
  };
  const answer = readCurrentRun(controller.signal).then(
    (found) => {
      const over = found !== null && (isHeldRun(found) ? reading?.controller === controller && reading.detectionEnded : ended.has(found.run_id));
      const run = found !== null && found.state === "running" && !over ? found : null;
      settle(run, null);
      return run;
    },
    (failure: unknown) => {
      settle(snapshot.run, messageOf(failure));
      throw failure;
    },
  );
  reading = { answer, controller, detectionEnded: false };
  return answer;
}

export function noteEnded(runId: string): void {
  if (listeners.size === 0 || ended.has(runId)) return;
  ended.add(runId);
  if (snapshot.run?.run_id === runId) publish(null, null);
  recheck();
}

export function noteDetectionEnded(): void {
  if (listeners.size === 0) return;
  if (reading !== null) reading.detectionEnded = true;
  if (snapshot.run !== null && isHeldRun(snapshot.run)) publish(null, null);
  recheck();
}

function recheck(): void {
  if (reading !== null) again = true;
  else if (!hidden()) poll();
}

function onVisibility(): void {
  if (hidden()) clearTimeout(timer);
  else poll();
}

function stop(): void {
  document.removeEventListener("visibilitychange", onVisibility);
  clearTimeout(timer);
  const last = reading;
  reading = null;
  last?.controller.abort();
  again = false;
  ended.clear();
  snapshot = FREE;
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  if (listeners.size === 1) {
    document.addEventListener("visibilitychange", onVisibility);
    if (!hidden()) poll();
  }
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0) {
      queueMicrotask(() => {
        if (listeners.size === 0) stop();
      });
    }
  };
}

const current = () => snapshot;

export const useRunWatch = (): RunWatch => useSyncExternalStore(subscribe, current);
