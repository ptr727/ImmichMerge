import type { CheckState, Pipeline, PipelineCheck, StepId } from "./types";

const CHECK_ORDER: Record<CheckState, number> = { fail: 0, unknown: 1, later: 2, pass: 3 };

export function sortedChecks(checks: readonly PipelineCheck[]): PipelineCheck[] {
  return [...checks].sort((a, b) => CHECK_ORDER[a.state] - CHECK_ORDER[b.state]);
}

/** The permissions the key lacks, those a page cannot work without first, or null where they were not read. */
export function missingPermissions(checks: readonly PipelineCheck[]): string[] | null {
  if (checks.some((check) => check.key.startsWith("permissions_") && check.state === "unknown")) return null;
  const required = checks.filter((check) => check.required_by.length > 0);
  const optional = checks.filter((check) => check.required_by.length === 0);
  return [...new Set([...required, ...optional].flatMap((check) => check.missing))];
}

export const QUEUE_LABELS: Record<string, string> = {
  thumbnailGeneration: "Thumbnails",
  metadataExtraction: "Metadata",
  smartSearch: "Smart search",
  faceDetection: "Face detection",
  facialRecognition: "Facial recognition",
  duplicateDetection: "Duplicate detection",
};

/**
 * A sentence naming the earliest step before `step` that is not ready, or null.
 * Only a failed setup item the step cannot work without and a busy queue count, since nothing else stops the page's job.
 */
export function blockerFor(pipeline: Pipeline, step: StepId): string | null {
  const failed = pipeline.checks.filter((check) => check.state === "fail" && check.required_by.includes(step));
  if (failed.length > 0) {
    const more = failed.length > 1 ? ` and ${failed.length - 1} more` : "";
    return `Step 1, Check setup, is not ready: ${failed[0].title} failed${more}.`;
  }
  const busy = (pipeline.queues ?? []).filter((queue) => queue.busy);
  if (busy.length > 0) {
    const names = busy.map((queue) => QUEUE_LABELS[queue.name] ?? queue.name).join(", ");
    return `Step 2, Wait for Immich's jobs, is not ready: ${names} still ${busy.length > 1 ? "have" : "has"} work.`;
  }
  return null;
}
