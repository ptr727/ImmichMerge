import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import DuplicatesPage, { useDuplicatesSession } from "./DuplicatesPage";
import { ANALYSIS_IDLE, sizeImage, sizedObserver } from "./testStubs";
import { SCAN_POLL_MS } from "./useScanPoll";
import type { DuplicateChoice, DuplicatePair, DuplicatesDocument } from "./types";

const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const pair = (n: number): DuplicatePair => ({ first: id(2 * n - 1), second: id(2 * n), first_size: [400, 300], second_size: [200, 150] });

interface Server {
  queue: DuplicatePair[];
  doc: DuplicatesDocument;
  posts: { path: string; body: { first?: string; second?: string; answer?: DuplicateChoice } }[];
  refusal: string | null;
  unknown: Set<string>;
  limits: number[];
  gate: Promise<void> | null;
}

const reply = (status: number, body: unknown) => Promise.resolve({ ok: status < 300, status, json: () => Promise.resolve(structuredClone(body)), text: () => Promise.resolve(JSON.stringify(body)) });

function serve(pairs: number, patch: Partial<DuplicatesDocument> = {}): Server {
  const queue = Array.from({ length: pairs }, (_, index) => pair(index + 1));
  const server: Server = {
    queue,
    doc: { run: "r1", state: "finished", done: pairs, total: pairs, queued: pairs, skipped: {}, error: null, started_at: null, ended_at: null, limit: 300, same: 0, different: 0, skip: 0, revised: 0, exportable: 0, waiting: pairs, ...patch },
    posts: [],
    refusal: null,
    unknown: new Set(),
    limits: [],
    gate: null,
  };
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
          const found = body.answer as DuplicateChoice;
          server.queue = server.queue.filter((item) => item.first !== body.first);
          server.doc = { ...server.doc, [found]: server.doc[found] + 1, exportable: server.doc.exportable + (found === "skip" ? 0 : 1), waiting: server.queue.length };
          return reply(200, {
            first: body.first,
            second: body.second,
            answer: found,
            category: found === "skip" ? null : found === "same" ? "cropped" : "control",
            verdicts: found === "skip" ? null : { signature: { outcome: "different", score: 0.62 }, alignment: { outcome: "same", score: 0.93 } },
          });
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

beforeEach(() => vi.stubGlobal("ResizeObserver", sizedObserver(() => ({ width: 400, height: 300 }))));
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
    expect(server.posts[0].body).toEqual({ first: pair(1).first, second: pair(1).second, answer: "same" });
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
