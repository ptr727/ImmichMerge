// The Orientation tab's panel of the ways to find photos, which closes to one line.
import { useCallback, useMemo, useState, type ReactNode } from "react";
import { ChevronIcon } from "./icons";
import { primaryClass } from "./Modal";
import { ScanPanelContext, type RowSummary, type ScanPanel } from "./scanPanel";

interface Props {
  open: boolean;
  // The user's own press, which decides from then on whether the panel is open.
  onPress: (open: boolean) => void;
  // Stands on the closed line on a narrow screen, where a line of its own would cost the photo its height.
  aside?: ReactNode;
  children: ReactNode;
}

export default function FindPhotos({ open, onPress, aside, children }: Props) {
  const [rows, setRows] = useState<ReadonlyMap<string, RowSummary>>(new Map());
  const [round, setRound] = useState({ count: 0, from: "" });
  const report = useCallback((id: string, summary: RowSummary) => setRows((previous) => new Map(previous).set(id, summary)), []);
  const changed = useCallback((from: string) => setRound((previous) => ({ count: previous.count + 1, from })), []);
  const panel = useMemo<ScanPanel>(() => ({ report, changed, round }), [report, changed, round]);

  const running = [...rows].filter(([, row]) => row.running === true);
  const notes = [...rows].flatMap(([id, row]) => row.notes.map((note) => ({ key: `${id}-${note}`, text: note })));
  const failures = [...rows].flatMap(([id, row]) => row.failures.map((failure) => ({ key: `${id}-${failure}`, text: failure })));

  const names = running.map(([, row]) => row.name);
  const [heard, setHeard] = useState<{ running: string[]; ended: string[] }>({ running: [], ended: [] });
  if (names.join() !== heard.running.join()) setHeard({ running: names, ended: heard.running.filter((name) => !names.includes(name)) });
  const status = [names.length > 0 ? `Running: ${names.join(", ")}` : "", heard.ended.length > 0 ? `Ended: ${heard.ended.join(", ")}` : ""].filter(Boolean).join(". ");

  return (
    <ScanPanelContext.Provider value={panel}>
      <section aria-label="Find photos" className="shrink-0 border-b border-line bg-panel px-3 py-0.5 sm:py-1" data-testid="find-photos">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 sm:flex-nowrap" data-testid="find-line">
          <button
            type="button"
            className={`${primaryClass} inline-flex shrink-0 items-center gap-1.5`}
            aria-expanded={open}
            aria-controls="find-photos-rows"
            title={open ? "Close the ways to find photos. A running scan goes on." : "Show the ways to find photos: the scans and searches"}
            onClick={() => onPress(!open)}
          >
            Find photos
            <ChevronIcon className={open ? "rotate-180" : ""} />
          </button>
          {aside}
          {!open &&
            running.map(([id, row]) => (
              <span key={id} className="flex min-w-0 items-center gap-2 text-sm" data-testid="find-running">
                {row.progress !== null && <progress aria-label={`${row.name}, progress`} value={row.progress.done} max={row.progress.total} className="w-24 shrink-0" />}
                <span className="truncate" title={`${row.name}: ${row.detail}`}>
                  <span className="font-medium">{row.name}</span>
                  <span className="text-muted tabular-nums">: {row.detail}</span>
                </span>
              </span>
            ))}
          {!open &&
            notes.map((note) => (
              <span key={note.key} className="min-w-0 truncate text-sm" title={note.text} data-testid="find-note">
                {note.text}
              </span>
            ))}
          {!open &&
            failures.map((failure) => (
              <span key={failure.key} role="alert" className="min-w-0 truncate text-sm text-bad-fg" title={failure.text} data-testid="find-failure">
                {failure.text}
              </span>
            ))}
          {/* The names alone, so a screen reader hears a scan start and end and not every count. */}
          <span role="status" className="sr-only" data-testid="find-status">
            {open ? "" : status}
          </span>
        </div>
        {/* Hidden rather than left out, since each row follows its scan and reads the queue again for it. */}
        {/* A press inside counts as the user's, so a scan that adds photos does not close the panel under them. */}
        <div id="find-photos-rows" hidden={!open} onClickCapture={() => onPress(true)}>
          <div className="mt-2 flex max-h-[45vh] flex-col gap-3 overflow-y-auto">{children}</div>
        </div>
      </section>
    </ScanPanelContext.Provider>
  );
}
