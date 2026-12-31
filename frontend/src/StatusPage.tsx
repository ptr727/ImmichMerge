import KeyGrant from "./KeyGrantDialog";
import { formatCount, grants, keyUnknown, type MergeModeInfo, mergeMode, untestedReason } from "./merge";
import { missingPermissions } from "./pipeline";
import RecentMerges from "./RecentMerges";
import SetupList from "./SetupList";
import type { Pipeline, Status } from "./types";
import { Badge, Card, Chips, Note, Row } from "./ui";
import { usePolled, type PolledState } from "./usePolled";
import type { StatusState } from "./useStatus";

// The setup items the document holds, so the placeholder takes their place.
const SETUP_ROWS = 18;

function SetupCard({ data, error }: PolledState<Pipeline>) {
  return (
    <Card title="Setup">
      {error !== null && (
        <p className="text-bad-fg">
          The setup items could not be read: {error}
        </p>
      )}
      {data !== null && <SetupList checks={data.checks} here="#/status" />}
      {data === null && error === null && (
        <ul className="divide-y divide-line" aria-label="Loading setup items" aria-busy="true">
          {Array.from({ length: SETUP_ROWS }, (_, index) => (
            <li key={index} className="py-1.5">
              <p className="skeleton w-64 max-w-full rounded">&nbsp;</p>
              <p className="skeleton mt-px w-96 max-w-full rounded">&nbsp;</p>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

function Permissions({ status, pipeline }: { status: Status; pipeline: PolledState<Pipeline> }) {
  const read = status.key.permissions !== null;
  const missing = read && pipeline.data !== null ? missingPermissions(pipeline.data.checks) : null;
  let value = <>{read && pipeline.data === null && pipeline.error === null ? "checking" : "unknown"}</>;
  if (missing !== null) {
    value = <Badge ok={missing.length === 0}>{missing.length === 0 ? "all granted" : `${missing.length} missing`}</Badge>;
  }
  return (
    <>
      <Row label="Permissions">{value}</Row>
      {missing !== null && missing.length > 0 && <Chips items={missing} tone="warn" />}
    </>
  );
}

function settingsMode(status: Status): { label: string; text: string; versionGated: boolean } {
  const { modes } = status;
  const canUpdate = grants(status.admin_key.permissions, "adminConfig.update");
  const readOnly = (text: string, versionGated = false) => ({ label: "Settings read-only", text, versionGated });
  if (modes.settings_writable) {
    return { label: "Settings read-write", text: "Immich settings can be read and changed from here.", versionGated: false };
  }
  if (modes.settings_readable && canUpdate && !status.settings.allow_immich_config_writes) {
    return readOnly("Immich settings can be read, but changes are turned off in this tool's settings.");
  }
  if (modes.settings_readable && canUpdate && !status.version_check.merge_allowed) {
    return readOnly("Immich settings can be read, but changes are refused on this Immich version.", true);
  }
  if (modes.settings_readable) {
    return readOnly("Immich settings can be read but not changed.");
  }
  return { label: "Settings unavailable", text: "No admin API key with settings permission is configured.", versionGated: false };
}

function ImmichCard({ status }: { status: Status }) {
  const { immich } = status;
  return (
    <Card title="Immich">
      <Row label="URL">{immich.url ?? "not set"}</Row>
      <Row label="Version">{immich.version ?? "unknown"}</Row>
      <Row label="Reachable">
        <Badge ok={immich.reachable}>{immich.reachable ? "yes" : "no"}</Badge>
      </Row>
      {immich.error !== null && <Note>{immich.error}</Note>}
    </Card>
  );
}

function mergeText(mode: MergeModeInfo, versionGated: boolean): { label: string; text: string } {
  if (mode.blocked !== null) {
    return { label: "Merge refused", text: versionGated ? "Live merges are refused on this Immich version." : mode.blocked };
  }
  if (mode.dryRun) {
    return { label: "Dry-run", text: `Merges are only simulated. ${mode.reason}` };
  }
  return { label: "Merge enabled", text: "Merges are sent to Immich." };
}

function KeyCard({ status, pipeline, onGranted }: { status: Status; pipeline: PolledState<Pipeline>; onGranted: () => void }) {
  const { key, modes } = status;
  const settings = settingsMode(status);
  const mode = mergeMode(status);
  const merge = mergeText(mode, !status.version_check.merge_allowed && !keyUnknown(status));
  const check = status.version_check;
  const refused = settings.versionGated ? "live merging and settings changes are refused" : "live merging is refused";
  const remedy =
    mode.dryRun
      ? "Set IMMICHMERGE_ALLOW_UNTESTED_VERSION=true to lift this."
      : "Turn dry run on in Settings, This tool, to simulate merges, or set IMMICHMERGE_ALLOW_UNTESTED_VERSION=true to lift this.";
  return (
    <Card title="API key">
      <Row label="Present">
        <Badge ok={key.present}>{key.present ? "yes" : "no"}</Badge>
      </Row>
      {key.error !== null && <Note>{key.error}</Note>}
      <Permissions status={status} pipeline={pipeline} />
      <KeyGrant status={status} pipeline={pipeline} onGranted={onGranted} />
      {key.permissions !== null && (
        <>
          <Row label="Granted">{null}</Row>
          <Chips items={key.permissions} />
        </>
      )}
      <Row label="Merge mode">
        <Badge ok={!mode.dryRun && mode.blocked === null}>{merge.label}</Badge>
      </Row>
      <Note>{merge.text}</Note>
      {!check.merge_allowed && <Note>{untestedReason(status.immich.version, check, refused, remedy)}</Note>}
      <Row label="Settings mode">
        <Badge ok={modes.settings_readable}>{settings.label}</Badge>
      </Row>
      <Note>{settings.text}</Note>
    </Card>
  );
}

function DatabaseCard({ status }: { status: Status }) {
  const { database } = status;
  return (
    <Card title="Database">
      <Row label="Reachable">
        <Badge ok={database.reachable}>{database.reachable ? "yes" : "no"}</Badge>
      </Row>
      <Row label="Schema check">
        <Badge ok={database.schema_ok}>{database.schema_ok ? "pass" : "fail"}</Badge>
      </Row>
      {database.missing.length > 0 && <Chips items={database.missing} />}
      {database.smart_search === "missing" && <Note>The smart_search table is missing from Immich's database, so the duplicate search is unavailable.</Note>}
      {database.smart_search === "not_granted" && (
        <Note>The role cannot read smart_search, so the duplicate search is refused. Run GRANT SELECT ON smart_search TO peoplemerge_ro;.</Note>
      )}
      {Object.entries(database.counts).map(([name, count]) => (
        <Row key={name} label={name.replaceAll("_", " ")}>
          {formatCount(count)}
        </Row>
      ))}
      {database.error !== null && <Note>{database.error}</Note>}
    </Card>
  );
}

function ToolCard({ status }: { status: Status }) {
  const { tool, settings } = status;
  return (
    <Card title="Tool">
      <Row label="Version">{tool.version}</Row>
      <Row label="Config directory">{tool.config_dir}</Row>
      {tool.settings_error !== null && <Note>{tool.settings_error}</Note>}
      <Row label="Dry-run">{settings.dry_run ? "on" : "off"}</Row>
      <Row label="Distance cap">{settings.default_distance_cap}</Row>
      <Row label="Merge chunk size">{settings.merge_chunk_size}</Row>
    </Card>
  );
}

export default function StatusPage({ data, error, refetch }: StatusState) {
  // The orientation count is slow to read and no part of this page.
  const pipeline = usePolled<Pipeline>("/api/pipeline?work=false");
  return (
    <>
      {error !== null && (
        <div role="alert" className="mb-4 rounded border border-bad-fg bg-bad-bg p-3 text-sm text-bad-fg">
          {error}
        </div>
      )}
      <div className="space-y-4">
        <SetupCard {...pipeline} />
        {data === null ? (
          error === null && <p>Loading...</p>
        ) : (
          <>
            <ImmichCard status={data} />
            <KeyCard status={data} pipeline={pipeline} onGranted={refetch} />
            <DatabaseCard status={data} />
            <ToolCard status={data} />
            <RecentMerges />
          </>
        )}
      </div>
    </>
  );
}
