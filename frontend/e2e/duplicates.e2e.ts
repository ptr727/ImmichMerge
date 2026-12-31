import { readFile } from "node:fs/promises";
import { expect, test, type Page } from "@playwright/test";
import { SMALL } from "./env";
import { APP, chooseLayout } from "./helpers";

const same = (page: Page) => page.getByRole("button", { name: /^Same/ });
const different = (page: Page) => page.getByRole("button", { name: /^Different/ });
const strip = (page: Page) => page.getByTestId("last-answer");
const shownPair = (page: Page) => page.getByTestId("pair").getAttribute("data-pair");

// A revisited pair's stored answer is enabled before its pictures load, so only both answers together say they have.
async function ready(page: Page): Promise<string> {
  await expect(same(page)).toHaveAttribute("aria-disabled", "false");
  await expect(different(page)).toHaveAttribute("aria-disabled", "false");
  return (await shownPair(page)) ?? "";
}

async function stacksClearOfTheAnswers(page: Page): Promise<void> {
  const full = page.viewportSize();
  await page.setViewportSize({ width: 480, height: 700 });
  const [first, second] = await Promise.all((await page.getByTestId("pair-frame").all()).map((frame) => frame.boundingBox()));
  const answers = await page.getByTestId("answer-bar").boundingBox();
  expect(first!.y + first!.height).toBeLessThanOrEqual(second!.y);
  expect(second!.y + second!.height).toBeLessThanOrEqual(answers!.y);
  if (full !== null) await page.setViewportSize(full);
}

async function answersStayClearOfThePhotos(page: Page): Promise<void> {
  const full = page.viewportSize();
  await page.getByRole("button", { name: "Find pairs", exact: true }).click();
  await ready(page);
  for (const size of [{ width: 1280, height: 420 }, { width: 800, height: 420 }, { width: 480, height: 600 }]) {
    await page.setViewportSize(size);
    const answers = page.getByTestId("answer-bar");
    await answers.scrollIntoViewIfNeeded();
    const bar = await answers.boundingBox();
    for (const frame of await page.getByTestId("pair-frame").all()) {
      const box = await frame.boundingBox();
      expect(box!.y + box!.height, `${size.width}x${size.height}`).toBeLessThanOrEqual(bar!.y);
    }
    await expect(page.getByRole("button", { name: /^Same/ })).toBeInViewport({ ratio: 1 });
  }
  if (full !== null) await page.setViewportSize(full);
}

// Visits the grid and comes back without an answer, with `first` on screen before and after.
async function looksThroughTheGrid(page: Page, first: string): Promise<void> {
  await chooseLayout(page, "Grid");
  const cards = page.locator("[data-card]");
  await expect(cards).toHaveCount(4);
  await expect(cards.first()).toBeFocused();
  await expect(cards.first()).toHaveAttribute("data-card", first);
  const [left, right] = await Promise.all((await cards.first().locator("figure").all()).map((photo) => photo.boundingBox()));
  expect(left!.x + left!.width).toBeLessThanOrEqual(right!.x);
  await expect(page.getByTestId("duplicate-grid")).not.toContainText(/engine|score|signature|alignment|unsure/i);
  await page.keyboard.press("ArrowRight");
  await expect(cards.nth(1)).toBeFocused();
  const second = await cards.nth(1).getAttribute("data-card");
  await page.keyboard.press("z");
  await expect(page.getByTestId("pair")).toHaveAttribute("data-pair", second!);
  await page.getByRole("button", { name: "Back to the grid" }).click();
  await expect(cards.nth(1)).toBeFocused();
  await page.keyboard.press("ArrowLeft");
  await chooseLayout(page, "One at a time");
  await expect(page.getByTestId("pair")).toHaveAttribute("data-pair", first);
}

// How many pairs stand across at each card size, and that the focused card's photos and answers fit the screen.
async function sizesTheCards(page: Page): Promise<void> {
  const card = page.locator("[data-card]");
  const columns = () => page.getByTestId("duplicate-grid").locator(":scope > div").evaluate((grid) => getComputedStyle(grid).gridTemplateColumns.split(" ").length);
  for (const [width, height, across] of [
    [1280, 720, { Small: 3, Medium: 2, Large: 1 }],
    [1920, 1080, { Small: 4, Medium: 3, Large: 2 }],
  ] as const) {
    await page.setViewportSize({ width, height });
    for (const [size, expected] of Object.entries(across)) {
      await page.getByRole("radio", { name: `${size} cards` }).click();
      await expect.poll(columns).toBe(expected);
      await expect(card.getByRole("button", { name: /^Skip/ })).toBeInViewport({ ratio: 1 });
      await expect(card.getByRole("button", { name: "Open Photo A in One at a time" })).toBeInViewport({ ratio: 1 });
      expect((await card.getByTestId("card-status").boundingBox())!.height).toBe(48);
    }
    await page.getByRole("radio", { name: "Medium cards" }).click();
    expect((await card.getByRole("button", { name: "Open Photo A in One at a time" }).boundingBox())!.width).toBeGreaterThan(290);
  }
}

test.afterAll(async ({ request }) => {
  const document = (await (await request.get(`${SMALL}/api/duplicates`)).json()) as { state: string };
  if (document.state === "running") expect((await request.post(`${SMALL}/api/duplicates/stop`, { data: {} })).ok()).toBe(true);
});

test("finds pairs, takes answers by key, goes back, and exports them", async ({ page }) => {
  await page.goto(`${SMALL}/#/duplicates`);
  await expect(page.getByTestId("duplicates-empty")).toContainText("Press Find pairs");
  await expect(page.getByRole("button", { name: "Export" })).toBeDisabled();

  await page.getByRole("button", { name: "Find pairs", exact: true }).click();
  await expect(page.getByTestId("duplicates-state")).toHaveText("Finished", { timeout: 60_000 });
  await expect(page.getByTestId("duplicates-done")).toHaveText("4 pairs compared");
  await expect(page.getByTestId("duplicates-queued")).toHaveText("4 queued");
  await expect(page.getByTestId("count-waiting")).toHaveText("4");

  const first = await ready(page);
  await expect(page.getByTestId("duplicates-page")).not.toContainText(/engine|score|signature|alignment|unsure/i);
  await looksThroughTheGrid(page, first);
  await expect(page.getByRole("img", { name: "Photo A of the pair" })).toBeVisible();
  await stacksClearOfTheAnswers(page);
  const progress = page.getByTestId("answer-progress");
  await expect(progress).toContainText("0 of 4 answered, 4 left");
  await page.getByRole("button", { name: "Next pair" }).click();
  await expect(page.getByTestId("pair")).not.toHaveAttribute("data-pair", first);
  await page.getByRole("button", { name: "Previous pair" }).click();
  await expect(page.getByTestId("pair")).toHaveAttribute("data-pair", first);
  await expect(strip(page)).toHaveText("This pair is not answered yet.");
  await ready(page);
  await page.keyboard.press("z");
  for (const frame of await page.getByTestId("pair-frame").all()) await expect(frame).toHaveAttribute("data-scale", "3.00");
  for (const full of await page.getByTestId("full-picture").all()) {
    await expect(full).toHaveAttribute("src", /\?size=fullsize$/);
    await expect(full).toHaveCSS("opacity", "1");
  }

  await page.keyboard.press("ArrowRight");
  await expect(page.getByTestId("pair")).toHaveAttribute("data-pair", first);
  await page.keyboard.press("s");
  await expect(strip(page)).toContainText("Last answer: Same");
  await expect(progress).toContainText("1 of 4 answered, 3 left");
  await expect(strip(page)).toContainText("signature engine:");
  await expect(strip(page)).toContainText("alignment engine:");
  const second = await ready(page);
  expect(second).not.toBe(first);
  for (const frame of await page.getByTestId("pair-frame").all()) await expect(frame).toHaveAttribute("data-scale", "1.00");

  await page.keyboard.press("d");
  await expect(strip(page)).toContainText("Last answer: Different");
  const third = await ready(page);
  await page.keyboard.press("k");
  await expect(strip(page)).toHaveText("Last answer: Skipped");

  await page.keyboard.press("b");
  await expect(page.getByTestId("pair")).toHaveAttribute("data-pair", third);
  await page.keyboard.press("b");
  await expect(page.getByTestId("pair")).toHaveAttribute("data-pair", second);
  await page.keyboard.press("b");
  await expect(page.getByTestId("pair")).toHaveAttribute("data-pair", first);
  await expect(same(page)).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByTestId("revisit-note")).toContainText("leaves the pair out of the export");
  await ready(page);
  await page.keyboard.press("d");
  await expect(page.getByTestId("pair")).toHaveAttribute("data-pair", second);
  await expect(page.getByTestId("count-revised")).toHaveText("1");

  const [download] = await Promise.all([page.waitForEvent("download"), page.getByRole("link", { name: "Export" }).click()]);
  expect(download.suggestedFilename()).toBe("duplicate-pairs.jsonl");
  const lines = (await readFile(await download.path(), "utf-8")).trim().split("\n");
  expect(lines.map((line) => JSON.parse(line) as { first: string; second: string; category: string })).toEqual([
    { first: second.split(":")[0], second: second.split(":")[1], category: "control" },
  ]);
});

test("analyzes the photos, keeps the result over a reload, and leaves the pipeline nothing to analyze", async ({ page }) => {
  await page.goto(`${SMALL}/#/duplicates`);
  const state = page.getByTestId("analysis-state");
  await expect(state).toHaveText(/^(Idle|Finished|Stopped)$/);
  await page.getByRole("button", { name: "Start photo analysis" }).click();
  await expect(state).toHaveText("Finished", { timeout: 60_000 });
  await expect(page.getByTestId("analysis-counts")).toHaveText(/^\d+ already analyzed, 0 skipped$/);
  await page.reload();
  await expect(state).toHaveText("Finished");
  await answersStayClearOfThePhotos(page);
  await page.getByRole("link", { name: "Pipeline", exact: true }).click();
  const step = page.locator('[data-step="analyze"]');
  await expect(step.getByTestId("step-work")).toHaveText("0 photos to analyze");
  await step.getByRole("link", { name: "Open Duplicates" }).click();
  await expect(page.getByTestId("duplicates-page")).toBeVisible();
});

// The save is served here, since later specs need the last pair to stay waiting.
test("answers a card in the grid by pointer, and keeps the focus on it", async ({ page }) => {
  await page.route("**/api/duplicates/answers", (route) => {
    const sent = route.request().postDataJSON() as { first: string; second: string; answer: string };
    return route.fulfill({ headers: APP, json: { ...sent, category: "control", verdicts: { alignment: { outcome: "different", score: 0.1 } }, superseded_by: null } });
  });
  await page.goto(`${SMALL}/#/duplicates`);
  await chooseLayout(page, "Grid");
  const card = page.locator("[data-card]");
  await expect(card).toHaveCount(1);
  await expect(card.getByRole("button", { name: /^Different/ })).toHaveAttribute("aria-disabled", "false");
  const before = await card.boundingBox();
  await card.getByRole("button", { name: /^Different/ }).click();
  await expect(card.getByTestId("card-answer")).toContainText("Answer: Different");
  await expect(card.getByTestId("card-answer")).toContainText("alignment engine:");
  await expect(card).toBeFocused();
  expect(await card.boundingBox()).toEqual(before);
  await sizesTheCards(page);
  await page.setViewportSize({ width: 390, height: 800 });
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBe(0);
  await expect.poll(() => page.getByTestId("duplicate-grid").evaluate((grid) => grid.scrollWidth - grid.clientWidth)).toBe(0);
});
