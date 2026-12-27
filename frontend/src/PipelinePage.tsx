import { formatCount } from "./merge";
import { QUEUE_LABELS } from "./pipeline";
import SetupList, { FixLink } from "./SetupList";
import type { Pipeline, PipelineStep, StepState } from "./types";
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
    <table className="w-full tabular-nums" aria-label="Job queues">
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

function Step({ step, number, pipeline }: { step: PipelineStep; number: number; pipeline: Pipeline }) {
  const badge = STEP_BADGES[step.state];
  const open = step.id === "setup" ? pipeline.checks.filter((check) => check.state === "fail" || check.state === "unknown") : [];
  return (
    <li data-step={step.id} data-state={step.state} className={`space-y-2 rounded-lg border border-line bg-panel p-4 text-sm ${step.id === "setup" ? "lg:row-span-5" : ""}`}>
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
        <p>
          <FixLink link={step.link} />
        </p>
      )}
      {open.length > 0 && <SetupList checks={open} />}
    </li>
  );
}

export default function PipelinePage() {
  const { data, error } = usePolled<Pipeline>("/api/pipeline");
  return (
    <div className="h-full overflow-y-auto p-6" data-testid="pipeline-page">
      <h2 className="mb-4 text-2xl font-bold">Pipeline</h2>
      {error !== null && (
        <div role="alert" className="mb-4 rounded border border-bad-fg bg-bad-bg p-3 text-sm text-bad-fg">
          {error}
        </div>
      )}
      {data === null ? (
        error === null && <p>Loading...</p>
      ) : (
        // The last row takes the setup card's extra height, so the steps beside it stay together.
        <ol className="grid max-w-7xl items-start gap-3 lg:grid-cols-2 lg:[grid-template-rows:repeat(4,auto)_1fr]">
          {data.steps.map((step, index) => (
            <Step key={step.id} step={step} number={index + 1} pipeline={data} />
          ))}
        </ol>
      )}
    </div>
  );
}
