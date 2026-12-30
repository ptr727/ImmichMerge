import { useEffect, useState, type ReactNode } from "react";
import { refuseRepeat } from "./answerParts";
import { HourglassIcon, SpinnerIcon } from "./icons";
import { buttonClass } from "./Modal";
import { useScanRow } from "./scanPanel";
import { aboutLeft, agoText } from "./timeLeft";
import type { useScanRun } from "./useScanPoll";

// How long a button whose label changed takes no press, so a double click never undoes what it did.
export const SETTLE_MS = 700;

const waitingClass = "aria-disabled:cursor-not-allowed aria-disabled:opacity-60 aria-disabled:hover:bg-raised";

interface ScanButtonProps {
  text: string;
  // The button's other label, which it keeps room for so that its width never changes.
  other?: string;
  title: string;
  // Why a press does nothing now. The button stays focusable, so it keeps the focus while it waits.
  waiting: string | null;
  stops?: boolean;
  onPress: () => void;
}

export function ScanButton({ text, other, title, waiting, stops = false, onPress }: ScanButtonProps) {
  const [was, setWas] = useState(stops);
  const [settles, setSettles] = useState(false);
  if (was !== stops) {
    setWas(stops);
    setSettles(true);
  }
  useEffect(() => {
    if (!settles) return;
    const timer = setTimeout(() => setSettles(false), SETTLE_MS);
    return () => clearTimeout(timer);
  }, [settles, was]);
  const reason = waiting ?? (settles ? "This button has only just changed, so it waits a moment" : null);
  return (
    <button
      type="button"
      className={`${buttonClass} ${waitingClass}`}
      aria-disabled={reason !== null}
      title={reason ?? title}
      onClick={() => {
        if (reason === null) onPress();
      }}
      onKeyDown={refuseRepeat}
    >
      <span className="grid justify-items-center">
        <span className="col-start-1 row-start-1">{text}</span>
        {other !== undefined && (
          <span aria-hidden="true" className="invisible col-start-1 row-start-1">
            {other}
          </span>
        )}
      </span>
    </button>
  );
}

interface ScanRowProps {
  testId: string;
  label: string;
  labelTitle?: string;
  // One line on what it finds.
  about?: string;
  button: ReactNode;
  running: boolean;
  className?: string;
  children?: ReactNode;
}

export function ScanRow({ testId, label, labelTitle, about, button, running, className = "basis-full", children }: ScanRowProps) {
  return (
    <div className={`flex flex-wrap items-center gap-x-2 gap-y-1 ${className}`} data-testid={testId}>
      <span className="w-32 shrink-0 text-sm text-muted" title={labelTitle}>
        {label}
      </span>
      {button}
      <span aria-hidden="true" className="inline-flex w-4 text-accent" data-testid={running ? "scan-spinner" : undefined}>
        {running && (
          <>
            <SpinnerIcon className="busy-spinner h-4 w-4" />
            <HourglassIcon className="busy-still h-4 w-4" />
          </>
        )}
      </span>
      {children}
      {about !== undefined && <span className="order-last basis-full text-xs text-muted">{about}</span>}
    </div>
  );
}

interface ScanDocument {
  run: string | null;
  state: string;
  done: number;
  total: number;
  error: string | null;
  note?: string | null;
  ended_at: string | null;
}

export interface ScanTitles {
  start: string;
  stop: string;
}

interface Props<T extends ScanDocument> {
  id: string;
  label: string;
  name: string;
  startLabel?: string;
  labelTitle?: string;
  about?: string;
  titles: ScanTitles;
  scan: ReturnType<typeof useScanRun<T>>;
  onStart: () => void;
  blocked?: string | null;
  phase: (doc: T) => string;
  done?: (doc: T) => string;
  counts: (doc: T) => string;
  startedBy?: (doc: T) => string | null;
  moreSteps?: (doc: T) => boolean;
  countsId?: string;
  progressLabel?: string;
  className?: string;
  children?: ReactNode;
}

const doneOfTotal = (doc: ScanDocument) => (doc.total > 0 ? `${doc.done} of ${doc.total}` : "");

const capitalized = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);

export default function ScanControls<T extends ScanDocument>({
  id,
  label,
  name,
  startLabel = `Start ${name}`,
  labelTitle,
  about,
  titles,
  scan,
  onStart,
  blocked = null,
  phase,
  done = doneOfTotal,
  counts,
  startedBy,
  moreSteps,
  countsId = `${id}-counts`,
  progressLabel = `${capitalized(name)} progress`,
  className,
  children,
}: Props<T>) {
  const { data: doc, error: pollError, actionError, note, running, starting, stopping, stop, secondsLeft, readAt } = scan;
  const shown = !starting && doc !== null && doc.state !== "idle" ? doc : null;
  const by = shown === null ? null : (startedBy?.(shown) ?? null);
  const stopLabel = `Stop ${name}`;
  const waiting = starting ? `The ${name} is being started` : stopping ? `The stop was requested and the ${name} is finishing its current step` : running ? null : blocked;
  const figures = running && doc !== null && shown !== null
    ? [done(shown), !stopping && pollError === null && secondsLeft !== null ? `${aboutLeft(secondsLeft)} left${moreSteps?.(shown) === true ? " in this step" : ""}` : ""]
    : [];
  useScanRow(
    id,
    {
      running: doc === null && !starting ? null : running || starting,
      run: doc?.run ?? null,
      name: label,
      detail: [starting ? "starting" : stopping ? "stopping" : doc === null ? "" : phase(doc), ...figures].filter((part) => part !== "").join(", "),
      progress: running && doc !== null && doc.total > 0 ? { done: doc.done, total: doc.total } : null,
      failures: [shown?.error ?? null, actionError, pollError].flatMap((failure) => (failure === null ? [] : [`${label}: ${failure}`])),
      notes: [shown?.note ?? null, note].flatMap((text) => (text === null ? [] : [`${label}: ${text}`])),
    },
    scan.refresh,
  );
  return (
    <ScanRow
      testId={`${id}-scan`}
      label={label}
      labelTitle={labelTitle}
      about={about}
      running={running}
      className={className}
      button={
        <ScanButton
          text={running ? stopLabel : startLabel}
          other={running ? startLabel : stopLabel}
          title={running ? titles.stop : titles.start}
          waiting={waiting}
          stops={running}
          onPress={running ? stop : onStart}
        />
      }
    >
      <span className="inline-flex gap-1 text-sm text-muted">
        <span role="status" className="inline-block first-letter:uppercase" data-testid={`${id}-state`}>
          {starting ? "Starting" : stopping ? "Stopping" : doc === null ? "" : doc.state === "idle" ? "Idle" : phase(doc)}
        </span>
        {shown !== null && !running && shown.ended_at !== null && <span data-testid={`${id}-ended`}>{agoText(shown.ended_at, readAt)}</span>}
      </span>
      {running && doc !== null && doc.total > 0 && <progress aria-label={progressLabel} value={doc.done} max={doc.total} className="w-40" />}
      {shown !== null && (
        <span className="text-sm text-muted" data-testid={`${id}-progress`}>
          <span data-testid={`${id}-done`}>{done(shown)}</span>
          {running && !stopping && pollError === null && secondsLeft !== null && (
            <span className="ml-2" data-testid={`${id}-left`}>
              {aboutLeft(secondsLeft)} left{moreSteps?.(shown) === true ? " in this step" : ""}
            </span>
          )}
          <span className="ml-2" data-testid={countsId}>
            {counts(shown)}
          </span>
        </span>
      )}
      {by !== null && (
        <span className="text-sm text-muted" data-testid={`${id}-by`}>
          {by}
        </span>
      )}
      {children}
      {shown?.note != null && (
        <span className="text-sm" data-testid={`${id}-note`}>
          {shown.note}
        </span>
      )}
      {shown !== null && shown.error !== null && (
        <p role="alert" className="text-sm text-bad-fg" data-testid={`${id}-error`}>
          {shown.error}
        </p>
      )}
      {note !== null && (
        <span className="text-sm" data-testid={`${id}-request-note`}>
          {note}
        </span>
      )}
      {actionError !== null && (
        <p role="alert" className="text-sm text-bad-fg" data-testid={`${id}-request-error`}>
          {actionError}
        </p>
      )}
      {pollError !== null && (
        <p role="alert" className="text-sm text-bad-fg" data-testid={`${id}-poll-error`}>
          {pollError}
        </p>
      )}
    </ScanRow>
  );
}
