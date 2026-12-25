import { useState } from "react";
import type { FaceMoveRun, FaceMoveUndoRun } from "./types";

// What a faces view has under way, which outlives it: a switch of view, the people browser, or a store reload unmounts it.

// A confirmation that the grid shows ahead of the server's answer.
export interface Override {
  value: boolean;
  // The last request sent when the server took it, after which an answer holds it, else null.
  storedAt: number | null;
}

// A run started from a person's faces whose report has not been closed.
export interface OpenRun {
  move: FaceMoveRun | null;
  undo: FaceMoveUndoRun | null;
}

// The view on screen for a person, which is told when an answer comes back.
export interface FacesLive {
  personId: string;
  reload: () => void;
  select: (ids: readonly string[]) => void;
}

export class FacesSession {
  readonly generations = new Map<string, number>();
  readonly runs = new Map<string, OpenRun>();
  private queue: Promise<void> = Promise.resolve();
  private live: FacesLive | null = null;
  private readonly owed = new Map<string, readonly string[]>();

  // The answers go out one after another, so a take-back never overtakes the answer it takes back.
  send(task: () => Promise<void>): void {
    this.queue = this.queue.then(task);
  }

  // Registers the view on screen, answering how to leave again.
  show(live: FacesLive): () => void {
    this.live = live;
    this.owed.delete(live.personId);
    return () => {
      if (this.live === live) this.live = null;
    };
  }

  // Refused faces go back into the selection, which waits where the person's view is not on screen.
  select(personId: string, ids: readonly string[]): void {
    if (this.live?.personId === personId) this.live.select(ids);
    else this.owed.set(personId, ids);
  }

  owedTo(personId: string): readonly string[] {
    return this.owed.get(personId) ?? [];
  }

  reload(personId: string): void {
    if (this.live?.personId === personId) this.live.reload();
  }
}

export interface FacesStore {
  session: FacesSession;
  overrides: ReadonlyMap<string, Override>;
  setOverrides: (change: (previous: ReadonlyMap<string, Override>) => ReadonlyMap<string, Override>) => void;
  // A refused answer, shown until it is dismissed.
  refusal: { personId: string; text: string } | null;
  setRefusal: (refusal: { personId: string; text: string } | null) => void;
}

export function useFacesStore(): FacesStore {
  const [session] = useState(() => new FacesSession());
  const [overrides, setOverrides] = useState<ReadonlyMap<string, Override>>(new Map());
  const [refusal, setRefusal] = useState<{ personId: string; text: string } | null>(null);
  return { session, overrides, setOverrides, refusal, setRefusal };
}
