// A suspect's card, and the review model its keys and controls change: the picked and accepted turns.
import { memo } from "react";
import { immichLink, suspectImageUrl, suspectsUrl } from "./api";
import type { Density } from "./CandidateGrid";
import { CheckIcon } from "./icons";
import { plural, shortId } from "./merge";
import type { AssetEdit, FaceFilter, Suspect, SuspectQuery, SuspectSource, SuspectStatus, Turn } from "./types";

export const SUSPECTS_PAGE = 100;
export const TURNS: readonly Turn[] = [90, 180, 270];
// The angles a card draws its preview in, the current picture first, in the order of the keys 1 to 4.
export const ANGLES: readonly (0 | Turn)[] = [0, ...TURNS];
export const DEFAULT_SUSPECT_QUERY: SuspectQuery = { source: null, status: "pending", faces: "any" };

export const SOURCES: readonly SuspectSource[] = ["rotation", "duplicates", "clip", "import", "search", "flag"];
export const STATUSES: readonly SuspectStatus[] = ["pending", "dismissed", "fixed", "partner fixed"];

const sourceLabels: Record<SuspectSource, string> = { duplicates: "Duplicates", clip: "CLIP", rotation: "Rotation model", import: "Imported", search: "Search", flag: "Flagged" };
const statusLabels: Record<SuspectStatus, string> = { pending: "Pending", dismissed: "Dismissed", fixed: "Fixed", "partner fixed": "Partner fixed" };
export const FACE_FILTERS: { value: FaceFilter; label: string; title: string }[] = [
  { value: "any", label: "Any", title: "Show suspects whatever the number of faces on the photo" },
  { value: "at-most-one", label: "At most one", title: "Show only the suspects whose photo has one face or none" },
  { value: "none", label: "None", title: "Show only the suspects whose photo has no face" },
];

export const sourceLabel = (source: SuspectSource): string => sourceLabels[source];
export const statusLabel = (status: SuspectStatus): string => statusLabels[status];
export const sourceTitle = (source: SuspectSource): string => `Show only the suspects the ${sourceLabels[source].toLowerCase()} source found. This filters the view only.`;
export const statusTitle = (status: SuspectStatus): string => `Show only the ${statusLabels[status].toLowerCase()} suspects. This filters the view only.`;

// The key that picks an angle: 1 is the current picture, and 2 to 4 the turns.
export function angleForKey(key: string): 0 | Turn | null {
  const index = ["1", "2", "3", "4"].indexOf(key);
  return index < 0 ? null : ANGLES[index];
}

export const keyForAngle = (angle: 0 | Turn): string => String(ANGLES.indexOf(angle) + 1);

export function queryKey(query: SuspectQuery): string {
  return JSON.stringify([query.source, query.status, query.faces, query.compared === true]);
}

export const listingUrl = (query: SuspectQuery, offset: number, limit: number): string => `${suspectsUrl(query, offset, limit)}${query.compared === true ? "&compared=true" : ""}`;

export function describeEdit(edit: AssetEdit): string {
  const { action, parameters } = edit;
  if (action === "rotate" && typeof parameters.angle === "number") return `rotate ${parameters.angle}°`;
  if (action === "mirror" && typeof parameters.axis === "string") return `mirror ${parameters.axis}`;
  return action;
}

export const describeEdits = (edits: readonly AssetEdit[]): string => edits.map(describeEdit).join(", ");

export const formatConfidence = (confidence: number | null): string | null => (confidence === null ? null : confidence.toFixed(2));

// A turn can be picked and accepted only on a suspect showing pending.
// A fixed one already has its turn, a partner-fixed one is refused by the apply, and a dismissed one is restored first.
export const canTurn = (suspect: Suspect): boolean => suspect.status === "pending";

// One card's picked turn, and whether it is accepted, with the suspect as the card showed it.
// An accepted turn is always the one the card shows, since a new pick or a reset drops the acceptance.
// A turn of 0 is the pick of the current picture, which is never accepted, since accepting it dismisses the suspect.
export interface ReviewEntry {
  suspect: Suspect;
  turn: 0 | Turn;
  accepted: boolean;
  // Accepted by a bulk accept and not touched since, so the next bulk accept may drop it.
  bulk?: boolean;
  // Accepted and then taken back, which counts as no pick until the user picks again.
  takenBack?: boolean;
}

// An entry holding a turn to apply, which is the only kind that is ever accepted.
export type AcceptedEntry = ReviewEntry & { turn: Turn; accepted: true };

// The picked turns by asset, with the newest acceptance last.
export type Review = ReadonlyMap<string, ReviewEntry>;

export const EMPTY_REVIEW: Review = new Map();

// The angle a card shows: its picked turn, else its current picture.
export const shownAngle = (entry: ReviewEntry | undefined): 0 | Turn => entry?.turn ?? 0;

// The pick as the user sees it, which is none for a turn that was taken back.
export const shownPick = (entry: ReviewEntry | undefined): ReviewEntry | undefined => (entry?.takenBack === true ? undefined : entry);

// The turn picked or accepted on a pending photo, which D leaves alone.
export function heldTurn(suspect: Suspect, entry: ReviewEntry | undefined): { turn: Turn; accepted: boolean } | null {
  const held = shownPick(entry);
  return held === undefined || held.turn === 0 || !canTurn(suspect) ? null : { turn: held.turn, accepted: held.accepted };
}

export const heldTurnHint = ({ turn, accepted }: { turn: Turn; accepted: boolean }): string =>
  `Turn ${turn}° is ${accepted ? "accepted. Its button undoes it" : "picked. Enter accepts it"}, or pick 1.`;

// Picks a turn, or with 0 the current picture, dropping any acceptance either way.
// Picking the angle a card already shows keeps its acceptance, and makes a turn taken in bulk the user's own.
export function pick(review: Review, suspect: Suspect, angle: 0 | Turn): Review {
  if (!canTurn(suspect)) return review;
  const entry = review.get(suspect.asset_id);
  if (entry?.turn === angle) return entry.bulk === true || entry.takenBack === true ? new Map(review).set(suspect.asset_id, { ...entry, bulk: false, takenBack: false }) : review;
  return new Map(review).set(suspect.asset_id, { suspect, turn: angle, accepted: false });
}

// Accepts the picked turn, or un-accepts an accepted one.
// A card with no turn picked, or the current picture picked, cannot be accepted, since keeping it as is dismisses it.
export function toggleAccept(review: Review, suspect: Suspect): Review {
  const entry = shownPick(review.get(suspect.asset_id));
  if (entry === undefined || entry.turn === 0 || !canTurn(suspect)) return review;
  const next = new Map(review);
  // Accepting moves the entry last, so the accepted turns keep the order they were accepted in.
  next.delete(suspect.asset_id);
  next.set(suspect.asset_id, { suspect, turn: entry.turn, accepted: !entry.accepted, ...(entry.accepted && { takenBack: true }) });
  return next;
}

export function drop(review: Review, assetIds: readonly string[]): Review {
  if (!assetIds.some((id) => review.has(id))) return review;
  const next = new Map(review);
  for (const id of assetIds) next.delete(id);
  return next;
}

export function clearAccepted(review: Review): Review {
  return new Map([...review].filter(([, entry]) => !entry.accepted));
}

// Brings the picks in line with a fresh read of the queue.
// A suspect that no longer shows pending, or whose edits changed, loses its pick, since a turn is relative to the edits
// it was picked against.
export function reconcile(review: Review, suspects: readonly Suspect[]): Review {
  let next: Map<string, ReviewEntry> | null = null;
  for (const suspect of suspects) {
    const entry = review.get(suspect.asset_id);
    if (entry === undefined || entry.suspect === suspect) continue;
    next ??= new Map(review);
    if (!canTurn(suspect) || suspect.edits_fingerprint !== entry.suspect.edits_fingerprint) next.delete(suspect.asset_id);
    else next.set(suspect.asset_id, { ...entry, suspect });
  }
  return next ?? review;
}

// How many proposals a bulk accept passed over, by the first reason that held.
export interface BulkSkips {
  paired: number;
  changed: number;
  picked: number;
}

export interface BulkResult {
  review: Review;
  accepted: number;
  skipped: BulkSkips;
  // The photos whose turn the server passed over, once the turns are stored.
  passed?: string[];
}

// Accepts the proposed turn of each suspect a bulk accept may take.
// It never takes a copy in a duplicate pair, since nothing says which copy is wrong, nor a proposal whose edits are not
// known to be the current ones, nor one with no confidence.
// A card the user picked a turn on keeps that pick, accepted or not.
// The turns an earlier bulk accept took are dropped first, so a higher threshold narrows what is accepted.
export function acceptProposals(review: Review, suspects: readonly Suspect[]): BulkResult {
  const next = new Map([...reconcile(review, suspects)].filter(([, entry]) => entry.bulk !== true));
  const skipped: BulkSkips = { paired: 0, changed: 0, picked: 0 };
  let accepted = 0;
  for (const suspect of suspects) {
    if (!canTurn(suspect) || suspect.proposed_turn === null || suspect.confidence === null) continue;
    if (suspect.paired) skipped.paired += 1;
    else if (!suspect.proposal_current) skipped.changed += 1;
    else if (next.has(suspect.asset_id)) skipped.picked += 1;
    else {
      next.set(suspect.asset_id, { suspect, turn: suspect.proposed_turn, accepted: true, bulk: true });
      accepted += 1;
    }
  }
  return { review: next, accepted, skipped };
}

export const isAccepted = (entry: ReviewEntry): entry is AcceptedEntry => entry.accepted && entry.turn !== 0;

export const acceptedEntries = (review: Review): AcceptedEntry[] => [...review.values()].filter(isAccepted);

// What Accept does for a card, as its button label and the status line beside it.
export interface AcceptPlan {
  label: string;
  status: string;
  // The kind of action, which also says whether the button is pressed.
  kind: "none" | "keep" | "queue" | "queued" | "restore";
}

const dismissedStatus = (suspect: Suspect): string =>
  suspect.dismiss_answer === "upright" ? "Kept as is" : suspect.dismiss_answer === "unclear" ? "Can't tell" : "Dismissed";

// `queued` is the number of turns accepted on every card, this one included when it is accepted.
export function acceptPlan(suspect: Suspect, held: ReviewEntry | undefined, queued: number): AcceptPlan {
  const entry = shownPick(held);
  if (suspect.status === "dismissed") return { label: "Restore", status: dismissedStatus(suspect), kind: "restore" };
  if (entry === undefined) return { label: "Accept", status: "Pick the upright option", kind: "none" };
  if (entry.turn === 0) return { label: "Keep as is", status: "Keep as is: dismisses this suspect", kind: "keep" };
  if (entry.accepted) return { label: `Turn ${entry.turn}° queued`, status: `Turn ${entry.turn}° clockwise: queued for apply (${queued} queued)`, kind: "queued" };
  return { label: `Turn ${entry.turn}°`, status: `Turn ${entry.turn}° clockwise: Enter accepts it`, kind: "queue" };
}

// How a photo is named in text, by the tail of its id as the run's rows show it.
export const photoLabel = (suspect: Pick<Suspect, "asset_id">): string => `Photo ${shortId(suspect.asset_id)}`;

const detectorLabels: Record<string, string> = { clip: "CLIP", rotation: "Model" };
const detectorLabel = (detector: string): string => detectorLabels[detector] ?? detector;

// The turns a detector names beside the proposed one, each with what its mark says.
// A card with no proposed turn marks none, since a flag or an unpair cleared the proposal on purpose.
export function otherTurns(suspect: Suspect): Map<Turn, string> {
  const named = new Map<Turn, string[]>();
  for (const { detector, turn } of suspect.opinions) {
    if (suspect.proposed_turn === null || turn === 0 || turn === suspect.proposed_turn) continue;
    named.set(turn, [...(named.get(turn) ?? []), detectorLabel(detector)]);
  }
  return new Map([...named].map(([turn, names]) => [turn, `${names.join(" and ")} ${names.length === 1 ? "says" : "say"}`]));
}

export function describeSuspect(suspect: Suspect, entry: ReviewEntry | undefined): string {
  const parts = [photoLabel(suspect), `from ${sourceLabel(suspect.source).toLowerCase()}`];
  const confidence = formatConfidence(suspect.confidence);
  if (confidence !== null) parts.push(`confidence ${confidence}`);
  parts.push(suspect.proposed_turn === null ? "no proposed turn" : `proposed turn ${suspect.proposed_turn}°`);
  for (const [turn, says] of otherTurns(suspect)) parts.push(`${says} turn ${turn}°`);
  const held = shownPick(entry);
  if (held !== undefined) parts.push(held.turn === 0 ? "picked the current picture" : `${held.accepted ? "accepted" : "picked"} turn ${held.turn}°`);
  parts.push(plural(suspect.face_count, "face", "faces"));
  if (suspect.edits.length > 0) parts.push(`edits: ${describeEdits(suspect.edits)}`);
  if (suspect.status !== "pending") parts.push(statusLabel(suspect.status).toLowerCase());
  return parts.join(", ");
}

// The CSS rotation that draws the edited preview turned clockwise by `angle`.
export const rotation = (angle: 0 | Turn): string => `rotate(${angle}deg)`;

export const CARD_WIDTH = 296;
export const SUSPECT_SIZES: Record<Density, number> = { small: 224, medium: CARD_WIDTH, large: 474 };
export const CARD_PAD = 6;
export const TILE_GAP = 4;
export const CAPTION_HEIGHT = 92;

export const tileSize = (cardWidth: number): number => Math.floor((cardWidth - CARD_PAD * 2 - TILE_GAP) / 2);
// A card narrower than the usual one gives its buttons a second line.
const actionsHeight = (cardWidth: number): number => (cardWidth < CARD_WIDTH ? 24 : 0);
export const cardHeight = (cardWidth: number): number => CARD_PAD * 2 + tileSize(cardWidth) * 2 + TILE_GAP + CAPTION_HEIGHT + actionsHeight(cardWidth);

// Marks picture 1 as the photo as it is, in a corner no other mark of that picture takes.
export function CurrentMark() {
  return (
    <span data-testid="current-mark" className="absolute right-1 bottom-1 rounded bg-white px-1.5 py-px text-xs leading-4 font-semibold text-black ring-1 ring-black/60">
      Current
    </span>
  );
}

const small =
  "rounded px-1.5 py-0.5 text-xs font-medium whitespace-nowrap focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50";

interface Props {
  suspect: Suspect;
  index: number;
  width: number;
  entry: ReviewEntry | undefined;
  // The turns accepted on every card, for the status line.
  queued: number;
  focused: boolean;
  // Selected for "Apply N selected", the same way the workbench selects a candidate.
  selected: boolean;
  busy: boolean;
  externalUrl: string | null;
  // A click on the card's body toggles it, or with Shift selects a range to it.
  onSelect: (index: number, shift: boolean) => void;
  // Opens the compact confirmation for this card's accepted turn.
  onApplyCard: (suspect: Suspect) => void;
  onPick: (suspect: Suspect, angle: 0 | Turn) => void;
  // Accept does what the card's pick calls for: keeps it as is, queues the turn, un-accepts it, or restores a dismissed card.
  onAccept: (suspect: Suspect) => void;
  // Dismisses a pending card as a photo with no clear way up.
  onCannotTell: (suspect: Suspect) => void;
  // Opens the undo confirmation for a fixed card.
  onUndo: (suspect: Suspect) => void;
  onUnpair: (suspect: Suspect) => void;
  // Why no apply or undo can start while a run holds the slot, or null while it is free.
  runBlock: string | null;
  onFocus: (index: number) => void;
  onKey: (event: React.KeyboardEvent, index: number, suspect: Suspect) => void;
}

const acceptTitles: Record<AcceptPlan["kind"], string> = {
  none: "Pick the upright option first, with 1, 2, 3, or 4",
  keep: "Enter: keep this photo as is, which dismisses the suspect (D does too)",
  queue: "Enter: queue this turn for apply. Nothing is sent to Immich until you apply.",
  queued: "Enter: take this turn out of the queue",
  restore: "Enter: return this suspect to pending",
};

const acceptTitle = (plan: AcceptPlan): string => acceptTitles[plan.kind];

const PENDING_ONLY_TITLE = "Only a pending suspect can be turned";

export const SETTLING_TITLE = "A dismiss, restore, or unpair is still settling on this card";

export interface SuspectAction {
  label: string;
  title: string;
  disabled: boolean;
  run: () => void;
}

export interface SuspectActions {
  // Undo a fix, unpair a partner-fixed copy, or else accept the pick or restore.
  primary: SuspectAction & { kind: "undo" | "unpair" | "accept"; pressed?: boolean };
  // Apply an accepted turn on this photo alone.
  apply: SuspectAction | null;
  // Offered on a pending suspect, where a card with an accepted turn leaves it out for room.
  cannotTell: SuspectAction | null;
}

export interface SuspectHandlers {
  onAccept: (suspect: Suspect) => void;
  onApplyCard: (suspect: Suspect) => void;
  onCannotTell: (suspect: Suspect) => void;
  onUndo: (suspect: Suspect) => void;
  onUnpair: (suspect: Suspect) => void;
}

// What the buttons of a suspect are and when each works, for its card and for the one-at-a-time view alike.
export function suspectActions(suspect: Suspect, entry: ReviewEntry | undefined, queued: number, busy: boolean, runBlock: string | null, on: SuspectHandlers): SuspectActions {
  const plan = acceptPlan(suspect, entry, queued);
  const accepted = entry?.accepted === true;
  const turnable = canTurn(suspect) && !busy;
  const undo = suspect.undo;
  const primary: SuspectActions["primary"] =
    undo !== null
      ? {
          kind: "undo",
          label: "Undo fix",
          title: busy ? SETTLING_TITLE : runBlock ?? "Undo this fix in Immich, writing back the edits the photo had before it. The confirmation says whether dry run applies.",
          disabled: busy || runBlock !== null,
          run: () => on.onUndo(suspect),
        }
      : suspect.status === "partner fixed"
        ? { kind: "unpair", label: "Unpair", title: busy ? SETTLING_TITLE : "Clear the pair link, so this copy can be turned too", disabled: busy, run: () => on.onUnpair(suspect) }
        : {
            kind: "accept",
            label: plan.label,
            title: busy ? SETTLING_TITLE : plan.kind !== "restore" && !turnable ? PENDING_ONLY_TITLE : acceptTitle(plan),
            disabled: plan.kind === "restore" ? busy : !turnable || shownPick(entry) === undefined,
            pressed: plan.kind === "restore" ? undefined : accepted,
            run: () => on.onAccept(suspect),
          };
  return {
    primary,
    apply:
      accepted && undo === null
        ? {
            label: "Apply",
            title: busy ? SETTLING_TITLE : runBlock ?? `Apply this ${entry?.turn}° turn to this photo alone in Immich, after a short confirmation. The confirmation says whether dry run applies.`,
            disabled: busy || runBlock !== null,
            run: () => on.onApplyCard(suspect),
          }
        : null,
    cannotTell:
      undo === null && suspect.status === "pending"
        ? { label: "Can't tell", title: busy ? SETTLING_TITLE : "X: the photo has no clear way up, such as a floor or the sky.", disabled: busy, run: () => on.onCannotTell(suspect) }
        : null,
  };
}

// Moves focus back to the card after a click on one of its controls, so its keys keep working.
function refocus(event: React.MouseEvent<HTMLElement>): void {
  event.currentTarget.closest<HTMLElement>("[data-asset-id]")?.focus({ preventScroll: true });
}

const SuspectCard = memo(function SuspectCard(props: Props) {
  const { suspect, index, width, entry, focused, selected, busy, externalUrl } = props;
  const tile = tileSize(width);
  const shown = shownAngle(shownPick(entry));
  // A card whose dismiss or restore is still settling takes no turn.
  const turnable = canTurn(suspect) && !busy;
  const accepted = entry?.accepted === true;
  const confidence = formatConfidence(suspect.confidence);
  const link = immichLink(externalUrl, `/photos/${suspect.asset_id}`);
  const image = suspectImageUrl(suspect);
  const plan = acceptPlan(suspect, entry, props.queued);
  const undo = suspect.undo;
  const { primary, apply, cannotTell } = suspectActions(suspect, entry, props.queued, busy, props.runBlock, props);
  const others = otherTurns(suspect);
  // A control past the card itself, so the Tab key reaches it from the focused card.
  const reachable = focused ? 0 : -1;
  return (
    <div
      role="gridcell"
      tabIndex={focused ? 0 : -1}
      data-index={index}
      data-asset-id={suspect.asset_id}
      data-status={suspect.status}
      data-shown-turn={shown}
      data-accepted={accepted}
      data-selected={selected}
      aria-selected={selected}
      aria-label={describeSuspect(suspect, entry)}
      aria-keyshortcuts="1 2 3 4 Enter D X Space"
      onFocus={(event) => {
        if (event.target === event.currentTarget) props.onFocus(index);
      }}
      onClick={(event) => {
        // A tile or a button inside the card does its own work.
        if (event.target instanceof Element && event.target.closest("button, a") !== null) return;
        props.onSelect(index, event.shiftKey);
      }}
      onKeyDown={(event) => {
        // Enter or Space on a button inside the card presses that button rather than accepting the card.
        if (event.target !== event.currentTarget && (event.key === "Enter" || event.key === " ")) return;
        props.onKey(event, index, suspect);
      }}
      className={`relative shrink-0 rounded-lg outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-surface ${
        selected ? "bg-raised" : "bg-panel"
      } ${accepted || selected ? "ring-[3px] ring-accent" : "ring-1 ring-line"}`}
      style={{ width, height: cardHeight(width), padding: CARD_PAD }}
    >
      {selected && (
        <span data-testid="selected-mark" className="pointer-events-none absolute -top-1.5 -right-1.5 z-10 rounded-full bg-accent p-1 text-on-accent">
          <CheckIcon />
        </span>
      )}
      <div className="grid grid-cols-2" style={{ gap: TILE_GAP }}>
        {ANGLES.map((angle) => {
          const current = shownPick(entry) !== undefined && angle === shown;
          const proposed = angle !== 0 && angle === suspect.proposed_turn;
          const other = angle === 0 ? undefined : others.get(angle);
          return (
            <button
              key={angle}
              type="button"
              tabIndex={-1}
              disabled={busy || !turnable}
              aria-pressed={current}
              aria-label={angle === 0 ? "Current picture (key 1)" : `Turn ${angle}° clockwise (key ${keyForAngle(angle)})`}
              title={busy ? SETTLING_TITLE : !turnable ? PENDING_ONLY_TITLE : angle === 0 ? "1: the current picture" : `${keyForAngle(angle)}: turn ${angle}° clockwise`}
              onClick={(event) => {
                props.onPick(suspect, angle);
                refocus(event);
              }}
              className={`relative block overflow-hidden rounded bg-raised focus-visible:outline-none disabled:cursor-default ${angle === 0 ? "" : "disabled:opacity-50"} ${
                current ? "ring-[3px] ring-accent ring-inset" : turnable ? "hover:ring-2 hover:ring-line hover:ring-inset" : ""
              }`}
              style={{ width: tile, height: tile }}
            >
              <img
                src={image}
                alt=""
                decoding="async"
                draggable={false}
                className="pointer-events-none block h-full w-full object-contain"
                style={{ transform: rotation(angle) }}
              />
              <span className="absolute top-1 left-1 rounded bg-black/75 px-1.5 py-px text-xs leading-4 font-semibold text-white tabular-nums">
                {keyForAngle(angle)}
                <span className="font-normal"> {angle === 0 ? "as is" : `${angle}°`}</span>
              </span>
              {angle === 0 && <CurrentMark />}
              {proposed && (
                <span data-testid="proposed-mark" className="absolute right-1 bottom-1 rounded bg-accent px-1.5 py-px text-xs leading-4 font-semibold text-on-accent">
                  Proposed
                </span>
              )}
              {other !== undefined && (
                <span data-testid="other-mark" className="absolute right-1 bottom-1 rounded border border-accent bg-black/75 px-1.5 text-xs leading-4 font-semibold text-white">
                  {other}
                </span>
              )}
            </button>
          );
        })}
      </div>
      <div className="mt-1.5 flex flex-col gap-1 text-xs leading-4" style={{ height: CAPTION_HEIGHT + actionsHeight(width) - 6 }}>
        <div className="flex items-center justify-between gap-2">
          <span className="truncate">
            <span className="font-semibold">{sourceLabel(suspect.source)}</span>
            {confidence !== null && <span className="text-muted tabular-nums"> {confidence}</span>}
            {suspect.paired && <span className="text-muted"> pair</span>}
          </span>
          <span className="shrink-0 text-muted tabular-nums">{plural(suspect.face_count, "face", "faces")}</span>
        </div>
        <div className="flex items-center gap-2 truncate text-muted">
          {suspect.status !== "pending" && (
            <span data-testid="suspect-status" className="shrink-0 rounded bg-warn-bg px-1.5 font-medium text-warn-fg">
              {statusLabel(suspect.status)}
            </span>
          )}
          <span className="truncate" title={suspect.edits.length > 0 ? describeEdits(suspect.edits) : undefined}>
            {suspect.edits.length > 0 ? `Edits: ${describeEdits(suspect.edits)}` : "No edits"}
          </span>
        </div>
        {undo === null && (suspect.status === "pending" || suspect.status === "dismissed") && (
          <div data-testid="accept-status" className="truncate text-muted" title={plan.status}>
            {plan.status}
          </div>
        )}
        <div data-testid="card-actions" className={`mt-auto flex items-center gap-1 ${width < CARD_WIDTH ? "flex-wrap" : ""}`}>
          <button
            type="button"
            tabIndex={primary.kind === "accept" ? -1 : reachable}
            aria-pressed={primary.pressed}
            disabled={primary.disabled}
            title={primary.title}
            onClick={(event) => {
              // An undo opens a confirmation, which takes the focus itself.
              if (primary.kind === "unpair") refocus(event);
              primary.run();
              if (primary.kind === "accept") refocus(event);
            }}
            className={`${small} inline-flex items-center gap-1 ${primary.kind === "accept" && accepted ? "bg-accent text-on-accent" : "bg-raised text-fg hover:bg-line"}`}
          >
            {primary.kind === "accept" && accepted && <CheckIcon />}
            {primary.label}
          </button>
          {apply !== null && (
            <button
              type="button"
              tabIndex={reachable}
              disabled={apply.disabled}
              aria-label="Apply this turn"
              title={apply.title}
              onClick={(event) => {
                apply.run();
                refocus(event);
              }}
              className={`${small} bg-raised text-fg hover:bg-line`}
            >
              {apply.label}
            </button>
          )}
          {cannotTell !== null && !accepted && (
            <button
              type="button"
              tabIndex={reachable}
              disabled={cannotTell.disabled}
              title={cannotTell.title}
              onClick={(event) => {
                cannotTell.run();
                refocus(event);
              }}
              className={`${small} text-muted hover:bg-raised hover:text-fg`}
            >
              {cannotTell.label}
            </button>
          )}
          {link !== null && (
            <a
              href={link}
              target="_blank"
              rel="noreferrer"
              tabIndex={-1}
              title="Open this photo in Immich, in a new tab"
              className="ml-auto rounded text-xs font-medium whitespace-nowrap text-accent hover:underline focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
            >
              Open in Immich
            </a>
          )}
        </div>
      </div>
    </div>
  );
});

export default SuspectCard;
