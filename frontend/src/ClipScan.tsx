import { useState } from "react";
import { messageOf, readClipScan, startClipScan, stopClipScan } from "./api";
import { queueChange } from "./merge";
import { buttonClass } from "./Modal";
import type { ClipScanState } from "./types";
import { useScanPoll, type ScanRefresh } from "./useScanPoll";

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
  const [refusal, setRefusal] = useState<string | null>(null);
  const [stopRequested, setStopRequested] = useState(false);
  const [starting, setStarting] = useState(false);
  const { data: doc, error: pollError, act } = useScanPoll<ClipScanState>({
    read: readClipScan,
    isRunning: (next) => next.state === "running",
    ended: (before, next) => before.state === "running" && next.state !== "running",
    onChanged,
  });

  const running = doc?.state === "running";
  const [wasRunning, setWasRunning] = useState(false);
  if (running !== wasRunning) {
    setWasRunning(running);
    if (running) setRefusal(null);
    else setStopRequested(false);
  }

  const send = (call: () => Promise<ClipScanState>, label: string, stop: boolean) => {
    setRefusal(null);
    setStopRequested(stop);
    setStarting(!stop);
    void act(call).then((failure) => {
      setStarting(false);
      if (failure === null) return;
      setStopRequested(false);
      setRefusal(`${label} failed: ${messageOf(failure)}`);
    });
  };

  const stopping = running && stopRequested;
  const share = doc === null ? 0 : belowFloorShare(doc);
  const error = doc?.error ?? "";
  const failed = doc?.state === "failed";

  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1" data-testid="clip-scan">
      <span className="text-sm text-muted">CLIP scan</span>
      <button type="button" className={buttonClass} disabled={running || starting} onClick={() => send(startClipScan, "Starting the CLIP scan", false)}>
        Start CLIP scan
      </button>
      <button type="button" className={buttonClass} disabled={!running || stopping} onClick={() => send(stopClipScan, "Stopping the CLIP scan", true)}>
        Stop CLIP scan
      </button>
      {starting && (
        <span className="text-sm text-muted" data-testid="clip-starting">
          Starting
        </span>
      )}
      {stopping && (
        <span className="text-sm text-muted" data-testid="clip-stopping">
          Stopping
        </span>
      )}
      {doc?.state === "idle" && (
        <span className="text-sm text-muted" data-testid="clip-idle">
          Idle
        </span>
      )}
      {doc !== null && doc.state !== "idle" && (
        <span className="text-sm text-muted" data-testid="clip-progress">
          <span role="status" data-testid="clip-state">
            {clipPhase(doc)}
          </span>
          <span className="ml-2" data-testid="clip-done">
            {clipDone(doc)}
          </span>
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
      {refusal !== null && (
        <p role="alert" className="text-sm text-bad-fg" data-testid="clip-request-error">
          {refusal}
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
