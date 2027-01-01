import { expect, test, type Page } from "@playwright/test";
import { MERGE, MERGE_FAIL, OUT, SMALL } from "./env";
import {
  APP,
  candidatesOf,
  cards,
  countMergePosts,
  firstPersonId,
  holdRoute,
  interceptionReady,
  openWorkbench,
  people,
  putSetting,
  revealAndSelect,
  selectCards,
  setSlider,
  useTheme as routeTheme,
  type CandidateSummary,
} from "./helpers";

const dialog = (page: Page) => page.getByTestId("merge-dialog");
const mergeButton = (page: Page) => page.getByRole("button", { name: /^Merge( |$)/ });

// The first candidates of an anchor in the engine's order, as many people as asked and as many loose faces.
async function choose(base: string, anchor: string, peopleCount: number, faceCount: number) {
  const all = await candidatesOf(base, anchor);
  return {
    people: all.filter((candidate) => candidate.kind === "person").slice(0, peopleCount),
    faces: all.filter((candidate) => candidate.kind === "face").slice(0, faceCount),
  };
}

async function openAll(page: Page, base: string, anchor: string): Promise<void> {
  await openWorkbench(page, base, anchor);
  await setSlider(page, 1);
}

async function laterPeople(base: string) {
  return (await people(base, 50)).slice(3);
}

async function faceLabels(page: Page): Promise<string[]> {
  const drawn = await page.getByTestId("face-label").allTextContents();
  const tucked = await page.locator('[data-testid="face-box"][data-label-hidden="true"]').evaluateAll((nodes) => nodes.map((node) => node.getAttribute("aria-label") ?? ""));
  return [...drawn, ...tucked];
}

const LOADING_STORE = { state: "loading", error: null, faces: 0, people: 0, named_people: 0, loose_faces: 0, dimension: 0, assignment_generation: 0, expected_faces: null };

async function stoppedRun(page: Page, reload: boolean): Promise<void> {
  await putSetting(MERGE, "merge_chunk_size", 1);
  let anchor = "";
  let far: CandidateSummary[] = [];
  let named: CandidateSummary | null = null;
  for (const person of await laterPeople(MERGE)) {
    const found = (await candidatesOf(MERGE, person.id)).filter((candidate) => candidate.kind === "person" && !candidate.is_hidden);
    if (reload) {
      named = found.find((candidate) => candidate.name && candidate.best_distance > 0.4) ?? null;
      const before = named === null ? [] : found.filter((candidate) => !candidate.name && candidate.best_distance < (named?.best_distance ?? 0));
      if (named !== null && before.length >= 2) {
        anchor = person.id;
        far = [...before.slice(-3), named];
        break;
      }
    } else {
      const unnamed = found.filter((candidate) => !candidate.name && candidate.best_distance > 0.4);
      if (unnamed.length >= 3) {
        anchor = person.id;
        far = unnamed.slice(0, 4);
        break;
      }
    }
  }
  expect(anchor).not.toBe("");
  await openAll(page, MERGE, anchor);
  const unnamedOnly = page.getByRole("button", { name: "Unnamed only" });
  const hidden = page.getByRole("button", { name: "Hidden", exact: true });
  await expect(unnamedOnly).toHaveAttribute("aria-pressed", "true");
  if (named !== null) {
    await unnamedOnly.click();
    await expect(unnamedOnly).toHaveAttribute("aria-pressed", "false");
    await hidden.click();
    await expect(hidden).toHaveAttribute("aria-pressed", "false");
  }
  const slider = await page.getByTestId("slider-value").textContent();
  for (const candidate of far) await revealAndSelect(page, candidate.id);
  await page.keyboard.press("m");
  await dialog(page).getByRole("button", { name: new RegExp(`^Merge ${far.length} people`) }).click();
  await expect(page.getByTestId("merge-progress-text")).toContainText(/chunk 1 of \d+/);
  await page.getByRole("button", { name: "Stop after this chunk" }).click();
  await expect(page.getByTestId("merge-headline")).toHaveText("Merge was stopped before it finished", { timeout: 30_000 });
  const ids = (section: string) => page.getByTestId(section).locator("[data-item-id]").evaluateAll((nodes) => nodes.map((node) => node.getAttribute("data-item-id") ?? ""));
  const merged = await ids("report-merged");
  const left = await ids("report-not-attempted");
  expect(merged.length).toBeGreaterThanOrEqual(1);
  expect(left.length).toBeGreaterThanOrEqual(1);
  if (named !== null) expect(left).toContain(named.id);

  let reloading = reload;
  let release = () => {};
  if (reload) {
    await page.route("**/api/refresh", (route) => route.fulfill({ headers: APP, status: 503, json: { detail: { state: "loading", error: null } } }));
    await page.route("**/api/store", (route) => (reloading ? route.fulfill({ headers: APP, json: LOADING_STORE }) : route.continue()));
    await interceptionReady(page);
  } else {
    release = await holdRoute(page, "**/api/candidates*");
  }
  await page.getByRole("button", { name: "Close" }).click();
  if (!reload) {
    await unnamedOnly.click();
    await expect(unnamedOnly).toHaveAttribute("aria-pressed", "false");
    release();
  }
  if (reload) {
    await expect(page.getByTestId("store-panel")).toBeVisible();
    reloading = false;
    await expect(page.getByTestId("store-panel")).toBeHidden({ timeout: 10_000 });
  }
  await expect(page.getByTestId("merge-banner")).toContainText("Merge stopped:");
  for (const id of merged) await expect(page.locator(`[data-candidate-id="${id}"]`)).toHaveCount(0);

  await expect(page.getByTestId("selected-count")).toHaveText(`${left.length} selected`);
  await expect(page.getByTestId("slider-value")).toHaveText(slider ?? "");
  await expect(unnamedOnly).toHaveAttribute("aria-pressed", "false");
  if (named !== null) {
    await expect(hidden).toHaveAttribute("aria-pressed", "false");
    await expect(page.locator(`[data-candidate-id="${named.id}"]`)).toHaveAttribute("aria-selected", "true");
  }
  await page.keyboard.press("m");
  await expect(dialog(page).getByTestId("contact-sheet")).toHaveAttribute("data-count", String(left.length));
  await expect(dialog(page).getByTestId("merge-summary")).toContainText(`${left.length} ${left.length === 1 ? "person" : "people"}`);
  await page.keyboard.press("Escape");
  await expect(dialog(page)).toBeHidden();
}

async function inspect(page: Page, id: string): Promise<void> {
  await page.mouse.move(0, 0);
  await page.locator(`[data-candidate-id="${id}"]`).hover();
  await expect(page.getByTestId("inspector")).toHaveAttribute("data-candidate", id);
  await expect(page.getByTestId("face-box").first()).toBeVisible();
}

test.describe("merge flow on the dry-run stub", () => {
  test("M with a selection opens the confirmation, and Cancel and Esc close it without a request", async ({ page }) => {
    const anchor = await firstPersonId(SMALL);
    const posts = countMergePosts(page);
    await openAll(page, SMALL, anchor);
    await expect(mergeButton(page)).toBeDisabled();
    await page.keyboard.press("m");
    await expect(dialog(page)).toBeHidden();

    const { people: chosen } = await choose(SMALL, anchor, 2, 0);
    await selectCards(page, chosen.map((candidate) => candidate.id));
    await expect(mergeButton(page)).toBeEnabled();
    await page.keyboard.press("m");
    await expect(dialog(page)).toBeVisible();
    await expect(dialog(page).getByTestId("merge-mode")).toContainText("Dry run is on in Settings, This tool");
    await expect(dialog(page).getByRole("button", { name: "Simulate merge" })).toBeVisible();
    await expect(dialog(page).getByTestId("contact-sheet")).toHaveAttribute("data-count", "2");

    await dialog(page).getByRole("button", { name: "Cancel" }).click();
    await expect(dialog(page)).toBeHidden();
    await mergeButton(page).click();
    await expect(dialog(page)).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(dialog(page)).toBeHidden();
    await expect(page.getByTestId("selected-count")).toHaveText("2 selected");
    expect(posts.count()).toBe(0);
  });

  test("a dry run says Simulate merge, reports a simulated merge, and leaves the cards in place", async ({ page }) => {
    const anchor = await firstPersonId(SMALL);
    await openAll(page, SMALL, anchor);
    const { people: chosen } = await choose(SMALL, anchor, 2, 0);
    const ids = chosen.map((candidate) => candidate.id);
    await selectCards(page, ids);
    await page.keyboard.press("m");
    await dialog(page).getByRole("button", { name: "Simulate merge" }).click();
    await expect(page.getByTestId("merge-headline")).toHaveText("Simulated merge completed");
    await expect(page.getByTestId("report-merged")).toHaveAttribute("data-count", "2");
    await expect(page.getByTestId("report-journal")).toContainText("Journal entry");
    const refreshed = page.waitForResponse((response) => response.url().includes("/api/refresh"));
    await page.getByRole("button", { name: "Close" }).click();
    const refreshResponse = await refreshed;
    expect(refreshResponse.request().postData()).toBe("{}");
    expect(refreshResponse.request().headers()["content-type"]).toContain("application/json");
    expect(refreshResponse.status()).toBe(200);
    await expect(dialog(page)).toBeHidden();
    await expect(page.getByTestId("merge-banner")).toContainText("Simulated: 2 people would be merged into");
    await page.waitForLoadState("networkidle");
    for (const id of ids) await expect(page.locator(`[data-candidate-id="${id}"]`)).toHaveAttribute("aria-selected", "true");
  });

  test("a refresh that reloads the store shows the store panel, and the search runs again once the store is ready", async ({ page }) => {
    const anchor = await firstPersonId(SMALL);
    await openAll(page, SMALL, anchor);
    const { people: chosen } = await choose(SMALL, anchor, 1, 0);
    await selectCards(page, chosen.map((candidate) => candidate.id));
    await page.keyboard.press("m");
    await dialog(page).getByRole("button", { name: "Simulate merge" }).click();
    await expect(page.getByTestId("merge-headline")).toHaveText("Simulated merge completed");

    let reloading = true;
    await page.route("**/api/refresh", (route) => route.fulfill({ headers: APP, json: LOADING_STORE }));
    await page.route("**/api/store", (route) => (reloading ? route.fulfill({ headers: APP, json: LOADING_STORE }) : route.continue()));
    await interceptionReady(page);
    let searches = 0;
    page.on("request", (request) => {
      if (request.url().includes("/api/candidates")) searches += 1;
    });

    await page.getByRole("button", { name: "Close" }).click();
    await expect(page.getByTestId("store-panel")).toBeVisible();
    reloading = false;
    await expect(page.getByTestId("store-panel")).toBeHidden({ timeout: 10_000 });
    await expect(cards(page).first()).toBeVisible();
    await expect(page.getByTestId("candidates-error")).toHaveCount(0);
    expect(searches).toBeGreaterThan(0);
  });

  test("a merge refused with 503 while a re-read reloads the store shows the store panel, and keeps the selection and the view once the store is ready", async ({ page }) => {
    const anchor = await firstPersonId(SMALL);
    const chosen = (await candidatesOf(SMALL, anchor)).filter((candidate) => candidate.kind === "person" && !candidate.name && !candidate.is_hidden && candidate.face_count >= 2).slice(0, 2);
    expect(chosen.length).toBe(2);
    await openAll(page, SMALL, anchor);
    const slider = await page.getByTestId("slider-value").textContent();
    const unnamedOnly = page.getByRole("button", { name: "Unnamed only" });
    const hidden = page.getByRole("button", { name: "Hidden", exact: true });
    const minFaces = page.getByRole("spinbutton", { name: "Min faces" });
    const sort = page.getByRole("combobox", { name: "Sort" });
    await unnamedOnly.click();
    await hidden.click();
    await minFaces.fill("2");
    await sort.selectOption("faces");
    for (const candidate of chosen) await revealAndSelect(page, candidate.id);
    await expect(page.getByTestId("selected-count")).toHaveText("2 selected");
    await page.keyboard.press("m");

    let reloading = true;
    await page.route("**/api/merge", (route) =>
      route.request().method() === "POST" ? route.fulfill({ headers: APP, status: 503, json: { detail: { state: "loading", error: null } } }) : route.continue(),
    );
    await page.route("**/api/store", (route) => (reloading ? route.fulfill({ headers: APP, json: LOADING_STORE }) : route.continue()));
    await interceptionReady(page);
    await dialog(page).getByRole("button", { name: "Simulate merge" }).click();
    await expect(page.getByTestId("store-panel")).toBeVisible();
    reloading = false;
    await expect(page.getByTestId("store-panel")).toBeHidden({ timeout: 10_000 });
    await expect(cards(page).first()).toBeVisible();
    await expect(page.getByTestId("candidates-error")).toHaveCount(0);

    await expect(page.getByTestId("merge-note")).toContainText("nothing was merged");
    await expect(page.getByTestId("selected-count")).toHaveText("2 selected");
    for (const candidate of chosen) await expect(page.locator(`[data-candidate-id="${candidate.id}"]`)).toHaveAttribute("aria-selected", "true");
    await expect(page.getByTestId("slider-value")).toHaveText(slider ?? "");
    await expect(unnamedOnly).toHaveAttribute("aria-pressed", "false");
    await expect(hidden).toHaveAttribute("aria-pressed", "false");
    await expect(minFaces).toHaveValue("2");
    await expect(sort).toHaveValue("faces");
    await page.getByTestId("merge-note").getByRole("button", { name: "Dismiss" }).click();
    await expect(page.getByTestId("merge-note")).toHaveCount(0);
  });

  test("a merge start answered without the app's header is not taken as answered", async ({ page }) => {
    const anchor = await firstPersonId(SMALL);
    await openAll(page, SMALL, anchor);
    await page.locator('[data-index="0"]').click();
    await page.keyboard.press("m");
    await page.route("**/api/merge", (route) => (route.request().method() === "POST" ? route.fulfill({ status: 202, json: { run_id: "1" } }) : route.continue()));
    await interceptionReady(page);
    await dialog(page).getByRole("button", { name: "Simulate merge" }).click();
    await expect(page.getByTestId("merge-refusal")).toHaveText(
      "Not known whether the merge started: something between this page and the tool answered HTTP 202. Check the recent runs before you try again.",
    );
  });

  test("Esc clears the selection first, and with nothing selected returns to the people browser", async ({ page }) => {
    const anchor = await firstPersonId(SMALL);
    await openWorkbench(page, SMALL, anchor);
    await page.locator('[data-index="0"]').click();
    await expect(page.getByTestId("selected-count")).toHaveText("1 selected");
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("selected-count")).toHaveText("0 selected");
    await expect(page.getByTestId("people-browser")).toBeHidden();
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("people-browser")).toBeVisible();
    await expect(page).toHaveURL(/#\/workbench$/);
  });
});

test.describe("merge flow on the live stub", () => {
  test.beforeEach(() => {
    test.skip(MERGE === "" || MERGE_FAIL === "", "the live merge stubs run only under run.sh");
  });

  test("a live merge of people and a loose face completes, and those cards leave the grid", async ({ page }) => {
    const anchor = await firstPersonId(MERGE);
    await openAll(page, MERGE, anchor);
    const { people: chosen, faces } = await choose(MERGE, anchor, 3, 1);
    const ids = [...chosen, ...faces].map((candidate) => candidate.id);
    await selectCards(page, ids);
    await page.keyboard.press("m");
    await expect(dialog(page).getByTestId("merge-summary")).toContainText("3 people");
    await expect(dialog(page).getByTestId("merge-summary")).toContainText("1 loose face");
    await expect(dialog(page).getByTestId("merge-mode")).toContainText("sent to Immich");
    await dialog(page).getByRole("button", { name: "Merge 3 people and 1 face" }).click();
    await expect(page.getByTestId("merge-progress-text")).toContainText("Merging");
    await expect(page.getByTestId("merge-progress-bar")).toBeVisible();
    await expect(page.getByTestId("merge-headline")).toHaveText("Merge completed", { timeout: 30_000 });
    await expect(page.getByTestId("report-merged")).toHaveAttribute("data-count", "4");
    await expect(page.getByTestId("report-failed")).toHaveAttribute("data-count", "0");
    await expect(page.getByTestId("report-not-attempted")).toHaveAttribute("data-count", "0");
    await page.getByRole("button", { name: "Close" }).click();
    await expect(page.getByTestId("merge-banner")).toContainText("Merged 3 people and 1 face into");
    await expect(page.getByTestId("selected-count")).toHaveText("0 selected");
    for (const id of ids) await expect(page.locator(`[data-candidate-id="${id}"]`)).toHaveCount(0);
  });

  test("an undo that was stopped is resumed from the merge's report, and creates nobody twice", async ({ page }) => {
    type Run = { state: string; undo_run_id: number | null; unfinished_undo_id: number | null };
    type Undo = { outcome: string; restored: { old_id: string; new_id: string }[] };
    const read = async <T,>(id: string | number): Promise<T> => (await (await fetch(`${MERGE}/api/merge/${id}`)).json()) as T;
    const anchor = (await laterPeople(MERGE))[0].id;
    const { people: chosen } = await choose(MERGE, anchor, 3, 0);
    const started = await fetch(`${MERGE}/api/merge`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ anchor_id: anchor, person_ids: chosen.map((candidate) => candidate.id), face_ids: [] }),
    });
    expect(started.status).toBe(202);
    const { run_id: runId } = (await started.json()) as { run_id: string };
    await expect.poll(async () => (await read<Run>(runId)).state, { timeout: 30_000 }).toBe("done");

    await page.goto(`${MERGE}/#/status`);
    await page.getByTestId("recent-merges").getByRole("button").first().click();
    await expect(page.getByTestId("undo-open")).toHaveText("Undo this merge");
    await page.getByTestId("undo-open").click();
    await page.getByRole("button", { name: "Undo merge" }).click();
    await page.getByRole("button", { name: "Stop after this step" }).click();
    await expect(page.getByTestId("undo-headline")).toHaveText("Undo was stopped before it finished", { timeout: 30_000 });
    await expect(page.getByTestId("undo-left")).toBeVisible();
    await page.getByRole("button", { name: "Close" }).click();

    await expect(page.getByTestId("report-unfinished-undo")).toBeVisible();
    const unfinished = (await read<Run>(runId)).unfinished_undo_id ?? 0;
    const first = await read<Undo>(unfinished);
    expect(first.restored.length).toBeLessThan(chosen.length);
    await expect(page.getByTestId("undo-open")).toHaveText("Resume undo");
    await page.getByTestId("undo-open").click();
    await page.getByRole("button", { name: "Resume undo" }).click();
    await expect(page.getByTestId("undo-headline")).toHaveText("Undo completed", { timeout: 30_000 });
    await page.getByRole("button", { name: "Close" }).click();
    await expect(page.getByTestId("report-undone")).toBeVisible();
    await expect(page.getByTestId("undo-open")).toHaveCount(0);

    const merge = await read<Run>(runId);
    expect(merge.unfinished_undo_id).toBeNull();
    const second = await read<Undo>(merge.undo_run_id ?? 0);
    const restored = [...first.restored, ...second.restored].map((item) => item.old_id);
    expect(restored.sort()).toEqual(chosen.map((candidate) => candidate.id).sort());
  });

  test("a finished run opened from history shows each merged person's name and thumbnail", async ({ page }) => {
    // An unnamed person's candidates include its named identity, so the first unnamed anchor with a named candidate serves.
    let anchor = "";
    let chosen: CandidateSummary[] = [];
    for (const person of (await people(MERGE, 50)).filter((item) => !item.name).slice(0, 15)) {
      const found = (await candidatesOf(MERGE, person.id)).filter((candidate) => candidate.kind === "person");
      const named = found.filter((candidate) => candidate.name).slice(0, 2);
      const unnamed = found.filter((candidate) => !candidate.name).slice(0, 1);
      if (named.length > 0 && unnamed.length > 0) {
        anchor = person.id;
        chosen = [...named, ...unnamed];
        break;
      }
    }
    expect(anchor).not.toBe("");
    // The run starts through the API, which is what the dialog sends, so the grid's filters cannot hide a chosen card.
    const started = await fetch(`${MERGE}/api/merge`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ anchor_id: anchor, person_ids: chosen.map((candidate) => candidate.id), face_ids: [] }),
    });
    expect(started.status).toBe(202);
    const { run_id: runId } = (await started.json()) as { run_id: string };
    await expect
      .poll(async () => ((await (await fetch(`${MERGE}/api/merge/${runId}`)).json()) as { state: string }).state, { timeout: 30_000 })
      .toBe("done");

    for (const theme of ["dark", "light"] as const) {
      const history = await page.context().newPage();
      await routeTheme(history, theme, { live: true });
      await history.goto(`${MERGE}/#/status`);
      await history.getByTestId("recent-merges").getByRole("button").first().click();
      const report = history.getByTestId("report-merged");
      await expect(report).toHaveAttribute("data-count", String(chosen.length));
      for (const candidate of chosen) {
        const row = report.locator(`[data-item-id="${candidate.id}"]`);
        await expect(row).toContainText(candidate.name ? candidate.name : "Unnamed person");
        await expect(row.locator("img")).toHaveAttribute("src", /^\/img\/face\//);
        await expect.poll(() => row.locator("img").evaluate((image: HTMLImageElement) => image.complete && image.naturalWidth > 0)).toBe(true);
      }
      await history.screenshot({ path: `${OUT}/history-report/${theme}.png` });
      await history.close();
    }
  });

  test("Stop during a slowed run ends it stopped, with the rest not attempted", async ({ page }) => {
    await putSetting(MERGE, "merge_chunk_size", 2);
    const anchor = await firstPersonId(MERGE);
    await openAll(page, MERGE, anchor);
    const { people: chosen } = await choose(MERGE, anchor, 6, 0);
    expect(chosen.length).toBeGreaterThanOrEqual(5);
    await selectCards(page, chosen.map((candidate) => candidate.id));
    await page.keyboard.press("m");
    await dialog(page).getByRole("button", { name: /^Merge \d+ people$/ }).click();
    await expect(page.getByTestId("merge-progress-text")).toContainText(/chunk 1 of \d+/);
    await page.keyboard.press("Escape");
    await expect(dialog(page)).toBeVisible();
    await page.getByRole("button", { name: "Stop after this chunk" }).click();
    await expect(page.getByRole("button", { name: "Stopping..." })).toBeDisabled();
    await expect(page.getByTestId("merge-headline")).toHaveText("Merge was stopped before it finished", { timeout: 30_000 });
    await expect(page.getByTestId("report-not-attempted")).toContainText("Not reached, the run was stopped");
    const merged = Number(await page.getByTestId("report-merged").getAttribute("data-count"));
    const left = Number(await page.getByTestId("report-not-attempted").getAttribute("data-count"));
    expect(merged).toBeGreaterThanOrEqual(2);
    expect(left).toBeGreaterThanOrEqual(1);
    expect(merged + left).toBe(chosen.length);
    await page.getByRole("button", { name: "Close" }).click();
    await expect(page.getByTestId("merge-banner")).toContainText("Merge stopped:");
  });

  test("a live merge shows the anchor's new face count and the moved face's label without a reload", async ({ page }) => {
    type Found = CandidateSummary & { person_id: string | null; best_face: { asset_id: string } };
    let anchor = "";
    let shown: Found | null = null;
    let moved: Found | null = null;
    search: for (const person of await laterPeople(MERGE)) {
      const found = ((await candidatesOf(MERGE, person.id)) as Found[]).filter((candidate) => !candidate.name);
      for (const candidate of found) {
        const photo = (await (await fetch(`${MERGE}/api/assets/${candidate.best_face.asset_id}/faces`)).json()) as { faces: { person_id: string | null }[] };
        const other = found.find(
          (item) => item.kind === "person" && item.id !== candidate.id && item.id !== candidate.person_id && photo.faces.some((face) => face.person_id === item.id),
        );
        if (other !== undefined) {
          anchor = person.id;
          shown = candidate;
          moved = other;
          break search;
        }
      }
    }
    if (shown === null || moved === null) throw new Error("no anchor has a candidate photo holding another candidate person's face");
    const before = ((await (await fetch(`${MERGE}/api/people/${anchor}`)).json()) as { face_count: number }).face_count;

    await openAll(page, MERGE, anchor);
    await expect(page.getByTestId("anchor-identity")).toContainText(`${before} faces`);
    await inspect(page, shown.id);
    const anchoredBefore = (await faceLabels(page)).filter((label) => label.startsWith("Anchor")).length;

    await selectCards(page, [moved.id]);
    await page.keyboard.press("m");
    await dialog(page).getByRole("button", { name: "Merge 1 person" }).click();
    await expect(page.getByTestId("merge-headline")).toHaveText("Merge completed", { timeout: 30_000 });
    await page.getByRole("button", { name: "Close" }).click();
    await expect(page.locator(`[data-candidate-id="${moved.id}"]`)).toHaveCount(0);

    await expect(page.getByTestId("anchor-identity")).toContainText(`${before + moved.face_count} faces`);
    await inspect(page, shown.id);
    await expect.poll(async () => (await faceLabels(page)).filter((label) => label.startsWith("Anchor")).length).toBeGreaterThan(anchoredBefore);
  });

  test("a stopped run keeps the slider, so the people it did not reach stay in view and in the next merge", async ({ page }) => {
    await stoppedRun(page, false);
  });

  test("a stopped run whose refresh meets a reloading store keeps its report, selection, and slider once the store is ready", async ({ page }) => {
    await stoppedRun(page, true);
  });

  test("a reload during a slowed run reattaches to its progress view, whatever anchor is open, and the banner names the run's anchor", async ({ page }) => {
    await putSetting(MERGE, "merge_chunk_size", 1);
    const [firstPerson, secondPerson] = await people(MERGE, 3);
    const [first, second] = [firstPerson.id, secondPerson.id];
    await openAll(page, MERGE, first);
    const { people: chosen } = await choose(MERGE, first, 3, 0);
    await selectCards(page, chosen.map((candidate) => candidate.id));
    await page.keyboard.press("m");
    await dialog(page).getByRole("button", { name: /^Merge \d+ people$/ }).click();
    await expect(page.getByTestId("merge-progress-text")).toContainText("Merging");

    let posts = 0;
    await page.route("**/api/merge", async (route) => {
      if (route.request().method() === "POST") posts += 1;
      await route.continue();
    });
    await page.goto(`${MERGE}/#/workbench?anchor=${second}`);
    await page.reload();
    await expect(page.getByTestId("merge-progress-text")).toContainText("Merging");
    await expect(page.getByTestId("merge-progress-bar")).toBeVisible();
    await expect(page.getByTestId("merge-headline")).toHaveText("Merge completed", { timeout: 30_000 });
    expect(posts).toBe(0);
    await page.getByRole("button", { name: "Close" }).click();
    await expect(dialog(page)).toBeHidden();
    await expect(page.getByTestId("merge-banner")).toHaveAttribute("data-run-anchor", first);
    await expect(page.getByTestId("merge-banner")).toContainText(`into ${firstPerson.name || "Unnamed"}`);
  });

  test("a partial failure lists the failed person and keeps it, and the ids not attempted, selected", async ({ page }) => {
    await putSetting(MERGE_FAIL, "merge_chunk_size", 2);
    const anchor = await firstPersonId(MERGE_FAIL);
    const all = await candidatesOf(MERGE_FAIL, anchor);
    const everyone = all.filter((candidate) => candidate.kind === "person");
    // The stub fails the second and fourth people of this list, and the run stops after the chunk that holds the second.
    const failedId = everyone[1].id;
    await openAll(page, MERGE_FAIL, anchor);
    const { people: chosen, faces } = await choose(MERGE_FAIL, anchor, 5, 1);
    const ids = [...chosen, ...faces].map((candidate) => candidate.id);
    await selectCards(page, ids);
    await page.keyboard.press("m");
    await dialog(page).getByRole("button", { name: /^Merge 5 people and 1 face$/ }).click();
    await expect(page.getByTestId("merge-headline")).toHaveText("Merge finished, some people or faces were left out", { timeout: 30_000 });
    await expect(page.getByTestId("merge-headline")).toHaveAttribute("data-tone", "attention");
    await expect(page.getByTestId("report-failed")).toHaveAttribute("data-count", "1");
    await expect(page.getByTestId("report-failed").locator(`[data-item-id="${failedId}"]`)).toBeVisible();
    await expect(page.getByTestId("report-not-attempted")).toContainText("Not reached, an earlier merge failed");
    const mergedIds = await page.getByTestId("report-merged").locator("[data-item-id]").evaluateAll((nodes) => nodes.map((node) => node.getAttribute("data-item-id")));
    expect(mergedIds).toContain(chosen[0].id);
    await page.getByRole("button", { name: "Close" }).click();
    await expect(page.getByTestId("merge-banner")).toHaveAttribute("data-tone", "attention");
    await expect(cards(page).first()).toBeVisible();
    for (const id of ids) {
      const card = page.locator(`[data-candidate-id="${id}"]`);
      if (mergedIds.includes(id)) await expect(card).toHaveCount(0);
      else await expect(card).toHaveAttribute("aria-selected", "true");
    }
    await expect(page.getByTestId("selected-count")).toHaveText(`${ids.length - mergedIds.length} selected`);
  });
});
