import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { ApiError, FIXED_PAGE, afterLead, faceUrl, fixedImageUrl, immichLink, isAbort, messageOf, readFixed } from "./api";
import DetectionConfirm, { detectionMode } from "./DetectionDialog";
import { STORE_POLL_MS, useStore } from "./hooks";
import { WarnIcon } from "./icons";
import { formatCount, plural } from "./merge";
import { buttonClass, primaryClass } from "./Modal";
import { noteEnded } from "./runWatch";
import { photoLabel } from "./SuspectCard";
import type { FixedAsset, FixedFace, FixedPage, JobRequest, Status, StoreState } from "./types";

const FACES_SHOWN = 12;
const PREVIEW = 112;
const CROP = 44;

export type Selection = ReadonlyMap<string, FixedAsset>;

export function reconcileSelection(selected: Selection, read: readonly FixedAsset[]): Selection {
  if (selected.size === 0) return selected;
  const next = new Map<string, FixedAsset>();
  for (const asset of read) if (asset.ready && selected.has(asset.asset_id)) next.set(asset.asset_id, asset);
  return next;
}

export function faceCounts(asset: FixedAsset): string {
  if (asset.face_count === 0) return "No faces";
  return `${plural(asset.face_count, "face", "faces")}, ${formatCount(asset.named_face_count)} on named people, ${formatCount(asset.journaled_face_count)} from before the fix`;
}

export function readinessText(asset: FixedAsset): string {
  if (asset.ready) return "Ready for face detection";
  if (asset.redraw_expired) return "Immich's redraw was not seen within a day, so detection would find the same faces";
  return "Waiting for Immich to draw the new preview";
}

export function detectionNote(rows: readonly JobRequest[], assetIds: readonly string[]): { text: string; failed: boolean } {
  const photos = (outcomes: readonly string[]) => rows.filter((row) => outcomes.includes(row.outcome)).reduce((sum, row) => sum + row.asset_ids.length, 0);
  const reached = new Set(rows.flatMap((row) => row.asset_ids));
  const unsent = assetIds.filter((id) => !reached.has(id)).length;
  const simulated = photos(["simulated"]);
  const sent = photos(["sent"]);
  const refused = rows.filter((row) => row.outcome === "refused");
  const unknown = photos(["unknown", "pending"]);
  const parts: string[] = [];
  if (simulated > 0) parts.push(`Face detection was simulated for ${plural(simulated, "photo", "photos")}, and nothing was sent to Immich.`);
  if (sent > 0) parts.push(`Face detection was requested for ${plural(sent, "photo", "photos")}. Immich runs it in its own time, and Refresh brings the new faces in.`);
  if (refused.length > 0) {
    const count = refused.reduce((sum, row) => sum + row.asset_ids.length, 0);
    const detail = refused[0].detail;
    parts.push(`Immich refused the request for ${plural(count, "photo", "photos")}${detail === null ? "." : `: ${detail}${/[.!?]$/.test(detail) ? "" : "."}`}`);
  }
  if (unknown > 0) parts.push(`Immich did not confirm the request for ${plural(unknown, "photo", "photos")}, so ${unknown === 1 ? "its" : "their"} job may be running.`);
  if (unsent > 0) parts.push(`${plural(unsent, "photo was", "photos were")} not sent, since a chunk Immich did not confirm ended the request.`);
  return { text: parts.join(" "), failed: refused.length > 0 || unknown > 0 || unsent > 0 };
}

function FaceCrop({ face }: { face: FixedFace }) {
  const [failed, setFailed] = useState(false);
  const title = [face.named ? "On a named person" : "Not on a named person", face.journaled ? "from before the fix" : "detected after the fix"].join(", ");
  const tone = face.named ? "ring-2 ring-accent" : "ring-1 ring-line";
  return (
    <span
      data-testid="fixed-face"
      data-named={face.named}
      data-journaled={face.journaled}
      title={title}
      className={`relative block shrink-0 overflow-hidden rounded bg-raised ${tone} ${face.journaled ? "opacity-70" : ""}`}
      style={{ width: CROP, height: CROP }}
    >
      {!failed && (
        <img src={faceUrl(face.face_id, 160)} alt={title} width={CROP} height={CROP} loading="lazy" decoding="async" className="h-full w-full object-cover" onError={() => setFailed(true)} />
      )}
    </span>
  );
}

interface CardProps {
  asset: FixedAsset;
  selected: boolean;
  externalUrl: string | null;
  generation: number;
  onToggle: (asset: FixedAsset) => void;
}

function FixedCard({ asset, selected, externalUrl, generation, onToggle }: CardProps) {
  const link = immichLink(externalUrl, `/photos/${asset.asset_id}`);
  const label = photoLabel(asset);
  const shown = asset.faces.slice(0, FACES_SHOWN);
  return (
    <article
      data-testid="fixed-asset"
      data-fixed-asset={asset.asset_id}
      data-ready={asset.ready}
      aria-label={label}
      className={`flex flex-col gap-2 rounded-lg border bg-panel p-2 text-sm ${selected ? "border-accent ring-1 ring-accent" : "border-line"}`}
    >
      <div className="flex gap-3">
        <img
          src={fixedImageUrl(asset)}
          alt={asset.edited ? `${label}, its edited preview` : `${label}, its preview`}
          width={PREVIEW}
          height={PREVIEW}
          loading="lazy"
          decoding="async"
          draggable={false}
          className="shrink-0 rounded bg-raised object-contain"
          style={{ width: PREVIEW, height: PREVIEW }}
        />
        <div className="min-w-0 flex-1 space-y-1">
          <p className="font-semibold" title={asset.asset_id}>
            {label}
          </p>
          <p data-testid="fixed-counts" className="text-xs text-muted">
            {faceCounts(asset)}
          </p>
          <p data-testid="fixed-readiness" className={`flex items-start gap-1 text-sm ${asset.ready ? "text-ok-fg" : "text-warn-fg"}`}>
            {!asset.ready && <WarnIcon className="mt-0.5 h-3.5 w-3.5 shrink-0" />}
            {readinessText(asset)}
          </p>
          {link !== null && (
            <a
              href={link}
              target="_blank"
              rel="noreferrer"
              title="Open this photo in Immich, in a new tab"
              className="inline-block rounded px-0.5 text-xs font-medium text-accent hover:underline focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
            >
              Open in Immich
            </a>
          )}
        </div>
      </div>
      {shown.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5" aria-label={`Faces of ${label}`}>
          {shown.map((face) => (
            <FaceCrop key={`${face.face_id}:${generation}`} face={face} />
          ))}
          {asset.faces.length > shown.length && <span className="text-xs text-muted">and {formatCount(asset.faces.length - shown.length)} more</span>}
        </div>
      )}
      <label className={`mt-auto flex items-center gap-2 text-xs font-medium ${asset.ready ? "" : "text-muted"}`}>
        <input
          type="checkbox"
          checked={selected}
          disabled={!asset.ready}
          onChange={() => onToggle(asset)}
          title={asset.ready ? "Select this photo to detect its faces again" : "This photo cannot be selected until its upright preview is ready"}
          className="h-4 w-4 focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
        />
        Select {label}
      </label>
    </article>
  );
}

interface ReadError {
  status: number | null;
  detail: string;
  storeState: StoreState | null;
}

interface ReadState {
  generation: number;
  page: FixedPage | null;
  offset: number;
  error: ReadError | null;
}

const RESTARTABLE: readonly (StoreState | undefined)[] = ["ready", "error", "cancelled"];

export function errorText(error: ReadError): string {
  if (error.status !== 503) return `The fixed photos could not be read: ${error.detail}`;
  switch (error.storeState) {
    case null:
      return `The fixed photos cannot be listed: ${error.detail}`;
    case "cancelled":
      return "The fixed photos need the face store, whose load was cancelled. Refresh loads it again.";
    case "error":
      return `The fixed photos need the face store, which failed to load: ${error.detail}. Refresh loads it again.`;
    case "unconfigured":
      return "The fixed photos need the face store, which has no Immich database configured.";
    default:
      return "The fixed photos need the face store, which is still loading. The list is read again once it is ready.";
  }
}

interface Props {
  lead: ReactNode;
  panel: ReactNode;
  status: Status | null;
  externalUrl: string | null;
  refreshKey: number;
  // Why no request can start while a run holds the slot, or null while it is free.
  runBlock: string | null;
  // The line naming a run started elsewhere, which is left out behind this list's own request.
  runNote: ReactNode;
}

export default function FixedList({ lead, panel, status, externalUrl, refreshKey, runBlock, runNote }: Props) {
  const [offset, setOffset] = useState(0);
  const [version, setVersion] = useState(0);
  const [read, setRead] = useState<ReadState>({ generation: 0, page: null, offset: 0, error: null });
  const [selected, setSelected] = useState<Selection>(new Map());
  const [confirming, setConfirming] = useState(false);
  const [note, setNote] = useState<{ text: string; failed: boolean } | null>(null);
  const store = useStore();
  const reread = useCallback(() => setVersion((previous) => previous + 1), []);
  const [refreshFailure, setRefreshFailure] = useState<{ text: string; lost: boolean } | null>(null);
  const refresh = () => {
    setRefreshFailure(null);
    if (!RESTARTABLE.includes(store.data?.state)) {
      reread();
      return;
    }
    void store.refresh().then((result) => {
      setRefreshFailure(result.status?.state === "loading" || result.error === null ? null : { text: result.error, lost: result.lost });
      reread();
    });
  };
  const storeProblem =
    refreshFailure !== null
      ? afterLead("The face store could not be refreshed", refreshFailure.text, refreshFailure.lost)
      : store.error !== null
        ? afterLead("The face store could not be read", store.error, store.errorLost)
        : null;

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const load = () => {
      void readFixed(offset, controller.signal).then(
        (page) => {
          setSelected((previous) => reconcileSelection(previous, page.assets));
          if (page.assets.length === 0 && offset > 0) {
            setOffset(Math.max(0, Math.floor((page.total - 1) / FIXED_PAGE) * FIXED_PAGE));
            return;
          }
          setRead((previous) => ({ generation: previous.generation + 1, page, offset, error: null }));
        },
        (error: unknown) => {
          if (isAbort(error)) return;
          const status = error instanceof ApiError ? error.status : null;
          const storeState = error instanceof ApiError ? error.storeState : null;
          setRead((previous) => ({ ...previous, error: { status, detail: messageOf(error), storeState } }));
          if (status === 503 && storeState === "loading") timer = setTimeout(load, STORE_POLL_MS);
        },
      );
    };
    load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [offset, version, refreshKey]);

  const toggle = useCallback((asset: FixedAsset) => {
    setSelected((previous) => {
      const next = new Map(previous);
      if (next.has(asset.asset_id)) next.delete(asset.asset_id);
      else if (asset.ready) next.set(asset.asset_id, asset);
      return next;
    });
  }, []);
  const goTo = (next: number) => {
    setSelected(new Map());
    setOffset(next);
  };

  const { generation, page, error } = read;
  const current = page !== null && read.offset === offset;
  const assets = useMemo(() => (current ? page.assets : []), [current, page]);
  const readyHere = assets.filter((asset) => asset.ready);
  const chosen = [...selected.values()];
  const mode = status === null ? null : detectionMode(status);
  const total = page?.total ?? null;
  const last = total === null ? 0 : Math.min(offset + FIXED_PAGE, total);

  const selectReady = () =>
    setSelected((previous) => {
      const next = new Map(previous);
      for (const asset of readyHere) next.set(asset.asset_id, asset);
      return next;
    });
  const onDone = (rows: JobRequest[], assetIds: string[]) => {
    noteEnded(rows[0].held_id);
    setConfirming(false);
    setSelected(new Map());
    setNote(detectionNote(rows, assetIds));
    reread();
  };

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="fixed-list">
      <div className="space-y-2 border-b border-line bg-panel px-3 py-2">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          {lead}
          <button
            type="button"
            className={buttonClass}
            disabled={store.refreshing}
            title={store.refreshing ? "The face store is already being reloaded" : "Reload the face store and read the fixed photos again. Nothing is changed in Immich."}
            onClick={refresh}
          >
            {store.refreshing ? "Refreshing..." : "Refresh"}
          </button>
          {total !== null && total > FIXED_PAGE && (
            <span className="flex items-center gap-2 text-sm">
              <button type="button" className={buttonClass} disabled={offset === 0} title={offset === 0 ? "This is the first page of fixed photos" : "Show the previous page of fixed photos"} onClick={() => goTo(Math.max(0, offset - FIXED_PAGE))}>
                Previous
              </button>
              <span className="text-muted tabular-nums">
                {formatCount(offset + 1)} to {formatCount(last)} of {formatCount(total)}
              </span>
              <button type="button" className={buttonClass} disabled={last >= total} title={last >= total ? "This is the last page of fixed photos" : "Show the next page of fixed photos"} onClick={() => goTo(offset + FIXED_PAGE)}>
                Next
              </button>
            </span>
          )}
          <p className="ml-auto text-sm tabular-nums" aria-live="polite">
            <span data-testid="fixed-count" className="font-semibold">
              {total !== null ? plural(total, "fixed photo", "fixed photos") : error !== null ? "Fixed photos unavailable" : "Loading the fixed photos"}
            </span>
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2 text-sm">
          <p className="text-muted">Detect faces again on a fixed photo once Immich has drawn its upright preview. Ringed faces sit on named people, and dimmed ones predate the fix.</p>
          <div className="ml-auto flex items-center gap-2" data-testid="detection-bar">
            <span data-testid="selected-fixed" className="font-semibold tabular-nums">
              {plural(selected.size, "photo", "photos")} selected
            </span>
            <button
              type="button"
              className={buttonClass}
              disabled={readyHere.length === 0}
              title={readyHere.length === 0 ? "No photo on this page has its upright preview ready, so none can be selected" : "Select every photo on this page whose upright preview is ready"}
              onClick={selectReady}
            >
              Select ready
            </button>
            <button type="button" className={buttonClass} disabled={selected.size === 0} title={selected.size === 0 ? "No fixed photo is selected" : "Clear the selection of fixed photos"} onClick={() => setSelected(new Map())}>
              Clear
            </button>
            <button
              type="button"
              className={primaryClass}
              disabled={selected.size === 0 || runBlock !== null}
              aria-describedby={runBlock !== null ? "detection-unavailable" : undefined}
              title={
                runBlock ??
                (selected.size === 0
                  ? "No fixed photo is selected"
                  : "Open the confirmation to ask Immich to detect faces again on the selected photos. Nothing is sent until you confirm there, and the confirmation says whether dry run applies.")
              }
              onClick={() => {
                setNote(null);
                setConfirming(true);
              }}
            >
              Detect faces again
            </button>
            {runBlock !== null && (
              <span id="detection-unavailable" className="text-sm text-muted">
                Wait until the run ends.
              </span>
            )}
          </div>
        </div>
        {mode !== null && mode.blocked !== null && (
          <p role="note" data-testid="detection-off" className="flex items-start gap-2 rounded bg-warn-bg px-3 py-2 text-sm text-warn-fg">
            <WarnIcon className="mt-0.5 h-4 w-4 shrink-0" />
            <span>{mode.blocked}</span>
          </p>
        )}
        {note !== null && (
          <p role="status" data-testid="fixed-note" data-failed={note.failed} className={`text-sm ${note.failed ? "text-warn-fg" : "text-muted"}`}>
            {note.text}
          </p>
        )}
        {storeProblem !== null && (
          <p role="alert" data-testid="store-error" className="text-sm text-bad-fg">
            {storeProblem}
          </p>
        )}
        {error !== null && current && (
          <p role="alert" data-testid="fixed-error" className="text-sm text-bad-fg">
            {errorText(error)}
          </p>
        )}
      </div>
      {!confirming && runNote}
      {panel}
      <div className="min-h-0 flex-1 overflow-y-auto p-3">
        {error !== null && !current && (
          <div role="alert" className="max-w-xl rounded-lg border border-bad-fg bg-bad-bg p-4 text-sm text-bad-fg" data-testid="fixed-error">
            {errorText(error)}
          </div>
        )}
        {total === 0 && (
          <div className="flex h-full items-center justify-center p-6 text-center" data-testid="fixed-empty">
            <div className="max-w-md space-y-1">
              <h2 className="text-lg font-semibold">No fixed photos</h2>
              <p className="text-sm text-muted">A photo is listed here once a turn applied to it lands, so its faces can be detected again.</p>
            </div>
          </div>
        )}
        {assets.length > 0 && (
          <div className="grid gap-3" style={{ gridTemplateColumns: "repeat(auto-fill, minmax(18rem, 1fr))" }} data-testid="fixed-grid">
            {assets.map((asset) => (
              <FixedCard key={asset.asset_id} asset={asset} selected={selected.has(asset.asset_id)} externalUrl={externalUrl} generation={generation} onToggle={toggle} />
            ))}
          </div>
        )}
      </div>
      {confirming && <DetectionConfirm assets={chosen} status={status} onDone={onDone} onCancel={() => setConfirming(false)} onUnknown={reread} />}
    </div>
  );
}
