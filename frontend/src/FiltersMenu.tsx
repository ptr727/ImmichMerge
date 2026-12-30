// The Orientation tab's filters that are not in constant use: the source, the faces, and the cards both detectors judged.
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { getJson, suspectsUrl } from "./api";
import { useFocusTrap } from "./hooks";
import { CheckIcon, ChevronIcon } from "./icons";
import { buttonClass } from "./Modal";
import { FACE_FILTERS, SOURCES, sourceLabel, sourceTitle } from "./SuspectCard";
import type { FaceFilter, SuspectQuery, SuspectsPage } from "./types";

const COMPARED = "Both detectors judged it";
const facesSet: Record<Exclude<FaceFilter, "any">, string> = { "at-most-one": "At most one face", none: "No face" };

// The filters that are on, each with what takes it off.
function filtersOn(query: SuspectQuery): { name: string; off: Partial<SuspectQuery> }[] {
  return [
    query.source === null ? null : { name: sourceLabel(query.source), off: { source: null } },
    query.faces === "any" ? null : { name: facesSet[query.faces], off: { faces: "any" as const } },
    query.compared ? { name: COMPARED, off: { compared: false } } : null,
  ].filter((filter) => filter !== null);
}

export const filtersSet = (query: SuspectQuery): string[] => filtersOn(query).map((filter) => filter.name);

export function filtersLabel(query: SuspectQuery): string {
  const set = filtersSet(query);
  return set.length === 0 ? "Filters" : `Filters: ${set.length === 1 ? set[0] : `${set.length} set`}`;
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
        className={`${buttonClass} inline-flex items-center gap-1.5 ${filtersSet(query).length > 0 ? "ring-2 ring-accent" : ""}`}
        aria-haspopup="dialog"
        aria-expanded={open}
        title="Show only some suspects: by source, by faces, or those both detectors judged"
        onClick={() => setOpen(true)}
      >
        {filtersLabel(query)}
        <ChevronIcon />
      </button>
      {open && <Menu {...props} onClose={() => setOpen(false)} />}
    </div>
  );
}

// The counts the listing does not answer, read while the menu is open.
interface More {
  faces: Partial<Record<FaceFilter, number>>;
  compared: number | null;
}

function useMoreCounts({ source, faces, status }: SuspectQuery): More {
  const [more, setMore] = useState<More>({ faces: {}, compared: null });
  // Under another status the listing counts no compared card, since only a pending one is compared.
  const other = status !== null && status !== "pending";
  useEffect(() => {
    const controller = new AbortController();
    const read = (patch: Partial<SuspectQuery>) =>
      getJson<SuspectsPage>(suspectsUrl({ source: null, status: null, faces: "any", compared: false, ...patch }, 0, 1), controller.signal);
    // A count that cannot be read disables nothing.
    const ignore = () => undefined;
    for (const value of ["at-most-one", "none"] as const) {
      read({ faces: value }).then((page) => setMore((previous) => ({ ...previous, faces: { ...previous.faces, [value]: page.total } })), ignore);
    }
    if (other) read({ source, faces }).then((page) => setMore((previous) => ({ ...previous, compared: page.counts.compared ?? null })), ignore);
    return () => controller.abort();
  }, [source, faces, other]);
  return other ? more : { ...more, compared: null };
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
  const more = useMoreCounts(query);
  const total = counts === null ? undefined : SOURCES.reduce((sum, source) => sum + counts.source[source], 0);
  const other = query.status !== null && query.status !== "pending";
  const compared = other ? (more.compared ?? undefined) : counts?.compared;
  const comparedOff = !query.compared && compared === 0;
  const set = filtersSet(query).length;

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
          {SOURCES.filter((source) => source !== "import" || (counts?.source.import ?? 0) > 0 || query.source === "import").map((source) =>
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
          {FACE_FILTERS.map((option) => radio("faces", query.faces === option.value, option.label, option.value === "any" ? undefined : more.faces[option.value], option.title, () => setQuery({ faces: option.value })))}
        </fieldset>
        <button
          type="button"
          role="switch"
          aria-checked={query.compared === true}
          disabled={comparedOff}
          className={`${buttonClass} flex w-full items-center justify-between gap-2 text-left`}
          title={
            comparedOff
              ? "No pending card has been judged by both the CLIP scan and the rotation model"
              : "Show only the pending cards both the CLIP scan and the rotation model judged, which the score of the rotation model compares. This filters the view only."
          }
          onClick={() => setQuery({ compared: !query.compared })}
        >
          <span className="inline-flex items-center gap-2">
            <span aria-hidden="true" className={`inline-flex h-4 w-4 items-center justify-center rounded border border-line ${query.compared ? "bg-accent text-on-accent" : "bg-surface"}`}>
              {query.compared && <CheckIcon className="h-3 w-3" />}
            </span>
            {COMPARED}
          </span>
          {compared !== undefined && <span className="text-muted tabular-nums" data-testid="compared-count">{compared}</span>}
        </button>
        <div className="flex flex-wrap justify-between gap-2">
          <button
            type="button"
            className={`${buttonClass} aria-disabled:cursor-not-allowed aria-disabled:opacity-60`}
            aria-disabled={set === 0}
            title={set === 0 ? "No filter is set" : "Show every source and face count again"}
            onClick={() => {
              if (set > 0) setQuery({ source: null, faces: "any", compared: false });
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
