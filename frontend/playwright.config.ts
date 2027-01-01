import { defineConfig } from "@playwright/test";
import { LARGE, MERGE, MERGE_FAIL, README, SMALL } from "./e2e/env";

const out = process.env.E2E_OUT ?? "test-results";

// The guide opens by itself on a tool nobody has used, over every spec, so each app's origin starts with it closed.
const origins = [SMALL, LARGE, MERGE, MERGE_FAIL, README]
  .filter((url) => url !== "")
  .map((url) => ({ origin: new URL(url).origin, localStorage: [{ name: "immichmerge.guideClosed", value: "1" }] }));

export default defineConfig({
  testDir: "e2e",
  testMatch: "**/*.e2e.ts",
  outputDir: `${out}/artifacts`,
  globalSetup: "./e2e/global-setup.ts",
  // One worker, because the timing assertions compete with every other test for the same CPU.
  workers: 1,
  fullyParallel: false,
  retries: 0,
  timeout: 180_000,
  reporter: [["list"]],
  use: {
    viewport: { width: 1920, height: 1080 },
    deviceScaleFactor: 1,
    actionTimeout: 15_000,
    storageState: { cookies: [], origins },
    launchOptions: { args: ["--no-sandbox"] },
  },
});
