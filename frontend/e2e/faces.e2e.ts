import { expect, test, type Page } from "@playwright/test";
import { MERGE } from "./env";
import { holdRoute, people, type PersonSummary } from "./helpers";

// These specs share the live stub with the merge specs, so every move made here is undone before the next test.
test.describe.configure({ mode: "serial" });

const faces = (page: Page) => page.locator('[role="grid"] [data-face]');
const faceIds = (page: Page) => faces(page).evaluateAll((cards) => cards.map((card) => card.getAttribute("data-face") ?? ""));
const chosen = (page: Page) => page.getByTestId("selected-count");

async function named(index: number): Promise<PersonSummary> {
  return (await people(MERGE, 50)).filter((person) => person.name !== null && person.face_count >= 6)[index];
}

async function openFaces(page: Page, person: string): Promise<void> {
  await page.goto(`${MERGE}/#/workbench?anchor=${person}&view=faces`);
  await faces(page).first().waitFor();
}

// Reaches a control by Tab alone, so a test that uses it proves the keyboard can.
async function tabTo(page: Page, selector: string): Promise<void> {
  for (let press = 0; press < 80; press += 1) {
    if (await page.evaluate((target) => document.activeElement?.matches(target) === true, selector)) return;
    await page.keyboard.press("Tab");
  }
  throw new Error(`Tab never reached ${selector}`);
}

test.beforeEach(() => {
  test.skip(MERGE === "", "needs the live stub that E2E_MERGE_URL names");
});

test.afterEach(async () => {
  if (MERGE === "") return;
  const read = async <T,>(path: string): Promise<T> => (await (await fetch(`${MERGE}${path}`)).json()) as T;
  const post = (path: string) => fetch(`${MERGE}${path}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
  const moves = await read<{ run_id: string; mode: string; undo_run_id: number | null }[]>("/api/merges?limit=50&kind=face_move");
  for (const move of moves.filter((each) => each.mode === "live" && each.undo_run_id === null)) {
    const started = await post(`/api/face-moves/${move.run_id}/undo`);
    expect(started.ok).toBe(true);
    const undo = (await started.json()) as { run_id: string };
    await expect.poll(async () => (await read<{ state: string }>(`/api/merge/${undo.run_id}`)).state, { timeout: 30_000 }).toBe("done");
  }
  // The page may still be reading the store again, which refuses a second refresh until it ends.
  if (moves.length > 0) await expect.poll(async () => (await post("/api/refresh")).ok, { timeout: 60_000 }).toBe(true);
  await expect.poll(async () => (await read<{ state: string }>("/api/store")).state, { timeout: 60_000 }).toBe("ready");
});

test("the switch is kept by reload and Back, and each order lists the same faces", async ({ page }) => {
  const person = await named(0);
  await page.goto(`${MERGE}/#/workbench?anchor=${person.id}`);
  await page.getByRole("radio", { name: "This person's faces" }).click();
  await faces(page).first().waitFor();
  await page.reload();
  await faces(page).first().waitFor();
  await expect(page.getByRole("radio", { name: "This person's faces" })).toBeChecked();

  const unlike = await faceIds(page);
  await page.getByRole("combobox").selectOption("closer_to_other");
  await expect.poll(async () => (await faceIds(page)).length).toBe(unlike.length);
  const answered = (await (await fetch(`${MERGE}/api/people/${person.id}/outliers?order=closer_to_other&limit=500`)).json()) as { faces: { id: string }[] };
  await expect.poll(() => faceIds(page)).toEqual(answered.faces.map((face) => face.id));
  expect([...unlike].sort()).toEqual(answered.faces.map((face) => face.id).sort());

  await page.goBack();
  await expect(page.getByRole("radio", { name: "Candidates" })).toBeChecked();
});

test("C confirms the selection and takes it back, from the keyboard", async ({ page }) => {
  const person = await named(0);
  await openFaces(page, person.id);
  const before = await faceIds(page);
  await page.keyboard.press("ArrowRight");
  await page.keyboard.press("Shift+ArrowRight");
  await expect(chosen(page)).toHaveText("2 selected");
  await page.keyboard.press("c");
  await expect.poll(() => faceIds(page)).toEqual(before.slice(2));
  await expect(page.getByRole("button", { name: "2 confirmed" })).toBeVisible();
  await page.reload();
  await faces(page).first().waitFor();
  await expect.poll(() => faceIds(page)).toEqual(before.slice(2));

  await tabTo(page, '[title^="Show the faces confirmed"]');
  await page.keyboard.press("Enter");
  await expect.poll(async () => (await faceIds(page)).length).toBe(before.length);
  for (const id of before.slice(0, 2)) {
    await page.locator(`[role="grid"] [data-face="${id}"]`).focus();
    await page.keyboard.press("c");
  }
  await expect(page.getByRole("button", { name: "0 confirmed" })).toBeVisible();
});

async function selectFirstAndOpenMove(page: Page): Promise<string> {
  const [first] = await faceIds(page);
  await page.keyboard.press("ArrowRight");
  await page.keyboard.press("Space");
  await expect(chosen(page)).toHaveText("1 selected");
  await page.keyboard.press("m");
  await page.getByTestId("move-send").waitFor();
  return first;
}

async function sendAndClose(page: Page): Promise<void> {
  await tabTo(page, '[data-testid="move-send"]');
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("face-run-headline")).toContainText("Move completed");
  await page.keyboard.press("Escape");
  await expect(page.getByTestId("move-banner")).toBeVisible();
}

test("a move to a suggested person is made and undone from the keyboard", async ({ page }) => {
  const person = await named(1);
  await openFaces(page, person.id);
  const before = await faceIds(page);
  const first = await selectFirstAndOpenMove(page);
  await expect(page.getByTestId("move-send")).toBeDisabled();
  await tabTo(page, '[data-testid="move-suggested"] input');
  await page.keyboard.press("Space");
  await expect(page.getByTestId("move-to")).not.toContainText("nothing chosen yet");
  await sendAndClose(page);
  await expect.poll(() => faceIds(page)).not.toContain(first);

  await tabTo(page, '[data-testid="move-banner"] button');
  await page.keyboard.press("Enter");
  await tabTo(page, '[data-testid="move-undo-open"]');
  await page.keyboard.press("Enter");
  await tabTo(page, '[data-testid="merge-dialog"] button[title^="Move the faces back"]');
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("face-run-headline")).toContainText("Undo completed");
  await page.keyboard.press("Escape");
  await expect(page.getByTestId("move-undone")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect.poll(async () => (await faceIds(page)).sort()).toEqual([...before].sort());
});

test("a move to a searched person takes the face off this one", async ({ page }) => {
  const person = await named(2);
  const target = await named(3);
  await openFaces(page, person.id);
  const first = await selectFirstAndOpenMove(page);
  await tabTo(page, 'input[type="search"]');
  await page.keyboard.type(target.name ?? "");
  const found = page.locator(`[data-testid="move-choice"][data-person="${target.id}"]`);
  await found.waitFor();
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("face-run-headline")).toHaveCount(0);
  if ((await page.locator(`[data-testid="move-search"] [data-person="${target.id}"]`).count()) > 0) {
    await tabTo(page, `[data-testid="move-search"] [data-person="${target.id}"] input`);
  } else {
    await tabTo(page, '[data-testid="move-suggested"] input');
  }
  await page.keyboard.press("Space");
  await expect(page.getByTestId("move-to")).toContainText(target.name ?? "");
  await sendAndClose(page);
  await expect.poll(() => faceIds(page)).not.toContain(first);
});

test("a move to a new person creates it, and its report links to it", async ({ page }) => {
  const person = await named(4);
  await openFaces(page, person.id);
  const first = await selectFirstAndOpenMove(page);
  await tabTo(page, '[aria-label="Name of the new person"]');
  await page.keyboard.type("Person New");
  await sendAndClose(page);
  await tabTo(page, '[data-testid="move-banner"] button');
  await page.keyboard.press("Enter");
  await tabTo(page, '[data-testid="merge-dialog"] a');
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("anchor-identity")).toContainText("Person New");
  await expect.poll(() => faceIds(page)).toEqual([first]);

  await page.goto(`${MERGE}/#/status`);
  await expect(page.getByTestId("recent-merges").locator('[data-kind="face_move"]').first()).toContainText("Person New");
});

test("two faces are returned to unassigned, and the undo brings them back", async ({ page }) => {
  const person = await named(5);
  const requested: string[] = [];
  page.on("request", (request) => requested.push(request.url()));
  await openFaces(page, person.id);
  const before = await faceIds(page);
  await page.keyboard.press("ArrowRight");
  await page.keyboard.press("Shift+ArrowRight");
  await expect(chosen(page)).toHaveText("2 selected");
  await page.keyboard.press("m");
  const note = page.getByTestId("move-none-note");
  await expect(note).toBeHidden();
  const to = await page.getByTestId("move-to").boundingBox();
  await page.getByRole("radio", { name: "No person" }).check();
  await expect(note).toBeVisible();
  expect(await page.getByTestId("move-to").boundingBox()).toEqual(to);
  await expect(page.getByTestId("move-to")).toHaveText("To: no person");
  await page.getByRole("button", { name: "Return 2 faces to unassigned" }).click();
  await expect(page.getByTestId("face-run-headline")).toHaveText("Move completed");
  await expect(page.getByTestId("move-people")).toContainText("to no person");
  await expect(page.getByTestId("move-moved")).toContainText("Returned to unassigned");
  await expect(page.getByTestId("merge-dialog").getByRole("link")).toHaveCount(0);
  await expect(page.getByTestId("move-holding")).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect.poll(async () => (await faceIds(page)).sort()).toEqual(before.slice(2).sort());
  await expect(page.getByTestId("move-banner")).toContainText("to no person");

  await page.getByTestId("move-banner").getByRole("button", { name: "View report" }).click();
  await page.getByTestId("move-undo-open").click();
  await expect(page.getByTestId("move-undo-summary")).toContainText("from no person.");
  await page.getByRole("button", { name: "Undo move" }).click();
  await expect(page.getByTestId("face-run-headline")).toHaveText("Undo completed");
  await expect(page.getByTestId("merge-dialog")).toContainText("from no person");
  await page.keyboard.press("Escape");
  await expect(page.getByTestId("move-undone")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect.poll(async () => (await faceIds(page)).sort()).toEqual([...before].sort());

  const moves = (await (await fetch(`${MERGE}/api/merges?limit=1&kind=face_move`)).json()) as { target_id: string; unassign: boolean }[];
  expect(moves[0].unassign).toBe(true);
  expect(requested.filter((url) => url.includes(moves[0].target_id))).toEqual([]);
  await page.goto(`${MERGE}/#/status`);
  await expect(page.getByTestId("recent-merges").locator('[data-kind="face_move"]').first()).toContainText("to no person");
});

test("keeps Cancel in place when a late status answer makes the move a simulation", async ({ page }) => {
  const answer = await holdRoute(page, "**/api/status", async (route) => {
    const response = await route.fetch();
    const status = await response.json();
    await route.fulfill({ response, json: { ...status, settings: { ...status.settings, dry_run: true } } });
  });
  await openFaces(page, (await named(1)).id);
  await selectFirstAndOpenMove(page);
  await page.getByTestId("move-suggested").getByRole("radio").first().check();
  await expect(page.getByRole("button", { name: /^Move 1 face to / })).toBeDisabled();
  const cancel = page.getByTestId("merge-dialog").getByRole("button", { name: "Cancel" });
  const before = await cancel.boundingBox();
  answer();
  await expect(page.getByRole("button", { name: "Simulate move" })).toBeEnabled();
  await expect(page.getByTestId("move-mode")).toContainText("Simulation only.");
  expect(await cancel.boundingBox()).toEqual(before);
  await cancel.click();
  await expect(page.getByTestId("merge-dialog")).toHaveCount(0);
});

test("centers the move dialog again when a resize gives its faces another row", async ({ page }) => {
  await openFaces(page, (await named(1)).id);
  await page.keyboard.press("ArrowRight");
  for (let press = 0; press < 4; press += 1) await page.keyboard.press("Shift+ArrowRight");
  await expect(chosen(page)).toHaveText("5 selected");
  await page.keyboard.press("m");
  const dialog = page.getByTestId("merge-dialog");
  const sheet = dialog.getByTestId("contact-sheet");
  await expect(sheet).toBeVisible();
  const oneRow = (await sheet.boundingBox())!.height;
  await page.setViewportSize({ width: 390, height: 1000 });
  await expect.poll(async () => (await sheet.boundingBox())!.height).toBeGreaterThan(oneRow);
  await expect.poll(async () => {
    const box = (await dialog.boundingBox())!;
    return Math.abs(box.y - (1000 - box.y - box.height));
  }).toBeLessThan(1);
  await page.keyboard.press("Escape");
});
