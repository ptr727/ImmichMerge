import { immichLink } from "./api";
import { useJson } from "./hooks";
import { WarnIcon } from "./icons";
import { FaceTile, FlagSideways, Label, SourcePhoto } from "./Inspector";
import { closerToOther, otherSentence, ownSentence } from "./moves";
import type { AssetFaces, OutlierFace } from "./types";

const dateFormat = new Intl.DateTimeFormat("en-US", { dateStyle: "medium" });

interface Props {
  face: OutlierFace | null;
  personId: string;
  // The person's name, or words for an unnamed person.
  personName: string;
  // How many of the person's faces each own distance is a mean of.
  k: number;
  externalUrl: string | null;
  onOpenLightbox?: () => void;
}

export default function FaceInspector({ face, personId, personName, k, externalUrl, onOpenLightbox }: Props) {
  const asset = useJson<AssetFaces>(face === null ? null : `/api/assets/${encodeURIComponent(face.asset_id)}/faces`);
  if (face === null) {
    return (
      <div className="flex h-full items-center justify-center p-6 text-center text-sm text-muted" data-testid="inspector-empty">
        Focus a card, or rest the pointer on one, to compare the face.
      </div>
    );
  }
  const { other } = face;
  const links = [
    { href: immichLink(externalUrl, `/photos/${face.asset_id}`), label: "Open photo in Immich", title: "Open this photo in Immich, in a new tab" },
    { href: immichLink(externalUrl, `/people/${personId}`), label: "Open this person in Immich", title: "Open the person these faces are on in Immich, in a new tab" },
    { href: other && immichLink(externalUrl, `/people/${other.person_id}`), label: "Open the other person in Immich", title: "Open the nearest other person in Immich, in a new tab" },
  ];
  return (
    <div className="space-y-4 p-4" data-testid="inspector" data-face={face.id}>
      <section aria-label="Compare">
        <Label>Compare</Label>
        <div className="grid grid-cols-[repeat(3,minmax(0,10rem))] gap-3 [&>figure]:w-full [&_figcaption]:whitespace-normal">
          <FaceTile id={face.id} caption="This face" size={320} />
          {face.closest_own_face_id !== null && <FaceTile id={face.closest_own_face_id} caption={`Closest face of ${personName}`} size={320} />}
          {other !== null && <FaceTile id={other.face_id} caption={`${other.name}'s closest face`} size={320} />}
        </div>
        <ul className="mt-2 space-y-1 text-sm" data-testid="inspector-distances">
          <li>{ownSentence(face, personName, k)}</li>
          <li>{other === null ? "No other named person has a face to compare with." : otherSentence(other)}</li>
          {closerToOther(face) && (
            <li className="flex items-center gap-1 font-semibold">
              <WarnIcon className="h-3.5 w-3.5 shrink-0" />
              Closer to {other?.name} than to {personName}.
            </li>
          )}
        </ul>
      </section>
      <section aria-label="Source photo">
        <Label>Source photo</Label>
        <SourcePhoto assetId={face.asset_id} faceId={face.id} anchorId={personId} tagAnchor={false} faces={asset.data} failed={asset.error !== null} onOpen={onOpenLightbox} />
        <FlagSideways assetId={face.asset_id} />
        <p className="mt-1.5 text-xs text-muted">
          {dateFormat.format(new Date(face.photo_date))}
          {face.confirmed ? ", confirmed as this person" : ""}
          {asset.error !== null ? `. Faces could not be loaded: ${asset.error}` : ""}
        </p>
      </section>
      {links.some((link) => link.href) && (
        <nav aria-label="Open in Immich" className="flex flex-wrap gap-x-4 gap-y-1 border-t border-line pt-3 text-sm">
          {links.map(
            (link) =>
              link.href && (
                <a key={link.label} href={link.href} target="_blank" rel="noreferrer" title={link.title} className="text-accent underline">
                  {link.label}
                </a>
              ),
          )}
        </nav>
      )}
    </div>
  );
}
