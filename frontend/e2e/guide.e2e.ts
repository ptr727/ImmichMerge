import { expect, test, type Page } from "@playwright/test";
import { OUT, SMALL } from "./env";
import { useTheme } from "./helpers";

const KEY = "immichmerge.guideClosed";

const dialog = (page: Page) => page.getByRole("dialog", { name: "Getting started" });
const opener = (page: Page) => page.getByRole("button", { name: "Getting started" });
const stored = (page: Page) => page.evaluate((key) => window.localStorage.getItem(key), KEY);

// The stub seeds a dismissal and other specs store more answers on it, which no route removes, so the real answers are zeroed here.
async function unused(page: Page): Promise<void> {
  await page.route("**/api/merges?*", async (route) => route.fulfill({ response: await route.fetch(), json: [] }));
  await page.route("**/api/orientation/suspects?*", async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as { counts: { status: Record<string, number> } };
    for (const status of ["dismissed", "fixed", "partner fixed"]) body.counts.status[status] = 0;
    await route.fulfill({ response, json: body });
  });
  await page.route("**/api/duplicates", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...((await response.json()) as object), same: 0, different: 0, skip: 0 } });
  });
  await page.route("**/api/orientation/turns", async (route) => route.fulfill({ response: await route.fetch(), json: { turns: [] } }));
  await page.route("**/api/decisions?*", async (route) => route.fulfill({ response: await route.fetch(), json: { decisions: [], newest: 0 } }));
}

test.describe("a first visit", () => {
  test.use({ storageState: { cookies: [], origins: [] } });

  test("opens the guide by itself once, and not after a reload", async ({ page }) => {
    await unused(page);
    await page.goto(`${SMALL}/#/`);
    await expect(dialog(page)).toBeVisible();
    expect(await stored(page)).toBeNull();
    await dialog(page).getByRole("button", { name: "Close" }).click();
    await expect(dialog(page)).toBeHidden();
    expect(await stored(page)).toBe("1");
    await page.reload();
    await page.locator('[data-step="people"]').waitFor();
    await page.waitForLoadState("networkidle");
    await expect(dialog(page)).toBeHidden();
  });
});

test("by keyboard alone it opens, moves through its links, closes on Escape, and gives the focus back", async ({ page }) => {
  await page.goto(`${SMALL}/#/`);
  await page.locator('[data-step="people"]').waitFor();
  const button = opener(page);
  for (let step = 0; step < 20 && !(await button.evaluate((element) => element === document.activeElement)); step += 1) await page.keyboard.press("Tab");
  await expect(button).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(dialog(page)).toBeFocused();
  const links = dialog(page).getByRole("link");
  await expect(links).toHaveCount(5);
  for (let index = 0; index < 5; index += 1) {
    await page.keyboard.press("Tab");
    await expect(links.nth(index)).toBeFocused();
  }
  await page.keyboard.press("Escape");
  await expect(dialog(page)).toBeHidden();
  await expect(button).toBeFocused();
});

test("a step's link closes the guide and goes to its page", async ({ page }) => {
  await page.goto(`${SMALL}/#/`);
  await opener(page).click();
  await dialog(page).getByRole("link", { name: "Open Orientation" }).click();
  await expect(dialog(page)).toBeHidden();
  await expect(page).toHaveURL(/#\/orientation/);
  await expect(page.locator('nav [aria-current="page"]')).toHaveText("Orientation");
});

for (const theme of ["dark", "light"] as const) {
  for (const [size, viewport] of [
    ["desktop", { width: 1280, height: 800 }],
    ["phone", { width: 375, height: 667 }],
  ] as const) {
    test(`fits the ${size} screen in the ${theme} theme`, async ({ page }) => {
      await page.setViewportSize(viewport);
      await useTheme(page, theme);
      await page.goto(`${SMALL}/#/`);
      await page.locator('[data-step="people"]').waitFor();
      // Two rows on a phone, the title's and the page links'.
      const header = (await page.locator("header").boundingBox())!;
      expect(header.height).toBeLessThanOrEqual(size === "phone" ? 90 : 46);
      await page.screenshot({ path: `${OUT}/guide-header-${size}-${theme}.png` });
      await opener(page).click();
      await expect(dialog(page).getByTestId("guide-work")).toBeVisible();
      await expect(dialog(page).getByText(/^(Done|Not done yet)$/)).toHaveCount(4);
      const box = (await dialog(page).boundingBox())!;
      expect(box.x).toBeGreaterThanOrEqual(0);
      expect(box.y).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width).toBeLessThanOrEqual(viewport.width);
      expect(box.y + box.height).toBeLessThanOrEqual(viewport.height);
      await expect(dialog(page).getByRole("button", { name: "Close" })).toBeInViewport({ ratio: 1 });
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(viewport.width);
      await page.screenshot({ path: `${OUT}/guide-${size}-${theme}.png` });
      const body = dialog(page).locator("ol").locator("..");
      expect(await body.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
      if (size === "phone") {
        expect(await body.evaluate((element) => element.scrollHeight > element.clientHeight)).toBe(true);
        await body.evaluate((element) => element.scrollTo(0, element.scrollHeight));
        await expect(dialog(page).getByText("records which photos are copies")).toBeInViewport();
        await page.screenshot({ path: `${OUT}/guide-${size}-${theme}-end.png` });
      }
    });
  }
}
