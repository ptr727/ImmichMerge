// The Orientation tab's bulk accept: the CLIP scan's proposed turns at or above a threshold the user sets
// (ARCHITECTURE.md section 14, Review).
import { useEffect, useRef, useState } from "react";
import { getJson, isAbort, messageOf, suspectsUrl } from "./api";
import Busy from "./Busy";
import Modal, { buttonClass, primaryClass } from "./Modal";
import { FACE_FILTERS, acceptProposals, formatConfidence, type BulkResult, type BulkSkips, type Review } from "./SuspectCard";
import type { FaceFilter, Suspect, SuspectSource, SuspectsPage } from "./types";

// The most suspects one listing answer holds.
export const BULK_PAGE = 500;
// The one source whose turns can be taken in bulk. A duplicate's turn depends on its partner, an imported row has no
// record of the edits it was proposed against, and the rest propose none.
export const BULK_SOURCE: SuspectSource = "clip";

// The confidence a threshold field holds, or null where it is not a number from 0 to 1.
export function parseThreshold(text: string): number | null {
  const value = Number(text);
  return text.trim() !== "" && value >= 0 && value <= 1 ? value : null;
}

// Reads the pending CLIP suspects at or above the threshold, each once, though a scan may shift the pages meanwhile.
// The route sorts a source by confidence, with none last, so the first suspect below the threshold ends the read.
// The threshold is held against the rounded confidence each card shows.
export async function readProposals(faces: FaceFilter, threshold: number, signal: AbortSignal): Promise<Suspect[]> {
  const found = new Map<string, Suspect>();
  for (let offset = 0; ; offset += BULK_PAGE) {
    const page = await getJson<SuspectsPage>(suspectsUrl({ source: BULK_SOURCE, status: "pending", faces }, offset, BULK_PAGE), signal);
    for (const suspect of page.suspects) {
      if (suspect.confidence === null || Number(formatConfidence(suspect.confidence)) < threshold) return [...found.values()];
      found.set(suspect.asset_id, suspect);
    }
    if (page.suspects.length < BULK_PAGE) return [...found.values()];
  }
}

// A confidence as the percentage the confirm button names, such as 85% for 0.85.
export const formatPercent = (confidence: number): string => `${Math.round(confidence * 10000) / 100}%`;

export function skipNote(skipped: BulkSkips): string {
  const parts = [
    skipped.paired > 0 ? `${skipped.paired} in a duplicate pair` : null,
    skipped.changed > 0 ? `${skipped.changed} not known to match the photo's current edits` : null,
    skipped.picked > 0 ? `${skipped.picked} you already picked an option on` : null,
  ].filter((part) => part !== null);
  return parts.length === 0 ? "" : ` Skipped ${parts.join(", ")}.`;
}

interface Props {
  faces: FaceFilter;
  // The threshold field's own text, which the tab keeps.
  threshold: string;
  onThreshold: (text: string) => void;
  // The picks as they are when the read ends, which the bulk accept never overrides.
  review: () => Review;
  // Called with every result, one that accepted nothing included, since it still drops an earlier bulk accept's turns.
  // The dialog waits for it, and shows why where it fails.
  onResult: (result: BulkResult) => Promise<void> | void;
  onClose: () => void;
}

export default function BulkAccept({ faces, threshold, onThreshold, review, onResult, onClose }: Props) {
  const [reading, setReading] = useState(false);
  const [note, setNote] = useState<{ text: string; failed: boolean } | null>(null);
  const controller = useRef<AbortController | null>(null);
  useEffect(() => () => controller.current?.abort(), []);
  const minimum = parseThreshold(threshold);

  const accept = async (least: number) => {
    const read = new AbortController();
    controller.current = read;
    setReading(true);
    setNote(null);
    let failure = "The proposals could not be read";
    try {
      const suspects = await readProposals(faces, least, read.signal);
      if (read.signal.aborted) return;
      const result = acceptProposals(review(), suspects);
      failure = "The turns could not be accepted";
      await onResult(result);
      if (result.accepted === 0) setNote({ text: `No turn was accepted at ${least} or above.${skipNote(result.skipped)}`, failed: false });
    } catch (error) {
      if (!isAbort(error)) setNote({ text: `${failure}: ${messageOf(error)}`, failed: true });
    } finally {
      setReading(false);
    }
  };

  return (
    <Modal
      title="Accept all proposed turns at or above a confidence"
      onEscape={onClose}
      footer={
        <>
          <button type="button" className={buttonClass} title="Close this dialog without accepting any turn (Esc)" onClick={onClose}>
            Cancel
          </button>
          <button
            type="button"
            className={primaryClass}
            disabled={reading || minimum === null}
            title={
              reading
                ? "The proposals are being read"
                : minimum === null
                  ? "Set a confidence from 0 to 1 first"
                  : "Add these turns to the accepted ones. Nothing is sent to Immich until you apply them."
            }
            onClick={() => minimum !== null && void accept(minimum)}
          >
            {minimum === null ? "Accept all proposed turns at or above a confidence" : `Accept all proposed turns at or above ${formatPercent(minimum)}`}
          </button>
        </>
      }
    >
      <p>
        Accepts the proposed turn of every pending CLIP suspect at or above the confidence you set. The turns join the accepted ones, and nothing is sent to Immich until you apply
        them from the Orientation tab, all at once or a card at a time.
      </p>
      {faces !== "any" && (
        <p data-testid="bulk-faces">
          Only photos the Faces filter shows are accepted: <span className="font-semibold">{FACE_FILTERS.find((filter) => filter.value === faces)?.label.toLowerCase()}</span>.
        </p>
      )}
      <p className="text-muted">
        It skips a photo in a duplicate pair, a proposal with no confidence, a proposal not known to match the photo's current edits, and a card you already picked an option on. Those stay
        for you to review one by one. Running it again replaces the turns it accepted before. To keep a photo out, pick its current picture with 1 or keep it as is.
      </p>
      <label className="flex flex-wrap items-center gap-2">
        <span className="text-muted">Lowest confidence</span>
        <input
          type="number"
          min={0}
          max={1}
          step={0.01}
          value={threshold}
          disabled={reading}
          title={reading ? "The proposals are being read, so the confidence cannot be changed yet" : "The lowest CLIP confidence, from 0 to 1, whose proposed turn is accepted"}
          aria-describedby="bulk-threshold-range"
          onChange={(event) => onThreshold(event.target.value)}
          className="h-8 w-24 rounded border border-line bg-surface px-2 text-sm tabular-nums focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
        />
        <span id="bulk-threshold-range" className="text-xs text-muted">0 to 1</span>
      </label>
      <p className="text-xs text-muted">
        On the one library the detector was measured on, no wrong proposal scored above 0.85, and nine in ten correct ones scored about 0.94 or more. Yours may differ.
      </p>
      {reading && <Busy label="Reading the proposals" onCancel={() => controller.current?.abort()} cancelTitle="Stop reading the proposals. Nothing is changed." />}
      {note !== null && (
        <p role={note.failed ? "alert" : "status"} data-testid="bulk-note" className={note.failed ? "text-bad-fg" : "text-muted"}>
          {note.text}
        </p>
      )}
    </Modal>
  );
}
