import { useRef, useState, type ReactNode } from "react";
import { CheckIcon } from "./icons";
import { fullAssetUrl } from "./api";
import { useFocusTrap, useJson, useSize, useZoomGestures } from "./hooks";
import FaceOverlay from "./FaceOverlay";
import { SIDEWAYS_TITLE, flagResult, useFlagSideways } from "./Inspector";
import { boxRect, faceView, fitRect, verifyPhoto } from "./logic";
import { candidateLabel } from "./merge";
import type { AssetFaces, Candidate } from "./types";
import { FIT, clampToFrame, panBy, placement, zoomAt, type Point, type View } from "./zoom";
import ZoomPicture from "./ZoomPicture";

interface Props {
  candidate: Candidate;
  position: number;
  total: number;
  zoomed: boolean;
  selected: boolean;
  dismissed: boolean;
  anchorId: string;
  onToggleZoom: () => void;
  onToggleSelect: () => void;
  onStep: (delta: number) => void;
  onClose: () => void;
  showDistance?: boolean;
}

export default function Lightbox({ candidate, position, total, zoomed, selected, dismissed, anchorId, onToggleZoom, onToggleSelect, onStep, onClose, showDistance = true }: Props) {
  const name = candidateLabel(candidate);
  return (
    <PhotoViewer
      viewId={candidate.id}
      faceId={candidate.best_face.id}
      assetId={candidate.best_face.asset_id}
      anchorId={anchorId}
      heading={
        <>
          {showDistance && <span className="font-semibold tabular-nums">{candidate.best_distance.toFixed(2)}</span>}
          <span className={showDistance ? "mx-2 text-white/60" : "mr-2 text-white/60"}>{name}</span>
        </>
      }
      position={position}
      total={total}
      noun="candidate"
      zoomed={zoomed}
      selected={selected}
      selectTitle={
        dismissed
          ? "Dismissed, so it cannot be selected. Close the viewer and press X to clear its dismissal."
          : selected
            ? "Take this candidate out of the merge selection (Space)"
            : "Add this candidate to the merge selection (Space)"
      }
      onToggleZoom={onToggleZoom}
      onToggleSelect={onToggleSelect}
      onStep={onStep}
      onClose={onClose}
    />
  );
}

interface ViewerProps {
  // Names what is shown, so a zoom or a pan never carries over to the next one.
  viewId: string;
  faceId: string;
  assetId: string;
  anchorId: string;
  tagAnchor?: boolean;
  heading: ReactNode;
  position: number;
  total: number;
  // What one step of the viewer is, as its Prev and Next buttons say it.
  noun: string;
  zoomed: boolean;
  selected: boolean;
  selectTitle: string;
  onToggleZoom: () => void;
  onToggleSelect: () => void;
  onStep: (delta: number) => void;
  onClose: () => void;
}

// The full-screen photo, zoomed to one face, with the steps through the cards around it.
export function PhotoViewer({ viewId, faceId, assetId, anchorId, tagAnchor, heading, position, total, noun, zoomed, selected, selectTitle, onToggleZoom, onToggleSelect, onStep, onClose }: ViewerProps) {
  const [stage, setStage] = useState<HTMLDivElement | null>(null);
  const dialog = useRef<HTMLDivElement>(null);
  const size = useSize(stage);
  const asset = useJson<AssetFaces>(`/api/assets/${encodeURIComponent(assetId)}/faces`);
  const { src, faces } = verifyPhoto(assetId, asset.data, asset.error !== null);
  const [loaded, setLoaded] = useState<{ src: string; width: number; height: number } | null>(null);
  const reference = faces?.[0];
  const pixels = reference ? { width: reference.image_width, height: reference.image_height } : loaded?.src === src ? loaded : null;
  const shown = pixels ? fitRect(size.width, size.height, pixels.width, pixels.height) : null;
  const target = faces?.find((face) => face.id === faceId);
  const faceRect = target && shown ? boxRect(target.box, target.image_width, target.image_height, shown) : null;
  const picture = { width: shown?.w ?? 0, height: shown?.h ?? 0 };
  const base = zoomed && shown && faceRect ? faceView(size, shown, faceRect) : FIT;

  const viewKey = `${viewId}:${assetId}:${zoomed}`;
  const [moved, setMoved] = useState<{ key: string; view: View } | null>(null);
  if (moved !== null && moved.key !== viewKey) setMoved(null);
  const held = (from: typeof moved) => (from?.key === viewKey ? clampToFrame(from.view, size, picture) : null);
  const override = held(moved);
  const view = override ?? base;
  const drawn = placement(view, size, picture);
  const transform = shown ? { scale: view.scale, x: drawn.left - shown.x, y: drawn.top - shown.y } : { scale: 1, x: 0, y: 0 };
  const move = (next: (previous: View) => View) =>
    setMoved((previous) => ({ key: viewKey, view: clampToFrame(next(held(previous) ?? base), size, picture) }));
  const gestures = useZoomGestures(
    stage,
    (pointer: Point, factor: number) => shown && move((previous) => zoomAt(previous, size, picture, pointer, factor)),
    (dx, dy) => shown && move((previous) => panBy(previous, picture, dx, dy)),
  );
  const glide = override === null ? "motion-safe:transition-transform motion-safe:duration-200" : "";

  useFocusTrap(dialog);
  const sideways = useFlagSideways(assetId);
  const result = flagResult(sideways.state);

  const button =
    "rounded bg-white/15 px-3 py-1.5 text-sm font-medium text-white hover:bg-white/25 focus-visible:ring-2 focus-visible:ring-white focus-visible:outline-none";

  return (
    <div ref={dialog} tabIndex={-1} role="dialog" aria-modal="true" aria-label="Photo viewer" className="fixed inset-0 z-40 flex flex-col bg-black text-white outline-none" data-testid="lightbox">
      <div className="flex items-center gap-3 px-4 py-2">
        <p className="min-w-0 flex-1 truncate text-sm">
          {heading}
          <span className="text-white/60 tabular-nums">
            {position} of {total}
          </span>
        </p>
        <button
          type="button"
          onClick={sideways.flag}
          aria-disabled={sideways.state.kind === "busy"}
          title={sideways.state.kind === "busy" ? "The photo is being flagged" : SIDEWAYS_TITLE}
          className={`${button} aria-disabled:cursor-wait aria-disabled:opacity-60`}
        >
          {sideways.state.kind === "busy" ? "Flagging..." : "Photo is sideways"}
        </button>
        <button
          type="button"
          onClick={onToggleSelect}
          aria-pressed={selected}
          title={selectTitle}
          className={`${button} flex items-center gap-1.5`}
        >
          {selected && <CheckIcon />}
          {selected ? "Selected" : "Select"} (Space)
        </button>
        <button
          type="button"
          onClick={onToggleZoom}
          aria-pressed={zoomed}
          title={zoomed ? "Fit the whole photo in the view (Z)" : `Zoom in on the face of this ${noun} (Z)`}
          className={button}
        >
          {zoomed ? "Show whole photo" : "Zoom to face"} (Z)
        </button>
        <button type="button" onClick={onClose} title="Close the photo viewer and go back to the grid (Esc)" className={button}>
          Close (Esc)
        </button>
      </div>
      <div
        ref={setStage}
        {...gestures}
        className={`relative min-h-0 flex-1 touch-none overflow-hidden select-none ${view.scale > 1 ? "cursor-grab" : ""}`}
        data-testid="lightbox-stage"
        data-scale={view.scale.toFixed(2)}
      >
        {src !== null && (
          <ZoomPicture
            src={src}
            fullSrc={fullAssetUrl(assetId, asset.data ?? undefined)}
            drawnWidth={picture.width * view.scale}
            alt="Source photo"
            draggable={false}
            data-testid="lightbox-photo"
            data-zoomed={zoomed}
            onLoad={(event) => setLoaded({ src, width: event.currentTarget.naturalWidth, height: event.currentTarget.naturalHeight })}
            className={`absolute max-w-none ${glide}`}
            style={{
              left: shown?.x ?? 0,
              top: shown?.y ?? 0,
              width: shown?.w ?? "100%",
              height: shown?.h ?? "100%",
              objectFit: "contain",
              transformOrigin: "0 0",
              transform: `translate(${transform.x}px, ${transform.y}px) scale(${transform.scale})`,
            }}
          />
        )}
        {shown && faces && (
          <div
            className={`absolute ${glide}`}
            style={{
              left: shown.x,
              top: shown.y,
              width: shown.w,
              height: shown.h,
              transformOrigin: "0 0",
              transform: `translate(${transform.x}px, ${transform.y}px) scale(${transform.scale})`,
              ["--s" as string]: transform.scale,
            }}
          >
            <FaceOverlay faces={faces} targetId={faceId} anchorId={anchorId} tagAnchor={tagAnchor} shown={{ x: 0, y: 0, w: shown.w, h: shown.h }} frame={{ width: shown.w, height: shown.h }} scaled />
          </div>
        )}
        {result !== null && (
          <p role="status" className="absolute top-2 left-1/2 -translate-x-1/2 rounded bg-black/80 px-3 py-1 text-sm text-emerald-300">
            {result}
          </p>
        )}
        {sideways.state.kind === "failed" && (
          <p role="alert" className="absolute top-2 left-1/2 max-w-[90%] -translate-x-1/2 rounded bg-black/80 px-3 py-1 text-sm text-red-300">
            {sideways.state.reason}
          </p>
        )}
        <button
          type="button"
          aria-label={`Previous ${noun} (Left arrow)`}
          onClick={() => onStep(-1)}
          disabled={position <= 1}
          title={position <= 1 ? `This is the first ${noun}` : `Show the previous ${noun} (Left arrow)`}
          className={`${button} absolute top-1/2 left-3 -translate-y-1/2 disabled:opacity-30`}
        >
          Prev
        </button>
        <button
          type="button"
          aria-label={`Next ${noun} (Right arrow)`}
          onClick={() => onStep(1)}
          disabled={position >= total}
          title={position >= total ? `This is the last ${noun}` : `Show the next ${noun} (Right arrow)`}
          className={`${button} absolute top-1/2 right-3 -translate-y-1/2 disabled:opacity-30`}
        >
          Next
        </button>
      </div>
    </div>
  );
}
