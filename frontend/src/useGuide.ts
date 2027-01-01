import { useCallback, useEffect, useState } from "react";
import { EVERY_SUSPECT, getJson, readTurns, suspectsUrl } from "./api";
import { readStored, writeStored } from "./storage";
import type { DuplicatesDocument, MergeRun, SuspectsPage } from "./types";

const CLOSED_KEY = "immichmerge.guideClosed";

// Held for the page load, so neither a remount nor refused storage opens the guide again.
let spent = false;
let touched = false;

export function forgetGuideLoad(): void {
  spent = false;
  touched = false;
}

const touch = () => {
  touched = true;
};

// True only where every read answered and showed no merge, reviewed suspect, accepted turn, answered pair, or recorded decision.
async function unused(signal: AbortSignal): Promise<boolean> {
  const [merges, suspects, duplicates, turns, decisions] = await Promise.all([
    getJson<MergeRun[]>("/api/merges?limit=1", signal),
    getJson<SuspectsPage>(suspectsUrl(EVERY_SUSPECT, 0, 1), signal),
    getJson<DuplicatesDocument>("/api/duplicates", signal),
    readTurns(signal),
    // The decision record also holds the answers that no other read here shows, such as a dismissed suggestion.
    getJson<{ newest: number }>("/api/decisions?limit=1", signal),
  ]);
  const { status } = suspects.counts;
  return (
    Array.isArray(merges) &&
    merges.length === 0 &&
    status.dismissed + status.fixed + status["partner fixed"] === 0 &&
    duplicates.same + duplicates.different + duplicates.skip === 0 &&
    turns.turns.length === 0 &&
    decisions.newest === 0
  );
}

export function useGuide(): { open: boolean; show: () => void; close: () => void } {
  const [open, setOpen] = useState(false);

  useEffect(() => {
    // Capture, since a dialog keeps its keys from reaching the window.
    window.addEventListener("keydown", touch, true);
    window.addEventListener("pointerdown", touch, true);
    return () => {
      window.removeEventListener("keydown", touch, true);
      window.removeEventListener("pointerdown", touch, true);
    };
  }, []);

  useEffect(() => {
    if (spent || readStored(CLOSED_KEY) !== null) return;
    const controller = new AbortController();
    unused(controller.signal).then(
      (yes) => {
        if (!yes || spent || touched || controller.signal.aborted || document.querySelector('[aria-modal="true"]') !== null) return;
        spent = true;
        setOpen(true);
      },
      // A read that fails leaves the guide to its button.
      () => {},
    );
    return () => controller.abort();
  }, []);

  const show = useCallback(() => setOpen(true), []);
  const close = useCallback(() => {
    spent = true;
    writeStored(CLOSED_KEY, "1");
    setOpen(false);
  }, []);
  return { open, show, close };
}
