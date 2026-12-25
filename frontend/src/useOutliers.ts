import { useCallback, useEffect, useState } from "react";
import { ApiError, getJson, isAbort, messageOf } from "./api";
import type { OutliersAnswer } from "./types";

export interface OutliersState {
  // The last answer read, which stays while another is on its way.
  data: OutliersAnswer | null;
  // Which request answered `data`, in the order they were sent.
  sequence: number;
  // Whether `data` answers another order, limit, or chip than the one asked for now.
  stale: boolean;
  error: string | null;
  // The number of the last request sent, so a later one can be told from those before.
  sent: () => number;
  // Reads the same faces again.
  reload: () => void;
}

// Counted across every view, so a request of a view opened later is still numbered after one sent before it.
let requests = 0;

export function useOutliers(url: string, onNotReady?: () => void): OutliersState {
  const [state, setState] = useState<{ url: string | null; attempt: number; data: OutliersAnswer | null; sequence: number; error: string | null }>({
    url: null,
    attempt: 0,
    data: null,
    sequence: 0,
    error: null,
  });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    requests += 1;
    const sequence = requests;
    getJson<OutliersAnswer>(url, controller.signal).then(
      (data) => {
        if (!controller.signal.aborted) setState({ url, attempt, data, sequence, error: null });
      },
      (error: unknown) => {
        if (isAbort(error) || controller.signal.aborted) return;
        setState((previous) => ({ ...previous, url, attempt, error: messageOf(error) }));
        if (error instanceof ApiError && error.status === 503) onNotReady?.();
      },
    );
    return () => controller.abort();
  }, [url, attempt, onNotReady]);

  const sent = useCallback(() => requests, []);
  const reload = useCallback(() => {
    setState((previous) => ({ ...previous, error: null }));
    setAttempt((previous) => previous + 1);
  }, []);
  const settled = state.url === url && state.attempt === attempt;
  return { data: state.data, sequence: state.sequence, stale: state.url !== url, error: settled ? state.error : null, sent, reload };
}
