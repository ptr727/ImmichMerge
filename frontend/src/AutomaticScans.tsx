import { useEffect, useRef, useState } from "react";
import { ApiError, getJson, isAbort, messageOf, postJson } from "./api";
import { plural, queueChange } from "./merge";
import { buttonClass } from "./Modal";
import type { Schedule, Tick } from "./types";

const SCHEDULE_URL = "/api/orientation/schedule";
export const SCHEDULE_POLL_MS = 2000;
export const SCHEDULE_IDLE_POLL_MS = 60_000;

export function intervalText(hours: number): string {
  return hours === 0 ? "off" : `every ${plural(hours, "hour", "hours")}`;
}

export function tickLines(tick: Tick): string[] {
  const lines: string[] = [];
  const { duplicates, search } = tick.steps;
  if (duplicates !== undefined) {
    if ("skipped" in duplicates) {
      lines.push(`Duplicate scan skipped: ${duplicates.skipped}`);
    } else {
      lines.push(`Duplicate scan: ${plural(duplicates.pairs, "pair", "pairs")}, ${queueChange(duplicates)}`);
      if (duplicates.unscored > 0) lines.push(`Not scored, so no proposed turn: ${plural(duplicates.unscored, "pair", "pairs")}`);
      if (duplicates.error !== null) lines.push(`First failure: ${duplicates.error}`);
    }
  }
  for (const step of search ?? []) {
    const rejected = step.rejected > 0 ? `, ${step.rejected} ${step.rejected === 1 ? "is not an image" : "are not images"} the tab can turn` : "";
    lines.push(`Smart search "${step.prompt}": ${plural(step.results, "result", "results")}, ${queueChange(step)}${rejected}`);
  }
  return lines;
}

export function tickHeadline(tick: Tick): string {
  const when = new Date(tick.finished_at).toLocaleString();
  const reason = tick.reason === null ? "" : `: ${tick.reason}`;
  return `Last run ${when}, ${tick.outcome}${reason}`;
}

interface Props {
  onChanged: () => void;
}

export default function AutomaticScans({ onChanged }: Props) {
  const [schedule, setSchedule] = useState<Schedule | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [poll, setPoll] = useState(0);
  const finishedSeen = useRef<string | null | undefined>(undefined);
  const runningSeen = useRef(false);
  const changed = useRef(onChanged);
  useEffect(() => {
    changed.current = onChanged;
  }, [onChanged]);

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const read = () => {
      getJson<Schedule>(SCHEDULE_URL, controller.signal).then(
        (next) => {
          setSchedule(next);
          setError(null);
          const finished = next.last?.finished_at ?? null;
          if (finishedSeen.current !== undefined && finishedSeen.current !== finished) changed.current();
          finishedSeen.current = finished;
          runningSeen.current = next.running;
          timer = setTimeout(read, next.running ? SCHEDULE_POLL_MS : SCHEDULE_IDLE_POLL_MS);
        },
        (failure: unknown) => {
          if (isAbort(failure)) return;
          setError(messageOf(failure));
          timer = setTimeout(read, runningSeen.current ? SCHEDULE_POLL_MS : SCHEDULE_IDLE_POLL_MS);
        },
      );
    };
    read();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [poll]);

  const scanNow = () => {
    postJson<Schedule>(`${SCHEDULE_URL}/run`, {}).then(
      (next) => {
        setSchedule(next);
        setError(null);
        setPoll((previous) => previous + 1);
      },
      (failure: unknown) => {
        if (failure instanceof ApiError && failure.status === 409) {
          runningSeen.current = true;
          setSchedule((previous) => (previous === null ? previous : { ...previous, running: true }));
          setError(null);
          setPoll((previous) => previous + 1);
        } else {
          setError(`Scan now failed: ${messageOf(failure)}`);
        }
      },
    );
  };

  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1" data-testid="automatic-scans">
      <span className="text-sm text-muted">Automatic scans</span>
      {schedule !== null && (
        <>
          <span className="text-sm" data-testid="schedule-interval">
            {intervalText(schedule.interval_hours)}
          </span>
          {schedule.next_run_at !== null && !schedule.running && <span className="text-sm text-muted">next {new Date(schedule.next_run_at).toLocaleString()}</span>}
        </>
      )}
      <button type="button" className={buttonClass} disabled={schedule?.running === true} onClick={scanNow}>
        Scan now
      </button>
      {schedule !== null && (
        <>
          {schedule.running && (
            <span role="status" className="text-sm text-muted">
              A scan is running
            </span>
          )}
          {schedule.last !== null && (
            <span className="text-sm text-muted" data-testid="schedule-last">
              {tickHeadline(schedule.last)}
              {tickLines(schedule.last).map((line) => (
                <span key={line} className="ml-2">
                  {line}.
                </span>
              ))}
            </span>
          )}
        </>
      )}
      {error !== null && (
        <p role="alert" className="text-sm text-bad-fg">
          {error}
        </p>
      )}
    </div>
  );
}
