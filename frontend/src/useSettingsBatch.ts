import { useState } from "react";
import { ApiError, failureText, isLostAnswer, messageOf, postJson, putJson } from "./api";
import { immichHolds, toolHolds } from "./settingsReads";
import { type Draft, initialDraft, isChanged, parseDraft, TOOL_FIELDS, toolValue } from "./settingsDrafts";
import type { BatchApplied, BatchPreview, BatchResult, FaceSetting, Settings } from "./types";

export interface PendingChange {
  key: string;
  source: "immich" | "tool";
  title: string;
  path: string;
  before: unknown;
  after: unknown;
  // Why the edit cannot be sent yet, such as text that is not a number.
  invalid: string | null;
  // Why Immich cannot take this edit now, such as the write switch being off.
  blockedBy: string | null;
  follow_up: string | null;
  destructive: boolean;
}

export interface Review {
  preview: BatchPreview;
  requests: { key: string; value: unknown }[];
}

export interface Outcome {
  results: BatchResult[];
  toolApplied: boolean;
  toolError: string | null;
}

const TOOL_KEYS = new Set<string>(TOOL_FIELDS.map((field) => field.key));

function pendingChanges(drafts: Record<string, Draft>, immich: readonly FaceSetting[], tool: Settings | null): PendingChange[] {
  const found: PendingChange[] = [];
  for (const setting of immich) {
    const draft = drafts[setting.key];
    if (draft === undefined || !isChanged(setting.kind, draft, setting.value)) continue;
    const parsed = parseDraft(setting.kind, draft);
    found.push({
      key: setting.key,
      source: "immich",
      title: setting.title,
      path: setting.key,
      before: setting.value,
      after: parsed.ok ? parsed.value : draft,
      invalid: parsed.ok ? null : parsed.error,
      blockedBy: setting.writable ? null : (setting.write_block ?? "This setting cannot be changed from here."),
      follow_up: setting.follow_up,
      destructive: setting.destructive_follow_up,
    });
  }
  if (tool === null) return found;
  for (const field of TOOL_FIELDS) {
    const draft = drafts[field.key];
    const current = toolValue(tool, field.key);
    if (draft === undefined || !isChanged(field.kind, draft, current)) continue;
    const parsed = parseDraft(field.kind, draft);
    found.push({
      key: field.key,
      source: "tool",
      title: field.title,
      path: field.key,
      before: current,
      after: parsed.ok ? parsed.value : draft,
      invalid: parsed.ok ? null : parsed.error,
      blockedBy: null,
      follow_up: null,
      destructive: false,
    });
  }
  return found;
}

// Edits are held as pending until Apply.
// Immich's changes are previewed and confirmed, then written as one batch.
export function useSettingsBatch(
  immich: readonly FaceSetting[],
  tool: Settings | null,
  onWritten: () => void,
) {
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [review, setReview] = useState<Review | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [outcome, setOutcome] = useState<Outcome | null>(null);

  const pending = pendingChanges(drafts, immich, tool);
  const immichPending = pending.filter((change) => change.source === "immich");
  const toolPending = pending.filter((change) => change.source === "tool");
  const blocked = pending.some((change) => change.invalid !== null || change.blockedBy !== null);
  const blockedReason =
    pending.find((change) => change.blockedBy !== null)?.blockedBy ?? pending.find((change) => change.invalid !== null)?.invalid ?? null;

  const edit = (key: string, draft: Draft) => {
    setDrafts((previous) => ({ ...previous, [key]: draft }));
    // A preview describes the edits it was made from, so any further edit drops it.
    setReview(null);
    setOutcome(null);
    setError(null);
  };

  const remove = (key: string) => {
    setDrafts((previous) => {
      const next = { ...previous };
      delete next[key];
      return next;
    });
    setReview(null);
    setOutcome(null);
    setError(null);
  };

  const discard = () => {
    setDrafts({});
    setReview(null);
    setOutcome(null);
    setError(null);
  };

  const commit = async (confirmed: Review | null) => {
    setBusy(true);
    setError(null);
    const written: BatchResult[] = [];
    // The keys a read shows as written although their answer was lost.
    let held: string[] = [];
    try {
      if (confirmed !== null) {
        try {
          const applied = await postJson<BatchApplied>("/api/face-settings/apply", {
            changes: confirmed.requests,
            fingerprints: confirmed.preview.fingerprints,
          });
          written.push(...applied.results);
        } catch (e) {
          setReview(null);
          // A lost answer may still have written, which only a read can tell.
          if (isLostAnswer(e) && (await immichHolds(confirmed.requests))) held = confirmed.requests.map((request) => request.key);
          else {
            setError(failureText(e, "to be saved", e instanceof ApiError && e.status === 409 ? `${e.message} Nothing was written. Review the changes again.` : messageOf(e)));
            // The page reads Immich again before the next Apply.
            onWritten();
            return;
          }
        }
      }
      let toolApplied = false;
      let toolError: string | null = null;
      if (toolPending.length > 0) {
        const body: Record<string, unknown> = {};
        for (const change of toolPending) body[change.key] = change.after;
        try {
          await putJson<Settings>("/api/settings", body);
          toolApplied = true;
        } catch (e) {
          if (isLostAnswer(e) && (await toolHolds(body))) toolApplied = true;
          else toolError = failureText(e, "to be saved", `This tool's settings were not saved: ${messageOf(e)}`, "This tool's settings are not known");
        }
      }
      // A change that verified is done.
      // An unverified one may be in Immich, so it leaves the list rather than risk a second write.
      // One that failed or was not attempted stays pending, with its reason.
      setDrafts((previous) => {
        const next = { ...previous };
        for (const key of held) delete next[key];
        for (const result of written) if (result.status === "verified" || result.status === "unverified") delete next[result.key];
        if (toolApplied) for (const key of Object.keys(next)) if (TOOL_KEYS.has(key)) delete next[key];
        return next;
      });
      setReview(null);
      setOutcome({ results: written, toolApplied, toolError });
      onWritten();
    } finally {
      setBusy(false);
    }
  };

  const start = async () => {
    if (immichPending.length === 0) {
      await commit(null);
      return;
    }
    setBusy(true);
    setError(null);
    setOutcome(null);
    const requests = immichPending.map((change) => ({ key: change.key, value: change.after }));
    try {
      setReview({ preview: await postJson<BatchPreview>("/api/face-settings/preview", { changes: requests }), requests });
    } catch (e) {
      setReview(null);
      setError(messageOf(e));
    } finally {
      setBusy(false);
    }
  };

  return {
    drafts,
    pending,
    blocked,
    blockedReason,
    review,
    busy,
    error,
    outcome,
    edit,
    remove,
    discard,
    start,
    confirm: () => (review === null ? Promise.resolve() : commit(review)),
    cancelReview: () => setReview(null),
    draftFor: (key: string, kind: "bool" | "int" | "float" | "str" | "choice", current: unknown): Draft =>
      drafts[key] ?? initialDraft(kind, current),
    resultFor: (key: string): BatchResult | undefined => outcome?.results.find((result) => result.key === key),
  };
}

export type SettingsBatch = ReturnType<typeof useSettingsBatch>;
