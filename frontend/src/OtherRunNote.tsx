import { otherRunText } from "./MergeDialog";
import { buttonClass } from "./Modal";
import type { ActiveRun, MergeRun } from "./types";

interface Props {
  run: ActiveRun;
  // Why the slot could not be read, which leaves the run named.
  error: string | null;
  // Opens the progress view, which only a merge run has here.
  onShow: (run: MergeRun) => void;
}

// The line under a merge page's actions that says which run holds them off.
export default function OtherRunNote({ run, error, onShow }: Props) {
  return (
    <p role="status" className="flex items-center gap-3 border-b border-line bg-warn-bg px-3 py-1.5 text-sm text-warn-fg" data-testid="other-run-note">
      <span className="flex-1">
        {otherRunText(run)}
        {error !== null && ` Whether it has ended could not be read: ${error}`}
      </span>
      {run.kind === "merge" && (
        <button type="button" onClick={() => onShow(run)} title="Open the progress of the merge that is running" className={buttonClass}>
          Show progress
        </button>
      )}
    </p>
  );
}
