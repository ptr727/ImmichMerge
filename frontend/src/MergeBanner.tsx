import { usePersonName } from "./hooks";
import { bannerText, toneOf } from "./merge";
import { RunBanner } from "./RunParts";
import type { MergeRun } from "./types";

interface Props {
  run: MergeRun;
  onReport: () => void;
  onDismiss: () => void;
}

// The line above the grid after a run, kept until it is dismissed or the anchor changes.
// A completed or simulated run's line names the anchor the run recorded, which a reattached run can hold apart from the anchor that is open.
export default function MergeBanner({ run, onReport, onDismiss }: Props) {
  const anchorName = usePersonName(run.anchor_id);
  return (
    <RunBanner good={toneOf(run) === "good"} testId="merge-banner" runAnchor={run.anchor_id} reportTitle="Open the report of this run. Nothing is sent to Immich by opening it." onReport={onReport} onDismiss={onDismiss}>
      {bannerText(run, anchorName)}
    </RunBanner>
  );
}
