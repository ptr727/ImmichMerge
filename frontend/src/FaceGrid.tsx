import { memo } from "react";
import { faceUrl } from "./api";
import { DENSITIES, type Density } from "./CandidateGrid";
import { CheckIcon, WarnIcon } from "./icons";
import { rowIndexOf, type Row } from "./logic";
import { closerToOther, describeFace, otherDistance } from "./moves";
import type { OutlierFace } from "./types";
import VirtualGrid, { GAP, type Reveal } from "./VirtualGrid";

const CARD_TITLE = "Select or unselect this face (Space), or select a range with Shift. Nothing is sent to Immich until you move faces.";

interface CardProps {
  face: OutlierFace;
  index: number;
  size: number;
  image: 160 | 320;
  compact: boolean;
  selected: boolean;
  focused: boolean;
  onClick: (index: number, shift: boolean) => void;
  onMove: (index: number, event: React.PointerEvent) => void;
  onLeave: () => void;
  onFocus: (index: number) => void;
}

const FaceCard = memo(function FaceCard({ face, index, size, image, compact, selected, focused, onClick, onMove, onLeave, onFocus }: CardProps) {
  const described = describeFace(face);
  const closer = closerToOther(face);
  const line = compact ? null : face.other;
  return (
    <button
      type="button"
      role="gridcell"
      data-index={index}
      data-face={face.id}
      data-selected={selected}
      data-confirmed={face.confirmed}
      data-closer={closer}
      aria-selected={selected}
      aria-label={described}
      title={compact ? `${described}. ${CARD_TITLE}` : CARD_TITLE}
      tabIndex={focused ? 0 : -1}
      style={{ width: size, height: size }}
      onClick={(event) => onClick(index, event.shiftKey)}
      onPointerMove={(event) => onMove(index, event)}
      onPointerLeave={onLeave}
      onFocus={() => onFocus(index)}
      className={`relative shrink-0 overflow-hidden rounded-md bg-raised outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-surface ${
        selected ? "ring-[3px] ring-accent" : "ring-1 ring-line"
      }`}
    >
      <img
        src={faceUrl(face.id, image)}
        alt=""
        width={size}
        height={size}
        decoding="async"
        draggable={false}
        className={`block h-full w-full object-cover ${face.confirmed ? "opacity-35" : ""}`}
      />
      {face.own_distance !== null && (
        <span className="absolute top-1 left-1 rounded bg-black/75 px-1.5 py-px text-[11px] leading-4 font-semibold text-white tabular-nums">{face.own_distance.toFixed(2)}</span>
      )}
      <span className="absolute top-1 right-1 flex flex-col items-end gap-1">
        {selected && (
          <span className="rounded-full bg-accent p-1 text-on-accent">
            <CheckIcon />
          </span>
        )}
        {face.confirmed && <span className="rounded bg-black/75 px-1 text-[10px] leading-4 font-semibold text-white">{compact ? "OK" : "Confirmed"}</span>}
      </span>
      {(closer || line !== null) && (
        <span className="absolute inset-x-0 bottom-0 flex flex-col items-start bg-black/75 px-1.5 py-0.5 text-[11px] leading-4 text-white">
          {closer && (
            <span className="flex items-center gap-1 font-semibold text-amber-300" data-testid="card-closer">
              <WarnIcon className="h-3 w-3" />
              Closer
            </span>
          )}
          {line !== null && (
            <span className="flex w-full justify-between gap-1" data-testid="card-other">
              <span className="min-w-0 truncate">{line.name}</span>
              <span className="shrink-0 tabular-nums">{otherDistance(line).toFixed(2)}</span>
            </span>
          )}
        </span>
      )}
    </button>
  );
});

interface Props {
  scrollEl: HTMLDivElement | null;
  setScrollEl: (element: HTMLDivElement | null) => void;
  rows: Row[];
  faces: readonly OutlierFace[];
  density: Density;
  columns: number;
  cardSize: number;
  selected: ReadonlySet<string>;
  focusIndex: number;
  reveal: Reveal | null;
  onCardClick: (index: number, shift: boolean) => void;
  onCardMove: (index: number, event: React.PointerEvent) => void;
  onCardLeave: () => void;
  onCardFocus: (index: number) => void;
}

export default function FaceGrid(props: Props) {
  const { rows, faces, density, cardSize: size } = props;
  const renderRow = (row: Row) => (
    <div className="flex" style={{ gap: GAP }}>
      {faces.slice(row.first, row.last + 1).map((face, offset) => {
        const index = row.first + offset;
        return (
          <FaceCard
            key={face.id}
            face={face}
            index={index}
            size={size}
            image={DENSITIES[density].image}
            compact={density === "small"}
            selected={props.selected.has(face.id)}
            focused={index === props.focusIndex}
            onClick={props.onCardClick}
            onMove={props.onCardMove}
            onLeave={props.onCardLeave}
            onFocus={props.onCardFocus}
          />
        );
      })}
    </div>
  );
  return (
    <VirtualGrid
      scrollEl={props.scrollEl}
      setScrollEl={props.setScrollEl}
      label="Faces"
      rows={rows}
      rowHeight={() => size + GAP}
      cardSize={size}
      columns={props.columns}
      rowOf={(index) => rowIndexOf(rows, index)}
      focusIndex={props.focusIndex}
      reveal={props.reveal}
      renderRow={renderRow}
    />
  );
}
