import { useLayoutEffect, type ReactNode } from "react";
import { linkClass } from "./controls";
import { CheckIcon } from "./icons";
import Modal, { buttonClass } from "./Modal";
import { useNothingFound } from "./PipelinePage";
import type { MergeRun, Pipeline, Status, StepId } from "./types";
import { usePolled } from "./usePolled";

// Null while a step's read has not answered or failed.
type Done = boolean | null;

const merged = (run: MergeRun) => run.done.people_merged + run.done.faces_assigned > 0;
const mergedLive = (run: MergeRun) => run.mode === "live" && merged(run);
const simulated = (run: MergeRun) => run.mode === "dry_run" && merged(run);

// The most runs the history route answers at once.
const HISTORY_LIMIT = 500;

// A full answer leaves older runs unread, which may hold what none of these do.
const foundIn = (runs: MergeRun[], wanted: (run: MergeRun) => boolean): Done => (runs.some(wanted) ? true : runs.length >= HISTORY_LIMIT ? null : false);

// A live merge leaves no simulation to ask for.
const simulatedDone = (runs: MergeRun[]): Done => (!runs.some(simulated) && runs.some(mergedLive) ? null : foundIn(runs, simulated));

function Mark({ done }: { done: Done }) {
  if (done === null) return null;
  return done ? (
    <span className="flex items-center gap-1 rounded bg-ok-bg px-2 py-0.5 text-xs font-medium text-ok-fg">
      <CheckIcon />
      Done
    </span>
  ) : (
    <span className="rounded bg-raised px-2 py-0.5 text-xs font-medium text-muted">Not done yet</span>
  );
}

interface StepProps {
  number: number;
  title: string;
  done?: Done;
  href: string;
  link: string;
  onLeave: () => void;
  children: ReactNode;
}

function Step({ number, title, done = null, href, link, onLeave, children }: StepProps) {
  return (
    <li data-guide-step={number} className="space-y-1">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="font-semibold">
          {number}. {title}
        </h3>
        <Mark done={done} />
      </div>
      {children}
      <p>
        <a href={href} className={linkClass} onClick={onLeave}>
          {link}
        </a>
      </p>
    </li>
  );
}

const stepOf = (pipeline: Pipeline | null, id: StepId) => pipeline?.steps.find((step) => step.id === id);

interface Props {
  // Null while the status has not answered or its last read failed.
  status: Status | null;
  onClose: () => void;
}

export default function GuideDialog({ status, onClose }: Props) {
  const pipeline = usePolled<Pipeline>("/api/pipeline");
  const merges = usePolled<MergeRun[]>(`/api/merges?limit=${HISTORY_LIMIT}`);
  const nothingFound = useNothingFound();
  const steps = pipeline.error === null ? pipeline.data : null;
  const runs = merges.error === null && Array.isArray(merges.data) ? merges.data : null;
  const setup = stepOf(steps, "setup");
  const work = stepOf(steps, "orientation")?.work ?? null;

  // The page behind listens for keys on the window, which must not act on one pressed over this dialog.
  useLayoutEffect(() => {
    const keep = (event: KeyboardEvent) => event.stopPropagation();
    document.addEventListener("keydown", keep);
    return () => document.removeEventListener("keydown", keep);
  }, []);

  return (
    <Modal
      title="Getting started"
      onEscape={onClose}
      footer={
        <button type="button" className={buttonClass} onClick={onClose}>
          Close
        </button>
      }
    >
      <p>
        ImmichMerge starts in dry run and changes nothing in Immich until you turn dry run off, except through <strong>Grant missing permissions</strong> and the Settings page.
      </p>
      <p>An undo recreates the people a live merge deleted, under new ids, so old links and shares do not follow. Faces you since moved or deleted are not put back.</p>
      <ol className="space-y-4">
        <Step number={1} title="Check the setup" done={setup === undefined ? null : setup.state === "ready"} href="#/" link="Open Pipeline" onLeave={onClose}>
          <p className="text-muted">Under Check setup, fix each item marked Fail.</p>
        </Step>
        <Step number={2} title="Simulate a first merge" done={runs === null ? null : simulatedDone(runs)} href="#/workbench" link="Open Workbench" onLeave={onClose}>
          <p className="text-muted">Press a person's card and each candidate that is the same person. Then press Merge, choose Simulate merge, and read the Merge report.</p>
        </Step>
        <Step number={3} title="Turn sideways photos upright" href={nothingFound ? "#/orientation?find" : "#/orientation"} link="Open Orientation" onLeave={onClose}>
          <p className="text-muted">A face from a sideways photo can be grouped with the wrong person. Under Find photos, press Start rotation scan unless it is running.</p>
          {work !== null && <p data-testid="guide-work">{work}</p>}
        </Step>
        <Step number={4} title="Turn dry run off" done={status === null ? null : !status.settings.dry_run} href="#/settings" link="Open Settings" onLeave={onClose}>
          <p className="text-muted">Do this once the simulated merges look right. Then apply your accepted turns, and have Immich detect faces again on those photos.</p>
        </Step>
        <Step number={5} title="Merge for real" done={runs === null ? null : foundIn(runs, mergedLive)} href="#/workbench" link="Open Workbench" onLeave={onClose}>
          <p className="text-muted">Merge again, which now changes Immich.</p>
        </Step>
      </ol>
      <p>
        <strong>Groups</strong> finds unnamed people who look alike, merges them, and can name or hide the result.
      </p>
      <p>
        <strong>Duplicates</strong> records which photos are copies and changes nothing in Immich.
      </p>
    </Modal>
  );
}
