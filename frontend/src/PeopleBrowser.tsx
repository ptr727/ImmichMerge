import { useVirtualizer } from "@tanstack/react-virtual";
import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type MutableRefObject } from "react";
import { faceUrl } from "./api";
import { Chip, Segmented } from "./controls";
import { DENSITIES, GAP, PAD, type Density } from "./CandidateGrid";
import { personName, useDebounced, usePeople, useSize, type PeopleListing } from "./hooks";
import { HiddenIcon } from "./icons";
import { cardRows, columnsFor, moveFocus, rowIndexOf, stretchedSize, type MoveKey } from "./logic";
import { plural } from "./merge";
import { DEFAULT_PEOPLE_QUERY, SEARCH_DEBOUNCE_MS, personAt, type OpenMode } from "./people";
import ShortcutHelp from "./ShortcutHelp";
import type { NamedFilter, PeopleQuery, PeopleSort, Person } from "./types";

export const CAPTION_HEIGHT = 44;
const AHEAD = 60;

interface Controls {
  search: string;
  named: NamedFilter;
  hidden: boolean;
  minFaces: number;
  sort: PeopleSort;
  density: Density;
  focusIndex: number;
}

export interface BrowserSession {
  controls: Controls;
  change: (patch: Partial<Controls>) => void;
  query: PeopleQuery;
  listing: PeopleListing;
  // The grid's scroll offset, kept here so leaving and coming back finds the same place.
  scroll: MutableRefObject<number>;
  // Starts the listing over, for when a merge has changed which people exist.
  invalidate: () => void;
}

// Everything the browser remembers lives in the caller, so it survives the browser being unmounted for the workbench.
export function usePeopleBrowser(): BrowserSession {
  const [controls, setControls] = useState<Controls>({
    search: DEFAULT_PEOPLE_QUERY.q,
    named: DEFAULT_PEOPLE_QUERY.named,
    hidden: DEFAULT_PEOPLE_QUERY.hidden,
    minFaces: DEFAULT_PEOPLE_QUERY.minFaces,
    sort: DEFAULT_PEOPLE_QUERY.sort,
    density: "medium",
    focusIndex: 0,
  });
  const scroll = useRef(0);
  const debounced = useDebounced(controls.search, SEARCH_DEBOUNCE_MS);
  const query = useMemo<PeopleQuery>(
    () => ({ q: debounced, named: controls.named, hidden: controls.hidden, minFaces: controls.minFaces, sort: controls.sort }),
    [debounced, controls.named, controls.hidden, controls.minFaces, controls.sort],
  );
  const [epoch, setEpoch] = useState(0);
  const listing = usePeople(query, epoch);
  const invalidate = useCallback(() => setEpoch((previous) => previous + 1), []);
  const change = useCallback((patch: Partial<Controls>) => {
    // A different listing starts at its top, except when only the focus or the card size moved.
    if (Object.keys(patch).some((name) => name !== "focusIndex" && name !== "density")) scroll.current = 0;
    setControls((previous) => ({ ...previous, ...patch }));
  }, []);
  return { controls, change, query, listing, scroll, invalidate };
}

export function describePerson(person: Person): string {
  return `${personName(person)}, ${plural(person.face_count, "face", "faces")}${person.is_hidden ? ", hidden in Immich" : ""}`;
}

interface CardProps {
  person: Person;
  index: number;
  size: number;
  image: 160 | 320;
  compact: boolean;
  focused: boolean;
  onOpen: (person: Person, mode: OpenMode) => void;
  onFocus: (index: number) => void;
  onKey: (event: React.KeyboardEvent, index: number, person: Person) => void;
}

const action =
  "w-full rounded bg-black/80 px-1 py-0.5 text-[10px] leading-4 font-semibold text-white hover:bg-black focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none";

const PersonCard = memo(function PersonCard({ person, index, size, image, compact, focused, onOpen, onFocus, onKey }: CardProps) {
  const named = Boolean(person.name);
  return (
    <div role="gridcell" className="group relative shrink-0" style={{ width: size, height: size + CAPTION_HEIGHT }}>
      <button
        type="button"
        data-index={index}
        data-person-id={person.id}
        aria-label={describePerson(person)}
        aria-keyshortcuts="Enter U"
        title={`${describePerson(person)}. Enter adds faces, U tags unknown faces.`}
        tabIndex={focused ? 0 : -1}
        onClick={() => onOpen(person, "add")}
        onFocus={() => onFocus(index)}
        onKeyDown={(event) => onKey(event, index, person)}
        className="block w-full rounded-md text-left outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-surface"
      >
        <span className="relative block overflow-hidden rounded-md bg-raised ring-1 ring-line group-focus-within:ring-2 group-focus-within:ring-accent" style={{ width: size, height: size }}>
          <img src={faceUrl(person.thumbnail_face_id, image)} alt="" width={size} height={size} decoding="async" draggable={false} className="block h-full w-full object-cover" />
          {person.is_hidden && (
            <span title="Hidden in Immich" className="absolute top-1 right-1 rounded bg-black/75 p-0.5 text-white">
              <HiddenIcon />
            </span>
          )}
        </span>
        <span className={`mt-1 block truncate text-xs leading-4 ${named ? "font-medium" : "text-muted italic"}`}>{personName(person)}</span>
        <span className="block text-[11px] leading-4 text-muted tabular-nums">
          {plural(person.face_count, "face", "faces")}
        </span>
      </button>
      <span className="absolute inset-x-1 flex flex-col gap-1 opacity-0 group-focus-within:opacity-100 group-hover:opacity-100" style={{ bottom: CAPTION_HEIGHT + 4 }}>
        <button type="button" tabIndex={-1} aria-label={`Add faces to ${person.name || "this person"}`} title="Add faces: every candidate for this person" onClick={() => onOpen(person, "add")} className={action}>
          {compact ? "Add" : "Add faces"}
        </button>
        <button
          type="button"
          tabIndex={-1}
          aria-label={`Tag unknown faces as ${person.name || "this person"}`}
          title="Tag unknown faces: only unnamed candidates"
          onClick={() => onOpen(person, "unknown")}
          className={action}
        >
          {compact ? "Tag" : "Tag unknown faces"}
        </button>
      </span>
    </div>
  );
});

interface Props {
  session: BrowserSession;
  onOpen: (person: Person, mode: OpenMode) => void;
}

export default function PeopleBrowser({ session, onOpen }: Props) {
  const { controls, change, listing, scroll } = session;
  const { total } = listing;
  const [scrollEl, setScrollEl] = useState<HTMLDivElement | null>(null);
  const [help, setHelp] = useState(false);
  const search = useRef<HTMLInputElement>(null);
  const pendingFocus = useRef<number | null>(null);
  const restored = useRef(false);

  const { size: cardSize, image } = DENSITIES[controls.density];
  const { width } = useSize(scrollEl);
  const columns = width > 0 ? columnsFor(width - PAD * 2, cardSize, GAP) : 8;
  const size = stretchedSize(width - PAD * 2, cardSize, GAP, columns);
  const count = total ?? 0;
  const rows = useMemo(() => cardRows(count, columns), [count, columns]);
  const focusIndex = Math.min(controls.focusIndex, Math.max(0, count - 1));
  const focusRow = rowIndexOf(rows, focusIndex);

  // eslint-disable-next-line react-hooks/incompatible-library
  const virtualizer = useVirtualizer({
    count: rows.length,
    getScrollElement: () => scrollEl,
    estimateSize: () => size + CAPTION_HEIGHT + GAP,
    overscan: 4,
    paddingStart: PAD,
    paddingEnd: PAD,
  });
  useLayoutEffect(() => {
    virtualizer.measure();
  }, [virtualizer, size]);

  // Coming back to the browser puts the grid where it was, once the rows exist to scroll over.
  useLayoutEffect(() => {
    if (restored.current || scrollEl === null || total === null) return;
    restored.current = true;
    scrollEl.scrollTop = scroll.current;
  }, [scrollEl, total, scroll]);

  const items = virtualizer.getVirtualItems();
  const firstShown = items.length > 0 ? rows[items[0].index].first : 0;
  const lastShown = items.length > 0 ? rows[items[items.length - 1].index].last : 0;
  const { ensure } = listing;
  useEffect(() => {
    if (items.length > 0) ensure(firstShown, lastShown, AHEAD);
  }, [ensure, firstShown, lastShown, items.length]);

  // Runs after every render because the card to focus may only exist once its page has loaded.
  useEffect(() => {
    if (pendingFocus.current === null) return;
    const element = scrollEl?.querySelector<HTMLElement>(`[data-index="${pendingFocus.current}"]`);
    if (element) {
      element.focus({ preventScroll: true });
      pendingFocus.current = null;
    }
  });

  useLayoutEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      const target = event.target instanceof HTMLElement ? event.target : document.body;
      if (help) {
        if (event.key === "Escape" || event.key === "?") {
          event.preventDefault();
          setHelp(false);
        }
        return;
      }
      if (target.closest("input, textarea, select, [contenteditable=true]")) return;
      if (document.querySelector('[aria-modal="true"]')) return;
      if (event.key === "/") {
        event.preventDefault();
        search.current?.focus();
      } else if (event.key === "?") {
        event.preventDefault();
        setHelp(true);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [help]);

  const onKey = useCallback(
    (event: React.KeyboardEvent, index: number, person: Person) => {
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      if (event.key === "u" || event.key === "U") {
        event.preventDefault();
        onOpen(person, "unknown");
        return;
      }
      if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) return;
      event.preventDefault();
      const next = moveFocus(rows, count, index, event.key as MoveKey);
      pendingFocus.current = next;
      change({ focusIndex: next });
      const row = rowIndexOf(rows, next);
      if (row >= 0) virtualizer.scrollToIndex(row, { align: "auto" });
      ensure(next, next, AHEAD);
    },
    [rows, count, change, virtualizer, ensure, onOpen],
  );
  const onFocus = useCallback((index: number) => change({ focusIndex: index }), [change]);

  const focusRendered = items.some((item) => item.index === focusRow);
  const noMatch = total === 0;

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="people-browser">
      <div className="space-y-2 border-b border-line bg-panel px-3 py-2">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-2">
          <label className="flex items-center gap-2 text-sm">
            <span className="text-muted">Search</span>
            <input
              ref={search}
              type="search"
              value={controls.search}
              placeholder="Name or id"
              title="Find people by name or id. Press Esc to leave the field."
              onChange={(event) => change({ search: event.target.value })}
              onKeyDown={(event) => {
                if (event.key === "Escape") event.currentTarget.blur();
              }}
              className="h-8 w-56 rounded border border-line bg-surface px-2 text-sm focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
            />
          </label>
          <Segmented
            label="Named"
            value={controls.named}
            onChange={(named) => change({ named })}
            options={[
              { value: "named", label: "Named", title: "Show only the people that have a name" },
              { value: "unnamed", label: "Unnamed", title: "Show only the people that have no name" },
              { value: "all", label: "Both", title: "Show named and unnamed people" },
            ]}
          />
          <Chip pressed={controls.hidden} onClick={() => change({ hidden: !controls.hidden })} title="Include the people hidden in Immich in the list">
            Hidden
          </Chip>
          <label className="flex items-center gap-2 text-sm">
            <span className="text-muted">Min faces</span>
            <input
              type="number"
              min={1}
              title="Hide the people that have fewer faces than this"
              value={controls.minFaces}
              onChange={(event) => change({ minFaces: Math.max(1, Math.floor(Number(event.target.value)) || 1) })}
              className="h-8 w-16 rounded border border-line bg-surface px-2 text-sm tabular-nums focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
            />
          </label>
          <label className="flex items-center gap-2 text-sm">
            <span className="text-muted">Sort</span>
            <select
              title="Order the people by their face count or by name"
              value={controls.sort}
              onChange={(event) => change({ sort: event.target.value as PeopleSort })}
              className="h-8 rounded border border-line bg-surface px-2 text-sm focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
            >
              <option value="faces">Face count</option>
              <option value="name">Name</option>
            </select>
          </label>
          <Segmented
            label="Card size"
            value={controls.density}
            onChange={(density) => change({ density })}
            options={(Object.keys(DENSITIES) as Density[]).map((value) => ({
              value,
              label: DENSITIES[value].label.charAt(0),
              name: `${DENSITIES[value].label} cards`,
              title: `Show ${DENSITIES[value].label.toLowerCase()} person cards`,
            }))}
          />
          <p className="ml-auto text-sm tabular-nums" aria-live="polite">
            <span data-testid="people-count" className="font-semibold">
              {total === null ? "Loading people" : plural(total, "person", "people")}
            </span>
          </p>
        </div>
      </div>
      <div className="relative min-h-0 flex-1">
        {listing.error !== null && total === null && (
          <div role="alert" className="m-6 max-w-md rounded-lg border border-bad-fg bg-bad-bg p-4 text-sm text-bad-fg" data-testid="people-error">
            People could not be loaded: {listing.error}
          </div>
        )}
        {noMatch && (
          <div className="flex h-full items-center justify-center p-6 text-center" data-testid="people-empty">
            <div className="max-w-md space-y-1">
              <h2 className="text-lg font-semibold">No person matches</h2>
              <p className="text-sm text-muted">Relax the search or the filters to see more people.</p>
            </div>
          </div>
        )}
        <div
          ref={setScrollEl}
          role="grid"
          aria-label="People"
          aria-rowcount={rows.length}
          aria-colcount={columns}
          tabIndex={focusRendered ? -1 : 0}
          data-testid="people-grid"
          hidden={noMatch}
          onScroll={(event) => {
            scroll.current = event.currentTarget.scrollTop;
          }}
          onFocus={(event) => {
            if (event.target === event.currentTarget && count > 0) {
              pendingFocus.current = focusIndex;
              virtualizer.scrollToIndex(Math.max(0, focusRow), { align: "auto" });
            }
          }}
          className="absolute inset-0 overflow-y-auto overscroll-contain outline-none"
        >
          <div style={{ height: virtualizer.getTotalSize(), position: "relative", width: "100%" }}>
            {items.map((item) => {
              const row = rows[item.index];
              if (row === undefined) return null;
              return (
                <div
                  key={item.key}
                  role="row"
                  aria-rowindex={item.index + 1}
                  className="flex"
                  style={{ position: "absolute", top: 0, left: 0, width: "100%", height: item.size, transform: `translateY(${item.start}px)`, paddingInline: PAD, gap: GAP }}
                >
                  {Array.from({ length: row.last - row.first + 1 }, (_, offset) => {
                    const index = row.first + offset;
                    const person = personAt(listing.pages, index);
                    if (person === null) {
                      return <div key={`pending-${index}`} role="gridcell" aria-hidden="true" className="shrink-0 rounded-md bg-raised" style={{ width: size, height: size }} />;
                    }
                    return (
                      <PersonCard
                        key={person.id}
                        person={person}
                        index={index}
                        size={size}
                        image={image}
                        compact={controls.density === "small"}
                        focused={index === focusIndex}
                        onOpen={onOpen}
                        onFocus={onFocus}
                        onKey={onKey}
                      />
                    );
                  })}
                </div>
              );
            })}
          </div>
        </div>
      </div>
      {help && <ShortcutHelp browser onClose={() => setHelp(false)} />}
    </div>
  );
}
