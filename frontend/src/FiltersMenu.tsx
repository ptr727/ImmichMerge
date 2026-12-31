// The Orientation tab's filters that are not in constant use: the source and the faces.
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { getJson, suspectsUrl } from "./api";
import { useFocusTrap } from "./hooks";
import { ChevronIcon } from "./icons";
import { buttonClass } from "./Modal";
import { FACE_FILTERS, SOURCES, sourceLabel, sourceTitle } from "./SuspectCard";
import type { FaceFilter, SuspectQuery, SuspectsPage } from "./types";

const facesSet: Record<Exclude<FaceFilter, "any">, string> = { "at-most-one": "At most one face", none: "No face" };

// The filters that are on, each with what takes it off.
function filtersOn(query: SuspectQuery): { name: string; off: Partial<SuspectQuery> }[] {
  return [
    query.source === null ? null : { name: sourceLabel(query.source), off: { source: null } },
    query.faces === "any" ? null : { name: facesSet[query.faces], off: { faces: "any" as const } },
  ].filter((filter) => filter !== null);
}


export function FilterChips({ query, onClear }: { query: SuspectQuery; onClear: (patch: Partial<SuspectQuery>) => void }) {
  const on = filtersOn(query);
  if (on.length === 0) return null;
  return (
    <ul aria-label="Filters on" className="flex max-w-full min-w-0 gap-1 overflow-x-auto" data-testid="filter-chips">
      {on.map(({ name, off }) => (
        <li key={name} className="shrink-0">
          <button
            type="button"
            className="flex items-center gap-1 rounded bg-raised px-1.5 text-xs leading-3.5 font-medium whitespace-nowrap ring-1 ring-accent ring-inset hover:bg-line focus-visible:ring-2 focus-visible:outline-none sm:leading-4.5"
            aria-label={`Clear the filter: ${name}`}
            title={`Filtered by ${name}. Press to clear this filter.`}
            onClick={() => onClear(off)}
          >
            {name}
            <span aria-hidden="true">x</span>
          </button>
        </li>
      ))}
    </ul>
  );
}

interface Props {
  query: SuspectQuery;
  setQuery: (patch: Partial<SuspectQuery>) => void;
  counts: SuspectsPage["counts"] | null;
  // Null where no card can be selected.
  select: { disabled: boolean; title: string; run: () => void } | null;
}

export default function FiltersMenu(props: Props) {
  const [open, setOpen] = useState(false);
  const { query } = props;
  return (
    <div className="relative">
      <button
        type="button"
        className={`${buttonClass} inline-flex items-center gap-1.5 ${filtersOn(query).length > 0 ? "ring-2 ring-accent" : ""}`}
        aria-haspopup="dialog"
        aria-expanded={open}
        title="Show only some suspects: by source or by faces"
        onClick={() => setOpen(true)}
      >
        Filters
        <ChevronIcon />
      </button>
      {open && <Menu {...props} onClose={() => setOpen(false)} />}
    </div>
  );
}

// The face counts, which the listing does not answer, read while the menu is open.
function useFaceCounts(): Partial<Record<FaceFilter, number>> {
  const [counts, setCounts] = useState<Partial<Record<FaceFilter, number>>>({});
  useEffect(() => {
    const controller = new AbortController();
    for (const faces of ["at-most-one", "none"] as const) {
      getJson<SuspectsPage>(suspectsUrl({ source: null, status: null, faces }, 0, 1), controller.signal).then(
        (page) => setCounts((previous) => ({ ...previous, [faces]: page.total })),
        // A count that cannot be read disables nothing.
        () => undefined,
      );
    }
    return () => controller.abort();
  }, []);
  return counts;
}

function Menu({ query, setQuery, counts, select, onClose }: Props & { onClose: () => void }) {
  const dialog = useRef<HTMLDivElement>(null);
  useFocusTrap(dialog);
  useEffect(() => dialog.current?.querySelector<HTMLElement>("input:checked")?.focus(), []);
  // The menu hangs from its button's right side, or from its left where that would run it off the window.
  // It then keeps that place, since a filter set here changes the button's width and can move the button.
  useLayoutEffect(() => {
    const box = dialog.current;
    if (box === null) return;
    const place = () => {
      box.removeAttribute("style");
      // A narrow window's menu already stands on the window.
      if (getComputedStyle(box).position === "fixed") return;
      if (box.getBoundingClientRect().left < 0) Object.assign(box.style, { left: "0", right: "auto" });
      const { left, top } = box.getBoundingClientRect();
      Object.assign(box.style, { position: "fixed", left: `${left}px`, top: `${top}px`, right: "auto", margin: "0" });
    };
    place();
    window.addEventListener("resize", place);
    return () => window.removeEventListener("resize", place);
  }, []);
  useLayoutEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      // The page's own Esc clears the selection, which this press must not.
      event.stopPropagation();
      onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);
  const faceCounts = useFaceCounts();
  const total = counts === null ? undefined : SOURCES.reduce((sum, source) => sum + counts.source[source], 0);
  const set = filtersOn(query).length;

  const radio = (name: string, checked: boolean, label: string, count: number | undefined, title: string, choose: () => void) => (
    <label key={label} className={`flex items-center gap-2 rounded px-1 py-0.5 ${count === 0 && !checked ? "text-muted opacity-60" : "hover:bg-raised"}`} title={title}>
      <input type="radio" name={name} title={title} checked={checked} disabled={count === 0 && !checked} onChange={choose} className="accent-[var(--c-accent)] focus-visible:ring-2 focus-visible:ring-accent" />
      <span>{label}</span>
    </label>
  );

  return (
    <>
      <div className="fixed inset-0 z-30" data-testid="filters-backdrop" onClick={onClose} />
      <div
        ref={dialog}
        role="dialog"
        aria-modal="true"
        aria-label="Filters"
        tabIndex={-1}
        className="fixed inset-x-2 top-24 z-40 max-h-[75vh] space-y-3 overflow-y-auto rounded-lg border border-line bg-panel p-3 text-sm shadow-2xl outline-none sm:absolute sm:inset-x-auto sm:top-full sm:right-0 sm:mt-1 sm:w-80"
      >
        <div className="flex items-center justify-between">
          <h2 className="font-semibold">Filters</h2>
          <button type="button" className={buttonClass} title="Close the filters (Esc)" onClick={onClose}>
            Close
          </button>
        </div>
        <fieldset role="radiogroup" aria-label="Source">
          <legend className="font-medium text-muted">Source</legend>
          {radio("source", query.source === null, total === undefined ? "All" : `All ${total}`, undefined, "Show the suspects of every source. This filters the view only.", () => setQuery({ source: null }))}
          {SOURCES.filter((source) => (source !== "import" && source !== "clip") || (counts?.source[source] ?? 0) > 0 || query.source === source).map((source) =>
            radio(
              "source",
              query.source === source,
              counts === null ? sourceLabel(source) : `${sourceLabel(source)} ${counts.source[source]}`,
              counts?.source[source],
              sourceTitle(source),
              () => setQuery({ source }),
            ),
          )}
        </fieldset>
        <fieldset role="radiogroup" aria-label="Faces">
          <legend className="font-medium text-muted">Faces</legend>
          {FACE_FILTERS.map((option) => radio("faces", query.faces === option.value, option.label, option.value === "any" ? undefined : faceCounts[option.value], option.title, () => setQuery({ faces: option.value })))}
        </fieldset>
        <div className="flex flex-wrap justify-between gap-2">
          <button
            type="button"
            className={`${buttonClass} aria-disabled:cursor-not-allowed aria-disabled:opacity-60`}
            aria-disabled={set === 0}
            title={set === 0 ? "No filter is set" : "Show every source and face count again"}
            onClick={() => {
              if (set > 0) setQuery({ source: null, faces: "any" });
            }}
          >
            Clear filters
          </button>
          {select !== null && (
            <button
              type="button"
              className={buttonClass}
              disabled={select.disabled}
              title={select.title}
              onClick={() => {
                select.run();
                onClose();
              }}
            >
              Select visible
            </button>
          )}
        </div>
      </div>
    </>
  );
}
