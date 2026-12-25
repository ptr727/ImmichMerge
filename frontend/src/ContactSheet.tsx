import { useVirtualizer } from "@tanstack/react-virtual";
import { useState, type ReactNode } from "react";
import { faceUrl } from "./api";
import CandidateMarks from "./CandidateMarks";
import { useSize } from "./hooks";
import { candidateLabel } from "./merge";
import type { Candidate } from "./types";

// The side of a tile, in pixels.
export const TILE = 84;
const GAP = 6;

interface SheetProps<T> {
  items: readonly T[];
  keyOf: (item: T) => string;
  // The tile's content, drawn in a square of `TILE` pixels.
  tile: (item: T) => ReactNode;
  // Takes only the height its rows need, up to the usual one.
  fit?: boolean;
}

// One tile per item, virtualized so thousands of them stay smooth.
export function TileSheet<T>({ items, keyOf, tile, fit }: SheetProps<T>) {
  const [scroller, setScroller] = useState<HTMLDivElement | null>(null);
  const { width } = useSize(scroller);
  const columns = Math.max(1, Math.floor((width - GAP) / (TILE + GAP)));
  const rowCount = Math.ceil(items.length / columns);
  // eslint-disable-next-line react-hooks/incompatible-library
  const virtualizer = useVirtualizer({ count: rowCount, getScrollElement: () => scroller, estimateSize: () => TILE + GAP, overscan: 3 });
  return (
    <div ref={setScroller} data-testid="contact-sheet" data-count={items.length} className={`${fit ? "max-h-52 shrink-0" : "h-52"} overflow-y-auto rounded border border-line bg-surface`}>
      <div className="relative" style={{ height: virtualizer.getTotalSize() }}>
        {virtualizer.getVirtualItems().map((row) => (
          <div key={row.key} className="absolute left-0 flex" style={{ top: row.start, height: TILE, gap: GAP, paddingLeft: GAP }}>
            {items.slice(row.index * columns, (row.index + 1) * columns).map((item) => (
              <div
                key={keyOf(item)}
                data-testid="sheet-tile"
                className="relative shrink-0 overflow-hidden rounded bg-raised ring-1 ring-line"
                style={{ width: TILE, height: TILE }}
              >
                {tile(item)}
              </div>
            ))}
          </div>
        ))}
      </div>
    </div>
  );
}

// A short label in a tile's bottom-left corner.
export function TileBadge({ children }: { children: ReactNode }) {
  return <span className="absolute bottom-0 left-0 rounded-tr bg-black/75 px-1 text-[11px] leading-4 font-semibold text-white tabular-nums">{children}</span>;
}

function CandidateTile({ candidate }: { candidate: Candidate }) {
  return (
    <>
      <img
        src={faceUrl(candidate.best_face.id, 160)}
        alt={candidateLabel(candidate)}
        width={TILE}
        height={TILE}
        decoding="async"
        draggable={false}
        className="block h-full w-full object-cover"
      />
      <span className="absolute top-0.5 right-0.5">
        <CandidateMarks candidate={candidate} />
      </span>
      {candidate.kind === "person" && (
        <TileBadge>
          {candidate.face_count} {candidate.face_count === 1 ? "face" : "faces"}
        </TileBadge>
      )}
    </>
  );
}

const candidateKey = (candidate: Candidate): string => candidate.id;
const candidateTile = (candidate: Candidate): ReactNode => <CandidateTile candidate={candidate} />;

// One tile per selected candidate of a merge.
export default function ContactSheet({ candidates }: { candidates: readonly Candidate[] }) {
  return <TileSheet items={candidates} keyOf={candidateKey} tile={candidateTile} />;
}
