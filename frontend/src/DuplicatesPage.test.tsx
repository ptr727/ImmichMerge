import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { APP_HEADER } from "./api";
import DuplicatesPage, { useDuplicatesSession } from "./DuplicatesPage";
import { ANALYSIS_IDLE, sizeImage, sizedObserver } from "./testStubs";
import { SCAN_POLL_MS } from "./useScanPoll";
import type { DuplicateChoice, DuplicatePair, DuplicatesDocument } from "./types";

const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const pair = (n: number): DuplicatePair => ({ first: id(2 * n - 1), second: id(2 * n), first_size: [400, 300], second_size: [200, 150] });

interface Server {
  queue: DuplicatePair[];
  doc: DuplicatesDocument;
  posts: { path: string; body: { first?: string; second?: string; answer?: DuplicateChoice; page?: string; press?: number } }[];
  refusal: string | null;
  unknown: Set<string>;
  failing: Set<string>;
  limits: number[];
  gate: Promise<void> | null;
}

const APP = { [APP_HEADER]: "app" };
const reply = (status: number, body: unknown, headers: Record<string, string> = APP) => Promise.resolve({ ok: status < 300, status, headers: new Headers(headers), json: () => Promise.resolve(structuredClone(body)), text: () => Promise.resolve(JSON.stringify(body)) });

function serve(pairs: number, patch: Partial<DuplicatesDocument> = {}): Server {
  const queue = Array.from({ length: pairs }, (_, index) => pair(index + 1));
  const server: Server = {
    queue,
    doc: { run: "r1", state: "finished", done: pairs, total: pairs, queued: pairs, skipped: {}, error: null, started_at: null, ended_at: null, limit: 300, same: 0, different: 0, skip: 0, revised: 0, exportable: 0, waiting: pairs, ...patch },
    posts: [],
    refusal: null,
    unknown: new Set(),
    failing: new Set(),
    limits: [],
    gate: null,
  };
  const newests = new Map<string, { superseded_by: number }>();
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      const path = url.split("?")[0];
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as Server["posts"][number]["body"];
        server.posts.push({ path, body });
        if (path === "/api/duplicates/find") {
          server.doc = { ...server.doc, state: "running" };
          return reply(202, server.doc);
        }
        if (path === "/api/duplicates/stop") return server.refusal === null ? reply(200, server.doc) : reply(500, { detail: server.refusal });
        const answer = () => {
          if (server.unknown.has(body.first ?? "")) {
            server.queue = server.queue.filter((item) => !server.unknown.has(item.first));
            server.doc = { ...server.doc, waiting: server.queue.length };
            return reply(404, { detail: "That pair is not one the tool proposed" });
          }
          if (server.refusal !== null) return reply(500, { detail: server.refusal });
          if (server.failing.has(body.first ?? "")) return reply(500, { detail: "the disk is full" });
          const found = body.answer as DuplicateChoice;
          const newest = newests.get(body.first ?? "");
          if (newest !== undefined && (body.press ?? 0) < newest.superseded_by) return reply(200, newest);
          server.queue = server.queue.filter((item) => item.first !== body.first);
          server.doc = { ...server.doc, [found]: server.doc[found] + 1, exportable: server.doc.exportable + (found === "skip" ? 0 : 1), waiting: server.queue.length };
          const stored = {
            first: body.first,
            second: body.second,
            answer: found,
            category: found === "skip" ? null : found === "same" ? "cropped" : "control",
            verdicts: found === "skip" ? null : { signature: { outcome: "different", score: 0.62 }, alignment: { outcome: "same", score: 0.93 } },
          };
          newests.set(body.first ?? "", { ...stored, superseded_by: body.press ?? 0 });
          return reply(200, { ...stored, superseded_by: null });
        };
        return server.gate === null ? answer() : server.gate.then(answer);
      }
      if (path === "/api/analysis") return reply(200, ANALYSIS_IDLE);
      if (path === "/api/duplicates/queue") {
        const limit = Number(new URL(url, "http://test.invalid").searchParams.get("limit"));
        server.limits.push(limit);
        return reply(200, { pairs: server.queue.slice(0, limit) });
      }
      return reply(200, server.doc);
    }),
  );
  return server;
}

const answers = (server: Server) => server.posts.filter((post) => post.path === "/api/duplicates/answers").map((post) => post.body.answer);
const shownPair = () => screen.getByTestId("pair").getAttribute("data-pair");
const keyOf = (n: number) => `${pair(n).first}:${pair(n).second}`;
const strip = () => screen.getByTestId("last-answer").textContent;
const line = (testId: string) => screen.queryByTestId(testId)?.textContent;
const scales = () => screen.getAllByTestId("pair-frame").map((frame) => frame.getAttribute("data-scale"));
const press = (key: string, extra: KeyboardEventInit = {}) => fireEvent.keyDown(document.body, { key, ...extra });
const button = (name: string) => screen.getByRole("button", { name });
const disabled = (name: string) => button(name).getAttribute("aria-disabled");
const progress = () => screen.getByTestId("answer-progress").textContent;
const load = () => screen.queryAllByRole("img").forEach((image) => fireEvent.load(image));

async function shows(n: number): Promise<void> {
  await waitFor(() => expect(shownPair()).toBe(keyOf(n)));
  load();
}

function Visit() {
  const session = useDuplicatesSession();
  const [open, setOpen] = useState(true);
  return (
    <>
      <button type="button" onClick={() => setOpen((previous) => !previous)}>
        leave
      </button>
      {open && <DuplicatesPage externalUrl={null} session={session} />}
    </>
  );
}

function leaveAndReturn(): void {
  fireEvent.click(screen.getByRole("button", { name: "leave" }));
  fireEvent.click(screen.getByRole("button", { name: "leave" }));
}

beforeEach(() => {
  window.localStorage.clear();
  vi.stubGlobal("ResizeObserver", sizedObserver(() => ({ width: 400, height: 300 })));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Duplicates page", () => {
  it("shows the pair, its sizes, and its links, and nothing the engines made of it", async () => {
    serve(2);
    render(<DuplicatesPage externalUrl="http://immich.example.invalid/" />);
    await shows(1);
    expect(screen.getAllByTestId("pair-size").map((size) => size.textContent)).toEqual(["400 x 300 pixels", "200 x 150 pixels"]);
    expect(screen.getAllByRole("link", { name: "Open in Immich" })[1].getAttribute("href")).toBe(`http://immich.example.invalid/photos/${pair(1).second}`);
    expect(screen.getByRole("img", { name: "Photo A of the pair" }).getAttribute("src")).toBe(`/img/asset/${pair(1).first}?size=preview`);
    expect(screen.getAllByTestId("preload").map((image) => image.getAttribute("src"))).toEqual([pair(2).first, pair(2).second].map((asset) => `/img/asset/${asset}?size=preview`));
    expect(screen.getByTestId("duplicates-page").textContent).not.toMatch(/engine|score|kind:|signature|alignment|unsure|immich group|clip/i);
    expect(screen.getByTestId("duplicates-page").innerHTML).not.toMatch(/signature|alignment|cropped/i);
    expect(strip()).toBe("");
  });

  it("saves an answer by key, moves on, and then shows what the engines made of it", async () => {
    const server = serve(2);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("s");
    await shows(2);
    expect(server.posts[0].body).toEqual({ first: pair(1).first, second: pair(1).second, answer: "same", page: expect.stringMatching(/^[\d-]{7,64}$/) as string, press: expect.any(Number) as number });
    expect(strip()).toBe("Last answer: SameKind: croppedsignature engine: different, score 0.62alignment engine: same, score 0.93");
    await waitFor(() => expect(screen.getByTestId("count-same").textContent).toBe("1"));
    press("k");
    await waitFor(() => expect(strip()).toBe("Last answer: Skipped"));
    await waitFor(() => expect(screen.getByTestId("duplicates-empty").textContent).toContain("Every proposed pair is answered"));
    expect(screen.getByRole("button", { name: "Find more pairs" })).toBeTruthy();
  });

  it("answers only pictures that have loaded, but skips any", async () => {
    const server = serve(2);
    render(<DuplicatesPage externalUrl={null} />);
    await waitFor(() => expect(shownPair()).toBe(keyOf(1)));
    press("s");
    fireEvent.load(screen.getByRole("img", { name: "Photo A of the pair" }));
    press("d");
    expect(server.posts).toEqual([]);
    expect(screen.getByRole("button", { name: /^Same/ }).getAttribute("aria-disabled")).toBe("true");
    fireEvent.error(screen.getByRole("img", { name: "Photo B of the pair" }));
    expect(screen.getByRole("alert").textContent).toContain("Skip the pair");
    press("k");
    await waitFor(() => expect(answers(server)).toEqual(["skip"]));
  });

  it("takes one answer for a held or a doubled key", async () => {
    const server = serve(3);
    let release = () => {};
    server.gate = new Promise((resolve) => (release = () => resolve()));
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("d", { repeat: true });
    expect(server.posts).toEqual([]);
    press("d");
    press("d");
    press("s");
    fireEvent.click(screen.getByRole("button", { name: /^Same/ }));
    expect(server.posts).toHaveLength(1);
    expect(fireEvent.keyDown(screen.getByRole("button", { name: /^Same/ }), { key: "Enter", repeat: true })).toBe(false);
    expect(fireEvent.keyDown(screen.getByRole("button", { name: /^Same/ }), { key: "Tab", repeat: true })).toBe(true);
    expect(fireEvent.keyDown(screen.getByRole("button", { name: /^Same/ }), { key: "PageDown", repeat: true })).toBe(true);
    await act(async () => release());
    await shows(2);
    expect(answers(server)).toEqual(["different"]);
  });

  it("ignores a key with a modifier, in a field, or under a dialog", async () => {
    const server = serve(1);
    render(
      <>
        <input aria-label="field" />
        <DuplicatesPage externalUrl={null} />
      </>,
    );
    await shows(1);
    for (const modifier of ["ctrlKey", "metaKey", "altKey", "shiftKey"]) press("s", { [modifier]: true });
    fireEvent.keyDown(screen.getByRole("textbox", { name: "field" }), { key: "s" });
    press("?", { shiftKey: true });
    expect(screen.getByRole("dialog", { name: "Keyboard shortcuts" }).textContent).toContain("Skip the pair");
    press("s");
    expect(server.posts).toEqual([]);
    press("Escape");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("keeps the pair on screen with the error when a save fails", async () => {
    const server = serve(2);
    server.refusal = "the disk is full";
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("s");
    await waitFor(() => expect(screen.getByTestId("answer-error").textContent).toBe("Saving the answer failed: the disk is full"));
    expect(shownPair()).toBe(keyOf(1));
    expect(strip()).toBe("");
    server.refusal = null;
    press("s");
    await shows(2);
    expect(screen.queryByTestId("answer-error")).toBeNull();
  });

  it("keeps a save's error on screen over a press on a disabled arrow", async () => {
    const server = serve(1);
    server.refusal = "the disk is full";
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("s");
    await waitFor(() => expect(screen.getByTestId("answer-error")).toBeTruthy());
    for (const key of ["ArrowRight", "ArrowLeft", "b"]) press(key);
    fireEvent.click(button("Next pair"));
    fireEvent.click(button("Previous pair"));
    expect(screen.getByTestId("answer-error").textContent).toBe("Saving the answer failed: the disk is full");
  });

  it("drops a waiting pair the server no longer knows, and moves on without saving", async () => {
    const server = serve(3);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    server.unknown = new Set([pair(1).first, pair(2).first]);
    press("s");
    await shows(3);
    expect(strip()).toBe("That pair is no longer proposed, so nothing was saved.");
    expect(screen.queryByTestId("answer-error")).toBeNull();
    await waitFor(() => expect(screen.getByTestId("count-waiting").textContent).toBe("1"));
    expect(button("Previous pair").getAttribute("aria-disabled")).toBe("true");
    press("s");
    await waitFor(() => expect(strip()).toContain("Last answer: Same"));
  });

  it("goes back to an answered pair, warns before a change, and says the pair is then not exported", async () => {
    const server = serve(3);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("s");
    await shows(2);
    press("b");
    await shows(1);
    expect(screen.getByRole("button", { name: /^Same/ }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByRole("button", { name: /^Different/ }).getAttribute("aria-pressed")).toBe("false");
    expect(strip()).toContain("This pair's answer: Same");
    expect(screen.getByTestId("revisit-note").textContent).toContain("leaves the pair out of the export");
    press("s");
    await shows(2);
    expect(answers(server)).toEqual(["same"]);
    press("b");
    await shows(1);
    press("d");
    await shows(2);
    expect(answers(server)).toEqual(["same", "different"]);
    press("b");
    await shows(1);
    expect(screen.getByTestId("revisit-note").textContent).toBe("This answer was changed, so the pair is left out of the export.");
  });

  it("zooms both photos together, and fits the next pair", async () => {
    serve(2);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("z");
    expect(scales()).toEqual(["3.00", "3.00"]);
    const lefts = () => screen.getAllByRole("img").map((image) => image.style.left);
    const before = lefts();
    press("ArrowRight");
    expect(lefts()).not.toEqual(before);
    expect(new Set(lefts()).size).toBe(1);
    press("s");
    await shows(2);
    expect(scales()).toEqual(["1.00", "1.00"]);
    fireEvent.wheel(screen.getAllByTestId("pair-frame")[0], { deltaY: -200, clientX: 50, clientY: 50 });
    expect(scales()).toEqual(["1.49", "1.49"]);
  });

  it("asks for both full pictures unedited past the preview, and takes an answer without them", async () => {
    const server = serve(2);
    render(<DuplicatesPage externalUrl={null} />);
    await waitFor(() => expect(shownPair()).toBe(keyOf(1)));
    screen.getAllByRole("img").forEach((image) => sizeImage(image, 500, 375));
    const full = () => screen.getAllByTestId("full-picture").map((image) => image.getAttribute("src"));
    expect(full()).toEqual([null, null]);
    press("z");
    expect(full()).toEqual([pair(1).first, pair(1).second].map((asset) => `/img/asset/${asset}?size=fullsize`));
    press("s");
    await waitFor(() => expect(answers(server)).toEqual(["same"]));
  });

  it("keeps its place over a visit to another page", async () => {
    serve(3);
    render(<Visit />);
    await shows(1);
    press("s");
    await shows(2);
    leaveAndReturn();
    await shows(2);
    expect(strip()).toContain("Last answer: Same");
  });

  it("refreshes a page returned to while an answer was being saved", async () => {
    const server = serve(3);
    let release = () => {};
    server.gate = new Promise((resolve) => (release = () => resolve()));
    render(<Visit />);
    await shows(1);
    press("s");
    leaveAndReturn();
    await shows(1);
    await waitFor(() => expect(screen.getByTestId("count-waiting").textContent).toBe("3"));
    await act(async () => release());
    await shows(2);
    await waitFor(() => expect(screen.getByTestId("count-same").textContent).toBe("1"));
  });

  it("shows a save that failed on the page returned to, on its own pair only", async () => {
    const server = serve(3);
    render(<Visit />);
    await shows(1);
    press("s");
    await shows(2);
    let release = () => {};
    server.gate = new Promise((resolve) => (release = () => resolve()));
    server.refusal = "the disk is full";
    press("d");
    leaveAndReturn();
    await shows(2);
    await act(async () => release());
    await waitFor(() => expect(screen.getByTestId("answer-error").textContent).toBe("Saving the answer failed: the disk is full"));
    press("b");
    await shows(1);
    expect(screen.queryByTestId("answer-error")).toBeNull();
  });

  it("moves on from a revisited pair whose picture cannot be loaded, by its own answer", async () => {
    const server = serve(3);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("s");
    await shows(2);
    press("b");
    await waitFor(() => expect(shownPair()).toBe(keyOf(1)));
    fireEvent.error(screen.getByRole("img", { name: "Photo A of the pair" }));
    expect(screen.getByRole("alert").textContent).toBe("This picture could not be loaded. Press the same answer again to move on.");
    expect(screen.getByRole("button", { name: /^Same/ }).getAttribute("aria-disabled")).toBe("false");
    expect(screen.getByRole("button", { name: /^Different/ }).getAttribute("aria-disabled")).toBe("true");
    press("d");
    expect(shownPair()).toBe(keyOf(1));
    press("s");
    await shows(2);
    expect(answers(server)).toEqual(["same"]);
  });

  it("passes a pair without a save, and reopens it still blind", async () => {
    const server = serve(3);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    fireEvent.click(button("Next pair"));
    await shows(2);
    expect(strip()).toBe("");
    expect(screen.getAllByTestId("preload")[0].getAttribute("src")).toContain(pair(3).first);
    press("ArrowLeft");
    await shows(1);
    expect(strip()).toBe("This pair is not answered yet.");
    expect(screen.queryByTestId("revisit-note")).toBeNull();
    expect(screen.getByRole("button", { name: /^Same/ }).getAttribute("aria-pressed")).toBeNull();
    press("ArrowRight");
    await shows(2);
    expect(server.posts).toEqual([]);
    press("b");
    await shows(1);
    press("s");
    await shows(2);
    expect(answers(server)).toEqual(["same"]);
    expect(strip()).toContain("Last answer: Same");
    press("b");
    await shows(1);
    expect(screen.getByTestId("revisit-note").textContent).toContain("leaves the pair out of the export");
    expect(strip()).toContain("This pair's answer: Same");
  });

  it("brings passed pairs up again, oldest first, once no other waits", async () => {
    const server = serve(3);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("ArrowRight");
    await shows(2);
    press("ArrowRight");
    await shows(3);
    press("ArrowRight");
    await shows(1);
    press("ArrowRight");
    await shows(2);
    expect(server.posts).toEqual([]);
    press("d");
    await shows(3);
    press("d");
    await shows(1);
    expect(disabled("Next pair")).toBe("true");
    expect(button("Next pair").getAttribute("title")).toBe("No other pair is waiting");
    press("ArrowRight");
    expect(shownPair()).toBe(keyOf(1));
    press("b");
    await shows(3);
    press("b");
    await shows(2);
    expect(disabled("Previous pair")).toBe("true");
  });

  it("keeps the order of the trail when a passed pair is answered later", async () => {
    serve(3);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("ArrowRight");
    await shows(2);
    press("s");
    await shows(3);
    press("b");
    await shows(2);
    press("b");
    await shows(1);
    press("d");
    await shows(2);
    expect(strip()).toContain("This pair's answer: Same");
    press("b");
    await shows(1);
    expect(strip()).toContain("This pair's answer: Different");
  });

  it("shows the latest saved answer, wherever its pair stands in the trail", async () => {
    serve(3);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("ArrowRight");
    await shows(2);
    press("s");
    await shows(3);
    press("b");
    await shows(2);
    press("b");
    await shows(1);
    expect(line("own-answer")).toBe("This pair is not answered yet.");
    expect(line("latest-answer")).toContain("Last answer: SameKind: cropped");
    expect(screen.queryByTestId("revisit-note")).toBeNull();
    press("d");
    await shows(2);
    press("ArrowRight");
    await shows(3);
    expect(strip()).toContain("Last answer: DifferentKind: control");
    press("b");
    await shows(2);
    press("d");
    await shows(3);
    expect(strip()).toContain("Last answer: DifferentKind: control");
    press("b");
    await shows(2);
    press("k");
    await shows(3);
    expect(strip()).toBe("Last answer: Skipped");
  });

  it("shows each first answer given while the page moves to the next passed pair", async () => {
    serve(4);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    for (const n of [2, 3, 4]) {
      press("ArrowRight");
      await shows(n);
    }
    for (const n of [3, 2, 1]) {
      press("b");
      await shows(n);
    }
    expect(line("latest-answer")).toBeUndefined();
    press("s");
    await shows(2);
    expect(line("own-answer")).toBe("This pair is not answered yet.");
    expect(line("latest-answer")).toContain("Last answer: SameKind: cropped");
    expect(screen.getByTestId("last-answer").getAttribute("aria-atomic")).toBe("false");
    const said = screen.getByTestId("latest-answer");
    press("ArrowRight");
    await shows(3);
    expect(screen.getByTestId("latest-answer")).toBe(said);
    press("d");
    await shows(4);
    expect(screen.queryByTestId("own-answer")).toBeNull();
    expect(line("latest-answer")).toContain("Last answer: DifferentKind: control");
  });

  it("keeps a reopened pair's answer first, with the latest one only where it is another pair's", async () => {
    serve(3);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("s");
    await shows(2);
    press("d");
    await shows(3);
    press("b");
    await shows(2);
    expect(line("own-answer")).toContain("This pair's answer: DifferentKind: control");
    expect(line("latest-answer")).toBeUndefined();
    press("b");
    await shows(1);
    expect(line("own-answer")).toContain("This pair's answer: SameKind: cropped");
    expect(line("latest-answer")).toContain("Last answer: DifferentKind: control");
    expect(strip()?.indexOf("This pair's answer")).toBe(0);
  });

  it("names no newer pair on Next where none is held", async () => {
    serve(1);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("s");
    await waitFor(() => expect(screen.getByTestId("duplicates-empty").textContent).toContain("Every proposed pair is answered"));
    press("b");
    await shows(1);
    expect(button("Next pair").getAttribute("title")).toBe("Leave this pair, changing nothing (Right)");
    press("ArrowRight");
    expect(screen.getByTestId("duplicates-empty")).toBeTruthy();
  });

  it("reads past the passed pairs, neither showing one twice nor losing it", async () => {
    const server = serve(30);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    for (let n = 2; n <= 30; n += 1) {
      press("ArrowRight");
      await shows(n);
    }
    expect(Math.max(...server.limits)).toBe(49);
    press("ArrowRight");
    await shows(1);
    for (let n = 29; n >= 1; n -= 1) {
      press("b");
      await shows(n + 1);
    }
    expect(server.posts).toEqual([]);
  });

  it("drops a reopened passed pair the server no longer proposes", async () => {
    const server = serve(3);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("ArrowRight");
    await shows(2);
    press("b");
    await shows(1);
    server.unknown = new Set([pair(1).first]);
    press("s");
    await shows(2);
    expect(strip()).toBe("That pair is no longer proposed, so nothing was saved.");
    expect(disabled("Previous pair")).toBe("true");
  });

  it("holds both arrows while a save is in flight", async () => {
    const server = serve(3);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("ArrowRight");
    await shows(2);
    let release = () => {};
    server.gate = new Promise((resolve) => (release = () => resolve()));
    press("s");
    expect(disabled("Previous pair")).toBe("true");
    expect(disabled("Next pair")).toBe("true");
    press("ArrowLeft");
    press("ArrowRight");
    fireEvent.click(button("Previous pair"));
    fireEvent.click(button("Next pair"));
    expect(shownPair()).toBe(keyOf(2));
    await act(async () => release());
    await shows(3);
    expect(answers(server)).toEqual(["same"]);
  });

  it("counts every answer against what can still be answered, and says while more are being found", async () => {
    const server = serve(3, { same: 38, skip: 2 });
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    expect(progress()).toBe("40 of 43 answered, 3 left");
    press("k");
    await waitFor(() => expect(progress()).toBe("41 of 43 answered, 2 left"));
    expect((screen.getByRole("progressbar", { name: "Pairs answered" }) as HTMLProgressElement).value).toBe(41);
    server.doc = { ...server.doc, state: "running" };
    fireEvent.click(button("Find pairs"));
    await waitFor(() => expect(progress()).toBe("41 of 43 answered, 2 left, and more are being found"));
  });

  it("offers Stop again after a stop that failed, and holds it off after one that was taken", async () => {
    const server = serve(0, { state: "running" });
    server.refusal = "the server is busy";
    render(<DuplicatesPage externalUrl={null} />);
    const stop = () => screen.getByRole("button", { name: "Stop search" });
    const off = () => stop().getAttribute("aria-disabled") === "true";
    await waitFor(() => expect(off()).toBe(false));
    fireEvent.click(stop());
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("Stopping the search failed: the server is busy"));
    expect(off()).toBe(false);
    server.refusal = null;
    fireEvent.click(stop());
    await waitFor(() => expect(screen.getByTestId("duplicates-state").textContent).toBe("Stopping"));
    expect(off()).toBe(true);
  });

  it("says the time left until the search reaches its limit of queued pairs, where that comes first", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const server = serve(0, { state: "running", done: 0, total: 1000, queued: 0, limit: 30 });
    render(<DuplicatesPage externalUrl={null} />);
    await waitFor(() => expect(screen.getByTestId("duplicates-state").textContent).not.toBe(""));
    for (let poll = 1; poll <= 15; poll += 1) {
      server.doc = { ...server.doc, done: poll * 2, queued: poll };
      await act(() => vi.advanceTimersByTimeAsync(SCAN_POLL_MS));
    }
    expect(screen.getByTestId("duplicates-left").textContent).toBe("less than a minute left");
    vi.useRealTimers();
  });

  it.each([
    { done: 0, total: 0, skipped: {} as Record<string, number> },
    { done: 2, total: 2, skipped: { "undecodable preview": 2 } as Record<string, number> },
    { done: 5, total: 5, skipped: {} as Record<string, number> },
  ])("says a search that ended with nothing new found no new pair: $done of $total", async (ended) => {
    serve(0, { ...ended, same: 1 });
    render(<DuplicatesPage externalUrl={null} />);
    await waitFor(() => expect(screen.getByTestId("duplicates-empty").textContent).toBe("The search found no new pair, and every earlier one is answered."));
  });

  it("offers the export once there is an answer to hold, and says why before that", async () => {
    serve(1);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    expect(screen.getByRole("button", { name: "Export" }).getAttribute("title")).toBe("There are no answers to export yet");
    expect((screen.getByRole("button", { name: "Export" }) as HTMLButtonElement).disabled).toBe(true);
    press("s");
    await waitFor(() => expect(screen.getByRole("link", { name: "Export" }).getAttribute("href")).toBe("/api/duplicates/export"));
  });

  it("starts a search from a page that never ran one", async () => {
    const server = serve(0, { run: null, state: "idle" });
    render(<DuplicatesPage externalUrl={null} />);
    await waitFor(() => expect(screen.getByTestId("duplicates-empty").textContent).toContain("Press Find pairs"));
    fireEvent.click(screen.getByRole("button", { name: "Find pairs" }));
    await waitFor(() => expect(screen.getByTestId("duplicates-empty").textContent).toContain("The first one appears here as soon as it is queued."));
    expect(server.posts.map((post) => post.path)).toEqual(["/api/duplicates/find"]);
    expect(screen.getByRole("button", { name: "Stop search" })).toBeTruthy();
  });

  it("shows why a search failed, and the pairs it could not compare", async () => {
    serve(0, { state: "failed", error: "The database role has no SELECT on smart_search, which finding duplicates reads", skipped: { "undecodable preview": 2 } });
    render(<DuplicatesPage externalUrl={null} />);
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("no SELECT on smart_search"));
    expect(screen.getByTestId("duplicates-skipped").textContent).toBe("Pairs not compared: 2 (undecodable preview)");
  });
});

const card = (n: number) => document.querySelector<HTMLElement>(`[data-card="${keyOf(n)}"]`)!;
const cardKeys = () => [...document.querySelectorAll<HTMLElement>("[data-card]")].map((element) => element.dataset.card);
const focused = () => (document.activeElement as HTMLElement).dataset.card;
const type = (key: string, extra: KeyboardEventInit = {}) => fireEvent.keyDown(document.activeElement ?? document.body, { key, ...extra });
const inCard = (n: number, name: RegExp) => within(card(n)).getByRole("button", { name });
const cardText = (n: number) => within(card(n)).getByTestId("card-status").textContent;
const layout = (name: string) => fireEvent.click(screen.getByRole("radio", { name }));
const VERDICT = /signature|alignment|cropped|control|score|engine:|kind:|unsure/i;

// Holds the next save until it is released.
function hold(server: Server): () => Promise<void> {
  let release = () => {};
  server.gate = new Promise((resolve) => (release = () => resolve()));
  return async () => {
    server.gate = null;
    await act(async () => release());
  };
}

async function grid(pairs: number, patch: Partial<DuplicatesDocument> = {}, pictures = true): Promise<Server> {
  window.localStorage.setItem("immichmerge.duplicatesLayout", "grid");
  const server = serve(pairs, patch);
  render(<DuplicatesPage externalUrl={null} />);
  await waitFor(() => expect(cardKeys()).toHaveLength(Math.min(pairs, 20)));
  await waitFor(() => expect(focused()).toBe(keyOf(1)));
  if (pictures) load();
  return server;
}

const posted = (server: Server) => server.posts.filter((post) => post.path === "/api/duplicates/answers").map((post) => [post.body.first, post.body.answer]);

describe("Duplicates grid", () => {
  it("is off until chosen, keeps the choice and the card size, and says how to ask in both layouts", async () => {
    serve(2);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    expect(screen.getByRole("radio", { name: "One at a time" }).getAttribute("aria-checked")).toBe("true");
    expect(screen.getByTestId("answer-bar").textContent).toContain("Same shot, even if edited?");
    layout("Grid");
    await waitFor(() => expect(cardKeys()).toEqual([keyOf(1), keyOf(2)]));
    expect(screen.getByTestId("grid-bar").textContent).toContain("Same shot, even if edited?");
    expect(window.localStorage.getItem("immichmerge.duplicatesLayout")).toBe("grid");
    expect(screen.getByRole("radio", { name: "Medium cards" }).getAttribute("aria-checked")).toBe("true");
    fireEvent.click(screen.getByRole("radio", { name: "Small cards" }));
    expect(window.localStorage.getItem("immichmerge.duplicatesCardSize")).toBe("small");
    expect(screen.queryByRole("button", { name: /all/i })).toBeNull();
  });

  it("sends each fast answer to its own pair, over slow and failed saves", async () => {
    const server = await grid(4);
    server.failing = new Set([pair(2).first]);
    const release = hold(server);
    type("s");
    expect(focused()).toBe(keyOf(2));
    type("d");
    expect(focused()).toBe(keyOf(3));
    type("k");
    type("s");
    // No card is left to go to.
    expect(focused()).toBe(keyOf(4));
    expect(posted(server)).toEqual([[pair(1).first, "same"]]);
    for (const n of [1, 2, 3, 4]) expect(cardText(n)).toContain("Saving the answer");
    // A reload now would lose answers still on their way.
    expect(window.dispatchEvent(new Event("beforeunload", { cancelable: true }))).toBe(false);
    type("d");
    expect(cardText(4)).toContain("Not taken: this pair's answer is still being saved.");
    await release();
    await waitFor(() => expect(cardText(4)).toContain("Answer: Same"));
    expect(posted(server)).toEqual([
      [pair(1).first, "same"],
      [pair(2).first, "different"],
      [pair(3).first, "skip"],
      [pair(4).first, "same"],
    ]);
    expect(cardText(1)).toContain("Answer: Same");
    expect(cardText(2)).toBe("Saving the answer failed: the disk is full");
    expect(cardText(3)).toBe("Answer: Skipped");
    expect(inCard(2, /^Different/).getAttribute("aria-pressed")).toBeNull();
    expect(screen.getByTestId("unsaved").textContent).toContain(`Photos ${pair(2).first.slice(-6)} and ${pair(2).second.slice(-6)}: Saving the answer failed`);
    expect(cardKeys()).toEqual([1, 2, 3, 4].map(keyOf));
    server.failing = new Set();
    fireEvent.click(inCard(2, /^Different/));
    await waitFor(() => expect(cardText(2)).toContain("Answer: Different"));
    expect(screen.queryByTestId("unsaved")).toBeNull();
    expect(window.dispatchEvent(new Event("beforeunload", { cancelable: true }))).toBe(true);
  });

  it("asks before no reload from the moment the last answer shows", async () => {
    await grid(1);
    const asked: boolean[] = [];
    const observer = new MutationObserver(() => {
      if (cardText(1)?.includes("Answer: Same")) asked.push(!window.dispatchEvent(new Event("beforeunload", { cancelable: true })));
    });
    observer.observe(document.body, { subtree: true, childList: true, characterData: true });
    type("s");
    await waitFor(() => expect(asked.length).toBeGreaterThan(0));
    observer.disconnect();
    expect(asked[0]).toBe(false);
  });

  it("holds nothing of the tool's verdict before an answer", async () => {
    await grid(3);
    const page = () => screen.getByTestId("duplicates-page").innerHTML;
    expect(page()).not.toMatch(VERDICT);
    type("s");
    await waitFor(() => expect(cardText(1)).toContain("Answer: Same"));
    expect(cardText(1)).toContain("The result shows once all the pairs in the grid are answered.");
    // No text, title, or name anywhere holds it.
    expect(page()).not.toMatch(VERDICT);
    type("d");
    await waitFor(() => expect(cardText(2)).toContain("Answer: Different"));
    expect(page()).not.toMatch(VERDICT);
    type("k");
    await waitFor(() => expect(cardText(1)).toContain("alignment engine: same, score 0.93"));
    expect(cardText(2)).toContain("kind control");
    expect(cardText(3)).toBe("Answer: Skipped");
  });

  it("drops the notice about the pictures once both have loaded", async () => {
    await grid(2, {}, false);
    type("s");
    fireEvent.load(within(card(1)).getByRole("img", { name: "Photo A of the pair" }));
    expect(cardText(1)).toContain("Not taken");
    fireEvent.load(within(card(1)).getByRole("img", { name: "Photo B of the pair" }));
    expect(cardText(1)).not.toContain("Not taken");
  });

  it("waits for both pictures, says so, and takes a skip without them", async () => {
    const server = await grid(2, {}, false);
    fireEvent.load(within(card(1)).getByRole("img", { name: "Photo A of the pair" }));
    type("s");
    expect(cardText(1)).toBe("Not taken: wait for both pictures to load.");
    expect(inCard(1, /^Same/).getAttribute("aria-disabled")).toBe("true");
    fireEvent.error(within(card(1)).getByRole("img", { name: "Photo B of the pair" }));
    expect(within(card(1)).getByRole("alert").textContent).toBe("This picture could not be loaded. Skip the pair.");
    type("d");
    expect(server.posts).toEqual([]);
    type("k");
    await waitFor(() => expect(posted(server)).toEqual([[pair(1).first, "skip"]]));
  });

  it("changes an answer with the export warning, and sends the stored one no more", async () => {
    const server = await grid(2);
    type("s");
    await waitFor(() => expect(cardText(1)).toContain("Changing this answer leaves the pair out of the export."));
    fireEvent.click(inCard(1, /^Same/));
    fireEvent.click(inCard(1, /^Different/), { detail: 1 });
    await waitFor(() => expect(cardText(1)).toContain("This answer was changed, so the pair is left out of the export."));
    expect(focused()).toBe(keyOf(1));
    expect(posted(server).map(([, answer]) => answer)).toEqual(["same", "different"]);
  });

  it("moves the focus by arrows over the columns, and does nothing for a key outside a card", async () => {
    vi.stubGlobal("ResizeObserver", sizedObserver(() => ({ width: 1900, height: 600 })));
    const server = await grid(5);
    type("ArrowRight");
    expect(focused()).toBe(keyOf(2));
    type("ArrowDown");
    expect(focused()).toBe(keyOf(5));
    type("ArrowUp");
    expect(focused()).toBe(keyOf(2));
    act(() => (document.activeElement as HTMLElement).blur());
    press("s");
    expect(screen.getByTestId("grid-hint").textContent).toContain("No card has the focus");
    expect(server.posts).toEqual([]);
    press("ArrowLeft");
    expect(focused()).toBe(keyOf(2));
    expect(screen.getByTestId("grid-hint").textContent).toBe("");
    type("s", { repeat: true });
    expect(server.posts).toEqual([]);
  });

  it("answers no card that a scroll took out of view", async () => {
    const server = await grid(3);
    const box = (top: number) => ({ top, bottom: top + 100, height: 100 }) as DOMRect;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      return this.dataset.testid === "duplicate-grid" ? box(0) : box(-90);
    });
    type("s");
    expect(screen.getByTestId("grid-hint").textContent).toContain("out of view");
    expect(server.posts).toEqual([]);
    vi.restoreAllMocks();
  });

  it("opens a pair by Z or a press on a photo, and comes back to its card", async () => {
    await grid(3);
    type("ArrowDown");
    type("z");
    await shows(2);
    expect(window.localStorage.getItem("immichmerge.duplicatesLayout")).toBe("grid");
    press("s");
    await shows(1);
    press("Escape");
    await waitFor(() => expect(focused()).toBe(keyOf(2)));
    expect(cardText(2)).toContain("Answer: Same");
    load();
    fireEvent.click(within(card(3)).getByRole("button", { name: "Open Photo B in One at a time" }));
    await shows(3);
    fireEvent.click(button("Back to the grid"));
    await waitFor(() => expect(focused()).toBe(keyOf(3)));
  });

  it("takes no press from the second click of a double click that opened a pair", async () => {
    const server = await grid(2);
    fireEvent.click(within(card(1)).getByRole("button", { name: "Open Photo A in One at a time" }), { detail: 1 });
    await shows(1);
    fireEvent.click(button("SameS"), { detail: 2 });
    expect(server.posts).toEqual([]);
    fireEvent.click(button("SameS"), { detail: 1 });
    await waitFor(() => expect(posted(server)).toEqual([[pair(1).first, "same"]]));
  });

  it("keeps the pair in focus, the passed pairs, and the answers over a change of layout", async () => {
    const server = serve(4);
    server.failing = new Set([pair(3).first]);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("ArrowRight");
    await shows(2);
    press("s");
    await shows(3);
    press("d");
    await waitFor(() => expect(screen.getByTestId("answer-error")).toBeTruthy());
    layout("Grid");
    await waitFor(() => expect(focused()).toBe(keyOf(3)));
    load();
    // A pair answered before the grid ever showed waits no longer, so it has no card.
    expect([...cardKeys()].sort()).toEqual([1, 3, 4].map(keyOf).sort());
    expect(cardText(3)).toBe("Saving the answer failed: the disk is full");
    expect(cardText(1)).toBe("");
    type("d");
    await waitFor(() => expect(cardText(3)).toBe("Saving the answer failed: the disk is full"));
    act(() => card(1).focus());
    type("d");
    await waitFor(() => expect(cardText(1)).toContain("Answer: Different"));
    act(() => card(1).focus());
    layout("One at a time");
    await shows(1);
    expect(line("own-answer")).toContain("This pair's answer: Different");
    // The trail keeps the passed pair in its place, before the one answered after it.
    press("ArrowRight");
    await shows(2);
    expect(line("own-answer")).toContain("This pair's answer: Same");
    expect(screen.getByTestId("unsaved").textContent).toContain(pair(3).first.slice(-6));
    server.failing = new Set();
    fireEvent.click(button("Show that pair"));
    await shows(3);
    press("s");
    await waitFor(() => expect(screen.queryByTestId("unsaved")).toBeNull());
    await waitFor(() => expect(strip()).toContain("Last answer: Same"));
  });

  it("leaves the pair on screen when a save from the grid is answered in One at a time", async () => {
    const server = await grid(3);
    const release = hold(server);
    type("s");
    act(() => card(1).focus());
    layout("One at a time");
    await shows(1);
    expect(screen.getByTestId("grid-saving").textContent).toContain("no press is taken here");
    press("d");
    expect(posted(server)).toHaveLength(1);
    await release();
    expect(screen.queryByTestId("grid-saving")).toBeNull();
    await waitFor(() => expect(line("own-answer")).toContain("This pair's answer: Same"));
    expect(shownPair()).toBe(keyOf(1));
  });

  it("adds what a running search finds at the end, and never moves a card", async () => {
    const server = await grid(3, { state: "running" });
    server.queue.unshift(pair(9));
    type("s");
    await waitFor(() => expect(cardKeys()).toEqual([1, 2, 3, 9].map(keyOf)));
  });

  it("marks a pair that is no longer proposed, and lets it leave at Show more pairs", async () => {
    const server = await grid(3);
    server.unknown = new Set([pair(1).first]);
    type("s");
    await waitFor(() => expect(cardText(1)).toBe("That pair is no longer proposed, so nothing was saved."));
    expect(cardKeys()).toEqual([1, 2, 3].map(keyOf));
    expect(inCard(1, /^Skip/).getAttribute("aria-disabled")).toBe("true");
    expect(screen.getByTestId("unsaved").textContent).toContain(pair(1).second.slice(-6));
    fireEvent.click(button("Show more pairs"));
    await waitFor(() => expect(cardKeys()).toEqual([2, 3].map(keyOf)));
    expect(screen.queryByTestId("unsaved")).toBeNull();
    expect(focused()).toBe(keyOf(2));
  });

  it("shows the next pairs on request only, and ends on an empty queue", async () => {
    const server = await grid(22);
    expect(disabled("Show more pairs")).toBe("true");
    type("s");
    type("d");
    await waitFor(() => expect(cardText(2)).toContain("Answer: Different"));
    await waitFor(() => expect(screen.getByTestId("count-waiting").textContent).toBe("20"));
    expect(cardKeys()).toHaveLength(20);
    fireEvent.click(button("Show more pairs"));
    await waitFor(() => expect(cardKeys()).toEqual(Array.from({ length: 20 }, (_, index) => keyOf(index + 3))));
    expect(server.posts).toHaveLength(2);
  });

  it("says every pair is answered once the last cards are cleared", async () => {
    await grid(1);
    type("s");
    await waitFor(() => expect(cardText(1)).toContain("Answer: Same"));
    fireEvent.click(button("Show more pairs"));
    await waitFor(() => expect(screen.getByTestId("duplicates-empty").textContent).toContain("Every proposed pair is answered"));
    expect(button("Find more pairs")).toBeTruthy();
  });

  it("says why an empty grid has no card", async () => {
    window.localStorage.setItem("immichmerge.duplicatesLayout", "grid");
    serve(0, { run: null, state: "idle" });
    render(<DuplicatesPage externalUrl={null} />);
    await waitFor(() => expect(screen.getByTestId("duplicates-empty").textContent).toContain("Press Find pairs"));
  });

  it("lists how to answer in the keys of both layouts", async () => {
    await grid(1);
    type("?");
    const dialog = screen.getByRole("dialog", { name: "Keyboard shortcuts" });
    expect(dialog.textContent).toContain("Open the focused card's pair");
    expect(dialog.textContent).toContain("One press of the shutter");
    expect(dialog.textContent).toContain("Two presses of the shutter");
    press("Escape");
    await waitFor(() => expect(focused()).toBe(keyOf(1)));
  });

  it("keeps the answers on their way over a visit to another page, and tells what was not stored", async () => {
    window.localStorage.setItem("immichmerge.duplicatesLayout", "grid");
    const server = serve(3);
    server.failing = new Set([pair(2).first]);
    render(<Visit />);
    await waitFor(() => expect(focused()).toBe(keyOf(1)));
    load();
    const release = hold(server);
    type("s");
    type("s");
    fireEvent.click(button("leave"));
    await release();
    await waitFor(() => expect(posted(server)).toHaveLength(2));
    fireEvent.click(button("leave"));
    await waitFor(() => expect(cardText(2)).toBe("Saving the answer failed: the disk is full"));
    expect(cardText(1)).toContain("Answer: Same");
  });
});

describe("Duplicates saves that are not answered", () => {
  const wait = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
  const UNKNOWN = "Not known to be saved: the server did not answer. Press an answer again.";

  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  // The first save gets no answer until released, and later ones are answered at once.
  async function stuck(pairs: number, choice: string) {
    const server = await grid(pairs);
    const release = hold(server);
    type(choice);
    server.gate = null;
    return { server, release };
  }

  it("gives a save up after 15 seconds, names the pair, and goes on to the next one", async () => {
    const { server } = await stuck(3, "s");
    type("d");
    await wait(14_000);
    expect(posted(server)).toEqual([[pair(1).first, "same"]]);
    await wait(1_500);
    await waitFor(() => expect(cardText(2)).toContain("Answer: Different"));
    expect(cardText(1)).toBe(UNKNOWN);
    expect(screen.getByTestId("unsaved").textContent).toContain(`Photos ${pair(1).first.slice(-6)} and ${pair(1).second.slice(-6)}: ${UNKNOWN}`);
    expect(window.dispatchEvent(new Event("beforeunload", { cancelable: true }))).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Show more pairs" }));
    expect(cardKeys()).toEqual([1, 3].map(keyOf));
  });

  it("completes the card from a late answer", async () => {
    const { release } = await stuck(2, "s");
    await wait(16_000);
    await release();
    await waitFor(() => expect(cardText(1)).toContain("Answer: Same"));
    expect(cardText(1)).toContain("Changing this answer leaves the pair out of the export.");
    expect(screen.queryByTestId("unsaved")).toBeNull();
  });

  it("takes the stored result of the same answer pressed again, and keeps it over the older late one", async () => {
    const { server, release } = await stuck(2, "s");
    await wait(16_000);
    fireEvent.click(inCard(1, /^Same/));
    await waitFor(() => expect(cardText(1)).toContain("Answer: Same"));
    expect(cardText(1)).not.toContain("left out");
    expect(cardText(1)).not.toContain("may be left out");
    await release();
    expect(cardText(1)).toContain("Changing this answer leaves the pair out of the export.");
    expect(posted(server).map(([, answer]) => answer)).toEqual(["same", "same"]);
  });

  it("says the pair may be left out until the older save replies, and sends nothing again", async () => {
    const { server, release } = await stuck(2, "s");
    await wait(16_000);
    fireEvent.click(inCard(1, /^Different/));
    await waitFor(() => expect(cardText(1)).toContain("An earlier answer may have been stored, so the pair may be left out of the export."));
    await release();
    await waitFor(() => expect(cardText(1)).toContain("Changing this answer leaves the pair out of the export."));
    expect(cardText(1)).toContain("Answer: Different");
    expect(posted(server).map(([, answer]) => answer)).toEqual(["same", "different"]);
  });

  it("sends the answer a card already shows again, after a later one was given up on", async () => {
    const server = await grid(2);
    type("s");
    await waitFor(() => expect(cardText(1)).toContain("Answer: Same"));
    const release = hold(server);
    fireEvent.click(inCard(1, /^Different/));
    server.gate = null;
    await wait(16_000);
    fireEvent.click(inCard(1, /^Same/));
    await waitFor(() => expect(posted(server).map(([, answer]) => answer)).toEqual(["same", "different", "same"]));
    await waitFor(() => expect(cardText(1)).toContain("may be left out"));
    await release();
    await waitFor(() => expect(cardText(1)).not.toContain("may be left out"));
    fireEvent.click(inCard(1, /^Same/));
    expect(posted(server)).toHaveLength(3);
  });

  it("stays on the pair in One at a time, and shows it may be left out after another answer", async () => {
    const server = serve(2);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    const release = hold(server);
    press("s");
    server.gate = null;
    await wait(16_000);
    expect(shownPair()).toBe(keyOf(1));
    expect(line("answer-error")).toBe(UNKNOWN);
    press("d");
    await shows(2);
    press("b");
    await waitFor(() => expect(line("revisit-note")).toBe("An earlier answer may have been stored, so the pair may be left out of the export."));
    await release();
    await waitFor(() => expect(line("revisit-note")).toContain("Changing this answer keeps the new one"));
  });
});

describe("Duplicates grid under a header that changes height", () => {
  const watched = new Map<Element, ResizeObserverCallback>();
  class Observer {
    private readonly callback: ResizeObserverCallback;
    constructor(callback: ResizeObserverCallback) {
      this.callback = callback;
    }
    observe(element: Element): void {
      watched.set(element, this.callback);
      this.callback([{ contentRect: { width: 1300, height: 600 } } as ResizeObserverEntry], this as unknown as ResizeObserver);
    }
    unobserve(): void {}
    disconnect(): void {}
  }

  async function shifting() {
    vi.stubGlobal("ResizeObserver", Observer as unknown as typeof ResizeObserver);
    const server = await grid(4);
    const scroller = screen.getByTestId("duplicate-grid");
    const header = scroller.parentElement!.firstElementChild as HTMLElement;
    let top = 0;
    let height = 100;
    Object.defineProperty(scroller, "scrollTop", { configurable: true, get: () => top, set: (value: number) => (top = Math.max(0, value)) });
    Object.defineProperty(header, "offsetHeight", { configurable: true, get: () => height });
    const resize = (to: number) => {
      height = to;
      act(() => watched.get(header)!([], {} as ResizeObserver));
    };
    return { server, scroller, resize };
  }

  it("scrolls by the change, so the cards stay where they are", async () => {
    const { server, scroller, resize } = await shifting();
    resize(100);
    scroller.scrollTop = 200;
    resize(120);
    expect(scroller.scrollTop).toBe(220);
    resize(100);
    expect(scroller.scrollTop).toBe(200);
    fireEvent.click(inCard(1, /^Same/), { detail: 1 });
    await waitFor(() => expect(posted(server)).toHaveLength(1));
  });

  it("takes no pointer press on a card for 600 ms where no scroll makes up for it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { server, scroller, resize } = await shifting();
      resize(100);
      scroller.scrollTop = 0;
      resize(60);
      fireEvent.click(inCard(1, /^Same/), { detail: 1 });
      fireEvent.click(within(card(1)).getByRole("button", { name: "Open Photo A in One at a time" }), { detail: 1 });
      expect(screen.getByTestId("grid-hint").textContent).toContain("The cards had just moved");
      expect(cardKeys()).toHaveLength(4);
      expect(posted(server)).toEqual([]);
      // A key answers the card in focus, which a move does not change.
      type("d");
      await waitFor(() => expect(posted(server)).toEqual([[pair(1).first, "different"]]));
      await act(() => vi.advanceTimersByTimeAsync(600));
      fireEvent.click(inCard(2, /^Same/), { detail: 1 });
      await waitFor(() => expect(posted(server)).toHaveLength(2));
    } finally {
      vi.useRealTimers();
    }
  });
});

// The server as `answer_duplicate_pair` stores, with the handling and the reply of each request left to the test.
describe("two saves of one pair, answered in any order", () => {
  type Stored = { answer: DuplicateChoice; revised: boolean } | null;
  type Body = { first: string; second: string; answer: DuplicateChoice; page: string; press: number };
  interface Request {
    answer: DuplicateChoice;
    handle: () => void;
    reply: () => Promise<void>;
    refuse: () => Promise<void>;
    drop: () => Promise<void>;
    garble: () => Promise<void>;
    respond: (status: number, body: unknown, headers?: Record<string, string>) => Promise<void>;
  }
  const wait = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  async function model(layout: "grid" | "single" = "grid") {
    window.localStorage.setItem("immichmerge.duplicatesLayout", layout);
    serve(2);
    const rest = globalThis.fetch;
    const requests: Request[] = [];
    const server = { stored: null as Stored, newest: 0 };
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (init?.method !== "POST" || !url.startsWith("/api/duplicates/answers")) return rest(url, init);
      const { first, second, answer, press } = JSON.parse(String(init.body)) as Body;
      let held: unknown = null;
      return new Promise((resolve, reject) => {
        init.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
        const send = async (status: number, body: unknown, headers?: Record<string, string>) => {
          await act(async () => resolve((await reply(status, body, headers)) as Response));
        };
        const handle = () => {
          const old = press < server.newest;
          const before = server.stored;
          if (!old) {
            server.stored = { answer, revised: before !== null && (before.revised || (before.answer !== "skip" && before.answer !== answer)) };
            server.newest = press;
          }
          const kept = server.stored!.answer;
          held = { first, second, answer: kept, category: kept === "skip" ? null : "control", verdicts: kept === "skip" ? null : { signature: { outcome: "same", score: 0.9 } }, superseded_by: old ? server.newest : null };
        };
        requests.push({
          answer,
          handle,
          reply: () => send(200, held),
          refuse: () => send(500, { detail: "the disk is full" }),
          respond: send,
          garble: async () => {
            await act(async () => resolve(new Response("<html>Sign in</html>", { status: 200 })));
          },
          drop: async () => {
            await act(async () => reject(new TypeError("Failed to fetch")));
          },
        });
      });
    });
    render(<DuplicatesPage externalUrl={null} />);
    if (layout === "grid") await waitFor(() => expect(cardKeys()).toHaveLength(2));
    else await shows(1);
    load();
    return { server, requests };
  }

  const NAMES: Record<string, DuplicateChoice> = { Same: "same", Different: "different", Skipped: "skip" };
  const button = (choice: DuplicateChoice) => inCard(1, new RegExp(`^${choice.charAt(0).toUpperCase()}${choice.slice(1)}`));
  const shownAnswer = () => NAMES[/Answer: (Same|Different|Skipped)/.exec(cardText(1) ?? "")?.[1] ?? ""] ?? null;
  const warning = () => {
    const text = cardText(1) ?? "";
    if (text.includes("not known")) return "not known";
    if (text.includes("may be left out")) return "may be left out";
    if (text.includes("was changed")) return "changed";
    return "none";
  };

  // A is given up on and B pressed. `H` is the server handling one, `R` its reply, `|` the press of B.
  const ORDERS = [
    "HA RA | HB RB",
    "HA | RA HB RB",
    "| HA RA HB RB",
    "| HA HB RA RB",
    "| HA HB RB RA",
    "| HB HA RA RB",
    "| HB HA RB RA",
    "| HB RB HA RA",
    "| HA HB RB",
    "| HB HA RB",
    "| HB RB HA",
  ];
  const CHOSEN: DuplicateChoice[] = ["same", "different", "skip"];
  const cases = CHOSEN.flatMap((a) => CHOSEN.flatMap((b) => ORDERS.map((order) => [a, b, order] as const)));

  it.each(cases)("%s then %s, as %s", async (a, b, order) => {
    const { server, requests } = await model();
    fireEvent.click(button(a));
    await wait(15_500);
    for (const step of order.split(" ")) {
      if (step === "|") {
        fireEvent.click(button(b));
        continue;
      }
      const request = step.endsWith("A") ? requests[0] : requests[1];
      // The same answer as the card already shows is not sent.
      if (request === undefined) continue;
      if (step.startsWith("H")) request.handle();
      else await request.reply();
    }
    await wait(10);
    const stored = server.stored!;
    const row = `${a} | ${b} | ${order} | ${stored.answer}${stored.revised ? " revised" : ""} | ${shownAnswer()} | ${warning()}`;
    expect(requests.length, row).toBeLessThanOrEqual(2);
    expect(stored.answer, row).toBe(b);
    expect(shownAnswer(), row).toBe(b);
    if (requests.length === 1 || order.includes("RA")) expect(warning(), row).toBe(stored.revised ? "changed" : "none");
    else expect(warning(), row).toBe(a !== "skip" && a !== b ? "may be left out" : "none");
  });

  it("says beside a newer failure that the older answer may have been stored", async () => {
    const { requests } = await model();
    fireEvent.click(button("same"));
    await wait(15_500);
    fireEvent.click(button("different"));
    await requests[1].refuse();
    expect(cardText(1)).toBe("Saving the answer failed: the disk is full. An earlier answer may have been stored.");
    expect(screen.getByTestId("unsaved").textContent).toContain("An earlier answer may have been stored.");
  });

  // Three presses of one pair, with A given up on. `F` is a refusal, which stores nothing.
  const THREE = [
    "|B HB RB |C HA RA HC RC",
    "|B HB RB |C HC HA RA RC",
    "|B HB RB |C HA HC RC RA",
    "|B HB RB |C HC RC HA RA",
    "|B HA HB RB |C RA HC RC",
    "|B HB HA RB |C RA HC RC",
    "|B HA RA HB RB |C HC RC",
    "|B HB HA RA RB |C HC RC",
  ];
  const failed = (order: string, name: string) => (name === "-" ? order : order.replace(new RegExp(`H${name} `, "g"), "").replace(new RegExp(` H${name}$`), "").replace(`R${name}`, `F${name}`));
  const threes = CHOSEN.flatMap((a) => CHOSEN.flatMap((b) => CHOSEN.flatMap((c) => THREE.flatMap((order) => ["-", "A", "B", "C"].map((name) => [a, b, c, failed(order, name)] as const)))));

  // `D` is a lost connection: after the server stored the save, or without the server getting it.
  const stored = (order: string, name: string) => order.replace(`R${name}`, `D${name}`);
  const never = (order: string, name: string) => failed(order, name).replace(`F${name}`, `D${name}`);
  const LOSSES = [
    ["stored before the reply to the first", "A", stored, true],
    ["never received, of the first", "A", never, true],
    ["stored before the reply to a first given up on", "A", stored, false],
    ["never received, of a first given up on", "A", never, false],
    ["stored before the reply to the second", "B", stored, false],
    ["never received, of the second", "B", never, false],
    ["stored before the reply to the third", "C", stored, false],
    ["never received, of the third", "C", never, false],
  ] as const;
  const presses = CHOSEN.flatMap((a) => CHOSEN.flatMap((b) => CHOSEN.flatMap((c) => THREE.map((order) => [a, b, c, order] as const))));

  // The card says so wherever it differs from the server, and one press of the answer it shows brings them together.
  async function threePresses(runs: (readonly [DuplicateChoice, DuplicateChoice, DuplicateChoice, string])[], early: boolean, strict: boolean) {
    const wrong: string[] = [];
    for (const [a, b, c, order] of runs) {
      const { server, requests } = await model();
      const named = new Map<string, Request>();
      const tap = (name: string, choice: DuplicateChoice) => {
        const before = requests.length;
        fireEvent.click(button(choice));
        if (requests.length > before) named.set(name, requests[before]);
      };
      const act = async (step: string) => {
        const request = named.get(step.slice(1));
        if (request === undefined) return;
        if (step.startsWith("H")) request.handle();
        else if (step.startsWith("F")) await request.refuse();
        else if (step.startsWith("D")) await request.drop();
        else await request.reply();
      };
      tap("A", a);
      // A loss within the 15 seconds comes before the first is given up on.
      const steps = order.split(" ");
      if (early) {
        for (const step of steps.filter((item) => item === "HA" || item === "DA")) await act(step);
      }
      await wait(15_500);
      for (const step of early ? steps.filter((item) => item !== "HA" && item !== "DA") : steps) {
        if (step.startsWith("|")) {
          tap(step.slice(1), step === "|B" ? b : c);
          continue;
        }
        await act(step);
      }
      await wait(10);
      if (requests.length !== named.size) wrong.push(`sent again: ${a} ${b} ${c} ${order}`);
      const silent = () => {
        const text = cardText(1) ?? "";
        const told = text.includes("failed") || text.includes("Not known") || warning() !== "none";
        const differs = (server.stored?.answer ?? null) !== shownAnswer() || (server.stored?.revised === true && server.stored.answer !== "skip");
        return differs && !told;
      };
      const row = () => `${a} ${b} ${c} ${order}: ${server.stored?.answer} ${server.stored?.revised} | ${cardText(1)}`;
      if (silent() || (strict && ((server.stored?.answer ?? null) !== shownAnswer() || warning() === "not known"))) wrong.push(row());
      const shown = shownAnswer();
      if (shown !== null) {
        const before = requests.length;
        fireEvent.click(button(shown));
        if (requests.length > before) await answered(requests[before]);
        await wait(10);
        if (server.stored?.answer !== shown || shownAnswer() !== shown || silent()) wrong.push(`pressed again: ${row()}`);
      }
      cleanup();
      vi.unstubAllGlobals();
      vi.stubGlobal("ResizeObserver", sizedObserver(() => ({ width: 400, height: 300 })));
      window.localStorage.clear();
    }
    expect(wrong).toEqual([]);
  }

  it("ends with the card showing what is stored, over three presses with a refusal at any place", { timeout: 120_000 }, async () => {
    await threePresses(threes, false, true);
  });

  it.each(LOSSES)("tells what may differ, over three presses with a save %s", { timeout: 120_000 }, async (_how, name, lose, early) => {
    await threePresses(
      presses.map(([a, b, c, order]) => [a, b, c, lose(order, name)] as const),
      early,
      false,
    );
  });

  it.each(["grid", "single"] as const)("takes a lost connection as a save with no reply, in %s", async (layout) => {
    const { server, requests } = await model(layout);
    const same = () => (layout === "grid" ? fireEvent.click(button("same")) : type("s"));
    same();
    requests[0].handle();
    await requests[0].drop();
    const page = () => screen.getByTestId("duplicates-page").textContent;
    expect(page()).toContain("Not known to be saved");
    expect(page()).not.toContain("failed");
    expect(asks()).toBe(false);
    same();
    expect(requests).toHaveLength(2);
    await answered(requests[1]);
    expect(server.stored).toEqual({ answer: "same", revised: false });
    expect(page()).not.toContain("Not known to be saved");
  });

  const REFUSED = { detail: "no key is configured" };

  const between = (status: number) => `Not known to be saved: something between this page and the tool answered HTTP ${status}. Press an answer again.`;

  it.each([401, 403, 404, 409, 500, 502, 503, 504])("names a proxy's %d as a save that is not known, and the app's own as a refusal", async (status) => {
    const { requests } = await model();
    fireEvent.click(button("same"));
    await requests[0].respond(status, "Bad gateway", {});
    expect(cardText(1)).toBe(between(status));
    fireEvent.click(button("same"));
    await requests[1].respond(status, REFUSED, {});
    expect(cardText(1)).toBe(between(status));
    fireEvent.click(button("same"));
    await requests[2].respond(status, REFUSED);
    expect(cardText(1)).toContain(status === 404 ? "no longer proposed" : "Saving the answer failed: no key is configured");
  });

  it("says that the server did not answer where the connection is lost", async () => {
    const { requests } = await model();
    fireEvent.click(button("same"));
    await requests[0].drop();
    expect(cardText(1)).toBe("Not known to be saved: the server did not answer. Press an answer again.");
  });

  it.each(["HTML", "JSON"])("names the status of a proxy's %s page that comes with a 200", async (kind) => {
    const { server, requests } = await model();
    fireEvent.click(button("same"));
    if (kind === "HTML") await requests[0].garble();
    else await requests[0].respond(200, { first: pair(1).first, second: pair(1).second, answer: "same", category: "resized", verdicts: null, superseded_by: null }, {});
    expect(server.stored).toBeNull();
    expect(cardText(1)).toBe(between(200));
  });

  it("names the status of a proxy's error that comes after the save was given up", async () => {
    const { requests } = await model();
    fireEvent.click(button("same"));
    await wait(15_500);
    expect(cardText(1)).toBe("Not known to be saved: the server did not answer. Press an answer again.");
    await requests[0].respond(504, "Gateway timeout", {});
    expect(cardText(1)).toBe(between(504));
  });

  it.each(["grid", "single"] as const)("sends the shown answer again after a proxy's error with a detail, in %s", async (layout) => {
    const { server, requests } = await model(layout);
    const tap = (key: string, choice: DuplicateChoice) => (layout === "grid" ? fireEvent.click(button(choice)) : type(key));
    tap("k", "skip");
    await answered(requests[0]);
    if (layout === "single") {
      await shows(2);
      type("b");
      await shows(1);
    }
    tap("s", "same");
    requests[1].handle();
    await requests[1].respond(504, { detail: "upstream timed out" }, {});
    expect(server.stored?.answer).toBe("same");
    tap("k", "skip");
    expect(requests).toHaveLength(3);
    await answered(requests[2]);
    expect(server.stored).toEqual({ answer: "skip", revised: true });
  });

  it("sends a repeat of the stored answer without waiting for the pictures, on a card and in One at a time", async () => {
    const { requests } = await model();
    fireEvent.click(button("same"));
    await answered(requests[0]);
    fireEvent.click(button("different"));
    await requests[1].drop();
    layout("One at a time");
    layout("Grid");
    // A click by pointer keeps the focus on its card, which One at a time then opens.
    fireEvent.click(button("same"), { detail: 1 });
    expect(requests).toHaveLength(3);
    await requests[2].drop();
    layout("One at a time");
    await shows(1);
    type("d");
    await requests[3].drop();
    // A change of layout and back leaves the pictures unloaded.
    layout("Grid");
    layout("One at a time");
    expect(shownPair()).toBe(keyOf(1));
    expect(requests).toHaveLength(4);
    type("s");
    expect(requests).toHaveLength(5);
  });

  it.each([["same"], ["different"]] as const)("drops the notice of a second press of %s when the save ends", async (second) => {
    const { requests } = await model();
    fireEvent.click(button("same"));
    fireEvent.click(button(second));
    expect(cardText(1)).toContain("still being saved");
    await answered(requests[0]);
    expect(cardText(1)).not.toContain("still being saved");
  });

  it.each(["before", "after"])("sends nothing again for an older answer handled %s the newer one", async (when) => {
    const { server, requests } = await model();
    fireEvent.click(button("same"));
    await wait(15_500);
    fireEvent.click(button("skip"));
    if (when === "before") requests[0].handle();
    await answered(requests[1]);
    if (when === "after") requests[0].handle();
    await requests[0].reply();
    expect(requests).toHaveLength(2);
    expect(server.stored).toEqual({ answer: "skip", revised: when === "before" });
    expect(shownAnswer()).toBe("skip");
    expect(warning()).toBe(when === "before" ? "changed" : "none");
    expect(screen.queryByTestId("unsaved")).toBeNull();
    // What the server holds is known, so the same answer needs no other request.
    fireEvent.click(button("skip"));
    expect(requests).toHaveLength(2);
  });

  it.each(["given up on", "lost", "refused"])("sends the shown answer again unless the later one, %s, is known not to be stored", async (how) => {
    const { server, requests } = await model();
    fireEvent.click(button("skip"));
    await answered(requests[0]);
    fireEvent.click(button("same"));
    if (how === "given up on") await wait(15_500);
    else if (how === "lost") await requests[1].drop();
    else await requests[1].refuse();
    expect(screen.queryByTestId("unsaved")).not.toBeNull();
    fireEvent.click(button("skip"));
    expect(requests).toHaveLength(how === "refused" ? 2 : 3);
    if (how !== "refused") {
      await answered(requests[2]);
      requests[1].handle();
    }
    expect(server.stored).toEqual({ answer: "skip", revised: false });
    expect(shownAnswer()).toBe("skip");
    expect(screen.queryByTestId("unsaved")).toBeNull();
  });

  it("learns from an older save's reply that the newer one was stored, whose own reply is then lost", async () => {
    const { server, requests } = await model();
    fireEvent.click(button("same"));
    await wait(15_500);
    fireEvent.click(button("different"));
    requests[1].handle();
    requests[0].handle();
    await requests[0].reply();
    expect(cardText(1)).toContain("Saving the answer Different");
    await requests[1].drop();
    expect(server.stored).toEqual({ answer: "different", revised: false });
    expect(shownAnswer()).toBe("different");
    expect(warning()).toBe("none");
    expect(screen.queryByTestId("unsaved")).toBeNull();
    fireEvent.click(button("different"));
    expect(requests).toHaveLength(2);
  });

  it("clears a lost save's mark once an older save's reply says it was stored", async () => {
    const { requests } = await model();
    fireEvent.click(button("same"));
    await wait(15_500);
    fireEvent.click(button("different"));
    requests[1].handle();
    await requests[1].drop();
    expect(cardText(1)).toContain("Not known to be saved");
    requests[0].handle();
    await requests[0].reply();
    expect(shownAnswer()).toBe("different");
    expect(cardText(1)).not.toContain("Not known to be saved");
    expect(screen.queryByTestId("unsaved")).toBeNull();
  });

  it("keeps the newest confirmed answer over a late reply that names an older one", async () => {
    const { server, requests } = await model();
    fireEvent.click(button("same"));
    await wait(15_500);
    fireEvent.click(button("different"));
    requests[1].handle();
    requests[0].handle();
    await requests[1].reply();
    fireEvent.click(button("skip"));
    await answered(requests[2]);
    await requests[0].reply();
    expect(server.stored).toEqual({ answer: "skip", revised: true });
    expect(shownAnswer()).toBe("skip");
    expect(warning()).toBe("changed");
  });

  it("warns of nothing once the older save is refused", async () => {
    const { requests } = await model();
    fireEvent.click(button("same"));
    await wait(15_500);
    fireEvent.click(button("different"));
    requests[1].handle();
    await requests[1].reply();
    await requests[0].refuse();
    expect(cardText(1)).not.toContain("may be left out");
    expect(cardText(1)).not.toContain("not known");
  });

  const asks = () => !window.dispatchEvent(new Event("beforeunload", { cancelable: true }));
  const answered = async (request: Request) => {
    request.handle();
    await request.reply();
  };

  it("listens for a late answer for 60 seconds after giving the save up", async () => {
    const { requests } = await model();
    fireEvent.click(button("same"));
    await wait(65_000);
    await answered(requests[0]);
    expect(cardText(1)).toContain("Answer: Same");
    expect(screen.queryByTestId("unsaved")).toBeNull();
  });

  it.each(["reply", "refusal", "lost connection", "abort"])("asks before a reload until a save given up on ends with a %s", async (end) => {
    const { requests } = await model();
    fireEvent.click(button("same"));
    await wait(15_500);
    expect(asks()).toBe(true);
    await wait(50_000);
    expect(asks()).toBe(true);
    if (end === "reply") await answered(requests[0]);
    else if (end === "refusal") await requests[0].refuse();
    else if (end === "lost connection") await requests[0].drop();
    else await wait(11_000);
    await wait(10);
    expect(asks()).toBe(false);
    // Only a refusal or a reply says what was stored.
    if (end === "lost connection" || end === "abort") expect(cardText(1)).toContain("Not known to be saved");
  });

  it("asks before a reload while any of two saves given up on is open", async () => {
    const { requests } = await model();
    fireEvent.click(button("same"));
    await wait(15_500);
    fireEvent.click(button("same"));
    await wait(15_500);
    await answered(requests[0]);
    expect(asks()).toBe(true);
    await answered(requests[1]);
    expect(asks()).toBe(false);
  });

  it("shows a late stored answer beside the newer save that failed", async () => {
    const { server, requests } = await model();
    fireEvent.click(button("same"));
    await wait(15_500);
    fireEvent.click(button("different"));
    await requests[1].refuse();
    requests[0].handle();
    await requests[0].reply();
    expect(cardText(1)).toContain("Answer: Same");
    expect(cardText(1)).toContain("Saving the answer failed: the disk is full");
    expect(button("same").getAttribute("aria-pressed")).toBe("true");
    expect(cardText(1)).not.toContain("may have been stored");
    expect(server.stored).toEqual({ answer: "same", revised: false });
    expect(requests).toHaveLength(2);
  });
});

describe("Duplicates grid results", () => {
  const RESULT = /signature|alignment|kind|score/i;
  const HELD = "The result shows once all the pairs in the grid are answered.";
  const IN_GRID = "The grid shows the result once all its pairs are answered.";
  const page = () => screen.getByTestId("duplicates-page").innerHTML;

  it("shows them once nothing waits, keeps them, and holds only new answers after that", async () => {
    const server = await grid(2);
    type("s");
    type("d");
    await waitFor(() => expect(cardText(1)).toContain("alignment engine:"));
    // A search adds a pair, which joins after the others were shown.
    server.queue.push(pair(3));
    server.doc = { ...server.doc, waiting: 1, done: 3 };
    fireEvent.click(screen.getByRole("button", { name: "Show more pairs" }));
    await waitFor(() => expect(cardKeys()).toEqual([keyOf(3)]));
    layout("One at a time");
    await shows(3);
    press("b");
    await waitFor(() => expect(line("own-answer")).toContain("alignment engine:"));
  });

  it("keeps a shown result beside a new pair that waits", async () => {
    const server = await grid(1);
    type("s");
    await waitFor(() => expect(cardText(1)).toContain("alignment engine:"));
    server.queue.push(pair(2));
    server.doc = { ...server.doc, waiting: 1, done: 2 };
    layout("One at a time");
    layout("Grid");
    await waitFor(() => expect(cardKeys()).toEqual([keyOf(1), keyOf(2)]));
    load();
    expect(cardText(1)).toContain("alignment engine:");
    expect(card(2).outerHTML).not.toMatch(VERDICT);
  });

  it("counts a skipped and a dropped pair as answered", async () => {
    const server = await grid(3);
    server.unknown = new Set([pair(2).first]);
    type("s");
    type("d");
    await waitFor(() => expect(cardText(2)).toContain("no longer proposed"));
    expect(page()).not.toMatch(RESULT);
    fireEvent.click(inCard(3, /^Skip/));
    await waitFor(() => expect(cardText(1)).toContain("alignment engine:"));
  });

  it("holds the result on a pair opened from a card, answered or not", async () => {
    await grid(3);
    type("s");
    await waitFor(() => expect(cardText(1)).toContain(HELD));
    fireEvent.click(within(card(1)).getByRole("button", { name: "Open Photo A in One at a time" }));
    await waitFor(() => expect(line("own-answer")).toContain("This pair's answer: Same"));
    expect(line("own-answer")).toContain(IN_GRID);
    expect(line("revisit-note")).toBe("Changing this answer keeps the new one, but leaves the pair out of the export.");
    expect(page()).not.toMatch(RESULT);
    fireEvent.click(screen.getByRole("button", { name: "Back to the grid" }));
    fireEvent.click(within(card(2)).getByRole("button", { name: "Open Photo A in One at a time" }));
    await shows(2);
    press("d");
    await waitFor(() => expect(line("latest-answer") ?? line("own-answer")).toContain(IN_GRID));
    expect(page()).not.toMatch(RESULT);
  });

  it("shows the result of a pair answered in One at a time as before", async () => {
    serve(3);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("s");
    await waitFor(() => expect(line("latest-answer")).toContain("alignment engine:"));
    layout("Grid");
    await waitFor(() => expect(cardKeys()).toHaveLength(2));
    expect(screen.getByTestId("duplicate-grid").innerHTML).not.toMatch(RESULT);
  });

  async function clearedEarly(server: Server, read: "waits" | "failed" | "lands") {
    const rest = globalThis.fetch;
    let blocked = true;
    let release = () => {};
    const gate = new Promise<void>((resolve) => (release = resolve));
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (!blocked || !url.startsWith("/api/duplicates/queue")) return rest(url, init);
      return read === "failed" ? reply(500, { detail: "the disk is full" }) : gate.then(() => rest(url, init));
    });
    type("s");
    type("d");
    await waitFor(() => expect(cardText(2)).toContain(HELD));
    fireEvent.click(button("Show more pairs"));
    expect(cardKeys()).toEqual([]);
    if (read === "failed") {
      await screen.findByText(/Reading the pairs failed/);
      expect(page()).not.toMatch(RESULT);
      blocked = false;
      fireEvent.click(button("Retry"));
      await waitFor(() => expect(screen.queryByText(/Reading the pairs failed/)).toBeNull());
    } else if (read === "lands") await act(async () => release());
    if (read !== "waits") await waitFor(() => expect(screen.getByTestId("count-waiting").textContent).toBe(String(server.queue.length)));
  }

  it.each(["lands", "failed"] as const)("shows them after an early Show more pairs, once the read that %s leaves the grid empty", async (read) => {
    await clearedEarly(await grid(2), read);
    await waitFor(() => expect(screen.getByTestId("duplicates-empty").textContent).toContain("Every proposed pair is answered"));
    layout("One at a time");
    await waitFor(() => expect(line("own-answer")).toContain("This pair's answer: Same"));
    expect(line("own-answer")).toContain("alignment engine:");
  });

  it("shows none in an empty grid before the queue is read", async () => {
    await clearedEarly(await grid(2), "waits");
    layout("One at a time");
    await waitFor(() => expect(line("own-answer")).toContain("This pair's answer: Same"));
    expect(line("own-answer")).toContain(IN_GRID);
    expect(page()).not.toMatch(RESULT);
  });

  it("shows none where the read brings a waiting pair to the empty grid", async () => {
    const server = await grid(2);
    server.queue.push(pair(3));
    server.doc = { ...server.doc, waiting: 3 };
    await clearedEarly(server, "lands");
    await waitFor(() => expect(cardKeys()).toEqual([keyOf(3)]));
    layout("One at a time");
    await shows(3);
    press("b");
    await waitFor(() => expect(line("own-answer")).toContain("This pair's answer: Different"));
    expect(line("own-answer")).toContain(IN_GRID);
    expect(page()).not.toMatch(RESULT);
  });

  it("says that the grid shows the result, where the last pairs are answered in One at a time", async () => {
    await grid(2);
    type("s");
    await waitFor(() => expect(cardText(1)).toContain(HELD));
    layout("One at a time");
    await shows(2);
    press("d");
    await waitFor(() => expect(screen.getByTestId("duplicates-empty").textContent).toContain("Every proposed pair is answered"));
    press("b");
    press("b");
    await waitFor(() => expect(line("own-answer")).toContain("This pair's answer: Same"));
    expect(line("own-answer")).toContain(IN_GRID);
    layout("Grid");
    await waitFor(() => expect(cardText(1)).toContain("alignment engine:"));
  });

  it.each([true, false])("keeps a full grid to its size for a pair from outside it, with an answered card %s", async (replaced) => {
    serve(23);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("s");
    await shows(2);
    layout("Grid");
    const before = Array.from({ length: 20 }, (_, index) => keyOf(index + 2));
    await waitFor(() => expect(cardKeys()).toEqual(before));
    await waitFor(() => expect(focused()).toBe(keyOf(2)));
    if (replaced) {
      act(() => card(5).focus());
      type("k");
      await waitFor(() => expect(cardText(5)).toContain("Answer: Skipped"));
      act(() => card(2).focus());
    }
    layout("One at a time");
    await shows(2);
    press("b");
    if (replaced) {
      await shows(5);
      press("b");
    }
    await shows(1);
    layout("Grid");
    await waitFor(() => expect(focused()).toBe(keyOf(1)));
    expect(cardKeys()).toEqual(replaced ? before.with(3, keyOf(1)) : [...before, keyOf(1)]);
  });

  it("says a dropped pair once in One at a time", async () => {
    const server = serve(2);
    server.unknown = new Set([pair(1).first]);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("s");
    await waitFor(() => expect(strip()).toContain("no longer proposed"));
    expect(screen.getByTestId("duplicates-page").textContent!.split("no longer proposed")).toHaveLength(2);
  });

  it("shares one line between the notices, and goes through them", async () => {
    const server = await grid(3);
    server.refusal = "the disk is full";
    type("s");
    type("d");
    await waitFor(() => expect(screen.getByTestId("unsaved").textContent).toContain("1 of 2 not saved."));
    const named = (n: number) => `Photos ${pair(n).first.slice(-6)} and ${pair(n).second.slice(-6)}`;
    const show = () => fireEvent.click(screen.getByRole("button", { name: "Show that pair" }), { detail: 1 });
    show();
    expect(focused()).toBe(keyOf(1));
    show();
    expect(focused()).toBe(keyOf(2));
    expect(screen.getByTestId("unsaved").textContent).toContain(`2 of 2 not saved. ${named(2)}`);
    show();
    expect(focused()).toBe(keyOf(1));
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.getByTestId("unsaved").textContent).toContain(named(2));
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByTestId("unsaved")).toBeNull();
  });

  it("hands the focus back to a card after a pointer's press outside them", async () => {
    await grid(2);
    act(() => (document.activeElement as HTMLElement).blur());
    fireEvent.click(screen.getByRole("radio", { name: "Small cards" }), { detail: 1 });
    await waitFor(() => expect(focused()).toBe(keyOf(1)));
  });

  it.each(["keyDown", "pointerDown"] as const)("moves no focus to a card that comes after a %s of the user's own", async (own) => {
    window.localStorage.setItem("immichmerge.duplicatesLayout", "grid");
    serve(2);
    const rest = globalThis.fetch;
    let release = () => {};
    const gate = new Promise<void>((resolve) => (release = resolve));
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => (url.startsWith("/api/duplicates/queue") ? gate.then(() => rest(url, init)) : rest(url, init)));
    render(<DuplicatesPage externalUrl={null} />);
    await screen.findByTestId("duplicates-counts");
    fireEvent[own](document.body, { key: "Tab" });
    await act(async () => release());
    await waitFor(() => expect(cardKeys()).toHaveLength(2));
    expect(document.activeElement).toBe(document.body);
  });

  it("takes no press in One at a time while a card's answer is being saved", async () => {
    const server = await grid(3);
    const release = hold(server);
    type("s");
    layout("One at a time");
    await waitFor(() => expect(screen.getByTestId("pair")).toBeTruthy());
    load();
    expect(screen.getByTestId("grid-saving")).toBeTruthy();
    press("d");
    await release();
    await waitFor(() => expect(screen.queryByTestId("grid-saving")).toBeNull());
    expect(posted(server)).toEqual([[pair(1).first, "same"]]);
  });

  it("hands the focus to the next card at Show more pairs, pressed in the moment an answer shows", async () => {
    const server = await grid(1);
    server.queue.push(pair(2));
    // It runs as soon as the page has changed, before the effects of that render that wait for a paint.
    const observer = new MutationObserver(() => {
      if (!cardText(1)?.includes("Answer: Skipped")) return;
      observer.disconnect();
      fireEvent.click(screen.getByRole("button", { name: "Show more pairs" }), { detail: 1 });
    });
    observer.observe(document.body, { subtree: true, childList: true, characterData: true });
    type("k");
    await waitFor(() => expect(cardKeys()).toEqual([keyOf(2)]));
    await waitFor(() => expect(focused()).toBe(keyOf(2)));
  });

  it("keeps a card at Show more pairs whose changed answer failed or is still being saved", async () => {
    const server = await grid(3);
    type("s");
    type("d");
    await waitFor(() => expect(cardText(2)).toContain("Answer: Different"));
    server.failing = new Set([pair(1).first]);
    fireEvent.click(inCard(1, /^Different/));
    await waitFor(() => expect(cardText(1)).toContain("Saving the answer failed"));
    server.failing = new Set();
    const release = hold(server);
    fireEvent.click(inCard(2, /^Same/));
    fireEvent.click(screen.getByRole("button", { name: "Show more pairs" }));
    expect(cardKeys()).toEqual([1, 2, 3].map(keyOf));
    await release();
    await waitFor(() => expect(cardText(2)).toContain("Answer: Same"));
    fireEvent.click(screen.getByRole("button", { name: "Show more pairs" }));
    expect(cardKeys()).toEqual([1, 3].map(keyOf));
  });
});

describe("Duplicates results until the grid has read the queue", () => {
  const RESULT = /signature|alignment|kind|score/i;
  const grids = () => screen.getByTestId("duplicate-grid").innerHTML;

  async function two(first: string, second: string) {
    const server = serve(4);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press(first);
    await shows(2);
    press(second);
    await shows(3);
    return server;
  }

  it("shows none for the pair on screen, which is the only card until the queue is read", async () => {
    await two("s", "d");
    press("b");
    layout("Grid");
    await waitFor(() => expect(cardKeys()).toHaveLength(3));
    expect(cardText(2)).toContain("Answer: Different");
    expect(grids()).not.toMatch(RESULT);
  });

  it("holds what a skipped pair is changed to", async () => {
    await two("s", "k");
    press("b");
    layout("Grid");
    await waitFor(() => expect(cardKeys()).toHaveLength(3));
    load();
    fireEvent.click(inCard(2, /^Same/));
    await waitFor(() => expect(cardText(2)).toContain("Answer: Same"));
    expect(grids()).not.toMatch(RESULT);
    fireEvent.click(within(card(3)).getByRole("button", { name: "Open Photo A in One at a time" }));
    await shows(3);
    expect(screen.getByTestId("duplicates-page").innerHTML).not.toMatch(RESULT);
  });

  it("holds a skipped card's change in the strip too", async () => {
    await grid(3);
    type("k");
    await waitFor(() => expect(cardText(1)).toContain("Answer: Skipped"));
    fireEvent.click(within(card(1)).getByRole("button", { name: "Open Photo A in One at a time" }));
    await shows(1);
    press("s");
    await waitFor(() => expect(screen.getByTestId("duplicates-page").textContent).toContain("The grid shows the result once all its pairs are answered."));
    expect(screen.getByTestId("duplicates-page").innerHTML).not.toMatch(RESULT);
  });

  it("holds what a skip is changed to once a new pair waits, after the results were shown", async () => {
    const server = await grid(1);
    type("k");
    await waitFor(() => expect(cardText(1)).toBe("Answer: Skipped"));
    await waitFor(() => expect(screen.getByRole("button", { name: "Show more pairs" }).getAttribute("aria-disabled")).toBe("false"));
    server.queue.push(pair(2));
    server.doc = { ...server.doc, waiting: 1, done: 2 };
    layout("One at a time");
    layout("Grid");
    await waitFor(() => expect(cardKeys()).toEqual([keyOf(1), keyOf(2)]));
    load();
    fireEvent.click(within(card(1)).getByRole("button", { name: "Open Photo A in One at a time" }));
    await shows(1);
    press("s");
    await waitFor(() => expect(screen.getByTestId("duplicates-page").textContent).toContain("The grid shows the result once all its pairs are answered."));
    expect(screen.getByTestId("duplicates-page").innerHTML).not.toMatch(RESULT);
  });

  it("shows none where the queue cannot be read", async () => {
    serve(3);
    render(<DuplicatesPage externalUrl={null} />);
    await shows(1);
    press("s");
    await shows(2);
    press("b");
    const rest = globalThis.fetch;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => (url.startsWith("/api/duplicates/queue") ? reply(500, { detail: "the disk is full" }) : rest(url, init)));
    layout("Grid");
    await screen.findAllByText(/Reading the pairs failed/);
    expect(cardKeys()).toEqual([keyOf(1)]);
    expect(grids()).not.toMatch(RESULT);
  });

  // Holds each later read of the queue until the returned function is called.
  function holdReads() {
    const rest = globalThis.fetch;
    let release = () => {};
    const gate = new Promise<void>((resolve) => (release = resolve));
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => (url.startsWith("/api/duplicates/queue") ? gate.then(() => rest(url, init)) : rest(url, init)));
    return () => act(async () => release());
  }

  it("shows none while a read is under way, over changes of layout", async () => {
    await two("s", "d");
    press("b");
    const release = holdReads();
    for (let visit = 0; visit < 2; visit += 1) {
      layout("Grid");
      expect(cardKeys()).toEqual([keyOf(2)]);
      expect(cardText(2)).toContain("Answer: Different");
      expect(grids()).not.toMatch(RESULT);
      layout("One at a time");
    }
    layout("Grid");
    await release();
    await waitFor(() => expect(cardKeys()).toHaveLength(3));
    expect(grids()).not.toMatch(RESULT);
  });

  it("keeps a result already shown while a read is under way, over changes of layout", async () => {
    const server = await grid(1);
    type("s");
    await waitFor(() => expect(cardText(1)).toContain("alignment"));
    server.queue.push(pair(2), pair(3));
    server.doc = { ...server.doc, waiting: 2, done: 3 };
    const release = holdReads();
    layout("One at a time");
    layout("Grid");
    expect(cardText(1)).toContain("alignment");
    await release();
    await waitFor(() => expect(cardKeys()).toHaveLength(3));
    expect(cardText(1)).toContain("alignment");
  });

  it("shows none when a dropped pair leaves only answered cards before the queue is read again", async () => {
    const server = await grid(2);
    server.queue.push(pair(3));
    server.unknown = new Set([pair(2).first]);
    type("s");
    type("d");
    await waitFor(() => expect(cardKeys()).toHaveLength(3));
    expect(cardText(1)).toContain("Answer: Same");
    expect(grids()).not.toMatch(RESULT);
  });

  it("leaves the last answer alone for an older pair's late reply", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const server = await grid(3);
      const release = hold(server);
      type("s");
      server.gate = null;
      await act(() => vi.advanceTimersByTimeAsync(15_500));
      fireEvent.click(inCard(2, /^Skip/));
      await waitFor(() => expect(cardText(2)).toContain("Answer: Skipped"));
      await release();
      await waitFor(() => expect(cardText(1)).toContain("Answer: Same"));
      fireEvent.click(within(card(3)).getByRole("button", { name: "Open Photo A in One at a time" }));
      await waitFor(() => expect(line("latest-answer")).toContain("Last answer: Skipped"));
    } finally {
      vi.useRealTimers();
    }
  });

  it("clears a hint at a press that is taken, and after a moment", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const server = await grid(1);
      const box = (top: number) => ({ top, bottom: top + 100, height: 100 }) as DOMRect;
      const hint = () => screen.getByTestId("grid-hint").textContent;
      const away = () => {
        const spy = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
          return this.dataset.testid === "duplicate-grid" ? box(0) : box(-90);
        });
        type("s");
        expect(hint()).toContain("out of view");
        spy.mockRestore();
      };
      away();
      await act(() => vi.advanceTimersByTimeAsync(4100));
      expect(hint()).toBe("");
      away();
      // The last waiting card, so the focus stays and no focus event clears the hint.
      type("s");
      expect(hint()).toBe("");
      await waitFor(() => expect(posted(server)).toHaveLength(1));
    } finally {
      vi.useRealTimers();
    }
  });

  it("says nothing of an earlier answer for a pair that is gone", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const server = await grid(2);
      const release = hold(server);
      type("s");
      server.gate = null;
      await act(() => vi.advanceTimersByTimeAsync(15_500));
      server.unknown = new Set([pair(1).first]);
      fireEvent.click(inCard(1, /^Same/));
      await waitFor(() => expect(cardText(1)).toBe("That pair is no longer proposed, so nothing was saved."));
      await release();
    } finally {
      vi.useRealTimers();
    }
  });
});
