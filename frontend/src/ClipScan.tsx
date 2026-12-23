import { readClipScan, startClipScan, stopClipScan } from "./api";
import { queueChange } from "./merge";
import { buttonClass } from "./Modal";
import type { ClipScanState } from "./types";
import { useScanRun, type ScanRefresh } from "./useScanPoll";

export const CLIP_REMEDY = "Immich's remedy is running smart search again on all assets.";

export function clipPhase(doc: ClipScanState): string {
  return doc.phase === null ? doc.state : `${doc.state}, ${doc.phase}`;
}

export function clipDone(doc: ClipScanState): string {
  return doc.total > 0 ? `${doc.done} of ${doc.total}` : "";
}

export function clipCounts(doc: ClipScanState): string {
  const unscored = doc.unscored > 0 ? `, ${doc.unscored} unscored` : "";
  return `${queueChange(doc)}${unscored}`;
}

export function belowFloorShare(doc: ClipScanState): number {
  return doc.model_check?.below_floor_share ?? 0;
}

interface Props {
  onChanged: (kind: ScanRefresh) => void;
}

export default function ClipScan({ onChanged }: Props) {
  const { data: doc, error: pollError, actionError, running, starting, stopping, start, stop } = useScanRun<ClipScanState>({
    read: readClipScan,
    stop: stopClipScan,
    stopLabel: "Stopping the CLIP scan",
    onChanged,
  });

  const share = doc === null ? 0 : belowFloorShare(doc);
  const error = doc?.error ?? "";
  const failed = doc?.state === "failed";

  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1" data-testid="clip-scan">
      <span className="text-sm text-muted">CLIP scan</span>
      <button
        type="button"
        className={buttonClass}
        disabled={running || starting}
        title={starting ? "The CLIP scan is being started" : running ? "A CLIP scan is already running" : "Run the CLIP scan, which adds the photos it finds turned to the suspects with a proposed turn. It changes nothing in Immich, so dry run does not apply."}
        onClick={() => start(startClipScan, "Starting the CLIP scan")}
      >
        Start CLIP scan
      </button>
      <button
        type="button"
        className={buttonClass}
        disabled={!running || stopping}
        title={stopping ? "The stop was requested and the CLIP scan is finishing its current step" : running ? "Stop the running CLIP scan. What it found so far stays in the suspects." : "No CLIP scan is running"}
        onClick={stop}
      >
        Stop CLIP scan
      </button>
      <span role="status" className="text-sm text-muted" data-testid="clip-state">
        {starting ? "Starting" : stopping ? "Stopping" : doc === null ? "" : doc.state === "idle" ? "Idle" : clipPhase(doc)}
      </span>
      {!starting && doc !== null && doc.state !== "idle" && (
        <span className="text-sm text-muted" data-testid="clip-progress">
          <span data-testid="clip-done">{clipDone(doc)}</span>
          <span className="ml-2" data-testid="clip-counts">
            {clipCounts(doc)}
          </span>
        </span>
      )}
      {doc?.classifier != null && (
        <span className="text-sm text-muted" data-testid="clip-classifier">
          Classifier {doc.classifier.model}, trained under Immich {doc.classifier.version}, held-out accuracy {(doc.classifier.holdout_accuracy * 100).toFixed(1)}%
        </span>
      )}
      {share > 0 && (
        <span className="text-sm text-muted" data-testid="clip-below-floor">
          {(share * 100).toFixed(1)}% of the checked assets do not match their stored embeddings.
        </span>
      )}
      {share > 0 && (
        <span className="text-sm text-muted" data-testid="clip-remedy">
          {CLIP_REMEDY}
        </span>
      )}
      {error !== "" &&
        (failed ? (
          <p role="alert" className="text-sm text-bad-fg" data-testid="clip-error">
            {error}
          </p>
        ) : (
          <span className="text-sm" data-testid="clip-note">
            {error}
          </span>
        ))}
      {actionError !== null && (
        <p role="alert" className="text-sm text-bad-fg" data-testid="clip-request-error">
          {actionError}
        </p>
      )}
      {pollError !== null && (
        <p role="alert" className="text-sm text-bad-fg" data-testid="clip-poll-error">
          {pollError}
        </p>
      )}
    </div>
  );
}
