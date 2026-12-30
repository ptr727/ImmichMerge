import { readFile } from "node:fs/promises";
import { expect, test, type Page } from "@playwright/test";
import { SMALL } from "./env";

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
