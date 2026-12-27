import { useId, useLayoutEffect, useRef, type ReactNode } from "react";
import { useFocusTrap, useSteadyBottom } from "./hooks";

interface Props {
  title: string;
  // Esc does nothing when this is missing, so a dialog can refuse to be dismissed. A backdrop click never closes it.
  onEscape?: () => void;
  footer: ReactNode;
  children: ReactNode;
}

// A modal with the lightbox's focus trap, a scrolling body, and a footer that stays in view and in place.
export default function Modal({ title, onEscape, footer, children }: Props) {
  const frame = useRef<HTMLDivElement>(null);
  const dialog = useRef<HTMLDivElement>(null);
  const titleId = useId();
  useFocusTrap(dialog);
  useSteadyBottom(frame, dialog);
  useLayoutEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      // The workbench's window listener must not also act on the press that closed this dialog.
      event.stopPropagation();
      onEscape?.();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onEscape]);
  return (
    <div ref={frame} className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
      <div
        ref={dialog}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        data-testid="merge-dialog"
        className="flex max-h-full w-full max-w-3xl flex-col rounded-lg border border-line bg-panel shadow-2xl outline-none"
      >
        <h2 id={titleId} className="shrink-0 border-b border-line px-5 py-3 text-lg font-semibold">
          {title}
        </h2>
        <div className="min-h-0 flex-1 space-y-3 overflow-y-auto px-5 py-4 text-sm">{children}</div>
        <div className="flex shrink-0 flex-wrap items-center justify-end gap-3 border-t border-line px-5 py-3">{footer}</div>
      </div>
    </div>
  );
}

export const buttonClass =
  "rounded bg-raised px-3.5 py-1.5 text-sm font-medium text-fg hover:bg-line focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-60";
export const primaryClass =
  "rounded bg-accent px-4 py-1.5 text-sm font-semibold text-on-accent hover:opacity-90 focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-panel focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-60";
