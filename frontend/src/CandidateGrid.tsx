import { useVirtualizer } from "@tanstack/react-virtual";
import { memo, useEffect, useLayoutEffect, useRef } from "react";
import { faceUrl } from "./api";
import CandidateMarks from "./CandidateMarks";
import { CheckIcon, DismissIcon } from "./icons";
import { bandLabel, isNamed, rowIndexOf, sortLabel, type Row, type SortKey } from "./logic";
import { candidateLabel } from "./merge";
import type { Candidate } from "./types";

export const GAP = 8;
export const BAND_HEIGHT = 40;
export const PAD = 12;
export type Density = "small" | "medium" | "large";
export const DENSITIES: Record<Density, { size: number; image: 160 | 320; label: string }> = {
  small: { size: 76, image: 160, label: "Small" },
  medium: { size: 108, image: 160, label: "Medium" },
  large: { size: 168, image: 320, label: "Large" },
};

export interface Reveal {
  index: number;
  nonce: number;
  focus: boolean;
}

export function describeCandidate(candidate: Candidate, distance = true): string {
  const parts = [candidateLabel(candidate), ...(distance ? [`distance ${candidate.best_distance.toFixed(2)}`] : []), `${candidate.face_count} ${candidate.face_count === 1 ? "face" : "faces"}`];
  if (candidate.is_hidden) parts.push("hidden in Immich");
  if (candidate.co_occurrence > 0) {
    parts.push(`warning: shares ${candidate.co_occurrence} ${candidate.co_occurrence === 1 ? "photo" : "photos"} with the anchor`);
  }
  return parts.join(", ");
}

interface CardProps {
  candidate: Candidate;
  index: number;
  size: number;
  image: 160 | 320;
  compact: boolean;
  sort: SortKey;
  footerBound: number;
  selected: boolean;
  dismissed: boolean;
  focused: boolean;
  onClick: (index: number, shift: boolean) => void;
  onMove: (index: number, event: React.PointerEvent) => void;
  onLeave: () => void;
  onFocus: (index: number) => void;
  hint?: string;
  distance?: boolean;
}

export const cardTitle = (dismissed: boolean): string =>
  dismissed
    ? "Dismissed, so it cannot be selected. X clears its dismissal. Nothing is sent to Immich until you merge."
    : "Select or unselect this candidate for the merge (Space), or select a range with Shift. X dismisses it. Nothing is sent to Immich until you merge.";

const Card = memo(function Card(props: CardProps) {
  const { candidate, index, size, image, compact, sort, footerBound, selected, dismissed, focused } = props;
  const named = isNamed(candidate);
  const sorted = sortLabel(candidate, sort, footerBound);
  const showBar = (named && !compact) || candidate.face_count > 1 || sorted !== null;
  return (
    <button
      type="button"
      role="gridcell"
      data-index={index}
      data-candidate-id={candidate.id}
      data-selected={selected}
      aria-selected={selected}
      aria-label={describeCandidate(candidate, props.distance !== false)}
      title={props.hint ?? cardTitle(dismissed)}
      tabIndex={focused ? 0 : -1}
      style={{ width: size, height: size }}
      onClick={(event) => props.onClick(index, event.shiftKey)}
      onPointerMove={(event) => props.onMove(index, event)}
      onPointerLeave={props.onLeave}
      onFocus={() => props.onFocus(index)}
      className={`group relative shrink-0 overflow-hidden rounded-md bg-raised outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-surface ${
        selected ? "ring-[3px] ring-accent" : "ring-1 ring-line"
      } ${dismissed ? "opacity-35" : ""}`}
    >
      <img
        src={faceUrl(candidate.best_face.id, image)}
        alt=""
        width={size}
        height={size}
        decoding="async"
        draggable={false}
        className="block h-full w-full object-cover"
      />
      {props.distance !== false && (
        <span className="absolute top-1 left-1 rounded bg-black/75 px-1.5 py-px text-[11px] leading-4 font-semibold text-white tabular-nums">
          {candidate.best_distance.toFixed(2)}
        </span>
      )}
      <span className="absolute top-1 right-1">
        <CandidateMarks candidate={candidate} />
      </span>
      {showBar && (
        <span className="absolute inset-x-0 bottom-0 flex items-center justify-between gap-1 bg-black/75 px-1.5 py-0.5 text-[11px] leading-4 text-white">
          <span className="truncate">{named && !compact ? candidate.name : ""}</span>
          {sorted !== null ? (
            <span className="shrink-0 font-semibold" data-testid="card-sort-value">
              {sorted}
            </span>
          ) : (
            candidate.face_count > 1 && <span className="shrink-0 font-semibold">{candidate.face_count} faces</span>
          )}
        </span>
      )}
      {selected && (
        <span className="absolute bottom-1 left-1 rounded-full bg-accent p-1 text-on-accent" style={{ bottom: showBar ? 24 : 4 }}>
          <CheckIcon />
        </span>
      )}
      {dismissed && (
        <span className="absolute inset-0 flex items-center justify-center text-white">
          <span className="rounded-full bg-black/80 p-2">
            <DismissIcon className="h-5 w-5" />
          </span>
        </span>
      )}
    </button>
  );
});

interface GridProps {
  scrollEl: HTMLDivElement | null;
  setScrollEl: (element: HTMLDivElement | null) => void;
  rows: Row[];
  visible: Candidate[];
  density: Density;
  columns: number;
  // The card edge, stretched from the density size so the columns fill the row.
  cardSize: number;
  selected: ReadonlySet<string>;
  dismissed: ReadonlySet<string>;
  sort: SortKey;
  // The slider value when the matching sort is active, else a constant, so other sorts never redraw cards on a slider step.
  footerBound: number;
  focusIndex: number;
  reveal: Reveal | null;
  bandAllSelected: (row: Extract<Row, { type: "band" }>) => boolean;
  onCardClick: (index: number, shift: boolean) => void;
  onCardMove: (index: number, event: React.PointerEvent) => void;
  onCardLeave: () => void;
  onCardFocus: (index: number) => void;
  onBandToggle: (row: Extract<Row, { type: "band" }>) => void;
  cardHint?: string;
  showDistance?: boolean;
}

export default function CandidateGrid(props: GridProps) {
  const { scrollEl, setScrollEl, rows, visible, density, columns, cardSize: size, focusIndex, reveal } = props;
  const { image } = DENSITIES[density];
  const pendingFocus = useRef<number | null>(null);
  const focusRow = rowIndexOf(rows, focusIndex);

  // The virtualizer's functions are only used inside this component, so skipping the compiler's memoization is safe.
  // eslint-disable-next-line react-hooks/incompatible-library
  const virtualizer = useVirtualizer({
    count: rows.length,
    getScrollElement: () => scrollEl,
    estimateSize: (index) => (rows[index].type === "band" ? BAND_HEIGHT : size + GAP),
    overscan: 8,
    paddingStart: PAD,
    paddingEnd: PAD,
  });

  // Row heights depend on the density, which the virtualizer caches until it is told to measure again.
  useLayoutEffect(() => {
    virtualizer.measure();
  }, [virtualizer, size, rows]);

  useEffect(() => {
    if (reveal === null) return;
    const row = rowIndexOf(rows, reveal.index);
    if (row >= 0) virtualizer.scrollToIndex(row, { align: "auto" });
    pendingFocus.current = reveal.focus ? reveal.index : null;
    // The reveal is a one-shot request keyed by its nonce.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reveal?.nonce]);

  // Runs after every render because the target card may only exist once the scroll has rendered its row.
  useEffect(() => {
    if (pendingFocus.current === null) return;
    const element = scrollEl?.querySelector<HTMLElement>(`[data-index="${pendingFocus.current}"]`);
    if (element) {
      element.focus({ preventScroll: true });
      pendingFocus.current = null;
    }
  });

  const items = virtualizer.getVirtualItems();
  const focusRendered = items.some((item) => item.index === focusRow);

  return (
    <div
      ref={setScrollEl}
      role="grid"
      aria-multiselectable="true"
      aria-label="Candidates"
      aria-rowcount={rows.length}
      aria-colcount={columns}
      tabIndex={focusRendered ? -1 : 0}
      data-testid="grid"
      onFocus={(event) => {
        if (event.target === event.currentTarget && focusIndex >= 0) {
          pendingFocus.current = focusIndex;
          virtualizer.scrollToIndex(Math.max(0, focusRow), { align: "auto" });
        }
      }}
      className="relative h-full overflow-y-auto overscroll-contain outline-none"
    >
      <div style={{ height: virtualizer.getTotalSize(), position: "relative", width: "100%" }}>
        {items.map((item) => {
          const row = rows[item.index];
          if (row === undefined) return null;
          return (
            <div
              key={item.key}
              role="row"
              aria-rowindex={item.index + 1}
              style={{
                position: "absolute",
                top: 0,
                left: 0,
                width: "100%",
                height: item.size,
                transform: `translateY(${item.start}px)`,
                paddingInline: PAD,
              }}
            >
              {row.type === "band" ? (
                <div role="gridcell" className="flex h-full items-end justify-between border-b border-line pb-1.5">
                  <h3 className="text-sm font-semibold tabular-nums">
                    {bandLabel(row.band)} <span className="font-normal text-muted">({row.count})</span>
                  </h3>
                  <button
                    type="button"
                    onClick={() => props.onBandToggle(row)}
                    title={props.bandAllSelected(row) ? "Take every candidate in this band out of the merge selection" : "Add every candidate in this band to the merge selection (A)"}
                    className="rounded px-2 py-0.5 text-xs font-medium text-accent hover:bg-raised focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
                  >
                    {props.bandAllSelected(row) ? "Clear band" : "Select band"}
                    <span className="sr-only"> {bandLabel(row.band)}</span>
                  </button>
                </div>
              ) : (
                <div className="flex" style={{ gap: GAP }}>
                  {Array.from({ length: row.last - row.first + 1 }, (_, offset) => {
                    const index = row.first + offset;
                    const candidate = visible[index];
                    return (
                      <Card
                        key={candidate.id}
                        candidate={candidate}
                        index={index}
                        size={size}
                        image={image}
                        compact={density === "small"}
                        sort={props.sort}
                        footerBound={props.footerBound}
                        selected={props.selected.has(candidate.id)}
                        dismissed={props.dismissed.has(candidate.id)}
                        focused={index === focusIndex}
                        onClick={props.onCardClick}
                        onMove={props.onCardMove}
                        onLeave={props.onCardLeave}
                        onFocus={props.onCardFocus}
                        hint={props.cardHint}
                        distance={props.showDistance}
                      />
                    );
                  })}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
