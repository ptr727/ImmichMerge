import { plural } from "./merge";
import type { Candidate, GroupMember, GroupingStatus, PersonGroup } from "./types";

export const DEFAULT_GROUP_CAP = 0.3;
export const MAX_GROUP_CAP = 0.5;
export const MIN_GROUP_CAP = 0.05;

export const GROUP_CARD_HINT = "Select or unselect this person for the merge (Space), or select a range with Shift. Nothing is sent to Immich until you confirm a merge.";

export const memberOf = (group: PersonGroup, id: string): GroupMember | undefined => group.people.find((member) => member.id === id);

export const groupTarget = (group: PersonGroup): GroupMember => memberOf(group, group.target_id) ?? group.people[0];

// The grid's candidates are every member but the target, which is the anchor.
// The groups answer holds no distance per member, so a card shows the group's widest link.
// It holds no photo date either, so the date is empty.
export function groupCandidates(group: PersonGroup): Candidate[] {
  const target = groupTarget(group);
  return group.people
    .filter((member) => member.id !== target.id)
    .map((member) => ({
      kind: "person" as const,
      id: member.id,
      person_id: member.id,
      name: null,
      is_hidden: false,
      face_count: member.face_count,
      best_distance: group.max_distance,
      best_face: member.face,
      anchor_face_id: target.face.id,
      in_cap_count: member.face_count,
      photo_date: "",
      co_occurrence: 0,
      in_cap_distances: [group.max_distance],
      known_companions: 0,
    }));
}

export const groupSummary = (group: PersonGroup): string => `${plural(group.people.length, "person", "people")}, ${plural(group.total_faces, "face", "faces")}`;

export function groupingProgress(status: GroupingStatus): string {
  return status.total > 0 ? `${status.done} of ${status.total}` : "";
}

export function groupingPhase(status: GroupingStatus): string {
  switch (status.state) {
    case "idle":
      return "Idle";
    case "running":
      return "Running";
    case "done":
      return status.groups === null ? "Done" : `Done, ${plural(status.groups, "group", "groups")}`;
    case "cancelled":
      return "Stopped";
    case "error":
      return "Failed";
  }
}
