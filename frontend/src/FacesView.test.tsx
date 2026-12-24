import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearJsonCache } from "./hooks";
import { workbenchHash } from "./people";
import { groupsStatus, groupsStore, sizedObserver } from "./testStubs";
import type { ActiveRun, Candidate, FaceMoveRun, FaceMoveUndoRun, MergeRun, OutlierFace, Person } from "./types";
import Workbench from "./Workbench";

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", sizedObserver(() => ({ width: 1200, height: 800 })));
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(800);
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(1200);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(800);
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(1200);
});

afterEach(() => {
  cleanup();
  window.history.replaceState(null, "", "#");
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  clearJsonCache();
});

const status = groupsStatus({ permissions: ["face.update", "person.create", "person.merge", "person.read"] });

const personOf = (id: string, name: string, faces = 12): Person => ({ id, name, is_hidden: false, face_count: faces, thumbnail_face_id: `${id}-face` });
const PEOPLE = { a: personOf("a", "Person A"), b: personOf("b", "Person B"), c: personOf("c", "Person C"), u: personOf("u", "") };

const face = (id: string, own: number, confirmed = false): OutlierFace => ({
  id,
  asset_id: `${id}-asset`,
  box: [0, 0, 1, 1],
  image_width: 100,
  image_height: 100,
  photo_date: "2020-01-01T00:00:00",
  own_distance: own,
  closest_own_face_id: "own",
  confirmed,
  other: { person_id: "b", name: "Person B", is_hidden: false, face_id: "b-near", distance: 0.2, typical_distance: 0.6 },
});

const FACES = () => [face("f1", 0.9), face("f2", 0.8), face("f3", 0.5), face("f4", 0.4)];

const candidate: Candidate = {
  kind: "person",
  id: "c",
  person_id: "c",
  name: null,
  is_hidden: false,
  face_count: 2,
  best_distance: 0.25,
  best_face: { id: "c-face", asset_id: "c-asset", box: [0, 0, 1, 1] },
  anchor_face_id: "anchor-face",
  in_cap_count: 1,
  photo_date: "2020-01-01T00:00:00",
  co_occurrence: 0,
  in_cap_distances: [0.25],
  known_companions: 0,
};

const moveRun = (patch: Partial<FaceMoveRun> = {}): FaceMoveRun => ({
  run_id: "7",
  journal_id: 7,
  kind: "face_move",
  state: "done",
  mode: "live",
  outcome: "completed",
  person_id: "a",
  target_id: "b",
  person: { id: "a", name: "Person A" } as FaceMoveRun["person"],
  target: { id: "b", name: "Person B" } as FaceMoveRun["target"],
  target_created: false,
  totals: { faces: 1 },
  done: { faces_moved: 1 },
  moved: [{ id: "f1", kind: "face" }],
  failed: [],
  not_attempted: [],
  in_flight: [],
  unsent: [],
  undo_run_id: null,
  unfinished_undo_id: null,
  error: null,
  started_at: "2026-01-01T00:00:00+00:00",
  finished_at: "2026-01-01T00:01:00+00:00",
  ...patch,
});

const undoRun: FaceMoveUndoRun = {
  run_id: "8",
  journal_id: 8,
  kind: "face_move_undo",
  state: "done",
  mode: "live",
  outcome: "partial",
  move_id: 7,
  person_id: "a",
  target_id: "b",
  totals: { faces: 1 },
  done: { faces_returned: 0 },
  returned: [],
  skipped: [{ id: "f1", kind: "face", reason: "moved_since" }],
  failed: [],
  not_attempted: [],
  in_flight: [],
  unsent: [],
  cover: "unchanged",
  remaining: 1,
  target_emptied: true,
  resumes: [],
  error: null,
  started_at: "2026-01-01T00:02:00+00:00",
  finished_at: "2026-01-01T00:03:00+00:00",
};

interface Server {
  faces: OutlierFace[];
  current?: ActiveRun;
  confirmAnswer?: { code: number; body: unknown };
  moveAnswer?: { code: number; body: unknown };
  candidates?: Candidate[];
  // Holds every outlier read for this order until it settles.
  held?: { order: string; promise: Promise<void> };
}

interface Posted {
  path: string;
  body: unknown;
}

const answer = (code: number, body: unknown) =>
  Promise.resolve({ ok: code >= 200 && code < 300, status: code, json: () => Promise.resolve(structuredClone(body)), text: () => Promise.resolve(JSON.stringify(body)) });

function serve(server: Server): { posted: Posted[]; reads: string[] } {
  const posted: Posted[] = [];
  const reads: string[] = [];
  let run = moveRun();
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      const [path, query] = url.split("?");
      const params = new URLSearchParams(query);
      reads.push(url);
      if (init?.method === "POST") posted.push({ path, body: init.body ? JSON.parse(String(init.body)) : null });
      if (path === "/api/store" || path === "/api/refresh") return answer(200, groupsStore);
      if (path.endsWith("/outliers")) {
        const order = params.get("order") ?? "";
        const sorted = order === "unlike" ? server.faces : [...server.faces].reverse();
        const shown = sorted.filter((each) => params.get("confirmed") === "true" || !each.confirmed).slice(0, Number(params.get("limit")));
        const body = { person_id: "a", assignment_generation: 1, k: 3, total: server.faces.length, confirmed: server.faces.filter((each) => each.confirmed).length, seconds: 0.1, faces: structuredClone(shown) };
        const wait = server.held?.order === order ? server.held.promise : Promise.resolve();
        return wait.then(() => answer(200, body));
      }
      if (path === "/api/confirmations" || path === "/api/confirmations/clear") {
        if (server.confirmAnswer) return answer(server.confirmAnswer.code, server.confirmAnswer.body);
        const ids = (posted[posted.length - 1].body as { face_ids: string[] }).face_ids;
        server.faces = server.faces.map((each) => (ids.includes(each.id) ? { ...each, confirmed: path === "/api/confirmations" } : each));
        return answer(200, {});
      }
      if (path === "/api/face-moves") {
        if (server.moveAnswer) return answer(server.moveAnswer.code, server.moveAnswer.body);
        const body = posted[posted.length - 1].body as { face_ids: string[]; new_person?: { name: string | null } };
        run = moveRun({
          moved: body.face_ids.map((id) => ({ id, kind: "face" })),
          totals: { faces: body.face_ids.length },
          done: { faces_moved: body.face_ids.length },
          ...(body.new_person ? { new_person: body.new_person, target_created: true, target_id: "n", target: null } : {}),
        });
        server.faces = server.faces.filter((each) => !body.face_ids.includes(each.id));
        return answer(202, run);
      }
      if (path === "/api/face-moves/7/undo") return answer(202, undoRun);
      if (path === "/api/merge/current") return server.current ? answer(200, server.current) : answer(404, { detail: "No run" });
      if (path === "/api/merge/7") return answer(200, run);
      if (path === "/api/merge/3" && server.current) return answer(200, server.current);
      if (path === "/api/people") {
        const q = params.get("q") ?? "";
        const people = Object.values(PEOPLE).filter((each) => (each.name ?? "").includes(q));
        return answer(200, { people, total: people.length, offset: 0 });
      }
      if (path.startsWith("/api/people/") && path.endsWith("/faces")) return answer(200, { person_id: "a", total: 0, faces: [] });
      if (path.startsWith("/api/people/")) {
        const person = PEOPLE[path.slice("/api/people/".length) as keyof typeof PEOPLE] ?? personOf("n", "Newcomer", 1);
        return answer(200, person);
      }
      if (path === "/api/candidates") {
        return answer(200, { anchor_id: params.get("anchor"), cap: 0.6, method: "exact", anchor_faces: 12, candidate_faces: 0, survivors: 0, seconds: 0.1, assignment_generation: 1, dismissed: [], candidates: server.candidates ?? [] });
      }
      return answer(404, { detail: "Not stubbed" });
    }),
  );
  return { posted, reads };
}

const press = (key: string, shiftKey = false) => fireEvent.keyDown(document.body, { key, shiftKey });
const cards = () => [...document.querySelectorAll<HTMLElement>('[role="grid"] [data-face]')].map((card) => card.getAttribute("data-face"));
const counted = () => screen.getByTestId("face-count").textContent;
const selected = () => screen.getByTestId("selected-count").textContent;

async function open(server: Server, config = status): Promise<{ posted: Posted[]; reads: string[] }> {
  const served = serve(server);
  window.history.replaceState(null, "", workbenchHash("a", "unknown", "faces"));
  render(<Workbench status={config} />);
  await waitFor(() => expect(screen.getByTestId("grid")).toBeTruthy());
  return served;
}

const dialog = () => screen.getByTestId("merge-dialog");

describe("the faces view", () => {
  it("lists the faces in the order asked for, and reads no candidates", async () => {
    const { reads } = await open({ faces: FACES() });
    expect(cards()).toEqual(["f1", "f2", "f3", "f4"]);
    expect(counted()).toBe("4 of 4 faces shown");
    expect(screen.getAllByTestId("card-other").map((line) => line.textContent)).toEqual(Array(4).fill("Person B0.60"));
    expect(cards().filter((id) => document.querySelector(`[data-face="${id}"] [data-testid="card-closer"]`))).toEqual(["f1", "f2"]);
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "closer_to_other" } });
    await waitFor(() => expect(cards()).toEqual(["f4", "f3", "f2", "f1"]));
    expect(reads.filter((url) => url.startsWith("/api/candidates"))).toEqual([]);
  });

  it("drops the answer to an order that was left before it arrived", async () => {
    let release: () => void = () => undefined;
    const promise = new Promise<void>((settle) => {
      release = settle;
    });
    await open({ faces: FACES(), held: { order: "closer_to_other", promise } });
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "closer_to_other" } });
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "unlike" } });
    await act(async () => release());
    expect(cards()).toEqual(["f1", "f2", "f3", "f4"]);
  });

  it("confirms the focused face with C, and takes it back under the chip", async () => {
    const { posted } = await open({ faces: FACES() });
    press("ArrowRight");
    press("c");
    expect(cards()).toEqual(["f2", "f3", "f4"]);
    await waitFor(() => expect(posted).toEqual([{ path: "/api/confirmations", body: { person_id: "a", face_ids: ["f1"] } }]));
    expect(counted()).toBe("3 of 3 faces shown");
    fireEvent.click(screen.getByRole("button", { name: "1 confirmed" }));
    await waitFor(() => expect(cards()).toEqual(["f1", "f2", "f3", "f4"]));
    expect(document.querySelector('[data-face="f1"]')?.getAttribute("data-confirmed")).toBe("true");
    fireEvent.click(document.querySelector('[data-face="f1"]') as HTMLElement);
    press("c");
    await waitFor(() => expect(posted[1]).toEqual({ path: "/api/confirmations/clear", body: { person_id: "a", face_ids: ["f1"] } }));
    await waitFor(() => expect(screen.getByRole("button", { name: "0 confirmed" })).toBeTruthy());
  });

  it("puts the faces back, still selected, when the answer is refused", async () => {
    await open({ faces: FACES(), confirmAnswer: { code: 500, body: { detail: "The journal is full" } } });
    press("ArrowRight");
    press("ArrowRight", true);
    press("c");
    await waitFor(() => expect(screen.getByTestId("faces-problem").textContent).toContain("The journal is full"));
    expect(cards()).toEqual(["f1", "f2", "f3", "f4"]);
    expect(selected()).toBe("2 selected");
  });

  it("moves the selected faces to a suggested person, and offers the undo", async () => {
    const { posted } = await open({ faces: FACES() });
    press("m");
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
    fireEvent.click(document.querySelector('[data-face="f1"]') as HTMLElement);
    press("m");
    const send = screen.getByTestId("move-send") as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    expect(screen.getByTestId("move-to").textContent).toBe("To: nothing chosen yet");
    fireEvent.click(within(screen.getByTestId("move-suggested")).getByRole("radio"));
    expect(screen.getByTestId("move-send").textContent).toBe("Move 1 face to Person B");
    await act(async () => fireEvent.click(screen.getByTestId("move-send")));
    expect(posted[0]).toEqual({ path: "/api/face-moves", body: { person_id: "a", face_ids: ["f1"], target_id: "b" } });
    await waitFor(() => expect(screen.getByTestId("face-run-headline").textContent).toContain("Move completed"));
    expect(screen.getByTestId("move-undo-open").textContent).toBe("Undo this move");
    fireEvent.click(screen.getByTestId("move-undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    await waitFor(() => expect(screen.getByTestId("undo-remaining")).toBeTruthy());
    expect(screen.getByTestId("undo-skipped").textContent).toContain("A move takes it back.");
    expect(screen.getByTestId("undo-emptied").textContent).toContain("Person B now has no face");
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    fireEvent.click(within(dialog()).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.getByTestId("move-banner").textContent).toContain("Move completed"));
    await waitFor(() => expect(cards()).toEqual(["f2", "f3", "f4"]));
  });

  it("moves to a searched or a new person, and Enter in the search box sends nothing", async () => {
    const { posted } = await open({ faces: FACES() });
    fireEvent.click(document.querySelector('[data-face="f1"]') as HTMLElement);
    press("m");
    const search = screen.getByRole("searchbox", { name: "Search all people" });
    await waitFor(() => expect(within(screen.getByTestId("move-search")).getAllByRole("radio")).toHaveLength(2));
    fireEvent.change(search, { target: { value: "Person C" } });
    await waitFor(() => expect(within(screen.getByTestId("move-search")).getAllByRole("radio")).toHaveLength(1));
    fireEvent.click(within(screen.getByTestId("move-search")).getByRole("radio"));
    fireEvent.keyDown(search, { key: "Enter" });
    expect(posted).toEqual([]);
    expect(screen.getByTestId("move-to").textContent).toBe("To: Person C");
    fireEvent.change(screen.getByRole("textbox", { name: "Name of the new person" }), { target: { value: " Newcomer " } });
    expect(screen.getByTestId("move-to").textContent).toBe("To: a new person, Newcomer");
    await act(async () => fireEvent.click(screen.getByTestId("move-send")));
    expect(posted[0].body).toEqual({ person_id: "a", face_ids: ["f1"], new_person: { name: "Newcomer" } });
    fireEvent.click(await screen.findByRole("link", { name: "Open Newcomer in the Workbench" }));
    await waitFor(() => expect(window.location.hash).toBe(workbenchHash("n", "unknown", "faces")));
  });

  it("shows a refused move in the dialog, naming what holds the run slot", async () => {
    const server: Server = { faces: FACES(), moveAnswer: { code: 409, body: { detail: "A run is already going" } } };
    await open(server);
    fireEvent.click(document.querySelector('[data-face="f1"]') as HTMLElement);
    press("m");
    fireEvent.click(within(screen.getByTestId("move-suggested")).getByRole("radio"));
    server.current = { ...moveRun({ state: "running", outcome: null, person_id: "c" }) };
    await act(async () => fireEvent.click(screen.getByTestId("move-send")));
    await waitFor(() => expect(screen.getByTestId("move-refusal").textContent).toContain("is active, so no faces can move until it ends."));
    expect(cards()).toHaveLength(4);
  });

  it("says a move is off, and why, where the key cannot make it", async () => {
    await open({ faces: FACES() }, groupsStatus({ permissions: ["person.read"] }));
    fireEvent.click(document.querySelector('[data-face="f1"]') as HTMLElement);
    press("m");
    fireEvent.click(within(screen.getByTestId("move-suggested")).getByRole("radio"));
    expect(screen.getByTestId("move-blocked").textContent).toContain("The API key lacks face.update");
    expect((screen.getByTestId("move-send") as HTMLButtonElement).disabled).toBe(true);
  });

  it("says a move is a simulation, and why its report has no undo and no link", async () => {
    await open({ faces: FACES(), moveAnswer: { code: 202, body: moveRun({ mode: "dry_run", outcome: "simulated" }) } }, groupsStatus({ permissions: [] }, true));
    fireEvent.click(document.querySelector('[data-face="f1"]') as HTMLElement);
    press("m");
    fireEvent.click(within(screen.getByTestId("move-suggested")).getByRole("radio"));
    expect(screen.getByTestId("move-mode").textContent).toContain("Simulation only.");
    await act(async () => fireEvent.click(screen.getByTestId("move-send")));
    expect(screen.getByTestId("move-simulated").textContent).toContain("nothing to undo");
    expect(screen.queryByTestId("move-undo-open")).toBeNull();
    expect(screen.queryByRole("link", { name: /Open / })).toBeNull();
  });

  it("names a run that is already going and starts no move beside it", async () => {
    await open({ faces: FACES(), current: moveRun({ state: "running", outcome: null, person_id: "c" }) });
    await waitFor(() => expect(screen.getByTestId("other-run-note")).toBeTruthy());
    fireEvent.click(document.querySelector('[data-face="f1"]') as HTMLElement);
    press("m");
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
    expect((screen.getByRole("button", { name: "Move to... (M)" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("lists only the keys that work here", async () => {
    await open({ faces: FACES() });
    press("?");
    const help = screen.getByRole("dialog");
    expect(help.textContent).toContain("This is them");
    expect(help.textContent).toContain("Move the selected faces");
    expect(help.textContent).not.toContain("Merge");
  });
});

describe("the two views of one person", () => {
  const view = (name: string) => act(async () => fireEvent.click(screen.getByRole("radio", { name })));

  it("keeps the view in the address, and keeps each view's state across a switch", async () => {
    const { reads } = await open({ faces: FACES() });
    fireEvent.click(document.querySelector('[data-face="f2"]') as HTMLElement);
    await view("Candidates");
    expect(window.location.hash).toBe(workbenchHash("a", "unknown"));
    await waitFor(() => expect(screen.getByTestId("candidate-count")).toBeTruthy());
    await view("This person's faces");
    expect(window.location.hash).toBe(workbenchHash("a", "unknown", "faces"));
    await waitFor(() => expect(selected()).toBe("1 selected"));
    await view("Candidates");
    expect(reads.filter((url) => url.startsWith("/api/candidates"))).toHaveLength(1);
  });

  it("leaves a hidden candidate view without keys, dialogs, or focus", async () => {
    const { posted } = serve({ faces: FACES(), candidates: [candidate] });
    window.history.replaceState(null, "", workbenchHash("a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("candidate-count").textContent).toBe("1 candidate"));
    press("ArrowRight", true);
    expect(selected()).toBe("1 selected");
    await view("This person's faces");
    await waitFor(() => expect(screen.getByTestId("grid")).toBeTruthy());
    expect(screen.queryByTestId("candidate-count")).toBeNull();
    const focus = vi.spyOn(HTMLElement.prototype, "focus");
    for (const key of ["x", "a", "m", "?"]) press(key);
    expect(posted).toEqual([]);
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
    expect(screen.getByRole("dialog").textContent).not.toContain("Merge");
    expect(focus.mock.contexts.filter((element) => !screen.getByRole("dialog").contains(element as Node))).toEqual([]);
    press("Escape");
    await view("Candidates");
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(selected()).toBe("1 selected");
    expect(screen.getByTestId("candidate-count").textContent).toBe("1 candidate");
  });

  it("reports a merge that finished while the faces were on screen", async () => {
    const done: MergeRun = {
      run_id: "3",
      journal_id: 3,
      kind: "merge",
      state: "done",
      mode: "live",
      outcome: "completed",
      anchor_id: "a",
      totals: { people: 1, faces: 0 },
      done: { people_merged: 1, faces_assigned: 0 },
      chunk: { index: 1, count: 1 },
      merged: [{ id: "b", kind: "person" }],
      failed: [],
      not_attempted: [],
      error: null,
      started_at: "2026-01-01T00:00:00+00:00",
      finished_at: "2026-01-01T00:01:00+00:00",
    };
    const server: Server = { faces: FACES(), current: { ...done, state: "running", outcome: null } };
    serve(server);
    window.history.replaceState(null, "", workbenchHash("a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("merge-dialog")).toBeTruthy());
    act(() => {
      window.history.pushState(null, "", workbenchHash("a", "unknown", "faces"));
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await waitFor(() => expect(screen.getByTestId("grid")).toBeTruthy());
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
    server.current = done;
    await view("Candidates");
    await waitFor(() => expect(screen.getByTestId("merge-dialog").textContent).toContain("completed"), { timeout: 4000 });
  });
});
