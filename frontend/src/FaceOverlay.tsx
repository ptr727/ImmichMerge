import { boxRect, labelWidth, LABEL_HEIGHT, placeLabels, type LabelBox, type Rect } from "./logic";
import type { AssetFace } from "./types";

interface Props {
  faces: readonly AssetFace[];
  targetId: string;
  anchorId: string;
  // The rendered photo rectangle, and the frame labels must stay inside, both in the overlay's own coordinates.
  shown: Rect;
  frame: { width: number; height: number };
  // Set when an ancestor scales the overlay by the `--s` custom property, so borders and labels stay a fixed on-screen size.
  scaled?: boolean;
  // Whether the faces of `anchorId` say "Anchor", which only the candidate views do.
  tagAnchor?: boolean;
}

function labelFor(face: AssetFace, anchorId: string): string {
  return [face.person_id === anchorId ? "Anchor" : null,face.name || (face.person_id === null ? "Loose" : "Unnamed")]
    .filter((part) => part !== null)
    .join(": ");
}

// Draws a box per face with its name label, placed so labels never overlap and hidden when no spot is free.
export default function FaceOverlay({ faces, targetId, anchorId, shown, frame, scaled = false, tagAnchor = true }: Props) {
  const entries = faces.map((face) => {
    // A loose face has no person, so a null tag id must not match it.
    const label = labelFor(face, tagAnchor ? anchorId : "");
    return { face, label, rect: boxRect(face.box, face.image_width, face.image_height, shown) };
  });
  const boxes: LabelBox[] = entries.map((entry) => ({ id: entry.face.id, rect: entry.rect, width: labelWidth(entry.label) }));
  const rank = (face: AssetFace) => (face.id === targetId ? 0 : face.person_id === anchorId ? 1 : 2);
  const order = [...entries]
    .sort((a, b) => rank(a.face) - rank(b.face) || a.rect.x - b.rect.x)
    .map((entry) => entry.face.id);
  const spots = placeLabels(boxes, order, frame);

  return (
    <>
      {entries.map(({ face, label, rect }) => {
        const target = face.id === targetId;
        const spot = spots.get(face.id) ?? "hidden";
        const hidden = spot === "hidden";
        const weight = target ? 3 : 2;
        return (
          <div
            key={face.id}
            data-testid="face-box"
            data-face-id={face.id}
            data-target={target}
            data-label-hidden={hidden}
            title={hidden ? label : undefined}
            aria-label={hidden ? label : undefined}
            className={`absolute border-solid ${target ? "border-yellow-300" : "border-white/90"} ${target || scaled ? "" : "border-dashed"}`}
            style={{
              left: rect.x,
              top: rect.y,
              width: rect.w,
              height: rect.h,
              borderWidth: scaled ? `calc(${weight}px / var(--s))` : weight,
            }}
          />
        );
      })}
      {entries.map(({ face, label }) => {
        const spot = spots.get(face.id);
        if (spot === undefined || spot === "hidden") return null;
        return (
          <span
            key={face.id}
            data-testid="face-label"
            className="absolute origin-top-left truncate rounded-sm bg-black/80 px-1 text-[10px] leading-4 font-semibold whitespace-nowrap text-white"
            style={{
              left: spot.x,
              top: spot.y,
              width: labelWidth(label),
              height: LABEL_HEIGHT,
              transform: scaled ? "scale(calc(1 / var(--s)))" : undefined,
            }}
          >
            {label}
          </span>
        );
      })}
    </>
  );
}
