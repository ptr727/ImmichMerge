import { useContext } from "react";
import { readClipScan, startClipScan, stopClipScan } from "./api";
import { queueChange } from "./merge";
import ScanControls from "./ScanControls";
import { ScanPanelContext } from "./scanPanel";
import type { Reading } from "./timeLeft";
import type { ClipScanState } from "./types";
import { useScanRun, type ScanRefresh } from "./useScanPoll";

export const CLIP_REMEDY = "Immich's remedy is running smart search again on all assets.";

export function clipPhase(doc: ClipScanState): string {
  return doc.state !== "running" || doc.phase === null ? doc.state : `${doc.state}, ${doc.phase}`;
}

export function clipCounts(doc: ClipScanState): string {
  const unscored = doc.unscored > 0 ? `, ${doc.unscored} unscored` : "";
  return `${queueChange(doc)}${unscored}`;
}

export function clipReading(doc: ClipScanState): Reading {
  return { key: `${doc.run}|${doc.phase}`, done: doc.done, total: doc.total, cap: null };
}

export function belowFloorShare(doc: ClipScanState): number {
  return doc.model_check?.below_floor_share ?? 0;
}

interface Props {
  onChanged: (kind: ScanRefresh) => void;
}

export default function ClipScan({ onChanged }: Props) {
  const panel = useContext(ScanPanelContext);
  const scan = useScanRun<ClipScanState>({
    eager: panel?.scheduled,
    read: readClipScan,
    stop: stopClipScan,
    stopLabel: "Stopping the CLIP scan",
    onChanged,
    reading: clipReading,
  });
  const { data: doc, start } = scan;

  const share = doc === null ? 0 : belowFloorShare(doc);

  return (
    <ScanControls
      id="clip"
      label="CLIP scan"
      about="Finds turned photos from their smart search data, and proposes a turn."
      name="CLIP scan"
      titles={{
        start: "Run the CLIP scan, which adds the photos it finds turned to the suspects with a proposed turn. It changes nothing in Immich, so dry run does not apply.",
        stop: "Stop the running CLIP scan. What it found so far stays in the suspects.",
      }}
      scan={scan}
      onStart={() => start(startClipScan, "Starting the CLIP scan")}
      phase={clipPhase}
      counts={clipCounts}
      startedBy={(shown) => (shown.started_by === "schedule" ? "Started automatically" : null)}
      moreSteps={(shown) => shown.phase !== "confirming"}
    >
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
    </ScanControls>
  );
}
