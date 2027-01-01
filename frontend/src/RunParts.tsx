import { useVirtualizer } from "@tanstack/react-virtual";
import { useState, type ReactNode } from "react";
import { faceUrl, failureText, postJson } from "./api";
import { useMergePolling } from "./hooks";
import { CheckIcon, DismissIcon, WarnIcon } from "./icons";
import { formatCount } from "./merge";
import Modal, { buttonClass } from "./Modal";
import { noteEnded } from "./runWatch";

export const ROW_HEIGHT = 44;

export function Thumbnail({ face }: { face: string | null }) {
  const [broken, setBroken] = useState(false);
  // A face that no longer exists answers 404, and the placeholder stands in for the broken image.
  if (face === null || broken) return <span className="h-8 w-8 shrink-0 rounded bg-raised ring-1 ring-line" aria-hidden="true" data-testid="report-placeholder" />;
  return <img src={faceUrl(face, 160)} alt="" width={32} height={32} onError={() => setBroken(true)} className="h-8 w-8 shrink-0 rounded object-cover ring-1 ring-line" />;
}

interface BannerProps {
  good: boolean;
  testId: string;
  runAnchor?: string;
  reportTitle: string;
  onReport: () => void;
  onDismiss: () => void;
  children: ReactNode;
}

// The line above the grid after a run.
export function RunBanner({ good, testId, runAnchor, reportTitle, onReport, onDismiss, children }: BannerProps) {
  return (
    <div
      role="status"
      data-testid={testId}
      data-run-anchor={runAnchor}
      data-tone={good ? "good" : "attention"}
      className={`flex items-center gap-3 border-b border-line px-3 py-2 text-sm ${good ? "bg-ok-bg text-ok-fg" : "bg-warn-bg text-warn-fg"}`}
    >
      {good ? <CheckIcon className="h-4 w-4 shrink-0" /> : <WarnIcon className="h-4 w-4 shrink-0" />}
      <span className="min-w-0 flex-1 font-medium">{children}</span>
      <button type="button" onClick={onReport} title={reportTitle} className={buttonClass}>
        View report
      </button>
      <button type="button" onClick={onDismiss} aria-label="Dismiss" title="Hide this line" className={`${buttonClass} flex items-center px-2`}>
        <DismissIcon />
      </button>
    </div>
  );
}

interface ProgressProps<T extends { state: string; run_id: string }> {
  run: T;
  onState: (run: T) => void;
  title: string;
  stopLabel: string;
  stopTitle: string;
  testPrefix: string;
  label: string;
  text: string;
  fraction: number;
  note: string;
}

// Polls a run while it runs and posts its stop. Every run's progress view shares this, whatever the kind.
export function useStoppableRun<T extends { state: string }>(run: { state: string; run_id: string }, onState: (run: T) => void) {
  const [stopping, setStopping] = useState(false);
  const [stopError, setStopError] = useState<string | null>(null);
  const pollError = useMergePolling<T>(run.state === "running" ? run.run_id : null, onState);
  const stop = () => {
    setStopping(true);
    postJson<T>(`/api/merge/${encodeURIComponent(run.run_id)}/stop`, {}).then(
      (answered) => {
        // The run can end before the stop reaches it, and this answer is then the last one read of it.
        if (answered.state !== "running") noteEnded(run.run_id);
        onState(answered);
      },
      (error: unknown) => {
        setStopping(false);
        setStopError(failureText(error, "whether the stop arrived"));
      },
    );
  };
  return { stopping, stop, error: stopError ?? pollError };
}

export function RunProgress<T extends { state: string; run_id: string }>({ run, onState, title, stopLabel, stopTitle, testPrefix, label, text, fraction, note }: ProgressProps<T>) {
  const { stopping, stop, error } = useStoppableRun(run, onState);
  const percent = Math.round(fraction * 100);
  return (
    <Modal
      title={title}
      footer={
        <button type="button" onClick={stop} disabled={stopping} title={stopping ? "The stop was requested and the run is finishing its current step" : stopTitle} className={buttonClass}>
          {stopping ? "Stopping..." : stopLabel}
        </button>
      }
    >
      <div role="status" aria-live="polite" data-testid={`${testPrefix}-progress-text`}>
        {text}
      </div>
      <div
        role="progressbar"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent}
        data-testid={`${testPrefix}-progress-bar`}
        className="h-3 overflow-hidden rounded-full bg-raised ring-1 ring-line"
      >
        <div className="h-full bg-accent motion-safe:transition-[width]" style={{ width: `${percent}%` }} />
      </div>
      <p className="text-muted">{note}</p>
      {error !== null && (
        <p role="alert" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          {error}
        </p>
      )}
    </Modal>
  );
}

interface ListProps<T> {
  title: string;
  items: T[];
  testId: string;
  children: (item: T) => ReactNode;
}

export function RowList<T>({ title, items, testId, children }: ListProps<T>) {
  const [scroller, setScroller] = useState<HTMLDivElement | null>(null);
  // eslint-disable-next-line react-hooks/incompatible-library
  const virtualizer = useVirtualizer({ count: items.length, getScrollElement: () => scroller, estimateSize: () => ROW_HEIGHT, overscan: 6 });
  const height = Math.min(items.length, 5) * ROW_HEIGHT;
  return (
    <section aria-label={title} data-testid={testId} data-count={items.length}>
      <h3 className="mb-1 font-semibold">
        {title} <span className="font-normal text-muted tabular-nums">({formatCount(items.length)})</span>
      </h3>
      {items.length === 0 ? (
        <p className="text-xs text-muted">None</p>
      ) : (
        <div ref={setScroller} className="overflow-y-auto rounded border border-line bg-surface" style={{ height }}>
          <div className="relative" style={{ height: virtualizer.getTotalSize() }}>
            {virtualizer.getVirtualItems().map((row) => (
              <div key={row.key} className="absolute inset-x-0" style={{ top: row.start }}>
                {children(items[row.index])}
              </div>
            ))}
          </div>
        </div>
      )}
    </section>
  );
}
