import { useMemo } from "react";
import type { Bounds, Marker } from "./logic";

const THUMB = 16;
const HEIGHT = 44;

interface Props {
  bounds: Bounds;
  value: number;
  bins: number[];
  marker: Marker | null;
  onChange: (value: number) => void;
}

// The histogram shares the track's x scale, inset by half a thumb so a bin sits over the value it stands for.
export default function DistanceSlider({ bounds, value, bins, marker, onChange }: Props) {
  const peak = useMemo(() => bins.reduce((most, count) => Math.max(most, count), 1), [bins]);
  const span = bounds.max - bounds.min;
  const shown = marker !== null && marker.distance >= bounds.min && marker.distance <= bounds.max;
  const at = (distance: number) => `${((distance - bounds.min) / span) * 100}%`;

  return (
    <div className="flex min-w-0 flex-1 items-center gap-3">
      <label htmlFor="distance-slider" className="text-sm font-medium">
        Distance
      </label>
      <span className="text-xs text-muted tabular-nums">{bounds.min.toFixed(2)}</span>
      <div className="relative min-w-24 flex-1 sm:min-w-40">
        <div className="relative pt-4" style={{ marginInline: THUMB / 2 }}>
          <svg
            viewBox={`0 0 ${bins.length} 1`}
            preserveAspectRatio="none"
            width="100%"
            height={HEIGHT}
            role="img"
            aria-label="Histogram of candidate distances"
            className="block"
          >
            {bins.map((count, index) => {
              const edge = bounds.min + (index + 1) / 100;
              // A square root keeps a thin tail visible beside a tall peak.
              const height = count === 0 ? 0 : Math.max(0.05, Math.sqrt(count / peak));
              return (
                <rect
                  // Bins are fixed positions, so the position is the identity.
                  key={index}
                  x={index + 0.08}
                  width={0.84}
                  y={1 - height}
                  height={height}
                  className={edge <= value + 1e-9 ? "fill-accent" : "fill-line"}
                />
              );
            })}
          </svg>
          {shown && (
            <span
              className="pointer-events-none absolute top-0 bottom-0 border-l-2 border-dashed border-fg"
              style={{ left: at(marker.distance) }}
              data-testid="immich-marker"
            >
              <span className="absolute top-0 left-1 text-xs leading-4 font-medium whitespace-nowrap text-muted">
                {marker.label}
              </span>
            </span>
          )}
        </div>
        <input
          id="distance-slider"
          type="range"
          min={bounds.min}
          max={bounds.max}
          step={0.01}
          value={value}
          onChange={(event) => onChange(Number(event.target.value))}
          title="Show the candidates up to this distance. A lower distance means a closer match. This filters the view only."
          aria-valuetext={`${value.toFixed(2)} cosine distance`}
          className="distance-range block w-full"
        />
      </div>
      <span className="text-xs text-muted tabular-nums">{bounds.max.toFixed(2)}</span>
      <output htmlFor="distance-slider" className="w-12 text-right text-lg font-semibold tabular-nums" data-testid="slider-value">
        {value.toFixed(2)}
      </output>
    </div>
  );
}
