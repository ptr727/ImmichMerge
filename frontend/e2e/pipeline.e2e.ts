import { expect, test, type Page } from "@playwright/test";
import { SMALL } from "./env";
import { cards, people } from "./helpers";

const step = (page: Page, id: string) => page.locator(`[data-step="${id}"]`);

async function busyQueue(page: Page): Promise<void> {
  await page.route("**/api/pipeline*", async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as { queues: unknown[] };
    body.queues = [{ name: "faceDetection", active: 2, waiting: 1234, held: 0, paused: false, busy: true }];
    await route.fulfill({ response, json: body });
  });
}

test("lands on the pipeline, with six steps and the setup items", async ({ page }) => {
  await page.goto(`${SMALL}/`);
  await expect(page.getByTestId("pipeline-page")).toBeVisible();
  await expect(page.getByRole("heading", { level: 3 })).toHaveText([
    "1. Check setup",
    "2. Wait for Immich's jobs",
    "3. Analyze the library",
    "4. Fix orientation",
    "5. Merge duplicate photos",
    "6. Merge people",
  ]);
  await expect(step(page, "analyze")).toContainText("Ready");
  await expect(step(page, "analyze").getByTestId("step-work")).toContainText("to analyze");
  await expect(step(page, "jobs")).toContainText("Ready");
  await expect(step(page, "setup")).toContainText("Ready");
  await expect(step(page, "setup")).toContainText("1 optional item is off.");
  await expect(step(page, "orientation")).toContainText("Ready");
  await expect(step(page, "orientation")).toContainText("Limited without: Permission to detect faces again.");
  await expect(step(page, "people")).toContainText("Ready");
  await expect(step(page, "people").getByTestId("step-work")).toContainText("with no name");
  await expect(step(page, "orientation").getByTestId("step-work")).toContainText("queued photo");
  const items = step(page, "setup").getByRole("listitem");
  await expect(items).toHaveCount(1);
  await expect(items).toHaveAttribute("data-check", "permissions_detect");
  await expect(items).toContainText("Optional");
  await expect(items).toContainText("Not granted: job.create.");
  await expect(items.getByRole("link")).toHaveAttribute("href", /\/user-settings\?isOpen=api-keys$/);
  await expect(page.getByTestId("step-banner")).toHaveCount(0);

  await step(page, "setup").getByRole("link", { name: "Open Status for all setup items" }).click();
  await expect(page.getByRole("heading", { name: "Status", level: 2 })).toBeVisible();
  const item = page.locator('[data-check="permissions_detect"]');
  await expect(item).toContainText("Not granted: job.create.");
  await expect(item.getByRole("link", { name: "Edit the API key in Immich" })).toHaveAttribute("href", /\/user-settings\?isOpen=api-keys$/);
  await expect(page.locator('[data-check="immich"]')).toContainText("Pass");
  const card = page.locator("section", { has: page.getByRole("heading", { name: "API key", level: 2 }) });
  await expect(card).toContainText("1 missing");
  await expect(card.getByRole("listitem").filter({ hasText: /^job\.create$/ })).toBeVisible();
});

test("opens each built step, and Back returns through the history", async ({ page }) => {
  await page.goto(`${SMALL}/#/`);
  await step(page, "people").getByRole("link", { name: "Open the workbench" }).click();
  await expect(page.getByTestId("people-browser")).toBeVisible();
  await expect(page).toHaveURL(/#\/workbench$/);
  await page.goBack();
  await expect(page.getByTestId("pipeline-page")).toBeVisible();
  await page.goForward();
  await expect(page.getByTestId("people-browser")).toBeVisible();
  await page.getByRole("link", { name: "Pipeline", exact: true }).click();
  await step(page, "duplicates").getByRole("link", { name: "Open Duplicates" }).click();
  await expect(page.getByTestId("duplicates-page")).toBeVisible();
});

test("an unknown address opens the pipeline", async ({ page }) => {
  await page.goto(`${SMALL}/#/nowhere`);
  await expect(page.getByTestId("pipeline-page")).toBeVisible();
});

test("a later step names a busy queue on one line that leaves the workbench inside 1280x720", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await busyQueue(page);
  const [person] = await people(SMALL, 1);
  await page.goto(`${SMALL}/#/workbench?anchor=${person.id}`);
  const banner = page.getByTestId("step-banner");
  await expect(banner).toContainText("Step 2, Wait for Immich's jobs, is not ready: Face detection still has work.");
  await cards(page).first().waitFor();
  const box = await banner.boundingBox();
  expect(box?.height).toBeLessThanOrEqual(32);
  const overflow = await page.evaluate(() => ({ x: document.documentElement.scrollWidth - innerWidth, y: document.documentElement.scrollHeight - innerHeight }));
  expect(overflow).toEqual({ x: 0, y: 0 });
  const inspector = await page.getByTestId("inspector-panel").boundingBox();
  expect(inspector === null ? 0 : inspector.y + inspector.height).toBeLessThanOrEqual(720);
  await banner.getByRole("link", { name: "Open Pipeline" }).click();
  await expect(step(page, "jobs").locator('[data-queue="faceDetection"]')).toContainText("1,234");
  await expect(step(page, "jobs").getByRole("link", { name: "Face detection" })).toHaveAttribute("href", /\/admin\/queues$/);
});

test("shows no banner for a failed item the page can work without", async ({ page }) => {
  const read = page.waitForResponse((response) => response.url().endsWith("/api/pipeline?work=false"));
  await page.goto(`${SMALL}/#/orientation`);
  await (await read).finished();
  await expect(page.getByTestId("orientation-page")).toBeVisible();
  await page.evaluate(() => new Promise((done) => setTimeout(done, 250)));
  await expect(page.getByTestId("step-banner")).toHaveCount(0);
});

test("names a failed setup item the page cannot work without", async ({ page }) => {
  await page.route("**/api/pipeline*", async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as { checks: { key: string; state: string }[] };
    for (const check of body.checks) {
      if (check.key === "permissions_rotate") check.state = "fail";
    }
    await route.fulfill({ response, json: body });
  });
  await page.goto(`${SMALL}/#/orientation`);
  await expect(page.getByTestId("step-banner")).toContainText("Step 1, Check setup, is not ready: Permissions to turn photos failed.");
});
