import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import GroupsPage, { useGroupsSession } from "./GroupsPage";
import { clearJsonCache } from "./hooks";
import { ACTION_TIMEOUT_MS, SCAN_IDLE_POLL_MS } from "./useScanPoll";
import { FROM_APP, IdleObserver, PROXY_REPLIES, proxied, groupingResult, groupingStatus, groupsStatus, personGroup, serveGroups, type GroupsServer } from "./testStubs";
import type { MergeRun, Person, Status } from "./types";

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", IdleObserver);
  // jsdom has no layout, so the virtual grid renders cards only when its scroller reports a size.
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(800);
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(1200);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  clearJsonCache();
});

const LARGE = personGroup([["big", 30], ["mid", 12], ["small", 3]]);
const PAIR = personGroup([["solo", 5], ["twin", 4]]);
// Where a merge of a group of the server's default result says it came from.
const FOUND_BY = { source: "groups", cap: 0.3 };

const person = (id: string): Person => ({ id, name: null, is_hidden: false, face_count: 30, thumbnail_face_id: `${id}-face` });

function mergeRun(patch: Partial<MergeRun> = {}): MergeRun {
  return {
    run_id: "run-1",
    journal_id: 1,
    kind: "merge",
    state: "done",
    mode: "live",
    outcome: "completed",
    anchor_id: "big",
    totals: { people: 2, faces: 0 },
    done: { people_merged: 2, faces_assigned: 0 },
    chunk: { index: 1, count: 1 },
    merged: [
      { id: "mid", kind: "person" },
      { id: "small", kind: "person" },
    ],
    failed: [],
    not_attempted: [],
    error: null,
    started_at: "2026-01-01T00:00:00+00:00",
    finished_at: "2026-01-01T00:01:00+00:00",
    ...patch,
  };
}

function server(patch: Partial<GroupsServer> = {}): GroupsServer {
  return serveGroups({
    status: groupingStatus({ state: "done", cap: 0.3, assignment_generation: 1, groups: 2 }),
    result: groupingResult([LARGE, PAIR]),
    people: { big: person("big"), mid: person("mid"), small: person("small"), solo: person("solo"), twin: person("twin") },
    posts: [],
    ...patch,
  });
}

const bodiesTo = (served: GroupsServer, path: string) => served.posts.filter((post) => post.path === path).map((post) => post.body);

async function open(served: GroupsServer, status: Status = groupsStatus()) {
  render(<GroupsPage status={status} />);
  await screen.findAllByTestId("group-row");
  return served;
}

async function openLarge(served: GroupsServer, status: Status = groupsStatus()) {
  await open(served, status);
  fireEvent.click(screen.getAllByTestId("group-row")[0]);
  await screen.findByTestId("group-view");
  await waitFor(() => expect(document.querySelectorAll("[data-candidate-id]")).toHaveLength(2));
}

const selectedText = () => screen.getByTestId("selected-count").textContent;
const mergeButton = () => screen.getByRole("button", { name: "Merge" }) as HTMLButtonElement;
const nameButton = () => screen.getByRole("button", { name: "Merge and name" }) as HTMLButtonElement;
const hideButton = () => screen.getByRole("button", { name: "Merge and hide" }) as HTMLButtonElement;
const nameField = () => screen.getByRole("textbox", { name: "Name" });

describe("the grouping job", () => {
  it("starts at the default cap of 0.30, with no method", async () => {
    const served = server({ status: groupingStatus(), result: null });
    render(<GroupsPage status={groupsStatus()} />);
    await screen.findByTestId("groups-none");
    expect(screen.getByTestId("group-cap-value").textContent).toBe("0.30");
    expect((screen.getByLabelText("Distance cap") as HTMLInputElement).max).toBe("0.5");
    fireEvent.click(screen.getByRole("button", { name: "Group" }));
    await waitFor(() => expect(bodiesTo(served, "/api/groups")).toEqual([{ cap: 0.3 }]));
    expect(await screen.findByTestId("grouping-state")).toHaveProperty("textContent", "Running");
  });

  it("starts at the cap the control was moved to", async () => {
    const served = server({ status: groupingStatus(), result: null });
    render(<GroupsPage status={groupsStatus()} />);
    await screen.findByTestId("groups-none");
    fireEvent.change(screen.getByLabelText("Distance cap"), { target: { value: "0.42" } });
    fireEvent.click(screen.getByRole("button", { name: "Group" }));
    await waitFor(() => expect(bodiesTo(served, "/api/groups")).toEqual([{ cap: 0.42 }]));
  });

  it("shows a running job's progress, stops it, and keeps Group off while it runs", async () => {
    const served = server({ status: groupingStatus({ state: "running", cap: 0.25, done: 3, total: 10 }), result: null });
    render(<GroupsPage status={groupsStatus()} />);
    expect((await screen.findByTestId("grouping-progress")).textContent).toBe("3 of 10");
    expect(screen.getByTestId("grouping-state").textContent).toBe("Running");
    expect(screen.getByTestId("group-cap-value").textContent).toBe("0.25");
    expect((screen.getByRole("button", { name: "Group" }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    await waitFor(() => expect(bodiesTo(served, "/api/groups/stop")).toEqual([{}]));
    await waitFor(() => expect(screen.getByTestId("grouping-state").textContent).toBe("Stopped"));
  });

  it("offers Stop again after a stop that failed, and holds it off after one that was taken", async () => {
    const running = groupingStatus({ run: "run-1", state: "running", cap: 0.25, total: 10 });
    const served = server({ status: running, result: null, stopAnswer: { code: 500, body: { detail: "the server is busy" } } });
    render(<GroupsPage status={groupsStatus()} />);
    const stop = () => screen.getByRole("button", { name: "Stop" }) as HTMLButtonElement;
    await waitFor(() => expect(stop().disabled).toBe(false));
    fireEvent.click(stop());
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("Stopping the grouping failed: the server is busy"));
    expect(stop().disabled).toBe(false);
    expect(screen.getByTestId("grouping-state").textContent).toBe("Running");
    served.stopAnswer = { code: 200, body: running };
    const polls = () => vi.mocked(fetch).mock.calls.filter(([url]) => url === "/api/groups/status").length;
    const before = polls();
    fireEvent.click(stop());
    await waitFor(() => expect(polls()).toBeGreaterThan(before));
    expect(bodiesTo(served, "/api/groups/stop")).toHaveLength(2);
    expect(screen.getByTestId("grouping-state").textContent).toBe("Stopping");
    expect(stop().disabled).toBe(true);
  });

  it("shows no Stopping for a grouping that started after the stopped one", async () => {
    const running = groupingStatus({ run: "run-1", state: "running", cap: 0.25, total: 10 });
    const served = server({ status: running, result: null, stopAnswer: { code: 200, body: running } });
    render(<GroupsPage status={groupsStatus()} />);
    const stop = () => screen.getByRole("button", { name: "Stop" }) as HTMLButtonElement;
    await waitFor(() => expect(stop().disabled).toBe(false));
    served.status = { ...running, run: "run-2" };
    fireEvent.click(stop());
    await waitFor(() => expect(screen.getByTestId("grouping-state").textContent).toBe("Running"));
    expect(stop().disabled).toBe(false);
  });

  it("leaves the job running when the page is left, and shows it again on return", async () => {
    const served = server({ status: groupingStatus({ state: "running", cap: 0.3, done: 1, total: 4 }), result: null });
    const first = render(<GroupsPage status={groupsStatus()} />);
    await screen.findByTestId("grouping-progress");
    first.unmount();
    expect(bodiesTo(served, "/api/groups/stop")).toEqual([]);
    render(<GroupsPage status={groupsStatus()} />);
    expect((await screen.findByTestId("grouping-progress")).textContent).toBe("1 of 4");
  });

  // Groups has no one-button row, so its requests are left unbounded and end only with the page.
  it("bounds no read of the job, and aborts the one in flight when the page is left", async () => {
    server({ status: groupingStatus(), result: null });
    const real = globalThis.fetch;
    const signals: AbortSignal[] = [];
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url !== "/api/groups/status") return real(url, init);
      signals.push(init!.signal!);
      return new Promise<Response>(() => {});
    });
    vi.useFakeTimers();
    try {
      const page = render(<GroupsPage status={groupsStatus()} />);
      for (let step = 0; step < 3; step++) await act(() => vi.advanceTimersByTimeAsync(1));
      await act(() => vi.advanceTimersByTimeAsync(ACTION_TIMEOUT_MS * 2));
      expect(signals).toHaveLength(1);
      expect(signals[0].aborted).toBe(false);
      expect(screen.queryByText(/did not answer/)).toBeNull();
      page.unmount();
      expect(signals[0].aborted).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows a failed job's error and offers no result", async () => {
    server({ status: groupingStatus({ state: "error", cap: 0.3, error: "Too many links to group" }), result: null });
    render(<GroupsPage status={groupsStatus()} />);
    expect((await screen.findByTestId("grouping-error")).textContent).toBe("Too many links to group");
    expect(screen.getByTestId("groups-none").textContent).toBe("The grouping failed, so there is no result.");
  });

  it("keeps the earlier cap's groups, and says whose they are, when a grouping at another cap is stopped", async () => {
    const served = server();
    await open(served);
    served.status = groupingStatus({ state: "cancelled", cap: 0.4 });
    fireEvent.change(screen.getByLabelText("Distance cap"), { target: { value: "0.40" } });
    fireEvent.click(screen.getByRole("button", { name: "Group" }));
    await waitFor(() => expect(bodiesTo(served, "/api/groups")).toEqual([{ cap: 0.4 }]));
    served.status = groupingStatus({ state: "cancelled", cap: 0.4 });
    fireEvent.click(await screen.findByRole("button", { name: "Stop" }));
    expect((await screen.findByTestId("groups-none")).textContent).toBe("The grouping at 0.40 was stopped. Showing the groups found at 0.30.");
    expect(screen.getAllByTestId("group-row").map((row) => row.getAttribute("data-target"))).toEqual(["big", "solo"]);
    expect(screen.getByTestId("groups-summary").textContent).toContain("within 0.30");
    expect(screen.getByTestId("group-cap-value").textContent).toBe("0.40");
  });

  it("keeps the earlier cap's groups, and says whose they are, when a grouping at another cap fails", async () => {
    const served = server();
    await open(served);
    fireEvent.change(screen.getByLabelText("Distance cap"), { target: { value: "0.40" } });
    fireEvent.click(screen.getByRole("button", { name: "Group" }));
    await waitFor(() => expect(bodiesTo(served, "/api/groups")).toEqual([{ cap: 0.4 }]));
    served.status = groupingStatus({ state: "error", cap: 0.4, error: "Too many links to group" });
    fireEvent.click(await screen.findByRole("button", { name: "Stop" }));
    expect((await screen.findByTestId("groups-none")).textContent).toBe("The grouping at 0.40 failed. Showing the groups found at 0.30.");
    expect((await screen.findByTestId("grouping-error")).textContent).toBe("Too many links to group");
    expect(screen.getAllByTestId("group-row")).toHaveLength(2);
    expect(screen.getByTestId("group-cap-value").textContent).toBe("0.40");
  });

  it("keeps the last grouped cap across a visit to another page, even after the status goes idle", async () => {
    const served = server();
    function Host({ shown }: { shown: boolean }) {
      const session = useGroupsSession();
      return shown ? <GroupsPage status={groupsStatus()} session={session} /> : null;
    }
    const view = render(<Host shown />);
    await screen.findAllByTestId("group-row");
    await waitFor(() => expect(screen.getByTestId("group-cap-value").textContent).toBe("0.30"));
    view.rerender(<Host shown={false} />);
    served.status = groupingStatus({ state: "idle", cap: null, assignment_generation: 1 });
    served.result = null;
    view.rerender(<Host shown />);
    expect((await screen.findByTestId("groups-out-of-date")).textContent).toContain("out of date");
    expect(screen.getByRole("button", { name: "Group again" })).toBeTruthy();
  });

  it.each(PROXY_REPLIES)("says after %s that it is not known whether the grouping started", async (_name, reply, reason) => {
    server({ status: groupingStatus(), result: null });
    render(<GroupsPage status={groupsStatus()} />);
    await screen.findByTestId("groups-none");
    proxied((_url, init) => init?.method === "POST", reply);
    fireEvent.click(screen.getByRole("button", { name: "Group" }));
    expect((await screen.findByTestId("grouping-request-error")).textContent).toBe(`Not known whether the grouping started: ${reason}.`);
  });

  it("shows a refused start in the page", async () => {
    server({ status: groupingStatus(), result: null });
    render(<GroupsPage status={groupsStatus()} />);
    await screen.findByTestId("groups-none");
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) =>
        init?.method === "POST"
          ? Promise.resolve({ headers: FROM_APP, ok: false, status: 422, text: () => Promise.resolve(JSON.stringify({ detail: "cap must be above 0 and at most 0.5" })) })
          : Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(url === "/api/store" ? { state: "ready" } : groupingStatus()) }),
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Group" }));
    expect((await screen.findByTestId("grouping-request-error")).textContent).toBe("Starting the grouping failed: cap must be above 0 and at most 0.5");
  });
});

describe("the groups list", () => {
  it("lists the groups in the order the server gave, each with its people and faces", async () => {
    await open(server());
    const rows = screen.getAllByTestId("group-row");
    expect(rows.map((row) => row.getAttribute("data-target"))).toEqual(["big", "solo"]);
    expect(rows[0].textContent).toContain("3 people");
    expect(within(rows[0]).getByTestId("group-faces").textContent).toBe("45 faces");
    expect(within(rows[1]).getByTestId("group-faces").textContent).toBe("9 faces");
    expect(rows[0].querySelector("img")?.getAttribute("src")).toContain("/img/face/big-face");
    expect(screen.getByTestId("groups-summary").textContent).toContain("2 groups among 40 unnamed people");
  });

  it("says plainly when no group was found", async () => {
    server({ result: groupingResult([]) });
    render(<GroupsPage status={groupsStatus()} />);
    expect((await screen.findByTestId("groups-empty")).textContent).toContain("No unnamed people resemble each other within 0.30");
  });

  it("says the groups are out of date on a 404, and groups again at the same cap, never on its own", async () => {
    const served = server({ status: groupingStatus({ state: "done", cap: 0.35, assignment_generation: 1, groups: 2 }), result: null });
    render(<GroupsPage status={groupsStatus()} />);
    expect((await screen.findByTestId("groups-out-of-date")).textContent).toContain("The groups are out of date");
    expect(screen.queryAllByTestId("group-row")).toHaveLength(0);
    expect(bodiesTo(served, "/api/groups")).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Group again" }));
    await waitFor(() => expect(bodiesTo(served, "/api/groups")).toEqual([{ cap: 0.35 }]));
  });

  it("asks for the result at the job's own cap", async () => {
    server({ status: groupingStatus({ state: "done", cap: 0.35, assignment_generation: 1, groups: 2 }) });
    render(<GroupsPage status={groupsStatus()} />);
    await screen.findAllByTestId("group-row");
    const urls = vi.mocked(fetch).mock.calls.map((call) => String(call[0]));
    expect(urls).toContain("/api/groups?cap=0.35");
  });
});

describe("an open group", () => {
  it("shows the other members as candidates, all selected, with the target as the anchor", async () => {
    await openLarge(server());
    expect(screen.getByTestId("group-target").textContent).toContain("Target Unnamed");
    expect(Array.from(document.querySelectorAll("[data-candidate-id]")).map((card) => card.getAttribute("data-candidate-id"))).toEqual(["mid", "small"]);
    expect(document.querySelectorAll('[data-candidate-id][data-selected="true"]')).toHaveLength(2);
    expect(selectedText()).toBe("2 of 2 other people selected");
  });

  it("shows the group's widest distance once in the header, and no distance on any card", async () => {
    await openLarge(server());
    expect(screen.getByTestId("group-distance").textContent).toBe("all within 0.28");
    const cards = Array.from(document.querySelectorAll("[data-candidate-id]"));
    expect(cards.map((card) => card.textContent).join("")).not.toMatch(/0\.28/);
    expect(cards.every((card) => !(card.getAttribute("aria-label") ?? "").includes("distance"))).toBe(true);
    expect(document.querySelector('[data-testid="inspector-distance"]')).toBeNull();
  });

  it("deselects a member, and merges only the ones still selected", async () => {
    const served = server({ mergeAnswer: { code: 202, body: mergeRun() } });
    await openLarge(served);
    fireEvent.click(document.querySelector('[data-candidate-id="small"]') as HTMLElement);
    expect(selectedText()).toBe("1 of 2 other people selected");
    fireEvent.click(mergeButton());
    fireEvent.click(await screen.findByRole("button", { name: "Merge 1 person" }));
    await waitFor(() => expect(bodiesTo(served, "/api/merge")).toHaveLength(1));
    expect(bodiesTo(served, "/api/merge")[0]).toEqual({ anchor_id: "big", person_ids: ["mid"], face_ids: [], found_by: FOUND_BY });
  });

  it("disables every action with nothing selected, and says why", async () => {
    await openLarge(server());
    fireEvent.click(document.querySelector('[data-candidate-id="small"]') as HTMLElement);
    fireEvent.click(document.querySelector('[data-candidate-id="mid"]') as HTMLElement);
    expect(selectedText()).toBe("0 of 2 other people selected");
    for (const button of [mergeButton(), nameButton(), hideButton()]) {
      expect(button.disabled).toBe(true);
      expect(button.title).toBe("Select the people to merge first");
    }
  });

  it("does not open on old members when the library changed since the list was read, and says the groups are out of date", async () => {
    const served = await open(server());
    served.result = null;
    fireEvent.click(screen.getAllByTestId("group-row")[0]);
    expect((await screen.findByTestId("groups-out-of-date")).textContent).toContain("out of date");
    expect(screen.queryByTestId("group-view")).toBeNull();
    expect(screen.queryAllByTestId("group-row")).toHaveLength(0);
  });

  it("opens with the members the fresh read gives", async () => {
    const served = await open(server());
    served.result = groupingResult([personGroup([["big", 30], ["mid", 12]]), PAIR]);
    fireEvent.click(screen.getAllByTestId("group-row")[0]);
    await screen.findByTestId("group-view");
    await waitFor(() => expect(Array.from(document.querySelectorAll("[data-candidate-id]")).map((card) => card.getAttribute("data-candidate-id"))).toEqual(["mid"]));
  });

  it("says so and lists the current groups when the clicked one is gone from the fresh read", async () => {
    const served = await open(server());
    served.result = groupingResult([PAIR]);
    fireEvent.click(screen.getAllByTestId("group-row")[0]);
    expect((await screen.findByTestId("group-open-error")).textContent).toContain("no longer among the groups");
    expect(screen.queryByTestId("group-view")).toBeNull();
    expect(screen.getAllByTestId("group-row").map((row) => row.getAttribute("data-target"))).toEqual(["solo"]);
    fireEvent.click(screen.getAllByTestId("group-row")[0]);
    await screen.findByTestId("group-view");
    fireEvent.keyDown(document.body, { key: "Escape" });
    await screen.findAllByTestId("group-row");
    expect(screen.queryByTestId("group-open-error")).toBeNull();
  });

  it("drops the message about a gone group once the list it describes is out of date", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const served = await open(server());
      served.result = groupingResult([PAIR]);
      fireEvent.click(screen.getAllByTestId("group-row")[0]);
      await screen.findByTestId("group-open-error");
      served.status = groupingStatus();
      served.result = null;
      await act(() => vi.advanceTimersByTimeAsync(SCAN_IDLE_POLL_MS));
      await screen.findByTestId("groups-out-of-date");
      expect(screen.queryByTestId("group-open-error")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the list and shows the error when the fresh read fails, and opens on the next click", async () => {
    await open(server());
    const answering = vi.mocked(fetch).getMockImplementation() as typeof fetch;
    vi.mocked(fetch).mockImplementation((url, init) =>
      String(url).startsWith("/api/groups?") ? Promise.resolve(new Response(JSON.stringify({ detail: "The database is unreachable" }), { status: 503, headers: FROM_APP })) : answering(url, init),
    );
    fireEvent.click(screen.getAllByTestId("group-row")[0]);
    expect((await screen.findByTestId("group-open-error")).textContent).toBe("Opening the group failed: The database is unreachable");
    expect(screen.queryByTestId("group-view")).toBeNull();
    expect(screen.getAllByTestId("group-row")).toHaveLength(2);
    vi.mocked(fetch).mockImplementation(answering);
    fireEvent.click(screen.getAllByTestId("group-row")[0]);
    await screen.findByTestId("group-view");
  });

  it("goes back to the list with Esc", async () => {
    await openLarge(server());
    fireEvent.keyDown(document.body, { key: "Escape" });
    await screen.findAllByTestId("group-row");
    expect(screen.queryByTestId("group-view")).toBeNull();
  });
});

describe("Merge, Merge and name, Merge and hide", () => {
  it("sends neither name nor hide for a plain merge", async () => {
    const served = server({ mergeAnswer: { code: 202, body: mergeRun() } });
    await openLarge(served);
    fireEvent.click(mergeButton());
    expect(screen.queryByTestId("merge-change")).toBeNull();
    fireEvent.click(await screen.findByRole("button", { name: "Merge 2 people" }));
    await waitFor(() => expect(bodiesTo(served, "/api/merge")).toHaveLength(1));
    expect(bodiesTo(served, "/api/merge")[0]).toEqual({ anchor_id: "big", person_ids: ["mid", "small"], face_ids: [], found_by: FOUND_BY });
  });

  it("says the cap the group was found at, not the one the control was moved to since", async () => {
    const served = server({ mergeAnswer: { code: 202, body: mergeRun() } });
    await open(served);
    fireEvent.change(screen.getByLabelText("Distance cap"), { target: { value: "0.45" } });
    expect(screen.getByTestId("group-cap-value").textContent).toBe("0.45");
    fireEvent.click(screen.getAllByTestId("group-row")[0]);
    await screen.findByTestId("group-view");
    fireEvent.click(mergeButton());
    fireEvent.click(await screen.findByRole("button", { name: "Merge 2 people" }));
    await waitFor(() => expect(bodiesTo(served, "/api/merge")).toHaveLength(1));
    expect(bodiesTo(served, "/api/merge")[0]).toMatchObject({ found_by: FOUND_BY });
  });

  it("keeps the open group's cap when a grouping at another cap replaces the list behind it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const served = server({ mergeAnswer: { code: 202, body: mergeRun() } });
      await openLarge(served);
      served.status = groupingStatus({ state: "done", cap: 0.45, assignment_generation: 1, groups: 1 });
      served.result = groupingResult([PAIR], 0.45);
      await act(() => vi.advanceTimersByTimeAsync(SCAN_IDLE_POLL_MS));
      await waitFor(() => expect(vi.mocked(fetch).mock.calls.map(([url]) => String(url))).toContain("/api/groups?cap=0.45"));
      fireEvent.click(mergeButton());
      fireEvent.click(await screen.findByRole("button", { name: "Merge 2 people" }));
      await waitFor(() => expect(bodiesTo(served, "/api/merge")).toHaveLength(1));
      expect(bodiesTo(served, "/api/merge")[0]).toMatchObject({ anchor_id: "big", found_by: FOUND_BY });
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps Merge and name off until a name is typed, then sends it stripped and names it in the confirmation", async () => {
    const served = server({ mergeAnswer: { code: 202, body: mergeRun() } });
    await openLarge(served);
    expect(nameButton().disabled).toBe(true);
    expect(nameButton().title).toBe("Type the name first");
    fireEvent.change(nameField(), { target: { value: "   " } });
    expect(nameButton().disabled).toBe(true);
    fireEvent.change(nameField(), { target: { value: "  Sam Example  " } });
    expect(nameButton().disabled).toBe(false);
    fireEvent.click(nameButton());
    expect((await screen.findByTestId("merge-change")).textContent).toBe('Afterwards the target will be named "Sam Example".');
    fireEvent.click(screen.getByRole("button", { name: "Merge 2 people" }));
    await waitFor(() => expect(bodiesTo(served, "/api/merge")).toHaveLength(1));
    expect(bodiesTo(served, "/api/merge")[0]).toEqual({ anchor_id: "big", person_ids: ["mid", "small"], face_ids: [], name: "Sam Example", found_by: FOUND_BY });
  });

  it("sends hide and says in the confirmation that the target is hidden in Immich too", async () => {
    const served = server({ mergeAnswer: { code: 202, body: mergeRun() } });
    await openLarge(served);
    fireEvent.click(hideButton());
    expect((await screen.findByTestId("merge-change")).textContent).toBe("Afterwards the target will be hidden in Immich too.");
    fireEvent.click(screen.getByRole("button", { name: "Merge 2 people" }));
    await waitFor(() => expect(bodiesTo(served, "/api/merge")).toHaveLength(1));
    expect(bodiesTo(served, "/api/merge")[0]).toEqual({ anchor_id: "big", person_ids: ["mid", "small"], face_ids: [], hide: true, found_by: FOUND_BY });
  });

  it("says a simulated naming in a dry run, which needs no person.update", async () => {
    const served = server({ mergeAnswer: { code: 202, body: mergeRun({ mode: "dry_run", outcome: "simulated" }) } });
    await openLarge(served, groupsStatus({ permissions: ["person.merge"] }, true));
    fireEvent.change(nameField(), { target: { value: "Sam Example" } });
    expect(nameButton().disabled).toBe(false);
    expect(hideButton().disabled).toBe(false);
    fireEvent.click(nameButton());
    expect((await screen.findByTestId("merge-change")).textContent).toBe('Simulated: afterwards the target would be named "Sam Example".');
    fireEvent.click(screen.getByRole("button", { name: "Simulate merge" }));
    await waitFor(() => expect(bodiesTo(served, "/api/merge")).toHaveLength(1));
  });

  it("keeps naming and hiding off for a live key without person.update, and still merges", async () => {
    await openLarge(server(), groupsStatus({ permissions: ["person.merge", "face.update"] }));
    fireEvent.change(nameField(), { target: { value: "Sam Example" } });
    const why = "The API key lacks person.update, which naming or hiding the target needs.";
    expect(nameButton().disabled).toBe(true);
    expect(nameButton().title).toBe(why);
    expect(hideButton().disabled).toBe(true);
    expect(hideButton().title).toBe(why);
    expect(mergeButton().disabled).toBe(false);
  });

  it("shows the server's refusal in the confirmation", async () => {
    const served = server({ mergeAnswer: { code: 422, body: { detail: "The target already has a name, so it cannot be named." } } });
    await openLarge(served);
    fireEvent.change(nameField(), { target: { value: "Sam Example" } });
    fireEvent.click(nameButton());
    fireEvent.click(await screen.findByRole("button", { name: "Merge 2 people" }));
    expect((await screen.findByTestId("merge-refusal")).textContent).toContain("The target already has a name, so it cannot be named.");
    expect(screen.getByRole("button", { name: "Merge 2 people" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Show the running merge" })).toBeNull();
  });

  it("shows the 403 for a key the status could not see in the confirmation", async () => {
    const served = server({ mergeAnswer: { code: 403, body: { detail: "The API key lacks person.update." } } });
    await openLarge(served);
    fireEvent.click(hideButton());
    fireEvent.click(await screen.findByRole("button", { name: "Merge 2 people" }));
    expect((await screen.findByTestId("merge-refusal")).textContent).toContain("The API key lacks person.update.");
  });

  it("holds every action off while an Orientation run is active", async () => {
    const orientation = {
      run_id: "run-9",
      journal_id: 9,
      kind: "apply",
      state: "running",
      mode: "live",
      outcome: null,
      totals: { assets: 1 },
      done: 0,
      items: [],
      dry_run_reason: null,
      error: null,
      started_at: "2026-01-01T00:00:00+00:00",
      finished_at: null,
    };
    await openLarge(server({ current: orientation }));
    const note = "An Orientation tab apply run is active, so no merge can start until it ends.";
    await waitFor(() => expect(mergeButton().disabled).toBe(true));
    expect(mergeButton().title).toBe(note);
    expect(nameButton().title).toBe(note);
    expect(hideButton().title).toBe(note);
    expect(screen.getByTestId("other-run-note").textContent).toBe(note);
  });

  it("holds every action off for a merge that starts while the group is open, and shows its progress when asked", async () => {
    const served = server();
    await openLarge(served);
    const running = mergeRun({ state: "running", outcome: null, finished_at: null });
    const comeBack = () => act(async () => void document.dispatchEvent(new Event("visibilitychange")));
    const note = "A workbench merge is active, so no merge can start until it ends.";
    served.current = running;
    await comeBack();
    expect([mergeButton().disabled, mergeButton().title]).toEqual([true, note]);
    expect([nameButton().title, hideButton().title]).toEqual([note, note]);
    expect(screen.getByTestId("other-run-note").textContent).toContain(note);
    expect(screen.queryByTestId("merge-dialog")).toBeNull();

    served.current = undefined;
    await comeBack();
    expect(mergeButton().disabled).toBe(false);
    expect(screen.queryByTestId("other-run-note")).toBeNull();

    served.current = running;
    served.polled = running;
    await comeBack();
    fireEvent.click(screen.getByRole("button", { name: "Show progress" }));
    expect(screen.getByTestId("merge-progress-text")).toBeTruthy();
    expect(screen.queryByTestId("other-run-note")).toBeNull();
  });

  async function endedElsewhere(patch: Partial<MergeRun>): Promise<void> {
    const served = server();
    await openLarge(served);
    fireEvent.change(nameField(), { target: { value: "Ann" } });
    fireEvent.click(document.querySelector("[data-candidate-id=small]")!);
    expect(selectedText()).toBe("1 of 2 other people selected");
    const running = mergeRun({ ...patch, state: "running", outcome: null, finished_at: null });
    served.current = running;
    served.polled = running;
    await act(async () => void document.dispatchEvent(new Event("visibilitychange")));
    fireEvent.click(screen.getByRole("button", { name: "Show progress" }));
    served.current = undefined;
    served.polled = mergeRun(patch);
    fireEvent.click(await screen.findByRole("button", { name: "Close" }, { timeout: 3000 }));
  }

  it("keeps the group open, with its typed name, after a run that left its people alone", async () => {
    await endedElsewhere({ anchor_id: "solo", merged: [{ id: "twin", kind: "person" }] });
    expect(screen.getByTestId("group-view")).toBeTruthy();
    expect((nameField() as HTMLInputElement).value).toBe("Ann");
    expect(selectedText()).toBe("1 of 2 other people selected");
    expect(mergeButton().disabled).toBe(false);
  });

  it.each([
    ["into its target", { merged: [{ id: "twin", kind: "person" as const }] }],
    ["into another of its people", { anchor_id: "mid", merged: [{ id: "twin", kind: "person" as const }] }],
    ["that merged one of its people away", { anchor_id: "solo", merged: [{ id: "mid", kind: "person" as const }] }],
  ])("closes the group after a run %s", async (_, patch) => {
    await endedElsewhere(patch);
    expect(screen.queryByTestId("group-view")).toBeNull();
    expect(screen.getByTestId("merge-banner")).toBeTruthy();
  });

  it("holds every action off while a merge confirmation is open", async () => {
    await openLarge(server());
    fireEvent.click(mergeButton());
    await screen.findByRole("button", { name: "Merge 2 people" });
    expect(mergeButton().disabled).toBe(true);
    expect(hideButton().disabled).toBe(true);
  });
});

describe("after a run", () => {
  async function runMerge(served: GroupsServer) {
    await openLarge(served);
    fireEvent.click(mergeButton());
    fireEvent.click(await screen.findByRole("button", { name: "Merge 2 people" }));
    await screen.findByTestId("merge-headline");
  }

  it("closes the group, lists the groups as out of date, and keeps the banner and its report", async () => {
    const served = server({ mergeAnswer: { code: 202, body: mergeRun() } });
    await runMerge(served);
    // The merge changed the library, so the groups are asked for again and the server holds none.
    served.result = null;
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect((await screen.findByTestId("groups-out-of-date")).textContent).toContain("out of date");
    expect(screen.queryByTestId("group-view")).toBeNull();
    expect(screen.getByTestId("merge-banner").textContent).toContain("Merged 2 people into");
    fireEvent.click(screen.getByRole("button", { name: "View report" }));
    expect(await screen.findByTestId("merge-headline")).toBeTruthy();
  });

  it("shows the report that says a stopped run sent no name or hide", async () => {
    const served = server({
      mergeAnswer: {
        code: 202,
        body: mergeRun({
          outcome: "stopped",
          done: { people_merged: 1, faces_assigned: 0 },
          merged: [{ id: "mid", kind: "person" }],
          not_attempted: [{ id: "small", kind: "person", reason: "stopped" }],
          anchor_update: { name: "Sam Example", hide: false, status: "not_attempted" },
        }),
      },
    });
    await openLarge(served);
    fireEvent.change(nameField(), { target: { value: "Sam Example" } });
    fireEvent.click(nameButton());
    fireEvent.click(await screen.findByRole("button", { name: "Merge 2 people" }));
    expect((await screen.findByTestId("report-anchor-update")).textContent).toBe("The anchor was not named or hidden, the run ended before it.");
    expect(screen.getByTestId("merge-headline").textContent).toContain("stopped");
    served.result = null;
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect((await screen.findByTestId("merge-banner")).textContent).toContain("Merge stopped");
  });

  it("keeps the group, its progress, and its report when the poll answers idle mid-run, then offers Group again at the remembered cap", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const running = mergeRun({ state: "running", outcome: null, finished_at: null, done: { people_merged: 0, faces_assigned: 0 } });
      const served = server({
        status: groupingStatus({ state: "done", cap: 0.35, assignment_generation: 1, groups: 2 }),
        result: groupingResult([LARGE, PAIR], 0.35),
        mergeAnswer: { code: 202, body: running },
        polled: running,
      });
      await openLarge(served);
      fireEvent.click(mergeButton());
      fireEvent.click(await screen.findByRole("button", { name: "Merge 2 people" }));
      await screen.findByTestId("merge-progress-text");
      // The backend reset its job to idle when the merge began, and the page's next status read sees it.
      expect(served.status.state).toBe("idle");
      await act(() => vi.advanceTimersByTimeAsync(SCAN_IDLE_POLL_MS));
      await waitFor(() => expect(screen.getByTestId("merge-progress-text")).toBeTruthy());
      expect(screen.getByTestId("group-view")).toBeTruthy();
      expect(screen.queryByTestId("groups-none")).toBeNull();

      served.polled = mergeRun();
      await act(() => vi.advanceTimersByTimeAsync(2000));
      await screen.findByTestId("merge-headline");
      fireEvent.click(screen.getByRole("button", { name: "Close" }));
      expect((await screen.findByTestId("groups-out-of-date")).textContent).toContain("out of date");
      expect(screen.getByTestId("merge-banner").textContent).toContain("Merged 2 people into");
      expect(screen.getByTestId("group-cap-value").textContent).toBe("0.35");
      expect(screen.queryByTestId("groups-none")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Group again" }));
      await waitFor(() => expect(bodiesTo(served, "/api/groups")).toEqual([{ cap: 0.35 }]));
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the list when a dry run changed nothing", async () => {
    const served = server({ mergeAnswer: { code: 202, body: mergeRun({ mode: "dry_run", outcome: "simulated" }) } });
    await openLarge(served, groupsStatus({}, true));
    fireEvent.click(mergeButton());
    fireEvent.click(await screen.findByRole("button", { name: "Simulate merge" }));
    await screen.findByTestId("merge-headline");
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await screen.findAllByTestId("group-row");
    expect(screen.getByTestId("merge-banner").textContent).toContain("Simulated");
    expect(screen.queryByTestId("groups-out-of-date")).toBeNull();
  });
});

describe("the page", () => {
  it("does not start a grouping on its own", async () => {
    const served = server({ status: groupingStatus(), result: null });
    render(<GroupsPage status={groupsStatus()} />);
    await screen.findByTestId("groups-none");
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(bodiesTo(served, "/api/groups")).toEqual([]);
  });
});
