import { expect, type Page, type Route } from "@playwright/test";
import { BASE } from "./env";

export interface PersonSummary {
  id: string;
  name: string | null;
  face_count: number;
}

export const APP = { "ImmichMerge-Answer": "app" };

const PROBE = "/?interception-probe";
const isProbe = (url: URL) => `${url.pathname}${url.search}` === PROBE;

// Returns once the loaded page's requests reach its routes.
// The first route added after the page has loaded can miss a request sent right after it, on a busy machine.
export async function interceptionReady(page: Page): Promise<void> {
  await page.route(isProbe, (route) => route.fulfill({ status: 204 }));
  await expect.poll(() => page.evaluate((url) => fetch(url).then((response) => response.status), PROBE)).toBe(204);
  await page.unroute(isProbe);
}

export async function holdRoute(page: Page, url: string, answer: (route: Route) => Promise<void> = (route) => route.continue()): Promise<() => void> {
  let release = () => {};
  const held = new Promise<void>((resolve) => (release = resolve));
  await page.route(url, async (route) => {
    await held;
    await answer(route);
  });
  if (page.url() !== "about:blank") await interceptionReady(page);
  return release;
}

export async function people(base: string, limit = 50): Promise<PersonSummary[]> {
  const response = await fetch(`${base}/api/people?limit=${limit}`);
  return ((await response.json()) as { people: PersonSummary[] }).people;
}

export const askedByAction = (url: string) => url.includes("/api/") && !url.endsWith("/api/merge/current");

export async function candidateCount(base: string, anchor: string): Promise<number> {
  const response = await fetch(`${base}/api/candidates?anchor=${anchor}`);
  return ((await response.json()) as { candidates: unknown[] }).candidates.length;
}

// A person with enough candidates for several bands, and few enough faces that the search answers in a few seconds.
export async function pickAnchors(count: number, base: string = BASE, minimum = 8, maxFaces = 5000): Promise<PersonSummary[]> {
  const found: PersonSummary[] = [];
  for (const person of await people(base, 50)) {
    if (person.face_count > maxFaces) continue;
    if ((await candidateCount(base, person.id)) < minimum) continue;
    found.push(person);
    if (found.length === count) return found;
  }
  throw new Error(`fewer than ${count} anchors with enough candidates`);
}

export async function pickAnchor(base: string = BASE, minimum = 8, maxFaces = 5000): Promise<string> {
  return (await pickAnchors(1, base, minimum, maxFaces))[0].id;
}

export async function clearDismissals(page: Page, base: string, anchor: string): Promise<void> {
  const response = await page.request.post(`${base}/api/dismissals/clear-all`, { data: { anchor_id: anchor } });
  expect(response.ok()).toBe(true);
}

export async function openWorkbench(page: Page, base: string, anchor: string): Promise<void> {
  await page.goto(`${base}/#/workbench?anchor=${anchor}`);
  await page.locator('[role="gridcell"][data-index]').first().waitFor();
}

// `mode.live` is read on every status request, so a test can switch the app between dry run and live while it runs.
export async function useTheme(page: Page, theme: "dark" | "light", mode: { live: boolean } = { live: false }): Promise<void> {
  await page.route("**/api/status", async (route) => {
    const response = await route.fetch();
    const body = (await response.json()) as { settings: Record<string, unknown> };
    body.settings.theme = theme;
    if (mode.live) body.settings.dry_run = false;
    await route.fulfill({ response, json: body });
  });
}

export const cards = (page: Page) => page.locator('[role="gridcell"][data-index]');

// The people browser's cards.
// Candidate cards have a data-candidate-id, and these have a data-person-id.
export const personCards = (page: Page) => page.locator('[data-testid="people-grid"] [data-person-id]');

export async function openBrowser(page: Page, base: string): Promise<void> {
  await page.goto(`${base}/#/workbench`);
  await personCards(page).first().waitFor();
}

// Reveals a card's actions by hovering it, then returns the action button by its visible role name.
export async function personAction(page: Page, personId: string, action: "add" | "unknown") {
  const card = page.locator(`[data-person-id="${personId}"]`).locator("xpath=..");
  await card.hover();
  return card.getByRole("button", { name: action === "add" ? /^Add faces to/ : /^Tag unknown faces as/ });
}

export async function chipState(page: Page): Promise<{ unnamedOnly: string | null; kind: string | null }> {
  return {
    unnamedOnly: await page.getByRole("button", { name: "Unnamed only" }).getAttribute("aria-pressed"),
    kind: await page.getByRole("radiogroup", { name: "Show" }).getByRole("radio", { checked: true }).textContent(),
  };
}

export interface CandidateSummary {
  id: string;
  kind: "person" | "face";
  name: string | null;
  is_hidden: boolean;
  co_occurrence: number;
  face_count: number;
  best_distance: number;
  known_companions: number;
  in_cap_distances: number[];
  also_close_to: { name: string; distance: number } | null;
}

export async function candidatesOf(base: string, anchor: string): Promise<CandidateSummary[]> {
  const response = await fetch(`${base}/api/candidates?anchor=${anchor}`);
  return ((await response.json()) as { candidates: CandidateSummary[] }).candidates;
}

// Moves the distance slider to a fraction of its track, which shows every candidate at 1.
export async function setSlider(page: Page, fraction: number): Promise<void> {
  await page.locator("#distance-slider").evaluate((element, f) => {
    const input = element as HTMLInputElement;
    const value = (Number(input.min) + (Number(input.max) - Number(input.min)) * f).toFixed(2);
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  }, fraction);
  await page.waitForTimeout(150);
}

export async function putSetting(base: string, key: string, value: unknown): Promise<void> {
  const response = await fetch(`${base}/api/settings`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ [key]: value }) });
  if (!response.ok) throw new Error(`PUT /api/settings ${key} answered ${response.status}`);
}

// Counts the POSTs the page sends to /api/merge itself, never the stop or the polling.
export function countMergePosts(page: Page): { count: () => number } {
  let posts = 0;
  void page.route("**/api/merge", async (route) => {
    if (route.request().method() === "POST") posts += 1;
    await route.continue();
  });
  return { count: () => posts };
}

// Clicks the cards of these candidates, which must all be in view.
export async function selectCards(page: Page, ids: string[]): Promise<void> {
  for (const id of ids) await page.locator(`[data-candidate-id="${id}"]`).click();
}

export async function firstPersonId(base: string): Promise<string> {
  return (await people(base, 1))[0].id;
}

// Scrolls the grid until the candidate's card is rendered, then clicks it.
// The grid is virtualized, so a card far down is not in the DOM yet.
export async function revealAndSelect(page: Page, id: string): Promise<void> {
  const grid = page.getByTestId("grid");
  const card = page.locator(`[data-candidate-id="${id}"]`);
  await grid.evaluate((element) => {
    element.scrollTop = 0;
  });
  for (let step = 0; step < 400; step += 1) {
    await page.waitForTimeout(40);
    if ((await card.count()) > 0) {
      await card.click();
      return;
    }
    const stuck = await grid.evaluate((element) => {
      const before = element.scrollTop;
      element.scrollTop += element.clientHeight * 0.8;
      return element.scrollTop === before;
    });
    if (stuck) break;
  }
  throw new Error(`the card of ${id} never rendered`);
}

// The id of the stub's nth synthetic Orientation tab photo, as tests/stub_server.py names them.
export const orientationAsset = (n: number): string => `0e1e0000-0000-4000-8000-${String(n).padStart(12, "0")}`;

export const suspectCards = (page: Page) => page.locator('[data-testid="suspect-grid"] [data-asset-id]');

export const suspectCard = (page: Page, n: number) => page.locator(`[data-asset-id="${orientationAsset(n)}"]`);

// Picks an option of one of the Orientation tab's filters.
// The status stands in the review row, and the source and the faces in the Filters menu.
export async function orientationFilter(page: Page, group: "Source" | "Status" | "Faces", option: RegExp): Promise<void> {
  const radio = page.getByRole("radiogroup", { name: group }).getByRole("radio", { name: option });
  if (group === "Status") return radio.click();
  await page.getByRole("button", { name: /^Filters/ }).click();
  await radio.click();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog", { name: "Filters" })).toHaveCount(0);
}

export interface SuspectSummary {
  asset_id: string;
  source: string;
  proposed_turn: number | null;
  confidence: number | null;
  status: string;
  face_count: number;
}

export async function suspectsOf(base: string, params: Record<string, string> = {}): Promise<{ total: number; suspects: SuspectSummary[] }> {
  const query = new URLSearchParams({ limit: "500", ...params });
  const response = await fetch(`${base}/api/orientation/suspects?${query.toString()}`);
  if (!response.ok) throw new Error(`GET /api/orientation/suspects answered ${response.status}`);
  return (await response.json()) as { total: number; suspects: SuspectSummary[] };
}

export async function openOrientation(page: Page, base: string): Promise<void> {
  await page.goto(`${base}/#/orientation`);
  await suspectCards(page).first().waitFor();
}

// Picks a turn on a card with its key, 2 to 4, and accepts it with Enter.
export async function acceptTurn(page: Page, n: number, key: "2" | "3" | "4"): Promise<void> {
  await suspectCard(page, n).focus();
  await page.keyboard.press(key);
  await page.keyboard.press("Enter");
}

export const fixedCard = (page: Page, n: number) => page.locator(`[data-fixed-asset="${orientationAsset(n)}"]`);

export async function showFixed(page: Page): Promise<void> {
  await page.getByRole("radiogroup", { name: "View" }).getByRole("radio", { name: "Fixed photos" }).click();
  await page.getByTestId("fixed-grid").waitFor();
}

export async function openFixed(page: Page, base: string): Promise<void> {
  await openOrientation(page, base);
  await showFixed(page);
}

export const heldDetection = {
  run_id: null,
  journal_id: null,
  held_id: "0123456789abcdef0123456789abcdef",
  kind: "detection",
  state: "running",
  mode: "dry_run",
  outcome: null,
  work: "face detection request",
  started_at: "2026-01-01T00:00:00+00:00",
  finished_at: null,
};

// The tab's panel of its apply or undo run.
export const orientationRun = (page: Page) => page.getByTestId("orientation-run");

// One photo's row in the run's results.
export const runItem = (page: Page, n: number) => orientationRun(page).locator(`[data-testid="run-item"][data-run-asset="${orientationAsset(n)}"]`);

export const singlePhoto = (page: Page) => page.getByTestId("single-photo");

export async function chooseLayout(page: Page, layout: "One at a time" | "Grid"): Promise<void> {
  await page.getByRole("radiogroup", { name: "Layout" }).getByRole("radio", { name: layout }).click();
}
