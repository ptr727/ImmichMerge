import { useCallback, useState } from "react";
// The answers under way of each person's faces view, which outlive it: a switch of view, the people browser, or a store reload unmounts it.

// A confirmation that the grid shows ahead of the server's answer.
export interface Override {
  value: boolean;
  // The last request sent when the server took it, after which an answer holds it, else null.
  storedAt: number | null;
  personId: string;
}

// The view on screen for a person, which is told when an answer comes back.
export interface FacesLive {
  personId: string;
  reload: () => void;
  select: (ids: readonly string[]) => void;
}

export class FacesSession {
  readonly generations = new Map<string, number>();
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
    else this.owed.set(personId, [...this.owedTo(personId), ...ids]);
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
  // Each person's refused answers, shown until they are dismissed.
  refusals: ReadonlyMap<string, readonly string[]>;
  refuse: (personId: string, text: string) => void;
  dismissRefusals: (personId: string) => void;
}

export function useFacesStore(): FacesStore {
  const [session] = useState(() => new FacesSession());
  const [overrides, setOverrides] = useState<ReadonlyMap<string, Override>>(new Map());
  const [refusals, setRefusals] = useState<ReadonlyMap<string, readonly string[]>>(new Map());
  const refuse = useCallback((personId: string, text: string) => {
    setRefusals((previous) => {
      const held = previous.get(personId) ?? [];
      return held.includes(text) ? previous : new Map(previous).set(personId, [...held, text]);
    });
  }, []);
  const dismissRefusals = useCallback((personId: string) => {
    setRefusals((previous) => new Map([...previous].filter(([id]) => id !== personId)));
  }, []);
  return { session, overrides, setOverrides, refusals, refuse, dismissRefusals };
}
