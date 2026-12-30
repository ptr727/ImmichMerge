// The Duplicates page's grid card, and what it shares with the One at a time view.
import { useCallback, useState } from "react";
import { Kbd, answerButton, refuseRepeat } from "./answerParts";
import { assetUrl } from "./api";
import { DENSITIES, type Density } from "./CandidateGrid";
import { pairKey, type Seen } from "./duplicates";
import { CheckIcon } from "./icons";
import type { DuplicateChoice, DuplicatePair, DuplicateResult } from "./types";

export const CHOICES: { choice: DuplicateChoice; label: string; key: string; title: string }[] = [
  { choice: "same", label: "Same", key: "S", title: "The two photos are the same photo (S)" },
  { choice: "different", label: "Different", key: "D", title: "The two photos are different photos (D)" },
  { choice: "skip", label: "Skip", key: "K", title: "Leave this pair out, without saying which it is (K)" },
];

export const ANSWER_LABELS: Record<DuplicateChoice, string> = { same: "Same", different: "Different", skip: "Skipped" };

export const HOW_TO_ASK = "Same shot, even if edited?";

// The least width of a card at each size, which sets how many stand in a row.
export const CARD_WIDTHS: Record<Density, number> = { small: 300, medium: 400, large: 600 };

export function useStoredSize(key: string): [Density, (size: Density) => void] {
  const [size, setSize] = useState<Density>(() => {
    try {
      const stored = window.localStorage.getItem(key);
      return stored !== null && Object.hasOwn(DENSITIES, stored) ? (stored as Density) : "medium";
    } catch {
      // Storage the browser refuses leaves the default.
      return "medium";
    }
  });
  const keep = useCallback(
    (next: Density) => {
      setSize(next);
      try {
        window.localStorage.setItem(key, next);
      } catch {
        // The choice then lasts as long as the page.
      }
    },
    [key],
  );
  return [size, keep];
}

export function AnswerLine({ result, label, testId, className = "" }: { result: DuplicateResult; label: string; testId: string; className?: string }) {
  return (
    <div className={`flex flex-wrap gap-x-3 ${className}`} data-testid={testId}>
      <span className="font-semibold">
        {label}: {ANSWER_LABELS[result.answer]}
      </span>
      {result.category !== null && <span>Kind: {result.category}</span>}
      {Object.entries(result.verdicts ?? {}).map(([engine, verdict]) => (
        <span key={engine} className="tabular-nums">
          {engine} engine: {verdict.outcome}, score {verdict.score.toFixed(2)}
        </span>
      ))}
    </div>
  );
}

interface Props {
  pair: DuplicatePair;
  number: number;
  // The one card that Tab reaches.
  tabStop: boolean;
  // This pair's answered entry, and null while it waits.
  entry: Seen | null;
  // The answer on its way to the server, if one is.
  pending: DuplicateChoice | null;
  // Why the last answer was not stored.
  failure: string | null;
  gone: boolean;
  notice: string | null;
  // Whether both pictures have loaded.
  seen: boolean;
  onLoaded: (key: string, assetId: string) => void;
  onFocus: (key: string) => void;
  onAnswer: (pair: DuplicatePair, choice: DuplicateChoice, pointer: boolean) => void;
  onOpen: (pair: DuplicatePair) => void;
}

function Photo({ label, assetId, size, tabIndex, advice, onLoaded, onOpen }: { label: string; assetId: string; size: [number, number]; tabIndex: number; advice: string; onLoaded: () => void; onOpen: () => void }) {
  const [failed, setFailed] = useState(false);
  return (
    <figure className="min-w-0">
      {/* The message lies over the picture, so a failed load never moves a card. */}
      <div className="relative">
        <button
          type="button"
          tabIndex={tabIndex}
          aria-label={`Open ${label} in One at a time`}
          title="Open this pair in One at a time (Z)"
          onKeyDown={refuseRepeat}
          onClick={onOpen}
          className="relative block aspect-[4/3] w-full overflow-hidden rounded border border-line bg-raised focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
        >
          <img src={assetUrl(assetId)} alt={`${label} of the pair`} draggable={false} onLoad={onLoaded} onError={() => setFailed(true)} className="absolute inset-0 h-full w-full object-contain" />
        </button>
        {failed && (
          <p role="alert" className="pointer-events-none absolute inset-x-0 top-0 bg-bad-bg px-2 py-1 text-bad-fg">
            This picture could not be loaded.{advice}
          </p>
        )}
      </div>
      <figcaption className="text-muted tabular-nums">
        <span className="block">{label}</span>
        <span className="block" data-testid="pair-size">
          {size[0]} x {size[1]} pixels
        </span>
      </figcaption>
    </figure>
  );
}

export default function DuplicateCard({ pair, number, tabStop, entry, pending, failure, gone, notice, seen, onLoaded, onFocus, onAnswer, onOpen }: Props) {
  const key = pairKey(pair);
  const tabIndex = tabStop ? 0 : -1;
  const advice = entry === null || entry.result?.answer === "skip" ? " Skip the pair." : "";
  return (
    <div
      role="group"
      aria-label={`Pair ${number}`}
      data-card={key}
      tabIndex={tabIndex}
      onFocus={() => onFocus(key)}
      className="flex min-w-0 flex-col gap-2 rounded-lg border border-line bg-panel p-2 focus-within:border-accent focus-within:ring-2 focus-within:ring-accent focus:outline-none"
    >
      <div className="grid grid-cols-2 gap-2">
        <Photo label="Photo A" assetId={pair.first} size={pair.first_size} tabIndex={tabIndex} advice={advice} onLoaded={() => onLoaded(key, pair.first)} onOpen={() => onOpen(pair)} />
        <Photo label="Photo B" assetId={pair.second} size={pair.second_size} tabIndex={tabIndex} advice={advice} onLoaded={() => onLoaded(key, pair.second)} onOpen={() => onOpen(pair)} />
      </div>
      <div className="grid grid-cols-3 gap-1">
        {CHOICES.map(({ choice, label, key: letter, title }) => {
          const marked = entry?.result?.answer === choice;
          const waiting = choice !== "skip" && !seen && !marked;
          return (
            <button
              key={choice}
              type="button"
              tabIndex={tabIndex}
              className={`${answerButton} justify-center px-1`}
              aria-disabled={gone || pending !== null || waiting}
              aria-pressed={entry === null ? undefined : marked}
              aria-keyshortcuts={letter}
              title={gone ? "This pair is no longer proposed" : pending !== null ? "This pair's answer is being saved" : waiting ? "Wait for both pictures to load" : title}
              onKeyDown={refuseRepeat}
              onClick={(event) => onAnswer(pair, choice, event.detail > 0)}
            >
              {marked && <CheckIcon />}
              {label}
              <Kbd>{letter}</Kbd>
            </button>
          );
        })}
      </div>
      {/* A fixed height, so an answer never moves a card. */}
      <div aria-live="polite" className="h-28 overflow-y-auto leading-5" data-testid="card-status">
        {failure !== null && (
          <p role="alert" className="text-bad-fg">
            {failure}
          </p>
        )}
        {notice !== null && <p>{notice}</p>}
        {pending !== null && <p>Saving the answer {ANSWER_LABELS[pending]}...</p>}
        {entry?.result != null && <AnswerLine result={entry.result} label="Answer" testId="card-answer" />}
        {entry?.result != null && entry.revised && <p className="text-muted">This answer was changed, so the pair is left out of the export.</p>}
        {entry?.result != null && !entry.revised && entry.result.answer !== "skip" && <p className="text-muted">Changing this answer leaves the pair out of the export.</p>}
      </div>
    </div>
  );
}
