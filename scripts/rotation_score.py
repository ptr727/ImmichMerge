"""Score the rotation model and the CLIP detector against the answers of one export.

Run it as `uv run python scripts/rotation_score.py --export FILE`.
The export is the file `GET /api/export` answered. The script reads only that file and needs no running tool.
It prints totals only, with no id, name, or path of a photo.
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

from immich_merge import interrupt
from immich_merge.export import EXPORT_FORMAT
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.orientation import turned_edits
from immich_merge.state import LANDED_OUTCOMES

NAME = "rotation_score"
REASONS = ("unclear", "answered while edited", "edits unknown when answered", "not answered one by one")

Record = dict[str, Any]
Opinion = dict[str, Any]


@dataclass(frozen=True)
class Answer:
    """What the record says of one photo: its truth, or why it has none, and the answer that stands."""

    truth: int | None
    missing: str | None = None
    record: Record | None = None


@dataclass(frozen=True)
class Look:
    """One photo of the sample: its answer, and the opinion of each detector that has one."""

    answer: Answer
    model: Opinion
    clip: Opinion | None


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
        return Answer(None, "unclear", standing)
    if detail.get("edits") is None:
        return Answer(None, "edits unknown when answered", standing)
    if detail["edits"]:
        return Answer(None, "answered while edited", standing)
    return Answer(detail["turn"] if standing["action"] == "accept" else 0, None, standing)


def pick_opinions(current: list[Opinion], record: Record | None) -> dict[str, Opinion]:
    """Each detector's opinion of the unedited picture, the export's current one before the answer's own."""
    unedited = edits_fingerprint([])
    stored: list[Opinion] = [] if record is None else record["detail"].get("opinions", [])
    return {each["detector"]["name"]: each for each in (*stored, *current) if each["edits_fingerprint"] == unedited}


def sample(export: dict[str, Any]) -> list[Look]:
    """The photos the file names that the rotation model judged at or below its mark."""
    mark = export["rotation_mark"]
    records: dict[str, list[Record]] = defaultdict(list)
    for record in export["decisions"]:
        if record["kind"] == "turn":
            records[record["detail"]["asset_id"]].append(record)
    current: dict[str, list[Opinion]] = defaultdict(list)
    for opinion in export["opinions"]:
        current[opinion["asset_id"]].append(opinion)
    looks: list[Look] = []
    for asset_id in current.keys() | records.keys():
        answer = read_answer(records.get(asset_id, []))
        stored = current.get(asset_id, [])
        model = pick_opinions(stored, None).get("rotation")
        if model is None or model["detector"]["revision"] != mark["revision"]:
            continue
        if model["detector"]["position"] <= mark["position"]:
            looks.append(Look(answer, model, pick_opinions(stored, answer.record).get("clip")))
    return looks


def model_proposal(opinion: Opinion) -> int | None:
    return opinion["turn"] if opinion["turn"] and opinion["detector"]["above_threshold"] else None


def clip_proposal(opinion: Opinion) -> int | None:
    """The CLIP scan proposes every turn but 0."""
    return opinion["turn"] or None


def outcome(proposed: int | None, truth: int) -> str:
    if proposed is None:
        return "not proposed, sideways" if truth else "not proposed, upright"
    return "right" if proposed == truth else "wrong turn" if truth else "wrong, upright"


def side(model: bool, clip: bool) -> str:
    return "both" if model and clip else "only the model" if model else "only CLIP" if clip else "neither"


def tallies(looks: list[Look]) -> dict[str, Counter[str]]:
    """The counts of every block, over the sample photos that each block takes."""
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for look in looks:
        proposed = model_proposal(look.model)
        truth = look.answer.truth
        reason = look.answer.missing or "with a truth"
        if proposed is not None:
            counts["above"][reason] += 1
        if look.clip is not None and clip_proposal(look.clip) is not None:
            counts["clip proposals"][reason] += 1
        if truth is None:
            continue
        mine = outcome(proposed, truth)
        counts["model"][mine] += 1
        if look.clip is None:
            if proposed is not None:
                counts["unknown"][mine] += 1
            continue
        theirs = clip_proposal(look.clip)
        counts["clip"][outcome(theirs, truth)] += 1
        if truth:
            counts["sideways"][side(proposed == truth, theirs == truth)] += 1
        else:
            counts["upright"][side(proposed is not None, theirs is not None)] += 1
    return counts


def print_detector(title: str, found: Counter[str]) -> None:
    right, upright, turn = found["right"], found["wrong, upright"], found["wrong turn"]
    proposals = right + upright + turn
    share = f"{right} of {proposals} ({right / proposals:.1%})" if proposals else "no proposals"
    print(f"\n{title}: {found.total()} photos with a truth and its opinion")
    print(f"  proposals: {proposals}")
    print(f"    right: {right}")
    print(f"    wrong, the photo is upright: {upright}")
    print(f"    wrong, it needs another turn: {turn}")
    print(f"  share of its proposals that are right: {share}")
    print(f"  not proposed, the photo is sideways: {found['not proposed, sideways']}")
    print(f"  not proposed, the photo is upright: {found['not proposed, upright']}")


def print_sides(title: str, found: Counter[str], word: str) -> None:
    print(f"  {title}: {found.total()}")
    for name in ("both", "only the model", "only CLIP", "neither"):
        print(f"    {word} {name}: {found[name]}")


def print_reasons(found: Counter[str], unanswered: int) -> None:
    print(f"    with a truth: {found['with a truth']}")
    print(f"    no answer: {unanswered}")
    for reason in REASONS:
        print(f"    {reason}: {found[reason]}")


def print_score(mark: dict[str, Any], counts: dict[str, Counter[str]]) -> None:
    """Print every block. A photo above the threshold with no other reason is one with no answer.

    That takes in a photo nobody answered and nothing queued, which the file holds no opinion of.
    """
    above, theirs = counts["above"], counts["clip proposals"]
    unanswered = mark["above_threshold"] - above.total() + above["no answer"]
    print("The sample")
    print(f"  photos judged: {mark['judged']}")
    print(f"  photos above the threshold: {mark['above_threshold']}")
    print_reasons(above, unanswered)
    print(f"  CLIP's proposals in the sample: {theirs.total()}")
    print_reasons(theirs, theirs["no answer"])
    print_detector("The rotation model", counts["model"])
    print_detector("CLIP", counts["clip"])
    print("\nSide by side, where both have an opinion")
    print_sides("sideways photos", counts["sideways"], "right by")
    print_sides("upright photos", counts["upright"], "proposed by")
    unknown = counts["unknown"]
    print(f"\nThe model's proposals where CLIP's opinion is unknown: {unknown.total()}")
    print(f"  right: {unknown['right']}")
    print(f"  wrong, the photo is upright: {unknown['wrong, upright']}")
    print(f"  wrong, it needs another turn: {unknown['wrong turn']}")
    print("\nA sideways photo that neither detector proposed is mostly never answered.")
    print("So what both miss cannot be read from these totals.")
    print("Finds that CLIP has not reached yet are missing from these totals.")
    print('So "right by only CLIP" can be too low, and the export cannot say by how much.')
    waiting = unanswered + above["not answered one by one"]
    clip_waiting = theirs["no answer"] + theirs["not answered one by one"]
    if waiting or clip_waiting:
        print(f"Photos above the threshold with no answer given one by one: {waiting}.")
        print(f"CLIP proposals with no answer given one by one: {clip_waiting}.")
        print("While any of them still waits on the Orientation tab, these totals are not final.")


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
    print_score(export["rotation_mark"], tallies(sample(export)))
    return 0


if __name__ == "__main__":
    sys.exit(interrupt.run_interruptible(main, NAME))
