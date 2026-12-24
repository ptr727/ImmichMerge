import type { ReactNode } from "react";
import { faceUrl } from "./api";
import { chip } from "./controls";
import { personName } from "./hooks";
import { formatCount } from "./merge";
import type { Person } from "./types";

interface Props {
  // The open person, null until it is read.
  person: Person | null;
  onChangePerson: () => void;
  children?: ReactNode;
}

// Who the workbench is open on, in the header of each of its views.
export default function PersonIdentity({ person, onChangePerson, children }: Props) {
  const name = person ? personName(person) : "...";
  return (
    <div className="flex items-center gap-2" data-testid="anchor-identity">
      {person !== null && <img src={faceUrl(person.thumbnail_face_id, 160)} alt="" width={32} height={32} className="h-8 w-8 shrink-0 rounded object-cover ring-1 ring-line" />}
      <span className="max-w-56 truncate text-sm font-medium" title={name}>
        {name}
      </span>
      {person !== null && <span className="text-xs text-muted tabular-nums">{formatCount(person.face_count)} faces</span>}
      <button type="button" onClick={onChangePerson} title="Go back to the people browser to choose another person (Esc, when nothing is selected)" className={`${chip} border-line text-fg hover:bg-raised`}>
        Change person
      </button>
      {children}
    </div>
  );
}
