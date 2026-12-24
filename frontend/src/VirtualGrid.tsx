import { useVirtualizer } from "@tanstack/react-virtual";
import { useEffect, useLayoutEffect, useRef, type ReactNode } from "react";

export const GAP = 8;
export const PAD = 12;

export interface Reveal {
  index: number;
  nonce: number;
  focus: boolean;
}

interface Props<T> {
  scrollEl: HTMLDivElement | null;
  setScrollEl: (element: HTMLDivElement | null) => void;
  label: string;
  rows: readonly T[];
  // Stable for one `cardSize`, so it is not a reason to measure the rows again.
  rowHeight: (row: T) => number;
  cardSize: number;
  columns: number;
  // The row holding the card with this index, and the focused card's index, -1 with none.
  rowOf: (index: number) => number;
  focusIndex: number;
  reveal: Reveal | null;
  // Cards carry `data-index`, which is how a revealed one is found and focused.
  renderRow: (row: T) => ReactNode;
}

// The scrolling, virtualized, keyboard-reachable grid that every face and person card grid draws on.
export default function VirtualGrid<T>({ scrollEl, setScrollEl, label, rows, rowHeight, cardSize, columns, rowOf, focusIndex, reveal, renderRow }: Props<T>) {
  const pendingFocus = useRef<number | null>(null);
  const focusRow = rowOf(focusIndex);

  // The virtualizer's functions are only used inside this component, so skipping the compiler's memoization is safe.
  // eslint-disable-next-line react-hooks/incompatible-library
  const virtualizer = useVirtualizer({
    count: rows.length,
    getScrollElement: () => scrollEl,
    estimateSize: (index) => rowHeight(rows[index]),
    overscan: 8,
    paddingStart: PAD,
    paddingEnd: PAD,
  });

  // Row heights depend on the density, which the virtualizer caches until it is told to measure again.
  useLayoutEffect(() => {
    virtualizer.measure();
  }, [virtualizer, cardSize, rows]);

  useEffect(() => {
    if (reveal === null) return;
    const row = rowOf(reveal.index);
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
      aria-label={label}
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
              {renderRow(row)}
            </div>
          );
        })}
      </div>
    </div>
  );
}
