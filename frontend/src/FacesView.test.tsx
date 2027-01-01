import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { HOVER_DWELL_MS } from "./cardMechanics";
import { clearJsonCache } from "./hooks";
import { workbenchHash } from "./people";
import { FROM_APP, PROXY_REPLIES, groupsStatus, groupsStore, proxied, sizedObserver } from "./testStubs";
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
  also_close_to: null,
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
  unassign: false,
  holding: null,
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
  unassign: false,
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

const HOLDING_ID = "holding-person";
const FULL = groupsStatus({ permissions: ["face.update", "person.create", "person.delete"] });

interface Server {
  faces: OutlierFace[];
  current?: ActiveRun;
  confirmAnswer?: { code: number; body: unknown };
  moveAnswer?: { code: number; body: unknown };
  candidates?: Candidate[];
  // Holds every outlier read for this order until it settles.
  held?: { order: string; promise: Promise<void> };
  // Changes the run a move answers with, the undo it answers with, and the move as it reads after an undo.
  movePatch?: Partial<FaceMoveRun>;
  undoPatch?: Partial<FaceMoveUndoRun>;
  afterUndo?: Partial<FaceMoveRun>;
  // What a run reads as when polled, else the move or the undo as it answered.
  polled?: FaceMoveRun | FaceMoveUndoRun;
  // Answers each confirmation in turn, before the default.
  confirmReplies?: { after?: Promise<void>; code: number; body: unknown }[];
  // Holds every read of the move until it settles.
  runHeld?: Promise<void>;
  // Holds the answer to every start of a move until it settles.
  startHeld?: Promise<void>;
  // The faces of Person B, whose faces view reads nothing else of its own.
  others?: OutlierFace[];
  // Holds every read of the current run, or the answer to Stop, which then says the move is still running.
  currentHeld?: Promise<void>;
  stopHeld?: Promise<void>;
  // What Stop answers with, else the move still running.
  stopAnswer?: FaceMoveRun;
  // Answers a read of the store that follows a run.
  refreshAnswer?: { code: number; body: unknown };
}

interface Posted {
  path: string;
  body: unknown;
}

const answer = (code: number, body: unknown) =>
  Promise.resolve({ headers: FROM_APP, ok: code >= 200 && code < 300, status: code, json: () => Promise.resolve(structuredClone(body)), text: () => Promise.resolve(JSON.stringify(body)) });

function serve(server: Server): { posted: Posted[]; reads: string[] } {
  const posted: Posted[] = [];
  const reads: string[] = [];
  let run = moveRun();
  let undone = undoRun;
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      const [path, query] = url.split("?");
      const params = new URLSearchParams(query);
      reads.push(url);
      if (init?.method === "POST") posted.push({ path, body: init.body ? JSON.parse(String(init.body)) : null });
      if (path === "/api/refresh" && server.refreshAnswer) return answer(server.refreshAnswer.code, server.refreshAnswer.body);
      if (path === "/api/merge/7/stop") return (server.stopHeld ?? Promise.resolve()).then(() => answer(200, server.stopAnswer ?? running()));
      if (path === "/api/merge/8/stop") return (server.stopHeld ?? Promise.resolve()).then(() => answer(200, { ...undoRun, state: "running", outcome: null }));
      if (path === "/api/store" || path === "/api/refresh") return answer(200, groupsStore);
      if (path.endsWith("/outliers")) {
        const order = params.get("order") ?? "";
        const of = path === "/api/people/b/outliers" ? (server.others ?? []) : server.faces;
        const sorted = order === "unlike" ? of : [...of].reverse();
        const shown = sorted.filter((each) => params.get("confirmed") === "true" || !each.confirmed).slice(0, Number(params.get("limit")));
        const body = { person_id: path.split("/")[3], assignment_generation: 1, k: 3, total: of.length, confirmed: of.filter((each) => each.confirmed).length, seconds: 0.1, faces: structuredClone(shown) };
        const wait = server.held?.order === order ? server.held.promise : Promise.resolve();
        return wait.then(() => answer(200, body));
      }
      if (path === "/api/confirmations" || path === "/api/confirmations/clear") {
        if (server.confirmAnswer) return answer(server.confirmAnswer.code, server.confirmAnswer.body);
        const ids = (posted[posted.length - 1].body as { face_ids: string[] }).face_ids;
        const reply = server.confirmReplies?.shift() ?? { code: 200, body: {} };
        return (reply.after ?? Promise.resolve()).then(() => {
          if (reply.code < 300) server.faces = server.faces.map((each) => (ids.includes(each.id) ? { ...each, confirmed: path === "/api/confirmations" } : each));
          return answer(reply.code, reply.body);
        });
      }
      if (path === "/api/face-moves") {
        const started = server.startHeld ?? Promise.resolve();
        if (server.moveAnswer) return started.then(() => answer(server.moveAnswer!.code, server.moveAnswer!.body));
        const body = posted[posted.length - 1].body as { face_ids: string[]; new_person?: { name: string | null }; unassign?: boolean };
        run = moveRun({
          moved: body.face_ids.map((id) => ({ id, kind: "face" })),
          totals: { faces: body.face_ids.length },
          done: { faces_moved: body.face_ids.length },
          ...(body.new_person ? { new_person: body.new_person, target_created: true, target_id: "n", target: null } : {}),
          ...(body.unassign
            ? { unassign: true, target_created: true, target_id: HOLDING_ID, target: null, holding: { id: HOLDING_ID, faces: body.face_ids.length, deleted: true, delete_sent: true } }
            : {}),
          ...server.movePatch,
        });
        server.faces = server.faces.filter((each) => !body.face_ids.includes(each.id));
        const moved = run;
        return started.then(() => answer(202, moved));
      }
      if (path === "/api/face-moves/7/undo") {
        undone = { ...undoRun, ...server.undoPatch };
        run = { ...run, ...server.afterUndo };
        return answer(202, undone);
      }
      if (path === "/api/merge/current") return (server.currentHeld ?? Promise.resolve()).then(() => (server.current ? answer(200, server.current) : answer(404, { detail: "No run" })));
      if (path === "/api/merge/7") return (server.runHeld ?? Promise.resolve()).then(() => answer(200, server.polled?.run_id === "7" ? server.polled : run));
      if (path === "/api/merge/8") return (server.runHeld ?? Promise.resolve()).then(() => answer(200, server.polled?.run_id === "8" ? server.polled : undone));
      if (path === "/api/merge/3" && server.current) return answer(200, server.current);
      if (path === "/api/merge/9") return answer(200, server.polled?.run_id === "9" ? server.polled : server.current);
      if (path === "/api/people") {
        const q = params.get("q") ?? "";
        const people = Object.values(PEOPLE).filter((each) => (each.name ?? "").toLowerCase().includes(q.toLowerCase()));
        return answer(200, { people, total: people.length, offset: 0 });
      }
      if (path === "/api/assets/f1-asset/faces") {
        const onPhoto = { id: "other-face", box: [0, 0, 1, 1], image_width: 100, image_height: 100, person_id: "a", name: "On the photo", is_hidden: false, box_edited: false, view_box: [0, 0, 50, 50], view_width: 100, view_height: 100 };
        return answer(200, { asset_id: "f1-asset", photo_date: "2020-01-01T00:00:00", edited: false, edits_key: "k", faces: [onPhoto] });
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
const facesShown = () => waitFor(() => expect(cards().length).toBeGreaterThan(0));

async function open(server: Server, config = status): Promise<{ posted: Posted[]; reads: string[] }> {
  const served = serve(server);
  window.history.replaceState(null, "", workbenchHash("a", "unknown", "faces"));
  render(<Workbench status={config} />);
  await facesShown();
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
    expect(screen.getByTestId("undo-skipped").textContent).toContain("Use Move to... to move it back.");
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
    await facesShown();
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
    await facesShown();
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
    server.current = done;
    await view("Candidates");
    await waitFor(() => expect(screen.getByTestId("merge-dialog").textContent).toContain("completed"), { timeout: 4000 });
  });
});

const card = (id: string) => document.querySelector(`[data-face="${id}"]`) as HTMLElement;
const choose = () => fireEvent.click(within(screen.getByTestId("move-suggested")).getByRole("radio"));
const sendMove = () => act(async () => fireEvent.click(screen.getByTestId("move-send")));
const closeReport = () => act(async () => fireEvent.click(within(dialog()).getByRole("button", { name: "Close" })));
const banner = () => screen.getByTestId("move-banner").textContent ?? "";
const refreshes = (posted: Posted[]) => posted.filter((each) => each.path === "/api/refresh").length;
const confirmations = (posted: Posted[]) => posted.filter((each) => each.path.startsWith("/api/confirmations"));
const navigate = (hash: string) =>
  act(async () => {
    window.history.pushState(null, "", hash);
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
const running = () => moveRun({ state: "running", outcome: null, moved: [], done: { faces_moved: 0 } });

function deferred(): { promise: Promise<void>; release: () => void } {
  let release: () => void = () => undefined;
  const promise = new Promise<void>((settle) => {
    release = settle;
  });
  return { promise, release };
}

// Moves the clicked faces to the suggested person, and leaves the report open.
async function move(...ids: string[]): Promise<void> {
  for (const id of ids) fireEvent.click(card(id));
  press("m");
  choose();
  await sendMove();
}

describe("a face that left the grid", () => {
  it("is what no key acts on, until an arrow goes to the nearest card", async () => {
    const { posted } = await open({ faces: FACES() });
    await move("f3");
    await closeReport();
    await waitFor(() => expect(cards()).toEqual(["f1", "f2", "f4"]));
    expect(screen.getByTestId("inspector").getAttribute("data-face")).toBe("f3");
    expect(screen.queryByRole("button", { name: "Open photo (Enter)" })).toBeNull();
    for (const key of ["c", " ", "Enter", "m"]) press(key);
    expect(confirmations(posted)).toEqual([]);
    expect(screen.queryByTestId("lightbox")).toBeNull();
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
    expect(selected()).toBe("0 selected");
    expect((screen.getByRole("button", { name: "This is them (C)" }) as HTMLButtonElement).disabled).toBe(true);
    press("ArrowRight");
    press("c");
    await waitFor(() => expect(confirmations(posted)[0]?.body).toEqual({ person_id: "a", face_ids: ["f2"] }));
  });

  it("closes the viewer it was open in", async () => {
    const server: Server = { faces: FACES(), current: moveRun({ state: "running", outcome: null, person_id: "c" }) };
    await open(server);
    fireEvent.click(card("f1"));
    press("Enter");
    expect(screen.getByTestId("lightbox")).toBeTruthy();
    server.faces = server.faces.slice(1);
    server.polled = moveRun({ person_id: "c" });
    await waitFor(() => expect(screen.queryByTestId("lightbox")).toBeNull(), { timeout: 4000 });
    press("ArrowRight");
    expect(screen.queryByTestId("lightbox")).toBeNull();
  });
});

describe("what the faces view sends and keeps", () => {
  it("leaves the focus where it was when C answers for faces that are not under it", async () => {
    const { posted } = await open({ faces: FACES() });
    fireEvent.click(card("f2"));
    fireEvent.click(card("f3"));
    fireEvent.focus(card("f1"));
    press("c");
    press("c");
    await waitFor(() => expect(confirmations(posted).map((each) => (each.body as { face_ids: string[] }).face_ids)).toEqual([["f2", "f3"], ["f1"]]));
  });

  it("hands the focus to the neighbor of a confirmed face, and ignores a held C", async () => {
    const { posted, reads } = await open({ faces: FACES() });
    press("ArrowRight");
    fireEvent.keyDown(document.body, { key: "c", repeat: true });
    expect(posted).toEqual([]);
    const read = () => reads.filter((url) => url.includes("/outliers")).length;
    const before = read();
    await act(async () => void press("c"));
    expect(document.activeElement?.getAttribute("data-face")).toBe("f2");
    await waitFor(() => expect(read()).toBe(before + 1));
  });

  it("shows an answer the server took while the faces read before it are still on screen", async () => {
    const posted = deferred();
    const server: Server = { faces: FACES(), confirmReplies: [{ after: posted.promise, code: 200, body: {} }] };
    await open(server);
    press("c");
    server.held = { order: "unlike", promise: deferred().promise };
    await act(async () => posted.release());
    expect(cards()).toEqual(["f2", "f3", "f4"]);
  });

  it("takes the confirmed faces out of the selection", async () => {
    await open({ faces: FACES() });
    fireEvent.click(card("f1"));
    fireEvent.click(card("f2"));
    press("c");
    expect(screen.getByTestId("selected-count").parentElement?.textContent).toBe("0 selected");
  });

  it("acts on no selected face that is out of view", async () => {
    const server: Server = { faces: [face("f1", 0.9, true), face("f2", 0.8), face("f3", 0.5)] };
    const { posted } = await open(server);
    fireEvent.click(screen.getByRole("button", { name: "1 confirmed" }));
    await waitFor(() => expect(cards()).toEqual(["f1", "f2", "f3"]));
    fireEvent.click(card("f1"));
    fireEvent.click(card("f2"));
    // The read without the confirmed faces is held, so the hidden one is still among those read.
    server.held = { order: "unlike", promise: deferred().promise };
    fireEvent.click(screen.getByRole("button", { name: "1 confirmed" }));
    await waitFor(() => expect(cards()).toEqual(["f2", "f3"]));
    expect(screen.getByTestId("selected-count").parentElement?.textContent).toBe("1 selected, 1 out of view");
    press("m");
    expect(dialog().textContent).toContain("Move 1 face");
    fireEvent.click(within(dialog()).getByRole("button", { name: "Cancel" }));
    press("c");
    await waitFor(() => expect(confirmations(posted)[0]?.body).toEqual({ person_id: "a", face_ids: ["f2"] }));
  });

  it("sends a take-back only after the answer it takes back, and a refusal of the first changes nothing", async () => {
    const first = deferred();
    const { posted } = await open({ faces: FACES(), confirmReplies: [{ after: first.promise, code: 500, body: { detail: "No" } }] });
    fireEvent.click(card("f1"));
    press("c");
    fireEvent.click(screen.getByRole("button", { name: "1 confirmed" }));
    await waitFor(() => expect(cards()).toEqual(["f1", "f2", "f3", "f4"]));
    fireEvent.focus(card("f1"));
    press("c");
    await act(async () => undefined);
    expect(confirmations(posted).map((each) => each.path)).toEqual(["/api/confirmations"]);
    await act(async () => first.release());
    await waitFor(() => expect(confirmations(posted).map((each) => each.path)).toEqual(["/api/confirmations", "/api/confirmations/clear"]));
    expect(selected()).toBe("0 selected");
  });

  it("holds a move and an answer to 500 faces at a time, and loads further faces 500 at a time", async () => {
    const many = Array.from({ length: 501 }, (_, index) => face(`m${index}`, 1 - index / 1000));
    const { posted, reads } = await open({ faces: many, confirmReplies: [{ code: 500, body: { detail: "No" } }] });
    const more = screen.getByRole("button", { name: "Load more" });
    more.focus();
    await act(async () => fireEvent.click(more));
    await waitFor(() => expect(counted()).toBe("501 of 501 faces shown"));
    expect(reads.some((url) => url.includes("limit=1000"))).toBe(true);
    expect(document.activeElement).toBe(more);
    expect(more.getAttribute("aria-disabled")).toBe("true");
    fireEvent.click(card("m0"));
    for (let step = 0; step < 100; step += 1) press("ArrowDown", true);
    await waitFor(() => expect(selected()).toBe("501 selected"));
    expect(screen.getByTestId("move-limit").textContent).toContain("At most 500 faces");
    expect((screen.getByRole("button", { name: "Move to... (M)" }) as HTMLButtonElement).disabled).toBe(true);
    press("m");
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
    press("c");
    await waitFor(() => expect(screen.getByTestId("faces-problem")).toBeTruthy());
    await act(async () => undefined);
    expect(confirmations(posted)).toHaveLength(1);
    expect((confirmations(posted)[0].body as { face_ids: string[] }).face_ids).toHaveLength(500);
  }, 30000);

  it("keeps an answer that is on its way across a switch of view, and shows a refusal on return", async () => {
    const held = deferred();
    await open({ faces: FACES(), confirmReplies: [{ after: held.promise, code: 500, body: { detail: "The journal is full" } }] });
    fireEvent.click(card("f1"));
    press("c");
    await navigate(workbenchHash("a", "unknown"));
    await navigate(workbenchHash("a", "unknown", "faces"));
    await waitFor(() => expect(cards()).toEqual(["f2", "f3", "f4"]));
    expect(screen.getByRole("button", { name: "1 confirmed" })).toBeTruthy();
    await navigate(workbenchHash("a", "unknown"));
    await act(async () => held.release());
    await navigate(workbenchHash("a", "unknown", "faces"));
    await waitFor(() => expect(screen.getByTestId("faces-problem").textContent).toContain("The journal is full"));
    await waitFor(() => expect(cards()).toEqual(["f1", "f2", "f3", "f4"]));
    expect(selected()).toBe("1 selected");
  });

  it("asks for hidden people in the search, and for no leftover holding person", async () => {
    const { reads } = await open({ faces: FACES() });
    fireEvent.click(card("f1"));
    press("m");
    await waitFor(() => expect(reads.some((url) => url.startsWith("/api/people?") && url.includes("limit=20") && url.includes("hidden=true") && url.includes("holding=false"))).toBe(true));
  });

  it("takes no key while a dialog is open", async () => {
    const { posted } = await open({ faces: FACES() });
    fireEvent.click(card("f1"));
    press("m");
    await act(async () => void press("c"));
    expect(posted).toEqual([]);
  });

  it("says the ranking is being read while it shows the order before", async () => {
    const held = deferred();
    await open({ faces: FACES(), held: { order: "closer_to_other", promise: held.promise } });
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "closer_to_other" } });
    expect(screen.getByRole("status", { name: "" }).textContent).toContain("Ranking the faces");
    await act(async () => held.release());
  });

  it("steps, selects, and zooms in the viewer by key, and gives the focus back to the card", async () => {
    await open({ faces: FACES() });
    press("ArrowRight");
    press("Enter");
    const viewer = screen.getByTestId("lightbox");
    const zoom = () => within(viewer).getByRole("button", { name: /\(Z\)$/ }).getAttribute("aria-pressed");
    expect(zoom()).toBe("true");
    press("z");
    expect(zoom()).toBe("false");
    press("ArrowRight");
    expect(viewer.textContent).toContain("2 of 4");
    press(" ");
    expect(selected()).toBe("1 selected");
    press("ArrowLeft");
    press("ArrowRight");
    press("?");
    expect(screen.getAllByRole("dialog")).toHaveLength(2);
    press("Escape");
    press("Escape");
    expect(screen.queryByTestId("lightbox")).toBeNull();
    expect(document.activeElement?.getAttribute("data-face")).toBe("f2");
  });

  it("previews the card the pointer rests on", async () => {
    await open({ faces: FACES() });
    vi.useFakeTimers();
    try {
      fireEvent.pointerMove(card("f3"), { pointerType: "mouse", clientX: 5, clientY: 5 });
      await act(async () => void vi.advanceTimersByTime(HOVER_DWELL_MS));
      expect(screen.getByTestId("inspector").getAttribute("data-face")).toBe("f3");
    } finally {
      vi.useRealTimers();
    }
  });

  it("tags no face of the person as the anchor", async () => {
    await open({ faces: FACES() });
    press("ArrowRight");
    press("Enter");
    await waitFor(() => expect(within(screen.getByTestId("lightbox")).getByTestId("face-box")).toBeTruthy());
    expect(screen.getByTestId("lightbox").textContent).toContain("On the photo");
    expect(document.body.textContent).not.toContain("Anchor");
  });
});

describe("a move and what follows it", () => {
  it("drops from the selection only the faces a live run took", async () => {
    await open({ faces: FACES(), movePatch: { outcome: "partial", moved: [{ id: "f1", kind: "face" }], not_attempted: [{ id: "f2", kind: "face", reason: "stopped" }] } });
    await move("f1", "f2");
    expect(screen.getByTestId("move-not-attempted").textContent).toContain("Not reached, the move was stopped");
    await closeReport();
    await waitFor(() => expect(selected()).toBe("0 selected"));
    expect(screen.getByTestId("selected-count").parentElement?.textContent).toBe("0 selected, 1 out of view");
  });

  it("changes nothing after a simulation, the candidate view included", async () => {
    const { posted, reads } = serve({ faces: FACES(), candidates: [candidate], movePatch: { mode: "dry_run", outcome: "simulated" } });
    window.history.replaceState(null, "", workbenchHash("a", "unknown"));
    render(<Workbench status={groupsStatus({ permissions: [] }, true)} />);
    await waitFor(() => expect(screen.getByTestId("candidate-count")).toBeTruthy());
    await navigate(workbenchHash("a", "unknown", "faces"));
    await facesShown();
    await move("f1", "f2");
    await closeReport();
    expect(selected()).toBe("2 selected");
    expect(refreshes(posted)).toBe(0);
    await navigate(workbenchHash("a", "unknown"));
    expect(reads.filter((url) => url.startsWith("/api/candidates"))).toHaveLength(1);
  });

  it("drops the candidate view's result after a live move", async () => {
    const { posted, reads } = serve({ faces: FACES(), candidates: [candidate] });
    window.history.replaceState(null, "", workbenchHash("a", "unknown"));
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("candidate-count")).toBeTruthy());
    await navigate(workbenchHash("a", "unknown", "faces"));
    await facesShown();
    await move("f1");
    await closeReport();
    await waitFor(() => expect(refreshes(posted)).toBe(1));
    await navigate(workbenchHash("a", "unknown"));
    await waitFor(() => expect(reads.filter((url) => url.startsWith("/api/candidates"))).toHaveLength(2));
  });

  it.each([
    ["the candidate view", workbenchHash("a", "unknown")],
    ["the people browser", "#/workbench"],
  ])("reports a move that ended while %s was open", async (_name, away) => {
    const server: Server = { faces: FACES(), movePatch: running() };
    const { posted } = await open(server);
    await move("f1");
    await navigate(away);
    // The people browser shows the progress of the run, as it does a merge's.
    expect(screen.queryByTestId("merge-dialog") !== null).toBe(away === "#/workbench");
    server.polled = moveRun();
    server.faces = server.faces.slice(1);
    await navigate(workbenchHash("a", "unknown", "faces"));
    await waitFor(() => expect(screen.getByTestId("move-undo-open")).toBeTruthy(), { timeout: 4000 });
    await closeReport();
    await waitFor(() => expect(banner()).toContain("Move completed"));
    await waitFor(() => expect(refreshes(posted)).toBe(1));
    await navigate(away);
    await navigate(workbenchHash("a", "unknown", "faces"));
    await facesShown();
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
  });

  it("reports an undo that ended while another view was open", async () => {
    const server: Server = { faces: FACES(), undoPatch: { state: "running", outcome: null }, afterUndo: { undo_run_id: 8 } };
    const { posted } = await open(server);
    await move("f1");
    fireEvent.click(screen.getByTestId("move-undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    await navigate(workbenchHash("a", "unknown"));
    server.polled = { ...undoRun, outcome: "completed", done: { faces_returned: 1 }, remaining: 0, skipped: [] };
    await navigate(workbenchHash("a", "unknown", "faces"));
    await waitFor(() => expect(screen.getByTestId("face-run-headline").textContent).toContain("Undo completed"), { timeout: 4000 });
    await closeReport();
    await waitFor(() => expect(banner()).toContain("Move undone"));
    expect(screen.getByTestId("move-banner").getAttribute("data-tone")).toBe("good");
    // One read of the store for the move, and one for its undo.
    await waitFor(() => expect(refreshes(posted)).toBe(2));
    // The closed report took the run with it.
    await navigate(workbenchHash("a", "unknown"));
    await navigate(workbenchHash("a", "unknown", "faces"));
    await facesShown();
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
  });

  it.each([
    ["live", { kind: "face_move" }, "Moving faces"],
    ["undo", { kind: "face_move_undo" }, "Undoing the move"],
  ] as const)("reattaches this person's running %s run", async (_name, patch, title) => {
    const current = patch.kind === "face_move" ? running() : { ...undoRun, state: "running" as const, outcome: null };
    await open({ faces: FACES(), current, polled: current });
    await waitFor(() => expect(screen.getByRole("dialog").textContent).toContain(title));
  });

  it.each([
    ["refused", "Immich refused the face", "up to 1 face back"],
    ["unanswered", "unverified: the request timed out", "up to 2 faces back"],
  ])("counts a %s face in the undo dialog only where it may have moved", async (_name, error, counted) => {
    const movePatch: Partial<FaceMoveRun> = { outcome: "partial", moved: [{ id: "f1", kind: "face" }], failed: [{ id: "f2", kind: "face", error }], done: { faces_moved: 1 } };
    await open({ faces: FACES(), movePatch });
    await move("f1", "f2");
    fireEvent.click(screen.getByTestId("move-undo-open"));
    expect(screen.getByTestId("move-undo-summary").textContent).toContain(counted);
  });

  it("says the move was undone, or partly, after an undo from its report", async () => {
    const server: Server = { faces: FACES(), afterUndo: { unfinished_undo_id: 8 } };
    const { posted } = await open(server);
    await move("f1");
    await closeReport();
    await waitFor(() => expect(refreshes(posted)).toBe(1));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "View report" })));
    await closeReport();
    expect(refreshes(posted)).toBe(1);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "View report" })));
    fireEvent.click(screen.getByTestId("move-undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Close" })));
    expect(screen.getByTestId("move-unfinished-undo").textContent).toContain("Undo run 8 did not finish");
    expect(screen.getByTestId("move-undo-open").textContent).toBe("Resume undo");
    fireEvent.click(screen.getByTestId("move-undo-open"));
    expect(screen.getByTestId("move-undo-summary").textContent).toContain("Undo run 8 did not finish. Resuming moves what is left back to Person A from Person B.");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await closeReport();
    await waitFor(() => expect(refreshes(posted)).toBe(2));
    expect(banner()).toContain("Move partly undone");
    expect(screen.getByTestId("move-banner").getAttribute("data-tone")).toBe("attention");
  });

  it("says on return that a move was undone elsewhere meanwhile", async () => {
    const server: Server = { faces: FACES() };
    await open(server);
    await move("f1");
    await closeReport();
    await waitFor(() => expect(banner()).toContain("Move completed"));
    await navigate(workbenchHash("a", "unknown"));
    server.polled = moveRun({ undo_run_id: 8 });
    await navigate(workbenchHash("a", "unknown", "faces"));
    await waitFor(() => expect(banner()).toContain("Move undone"));
  });

  it("claims nothing for a simulated undo", async () => {
    const { posted } = await open({ faces: FACES(), undoPatch: { mode: "dry_run", outcome: "simulated", not_attempted: [{ id: "f1", kind: "face", reason: "stopped" }] } });
    await move("f1");
    fireEvent.click(screen.getByTestId("move-undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    expect(screen.getByTestId("undo-not-attempted").textContent).toContain("Not reached, the undo was stopped");
    expect(screen.queryByTestId("undo-remaining")).toBeNull();
    expect(screen.queryByTestId("undo-cover")).toBeNull();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Close" })));
    await closeReport();
    await waitFor(() => expect(refreshes(posted)).toBe(1));
  });

  it("says an undo that failed only on the cover can be run again", async () => {
    const patch: Partial<FaceMoveUndoRun> = { outcome: "partial", cover: "failed", remaining: 0, skipped: [], returned: [{ id: "f1", kind: "face" }], failed: [{ id: "a", kind: "feature_face", error: "Refused" }] };
    await open({ faces: FACES(), undoPatch: patch });
    await move("f1");
    fireEvent.click(screen.getByTestId("move-undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    expect(screen.getByTestId("face-run-headline").textContent).toBe("Undo moved every face back, but the cover picture could not be put back");
    expect(screen.getByTestId("undo-cover-retry").textContent).toContain("can be run again");
  });

  it("lists a face that may have moved, and no undo link for a late report over another dialog", async () => {
    const server: Server = { faces: FACES(), movePatch: { outcome: "partial", moved: [], failed: [{ id: "f1", kind: "face", error: "unverified: timed out" }] } };
    await open(server);
    await move("f1");
    expect(screen.getByTestId("move-in-flight").textContent).toContain("unverified: timed out");
    expect(screen.queryByTestId("move-maybe-made")).toBeNull();
    await closeReport();
    const held = deferred();
    server.runHeld = held.promise;
    fireEvent.click(screen.getByRole("button", { name: "View report" }));
    fireEvent.click(card("f2"));
    press("m");
    await act(async () => held.release());
    expect(dialog().textContent).toContain("From");
    expect(screen.getByTestId("move-send")).toBeTruthy();
  });

  it("says a person may have been created where the create was not answered", async () => {
    const lost = { id: "new_person", kind: "new_person", error: "unverified: no answer" } as const;
    await open({ faces: FACES(), movePatch: { outcome: "failed", moved: [], new_person: { name: null }, target_id: null, target: null, failed: [lost] } });
    await move("f1");
    expect(screen.getByTestId("move-maybe-made").textContent).toContain("a person may have been created");
  });

  it("says a person may have been created where the create was interrupted", async () => {
    await open({ faces: FACES(), movePatch: { outcome: "interrupted", moved: [], new_person: { name: null }, target_id: null, target: null, in_flight: [{ id: "new_person", kind: "new_person" }] } });
    await move("f1");
    expect(screen.getByTestId("move-maybe-made").textContent).toBe("a person may have been created. It has no faces, and Immich removes such a person at night.");
    expect(screen.queryByTestId("move-in-flight")).toBeNull();
  });

  it("reads the store again when a move is refused as not ready", async () => {
    const { reads } = await open({ faces: FACES(), moveAnswer: { code: 503, body: { detail: "Not ready" } } });
    const before = reads.filter((url) => url === "/api/store").length;
    await move("f1");
    await waitFor(() => expect(reads.filter((url) => url === "/api/store").length).toBeGreaterThan(before));
  });

  it("tells an unnamed person apart, and keeps the chosen one in view", async () => {
    await open({ faces: FACES() });
    fireEvent.click(card("f1"));
    press("m");
    const found = () => within(screen.getByTestId("move-search"));
    await waitFor(() => expect(found().getAllByRole("radio")).toHaveLength(2));
    fireEvent.click(found().getByRole("radio", { name: /an unnamed person \(u\)/ }));
    expect(screen.getByTestId("move-to").textContent).toBe("To: an unnamed person (u), 12 faces");
    expect(screen.getByTestId("move-to").querySelector("img")).toBeTruthy();
    expect(screen.getByTestId("move-send").textContent).toBe("Move 1 face to an unnamed person (u)");
    fireEvent.change(screen.getByRole("searchbox", { name: "Search all people" }), { target: { value: "nobody" } });
    await waitFor(() => expect(found().queryByRole("radio", { name: /Person C/ })).toBeNull());
    expect((found().getByRole("radio", { name: /an unnamed person \(u\)/ }) as HTMLInputElement).checked).toBe(true);
    fireEvent.click(screen.getByRole("radio", { name: "New person" }));
    expect(screen.getByTestId("move-to").textContent).toBe("To: a new unnamed person");
    expect(screen.getByTestId("move-send").textContent).toBe("Move 1 face to a new unnamed person");
    await sendMove();
    await waitFor(() => expect(screen.getByTestId("move-people").textContent).toContain("to a new unnamed person (n), 1 face"));
  });
});

describe("the focus across a switch of view", () => {
  it("stays on the switch", async () => {
    await open({ faces: FACES() });
    const radio = (name: string) => screen.getByRole("radio", { name });
    radio("Candidates").focus();
    await act(async () => fireEvent.click(radio("Candidates")));
    await waitFor(() => expect(document.activeElement).toBe(radio("Candidates")));
    await act(async () => fireEvent.click(radio("This person's faces")));
    await waitFor(() => expect(document.activeElement).toBe(radio("This person's faces")));
  });

  it("returns the candidate grid to where it was scrolled", async () => {
    const scrollTo = vi.fn();
    Object.defineProperty(HTMLElement.prototype, "scrollTo", { value: scrollTo, configurable: true, writable: true });
    serve({ faces: FACES(), candidates: [candidate] });
    window.history.replaceState(null, "", workbenchHash("a", "unknown"));
    render(<Workbench status={status} />);
    const grid = await screen.findByTestId("grid");
    Object.defineProperty(grid, "scrollTop", { value: 120, configurable: true });
    fireEvent.scroll(grid);
    await navigate(workbenchHash("a", "unknown", "faces"));
    await navigate(workbenchHash("a", "unknown"));
    await waitFor(() => expect(scrollTo).toHaveBeenCalledWith({ top: 120 }));
    Reflect.deleteProperty(HTMLElement.prototype, "scrollTo");
  });
});

const AWAY = [
  ["the candidate view", workbenchHash("a", "unknown")],
  ["the people browser", "#/workbench"],
  ["another person", workbenchHash("b", "unknown", "faces")],
] as const;
const OTHERS = () => [face("g1", 0.9), face("g2", 0.5)];
const candidateReads = (reads: string[]) => reads.filter((url) => url.startsWith("/api/candidates")).length;
const report = () => act(async () => fireEvent.click(screen.getByRole("button", { name: "View report" })));

describe("a move left before it ended", () => {
  it.each(AWAY)("tells one answered after it was left for %s, and reads the store once", async (_name, away) => {
    const start = deferred();
    const server: Server = { faces: FACES(), others: OTHERS(), candidates: [candidate], startHeld: start.promise };
    const { posted } = await open(server);
    await move("f1");
    await navigate(away);
    await act(async () => start.release());
    await waitFor(() => expect(refreshes(posted)).toBe(1));
    if (away === "#/workbench") {
      expect(screen.getByTestId("face-run-headline").textContent).toContain("completed");
      await closeReport();
    } else {
      expect(screen.queryByTestId("merge-dialog")).toBeNull();
      expect(banner()).toContain("Move completed");
      await report();
      await closeReport();
      fireEvent.click(within(screen.getByTestId("move-banner")).getByRole("button", { name: "Dismiss" }));
    }
    expect(screen.queryByTestId("move-banner")).toBeNull();
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
    expect(refreshes(posted)).toBe(1);
  });

  it.each(AWAY)("tells a refusal that arrived after it was left for %s", async (_name, away) => {
    const start = deferred();
    const server: Server = { faces: FACES(), others: OTHERS(), startHeld: start.promise, moveAnswer: { code: 409, body: { detail: "Another run is active" } } };
    const { posted } = await open(server);
    await move("f1");
    await navigate(away);
    await act(async () => start.release());
    const note = screen.getByTestId("move-not-started");
    expect(note.textContent).toContain("Person A: The move did not start: Another run is active");
    await navigate(workbenchHash("a", "unknown", "faces"));
    await facesShown();
    expect(document.body.textContent).toContain("The move did not start: Another run is active");
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    await navigate(away);
    expect(screen.queryByTestId("move-not-started")).toBeNull();
    expect(refreshes(posted)).toBe(0);
  });

  it("opens the report of one answered after the faces were shown again", async () => {
    const start = deferred();
    const server: Server = { faces: FACES(), startHeld: start.promise };
    const { posted } = await open(server);
    await move("f1");
    await navigate(workbenchHash("a", "unknown"));
    await navigate(workbenchHash("a", "unknown", "faces"));
    await facesShown();
    fireEvent.click(card("f2"));
    expect((screen.getByRole("button", { name: "Move to... (M)" }) as HTMLButtonElement).disabled).toBe(true);
    await act(async () => start.release());
    expect(screen.getByTestId("face-run-headline").textContent).toContain("completed");
    await waitFor(() => expect(refreshes(posted)).toBe(1));
  });

  it.each([
    ["live", {}, 1],
    ["simulated", { mode: "dry_run", outcome: "simulated" }, 0],
  ] as const)("follows a %s run to its end over the people browser", async (_name, patch, reads) => {
    const server: Server = { faces: FACES(), movePatch: running() };
    const { posted } = await open(server);
    await move("f1");
    await navigate("#/workbench");
    server.polled = moveRun(patch);
    await waitFor(() => expect(screen.getByTestId("face-run-headline")).toBeTruthy(), { timeout: 4000 });
    await act(async () => undefined);
    expect(refreshes(posted)).toBe(reads);
  });

  it("reads the store once for a move whose report is left open, and once for a simulated undo of it none", async () => {
    const server: Server = { faces: FACES(), undoPatch: { mode: "dry_run", outcome: "simulated" } };
    const { posted } = await open(server);
    await move("f1");
    await waitFor(() => expect(refreshes(posted)).toBe(1));
    fireEvent.click(screen.getByTestId("move-undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    await navigate(workbenchHash("a", "unknown"));
    await navigate(workbenchHash("a", "unknown", "faces"));
    await waitFor(() => expect(screen.getByTestId("merge-dialog")).toBeTruthy());
    await closeReport();
    expect(refreshes(posted)).toBe(1);
  });

  it("searches the candidates again when the run ends under them, and holds their keys under its report", async () => {
    const server: Server = { faces: FACES(), candidates: [candidate], movePatch: running() };
    const { reads } = await open(server);
    await move("f1");
    await navigate(workbenchHash("a", "unknown"));
    await waitFor(() => expect(screen.getByTestId("candidate-count")).toBeTruthy());
    expect(screen.queryByTestId("move-banner")).toBeNull();
    server.polled = moveRun();
    await waitFor(() => expect(screen.getByTestId("move-banner")).toBeTruthy(), { timeout: 4000 });
    await waitFor(() => expect(candidateReads(reads)).toBe(2));
    await report();
    press("?");
    expect(screen.queryAllByRole("dialog")).toHaveLength(1);
  });

  it.each([
    ["move", false],
    ["undo", true],
  ])("keeps following a newer move when the report of an older %s is closed", async (_name, undone) => {
    const server: Server = { faces: FACES() };
    const { posted } = await open(server);
    await move("f1");
    if (undone) {
      fireEvent.click(screen.getByTestId("move-undo-open"));
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    }
    const read = undone ? 2 : 1;
    await waitFor(() => expect(refreshes(posted)).toBe(read));
    await navigate(workbenchHash("a", "unknown"));
    server.current = { ...running(), run_id: "9", journal_id: 9 };
    await navigate(workbenchHash("a", "unknown", "faces"));
    await waitFor(() => expect(dialog()).toBeTruthy());
    await closeReport();
    expect(screen.getByRole("progressbar")).toBeTruthy();
    expect(document.body.textContent).not.toContain("Move failed");
    server.polled = moveRun({ run_id: "9", journal_id: 9 });
    await waitFor(() => expect(headline()).toContain("Move completed"), { timeout: 4000 });
    await waitFor(() => expect(refreshes(posted)).toBe(read + 1));
    await closeReport();
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
    expect(refreshes(posted)).toBe(read + 1);
  });

  it.each([
    ["move", false],
    ["undo", true],
  ])("tells a newer move that ended behind an older %s report, once, when that is closed", async (_name, undone) => {
    const server: Server = { faces: FACES() };
    const { posted } = await open(server);
    await move("f1");
    if (undone) {
      fireEvent.click(screen.getByTestId("move-undo-open"));
      await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    }
    const read = undone ? 2 : 1;
    await waitFor(() => expect(refreshes(posted)).toBe(read));
    await navigate(workbenchHash("a", "unknown"));
    server.current = { ...running(), run_id: "9", journal_id: 9 };
    await navigate(workbenchHash("a", "unknown", "faces"));
    server.polled = moveRun({ run_id: "9", journal_id: 9, totals: { faces: 7 }, done: { faces_moved: 7 } });
    await waitFor(() => expect(refreshes(posted)).toBe(read + 1), { timeout: 4000 });
    await closeReport();
    expect(dialog().textContent).toContain("Run 9");
    if (undone) expect(screen.queryByTestId("move-banner")).toBeNull();
    await closeReport();
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
    expect(banner()).toContain("7 of 7 faces");
    fireEvent.click(within(screen.getByTestId("move-banner")).getByRole("button", { name: "Dismiss" }));
    await navigate("#/workbench");
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
    expect(screen.queryByTestId("move-banner")).toBeNull();
  });

  it.each(["running", "done"] as const)("tells a newer %s undo of the move once the older undo's report is closed", async (state) => {
    const server: Server = { faces: FACES(), undoPatch: { outcome: "partial" } };
    const { posted } = await open(server);
    await move("f1");
    fireEvent.click(screen.getByTestId("move-undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    await waitFor(() => expect(refreshes(posted)).toBe(2));
    await navigate(workbenchHash("a", "unknown"));
    const resumed: FaceMoveUndoRun = { ...undoRun, run_id: "9", journal_id: 9 };
    server.current = { ...resumed, state: "running", outcome: null };
    await navigate(workbenchHash("a", "unknown", "faces"));
    await waitFor(() => expect(dialog().textContent).toContain("Run 8"));
    if (state === "done") {
      server.polled = resumed;
      await waitFor(() => expect(refreshes(posted)).toBe(3), { timeout: 4000 });
    }
    await closeReport();
    if (state === "running") {
      expect(screen.getByRole("progressbar")).toBeTruthy();
      server.polled = resumed;
      await waitFor(() => expect(dialog().textContent).toContain("Run 9"), { timeout: 4000 });
    }
    expect(dialog().textContent).toContain("Run 9");
    expect(dialog().textContent).not.toContain("Run 8");
    await closeReport();
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
    expect(banner()).toContain("Move completed");
  });

  it("follows a run another view or a reload finds running", async () => {
    const server: Server = { faces: FACES(), current: running() };
    serve(server);
    window.history.replaceState(null, "", "#/workbench");
    render(<Workbench status={status} />);
    await waitFor(() => expect(screen.getByTestId("merge-dialog")).toBeTruthy());
  });
});

describe("the answers of two people", () => {
  const onB = async () => {
    await navigate(workbenchHash("b", "unknown", "faces"));
    await waitFor(() => expect(cards()).toContain("g1"));
  };
  const onA = async () => {
    await navigate(workbenchHash("a", "unknown", "faces"));
    await waitFor(() => expect(cards()).toContain("f3"));
  };

  it("counts nothing of one person on another", async () => {
    const reply = deferred();
    await open({ faces: FACES(), others: OTHERS(), confirmReplies: [{ after: reply.promise, code: 200, body: {} }] });
    press("c");
    await onB();
    expect(counted()).toBe("2 of 2 faces shown");
    expect(document.body.textContent).not.toContain("1 confirmed");
    await act(async () => reply.release());
  });

  it("shows a refusal on its own person only, whatever is answered elsewhere since", async () => {
    const reply = deferred();
    await open({ faces: FACES(), others: OTHERS(), confirmReplies: [{ after: reply.promise, code: 500, body: { detail: "Store is busy" } }] });
    press("c");
    await onB();
    await act(async () => reply.release());
    expect(document.body.textContent).not.toContain("Store is busy");
    expect(selected()).toBe("0 selected");
    await act(async () => void press("c"));
    await onA();
    expect(document.body.textContent).toContain("The answer could not be stored: Store is busy");
  });

  it("adds up the faces of several refused answers", async () => {
    const reply = deferred();
    await open({
      faces: FACES(),
      others: OTHERS(),
      confirmReplies: [
        { after: reply.promise, code: 500, body: { detail: "Store is busy" } },
        { code: 500, body: { detail: "Store is gone" } },
      ],
    });
    fireEvent.click(card("f1"));
    fireEvent.click(card("f2"));
    press("c");
    fireEvent.click(card("f3"));
    press("c");
    await onB();
    await act(async () => reply.release());
    await onA();
    await waitFor(() => expect(selected()).toBe("3 selected"));
    expect(document.body.textContent).toContain("Store is busy");
    expect(document.body.textContent).toContain("Store is gone");
  });

  it("keeps the selection of one person off another", async () => {
    await open({ faces: FACES(), others: OTHERS() });
    fireEvent.click(card("f1"));
    await onB();
    expect(screen.getByTestId("selected-count").parentElement?.textContent).toBe("0 selected");
  });
});

describe("what a switch of view keeps", () => {
  it("is the order and the focused face, and an order change starts at the first card", async () => {
    await open({ faces: FACES() });
    fireEvent.click(card("f3"));
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "closer_to_other" } });
    await waitFor(() => expect(cards()).toEqual(["f4", "f3", "f2", "f1"]));
    expect(screen.getByTestId("inspector").getAttribute("data-face")).toBe("f4");
    fireEvent.click(card("f2"));
    await navigate(workbenchHash("a", "unknown"));
    await navigate(workbenchHash("a", "unknown", "faces"));
    await waitFor(() => expect(cards()).toEqual(["f4", "f3", "f2", "f1"]));
    expect((screen.getByRole("combobox") as HTMLSelectElement).value).toBe("closer_to_other");
    expect(screen.getByTestId("inspector").getAttribute("data-face")).toBe("f2");
  });

  it("is a take-back given while the first answer was on its way", async () => {
    const first = deferred();
    const second = deferred();
    await open({
      faces: FACES(),
      confirmReplies: [
        { after: first.promise, code: 200, body: {} },
        { after: second.promise, code: 200, body: {} },
      ],
    });
    press("c");
    fireEvent.click(screen.getByRole("button", { name: "1 confirmed" }));
    await waitFor(() => expect(cards()).toEqual(["f1", "f2", "f3", "f4"]));
    fireEvent.focus(card("f1"));
    press("c");
    await act(async () => first.release());
    expect(document.body.textContent).not.toContain("1 confirmed");
    await act(async () => second.release());
  });
});

const headline = () => screen.queryByTestId("face-run-headline")?.textContent ?? "";
const moveButton = () => screen.getByRole("button", { name: "Move to... (M)" }) as HTMLButtonElement;
const cancel = () => act(async () => fireEvent.click(within(dialog()).getByRole("button", { name: "Cancel" })));

// Coming back to the tab reads the run slot at once, so a test need not wait for the next poll.
const comeBack = () => act(async () => void document.dispatchEvent(new Event("visibilitychange")));

describe("a run that starts while the faces view is open", () => {
  it.each([
    ["a merge", () => ({ ...moveRun({ state: "running", outcome: null }), kind: "merge", run_id: "3" }) as unknown as ActiveRun, "A workbench merge"],
    ["a move of this person", () => running(), "A face move"],
    ["a move of another person", () => moveRun({ state: "running", outcome: null, person_id: "c" }), "A face move"],
  ])("holds off moving for %s, opens nothing, and reads the faces again when it ends", async (_name, started, named) => {
    const server: Server = { faces: FACES() };
    const { reads } = await open(server);
    fireEvent.click(card("f1"));
    expect(moveButton().disabled).toBe(false);
    server.current = started();
    await comeBack();
    const note = `${named} is active, so no faces can move until it ends.`;
    expect([moveButton().disabled, moveButton().title]).toEqual([true, note]);
    expect(screen.getByTestId("other-run-note").textContent).toBe(note);
    expect(screen.queryByTestId("merge-dialog")).toBeNull();

    const ranked = () => reads.filter((url) => url.startsWith("/api/people/a/outliers")).length;
    const before = ranked();
    server.current = undefined;
    await comeBack();
    expect(screen.queryByTestId("other-run-note")).toBeNull();
    expect(moveButton().disabled).toBe(false);
    await waitFor(() => expect(ranked()).toBe(before + 1));
  });

  it("stays named, and ranks once, for the person switched to while it goes on", async () => {
    const server: Server = { faces: FACES(), others: OTHERS() };
    const { reads } = await open(server);
    server.current = { ...moveRun({ state: "running", outcome: null }), kind: "merge", run_id: "3" } as unknown as ActiveRun;
    await comeBack();
    const note = "A workbench merge is active, so no faces can move until it ends.";
    expect(screen.getByTestId("other-run-note").textContent).toBe(note);

    await navigate(workbenchHash("b", "unknown", "faces"));
    await waitFor(() => expect(cards()).toContain("g1"));
    await act(async () => new Promise((settle) => setTimeout(settle, 50)));
    expect(screen.getByTestId("other-run-note").textContent).toBe(note);
    expect(reads.filter((url) => url.startsWith("/api/people/b/outliers"))).toHaveLength(1);
  });

  it("is not what its own move is, which leaves moving on as soon as its report closes", async () => {
    const server: Server = { faces: FACES(), movePatch: running() };
    await open(server);
    await move("f1");
    // The slot's answer stays behind the run's own, so only the run's end can free the action.
    server.current = running();
    await comeBack();
    expect(screen.queryByTestId("other-run-note")).toBeNull();
    server.polled = moveRun();
    await waitFor(() => expect(headline()).toContain("completed"), { timeout: 4000 });
    await closeReport();
    fireEvent.click(card("f2"));
    expect(screen.queryByTestId("other-run-note")).toBeNull();
    expect(moveButton().disabled).toBe(false);
  });
});

describe("one dialog for each run", () => {
  it("draws the run that became known behind a confirmation once that is closed", async () => {
    const current = deferred();
    const server: Server = { faces: FACES(), current: running(), currentHeld: current.promise };
    await open(server);
    fireEvent.click(card("f1"));
    await waitFor(() => expect(moveButton().disabled).toBe(false));
    press("m");
    expect(screen.getByTestId("move-send")).toBeTruthy();
    await act(async () => current.release());
    server.current = undefined;
    await cancel();
    expect(dialog().textContent).toContain("Moving faces");
    server.polled = moveRun();
    await waitFor(() => expect(headline()).toContain("completed"), { timeout: 4000 });
    await closeReport();
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
  });

  it("draws the run that became known behind an old report once that is closed", async () => {
    const server: Server = { faces: FACES() };
    await open(server);
    await move("f1");
    await closeReport();
    await navigate(workbenchHash("a", "unknown"));
    const current = deferred();
    server.current = moveRun({ run_id: "9", journal_id: 9, state: "running", outcome: null });
    server.currentHeld = current.promise;
    await navigate(workbenchHash("a", "unknown", "faces"));
    await act(async () => fireEvent.click(await screen.findByRole("button", { name: "View report" })));
    await act(async () => current.release());
    await closeReport();
    expect(dialog().textContent).toContain("Moving faces");
  });
});

describe("a late or refused answer", () => {
  it.each([
    ["left open", false],
    ["closed", true],
  ])("to Stop reopens no run whose report is %s", async (_name, close) => {
    const stop = deferred();
    const server: Server = { faces: FACES(), movePatch: running(), stopHeld: stop.promise };
    await open(server);
    await move("f1");
    fireEvent.click(screen.getByRole("button", { name: /^Stop/ }));
    server.polled = moveRun();
    await waitFor(() => expect(headline()).toContain("completed"), { timeout: 4000 });
    if (close) await closeReport();
    await act(async () => stop.release());
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.queryByTestId("merge-dialog") === null).toBe(close);
  });

  it("to Stop that says done reopens no report that was closed", async () => {
    const stop = deferred();
    const server: Server = { faces: FACES(), movePatch: running(), stopHeld: stop.promise, stopAnswer: moveRun() };
    await open(server);
    await move("f1");
    fireEvent.click(screen.getByRole("button", { name: /^Stop/ }));
    server.polled = moveRun();
    await waitFor(() => expect(headline()).toContain("completed"), { timeout: 4000 });
    await closeReport();
    await act(async () => stop.release());
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
  });

  it("to Stop that lands with the final poll leaves the run ended", async () => {
    const answers = deferred();
    const server: Server = { faces: FACES(), movePatch: running() };
    const { posted, reads } = await open(server);
    await move("f1");
    server.runHeld = answers.promise;
    server.stopHeld = answers.promise;
    server.polled = moveRun();
    // The dialog and the owner each have a read in flight before Stop is pressed.
    await waitFor(() => expect(reads.filter((url) => url === "/api/merge/7").length).toBeGreaterThan(1), { timeout: 4000 });
    fireEvent.click(screen.getByRole("button", { name: /^Stop/ }));
    await act(async () => answers.release());
    expect(headline()).toContain("completed");
    await waitFor(() => expect(refreshes(posted)).toBe(1));
  });

  it("to Stop that lands with the final poll leaves the undo ended", async () => {
    const answers = deferred();
    const server: Server = { faces: FACES(), undoPatch: { state: "running", outcome: null } };
    const { posted, reads } = await open(server);
    await move("f1");
    await waitFor(() => expect(refreshes(posted)).toBe(1));
    fireEvent.click(screen.getByTestId("move-undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    server.runHeld = answers.promise;
    server.stopHeld = answers.promise;
    server.polled = { ...undoRun, outcome: "completed", done: { faces_returned: 1 }, remaining: 0, skipped: [] };
    await waitFor(() => expect(reads.filter((url) => url === "/api/merge/8").length).toBeGreaterThan(1), { timeout: 4000 });
    fireEvent.click(screen.getByRole("button", { name: /^Stop/ }));
    await act(async () => answers.release());
    expect(headline()).toContain("Undo completed");
    await waitFor(() => expect(refreshes(posted)).toBe(2));
  });

  it("to Stop reopens no undo that has ended", async () => {
    const stop = deferred();
    const server: Server = { faces: FACES(), undoPatch: { state: "running", outcome: null }, stopHeld: stop.promise };
    await open(server);
    await move("f1");
    fireEvent.click(screen.getByTestId("move-undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    fireEvent.click(screen.getByRole("button", { name: /^Stop/ }));
    server.polled = { ...undoRun, outcome: "completed", done: { faces_returned: 1 }, remaining: 0, skipped: [] };
    await waitFor(() => expect(headline()).toContain("Undo completed"), { timeout: 4000 });
    await act(async () => stop.release());
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  it("to a start leaves the next move free", async () => {
    await open({ faces: FACES(), moveAnswer: { code: 409, body: { detail: "Another run is active" } } });
    await move("f1");
    await cancel();
    expect(moveButton().disabled).toBe(false);
  });

  it("to a start is told by the open dialog alone", async () => {
    await open({ faces: FACES(), moveAnswer: { code: 409, body: { detail: "Another run is active" } } });
    await move("f1");
    await cancel();
    expect(document.body.textContent).not.toContain("did not start");
    await navigate(workbenchHash("a", "unknown"));
    expect(screen.queryByTestId("move-not-started")).toBeNull();
  });
});

describe("what follows a move left behind", () => {
  it("keeps the candidates selected through the search that follows", async () => {
    const server: Server = { faces: FACES(), candidates: [candidate], movePatch: running() };
    const { reads } = await open(server);
    await move("f1");
    await navigate(workbenchHash("a", "unknown"));
    await waitFor(() => expect(screen.getByTestId("candidate-count")).toBeTruthy());
    fireEvent.click(document.querySelector('[data-candidate-id="c"]')!);
    expect(screen.getByRole("button", { name: /^Merge 1/ })).toBeTruthy();
    server.polled = moveRun();
    await waitFor(() => expect(candidateReads(reads)).toBe(2), { timeout: 4000 });
    await waitFor(() => expect(screen.getByRole("button", { name: /^Merge 1/ })).toBeTruthy());
  });

  it("carries no candidate selection to another person", async () => {
    const server: Server = { faces: FACES(), candidates: [candidate], movePatch: running() };
    const { reads } = await open(server);
    await move("f1");
    await navigate(workbenchHash("a", "unknown"));
    await waitFor(() => expect(screen.getByTestId("candidate-count")).toBeTruthy());
    fireEvent.click(document.querySelector('[data-candidate-id="c"]')!);
    const held = deferred();
    const served = globalThis.fetch;
    let asked = 0;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (!url.startsWith("/api/candidates") || !url.includes("anchor=b")) return served(url, init);
      asked += 1;
      return held.promise.then(() => served(url, init));
    });
    server.polled = moveRun();
    await navigate(workbenchHash("b", "unknown"));
    // The move ends and the search for B starts again before B's first result arrives.
    await waitFor(() => expect(asked).toBe(2), { timeout: 4000 });
    await act(async () => held.release());
    await waitFor(() => expect(screen.getByTestId("candidate-count")).toBeTruthy());
    await waitFor(() => expect(candidateReads(reads)).toBeGreaterThan(1));
    expect(screen.queryByRole("button", { name: /^Merge 1/ })).toBeNull();
  });

  it("says that the store could not be read again", async () => {
    await open({ faces: FACES(), refreshAnswer: { code: 500, body: { detail: "No disk" } } });
    await move("f1");
    await waitFor(() => expect(screen.getByTestId("move-refresh-note").textContent).toContain("No disk"));
  });

  it("holds the keys of another person's faces under its report, and is not told again over the people browser", async () => {
    const start = deferred();
    const server: Server = { faces: FACES(), others: OTHERS(), startHeld: start.promise };
    const { posted } = await open(server);
    await move("f1");
    await navigate(workbenchHash("b", "unknown", "faces"));
    await waitFor(() => expect(cards()).toContain("g1"));
    await act(async () => start.release());
    await report();
    await act(async () => void press("c"));
    expect(confirmations(posted)).toEqual([]);
    await navigate("#/workbench");
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
  });

  it.each(AWAY)("offers nothing to dismiss on %s while the undo runs, then tells its end", async (_name, away) => {
    const server: Server = { faces: FACES(), others: OTHERS(), undoPatch: { state: "running", outcome: null } };
    const { posted } = await open(server);
    await move("f1");
    await waitFor(() => expect(refreshes(posted)).toBe(1));
    fireEvent.click(screen.getByTestId("move-undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    await navigate(away);
    expect(screen.queryByTestId("move-banner")).toBeNull();
    expect(screen.queryByRole("button", { name: "Dismiss" })).toBeNull();
    server.polled = { ...undoRun, outcome: "completed", done: { faces_returned: 1 }, remaining: 0, skipped: [] };
    await waitFor(() => expect(refreshes(posted)).toBe(2), { timeout: 4000 });
    if (away !== "#/workbench") expect(banner()).toContain("Undo completed");
  });

  it("keeps the progress of an undo started from the banner's report", async () => {
    const start = deferred();
    const server: Server = { faces: FACES(), startHeld: start.promise, undoPatch: { state: "running", outcome: null } };
    const { posted } = await open(server);
    await move("f1");
    await navigate(workbenchHash("a", "unknown"));
    await act(async () => start.release());
    await report();
    fireEvent.click(screen.getByTestId("move-undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    expect(screen.getByRole("progressbar")).toBeTruthy();
    expect(screen.queryByTestId("move-banner")).toBeNull();
    server.polled = { ...undoRun, outcome: "completed", done: { faces_returned: 1 }, remaining: 0, skipped: [] };
    await waitFor(() => expect(headline()).toContain("Undo completed"), { timeout: 4000 });
    await closeReport();
    expect(banner()).toContain("Undo completed");
    await waitFor(() => expect(refreshes(posted)).toBe(2));
  });

  it("closes an undo started from an old report with that report", async () => {
    await open({ faces: FACES() });
    await move("f1");
    await closeReport();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "View report" })));
    fireEvent.click(screen.getByTestId("move-undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    await closeReport();
    await closeReport();
    expect(screen.queryByTestId("merge-dialog")).toBeNull();
  });
});

const noPerson = () => fireEvent.click(screen.getByRole("radio", { name: "No person" }));
const note = () => screen.getByTestId("move-none-note").classList.contains("invisible");

async function unassign(...ids: string[]): Promise<void> {
  for (const id of ids) fireEvent.click(card(id));
  press("m");
  noPerson();
  await sendMove();
}

const held = (holding: Partial<NonNullable<FaceMoveRun["holding"]>>): Partial<FaceMoveRun> => ({
  holding: { id: HOLDING_ID, faces: 1, deleted: true, delete_sent: true, ...holding },
});

describe("a move to no person", () => {
  const readsHolding = (reads: string[]) => reads.filter((url) => url.includes(HOLDING_ID));
  const heading = () => screen.getByTestId("face-run-headline").textContent;

  it("sends unassign, says where the faces go, and reports without the holding person", async () => {
    const { posted, reads } = await open({ faces: FACES() }, FULL);
    fireEvent.click(card("f1"));
    fireEvent.click(card("f2"));
    press("m");
    expect(note()).toBe(true);
    noPerson();
    expect(note()).toBe(false);
    expect(screen.getByTestId("move-none-note").textContent).toBe(
      "The faces are left on no person. Immich's face recognition can put them on a person again, this one included, the next time it runs.",
    );
    expect(screen.getByTestId("move-to").textContent).toBe("To: no person");
    expect(screen.getByTestId("move-send").textContent).toBe("Return 2 faces to unassigned");
    await sendMove();
    expect(posted.filter((each) => each.path === "/api/face-moves").map((each) => each.body)).toEqual([{ person_id: "a", face_ids: ["f1", "f2"], unassign: true }]);
    expect(screen.getByTestId("move-people").textContent).toContain("From Person A to no person, started");
    expect(screen.getByTestId("move-moved").textContent).toContain("Returned to unassigned");
    expect(screen.queryByRole("link", { name: /Open / })).toBeNull();
    expect(screen.queryByTestId("move-holding")).toBeNull();
    expect(screen.queryByTestId("move-holding-unknown")).toBeNull();
    await closeReport();
    await waitFor(() => expect(cards()).toEqual(["f3", "f4"]));
    await waitFor(() => expect(selected()).toBe("0 selected"));
    expect(banner()).toContain("2 of 2 faces from Person A to no person");
    expect(readsHolding(reads)).toEqual([]);
  });

  it.each([
    ["face.update", ["person.create", "person.delete"]],
    ["person.create", ["face.update", "person.delete"]],
    ["person.delete", ["face.update", "person.create"]],
  ])("is off for a key that holds only %s, naming the rest", async (held, missing) => {
    await open({ faces: FACES() }, groupsStatus({ permissions: [held] }));
    fireEvent.click(card("f1"));
    press("m");
    noPerson();
    expect(screen.getByTestId("move-blocked").textContent).toContain(`The API key lacks ${missing.join(", ")}, which moving faces needs.`);
    expect((screen.getByTestId("move-send") as HTMLButtonElement).disabled).toBe(true);
  });

  it("is simulated with dry run on, and says so of the faces", async () => {
    await open({ faces: FACES(), movePatch: { mode: "dry_run", outcome: "simulated" } }, groupsStatus({ permissions: [] }, true));
    fireEvent.click(card("f1"));
    press("m");
    noPerson();
    expect(screen.getByTestId("move-send").textContent).toBe("Simulate move");
    await sendMove();
    expect(screen.getByTestId("move-moved").textContent).toContain("Returned to unassigned");
    expect(screen.getByTestId("move-simulated").textContent).toBe("A simulation sends nothing to Immich, so there is nothing to undo.");
    expect(screen.queryByTestId("move-holding")).toBeNull();
  });

  it("says where the faces are when the holding person was not deleted", async () => {
    const movePatch: Partial<FaceMoveRun> = {
      outcome: "partial",
      ...held({ deleted: false, delete_sent: false }),
      failed: [{ id: HOLDING_ID, kind: "holding", error: "The holding person was not deleted: Immich answered HTTP 400" }],
    };
    const { reads } = await open({ faces: FACES(), movePatch }, FULL);
    await unassign("f1");
    expect(screen.getByTestId("move-holding").textContent).toBe(
      'The faces taken off the person are on a hidden person named "ImmichMerge holding" in Immich. Undo this move to put them back, or delete that person in Immich to leave them unassigned.',
    );
    expect(screen.getByTestId("move-moved").textContent).toContain("Taken off the person");
    expect(screen.getByTestId("move-failed").textContent).toContain("Holding person");
    expect(heading()).toBe("Move finished, but some faces may not be unassigned");
    expect(screen.getByTestId("move-undo-open")).toBeTruthy();
    expect(readsHolding(reads)).toEqual([]);
  });

  it("says the delete of the holding person could not be checked", async () => {
    await open({ faces: FACES(), movePatch: { outcome: "failed", ...held({ deleted: null }) } }, FULL);
    await unassign("f1");
    expect(screen.getByTestId("move-holding").textContent).toBe(
      'The request to delete the hidden person named "ImmichMerge holding" was sent, but whether it took effect could not be checked. Look for that person in Immich. If it is there, undo this move to put the faces back, or delete that person to leave them unassigned.',
    );
    expect(screen.getByTestId("move-moved").textContent).toContain("Taken off the person");
  });

  it("says only that the faces may be there where none was confirmed to have landed", async () => {
    await open({ faces: FACES(), movePatch: { outcome: "interrupted", moved: [], ...held({ faces: 0, deleted: null, delete_sent: false }), in_flight: [{ id: "f1", kind: "face" }] } }, FULL);
    await unassign("f1");
    expect(screen.getByTestId("move-holding").textContent).toContain("may be on a hidden person");
  });

  it.each<[string, Partial<FaceMoveRun>]>([
    ["unanswered", { outcome: "failed", failed: [{ id: "holding", kind: "holding", error: "unverified: no answer" }] }],
    ["interrupted", { outcome: "interrupted", in_flight: [{ id: "holding", kind: "holding", action: "create" }] }],
  ])("says a holding person may exist where its create was %s", async (_name, patch) => {
    await open({ faces: FACES(), movePatch: { ...patch, moved: [], target_id: null, target_created: false, ...held({ id: null, faces: 0, deleted: null, delete_sent: false }) } }, FULL);
    await unassign("f1");
    expect(screen.getByTestId("move-holding-unknown").textContent).toBe(
      'A hidden person named "ImmichMerge holding" may have been created in Immich. Delete it there if it is present.',
    );
    expect(screen.queryByTestId("move-holding")).toBeNull();
    expect(screen.queryByTestId("move-in-flight")).toBeNull();
  });

  it("undoes from no person, and drops the holding alert once undone", async () => {
    const undoPatch: Partial<FaceMoveUndoRun> = {
      unassign: true,
      target_id: HOLDING_ID,
      skipped: [
        { id: "f1", kind: "face", reason: "moved_since" },
        { id: "f2", kind: "face", reason: "already_restored" },
      ],
    };
    const server: Server = { faces: FACES(), movePatch: { outcome: "partial", ...held({ deleted: false }) }, undoPatch, afterUndo: { undo_run_id: 8 } };
    const { reads } = await open(server, FULL);
    await unassign("f1", "f2");
    fireEvent.click(screen.getByTestId("move-undo-open"));
    expect(screen.getByTestId("move-undo-summary").textContent).toBe("Undoing moves up to 2 faces back to Person A from no person.");
    expect(dialog().textContent).toContain("A face that Immich or somebody has put on another person since is left there, and so is one that cannot be checked.");
    expect(dialog().textContent).not.toContain("Use Move to... to move it back.");
    expect(dialog().textContent).not.toContain("The person the move created");
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    expect(dialog().textContent).toContain("Undo of move 7, back to Person A from no person, started");
    expect(screen.getByTestId("undo-emptied").textContent).toBe('The hidden person named "ImmichMerge holding" now has no face, and Immich removes such a person at night.');
    expect(screen.getByTestId("undo-skipped").textContent).toContain("If it is on a person now, Move to... there can move it back.");
    expect(screen.getByTestId("undo-skipped").textContent).toContain("An earlier undo returned it, or it was already back on the person");
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Close" })));
    await waitFor(() => expect(screen.getByTestId("move-undone")).toBeTruthy());
    expect(screen.queryByTestId("move-holding")).toBeNull();
    expect(readsHolding(reads)).toEqual([]);
  });

  it("tells an undo that ended on another view as taking the faces from no person", async () => {
    const server: Server = { faces: FACES(), undoPatch: { state: "running", outcome: null, unassign: true, target_id: HOLDING_ID }, afterUndo: { undo_run_id: 8 } };
    const { reads } = await open(server, FULL);
    await unassign("f1");
    fireEvent.click(screen.getByTestId("move-undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
    server.polled = { ...undoRun, unassign: true, target_id: HOLDING_ID, outcome: "completed", done: { faces_returned: 1 }, remaining: 0, skipped: [] };
    await navigate(workbenchHash("a", "unknown"));
    await waitFor(() => expect(banner()).toContain("Undo completed: 1 of 1 face back to Person A from no person"), { timeout: 4000 });
    expect(readsHolding(reads)).toEqual([]);
  });

  const STILL_ASSIGNED = "verification failed: the face is still assigned after the holding person";
  const movedRows = () => [...screen.getByTestId("move-moved").querySelectorAll("[data-item-id]")].map((row) => row.getAttribute("data-item-id"));

  it.each<[string, Partial<FaceMoveRun>, string[]]>([
    ["deleted", { ...held({ faces: 2 }), failed: [{ id: "f1", kind: "face", error: STILL_ASSIGNED }] }, ["f2"]],
    [
      "not deleted",
      {
        ...held({ faces: 2, deleted: false }),
        failed: [
          { id: HOLDING_ID, kind: "holding", error: "unverified: Immich answered HTTP 500: the holding person still exists" },
          { id: "f1", kind: "face", error: STILL_ASSIGNED },
          { id: "f2", kind: "face", error: STILL_ASSIGNED },
        ],
      },
      ["f1", "f2"],
    ],
  ])("lists a face still assigned as the list's title allows where the holding person is %s", async (_name, patch, listed) => {
    await open({ faces: FACES(), movePatch: { outcome: "partial", ...patch } }, FULL);
    await unassign("f1", "f2");
    expect(movedRows()).toEqual(listed);
    expect(screen.getByTestId("move-failed").textContent).toContain(STILL_ASSIGNED);
    expect(heading()).toBe("Move finished, but some faces may not be unassigned");
  });

  const REFUSED: Partial<FaceMoveRun> = {
    outcome: "partial",
    failed: [{ id: HOLDING_ID, kind: "holding", error: "The holding person was not deleted: Immich answered HTTP 400" }],
    ...held({ faces: 2, deleted: false, delete_sent: false }),
  };

  it.each<[string, Partial<FaceMoveRun>]>([
    ["refused", REFUSED],
    ["unchecked", { outcome: "failed", ...held({ faces: 2, deleted: null }) }],
  ])("claims no more than the faces not yet back after an unfinished undo of a %s delete", async (_name, patch) => {
    await open({ faces: FACES(), movePatch: { ...patch, unfinished_undo_id: 8 } }, FULL);
    await unassign("f1", "f2");
    expect(screen.getByTestId("move-holding").textContent).toBe(
      'Faces that are not back on the person may still be on a hidden person named "ImmichMerge holding" in Immich. Resume the undo to put them back, or delete that person in Immich to leave them unassigned.',
    );
  });

  it("says nothing of the holding person after a finished undo", async () => {
    await open({ faces: FACES(), movePatch: { ...REFUSED, undo_run_id: 8 } }, FULL);
    await unassign("f1", "f2");
    expect(screen.getByTestId("move-undone")).toBeTruthy();
    expect(screen.queryByTestId("move-holding")).toBeNull();
  });

  it("says that stopping still returns the faces already sent", async () => {
    const current = moveRun({ state: "running", outcome: null, unassign: true, target_id: HOLDING_ID, target: null, ...held({ deleted: null, delete_sent: false }) });
    await open({ faces: FACES(), current, polled: current }, FULL);
    await waitFor(() => expect(screen.getByRole("button", { name: "Stop after this group" }).getAttribute("title")).toBe(
      "Stop after the group of faces in progress. The run still tries to return the faces already sent to unassigned.",
    ));
  });
});

describe("a confirmation whose answer is lost", () => {
  it.each(PROXY_REPLIES)("does not say after %s that a refresh following a move did not happen", async (_name, reply, reason) => {
    await open({ faces: FACES() });
    proxied((url) => url === "/api/refresh", reply);
    await move("f1");
    await waitFor(() => expect(document.body.textContent).toContain(`Not known whether the refresh started: ${reason}.`));
    expect(document.body.textContent).not.toContain("were not refreshed");
  });

  it.each(PROXY_REPLIES)("says nothing after %s where the read shows the confirmation stored", async (_name, reply) => {
    await open({ faces: FACES() });
    const app = globalThis.fetch;
    let reads = 0;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url === "/api/confirmations") return app(url, init).then(reply);
      if (url.includes("/outliers?")) reads += 1;
      return app(url, init);
    });
    await act(async () => void press("c"));
    await waitFor(() => expect(reads).toBeGreaterThan(1));
    await act(async () => void (await new Promise((done) => setTimeout(done, 0))));
    expect(document.body.textContent).not.toContain("not known");
  });

  it.each([
    ["shows the first answer stored", true],
    ["shows it not stored", false],
  ])("keeps a press made while the read after a lost answer is under way, where the read %s", async (_name, stored) => {
    await open({ faces: [face("f1", 0.9), face("f2", 0.8, true)] });
    fireEvent.click(screen.getByRole("button", { name: "1 confirmed" }));
    await waitFor(() => expect(cards()).toEqual(["f1", "f2"]));
    const app = globalThis.fetch;
    const read = deferred();
    let reading = false;
    let cleared = 0;
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url === "/api/confirmations") return stored ? app(url, init).then(PROXY_REPLIES[0][1]) : Promise.resolve(PROXY_REPLIES[0][1]());
      // The take back is sent and never answered, so the page shows what the press left.
      if (url === "/api/confirmations/clear") {
        cleared += 1;
        return new Promise(() => {});
      }
      if (url.includes("limit=5000")) {
        reading = true;
        return read.promise.then(() => app(url, init));
      }
      return app(url, init);
    });
    press("ArrowRight", true);
    press("c");
    await waitFor(() => expect(reading).toBe(true));
    press("c");
    expect(card("f1").getAttribute("data-confirmed")).toBe("false");
    press("Escape");
    await act(async () => read.release());
    await waitFor(() => expect(cleared).toBe(1));
    expect(card("f1").getAttribute("data-confirmed")).toBe("false");
    expect(screen.getByTestId("selected-count").textContent).toBe("0 selected");
  });

  it.each(PROXY_REPLIES)("says after %s that the answer is not known to be saved", async (_name, reply, reason) => {
    await open({ faces: FACES() });
    proxied((url) => url === "/api/confirmations", reply);
    await act(async () => void press("c"));
    await waitFor(() => expect(document.body.textContent).toContain(`The answer is not known to be saved: ${reason}.`));
    expect(document.body.textContent).not.toContain("could not be stored");
  });
});

describe("a start whose answer is lost", () => {
  const startMove = async (current: ActiveRun | undefined, reply: () => Response) => {
    const server: Server = { faces: FACES() };
    await open(server);
    fireEvent.click(card("f1"));
    press("m");
    choose();
    server.current = current;
    proxied((url) => url === "/api/face-moves", reply);
    await sendMove();
  };
  const startUndo = async (current: ActiveRun | undefined, reply: () => Response) => {
    const server: Server = { faces: FACES() };
    await open(server);
    await move("f1");
    fireEvent.click(screen.getByTestId("move-undo-open"));
    server.current = current;
    proxied((url) => url === "/api/face-moves/7/undo", reply);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo move" })));
  };

  // The run of what the dialog sends.
  const asked = (patch: Partial<FaceMoveRun> = {}): FaceMoveRun => ({ ...running(), unsent: [{ id: "f1", kind: "face" }], ...patch });

  it.each<[string, Partial<FaceMoveRun>]>([
    ["other faces", { unsent: [{ id: "f2", kind: "face" }] }],
    ["one more face", { unsent: [{ id: "f1", kind: "face" }, { id: "f2", kind: "face" }] }],
    ["the other mode", { mode: "dry_run" }],
    ["no target person", { unassign: true }],
    ["a new person", { new_person: { name: null } }],
  ])("does not follow a move of the same person with %s", async (_name, other) => {
    await startMove(asked(other), PROXY_REPLIES[0][1]);
    await waitFor(() => expect(screen.getByTestId("move-refusal").textContent).toContain("Not known whether the move started"));
  });

  it.each(PROXY_REPLIES)("follows the move asked for after %s", async (_name, reply) => {
    await startMove(asked(), reply);
    await waitFor(() => expect(dialog().textContent).toContain("Moving faces"));
    expect(screen.queryByTestId("move-refusal")).toBeNull();
  });

  it.each(PROXY_REPLIES)("says after %s that it is not known whether the move started", async (_name, reply, reason) => {
    await startMove(undefined, reply);
    await waitFor(() => expect(screen.getByTestId("move-refusal").textContent).toContain(`Not known whether the move started: ${reason}. Check the recent runs before you try again.`));
  });

  it("does not take a move to another person for the one asked for", async () => {
    await startMove(asked({ target_id: "somebody else" }), PROXY_REPLIES[0][1]);
    await waitFor(() => expect(screen.getByTestId("move-refusal").textContent).toContain("Not known whether the move started"));
    expect(screen.getByTestId("move-refusal").textContent).toContain("is active, so no faces can move until it ends.");
  });

  it("does not follow the undo of another move", async () => {
    await startUndo({ ...undoRun, state: "running", outcome: null, move_id: 99 }, PROXY_REPLIES[0][1]);
    await waitFor(() => expect(screen.getByTestId("move-undo-refusal").textContent).toContain("Not known whether the undo started"));
  });

  it.each(PROXY_REPLIES)("follows the undo asked for after %s", async (_name, reply) => {
    await startUndo({ ...undoRun, state: "running", outcome: null }, reply);
    await waitFor(() => expect(screen.queryByTestId("move-undo-summary")).toBeNull());
    expect(screen.queryByTestId("move-undo-refusal")).toBeNull();
    expect(dialog().textContent).toContain("Undoing");
  });

  it.each(PROXY_REPLIES)("says after %s that it is not known whether the undo started", async (_name, reply, reason) => {
    await startUndo(undefined, reply);
    await waitFor(() => expect(screen.getByTestId("move-undo-refusal").textContent).toContain(`Not known whether the undo started: ${reason}. Check the recent runs before you try again.`));
  });

  it("does not take the undo of another move for the one asked for", async () => {
    await startUndo({ ...undoRun, state: "running", outcome: null, move_id: 6 }, PROXY_REPLIES[0][1]);
    await waitFor(() => expect(screen.getByTestId("move-undo-refusal").textContent).toContain("Not known whether the undo started"));
  });

  it("does not say a move left before its lost answer did not start", async () => {
    const start = deferred();
    const server: Server = { faces: FACES(), others: OTHERS() };
    await open(server);
    fireEvent.click(card("f1"));
    press("m");
    choose();
    const app = globalThis.fetch;
    vi.stubGlobal("fetch", vi.fn((url: string, init?: RequestInit) => (url === "/api/face-moves" ? start.promise.then(PROXY_REPLIES[0][1]) : app(url, init))));
    await sendMove();
    await navigate(workbenchHash("a", "unknown"));
    await act(async () => start.release());
    await waitFor(() => expect(screen.getByTestId("move-not-started").textContent).toContain("Not known whether the move started"));
    expect(screen.getByTestId("move-not-started").textContent).not.toContain("did not start");
  });
});
