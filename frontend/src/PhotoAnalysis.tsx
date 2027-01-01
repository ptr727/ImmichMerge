import { readAnalysis, startAnalysis, stopAnalysis } from "./api";
import { QUEUE_LABELS } from "./pipeline";
import ScanControls from "./ScanControls";
import type { Reading } from "./timeLeft";
import type { PhotoAnalysisState } from "./types";
import { useScanRun } from "./useScanPoll";

const WHAT = "Looks once at every photo's preview and stores small measurements of it. It changes nothing in Immich, and later runs do only new or changed photos and those that failed. Nothing uses the result yet, and finding duplicates will.";

export function analysisPhase(doc: PhotoAnalysisState): string {
  if (doc.state !== "running" || doc.waiting_for.length === 0) return doc.state.charAt(0).toUpperCase() + doc.state.slice(1);
  return `Waiting for Immich: ${doc.waiting_for.map((name) => QUEUE_LABELS[name] ?? name).join(", ")}`;
}

export function analysisCounts(doc: PhotoAnalysisState): string {
  return doc.unchanged === null ? "" : `${doc.unchanged} already analyzed, ${doc.skipped} skipped`;
}

// A wait for Immich starts the samples over, so that it does not count against the rate.
export function analysisReading(doc: PhotoAnalysisState): Reading {
  return { key: `${doc.run}|${doc.waiting_for.length > 0}`, done: doc.done, total: doc.total, cap: null };
}

export default function PhotoAnalysis({ className }: { className?: string }) {
  const scan = useScanRun<PhotoAnalysisState>({
    read: readAnalysis,
    stop: stopAnalysis,
    stopLabel: "Stopping the photo analysis",
    reading: analysisReading,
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
      className={className}
      onStart={() => scan.start(startAnalysis, "Starting the photo analysis", "the photo analysis")}
      phase={analysisPhase}
      counts={analysisCounts}
    />
  );
}
