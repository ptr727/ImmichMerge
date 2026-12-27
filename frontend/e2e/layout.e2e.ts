import { expect, test, type Page } from "@playwright/test";
import { MERGE, SMALL } from "./env";
import { candidatesOf, cards, openWorkbench, people, personCards, pickAnchor, setSlider } from "./helpers";

const SMALLEST_TEXT = 13;
const LABEL_GAP_LIMIT = 200;
const COLUMN_WIDTH = 896;

async function smallText(page: Page): Promise<string[]> {
  return page.evaluate((smallest) => {
    const found = new Set<string>();
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node !== null; node = walker.nextNode()) {
      const element = node.parentElement;
      const text = node.textContent?.trim() ?? "";
      if (element === null || text === "" || element.closest("option, script, style") !== null) continue;
      if (!element.checkVisibility({ checkVisibilityCSS: true })) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      if (range.getClientRects().length === 0) continue;
      const size = Number.parseFloat(getComputedStyle(element).fontSize);
      if (size < smallest) found.add(`${size}px <${element.tagName.toLowerCase()} class="${element.getAttribute("class") ?? ""}"> ${text.slice(0, 40)}`);
    }
    return [...found];
  }, SMALLEST_TEXT);
}

const PAGE_LINKS_SCROLL_BY_DESIGN = 'nav[aria-label="Pages"]';

async function scrolledBoxes(page: Page): Promise<string[]> {
  return page.evaluate((allowed) => {
    return [...document.querySelectorAll("*")]
      .filter((element) => {
        const scrolls = ["auto", "scroll"].includes(getComputedStyle(element).overflowX);
        return (scrolls || element.matches('[role="radiogroup"]')) && element.scrollWidth > element.clientWidth && !element.matches(allowed);
      })
      .map((element) => `<${element.tagName.toLowerCase()} class="${element.getAttribute("class") ?? ""}"> ${element.scrollWidth} in ${element.clientWidth}`);
  }, PAGE_LINKS_SCROLL_BY_DESIGN);
}

async function showGroups(page: Page): Promise<void> {
  await page.getByRole("button", { name: "Group", exact: true }).click();
  await expect(page.getByTestId("grouping-state")).toHaveText(/^Done/, { timeout: 60_000 });
  await page.getByTestId("group-row").first().waitFor();
}

async function showPair(page: Page): Promise<void> {
  const pair = page.getByTestId("pair");
  await expect(pair.or(page.getByTestId("duplicates-empty").filter({ hasNotText: "Reading" }))).toBeVisible();
  if (!(await pair.isVisible())) await page.getByRole("button", { name: "Find pairs", exact: true }).click();
  await pair.waitFor({ timeout: 60_000 });
}

const statusCard = (page: Page, title: string) => page.locator("section", { has: page.getByRole("heading", { name: title, level: 2, exact: true }) });

async function everyPage(page: Page, visit: (name: string) => Promise<void>): Promise<void> {
  const anchor = await pickAnchor(SMALL);
  const pages: [string, string, () => Promise<unknown>][] = [
    ["pipeline", "#/", () => page.locator('[data-step="people"]').waitFor()],
    ["people browser", "#/workbench", () => personCards(page).first().waitFor()],
    ["candidates", `#/workbench?anchor=${anchor}`, () => cards(page).first().waitFor()],
    ["faces", `#/workbench?anchor=${anchor}&view=faces`, () => page.locator("[data-face]").first().waitFor()],
    ["groups", "#/groups", () => showGroups(page)],
    ["orientation", "#/orientation", () => page.locator('[data-testid="suspect-grid"] [data-asset-id]').first().waitFor()],
    ["duplicates", "#/duplicates", () => showPair(page)],
    ["status", "#/status", () => Promise.all([page.getByRole("list", { name: "Setup items" }).waitFor(), statusCard(page, "Tool").waitFor(), page.getByTestId("recent-merges").or(page.getByText("No merge has run yet.")).waitFor()])],
    ["settings", "#/settings", () => Promise.all([page.getByRole("heading", { name: "Changing Immich settings" }).waitFor(), page.getByRole("heading", { name: "Theme" }).waitFor()])],
  ];
  for (const [name, hash, ready] of pages) {
    await page.goto(`${SMALL}/${hash}`);
    await ready();
    await visit(name);
  }
}

test("on a wide screen a Status value stands beside its label", async ({ page }) => {
  await page.setViewportSize({ width: 2560, height: 1300 });
  await page.goto(`${SMALL}/#/status`);
  await statusCard(page, "Tool").waitFor();
  const labels: [string, string][] = [
    ["Immich", "URL"],
    ["Immich", "Version"],
    ["API key", "Present"],
    ["API key", "Merge mode"],
    ["Tool", "Config directory"],
    ["Tool", "Merge chunk size"],
  ];
  for (const [card, label] of labels) {
    const gap = await statusCard(page, card)
      .getByText(label, { exact: true })
      .evaluate((element) => {
        const textBox = (node: Element) => {
          const range = document.createRange();
          range.selectNodeContents(node);
          return range.getBoundingClientRect();
        };
        return textBox(element.nextElementSibling as Element).left - textBox(element).right;
      });
    expect(gap, label).toBeGreaterThan(0);
    expect(gap, label).toBeLessThan(LABEL_GAP_LIMIT);
  }
});

test("Status, Settings and Pipeline share one centered column", async ({ page }) => {
  await page.setViewportSize({ width: 2560, height: 1300 });
  const columns: [string, () => ReturnType<Page["locator"]>][] = [
    ["status", () => statusCard(page, "Setup")],
    ["settings", () => page.getByLabel("Search settings")],
    ["pipeline", () => page.locator('[data-step="setup"]')],
  ];
  const edges: number[][] = [];
  for (const [name, content] of columns) {
    await page.goto(`${SMALL}/#/${name === "pipeline" ? "" : name}`);
    const box = await content().boundingBox();
    const title = await page.getByRole("heading", { level: 2, name: new RegExp(`^${name}$`, "i") }).boundingBox();
    edges.push([box!.x, box!.width, title!.x]);
    expect(Math.abs(box!.x + box!.width / 2 - 2560 / 2), name).toBeLessThanOrEqual(10);
    expect([box!.width, title!.x], name).toEqual([COLUMN_WIDTH, box!.x]);
  }
  expect(edges).toEqual([edges[0], edges[0], edges[0]]);
});

test("beside a 15 px scroll bar the inspector keeps the distance on the tiles' row", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await openWorkbench(page, SMALL, await pickAnchor(SMALL));
  await page.addStyleTag({ content: '[data-testid="inspector"] { padding-right: calc(1rem + 15px) !important; }' });
  const compare = page.getByTestId("inspector").getByRole("region", { name: "Compare" });
  const tile = (await compare.locator("figure").last().boundingBox())!;
  const distance = (await compare.getByTestId("inspector-distance").boundingBox())!;
  expect(distance.x).toBeGreaterThan(tile.x + tile.width);
  expect(distance.y).toBeLessThan(tile.y + tile.height);
});

test("no page scrolls sideways on a phone, and the header keeps one height with the current link in view", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 800 });
  const heights = new Set<number>();
  await everyPage(page, async (name) => {
    const widths = await page.evaluate(() => [document.documentElement.scrollWidth, window.innerWidth]);
    expect(widths[0], name).toBe(widths[1]);
    expect(await scrolledBoxes(page), name).toEqual([]);
    heights.add((await page.locator("header").boundingBox())!.height);
    await expect(page.locator('nav [aria-current="page"]'), name).toBeInViewport({ ratio: 0.99 });
  });
  expect(heights.size).toBe(1);
});

test("no page shows text under the smallest size", async ({ page }) => {
  await everyPage(page, async (name) => {
    expect(await smallText(page), name).toEqual([]);
  });
});

test("the key grant dialog shows no text under the smallest size", async ({ page }) => {
  await page.goto(`${SMALL}/#/status`);
  await page.getByRole("button", { name: "Grant missing permissions" }).click();
  await page.getByRole("button", { name: "Grant", exact: true }).waitFor();
  expect(await smallText(page), "key grant").toEqual([]);
});

test("the merge and move confirmations show no text under the smallest size", async ({ page }) => {
  const dialog = page.getByTestId("merge-dialog");
  const anchor = await pickAnchor(SMALL);
  await openWorkbench(page, SMALL, anchor);
  await setSlider(page, 1);
  await cards(page).first().click();
  await page.keyboard.press("m");
  await dialog.waitFor();
  expect(await smallText(page), "merge").toEqual([]);

  await page.goto(`${SMALL}/#/workbench?anchor=${anchor}&view=faces`);
  await page.locator("[data-face]").first().waitFor();
  await page.keyboard.press("ArrowRight");
  await page.keyboard.press("Space");
  await page.keyboard.press("m");
  await page.getByTestId("move-send").waitFor();
  expect(await smallText(page), "move").toEqual([]);
});

test("the merge report and the undo confirmation show no text under the smallest size", async ({ page }) => {
  test.skip(MERGE === "", "needs the live stub that E2E_MERGE_URL names");
  const post = async (path: string, body: object) => {
    const response = await fetch(`${MERGE}${path}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    expect(response.ok).toBe(true);
    return (await response.json()) as { run_id: string };
  };
  const done = (id: string) => expect.poll(async () => ((await (await fetch(`${MERGE}/api/merge/${id}`)).json()) as { state: string }).state, { timeout: 60_000 }).toBe("done");
  const anchor = (await people(MERGE, 50)).at(-1)!.id;
  const person = (await candidatesOf(MERGE, anchor)).find((candidate) => candidate.kind === "person")!;
  const merge = await post("/api/merge", { anchor_id: anchor, person_ids: [person.id], face_ids: [] });
  await done(merge.run_id);
  try {
    await page.goto(`${MERGE}/#/status`);
    await page.getByTestId("recent-merges").getByRole("button").first().click();
    await page.getByTestId("undo-open").waitFor();
    expect(await smallText(page), "report").toEqual([]);
    await page.getByTestId("undo-open").click();
    await page.getByRole("button", { name: "Undo merge" }).waitFor();
    expect(await smallText(page), "undo").toEqual([]);
  } finally {
    await done((await post(`/api/merge/${merge.run_id}/undo`, {})).run_id);
  }
});
