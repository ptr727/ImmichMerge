// The Orientation tab's review: the picks, which only this browser holds, and the accepted turns, which the server stores
// (ARCHITECTURE.md section 14, Review).
import { useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";
import { acceptBulkTurns, acceptTurn, messageOf, readTurns, removeTurns } from "./api";
import { withoutKeys } from "./logic";
import { EMPTY_REVIEW, acceptedEntries, drop, isAccepted, reconcile, type AcceptedEntry, type BulkResult, type Review, type ReviewEntry } from "./SuspectCard";
import type { StoredTurn, Suspect, Turn } from "./types";

export interface AcceptedTurns {
  review: Review;
  // The review as it is now, for a handler that runs before the next render.
  current: () => Review;
  // Changes the given cards at once, and sends what that does to their accepted turns.
  edit: (assetIds: readonly string[], change: (review: Review) => Review) => void;
  // Drops the picks a fresh read of the queue shows to be out of date.
  match: (suspects: readonly Suspect[]) => void;
  // Drops the entries of photos whose stored turn the server has already deleted.
  forget: (assetIds: readonly string[]) => void;
  // Stores the turns a bulk accept took, and answers what the server took of them.
  storeBulk: (result: BulkResult) => Promise<BulkResult>;
  read: () => Promise<void>;
  // Resolves once every write made so far is answered.
  settled: () => Promise<void>;
  send: <T>(assetIds: readonly string[], call: () => Promise<T>) => Promise<T>;
  keep: (suspect: Suspect, turn: Turn) => void;
  // Why the last write for a card failed, by asset.
  failed: ReadonlyMap<string, string>;
  // Why the last bulk accept could not be stored, which outlives its dialog.
  bulkFailed: string | null;
  dismissFailed: () => void;
  readError: string | null;
  // The accepted turns a read took away, by asset, until the user acts on the card or closes the message.
  dropped: ReadonlyMap<string, DroppedTurn>;
  closeDropped: (assetIds: readonly string[]) => void;
  // The failed turns, by asset, whose card is being written again.
  retrying: ReadonlySet<string>;
}

export interface DroppedTurn {
  turn: Turn;
  // The edits the turn was accepted against.
  fingerprint: string;
  // Tells one drop from a later one of the same photo.
  drop: number;
}

const NO_DROPS: ReadonlyMap<string, DroppedTurn> = new Map();

const ignore = () => undefined;

// The key a bulk accept tried again is held under.
const BULK = "bulk";
const NOT_RETRYING: ReadonlySet<string> = new Set();

const NO_FAILURES: ReadonlyMap<string, string> = new Map();

// `onDropped` is told each asset whose entry was dropped by something other than the user's own change to its card.
// `onSaved` is told each asset a write of the user's was answered for, and whether that stored a turn.
// One not stored is told once no write of the asset is open.
export function useAcceptedTurns(onDropped: (assetIds: readonly string[]) => void, onSaved: (assetIds: readonly string[], stored: boolean) => void = ignore): AcceptedTurns {
  const [review, setReview] = useState<Review>(EMPTY_REVIEW);
  const [failed, setFailed] = useState(NO_FAILURES);
  const [bulkFailed, setBulkFailed] = useState<string | null>(null);
  // What failed and is on its way again, whose message stays until it lands.
  const [retrying, setRetrying] = useState(NOT_RETRYING);
  const [readError, setReadError] = useState<string | null>(null);
  const [dropped, setDropped] = useState(NO_DROPS);
  const drops = useRef(0);
  const reviewRef = useRef(review);
  // The accepted turns as the server last answered them, which a failed write puts back.
  const stored = useRef(new Map<string, AcceptedEntry>());
  // The turn each failed write would have left stored, or null for a removal.
  const unsaved = useRef(new Map<string, Turn | null>());
  // Each card's unanswered writes, and the clock when its last one was made or answered.
  // A read that started before then says nothing about the card.
  const writes = useRef(new Map<string, { open: number; at: number }>());
  const clock = useRef(0);
  const lastRead = useRef(0);
  // One write at a time over every card, so the server stores the turns in the order they were accepted.
  const tail = useRef<Promise<void>>(Promise.resolve());
  const unanswered = useRef(0);

  const commit = useCallback((next: Review) => {
    reviewRef.current = next;
    setReview(next);
  }, []);

  const mark = useCallback((assetIds: readonly string[], step: 1 | 0 | -1) => {
    clock.current += 1;
    for (const id of assetIds) writes.current.set(id, { open: (writes.current.get(id)?.open ?? 0) + step, at: clock.current });
  }, []);

  const closeDrops = useCallback((assetIds: readonly string[]) => {
    setDropped((previous) => (assetIds.some((id) => previous.has(id)) ? new Map([...previous].filter(([id]) => !assetIds.includes(id))) : previous));
  }, []);
  const noteDrops = useCallback((before: Review, after: Review, skip: (assetId: string) => boolean) => {
    const lost = [...before].filter(([id, entry]) => entry.accepted && after.get(id)?.accepted !== true && !skip(id));
    if (lost.length === 0) return;
    drops.current += 1;
    const drop = drops.current;
    setDropped((previous) => new Map([...previous, ...lost.map(([id, entry]): [string, DroppedTurn] => [id, { turn: entry.turn as Turn, fingerprint: entry.suspect.edits_fingerprint, drop }])]));
  }, []);

  const adopt = useCallback(
    (turns: readonly StoredTurn[], since: number) => {
      const newer = (id: string): boolean => {
        const card = writes.current.get(id);
        return card !== undefined && (card.open > 0 || card.at > since);
      };
      const before = reviewRef.current;
      const answered = new Map(
        turns.filter(({ suspect }) => !newer(suspect.asset_id)).map(({ suspect, turn, bulk }): [string, AcceptedEntry] => [suspect.asset_id, { suspect, turn, accepted: true, bulk }]),
      );
      const picks = [...before].filter(([id, entry]) => !newer(id) && !entry.accepted && !answered.has(id));
      const kept = [...before].filter(([id]) => newer(id));
      const next = new Map<string, ReviewEntry>([...picks, ...answered, ...kept]);
      stored.current = new Map([...answered, ...[...stored.current].filter(([id]) => newer(id))]);
      // A removal whose answer was lost shows as gone here, and it was the user's own.
      noteDrops(before, next, (id) => unsaved.current.get(id) === null);
      commit(next);
      // A turn a read brings back was not lost.
      closeDrops([...answered.keys()]);
      // A write can be stored and its answer lost, which this read then shows.
      const landed = [...unsaved.current].filter(([id, turn]) => !newer(id) && (answered.get(id)?.turn ?? null) === turn).map(([id]) => id);
      if (landed.length > 0) {
        for (const id of landed) unsaved.current.delete(id);
        setFailed((previous) => withoutKeys(previous, landed));
        onSaved(
          landed.filter((id) => answered.has(id)),
          true,
        );
      }
      const gone = [...before.keys()].filter((id) => !next.has(id));
      if (gone.length > 0) onDropped(gone);
    },
    [commit, onDropped, noteDrops, closeDrops, onSaved],
  );

  const read = useCallback(async () => {
    const since = clock.current;
    lastRead.current += 1;
    const mine = lastRead.current;
    try {
      const { turns } = await readTurns();
      if (mine !== lastRead.current) return;
      adopt(turns, since);
      setReadError(null);
    } catch (error) {
      if (mine === lastRead.current) setReadError(messageOf(error));
    }
  }, [adopt]);

  const send = useCallback(
    <T,>(assetIds: readonly string[], call: () => Promise<T>): Promise<T> => {
      mark(assetIds, 1);
      unanswered.current += 1;
      const answer = tail.current.then(call).finally(() => {
        mark(assetIds, -1);
        unanswered.current -= 1;
      });
      tail.current = answer.then(
        () => undefined,
        () => undefined,
      );
      return answer;
    },
    [mark],
  );

  // `entry` is what the server holds for the cards once the write is answered, or null where it holds no turn.
  const save = useCallback(
    (assetIds: readonly string[], call: () => Promise<unknown>, entry: AcceptedEntry | null) => {
      // Only the latest save of a card can fail it.
      for (const id of assetIds) unsaved.current.delete(id);
      // A failure's message stays while its card is tried again, and goes once that is stored.
      setRetrying((previous) => new Set([...previous, ...assetIds]));
      const landed = () => setRetrying((previous) => new Set([...previous].filter((id) => !assetIds.includes(id))));
      // A later write for the same card decides what it shows.
      const closed = () => assetIds.filter((id) => writes.current.get(id)?.open === 0);
      send(assetIds, call).then(
        () => {
          for (const id of assetIds) {
            if (entry === null) stored.current.delete(id);
            else stored.current.set(id, entry);
          }
          landed();
          setFailed((previous) => withoutKeys(previous, assetIds));
          if (entry !== null) onSaved(assetIds, true);
          else onSaved(closed(), false);
        },
        (error: unknown) => {
          const last = closed();
          const next = new Map(reviewRef.current);
          for (const id of last) {
            const held = stored.current.get(id);
            const shown = next.get(id);
            if (held !== undefined) next.set(id, held);
            else if (shown?.accepted === true) next.set(id, { ...shown, accepted: false, bulk: false });
          }
          commit(next);
          for (const id of last) unsaved.current.set(id, entry?.turn ?? null);
          setFailed((previous) => new Map([...previous, ...last.map((id): [string, string] => [id, messageOf(error)])]));
          landed();
          onSaved(last, false);
          // The write may have been stored before its answer was lost, which only a read can tell.
          void read();
        },
      );
    },
    [send, commit, read, onSaved],
  );

  const edit = useCallback(
    (assetIds: readonly string[], change: (review: Review) => Review) => {
      const before = reviewRef.current;
      const after = change(before);
      if (after === before) return;
      commit(after);
      closeDrops(assetIds);
      const removed: string[] = [];
      for (const id of assetIds) {
        const was = before.get(id);
        const now = after.get(id);
        if (now !== undefined && now !== was && isAccepted(now)) save([id], () => acceptTurn(now), now);
        else if (was?.accepted === true && now?.accepted !== true) removed.push(id);
      }
      if (removed.length > 0) save(removed, () => removeTurns(removed), null);
    },
    [commit, save, closeDrops],
  );

  const match = useCallback(
    (suspects: readonly Suspect[]) => {
      const before = reviewRef.current;
      const after = reconcile(before, suspects);
      if (after === before) return;
      noteDrops(before, after, () => false);
      commit(after);
      const gone = [...before.keys()].filter((id) => !after.has(id));
      if (gone.length > 0) onDropped(gone);
    },
    [commit, onDropped, noteDrops],
  );

  const forget = useCallback(
    (assetIds: readonly string[]) => {
      mark(assetIds, 0);
      for (const id of assetIds) {
        stored.current.delete(id);
        unsaved.current.delete(id);
      }
      // Its photo's answer is stored, so a turn that could not be saved is no longer wanted.
      setFailed((previous) => withoutKeys(previous, assetIds));
      commit(drop(reviewRef.current, assetIds));
      closeDrops(assetIds);
      onDropped(assetIds);
    },
    [mark, commit, onDropped, closeDrops],
  );

  const keep = useCallback(
    (suspect: Suspect, turn: Turn) => {
      const id = suspect.asset_id;
      const entry: AcceptedEntry = { suspect, turn, accepted: true, bulk: false };
      mark([id], 0);
      stored.current.set(id, entry);
      unsaved.current.delete(id);
      setFailed((previous) => withoutKeys(previous, [id]));
      closeDrops([id]);
      commit(new Map(reviewRef.current).set(id, entry));
    },
    [mark, closeDrops, commit],
  );

  const storeBulk = useCallback(
    async (result: BulkResult): Promise<BulkResult> => {
      const taken = acceptedEntries(result.review).filter((entry) => entry.bulk === true);
      const earlier = acceptedEntries(reviewRef.current).filter((entry) => entry.bulk === true);
      const touched = [...new Set([...earlier, ...taken].map((entry) => entry.suspect.asset_id))];
      setRetrying((previous) => new Set(previous).add(BULK));
      const landed = () => setRetrying((previous) => new Set([...previous].filter((id) => id !== BULK)));
      const { turns } = await send(touched, () => acceptBulkTurns(taken)).catch((error: unknown) => {
        setBulkFailed(messageOf(error));
        landed();
        void read();
        throw error;
      });
      landed();
      setBulkFailed(null);
      // A read still out may predate this answer.
      lastRead.current += 1;
      adopt(turns, clock.current);
      // What the bulk accept itself took away or could not store is reported with its counts.
      closeDrops(touched);
      const bulk = new Map(turns.map((turn) => [turn.suspect.asset_id, turn.bulk]));
      const states = taken.map((entry) => bulk.get(entry.suspect.asset_id));
      const count = (wanted: boolean | undefined): number => states.filter((state) => state === wanted).length;
      const { paired, changed, picked } = result.skipped;
      const passed = taken.filter((_, place) => states[place] === undefined).map((entry) => entry.suspect.asset_id);
      onSaved(
        taken.filter((_, place) => states[place] !== undefined).map((entry) => entry.suspect.asset_id),
        true,
      );
      return { ...result, accepted: count(true), passed, skipped: { paired, changed: changed + count(undefined), picked: picked + count(false) } };
    },
    [send, adopt, read, closeDrops, onSaved],
  );

  // Leaving the page would lose the writes not yet answered, so the browser asks first.
  useLayoutEffect(() => {
    const onLeave = (event: BeforeUnloadEvent) => {
      if (unanswered.current > 0) event.preventDefault();
    };
    window.addEventListener("beforeunload", onLeave);
    return () => window.removeEventListener("beforeunload", onLeave);
  }, []);

  const current = useCallback(() => reviewRef.current, []);
  const settled = useCallback(() => tail.current, []);
  const dismissFailed = useCallback(() => {
    unsaved.current.clear();
    setFailed(NO_FAILURES);
    setBulkFailed(null);
    setRetrying(NOT_RETRYING);
  }, []);
  const shownRetrying = useMemo(() => new Set([...retrying].filter((id) => (id === BULK ? bulkFailed !== null : failed.has(id)))), [retrying, failed, bulkFailed]);
  return useMemo(
    () => ({ review, current, edit, match, forget, storeBulk, read, settled, send, keep, failed, bulkFailed, dismissFailed, readError, dropped, closeDropped: closeDrops, retrying: shownRetrying }),
    [review, current, edit, match, forget, storeBulk, read, settled, send, keep, failed, bulkFailed, dismissFailed, readError, dropped, closeDrops, shownRetrying],
  );
}
