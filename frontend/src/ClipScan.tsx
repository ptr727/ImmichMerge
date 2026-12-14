import { useEffect, useRef, useState } from "react";
import { ApiError, isAbort, messageOf, readClipScan, startClipScan, stopClipScan } from "./api";
import { RUNNING_REFRESH_MS } from "./AutomaticScans";
import { queueChange } from "./merge";
import { buttonClass } from "./Modal";
import type { ClipScanState } from "./types";

export const CLIP_POLL_MS = 2000;
export const CLIP_IDLE_POLL_MS = 60_000;
export const CLIP_REMEDY = "Immich's remedy is running smart search again on all assets.";

export function clipProgress(doc: ClipScanState): string {
  const phase = doc.phase === null ? "" : `, ${doc.phase}`;
  const done = doc.total > 0 ? ` ${doc.done} of ${doc.total}` : "";
  return `${doc.state}${phase}${done}`;
}

export function clipCounts(doc: ClipScanState): string {
  const unscored = doc.unscored > 0 ? `, ${doc.unscored} unscored` : "";
  return `${queueChange(doc)}${unscored}`;
}

export function belowFloorShare(doc: ClipScanState): number {
  return doc.model_check?.below_floor_share ?? 0;
}

export function wantsRemedy(doc: ClipScanState): boolean {
  const mismatch = doc.state === "failed" && doc.error !== null && doc.error.startsWith("Model mismatch");
  return mismatch || belowFloorShare(doc) > 0;
}

interface Props {
  onChanged: () => void;
}

export default function ClipScan({ onChanged }: Props) {
  const [doc, setDoc] = useState<ClipScanState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [poll, setPoll] = useState(0);
  const runningSeen = useRef(false);
  const refreshedAt = useRef(0);
  const changed = useRef(onChanged);
  useEffect(() => {
    changed.current = onChanged;
  }, [onChanged]);

  const observe = (next: ClipScanState) => {
    const now = Date.now();
    if (next.state === "running") {
      if (runningSeen.current && now - refreshedAt.current >= RUNNING_REFRESH_MS) {
        changed.current();
        refreshedAt.current = now;
      } else if (!runningSeen.current) {
        refreshedAt.current = now;
      }
    } else if (runningSeen.current) {
      changed.current();
    }
    runningSeen.current = next.state === "running";
    setDoc(next);
  };

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const read = () => {
      readClipScan(controller.signal).then(
        (next) => {
          observe(next);
          setError(null);
          timer = setTimeout(read, next.state === "running" ? CLIP_POLL_MS : CLIP_IDLE_POLL_MS);
        },
        (failure: unknown) => {
          if (isAbort(failure)) return;
          setError(messageOf(failure));
          timer = setTimeout(read, runningSeen.current ? CLIP_POLL_MS : CLIP_IDLE_POLL_MS);
        },
      );
    };
    read();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [poll]);

  const send = (call: () => Promise<ClipScanState>, label: string) => {
    call().then(
      (next) => {
        observe(next);
        setError(null);
        setPoll((previous) => previous + 1);
      },
      (failure: unknown) => {
        if (failure instanceof ApiError && failure.status === 409) {
          setError(null);
          setPoll((previous) => previous + 1);
        } else {
          setError(`${label} failed: ${messageOf(failure)}`);
        }
      },
    );
  };

  const running = doc?.state === "running";
  const share = doc === null ? 0 : belowFloorShare(doc);
  const remedyShown = doc !== null && wantsRemedy(doc) && !(doc.error ?? "").includes("smart search again");

  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1" data-testid="clip-scan">
      <span className="text-sm text-muted">CLIP scan</span>
      <button type="button" className={buttonClass} disabled={running} onClick={() => send(() => startClipScan(), "The CLIP scan")}>
        Start CLIP scan
      </button>
      <button type="button" className={buttonClass} disabled={!running} onClick={() => send(() => stopClipScan(), "Stopping the CLIP scan")}>
        Stop CLIP scan
      </button>
      {doc !== null && doc.state !== "idle" && (
        <span role="status" className="text-sm text-muted" data-testid="clip-progress">
          {clipProgress(doc)}
          <span className="ml-2" data-testid="clip-counts">
            {clipCounts(doc)}
          </span>
        </span>
      )}
      {doc?.classifier != null && (
        <span className="text-sm text-muted" data-testid="clip-classifier">
          Classifier {doc.classifier.model} {doc.classifier.version}, held-out accuracy {(doc.classifier.holdout_accuracy * 100).toFixed(1)}%
        </span>
      )}
      {share > 0 && (
        <span className="text-sm text-muted" data-testid="clip-below-floor">
          {(share * 100).toFixed(1)}% of the checked assets do not match their stored embeddings.
        </span>
      )}
      {remedyShown && (
        <span className="text-sm text-muted" data-testid="clip-remedy">
          {CLIP_REMEDY}
        </span>
      )}
      {doc?.error != null && doc.error !== "" && (
        <p role="alert" className="text-sm text-bad-fg" data-testid="clip-error">
          {doc.error}
        </p>
      )}
      {error !== null && (
        <p role="alert" className="text-sm text-bad-fg" data-testid="clip-request-error">
          {error}
        </p>
      )}
    </div>
  );
}
