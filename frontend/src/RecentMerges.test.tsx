import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import RecentMerges from "./RecentMerges";
import { FROM_APP, IdleObserver } from "./testStubs";
import type { FaceMoveRun, FaceMoveUndoRun, MergeRun, UndoRun } from "./types";

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", IdleObserver);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(220);
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(400);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const merge: MergeRun = {
  run_id: "4",
  journal_id: 4,
  kind: "merge",
  state: "done",
  mode: "live",
  outcome: "completed",
  anchor_id: "anchor",
  totals: { people: 1, faces: 0 },
  done: { people_merged: 1, faces_assigned: 0 },
  chunk: { index: 1, count: 1 },
  merged: [{ id: "aaaaaaaa-1", kind: "person" }],
  failed: [],
  not_attempted: [],
  error: null,
  undo_run_id: 5,
  payload_version: 2,
  started_at: "2026-01-01T00:00:00+00:00",
  finished_at: "2026-01-01T00:01:00+00:00",
};

const undo: UndoRun = {
  run_id: "5",
  journal_id: 5,
  kind: "merge_undo",
  state: "done",
  mode: "live",
  outcome: "partial",
  merge_id: 4,
  anchor_id: "anchor",
  totals: { people: 1, faces: 3, loose_faces: 0 },
  done: { people_restored: 1, faces_restored: 2, loose_faces_released: 0 },
  restored: [],
  skipped: [],
  failed: [],
  not_attempted: [],
  anchor: {},
  holding: { id: null, faces: 0, deleted: null },
  limits: [],
  error: null,
  started_at: "2026-01-01T00:02:00+00:00",
  finished_at: "2026-01-01T00:03:00+00:00",
};

const move: FaceMoveRun = {
  run_id: "6",
  journal_id: 6,
  kind: "face_move",
  state: "done",
  mode: "live",
  outcome: "completed",
  person_id: "from",
  target_id: "to",
  totals: { faces: 2 },
  done: { faces_moved: 2 },
  target_created: false,
  unassign: false,
  holding: null,
  moved: [
    { id: "face-1", kind: "face" },
    { id: "face-2", kind: "face" },
  ],
  failed: [],
  not_attempted: [],
  in_flight: [],
  unsent: [],
  undo_run_id: null,
  unfinished_undo_id: null,
  error: null,
  started_at: "2026-01-01T00:04:00+00:00",
  finished_at: "2026-01-01T00:05:00+00:00",
};

const moveUndo: FaceMoveUndoRun = {
  run_id: "7",
  journal_id: 7,
  kind: "face_move_undo",
  state: "done",
  mode: "live",
  outcome: "partial",
  move_id: 6,
  unassign: false,
  person_id: "from",
  target_id: "to",
  totals: { faces: 2 },
  done: { faces_returned: 1 },
  returned: [],
  skipped: [],
  failed: [],
  not_attempted: [],
  in_flight: [],
  unsent: [],
  cover: "unchanged",
  remaining: 1,
  target_emptied: false,
  resumes: [],
  error: null,
  started_at: "2026-01-01T00:06:00+00:00",
  finished_at: "2026-01-01T00:07:00+00:00",
};

const answer = (body: unknown) => Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });

function serve(): ReturnType<typeof vi.fn> {
  const mock = vi.fn((url: string) => {
    if (url.includes("kind=face_move")) return answer([]);
    if (url.startsWith("/api/merges") && url.includes("kind=merge_undo")) return answer([undo]);
    if (url.startsWith("/api/merges")) return answer([merge]);
    if (url === "/api/merge/5") return answer(undo);
    if (url === "/api/merge/4") return answer(merge);
    return answer({ name: "Anchor Person" });
  });
  vi.stubGlobal("fetch", mock);
  return mock;
}

describe("RecentMerges", () => {
  it("says what a run that only named did in place of its counts, and counts nothing for its undo", async () => {
    const named: MergeRun = { ...merge, totals: { people: 0, faces: 0 }, merged: [], anchor_update: { name: "Ada Example", hide: false, status: "sent" } };
    const undone: UndoRun = { ...undo, outcome: "completed", totals: { people: 0, faces: 0, loose_faces: 0 }, anchor: { name: "restored" } };
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => {
        if (url.includes("kind=face_move")) return answer([]);
        if (url.startsWith("/api/merges")) return answer(url.includes("kind=merge_undo") ? [undone] : [named]);
        return answer({ name: "Anchor Person" });
      }),
    );
    render(<RecentMerges />);
    const list = await screen.findByTestId("recent-merges");
    await waitFor(() => expect(list.textContent).toContain("Named Ada Example"));
    expect(list.textContent).not.toContain("0 of 0");
  });

  it("lists merges and undo runs newest first with the kind visible", async () => {
    serve();
    render(<RecentMerges />);
    await waitFor(() => expect(screen.getAllByRole("button")).toHaveLength(2));
    const rows = screen.getAllByRole("button");
    expect(rows.map((row) => row.getAttribute("data-kind"))).toEqual(["merge_undo", "merge"]);
    expect(rows[0].textContent).toContain("Undo of merge 4");
    expect(rows[0].textContent).toContain("Partial");
    expect(rows[0].textContent).toContain("1 of 1 person");
    expect(rows[1].textContent).toContain("Completed");
  });

  it("opens an undo run as its report, and a merge as its report", async () => {
    serve();
    render(<RecentMerges />);
    await waitFor(() => expect(screen.getAllByRole("button")).toHaveLength(2));
    await act(async () => fireEvent.click(screen.getAllByRole("button")[0]));
    await waitFor(() => expect(screen.getByTestId("undo-headline")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await act(async () => fireEvent.click(screen.getAllByRole("button")[1]));
    await waitFor(() => expect(screen.getByTestId("merge-headline")).toBeTruthy());
    expect(screen.getByTestId("report-undone").textContent).toBe("This merge was undone by run 5.");
  });

  it("opens a running undo as its progress, never as a failure", async () => {
    const mock = serve();
    const running = { ...undo, state: "running", outcome: null } as UndoRun;
    mock.mockImplementation((url: string) => {
      if (url.includes("kind=face_move")) return answer([]);
      if (url.startsWith("/api/merges") && url.includes("kind=merge_undo")) return answer([running]);
      if (url.startsWith("/api/merges")) return answer([merge]);
      if (url === "/api/merge/5") return answer(running);
      return answer({ name: "Anchor Person" });
    });
    render(<RecentMerges />);
    await waitFor(() => expect(screen.getAllByRole("button")).toHaveLength(2));
    await act(async () => fireEvent.click(screen.getAllByRole("button")[0]));
    await waitFor(() => expect(screen.getByTestId("undo-progress-text")).toBeTruthy());
    expect(screen.queryByTestId("undo-headline")).toBeNull();
    expect(screen.queryByText("Undo failed")).toBeNull();
  });

  it("reloads the list after an undo started from a merge report", async () => {
    const mock = serve();
    const undoable = { ...merge, undo_run_id: null };
    mock.mockImplementation((url: string, init?: RequestInit) => {
      if (init?.method === "POST") return answer({ ...undo, state: "running", outcome: null });
      if (url === "/api/merge/5") return answer(undo);
      if (url === "/api/merge/4") return answer(undoable);
      if (url.includes("kind=merge_undo") || url.includes("kind=face_move")) return answer([]);
      if (url.startsWith("/api/merges")) return answer([undoable]);
      return answer({ name: "Anchor Person" });
    });
    render(<RecentMerges />);
    await waitFor(() => expect(screen.getAllByRole("button")).toHaveLength(1));
    await act(async () => fireEvent.click(screen.getAllByRole("button")[0]));
    await waitFor(() => expect(screen.getByTestId("undo-open")).toBeTruthy());
    fireEvent.click(screen.getByTestId("undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo merge" })));
    await waitFor(() => expect(screen.getByTestId("undo-headline")).toBeTruthy());
    const before = mock.mock.calls.filter(([url]) => String(url).startsWith("/api/merges")).length;
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(mock.mock.calls.filter(([url]) => String(url).startsWith("/api/merges")).length).toBeGreaterThan(before));
  });

  it("says no merge has run yet, and reports a failed read", async () => {
    vi.stubGlobal("fetch", vi.fn(() => answer([])));
    const { unmount } = render(<RecentMerges />);
    await waitFor(() => expect(screen.getByText("No merge has run yet.")).toBeTruthy());
    unmount();
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve({ headers: FROM_APP, ok: false, status: 500, text: () => Promise.resolve(JSON.stringify({ detail: "Immich is down" })) })));
    render(<RecentMerges />);
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("Immich is down"));
  });

  it("lists moves and their undos among the merges, and opens each as its report", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => {
        if (url.includes("kind=face_move_undo")) return answer([moveUndo]);
        if (url.includes("kind=face_move")) return answer([move]);
        if (url.includes("kind=merge_undo")) return answer([]);
        if (url.startsWith("/api/merges")) return answer([merge]);
        if (url === "/api/merge/6") return answer(move);
        if (url === "/api/merge/7") return answer(moveUndo);
        return answer({ name: "Anchor Person" });
      }),
    );
    render(<RecentMerges />);
    await waitFor(() => expect(screen.getAllByRole("button")).toHaveLength(3));
    const rows = screen.getAllByRole("button");
    expect(rows.map((row) => row.getAttribute("data-kind"))).toEqual(["face_move_undo", "face_move", "merge"]);
    expect(rows[0].textContent).toContain("Undo of move 6");
    expect(rows[0].textContent).toContain("1 of 2 faces");
    expect(rows[1].textContent).toContain("2 of 2 faces");
    expect(rows[1].getAttribute("title")).toBe("Open the report of this move. Opening it sends nothing to Immich.");
    await act(async () => fireEvent.click(screen.getAllByRole("button")[1]));
    await waitFor(() => expect(screen.getByTestId("face-run-headline")).toBeTruthy());
    expect(screen.getByTestId("move-undo-open")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await act(async () => fireEvent.click(screen.getAllByRole("button")[0]));
    await waitFor(() => expect(screen.getByTestId("face-run-headline")).toBeTruthy());
  });

  it("says of a move to no person that its faces went there, and reads no holding person", async () => {
    const unassigned: FaceMoveRun = { ...move, unassign: true, target_id: "holding-person", target_created: true, holding: { id: "holding-person", faces: 2, deleted: true } };
    const mock = vi.fn((url: string) => {
      if (url.includes("kind=face_move_undo")) return answer([{ ...moveUndo, unassign: true, target_id: "holding-person" }]);
      if (url.includes("kind=face_move")) return answer([unassigned]);
      if (url.startsWith("/api/merges")) return answer([]);
      if (url === "/api/merge/6") return answer(unassigned);
      return answer({ name: "Anchor Person" });
    });
    vi.stubGlobal("fetch", mock);
    render(<RecentMerges />);
    await waitFor(() => expect(screen.getAllByRole("button")).toHaveLength(2));
    for (const row of screen.getAllByRole("button")) await waitFor(() => expect(row.textContent).toContain("Anchor Person to no person"));
    await act(async () => fireEvent.click(screen.getAllByRole("button")[1]));
    await waitFor(() => expect(screen.getByTestId("move-people").textContent).toContain("to no person"));
    expect(mock.mock.calls.filter(([url]) => url.includes("holding-person"))).toEqual([]);
  });

  it.each([
    ["move", 1],
    ["undo of a move", 0],
  ])("opens a %s recorded before a move could go to no person as the ordinary one", async (_name, row) => {
    const olderMove: FaceMoveRun = { ...move, outcome: "partial" };
    delete olderMove.unassign;
    delete olderMove.holding;
    const olderUndo: FaceMoveUndoRun = { ...moveUndo };
    delete olderUndo.unassign;
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => {
        if (url.includes("kind=face_move_undo")) return answer([olderUndo]);
        if (url.includes("kind=face_move")) return answer([olderMove]);
        if (url.startsWith("/api/merges")) return answer([]);
        if (url === "/api/merge/6") return answer(olderMove);
        if (url === "/api/merge/7") return answer(olderUndo);
        return answer({ name: "Anchor Person" });
      }),
    );
    render(<RecentMerges />);
    await waitFor(() => expect(screen.getAllByRole("button")).toHaveLength(2));
    await act(async () => fireEvent.click(screen.getAllByRole("button")[row]));
    await waitFor(() => expect(screen.getByTestId("face-run-headline")).toBeTruthy());
    const report = screen.getByRole("dialog").textContent;
    expect(report).toContain("Anchor Person");
    expect(report).not.toContain("no person");
    expect(report).not.toContain("unassigned");
    expect(screen.getByTestId("face-run-headline").textContent).toContain("some faces were left where they are");
  });

  it("says each row opens a report that sends nothing to Immich", async () => {
    serve();
    render(<RecentMerges />);
    await waitFor(() => expect(screen.getAllByRole("button")).toHaveLength(2));
    const rows = screen.getAllByRole("button");
    expect(rows[0].getAttribute("title")).toBe("Open the report of this undo. Opening it sends nothing to Immich.");
    expect(rows[1].getAttribute("title")).toBe("Open the report of this merge. Opening it sends nothing to Immich.");
  });
});
