import { HourglassIcon, SpinnerIcon } from "./icons";

interface Cancel {
  onCancel: () => void;
  // The hover text of the cancel button, which says what stopping does.
  cancelTitle: string;
  // The cancel was asked for and the operation has not stopped yet, so the button waits.
  cancelling?: boolean;
}

// Work that cannot be cancelled leaves all of `Cancel` out, and no button shows.
type Props = { label: string; className?: string } & (Cancel | { [Key in keyof Cancel]?: undefined });

// The one indicator for work of unknown duration: a turning spinner, what is happening, and a way out where there is one.
// Under prefers-reduced-motion the spinner is a still icon and the label carries the state.
export default function Busy({ label, onCancel, cancelTitle, cancelling = false, className = "" }: Props) {
  return (
    <div role="status" aria-live="polite" data-testid="busy" className={`inline-flex items-center gap-3 text-sm ${className}`}>
      <span aria-hidden="true" className="text-accent">
        <SpinnerIcon className="busy-spinner h-5 w-5" />
        <HourglassIcon className="busy-still h-5 w-5" />
      </span>
      <span>{cancelling ? `${label}, cancelling` : label}</span>
      {onCancel !== undefined && (
        <button
          type="button"
          onClick={onCancel}
          disabled={cancelling}
          title={cancelling ? "The cancel was requested and is taking effect" : cancelTitle}
          className="rounded bg-raised px-3 py-1 font-medium text-fg hover:bg-line focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none disabled:cursor-wait disabled:opacity-60"
        >
          {cancelling ? "Cancelling..." : "Cancel"}
        </button>
      )}
    </div>
  );
}
