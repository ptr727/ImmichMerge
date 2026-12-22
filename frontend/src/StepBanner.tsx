import { WarnIcon } from "./icons";
import { blockerFor } from "./pipeline";
import type { Pipeline, StepId } from "./types";
import { usePolled } from "./usePolled";

export default function StepBanner({ step }: { step: StepId }) {
  const { data, error } = usePolled<Pipeline>("/api/pipeline?work=false");
  // A stale or missing document says nothing about the setup now, so no banner is better than a wrong one.
  const blocker = data === null || error !== null ? null : blockerFor(data, step);
  if (blocker === null) return null;
  return (
    <div role="status" data-testid="step-banner" className="flex shrink-0 items-center gap-2 border-b border-line bg-warn-bg px-4 py-1 text-sm text-warn-fg">
      <WarnIcon className="h-4 w-4 shrink-0" />
      <span className="truncate" title={blocker.text}>
        {blocker.text}
      </span>
      <a href="#/" title="Open the pipeline page" className="shrink-0 font-medium underline focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none">
        Open Pipeline
      </a>
    </div>
  );
}
