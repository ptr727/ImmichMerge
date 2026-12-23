import { useState, type ImgHTMLAttributes } from "react";

interface Props extends Omit<ImgHTMLAttributes<HTMLImageElement>, "src"> {
  src: string;
  fullSrc: string;
  // The width the picture is drawn at, in CSS pixels, zoom included.
  drawnWidth: number;
}

interface Full {
  src: string;
  outcome: "loaded" | "failed" | null;
}

export default function ZoomPicture({ src, fullSrc, drawnWidth, onLoad, ...image }: Props) {
  const [preview, setPreview] = useState<{ src: string; width: number } | null>(null);
  const [full, setFull] = useState<Full | null>(null);
  const current = full?.src === fullSrc ? full : null;
  const wanted = preview?.src === src && preview.width > 0 && drawnWidth * window.devicePixelRatio > preview.width;
  if (current === null && wanted) setFull({ src: fullSrc, outcome: null });
  else if (current === null && full !== null) setFull(null);

  const settle = (outcome: Full["outcome"]) => setFull((previous) => (previous?.src === fullSrc && previous.outcome === null ? { src: fullSrc, outcome } : previous));

  return (
    <>
      <img
        {...image}
        src={src}
        onLoad={(event) => {
          setPreview({ src, width: event.currentTarget.naturalWidth });
          onLoad?.(event);
        }}
      />
      {/* Always mounted, so a CSS transition moves it in step with the preview. */}
      <img
        src={current === null || current.outcome === "failed" ? undefined : fullSrc}
        alt=""
        aria-hidden="true"
        draggable={false}
        data-testid="full-picture"
        className={image.className}
        style={{ ...image.style, opacity: current?.outcome === "loaded" ? 1 : 0 }}
        onLoad={() => settle("loaded")}
        onError={() => settle("failed")}
      />
      {current?.outcome === "failed" && (
        <p role="status" className="pointer-events-none absolute inset-x-0 bottom-0 z-10 bg-black/80 px-3 py-1 text-center text-xs text-white">
          Full resolution could not be loaded, so this is the preview. The API key may lack asset.download.
        </p>
      )}
    </>
  );
}
