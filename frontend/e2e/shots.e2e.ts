import { expect, test, type Page } from "@playwright/test";
import { BASE, LARGE, OUT, SMALL } from "./env";
import {
  acceptTurn,
  candidatesOf,
  cards,
  clearDismissals,
  APP,
  openBrowser,
  chooseLayout,
  openOrientation,
  orientationAsset,
  orientationFilter,
  orientationRun,
  people,
  personCards,
  pickAnchor,
  revealAndSelect,
  setSlider,
  suspectCard,
  suspectCards,
  singlePhoto,
  useTheme,
} from "./helpers";

const sizes = [
  { name: "1280x720", width: 1280, height: 720 },
  { name: "1920x1080", width: 1920, height: 1080 },
  { name: "2560x1440", width: 2560, height: 1440 },
];
const themes = ["dark", "light"] as const;

const storeBody = (state: string, error: string | null) => ({
  state,
  error,
  faces: 0,
  people: 0,
  named_people: 0,
  loose_faces: 0,
  dimension: 0,
  assignment_generation: 0,
  expected_faces: null,
});

async function settle(page: Page, problems: string[]): Promise<void> {
  await page.waitForLoadState("networkidle");
  await page
    .waitForFunction(() => [...document.images].every((image) => image.complete), undefined, { timeout: 20_000 })
    .catch(() => {
      problems.push(`images still loading after 20 s at ${page.url()}`);
    });
  await page.waitForTimeout(250);
}

const shot = async (page: Page, size: string, theme: string, state: string) =>
  page.screenshot({ path: `${OUT}/${size}/${theme}/${state}.png`, fullPage: false });

// An apply run's state document, for the screenshots that serve one rather than start a run.
function applyDocument(state: "running" | "done", items: { n: number; turn: number; outcome: string | null; detail?: string }[]) {
  const settled = items.filter((item) => item.outcome !== null);
  return {
    run_id: "41",
    journal_id: 41,
    kind: "apply",
    state,
    mode: "live",
    outcome: state === "running" ? null : "partial",
    totals: { assets: items.length },
    done: settled.length,
    items: items.map((item, index) => ({
      asset_id: orientationAsset(item.n),
      turn: item.turn,
      edits_fingerprint: "synthetic",
      outcome: item.outcome,
      detail: item.detail ?? null,
      change_id: item.outcome === null ? null : 100 + index,
    })),
    dry_run_reason: null,
    error: null,
    started_at: "2026-01-01T00:00:00+00:00",
    finished_at: state === "running" ? null : "2026-01-01T00:00:09+00:00",
  };
}

// Watches the images a page loads, and records each that fails.
function watchImages(page: Page): string[] {
  const problems: string[] = [];
  page.on("response", (response) => {
    if (response.status() >= 400 && (response.url().includes("/img/") || response.request().resourceType() === "image")) {
      problems.push(`${response.status()} ${response.url()}`);
    }
  });
  page.on("requestfailed", (request) => {
    const reason = request.failure()?.errorText ?? "failed";
    if (reason !== "net::ERR_ABORTED" && (request.url().includes("/img/") || request.resourceType() === "image")) {
      problems.push(`${reason} ${request.url()}`);
    }
  });
  return problems;
}

for (const size of sizes) {
  for (const theme of themes) {
    test(`screenshots ${size.name} ${theme}`, async ({ page }) => {
      test.skip(LARGE === "", "the screenshots need the large corpus");
      test.setTimeout(600_000);
      await page.setViewportSize({ width: size.width, height: size.height });
      const appMode = { live: false };
      await useTheme(page, theme, appMode);
      const problems = watchImages(page);
      const take = (state: string) => shot(page, size.name, theme, state);

      // Startup states come from interception, because the stub is ready before a page can load.
      await page.route("**/api/store", (route) => route.fulfill({ headers: APP, json: storeBody("loading", null) }));
      await page.goto(`${SMALL}/#/workbench`);
      await page.getByTestId("store-panel").waitFor();
      await settle(page, problems);
      await take("01-startup-indexing");
      await page.unroute("**/api/store");

      await page.route("**/api/store", (route) => route.fulfill({ headers: APP, json: storeBody("unconfigured", "No face source is wired into this build.") }));
      await page.goto(`${SMALL}/#/workbench`);
      await page.getByText("The face store is not configured").waitFor();
      await settle(page, problems);
      await take("02-unconfigured");
      await page.unroute("**/api/store");

      await page.route("**/api/store", (route) => route.fulfill({ headers: APP, json: storeBody("error", "Could not connect to the database: connection refused") }));
      await page.goto(`${SMALL}/#/workbench`);
      await page.getByText("Loading the face store failed").waitFor();
      await settle(page, problems);
      await take("03-store-error");
      await page.unroute("**/api/store");

      const anchor = await pickAnchor(BASE, 400);
      await openBrowser(page, BASE);
      for (const [label, name] of [
        ["Small cards", "small"],
        ["Medium cards", "medium"],
        ["Large cards", "large"],
      ] as const) {
        await page.getByRole("radio", { name: label }).click();
        await settle(page, problems);
        await take(`04-people-browser-${name}`);
      }
      await page.getByRole("radio", { name: "Medium cards" }).click();
      await personCards(page).nth(1).focus();
      await settle(page, problems);
      await take("04-people-card-actions");

      await page.route("**/api/candidates?anchor=**", async (route) => {
        await new Promise((resolve) => setTimeout(resolve, 2500));
        await route.continue().catch(() => undefined);
      });
      await page.goto(`${BASE}/#/workbench?anchor=${anchor}&mode=add`);
      await page.getByTestId("candidates-busy").waitFor();
      await take("05-busy-search");
      await page.unroute("**/api/candidates?anchor=**");
      await cards(page).first().waitFor();
      await settle(page, problems);

      await take("06-populated-grid");
      await page.getByLabel("Sort").selectOption("matching");
      await settle(page, problems);
      await take("06-sort-matching");
      await page.getByLabel("Sort").selectOption("companions");
      await settle(page, problems);
      await take("06-sort-companions");
      await page.getByLabel("Sort").selectOption("distance");
      await settle(page, problems);
      for (const [index, fraction] of [0.25, 0.5, 1].entries()) {
        await setSlider(page, fraction);
        await take(`07-slider-${index + 1}`);
      }
      await setSlider(page, 0.5);

      await page.locator('[data-index="2"]').click();
      await page.waitForTimeout(600);
      await take("08-inspector-focused");

      await page.keyboard.press("Enter");
      await page.getByTestId("lightbox").waitFor();
      await page.waitForTimeout(900);
      await take("09-lightbox-zoomed");
      await page.keyboard.press("z");
      await page.waitForTimeout(500);
      await take("10-lightbox-whole-photo");
      await page.keyboard.press("Escape");

      await page.locator('[data-index="4"]').click({ modifiers: ["Shift"] });
      await page.keyboard.press("a");
      const dismissed = page.waitForResponse((response) => response.url().endsWith("/api/dismissals") && response.request().method() === "POST");
      try {
        await page.keyboard.press("x");
        await page.getByRole("button", { name: /dismissed$/ }).click();
        await page.waitForTimeout(300);
        await take("11-selection-and-band");
        // The card goes before the dismissal is stored, and one stored after the clearing below would hide it for the rest of the test.
        await dismissed;
      } finally {
        await clearDismissals(page, BASE, anchor);
      }
      await page.reload();
      await cards(page).first().waitFor();

      await page.keyboard.press("?");
      await page.getByRole("dialog", { name: "Keyboard shortcuts" }).waitFor();
      await take("12-shortcut-help");
      await page.keyboard.press("Escape");

      await page.getByRole("button", { name: "Change person" }).click();
      await personCards(page).first().waitFor();
      await settle(page, problems);
      await take("13-change-person-browser");

      await page.route("**/api/candidates?anchor=**", async (route) => {
        const response = await route.fetch();
        const body = (await response.json()) as { candidates: unknown[] };
        body.candidates = [];
        await route.fulfill({ response, json: body });
      });
      await page.goto(`${BASE}/#/workbench?anchor=${anchor}&mode=add`);
      await page.reload();
      await page.getByTestId("empty").waitFor();
      await settle(page, problems);
      await take("14-empty");
      await page.unroute("**/api/candidates?anchor=**");

      await page.route("**/api/candidates?anchor=**", (route) => route.fulfill({ headers: APP, status: 500, body: "boom" }));
      await page.reload();
      await page.getByTestId("candidates-error").waitFor();
      await settle(page, problems);
      await take("15-candidates-error");
      await page.unroute("**/api/candidates?anchor=**");

      // The merge flow.
      // A real dry run gives the simulated report and banner.
      // The live pieces are served from fabricated state documents built from real candidate ids, since a live run would change the shared library.
      await page.goto(`${BASE}/#/workbench?anchor=${anchor}&mode=add`);
      await page.reload();
      await cards(page).first().waitFor();
      await setSlider(page, 1);
      const dialog = page.getByTestId("merge-dialog");
      await page.locator('[data-index="2"]').click();
      await page.keyboard.press("a");
      await page.keyboard.press("m");
      await dialog.waitFor();
      await settle(page, problems);
      await take("19-merge-confirm-dry");
      await dialog.getByRole("button", { name: "Simulate merge" }).click();
      // The run reads every assignment again before each chunk, about 2 s a chunk on the large corpus, and this selection takes several.
      await page.getByTestId("merge-headline").waitFor({ timeout: 90_000 });
      await settle(page, problems);
      await take("20-merge-report-simulated");
      // Closing the report refreshes the store and searches again, and the shots wait for that new result.
      const searched = page.waitForResponse((response) => response.url().includes("/api/candidates"), { timeout: 60_000 });
      await page.getByRole("button", { name: "Close" }).click();
      await page.getByTestId("merge-banner").waitFor();
      await searched;
      await settle(page, problems);
      await take("21-merge-banner-simulated");
      // The new result starts the slider over.
      await setSlider(page, 1);

      // A selection with every warning kind, and a status that reads live so the confirmation is the live one.
      const all = await candidatesOf(BASE, anchor);
      const people = all.filter((candidate) => candidate.kind === "person");
      const pick = [
        ...people.filter((candidate) => candidate.co_occurrence > 0).slice(0, 3),
        ...people.filter((candidate) => candidate.name !== null && candidate.name !== "").slice(0, 3),
        ...people.filter((candidate) => candidate.is_hidden).slice(0, 2),
        ...people.slice(0, 24),
        ...all.filter((candidate) => candidate.kind === "face").slice(0, 3),
      ];
      const chosen = [...new Map(pick.map((candidate) => [candidate.id, candidate])).values()];
      await page.keyboard.press("Escape");
      for (const candidate of chosen) await revealAndSelect(page, candidate.id);
      appMode.live = true;
      await page.waitForResponse((response) => response.url().includes("/api/status"), { timeout: 20_000 });
      await page.keyboard.press("m");
      await dialog.waitFor();
      await settle(page, problems);
      await take("22-merge-confirm-live-warnings");

      const chosenPeople = chosen.filter((candidate) => candidate.kind === "person");
      const chosenFaces = chosen.filter((candidate) => candidate.kind === "face");
      const stamp = new Date().toISOString();
      const run = (extra: Record<string, unknown>) => ({
        run_id: "9001",
        journal_id: 9001,
        kind: "merge",
        state: "running",
        mode: "live",
        outcome: null,
        anchor_id: anchor,
        totals: { people: chosenPeople.length, faces: chosenFaces.length },
        done: { people_merged: 0, faces_assigned: 0 },
        chunk: { index: 1, count: 1 },
        merged: [],
        failed: [],
        not_attempted: [],
        error: null,
        started_at: stamp,
        finished_at: null,
        ...extra,
      });
      const person = (candidate: { id: string }) => ({ id: candidate.id, kind: "person" });
      const merged = chosenPeople.slice(0, 14).map(person);
      const mid = run({ done: { people_merged: merged.length, faces_assigned: 0 }, merged });
      const partial = run({
        state: "done",
        outcome: "partial",
        done: { people_merged: merged.length, faces_assigned: 0 },
        chunk: { index: 1, count: 1 },
        merged,
        failed: [{ ...person(chosenPeople[14]), error: "Immich did not merge this person" }],
        not_attempted: [
          ...chosenPeople.slice(15).map((candidate) => ({ ...person(candidate), reason: "earlier_failure" })),
          ...chosenFaces.map((candidate) => ({ id: candidate.id, kind: "face", reason: "earlier_failure" })),
        ],
        finished_at: stamp,
      });
      let finished = false;
      await page.route("**/api/merge", (route) => (route.request().method() === "POST" ? route.fulfill({ headers: APP, status: 202, json: mid }) : route.continue()));
      await page.route("**/api/merge/9001", (route) => route.fulfill({ headers: APP, json: finished ? partial : mid }));
      await dialog.getByRole("button", { name: /^Merge \d+ people/ }).click();
      await page.getByTestId("merge-progress-bar").waitFor();
      await settle(page, problems);
      await take("23-merge-progress");
      finished = true;
      await page.getByTestId("merge-headline").waitFor();
      await settle(page, problems);
      await take("24-merge-report-partial");
      const searchedAgain = page.waitForResponse((response) => response.url().includes("/api/candidates"), { timeout: 60_000 });
      await page.getByRole("button", { name: "Close" }).click();
      await page.getByTestId("merge-banner").waitFor();
      await searchedAgain;
      await settle(page, problems);
      await take("25-merge-banner-partial");
      await page.unroute("**/api/merge");
      await page.unroute("**/api/merge/9001");
      appMode.live = false;

      await page.goto(`${BASE}/#/status`);
      await page.reload();
      await page.getByTestId("recent-merges").waitFor();
      await settle(page, problems);
      await take("26-status-recent-merges");

      await page.route("**/api/store", (route) => route.fulfill({ headers: APP, json: storeBody("cancelled", null) }));
      await page.goto(`${SMALL}/#/workbench`);
      await page.getByText("Loading was cancelled").waitFor();
      await settle(page, problems);
      await take("18-store-cancelled");
      await page.unroute("**/api/store");

      await page.goto(`${SMALL}/#/status`);
      await page.getByText("Immich", { exact: true }).first().waitFor();
      await settle(page, problems);
      await take("16-status");
      await page.goto(`${SMALL}/#/settings`);
      await page.getByRole("heading", { name: "Queue status" }).waitFor();
      await settle(page, problems);
      await take("17-settings");
      expect(problems, "image problems during the run").toEqual([]);
    });
  }
}

// The Orientation tab's photos live in the small stub, but these shots still skip without the large corpus, as run.sh's --no-large says.
// They run after orientation.e2e.ts, so the grid shows what its source actions queued.
// They take back each turn they accept, so the queue is left as it was.
const removeTurns = (page: Page, ...photos: number[]) => page.request.post(`${SMALL}/api/orientation/turns/remove`, { data: { asset_ids: photos.map(orientationAsset) } });

for (const size of sizes) {
  for (const theme of themes) {
    test(`orientation screenshots ${size.name} ${theme}`, async ({ page }) => {
      test.skip(LARGE === "", "run.sh skips every screenshot without the large corpus");
      test.setTimeout(300_000);
      await page.setViewportSize({ width: size.width, height: size.height });
      await useTheme(page, theme);
      const problems = watchImages(page);
      const take = (state: string) => shot(page, size.name, theme, state);

      await openOrientation(page, SMALL);
      await suspectCard(page, 1).focus();
      await page.keyboard.press("2");
      await page.keyboard.press("Enter");
      await suspectCard(page, 2).focus();
      await page.keyboard.press("3");
      await suspectCard(page, 3).focus();
      await settle(page, problems);
      await take("27-orientation-grid");

      await page.getByRole("button", { name: /^Filters/ }).click();
      await page.getByRole("dialog", { name: "Filters" }).waitFor();
      await take("27b-orientation-filters");
      await page.keyboard.press("Escape");
      await page.getByRole("button", { name: "Find photos" }).click();
      await settle(page, problems);
      await take("27c-orientation-find-photos");
      await page.getByRole("button", { name: "Find photos" }).click();
      await suspectCard(page, 3).focus();
      await page.keyboard.press("Space");
      await settle(page, problems);
      await take("27d-orientation-apply-bar");
      await page.keyboard.press("Escape");

      await chooseLayout(page, "One at a time");
      await singlePhoto(page).waitFor();
      await settle(page, problems);
      await take("40-orientation-one-at-a-time");
      await page.keyboard.press("f");
      await settle(page, problems);
      await take("41-orientation-one-turn");
      await page.keyboard.press("f");
      await chooseLayout(page, "Grid");

      await orientationFilter(page, "Status", /^All/);
      await suspectCard(page, 8).waitFor();
      await settle(page, problems);
      await take("28-orientation-all-statuses");
      await orientationFilter(page, "Status", /^Pending/);

      await page.getByRole("button", { name: "Find photos" }).click();
      await page.getByRole("button", { name: "Smart search" }).click();
      await page.getByRole("dialog", { name: "Smart search" }).waitFor();
      await take("29-orientation-search");
      await page.keyboard.press("Escape");

      await page.getByTestId("schedule-interval").waitFor();
      await take("30-orientation-automatic-scans");
      await page.getByRole("button", { name: "Find photos" }).click();

      await suspectCard(page, 1).focus();
      await page.keyboard.press("?");
      await page.getByRole("dialog", { name: "Keyboard shortcuts" }).waitFor();
      await take("31-orientation-shortcut-help");
      await page.keyboard.press("Escape");

      // The apply and undo shots serve their run documents, so the small stub's queue is left as it was.
      await page.route("**/api/face-settings", (route) =>
        route.fulfill({ headers: APP, json: { settings: [], queues: [{ name: "faceDetection", active: 1, waiting: 12, paused: false, running: true }], recognition_running: true, links: null, errors: [] } }),
      );
      await useTheme(page, theme, { live: true });
      // The reload reads the status again in live mode.
      await removeTurns(page, 1);
      await page.reload();
      await suspectCards(page).first().waitFor();
      await acceptTurn(page, 1, "2");
      await acceptTurn(page, 2, "3");
      await acceptTurn(page, 3, "4");
      await acceptTurn(page, 6, "2");
      await page.getByRole("button", { name: "Apply 4 accepted" }).click();
      await page.getByRole("dialog", { name: "Confirm turns" }).getByTestId("edit-warnings").waitFor();
      await settle(page, problems);
      await take("34-orientation-apply-confirm");

      const planned = [
        { n: 1, turn: 90 },
        { n: 2, turn: 180 },
        { n: 3, turn: 270 },
        { n: 6, turn: 90 },
      ];
      const running = applyDocument("running", planned.map((item, index) => ({ ...item, outcome: index < 2 ? "verified" : null })));
      const ended = applyDocument("done", [
        { ...planned[0], outcome: "verified" },
        { ...planned[1], outcome: "changed", detail: "Its edits are no longer the ones its card showed" },
        { ...planned[2], outcome: "read failed", detail: "Fetching its edited preview: HTTP 404 Not Found" },
        { ...planned[3], outcome: "refused", detail: "Immich answered 400: Editing is not supported for this asset" },
      ]);
      let served: object = running;
      await page.route("**/api/orientation/apply", (route) => route.fulfill({ headers: APP, status: 202, json: running }));
      await page.route("**/api/merge/41", (route) => route.fulfill({ headers: APP, json: served }));
      await page.getByRole("dialog", { name: "Confirm turns" }).getByRole("button", { name: "Apply 4 turns" }).click();
      await orientationRun(page).waitFor();
      await settle(page, problems);
      await take("35-orientation-apply-progress");
      // The run document is made up, so the turns a real run would have spent are taken back here.
      await removeTurns(page, 1, 2);
      served = ended;
      await expect(orientationRun(page)).toHaveAttribute("data-state", "done", { timeout: 10_000 });
      await settle(page, problems);
      await take("36-orientation-apply-results");
      await orientationRun(page).getByRole("button", { name: "Close" }).click();
      await page.unroute("**/api/orientation/apply");
      await page.unroute("**/api/merge/41");

      await orientationFilter(page, "Status", /^Fixed/);
      await suspectCard(page, 8).getByRole("button", { name: "Undo fix" }).click();
      await page.getByRole("dialog", { name: "Confirm undo" }).getByTestId("contact-sheet").waitFor();
      await settle(page, problems);
      await take("37-orientation-undo-confirm");
      await page.keyboard.press("Escape");
      await orientationFilter(page, "Status", /^Pending/);
      await page.unroute("**/api/face-settings");

      // The reload drops the note, and reads the status again in dry-run mode.
      await removeTurns(page, 3, 6);
      await useTheme(page, theme);
      const anchor = (await (await fetch(`${SMALL}/api/people?limit=1`)).json()) as { people: { id: string }[] };
      const found = (await (await fetch(`${SMALL}/api/candidates?anchor=${anchor.people[0].id}`)).json()) as { candidates: { best_face: { id: string } }[] };
      const crops = found.candidates.slice(0, 6).map((candidate) => candidate.best_face.id);
      const face = (index: number, named: boolean, journaled: boolean) => ({ face_id: crops[index], named, journaled });
      const fixed = (n: number, faces: { face_id: string; named: boolean; journaled: boolean }[], patch: object = {}) => ({
        asset_id: orientationAsset(n),
        width: 300,
        height: 400,
        edits_fingerprint: `shot-${n}`,
        edited: true,
        change_id: n,
        current_change_id: n,
        ready_at: "2026-01-01T00:00:00+00:00",
        redraw_expired: false,
        ready: true,
        faces,
        face_count: faces.length,
        named_face_count: faces.filter((item) => item.named).length,
        journaled_face_count: faces.filter((item) => item.journaled).length,
        ...patch,
      });
      const listed = {
        total: 4,
        assets: [
          fixed(8, [face(0, true, true), face(1, false, true), face(2, true, false)]),
          fixed(16, [face(3, false, false)]),
          fixed(3, [face(4, true, true)], { ready: false, ready_at: null }),
          fixed(6, [face(5, false, true)], { ready: false, redraw_expired: true }),
        ],
      };
      await page.route("**/api/orientation/fixed?**", (route) => route.fulfill({ headers: APP, json: listed }));
      await page.reload();
      await page.getByRole("radiogroup", { name: "View" }).getByRole("radio", { name: "Fixed photos" }).click();
      await page.getByTestId("fixed-grid").waitFor();
      await page.getByRole("button", { name: "Select ready" }).click();
      await settle(page, problems);
      await take("39-orientation-fixed-list");
      await page.getByRole("button", { name: "Detect faces again" }).click();
      await page.getByRole("dialog", { name: "Confirm face detection" }).getByTestId("detection-warnings").waitFor();
      await settle(page, problems);
      await take("40-orientation-detection-confirm");
      await page.keyboard.press("Escape");
      await page.unroute("**/api/orientation/fixed?**");

      await page.route("**/api/orientation/suspects?**", (route) =>
        route.fulfill({ headers: APP, json: { total: 0, counts: { source: { duplicates: 0, clip: 0, rotation: 0, import: 0, search: 0, flag: 0 }, status: { pending: 0, dismissed: 0, fixed: 0, "partner fixed": 0 } }, suspects: [] } }),
      );
      await page.reload();
      await page.getByTestId("suspects-empty").waitFor();
      await expect(page.getByTestId("orientation-note")).toHaveCount(0);
      await expect(page.getByTestId("accepted-count")).toHaveText("0 turns accepted");
      await settle(page, problems);
      await take("32-orientation-empty");
      await page.unroute("**/api/orientation/suspects?**");

      await page.route("**/api/orientation/suspects?**", (route) => route.fulfill({ headers: APP, status: 503, json: { detail: "IMMICHMERGE_DATABASE_URL is not set" } }));
      await page.goto(`${SMALL}/#/status`);
      await page.goto(`${SMALL}/#/orientation`);
      await page.reload();
      await page.getByTestId("suspects-error").waitFor();
      await settle(page, problems);
      await take("33-orientation-unconfigured");
      await page.unroute("**/api/orientation/suspects?**");
      expect(problems, "image problems during the run").toEqual([]);
    });
  }
}

for (const size of sizes) {
  for (const theme of themes) {
    test(`duplicates screenshots ${size.name} ${theme}`, async ({ page }) => {
      test.skip(LARGE === "", "run.sh skips every screenshot without the large corpus");
      await page.setViewportSize({ width: size.width, height: size.height });
      await useTheme(page, theme);
      const problems = watchImages(page);
      const take = (state: string) => shot(page, size.name, theme, state);

      const anchor = (await (await fetch(`${SMALL}/api/people?limit=1`)).json()) as { people: { id: string }[] };
      const found = (await (await fetch(`${SMALL}/api/candidates?anchor=${anchor.people[0].id}`)).json()) as { candidates: { best_face: { asset_id: string } }[] };
      const assets = [...new Set(found.candidates.map((candidate) => candidate.best_face.asset_id))];
      const pairs = [0, 2].map((at) => ({ first: assets[at], second: assets[at + 1], first_size: [4000, 3000], second_size: [2000, 1500] }));
      const document = { run: null as string | null, state: "idle", done: 0, total: 0, queued: 0, skipped: {}, error: null, started_at: null, ended_at: null, limit: 300, same: 0, different: 0, skip: 0, revised: 0, exportable: 0, waiting: 0 };
      let held = { ...document };
      let waiting: typeof pairs = [];
      let analysis = { run: null as string | null, state: "idle", done: 0, total: 0, unchanged: null as number | null, skipped: 0, waiting_for: [] as string[], error: null, started_at: null, ended_at: null };
      await page.route("**/api/analysis", (route) => route.fulfill({ headers: APP, json: analysis }));
      await page.route("**/api/duplicates", (route) => route.fulfill({ headers: APP, json: held }));
      await page.route("**/api/duplicates/queue?**", (route) => route.fulfill({ headers: APP, json: { pairs: waiting } }));
      await page.route("**/api/duplicates/answers", (route) =>
        route.fulfill({
          headers: APP,
          json: { first: pairs[0].first, second: pairs[0].second, answer: "same", category: "resized", verdicts: { signature: { outcome: "same", score: 0.99 }, alignment: { outcome: "unsure", score: 0.91 } }, superseded_by: null },
        }),
      );

      await page.goto(`${SMALL}/#/duplicates`);
      await page.getByTestId("duplicates-empty").waitFor();
      await take("41-duplicates-empty");

      held = { ...document, run: "shot", state: "finished", done: 2, total: 2, queued: 2, waiting: 2 };
      waiting = pairs;
      analysis = { ...analysis, run: "shot", state: "running", waiting_for: ["thumbnailGeneration", "smartSearch"] };
      await page.reload();
      await expect(page.getByRole("button", { name: /^Same/ })).toHaveAttribute("aria-disabled", "false");
      await settle(page, problems);
      await take("42-duplicates-pair");
      await page.keyboard.press("ArrowRight");
      await page.keyboard.press("ArrowLeft");
      await expect(page.getByTestId("last-answer")).toHaveText("This pair is not answered yet.");
      await expect(page.getByRole("button", { name: /^Same/ })).toHaveAttribute("aria-disabled", "false");
      await settle(page, problems);
      await take("46-duplicates-reopened-passed");
      waiting = pairs.slice(1);
      held = { ...held, same: 1, exportable: 1, waiting: 1 };
      await page.keyboard.press("s");
      await expect(page.getByTestId("last-answer")).toContainText("Last answer: Same");
      await settle(page, problems);
      await take("43-duplicates-after-answer");
      await page.keyboard.press("b");
      await page.getByTestId("revisit-note").waitFor();
      await settle(page, problems);
      await take("44-duplicates-revisit");
      await page.keyboard.press("?");
      await page.getByRole("dialog", { name: "Keyboard shortcuts" }).waitFor();
      await take("45-duplicates-shortcut-help");
      analysis = { ...analysis, waiting_for: [], done: 1240, total: 9800, unchanged: 31200, skipped: 3 };
      await page.reload();
      await expect(page.getByTestId("analysis-done")).toHaveText("1240 of 9800");
      await expect(page.getByRole("button", { name: /^Same/ })).toHaveAttribute("aria-disabled", "false");
      await settle(page, problems);
      await take("49-duplicates-analysis");
      expect(problems, "image problems during the run").toEqual([]);
    });
  }
}

const gridSizes = [sizes[0], sizes[1], { name: "390x844", width: 390, height: 844 }];

for (const size of gridSizes) {
  for (const theme of themes) {
    test(`duplicates grid screenshots ${size.name} ${theme}`, async ({ page }) => {
      test.skip(LARGE === "", "run.sh skips every screenshot without the large corpus");
      await page.setViewportSize({ width: size.width, height: size.height });
      await useTheme(page, theme);
      const problems = watchImages(page);
      const take = (state: string) => shot(page, size.name, theme, state);

      const anchor = (await (await fetch(`${SMALL}/api/people?limit=1`)).json()) as { people: { id: string }[] };
      const found = (await (await fetch(`${SMALL}/api/candidates?anchor=${anchor.people[0].id}`)).json()) as { candidates: { best_face: { asset_id: string } }[] };
      const assets = [...new Set(found.candidates.map((candidate) => candidate.best_face.asset_id))];
      const pairs = Array.from({ length: Math.floor(assets.length / 2) }, (_, at) => ({ first: assets[2 * at], second: assets[2 * at + 1], first_size: [4000, 3000], second_size: [2000, 1500] })).slice(0, 12);
      const held = { run: "shot", state: "finished", done: pairs.length, total: pairs.length, queued: pairs.length, skipped: {}, error: null, started_at: null, ended_at: null, limit: 300, same: 0, different: 0, skip: 0, revised: 0, exportable: 0, waiting: pairs.length };
      await page.route("**/api/duplicates", (route) => route.fulfill({ headers: APP, json: held }));
      await page.route("**/api/duplicates/queue?**", (route) => route.fulfill({ headers: APP, json: { pairs } }));
      await page.route("**/api/duplicates/answers", (route) => {
        const sent = route.request().postDataJSON() as { first: string; second: string; answer: string };
        if (sent.answer === "different") return route.fulfill({ headers: APP, status: 500, json: { detail: "the disk is full" } });
        const verdicts = { signature: { outcome: "same", score: 0.99 }, alignment: { outcome: "unsure", score: 0.91 } };
        const skipped = sent.answer === "skip";
        return route.fulfill({ headers: APP, json: { ...sent, category: skipped ? null : "resized", verdicts: skipped ? null : verdicts, superseded_by: null } });
      });

      await page.goto(`${SMALL}/#/duplicates`);
      await chooseLayout(page, "Grid");
      const cards = page.locator("[data-card]");
      await expect(cards).toHaveCount(pairs.length);
      await expect(cards.first().getByRole("button", { name: /^Same/ })).toHaveAttribute("aria-disabled", "false");
      await settle(page, problems);
      await take("61-duplicates-grid");
      await expect(cards.first()).toBeFocused();
      await page.keyboard.press("s");
      await expect(cards.nth(1)).toBeFocused();
      await expect(cards.nth(1).getByRole("button", { name: /^Same/ })).toHaveAttribute("aria-disabled", "false");
      await page.keyboard.press("d");
      await expect(page.getByTestId("unsaved")).toBeVisible();
      await expect(cards.first().getByTestId("card-answer")).toBeVisible();
      await settle(page, problems);
      await take("62-duplicates-grid-answered");
      await expect(cards.first()).not.toContainText(/signature|alignment/);
      for (const card of (await cards.all()).slice(1)) await card.getByRole("button", { name: /^Skip/ }).click();
      await expect(cards.first().getByTestId("card-answer")).toContainText("alignment");
      await cards.first().scrollIntoViewIfNeeded();
      await settle(page, problems);
      await take("67-duplicates-grid-shown");
      await page.getByRole("radio", { name: "Small cards" }).click();
      await settle(page, problems);
      await take("63-duplicates-grid-small");
      await page.getByRole("radio", { name: "Large cards" }).click();
      await settle(page, problems);
      await take("64-duplicates-grid-large");
      await page.keyboard.press("?");
      await page.getByRole("dialog", { name: "Keyboard shortcuts" }).waitFor();
      await take("65-duplicates-grid-help");
      await page.keyboard.press("Escape");
      await chooseLayout(page, "One at a time");
      await expect(page.getByTestId("pair")).toBeVisible();
      await settle(page, problems);
      await take("66-duplicates-grid-to-single");
      expect(problems, "image problems during the run").toEqual([]);
    });
  }
}

for (const size of sizes) {
  for (const theme of themes) {
    test(`pipeline screenshots ${size.name} ${theme}`, async ({ page }) => {
      test.skip(LARGE === "", "run.sh skips every screenshot without the large corpus");
      await page.setViewportSize({ width: size.width, height: size.height });
      await useTheme(page, theme);
      const problems = watchImages(page);
      const take = (state: string) => shot(page, size.name, theme, state);

      await page.goto(`${SMALL}/#/`);
      await page.getByTestId("step-work").first().waitFor();
      await settle(page, problems);
      await take("46-pipeline");

      await page.route("**/api/pipeline*", async (route) => {
        const response = await route.fetch();
        const body = (await response.json()) as {
          checks: { key: string; state: string; detail: string }[];
          queues: unknown[];
          steps: { id: string; state: string; detail: string }[];
        };
        for (const step of body.steps) {
          if (step.id === "jobs") Object.assign(step, { state: "busy", detail: "2 queues have work left." });
        }
        for (const check of body.checks) {
          if (check.key === "clip") Object.assign(check, { state: "fail", detail: "Turned off in Immich." });
          if (check.key === "smart_search") Object.assign(check, { state: "unknown", detail: "Whether the role can read smart_search could not be checked." });
        }
        body.queues = [
          { name: "thumbnailGeneration", active: 3, waiting: 12480, held: 0, paused: false, busy: true },
          { name: "faceDetection", active: 0, waiting: 0, held: 310, paused: true, busy: true },
        ];
        await route.fulfill({ response, json: body });
      });
      await page.reload();
      await page.locator('[data-queue="faceDetection"]').waitFor();
      await settle(page, problems);
      await take("47-pipeline-busy");

      const [person] = await people(SMALL, 1);
      await page.goto(`${SMALL}/#/workbench?anchor=${person.id}`);
      await page.getByTestId("step-banner").waitFor();
      await page.locator('[role="gridcell"][data-index]').first().waitFor();
      await settle(page, problems);
      await take("48-workbench-banner");
      expect(problems, "image problems during the run").toEqual([]);
    });
  }
}
