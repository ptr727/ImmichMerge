import { useEffect, useState } from "react";
import { getJson, suspectsUrl } from "./api";
import { formatCount } from "./merge";
import { QUEUE_LABELS } from "./pipeline";
import SetupList, { FixLink } from "./SetupList";
import type { Pipeline, PipelineStep, StepState, SuspectsPage } from "./types";
import { PageColumn } from "./ui";
import { usePolled } from "./usePolled";

const STEP_BADGES: Record<StepState, { word: string; color: string }> = {
  ready: { word: "Ready", color: "bg-ok-bg text-ok-fg" },
  attention: { word: "Needs attention", color: "bg-warn-bg text-warn-fg" },
  busy: { word: "Busy", color: "bg-warn-bg text-warn-fg" },
  unknown: { word: "Unknown", color: "bg-raised" },
  not_built: { word: "Not built yet", color: "bg-raised text-muted" },
};

const linkClass = "text-accent underline focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none";

function Queues({ pipeline }: { pipeline: Pipeline }) {
  if (pipeline.queues === null || pipeline.queues.length === 0) return null;
  return (
    <table className="tabular-nums [&_td]:pl-4 [&_thead_th+th]:pl-4 sm:[&_td]:pl-8 sm:[&_thead_th+th]:pl-8" aria-label="Job queues">
      <thead className="text-left text-xs text-muted">
        <tr>
          <th className="font-medium">Queue</th>
          <th className="text-right font-medium">Active</th>
          <th className="text-right font-medium">Waiting</th>
          <th className="text-right font-medium">Paused</th>
        </tr>
      </thead>
      <tbody>
        {pipeline.queues.map((queue) => {
          const label = QUEUE_LABELS[queue.name] ?? queue.name;
          return (
            <tr key={queue.name} data-queue={queue.name} data-busy={queue.busy}>
              <th scope="row" className="text-left font-normal">
                {pipeline.queues_url === null ? (
                  label
                ) : (
                  <a href={pipeline.queues_url} target="_blank" rel="noreferrer" title="Open Immich's job queues" className={linkClass}>
                    {label}
                  </a>
                )}
                {queue.paused && <span className="ml-2 text-xs text-muted">(queue paused)</span>}
              </th>
              <td className="text-right">{formatCount(queue.active)}</td>
              <td className="text-right">{formatCount(queue.waiting)}</td>
              <td className="text-right">{formatCount(queue.held)}</td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

const EVERY_SUSPECT = { source: null, status: null, faces: "any" } as const;

// Whether no scan has put a photo in the queue, when a link to the Orientation tab also opens the Find photos panel.
export function useNothingFound(): boolean {
  const [nothingFound, setNothingFound] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    getJson<SuspectsPage>(suspectsUrl(EVERY_SUSPECT, 0, 1), controller.signal).then(
      (page) => setNothingFound(Object.values(page.counts.source).every((count) => count === 0)),
      // The plain link stays when the queue cannot be read.
      () => {},
    );
    return () => controller.abort();
  }, []);
  return nothingFound;
}

function OrientationLink({ link }: { link: NonNullable<PipelineStep["link"]> }) {
  const nothingFound = useNothingFound();
  return <FixLink link={nothingFound ? { ...link, href: `${link.href}?find` } : link} />;
}

function Step({ step, number, pipeline }: { step: PipelineStep; number: number; pipeline: Pipeline }) {
  const badge = STEP_BADGES[step.state];
  const open = step.id === "setup" ? pipeline.checks.filter((check) => check.state === "fail" || check.state === "unknown") : [];
  return (
    <li data-step={step.id} data-state={step.state} className="space-y-2 rounded-lg border border-line bg-panel p-4 text-sm">
      <div className="flex flex-wrap items-center gap-3">
        <h3 className="text-lg font-semibold">
          {number}. {step.title}
        </h3>
        <span className={`rounded px-2 py-0.5 text-xs font-medium ${badge.color}`}>{badge.word}</span>
      </div>
      <p className="text-muted">{step.detail}</p>
      {step.work !== null && <p data-testid="step-work">{step.work}</p>}
      {step.id === "jobs" && <Queues pipeline={pipeline} />}
      {step.link !== null && (
        <p>{step.id === "orientation" ? <OrientationLink link={step.link} /> : <FixLink link={step.link} />}</p>
      )}
      {open.length > 0 && <SetupList checks={open} />}
    </li>
  );
}

export default function PipelinePage() {
  const { data, error } = usePolled<Pipeline>("/api/pipeline");
  return (
    <PageColumn title="Pipeline" testId="pipeline-page">
      {error !== null && (
        <div role="alert" className="mb-4 rounded border border-bad-fg bg-bad-bg p-3 text-sm text-bad-fg">
          {error}
        </div>
      )}
      {data === null ? (
        error === null && <p>Loading...</p>
      ) : (
        <ol className="space-y-3">
          {data.steps.map((step, index) => (
            <Step key={step.id} step={step} number={index + 1} pipeline={data} />
          ))}
        </ol>
      )}
    </PageColumn>
  );
}
