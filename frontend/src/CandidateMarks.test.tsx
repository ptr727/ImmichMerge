import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { describeCandidate } from "./CandidateGrid";
import CandidateMarks from "./CandidateMarks";
import type { Candidate } from "./types";

afterEach(cleanup);

const plain: Candidate = {
  kind: "person",
  id: "p",
  person_id: "p",
  name: null,
  is_hidden: false,
  face_count: 2,
  best_distance: 0.214,
  best_face: { id: "f", asset_id: "a", box: [0, 0, 1, 1] },
  anchor_face_id: "x",
  in_cap_count: 1,
  photo_date: "2020-01-01T00:00:00",
  co_occurrence: 0,
  in_cap_distances: [0.214],
  known_companions: 0,
  also_close_to: null,
};
const warned: Candidate = { ...plain, also_close_to: { person_id: "s", name: "Sam", is_hidden: false, distance: 0.256, face_id: "s-face" } };

describe("the close-to-another mark", () => {
  const titles = (candidate: Candidate) => [...render(<CandidateMarks candidate={candidate} />).container.querySelectorAll("[title]")].map((node) => node.getAttribute("title"));

  it("names the person and both distances, apart from the shared-photo mark", () => {
    expect(titles({ ...warned, co_occurrence: 1 })).toEqual(["Shares a photo with the anchor", "Also close to Sam: 0.26, against 0.21 to the anchor"]);
  });

  it("is absent where the candidate is not warned", () => {
    expect(titles(plain)).toEqual([]);
  });

  it("is read out with the card", () => {
    expect(describeCandidate(warned)).toBe("Unnamed person, distance 0.21, 2 faces, warning: also close to Sam, distance 0.26");
    expect(describeCandidate(plain)).not.toContain("also close");
  });
});
