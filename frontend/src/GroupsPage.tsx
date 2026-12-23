import { useEffect, useState } from "react";
import { faceUrl, isAbort, isNotFound, messageOf, readGroups, readGroupingStatus, startGrouping, stopGrouping } from "./api";
import GroupView from "./GroupView";
import { DEFAULT_GROUP_CAP, MAX_GROUP_CAP, MIN_GROUP_CAP, groupSummary, groupTarget, groupingPhase, groupingProgress } from "./groups";
import { clearJsonCache, useStore, type RefreshResult } from "./hooks";
import MergeBanner from "./MergeBanner";
import MergeDialog from "./MergeDialog";
import { formatCount, plural } from "./merge";
import { buttonClass } from "./Modal";
import StorePanel from "./StorePanel";
import type { Candidate, GroupingResult, GroupingStatus, MergeRun, PersonGroup, Status } from "./types";
import { useScanPoll } from "./useScanPoll";

const SHOWN_STEP = 100;
const NO_LOOKUP: ReadonlyMap<string, Candidate> = new Map();
const GROUP_GONE = "That group is no longer among the groups, which were found again since this list was read. The list now shows the current groups.";
const OUT_OF_DATE = "The groups are out of date, because the library changed since they were found, for example after a merge.";

interface Answer {
  key: string;
  result: GroupingResult | null;
  stale: boolean;
  error: string | null;
}

// What outlives the store reloading, which swaps the page for the store panel.
export interface Memory {
  cap: number | null;
  banner: MergeRun | null;
  version: number;
}

interface GroupsProps {
  status: Status | null;
  refresh: () => Promise<RefreshResult>;
  memory: Memory;
  change: (update: (previous: Memory) => Memory) => void;
}

function Groups({ status, refresh, memory, change }: GroupsProps) {
  const [chosenCap, setChosenCap] = useState<number | null>(null);
  const [stopSent, setStopSent] = useState(false);
  const [stoppedRun, setStoppedRun] = useState<string | null>(null);
  const [answer, setAnswer] = useState<Answer | null>(null);
  const [shown, setShown] = useState(SHOWN_STEP);
  const [opening, setOpening] = useState<string | null>(null);
  const [openError, setOpenError] = useState<string | null>(null);
  const [open, setOpen] = useState<PersonGroup | null>(null);
  const [report, setReport] = useState<MergeRun | null>(null);
  const { data: doc, error: pollError, actionError, acting, act } = useScanPoll<GroupingStatus>({
    read: readGroupingStatus,
    isRunning: (next) => next.state === "running",
    ended: (before, next) => before.state === "running" && next.state !== "running",
    onChanged: () => undefined,
  });

  const running = doc?.state === "running";
  const doneCap = doc?.state === "done" ? doc.cap : null;
  useEffect(() => {
    if (doneCap !== null) change((previous) => (previous.cap === doneCap ? previous : { ...previous, cap: doneCap }));
  }, [doneCap, change]);
  const cap = chosenCap ?? doc?.cap ?? memory.cap ?? DEFAULT_GROUP_CAP;
  const knownCap = memory.cap;
  const generation = doc?.state === "done" ? (doc.assignment_generation ?? "") : "";
  const key = knownCap === null ? null : `${knownCap}|${generation}|${memory.version}`;

  useEffect(() => {
    if (key === null || knownCap === null) return;
    const controller = new AbortController();
    readGroups(knownCap, controller.signal).then(
      (result) => setAnswer({ key, result, stale: false, error: null }),
      (failure: unknown) => {
        if (isAbort(failure)) return;
        setAnswer({ key, result: null, stale: isNotFound(failure), error: isNotFound(failure) ? null : messageOf(failure) });
      },
    );
    return () => controller.abort();
  }, [key, knownCap]);

  // The list can be older than the library, so a group opens only from a fresh read, as the workbench reads an anchor.
  useEffect(() => {
    if (opening === null || key === null || knownCap === null) return;
    const controller = new AbortController();
    readGroups(knownCap, controller.signal).then(
      (result) => {
        setOpening(null);
        setAnswer({ key, result, stale: false, error: null });
        const group = result.groups.find((found) => found.target_id === opening);
        if (group === undefined) setOpenError(GROUP_GONE);
        else setOpen(group);
      },
      (failure: unknown) => {
        if (isAbort(failure)) return;
        setOpening(null);
        if (isNotFound(failure)) setAnswer({ key, result: null, stale: true, error: null });
        else setOpenError(`Opening the group failed: ${messageOf(failure)}`);
      },
    );
    return () => controller.abort();
  }, [opening, key, knownCap]);

  const current = answer !== null && answer.key === key ? answer : null;
  const result = current?.result ?? null;
  const loading = key !== null && current === null;

  const start = (at: number) => {
    setStopSent(false);
    setOpening(null);
    setOpenError(null);
    setShown(SHOWN_STEP);
    setChosenCap(at);
    void act(() => startGrouping(at), "Starting the grouping", true);
  };
  const stop = () => {
    setStopSent(true);
    const call = async () => {
      const accepted = await stopGrouping();
      setStoppedRun(accepted.run);
      return accepted;
    };
    void act(call, "Stopping the grouping", false);
  };
  const stopping = running && ((acting && stopSent) || (stoppedRun !== null && doc.run === stoppedRun));
  const starting = acting && !stopSent;

  const reread = () => {
    void refresh().then(() => {
      clearJsonCache();
      change((previous) => ({ ...previous, version: previous.version + 1 }));
    });
  };
  const onFinished = (run: MergeRun) => {
    setOpen(null);
    change((previous) => ({ ...previous, banner: run }));
    if (run.mode === "live") reread();
  };

  const banner = memory.banner;
  const error = doc?.error ?? "";
  const stale = current?.stale === true && !running;
  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="groups-page">
      {open === null && (
        <div className="space-y-2 border-b border-line bg-panel px-3 py-2">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2" data-testid="grouping-controls">
            <label htmlFor="group-cap" className="text-sm font-medium">
              Distance cap
            </label>
            <input
              id="group-cap"
              type="range"
              min={MIN_GROUP_CAP}
              max={MAX_GROUP_CAP}
              step={0.01}
              value={cap}
              disabled={running || starting}
              onChange={(event) => setChosenCap(Number(event.target.value))}
              title="The widest distance at which two unnamed people count as resembling each other. A lower cap finds fewer groups that are surer. The most is 0.50, Immich's own default."
              aria-valuetext={`${cap.toFixed(2)} cosine distance`}
              className="distance-range w-56"
            />
            <output htmlFor="group-cap" className="w-12 text-lg font-semibold tabular-nums" data-testid="group-cap-value">
              {cap.toFixed(2)}
            </output>
            <button
              type="button"
              className={buttonClass}
              disabled={running || starting}
              title={
                starting
                  ? "The grouping is being started"
                  : running
                    ? "A grouping is already running"
                    : "Find the unnamed people who resemble each other at this distance cap. It reads the face store and changes nothing in Immich, so dry run does not apply."
              }
              onClick={() => start(cap)}
            >
              Group
            </button>
            <button
              type="button"
              className={buttonClass}
              disabled={!running || stopping}
              title={stopping ? "The stop was requested and the grouping is finishing its current step" : running ? "Stop the running grouping. It leaves no result." : "No grouping is running"}
              onClick={stop}
            >
              Stop
            </button>
            <span role="status" className="text-sm text-muted" data-testid="grouping-state">
              {starting ? "Starting" : stopping ? "Stopping" : doc === null ? "" : groupingPhase(doc)}
            </span>
            {!starting && doc !== null && doc.state === "running" && (
              <span className="text-sm text-muted" data-testid="grouping-progress">
                {groupingProgress(doc)}
              </span>
            )}
            {error !== "" && (
              <p role="alert" className="text-sm text-bad-fg" data-testid="grouping-error">
                {error}
              </p>
            )}
            {actionError !== null && (
              <p role="alert" className="text-sm text-bad-fg" data-testid="grouping-request-error">
                {actionError}
              </p>
            )}
            {openError !== null && result !== null && !running && (
              <p role="alert" className="text-sm text-bad-fg" data-testid="group-open-error">
                {openError}
              </p>
            )}
            {pollError !== null && (
              <p role="alert" className="text-sm text-bad-fg" data-testid="grouping-poll-error">
                {pollError}
              </p>
            )}
          </div>
        </div>
      )}
      {banner !== null && open === null && <MergeBanner run={banner} onReport={() => setReport(banner)} onDismiss={() => change((previous) => ({ ...previous, banner: null }))} />}
      {open !== null ? (
        <div className="min-h-0 flex-1">
          <GroupView
            key={open.target_id}
            group={open}
            status={status}
            externalUrl={status?.immich.external_url ?? null}
            onBack={() => setOpen(null)}
            onFinished={onFinished}
            onUndone={reread}
          />
        </div>
      ) : (
        <div className="min-h-0 flex-1 overflow-y-auto p-4" data-testid="groups-body">
          {doc === null && <p className="text-sm text-muted">Reading the grouping status...</p>}
          {(doc?.state === "cancelled" || doc?.state === "error" || (doc?.state === "idle" && knownCap === null)) && (
            <p className="text-sm text-muted" data-testid="groups-none">
              {result !== null && doc.state !== "idle"
                ? `The grouping at ${(doc.cap ?? cap).toFixed(2)} ${doc.state === "cancelled" ? "was stopped" : "failed"}. Showing the groups found at ${result.cap.toFixed(2)}.`
                : doc.state === "cancelled"
                  ? "The grouping was stopped, so there is no result."
                  : doc.state === "error"
                    ? "The grouping failed, so there is no result."
                    : "No groups yet. Choose a distance cap and press Group."}
            </p>
          )}
          {running && <p className="text-sm text-muted">Grouping unnamed people. This page may be left, and the job keeps running.</p>}
          {loading && <p className="text-sm text-muted">Reading the groups...</p>}
          {current?.error != null && (
            <p role="alert" className="text-sm text-bad-fg" data-testid="groups-error">
              {current.error}
            </p>
          )}
          {stale && (
            <div role="status" className="flex flex-wrap items-center gap-3 rounded border border-line bg-warn-bg px-3 py-2 text-sm text-warn-fg" data-testid="groups-out-of-date">
              <span>{OUT_OF_DATE}</span>
              <button
                type="button"
                className={buttonClass}
                disabled={starting}
                title={starting ? "A grouping is being started" : `Find the groups again at the same distance cap, ${(knownCap ?? cap).toFixed(2)}`}
                onClick={() => start(knownCap ?? cap)}
              >
                Group again
              </button>
            </div>
          )}
          {result !== null && !running && (
            <div className="space-y-3">
              <p className="text-sm text-muted" data-testid="groups-summary">
                {plural(result.groups.length, "group", "groups")} among {plural(result.eligible_people, "unnamed person", "unnamed people")} and {plural(result.eligible_faces, "face", "faces")}, within {result.cap.toFixed(2)}, largest first.
              </p>
              {result.groups.length === 0 && (
                <p className="text-sm" data-testid="groups-empty">
                  No unnamed people resemble each other within {result.cap.toFixed(2)}. A higher cap may find some.
                </p>
              )}
              <ul className="space-y-1" aria-label="Groups">
                {result.groups.slice(0, shown).map((group) => {
                  const target = groupTarget(group);
                  return (
                    <li key={group.target_id}>
                      <button
                        type="button"
                        data-testid="group-row"
                        data-target={group.target_id}
                        title={`Open this group in the grid, with ${plural(group.people.length - 1, "other person", "other people")} selected to merge into the target`}
                        onClick={() => {
                          setOpenError(null);
                          setOpening(group.target_id);
                        }}
                        aria-busy={opening === group.target_id}
                        className="flex w-full items-center gap-3 rounded border border-line bg-panel px-3 py-2 text-left hover:bg-raised focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
                      >
                        <img src={faceUrl(target.face.id, 160)} alt="" width={48} height={48} className="h-12 w-12 shrink-0 rounded object-cover ring-1 ring-line" />
                        <span className="font-semibold">{plural(group.people.length, "person", "people")}</span>
                        <span className="text-sm text-muted tabular-nums" data-testid="group-faces">
                          {formatCount(group.total_faces)} faces
                        </span>
                        <span className="sr-only">{groupSummary(group)}</span>
                        {opening === group.target_id && <span className="text-sm text-muted">Opening...</span>}
                      </button>
                    </li>
                  );
                })}
              </ul>
              {result.groups.length > shown && (
                <button
                  type="button"
                  className={buttonClass}
                  title={`Show ${Math.min(SHOWN_STEP, result.groups.length - shown)} more of the ${result.groups.length - shown} groups not shown`}
                  onClick={() => setShown((previous) => previous + SHOWN_STEP)}
                >
                  Show more groups
                </button>
              )}
            </div>
          )}
        </div>
      )}
      {report !== null && <MergeDialog confirm={null} initialRun={report} readOnly lookup={NO_LOOKUP} onClose={() => setReport(null)} onUndone={reread} />}
    </div>
  );
}

export interface GroupsSession {
  memory: Memory;
  change: (update: (previous: Memory) => Memory) => void;
}

// The app holds this above the page, so it outlives a visit to another page.
export function useGroupsSession(): GroupsSession {
  const [memory, change] = useState<Memory>({ cap: null, banner: null, version: 0 });
  return { memory, change };
}

export default function GroupsPage({ status, session }: { status: Status | null; session?: GroupsSession }) {
  const store = useStore();
  const own = useGroupsSession();
  const { memory, change } = session ?? own;
  const ready = store.data?.state === "ready";
  useEffect(() => {
    if (ready) clearJsonCache();
  }, [ready]);
  if (!ready) {
    return (
      <StorePanel
        store={store.data}
        fetchError={store.error}
        refreshing={store.refreshing}
        cancelling={store.cancelling}
        onRetry={store.refresh}
        onCancelRefresh={store.cancelRefresh}
        onCancelLoad={store.cancelLoad}
      />
    );
  }
  return <Groups status={status} refresh={store.refresh} memory={memory} change={change} />;
}
