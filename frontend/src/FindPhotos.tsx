// The Orientation tab's panel of the ways to find photos, which closes to one line.
import { useCallback, useMemo, useState, type ReactNode } from "react";
import { ChevronIcon } from "./icons";
import { primaryClass } from "./Modal";
import { ScanPanelContext, type RowSummary, type ScanPanel } from "./scanPanel";

interface Props {
  open: boolean;
  // The user's own press, which decides from then on whether the panel is open.
  onPress: (open: boolean) => void;
  // Stands at the end of the line, where a line of its own would cost the photo its height.
  aside?: ReactNode;
  children: ReactNode;
}

export default function FindPhotos({ open, onPress, aside, children }: Props) {
  const [rows, setRows] = useState<ReadonlyMap<string, RowSummary>>(new Map());
  const [round, setRound] = useState({ count: 0, from: "" });
  const report = useCallback((id: string, summary: RowSummary) => setRows((previous) => new Map(previous).set(id, summary)), []);
  const changed = useCallback((from: string) => setRound((previous) => ({ count: previous.count + 1, from })), []);
  const scheduled = rows.get("automatic")?.running === true;
  const panel = useMemo<ScanPanel>(() => ({ report, changed, scheduled, round }), [report, changed, scheduled, round]);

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
          {/* Takes the room the question leaves, and its own line on a narrow screen. */}
          {!open && (running.length > 0 || notes.length > 0 || failures.length > 0) && (
            <div
              className={`order-last flex min-w-0 basis-full flex-wrap items-center gap-x-4 gap-y-1 sm:order-none sm:flex-1 sm:basis-0 sm:flex-nowrap sm:overflow-hidden ${failures.length > 0 ? "sm:min-w-40" : ""}`}
              data-testid="find-scans"
            >
              {/* First, and never under a width that still says what failed, so the rest is cut before it. */}
              {failures.length > 0 && (
                <span role="alert" className="min-w-0 basis-full truncate text-sm text-bad-fg sm:min-w-40 sm:basis-auto" title={failures.map((failure) => failure.text).join("\n")} data-testid="find-failure">
                  {failures[0].text}
                  {failures.length > 1 && ` (${failures.length - 1} more)`}
                </span>
              )}
              {running.map(([id, row]) => (
                <span key={id} className={`flex min-w-0 shrink-[100] items-center gap-2 overflow-hidden text-sm ${failures.length === 0 ? "sm:min-w-52" : ""}`} title={`${row.name}: ${row.detail}`} data-testid="find-running">
                  {row.progress !== null && <progress aria-label={`${row.name}, progress`} value={row.progress.done} max={row.progress.total} className="w-24 shrink-0" />}
                  <span className="truncate">
                    <span className="font-medium">{row.name}</span>
                    <span className="text-muted tabular-nums">: {row.detail}</span>
                  </span>
                </span>
              ))}
              {notes.map((note) => (
                <span key={note.key} className={`min-w-0 shrink-[10] truncate text-sm ${failures.length === 0 ? "sm:min-w-32" : ""}`} title={note.text} data-testid="find-note">
                  {note.text}
                </span>
              ))}
            </div>
          )}
          {aside !== undefined && <div className={`flex min-w-0 flex-1 justify-end sm:ml-auto ${!open && failures.length > 0 ? "sm:flex-initial sm:overflow-hidden" : "sm:flex-none"}`}>{aside}</div>}
          {/* The names alone, so a screen reader hears a scan start and end and not every count. */}
          <span role="status" className="sr-only" data-testid="find-status">
            {open ? "" : status}
          </span>
        </div>
        {/* Hidden rather than left out, since each row follows its scan and reads the queue again for it. */}
        <div id="find-photos-rows" hidden={!open}>
          <div className="mt-2 flex max-h-[45vh] flex-col gap-3 overflow-y-auto">{children}</div>
        </div>
      </section>
    </ScanPanelContext.Provider>
  );
}
