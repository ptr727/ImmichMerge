import { useState } from "react";
import { ApiError, fixedImageUrl, messageOf, requestFaceDetection } from "./api";
import { TILE, TileSheet } from "./ContactSheet";
import { WarnIcon } from "./icons";
import { formatCount, grants, keyUnknown, plural, shortId, untestedReason } from "./merge";
import Modal, { buttonClass, primaryClass } from "./Modal";
import { editedSpaceStored, type EditModeInfo } from "./OrientationDialog";
import type { FixedAsset, JobRequest, Status } from "./types";

export const DETECTION_PERMISSION = "job.create";
const SHOWN_ITEMS = 5;

export const fixedLabel = (asset: Pick<FixedAsset, "asset_id">): string => `Photo ${shortId(asset.asset_id)}`;

export function detectionMode(status: Status): EditModeInfo {
  const dryRun = status.settings.dry_run;
  if (dryRun) return { dryRun, reason: "dry_run is true in config/settings.json.", blocked: null };
  let blocked: string | null = null;
  if (keyUnknown(status)) {
    const cause = status.key.present
      ? `The API key's permissions could not be read, so whether it holds ${DETECTION_PERMISSION} is unknown`
      : "No API key is set (set IMMICH_API_KEY or IMMICH_API_KEY_FILE)";
    blocked = `${cause}, so face detection cannot be requested until that is resolved. Set dry_run to true in config/settings.json to simulate meanwhile.`;
  } else if (!grants(status.key.permissions, DETECTION_PERMISSION)) {
    blocked = `The API key lacks ${DETECTION_PERMISSION}, which the face detection request needs. Each photo's menu in Immich holds the same action, and each photo here links to it.`;
  } else if (!status.version_check.merge_allowed) {
    const remedy = "Set dry_run to true in config/settings.json to simulate, or set PEOPLEMERGE_ALLOW_UNTESTED_VERSION=true to request it anyway.";
    blocked = untestedReason(status.immich.version, status.version_check, "face detection cannot be requested", remedy);
  }
  return { dryRun: false, reason: null, blocked };
}

export interface DetectionWarning {
  key: "deleted" | "below-4" | "undo";
  text: string;
  items: string[];
  more: number;
}

export function detectionWarnings(assets: readonly FixedAsset[], version: string | null): DetectionWarning[] {
  const named = assets.reduce((sum, asset) => sum + asset.named_face_count, 0);
  const atRisk = named === 0 ? "No face on these photos sits on a named person." : `${plural(named, "face", "faces")} on named people ${named === 1 ? "is" : "are"} at risk.`;
  const labels = assets.filter((asset) => asset.named_face_count > 0).map((asset) => `${fixedLabel(asset)} (${formatCount(asset.named_face_count)} named)`);
  const found: DetectionWarning[] = [
    {
      key: "deleted",
      text: `Immich keeps an existing face, and its person, only where a new box overlaps it. Every other face on these photos is deleted with its person. ${atRisk}`,
      items: labels.slice(0, SHOWN_ITEMS),
      more: Math.max(0, labels.length - SHOWN_ITEMS),
    },
  ];
  if (!editedSpaceStored(version)) {
    const subject = version === null ? "The Immich version could not be read, so it is taken as below 4.0.0." : `Immich ${version} is below 4.0.0.`;
    found.push(
      {
        key: "below-4",
        text: `${subject} There a new box is stored in the edited space, so it rarely overlaps a face from before the fix, and most or all existing machine-learning faces on these photos are deleted. Immich's own views also draw the new boxes off their faces.`,
        items: [],
        more: 0,
      },
      {
        key: "undo",
        text: "Afterwards a fix that leaves a rotate edit can no longer be undone once Immich stores new faces on its photo, since they are in an edited space. A fix that removed the photo's rotate edit can still be undone.",
        items: [],
        more: 0,
      },
    );
  }
  return found;
}

export const detectionLabel = (count: number, mode: EditModeInfo): string =>
  `${mode.dryRun ? "Simulate detecting" : "Detect"} faces on ${plural(count, "photo", "photos")}`;

const sheetKey = (asset: FixedAsset): string => asset.asset_id;
const sheetTile = (asset: FixedAsset) => (
  <img
    src={fixedImageUrl(asset)}
    alt={fixedLabel(asset)}
    width={TILE}
    height={TILE}
    decoding="async"
    draggable={false}
    className="block h-full w-full object-contain"
  />
);

interface Props {
  assets: readonly FixedAsset[];
  status: Status | null;
  onDone: (rows: JobRequest[], assetIds: string[]) => void;
  onCancel: () => void;
}

export default function DetectionConfirm({ assets, status, onDone, onCancel }: Props) {
  const [sending, setSending] = useState(false);
  const [upright, setUpright] = useState(false);
  const [refusal, setRefusal] = useState<string | null>(null);
  const mode = status === null ? null : detectionMode(status);
  const warnings = status === null ? [] : detectionWarnings(assets, status.immich.version);
  const ids = assets.map((asset) => asset.asset_id);
  const what = plural(ids.length, "photo", "photos");
  const send = () => {
    setSending(true);
    setRefusal(null);
    requestFaceDetection(ids).then(
      (rows) => onDone(rows, ids),
      (error: unknown) => {
        setSending(false);
        setRefusal(error instanceof ApiError ? error.detail : messageOf(error));
      },
    );
  };
  const ready = mode !== null && mode.blocked === null;

  return (
    <Modal
      title="Confirm face detection"
      onEscape={sending ? undefined : onCancel}
      footer={
        <>
          <button type="button" onClick={onCancel} disabled={sending} className={buttonClass}>
            Cancel
          </button>
          <button type="button" onClick={send} disabled={sending || !ready || !upright} className={primaryClass}>
            {sending ? "Sending..." : mode === null ? "Reading the mode..." : detectionLabel(ids.length, mode)}
          </button>
        </>
      }
    >
      <p data-testid="detection-summary">
        {!ready ? (
          <>
            Chosen to detect faces again: <span className="font-semibold">{what}</span>.
          </>
        ) : (
          <>
            Face detection will be {mode.dryRun ? "simulated as requested" : "requested"} again for <span className="font-semibold">{what}</span>, on the
            edited preview each shows below.
          </>
        )}
      </p>
      {mode === null ? (
        <p data-testid="detection-mode" className="text-muted">
          Reading whether this request is live or a dry run.
        </p>
      ) : mode.blocked !== null ? (
        <p role="alert" data-testid="detection-blocked" className="flex items-start gap-2 rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          <WarnIcon className="mt-0.5 h-4 w-4 shrink-0" />
          <span>
            <strong>Face detection is off.</strong> {mode.blocked}
          </span>
        </p>
      ) : mode.dryRun ? (
        <p role="note" data-testid="detection-mode" data-mode="dry_run" className="flex items-start gap-2 rounded bg-warn-bg px-3 py-2 text-warn-fg">
          <WarnIcon className="mt-0.5 h-4 w-4 shrink-0" />
          <span>
            <strong>Dry run.</strong> {mode.reason} Nothing is sent to Immich, and the request is only recorded.
          </span>
        </p>
      ) : (
        <p data-testid="detection-mode" data-mode="live" className="text-muted">
          The request is sent to Immich, which runs the detection in its own time.
        </p>
      )}
      {warnings.length > 0 && (
        <ul className="space-y-2" aria-label="Warnings" data-testid="detection-warnings">
          {warnings.map((item) => (
            <li key={item.key} data-warning={item.key} className="rounded bg-warn-bg px-3 py-2 text-warn-fg">
              <p className="flex items-start gap-2">
                <WarnIcon className="mt-0.5 h-4 w-4 shrink-0" />
                <span>{item.text}</span>
              </p>
              {item.items.length > 0 && (
                <p className="mt-1 pl-6 text-xs">
                  {item.items.join(", ")}
                  {item.more > 0 && `, and ${formatCount(item.more)} more`}
                </p>
              )}
            </li>
          ))}
        </ul>
      )}
      <TileSheet items={assets} keyOf={sheetKey} tile={sheetTile} />
      <label className="flex items-center gap-2 font-medium">
        <input
          type="checkbox"
          data-testid="detection-upright"
          checked={upright}
          disabled={sending}
          onChange={(event) => setUpright(event.target.checked)}
          className="h-4 w-4 accent-accent"
        />
        Each photo above is upright
      </label>
      {refusal !== null && (
        <p role="alert" data-testid="detection-refusal" className="rounded border border-bad-fg bg-bad-bg px-3 py-2 text-bad-fg">
          {refusal}
        </p>
      )}
    </Modal>
  );
}
