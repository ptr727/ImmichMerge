import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import BulkAccept from "./BulkAccept";
import { cardTitle } from "./CandidateGrid";
import { Chip, Segmented } from "./controls";
import GroupsPage from "./GroupsPage";
import { clearJsonCache } from "./hooks";
import MergeBanner from "./MergeBanner";
import { confirmTitle } from "./merge";
import { EMPTY_REVIEW } from "./SuspectCard";
import { IdleObserver, groupingResult, groupingStatus, groupsStatus, personGroup, serveGroups } from "./testStubs";
import type { MergeRun } from "./types";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Segmented and Chip", () => {
  it("shows an option's title as hover text and takes its accessible name from the visible label", () => {
    render(
      <Segmented
        label="Size"
        value="s"
        onChange={() => {}}
        options={[
          { value: "s", label: "S", title: "Show small cards" },
          { value: "l", label: "L", name: "Large cards", title: "Show large cards" },
        ]}
      />,
    );
    expect(screen.getByRole("radio", { name: "S" }).getAttribute("title")).toBe("Show small cards");
    expect(screen.getByRole("radio", { name: "S" }).getAttribute("aria-label")).toBeNull();
    expect(screen.getByRole("radio", { name: "Large cards" }).getAttribute("title")).toBe("Show large cards");
  });

  it("passes a chip's title through", () => {
    render(
      <Chip pressed={false} onClick={() => {}} title="Filter the view">
        Hidden
      </Chip>,
    );
    expect(screen.getByRole("button", { name: "Hidden" }).getAttribute("title")).toBe("Filter the view");
  });
});

describe("MergeBanner", () => {
  const run: MergeRun = {
    run_id: "4",
    journal_id: 4,
    kind: "merge",
    state: "done",
    mode: "dry_run",
    outcome: "simulated",
    anchor_id: "anchor",
    totals: { people: 1, faces: 0 },
    done: { people_merged: 1, faces_assigned: 0 },
    chunk: { index: 1, count: 1 },
    merged: [],
    failed: [],
    not_attempted: [],
    error: null,
    started_at: "2026-01-01T00:00:00+00:00",
    finished_at: "2026-01-01T00:01:00+00:00",
  };

  it("says View report only opens the report and Dismiss only hides the line", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<MergeBanner run={run} onReport={() => {}} onDismiss={() => {}} />);
    expect(screen.getByRole("button", { name: "View report" }).getAttribute("title")).toBe("Open the report of this run. Nothing is sent to Immich by opening it.");
    expect(screen.getByRole("button", { name: "Dismiss" }).getAttribute("title")).toBe("Hide this line");
  });
});

describe("BulkAccept", () => {
  it("titles Cancel and the threshold, and links the threshold to its range note", () => {
    render(<BulkAccept faces="any" threshold="0.9" onThreshold={() => {}} review={() => EMPTY_REVIEW} onResult={() => {}} onClose={() => {}} />);
    expect(screen.getByRole("button", { name: "Cancel" }).getAttribute("title")).toBe("Close this dialog without accepting any turn (Esc)");
    const field = screen.getByRole("spinbutton", { name: /Lowest confidence/ });
    expect(field.getAttribute("title")).toBe("The lowest CLIP confidence, from 0 to 1, whose proposed turn is accepted");
    expect(document.getElementById(field.getAttribute("aria-describedby") ?? "")?.textContent).toBe("0 to 1");
    expect(screen.getByRole("button", { name: /^Accept all proposed turns at or above 90%$/ }).getAttribute("title")).toBe(
      "Add these turns to the accepted ones. Nothing is sent to Immich until you apply them.",
    );
  });

  it("says why the accept button waits when no confidence is set", () => {
    render(<BulkAccept faces="any" threshold="" onThreshold={() => {}} review={() => EMPTY_REVIEW} onResult={() => {}} onClose={() => {}} />);
    expect(screen.getByRole("button", { name: /^Accept all proposed turns at or above a confidence$/ }).getAttribute("title")).toBe("Set a confidence from 0 to 1 first");
  });
});

describe("cardTitle", () => {
  it("says X dismisses a candidate, and a dismissed one cannot be selected and X clears its dismissal", () => {
    expect(cardTitle(false)).toBe(
      "Select or unselect this candidate for the merge (Space), or select a range with Shift. X dismisses it. Nothing is sent to Immich until you merge.",
    );
    expect(cardTitle(true)).toBe("Dismissed, so it cannot be selected. X clears its dismissal. Nothing is sent to Immich until you merge.");
  });
});

describe("GroupsPage", () => {
  beforeEach(() => {
    vi.stubGlobal("ResizeObserver", IdleObserver);
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(800);
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(1200);
  });
  afterEach(() => {
    vi.restoreAllMocks();
    clearJsonCache();
  });

  const untitled = (root: HTMLElement) =>
    Array.from(root.querySelectorAll("button, input, select, a, [role=radio]"))
      .filter((element) => (element.getAttribute("title") ?? "") === "")
      .map((element) => element.outerHTML.slice(0, 80));

  it("gives the grouping controls, the group rows, and every action of an open group hover text", async () => {
    serveGroups({
      status: groupingStatus({ state: "done", cap: 0.3, assignment_generation: 1, groups: 1 }),
      result: groupingResult([personGroup([["big", 30], ["mid", 12], ["small", 3]])]),
      posts: [],
    });
    const { container } = render(<GroupsPage status={groupsStatus()} />);
    await screen.findAllByTestId("group-row");
    expect(untitled(container)).toEqual([]);
    expect(screen.getByRole("button", { name: "Group" }).getAttribute("title")).toContain("Find the unnamed people who resemble each other");
    expect(screen.getByRole("button", { name: "Stop" }).getAttribute("title")).toBe("No grouping is running");

    fireEvent.click(screen.getAllByTestId("group-row")[0]);
    await screen.findByTestId("group-view");
    await waitFor(() => expect(document.querySelectorAll("[data-candidate-id]")).toHaveLength(2));
    expect(untitled(container)).toEqual([]);
    expect(screen.getByRole("button", { name: "Merge and hide" }).getAttribute("title")).toContain("hides the target in Immich");
    expect(screen.getByRole("textbox", { name: "Name" }).getAttribute("title")).toContain("Only Merge and name sends it");
  });

  it("gives the out of date notice and its Group again button hover text", async () => {
    serveGroups({ status: groupingStatus({ state: "done", cap: 0.3, assignment_generation: 1, groups: 1 }), result: null, posts: [] });
    const { container } = render(<GroupsPage status={groupsStatus()} />);
    await screen.findByTestId("groups-out-of-date");
    expect(untitled(container)).toEqual([]);
    expect(screen.getByRole("button", { name: "Group again" }).getAttribute("title")).toBe("Find the groups again at the same distance cap, 0.30");
  });
});

describe("confirmTitle", () => {
  it("names a refusal first, then a wait, and then what the click sends", () => {
    expect(confirmTitle("Merging is off.", false, false, true)).toBe("Merging is off.");
    expect(confirmTitle(null, false, true, true)).toBe("The merge is being started");
    expect(confirmTitle(null, false, false, false)).toBe("Waiting to read the face detection queue before the merge can start");
    expect(confirmTitle(null, true, false, true)).toBe("Simulate this merge. Nothing is sent to Immich, and the run is only recorded.");
    expect(confirmTitle(null, false, false, true)).toBe("Send this merge to Immich. Dry run is off.");
  });
});
