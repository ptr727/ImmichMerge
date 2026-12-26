import { buttonClass } from "./Modal";

interface Props {
  // Names the run and what it holds off.
  text: string;
  // Why the slot could not be read, which leaves the run named.
  error: string | null;
  // Opens the run's progress, or null where this page has no view for its kind.
  onShow: (() => void) | null;
}

// The line under a page's actions that says which run holds them off.
export default function OtherRunNote({ text, error, onShow }: Props) {
  return (
    <p role="status" className="flex items-center gap-3 border-b border-line bg-warn-bg px-3 py-1.5 text-sm text-warn-fg" data-testid="other-run-note">
      <span className="flex-1">
        {text}
        {error !== null && ` Whether it has ended could not be read: ${error}`}
      </span>
      {onShow !== null && (
        <button type="button" onClick={onShow} title="Open the progress of the run that is active" className={buttonClass}>
          Show progress
        </button>
      )}
    </p>
  );
}
