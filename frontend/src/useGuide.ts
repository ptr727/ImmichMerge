import { useCallback, useEffect, useState } from "react";
import { getJson } from "./api";
import { readStored, writeStored } from "./storage";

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

// True only where the decision record is empty, which every merge and every stored answer writes to.
async function unused(signal: AbortSignal): Promise<boolean> {
  const record = await getJson<{ newest: number }>("/api/decisions?limit=1", signal);
  return record.newest === 0;
}

export function useGuide(): { open: boolean; show: () => void; close: () => void } {
  const [open, setOpen] = useState(false);

  useEffect(() => {
    // Capture, since a dialog keeps its keys from reaching the window.
    window.addEventListener("keydown", touch, true);
    window.addEventListener("pointerdown", touch, true);
    // A screen reader or voice control can press a button with a click alone.
    window.addEventListener("click", touch, true);
    return () => {
      window.removeEventListener("keydown", touch, true);
      window.removeEventListener("pointerdown", touch, true);
      window.removeEventListener("click", touch, true);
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
