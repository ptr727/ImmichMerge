import { readAnalysis, startAnalysis, stopAnalysis } from "./api";
import { QUEUE_LABELS } from "./pipeline";
import ScanControls from "./ScanControls";
import type { PhotoAnalysisState } from "./types";
import { useScanRun } from "./useScanPoll";

const WHAT = "Looks once at every photo's preview and stores small measurements of it. It changes nothing in Immich, and later runs do only new or changed photos. Nothing uses the result yet, and finding duplicates will.";

export function analysisPhase(doc: PhotoAnalysisState): string {
  if (doc.state !== "running" || doc.waiting_for.length === 0) return doc.state;
  return `waiting for Immich: ${doc.waiting_for.map((name) => QUEUE_LABELS[name] ?? name).join(", ")}`;
}

export function analysisDone(doc: PhotoAnalysisState): string {
  return doc.total > 0 ? `${doc.done} of ${doc.total}` : "";
}

export function analysisCounts(doc: PhotoAnalysisState): string {
  return `${doc.unchanged} already analyzed, ${doc.skipped} skipped`;
}

export default function PhotoAnalysis() {
  const scan = useScanRun<PhotoAnalysisState>({
    read: readAnalysis,
    stop: stopAnalysis,
    stopLabel: "Stopping the photo analysis",
  });

  return (
    <ScanControls
      id="analysis"
      label="Photo analysis"
      name="photo analysis"
      labelTitle={WHAT}
      titles={{
        start: WHAT,
        stop: "Stop the running photo analysis. The photos it looked at stay analyzed.",
      }}
      scan={scan}
      onStart={() => scan.start(startAnalysis, "Starting the photo analysis")}
      phase={analysisPhase}
      done={analysisDone}
      counts={analysisCounts}
    />
  );
}
