// What the pages that ask for one answer at a time share: the arrows, the progress, the keys on buttons, and the layout choice.
import { useCallback, useState, type KeyboardEvent as ReactKeyboardEvent, type MouseEvent as ReactMouseEvent, type ReactNode } from "react";
import { Segmented } from "./controls";
import { buttonClass } from "./Modal";

export const answerButton =
  `${buttonClass} inline-flex items-center gap-2 aria-disabled:cursor-not-allowed aria-disabled:opacity-60 aria-pressed:ring-2 aria-pressed:ring-accent`;

export const ARROWS: Record<string, [number, number]> = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };

export function Kbd({ children }: { children: string }) {
  return <kbd className="rounded border border-line bg-surface px-1 font-mono text-xs">{children}</kbd>;
}

// A held Enter or Space would press the focused button over and over.
export const refuseRepeat = (event: ReactKeyboardEvent) => {
  if (event.repeat && (event.key === "Enter" || event.key === " ")) event.preventDefault();
};

interface ArrowProps {
  label: string;
  shortcuts: string;
  title: string;
  disabled: boolean;
  onPress: (event: ReactMouseEvent) => void;
  children: ReactNode;
}

// As tall as the photos, with the chevron held in view where they scroll.
export function Arrow({ label, shortcuts, title, disabled, onPress, children }: ArrowProps) {
  return (
    <button
      type="button"
      className={`${buttonClass} flex w-10 shrink-0 flex-col items-center px-0 aria-disabled:cursor-not-allowed aria-disabled:opacity-40`}
      aria-label={label}
      aria-disabled={disabled}
      aria-keyshortcuts={shortcuts}
      title={title}
      onKeyDown={refuseRepeat}
      onClick={onPress}
    >
      <span className="sticky top-4 bottom-4 my-auto">{children}</span>
    </button>
  );
}

// `noun` names what is answered, in the plural, and `note` follows the count.
export function Progress({ noun, done, left, note = "" }: { noun: string; done: number; left: number; note?: string }) {
  const total = done + left;
  if (total === 0) return null;
  return (
    <div className="ml-auto flex flex-wrap items-center gap-2 tabular-nums" data-testid="answer-progress">
      <progress aria-label={`${noun} answered`} value={done} max={total} className="w-40" />
      <span>
        {done} of {total} answered, {left} left{note}
      </span>
    </div>
  );
}

export type Layout = "single" | "grid";

export function LayoutSwitch({ value, onChange, noun = "photo" }: { value: Layout; onChange: (layout: Layout) => void; noun?: string }) {
  return (
    <Segmented<Layout>
      label="Layout"
      value={value}
      onChange={onChange}
      options={[
        { value: "single", label: "One at a time", title: `Show one ${noun} large, with its answers under it` },
        { value: "grid", label: "Grid", title: "Show cards, several on a screen" },
      ]}
    />
  );
}

// The browser keeps the choice for each page under its own key.
export function useStoredLayout(key: string, fallback: Layout): [Layout, (layout: Layout) => void] {
  const [layout, setLayout] = useState<Layout>(() => {
    try {
      const stored = window.localStorage.getItem(key);
      return stored === "single" || stored === "grid" ? stored : fallback;
    } catch {
      // Storage the browser refuses leaves the default.
      return fallback;
    }
  });
  const keep = useCallback(
    (next: Layout) => {
      setLayout(next);
      try {
        window.localStorage.setItem(key, next);
      } catch {
        // The choice then lasts as long as the page.
      }
    },
    [key],
  );
  return [layout, keep];
}
