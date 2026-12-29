"""Grade a running ImmichMerge's own proposals against the export of the answers of another library.

Run it as `uv run python scripts/replay_score.py --url URL --export FILE --report FILE`.
The export is the file `GET /api/export` answered in the other library, and URL is the tool of this one.
It grades the first candidates of each answered person of the export that has a person here, and writes nothing.
It also grades the turns that the Orientation tab's queue proposes, and starts no scan.
The key tables and the API key file are those of `scripts/replay.py`.

`--live` is for a fresh test library only, since it names, merges, and dismisses there.
It stops before any write where a person there has a name already, so a run that stopped starts on a fresh one.
It needs `--seeds`, a file of face ids of the export, one on each line.
It puts each of those faces on a person with the name the export gives, through the requests of a replay.
Then it dismisses each candidate the export contradicts and merges each one it confirms, round after round,
until a round confirms none. The tool's dry run setting must be off.

The report is JSON, and its ids are the export's own. It holds no name, but it is as private as the export.
The exit status is 0 once the report is written, and 1 where the script stopped before that.
ARCHITECTURE.md section 5, Scoring, describes the grades and the report.
"""

import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from replay import MAX_PLANS, Sent, Stopped, call, check_tool, connect, guarded, print_requests, read_body, replay, send
from tier2_corpus import replace_file

from immich_merge import interrupt
from immich_merge.export import EXPORT_FORMAT
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.replay import file_wants, shape

NAME = "replay_score"
REPORT_FORMAT = 1
SUSPECTS_PAGE = 500
PEOPLE_OUTCOMES = ("right", "wrong", "mixed", "unknown")
TURN_OUTCOMES = ("right", "wrong", "missed", "unknown")

Candidate = tuple[str, str]
"""A candidate's kind and id."""


@dataclass(frozen=True)
class Answers:
    """What the export says about who is who."""

    faces_of: dict[str, list[str]]
    person_of: dict[str, str]
    not_same_people: dict[str, set[str]]
    not_same_faces: dict[str, set[str]]


def read_answers(export: dict[str, Any]) -> Answers:
    faces_of: dict[str, list[str]] = defaultdict(list)
    person_of: dict[str, str] = {}
    for face in export["faces"]:
        if face["person_id"] is not None:
            faces_of[face["person_id"]].append(face["face_id"])
            person_of[face["face_id"]] = face["person_id"]
    people: dict[str, set[str]] = defaultdict(set)
    faces: dict[str, set[str]] = defaultdict(set)
    for entry in export["not_same"]:
        if entry["kind"] == "person":
            people[entry["anchor_id"]].add(entry["id"])
            people[entry["id"]].add(entry["anchor_id"])
        else:
            faces[entry["anchor_id"]].add(entry["id"])
    return Answers(faces_of, person_of, people, faces)


def targets_of(plan: dict[str, Any]) -> dict[str, str]:
    """The person here of each answered person of the export, leaving out one whose target has another name."""
    refused = {
        each[0]
        for entry in plan["unmatched"]
        if (entry["kind"], entry["reason"]) == ("person", "named_otherwise")
        for each in entry["ids"]
    }
    return {
        each["person_id"]: each["target_id"]
        for each in plan["people"]
        if each["target_id"] is not None and each["person_id"] not in refused
    }


class Matches:
    """One plan's answer to which face here is which face of the export, and who holds it now."""

    def __init__(self, plan: dict[str, Any]) -> None:
        self.people = [each["person_id"] for each in plan["people"]]
        self.answered = frozenset(self.people)
        self.targets = targets_of(plan)
        self.photos: list[dict[str, list[str]]] = plan["matches"]["photos"]
        self.here: dict[str, list[str]] = {}
        self.owner: dict[str, str | None] = {}
        claims: dict[str, set[str]] = defaultdict(set)
        for match in plan["matches"]["faces"]:
            self.here[match["face_id"]] = [each["face_id"] for each in match["here"]]
            for each in match["here"]:
                self.owner[each["face_id"]] = each["person_id"]
                claims[each["face_id"]].add(match["face_id"])
        self.claims: dict[str, list[str]] = {face: sorted(found) for face, found in claims.items()}
        self.faces_on: dict[str, set[str]] = defaultdict(set)
        for face, person in self.owner.items():
            if person is not None:
                self.faces_on[person].add(face)

    def faces_of_candidate(self, candidate: Candidate) -> set[str]:
        """The matched faces here that a candidate holds."""
        kind, candidate_id = candidate
        if kind == "person":
            return set(self.faces_on.get(candidate_id, ()))
        return {candidate_id} & self.claims.keys()


def grade(answers: Answers, matches: Matches, person_id: str, faces: set[str]) -> tuple[str, int]:
    """A candidate's outcome for one answered person, with how many of its matched faces count for or against it."""
    for_it = against = covered = 0
    for face in faces:
        claimed = matches.claims[face]
        owners = {answers.person_of[each] for each in claimed if each in answers.person_of}
        if person_id in owners:
            for_it += 1
        elif (
            owners & matches.answered
            or owners & answers.not_same_people.get(person_id, set())
            or answers.not_same_faces.get(person_id, set()).intersection(claimed)
        ):
            against += 1
        else:
            continue
        covered += 1
    if for_it and against:
        return "mixed", covered
    return ("right" if for_it else "wrong" if against else "unknown"), covered


def matched_plan(http: httpx.Client, body: dict[str, Any]) -> dict[str, Any]:
    """A plan with its matches, which is never sent. It re-reads the library first."""
    plan: dict[str, Any] = call(http, "POST", "/api/replay/plan", json={**body, "matches": True})
    return plan


class Scoring:
    """The grades of every candidate shown, and what is left to merge and dismiss."""

    def __init__(self, http: httpx.Client, answers: Answers, cap: float) -> None:
        self.http = http
        self.answers = answers
        self.cap = cap
        self.rows: list[dict[str, Any]] = []
        self.graded: set[tuple[str, Candidate]] = set()
        self.proposed: dict[str, set[str]] = {}
        """Each person asked for candidates, with the matched faces here that any of them held."""

    def round(
        self, number: int, matches: Matches, targets: dict[str, str]
    ) -> tuple[list[dict[str, Any]], dict[str, list[Candidate]]]:
        """Grade the candidates of each target, and answer the dismissals and the merges of this round."""
        dismissals: list[dict[str, Any]] = []
        asked: set[tuple[str, str, str]] = set()
        rights: dict[str, list[Candidate]] = {}
        for person_id, target in sorted(targets.items()):
            found = call(self.http, "GET", "/api/candidates", params={"anchor": target, "cap": self.cap})
            dismissed = {(each["kind"], each["id"]) for each in found["dismissed"]}
            shown = [each for each in found["candidates"] if (each["kind"], each["id"]) not in dismissed]
            proposed = self.proposed.setdefault(person_id, set())
            for rank, each in enumerate(shown, start=1):
                candidate = each["kind"], each["id"]
                faces = matches.faces_of_candidate(candidate)
                proposed |= faces
                outcome, covered = grade(self.answers, matches, person_id, faces)
                if (person_id, candidate) not in self.graded:
                    self.graded.add((person_id, candidate))
                    self.rows.append(
                        {
                            "person_id": person_id,
                            "round": number,
                            "rank": rank,
                            "distance": each["best_distance"],
                            "kind": each["kind"],
                            "outcome": outcome,
                            "faces": sorted({claim for face in faces for claim in matches.claims[face]}),
                            "not_covered": each["face_count"] - covered,
                        }
                    )
                if outcome == "right":
                    rights.setdefault(person_id, []).append(candidate)
                elif outcome == "wrong":
                    kind, candidate_id = candidate
                    if kind == "person" and (candidate_id, kind, target) in asked:
                        continue
                    asked.add((target, kind, candidate_id))
                    dismissals.append({"anchor_id": target, "kind": kind, "id": candidate_id})
        return dismissals, rights


def read_seeds(path: Path, export: dict[str, Any]) -> list[str]:
    """The face ids of a seeds file, each of which must be a face of the export."""
    known = {face["face_id"] for face in export["faces"]}
    seeds: dict[str, None] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), start=1):
        if face_id := line.strip():
            if face_id not in known:
                raise ValueError(f"{path}: line {number} is not a face of the export")
            seeds[face_id] = None
    if not seeds:
        raise ValueError(f"{path}: it names no face")
    return list(seeds)


def cut(export: dict[str, Any], seeds: Sequence[str]) -> dict[str, Any]:
    """The export as if it held only the seed faces and their people, none of them hidden."""
    chosen = set(seeds)
    faces = [face for face in export["faces"] if face["face_id"] in chosen]
    people = {face["person_id"] for face in faces}
    photos = {face["asset_id"] for face in faces}
    return {
        **export,
        "photos": [each for each in export["photos"] if each["asset_id"] in photos],
        "people": [{**each, "is_hidden": False} for each in export["people"] if each["person_id"] in people],
        "faces": faces,
        **{
            name: []
            for name in ("not_same", "confirmed", "unassigned", "dismissed_turns", "accepted_turns", "duplicates")
        },
    }


def require_fresh(http: httpx.Client) -> None:
    """Stop where a person here has a name, since the accepted mode would then merge in a library in use."""
    params = {"named": "named", "hidden": True, "limit": 1}
    if call(http, "GET", "/api/people", params=params)["total"]:
        raise Stopped("the library already holds a named person, and --live is only for a fresh test library")


def usable_seeds(http: httpx.Client, body: dict[str, Any], seeds: Sequence[str], full: Matches) -> list[str]:
    """The seeds that a plan of the export cut to them matches as the whole export does.

    Any other seed could move a face that the whole export gives to somebody else.
    """
    kept = list(seeds)
    while kept:
        matches = Matches(matched_plan(http, {**body, "export": cut(body["export"], kept)}))
        same = [each for each in kept if full.here.get(each) and matches.here.get(each) == full.here[each]]
        if same == kept:
            break
        kept = same
    return kept


def seeded(
    export: dict[str, Any],
    seeds: Sequence[str],
    kept: Collection[str],
    cut_plans: Sequence[dict[str, Any]],
    full_plan: dict[str, Any],
) -> tuple[dict[str, str], dict[str, Any]]:
    """The person here of each seeded person, and which seeds were placed.

    The last of `cut_plans` chose each person's target.
    A seed of `kept` is placed where `full_plan`, of the whole export, matches its face to a face on that target.
    """
    found = targets_of(cut_plans[-1]) if cut_plans else {}
    matches = Matches(full_plan)
    reasons: dict[tuple[str, str], str] = {}
    for plan in (full_plan, *cut_plans[-1:]):
        for entry in plan["unmatched"]:
            for each in entry["ids"]:
                reasons.setdefault((entry["kind"], each[0]), entry["reason"])
    person_of = {face["face_id"]: face["person_id"] for face in export["faces"]}
    targets: dict[str, str] = {}
    placed: list[str] = []
    not_placed: list[dict[str, str]] = []
    for face_id in seeds:
        person_id = person_of[face_id]
        target = None if person_id is None else found.get(person_id)
        here = matches.here.get(face_id, [])
        on_target = target is not None and any(matches.owner[each] == target for each in here)
        if person_id is not None and target is not None and face_id in kept and on_target:
            targets[person_id] = target
            placed.append(face_id)
            continue
        if person_id is None:
            reason = "loose_in_file"
        elif person_id not in matches.answered:
            reason = "not_an_answer"
        else:
            reason = reasons.get(("face", face_id)) or reasons.get(("person", person_id)) or "not_on_target"
        not_placed.append({"face_id": face_id, "reason": reason})
    return targets, {"placed": placed, "not_placed": not_placed}


def measures(
    answers: Answers, matches: Matches, targets: dict[str, str], about: Collection[str], scoring: Scoring
) -> dict[str, Any]:
    """What the library holds of each person of `about`, and what the candidates never showed.

    Also the matched faces of any answered person that are on a wrong person or split over several.
    """
    on_target = {target: person_id for person_id, target in targets.items()}
    known: list[dict[str, Any]] = []
    never: list[str] = []
    misplaced: list[dict[str, str]] = []
    split: list[dict[str, Any]] = []
    for person_id in matches.people:
        faces = sorted(answers.faces_of.get(person_id, []))
        target = targets.get(person_id)
        proposed = scoring.proposed.get(person_id, set())
        owners: set[str] = set()
        matched = on = 0
        for face_id in faces:
            here = matches.here.get(face_id, [])
            holders = {owner for face in here if (owner := matches.owner[face]) is not None}
            owners |= holders
            others = {on_target[each] for each in holders if each in on_target} - {person_id}
            misplaced += [{"face_id": face_id, "person_id": person_id, "on": other} for other in sorted(others)]
            if person_id not in about or not here:
                continue
            matched += 1
            if target is not None and all(matches.owner[face] == target for face in here):
                on += 1
            elif proposed.isdisjoint(here):
                never.append(face_id)
        if person_id in about:
            row = {"person_id": person_id, "has_target": target is not None}
            known.append({**row, "faces": len(faces), "matched": matched, "on_target": on})
        if len(owners) > 1:
            split.append({"person_id": person_id, "parts": len(owners)})
    totals = {name: sum(each[name] for each in known) for name in ("faces", "matched", "on_target")}
    return {
        "known": known,
        "faces": totals,
        "never_proposed": sorted(never),
        "misplaced": misplaced,
        "split": split,
    }


def file_turns(export: dict[str, Any]) -> dict[str, int | str | None]:
    """What the export says of each photo's turn, None for no answer.

    It is a turn, `upright`, or `other` for edits that no turn expresses.
    """
    wants = file_wants(export)
    dismissed = {each["asset_id"]: each for each in export["dismissed_turns"]}
    found: dict[str, int | str | None] = {}
    for asset_id, (edits, _) in wants.items():
        cropped, quarters, mirrored = shape(edits)
        said = dismissed.get(asset_id)
        answer: int | str | None = None
        if cropped or mirrored:
            answer = "other"
        elif quarters:
            answer = quarters * 90
        elif said and said["answer"] == "upright" and said["edits_fingerprint"] == edits_fingerprint(edits):
            answer = "upright"
        found[asset_id] = answer
    return found


def suspects(http: httpx.Client) -> tuple[dict[str, int], bool]:
    """The turn each pending suspect proposes, and whether the queue is empty."""
    proposed: dict[str, int] = {}
    offset = 0
    while True:
        params = {"status": "pending", "limit": SUSPECTS_PAGE, "offset": offset}
        page = call(http, "GET", "/api/orientation/suspects", params=params)
        for each in page["suspects"]:
            if each["proposed_turn"] is not None:
                proposed[each["asset_id"]] = each["proposed_turn"]
        offset += len(page["suspects"])
        if not page["suspects"] or offset >= page["total"]:
            return proposed, not sum(page["counts"]["status"].values())


def grade_turns(http: httpx.Client, export: dict[str, Any], matches: Matches) -> dict[str, Any]:
    """Compare the queue's proposals with the export, of each matched photo that here has no edits."""
    proposed, empty = suspects(http)
    edited = {each["asset_id"] for each in call(http, "GET", "/api/export")["photos"] if each["edits"]}
    said = file_turns(export)
    rows: list[dict[str, Any]] = []
    for group in matches.photos:
        answers = {said[each] for each in group["file"]}
        answer = answers.pop() if len(answers) == 1 else None
        if answer == "other":
            answer = None
        for here_id in group["here"]:
            if here_id in edited:
                continue
            turn = proposed.get(here_id)
            if turn is None:
                if not isinstance(answer, int):
                    continue
                outcome = "missed"
            else:
                outcome = "unknown" if answer is None else "right" if answer == turn else "wrong"
            rows.append({"asset_id": group["file"][0], "proposed": turn, "answer": answer, "outcome": outcome})
    rows.sort(key=lambda row: (row["asset_id"], row["proposed"] or 0))
    counted = Counter(row["outcome"] for row in rows)
    return {"counts": {name: counted[name] for name in TURN_OUTCOMES}, "queue_empty": empty, "photos": rows}


def score(
    http: httpx.Client,
    body: dict[str, Any],
    cap: float | None,
    seeds: Sequence[str] | None,
    seconds: float,
    sent: Sent,
) -> dict[str, Any]:
    """The report. With `seeds` it places them, then merges and dismisses until no candidate is confirmed."""
    live = seeds is not None
    export = body["export"]
    plans: list[dict[str, Any]] = []
    kept: list[str] = []
    check_tool(http, live, seconds)
    if seeds is not None:
        full = Matches(matched_plan(http, body))
        require_fresh(http)
        kept = usable_seeds(http, body, seeds, full)
        if kept:
            replay(http, {**body, "export": cut(export, kept)}, True, seconds, sent, plans, ("people",), NAME)
    status = call(http, "GET", "/api/status")
    used: float = status["settings"]["default_distance_cap"] if cap is None else cap
    answers = read_answers(export)
    scoring = Scoring(http, answers, used)
    placed: dict[str, Any] | None = None
    targets: dict[str, str] = {}
    if seeds is not None:
        targets, placed = seeded(export, seeds, kept, plans, matched_plan(http, body))
    merged: set[tuple[str, Candidate]] = set()
    number = 0
    while True:
        number += 1
        plan = matched_plan(http, body)
        matches = Matches(plan)
        if not live:
            targets = matches.targets
        dismissals, rights = scoring.round(number, matches, targets)
        print(f"round {number}: {sum(map(len, rights.values()))} right, {len(dismissals)} wrong", flush=True)
        if not live:
            break
        for dismissal in dismissals:
            send(
                http,
                {"step": "dismiss", "path": "/api/dismissals", "body": dismissal, "run": False},
                sent,
                seconds,
                NAME,
            )
        if not rights:
            break
        again = {(person_id, each) for person_id, found in rights.items() for each in found} & merged
        if again or number >= MAX_PLANS:
            raise Stopped("a candidate that was merged is proposed again, or the rounds do not end")
        for person_id, found in sorted(rights.items()):
            request = {
                "anchor_id": targets[person_id],
                "person_ids": [each for kind, each in found if kind == "person"],
                "face_ids": [each for kind, each in found if kind == "face"],
            }
            send(http, {"step": "merge", "path": "/api/merge", "body": request, "run": True}, sent, seconds, NAME)
            merged.update((person_id, each) for each in found)
    about: Collection[str] = matches.answered
    if seeds is not None:
        matches = Matches(matched_plan(http, body))
        about = {answers.person_of[each] for each in seeds if each in answers.person_of} & matches.answered
        taken = set(targets.values())
        others = {key: value for key, value in matches.targets.items() if key not in about and value not in taken}
        targets = others | targets
    counted = Counter(row["outcome"] for row in scoring.rows)
    return {
        "format": REPORT_FORMAT,
        "mode": "accepted" if live else "graded",
        "tool": {
            "version": status["tool"]["version"],
            "api_version": status["api_version"],
            "immich_version": status["immich"]["version"],
        },
        "cap": used,
        "seeds": placed,
        "people": {
            "counts": {name: counted[name] for name in PEOPLE_OUTCOMES},
            "candidates": scoring.rows,
            **measures(answers, matches, targets, about, scoring),
        },
        "turns": grade_turns(http, export, matches),
    }


def write_report(path: Path, report: dict[str, Any]) -> None:
    replace_file(path, lambda draft: draft.write_text(json.dumps(report, indent=1), encoding="utf-8"))


def print_report(report: dict[str, Any]) -> None:
    """The counts of a report, which hold no id and no name."""
    if (seeds := report["seeds"]) is not None:
        print(f"seeds: {len(seeds['placed'])} placed, {len(seeds['not_placed'])} not placed")
        for reason, count in sorted(Counter(each["reason"] for each in seeds["not_placed"]).items()):
            print(f"  {reason}  {count}")
    people, turns = report["people"], report["turns"]
    faces = people["faces"]
    print(
        f"people: {len(people['known'])}, faces: {faces['faces']} in the export, {faces['matched']} matched,"
        f" {faces['on_target']} on their person"
    )
    print("candidates: " + ", ".join(f"{count} {name}" for name, count in people["counts"].items()))
    print(
        f"faces never proposed: {len(people['never_proposed'])}, misplaced: {len(people['misplaced'])},"
        f" people split: {len(people['split'])}"
    )
    print("turns: " + ", ".join(f"{count} {name}" for name, count in turns["counts"].items()))
    if turns["queue_empty"]:
        print("the Orientation queue is empty, so no turn is proposed")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", required=True, help="the address of the tool, such as http://127.0.0.1:8080")
    parser.add_argument("--export", type=Path, required=True, help="the export of the other library")
    parser.add_argument("--export-keys", type=Path, help="the key table of the export's library")
    parser.add_argument("--import-keys", type=Path, help="the key table of this library")
    parser.add_argument("--api-key-file", type=Path, help="an admin's API key, where the tool's sign-in is on")
    parser.add_argument("--cap", type=float, help="the distance cap of the candidates (default: the tool's setting)")
    parser.add_argument("--report", type=Path, required=True, help="write the report here as JSON")
    parser.add_argument("--seeds", type=Path, help="with --live: face ids of the export to start from, one a line")
    parser.add_argument(
        "--live",
        action="store_true",
        help="for a fresh test library only: place the seeds, then merge and dismiss (default: write nothing)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=3600.0,
        help="bound on the faces loading and on each run, in seconds (default: 3600)",
    )
    return parser


def main(argv: list[str] | None = None, http: httpx.Client | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.live != (args.seeds is not None):
        parser.error("--live and --seeds go together")
    try:
        body = read_body(args)
        if body["export"].get("format") != EXPORT_FORMAT:
            raise ValueError(f"{args.export}: not an export this script reads, whose `format` is {EXPORT_FORMAT}")
        seeds = None if args.seeds is None else read_seeds(args.seeds, body["export"])
        client = connect(args.url, args.api_key_file, http)
    except (OSError, ValueError, csv.Error, httpx.InvalidURL) as error:
        print(f"{NAME}: {error}", file=sys.stderr)
        return 1
    sent: Sent = Counter()
    reports: list[dict[str, Any]] = []

    def work() -> None:
        reports.append(score(connected, body, args.cap, seeds, args.timeout, sent))

    def finish() -> None:
        if args.live:
            print(f"requests sent: {sent.total()}")
            print_requests(sent)
        sys.stdout.flush()
        if reports:
            write_report(args.report, reports[0])
            print_report(reports[0])

    with client as connected:
        return guarded(NAME, args.live, work, finish)


if __name__ == "__main__":
    sys.exit(interrupt.run_interruptible(main, NAME))
