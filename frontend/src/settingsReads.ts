// What a read shows of a settings write whose answer was lost.
import { getJson } from "./api";
import type { FaceSettingsDocument, Settings } from "./types";

// Whether this tool's settings read with every value sent, and false where they cannot be read.
export const toolHolds = (sent: Record<string, unknown>): Promise<boolean> =>
  getJson<Settings>("/api/settings")
    .then((stored) => Object.entries(sent).every(([key, value]) => (stored as unknown as Record<string, unknown>)[key] === value))
    .catch(() => false);

// Whether Immich's settings read with every value sent, and false where they cannot be read.
export const immichHolds = (sent: readonly { key: string; value: unknown }[]): Promise<boolean> =>
  getJson<FaceSettingsDocument>("/api/face-settings")
    .then(({ settings }) => sent.every(({ key, value }) => settings.some((setting) => setting.key === key && setting.value === value)))
    .catch(() => false);
