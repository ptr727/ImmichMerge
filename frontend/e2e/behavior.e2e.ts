import { expect, test, type Page } from "@playwright/test";
import { BASE, LARGE, OUT } from "./env";
import { askedByAction, candidatesOf, cards, clearDismissals, interceptionReady, openWorkbench, people, pickAnchor, pickAnchors, setSlider } from "./helpers";

const THUMB = 16;

async function measureSliderLatency(page: Page, candidates: number, label: string) {
  const timings = await page.evaluate(async () => {
    const slider = document.querySelector<HTMLInputElement>("#distance-slider");
    if (slider === null) throw new Error("no slider");
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
    if (setter === undefined) throw new Error("no value setter");
    const min = Number(slider.min);
    const max = Number(slider.max);
    const commit: number[] = [];
    const frame: number[] = [];
    for (let step = 0; step < 60; step += 1) {
      const fraction = step % 2 === 0 ? 0.35 + (step % 7) * 0.05 : 0.9 - (step % 5) * 0.05;
      const value = (min + (max - min) * fraction).toFixed(2);
      const before = performance.now();
      setter.call(slider, value);
      slider.dispatchEvent(new Event("input", { bubbles: true }));
      commit.push(performance.now() - before);
      await new Promise<void>((resolve) => requestAnimationFrame(() => setTimeout(resolve, 0)));
      frame.push(performance.now() - before);
    }
    return { commit, frame };
  });
  const percentile = (values: number[], p: number) => [...values].sort((a, b) => a - b)[Math.min(values.length - 1, Math.floor(values.length * p))];
  const report = {
    candidates,
    commitMedian: percentile(timings.commit, 0.5),
    commitP95: percentile(timings.commit, 0.95),
    frameMedian: percentile(timings.frame, 0.5),
    frameP95: percentile(timings.frame, 0.95),
    frameMax: Math.max(...timings.frame),
  };
  console.log(`SLIDER LATENCY ${label === "" ? "" : `${label} `}${JSON.stringify(report)}`);
  return report;
}

interface Track {
  left: number;
  width: number;
  y: number;
  min: number;
  max: number;
}

async function track(page: Page): Promise<Track> {
  const slider = page.locator("#distance-slider");
  const box = await slider.boundingBox();
  if (box === null) throw new Error("slider is not visible");
  const min = Number(await slider.getAttribute("min"));
  const max = Number(await slider.getAttribute("max"));
  return { left: box.x, width: box.width, y: box.y + box.height / 2, min, max };
}

const thumbX = (t: Track, value: number) => t.left + THUMB / 2 + ((value - t.min) / (t.max - t.min)) * (t.width - THUMB);

async function currentValue(page: Page): Promise<number> {
  return Number(await page.locator("#distance-slider").inputValue());
}

test("dragging the slider issues no candidate request and never empties the grid", async ({ page }) => {
  test.skip(LARGE === "", "needs the large stub");
  const anchor = await pickAnchor();
  let candidateRequests = 0;
  const apiDuringDrag: string[] = [];
  let dragging = false;
  page.on("request", (request) => {
    if (request.url().includes("/api/candidates")) candidateRequests += 1;
    if (dragging && askedByAction(request.url())) apiDuringDrag.push(request.url());
  });
  await openWorkbench(page, BASE, anchor);
  await page.waitForLoadState("networkidle");
  expect(candidateRequests).toBe(1);

  await page.evaluate(() => {
    const samples = { min: Number.POSITIVE_INFINITY, emptyPanels: 0, count: 0, counts: [] as string[] };
    (window as unknown as { __samples: typeof samples }).__samples = samples;
    const sample = () => {
      const visible = document.querySelectorAll('[role="gridcell"][data-index]').length;
      samples.min = Math.min(samples.min, visible);
      samples.count += 1;
      if (document.querySelector('[data-testid="filtered-away"], [data-testid="empty"]')) samples.emptyPanels += 1;
      const text = document.querySelector('[data-testid="candidate-count"]')?.textContent ?? "";
      if (!samples.counts.includes(text)) samples.counts.push(text);
    };
    new MutationObserver(sample).observe(document.body, { childList: true, subtree: true, characterData: true });
    setInterval(sample, 5);
    sample();
  });

  const t = await track(page);
  const start = await currentValue(page);
  await page.mouse.move(thumbX(t, start), t.y);
  await page.mouse.down();
  dragging = true;
  const upper = Math.min(t.max, start + 0.15);
  const lower = Math.max(start - 0.08, t.min);
  for (const value of [upper, lower, upper, start]) {
    const from = await currentValue(page);
    for (let step = 1; step <= 12; step += 1) {
      await page.mouse.move(thumbX(t, from + ((value - from) * step) / 12), t.y);
    }
  }
  await page.mouse.up();
  dragging = false;

  const samples = await page.evaluate(
    () => (window as unknown as { __samples: { min: number; emptyPanels: number; count: number; counts: string[] } }).__samples,
  );
  // The drag really moved the thumb and changed what is shown, so the checks below are about a live drag.
  expect(samples.counts.length).toBeGreaterThan(2);
  expect(apiDuringDrag).toEqual([]);
  expect(samples.count).toBeGreaterThan(5);
  expect(samples.min).toBeGreaterThan(0);
  expect(samples.emptyPanels).toBe(0);
  expect(candidateRequests).toBe(1);
});

test("a delayed response for an earlier anchor never overwrites a later anchor", async ({ page }) => {
  const [first, second] = await people(BASE, 20).then((list) => list.map((person) => person.id));
  let release: (() => void) | undefined;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route("**/api/candidates?anchor=**", async (route) => {
    if (route.request().url().includes(`anchor=${first}`)) await gate;
    await route.continue().catch(() => undefined);
  });
  await page.goto(`${BASE}/#/workbench?anchor=${first}`);
  await page.waitForTimeout(300);
  await page.evaluate((id) => {
    window.location.hash = `#/workbench?anchor=${id}`;
  }, second);
  await expect(page.locator("[data-anchor]")).toHaveAttribute("data-anchor", second, { timeout: 60_000 });
  await cards(page).first().waitFor();
  const before = await cards(page).first().getAttribute("data-candidate-id");
  release?.();
  await page.waitForTimeout(1200);
  // The browser aborts the gated request, so the anchor_id guard itself is covered by the hooks unit test.
  await expect(page.locator("[data-anchor]")).toHaveAttribute("data-anchor", second);
  expect(await cards(page).first().getAttribute("data-candidate-id")).toBe(before);
  expect((await candidatesOf(BASE, second)).map((candidate) => candidate.id)).toContain(before);
});

test("keyboard navigation, range selection, and band selection work without a pointer", async ({ page }) => {
  const anchor = await pickAnchor();
  await openWorkbench(page, BASE, anchor);
  const selected = page.getByTestId("selected-count");
  const focusedIndex = () => page.evaluate(() => document.activeElement?.getAttribute("data-index") ?? null);

  for (let presses = 0; presses < 40 && (await focusedIndex()) === null; presses += 1) await page.keyboard.press("Tab");
  expect(await focusedIndex()).toBe("0");
  await page.keyboard.press("ArrowRight");
  expect(await focusedIndex()).toBe("1");
  await page.keyboard.press("ArrowLeft");
  const columns = Number(await page.getByRole("grid", { name: "Candidates" }).getAttribute("aria-colcount"));
  await page.keyboard.press("ArrowDown");
  expect(Number(await focusedIndex())).toBeGreaterThanOrEqual(1);
  await page.keyboard.press("ArrowUp");
  expect(await focusedIndex()).toBe("0");
  expect(columns).toBeGreaterThan(1);

  await page.keyboard.press("Space");
  await expect(selected).toHaveText("1 selected");
  await page.keyboard.press("Space");
  await expect(selected).toHaveText("0 selected");

  await page.keyboard.press("Shift+ArrowRight");
  await page.keyboard.press("Shift+ArrowRight");
  await expect(selected).toHaveText("3 selected");
  await page.keyboard.press("Escape");
  await expect(selected).toHaveText("0 selected");

  await page.keyboard.press("ArrowLeft");
  await page.keyboard.press("ArrowLeft");
  expect(await focusedIndex()).toBe("0");
  await page.keyboard.press("a");
  const band = await page.locator('[role="row"] h3').first().textContent();
  const count = Number(/\((\d+)\)/.exec(band ?? "")?.[1]);
  await expect(selected).toHaveText(`${count} selected`);

  const dismissedId = await cards(page).first().getAttribute("data-candidate-id");
  const dismissedCard = page.locator(`[data-candidate-id="${dismissedId}"]`);
  const dismissedChip = page.getByRole("button", { name: /dismissed$/ });
  try {
    await page.keyboard.press("x");
    await expect(dismissedCard).toHaveCount(0);
    await expect(dismissedChip).toHaveText("1 dismissed");
    await dismissedChip.focus();
    await page.keyboard.press("Enter");
    await expect(dismissedChip).toHaveAttribute("aria-pressed", "true");
    await expect(dismissedCard).toHaveAttribute("aria-selected", "false");
    await dismissedCard.focus();
    await page.keyboard.press("Space");
    await expect(dismissedCard).toHaveAttribute("aria-selected", "false");
    const cleared = page.waitForResponse((response) => response.url().endsWith("/api/dismissals/clear") && response.request().method() === "POST");
    await page.keyboard.press("x");
    expect((await cleared).ok()).toBe(true);
    await expect(dismissedChip).toHaveText("0 dismissed");

    await page.keyboard.press("Enter");
    await expect(page.getByTestId("lightbox")).toBeVisible();
    await page.keyboard.press("ArrowRight");
    await page.keyboard.press("z");
    await expect(page.getByTestId("lightbox-photo")).toHaveAttribute("data-zoomed", "false");
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("lightbox")).toBeHidden();
    await page.keyboard.press("?");
    await expect(page.getByRole("dialog", { name: "Keyboard shortcuts" })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("dialog")).toBeHidden();
  } finally {
    await clearDismissals(page, BASE, anchor);
  }

  // With nothing open, Esc clears what is still selected and then, with nothing selected, returns to the people browser.
  await page.keyboard.press("Escape");
  await expect(page.getByTestId("people-browser")).toBeHidden();
  await page.keyboard.press("Escape");
  await expect(page.getByTestId("people-browser")).toBeVisible();
});

test("wheel-zooming the photo viewer loads the full picture, and the face boxes stay on the photo", async ({ page }) => {
  await openWorkbench(page, BASE, await pickAnchor());
  await cards(page).first().focus();
  await page.keyboard.press("Enter");
  const viewer = page.getByTestId("lightbox");
  const photo = viewer.getByTestId("lightbox-photo");
  const full = viewer.getByTestId("full-picture");
  const box = viewer.locator('[data-testid="face-box"][data-target="true"]');
  await page.keyboard.press("z");
  await page.keyboard.press("ArrowRight");
  await expect(photo).toHaveAttribute("data-zoomed", "false");
  await expect(box).toBeVisible();
  await expect.poll(() => photo.evaluate((image: HTMLImageElement) => image.naturalWidth)).toBeGreaterThan(0);
  await expect(full).not.toHaveAttribute("src", /./);
  const onPhoto = async () => {
    const [outer, inner] = await Promise.all([photo.boundingBox(), box.boundingBox()]);
    return [(inner!.x - outer!.x) / outer!.width, (inner!.y - outer!.y) / outer!.height, inner!.width / outer!.width];
  };
  const fitted = await onPhoto();
  const target = (await box.boundingBox())!;
  await page.mouse.move(target.x + target.width / 2, target.y + target.height / 2);
  await page.mouse.wheel(0, -700);
  await expect(page.getByTestId("lightbox-stage")).not.toHaveAttribute("data-scale", "1.00");
  await expect(full).toHaveAttribute("src", /\?size=fullsize/);
  await expect(full).toHaveCSS("opacity", "1");
  const zoomed = await onPhoto();
  zoomed.forEach((value, axis) => expect(value).toBeCloseTo(fitted[axis], 2));
  expect(await full.boundingBox()).toEqual(await photo.boundingBox());
});

test("moving the pointer from a card to the inspector leaves the inspector unchanged", async ({ page }) => {
  await openWorkbench(page, BASE, await pickAnchor());
  const inspector = page.getByTestId("inspector");
  const centre = async (index: number) => {
    const box = await page.locator(`[data-index="${index}"]`).boundingBox();
    if (box === null) throw new Error(`card ${index} is not visible`);
    return { x: box.x + box.width / 2, y: box.y + box.height / 2 };
  };
  const target = await centre(3);
  await page.mouse.move(target.x, target.y);
  await page.waitForTimeout(450);
  const shown = await inspector.getAttribute("data-candidate");
  // The dwell showed card 3 itself, not whatever happened to be focused.
  expect(shown).toBe(await page.locator('[data-index="3"]').getAttribute("data-candidate-id"));

  const other = await centre(5);
  await page.mouse.move(other.x, other.y);
  const panel = await page.getByTestId("inspector-panel").boundingBox();
  if (panel === null) throw new Error("inspector is not visible");
  await page.waitForTimeout(80);
  await page.mouse.move(panel.x + panel.width / 2, panel.y + 200, { steps: 6 });
  await page.waitForTimeout(600);
  expect(await inspector.getAttribute("data-candidate")).toBe(shown);

  const again = await centre(5);
  await page.mouse.move(again.x, again.y);
  await page.waitForTimeout(450);
  expect(await inspector.getAttribute("data-candidate")).toBe(await page.locator('[data-index="5"]').getAttribute("data-candidate-id"));
});

test("scrolling under a resting pointer never swaps the inspector", async ({ page }) => {
  await openWorkbench(page, BASE, await pickAnchor());
  const box = await page.locator('[data-index="3"]').boundingBox();
  if (box === null) throw new Error("card 3 is not visible");
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.waitForTimeout(450);
  const inspector = page.getByTestId("inspector");
  const shown = await inspector.getAttribute("data-candidate");
  await page.mouse.wheel(0, 500);
  await page.waitForTimeout(700);
  expect(await inspector.getAttribute("data-candidate")).toBe(shown);
});

test("switching A to B to A drops the selection made on A", async ({ page }) => {
  const [first, second] = (await pickAnchors(2)).map((person) => person.id);
  await openWorkbench(page, BASE, first);
  await page.locator('[data-index="0"]').focus();
  await page.keyboard.press("a");
  expect(await page.getByTestId("selected-count").textContent()).not.toBe("0 selected");
  for (const next of [second, first]) {
    await page.evaluate((id) => {
      window.location.hash = `#/workbench?anchor=${id}`;
    }, next);
    await expect(page.locator("[data-anchor]")).toHaveAttribute("data-anchor", next, { timeout: 60_000 });
    await cards(page).first().waitFor();
  }
  await expect(page.getByTestId("selected-count")).toHaveText("0 selected");
});

test("the inspector and notice follow the shown result while another anchor loads", async ({ page }) => {
  const [first, second] = await pickAnchors(2);
  await openWorkbench(page, BASE, first.id);
  await page.route("**/api/candidates?anchor=**", async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 2500));
    await route.continue().catch(() => undefined);
  });
  await interceptionReady(page);
  await page.evaluate((id) => {
    window.location.hash = `#/workbench?anchor=${id}`;
  }, second.id);
  const notice = page.getByTestId("anchor-notice");
  await expect(notice).toContainText(`Showing results for ${first.name}`);
  await expect(notice).toContainText(`loading ${second.name}`);
  await expect(page.getByTestId("inspector")).toContainText(`Matched ${first.name} face`);
  // The held request and then the search, which takes seconds on the large corpus.
  await expect(page.locator("[data-anchor]")).toHaveAttribute("data-anchor", second.id, { timeout: 60_000 });
  await page.unroute("**/api/candidates?anchor=**");
  await page.evaluate(() => {
    window.location.hash = "#/workbench";
  });
  await expect(page.getByTestId("people-browser")).toBeVisible();
  await expect(page.locator("[data-candidate-id]")).toHaveCount(0);
});

test("a candidate also close to another named person is marked, explained, and filtered to", async ({ page }) => {
  let anchor = "";
  let warned: string[] = [];
  let other = "";
  for (const person of await people(BASE, 50)) {
    if (!person.name) continue;
    const found = (await candidatesOf(BASE, person.id)).filter((candidate) => candidate.also_close_to !== null);
    if (found.length === 0) continue;
    anchor = person.id;
    warned = found.map((candidate) => candidate.id);
    other = found[0].also_close_to?.name ?? "";
    break;
  }
  expect(anchor).not.toBe("");
  await openWorkbench(page, BASE, anchor);
  await setSlider(page, 1);
  const chip = page.getByRole("button", { name: /near others$/ });
  await chip.click();
  await expect(chip).toHaveAttribute("aria-pressed", "true");
  const shown = Number(/\d+/.exec((await chip.textContent()) ?? "")?.[0]);
  expect(shown).toBeGreaterThan(0);
  await expect(page.getByTestId("candidate-count")).toContainText(`${shown} candidate`);
  const card = page.locator(`[data-candidate-id="${warned[0]}"]`);
  await expect(card.locator(`[title^="Also close to ${other}:"]`)).toBeVisible();
  await card.focus();
  const note = page.getByTestId("inspector").getByRole("note").filter({ hasText: other });
  await expect(note).toBeVisible();
  const theirs = note.getByRole("img", { name: `Matched ${other} face` });
  await expect.poll(() => theirs.evaluate((image: HTMLImageElement) => image.naturalWidth)).toBeGreaterThan(0);
  const photo = page.getByRole("img", { name: "Source photo" });
  await expect.poll(() => photo.evaluate((image: HTMLImageElement) => image.naturalWidth)).toBeGreaterThan(0);
  await page.screenshot({ path: `${OUT}/close-to-another.png` });
});

test("a Shift range shrinks back when the focus returns", async ({ page }) => {
  await openWorkbench(page, BASE, await pickAnchor());
  await page.locator('[data-index="0"]').focus();
  const selected = page.getByTestId("selected-count");
  for (const count of [2, 3, 4]) {
    await page.keyboard.press("Shift+ArrowRight");
    await expect(selected).toHaveText(`${count} selected`);
  }
  await page.keyboard.press("Shift+ArrowLeft");
  await expect(selected).toHaveText("3 selected");
  await page.keyboard.press("Shift+ArrowLeft");
  await expect(selected).toHaveText("2 selected");
});

test("a focused card the slider hides leaves the inspector and the card keys alone", async ({ page }) => {
  await openWorkbench(page, BASE, await pickAnchor());
  await setSlider(page, 1);
  await page.getByTestId("grid").evaluate((element) => (element.scrollTop = element.scrollHeight));
  await page.waitForTimeout(300);
  const last = page.locator("[data-index]").last();
  await last.click();
  const inspector = page.getByTestId("inspector");
  await expect(inspector).toBeVisible();
  const shown = await inspector.getAttribute("data-candidate");
  await page.waitForLoadState("networkidle");
  const requests: string[] = [];
  page.on("request", (request) => {
    if (askedByAction(request.url())) requests.push(request.url());
  });
  await setSlider(page, 0.1);
  await page.waitForTimeout(300);
  await page.keyboard.press("Space");
  await page.keyboard.press("x");
  await page.keyboard.press("a");
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("lightbox")).toBeHidden();
  await expect(page.getByTestId("selected-count")).toHaveText("0 selected");
  expect(await inspector.getAttribute("data-candidate")).toBe(shown);
  expect(requests).toEqual([]);
  await page.keyboard.press("ArrowRight");
  await expect.poll(() => page.evaluate(() => document.activeElement?.getAttribute("data-index") ?? null)).not.toBeNull();
});

test.describe("scale", () => {
  test.skip(LARGE === "", "needs the large stub");

  // No anchor in the synthetic corpus has 10,000 candidates, so the real answer is repeated under new ids.
  async function amplify(page: Page, copies: number): Promise<number> {
    let total = 0;
    await page.route("**/api/candidates?anchor=**", async (route) => {
      const response = await route.fetch();
      const body = (await response.json()) as { candidates: { id: string; best_distance: number }[] };
      const base = body.candidates;
      body.candidates = Array.from({ length: copies }, (_, copy) => base.map((candidate) => ({ ...candidate, id: `${candidate.id}-copy${copy}` }))).flat();
      total = body.candidates.length;
      await route.fulfill({ response, json: body });
    });
    return new Promise((resolve) => {
      const check = setInterval(() => {
        if (total > 0) {
          clearInterval(check);
          resolve(total);
        }
      }, 50);
    });
  }

  test("the slider responds in under 50 ms on more than 10,000 candidates, and a trace records a drag", async ({ page, browser }) => {
    test.setTimeout(600_000);
    const anchor = await pickAnchor(LARGE, 4000);
    const pending = amplify(page, 4);
    await openWorkbench(page, LARGE, anchor);
    const total = await pending;
    expect(total).toBeGreaterThanOrEqual(10_000);
    await expect(page.getByTestId("candidate-count")).toContainText("candidates");

    const report = await measureSliderLatency(page, total, "");
    expect(report.frameP95).toBeLessThan(50);

    const context = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
    await context.tracing.start({ screenshots: true, snapshots: true });
    const traced = await context.newPage();
    const tracedTotal = amplify(traced, 4);
    await openWorkbench(traced, LARGE, anchor);
    await tracedTotal;
    const t = await track(traced);
    const start = await currentValue(traced);
    await traced.mouse.move(thumbX(t, start), t.y);
    await traced.mouse.down();
    for (let step = 1; step <= 40; step += 1) {
      await traced.mouse.move(thumbX(t, start + ((t.max - start) * step) / 40), t.y);
    }
    for (let step = 1; step <= 40; step += 1) {
      await traced.mouse.move(thumbX(t, t.max - ((t.max - t.min) * 0.6 * step) / 40), t.y);
    }
    await traced.mouse.up();
    await context.tracing.stop({ path: `${OUT}/slider-drag-trace.zip` });
    await context.close();
  });

  test("the slider responds in under 50 ms on more than 10,000 candidates while the matching sort follows it", async ({ page }) => {
    test.setTimeout(600_000);
    const anchor = await pickAnchor(LARGE, 4000);
    const pending = amplify(page, 4);
    await openWorkbench(page, LARGE, anchor);
    const total = await pending;
    expect(total).toBeGreaterThanOrEqual(10_000);
    await page.getByLabel("Sort").selectOption("matching");
    await expect(page.getByTestId("candidate-count")).toContainText("candidates");
    await expect(page.getByTestId("card-sort-value").first()).toContainText("matching");

    const report = await measureSliderLatency(page, total, "matching sort");
    expect(report.frameP95).toBeLessThan(50);
  });
});
