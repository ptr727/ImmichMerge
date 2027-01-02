import { expect, test, type Page } from "@playwright/test";
import { DEFAULT_SLIDER, filterCandidates, type Filters } from "../src/logic";
import { modeFrom, presetChips } from "../src/people";
import type { Candidate } from "../src/types";
import { OUT, README } from "./env";
import { cards, chooseLayout, people, putSetting, singlePhoto, suspectsOf } from "./helpers";

const TURNED = process.env.E2E_README_TURNED ?? "";
const TURN = Number(process.env.E2E_README_TURN ?? "0");
const PAIR = (process.env.E2E_README_PAIR ?? "").split(",").sort().join(":");
const SCAN_MS = 300_000;
const OPENING: Filters = { kind: "both", closeOnly: false, ...presetChips(modeFrom(null)), includeHidden: true, minFaces: 1, maxDistance: DEFAULT_SLIDER };

test.use({ viewport: { width: 1280, height: 800 }, deviceScaleFactor: 2 });
test.skip(README === "", "the README screenshots need the tool that scripts/tier2.py --screenshots starts");

async function read<T>(path: string): Promise<T> {
  const response = await fetch(`${README}${path}`);
  if (!response.ok) throw new Error(`GET ${path} answered ${response.status}`);
  return (await response.json()) as T;
}

// Starts a background scan through its route, and waits for it to end well.
async function scan(page: Page, start: string, state: string): Promise<void> {
  const response = await page.request.post(`${README}${start}`, { data: {} });
  expect(response.ok(), `POST ${start} answered ${response.status()}`).toBe(true);
  await expect.poll(async () => (await read<{ state: string }>(state)).state, { timeout: SCAN_MS, intervals: [1000] }).not.toBe("running");
  expect(await read(state)).toMatchObject({ state: "finished", error: null });
}

async function take(page: Page, name: string): Promise<void> {
  await page.waitForLoadState("networkidle");
  await page.waitForFunction(() => [...document.images].every((image) => image.complete), undefined, { timeout: 30_000 });
  const broken = await page.evaluate(() => [...document.images].filter((image) => image.getAttribute("src") && image.naturalWidth === 0).map((image) => image.src));
  expect(broken).toEqual([]);
  // A press leaves the pointer over its control, and with it a hover the picture would keep.
  await page.mouse.move(0, 0);
  await expect(page.getByRole("alert")).toHaveCount(0);
  await page.screenshot({ path: `${OUT}/${name}.png` });
}

test("README screenshots", async ({ page }) => {
  test.setTimeout(900_000);
  await putSetting(README, "theme", "light");

  // The pipeline comes first, as a first run shows it, before any scan.
  await page.goto(`${README}/#/`);
  await expect(page.locator('[data-step="setup"]')).toHaveAttribute("data-state", "ready", { timeout: 60_000 });
  await expect(page.locator('[data-step="jobs"]')).toHaveAttribute("data-state", "ready", { timeout: 60_000 });
  await expect(page.locator('[data-step="people"] [data-testid="step-work"]')).toContainText("with no name");
  await take(page, "pipeline");

  const named = (await people(README, 500)).filter((person) => person.name !== null);
  expect(named.length).toBeGreaterThanOrEqual(4);
  const byCandidatesInView = await Promise.all(
    named.map(async (person) => {
      const { candidates } = await read<{ candidates: Candidate[] }>(`/api/candidates?anchor=${person.id}`);
      const distances = candidates.map((candidate) => candidate.best_distance);
      return { person, distances, inView: filterCandidates(candidates, OPENING).length };
    }),
  );
  byCandidatesInView.sort((a, b) => b.inView - a.inView || a.person.name!.localeCompare(b.person.name!));
  const { person, inView: expected } = byCandidatesInView[0];
  const found = byCandidatesInView.map((entry) => `${entry.person.name}: ${entry.distances.map((distance) => distance.toFixed(2)).join(" ") || "none"}`).join(", ");
  expect(expected, `candidate distances found: ${found}`).toBeGreaterThanOrEqual(2);
  await page.goto(`${README}/#/workbench?anchor=${person.id}`);
  const count = page.getByTestId("candidate-count");
  await expect(count).toHaveText(`${expected} candidates`);
  await expect(cards(page)).toHaveCount(expected);
  const picked = Math.min(3, expected);
  for (let index = 0; index < picked; index += 1) await cards(page).nth(index).click();
  await expect(page.getByTestId("selected-count")).toContainText(`${picked}`);
  await expect(page.getByRole("button", { name: /^Merge/ })).toBeEnabled();
  // The inspector shows these only once its own reads have answered, which the image check cannot see.
  await expect(page.getByRole("img", { name: "Source photo" })).toBeVisible();
  await expect(page.getByTestId("photo-boxes")).toBeVisible();
  await take(page, "workbench");

  await scan(page, "/api/orientation/rotation", "/api/orientation/rotation");
  const proposed = (await suspectsOf(README)).suspects;
  expect(proposed.find((suspect) => suspect.asset_id === TURNED)).toMatchObject({ proposed_turn: TURN });
  await page.goto(`${README}/#/orientation`);
  await chooseLayout(page, "One at a time");
  const shown = singlePhoto(page);
  await shown.waitFor();
  for (let step = 0; step < proposed.length && (await shown.getAttribute("data-asset-id")) !== TURNED; step += 1) {
    const before = await shown.getAttribute("data-asset-id");
    await page.keyboard.press("ArrowRight");
    await expect(shown).not.toHaveAttribute("data-asset-id", before!);
  }
  await expect(shown).toHaveAttribute("data-asset-id", TURNED);
  await expect(shown.getByRole("button", { name: new RegExp(`^Turn ${TURN}° clockwise`) })).toContainText("Proposed");
  await take(page, "orientation");

  await scan(page, "/api/duplicates/find", "/api/duplicates");
  const { waiting } = await read<{ waiting: number }>("/api/duplicates");
  await page.goto(`${README}/#/duplicates`);
  const pair = page.getByTestId("pair");
  await pair.waitFor();
  // Passing a pair over answers nothing, so the pair of the shot is reached with every answer still open.
  for (let step = 0; step < waiting && (await pair.getAttribute("data-pair")) !== PAIR; step += 1) {
    const before = await pair.getAttribute("data-pair");
    await page.keyboard.press("ArrowRight");
    await expect(pair).not.toHaveAttribute("data-pair", before!);
  }
  await expect(pair).toHaveAttribute("data-pair", PAIR);
  await expect(page.getByRole("button", { name: /^Same/ })).toHaveAttribute("aria-disabled", "false");
  await expect(page.getByTestId("count-same")).toHaveText("0");
  await expect(page.getByTestId("count-different")).toHaveText("0");
  await take(page, "duplicates");
});
