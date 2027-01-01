import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import MergeDialog from "./MergeDialog";
import { FROM_APP, IdleObserver, PROXY_REPLIES, proxied } from "./testStubs";
import type { MergeRun, UndoRun } from "./types";
import UndoDialog from "./UndoDialog";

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
  totals: { people: 2, faces: 1 },
  done: { people_merged: 2, faces_assigned: 1 },
  chunk: { index: 1, count: 1 },
  merged: [
    { id: "aaaaaaaa-1", kind: "person" },
    { id: "bbbbbbbb-2", kind: "person" },
    { id: "ffffffff-3", kind: "face" },
  ],
  failed: [],
  not_attempted: [],
  error: null,
  undo_run_id: null,
  payload_version: 2,
  started_at: "2026-01-01T00:00:00+00:00",
  finished_at: "2026-01-01T00:01:00+00:00",
};

const done: UndoRun = {
  run_id: "5",
  journal_id: 5,
  kind: "merge_undo",
  state: "done",
  mode: "live",
  outcome: "completed",
  merge_id: 4,
  anchor_id: "anchor",
  totals: { people: 2, faces: 10, loose_faces: 1 },
  done: { people_restored: 2, faces_restored: 10, loose_faces_released: 1 },
  restored: [
    { old_id: "aaaaaaaa-1", new_id: "nnnnnnnn-1", name: "Ada Example", faces_restored: 6, feature_face: "restored" },
    { old_id: "bbbbbbbb-2", new_id: "nnnnnnnn-2", name: null, faces_restored: 4, feature_face: "not_recorded" },
  ],
  skipped: [],
  failed: [],
  not_attempted: [],
  anchor: { feature_face: "restored", name: "restored", birth_date: "unchanged" },
  holding: { id: "hhhhhhhh-1", faces: 1, deleted: true },
  limits: [],
  error: null,
  started_at: "2026-01-01T00:02:00+00:00",
  finished_at: "2026-01-01T00:03:00+00:00",
};

const answer = (body: unknown, status = 200) => Promise.resolve({ headers: FROM_APP, ok: status < 300, status, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });

describe("the merge report", () => {
  const person = (name: string) => vi.fn((url: string) => (url.startsWith("/api/people/") ? answer({ id: "anchor", name }) : new Promise(() => {})));
  const hidden: MergeRun = { ...merge, totals: { people: 0, faces: 0 }, done: { people_merged: 0, faces_assigned: 0 }, merged: [], anchor_update: { name: null, hide: true, status: "sent", sent: { hide: true } } };
  const unhidden: UndoRun = { ...done, totals: { people: 0, faces: 0, loose_faces: 0 }, done: { people_restored: 0, faces_restored: 0, loose_faces_released: 0 }, restored: [], anchor: { hidden: "restored" } };

  it("heads the report of a run that only hid with the person's name", async () => {
    vi.stubGlobal("fetch", person("Hana Example"));
    render(<MergeDialog confirm={null} initialRun={hidden} readOnly lookup={new Map()} onClose={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("merge-headline").textContent).toBe("Hid Hana Example"));
  });

  it("says what a run that only hides does while it runs, with no counts", async () => {
    vi.stubGlobal("fetch", person("Hana Example"));
    const running: MergeRun = { ...hidden, state: "running", outcome: null, anchor_update: { name: null, hide: true, status: "pending" } };
    render(<MergeDialog confirm={null} initialRun={running} readOnly lookup={new Map()} onClose={vi.fn()} />);
    await waitFor(() => expect(document.body.textContent).toContain("Hiding Hana Example"));
    expect(document.body.textContent).not.toContain("0 of 0");
  });

  it("shows no counts for an undo with nothing to count, while it runs and after", () => {
    vi.stubGlobal("fetch", person("Hana Example"));
    const running = render(<UndoDialog merge={null} initialRun={{ ...unhidden, state: "running", outcome: null }} onClose={vi.fn()} />);
    expect(document.body.textContent).toContain("Undoing");
    expect(document.body.textContent).not.toContain("0 of 0 people");
    running.unmount();
    render(<UndoDialog merge={null} initialRun={unhidden} onClose={vi.fn()} />);
    expect(screen.getByTestId("undo-headline").textContent).toBe("Undo completed");
    expect(screen.getByTestId("undo-journal").textContent).toBe("Journal entry 5");
  });

  it("heads a partial undo with nothing to count by whether anything is left to resume", () => {
    vi.stubGlobal("fetch", person("Hana Example"));
    const partial: UndoRun = { ...unhidden, outcome: "partial" };
    const open = render(<UndoDialog merge={null} initialRun={{ ...partial, failed: [{ id: "anchor", kind: "anchor", error: "Immich refused" }] }} onClose={vi.fn()} />);
    expect(screen.getByTestId("undo-headline").textContent).toBe("Undo left something as it was, and is not finished");
    open.unmount();
    render(<UndoDialog merge={null} initialRun={partial} onClose={vi.fn()} />);
    expect(screen.getByTestId("undo-headline").textContent).toBe("Undo finished, something was left as it was");
  });

  it("resumes the undo of a run that only hid with no word of recreated people", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<UndoDialog merge={{ ...hidden, undo_run_id: null, unfinished_undo_id: 5 }} initialRun={null} onClose={vi.fn()} />);
    expect(screen.getByTestId("undo-summary").textContent).toBe("Undo run 5 did not finish. Resuming restores what it can of the rest. What you changed in Immich since then is left as it is.");
    expect(screen.queryByTestId("undo-new-ids")).toBeNull();
  });

  it("undoes a run that only named or hid with no word of recreated people", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const named: MergeRun = { ...merge, totals: { people: 0, faces: 0 }, merged: [], anchor_update: { name: "Ada Example", hide: false, status: "sent", sent: { name: "Ada Example" } } };
    render(<UndoDialog merge={named} initialRun={null} onClose={vi.fn()} />);
    expect(screen.queryByTestId("undo-new-ids")).toBeNull();
    expect(screen.getByRole("button", { name: "Undo merge" }).getAttribute("title")).toBe(
      "Undo this change. When dry run is on in Settings, the undo is only simulated and nothing is sent to Immich.",
    );
    expect(screen.getByTestId("undo-summary").textContent).toBe("Undoing will clear the name it gave the target, if the target still has it.");
  });

  it("offers the undo for a finished live merge, and opens its confirmation with the counts and the new-id warning", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<MergeDialog confirm={null} initialRun={merge} readOnly lookup={new Map()} onClose={vi.fn()} />);
    fireEvent.click(screen.getByTestId("undo-open"));
    expect(screen.getByTestId("undo-summary").textContent).toContain("recreate up to 2 people and move their faces back and return up to 1 loose face to unassigned");
    expect(screen.getByTestId("undo-new-ids").textContent).toContain("Recreated people get new ids");
    expect(screen.getByTestId("undo-new-ids").textContent).toContain("links or people shared with another user");
    expect(screen.queryByTestId("undo-limits")).toBeNull();
  });

  it("says an update-only merge will clear the name and unhide the target", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const update = { name: "Alex", hide: true, status: "sent" as const, sent: { name: "Alex", hide: true } };
    render(<MergeDialog confirm={null} initialRun={{ ...merge, merged: [], anchor_update: update }} readOnly lookup={new Map()} onClose={vi.fn()} />);
    fireEvent.click(screen.getByTestId("undo-open"));
    const text = screen.getByTestId("undo-summary").textContent ?? "";
    expect(text).toContain("clear the name it gave the target, if the target still has it and unhide the target, if it is still hidden");
    expect(text).not.toContain("change nothing");
  });

  it("names what a version 1 journal cannot restore", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<MergeDialog confirm={null} initialRun={{ ...merge, payload_version: 1 }} readOnly lookup={new Map()} onClose={vi.fn()} />);
    fireEvent.click(screen.getByTestId("undo-open"));
    expect(screen.getByTestId("undo-limits").textContent).toContain("birth date, favorite flag, color, feature face");
  });

  it("offers no undo for a dry run, an undone merge, or a run in progress, and says which run undid it", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const { unmount } = render(<MergeDialog confirm={null} initialRun={{ ...merge, mode: "dry_run" }} readOnly lookup={new Map()} onClose={vi.fn()} />);
    expect(screen.queryByTestId("undo-open")).toBeNull();
    unmount();
    render(<MergeDialog confirm={null} initialRun={{ ...merge, undo_run_id: 7 }} readOnly lookup={new Map()} onClose={vi.fn()} />);
    expect(screen.queryByTestId("undo-open")).toBeNull();
    expect(screen.getByTestId("report-undone").textContent).toBe("This merge was undone by run 7.");
  });

  it("offers to resume an undo that did not finish, and says what resuming does", async () => {
    const fetchMock = vi.fn((_url: string, init?: RequestInit) => (init?.method === "POST" ? answer({ ...done, state: "running", outcome: null }, 202) : new Promise(() => {})));
    vi.stubGlobal("fetch", fetchMock);
    render(<MergeDialog confirm={null} initialRun={{ ...merge, unfinished_undo_id: 5 }} readOnly lookup={new Map()} onClose={vi.fn()} />);
    expect(screen.getByTestId("report-unfinished-undo").textContent).toContain("Undo run 5 did not finish");
    expect(screen.queryByTestId("report-undone")).toBeNull();
    expect(screen.getByTestId("undo-open").textContent).toBe("Resume undo");
    expect(screen.getByTestId("undo-open").getAttribute("title")).toContain("resumes the undo");
    fireEvent.click(screen.getByTestId("undo-open"));
    expect(screen.getByRole("dialog", { name: "Resume this undo" })).toBeTruthy();
    expect(screen.getByTestId("undo-summary").textContent).toContain("takes the rest of its faces and is not created again");
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Resume undo" })));
    expect(fetchMock.mock.calls.some(([url, init]) => url === "/api/merge/4/undo" && init?.method === "POST")).toBe(true);
  });

  it("cancels without a request", () => {
    const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<unknown>>(() => new Promise(() => {}));
    vi.stubGlobal("fetch", fetchMock);
    render(<MergeDialog confirm={null} initialRun={merge} readOnly lookup={new Map()} onClose={vi.fn()} />);
    fireEvent.click(screen.getByTestId("undo-open"));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByTestId("report-journal")).toBeTruthy();
    expect(screen.queryByTestId("undo-open")).toBeTruthy();
    expect(fetchMock.mock.calls.filter(([, init]) => (init as RequestInit | undefined)?.method === "POST")).toEqual([]);
  });

  it("posts the undo, follows it to its report, and returns to a merge report that names the undo", async () => {
    const onUndone = vi.fn();
    const fetchMock = vi.fn((url: string, init?: RequestInit) => {
      if (init?.method === "POST") return answer({ ...done, state: "running", outcome: null }, 202);
      if (url === "/api/merge/5") return answer(done);
      if (url === "/api/merge/4") return answer({ ...merge, undo_run_id: 5 });
      return new Promise(() => {});
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<MergeDialog confirm={null} initialRun={merge} readOnly lookup={new Map()} onClose={vi.fn()} onUndone={onUndone} />);
    fireEvent.click(screen.getByTestId("undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo merge" })));
    expect(fetchMock.mock.calls.some(([url, init]) => url === "/api/merge/4/undo" && (init as RequestInit).method === "POST")).toBe(true);
    await waitFor(() => expect(screen.getByTestId("undo-headline").textContent).toContain("Undo completed"));
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onUndone).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.getByTestId("report-undone").textContent).toBe("This merge was undone by run 5."));
    expect(screen.queryByTestId("undo-open")).toBeNull();
  });

  it("does not call a merge undone where the server counts no live undo of it, as after a dry run", async () => {
    const dry: UndoRun = { ...done, mode: "dry_run", outcome: "simulated" };
    const fetchMock = vi.fn((url: string, init?: RequestInit) => {
      if (init?.method === "POST") return answer({ ...dry, state: "running", outcome: null }, 202);
      if (url === "/api/merge/5") return answer(dry);
      if (url === "/api/merge/4") return answer(merge);
      return new Promise(() => {});
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<MergeDialog confirm={null} initialRun={merge} readOnly lookup={new Map()} onClose={vi.fn()} />);
    fireEvent.click(screen.getByTestId("undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo merge" })));
    await waitFor(() => expect(screen.getByTestId("undo-headline").textContent).toContain("Simulated undo completed"));
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => url === "/api/merge/4")).toBe(true));
    expect(screen.queryByTestId("report-undone")).toBeNull();
    expect(screen.getByTestId("undo-open")).toBeTruthy();
  });

  it("shows the server's refusal and keeps the confirmation open", async () => {
    vi.stubGlobal("fetch", vi.fn(() => answer({ detail: "The API key lacks person.delete, which undoing a merge needs" }, 403)));
    render(<MergeDialog confirm={null} initialRun={merge} readOnly lookup={new Map()} onClose={vi.fn()} />);
    fireEvent.click(screen.getByTestId("undo-open"));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo merge" })));
    await waitFor(() => expect(screen.getByTestId("undo-refusal").textContent).toContain("person.delete"));
    expect((screen.getByRole("button", { name: "Undo merge" }) as HTMLButtonElement).disabled).toBe(false);
  });
});

describe("UndoDialog", () => {
  it("shows progress while the run is going, stops it, and cannot be dismissed with Esc", async () => {
    const running: UndoRun = { ...done, state: "running", outcome: null, done: { people_restored: 1, faces_restored: 4, loose_faces_released: 0 } };
    vi.stubGlobal("fetch", vi.fn((_url: string, init?: RequestInit) => (init?.method === "POST" ? answer(running) : answer(running))));
    const onClose = vi.fn();
    render(<UndoDialog merge={null} initialRun={running} onClose={onClose} />);
    expect(screen.getByTestId("undo-progress-text").textContent).toBe("Undoing: 1 of 2 people, 4 of 10 faces, 0 of 1 loose face");
    expect(screen.getByTestId("undo-progress-bar").getAttribute("aria-valuenow")).toBe("36");
    expect(screen.getByText(/The merge's report then offers to resume the undo and restore the rest/)).toBeTruthy();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(onClose).not.toHaveBeenCalled();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Stop after this step" })));
    await waitFor(() => expect((screen.getByRole("button", { name: "Stopping..." }) as HTMLButtonElement).disabled).toBe(true));
  });

  it("reports a failed stop", async () => {
    const running: UndoRun = { ...done, state: "running", outcome: null };
    vi.stubGlobal("fetch", vi.fn((_url: string, init?: RequestInit) => (init?.method === "POST" ? answer({ detail: "no" }, 500) : new Promise(() => {}))));
    render(<UndoDialog merge={null} initialRun={running} onClose={vi.fn()} />);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Stop after this step" })));
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("no"));
  });

  it("says what a resumed undo continued, what it sent again, and what is left", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const resumed: UndoRun = {
      ...done,
      outcome: "stopped",
      resumes: [3],
      faces_resent: 2,
      restored: [{ ...done.restored[0], resumed: true, feature_face: "changed_since" }],
      skipped: [
        { id: "bbbbbbbb-2", kind: "person", name: "Bo", reason: "restored_person_gone" },
        { id: "face-7", kind: "face", person_id: "bbbbbbbb-2", reason: "restored_person_gone" },
      ],
    };
    render(<UndoDialog merge={null} initialRun={resumed} onClose={vi.fn()} />);
    expect(screen.getByTestId("undo-left").textContent).toContain("the report of merge 4 offers to undo the rest");
    expect(screen.getByTestId("undo-resent").textContent).toContain("2 faces were on the way when the earlier undo ended");
    expect(screen.getByTestId("undo-restored").textContent).toContain("recreated by an earlier undo, 6 faces, feature face kept");
    expect(screen.getByTestId("undo-skipped").textContent).toContain("was deleted or merged since");
    expect(screen.getByTestId("undo-skipped").querySelector('[data-item-id="face-7"]')?.textContent).toContain("still on the target were left there");
    expect(screen.getByTestId("undo-left-on-target").textContent).toContain("1 face was left on");
  });

  it("says that a person Immich had not deleted kept its id", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const kept: UndoRun = { ...done, restored: [{ ...done.restored[0], new_id: "aaaaaaaa-1", resumed: false, feature_face: "unchanged" }] };
    render(<UndoDialog merge={null} initialRun={kept} onClose={vi.fn()} />);
    const text = screen.getByTestId("undo-restored").textContent;
    expect(text).toContain("never deleted by Immich, 6 faces");
    expect(text).not.toContain("was aaaa");
  });

  it("renders nothing without a merge or a run", () => {
    const { container } = render(<UndoDialog merge={null} initialRun={null} onClose={vi.fn()} />);
    expect(container.textContent).toBe("");
  });

  it("lists each restored person with its old id, faces, and feature face, and the anchor's outcomes", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<UndoDialog merge={null} initialRun={done} onClose={vi.fn()} />);
    const rows = screen.getAllByTestId("undo-item");
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toContain("Ada Example");
    expect(rows[0].textContent).toContain("was aaaa-1");
    expect(rows[0].textContent).toContain("6 faces");
    expect(rows[1].textContent).toContain("Unnamed person");
    expect(rows[1].textContent).toContain("the journal did not record it");
    expect(screen.getByTestId("undo-anchor").textContent).toContain("feature face restored, name restored, birth date unchanged.");
    expect(screen.getByTestId("undo-anchor").textContent).toContain("Loose faces returned to unassigned: 1 of 1");
    expect(screen.queryByTestId("undo-holding")).toBeNull();
    expect(screen.queryByTestId("undo-report-limits")).toBeNull();
  });

  it("names the anchor's hidden flag where the merge hid it, and says nothing of it for an older journal", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const { unmount } = render(<UndoDialog merge={null} initialRun={{ ...done, anchor: { ...done.anchor, hidden: "restored" } }} onClose={vi.fn()} />);
    expect(screen.getByTestId("undo-anchor").textContent).toContain("birth date unchanged, hidden restored.");
    unmount();
    render(<UndoDialog merge={null} initialRun={{ ...done, anchor: { ...done.anchor, hidden: "changed_since" } }} onClose={vi.fn()} />);
    expect(screen.getByTestId("undo-anchor").textContent).toContain("hidden kept, it has changed since the merge.");
    expect(screen.getByTestId("undo-anchor").textContent).not.toContain("hidden unknown");
  });

  it("explains each skipped and failed item, and names a holding person that was not deleted", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const partial: UndoRun = {
      ...done,
      outcome: "partial",
      error: "Immich refused",
      skipped: [
        { id: "face-1", kind: "face", reason: "moved_since", person_id: "aaaaaaaa-1" },
        { id: "bbbbbbbb-2", kind: "person", reason: "nothing_to_restore", name: "Grace Example" },
        { id: "face-2", kind: "face", reason: "not_merged", person_id: null },
        { id: "cccccccc-3", kind: "person", reason: "run_ended", name: "Ada Example", removed_id: "dddddddd-4" },
        { id: "eeeeeeee-5", kind: "person", reason: "nothing_to_restore", name: "Alan Example", removed_id: "ffffffff-6" },
      ],
      failed: [{ id: "hhhhhhhh-1", kind: "holding", error: "The holding person was not deleted: Immich answered HTTP 400" }],
      not_attempted: [{ id: "face-3", kind: "face", reason: "earlier_failure" }],
      holding: { id: "hhhhhhhh-1", faces: 3, deleted: false },
      limits: ["birth_date", "color"],
    };
    render(<UndoDialog merge={null} initialRun={partial} onClose={vi.fn()} />);
    expect(screen.getByTestId("undo-headline").getAttribute("data-tone")).toBe("attention");
    expect(screen.getByTestId("undo-holding").textContent).toContain("hhhhhhhh-1");
    expect(screen.getByTestId("undo-holding").textContent).toContain("3 faces");
    const skipped = screen.getByTestId("undo-skipped").textContent ?? "";
    expect(skipped).toContain("Was moved since the merge, so it was left where it is");
    expect(skipped).toContain("of aaaa-1");
    expect(skipped).toContain("Grace Example");
    expect(skipped).toContain("None of its faces are still on the anchor. It was not recreated.");
    expect(skipped).toContain("The run ended before any of its faces moved back. It was recreated as dddd-4 and removed.");
    expect(skipped).toContain("None of its faces are still on the anchor. It was recreated as ffff-6 and removed.");
    expect(screen.getByTestId("undo-failed").textContent).toContain("The holding person was not deleted");
    expect(screen.getByTestId("undo-not-attempted").textContent).toContain("an earlier merge failed");
    expect(screen.getByTestId("undo-report-limits").textContent).toContain("birth date, color");
    expect(screen.getAllByRole("alert").map((item) => item.textContent)).toContain("Immich refused");
  });

  it("lists what an interrupted undo may have sent and never sent, and hides an empty not attempted list", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const interrupted: UndoRun = {
      ...done,
      outcome: "interrupted",
      in_flight: [{ id: "aaaaaaaa-1", kind: "person", name: "Ada Example" }],
      unsent: [{ id: "bbbbbbbb-2", kind: "person" }],
    };
    render(<UndoDialog merge={null} initialRun={interrupted} onClose={vi.fn()} />);
    expect(screen.getByTestId("undo-in-flight").textContent).toContain("May already be done in Immich");
    expect(screen.getByTestId("undo-in-flight").textContent).toContain("a person named Ada Example may have been created");
    expect(screen.getByTestId("undo-unsent").textContent).toContain("Not sent to Immich");
    expect(screen.queryByTestId("undo-not-attempted")).toBeNull();
  });

  it("says a holding person may exist when its create may have been sent", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const lost: UndoRun = {
      ...done,
      outcome: "failed",
      failed: [{ id: "holding", kind: "holding", error: "unverified: Immich is unreachable" }],
      holding: { id: null, faces: 0, deleted: null },
    };
    render(<UndoDialog merge={null} initialRun={lost} onClose={vi.fn()} />);
    expect(screen.getByTestId("undo-holding-unknown").textContent).toContain("may have been created in Immich");
    expect(screen.queryByTestId("undo-holding")).toBeNull();
  });

  it("does not say a holding person may exist when Immich refused its create", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const refused: UndoRun = {
      ...done,
      outcome: "failed",
      failed: [{ id: "holding", kind: "holding", error: "Immich answered HTTP 400" }],
      holding: { id: null, faces: 0, deleted: null },
    };
    render(<UndoDialog merge={null} initialRun={refused} onClose={vi.fn()} />);
    expect(screen.queryByTestId("undo-holding-unknown")).toBeNull();
  });

  it("shows neither holding alert for a dry run", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const dry: UndoRun = {
      ...done,
      mode: "dry_run",
      outcome: "interrupted",
      failed: [{ id: "holding", kind: "holding", error: "unverified: Immich is unreachable" }],
      holding: { id: "hhhhhhhh-1", faces: 2, deleted: false },
    };
    render(<UndoDialog merge={null} initialRun={dry} onClose={vi.fn()} />);
    expect(screen.queryByTestId("undo-holding-unknown")).toBeNull();
    expect(screen.queryByTestId("undo-holding")).toBeNull();
  });

  it("says a holding person's delete was sent but not checked", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const unknown: UndoRun = { ...done, outcome: "failed", holding: { id: "hhhhhhhh-1", faces: 2, deleted: null, delete_sent: true } };
    render(<UndoDialog merge={null} initialRun={unknown} onClose={vi.fn()} />);
    expect(screen.getByTestId("undo-holding").textContent).toContain("was sent, but whether it took effect could not be checked");
  });

  it("says an undo that left a face it cannot place is not finished and can be resumed", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const open: UndoRun = { ...done, outcome: "partial", skipped: [{ id: "face-1", kind: "face", reason: "maybe_returned", person_id: "aaaaaaaa-1" }] };
    render(<UndoDialog merge={null} initialRun={open} onClose={vi.fn()} />);
    expect(screen.getByTestId("undo-headline").textContent).toBe("Undo left some people or faces as they are, and is not finished");
    expect(screen.getByTestId("undo-left").textContent).toContain("offers to undo the rest");
    expect(screen.getByTestId("undo-skipped").textContent).toContain("May never have moved back, or was put back by hand");
  });

  const inDoubt = (...people: (string | null)[]): UndoRun => ({
    ...done,
    outcome: "partial",
    skipped: people.map((person_id, index) => ({ id: `face-${index}`, kind: "face", reason: "maybe_returned", person_id })),
  });
  const doubtNote = (run: UndoRun) => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<UndoDialog merge={null} initialRun={run} onClose={vi.fn()} />);
    return screen.queryByTestId("undo-maybe-returned")?.textContent ?? null;
  };

  it("says how to finish an undo that left a person's faces it cannot place", () => {
    const note = doubtNote(inDoubt("aaaaaaaa-1", null));
    expect(note).toMatch(/^2 faces may never have moved back, or were put back by hand, so they were left on .+ and this undo stays open\./);
    expect(note).toMatch(/move them off .+ with Move to\.\.\., then resume the undo\./);
    expect(note).toContain("in Immich, not with Move to..., and resume the undo.");
    expect(note).toContain("Or, where you moved a face to the restored person in Immich by hand");
  });

  it("names no restored person where only loose faces are in doubt", () => {
    const note = doubtNote(inDoubt(null));
    expect(note).toMatch(/^1 face may never have moved back, or was put back by hand, so it was left on /);
    expect(note).toMatch(/move it off .+ with Move to\.\.\., then resume the undo\.$/);
    expect(note).not.toContain("restored person");
  });

  it("shows no such note in a dry run", () => {
    expect(doubtNote({ ...inDoubt("aaaaaaaa-1"), mode: "dry_run" })).toBeNull();
  });

  it("marks a dry run in its report", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<UndoDialog merge={null} initialRun={{ ...done, mode: "dry_run", outcome: "simulated" }} onClose={vi.fn()} />);
    expect(screen.getByTestId("undo-headline").textContent).toBe("Simulated undo completed");
    expect(document.body.textContent).toContain("dry run, nothing was sent to Immich");
  });

  it("closes a report with no undo started by this dialog as null", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const onClose = vi.fn();
    render(<UndoDialog merge={null} initialRun={done} onClose={onClose} />);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(onClose).toHaveBeenCalledWith(null);
  });

  it("says the undo is sent to Immich unless dry run is on, and what Cancel, Stop, and Close do", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const { unmount } = render(<UndoDialog merge={merge} initialRun={null} onClose={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Undo merge" }).getAttribute("title")).toBe(
      "Restore the people this merge absorbed, in Immich. When dry run is on in Settings, the undo is only simulated and nothing is sent to Immich.",
    );
    expect(screen.getByRole("button", { name: "Cancel" }).getAttribute("title")).toBe("Close this dialog without undoing anything (Esc)");
    unmount();
    const running: UndoRun = { ...done, state: "running", outcome: null };
    const { unmount: again } = render(<UndoDialog merge={null} initialRun={running} onClose={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Stop after this step" }).getAttribute("title")).toBe(
      "Stop the undo after the person or face group in progress. The merge's report then offers to resume the undo and restore the rest.",
    );
    again();
    const simulated = render(<UndoDialog merge={null} initialRun={{ ...running, mode: "dry_run" }} onClose={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Stop after this step" }).getAttribute("title")).toBe(
      "Stop this simulated undo after the person or face group in progress. Nothing is sent to Immich, so stopping changes nothing.",
    );
    expect(screen.getByText(/Nothing is sent to Immich, so stopping changes nothing\.$/)).toBeTruthy();
    expect(screen.queryByText(/offers to resume/)).toBeNull();
    simulated.unmount();
    render(<UndoDialog merge={null} initialRun={done} onClose={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Close" }).getAttribute("title")).toBe("Close this report (Esc)");
  });

  it("says why Cancel is disabled while the undo is being started", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<UndoDialog merge={merge} initialRun={null} onClose={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Undo merge" }));
    const cancel = screen.getByRole("button", { name: "Cancel" }) as HTMLButtonElement;
    expect(cancel.disabled).toBe(true);
    expect(cancel.getAttribute("title")).toBe("The undo is being started, so this dialog cannot be closed");
  });
});

describe("an undo whose answer is lost", () => {
  const start = async (current: UndoRun | null, reply: () => Response) => {
    vi.stubGlobal("fetch", vi.fn((url: string) => (url !== "/api/merge/current" ? new Promise(() => {}) : current === null ? answer({ detail: "No run" }, 404) : answer(current))));
    proxied((url) => url === `/api/merge/${merge.run_id}/undo`, reply);
    render(<UndoDialog merge={merge} initialRun={null} onClose={vi.fn()} />);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Undo merge" })));
  };
  const running = (merge_id: number): UndoRun => ({ ...done, state: "running", outcome: null, merge_id });

  it.each(PROXY_REPLIES)("follows the undo asked for after %s", async (_name, reply) => {
    await start(running(merge.journal_id), reply);
    await waitFor(() => expect(screen.getByTestId("undo-progress-text")).toBeTruthy());
    expect(screen.queryByTestId("undo-refusal")).toBeNull();
  });

  it.each(PROXY_REPLIES)("says after %s that it is not known whether the undo started", async (_name, reply, reason) => {
    await start(null, reply);
    await waitFor(() => expect(screen.getByTestId("undo-refusal").textContent).toBe(`Not known whether the undo started: ${reason}. Check the recent runs before you try again.`));
  });

  it("does not take the undo of another merge for the one asked for", async () => {
    await start(running(merge.journal_id + 100), PROXY_REPLIES[0][1]);
    await waitFor(() => expect(screen.getByTestId("undo-refusal").textContent).toContain("Not known whether the undo started"));
    expect(screen.queryByTestId("undo-progress-text")).toBeNull();
  });
});
