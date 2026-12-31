import { useContext } from "react";
import { readRotationScan, startRotationScan, stopRotationScan } from "./api";
import { queueChange } from "./merge";
import ScanControls from "./ScanControls";
import { ScanPanelContext } from "./scanPanel";
import type { Reading } from "./timeLeft";
import type { RotationScanState } from "./types";
import { useScanRun, type ScanRefresh } from "./useScanPoll";

export function rotationPhase(doc: RotationScanState): string {
  if (doc.state !== "running" || doc.phase === null) return doc.state;
  return `${doc.state}, ${doc.phase === "queued" ? "queued photos" : "the library"}`;
}

export function rotationCounts(doc: RotationScanState): string {
  const unscored = doc.unscored > 0 ? `, ${doc.unscored} unscored` : "";
  return `${queueChange(doc)}${unscored}`;
}

export function rotationReading(doc: RotationScanState): Reading {
  return { key: `${doc.run}|${doc.phase}`, done: doc.done, total: doc.total, cap: null };
}

interface Props {
  onChanged: (kind: ScanRefresh) => void;
}

export default function RotationScan({ onChanged }: Props) {
  const panel = useContext(ScanPanelContext);
  const scan = useScanRun<RotationScanState>({
    eager: panel?.scheduled,
    read: readRotationScan,
    stop: stopRotationScan,
    stopLabel: "Stopping the rotation scan",
    onChanged,
    reading: rotationReading,
  });
  const { data: doc, start } = scan;
  const unavailable = doc?.unavailable ?? null;

  return (
    <ScanControls
      id="rotation"
      label="Rotation model"
      about="A model in the image judges each photo's picture, and proposes a turn."
      name="rotation scan"
      titles={{
        start: "Run the rotation scan, which adds the photos it finds turned to the suspects with a proposed turn. It changes nothing in Immich, so dry run does not apply.",
        stop: "Stop the running rotation scan. What it found so far stays in the suspects.",
      }}
      scan={scan}
      onStart={() => start(startRotationScan, "Starting the rotation scan", "the rotation scan")}
      blocked={unavailable}
      phase={rotationPhase}
      counts={rotationCounts}
      startedBy={(shown) => (shown.started_by === "schedule" ? "Started automatically" : null)}
    >
      {unavailable !== null && (
        <span className="text-sm text-warn-fg" data-testid="rotation-unavailable">
          {unavailable}
        </span>
      )}
    </ScanControls>
  );
}
