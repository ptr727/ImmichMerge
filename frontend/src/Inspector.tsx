import { useState } from "react";
import { faceUrl, flagSideways, immichLink, messageOf } from "./api";
import { CloseToOtherIcon, WarnIcon } from "./icons";
import { useJson, useSize } from "./hooks";
import FaceOverlay from "./FaceOverlay";
import { fitRect, matchingCount, verifyPhoto } from "./logic";
import { candidateLabel, plural } from "./merge";
import type { AlsoCloseTo, AssetFaces, Candidate, Person, PersonFaces } from "./types";

const dateFormat = new Intl.DateTimeFormat("en-US", { dateStyle: "medium" });

export function Label({ children }: { children: string }) {
  return <h3 className="mb-1.5 text-[11px] font-semibold tracking-wide text-muted uppercase">{children}</h3>;
}

export function FaceTile({ id, caption, size }: { id: string | null; caption: string; size: 160 | 320 }) {
  return (
    <figure className="w-40 shrink-0">
      <div className="aspect-square w-full overflow-hidden rounded-md bg-raised ring-1 ring-line">
        {id !== null && <img src={faceUrl(id, size)} alt={caption} className="h-full w-full object-cover" />}
      </div>
      <figcaption className="mt-1 truncate text-center text-xs text-muted">{caption}</figcaption>
    </figure>
  );
}

function Strip({ title, faces, error, empty }: { title: string; faces: PersonFaces | null; error: string | null; empty: string }) {
  return (
    <section aria-label={title}>
      <Label>{title}</Label>
      <div className="flex h-14 gap-1.5 overflow-hidden">
        {error !== null && <p className="self-center text-xs text-muted">Faces could not be loaded: {error}</p>}
        {faces === null && error === null && Array.from({ length: 6 }, (_, index) => <div key={index} className="skeleton aspect-square h-14 shrink-0 rounded" />)}
        {faces?.faces.map((face) => (
          <img
            key={face.id}
            src={faceUrl(face.id, 160)}
            alt=""
            title={dateFormat.format(new Date(face.photo_date))}
            className="aspect-square h-14 shrink-0 rounded object-cover ring-1 ring-line"
          />
        ))}
        {faces !== null && faces.faces.length === 0 && <p className="self-center text-xs text-muted">{empty}</p>}
      </div>
    </section>
  );
}

// "Photo is sideways" for one asset.
// The answer is kept with its asset, so it never shows on the next photo.
// Each surface holds its own, so a flag made in the lightbox is not shown in the inspector.
export type FlagState = { kind: "idle" } | { kind: "busy" } | { kind: "done"; added: boolean } | { kind: "failed"; reason: string };

export function useFlagSideways(assetId: string): { state: FlagState; flag: () => void } {
  const [held, setHeld] = useState<{ assetId: string; state: FlagState }>({ assetId, state: { kind: "idle" } });
  const state = held.assetId === assetId ? held.state : ({ kind: "idle" } as const);
  const flag = () => {
    if (state.kind === "busy") return;
    setHeld({ assetId, state: { kind: "busy" } });
    flagSideways(assetId).then(
      (answer) => setHeld((now) => (now.assetId === assetId ? { assetId, state: { kind: "done", added: answer.added } } : now)),
      (error: unknown) => setHeld((now) => (now.assetId === assetId ? { assetId, state: { kind: "failed", reason: messageOf(error) } } : now)),
    );
  };
  return { state, flag };
}

export const SIDEWAYS_TITLE = "Add this photo to the Orientation tab's queue to be turned. Nothing is changed in Immich, so dry run does not apply.";

export const flagResult = (state: FlagState): string | null =>
  state.kind === "done" ? (state.added ? "Flagged. It is on the Orientation tab." : "Already queued. Its proposed turn is cleared.") : null;

export function FlagSideways({ assetId }: { assetId: string }) {
  const { state, flag } = useFlagSideways(assetId);
  const result = flagResult(state);
  return (
    <div className="mt-2 text-xs">
      <button
        type="button"
        onClick={flag}
        title={state.kind === "busy" ? "The photo is being flagged" : SIDEWAYS_TITLE}
        aria-disabled={state.kind === "busy"}
        className="rounded bg-raised px-2 py-1 font-medium text-fg hover:bg-line focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none aria-disabled:cursor-wait aria-disabled:opacity-60"
      >
        {state.kind === "busy" ? "Flagging..." : "Photo is sideways"}
      </button>
      {result !== null && (
        <span role="status" className="ml-2 text-ok-fg">
          {result}
        </span>
      )}
      {state.kind === "failed" && (
        <p role="alert" className="mt-1.5 rounded border border-bad-fg bg-bad-bg px-2 py-1.5 text-bad-fg">
          {state.reason}
        </p>
      )}
    </div>
  );
}

interface PhotoProps {
  assetId: string;
  faceId: string;
  anchorId: string;
  tagAnchor?: boolean;
  faces: AssetFaces | null;
  failed: boolean;
  // Absent where the viewer has nothing to open on.
  onOpen?: () => void;
}

// The frame has a fixed ratio, so the photo loading never moves what is below it.
export function SourcePhoto({ assetId, faceId, anchorId, tagAnchor, faces, failed, onOpen }: PhotoProps) {
  const [frame, setFrame] = useState<HTMLDivElement | null>(null);
  const size = useSize(frame);
  const { src, faces: upright } = verifyPhoto(assetId, faces, failed);
  const reference = upright?.[0];
  const shown = reference ? fitRect(size.width, size.height, reference.image_width, reference.image_height) : null;
  return (
    <div>
      <div ref={setFrame} className="relative aspect-3/2 w-full overflow-hidden rounded-md bg-black ring-1 ring-line" data-testid="photo-frame">
        {src !== null && <img src={src} alt="Source photo" className="h-full w-full object-contain" draggable={false} />}
        {upright && reference && shown && (
          <div className="absolute inset-0" data-testid="photo-boxes">
            <FaceOverlay faces={upright} targetId={faceId} anchorId={anchorId} tagAnchor={tagAnchor} shown={shown} frame={size} />
          </div>
        )}
        {onOpen && (
          <button
            type="button"
            onClick={onOpen}
            title="Open this photo in the photo viewer, zoomed to the face (Enter)"
            className="absolute right-2 bottom-2 rounded bg-black/75 px-2 py-1 text-xs font-medium text-white hover:bg-black focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
          >
            Open photo (Enter)
          </button>
        )}
      </div>
    </div>
  );
}

// The other person's matched face sits beside the text, so the two can be compared by eye.
function AlsoClose({ other, anchorDistance }: { other: AlsoCloseTo; anchorDistance: number }) {
  const theirs = other.distance.toFixed(2);
  const ours = anchorDistance.toFixed(2);
  return (
    <div className="mt-2 flex items-start gap-2 rounded border border-warn-fg bg-warn-bg p-2 text-xs text-warn-fg" role="note">
      <CloseToOtherIcon className="mt-0.5 shrink-0" />
      <p className="min-w-0 flex-1">
        {other.distance < anchorDistance
          ? `Closer to ${other.name} (${theirs}) than to the anchor (${ours}), so it may be ${other.name}.`
          : `Also close to ${other.name} (${theirs}), nearly as close as to the anchor (${ours}).`}
        {other.is_hidden && ` ${other.name} is hidden in Immich.`}
      </p>
      <img src={faceUrl(other.face_id, 160)} alt={`Matched ${other.name} face`} className="h-16 w-16 shrink-0 rounded object-cover ring-1 ring-line" />
    </div>
  );
}

interface Props {
  candidate: Candidate | null;
  anchor: Person | null;
  anchorId: string;
  externalUrl: string | null;
  // The slider value, which sets how many of the candidate's faces count as in range.
  maxDistance: number;
  onOpenLightbox?: () => void;
  showDistance?: boolean;
}

export default function Inspector({ candidate, anchor, anchorId, externalUrl, maxDistance, onOpenLightbox, showDistance = true }: Props) {
  const assetId = candidate?.best_face.asset_id;
  // A candidate with no photo date, as a group member has none, asks for its faces without a date to be nearest to.
  const dated = candidate !== null && candidate.photo_date !== "";
  const near = dated ? `near=${encodeURIComponent(candidate.photo_date)}&` : "";
  const asset = useJson<AssetFaces>(assetId ? `/api/assets/${encodeURIComponent(assetId)}/faces` : null);
  const own = useJson<PersonFaces>(
    candidate?.kind === "person" && candidate.person_id ? `/api/people/${encodeURIComponent(candidate.person_id)}/faces?${near}limit=12` : null,
  );
  const anchors = useJson<PersonFaces>(candidate ? `/api/people/${encodeURIComponent(anchorId)}/faces?${near}limit=12` : null);

  if (candidate === null) {
    return (
      <div className="flex h-full items-center justify-center p-6 text-center text-sm text-muted" data-testid="inspector-empty">
        Focus a card, or rest the pointer on one, to compare it with the anchor.
      </div>
    );
  }

  const personLink = candidate.person_id ? immichLink(externalUrl, `/people/${candidate.person_id}`) : null;
  const photoLink = immichLink(externalUrl, `/photos/${candidate.best_face.asset_id}`);
  const anchorLink = immichLink(externalUrl, `/people/${anchorId}`);
  const name = candidateLabel(candidate);

  return (
    <div className="space-y-4 p-4" data-testid="inspector" data-candidate={candidate.id}>
      <section aria-label="Compare">
        <Label>Compare</Label>
        <div className="flex gap-3">
          <FaceTile id={candidate.best_face.id} caption={name} size={320} />
          <FaceTile id={candidate.anchor_face_id} caption={`Matched ${anchor?.name || "anchor"} face`} size={320} />
          {showDistance && (
            <p className="flex min-w-0 flex-1 flex-col justify-center">
              <span className="text-3xl font-semibold tabular-nums" data-testid="inspector-distance">
                {candidate.best_distance.toFixed(2)}
              </span>
              <span className="text-xs text-muted">cosine distance, best of {plural(matchingCount(candidate, maxDistance), "face", "faces")} in range</span>
            </p>
          )}
        </div>
        {candidate.co_occurrence > 0 && (
          <p className="mt-2 flex items-start gap-2 rounded border border-warn-fg bg-warn-bg p-2 text-xs text-warn-fg" role="note">
            <WarnIcon className="mt-0.5 shrink-0" />
            <span>
              Appears in {candidate.co_occurrence} {candidate.co_occurrence === 1 ? "photo" : "photos"} together with the anchor, which usually means a
              different person.
            </span>
          </p>
        )}
        {candidate.also_close_to !== null && <AlsoClose other={candidate.also_close_to} anchorDistance={candidate.best_distance} />}
      </section>
      <section aria-label="Source photo">
        <Label>Source photo</Label>
        <SourcePhoto assetId={candidate.best_face.asset_id} faceId={candidate.best_face.id} anchorId={anchorId} faces={asset.data} failed={asset.error !== null} onOpen={onOpenLightbox} />
        <FlagSideways assetId={candidate.best_face.asset_id} />
        <p className="mt-1.5 text-xs text-muted">
          {dated ? `${dateFormat.format(new Date(candidate.photo_date))}, ` : ""}
          {candidate.face_count} {candidate.face_count === 1 ? "face" : "faces"}
          {candidate.is_hidden ? ", hidden in Immich" : ""}
          {asset.error !== null ? `. Faces could not be loaded: ${asset.error}` : ""}
        </p>
      </section>
      {candidate.kind === "person" && <Strip title="Other faces of this candidate" faces={own.data} error={own.error} empty="No other faces." />}
      <Strip title="Anchor faces nearest in date" faces={anchors.data} error={anchors.error} empty="No faces." />
      {(personLink || photoLink || anchorLink) && (
        <nav aria-label="Open in Immich" className="flex flex-wrap gap-x-4 gap-y-1 border-t border-line pt-3 text-sm">
          {personLink && (
            <a href={personLink} target="_blank" rel="noreferrer" title="Open this candidate in Immich, in a new tab" className="text-accent underline">
              Open candidate in Immich
            </a>
          )}
          {photoLink && (
            <a href={photoLink} target="_blank" rel="noreferrer" title="Open this photo in Immich, in a new tab" className="text-accent underline">
              Open photo in Immich
            </a>
          )}
          {anchorLink && (
            <a href={anchorLink} target="_blank" rel="noreferrer" title="Open the anchor person in Immich, in a new tab" className="text-accent underline">
              Open anchor in Immich
            </a>
          )}
        </nav>
      )}
    </div>
  );
}
