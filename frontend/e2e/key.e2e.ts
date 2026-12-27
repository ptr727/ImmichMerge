import { expect, test } from "@playwright/test";
import { MERGE_FAIL, OUT } from "./env";

const EMAIL = "owner@example.invalid";
const PASSWORD = "constructed-owner-password";

// The grant changes the stub's key, so it runs on a stub whose specs never read what the key lacks.
test("grants the key its missing permission from the Status page", async ({ page }) => {
  test.skip(MERGE_FAIL === "", "needs the mergefail stub");
  await page.goto(`${MERGE_FAIL}/#/status`);
  await page.getByRole("button", { name: "Grant missing permissions" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("checkbox", { name: "job.create" })).toBeChecked();
  const grant = dialog.getByRole("button", { name: "Grant" });
  await expect(grant).toBeDisabled();
  await dialog.getByLabel("Immich email").fill(EMAIL);
  await dialog.getByLabel("Immich password").fill("wrong-password");
  const before = await grant.boundingBox();
  await grant.click();
  await expect(dialog.getByTestId("grant-error")).toContainText("Incorrect email or password");
  await expect(dialog.getByLabel("Immich password")).toHaveValue("");
  expect(await grant.boundingBox()).toEqual(before);
  await page.screenshot({ path: `${OUT}/key-grant-refused.png` });
  await dialog.getByLabel("Immich password").fill(PASSWORD);
  await grant.click();
  await expect(dialog.getByTestId("grant-result")).toHaveText("The API key now holds job.create.");
  await page.screenshot({ path: `${OUT}/key-grant-done.png` });
  await dialog.getByRole("button", { name: "Close" }).click();
  await expect(page.getByRole("button", { name: "Grant missing permissions" })).toHaveCount(0);
  await expect(page.getByRole("listitem").filter({ hasText: /^job\.create$/ })).toBeVisible();
});
