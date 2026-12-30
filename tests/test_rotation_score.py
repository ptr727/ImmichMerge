"""`scripts/rotation_score.py`: which answer is a photo's truth, which opinion counts, and what it prints."""

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
import rotation_score as script
from stub_immich import StubAsset
from synthetic import Corpus
from test_export import Library, build_library
from test_orientation_api import asset_id

from immich_merge import rotation_model, state
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.state import Proposal, TurnItem

UNEDITED = edits_fingerprint([])
ROTATED = [{"action": "rotate", "parameters": {"angle": 90}}]


@pytest.fixture
def library(tmp_path: Path, corpus: Corpus) -> Library:
    return build_library(tmp_path, corpus)


def record(action: str, client: str | None = "page", bulk: bool | None = False, **detail: Any) -> dict[str, Any]:
    mode = detail.pop("mode", None)
    detail.setdefault("opinions", [])
    if detail["opinions"] is None:
        del detail["opinions"]
    return {"kind": "turn", "action": action, "client": client, "bulk": bulk, "mode": mode, "detail": detail}


def accept(turn: int, **more: Any) -> dict[str, Any]:
    more.setdefault("edits", [])
    return record("accept", turn=turn, **more)


def dismiss(answer: str, **more: Any) -> dict[str, Any]:
    more.setdefault("edits", [])
    return record("dismiss", answer=answer, **more)


def outcome(action: str, result: str = "verified", mode: str = "live", turn: int = 90) -> dict[str, Any]:
    after = [{"action": "rotate", "parameters": {"angle": turn}}]
    return record(action, client=None, bulk=None, mode=mode, outcome=result, after=after)


def model(turn: int, above: bool = True, position: float = 0.1, revision: str = "r1") -> dict[str, Any]:
    detail = {"name": "rotation", "revision": revision, "position": position, "above_threshold": above}
    return {"turn": turn, "edits_fingerprint": UNEDITED, "detector": detail}


def clip(turn: int, fingerprint: str = UNEDITED) -> dict[str, Any]:
    return {"turn": turn, "edits_fingerprint": fingerprint, "detector": {"name": "clip"}}


Photo = tuple[list[dict[str, Any]], list[dict[str, Any]]]
"""A photo's records, and its opinions in the export."""


def document(photos: dict[str, Photo], above: int | None = None) -> dict[str, Any]:
    records = [
        {**each, "detail": {**each["detail"], "asset_id": name}} for name, (all_, _) in photos.items() for each in all_
    ]
    opinions: list[dict[str, Any]] = [{**each, "asset_id": name} for name, (_, all_) in photos.items() for each in all_]
    counted = sum(each["detector"]["name"] == "rotation" and each["detector"]["above_threshold"] for each in opinions)
    return {
        "format": 1,
        "rotation_mark": {
            "revision": "r1",
            "position": 0.5,
            "judged": len(photos) + (0 if above is None else above - counted),
            "above_threshold": counted if above is None else above,
        },
        "decisions": [{**each, "id": number} for number, each in enumerate(records, start=1)],
        "opinions": opinions,
    }


@pytest.mark.parametrize(
    "withdrawal",
    [
        record("take_back"),
        record("restore"),
        record("flag", edits=[]),
        outcome("undone"),
        outcome("undone", "unknown"),
        outcome("undone", "interrupted"),
    ],
)
def test_a_withdrawal_leaves_no_truth(withdrawal: dict[str, Any]) -> None:
    answer = script.read_answer([accept(90), withdrawal])
    assert (answer.truth, answer.missing) == (None, "no answer")


@pytest.mark.parametrize("other", [outcome("undone", "failed"), outcome("undone", "simulated", "dry_run")])
def test_an_undo_that_did_not_land_withdraws_nothing(other: dict[str, Any]) -> None:
    assert script.read_answer([accept(90), other]).truth == 90


def test_an_accept_that_was_applied_and_then_undone_is_withdrawn() -> None:
    assert script.read_answer([accept(90), outcome("applied")]).truth == 90
    assert script.read_answer([accept(90), outcome("applied"), outcome("undone")]).truth is None


def test_the_later_of_two_answers_stands_and_upright_is_0() -> None:
    assert script.read_answer([accept(90), dismiss("upright")]).truth == 0
    assert script.read_answer([dismiss("upright"), accept(270)]).truth == 270
    assert script.read_answer([accept(90), dismiss("unclear")]).missing == "unclear"


def test_a_bulk_accept_is_an_answer_only_once_a_live_apply_is_verified() -> None:
    taken = accept(90, bulk=True)
    assert script.read_answer([taken]).missing == "not answered one by one"
    for other in (outcome("applied", "failed"), outcome("applied", "simulated", "dry_run")):
        assert script.read_answer([taken, other]).missing == "not answered one by one"
    assert script.read_answer([taken, outcome("applied")]).truth == 90
    assert script.read_answer([dismiss("upright"), taken]).truth == 0
    assert script.read_answer([dismiss("upright"), taken, outcome("applied")]).truth == 90


@pytest.mark.parametrize("result", ["unknown", "interrupted"])
def test_an_apply_that_only_may_have_landed_confirms_no_bulk_accept(result: str) -> None:
    answer = script.read_answer([accept(90, bulk=True), outcome("applied", result)])
    assert (answer.truth, answer.missing) == (None, "not answered one by one")


@pytest.mark.parametrize(
    "taken",
    [accept(90, client="journal", bulk=None), accept(90, client="replay"), accept(90, bulk=True)],
)
def test_an_accept_not_made_one_by_one_is_no_answer_and_is_withdrawn(taken: dict[str, Any]) -> None:
    assert script.read_answer([taken]).missing == "not answered one by one"
    withdrawn = script.read_answer([taken, record("take_back"), outcome("applied")])
    assert (withdrawn.truth, withdrawn.missing) == (None, "no answer")
    assert script.read_answer([taken, dismiss("upright")]).truth == 0


@pytest.mark.parametrize("turn", [90, 180])
def test_a_replayed_accept_takes_the_place_of_an_unapplied_bulk_accept(turn: int) -> None:
    records = [accept(90, bulk=True), accept(turn, client="replay"), outcome("applied")]
    answer = script.read_answer(records)
    assert (answer.truth, answer.missing) == (None, "not answered one by one")


@pytest.mark.parametrize("client", ["replay", "journal"])
def test_an_apply_confirms_the_last_accept_before_it(client: str) -> None:
    later = [accept(90, client=client), accept(180, bulk=True), outcome("applied", turn=180)]
    assert script.read_answer(later).truth == 180
    second = [accept(90, bulk=True), accept(270, bulk=True), outcome("applied", turn=270)]
    assert script.read_answer(second).truth == 270


def test_an_apply_of_another_turn_confirms_no_bulk_accept() -> None:
    taken = [accept(90, bulk=True), record("take_back"), accept(180, bulk=True), outcome("applied")]
    assert script.read_answer(taken).missing == "not answered one by one"
    assert script.read_answer([*taken, outcome("applied", turn=180)]).truth == 180


def test_the_sample_takes_the_models_opinion_from_the_export_alone() -> None:
    export = document({"one": ([accept(90, opinions=[model(90)])], [])})
    assert script.sample(export) == []


def test_a_journal_dismissal_is_no_answer_and_a_replayed_one_is() -> None:
    assert script.read_answer([record("dismiss", client="journal")]).missing == "not answered one by one"
    assert script.read_answer([dismiss("upright", client="replay")]).truth == 0


def test_a_record_from_before_opinions_were_stored_is_read() -> None:
    old = accept(90, opinions=None)
    assert "opinions" not in old["detail"]
    export = document({"one": ([old], [model(90)])})
    assert [look.answer.truth for look in script.sample(export)] == [90]


@pytest.mark.parametrize(
    ("edits", "reason"), [(ROTATED, "answered while edited"), (None, "edits unknown when answered")]
)
def test_an_answer_with_edits_or_unknown_edits_gives_no_truth(edits: list[Any] | None, reason: str) -> None:
    assert script.read_answer([accept(90), accept(180, edits=edits)]).missing == reason
    answer = script.read_answer([dismiss("upright", edits=edits)])
    assert (answer.truth, answer.missing) == (None, reason)


def test_the_answers_record_gives_the_opinion_the_export_lacks() -> None:
    answered = accept(90, opinions=[clip(180)])
    assert script.pick_opinions([], answered)["clip"]["turn"] == 180
    assert script.pick_opinions([clip(270, "edited")], answered)["clip"]["turn"] == 180
    assert script.pick_opinions([clip(270)], answered)["clip"]["turn"] == 270
    assert script.pick_opinions([clip(270, "edited")], None) == {}


def test_the_sample_is_the_marks_revision_at_or_below_its_position() -> None:
    photos: dict[str, Photo] = {
        "at": ([accept(90)], [model(90, position=0.5)]),
        "past": ([accept(90)], [model(90, position=0.51)]),
        "older": ([accept(90)], [model(90, revision="r0")]),
        "clip-only": ([accept(90)], [clip(90)]),
    }
    assert len(script.sample(document(photos))) == 1


def test_the_model_proposes_only_a_turn_above_the_threshold() -> None:
    assert script.model_proposal(model(90)) == 90
    assert script.model_proposal(model(90, above=False)) is None
    assert script.model_proposal(model(0, above=False)) is None
    assert script.clip_proposal(clip(0)) is None
    assert script.clip_proposal(clip(180)) == 180


def mixed() -> dict[str, Photo]:
    """One photo for each cell of each block."""
    return {
        "both-right": ([accept(90)], [model(90), clip(90)]),
        "model-right": ([accept(90)], [model(90), clip(180)]),
        "clip-right": ([accept(90)], [model(0, above=False), clip(90)]),
        "neither-right": ([accept(90)], [model(180), clip(0)]),
        "both-false": ([dismiss("upright")], [model(90), clip(180)]),
        "model-false": ([dismiss("upright")], [model(90), clip(0)]),
        "clip-false": ([dismiss("upright")], [model(90, above=False), clip(180)]),
        "both-upright": ([dismiss("upright")], [model(0, above=False), clip(0)]),
        "unknown-right": ([accept(90)], [model(90)]),
        "unknown-upright": ([dismiss("upright")], [model(90)]),
        "unknown-turn": ([accept(180)], [model(90)]),
        "unknown-missed": ([accept(180)], [model(0, above=False)]),
        "unanswered": ([], [model(90), clip(90)]),
        "unclear": ([dismiss("unclear")], [model(90)]),
        "edited": ([accept(90, edits=ROTATED)], [model(90)]),
        "bulk": ([accept(90, bulk=True)], [model(90)]),
        "journal": ([accept(90, client="journal")], [model(90)]),
    }


def test_every_block_adds_up_and_a_missing_clip_opinion_is_in_no_comparison() -> None:
    export = document(mixed(), above=20)
    others: list[dict[str, Any]] = [
        {"kind": "person", "action": "merge", "client": "page", "mode": "live", "detail": {"anchor_id": "a"}},
        {"kind": "duplicate", "action": "same", "client": "page", "mode": None, "detail": {"first": {}}},
    ]
    export["decisions"] += [{**each, "id": 100 + number} for number, each in enumerate(others)]
    counts = script.tallies(script.sample(export))
    assert counts["above"] == Counter(
        {"with a truth": 8, "no answer": 1, "unclear": 1, "answered while edited": 1, "not answered one by one": 2}
    )
    assert counts["clip proposals"] == Counter({"with a truth": 5, "no answer": 1})
    assert counts["model"] == Counter(
        {
            "right": 3,
            "wrong turn": 2,
            "wrong, upright": 3,
            "not proposed, sideways": 2,
            "not proposed, upright": 2,
        }
    )
    assert counts["model"].total() == 12
    assert counts["clip"] == Counter(
        {
            "right": 2,
            "wrong turn": 1,
            "wrong, upright": 2,
            "not proposed, sideways": 1,
            "not proposed, upright": 2,
        }
    )
    assert counts["sideways"] == Counter({"both": 1, "only the model": 1, "only CLIP": 1, "neither": 1})
    assert counts["upright"] == Counter({"both": 1, "only the model": 1, "only CLIP": 1, "neither": 1})
    assert counts["sideways"].total() + counts["upright"].total() == counts["clip"].total()
    assert counts["unknown"] == Counter({"right": 1, "wrong, upright": 1, "wrong turn": 1})


def run(tmp_path: Path, export: object) -> int:
    path = tmp_path / "export.json"
    path.write_text(export if isinstance(export, str) else json.dumps(export), encoding="utf-8")
    return script.main(["--export", str(path)])


def test_the_totals_are_printed_with_no_id(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(tmp_path, document(mixed(), above=20)) == 0
    printed = capsys.readouterr().out
    assert "    with a truth: 8\n    no answer: 8\n" in printed
    assert "share of its proposals that are right: 3 of 8 (37.5%)" in printed
    assert "  photos judged: 24\n  photos above the threshold: 20\n" in printed
    assert "Photos above the threshold with no answer given one by one: 10.\n" in printed
    assert "CLIP proposals with no answer given one by one: 1.\n" in printed
    assert "  CLIP's proposals in the sample: 6\n    with a truth: 5\n    no answer: 1\n" in printed
    assert "these totals are not final" in printed
    assert "Finds that CLIP has not reached yet are missing from these totals.\n" in printed
    assert not any(name in printed for name in mixed() if "-" in name)


def test_with_nothing_waiting_and_no_proposal_nothing_is_divided(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    export = document({"one": ([dismiss("upright")], [model(0, above=False)])})
    assert run(tmp_path, export) == 0
    printed = capsys.readouterr().out
    assert "no proposals" in printed
    assert "not final" not in printed


def test_a_clip_proposal_with_no_answer_keeps_the_totals_from_being_final(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    export = document({"one": ([], [model(0, above=False), clip(90)])})
    assert run(tmp_path, export) == 0
    printed = capsys.readouterr().out
    assert "CLIP proposals with no answer given one by one: 1.\n" in printed
    assert "not final" in printed


def test_an_unapplied_bulk_accept_alone_keeps_the_totals_from_being_final(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    export = document({"one": ([accept(90, bulk=True)], [model(90), clip(90)])})
    assert run(tmp_path, export) == 0
    printed = capsys.readouterr().out
    assert "Photos above the threshold with no answer given one by one: 1.\n" in printed
    assert "CLIP proposals with no answer given one by one: 1.\n" in printed
    assert "not final" in printed


@pytest.mark.parametrize(
    "export",
    ["not json", "[]", {"format": 2}, {"format": 1, "rotation_mark": None}],
)
def test_a_file_it_cannot_score_ends_with_one_sentence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], export: object
) -> None:
    assert run(tmp_path, export) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.startswith("rotation_score: ")
    assert printed.err.count("\n") == 1


def test_a_file_that_is_not_there_ends_with_one_sentence(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert script.main(["--export", str(tmp_path / "none.json")]) == 1
    assert str(tmp_path) not in capsys.readouterr().err


def test_the_export_of_the_app_is_scored(
    library: Library,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The records and opinions are written by the app's own code, so a renamed field fails here."""
    user = library.user
    mark = state.ChangeMark(0, frozenset())
    accepted, dismissed, applied, undone, taken_back = (asset_id(n) for n in range(1, 6))
    photos = [accepted, dismissed, applied, undone, taken_back]
    for place, each in enumerate(photos, start=1):
        library.stub.assets[each] = StubAsset()
        detail = {**rotation_model.detector(), "position": place / 10, "above_threshold": True}
        opinion = state.Opinion(each, "rotation", 90, 0.9, UNEDITED, detail)
        state.record_rotation_look(user, opinion, Proposal(each, "rotation", None, 90, 0.9, UNEDITED), set(), mark)
    state.advance_rotation_mark(user, rotation_model.REVISION, 0.9)
    upright = state.Opinion(dismissed, "clip", 0, None, UNEDITED, {"name": "clip"})
    state.record_upright_opinions(user, [upright], set(), mark)
    seen = {each: state.Seen(edits=[], edits_fingerprint=UNEDITED) for each in photos}
    items = {each: TurnItem(each, 90, UNEDITED) for each in photos}

    def apply(asset: str, undo_of: int | None = None) -> int:
        change = state.NewChange(1, asset, "live", [], ROTATED, "0" * 64, [], "sent", undo_of)
        change_id = state.journal_change(user, change, clear_proposal=False)
        state.set_change_outcome(user, change_id, "verified", None)
        return change_id

    state.accept_turn(user, items[accepted], "page", seen)
    state.set_suspect_status(user, [dismissed], "dismissed", set(), {}, mark, "page", seen, "upright")
    state.replace_bulk_turns(user, [items[applied], items[taken_back]], "page", seen)
    apply(applied)
    state.accept_turn(user, items[undone], "page", seen)
    apply(undone, undo_of=apply(undone))
    state.remove_turns(user, [taken_back], "page")

    assert run(tmp_path, library.export()) == 0
    printed = capsys.readouterr().out
    assert "  photos judged: 5\n  photos above the threshold: 5\n    with a truth: 3\n    no answer: 2\n" in printed
    assert "The rotation model: 3 photos with a truth and its opinion\n  proposals: 3\n    right: 2\n" in printed
    assert "CLIP: 1 photos with a truth and its opinion" in printed
    assert "upright photos: 1\n    proposed by both: 0\n    proposed by only the model: 1" in printed


def test_the_compared_filter_lists_what_the_side_by_side_block_counts_once_answered(library: Library) -> None:
    user = library.user
    mark = state.ChangeMark(0, frozenset())
    cases: dict[str, dict[str, Any]] = {
        "both": {},
        "accepted": {},
        "at the mark": {"place": 0.5},
        "above the mark": {"place": 0.6},
        "another revision": {"revision": "older"},
        "no model": {"model": False},
        "no clip": {"clip": None},
        "clip judged it edited": {"clip": edits_fingerprint(ROTATED)},
        "edited since": {"edits": ROTATED},
    }
    ids = {name: asset_id(number) for number, name in enumerate(cases, start=1)}
    for name, case in cases.items():
        each = ids[name]
        library.stub.assets[each] = StubAsset(edits=[{**edit, "id": "e"} for edit in case.get("edits", [])])
        state.add_suspects(user, [Proposal(each, "clip", None, 90, 0.9, UNEDITED)], set(), mark)
        detail = {**rotation_model.detector(), "position": case.get("place", 0.1), "above_threshold": True}
        detail["revision"] = case.get("revision", detail["revision"])
        opinions = [state.Opinion(each, "rotation", 90, 0.9, UNEDITED, detail)] if case.get("model", True) else []
        if (fingerprint := case.get("clip", UNEDITED)) is not None:
            opinions.append(state.Opinion(each, "clip", 90, 0.9, fingerprint, {"name": "clip"}))
        state.record_upright_opinions(user, opinions, set(), mark)
    state.advance_rotation_mark(user, rotation_model.REVISION, 0.5)

    params: dict[str, str | int] = {"compared": "true", "limit": 500}
    listed = library.client.get("/api/orientation/suspects", params=params).json()
    turn = {"asset_id": ids["accepted"], "turn": 90, "edits_fingerprint": UNEDITED}
    assert library.client.post("/api/orientation/turns", json=turn).status_code == 200
    upright = [each for name, each in ids.items() if name != "accepted"]
    answered = library.client.post("/api/orientation/dismiss", json={"asset_ids": upright})
    assert answered.json()["skipped"] == []
    left = library.client.get("/api/orientation/suspects", params=params).json()
    export = library.export()

    def counted(asset: str) -> int:
        """How many photos the side by side block holds, of an export cut down to this one."""
        only = {
            **export,
            "decisions": [each for each in export["decisions"] if each["detail"].get("asset_id") == asset],
            "opinions": [each for each in export["opinions"] if each["asset_id"] == asset],
        }
        counts = script.tallies(script.sample(only))
        return counts["sideways"].total() + counts["upright"].total()

    found = {name for name, each in ids.items() if counted(each)}
    assert found == {"both", "accepted", "at the mark"}
    assert {each["asset_id"] for each in listed["suspects"]} == {ids[name] for name in found}
    assert listed["total"] == listed["counts"]["compared"] == len(found)
    assert [each["asset_id"] for each in left["suspects"]] == [ids["accepted"]]
    assert left["total"] == left["counts"]["compared"] == 1


@pytest.mark.parametrize(
    ("first", "then", "truth", "reason"),
    [
        ("upright", "unclear", None, "unclear"),
        ("unclear", "upright", 0, None),
        ("upright", "turn", 90, None),
        ("unclear", "turn", 90, None),
    ],
)
def test_a_corrected_answer_is_the_one_that_counts(
    library: Library, first: str, then: str, truth: int | None, reason: str | None
) -> None:
    """The page corrects a dismissal as a restore and then the new answer, through these routes."""
    each = asset_id(1)
    library.stub.assets[each] = StubAsset()
    mark = state.ChangeMark(0, frozenset())
    state.add_suspects(library.user, [Proposal(each, "clip", None, 90, 0.9, UNEDITED)], set(), mark)

    def send(path: str, body: dict[str, Any]) -> None:
        assert library.client.post(f"/api/orientation/{path}", json=body).status_code == 200

    send("dismiss", {"asset_ids": [each], "answer": first})
    send("restore", {"asset_ids": [each]})
    if then == "turn":
        send("turns", {"asset_id": each, "turn": 90, "edits_fingerprint": UNEDITED})
    else:
        send("dismiss", {"asset_ids": [each], "answer": then})

    records = [record for record in library.export()["decisions"] if record["kind"] == "turn"]
    answer = script.read_answer(records)
    assert (answer.truth, answer.missing) == (truth, reason)
