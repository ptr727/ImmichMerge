import { getJson, postJson } from "./api";
import { plural, scanNote, searchNote } from "./merge";
import { rotationCounts } from "./RotationScan";
import { ScanButton, ScanRow } from "./ScanControls";
import { useScanRow } from "./scanPanel";
import type { RotationScanState, Schedule, Tick } from "./types";
import { useScanPoll, type ScanRefresh } from "./useScanPoll";

const SCHEDULE_URL = "/api/orientation/schedule";

export function intervalText(hours: number): string {
  return hours === 0 ? "off" : `every ${plural(hours, "hour", "hours")}`;
}

export function tickLines(tick: Tick): string[] {
  const lines: string[] = [];
  const { duplicates, search, rotation } = tick.steps;
  if (duplicates !== undefined) {
    lines.push("skipped" in duplicates ? `Duplicate scan skipped: ${duplicates.skipped}` : scanNote(duplicates));
  }
  for (const step of search ?? []) {
    lines.push(searchNote(step, `Smart search "${step.prompt}"`));
  }
  if (rotation !== undefined) lines.push(rotationLine(rotation));
  return lines;
}

function rotationLine(rotation: RotationScanState | { skipped: string }): string {
  if ("skipped" in rotation) return `Rotation scan skipped: ${rotation.skipped}`;
  const why = rotation.error;
  return `Rotation scan ${rotation.state}, ${rotationCounts(rotation)}${why === null ? "" : `: ${why}`}`;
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
  const { data: schedule, error: pollError, actionError, note, acting, act, refresh } = useScanPoll<Schedule>({
    read: (signal) => getJson<Schedule>(SCHEDULE_URL, signal),
    isRunning: (next) => next.running,
    ended: (before, next) => (before.last?.finished_at ?? null) !== (next.last?.finished_at ?? null),
    onChanged,
  });

  const scanNow = () => {
    void act((signal) => postJson<Schedule>(`${SCHEDULE_URL}/run`, {}, signal), "Scan now", true, { thing: "the scan", conflict: (known) => ({ ...known, running: true }) });
  };

  const busy = schedule?.running === true || acting;
  const last = schedule?.last ?? null;
  useScanRow(
    "automatic",
    {
      running: schedule === null ? null : schedule.running,
      run: last?.finished_at ?? null,
      name: "Automatic scans",
      detail: "running",
      progress: null,
      failures: [last?.outcome === "failed" ? `the last run failed${last.reason === null ? "" : `: ${last.reason}`}` : null, actionError, pollError].flatMap((failure) =>
        failure === null ? [] : [`Automatic scans: ${failure}`],
      ),
      notes: note === null ? [] : [`Automatic scans: ${note}`],
    },
    refresh,
  );
  return (
    <ScanRow
      testId="automatic-scans"
      label="Automatic scans"
      about="Runs the duplicate scan, the smart searches, and the rotation scan on a schedule."
      running={schedule?.running === true}
      button={
        <ScanButton
          text="Scan now"
          title="Run the scheduled scans now: the duplicate scan, the two smart searches, and the rotation scan. They add suspects and change nothing in Immich, so dry run does not apply."
          waiting={busy ? "A scan is already running" : null}
          onPress={scanNow}
        />
      }
    >
      {schedule !== null && (
        <>
          <span className="text-sm" data-testid="schedule-interval">
            {intervalText(schedule.interval_hours)}
          </span>
          {schedule.next_run_at !== null && !schedule.running && <span className="text-sm text-muted">next {new Date(schedule.next_run_at).toLocaleString()}</span>}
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
      {note !== null && <span className="text-sm">{note}</span>}
      {[actionError, pollError].map(
        (error) =>
          error !== null && (
            <p key={error} role="alert" className="text-sm text-bad-fg">
              {error}
            </p>
          ),
      )}
    </ScanRow>
  );
}
