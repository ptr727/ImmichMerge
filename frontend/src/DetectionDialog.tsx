import { useState } from "react";
import { failureText, fixedImageUrl, isLostAnswer, requestFaceDetection } from "./api";
import { TILE, TileSheet } from "./ContactSheet";
import { WarnIcon } from "./icons";
import { DRY_RUN_REASON, formatCount, grants, keyUnknown, listedWarning, plural, unknownKeyBlock, untestedReason, type ListedWarning } from "./merge";
import Modal, { buttonClass, primaryClass } from "./Modal";
import type { EditModeInfo } from "./OrientationDialog";
import { photoLabel } from "./SuspectCard";
import type { FixedAsset, JobRequest, Status } from "./types";
import { SteadyLabel, WarningList } from "./ui";

export const DETECTION_PERMISSION = "job.create";

export function detectionMode(status: Status): EditModeInfo {
  const dryRun = status.settings.dry_run;
  if (dryRun) return { dryRun, reason: DRY_RUN_REASON, blocked: null };
  let blocked: string | null = null;
  if (keyUnknown(status)) {
    blocked = unknownKeyBlock(status, DETECTION_PERMISSION, "face detection cannot be requested");
  } else if (!grants(status.key.permissions, DETECTION_PERMISSION)) {
    blocked = `The API key lacks ${DETECTION_PERMISSION}, which the face detection request needs. Each photo's menu in Immich holds the same action.`;
  } else if (!status.version_check.merge_allowed) {
    const remedy = "Turn dry run on in Settings, This tool, to simulate, or set IMMICHMERGE_ALLOW_UNTESTED_VERSION=true to request it anyway.";
    blocked = untestedReason(status.immich.version, status.version_check, "face detection cannot be requested", remedy);
  }
  return { dryRun: false, reason: null, blocked };
}

export type DetectionWarning = ListedWarning<"deleted">;

export function detectionWarnings(assets: readonly FixedAsset[]): DetectionWarning[] {
  const named = assets.reduce((sum, asset) => sum + asset.named_face_count, 0);
  const atRisk = named === 0 ? "No face on these photos sits on a named person." : `Up to ${plural(named, "face", "faces")} on named people ${named === 1 ? "is" : "are"} at risk.`;
  const labels = assets.filter((asset) => asset.named_face_count > 0).map((asset) => `${photoLabel(asset)} (${formatCount(asset.named_face_count)} named)`);
  return [
    listedWarning(
      "deleted",
      `Immich keeps an existing face, and its person, only where a new box overlaps it. Every other machine-learning face on these photos is deleted with its person assignment. ${atRisk}`,
      labels,
    ),
  ];
}

export const detectionLabel = (count: number, mode: Pick<EditModeInfo, "dryRun">): string =>
  `${mode.dryRun ? "Simulate detecting" : "Detect"} faces on ${plural(count, "photo", "photos")}`;

const sheetKey = (asset: FixedAsset): string => asset.asset_id;
const sheetTile = (asset: FixedAsset) => (
  <img
    src={fixedImageUrl(asset)}
    alt={photoLabel(asset)}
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
  onUnknown?: () => void;
}

export default function DetectionConfirm({ assets, status, onDone, onCancel, onUnknown }: Props) {
  const [sending, setSending] = useState(false);
  const [upright, setUpright] = useState(false);
  const [refusal, setRefusal] = useState<string | null>(null);
  const mode = status === null ? null : detectionMode(status);
  const warnings = status === null ? [] : detectionWarnings(assets);
  const ids = assets.map((asset) => asset.asset_id);
  const what = plural(ids.length, "photo", "photos");
  const send = () => {
    setSending(true);
    setRefusal(null);
    requestFaceDetection(ids).then(
      (rows) => onDone(rows, ids),
      (error: unknown) => {
        setSending(false);
        setRefusal(failureText(error, "whether face detection started"));
        if (isLostAnswer(error)) onUnknown?.();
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
          <button type="button" onClick={onCancel} disabled={sending} title={sending ? "The detection request is being sent, so this dialog cannot be closed" : "Close this dialog without requesting face detection (Esc)"} className={buttonClass}>
            Cancel
          </button>
          <button
            type="button"
            onClick={send}
            disabled={sending || !ready || !upright}
            title={
              sending
                ? "The request is being sent"
                : mode === null
                  ? "Waiting to read whether this request is live or a dry run"
                  : mode.blocked !== null
                    ? mode.blocked
                    : !upright
                      ? "Tick that each photo is upright first"
                      : mode.dryRun
                        ? "Simulate the request. Nothing is sent to Immich, and the request is only recorded."
                        : "Ask Immich to detect faces on these photos again. Dry run is off."
            }
            className={primaryClass}
          >
            <SteadyLabel
              label={sending ? "Sending..." : mode === null ? "Reading the mode..." : detectionLabel(ids.length, mode)}
              reserve={["Reading the mode...", detectionLabel(ids.length, { dryRun: true }), detectionLabel(ids.length, { dryRun: false })]}
            />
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
            Face detection will be {mode.dryRun ? "simulated" : "requested"} again for <span className="font-semibold">{what}</span>, on the
            preview each shows below.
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
      <WarningList warnings={warnings} testId="detection-warnings" />
      <TileSheet items={assets} keyOf={sheetKey} tile={sheetTile} />
      <label className="flex items-center gap-2 font-medium">
        <input
          type="checkbox"
          title={sending ? "The detection request is being sent, so this cannot be changed" : "Confirm that every photo shown is the right way up, which the request needs before it can be sent"}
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
