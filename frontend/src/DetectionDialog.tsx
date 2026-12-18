import { useState } from "react";
import { fixedImageUrl, messageOf, requestFaceDetection } from "./api";
import { TILE, TileSheet } from "./ContactSheet";
import { WarnIcon } from "./icons";
import { DRY_RUN_REASON, formatCount, grants, keyUnknown, listedWarning, plural, unknownKeyBlock, untestedReason, type ListedWarning } from "./merge";
import Modal, { buttonClass, primaryClass } from "./Modal";
import { editedSpaceStored, type EditModeInfo } from "./OrientationDialog";
import { photoLabel } from "./SuspectCard";
import type { FixedAsset, JobRequest, Status } from "./types";
import { WarningList } from "./ui";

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
    const remedy = "Set dry_run to true in config/settings.json to simulate, or set PEOPLEMERGE_ALLOW_UNTESTED_VERSION=true to request it anyway.";
    blocked = untestedReason(status.immich.version, status.version_check, "face detection cannot be requested", remedy);
  }
  return { dryRun: false, reason: null, blocked };
}

export type DetectionWarning = ListedWarning<"deleted" | "below-4" | "undo">;

export function detectionWarnings(assets: readonly FixedAsset[], version: string | null): DetectionWarning[] {
  const named = assets.reduce((sum, asset) => sum + asset.named_face_count, 0);
  const atRisk = named === 0 ? "No face on these photos sits on a named person." : `Up to ${plural(named, "face", "faces")} on named people ${named === 1 ? "is" : "are"} at risk.`;
  const labels = assets.filter((asset) => asset.named_face_count > 0).map((asset) => `${photoLabel(asset)} (${formatCount(asset.named_face_count)} named)`);
  const found: DetectionWarning[] = [
    listedWarning(
      "deleted",
      `Immich keeps an existing face, and its person, only where a new box overlaps it. Every other machine-learning face on these photos is deleted with its person assignment. ${atRisk}`,
      labels,
    ),
  ];
  const edited = assets.filter((asset) => asset.edited).length;
  if (!editedSpaceStored(version)) {
    const subject = version === null ? "The Immich version could not be read, so it is taken as below 4.0.0." : `Immich ${version} is below 4.0.0.`;
    if (edited > 0) {
      found.push(
        listedWarning(
          "below-4",
          `${subject} On such a version a new box is stored in the edited space, so it rarely overlaps a face from before the fix, and most or all existing machine-learning faces on these photos are deleted. Immich's own views also draw the new boxes off their faces.${edited === assets.length ? "" : ` This holds for the ${edited} of ${assets.length} photos that still have an edit, and not for the others.`}`,
        ),
      );
    }
    found.push(
      listedWarning(
        "undo",
        `${edited > 0 ? "" : `${subject} `}Afterwards, while Immich is below 4.0.0, a fix on a photo that keeps a crop, rotate, or mirror edit cannot be undone once Immich detects new faces on it, since they are in an edited space. A fix that leaves the photo with no edit, or edits that cancel out, can still be undone.`,
      ),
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
        setRefusal(messageOf(error));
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
