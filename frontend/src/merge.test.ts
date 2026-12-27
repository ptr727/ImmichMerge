import { describe, expect, it } from "vitest";
import {
  activeRunName,
  anchorUpdateText,
  bannerText,
  buildRequest,
  candidateLabel,
  changeBlock,
  changeText,
  confirmLabel,
  detectionWarning,
  formatCount,
  headline,
  heldRunName,
  isHeldRun,
  mergeLabel,
  mergeMode,
  mergeWarnings,
  untestedReason,
  outcomeLabel,
  progressFraction,
  peopleAndFaces,
  plural,
  progressText,
  pruneMerged,
  readsQueue,
  reasonText,
  reportEntry,
  requestSummary,
  runCounts,
  toneOf,
  updateOnlyText,
} from "./merge";
import type { ActiveRun, Candidate, HeldRun, MergeRun, Status } from "./types";

function candidate(id: string, extra: Partial<Candidate> = {}): Candidate {
  return {
    kind: "person",
    id,
    person_id: id,
    name: null,
    is_hidden: false,
    face_count: 1,
    best_distance: 0.3,
    best_face: { id: `f-${id}`, asset_id: "a", box: [0, 0, 1, 1] },
    anchor_face_id: "x",
    in_cap_count: 1,
    photo_date: "2020-01-01T00:00:00",
    co_occurrence: 0,
    in_cap_distances: [0.3],
    known_companions: 0,
    also_close_to: null,
    ...extra,
  };
}

const loose = (id: string, extra: Partial<Candidate> = {}) => candidate(id, { kind: "face", person_id: null, ...extra });

function run(extra: Partial<MergeRun> = {}): MergeRun {
  return {
    run_id: "7",
    journal_id: 7,
    kind: "merge",
    state: "done",
    mode: "live",
    outcome: "completed",
    anchor_id: "anchor",
    totals: { people: 120, faces: 12 },
    done: { people_merged: 120, faces_assigned: 12 },
    chunk: { index: 3, count: 3 },
    merged: [],
    failed: [],
    not_attempted: [],
    error: null,
    started_at: "2026-01-01T00:00:00+00:00",
    finished_at: "2026-01-01T00:01:00+00:00",
    ...extra,
  };
}

const inRange = { tested_lowest: "4.0.0", tested_highest: "4.0.0", in_range: true, override: false, merge_allowed: true };

function status(permissions: string[] | null, dryRun = false, versionCheck: Partial<typeof inRange> = {}, version = "4.0.0"): Status {
  return {
    settings: { dry_run: dryRun },
    key: { present: true, permissions, error: null },
    immich: { version },
    version_check: { ...inRange, ...versionCheck },
  } as unknown as Status;
}

describe("requestSummary", () => {
  it("counts people with the faces they hold, and loose faces apart", () => {
    const chosen = [candidate("a", { face_count: 4 }), candidate("b", { face_count: 6 }), loose("c"), loose("d")];
    expect(requestSummary(chosen)).toBe("2 people (10 faces) and 2 loose faces");
  });

  it("uses the singular and leaves out an empty kind", () => {
    expect(requestSummary([candidate("a")])).toBe("1 person (1 face)");
    expect(requestSummary([loose("c")])).toBe("1 loose face");
  });
});

describe("mergeMode", () => {
  it("is live when the key can merge and dry run is off", () => {
    expect(mergeMode(status(["person.merge", "face.update"]))).toEqual({ dryRun: false, reason: null, canAssignFaces: true, blocked: null });
  });

  it("names the setting when dry run is on", () => {
    expect(mergeMode(status(["person.merge"], true)).reason).toBe("Dry run is on in Settings, This tool.");
  });

  it("names the missing permission when the key cannot merge", () => {
    const mode = mergeMode(status(["person.read"]));
    expect(mode.dryRun).toBe(true);
    expect(mode.reason).toBe("The API key lacks person.merge.");
  });

  it("blocks, rather than announcing a simulation, when the permissions cannot be read and dry run is off", () => {
    const mode = mergeMode(status(null));
    expect(mode.dryRun).toBe(false);
    expect(mode.reason).toBeNull();
    expect(mode.blocked).not.toBeNull();
    expect(mode.blocked).toContain("could not be read");
    expect(mode.blocked).toContain("unknown");
    expect(mode.blocked).not.toContain("lacks");
    expect(mode.canAssignFaces).toBe(true);
    expect(confirmLabel(mode, [])).not.toContain("Simulate");
    expect(confirmLabel(mode, [candidate("a")])).toBe("Merge");
  });

  it("blocks, naming the missing key, when no key is set and dry run is off", () => {
    const base = status(null);
    const mode = mergeMode({ ...base, key: { ...base.key, present: false } });
    expect(mode.dryRun).toBe(false);
    expect(mode.blocked).not.toBeNull();
    expect(mode.blocked).toContain("No API key is set");
  });

  it("names the key problem first when the version check also fails", () => {
    const mode = mergeMode(status(null, false, { in_range: false, merge_allowed: false }, "4.1.0"));
    expect(mode.blocked).toContain("could not be read");
    expect(mode.blocked).not.toContain("IMMICHMERGE_ALLOW_UNTESTED_VERSION");
  });

  it("still simulates when dry run is on and the permissions cannot be read", () => {
    const mode = mergeMode(status(null, true));
    expect(mode).toMatchObject({ dryRun: true, reason: "Dry run is on in Settings, This tool.", blocked: null });
    expect(confirmLabel(mode, [])).toBe("Simulate merge");
  });

  it("blocks a live merge on an untested version and names the version, the range, and the override", () => {
    const untested = { in_range: false, merge_allowed: false };
    const mode = mergeMode(status(["person.merge"], false, untested, "4.1.0"));
    expect(mode.blocked).toContain("Immich 4.1.0 is outside");
    expect(mode.blocked).toContain("4.0.0 to 4.0.0");
    expect(mode.blocked).toContain("IMMICHMERGE_ALLOW_UNTESTED_VERSION=true");
  });

  it("says so when the version could not be read", () => {
    const untested = { in_range: false, merge_allowed: false };
    const mode = mergeMode({ ...status(["person.merge"], false, untested), immich: { version: null } } as unknown as Status);
    expect(mode.blocked).toContain("could not be read");
  });

  it("words the untested-version reason once, with each caller's consequence and remedy", () => {
    const check = { ...inRange, in_range: false, merge_allowed: false };
    expect(untestedReason("4.1.0", check, "settings changes are refused", "Set the override.")).toBe(
      "Immich 4.1.0 is outside the range this release was tested on (4.0.0 to 4.0.0), so settings changes are refused. Set the override.",
    );
    expect(untestedReason(null, check, "merging is off", "Set the override.")).toBe(
      "The Immich version could not be read, so it cannot be checked against the range this release was tested on (4.0.0 to 4.0.0), so merging is off. Set the override.",
    );
  });

  it("never blocks a dry run, and never blocks when the override allows merging", () => {
    const untested = { in_range: false, merge_allowed: false };
    expect(mergeMode(status(["person.merge"], true, untested, "4.1.0")).blocked).toBeNull();
    expect(mergeMode(status(["person.read"], false, untested, "4.1.0")).blocked).toBeNull();
    expect(mergeMode(status(["person.merge"], false, { in_range: false, override: true }, "4.1.0")).blocked).toBeNull();
  });

  it("flags loose faces only for a live key without face.update, and accepts a full-access key", () => {
    expect(mergeMode(status(["person.merge"])).canAssignFaces).toBe(false);
    expect(mergeMode(status(["all"])).canAssignFaces).toBe(true);
    expect(mergeMode(status(["person.merge"], true)).canAssignFaces).toBe(true);
  });
});

describe("confirmLabel and buildRequest", () => {
  const live = { dryRun: false, reason: null, canAssignFaces: true, blocked: null };
  const chosen = [candidate("a"), candidate("b"), loose("c")];

  it("reads Simulate merge in a dry run and the counts when live", () => {
    expect(confirmLabel({ ...live, dryRun: true, reason: "x" }, chosen)).toBe("Simulate merge");
    expect(confirmLabel(live, chosen)).toBe("Merge 2 people and 1 face");
  });

  it("sends people by person id and loose faces by face id", () => {
    expect(buildRequest("anchor", chosen, live)).toEqual({ anchor_id: "anchor", person_ids: ["a", "b"], face_ids: ["c"] });
  });

  it("sends no faces, and does not promise them, when the key cannot assign them", () => {
    const blocked = { ...live, canAssignFaces: false };
    expect(buildRequest("anchor", chosen, blocked).face_ids).toEqual([]);
    expect(confirmLabel(blocked, chosen)).toBe("Merge 2 people");
  });

  it("says where the candidates were found when it is told", () => {
    const foundBy = { source: "groups" as const, cap: 0.35 };
    expect(buildRequest("anchor", chosen, live, undefined, foundBy)).toEqual({ anchor_id: "anchor", person_ids: ["a", "b"], face_ids: ["c"], found_by: foundBy });
  });

  it("adds a stripped name and a hide only when asked", () => {
    expect(buildRequest("anchor", chosen, live, { name: "  Sam Example ", hide: false })).toEqual({
      anchor_id: "anchor",
      person_ids: ["a", "b"],
      face_ids: ["c"],
      name: "Sam Example",
    });
    expect(buildRequest("anchor", chosen, live, { name: null, hide: true })).toEqual({ anchor_id: "anchor", person_ids: ["a", "b"], face_ids: ["c"], hide: true });
    expect(buildRequest("anchor", chosen, live, { name: "Sam Example", hide: true })).toMatchObject({ name: "Sam Example", hide: true });
    expect(buildRequest("anchor", chosen, live, { name: "   ", hide: false })).toEqual(buildRequest("anchor", chosen, live));
  });
});

describe("changeText and changeBlock", () => {
  const live = { dryRun: false, reason: null, canAssignFaces: true, blocked: null };

  it("says what the confirmation does to the target, live and simulated", () => {
    expect(changeText(undefined, false)).toBeNull();
    expect(changeText({ name: " ", hide: false }, false)).toBeNull();
    expect(changeText({ name: "Sam Example", hide: false }, false)).toBe('Afterwards the target will be named "Sam Example".');
    expect(changeText({ name: null, hide: true }, false)).toBe("Afterwards the target will be hidden in Immich too.");
    expect(changeText({ name: "Sam Example", hide: true }, true)).toBe('Simulated: afterwards the target would be named "Sam Example" and hidden in Immich too.');
  });

  it("refuses naming and hiding only for a live key that lacks person.update", () => {
    expect(changeBlock(status(["person.merge"]), live)).toBe("The API key lacks person.update, which naming or hiding the target needs.");
    expect(changeBlock(status(["person.merge", "person.update"]), live)).toBeNull();
    expect(changeBlock(status(["all"]), live)).toBeNull();
    expect(changeBlock(status(["person.merge"]), { ...live, dryRun: true })).toBeNull();
    expect(changeBlock(status(null), { ...live, blocked: "Merging is off." })).toBeNull();
  });
});

describe("mergeWarnings", () => {
  const live = { dryRun: false, reason: null, canAssignFaces: true, blocked: null };

  it("counts and lists each kind apart", () => {
    const chosen = [
      candidate("a", { co_occurrence: 2 }),
      candidate("b", { name: "Pat" }),
      candidate("c", { is_hidden: true }),
      candidate("d", { name: "Sam", co_occurrence: 1 }),
    ];
    const found = mergeWarnings(chosen, [candidate("z")], live);
    expect(found.map((item) => [item.key, item.count])).toEqual([
      ["co-occurrence", 2],
      ["named", 2],
      ["hidden", 1],
      ["out-of-view", 1],
    ]);
    expect(found[0].items[0]).toContain("Unnamed person");
    expect(found[1].text).toContain("keeps the anchor's name");
  });

  it("counts the selected candidates also close to another person and names both sides", () => {
    const sam = { person_id: "s", name: "Sam", is_hidden: false, distance: 0.32, face_id: "s-face" };
    const chosen = [candidate("a", { name: "Pat", also_close_to: sam }), loose("c", { also_close_to: { ...sam, name: "Kim" } }), candidate("d")];
    const found = mergeWarnings(chosen, [candidate("z", { also_close_to: sam })], live).find((item) => item.key === "close-to-other");
    expect(found?.count).toBe(2);
    expect(found?.text).toContain("2 selected candidates are also close to another named person");
    expect(found?.items).toEqual([expect.stringMatching(/^Pat \(.*\), also close to Sam$/), expect.stringMatching(/^Loose face \(.*\), also close to Kim$/)]);
  });

  it("caps the list and counts the rest", () => {
    const many = Array.from({ length: 8 }, (_, index) => candidate(`h${index}`, { is_hidden: true }));
    const [hidden] = mergeWarnings(many, [], live);
    expect(hidden.items).toHaveLength(5);
    expect(hidden.more).toBe(3);
  });

  it("says loose faces cannot be assigned only when the key lacks face.update", () => {
    const chosen = [candidate("a"), loose("c"), loose("d")];
    expect(mergeWarnings(chosen, [], live)).toEqual([]);
    const [item] = mergeWarnings(chosen, [], { ...live, canAssignFaces: false });
    expect(item.key).toBe("no-face-update");
    expect(item.count).toBe(2);
    expect(item.text).toContain("merges the people only");
  });

  it("has nothing to say for a clean selection", () => {
    expect(mergeWarnings([candidate("a")], [], live)).toEqual([]);
  });
});

describe("counts and labels", () => {
  it("groups counts as en-US writes them and picks the singular only for one", () => {
    expect(formatCount(1234567)).toBe("1,234,567");
    expect(plural(1, "face", "faces")).toBe("1 face");
    expect(plural(0, "face", "faces")).toBe("0 faces");
    expect(plural(1234, "person", "people")).toBe("1,234 people");
  });

  it("joins people and faces, leaving out a kind with none", () => {
    expect(peopleAndFaces(2, 1)).toBe("2 people and 1 face");
    expect(peopleAndFaces(1, 0)).toBe("1 person");
    expect(peopleAndFaces(0, 3)).toBe("3 faces");
    expect(peopleAndFaces(0, 0)).toBe("");
  });

  it("names every selected candidate and the anchor on the workbench's merge button", () => {
    expect(mergeLabel([], "Person A")).toBe("Merge selected");
    expect(mergeLabel([candidate("a")], "Person A")).toBe("Merge 1 person -> Person A");
    expect(mergeLabel([candidate("a"), candidate("b"), candidate("f", { kind: "face" })], "Person A")).toBe("Merge 2 people and 1 face -> Person A");
  });

  it("labels a candidate by its kind and name, and an empty name as unnamed", () => {
    expect(candidateLabel(candidate("a", { name: "Ann" }))).toBe("Ann");
    expect(candidateLabel(candidate("a"))).toBe("Unnamed person");
    expect(candidateLabel(candidate("a", { name: "" }))).toBe("Unnamed person");
    expect(candidateLabel(candidate("f", { kind: "face", name: "Ann" }))).toBe("Loose face");
  });

  it("counts a run's progress, with the faces only where the run has some unless asked for", () => {
    const people = run({ totals: { people: 1, faces: 0 }, done: { people_merged: 0, faces_assigned: 0 } });
    expect(runCounts(people)).toBe("0 of 1 person");
    expect(runCounts(people, true)).toBe("0 of 1 person, 0 of 0 faces");
    expect(runCounts(run({ totals: { people: 1200, faces: 1 }, done: { people_merged: 1000, faces_assigned: 1 } }))).toBe("1,000 of 1,200 people, 1 of 1 face");
  });
});

describe("wording", () => {
  it("maps every reason code to words and passes an unknown one through", () => {
    for (const code of ["gone", "assigned_since", "stopped", "anchor_gone", "earlier_failure"]) {
      expect(reasonText(code)).not.toBe(code);
      expect(reasonText(code)).not.toContain("_");
    }
    expect(reasonText("new_reason")).toBe("new_reason");
  });

  it("gives progress as chunk, people, and faces, and says Simulating in a dry run", () => {
    const running = run({ state: "running", outcome: null, chunk: { index: 2, count: 3 }, done: { people_merged: 50, faces_assigned: 0 } });
    expect(progressText(running, "Ada")).toBe("Merging chunk 2 of 3: 50 of 120 people, 0 of 12 faces");
    expect(progressText({ ...running, mode: "dry_run" }, "Ada")).toBe("Simulating chunk 2 of 3: 50 of 120 people, 0 of 12 faces");
    expect(progressText({ ...running, chunk: { index: 0, count: 3 } }, "Ada")).toBe("Merging: 50 of 120 people, 0 of 12 faces");
  });

  it("moves the bar by settled ids and ends at one for an empty run", () => {
    const half = run({ merged: Array.from({ length: 60 }, (_, i) => ({ id: `m${i}`, kind: "person" as const })), failed: [], totals: { people: 120, faces: 0 } });
    expect(progressFraction(half)).toBe(0.5);
    expect(progressFraction(run({ totals: { people: 0, faces: 0 } }))).toBe(1);
  });

  it("gives one headline per outcome, the same for both modes apart from the Simulated prefix", () => {
    expect(headline(run(), "Ada")).toBe("Merge completed");
    expect(headline(run({ mode: "dry_run", outcome: "simulated" }), "Ada")).toBe("Simulated merge completed");
    const outcomes = ["completed", "partial", "stopped", "failed", "interrupted"] as const;
    expect(new Set(outcomes.map((outcome) => headline(run({ outcome }), "Ada"))).size).toBe(5);
    expect(headline(run({ outcome: "stopped", mode: "dry_run" }), "Ada")).toBe("Simulated merge was stopped before it finished");
  });

  it("marks only a clean finish as good", () => {
    expect(toneOf(run())).toBe("good");
    expect(toneOf(run({ mode: "dry_run", outcome: "simulated" }))).toBe("good");
    for (const outcome of ["partial", "stopped", "failed", "interrupted"] as const) expect(toneOf(run({ outcome }))).toBe("attention");
  });

  it("words the banner for success, a dry run, and a stop", () => {
    expect(bannerText(run({ done: { people_merged: 37, faces_assigned: 12 } }), "Person 1")).toBe("Merged 37 people and 12 faces into Person 1");
    expect(bannerText(run({ mode: "dry_run", outcome: "simulated", done: { people_merged: 3, faces_assigned: 0 } }), "Person 1")).toBe("Simulated: 3 people would be merged into Person 1");
    expect(bannerText(run({ outcome: "stopped", totals: { people: 120, faces: 0 }, done: { people_merged: 50, faces_assigned: 0 } }), "Person 1")).toBe(
      "Merge stopped: 50 of 120 people merged",
    );
  });

  it("labels a run's outcome for the history list", () => {
    expect(outcomeLabel(run({ outcome: "partial" }))).toBe("Partial");
    expect(outcomeLabel(run({ state: "running", outcome: null }))).toBe("Running");
  });
});

describe("pruneMerged", () => {
  const selected = new Set(["a", "b", "c", "d"]);
  const outcome = run({
    merged: [
      { id: "a", kind: "person" },
      { id: "d", kind: "face" },
    ],
    failed: [{ id: "b", kind: "person", error: "boom" }],
    not_attempted: [{ id: "c", kind: "person", reason: "stopped" }],
  });

  it("drops merged ids and keeps failed and not attempted ones selected", () => {
    expect([...pruneMerged(selected, outcome)].sort()).toEqual(["b", "c"]);
  });

  it("keeps everything after a dry run, which moved nothing", () => {
    expect([...pruneMerged(selected, { ...outcome, mode: "dry_run" })].sort()).toEqual(["a", "b", "c", "d"]);
  });

  it("does not change the set it was given", () => {
    pruneMerged(selected, outcome);
    expect(selected.size).toBe(4);
  });
});

describe("reportEntry", () => {
  const recorded = [{ id: "p", name: "Ada Example", feature_face_id: "recorded-face" }];

  it("prefers the grid's candidate, as a live report does", () => {
    const found = new Map([["p", candidate("p", { name: "Grid Name" })]]);
    expect(reportEntry("p", "person", found, recorded)).toEqual({ label: "Grid Name", face: "f-p" });
  });

  it("falls back to the recorded person, then to a bare person", () => {
    expect(reportEntry("p", "person", new Map(), recorded)).toEqual({ label: "Ada Example", face: "recorded-face" });
    expect(reportEntry("q", "person", new Map(), recorded)).toEqual({ label: "Person", face: null });
    expect(reportEntry("p", "person", new Map(), [{ id: "p", name: null, feature_face_id: null }])).toEqual({ label: "Unnamed person", face: null });
  });

  it("shows a loose face by its own id", () => {
    expect(reportEntry("f", "face", new Map(), undefined)).toEqual({ label: "Loose face", face: "f" });
  });

  it("names the anchor's own update, which has no face", () => {
    expect(reportEntry("a", "anchor", new Map(), undefined)).toEqual({ label: "Naming or hiding the anchor", face: null });
  });
});

describe("anchorUpdateText", () => {
  const update = (name: string | null, hide: boolean, status: NonNullable<MergeRun["anchor_update"]>["status"], extra: Partial<MergeRun> = {}) =>
    run({ anchor_update: { name, hide, status }, ...extra });

  it("says nothing for a run with no update, and for a journal that predates it", () => {
    expect(anchorUpdateText(run({ anchor_update: null }))).toBeNull();
    expect(anchorUpdateText(run())).toBeNull();
  });

  it("words what was done, with the name and the hide together", () => {
    expect(anchorUpdateText(update("Ada Example", false, "sent"))).toBe('The anchor was named "Ada Example".');
    expect(anchorUpdateText(update(null, true, "sent"))).toBe("The anchor was hidden in Immich.");
    expect(anchorUpdateText(update("Ada Example", true, "sent"))).toBe('The anchor was named "Ada Example" and hidden in Immich.');
    expect(anchorUpdateText(update(null, true, "unchanged"))).toBe("Nothing was sent to the anchor.");
  });

  it("states what was sent and each field left out with its reason", () => {
    const partial = run({
      anchor_update: { name: "Ada Example", hide: true, status: "sent", sent: { hide: true }, dropped: [{ field: "name", reason: "named_since" }] },
    });
    expect(anchorUpdateText(partial)).toBe("The anchor was hidden in Immich. The name was left out, the anchor was named in Immich after the merge began.");
    const hidden = run({ anchor_update: { name: null, hide: true, status: "unchanged", sent: null, dropped: [{ field: "hide", reason: "already_hidden" }] } });
    expect(anchorUpdateText(hidden)).toBe("Nothing was sent to the anchor. Hiding was left out, the anchor was hidden already.");
  });

  it("words a simulated update as one that would be sent", () => {
    expect(anchorUpdateText(update("Ada Example", true, "would_send", { mode: "dry_run" }))).toBe('Simulated: the anchor would be named "Ada Example" and hidden in Immich.');
  });

  it("names only the field that was sent as failed where the other was left out", () => {
    const refused = run({
      anchor_update: { name: "Ada Example", hide: true, status: "failed", sent: { hide: true }, dropped: [{ field: "name", reason: "named_since" }] },
    });
    expect(anchorUpdateText(refused)).toBe("Hiding the anchor failed, so it was not changed. The name was left out, the anchor was named in Immich after the merge began.");
  });

  it("never names a requested field as sent where an answered update took no effect", () => {
    const none = run({
      anchor_update: { name: "Ada Example", hide: true, status: "unverified", sent: null, dropped: [{ field: "name", reason: "named_since" }] },
    });
    const text = anchorUpdateText(none);
    expect(text).toBe(
      "Immich accepted the update, but reading the anchor back shows none of it took effect, so the anchor was not changed. The name was left out, the anchor was named in Immich after the merge began.",
    );
    expect(text).not.toContain("Hiding");
    expect(text).not.toContain("may or may not");
  });

  it("words each way the update did not land", () => {
    expect(anchorUpdateText(update("Ada Example", true, "failed"))).toBe("Naming and hiding the anchor failed, so it was not changed.");
    expect(anchorUpdateText(update(null, true, "not_attempted"))).toBe("The anchor was not named or hidden, the run ended before it.");
  });

  it("calls an update that was sent and not fully confirmed just that", () => {
    const text = "The update of the anchor was sent, but not all of it could be confirmed. Look at the anchor in Immich.";
    const both = { name: "Ada Example", hide: true };
    const oneOfTwo = run({ anchor_update: { ...both, status: "unverified", sent: { hide: true } } });
    const bothUnknown = run({ anchor_update: { ...both, status: "unverified", sent: both } });
    const interrupted = run({ anchor_update: { ...both, status: "unverified", sent: both }, outcome: "interrupted", failed: [], in_flight: [{ id: "anchor", kind: "anchor" }] });
    expect([oneOfTwo, bothUnknown, interrupted].map(anchorUpdateText)).toEqual([text, text, text]);
  });

  it("says a pending update is still to come while the run goes, and unknown once it was interrupted", () => {
    expect(anchorUpdateText(update(null, true, "pending", { state: "running", outcome: null }))).toBe("The anchor will be hidden in Immich after the merge.");
    expect(anchorUpdateText(update(null, true, "pending", { outcome: "interrupted" }))).toContain("may or may not have been updated");
  });
});

describe("the face detection warning and the held run slot", () => {
  it("warns while the queue status shows detection, or within the hour after a request where queues cannot be read", () => {
    expect(detectionWarning({ running: false, last_request_at: null, warn: false }, true)).toBeNull();
    expect(detectionWarning({ running: true, last_request_at: null, warn: true }, true)?.text).toMatch(/^Immich's queue status shows face detection running\. /);
    const at = "2026-01-01T10:00:00+00:00";
    const fallback = detectionWarning({ running: null, last_request_at: at, warn: true }, false);
    expect(fallback?.key).toBe("detection");
    expect(fallback?.text).toContain(`The admin key cannot read Immich's queues, and this tool last requested face detection at ${new Date(at).toLocaleString()}`);
    expect(fallback?.items).toEqual([]);
    const failed = detectionWarning({ running: null, last_request_at: at, warn: true }, true);
    expect(failed?.key).toBe("detection");
    expect(failed?.text).toContain(`Immich's queue status could not be read, and this tool last requested face detection at ${new Date(at).toLocaleString()}`);
  });

  it("says a failed read of the queue, and nothing of an answer without a queue status where no key can read it", () => {
    const unread = { running: null, last_request_at: null, warn: false };
    for (const failed of [detectionWarning(null, false), detectionWarning(null, true), detectionWarning(unread, true)]) {
      expect(failed?.key).toBe("detection-unread");
      expect(failed?.text).toMatch(/^Whether Immich is running face detection could not be read, so it may be running now\. /);
    }
    expect(detectionWarning(unread, false)).toBeNull();
  });

  it("expects a queue read from an admin key that holds queue.read, or whose permissions are unknown", () => {
    const reads = (present: boolean, permissions: string[] | null) => readsQueue({ ...status([]), admin_key: { present, permissions, error: null } });
    expect(reads(true, ["queue.read"])).toBe(true);
    expect(reads(true, ["all"])).toBe(true);
    expect(reads(true, null)).toBe(true);
    expect(reads(true, ["adminConfig.read"])).toBe(false);
    expect(reads(false, null)).toBe(false);
  });

  it("tells the held document from a run, and names its work with the right article", () => {
    const held: HeldRun = {
      run_id: null,
      journal_id: null,
      held_id: "held-1",
      kind: "detection",
      state: "running",
      mode: "dry_run",
      outcome: null,
      work: "face detection request",
      started_at: "2026-01-01T00:00:00+00:00",
      finished_at: null,
    };
    expect(isHeldRun(held)).toBe(true);
    expect(isHeldRun(run())).toBe(false);
    expect(heldRunName(held)).toBe("A face detection request");
    expect(heldRunName({ ...held, work: "asset job request" })).toBe("An asset job request");
  });
});

describe("activeRunName", () => {
  it("names a workbench merge, a merge undo, an Orientation run, and a held run", () => {
    const run = (fields: object) => fields as ActiveRun;
    expect(activeRunName(run({ run_id: "1", kind: "merge" }))).toBe("A workbench merge");
    expect(activeRunName(run({ run_id: "2", kind: "merge_undo" }))).toBe("A merge undo run");
    expect(activeRunName(run({ run_id: "4", kind: "face_move" }))).toBe("A face move");
    expect(activeRunName(run({ run_id: "5", kind: "face_move_undo" }))).toBe("A face move undo");
    expect(activeRunName(run({ run_id: "3", kind: "apply" }))).toBe("An Orientation tab apply run");
    expect(activeRunName(run({ run_id: null, kind: "detection", work: "face detection request" }))).toBe("A face detection request");
  });
});

describe("a run that only names or hides", () => {
  const only = (name: string | null, hide: boolean, status: NonNullable<MergeRun["anchor_update"]>["status"], extra: Partial<MergeRun> = {}) =>
    ({ mode: "live", state: "done", outcome: "completed", totals: { people: 0, faces: 0 }, not_attempted: [], anchor_update: { name, hide, status }, ...extra }) as MergeRun;

  it("says what it did in the banner and the headline", () => {
    for (const text of [(run: MergeRun) => bannerText(run, "Ada"), (run: MergeRun) => headline(run, "Ada")]) {
      expect(text(only("Ada", false, "sent"))).toBe("Named Ada");
      expect(text(only(null, true, "sent"))).toBe("Hid Ada");
      expect(text(only("Ada", true, "sent"))).toBe("Named and hid Ada");
      expect(text(only("Ada", true, "would_send", { mode: "dry_run", outcome: "simulated" }))).toBe("Simulated: Ada would be named and hidden");
      expect(text(only("Ada", false, "failed", { outcome: "partial" }))).toBe("Could not name Ada");
      expect(text(only(null, true, "failed", { outcome: "partial" }))).toBe("Could not hide Ada");
    }
  });

  it("says when nothing was sent, or may not have been", () => {
    expect(updateOnlyText(only(null, true, "unchanged"), "Ada")).toBe("Nothing was changed on Ada");
    expect(updateOnlyText(only("Ada", false, "unverified"), "Ada")).toBe("The change to Ada is not confirmed");
    expect(updateOnlyText(only("Ada", false, "pending", { outcome: "interrupted" }), "Ada")).toBe("The change to Ada is not confirmed");
    expect(updateOnlyText(only("Ada", true, "not_attempted"), "Ada")).toBe("Ada was not named or hidden");
    expect(updateOnlyText(only(null, true, "pending", { state: "running", outcome: null }), "Ada")).toBe("Hiding Ada");
  });

  it("names the person as they are where a requested name was left out", () => {
    const update = { name: "Ada", hide: false, status: "unchanged" as const, sent: null, dropped: [{ field: "name", reason: "named_since" }] };
    expect(updateOnlyText(only(null, false, "unchanged", { anchor_update: update }), "Bea")).toBe("Nothing was changed on Bea");
  });

  it("calls the change unconfirmed where one field of two was applied", () => {
    const update = { name: "Ada", hide: true, status: "unverified" as const, sent: { hide: true } };
    expect(updateOnlyText(only(null, false, "unverified", { anchor_update: update, outcome: "partial" }), "Bea")).toBe("The change to Bea is not confirmed");
  });

  it("keeps the text of a merge whose ids were all skipped", () => {
    const skipped = only("Ada", false, "sent", { outcome: "partial", done: { people_merged: 0, faces_assigned: 0 }, not_attempted: [{ id: "a", kind: "person", reason: "gone" }] });
    expect(headline(skipped, "Ada")).toBe("Merge finished, some people or faces were left out");
    expect(bannerText(skipped, "Ada")).toBe("Merge finished with problems: 0 of 0 people merged");
  });

  it("leaves the text of a run with people or faces as it was", () => {
    const merged = only("Ada", false, "sent", { totals: { people: 1, faces: 0 }, done: { people_merged: 1, faces_assigned: 0 } });
    expect(headline(merged, "Ada")).toBe("Merge completed");
    expect(bannerText(merged, "Ada")).toBe("Merged 1 person into Ada");
  });

  it("says what it does in place of the progress counts", () => {
    const running = only("Ada", false, "pending", { state: "running", outcome: null, chunk: { index: 0, count: 0 } });
    expect(progressText(running, "Ada")).toBe("Naming Ada");
    expect(progressText(only(null, true, "pending", { state: "running", outcome: null, mode: "dry_run" }), "Ada")).toBe("Simulated: Hiding Ada");
  });
});
