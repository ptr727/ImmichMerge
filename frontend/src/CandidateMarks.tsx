import { CloseToOtherIcon, HiddenIcon, LooseIcon, WarnIcon } from "./icons";
import type { Candidate } from "./types";

// The marks a candidate carries on its card and on the merge contact sheet.
export default function CandidateMarks({ candidate }: { candidate: Candidate }) {
  return (
    <span className="flex gap-1">
      {candidate.kind === "face" && (
        <span title="Loose face" className="rounded bg-black/75 p-0.5 text-white">
          <LooseIcon />
        </span>
      )}
      {candidate.is_hidden && (
        <span title="Hidden in Immich" className="rounded bg-black/75 p-0.5 text-white">
          <HiddenIcon />
        </span>
      )}
      {candidate.co_occurrence > 0 && (
        <span
          title="Shares a photo with the anchor"
          className="flex items-center gap-0.5 rounded bg-black/75 px-1 py-0.5 text-[11px] leading-none font-bold text-amber-300"
        >
          <WarnIcon />
          {candidate.co_occurrence}
        </span>
      )}
      {candidate.also_close_to !== null && (
        <span
          title={`Also close to ${candidate.also_close_to.name}: ${candidate.also_close_to.distance.toFixed(2)}, against ${candidate.best_distance.toFixed(2)} to the anchor`}
          className="rounded bg-black/75 p-0.5 text-sky-300"
        >
          <CloseToOtherIcon />
        </span>
      )}
    </span>
  );
}
