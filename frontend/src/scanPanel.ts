// What a scan row tells the Find photos panel around it, and what it hears back.
// A row outside a panel, as on the Duplicates page, tells nothing.
import { createContext, useContext, useEffect, useRef } from "react";

export interface RowSummary {
  running: boolean | null;
  // Which run or tick the row last read, so one that started and ended between two reads is seen too.
  run: string | null;
  name: string;
  detail: string;
  progress: { done: number; total: number } | null;
  failures: string[];
  notes: string[];
}

export interface ScanPanel {
  report: (id: string, summary: RowSummary) => void;
  changed: (id: string) => void;
  // While the schedule runs, it may start the rotation scan at any moment.
  scheduled: boolean;
  round: { count: number; from: string };
}

export const ScanPanelContext = createContext<ScanPanel | null>(null);

export function useScanRow(id: string, summary: RowSummary, refresh?: () => void): void {
  const panel = useContext(ScanPanelContext);
  const report = panel?.report;
  const changed = panel?.changed;
  const text = JSON.stringify(summary);
  useEffect(() => report?.(id, JSON.parse(text) as RowSummary), [report, id, text]);
  const state = summary.running === null ? null : `${summary.running}|${summary.run}`;
  const seen = useRef(state);
  useEffect(() => {
    const before = seen.current;
    seen.current = state;
    if (before !== null && state !== null && before !== state) changed?.(id);
  }, [state, changed, id]);
  const count = panel?.round.count ?? 0;
  const from = panel?.round.from;
  const heard = useRef(count);
  useEffect(() => {
    if (heard.current === count) return;
    heard.current = count;
    if (from !== id) refresh?.();
  }, [count, from, id, refresh]);
}
