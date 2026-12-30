import { readRotationScan, startRotationScan, stopRotationScan } from "./api";
import { queueChange } from "./merge";
import ScanControls from "./ScanControls";
import type { Reading } from "./timeLeft";
import type { RotationScanState } from "./types";
import { useScanRun, type ScanRefresh } from "./useScanPoll";

const TRIAL = "On trial: a second detector, compared with the CLIP one. Run this scan first, run the CLIP scan when it pauses or ends, then answer, so that both opinions are stored.";

export function rotationPhase(doc: RotationScanState): string {
  if (doc.state !== "running" || doc.phase === null) return doc.state;
  return `${doc.state}, ${doc.phase === "queued" ? "queued photos" : "the library"}`;
}

export function rotationCounts(doc: RotationScanState): string {
  const unscored = doc.unscored > 0 ? `, ${doc.unscored} unscored` : "";
  return `${queueChange(doc)}${unscored}`;
}

// The scan also ends at its limit of waiting proposals, which only the library's photos count toward.
export function rotationReading(doc: RotationScanState): Reading {
  const limited = doc.phase === "library" && doc.waiting !== null;
  const cap = limited ? { room: Math.max(0, doc.limit - (doc.waiting ?? 0)), made: doc.added + doc.updated } : null;
  return { key: `${doc.run}|${doc.phase}`, done: doc.done, total: doc.total, cap };
}

interface Props {
  onChanged: (kind: ScanRefresh) => void;
}

export default function RotationScan({ onChanged }: Props) {
  const scan = useScanRun<RotationScanState>({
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
      about="A model on trial judges each photo's picture, and proposes a turn."
      name="rotation scan"
      labelTitle={TRIAL}
      titles={{
        start: `${TRIAL} It adds the photos it finds turned to the suspects, and changes nothing in Immich, so dry run does not apply.`,
        stop: "Stop the running rotation scan. What it found so far stays in the suspects.",
      }}
      scan={scan}
      onStart={() => start(startRotationScan, "Starting the rotation scan")}
      blocked={unavailable}
      phase={rotationPhase}
      counts={rotationCounts}
    >
      {doc !== null && doc.waiting !== null && doc.waiting > 0 && (
        <span className="text-sm text-muted" data-testid="rotation-waiting">
          {doc.waiting} of {doc.limit} proposals waiting
        </span>
      )}
      {unavailable !== null && (
        <span className="text-sm text-warn-fg" data-testid="rotation-unavailable">
          {unavailable}
        </span>
      )}
    </ScanControls>
  );
}
