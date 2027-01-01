import { expect, test, type Page } from "@playwright/test";
import { OUT, SMALL } from "./env";
import { APP } from "./helpers";

const SENTENCE = "ImmichMerge was updated. Reload this page to use the new version.";
const SIZES = [
  { width: 1280, height: 720 },
  { width: 390, height: 844 },
];
const NAME = "Constructed Admin";
const LONG_NAME = "Constructed Administrator With A Very Long Display Name";
const NARROW = [
  { width: 360, height: 667 },
  { width: 375, height: 667 },
  { width: 640, height: 720 },
  { width: 768, height: 1024 },
  { width: 1024, height: 768 },
];

const BUILT = "998.0.0";
const NEWER = "999.0.0";
const POLL_MS = 10_000;

type Theme = "dark" | "light";

interface Server {
  version: string;
}

// The specs run on a build that was given no version, so each page loaded after this call gets one before its own scripts run.
// A route cannot serve the page instead, since off localhost the browser then blocks the scripts of that page.
const buildAs = (page: Page, version: string) =>
  page.addInitScript((content) => {
    document.addEventListener("readystatechange", () => document.head.prepend(Object.assign(document.createElement("meta"), { name: "immichmerge-version", content })), { once: true });
  }, version);

async function serve(page: Page, name = NAME): Promise<Server> {
  const server: Server = { version: BUILT };
  await page.clock.install();
  await buildAs(page, BUILT);
  await page.route("**/api/session", (route) => route.fulfill({ headers: APP, json: { required: true, signed_in: true, name } }));
  await page.route("**/api/status", async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as { tool: { version: string }; settings: { theme: string } };
    body.settings.theme = "system";
    body.tool.version = server.version;
    await route.fulfill({ response, json: body });
  });
  return server;
}

test.afterEach(({ page }) => page.unrouteAll({ behavior: "ignoreErrors" }));

// The page is dark until it draws an answer of the status, which has it follow the system, light here at first.
async function statusDrawn(page: Page, theme: Theme = "dark"): Promise<void> {
  await page.emulateMedia({ colorScheme: "light" });
  await expect(page.locator("html")).not.toContainClass("dark");
  await page.emulateMedia({ colorScheme: theme });
  if (theme === "dark") await expect(page.locator("html")).toContainClass("dark");
}

const nextPoll = (page: Page) => page.clock.fastForward(POLL_MS);

const notice = (page: Page) => page.getByTestId("update-notice");

async function boxOf(page: Page, selector: string) {
  const box = await page.locator(selector).boundingBox();
  if (box === null) throw new Error(`${selector} has no box`);
  return box;
}

for (const size of SIZES) {
  for (const theme of ["dark", "light"] satisfies Theme[]) {
    for (const [name, hash, ready] of [
      ["orientation", "#/orientation", "orientation-page"],
      ["pipeline", "#/", "pipeline-page"],
    ]) {
      test(`an update is said in the header of ${name} at ${size.width}x${size.height}, ${theme}`, async ({ page }) => {
        await page.setViewportSize(size);
        const server = await serve(page);
        await page.goto(`${SMALL}/${hash}`);
        await expect(page.getByTestId(ready)).toBeVisible();
        await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();
        await statusDrawn(page, theme);
        await expect(notice(page)).toHaveCount(0);
        const main = await boxOf(page, "main");
        const header = await boxOf(page, "header");

        server.version = NEWER;
        await nextPoll(page);
        await expect(notice(page)).toBeVisible();
        await expect(page.getByRole("group", { name: SENTENCE })).toBeVisible();
        expect((await boxOf(page, "main")).y).toBe(main.y);
        expect((await boxOf(page, "header")).height).toBe(header.height);
        const own = await boxOf(page, '[data-testid="update-notice"]');
        const title = await boxOf(page, "header h1");
        const nav = await boxOf(page, "header nav");
        const signOut = await page.getByRole("button", { name: "Sign out" }).boundingBox();
        expect(own.x).toBeGreaterThanOrEqual(title.x + title.width);
        expect(signOut?.x).toBeGreaterThanOrEqual(own.x + own.width);
        if (nav.y < own.y + own.height && own.y < nav.y + nav.height) expect(own.x).toBeGreaterThanOrEqual(nav.x + nav.width);
        const overflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
        expect(overflow).toBe(0);
        await page.screenshot({ path: `${OUT}/update-${name}-${size.width}-${theme}.png` });
      });
    }
  }
}

for (const size of NARROW) {
  for (const [kind, name] of [
    ["short", "Ada"],
    ["long", LONG_NAME],
  ]) {
    test(`the header keeps its controls apart and in the window at ${size.width}x${size.height} with a ${kind} name and an update`, async ({ page }) => {
      await page.setViewportSize(size);
      const server = await serve(page, name);
      await page.goto(`${SMALL}/#/`);
      await expect(page.getByTestId("pipeline-page")).toBeVisible();
      await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();
      await statusDrawn(page);
      const height = (await boxOf(page, "header")).height;
      server.version = NEWER;
      await nextPoll(page);
      await expect(notice(page)).toBeVisible();
      await page.screenshot({ path: `${OUT}/header-${size.width}-${kind}.png`, clip: { x: 0, y: 0, width: size.width, height: 100 } });

      const header = page.locator("header");
      const parts = [
        ["title", header.locator("h1")],
        ["page links", header.locator("nav")],
        ["Reload", header.getByRole("button", { name: "Reload" })],
        ["guide", header.getByRole("button", { name: "Getting started" })],
        ["account name", header.getByText(name, { exact: true })],
        ["Sign out", header.getByRole("button", { name: "Sign out" })],
      ] as const;
      const boxes: { part: string; x: number; y: number; width: number; height: number }[] = [];
      for (const [part, locator] of parts) {
        const box = await locator.boundingBox();
        // The account name may give up all its room.
        if (part === "account name" && (box === null || box.width === 0)) continue;
        expect(box, part).not.toBeNull();
        boxes.push({ part, ...box! });
      }
      for (const [index, one] of boxes.entries()) {
        expect(one.x, one.part).toBeGreaterThanOrEqual(0);
        expect(one.x + one.width, one.part).toBeLessThanOrEqual(size.width);
        for (const other of boxes.slice(index + 1)) {
          const across = Math.min(one.x + one.width, other.x + other.width) - Math.max(one.x, other.x);
          const down = Math.min(one.y + one.height, other.y + other.height) - Math.max(one.y, other.y);
          expect(Math.min(across, down), `${one.part} over ${other.part}`).toBeLessThanOrEqual(0.5);
        }
      }
      expect((await boxOf(page, "header")).height).toBe(height);
      expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBe(0);
    });
  }
}

test("Reload keeps the address, and the new page says nothing", async ({ page }) => {
  const server = await serve(page);
  await page.goto(`${SMALL}/#/settings`);
  await expect(page.getByRole("heading", { name: "Settings", level: 2 })).toBeVisible();
  await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();
  await statusDrawn(page);
  await expect(notice(page)).toHaveCount(0);
  server.version = NEWER;
  await buildAs(page, NEWER);
  await nextPoll(page);
  await expect(notice(page)).toBeVisible();
  const loaded = page.waitForEvent("load");
  await page.getByRole("button", { name: "Reload" }).click();
  await loaded;
  await expect(page).toHaveURL(`${SMALL}/#/settings`);
  await expect(page.getByRole("heading", { name: "Settings", level: 2 })).toBeVisible();
  await statusDrawn(page);
  await expect(notice(page)).toHaveCount(0);
});

test("a page from before the update says so at its first answer", async ({ page }) => {
  const server = await serve(page);
  server.version = NEWER;
  await page.goto(`${SMALL}/#/settings`);
  await expect(page.getByRole("heading", { name: "Settings", level: 2 })).toBeVisible();
  await expect(notice(page)).toBeVisible();
});
