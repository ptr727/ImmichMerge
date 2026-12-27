import { useEffect, useRef, type ReactNode } from "react";
import { faceUrl } from "./api";
import { chip, Segmented } from "./controls";
import { personName } from "./hooks";
import { plural } from "./merge";
import type { WorkbenchView } from "./people";
import type { Person } from "./types";

// Set while the focus is on the switch as it changes view, since each view draws a switch of its own.
let refocus = false;

export function ViewSwitch({ view, onView }: { view: WorkbenchView; onView: (view: WorkbenchView) => void }) {
  const box = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    if (refocus) box.current?.querySelector<HTMLElement>('[aria-checked="true"]')?.focus();
    refocus = false;
  }, []);
  return (
    <span ref={box} className="contents">
      <Segmented
        label="View"
        value={view}
        onChange={(next) => {
          if (next === view) return;
          refocus = box.current?.contains(document.activeElement) ?? false;
          onView(next);
        }}
        options={[
          { value: "candidates", label: "Candidates", title: "Find the people and loose faces that look like this person" },
          { value: "faces", label: "This person's faces", title: "Look through this person's own faces, the most unusual first" },
        ]}
      />
    </span>
  );
}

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
    <div className="flex flex-wrap items-center gap-2" data-testid="anchor-identity">
      {person !== null && <img src={faceUrl(person.thumbnail_face_id, 160)} alt="" width={32} height={32} className="h-8 w-8 shrink-0 rounded object-cover ring-1 ring-line" />}
      <span className="max-w-56 truncate text-sm font-medium" title={name}>
        {name}
      </span>
      {person !== null && <span className="text-xs text-muted tabular-nums">{plural(person.face_count, "face", "faces")}</span>}
      <button type="button" onClick={onChangePerson} title="Go back to the people browser to choose another person (Esc, when nothing is selected)" className={`${chip} border-line text-fg hover:bg-raised`}>
        Change person
      </button>
      {children}
    </div>
  );
}
