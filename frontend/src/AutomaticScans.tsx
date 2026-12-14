import { useState } from "react";
import { getJson, messageOf, postJson } from "./api";
import { plural, queueChange, scanNote, searchNote } from "./merge";
import { buttonClass } from "./Modal";
import type { ClipScanState, Schedule, Tick } from "./types";
import { useScanPoll, type ScanRefresh } from "./useScanPoll";

const SCHEDULE_URL = "/api/orientation/schedule";

export function intervalText(hours: number): string {
  return hours === 0 ? "off" : `every ${plural(hours, "hour", "hours")}`;
}

export function tickLines(tick: Tick): string[] {
  const lines: string[] = [];
  const { duplicates, search, clip } = tick.steps;
  if (duplicates !== undefined) {
    lines.push("skipped" in duplicates ? `Duplicate scan skipped: ${duplicates.skipped}` : scanNote(duplicates));
  }
  for (const step of search ?? []) {
    lines.push(searchNote(step, `Smart search "${step.prompt}"`));
  }
  if (clip !== undefined) lines.push(clipNote(clip));
  return lines;
}

function clipNote(clip: ClipScanState | { skipped: string }): string {
  if ("skipped" in clip) return `CLIP scan skipped: ${clip.skipped}`;
  const error = clip.error ? `: ${clip.error}` : "";
  return `CLIP scan ${clip.state}, ${queueChange(clip)}${error}`;
}

export function tickHeadline(tick: Tick): string {
  const when = new Date(tick.finished_at).toLocaleString();
  const reason = tick.reason === null ? "" : `: ${tick.reason}`;
  return `Last run ${when}, ${tick.outcome}${reason}`;
}

interface Props {
  onChanged: (kind: ScanRefresh) => void;
}

export default function AutomaticScans({ onChanged }: Props) {
  const [actionError, setActionError] = useState<string | null>(null);
  const { data: schedule, error: pollError, act } = useScanPoll<Schedule>({
    read: (signal) => getJson<Schedule>(SCHEDULE_URL, signal),
    isRunning: (next) => next.running,
    ended: (before, next) => (before.last?.finished_at ?? null) !== (next.last?.finished_at ?? null),
    onChanged,
  });
  const running = schedule?.running === true;
  const [wasRunning, setWasRunning] = useState(false);
  if (running !== wasRunning) {
    setWasRunning(running);
    if (running) setActionError(null);
  }

  const scanNow = () => {
    void act(() => postJson<Schedule>(`${SCHEDULE_URL}/run`, {}), (known) => ({ ...known, running: true })).then((failure) => {
      setActionError(failure === null ? null : `Scan now failed: ${messageOf(failure)}`);
    });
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
                  {line}
                </span>
              ))}
            </span>
          )}
        </>
      )}
      {[actionError, pollError].map(
        (error) =>
          error !== null && (
            <p key={error} role="alert" className="text-sm text-bad-fg">
              {error}
            </p>
          ),
      )}
    </div>
  );
}
