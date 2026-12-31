"""Score the rotation model against the answers of one export.

Run it as `uv run python scripts/rotation_score.py --export FILE`.
The export is the file `GET /api/export` answered. The script reads only that file and needs no running tool.
It prints totals only, with no id, name, or path of a photo.
The counts are of one library, so put only rates in a public place.
The exit status is 0 once the totals are printed, and 1 where the file cannot be scored.
ARCHITECTURE.md section 5, Scoring the Rotation Model, gives the rules.
"""

import argparse
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from immich_merge import interrupt, rotation_model
from immich_merge.export import EXPORT_FORMAT
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.orientation import turned_edits
from immich_merge.state import LANDED_OUTCOMES

NAME = "rotation_score"
TURNS = (90, 180, 270)
CUTOFFS = (rotation_model.THRESHOLD, 0.636, 0.9, 0.97, 0.99)
REASONS = ("unclear", "answered while edited", "edits unknown when answered", "not answered one by one")

Record = dict[str, Any]
Opinion = dict[str, Any]


@dataclass(frozen=True)
class Answer:
    """What the record says of one photo: its truth, or why it has none."""

    truth: int | None
    missing: str | None = None


@dataclass(frozen=True)
class Look:
    """One photo of the sample: its answer, and the model's opinion."""

    answer: Answer
    model: Opinion


def applies(change: Record, accept: Record) -> bool:
    """Whether an applied change left the edits that the accepted turn asks for."""
    detail = accept["detail"]
    matches: bool = change["detail"]["after"] == turned_edits(detail.get("edits") or [], detail["turn"])
    return matches


def read_answer(records: list[Record]) -> Answer:
    """The truth of one photo from its `turn` records, which are in `id` order."""
    standing: Record | None = None
    bulk: Record | None = None
    aside = False
    for record in records:
        action, detail = record["action"], record["detail"]
        live, result = record["mode"] == "live", detail.get("outcome")
        if action in ("take_back", "restore", "flag") or (action == "undone" and live and result in LANDED_OUTCOMES):
            standing = bulk = None
            aside = False
        elif action in ("accept", "dismiss"):
            bulk = None
            if record["client"] == "journal" or (action == "accept" and record["client"] == "replay"):
                aside = True
            elif action == "accept" and record["bulk"]:
                bulk = record
            elif action == "accept" or detail.get("answer") in ("upright", "unclear"):
                standing = record
        elif action == "applied" and live and result == "verified" and bulk is not None and applies(record, bulk):
            standing, bulk = bulk, None
    if standing is None:
        return Answer(None, "not answered one by one" if bulk or aside else "no answer")
    detail = standing["detail"]
    if standing["action"] == "dismiss" and detail["answer"] == "unclear":
        return Answer(None, "unclear")
    if detail.get("edits") is None:
        return Answer(None, "edits unknown when answered")
    if detail["edits"]:
        return Answer(None, "answered while edited")
    return Answer(detail["turn"] if standing["action"] == "accept" else 0)


def sample(export: dict[str, Any]) -> list[Look]:
    """The photos the rotation model judged unedited, at or below its mark."""
    mark = export["rotation_mark"]
    records: dict[str, list[Record]] = defaultdict(list)
    for record in export["decisions"]:
        if record["kind"] == "turn":
            records[record["detail"]["asset_id"]].append(record)
    unedited = edits_fingerprint([])
    looks: list[Look] = []
    for opinion in export["opinions"]:
        detector = opinion["detector"]
        if detector["name"] != "rotation" or opinion["edits_fingerprint"] != unedited:
            continue
        if detector["revision"] == mark["revision"] and detector["position"] <= mark["position"]:
            looks.append(Look(read_answer(records.get(opinion["asset_id"], [])), opinion))
    return looks


def model_proposal(opinion: Opinion) -> int | None:
    return opinion["turn"] if opinion["turn"] and opinion["detector"]["above_threshold"] else None


def outcome(proposed: int | None, truth: int) -> str:
    if proposed is None:
        return "not proposed, sideways" if truth else "not proposed, upright"
    return "right" if proposed == truth else "wrong turn" if truth else "wrong, upright"


def tallies(looks: list[Look]) -> dict[str, Counter[str]]:
    """The counts of the sample, over every photo and then over those with a truth."""
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for look in looks:
        proposed = model_proposal(look.model)
        truth = look.answer.truth
        if proposed is not None:
            counts["above"][look.answer.missing or "with a truth"] += 1
        if truth is not None:
            counts["model"][outcome(proposed, truth)] += 1
    return counts


def by_cutoff(looks: list[Look]) -> dict[tuple[float, int], tuple[int, int]]:
    """The proposals with a truth and how many were right, by cutoff and proposed turn.

    A cutoff takes the proposals at its confidence or above.
    """
    table = {(cutoff, turn): (0, 0) for cutoff in CUTOFFS for turn in TURNS}
    for look in looks:
        proposed = model_proposal(look.model)
        truth = look.answer.truth
        if proposed is None or truth is None:
            continue
        for cutoff in CUTOFFS:
            if look.model["confidence"] >= cutoff:
                proposals, right = table[cutoff, proposed]
                table[cutoff, proposed] = proposals + 1, right + (proposed == truth)
    return table


def rate(right: int, proposals: int) -> str:
    return f"{right / proposals:.1%}" if proposals else "none"


def print_detector(found: Counter[str]) -> None:
    right, upright, turn = found["right"], found["wrong, upright"], found["wrong turn"]
    proposals = right + upright + turn
    share = f"{right} of {proposals} ({rate(right, proposals)})" if proposals else "no proposals"
    print(f"\nThe rotation model: {found.total()} photos with a truth")
    print(f"  proposals: {proposals}")
    print(f"    right: {right}")
    print(f"    wrong, the photo is upright: {upright}")
    print(f"    wrong, it needs another turn: {turn}")
    print(f"  share of its proposals that are right: {share}")
    print(f"  not proposed, the photo is sideways: {found['not proposed, sideways']}")
    print(f"  not proposed, the photo is upright: {found['not proposed, upright']}")


def print_cutoffs(table: dict[tuple[float, int], tuple[int, int]]) -> None:
    print("\nBy proposed turn and confidence, over the proposals with a truth")
    print(f"  {'confidence':<12}{'turn':>5}{'proposals':>11}{'right':>7}{'rate':>8}")
    for cutoff in CUTOFFS:
        rows = [(str(turn), table[cutoff, turn]) for turn in TURNS]
        rows.append(("all", (sum(row[1][0] for row in rows), sum(row[1][1] for row in rows))))
        for turn, (proposals, right) in rows:
            print(f"  {cutoff:<12}{turn:>5}{proposals:>11}{right:>7}{rate(right, proposals):>8}")
    print(f"  The app proposes above {rotation_model.THRESHOLD}, and each row takes its confidence or above.")


def print_reasons(found: Counter[str], unanswered: int) -> None:
    print(f"    with a truth: {found['with a truth']}")
    print(f"    no answer: {unanswered}")
    for reason in REASONS:
        print(f"    {reason}: {found[reason]}")


def print_score(mark: dict[str, Any], looks: list[Look]) -> None:
    """Print every block. A photo above the threshold with no other reason is one with no answer.

    That takes in a photo nobody answered and nothing queued, which the file holds no opinion of.
    """
    counts = tallies(looks)
    above = counts["above"]
    unanswered = mark["above_threshold"] - above.total() + above["no answer"]
    print("The sample")
    print(f"  photos judged: {mark['judged']}")
    print(f"  photos above the threshold: {mark['above_threshold']}")
    print_reasons(above, unanswered)
    print_detector(counts["model"])
    print_cutoffs(by_cutoff(looks))
    print("\nAn answer exists mostly where something was proposed,")
    print("so a sideways photo that nothing proposed is not counted as missed.")
    waiting = unanswered + above["not answered one by one"]
    if waiting:
        print(f"Photos above the threshold with no answer given one by one: {waiting}.")
        print("Some of them may have no card to answer.")
        print("These totals are not final while a card of one still waits on the Orientation tab.")


def read_export(path: Path) -> dict[str, Any]:
    """The document of the file, or a `ValueError` that says in one sentence why it cannot be scored."""
    try:
        export = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as error:
        raise ValueError(f"the export cannot be read: {error.strerror}") from error
    except ValueError as error:
        raise ValueError("the file is not an export, since it is not JSON") from error
    export = cast("dict[str, Any]", export) if isinstance(export, dict) else None
    if export is None or export.get("format") != EXPORT_FORMAT:
        raise ValueError(f"the file is not an export this script reads, whose `format` is {EXPORT_FORMAT}")
    if export.get("rotation_mark") is None:
        raise ValueError("the export holds no rotation scan, so run one and export again")
    return export


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--export", type=Path, required=True, help="the file `GET /api/export` answered")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        export = read_export(args.export)
    except ValueError as error:
        print(f"{NAME}: {error}", file=sys.stderr)
        return 1
    print_score(export["rotation_mark"], sample(export))
    return 0


if __name__ == "__main__":
    sys.exit(interrupt.run_interruptible(main, NAME))
