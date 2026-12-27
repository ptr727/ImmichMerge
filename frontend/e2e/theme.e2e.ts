import { expect, test, type Page } from "@playwright/test";
import { BASE } from "./env";

const dark = (page: Page) => expect(page.locator("html")).toHaveClass(/(^| )dark( |$)/);
const light = (page: Page) => expect(page.locator("html")).not.toHaveClass(/(^| )dark( |$)/);

async function choose(page: Page, theme: string): Promise<void> {
  await page.getByLabel("New value for Theme").selectOption(theme);
  await page.getByRole("button", { name: "Apply", exact: true }).click();
}

async function schemeAndTwoFrames(page: Page, colorScheme: "dark" | "light"): Promise<void> {
  await page.emulateMedia({ colorScheme });
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
}

test("follows the browser's color scheme with the System theme, and only then", async ({ page }) => {
  await page.emulateMedia({ colorScheme: "light" });
  await page.request.put(`${BASE}/api/settings`, { data: { theme: "dark" } });
  try {
    await page.goto(`${BASE}/#/settings`);
    await dark(page);
    await choose(page, "system");
    await light(page);
    await schemeAndTwoFrames(page, "dark");
    await dark(page);
    await schemeAndTwoFrames(page, "light");
    await light(page);
    await choose(page, "dark");
    await dark(page);
    await schemeAndTwoFrames(page, "dark");
    await choose(page, "light");
    await light(page);
    await schemeAndTwoFrames(page, "light");
    await schemeAndTwoFrames(page, "dark");
    await light(page);
  } finally {
    await page.request.put(`${BASE}/api/settings`, { data: { theme: "dark" } });
  }
});

test("shows the app icon beside the name and serves it as the favicon", async ({ page }) => {
  await page.goto(BASE);
  const href = await page.locator('link[rel="icon"]').getAttribute("href");
  const answer = await page.request.get(`${BASE}${href}`);
  expect([answer.status(), answer.headers()["content-type"]]).toEqual([200, "image/svg+xml"]);
  const icon = page.locator(`h1 img[src="${href}"]`);
  await expect(icon).toHaveJSProperty("complete", true);
  expect(await icon.evaluate((image: HTMLImageElement) => image.naturalWidth)).toBeGreaterThan(0);
  expect((await page.locator("header").boundingBox())?.height).toBe(44);
});
