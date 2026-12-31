import { useCallback, useState, type ReactNode } from "react";
import { DENSITIES, type Density } from "./CandidateGrid";
import { chip, Segmented } from "./controls";
import { PanelIcon } from "./icons";

// The controls and the side panel that each grid of the workbench has.

export function CardSizeControl({ value, onChange, noun }: { value: Density; onChange: (value: Density) => void; noun: string }) {
  return (
    <Segmented
      label="Card size"
      value={value}
      onChange={onChange}
      options={(Object.keys(DENSITIES) as Density[]).map((option) => ({
        value: option,
        label: DENSITIES[option].label.charAt(0),
        name: `${DENSITIES[option].label} cards`,
        title: `Show ${DENSITIES[option].label.toLowerCase()} ${noun} cards`,
      }))}
    />
  );
}

// The browser keeps a page's card size under its own key.
export function useStoredDensity(key: string): [Density, (density: Density) => void] {
  const [density, setDensity] = useState<Density>(() => {
    try {
      const stored = window.localStorage.getItem(key);
      return stored !== null && Object.hasOwn(DENSITIES, stored) ? (stored as Density) : "medium";
    } catch {
      // Storage the browser refuses leaves the default.
      return "medium";
    }
  });
  const keep = useCallback(
    (next: Density) => {
      setDensity(next);
      try {
        window.localStorage.setItem(key, next);
      } catch {
        // The choice then lasts as long as the page.
      }
    },
    [key],
  );
  return [density, keep];
}

// Whether at least half of the element shows in the grid, or a taller one fills at least half of the grid.
// An element with no height counts as shown.
export function inSight(element: Element, grid: Element): boolean {
  const box = element.getBoundingClientRect();
  const frame = grid.getBoundingClientRect();
  const shown = Math.min(box.bottom, frame.bottom, window.innerHeight) - Math.max(box.top, frame.top, 0);
  return box.height === 0 || shown >= Math.min(box.height, frame.height) / 2;
}

export function InspectorToggle({ open, onToggle }: { open: boolean; onToggle: () => void }) {
  return (
    <button
      type="button"
      aria-pressed={open}
      aria-label="Inspector"
      title="Show or hide the inspector"
      onClick={onToggle}
      className={`${chip} ml-auto ${open ? "border-accent bg-raised" : "border-line text-muted hover:bg-raised"}`}
    >
      <PanelIcon />
      <span className="hidden 2xl:inline">Inspector</span>
    </button>
  );
}

interface PanelProps {
  // The panel's share of the row it sits in, which its left edge changes.
  fraction: number;
  onFraction: (update: (previous: number) => number) => void;
  children: ReactNode;
}

const clampFraction = (value: number): number => Math.min(0.6, Math.max(0.2, value));

export function InspectorPanel({ fraction, onFraction, children }: PanelProps) {
  const startDrag = (event: React.PointerEvent<HTMLDivElement>) => {
    event.currentTarget.setPointerCapture(event.pointerId);
  };
  const drag = (event: React.PointerEvent<HTMLDivElement>) => {
    const row = event.currentTarget.parentElement;
    if (!event.currentTarget.hasPointerCapture(event.pointerId) || row === null) return;
    const box = row.getBoundingClientRect();
    onFraction(() => clampFraction((box.right - event.clientX) / box.width));
  };
  return (
    <>
      <div
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize inspector"
        aria-valuemin={20}
        aria-valuemax={60}
        aria-valuenow={Math.round(fraction * 100)}
        tabIndex={0}
        title="Drag, or press the left and right arrow keys, to resize the inspector"
        onPointerDown={startDrag}
        onPointerMove={drag}
        onKeyDown={(event) => {
          if (event.key === "ArrowLeft") onFraction((previous) => clampFraction(previous + 0.02));
          else if (event.key === "ArrowRight") onFraction((previous) => clampFraction(previous - 0.02));
          else return;
          event.preventDefault();
        }}
        className="w-1.5 shrink-0 cursor-col-resize bg-line hover:bg-accent focus-visible:bg-accent focus-visible:outline-none"
      />
      <aside aria-label="Inspector" className="shrink-0 overflow-y-auto bg-panel" style={{ width: `${fraction * 100}%` }} data-testid="inspector-panel">
        {children}
      </aside>
    </>
  );
}
