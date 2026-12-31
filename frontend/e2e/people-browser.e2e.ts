import { expect, test, type Page } from "@playwright/test";
import { BASE, LARGE, SMALL } from "./env";
import { APP, askedByAction, cards, chipState, openBrowser, personAction, personCards, pickAnchor, setSlider, candidatesOf, type CandidateSummary } from "./helpers";

async function searchFor(page: Page, id: string) {
  const search = page.getByLabel("Search");
  const changes = (await search.inputValue()) !== id;
  const answered = changes
    ? page.waitForResponse((response) => response.url().includes("/api/people") && new URL(response.url()).searchParams.get("q") === id)
    : Promise.resolve(null);
  await search.fill(id);
  await answered;
  await expect(personCards(page)).toHaveCount(1);
  return page.locator(`[data-person-id="${id}"]`);
}

// Opens the browser, finds one person by id prefix through the search box, and returns that person's card.
async function findPerson(page: Page, base: string, id: string) {
  await openBrowser(page, base);
  return searchFor(page, id);
}

const firstCardFaces = async (page: Page) =>
  Number(((await personCards(page).first().getAttribute("aria-label")) ?? "").match(/, ([\d,]+) faces?/)?.[1]?.replace(/,/g, ""));

const shownIds = (page: Page, limit: number) =>
  cards(page).evaluateAll((elements, count) => elements.slice(0, count).map((element) => element.getAttribute("data-candidate-id")), limit);

test("the browser lists every person, the controls change the listing, and the total follows", async ({ page }) => {
  await openBrowser(page, BASE);
  // Zero while the listing is still loading, so a poll for "fewer than all" must also ask for more than none.
  const total = async () => Number(((await page.getByTestId("people-count").textContent()) ?? "").replace(/[^0-9]/g, ""));
  const fewer = async () => {
    const now = await total();
    return now > 0 && now < all;
  };
  const all = await total();
  const everyone = ((await (await fetch(`${BASE}/api/people?limit=1`)).json()) as { total: number }).total;
  expect(all).toBe(everyone);

  await page.getByRole("radio", { name: "Named", exact: true }).click();
  await expect.poll(fewer).toBe(true);
  const named = await total();
  await page.getByRole("radio", { name: "Unnamed", exact: true }).click();
  await expect.poll(total).toBe(all - named);
  await page.getByRole("radio", { name: "Both" }).click();
  await expect.poll(total).toBe(all);

  await page.getByLabel("Min faces").fill("5");
  await expect.poll(fewer).toBe(true);
  const first = await firstCardFaces(page);
  expect(first).toBeGreaterThanOrEqual(5);
  await page.getByLabel("Min faces").fill("1");
  await expect.poll(total).toBe(all);

  await page.getByLabel("Sort").selectOption("name");
  await expect.poll(async () => (await personCards(page).first().getAttribute("aria-label")) ?? "").not.toMatch(/^Unnamed/);
  await page.getByLabel("Sort").selectOption("faces");
  await expect.poll(() => firstCardFaces(page)).toBeGreaterThanOrEqual(first);

  await page.getByLabel("Search").fill("zzz-no-such-person");
  await expect(page.getByTestId("people-empty")).toBeVisible();
  await expect.poll(total).toBe(0);
});

test("each card action opens the workbench on its preset, and the chips stay changeable", async ({ page }) => {
  const anchor = await pickAnchor();
  await findPerson(page, BASE, anchor);
  await (await personAction(page, anchor, "unknown")).click();
  await expect(page).toHaveURL(new RegExp(`anchor=${anchor}&mode=unknown`));
  await cards(page).first().waitFor();
  expect(await chipState(page)).toEqual({ unnamedOnly: "true", kind: "Both" });
  await page.getByRole("button", { name: "Unnamed only" }).click();
  await expect(page.getByRole("button", { name: "Unnamed only" })).toHaveAttribute("aria-pressed", "false");

  await page.getByRole("button", { name: "Change person" }).click();
  await expect(page.getByTestId("people-browser")).toBeVisible();
  await searchFor(page, anchor);
  await (await personAction(page, anchor, "add")).click();
  await expect(page).toHaveURL(new RegExp(`anchor=${anchor}&mode=add`));
  await cards(page).first().waitFor();
  expect(await chipState(page)).toEqual({ unnamedOnly: "false", kind: "Both" });
  // A reload keeps the preset because it is in the URL.
  await page.reload();
  await cards(page).first().waitFor();
  expect(await chipState(page)).toEqual({ unnamedOnly: "false", kind: "Both" });
});

test("Enter on a card adds faces, and U tags unknown faces", async ({ page }) => {
  const anchor = await pickAnchor();
  const card = await findPerson(page, BASE, anchor);
  await card.focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(new RegExp(`anchor=${anchor}&mode=add`));
  await cards(page).first().waitFor();
  expect((await chipState(page)).unnamedOnly).toBe("false");

  await page.getByRole("button", { name: "Change person" }).click();
  await expect(page.getByTestId("people-browser")).toBeVisible();
  const person = await searchFor(page, anchor);
  const unknownMode = new RegExp(`anchor=${anchor}&mode=unknown`);
  await expect(async () => {
    if (unknownMode.test(page.url())) return;
    await person.focus();
    await expect(person).toBeFocused({ timeout: 1000 });
    await page.keyboard.press("u");
    await expect(page).toHaveURL(unknownMode, { timeout: 1000 });
  }).toPass({ timeout: 30_000 });
  await cards(page).first().waitFor();
  expect(await chipState(page)).toEqual({ unnamedOnly: "true", kind: "Both" });
});

test("arrow keys move focus over the people grid and / focuses the search", async ({ page }) => {
  await openBrowser(page, BASE);
  const focusedIndex = () => page.evaluate(() => document.activeElement?.getAttribute("data-index") ?? null);
  await personCards(page).first().focus();
  expect(await focusedIndex()).toBe("0");
  await page.keyboard.press("ArrowRight");
  expect(await focusedIndex()).toBe("1");
  await page.keyboard.press("ArrowLeft");
  expect(await focusedIndex()).toBe("0");
  await page.keyboard.press("ArrowDown");
  const columns = Number(await page.getByRole("grid", { name: "People" }).getAttribute("aria-colcount"));
  expect(columns).toBeGreaterThan(1);
  await expect.poll(focusedIndex).toBe(String(columns));
  await page.keyboard.press("ArrowUp");
  await expect.poll(focusedIndex).toBe("0");

  await page.keyboard.press("/");
  await expect(page.getByLabel("Search")).toBeFocused();
  await page.keyboard.type("/ is text here");
  await expect(page.getByLabel("Search")).toHaveValue("/ is text here");
  await page.keyboard.press("Escape");
  await page.keyboard.press("?");
  await expect(page.getByRole("dialog", { name: "Keyboard shortcuts" })).toContainText("Tag unknown faces");
  await page.keyboard.press("Escape");
});

test("Change person returns to the browser with its scroll, search, filters, and size kept", async ({ page }) => {
  await openBrowser(page, BASE);
  await page.getByRole("radio", { name: "Large cards" }).click();
  await page.getByRole("radio", { name: "Unnamed", exact: true }).click();
  const grid = page.getByTestId("people-grid");
  await expect(personCards(page).first()).toBeVisible();
  // Scroll far enough that the first page is gone, then wait for the pages there to load.
  await grid.evaluate((element) => (element.scrollTop = Math.min(element.scrollHeight / 3, 9000)));
  const cardInView = () =>
    grid.evaluate((element) => {
      const view = element.getBoundingClientRect();
      const inView = [...element.querySelectorAll<HTMLElement>("[data-person-id]")].find((card) => {
        const box = card.getBoundingClientRect();
        return box.top >= view.top && box.bottom <= view.bottom;
      });
      return inView?.dataset.personId ?? null;
    });
  await expect.poll(cardInView).not.toBeNull();
  const id = await cardInView();
  const before = await grid.evaluate((element) => element.scrollTop);
  expect(before).toBeGreaterThan(1000);
  await page.locator(`[data-person-id="${id}"]`).click();
  await expect(page).toHaveURL(new RegExp(`anchor=${id}`));
  await cards(page).first().waitFor();

  await page.getByRole("button", { name: "Change person" }).click();
  await expect(page.getByTestId("people-browser")).toBeVisible();
  await expect.poll(() => grid.evaluate((element) => element.scrollTop)).toBeGreaterThan(before - 4);
  expect(Math.abs((await grid.evaluate((element) => element.scrollTop)) - before)).toBeLessThanOrEqual(4);
  await expect(page.locator(`[data-person-id="${id}"]`)).toBeVisible();
  await expect(page.getByRole("radio", { name: "Unnamed", exact: true })).toHaveAttribute("aria-checked", "true");
  await expect(page.getByRole("radio", { name: "Large cards" })).toHaveAttribute("aria-checked", "true");
});

test("Matching faces orders by the faces within the slider and follows it", async ({ page }) => {
  test.skip(LARGE === "", "needs the large stub");
  const anchor = await pickAnchor(BASE, 30);
  const all = await candidatesOf(BASE, anchor);
  await page.goto(`${BASE}/#/workbench?anchor=${anchor}&mode=add`);
  await cards(page).first().waitFor();
  await page.getByLabel("Sort").selectOption("matching");
  const expected = async () => {
    const limit = Number(await page.locator("#distance-slider").inputValue());
    const count = (c: CandidateSummary) => c.in_cap_distances.filter((d) => d <= limit + 1e-9).length;
    return all
      .filter((c) => c.best_distance <= limit + 1e-9)
      .sort((a, b) => count(b) - count(a) || a.best_distance - b.best_distance || a.id.localeCompare(b.id))
      .slice(0, 24)
      .map((c) => c.id);
  };
  const first = await expected();
  expect(await shownIds(page, 24)).toEqual(first);
  const counts = await page.getByTestId("card-sort-value").evaluateAll((elements) => elements.slice(0, 24).map((element) => Number(element.textContent?.match(/\d+/)?.[0])));
  expect(counts).toEqual([...counts].sort((a, b) => b - a));
  expect(counts[0]).toBeGreaterThan(1);
  await page.waitForLoadState("networkidle");

  const requests: string[] = [];
  page.on("request", (request) => {
    if (askedByAction(request.url())) requests.push(request.url());
  });
  await setSlider(page, 0.2);
  await page.waitForTimeout(50);
  const narrow = await expected();
  expect(await shownIds(page, 24)).toEqual(narrow);
  expect(narrow).not.toEqual(first);
  expect(requests).toEqual([]);
});

test("Known people in photo orders by the companion count, and the card shows it", async ({ page }) => {
  test.skip(LARGE === "", "needs the large stub");
  const anchor = await pickAnchor(BASE, 30);
  const all = await candidatesOf(BASE, anchor);
  expect(all.some((c) => c.known_companions > 0)).toBe(true);
  await page.goto(`${BASE}/#/workbench?anchor=${anchor}&mode=add`);
  await cards(page).first().waitFor();
  await page.getByLabel("Sort").selectOption("companions");
  const limit = Number(await page.locator("#distance-slider").inputValue());
  const expected = all
    .filter((c) => c.best_distance <= limit + 1e-9)
    .sort((a, b) => b.known_companions - a.known_companions || a.best_distance - b.best_distance || a.id.localeCompare(b.id))
    .slice(0, 24);
  expect(await shownIds(page, 24)).toEqual(expected.map((c) => c.id));
  const shown = await page.getByTestId("card-sort-value").evaluateAll((elements) => elements.slice(0, 24).map((element) => Number(element.textContent?.match(/\d+/)?.[0])));
  expect(shown).toEqual(expected.map((c) => c.known_companions));
  // A band header belongs to the distance sort only.
  await expect(page.locator('[role="row"] h3')).toHaveCount(0);
  await page.getByLabel("Sort").selectOption("distance");
  await expect(page.locator('[role="row"] h3').first()).toBeVisible();
});

test("Cancel during a candidate search stops waiting and returns to the people browser", async ({ page }) => {
  const anchor = await pickAnchor();
  let aborted = false;
  await page.route("**/api/candidates?anchor=**", async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 6000));
    await route.continue().catch(() => undefined);
  });
  page.on("requestfailed", (request) => {
    if (request.url().includes("/api/candidates") && request.failure()?.errorText.includes("ABORTED")) aborted = true;
  });
  await page.goto(`${BASE}/#/workbench?anchor=${anchor}&mode=add`);
  const busy = page.getByTestId("candidates-busy");
  await expect(busy).toContainText("Finding candidates for");
  await expect(busy.getByRole("progressbar")).toHaveCount(0);
  await busy.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByTestId("people-browser")).toBeVisible();
  await expect(page).toHaveURL(/#\/workbench$/);
  await expect.poll(() => aborted).toBe(true);
});

test("Cancel during the store load posts an empty JSON object, then Load restarts it", async ({ page }) => {
  const calls: { url: string; body: string | null; type: string | undefined }[] = [];
  let state = "loading";
  await page.route("**/api/store", (route) =>
    route.fulfill({ headers: APP, json: { state, error: null, faces: 0, people: 0, named_people: 0, loose_faces: 0, dimension: 0, assignment_generation: 0, expected_faces: null } }),
  );
  await page.route("**/api/store/cancel", (route) => {
    calls.push({ url: route.request().url(), body: route.request().postData(), type: route.request().headers()["content-type"] });
    state = "cancelled";
    return route.fulfill({ headers: APP, json: { state: "loading", error: null } });
  });
  await page.route("**/api/refresh", (route) => {
    calls.push({ url: route.request().url(), body: route.request().postData(), type: route.request().headers()["content-type"] });
    return route.fulfill({ headers: APP, json: { state: "loading", error: null } });
  });
  await page.goto(`${SMALL}/#/workbench`);
  await expect(page.getByTestId("store-panel").getByRole("progressbar")).toHaveCount(0);
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByText("Loading was cancelled")).toBeVisible();
  expect(calls).toHaveLength(1);
  expect(calls[0].url).toContain("/api/store/cancel");
  expect(calls[0].body).toBe("{}");
  expect(calls[0].type).toContain("application/json");
  await page.getByRole("button", { name: "Load" }).click();
  await expect.poll(() => calls.length).toBe(2);
  expect(calls[1].url).toContain("/api/refresh");
  expect(calls[1].body).toBe("{}");
  expect(calls[1].type).toContain("application/json");
});
