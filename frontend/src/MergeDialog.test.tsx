import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { faceUrl } from "./api";
import MergeDialog, { type ConfirmInfo } from "./MergeDialog";
import { FROM_APP, IdleObserver, PROXY_REPLIES, proxied } from "./testStubs";
import type { Candidate, MergeRun } from "./types";

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", IdleObserver);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const person: Candidate = {
  kind: "person",
  id: "p1",
  person_id: "p1",
  name: null,
  is_hidden: false,
  face_count: 3,
  best_distance: 0.3,
  best_face: { id: "f1", asset_id: "a1", box: [0, 0, 1, 1] },
  anchor_face_id: "x",
  in_cap_count: 1,
  photo_date: "2020-01-01T00:00:00",
  co_occurrence: 0,
  in_cap_distances: [0.3],
  known_companions: 0,
  also_close_to: null,
};

const info: ConfirmInfo = {
  anchorId: "anchor",
  anchorName: "Person 1",
  anchorFaces: 10,
  anchorFace: "af",
  chosen: [person],
  hiddenSelected: [],
  mode: { dryRun: false, reason: null, canAssignFaces: true, blocked: null },
  readsQueue: false,
};

const running: MergeRun = {
  run_id: "9",
  journal_id: 9,
  kind: "merge",
  state: "running",
  mode: "live",
  outcome: null,
  anchor_id: "anchor",
  totals: { people: 120, faces: 12 },
  done: { people_merged: 50, faces_assigned: 0 },
  chunk: { index: 2, count: 3 },
  merged: [],
  failed: [],
  not_attempted: [],
  error: null,
  started_at: "2026-01-01T00:00:00+00:00",
  finished_at: null,
};

const finished: MergeRun = { ...running, state: "done", outcome: "completed", done: { people_merged: 2, faces_assigned: 0 }, totals: { people: 2, faces: 0 }, finished_at: "2026-01-01T00:01:00+00:00" };

const postsOf = (mock: ReturnType<typeof vi.fn>) => mock.mock.calls.filter(([, init]) => (init as RequestInit | undefined)?.method === "POST");

describe("MergeDialog", () => {
  it("closes on Cancel and on Esc without sending a request", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const onClose = vi.fn();
    render(<MergeDialog confirm={info} initialRun={null} lookup={new Map()} onClose={onClose} />);
    expect(await screen.findByRole("button", { name: "Merge 1 person" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.keyDown(document, { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledWith(null);
    expect(postsOf(fetchMock)).toEqual([]);
  });

  it("cannot be dismissed with Esc while the run is going, and Stop reads Stopping and stays disabled", async () => {
    const stopped = { ...running };
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => Promise.resolve({ headers: FROM_APP, ok: true, status: 200, text: () => Promise.resolve(JSON.stringify(stopped)), json: () => Promise.resolve(stopped), url })),
    );
    const onClose = vi.fn();
    render(<MergeDialog confirm={null} initialRun={running} lookup={new Map()} onClose={onClose} />);
    expect(screen.getByTestId("merge-progress-text").textContent).toBe("Merging chunk 2 of 3: 50 of 120 people, 0 of 12 faces");
    fireEvent.keyDown(document, { key: "Escape" });
    expect(onClose).not.toHaveBeenCalled();
    const stop = screen.getByRole("button", { name: "Stop after this chunk" });
    await act(async () => fireEvent.click(stop));
    await waitFor(() => expect((screen.getByRole("button", { name: "Stopping..." }) as HTMLButtonElement).disabled).toBe(true));
  });

  it("shows the refusal and leaves Cancel available, offering the running merge on a 409", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve({ headers: FROM_APP, ok: false, status: 409, text: () => Promise.resolve(JSON.stringify({ detail: "A merge is already running" })) })),
    );
    render(<MergeDialog confirm={info} initialRun={null} lookup={new Map()} onClose={vi.fn()} />);
    const mergeButton = await screen.findByRole("button", { name: "Merge 1 person" });
    await act(async () => fireEvent.click(mergeButton));
    await waitFor(() => expect(screen.getByTestId("merge-refusal").textContent).toContain("A merge is already running"));
    expect(screen.getByRole("button", { name: "Show the running merge" })).toBeTruthy();
  });

  it("names an orientation run that refuses the merge rather than offering a merge view", async () => {
    const apply = { run_id: "2", journal_id: 2, kind: "apply", state: "running", mode: "live", outcome: null, items: [] };
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) =>
        url === "/api/merge/current"
          ? Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(apply), text: () => Promise.resolve(JSON.stringify(apply)) })
          : Promise.resolve({ headers: FROM_APP, ok: false, status: 409, text: () => Promise.resolve(JSON.stringify({ detail: "An apply run is active" })) }),
      ),
    );
    const onClose = vi.fn();
    render(<MergeDialog confirm={info} initialRun={null} lookup={new Map()} onClose={onClose} />);
    const mergeButton = await screen.findByRole("button", { name: "Merge 1 person" });
    await act(async () => fireEvent.click(mergeButton));
    await waitFor(() =>
      expect(screen.getByTestId("merge-refusal").textContent).toBe("An Orientation tab apply run is active, so no merge can start until it ends."),
    );
    expect(screen.queryByRole("button", { name: "Show the running merge" })).toBeNull();
    expect(screen.queryByTestId("merge-progress-text")).toBeNull();
    expect(onClose).not.toHaveBeenCalled();
  });

  it.each(PROXY_REPLIES)("says after %s that it is not known whether the stop arrived", async (_name, reply, reason) => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    proxied((url) => url.endsWith("/stop"), reply);
    render(<MergeDialog confirm={null} initialRun={running} lookup={new Map()} onClose={vi.fn()} />);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Stop after this chunk" })));
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain(`Not known whether the stop arrived: ${reason}.`));
  });

  describe("after a start whose answer is lost", () => {
    const current = (run: MergeRun | null) =>
      vi.stubGlobal(
        "fetch",
        vi.fn((url: string) => {
          if (url !== "/api/merge/current" || run === null) return Promise.resolve({ headers: FROM_APP, ok: false, status: 404, text: () => Promise.resolve('{"detail":"No run"}') });
          return Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(run), text: () => Promise.resolve(JSON.stringify(run)) });
        }),
      );
    const start = async (reply: () => Response) => {
      proxied((url) => url === "/api/merge", reply);
      render(<MergeDialog confirm={info} initialRun={null} lookup={new Map()} onClose={vi.fn()} />);
      const button = await screen.findByRole("button", { name: "Merge 1 person" });
      await act(async () => fireEvent.click(button));
    };

    // The run of what the dialog sends.
    const asked: MergeRun = { ...running, unsent: [{ id: "p1", kind: "person" }] };

    it.each(PROXY_REPLIES)("follows the merge asked for after %s", async (_name, reply) => {
      current(asked);
      await start(reply);
      await waitFor(() => expect(screen.getByTestId("merge-progress-text").textContent).toContain("Merging chunk 2 of 3"));
      expect(screen.queryByTestId("merge-refusal")).toBeNull();
    });

    it.each(PROXY_REPLIES)("says after %s that it is not known whether the merge started", async (_name, reply, reason) => {
      current(null);
      await start(reply);
      await waitFor(() => expect(screen.getByTestId("merge-refusal").textContent).toBe(`Not known whether the merge started: ${reason}. Check the recent runs before you try again.`));
    });

    it.each<[string, Partial<MergeRun>]>([
      ["other people", { unsent: [{ id: "p2", kind: "person" }] }],
      ["one more face", { unsent: [{ id: "p1", kind: "person" }, { id: "f9", kind: "face" }] }],
      ["the other mode", { mode: "dry_run" }],
      ["a name that was not sent", { anchor_update: { name: "Somebody", hide: false, status: "pending", sent: null, dropped: [] } }],
      ["a hiding that was not sent", { anchor_update: { name: null, hide: true, status: "pending", sent: null, dropped: [] } }],
    ])("does not follow a merge of the same person with %s", async (_name, other) => {
      current({ ...asked, ...other });
      await start(PROXY_REPLIES[0][1]);
      await waitFor(() => expect(screen.getByTestId("merge-refusal").textContent).toContain("Not known whether the merge started"));
      expect(screen.queryByTestId("merge-progress-text")).toBeNull();
    });

    it("does not take another anchor's merge for the one asked for", async () => {
      current({ ...asked, anchor_id: "somebody else" });
      await start(PROXY_REPLIES[0][1]);
      await waitFor(() => expect(screen.getByTestId("merge-refusal").textContent).toContain("Not known whether the merge started"));
      expect(screen.getByTestId("merge-refusal").textContent).toContain("A workbench merge is active, so no merge can start until it ends.");
      expect(screen.queryByTestId("merge-progress-text")).toBeNull();
    });
  });

  it("warns while a face detection may still run in Immich, and not otherwise", async () => {
    let detection = { running: true, last_request_at: null, warn: true };
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) =>
        url === "/api/orientation/detection"
          ? Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(detection), text: () => Promise.resolve(JSON.stringify(detection)) })
          : new Promise(() => {}),
      ),
    );
    const { unmount } = render(<MergeDialog confirm={info} initialRun={null} lookup={new Map()} onClose={vi.fn()} />);
    await waitFor(() => expect(document.querySelector('[data-warning="detection"]')?.textContent).toContain("Immich's queue status shows face detection running."));
    expect((screen.getByRole("button", { name: "Merge 1 person" }) as HTMLButtonElement).disabled).toBe(false);
    unmount();
    detection = { running: false, last_request_at: null, warn: false };
    render(<MergeDialog confirm={info} initialRun={null} lookup={new Map()} onClose={vi.fn()} />);
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.length).toBe(2));
    await act(async () => new Promise((settle) => setTimeout(settle, 20)));
    expect(document.querySelector('[data-warning="detection"]')).toBeNull();
  });

  it("says a queue it could not read once the read ends, and still offers the merge", async () => {
    let fail: (reason: Error) => void = () => undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => new Promise((_, reject) => (url === "/api/orientation/detection" ? (fail = reject) : undefined))),
    );
    render(<MergeDialog confirm={info} initialRun={null} lookup={new Map()} onClose={vi.fn()} />);
    expect(document.querySelector('[data-warning="detection-unread"]')).toBeNull();
    await act(async () => fail(new TypeError("Failed to fetch")));
    expect(document.querySelector('[data-warning="detection-unread"]')?.textContent).toContain("Whether Immich is running face detection could not be read");
    expect((screen.getByRole("button", { name: "Merge 1 person" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("names a held face detection request that refuses the merge, until the slot frees", async () => {
    const held = { run_id: null, journal_id: null, held_id: "held-1", kind: "detection", state: "running", mode: "live", outcome: null, work: "face detection request", started_at: "2026-01-01T00:00:00+00:00", finished_at: null };
    let freed = false;
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) =>
        url === "/api/merge/current"
          ? freed
            ? Promise.resolve({ headers: FROM_APP, ok: false, status: 404, text: () => Promise.resolve(JSON.stringify({ detail: "No run is active" })) })
            : Promise.resolve({ headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve(held), text: () => Promise.resolve(JSON.stringify(held)) })
          : Promise.resolve({ headers: FROM_APP, ok: false, status: 409, text: () => Promise.resolve(JSON.stringify({ detail: "A face detection request is active" })) }),
      ),
    );
    render(<MergeDialog confirm={info} initialRun={null} lookup={new Map()} onClose={vi.fn()} />);
    const mergeButton = await screen.findByRole("button", { name: "Merge 1 person" });
    await act(async () => fireEvent.click(mergeButton));
    await waitFor(() => expect(screen.getByTestId("merge-refusal").textContent).toBe("A face detection request is active, so no merge can start until it ends."));
    expect(screen.queryByTestId("merge-progress-text")).toBeNull();
    freed = true;
    await waitFor(() => expect(screen.getByTestId("merge-refusal").textContent).toBe("The run that held the slot has ended, so confirming again may start this merge."), {
      timeout: 4000,
    });
  });

  it("says the slot has ended where it frees before the refusal is read", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) =>
        url === "/api/merge/current"
          ? Promise.resolve({ headers: FROM_APP, ok: false, status: 404, text: () => Promise.resolve(JSON.stringify({ detail: "No run is active" })) })
          : Promise.resolve({ headers: FROM_APP, ok: false, status: 409, text: () => Promise.resolve(JSON.stringify({ detail: "A face detection request is active" })) }),
      ),
    );
    render(<MergeDialog confirm={info} initialRun={null} lookup={new Map()} onClose={vi.fn()} />);
    const mergeButton = await screen.findByRole("button", { name: "Merge 1 person" });
    await act(async () => fireEvent.click(mergeButton));
    await waitFor(() => expect(screen.getByTestId("merge-refusal").textContent).toBe("The run that held the slot has ended, so confirming again may start this merge."));
  });

  it("explains an untested Immich version and disables the live merge button", () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const reason = "Immich 4.1.0 is outside the range this release was tested on (4.0.0 to 4.0.0), so merging is off.";
    const blocked: ConfirmInfo = { ...info, mode: { ...info.mode, blocked: reason } };
    render(<MergeDialog confirm={blocked} initialRun={null} lookup={new Map()} onClose={vi.fn()} />);
    expect(screen.getByTestId("merge-blocked").textContent).toContain(reason);
    const button = screen.getByRole("button", { name: "Merge" }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    fireEvent.click(button);
    expect(postsOf(fetchMock)).toEqual([]);
  });

  it("announces no merge when the key is unknown and dry run is off", () => {
    vi.stubGlobal("fetch", vi.fn());
    const reason = "No API key is set, so merging is off until that is resolved.";
    const blocked: ConfirmInfo = { ...info, mode: { ...info.mode, blocked: reason } };
    render(<MergeDialog confirm={blocked} initialRun={null} lookup={new Map()} onClose={vi.fn()} />);
    const text = screen.getByTestId("merge-summary").textContent ?? "";
    expect(text).toContain("Selected to merge into this person:");
    expect(text).not.toContain("will be");
    expect(screen.queryByRole("button", { name: /^Merge \d/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Simulate/ })).toBeNull();
  });

  describe("a report opened from history", () => {
    const finished: MergeRun = {
      ...running,
      state: "done",
      outcome: "completed",
      totals: { people: 3, faces: 0 },
      done: { people_merged: 3, faces_assigned: 0 },
      merged: [
        { id: "aaaaaaaa-1", kind: "person" },
        { id: "bbbbbbbb-2", kind: "person" },
        { id: "cccccccc-3", kind: "person" },
      ],
      people: [
        { id: "aaaaaaaa-1", name: "Ada Example", feature_face_id: "face-a" },
        { id: "bbbbbbbb-2", name: null, feature_face_id: "face-b" },
        { id: "cccccccc-3", name: "Grace Example", feature_face_id: null },
      ],
      finished_at: "2026-01-01T00:01:00+00:00",
    };

    // jsdom has no layout, so the virtual list sees a zero-height scroller unless the element reports a size.
    beforeEach(() => {
      vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(220);
      vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(400);
    });

    const rows = () => screen.getAllByTestId("report-item");

    it("shows each person's recorded name and thumbnail, and a placeholder for a person with no feature face", () => {
      vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
      render(<MergeDialog confirm={null} initialRun={finished} readOnly lookup={new Map()} onClose={vi.fn()} />);
      const [ada, unnamed, grace] = rows();
      expect(ada.textContent).toContain("Ada Example");
      expect(ada.querySelector("img")?.getAttribute("src")).toBe(faceUrl("face-a", 160));
      expect(unnamed.textContent).toContain("Unnamed person");
      expect(unnamed.querySelector("img")?.getAttribute("src")).toBe(faceUrl("face-b", 160));
      expect(grace.textContent).toContain("Grace Example");
      expect(grace.querySelector("img")).toBeNull();
      expect(grace.querySelector("[data-testid=report-placeholder]")).not.toBeNull();
    });

    it("swaps a thumbnail whose face no longer exists for the placeholder", () => {
      vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
      render(<MergeDialog confirm={null} initialRun={finished} readOnly lookup={new Map()} onClose={vi.fn()} />);
      const image = rows()[0].querySelector("img");
      expect(image).not.toBeNull();
      fireEvent.error(image as HTMLImageElement);
      expect(rows()[0].querySelector("img")).toBeNull();
      expect(rows()[0].querySelector("[data-testid=report-placeholder]")).not.toBeNull();
      expect(rows()[0].textContent).toContain("Ada Example");
    });

    it("lists the in-flight and unsent people of an interrupted run", () => {
      vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
      const interrupted: MergeRun = {
        ...finished,
        outcome: "interrupted",
        merged: [{ id: "aaaaaaaa-1", kind: "person" }],
        in_flight: [{ id: "bbbbbbbb-2", kind: "person" }],
        unsent: [{ id: "cccccccc-3", kind: "person" }],
      };
      render(<MergeDialog confirm={null} initialRun={interrupted} readOnly lookup={new Map()} onClose={vi.fn()} />);
      const inFlight = screen.getByTestId("report-in-flight");
      expect(inFlight.textContent).toContain("May already be merged in Immich");
      expect(inFlight.getAttribute("data-count")).toBe("1");
      expect(inFlight.textContent).toContain("Unnamed person");
      const unsent = screen.getByTestId("report-unsent");
      expect(unsent.textContent).toContain("Not sent to Immich");
      expect(unsent.textContent).toContain("Grace Example");
    });

    it("does not say a dry run's in-flight people may be merged in Immich", () => {
      vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
      const interrupted: MergeRun = { ...finished, mode: "dry_run", outcome: "interrupted", in_flight: [{ id: "bbbbbbbb-2", kind: "person" }] };
      render(<MergeDialog confirm={null} initialRun={interrupted} readOnly lookup={new Map()} onClose={vi.fn()} />);
      const inFlight = screen.getByTestId("report-in-flight");
      expect(inFlight.textContent).toContain("In flight when interrupted");
      expect(inFlight.textContent).not.toContain("merged in Immich");
    });

    it("omits the in-flight and unsent lists when a run has none", () => {
      vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
      render(<MergeDialog confirm={null} initialRun={{ ...finished, in_flight: [], unsent: [] }} readOnly lookup={new Map()} onClose={vi.fn()} />);
      expect(screen.queryByTestId("report-in-flight")).toBeNull();
      expect(screen.queryByTestId("report-unsent")).toBeNull();
    });

    it("keeps the id tail and a placeholder for a run that recorded no people", () => {
      vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
      render(<MergeDialog confirm={null} initialRun={{ ...finished, people: undefined }} readOnly lookup={new Map()} onClose={vi.fn()} />);
      expect(rows()[0].textContent).toContain("Person");
      expect(rows()[0].querySelector("img")).toBeNull();
    });
  });
});

describe("MergeDialog report of the anchor's update", () => {
  it("states how naming and hiding the anchor went, and a failed update as its own row", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const update = { name: "Ada Example", hide: true, status: "sent" } as const;
    const { unmount } = render(<MergeDialog confirm={null} initialRun={{ ...finished, anchor_update: update }} lookup={new Map()} onClose={vi.fn()} />);
    expect(screen.getByTestId("report-anchor-update").textContent).toBe('The anchor was named "Ada Example" and hidden in Immich.');
    unmount();
    const failed = { ...finished, outcome: "partial", anchor_update: { ...update, status: "failed" }, failed: [{ id: "anchor", kind: "anchor", error: "Immich refused" }] } as MergeRun;
    render(<MergeDialog confirm={null} initialRun={failed} lookup={new Map()} onClose={vi.fn()} />);
    expect(screen.getByTestId("report-anchor-update").textContent).toBe("Naming and hiding the anchor failed, so it was not changed.");
    expect(screen.getByTestId("report-failed").textContent).toContain("Failed (1)");
  });

  it("shows no line for a merge that asked for no update", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<MergeDialog confirm={null} initialRun={{ ...finished, anchor_update: null }} lookup={new Map()} onClose={vi.fn()} />);
    expect(screen.queryByTestId("report-anchor-update")).toBeNull();
  });
});

describe("MergeDialog hover text", () => {
  const titleOf = (name: string | RegExp) => screen.getByRole("button", { name }).getAttribute("title");

  it("says a live merge is sent to Immich and a dry run is only recorded, and gives Cancel and Stop their meaning", async () => {
    vi.stubGlobal("fetch", vi.fn());
    const { unmount } = render(<MergeDialog confirm={info} initialRun={null} lookup={new Map()} onClose={vi.fn()} />);
    const send = await screen.findByRole("button", { name: "Merge 1 person" });
    expect(send.getAttribute("title")).toBe("Send this merge to Immich. Dry run is off.");
    expect(titleOf("Cancel")).toBe("Close this dialog without merging anything (Esc)");
    unmount();

    const simulated = { ...info, mode: { dryRun: true, reason: "Dry run is on in Settings, This tool.", canAssignFaces: true, blocked: null } };
    const { unmount: again } = render(<MergeDialog confirm={simulated} initialRun={null} lookup={new Map()} onClose={vi.fn()} />);
    expect((await screen.findByRole("button", { name: "Simulate merge" })).getAttribute("title")).toBe("Simulate this merge. Nothing is sent to Immich, and the run is only recorded.");
    again();

    const blocked = { ...info, mode: { dryRun: false, reason: null, canAssignFaces: true, blocked: "The API key lacks person.merge." } };
    render(<MergeDialog confirm={blocked} initialRun={null} lookup={new Map()} onClose={vi.fn()} />);
    expect((await screen.findByRole("button", { name: "Merge" })).getAttribute("title")).toBe("The API key lacks person.merge.");
  });

  it("says why Cancel is disabled while the merge is being started", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    render(<MergeDialog confirm={info} initialRun={null} lookup={new Map()} onClose={vi.fn()} />);
    const send = await screen.findByRole("button", { name: "Merge 1 person" });
    fetchMock.mockImplementation(() => new Promise(() => {}));
    fireEvent.click(send);
    expect(titleOf("Cancel")).toBe("The merge is being started, so this dialog cannot be closed");
  });

  it("titles the merge progress Stop and the report buttons", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const { unmount } = render(<MergeDialog confirm={null} initialRun={running} lookup={new Map()} onClose={vi.fn()} />);
    expect(titleOf("Stop after this chunk")).toBe("Stop this merge after the chunk or face group in progress. What was already merged stays merged.");
    unmount();
    const dry = render(<MergeDialog confirm={null} initialRun={{ ...running, mode: "dry_run" }} lookup={new Map()} onClose={vi.fn()} />);
    expect(titleOf("Stop after this chunk")).toBe("Stop this simulated merge after the chunk or face group in progress. Nothing is sent to Immich, so stopping changes nothing.");
    dry.unmount();
    render(<MergeDialog confirm={null} initialRun={{ ...running, state: "done", outcome: "completed", undo_run_id: null, payload_version: 2 }} lookup={new Map()} onClose={vi.fn()} />);
    expect(titleOf("Close")).toBe("Close this report (Esc)");
    expect(titleOf("Undo this merge")).toContain("before anything is sent to Immich");
  });
});
