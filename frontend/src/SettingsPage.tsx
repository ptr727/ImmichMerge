import { useState } from "react";
import type { ReactNode } from "react";
import type { BatchResult, ChangeRecord, FaceSetting, FaceSettingsDocument, Settings } from "./types";
import { failureText, isLostAnswer, putJson } from "./api";
import { toolHolds } from "./settingsReads";
import {
  blockers,
  type Draft,
  matchesQuery,
  settingMatches,
  TOOL_FIELDS,
  type ToolField,
  toolMatches,
  toolValue,
} from "./settingsDrafts";
import { Card, Note, Row } from "./ui";
import { useChanges, useFaceSettings } from "./useFaceSettings";
import { type PendingChange, type SettingsBatch, useSettingsBatch } from "./useSettingsBatch";
import type { StatusState } from "./useStatus";

const focus = "focus:outline-none focus-visible:ring-2 focus-visible:ring-accent";
const buttonClass = `rounded bg-raised px-3 py-1 text-sm font-medium hover:bg-line disabled:opacity-50 ${focus}`;
const inputClass = `rounded border border-line bg-surface px-2 py-1 text-sm ${focus}`;

const SOURCES = ["default", "database", "file", "env", "user preference", "unknown"];

export function formatValue(value: unknown): string {
  if (value === null || value === undefined) return "not set";
  if (typeof value === "boolean") return value ? "On" : "Off";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function Alert({ children }: { children: ReactNode }) {
  return (
    <div role="alert" className="rounded border border-bad-fg bg-bad-bg p-3 text-sm text-bad-fg">
      {children}
    </div>
  );
}

function DestructiveMark() {
  return (
    <span className="mr-2 rounded border border-warn-fg bg-warn-bg px-2 py-0.5 text-xs font-bold text-warn-fg">Destructive</span>
  );
}

// A group of settings that folds away. A search opens the groups that have matches and hides the rest.
function Section({
  id,
  title,
  description,
  open,
  onToggle,
  searching,
  children,
}: {
  id: string;
  title: string;
  description: string;
  open: boolean;
  onToggle: () => void;
  searching: boolean;
  children: ReactNode;
}) {
  const bodyId = `section-${id}`;
  return (
    <section className="space-y-3 rounded-lg border border-line p-4">
      <h2 className="text-xl font-semibold">
        <button
          type="button"
          aria-expanded={open}
          aria-controls={open ? bodyId : undefined}
          disabled={searching}
          title={
            searching
              ? "While a search is active, the search decides which sections are open. Clear it to fold or unfold sections."
              : open
                ? `Fold ${title} away.`
                : `Unfold ${title} to show its settings.`
          }
          onClick={onToggle}
          className={`flex w-full items-center gap-2 rounded text-left ${focus}`}
        >
          <span aria-hidden="true">{open ? "\u25BE" : "\u25B8"}</span>
          {title}
        </button>
      </h2>
      <p className="text-sm text-muted">{description}</p>
      {open && (
        <div id={bodyId} className="space-y-4">
          {children}
        </div>
      )}
    </section>
  );
}

function Editor({
  id,
  kind,
  options,
  draft,
  disabled,
  integer,
  hint,
  describedBy,
  name,
  onChange,
}: {
  id: string;
  kind: "bool" | "int" | "float" | "str" | "choice";
  options?: readonly string[];
  draft: Draft;
  disabled: boolean;
  integer?: { minimum: number | null; maximum: number | null };
  hint: string;
  describedBy: string;
  name: string;
  onChange: (draft: Draft) => void;
}) {
  if (kind === "bool") {
    return (
      <label htmlFor={id} className="flex items-center gap-2">
        <input
          id={id}
          type="checkbox"
          checked={draft === true}
          disabled={disabled}
          title={hint}
          aria-label={`New value for ${name}: ${formatValue(draft === true)}`}
          aria-describedby={describedBy}
          onChange={(e) => onChange(e.target.checked)}
          className={focus}
        />
        New value: {formatValue(draft === true)}
      </label>
    );
  }
  return (
    <div className="flex items-center gap-2">
      <label htmlFor={id}>New value</label>
      {kind === "choice" ? (
        <select
          id={id}
          value={String(draft)}
          disabled={disabled}
          title={hint}
          aria-label={`New value for ${name}`}
          aria-describedby={describedBy}
          onChange={(e) => onChange(e.target.value)}
          className={`w-40 ${inputClass}`}
        >
          {(options ?? []).map((option) => (
            <option key={option} value={option}>
              {option}
            </option>
          ))}
        </select>
      ) : (
        <input
          id={id}
          type={kind === "str" ? "text" : "number"}
          min={integer?.minimum ?? undefined}
          max={integer?.maximum ?? undefined}
          step={kind === "float" ? 0.01 : kind === "int" ? 1 : undefined}
          value={String(draft)}
          disabled={disabled}
          title={hint}
          aria-label={`New value for ${name}`}
          aria-describedby={describedBy}
          onChange={(e) => onChange(e.target.value)}
          className={`w-40 ${inputClass}`}
        />
      )}
    </div>
  );
}

// The reason an edit is refused has the same weight as the controls it replaces, so it is never a footnote.
function BlockNotice({ reason }: { reason: string }) {
  return (
    <p role="note" className="rounded border border-warn-fg bg-warn-bg p-2 text-sm text-warn-fg">
      <strong>Cannot be changed here.</strong> <span>{reason}</span>
    </p>
  );
}

function resultText(result: BatchResult): string {
  if (result.status === "not_attempted") return `Not attempted. ${result.error ?? ""}`;
  if (result.status === "unverified") {
    return `Sent but not confirmed. ${result.error ?? ""} Check Immich's current value before changing it again.`;
  }
  return `Not applied. ${result.error ?? ""}`;
}

function SettingCard({ setting, batch }: { setting: FaceSetting; batch: SettingsBatch }) {
  const inputId = `edit-${setting.key}`;
  const source = SOURCES.includes(setting.source) ? setting.source : "unknown";
  const result = batch.resultFor(setting.key);
  const pendingChange = batch.pending.find((change) => change.key === setting.key);
  return (
    <Card title={setting.title} level={3}>
      <Row label="Current value">{setting.readable ? formatValue(setting.value) : "could not be read"}</Row>
      <Row label="Default">{formatValue(setting.default)}</Row>
      <Row label="Source">
        <span className="rounded bg-raised px-2 py-0.5 text-xs font-medium">{source}</span>
      </Row>
      <p id={`meaning-${setting.key}`}>{setting.meaning}</p>
      <p className="text-muted">{setting.effect}</p>
      <div>
        <h4 className="font-medium">What to run afterwards</h4>
        <p>
          {setting.destructive_follow_up && <DestructiveMark />}
          {setting.follow_up}
        </p>
      </div>
      <div className="space-y-2 border-t border-line pt-2">
        {!setting.writable ? (
          <BlockNotice reason={setting.write_block ?? "This setting cannot be changed from here."} />
        ) : (
          <>
            <Editor
              id={inputId}
              kind={setting.kind}
              draft={batch.draftFor(setting.key, setting.kind, setting.value)}
              disabled={batch.busy}
              integer={{ minimum: setting.minimum, maximum: setting.maximum }}
              hint={`${setting.meaning} Changing it holds a pending change until you apply.`}
              describedBy={`meaning-${setting.key}`}
              name={setting.title}
              onChange={(draft) => batch.edit(setting.key, draft)}
            />
            {pendingChange !== undefined && (
              <Note>{pendingChange.invalid ?? "Pending: this is written when you apply the pending changes."}</Note>
            )}
            {result !== undefined && result.status !== "verified" && (
              <Alert>{resultText(result)}</Alert>
            )}
          </>
        )}
      </div>
    </Card>
  );
}

function ToolFieldCard({ field, settings, batch }: { field: ToolField; settings: Settings; batch: SettingsBatch }) {
  const current = toolValue(settings, field.key);
  const pending = batch.pending.find((change) => change.key === field.key);
  return (
    <Card title={field.title} level={3}>
      <Row label="Current value">{formatValue(current)}</Row>
      <Row label="Default">{formatValue(field.default)}</Row>
      <Row label="Valid range">{field.range}</Row>
      <p id={`meaning-${field.key}`}>{field.meaning}</p>
      <p className="text-muted">{field.effect}</p>
      <div className="space-y-2 border-t border-line pt-2">
        <Editor
          id={`edit-${field.key}`}
          kind={field.kind}
          options={field.options}
          draft={batch.draftFor(field.key, field.kind, current)}
          disabled={batch.busy}
          integer={field.kind === "int" ? { minimum: field.minimum, maximum: field.maximum } : undefined}
          hint={`${field.meaning} Changing it holds a pending change until you apply.`}
          describedBy={`meaning-${field.key}`}
          name={field.title}
          onChange={(draft) => batch.edit(field.key, draft)}
        />
        {pending !== undefined && (
          <Note>{pending.invalid ?? "Pending: this is saved when you apply the pending changes."}</Note>
        )}
      </div>
    </Card>
  );
}

function ChangeLine({ path, before, after }: { path: string; before: unknown; after: unknown }) {
  return (
    <>
      {path}: {formatValue(before)} -&gt; {formatValue(after)}
    </>
  );
}

function RemoveButton({ batch, change }: { batch: SettingsBatch; change: { key: string; path: string } }) {
  return (
    <button
      type="button"
      className={`ml-2 ${buttonClass}`}
      disabled={batch.busy}
      title="Drop this pending change"
      aria-label={`Remove pending change ${change.path}`}
      onClick={() => batch.remove(change.key)}
    >
      Remove
    </button>
  );
}

function PendingLine({ change, batch }: { change: PendingChange; batch: SettingsBatch }) {
  return (
    <li className="break-all">
      <ChangeLine path={change.path} before={change.before} after={change.after} />
      <RemoveButton batch={batch} change={change} />
      {change.invalid !== null && <span className="ml-2 text-bad-fg">{change.invalid}</span>}
      {change.blockedBy !== null && <span className="ml-2 text-bad-fg">Blocked: {change.blockedBy}</span>}
      {change.follow_up !== null && (
        <span className="block pl-4 text-muted">
          {change.destructive && <DestructiveMark />}
          After: {change.follow_up}
        </span>
      )}
    </li>
  );
}

// Every pending change and the one Apply for all of them. It sticks to the top while any change is held.
function PendingBar({ batch }: { batch: SettingsBatch }) {
  const { pending, review, outcome, error, busy } = batch;
  if (pending.length === 0 && outcome === null && error === null) return null;
  const failed = outcome?.results.filter((result) => result.status !== "verified") ?? [];
  const applied = outcome?.results.filter((result) => result.status === "verified") ?? [];
  const toolPending = pending.filter((change) => change.source === "tool");
  return (
    <section aria-label="Pending changes" className="sticky top-0 z-10 space-y-2 rounded-lg border border-accent bg-panel p-4 text-sm shadow-lg">
      {pending.length > 0 && (
        <>
          <h2 className="text-lg font-semibold">
            {review === null ? `Pending changes (${pending.length})` : "Review before anything is written"}
          </h2>
          {review === null ? (
            <ul className="space-y-1">
              {pending.map((change) => (
                <PendingLine key={change.key} change={change} batch={batch} />
              ))}
            </ul>
          ) : (
            <>
              <p>Immich holds these values now. Confirming writes exactly these changes.</p>
              <ul className="space-y-1">
                {review.preview.changes.map((change) => (
                  <li key={change.key} className="break-all">
                    <ChangeLine path={change.path} before={change.before} after={change.after} />
                    <RemoveButton batch={batch} change={change} />
                    {pending.find((entry) => entry.key === change.key)?.blockedBy != null && (
                      <span className="ml-2 text-bad-fg">Blocked: {pending.find((entry) => entry.key === change.key)?.blockedBy}</span>
                    )}
                    <span className="block pl-4 text-muted">
                      {change.destructive_follow_up && <DestructiveMark />}
                      After: {change.follow_up}
                    </span>
                  </li>
                ))}
                {toolPending.map((change) => (
                  <PendingLine key={change.key} change={change} batch={batch} />
                ))}
              </ul>
            </>
          )}
          {batch.blockedReason !== null && (
            <p role="status" className="rounded border border-bad-fg bg-bad-bg p-3 text-bad-fg">
              {review === null ? "Apply" : "Confirm and apply"} is off. Remove the blocked change or lift the block: {batch.blockedReason}
            </p>
          )}
          <div className="flex gap-2">
            {review === null ? (
              <button
                type="button"
                className={buttonClass}
                disabled={busy || batch.blocked}
                title={
                  batch.blockedReason !== null
                    ? `Apply is off while a pending change is blocked: ${batch.blockedReason}`
                    : pending.some((change) => change.source === "immich")
                      ? "Preview every pending change against Immich, then confirm to write them"
                      : "Save the pending changes to this tool's own settings"
                }
                onClick={() => void batch.start()}
              >
                Apply
              </button>
            ) : (
              <>
                <button
                  type="button"
                  className={buttonClass}
                  disabled={busy || batch.blocked}
                  title={
                    batch.blockedReason === null
                      ? "Write exactly the changes listed above, and nothing else"
                      : `Confirm is off while a pending change is blocked: ${batch.blockedReason}`
                  }
                  onClick={() => void batch.confirm()}
                >
                  Confirm and apply
                </button>
                <button
                  type="button"
                  className={buttonClass}
                  disabled={busy}
                  title="Go back to the pending changes without writing anything"
                  onClick={batch.cancelReview}
                >
                  Back
                </button>
              </>
            )}
            <button
              type="button"
              className={buttonClass}
              disabled={busy}
              title="Throw away every pending change and keep the current values"
              onClick={batch.discard}
            >
              Discard
            </button>
          </div>
        </>
      )}
      {error !== null && <Alert>{error}</Alert>}
      {outcome !== null && (
        <div role="status" className="space-y-1">
          {applied.length > 0 && (
            <ul className="rounded border border-ok-fg bg-ok-bg p-2 text-ok-fg">
              {applied.map((result) => (
                <li key={result.key} className="break-all">
                  Applied <ChangeLine path={result.path} before={result.before} after={result.after} />. What to run afterwards: {result.follow_up}
                </li>
              ))}
            </ul>
          )}
          {outcome.toolApplied && <p className="rounded border border-ok-fg bg-ok-bg p-2 text-ok-fg">This tool&apos;s settings were saved.</p>}
        </div>
      )}
      {failed.map((result) => (
        <Alert key={result.key}>
          {result.path}: {resultText(result)}
        </Alert>
      ))}
      {outcome?.toolError != null && <Alert>{outcome.toolError}</Alert>}
    </section>
  );
}

function WritesPanel({
  status,
  settings,
  onChanged,
}: {
  status: StatusState;
  settings: readonly FaceSetting[];
  onChanged: () => void;
}) {
  const { data, error, refetch } = status;
  const [busy, setBusy] = useState(false);
  const [putError, setPutError] = useState<string | null>(null);
  const reasons = blockers(settings);

  // The switch gates every other edit, so it is saved at once and is never a pending change.
  const toggle = async (value: boolean) => {
    setBusy(true);
    setPutError(null);
    try {
      await putJson<Settings>("/api/settings", { allow_immich_config_writes: value });
      refetch();
      onChanged();
    } catch (e) {
      // After a lost answer only a read says what is stored.
      const stored = isLostAnswer(e) && (await toolHolds({ allow_immich_config_writes: value }));
      if (!stored) setPutError(failureText(e, "to be saved"));
      if (isLostAnswer(e)) {
        refetch();
        onChanged();
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card title="Changing Immich settings">
      {data === null ? (
        <p>{error ?? "Loading..."}</p>
      ) : (
        <label className="flex items-center gap-2">
          <input
            type="checkbox"
            checked={data.settings.allow_immich_config_writes}
            disabled={busy}
            title="Saved at once. Off keeps every Immich setting read-only here. On allows edits, subject to the blockers listed below."
            onChange={(e) => void toggle(e.target.checked)}
            className={focus}
          />
          Allow this tool to change Immich settings
        </label>
      )}
      {settings.length > 0 &&
        (reasons.length === 0 ? (
          <p role="status" className="rounded border border-ok-fg bg-ok-bg p-2 text-ok-fg">
            Nothing blocks editing. Every setting below can be changed.
          </p>
        ) : (
          <div className="space-y-1 rounded border border-warn-fg bg-warn-bg p-2 text-warn-fg">
            <p className="font-medium">Still blocking edits:</p>
            <ul className="list-disc pl-5">
              {reasons.map(({ reason, count }) => (
                <li key={reason}>
                  {reason} ({count === 1 ? "1 setting" : `${count} settings`})
                </li>
              ))}
            </ul>
          </div>
        ))}
      <Note>
        Server settings also need adminConfig.update on the admin key. Your account&apos;s settings also need
        userPreference.update on the API key. A setting set by Immich&apos;s config file or an environment variable
        cannot be changed. No setting can be changed on an Immich version outside the tested range unless
        IMMICHMERGE_ALLOW_UNTESTED_VERSION=true is set.
      </Note>
      {data !== null && data.tool.settings_error !== null && <Alert>{data.tool.settings_error}</Alert>}
      {putError !== null && <Alert>{putError}</Alert>}
    </Card>
  );
}

function QueueStatus({ doc }: { doc: FaceSettingsDocument }) {
  // Immich's queue names for the two face jobs; the backend sends no others.
  const labels: Record<string, string> = { faceDetection: "Face detection", facialRecognition: "Facial recognition" };
  const label = (name: string) => labels[name] ?? name;
  return (
    <Card title="Queue status">
      {doc.recognition_running && (
        <p role="status" className="rounded border border-warn-fg bg-warn-bg p-2 text-warn-fg">
          Face detection or recognition is running. Merging now can race with it.
        </p>
      )}
      {doc.queues === null ? (
        <Note>The queue status could not be read.</Note>
      ) : (
        doc.queues.map((queue) => (
          <Row key={queue.name} label={label(queue.name)}>
            {queue.active} active, {queue.waiting} waiting{queue.paused ? ", paused" : ""}
          </Row>
        ))
      )}
      {doc.links !== null && (
        <div className="flex flex-wrap gap-4">
          <a href={doc.links.settings} title="Open Immich's own settings page in a new tab" target="_blank" rel="noreferrer" className={`text-accent underline ${focus}`}>
            Open Immich settings
          </a>
          <a href={doc.links.queues} title="Open Immich's job queues page in a new tab" target="_blank" rel="noreferrer" className={`text-accent underline ${focus}`}>
            Open Immich job queues
          </a>
        </div>
      )}
    </Card>
  );
}

function RecentChanges({ data, error, query }: { data: ChangeRecord[] | null; error: string | null; query: string }) {
  const shown = data?.filter((change) => matchesQuery(query, change.path, change.outcome)) ?? null;
  return (
    <>
      {shown === null ? (
        <p>{error ?? "Loading..."}</p>
      ) : shown.length === 0 ? (
        <Note>{query.trim() === "" ? "No changes yet." : "No recent change matches."}</Note>
      ) : (
        <ul className="space-y-1 text-sm">
          {shown.map((change) => (
            <li key={change.id} className="break-all">
              <time dateTime={change.created_at} className="text-muted">
                {change.created_at}
              </time>{" "}
              {change.path}: {formatValue(change.before)} -&gt; {formatValue(change.after)} ({change.outcome})
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

export default function SettingsPage({ status }: { status: StatusState }) {
  const { data, error, refetch } = useFaceSettings();
  const changes = useChanges();
  const [query, setQuery] = useState("");
  const [folded, setFolded] = useState<Record<string, boolean>>({});

  const all = data?.settings ?? [];
  const toolSettings = status.data?.settings ?? null;
  const batch = useSettingsBatch(all, toolSettings, () => {
    refetch();
    changes.refetch();
    status.refetch();
  });

  const searching = query.trim() !== "";
  const admin = all.filter((s) => s.scope === "admin" && settingMatches(query, s));
  const user = all.filter((s) => s.scope === "user" && settingMatches(query, s));
  const tool = TOOL_FIELDS.filter((field) => toolMatches(query, field));
  const recent = (changes.data ?? []).filter((change) => matchesQuery(query, change.path, change.outcome));
  const open = (id: string, matches: number) => (searching ? matches > 0 : folded[id] !== true);
  const fold = (id: string) => () => setFolded((previous) => ({ ...previous, [id]: previous[id] !== true }));
  const hasAdmin = all.some((s) => s.scope === "admin");
  const hasUser = all.some((s) => s.scope === "user");
  const visible = (matches: number) => !searching || matches > 0;
  const nothing = searching && admin.length + user.length + tool.length + recent.length === 0;

  return (
    <div className="space-y-4">
      {error !== null && <Alert>{error}</Alert>}
      <div>
        <label htmlFor="settings-search" className="sr-only">
          Search settings
        </label>
        <input
          id="settings-search"
          type="search"
          placeholder="Search settings by name, key, or meaning"
          title="Show only the settings whose name, key, or meaning contains this text, and open the sections that have a match"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          className={`w-full ${inputClass}`}
        />
      </div>
      <PendingBar batch={batch} />
      {data === null ? (
        error === null && <p>Loading...</p>
      ) : (
        <>
          <WritesPanel status={status} settings={all} onChanged={refetch} />
          <QueueStatus doc={data} />
          {data.errors.length > 0 && (
            <section aria-label="Errors">
              <ul className="space-y-1">
                {data.errors.map((message) => (
                  <li key={message}>
                    <Alert>{message}</Alert>
                  </li>
                ))}
              </ul>
            </section>
          )}
        </>
      )}
      {nothing && <p role="status">No setting matches &quot;{query.trim()}&quot;.</p>}
      {hasAdmin && visible(admin.length) && (
        <Section
          id="immich-server"
          title="Immich server (all users)"
          description="Face detection and recognition options held by the Immich server. A change applies to every user."
          open={open("immich-server", admin.length)}
          searching={searching}
          onToggle={fold("immich-server")}
        >
          {admin.map((s) => (
            <SettingCard key={s.key} setting={s} batch={batch} />
          ))}
        </Section>
      )}
      {hasUser && visible(user.length) && (
        <Section
          id="your-account"
          title="Your account"
          description="Preferences of the account behind this tool's API key. A change applies to that account only."
          open={open("your-account", user.length)}
          searching={searching}
          onToggle={fold("your-account")}
        >
          {user.map((s) => (
            <SettingCard key={s.key} setting={s} batch={batch} />
          ))}
        </Section>
      )}
      {toolSettings !== null && visible(tool.length) && (
        <Section
          id="this-tool"
          title="This tool"
          description="How this tool itself behaves, saved in its own settings file. It never touches Immich's settings."
          open={open("this-tool", tool.length)}
          searching={searching}
          onToggle={fold("this-tool")}
        >
          {tool.map((field) => (
            <ToolFieldCard key={field.key} field={field} settings={toolSettings} batch={batch} />
          ))}
        </Section>
      )}
      {visible(recent.length) && (
        <Section
          id="recent-changes"
          title="Recent changes"
          description="The newest changes this tool wrote to Immich, with whether each was verified."
          open={open("recent-changes", recent.length)}
          searching={searching}
          onToggle={fold("recent-changes")}
        >
          <RecentChanges data={changes.data} error={changes.error} query={query} />
        </Section>
      )}
    </div>
  );
}
