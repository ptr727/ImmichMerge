import type { ReactNode } from "react";
import { buttonClass } from "./Modal";
import type { useScanRun } from "./useScanPoll";

interface ScanDocument {
  run: string | null;
  state: string;
  done: number;
  total: number;
  error: string | null;
}

export interface ScanTitles {
  start: string;
  stop: string;
}

interface Props<T extends ScanDocument> {
  id: string;
  label: string;
  name: string;
  labelTitle?: string;
  titles: ScanTitles;
  scan: ReturnType<typeof useScanRun<T>>;
  onStart: () => void;
  blocked?: string | null;
  phase: (doc: T) => string;
  counts: (doc: T) => string;
  children?: ReactNode;
}

export default function ScanControls<T extends ScanDocument>({ id, label, name, labelTitle, titles, scan, onStart, blocked = null, phase, counts, children }: Props<T>) {
  const { data: doc, error: pollError, actionError, running, starting, stopping, stop } = scan;
  const error = doc?.error ?? "";
  const failed = doc?.state === "failed";
  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1" data-testid={`${id}-scan`}>
      <span className="text-sm text-muted" title={labelTitle}>
        {label}
      </span>
      <button
        type="button"
        className={buttonClass}
        disabled={running || starting || blocked !== null}
        title={starting ? `The ${name} is being started` : running ? `A ${name} is already running` : (blocked ?? titles.start)}
        onClick={onStart}
      >
        Start {name}
      </button>
      <button
        type="button"
        className={buttonClass}
        disabled={!running || stopping}
        title={stopping ? `The stop was requested and the ${name} is finishing its current step` : running ? titles.stop : `No ${name} is running`}
        onClick={stop}
      >
        Stop {name}
      </button>
      <span role="status" className="text-sm text-muted" data-testid={`${id}-state`}>
        {starting ? "Starting" : stopping ? "Stopping" : doc === null ? "" : doc.state === "idle" ? "Idle" : phase(doc)}
      </span>
      {!starting && doc !== null && doc.state !== "idle" && (
        <span className="text-sm text-muted" data-testid={`${id}-progress`}>
          <span data-testid={`${id}-done`}>{doc.total > 0 ? `${doc.done} of ${doc.total}` : ""}</span>
          <span className="ml-2" data-testid={`${id}-counts`}>
            {counts(doc)}
          </span>
        </span>
      )}
      {children}
      {error !== "" &&
        (failed ? (
          <p role="alert" className="text-sm text-bad-fg" data-testid={`${id}-error`}>
            {error}
          </p>
        ) : (
          <span className="text-sm" data-testid={`${id}-note`}>
            {error}
          </span>
        ))}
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
    </div>
  );
}
