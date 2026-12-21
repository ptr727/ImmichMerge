import { expect, test, type Page } from "@playwright/test";
import { SMALL } from "./env";

// The small stub is in dry run, and this spec only cancels confirmations, so no state needs cleaning up.
async function group(page: Page): Promise<number> {
  await page.goto(`${SMALL}/#/groups`);
  await page.getByRole("button", { name: "Group", exact: true }).click();
  await expect(page.getByTestId("grouping-state")).toHaveText(/^(Done|Failed|Stopped)/, { timeout: 120_000 });
  await expect(page.getByTestId("grouping-state")).toHaveText(/^Done/);
  await expect(page.getByTestId("groups-summary")).toBeVisible();
  return page.getByTestId("group-row").count();
}

test("groups unnamed people, opens a group in the grid, and opens the merge confirmations without sending any", async ({ page }) => {
  const merges: string[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname === "/api/merge") merges.push(request.url());
  });
  const found = await group(page);
  test.skip(found === 0, "the synthetic library holds no group of unnamed people at the default cap");

  await page.getByTestId("group-row").first().click();
  await expect(page.getByTestId("group-view")).toBeVisible();
  const cards = page.locator('[role="gridcell"][data-index]');
  await cards.first().waitFor();
  const count = await cards.count();
  expect(count).toBeGreaterThan(0);
  await expect(page.locator('[role="gridcell"][data-selected="true"]')).toHaveCount(count);

  await cards.first().click();
  await expect(page.locator('[role="gridcell"][data-selected="true"]')).toHaveCount(count - 1);
  await cards.first().click();
  await expect(page.locator('[role="gridcell"][data-selected="true"]')).toHaveCount(count);

  const dialog = page.getByTestId("merge-dialog");
  await page.getByRole("button", { name: "Merge", exact: true }).click();
  await expect(dialog).toContainText("Confirm merge");
  await expect(dialog.getByTestId("merge-change")).toHaveCount(0);
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toHaveCount(0);

  await expect(page.getByRole("button", { name: "Merge and name" })).toBeDisabled();
  await page.getByRole("textbox", { name: "Name" }).fill("Sam Example");
  await page.getByRole("button", { name: "Merge and name" }).click();
  await expect(dialog.getByTestId("merge-change")).toContainText('named "Sam Example"');
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toHaveCount(0);

  await page.getByRole("button", { name: "Merge and hide" }).click();
  await expect(dialog.getByTestId("merge-change")).toContainText("hidden in Immich too");
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toHaveCount(0);

  await page.getByRole("button", { name: "All groups" }).click();
  await expect(page.getByTestId("group-row").first()).toBeVisible();
  expect(merges).toEqual([]);
});
