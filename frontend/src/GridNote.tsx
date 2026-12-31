// The grid's last note, in a corner over its bottom edge, so that it moves no card when it comes or goes.
import { useEffect, useRef, useState } from "react";
import { buttonClass } from "./Modal";

export const NOTE_MS = 6000;

interface Props {
  note: string;
  // New with every note, so the same words said again stay as long again.
  said: object;
  onGone: () => void;
  onClose: () => void;
}

export default function GridNote({ note, said, onGone, onClose }: Props) {
  const [pointed, setPointed] = useState(false);
  const [focused, setFocused] = useState(false);
  const held = pointed || focused;
  const gone = useRef(onGone);
  useEffect(() => {
    gone.current = onGone;
  });
  useEffect(() => {
    if (held) return;
    const timer = setTimeout(() => gone.current(), NOTE_MS);
    return () => clearTimeout(timer);
  }, [said, held]);
  return (
    // It takes its own presses, so none reaches a button it lies over.
    <div
      className="pointer-events-auto mr-3 mb-1 ml-auto flex w-fit max-w-[min(24rem,calc(100%-1.5rem))] items-start gap-2 rounded border border-line bg-panel py-1 pr-1 pl-2 text-sm text-muted shadow"
      data-testid="grid-note"
      onPointerEnter={() => setPointed(true)}
      onPointerLeave={() => setPointed(false)}
      onFocus={() => setFocused(true)}
      onBlur={() => setFocused(false)}
    >
      <p role="status" data-testid="orientation-note" className="min-w-0 py-0.5">
        {note}
      </p>
      <button type="button" className={`${buttonClass} shrink-0`} aria-label="Close the note" title="Close this note" onClick={onClose}>
        Close
      </button>
    </div>
  );
}
