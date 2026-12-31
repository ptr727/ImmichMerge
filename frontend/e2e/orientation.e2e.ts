import { expect, test, type Locator, type Page, type Route } from "@playwright/test";
import { MERGE, SMALL } from "./env";
import {
  acceptTurn,
  cards,
  chooseLayout,
  firstPersonId,
  fixedCard,
  heldDetection,
  holdRoute,
  interceptionReady,
  openFixed,
  openOrientation,
  openWorkbench,
  orientationAsset,
  orientationFilter,
  orientationRun,
  runItem,
  showFixed,
  singlePhoto,
  suspectCard,
  suspectCards,
  suspectsOf,
} from "./helpers";

// The specs read the stub's synthetic Orientation photos, which tests/stub_server.py seeds and numbers.
// Each spec on the small stub puts back what it changes, except the source actions, which run last and only add suspects.
// The small stub is a dry run, so its apply and undo runs change no photo.
// The live runs use the merge stub, which the merge specs before these leave with its Orientation photos as seeded.

const shownIds = (page: Page) => suspectCards(page).evaluateAll((cards) => cards.map((card) => card.getAttribute("data-asset-id")));

async function restoreSuspect(page: Page, n: number): Promise<void> {
  const response = await page.request.post(`${SMALL}/api/orientation/restore`, { data: { asset_ids: [orientationAsset(n)] } });
  expect(response.ok()).toBe(true);
}

// The rotation an image of the card is drawn with, as the matrix the browser computed.
const tileTransform = (page: Page, n: number, key: number) =>
  suspectCard(page, n)
    .getByRole("button", { name: new RegExp(`key ${key}\\)$`) })
    .locator("img")
    .evaluate((image) => getComputedStyle(image).transform);

const SUSPECT_CARD_WIDTH_MINIMUM = 296;

const storedTurns = async (page: Page, base: string): Promise<string[]> => {
  const response = await page.request.get(`${base}/api/orientation/turns`);
  const { turns } = (await response.json()) as { turns: { suspect: { asset_id: string } }[] };
  return turns.map((turn) => turn.suspect.asset_id);
};

async function openFindPhotos(page: Page): Promise<void> {
  const button = page.getByRole("button", { name: "Find photos" });
  if ((await button.getAttribute("aria-expanded")) === "false") await button.click();
}

test.describe("Orientation tab", () => {
  // The server keeps an accepted turn, so each spec takes back what it left.
  test.afterEach(async ({ page }) => {
    for (const base of [SMALL, MERGE]) {
      const left = base === "" ? [] : await storedTurns(page, base);
      if (left.length > 0) await page.request.post(`${base}/api/orientation/turns/remove`, { data: { asset_ids: left } });
    }
  });

  test("keeps the accepted turns across a reload, shows them in a second browser, and drops there what this one removed", async ({ page, browser }) => {
    await openOrientation(page, SMALL);
    await acceptTurn(page, 3, "4");
    await acceptTurn(page, 1, "2");
    await expect.poll(() => storedTurns(page, SMALL)).toEqual([orientationAsset(3), orientationAsset(1)]);
    await page.reload();
    await expect(page.getByRole("button", { name: "Apply 2 accepted" })).toBeEnabled();
    await expect(suspectCard(page, 3)).toHaveAttribute("data-shown-turn", "270");
    await expect(suspectCard(page, 1)).toHaveAttribute("data-accepted", "true");

    const other = await browser.newPage();
    try {
      await openOrientation(other, SMALL);
      await expect(other.getByTestId("accepted-count")).toHaveText("2 turns accepted");
      await suspectCard(page, 3).focus();
      await page.keyboard.press("Enter");
      await expect.poll(() => storedTurns(page, SMALL)).toEqual([orientationAsset(1)]);
      // The other browser has not read the queue since, so its run is refused rather than turning the removed one.
      await other.getByRole("button", { name: "Apply 2 accepted" }).click();
      const dialog = other.getByRole("dialog", { name: "Confirm turns" });
      await dialog.getByRole("button", { name: "Simulate 2 turns" }).click();
      await expect(dialog.getByTestId("edit-refusal")).toHaveText("The accepted turns changed, so no run was started. No longer accepted: 1 of 2.");
      await other.keyboard.press("Escape");
      await expect(other.getByTestId("accepted-count")).toHaveText("1 turn accepted");
      await expect(suspectCard(other, 3)).toHaveAttribute("data-accepted", "false");
    } finally {
      await other.close();
    }
  });

  test("keeps an accepted card's button row inside the card at its minimum width, with the longest queued label", async ({ page }) => {
    await openOrientation(page, SMALL);
    await acceptTurn(page, 2, "4");
    const card = suspectCard(page, 2);
    await expect(card).toHaveAttribute("data-accepted", "true");
    await expect(card.getByRole("link", { name: "Open in Immich" })).toBeVisible();
    const overflow = await card.evaluate((element, width) => {
      const original = (element as HTMLElement).style.width;
      (element as HTMLElement).style.width = `${width}px`;
      try {
        const row = element.querySelector<HTMLElement>('[data-testid="card-actions"]')!;
        const box = row.getBoundingClientRect();
        return { scrolls: row.scrollWidth > row.clientWidth, outside: [...row.children].filter((child) => child.getBoundingClientRect().right > box.right + 0.5).length };
      } finally {
        (element as HTMLElement).style.width = original;
      }
    }, SUSPECT_CARD_WIDTH_MINIMUM);
    expect(overflow).toEqual({ scrolls: false, outside: 0 });
    await page.getByRole("button", { name: "Clear", exact: true }).click();
    await expect(page.getByTestId("accepted-count")).toHaveText("0 turns accepted");
  });

  test("shows the pending suspects in the route's order, with the counts and each proposed turn marked", async ({ page }) => {
    const expected = await suspectsOf(SMALL, { status: "pending" });
    await openOrientation(page, SMALL);
    await expect(page.getByTestId("suspect-count")).toHaveText(`${expected.total} suspects`);
    expect(await shownIds(page)).toEqual(expected.suspects.map((suspect) => suspect.asset_id));
    const all = await suspectsOf(SMALL);
    await page.getByRole("button", { name: /^Filters/ }).click();
    await expect(page.getByRole("radiogroup", { name: "Source" }).getByRole("radio", { name: `All ${all.total}` })).toBeChecked();
    await page.keyboard.press("Escape");

    // The CLIP scan proposed a quarter turn for photo 1, and photo 4, found by the smart search, has none.
    await expect(suspectCard(page, 1).getByTestId("proposed-mark")).toHaveCount(1);
    await expect(suspectCard(page, 1).getByRole("button", { name: "Turn 90° clockwise (key 2)" }).getByTestId("proposed-mark")).toBeVisible();
    await expect(suspectCard(page, 4).getByTestId("proposed-mark")).toHaveCount(0);
    await expect(suspectCard(page, 3)).toContainText("Edits: crop");
    await expect(suspectCard(page, 1).getByRole("link", { name: "Open in Immich" })).toHaveAttribute("href", new RegExp(`/photos/${orientationAsset(1)}$`));

    // Every tile draws the same edited preview, each turned by its own angle.
    const loaded = () =>
      suspectCard(page, 1)
        .locator("img")
        .evaluateAll((images) => images.map((image) => (image as HTMLImageElement).complete && (image as HTMLImageElement).naturalWidth > 0));
    await expect.poll(loaded, { timeout: 15_000 }).toEqual([true, true, true, true]);
    expect(await tileTransform(page, 1, 1)).toBe("matrix(1, 0, 0, 1, 0, 0)");
    expect(await tileTransform(page, 1, 3)).toMatch(/^matrix\(-1, [-0-9.e]+, [-0-9.e]+, -1, 0, 0\)$/);
  });

  test("filters by source, status, and face count", async ({ page }) => {
    await openOrientation(page, SMALL);
    // A filter change starts the new listing at its top, however far the grid was scrolled.
    // A smaller window than the default makes the pending queue taller than the grid.
    await page.setViewportSize({ width: 1280, height: 720 });
    const grid = page.getByTestId("suspect-grid");
    await expect
      .poll(() =>
        grid.evaluate((element) => {
          element.scrollTo(0, element.scrollHeight);
          return element.scrollTop;
        }),
      )
      .toBeGreaterThan(0);
    await orientationFilter(page, "Source", /^Search/);
    await expect.poll(() => grid.evaluate((element) => element.scrollTop)).toBe(0);
    const search = await suspectsOf(SMALL, { source: "search", status: "pending" });
    await expect(page.getByTestId("suspect-count")).toHaveText(`${search.total} ${search.total === 1 ? "suspect" : "suspects"}`);
    expect(await shownIds(page)).toEqual(search.suspects.map((suspect) => suspect.asset_id));

    await orientationFilter(page, "Source", /^All/);
    await orientationFilter(page, "Faces", /^None$/);
    const none = await suspectsOf(SMALL, { status: "pending", faces: "none" });
    await expect.poll(() => shownIds(page)).toEqual(none.suspects.map((suspect) => suspect.asset_id));
    expect(none.suspects.every((suspect) => suspect.face_count === 0)).toBe(true);
    await orientationFilter(page, "Faces", /^At most one$/);
    const atMostOne = await suspectsOf(SMALL, { status: "pending", faces: "at-most-one" });
    await expect.poll(() => shownIds(page)).toEqual(atMostOne.suspects.map((suspect) => suspect.asset_id));
    await orientationFilter(page, "Faces", /^Any$/);

    await orientationFilter(page, "Status", /^Dismissed/);
    await expect(suspectCard(page, 7)).toBeVisible();
    await expect(suspectCard(page, 7).getByRole("button", { name: "Restore" })).toBeEnabled();

    // Photo 8 has a fix, so it shows fixed, and its pair partner, photo 9, shows partner fixed.
    // Neither takes a turn.
    await orientationFilter(page, "Status", /^Fixed/);
    await expect(suspectCard(page, 8).getByTestId("suspect-status")).toHaveText("Fixed");
    await orientationFilter(page, "Status", /^Partner fixed/);
    const partner = suspectCard(page, 9);
    await expect(partner.getByTestId("suspect-status")).toHaveText("Partner fixed");
    await expect(partner.getByRole("button", { name: "Turn 90° clockwise (key 2)" })).toBeDisabled();
    await expect(partner.getByRole("button", { name: "Dismiss" })).toHaveCount(0);
    await expect(partner.getByRole("button", { name: "Unpair" })).toBeEnabled();
    await partner.focus();
    await page.keyboard.press("2");
    await expect(partner).toHaveAttribute("data-shown-turn", "0");
  });

  test("picks a turn with 2 to 4, picks the current picture with 1, and accepts or un-accepts with Enter", async ({ page }) => {
    await openOrientation(page, SMALL);
    const card = suspectCard(page, 2);
    await card.focus();
    await expect(card.getByRole("button", { name: "Accept", exact: true })).toBeDisabled();
    await expect(card.getByTestId("accept-status")).toHaveText("Pick the upright option");
    await page.keyboard.press("Enter");
    await expect(page.getByTestId("orientation-note")).toHaveText("Photo 000002: Pick the upright option first, with 1, 2, 3, or 4.");
    await expect(card).toHaveAttribute("data-accepted", "false");

    await page.keyboard.press("3");
    await expect(card).toHaveAttribute("data-shown-turn", "180");
    await expect(card.getByRole("button", { name: "Turn 180° clockwise (key 3)" })).toHaveAttribute("aria-pressed", "true");
    await page.keyboard.press("Enter");
    await expect(card).toHaveAttribute("data-accepted", "true");
    await expect(card.getByRole("button", { name: "Turn 180° queued" })).toHaveAttribute("aria-pressed", "true");
    await expect(card.getByTestId("accept-status")).toHaveText("Turn 180° clockwise: queued for apply (1 queued)");
    await expect(page.getByTestId("accepted-count")).toHaveText("1 turn accepted");
    await page.keyboard.press("Enter");
    await expect(card).toHaveAttribute("data-accepted", "false");
    await expect(page.getByTestId("accepted-count")).toHaveText("0 turns accepted");

    // A new pick drops the acceptance, so an accepted turn is always the one the card shows.
    await page.keyboard.press("3");
    await page.keyboard.press("Enter");
    await expect(card).toHaveAttribute("data-accepted", "true");
    await page.keyboard.press("4");
    await expect(card).toHaveAttribute("data-shown-turn", "270");
    await expect(card).toHaveAttribute("data-accepted", "false");
    await page.keyboard.press("1");
    await expect(card).toHaveAttribute("data-shown-turn", "0");
    await expect(card).toHaveAttribute("data-accepted", "false");
    await expect(card.getByRole("button", { name: "Keep as is" })).toBeEnabled();
    await expect(card.getByTestId("accept-status")).toHaveText("Keep as is: dismisses this suspect");
    await expect(card).toHaveAttribute("data-status", "pending");

    // A click on a tile picks it too, and the card keeps the keyboard.
    await card.getByRole("button", { name: "Turn 90° clockwise (key 2)" }).click();
    await expect(card).toHaveAttribute("data-shown-turn", "90");
    await page.keyboard.press("Enter");
    await expect(card).toHaveAttribute("data-accepted", "true");

    // The picks and the accepted turns survive a visit to another tab.
    await page.getByRole("link", { name: "Status" }).click();
    await page.getByRole("link", { name: "Orientation" }).click();
    await expect(suspectCard(page, 2)).toHaveAttribute("data-accepted", "true");
    await expect(page.getByRole("button", { name: "Apply 1 accepted" })).toBeEnabled();
    await page.getByRole("button", { name: "Clear", exact: true }).click();
    await expect(page.getByTestId("accepted-count")).toHaveText("0 turns accepted");

    // Arrows move between cards.
    await suspectCard(page, 2).focus();
    await page.keyboard.press("ArrowLeft");
    await expect(suspectCard(page, 1)).toBeFocused();

    await page.keyboard.press("?");
    await expect(page.getByRole("dialog", { name: "Keyboard shortcuts" })).toContainText("Accept the pick: keep the current picture as is");
    await page.keyboard.press("Escape");
    await expect(page.getByRole("dialog")).toHaveCount(0);
  });

  test("dismisses with D and restores from the dismissed filter", async ({ page }) => {
    await openOrientation(page, SMALL);
    const before = (await suspectsOf(SMALL, { status: "pending" })).total;
    const card = suspectCard(page, 5);
    try {
      await card.focus();
      await page.keyboard.press("3");
      await page.keyboard.press("Enter");
      await page.keyboard.press("d");
      await expect(page.getByTestId("orientation-note")).toContainText("Turn 180° is accepted.");
      await page.keyboard.press("1");
      await page.keyboard.press("d");
      await expect(page.getByTestId("orientation-note")).toContainText("Dismissed. The dismissed filter can restore it.");
      await expect(card).toHaveCount(0);
      await expect(page.getByTestId("suspect-count")).toHaveText(`${before - 1} suspects`);
      await expect(page.getByTestId("accepted-count")).toHaveText("0 turns accepted");

      await orientationFilter(page, "Status", /^Dismissed/);
      await suspectCard(page, 5).focus();
      await page.keyboard.press("D");
      await expect(page.getByTestId("orientation-note")).toContainText("Restored to pending.");
      await expect(suspectCard(page, 5)).toHaveCount(0);
      await orientationFilter(page, "Status", /^Pending/);
      await expect(page.getByTestId("suspect-count")).toHaveText(`${before} suspects`);
      await expect(suspectCard(page, 5)).toHaveAttribute("data-status", "pending");
    } finally {
      await restoreSuspect(page, 5);
    }
  });

  test("dismisses a photo as Can't tell with X or the button, and the dismissed card says so", async ({ page }) => {
    await openOrientation(page, SMALL);
    const before = (await suspectsOf(SMALL, { status: "pending" })).total;
    try {
      for (const press of [() => page.keyboard.press("x"), () => suspectCard(page, 5).getByRole("button", { name: "Can't tell" }).click()]) {
        await suspectCard(page, 5).focus();
        await press();
        await expect(page.getByTestId("orientation-note")).toContainText("Dismissed. The dismissed filter can restore it.");
        await expect(page.getByTestId("suspect-count")).toHaveText(`${before - 1} suspects`);

        await orientationFilter(page, "Status", /^Dismissed/);
        const dismissed = suspectCard(page, 5);
        await expect(dismissed.getByTestId("accept-status")).toHaveText("Can't tell");
        await dismissed.getByRole("button", { name: "Restore" }).click();
        await expect(page.getByTestId("orientation-note")).toContainText("Restored to pending.");
        await orientationFilter(page, "Status", /^Pending/);
        await expect(page.getByTestId("suspect-count")).toHaveText(`${before} suspects`);
      }
    } finally {
      await restoreSuspect(page, 5);
    }
  });

  test("keeps a photo as is with 1 and Enter, and restores it with the card's Restore button", async ({ page }) => {
    await openOrientation(page, SMALL);
    const before = (await suspectsOf(SMALL, { status: "pending" })).total;
    try {
      await suspectCard(page, 5).focus();
      await page.keyboard.press("1");
      await expect(suspectCard(page, 5)).toHaveAttribute("data-status", "pending");
      await page.keyboard.press("Enter");
      await expect(page.getByTestId("orientation-note")).toContainText("Dismissed. The dismissed filter can restore it.");
      await expect(suspectCard(page, 5)).toHaveCount(0);
      await expect(page.getByTestId("suspect-count")).toHaveText(`${before - 1} suspects`);

      await orientationFilter(page, "Status", /^Dismissed/);
      const dismissed = suspectCard(page, 5);
      await expect(dismissed.getByTestId("accept-status")).toHaveText("Kept as is");
      await expect(dismissed.getByRole("button", { name: "Dismiss" })).toHaveCount(0);
      await dismissed.getByRole("button", { name: "Restore" }).click();
      await expect(page.getByTestId("orientation-note")).toContainText("Restored to pending.");
      await expect(suspectCard(page, 5)).toHaveCount(0);
      await orientationFilter(page, "Status", /^Pending/);
      await expect(page.getByTestId("suspect-count")).toHaveText(`${before} suspects`);
    } finally {
      await restoreSuspect(page, 5);
    }
  });

  test("simulates the accepted turns on a dry run, with the mode, the warnings, and a contact sheet", async ({ page }) => {
    await openOrientation(page, SMALL);
    await acceptTurn(page, 1, "2");
    // Photo 3 has a crop edit, which the turn is added to.
    await acceptTurn(page, 3, "4");
    const apply = page.getByRole("button", { name: "Apply 2 accepted" });

    // Escape cancels, keeps the accepted turns, and gives the focus back to the button that opened the dialog.
    await apply.click();
    const dialog = page.getByRole("dialog", { name: "Confirm turns" });
    await expect(dialog).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
    await expect(apply).toBeFocused();
    await expect(page.getByTestId("accepted-count")).toHaveText("2 turns accepted");

    await apply.click();
    await expect(dialog.getByTestId("edit-summary")).toHaveText("2 photos will be simulated as turned by the turn each card shows.");
    await expect(dialog.getByTestId("edit-mode")).toHaveAttribute("data-mode", "dry_run");
    await expect(dialog.getByTestId("edit-mode")).toContainText("Dry run is on in Settings, This tool.");
    const edits = dialog.locator('[data-warning="edits"]');
    await expect(edits).toContainText("1 photo has other edits in Immich.");
    await expect(edits).toContainText("crop");
    await expect(dialog.getByTestId("contact-sheet")).toHaveAttribute("data-count", "2");
    await expect(dialog.getByRole("img", { name: /turned 90° clockwise$/ })).toBeVisible();
    // The focus stays in the dialog.
    for (let step = 0; step < 4; step += 1) await page.keyboard.press("Tab");
    expect(await dialog.evaluate((element) => element.contains(document.activeElement))).toBe(true);

    await dialog.getByRole("button", { name: "Simulate 2 turns" }).click();
    await expect(dialog).toHaveCount(0);
    // The panel follows the run to its end, and a dry run keeps the accepted turns, since nothing was sent.
    const run = orientationRun(page);
    await expect(run).toHaveAttribute("data-state", "done", { timeout: 20_000 });
    await expect(run).toHaveAttribute("data-kind", "apply");
    await expect(run.getByTestId("run-headline")).toHaveText("Simulated turning all 2 photos, nothing was sent to Immich");
    await expect(run.getByTestId("run-dry-run")).toContainText("The dry run setting is on.");
    await expect(runItem(page, 1)).toHaveAttribute("data-outcome", "simulated");
    await expect(runItem(page, 3)).toHaveAttribute("data-outcome", "simulated");
    // A dry run changes no photo, so both still show pending.
    await expect(suspectCard(page, 1)).toHaveAttribute("data-status", "pending");
    await run.getByRole("button", { name: "Close" }).click();
    await expect(run).toHaveCount(0);
  });

  test("accepts CLIP proposals in bulk down to a threshold without opening the confirmation, and narrows with a higher one", async ({ page }) => {
    await openOrientation(page, SMALL);
    await orientationFilter(page, "Source", /^CLIP/);
    await page.getByRole("button", { name: /^Accept all proposed turns at or above/ }).click();
    const bulk = page.getByRole("dialog", { name: "Accept all proposed turns at or above a confidence" });
    const accept = bulk.getByRole("button", { name: /^Accept all proposed turns at or above/ });
    await expect(accept).toBeDisabled();
    await bulk.getByRole("spinbutton", { name: /Lowest confidence/ }).fill("0.7");
    await expect(accept).toHaveText("Accept all proposed turns at or above 70%");
    await accept.click();

    await expect(bulk).toHaveCount(0);
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(page.getByTestId("accepted-count")).toHaveText("2 turns accepted");
    await expect(page.getByTestId("orientation-note")).toHaveText("Accepted 2 turns in bulk.");
    const confirm = page.getByRole("dialog", { name: "Confirm turns" });
    await page.getByRole("button", { name: "Apply 2 accepted" }).click();
    await expect(confirm.getByTestId("edit-summary")).toHaveText("2 photos will be simulated as turned by the turn each card shows.");
    await expect(confirm.getByTestId("contact-sheet")).toHaveAttribute("data-count", "2");
    await expect(confirm.getByRole("img", { name: /turned 90° clockwise$/ })).toBeVisible();
    await expect(confirm.getByRole("img", { name: /turned 180° clockwise$/ })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(confirm).toHaveCount(0);
    await expect(page.getByTestId("accepted-count")).toHaveText("2 turns accepted");

    await page.getByRole("button", { name: /^Accept all proposed turns at or above/ }).click();
    await bulk.getByRole("spinbutton", { name: /Lowest confidence/ }).fill("0.9");
    await accept.click();
    await expect(page.getByTestId("accepted-count")).toHaveText("1 turn accepted");
    await page.getByRole("button", { name: "Apply 1 accepted" }).click();
    await expect(confirm.getByTestId("contact-sheet")).toHaveAttribute("data-count", "1");
    await expect(confirm.getByRole("img", { name: /turned 90° clockwise$/ })).toBeVisible();
  });

  test("applies one card's turn from its own button, and selects cards to apply only the accepted turns on them", async ({ page }) => {
    await openOrientation(page, SMALL);
    await acceptTurn(page, 1, "2");
    await acceptTurn(page, 3, "4");
    await expect(suspectCard(page, 2).getByRole("button", { name: "Apply this turn" })).toHaveCount(0);

    await suspectCard(page, 2).focus();
    await page.keyboard.press("Space");
    await expect(suspectCard(page, 2)).toHaveAttribute("aria-selected", "true");
    await expect(page.getByRole("button", { name: "Apply 0 selected" })).toBeDisabled();
    await suspectCard(page, 3).getByTestId("accept-status").click();
    await expect(suspectCard(page, 3)).toHaveAttribute("aria-selected", "true");
    await expect(page.getByRole("button", { name: "Apply 1 selected" })).toBeEnabled();
    await page.keyboard.press("Escape");
    await expect(suspectCard(page, 2)).toHaveAttribute("aria-selected", "false");
    await expect(suspectCard(page, 3)).toHaveAttribute("aria-selected", "false");

    await suspectCard(page, 3).getByRole("button", { name: "Apply this turn" }).click();
    const dialog = page.getByRole("dialog", { name: "Confirm this turn" });
    await expect(dialog.getByTestId("edit-mode")).toHaveAttribute("data-mode", "dry_run");
    await expect(dialog.getByTestId("before-after").getByTestId("sheet-tile")).toHaveCount(2);
    await expect(dialog.locator('[data-warning="edits"]')).toContainText("crop");
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
    await expect(page.getByTestId("accepted-count")).toHaveText("2 turns accepted");
    await suspectCard(page, 3).getByRole("button", { name: "Apply this turn" }).click();
    await expect(dialog.getByRole("button", { name: "Simulate 1 turn" })).toBeEnabled();
    await page.keyboard.press("Enter");
    await expect(dialog).toHaveCount(0);
    const run = orientationRun(page);
    await expect(run).toHaveAttribute("data-state", "done", { timeout: 20_000 });
    await expect(run.getByTestId("run-headline")).toHaveText("Simulated turning the photo, nothing was sent to Immich");
    await expect(runItem(page, 3)).toHaveAttribute("data-outcome", "simulated");
    await expect(page.getByTestId("accepted-count")).toHaveText("2 turns accepted");
    await run.getByRole("button", { name: "Close" }).click();
  });

  test("simulates the undo of a fix", async ({ page }) => {
    await openOrientation(page, SMALL);
    await orientationFilter(page, "Status", /^Fixed/);

    await suspectCard(page, 8).getByRole("button", { name: "Undo fix" }).click();
    const dialog = page.getByRole("dialog", { name: "Confirm undo" });
    await expect(dialog.getByTestId("edit-summary")).toHaveText("The fix of 1 photo will be simulated as undone, writing back the edits each had before it.");
    await expect(dialog.getByTestId("contact-sheet")).toHaveAttribute("data-count", "1");
    await dialog.getByRole("button", { name: "Simulate undoing 1 fix" }).click();
    const run = orientationRun(page);
    await expect(run).toHaveAttribute("data-state", "done", { timeout: 20_000 });
    await expect(run).toHaveAttribute("data-kind", "undo");
    await expect(runItem(page, 8)).toHaveAttribute("data-outcome", "simulated");
    await expect(suspectCard(page, 8)).toHaveAttribute("data-status", "fixed");
    await run.getByRole("button", { name: "Close" }).click();
  });

  test("turns photos live, holds the workbench's merges while the run is active, then undoes a fix", async ({ page }) => {
    test.skip(MERGE === "", "the live runs need the merge stub");
    const anchor = await firstPersonId(MERGE);
    await openOrientation(page, MERGE);
    // Five photos, each write taking the stub's second, so the run is still active while the workbench is open.
    await acceptTurn(page, 1, "2");
    await acceptTurn(page, 2, "3");
    await acceptTurn(page, 3, "4");
    await acceptTurn(page, 4, "2");
    await acceptTurn(page, 5, "3");
    await page.getByRole("button", { name: "Apply 5 accepted" }).click();
    const dialog = page.getByRole("dialog", { name: "Confirm turns" });
    await expect(dialog.getByTestId("edit-mode")).toHaveAttribute("data-mode", "live");
    await dialog.getByRole("button", { name: "Apply 5 turns" }).click();

    const run = orientationRun(page);
    await expect(run).toHaveAttribute("data-state", "running");
    await expect(run.getByRole("button", { name: "Stop after this photo" })).toBeVisible();
    await expect(run.getByRole("progressbar", { name: "Run progress" })).toBeVisible();
    // The run disables the button that opened the confirmation, so the grid's card takes the focus back.
    await expect(page.locator('[role="gridcell"][data-index]:focus')).toHaveCount(1);

    // The workbench names the run and offers no merge until it ends.
    await page.getByRole("link", { name: "Workbench" }).click();
    await page.evaluate((id) => {
      window.location.hash = `#/workbench?anchor=${id}`;
    }, anchor);
    await expect(page.getByTestId("other-run-note")).toHaveText("An Orientation tab apply run is active, so no merge can start until it ends.");
    await page.getByRole("link", { name: "Orientation" }).click();

    // A reload during the run follows it to the end, and leaves none of the turns it applied.
    await page.reload();
    await expect(run).toHaveAttribute("data-state", "done", { timeout: 30_000 });
    await expect(run.getByTestId("run-headline")).toHaveText("Turned all 5 photos");
    await expect(page.getByTestId("accepted-count")).toHaveText("0 turns accepted");
    for (const n of [1, 2, 3, 4, 5]) await expect(runItem(page, n)).toHaveAttribute("data-outcome", "verified");
    await run.getByRole("button", { name: "Close" }).click();
    // Closing the panel removes the focused button, so the grid's card takes the focus back.
    await expect(page.locator('[role="gridcell"][data-index]:focus')).toHaveCount(1);

    await orientationFilter(page, "Status", /^Fixed/);
    await expect(suspectCard(page, 2)).toHaveAttribute("data-status", "fixed");
    await suspectCard(page, 2).getByRole("button", { name: "Undo fix" }).click();
    const undo = page.getByRole("dialog", { name: "Confirm undo" });
    await expect(undo.getByTestId("edit-mode")).toHaveAttribute("data-mode", "live");
    await undo.getByRole("button", { name: "Undo 1 fix" }).click();
    await expect(run).toHaveAttribute("data-state", "done", { timeout: 20_000 });
    await expect(run.getByTestId("run-headline")).toHaveText("Undid the fix of the photo");
    await expect(runItem(page, 2)).toHaveAttribute("data-outcome", "verified");
    await expect(suspectCard(page, 2)).toHaveCount(0);
    await orientationFilter(page, "Status", /^Pending/);
    await expect(suspectCard(page, 2)).toHaveAttribute("data-status", "pending");
  });

  test("says a live face detection request is off where the key lacks job.create, and shows the server's own refusal", async ({ page }) => {
    test.skip(MERGE === "", "the live requests need the merge stub");
    await openFixed(page, MERGE);
    await expect(page.getByTestId("detection-off")).toContainText("The API key lacks job.create, which the face detection request needs.");
    await expect(fixedCard(page, 8).getByRole("link", { name: "Open in Immich" })).toHaveAttribute("href", new RegExp(`/photos/${orientationAsset(8)}$`));

    await page.route("**/api/status", async (route) => {
      const response = await route.fetch();
      const body = (await response.json()) as { key: { permissions: string[] } };
      body.key.permissions.push("job.create");
      await route.fulfill({ response, json: body });
    });
    await page.reload();
    await suspectCards(page).first().waitFor();
    await showFixed(page);
    await expect(page.getByTestId("detection-off")).toHaveCount(0);
    await fixedCard(page, 8).getByRole("checkbox").check();
    await page.getByRole("button", { name: "Detect faces again" }).click();
    const dialog = page.getByRole("dialog", { name: "Confirm face detection" });
    await expect(dialog.getByTestId("detection-mode")).toHaveAttribute("data-mode", "live");
    await dialog.getByRole("checkbox", { name: "Each photo above is upright" }).check();
    await dialog.getByRole("button", { name: "Detect faces on 1 photo" }).click();
    await expect(dialog.getByTestId("detection-refusal")).toContainText("The API key lacks job.create, which the face detection request needs.");
    await dialog.getByRole("button", { name: "Cancel" }).click();
    await page.unroute("**/api/status");
  });

  test("turns only the first copy of a pair, names the refusal of the second, and unpairs it", async ({ page }) => {
    test.skip(MERGE === "", "the live runs need the merge stub");
    await openOrientation(page, MERGE);
    await openFindPhotos(page);
    await page.getByRole("button", { name: "Scan duplicates" }).click();
    await expect(page.getByTestId("source-note")).toHaveText(/^Duplicate scan: 1 pair, /);
    await orientationFilter(page, "Source", /^Duplicates/);
    // Photo 11 is the sideways copy, and photo 10 is accepted too, so the run meets both copies.
    await acceptTurn(page, 11, "2");
    await acceptTurn(page, 10, "4");
    await page.getByRole("button", { name: "Apply 2 accepted" }).click();
    const dialog = page.getByRole("dialog", { name: "Confirm turns" });
    await expect(dialog.locator('[data-warning="pair"]')).toContainText("Both copies are accepted for 1 duplicate pair.");
    await dialog.getByRole("button", { name: "Apply 2 turns" }).click();

    const run = orientationRun(page);
    await expect(run).toHaveAttribute("data-state", "done", { timeout: 20_000 });
    await expect(run).toHaveAttribute("data-outcome", "partial");
    await expect(run.getByTestId("run-headline")).toHaveText("Turned 1 of 2 photos, 1 needs a look");
    await expect(run.getByTestId("run-summary")).toHaveText("1 turned, 1 partner fixed");
    await expect(runItem(page, 11)).toHaveAttribute("data-outcome", "verified");
    const second = runItem(page, 10);
    await expect(second).toHaveAttribute("data-outcome", "partner fixed");
    await expect(second).toContainText(`Its pair partner ${orientationAsset(11)} has a fix`);
    // The ones needing a look are listed first.
    await expect(run.getByTestId("run-item").first()).toHaveAttribute("data-run-asset", orientationAsset(10));
    await run.getByRole("button", { name: "Close" }).click();

    await orientationFilter(page, "Status", /^Partner fixed/);
    await suspectCard(page, 10).getByRole("button", { name: "Unpair" }).click();
    await expect(page.getByTestId("orientation-note")).toContainText("Unpaired. Both copies show pending unless one has a fix, so this one can be turned.");
    await expect(suspectCard(page, 10)).toHaveCount(0);
    await orientationFilter(page, "Status", /^Pending/);
    await expect(suspectCard(page, 10)).toHaveAttribute("data-status", "pending");
  });

  test("lists the fixed photos with their faces, and simulates a face detection request once they are confirmed upright", async ({ page }) => {
    await openFixed(page, SMALL);
    await expect(page.getByTestId("fixed-count")).toHaveText(/ fixed photos?$/);
    const sixteen = fixedCard(page, 16);
    await expect(sixteen).toHaveAttribute("data-ready", "true");
    await expect(sixteen.getByTestId("fixed-counts")).toHaveText("1 face, 0 on named people, 0 from before the fix");
    await expect(sixteen.getByTestId("fixed-face")).toHaveAttribute("data-journaled", "false");
    await expect(fixedCard(page, 8).getByTestId("fixed-counts")).toHaveText("No faces");
    await sixteen.getByRole("checkbox").check();
    await fixedCard(page, 8).getByRole("checkbox").check();
    await expect(page.getByTestId("selected-fixed")).toHaveText("2 photos selected");
    await page.getByRole("button", { name: "Detect faces again" }).click();

    const dialog = page.getByRole("dialog", { name: "Confirm face detection" });
    await expect(dialog.getByTestId("detection-mode")).toHaveAttribute("data-mode", "dry_run");
    await expect(dialog.getByTestId("contact-sheet")).toHaveAttribute("data-count", "2");
    await expect(dialog.locator('[data-warning="deleted"]')).toContainText("No face on these photos sits on a named person.");
    const send = dialog.getByRole("button", { name: "Simulate detecting faces on 2 photos" });
    await expect(send).toBeDisabled();
    await dialog.getByRole("checkbox", { name: "Each photo above is upright" }).check();
    await send.click();
    await expect(dialog).toHaveCount(0);
    await expect(page.getByTestId("fixed-note")).toHaveText("Face detection was simulated for 2 photos, and nothing was sent to Immich.");
    await expect(page.getByTestId("selected-fixed")).toHaveText("0 photos selected");

    const detail = `Face detection is sent only for fixed photos whose new edited preview Immich has drawn, and these are not: ${orientationAsset(8)} (pending redraw)`;
    await page.route("**/api/orientation/refresh-faces", (route) => route.fulfill({ status: 409, json: { detail } }));
    await interceptionReady(page);
    await fixedCard(page, 8).getByRole("checkbox").check();
    await page.getByRole("button", { name: "Detect faces again" }).click();
    await dialog.getByRole("checkbox", { name: "Each photo above is upright" }).check();
    await dialog.getByRole("button", { name: "Simulate detecting faces on 1 photo" }).click();
    await expect(dialog.getByTestId("detection-refusal")).toHaveText(detail);
    await dialog.getByRole("button", { name: "Cancel" }).click();
    await page.unroute("**/api/orientation/refresh-faces");
  });

  test("holds off a merge while a face detection request holds the slot, and warns while a detection may run", async ({ page }) => {
    const anchor = await firstPersonId(SMALL);
    let held = true;
    await page.route("**/api/merge/current", (route) => (held ? route.fulfill({ json: heldDetection }) : route.continue()));
    await openWorkbench(page, SMALL, anchor);
    const note = "A face detection request is active, so no merge can start until it ends.";
    await expect(page.getByTestId("other-run-note")).toHaveText(note);
    held = false;
    await expect(page.getByTestId("other-run-note")).toHaveCount(0);
    await page.unroute("**/api/merge/current");

    await cards(page).first().click();
    await page.keyboard.press("m");
    const merge = page.getByTestId("merge-dialog");
    await expect(merge.getByTestId("merge-summary")).toBeVisible();
    await expect(merge.locator('[data-warning="detection"]')).toHaveCount(0);
    await merge.getByRole("button", { name: "Cancel" }).click();
    await page.route("**/api/orientation/detection", (route) =>
      route.fulfill({ json: { running: null, last_request_at: new Date().toISOString(), warn: true } }),
    );
    await interceptionReady(page);
    await page.keyboard.press("m");
    await expect(merge.locator('[data-warning="detection"]')).toContainText("Immich's queue status could not be read, and this tool last requested face detection at ");
    await merge.getByRole("button", { name: "Cancel" }).click();
    await page.unroute("**/api/orientation/detection");
  });

  const cancelAcrossTheRead = async (page: Page, dialog: Locator, url: string, reply: (route: Route) => Promise<void>, open: () => Promise<void>, ready: string, key = "detection") => {
    const answer = await holdRoute(page, url, reply);
    await open();
    await expect(dialog.getByRole("button", { name: "Reading the queue..." })).toBeVisible();
    const cancel = dialog.getByRole("button", { name: "Cancel" });
    const warnings = dialog.locator('[data-warning^="detection"]');
    await expect(warnings).toHaveCount(0);
    const before = await cancel.boundingBox();
    await cancel.hover();
    await page.mouse.down();
    answer();
    await expect(dialog.getByRole("button", { name: ready })).toBeEnabled();
    // A read the browser dropped shows as detection-unread, so a failure here tells it from a warning that never came.
    await expect(warnings).toHaveAttribute("data-warning", key);
    expect(await cancel.boundingBox()).toEqual(before);
    await page.mouse.up();
    await expect(dialog).toHaveCount(0);
    await page.unroute(url);
  };

  for (const [size, viewport] of Object.entries({ "a full screen": null, "a short screen": { width: 1280, height: 480 } })) {
    test(`keeps Cancel in place on ${size} when a confirmation's read of the queue brings a warning`, async ({ page }) => {
      if (viewport !== null) await page.setViewportSize(viewport);
      await openWorkbench(page, SMALL, await firstPersonId(SMALL));
      await cards(page).first().click();
      const warn = (route: Route) => route.fulfill({ json: { running: null, last_request_at: new Date().toISOString(), warn: true } });
      await cancelAcrossTheRead(page, page.getByRole("dialog", { name: "Confirm merge" }), "**/api/orientation/detection", warn, () => page.keyboard.press("m"), "Simulate merge");

      await openOrientation(page, SMALL);
      await acceptTurn(page, 1, "2");
      const apply = page.getByRole("button", { name: "Apply 1 accepted" });
      const running = async (route: Route) => {
        const response = await route.fetch();
        const settings = (await response.json()) as Record<string, unknown>;
        await route.fulfill({ response, json: { ...settings, queues: [{ name: "faceDetection", active: 1, waiting: 12, paused: false, running: true }] } });
      };
      await cancelAcrossTheRead(page, page.getByRole("dialog", { name: "Confirm turns" }), "**/api/face-settings", running, () => apply.click(), "Simulate 1 turn");
    });
  }

  test("says in the merge and turn confirmations when the queue could not be read, and keeps Cancel in place", async ({ page }) => {
    const drop = (route: Route) => route.abort();
    await openWorkbench(page, SMALL, await firstPersonId(SMALL));
    await cards(page).first().click();
    await cancelAcrossTheRead(page, page.getByRole("dialog", { name: "Confirm merge" }), "**/api/orientation/detection", drop, () => page.keyboard.press("m"), "Simulate merge", "detection-unread");

    await openOrientation(page, SMALL);
    await acceptTurn(page, 1, "2");
    const apply = page.getByRole("button", { name: "Apply 1 accepted" });
    await cancelAcrossTheRead(page, page.getByRole("dialog", { name: "Confirm turns" }), "**/api/face-settings", drop, () => apply.click(), "Simulate 1 turn", "detection-unread");
  });

  test("keeps Cancel in place when a late status answer names the detection request", async ({ page }) => {
    const answer = await holdRoute(page, "**/api/status");
    await openFixed(page, SMALL);
    await fixedCard(page, 16).getByRole("checkbox").check();
    await page.getByRole("button", { name: "Detect faces again" }).click();
    const dialog = page.getByRole("dialog", { name: "Confirm face detection" });
    await expect(dialog.getByRole("button", { name: "Reading the mode..." })).toBeDisabled();
    const cancel = dialog.getByRole("button", { name: "Cancel" });
    const before = await cancel.boundingBox();
    answer();
    await expect(dialog.getByRole("button", { name: "Simulate detecting faces on 1 photo" })).toBeVisible();
    expect(await cancel.boundingBox()).toEqual(before);
    await page.setViewportSize({ width: 1280, height: 900 });
    await expect.poll(async () => {
      const box = (await dialog.boundingBox())!;
      return Math.abs(box.y - (900 - box.y - box.height));
    }).toBeLessThan(1);
    await cancel.click();
    await expect(dialog).toHaveCount(0);
  });

  test("holds off turns and detection requests while a run started elsewhere holds the slot", async ({ page }) => {
    await openOrientation(page, SMALL);
    await acceptTurn(page, 1, "2");
    const apply = page.getByRole("button", { name: "Apply 1 accepted" });
    await expect(apply).toBeEnabled();
    let held = true;
    await page.route("**/api/merge/current", (route) => (held ? route.fulfill({ json: heldDetection }) : route.continue()));
    const note = page.getByTestId("other-run-note");
    await expect(note).toHaveText("A face detection request is active, so no photo can be turned until it ends.");
    await expect(apply).toBeDisabled();
    await showFixed(page);
    await expect(note).toHaveText("A face detection request is active, so face detection cannot be requested until it ends.");
    held = false;
    await expect(note).toHaveCount(0);
    await page.unroute("**/api/merge/current");
  });

  test("shows a wide and a tall photo whole in all four turns, one at a time, with no page scroll", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await openOrientation(page, SMALL);
    await chooseLayout(page, "One at a time");
    const shapes = new Set<string>();
    for (const n of [1, 2]) {
      await expect(singlePhoto(page)).toHaveAttribute("data-asset-id", orientationAsset(n));
      const tiles = page.getByTestId("turn-tile");
      await expect(tiles).toHaveCount(4);
      await expect.poll(() => tiles.locator("img:not([data-testid])").evaluateAll((images) => images.every((image) => (image as HTMLImageElement).complete))).toBe(true);
      const boxes = await tiles.evaluateAll((frames) =>
        frames.map((frame) => {
          const image = frame.querySelector("img")!;
          const [outer, inner] = [frame.getBoundingClientRect(), image.getBoundingClientRect()];
          return {
            natural: image.naturalWidth / image.naturalHeight,
            angle: Number((frame as HTMLElement).dataset.angle),
            drawn: inner.width / inner.height,
            inside: inner.left >= outer.left - 0.5 && inner.top >= outer.top - 0.5 && inner.right <= outer.right + 0.5 && inner.bottom <= outer.bottom + 0.5,
            fills: Math.abs(inner.width - outer.width) < 1 || Math.abs(inner.height - outer.height) < 1,
          };
        }),
      );
      for (const box of boxes) {
        expect(box.inside && box.fills, JSON.stringify(box)).toBe(true);
        expect(box.drawn).toBeCloseTo(box.angle % 180 === 0 ? box.natural : 1 / box.natural, 1);
      }
      shapes.add(boxes[0].natural > 1 ? "wide" : "tall");
      await page.keyboard.press("ArrowRight");
    }
    expect([...shapes].sort()).toEqual(["tall", "wide"]);
    expect(await page.evaluate(() => document.documentElement.scrollHeight)).toBeLessThanOrEqual(720);
  });

  test("answers one at a time, reaches the dismissed photo with Previous, removes its answer, and keeps the photo in the grid", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await openOrientation(page, SMALL);
    await chooseLayout(page, "One at a time");
    const shown = singlePhoto(page);
    await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(1));
    // The answers wait for the picture, also for one preloaded and so taken from the browser's cache.
    const answerable = page.getByTestId("answer-bar").getByRole("button", { name: /^1 is already upright/ });
    await expect(answerable).toHaveAttribute("aria-disabled", "false");
    await expect.poll(() => page.getByTestId("preload").evaluate((image) => (image as HTMLImageElement).complete)).toBe(true);
    await page.keyboard.press("ArrowRight");
    await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(2));
    await expect(answerable).toHaveAttribute("aria-disabled", "false");
    await page.keyboard.press("ArrowLeft");
    await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(1));
    await expect(answerable).toHaveAttribute("aria-disabled", "false");
    await page.keyboard.press("d");
    await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(2));
    await expect(answerable).toHaveAttribute("aria-disabled", "false");
    const zoom = page.getByTestId("answer-bar").getByRole("button", { name: /^Zoom/ });
    const picture = page.getByTestId("turn-tile").first();
    const unanswered = { zoom: await zoom.boundingBox(), picture: (await picture.boundingBox())?.height };
    await page.getByRole("button", { name: "Previous photo" }).click();
    await expect(shown).toHaveAttribute("data-status", "dismissed");
    const remove = page.getByTestId("answer-bar").getByRole("button", { name: "Remove answer" });
    await expect(remove).toBeVisible();
    expect({ zoom: await zoom.boundingBox(), picture: (await picture.boundingBox())?.height }).toEqual(unanswered);
    await remove.click();
    await expect(shown).toHaveAttribute("data-status", "pending");
    await expect(answerable).toHaveAttribute("aria-disabled", "false");
    await page.keyboard.press("3");
    await page.keyboard.press("Enter");
    await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(2));
    await expect(page.getByTestId("accepted-count")).toHaveText("1 turn accepted");
    await page.keyboard.press("ArrowLeft");
    await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(1));
    await expect(remove).toBeVisible();
    expect((await picture.boundingBox())?.height).toBe(unanswered.picture);
    await page.keyboard.press("ArrowRight");
    await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(2));
    await page.keyboard.press("z");
    await expect(page.getByTestId("turn-tile").first()).toHaveAttribute("data-scale", "3.00");
    await chooseLayout(page, "Grid");
    await expect(suspectCard(page, 2)).toBeFocused();
    await expect(suspectCard(page, 1)).toHaveAttribute("data-accepted", "true");
    await restoreSuspect(page, 1);
  });

  test("records the picture picked on going on, by a press or the Right key, one at a time", async ({ page }) => {
    await openOrientation(page, SMALL);
    await chooseLayout(page, "One at a time");
    const shown = singlePhoto(page);
    const upright = page.getByTestId("answer-bar").getByRole("button", { name: /^1 is already upright/ });
    const next = page.getByRole("button", { name: "Next photo" });
    const half = page.getByRole("button", { name: "Turn 180° clockwise (key 3)" });
    try {
      await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(1));
      await expect(upright).toHaveAttribute("aria-disabled", "false");
      await expect(page.getByTestId("current-mark")).toHaveCount(1);
      await upright.hover();
      await expect(page.getByTestId("named-outline")).toHaveCount(1);
      await half.click();
      await expect(upright).toHaveAttribute("aria-disabled", "true");
      await next.click();
      await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(2));
      await expect(page.getByTestId("orientation-note")).toContainText("Turn 180° accepted.");
      await expect(page.getByTestId("accepted-count")).toHaveText("1 turn accepted");
      await expect(upright).toHaveAttribute("aria-disabled", "false");
      await page.keyboard.press("2");
      await page.keyboard.press("ArrowRight");
      await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(3));
      await expect.poll(() => storedTurns(page, SMALL)).toEqual([orientationAsset(1), orientationAsset(2)]);
    } finally {
      const left = await storedTurns(page, SMALL);
      if (left.length > 0) await page.request.post(`${SMALL}/api/orientation/turns/remove`, { data: { asset_ids: left } });
    }
  });

  test("withdraws no answer by a key or a lost press after Remove answer had the focus, one at a time", async ({ page }) => {
    await openOrientation(page, SMALL);
    await chooseLayout(page, "One at a time");
    const shown = singlePhoto(page);
    const bar = page.getByTestId("answer-bar");
    const view = page.getByTestId("single-view");
    const upright = bar.getByRole("button", { name: /^1 is already upright/ });
    const remove = bar.getByRole("button", { name: "Remove answer" });
    const previous = page.getByRole("button", { name: "Previous photo" });
    const sent: string[] = [];
    page.on("request", (request) => {
      if (request.method() === "POST") sent.push(new URL(request.url()).pathname.replace("/api/orientation/", ""));
    });
    try {
      for (const n of [1, 2]) {
        await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(n));
        await expect(upright).toHaveAttribute("aria-disabled", "false");
        await page.keyboard.press("d");
      }
      await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(3));
      await previous.click();
      await expect(remove).toBeVisible();
      sent.length = 0;

      await remove.hover();
      await page.mouse.down();
      await page.mouse.move(5, 5);
      await page.mouse.up();
      await expect(remove).not.toBeFocused();

      for (const [arrow, n] of [["ArrowLeft", 1], ["ArrowRight", 2]] as const) {
        await remove.focus();
        await page.keyboard.press(arrow);
        await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(n));
        await expect(view).toBeFocused();
        await expect(remove).toBeVisible();
        await expect(upright).toHaveAttribute("aria-disabled", "false");
        await page.keyboard.press("Enter");
        await page.keyboard.press("Space");
      }
      expect(sent).toEqual([]);

      await remove.focus();
      await page.keyboard.press("3");
      await expect(view).toBeFocused();
      await page.keyboard.press("Enter");
      await expect.poll(() => storedTurns(page, SMALL)).toEqual([orientationAsset(2)]);
      expect(sent).toEqual(["correct"]);

      await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(3));
      await previous.click();
      await previous.click();
      await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(1));
      await expect(remove).toBeVisible();
      await previous.focus();
      for (let press = 0; press < 20 && !(await remove.evaluate((button) => button === document.activeElement)); press++) await page.keyboard.press("Tab");
      await expect(remove).toBeFocused();
      await page.keyboard.press("Enter");
      await expect(shown).toHaveAttribute("data-status", "pending");
      expect(sent).toEqual(["correct", "restore"]);
    } finally {
      const left = await storedTurns(page, SMALL);
      if (left.length > 0) await page.request.post(`${SMALL}/api/orientation/turns/remove`, { data: { asset_ids: left } });
      for (const n of [1, 2]) await page.request.post(`${SMALL}/api/orientation/restore`, { data: { asset_ids: [orientationAsset(n)] } });
    }
  });

  test("corrects a dismissed photo's answer by mouse, one at a time", async ({ page }) => {
    await openOrientation(page, SMALL);
    await chooseLayout(page, "One at a time");
    const shown = singlePhoto(page);
    const bar = page.getByTestId("answer-bar");
    const upright = bar.getByRole("button", { name: /^1 is already upright/ });
    const previous = page.getByRole("button", { name: "Previous photo" });
    const facts = page.getByTestId("accept-status");
    try {
      await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(1));
      await expect(upright).toHaveAttribute("aria-disabled", "false");
      await upright.click();
      await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(2));
      await previous.click();
      await expect(facts).toHaveText("Answered: 1 is upright");
      await bar.getByRole("button", { name: /^Can't tell/ }).click();
      await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(2));
      await previous.click();
      await expect(facts).toHaveText("Answered: Can't tell");
      await page.getByRole("button", { name: "Turn 180° clockwise (key 3)" }).click();
      await expect(facts).toHaveText("Answered: Can't tell. New: turn 180°");
      await page.getByRole("button", { name: "Next photo" }).click();
      await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(2));
      await expect.poll(() => storedTurns(page, SMALL)).toEqual([orientationAsset(1)]);
      await previous.click();
      await expect(shown).toHaveAttribute("data-status", "pending");
      await expect(facts).toContainText("Turn 180° clockwise: queued for apply");
    } finally {
      const left = await storedTurns(page, SMALL);
      if (left.length > 0) await page.request.post(`${SMALL}/api/orientation/turns/remove`, { data: { asset_ids: left } });
      await restoreSuspect(page, 1);
    }
  });

  test("picks and goes on with a double click or a double tap, and does no more with a third click", async ({ page, browser }) => {
    await openOrientation(page, SMALL);
    await chooseLayout(page, "One at a time");
    const shown = singlePhoto(page);
    const upright = page.getByTestId("answer-bar").getByRole("button", { name: /^1 is already upright/ });
    const tile = (on: Page, key: number) => on.getByRole("button", { name: new RegExp(`key ${key}\\)$`) });
    await expect(upright).toHaveAttribute("aria-disabled", "false");
    await tile(page, 2).click({ clickCount: 3 });
    await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(2));
    await expect.poll(() => storedTurns(page, SMALL)).toEqual([orientationAsset(1)]);
    await expect(upright).toHaveAttribute("aria-disabled", "false");
    await expect(page.locator('[data-testid="turn-tile"][aria-pressed="true"]')).toHaveCount(0);
    await tile(page, 3).dblclick();
    await expect(shown).toHaveAttribute("data-asset-id", orientationAsset(3));
    await expect.poll(() => storedTurns(page, SMALL)).toEqual([orientationAsset(1), orientationAsset(2)]);

    await page.request.post(`${SMALL}/api/orientation/turns/remove`, { data: { asset_ids: [1, 2].map(orientationAsset) } });
    const phone = await browser.newPage({ hasTouch: true, isMobile: true, viewport: { width: 390, height: 844 } });
    try {
      await openOrientation(phone, SMALL);
      await chooseLayout(phone, "One at a time");
      await expect(singlePhoto(phone)).toHaveAttribute("data-asset-id", orientationAsset(1));
      await expect(phone.getByTestId("answer-bar").getByRole("button", { name: /^1 is already upright/ })).toHaveAttribute("aria-disabled", "false");
      await tile(phone, 4).tap();
      await tile(phone, 4).tap();
      await expect(singlePhoto(phone)).toHaveAttribute("data-asset-id", orientationAsset(2));
      await expect.poll(() => storedTurns(page, SMALL)).toEqual([orientationAsset(1)]);
      expect(await phone.evaluate(() => window.visualViewport?.scale)).toBe(1);
    } finally {
      await phone.close();
    }
  });

  test("names the filters that are on without moving a picture or an answer button, one at a time", async ({ page }) => {
    await openOrientation(page, SMALL);
    await chooseLayout(page, "One at a time");
    for (const size of [
      { width: 1280, height: 720 },
      { width: 390, height: 844 },
    ]) {
      await page.setViewportSize(size);
      await page.goto(`${SMALL}/#/orientation`);
      const places = () =>
        page.locator('[data-testid="turn-tile"], [data-testid="answer-bar"] button[aria-keyshortcuts]').evaluateAll((elements) =>
          elements.map((element) => {
            const box = element.getBoundingClientRect();
            return [box.x, box.y, box.width, box.height].map(Math.round).join(",");
          }),
        );
      await expect(page.getByTestId("turn-tile")).toHaveCount(4);
      await expect(page.getByTestId("filter-chips")).toHaveCount(0);
      const before = await places();
      await page.goto(`${SMALL}/#/orientation?faces=at-most-one`);
      await expect(page.getByRole("button", { name: "Clear the filter: At most one face" })).toBeVisible();
      await expect(page.getByTestId("turn-tile")).toHaveCount(4);
      expect(await places()).toEqual(before);
      await page.reload();
      await page.getByRole("button", { name: "Clear the filter: At most one face" }).click();
      await expect(page.getByTestId("filter-chips")).toHaveCount(0);
      await expect(page).toHaveURL(`${SMALL}/#/orientation`);
    }
  });

  test("keeps the answer row and the photo where they are with ten accepted turns, one at a time", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    let ten = false;
    await page.route("**/api/orientation/turns", async (route) => {
      if (!ten || route.request().method() !== "GET") return route.continue();
      const listed = await (await page.request.get(`${SMALL}/api/orientation/suspects?status=pending&offset=0&limit=100`)).json();
      const turns = Array.from({ length: 10 }, (_, n) => ({ turn: 90, bulk: false, suspect: { ...listed.suspects[1], asset_id: `not-listed-${n}` } }));
      await route.fulfill({ json: { turns } });
    });
    const places = () =>
      page.locator('[data-testid="turn-tile"], [data-testid="answer-bar"] button[aria-keyshortcuts]').evaluateAll((elements) =>
        elements.map((element) => {
          const box = element.getBoundingClientRect();
          return [box.x, box.y, box.width, box.height].map(Math.round).join(",");
        }),
      );
    await openOrientation(page, SMALL);
    await chooseLayout(page, "One at a time");
    await expect(page.getByTestId("turn-tile")).toHaveCount(4);
    await expect(page.getByTestId("accepted-count")).toBeHidden();
    const before = await places();
    ten = true;
    await page.getByRole("button", { name: "Refresh" }).click();
    await expect(page.getByTestId("accepted-count")).toHaveText("10 turns accepted");
    expect(await places()).toEqual(before);
  });

  test("the source actions queue what the scan and the smart search find", async ({ page }) => {
    await openOrientation(page, SMALL);

    await openFindPhotos(page);
    await page.getByRole("button", { name: "Scan duplicates" }).click();
    await expect(page.getByTestId("source-note")).toHaveText(/^Duplicate scan: 1 pair, /);
    await orientationFilter(page, "Source", /^Duplicates/);
    // The scan links both copies of the pair and proposes a turn for each.
    await expect(suspectCard(page, 10).getByTestId("proposed-mark")).toHaveCount(1);
    await expect(suspectCard(page, 11).getByTestId("proposed-mark")).toHaveCount(1);
    await expect(suspectCard(page, 11)).toContainText("pair");

    await page.getByRole("button", { name: "Smart search" }).click();
    const search = page.getByRole("dialog", { name: "Smart search" });
    await search.getByRole("button", { name: "an upside-down photo" }).click();
    await expect(search.getByRole("textbox")).toHaveValue("an upside-down photo");
    await search.getByRole("spinbutton").fill("10");
    await search.getByRole("button", { name: "Search" }).click();
    await expect(search).toHaveCount(0);
    // The stub ranks four results, one of them a video the tab cannot turn.
    await expect(page.getByTestId("source-note")).toHaveText(/^Smart search: 4 results, .*, 1 is not an image the tab can turn\.$/);
    await orientationFilter(page, "Source", /^Search/);
    await expect(suspectCard(page, 12)).toBeVisible();
    await expect(suspectCard(page, 13)).toBeVisible();
    await expect(suspectCard(page, 15)).toHaveCount(0);

    await expect(page.getByRole("button", { name: "Import CSV" })).toHaveCount(0);
  });

  test("the CLIP scan control shows its idle state and the reason a start is refused", async ({ page }) => {
    await openOrientation(page, SMALL);
    await openFindPhotos(page);
    const rotation = page.getByTestId("rotation-scan");
    await expect(rotation.getByTestId("rotation-unavailable")).toContainText("IMMICHMERGE_ROTATION_MODEL is not set");
    await expect(rotation.getByRole("button", { name: "Start rotation scan" })).toBeDisabled();
    await expect(rotation.getByRole("button", { name: "Stop rotation scan" })).toHaveCount(0);

    const clip = page.getByTestId("clip-scan");
    await expect(clip.getByTestId("clip-state")).toHaveText("Idle");
    await expect(clip.getByRole("button", { name: "Start CLIP scan" })).toBeEnabled();
    await expect(clip.getByRole("button", { name: "Stop CLIP scan" })).toHaveCount(0);
    await expect(clip.getByRole("alert")).toHaveCount(0);
    await clip.getByRole("button", { name: "Start CLIP scan" }).click();
    await expect(clip.getByTestId("clip-request-error")).toContainText("Starting the CLIP scan failed: No database URL is configured");
    await expect(clip.getByRole("button", { name: "Start CLIP scan" })).toBeEnabled();
  });

  test("the automatic scans area shows the schedule beside the manual actions", async ({ page }) => {
    await openOrientation(page, SMALL);
    await openFindPhotos(page);
    const automatic = page.getByTestId("automatic-scans");
    await expect(automatic.getByTestId("schedule-interval")).toHaveText("off");
    await expect(automatic.getByRole("button", { name: "Scan now" })).toBeEnabled();
  });

  test("leaves every card in its place when the apply bar comes, and reaches it by keyboard", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await openOrientation(page, SMALL);
    await suspectCard(page, 1).focus();
    const before = await suspectCard(page, 1).boundingBox();
    await expect(page.getByTestId("accepted-bar")).toBeHidden();
    await page.keyboard.press("Space");
    await expect(page.getByTestId("accepted-bar")).toBeVisible();
    expect(await suspectCard(page, 1).boundingBox()).toEqual(before);
    // The last card scrolls clear of the bar.
    await page.getByTestId("suspect-grid").evaluate((element) => element.scrollTo(0, element.scrollHeight));
    const bar = (await page.getByTestId("accepted-bar").boundingBox())!;
    const last = (await suspectCards(page).last().boundingBox())!;
    expect(last.y + last.height).toBeLessThanOrEqual(bar.y);
    const clear = page.getByRole("button", { name: "Clear selection" });
    for (let presses = 0; presses < 40 && !(await clear.evaluate((element) => element === document.activeElement)); presses++) await page.keyboard.press("Tab");
    await expect(clear).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(page.getByTestId("accepted-bar")).toBeHidden();
  });

  test("keeps the card size over a reload, with the focused card in view", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await openOrientation(page, SMALL);
    const size = page.getByRole("radiogroup", { name: "Card size" });
    // The focused card, since the others may leave the window with larger cards.
    const width = async () => (await last.boundingBox())!.width;
    // The last card of the queue, which larger cards push furthest down.
    await suspectCards(page).last().focus();
    const focused = await page.evaluate(() => document.activeElement?.getAttribute("data-asset-id"));
    const last = page.locator(`[data-asset-id="${focused}"]`);
    const medium = await width();
    await size.getByRole("radio", { name: "Large cards" }).click();
    await expect.poll(width, { message: `medium was ${medium}` }).toBeGreaterThan(medium * 1.3);
    await expect(last).toBeInViewport();
    await page.reload();
    await suspectCards(page).first().waitFor();
    await expect(size.getByRole("radio", { name: "Large cards" })).toBeChecked();
    expect((await suspectCards(page).first().boundingBox())!.width).toBeGreaterThan(medium * 1.3);
  });

  test("keeps the photos high on a small desktop: one line for the scans and one row of filters", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await openOrientation(page, SMALL);
    const box = async (testId: string) => (await page.getByTestId(testId).boundingBox())!;
    const line = await box("find-line");
    expect(line.height).toBeLessThanOrEqual(40);
    expect((await box("review-row")).height).toBeLessThanOrEqual(40);
    expect((await box("suspect-grid")).y).toBeLessThanOrEqual(130);
    // The question ends the scans' line, so it takes no line of its own.
    const question = (await page.getByText("Which way up should the photo be?").boundingBox())!;
    expect(question.y).toBeGreaterThanOrEqual(line.y);
    expect(question.y + question.height).toBeLessThanOrEqual(line.y + line.height);
    // A note lies over the grid, so it moves no card.
    const before = await suspectCard(page, 1).boundingBox();
    await suspectCard(page, 1).focus();
    await page.keyboard.press("Enter");
    await expect(page.getByTestId("orientation-note")).toBeVisible();
    expect(await suspectCard(page, 1).boundingBox()).toEqual(before);
  });

  test("takes a press on the grid's note itself, and lets the last card be scrolled clear of it", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await openOrientation(page, SMALL);
    const sent: string[] = [];
    page.on("request", (request) => {
      if (request.method() === "POST") sent.push(request.url());
    });
    await suspectCard(page, 1).focus();
    await page.keyboard.press("Enter");
    const note = page.getByTestId("grid-note");
    await expect(note).toContainText("Pick the upright option first");
    // Whatever button the note lies over, a press on the note reaches none.
    const box = (await note.boundingBox())!;
    expect(box.x + box.width / 2).toBeGreaterThan(640);
    await page.mouse.click(box.x + 20, box.y + box.height / 2);
    await page.getByTestId("suspect-grid").evaluate((element) => element.scrollTo(0, element.scrollHeight));
    const last = (await suspectCards(page).last().boundingBox())!;
    expect(last.y + last.height).toBeLessThanOrEqual((await note.boundingBox())!.y);
    await note.getByRole("button", { name: "Close the note" }).click();
    await expect(note).toBeHidden();
    expect(sent).toEqual([]);
  });

  test("does not scroll the grid when the apply bar or the note goes while the focused card is out of sight", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await openOrientation(page, SMALL);
    const grid = page.getByTestId("suspect-grid");
    const top = () => grid.evaluate((element) => element.scrollTop);
    const away = async () => {
      await grid.evaluate((element) => element.scrollTo(0, element.scrollHeight));
      // The card with the focus is out of the window, and its row may still be drawn.
      await expect.poll(top).toBeGreaterThan(300);
      return top();
    };
    for (const leave of [() => page.keyboard.press("Escape"), () => page.getByRole("button", { name: "Clear selection" }).click()]) {
      await grid.evaluate((element) => element.scrollTo(0, 0));
      await suspectCard(page, 1).focus();
      await page.keyboard.press("Space");
      await expect(page.getByTestId("accepted-bar")).toBeVisible();
      const before = await away();
      await leave();
      await expect(page.getByTestId("accepted-bar")).toBeHidden();
      await page.waitForTimeout(300);
      expect(await top()).toBe(before);
    }
    await grid.evaluate((element) => element.scrollTo(0, 0));
    await suspectCard(page, 1).focus();
    await page.keyboard.press("Enter");
    const before = await away();
    await page.getByRole("button", { name: "Close the note" }).click();
    await page.waitForTimeout(300);
    expect(await top()).toBe(before);
  });

  test("keeps a scan's failure readable on the closed line at every width, whatever else runs", async ({ page }) => {
    const run = { run: "1", state: "running", done: 4200, total: 100000, added: 0, updated: 0, kept: 0, unscored: 0, error: null, note: null, started_at: "2026-01-01T00:00:00+00:00", ended_at: null };
    await page.route("**/api/orientation/clip", (route) => route.fulfill({ json: { ...run, phase: "scoring", started_by: "person", classifier: null, model_check: null } }));
    await page.route("**/api/orientation/rotation", (route) => route.fulfill({ json: { ...run, state: "error", error: "Starting the machine learning service failed", phase: "library", started_by: "schedule", unavailable: null } }));
    await page.route("**/api/orientation/schedule", (route) => route.fulfill({ json: { interval_hours: 6, next_run_at: null, running: true, last: null } }));
    await openOrientation(page, SMALL);
    const failure = page.getByTestId("find-failure");
    for (const width of [640, 700, 768, 900, 1024, 1280]) {
      await page.setViewportSize({ width, height: 720 });
      await expect(failure).toBeInViewport();
      // The width in sight, since the line clips what runs past its own end.
      const sight = await failure.evaluate((element) => {
        const own = element.getBoundingClientRect();
        const line = element.closest('[data-testid="find-scans"]')!.getBoundingClientRect();
        return Math.min(own.right, line.right) - Math.max(own.left, line.left);
      });
      expect(sight, `at ${width}`).toBeGreaterThanOrEqual(150);
    }
  });

  test("keeps the Filters menu in the window where its button wraps to the row's start", async ({ page }) => {
    await page.route("**/api/orientation/suspects?**", async (route) => {
      const answer = await route.fetch();
      const page_ = await answer.json();
      await route.fulfill({ json: { ...page_, counts: { ...page_.counts, compared: 1 } } });
    });
    await openOrientation(page, SMALL);
    for (const width of [640, 660, 700, 768]) {
      await page.setViewportSize({ width, height: 720 });
      await page.getByRole("button", { name: /^Filters/ }).click();
      const dialog = page.getByRole("dialog", { name: "Filters" });
      const compared = dialog.getByRole("switch", { name: /Both detectors judged it/ });
      if ((await compared.getAttribute("aria-checked")) !== "true") await compared.click();
      await expect(compared).toHaveAttribute("aria-checked", "true");
      const box = (await dialog.boundingBox())!;
      expect(box.x, `at ${width}`).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width, `at ${width}`).toBeLessThanOrEqual(width);
      await dialog.getByRole("button", { name: "Close" }).click();
    }
  });

  test("keeps the Filters menu where it opened while a filter in it is pressed", async ({ page }) => {
    await page.route("**/api/orientation/suspects?**", async (route) => {
      const answer = await route.fetch();
      const page_ = await answer.json();
      await route.fulfill({ json: { ...page_, counts: { ...page_.counts, compared: 1 } } });
    });
    await openOrientation(page, SMALL);
    for (const width of [640, 1024, 1280]) {
      await page.setViewportSize({ width, height: 720 });
      await page.getByRole("button", { name: /^Filters/ }).click();
      const dialog = page.getByRole("dialog", { name: "Filters" });
      const compared = dialog.getByRole("switch", { name: /Both detectors judged it/ });
      const opened = (await dialog.boundingBox())!;
      for (const state of ["true", "false"]) {
        await compared.click();
        await expect(compared).toHaveAttribute("aria-checked", state);
        const box = (await dialog.boundingBox())!;
        expect([box.x, box.y], `at ${width}`).toEqual([opened.x, opened.y]);
        expect(box.width, `at ${width}`).toBe(opened.width);
      }
      await dialog.getByRole("button", { name: "Close" }).click();
    }
  });
});
