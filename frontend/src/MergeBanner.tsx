import { usePersonName } from "./hooks";
import { CheckIcon, DismissIcon, WarnIcon } from "./icons";
import { bannerText, toneOf } from "./merge";
import { buttonClass } from "./Modal";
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
  const good = toneOf(run) === "good";
  return (
    <div
      role="status"
      data-testid="merge-banner"
      data-run-anchor={run.anchor_id}
      data-tone={good ? "good" : "attention"}
      className={`flex items-center gap-3 border-b border-line px-3 py-2 text-sm ${good ? "bg-ok-bg text-ok-fg" : "bg-warn-bg text-warn-fg"}`}
    >
      {good ? <CheckIcon className="h-4 w-4 shrink-0" /> : <WarnIcon className="h-4 w-4 shrink-0" />}
      <span className="min-w-0 flex-1 font-medium">{bannerText(run, anchorName)}</span>
      <button type="button" onClick={onReport} title="Open the report of this run. Nothing is sent to Immich by opening it." className={buttonClass}>
        View report
      </button>
      <button type="button" onClick={onDismiss} aria-label="Dismiss" title="Hide this line" className={`${buttonClass} flex items-center px-2`}>
        <DismissIcon />
      </button>
    </div>
  );
}
