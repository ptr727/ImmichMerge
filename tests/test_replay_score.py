"""`scripts/replay_score.py`: what it grades, what it sends to a test library, and what it leaves alone."""

import json
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

import httpx
import httpx2
import pytest
import replay
import replay_score as script
from fastapi.testclient import TestClient
from stub_immich import StubImmich
from support import user_state
from test_replay import HALF, ROTATE, UNTURNED, document, ok, on, sha1, state_rows, uid, world

from immich_merge import state
from immich_merge.api_models import API_VERSION
from immich_merge.face_store import AssetEdit

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "replay_score.py"


@pytest.fixture(autouse=True)
def quick_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(replay, "POLL_SECONDS", 0.01)


FILE_PEOPLE: dict[str, tuple[str | None, bool]] = {
    "ann": ("Ann", False),
    "bo": ("Bo", False),
    "cy": (None, False),
    "dee": (None, False),
}
"""Ann and Bo are answered. Cy and Dee are not, and Cy is marked as not the same as Ann."""

LIBRARY: dict[str, tuple[str | None, str | None]] = {
    "a1": ("ann", "A"),
    "a2": ("ann", "A"),
    "b1": ("bo", "B"),
    "b2": ("bo", "B"),
    "a7": ("ann", "B"),
    "a3": ("ann", "R"),
    "x1": ("", "R"),
    "a4": ("ann", "M"),
    "b3": ("bo", "M"),
    "c1": ("cy", "N"),
    "d1": ("dee", "U"),
    "x2": ("", "U"),
    "a5": ("ann", None),
    "y1": (None, None),
    "a6": ("ann", "F"),
}
"""Each face with its person in the file, `""` for a face the file lacks, and its person in this library."""

TARGETS = {"ann": "A", "bo": "B"}


def scoring_world(tmp_path: Path) -> tuple[TestClient, StubImmich, dict[str, Any]]:
    faces = {label: (label, here, 0) for label, (_, here) in LIBRARY.items()}
    people: dict[str, str | None] = {here: None for _, here in LIBRARY.values() if here is not None}
    client, stub = world(tmp_path, people, faces, far=["a6"])
    export = document(
        FILE_PEOPLE,
        {label: (label, person, 0) for label, (person, _) in LIBRARY.items() if person != ""},
        not_same=[
            {"anchor_id": "ann", "kind": "person", "id": "cy"},
            {"anchor_id": "ann", "kind": "face", "id": "y1"},
        ],
    )
    return client, stub, export


def run(client: TestClient, tmp_path: Path, export: dict[str, Any], *extra: str) -> int:
    path = tmp_path / "export.json"
    path.write_text(json.dumps(export), encoding="utf-8")
    command = ["--url", "http://tool.invalid", "--export", str(path), "--report", str(tmp_path / "report.json")]
    return script.main([*command, *extra], cast("httpx.Client", client))


def seeds_file(tmp_path: Path, *faces: str) -> str:
    path = tmp_path / "seeds.txt"
    path.write_text("\n".join(faces) + "\n\n", encoding="utf-8")
    return str(path)


def report_of(tmp_path: Path) -> dict[str, Any]:
    report: dict[str, Any] = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    return report


def rows(report: dict[str, Any]) -> dict[tuple[str, tuple[str, ...]], tuple[str, str, int]]:
    """Each graded candidate by its person and faces, as its kind, outcome, and faces not covered."""
    return {
        (each["person_id"], tuple(each["faces"])): (each["kind"], each["outcome"], each["not_covered"])
        for each in report["people"]["candidates"]
    }


FIRST_ROUND = {
    ("ann", ("a7", "b1", "b2")): ("person", "mixed", 0),
    ("ann", ("a3",)): ("person", "right", 1),
    ("ann", ("a4", "b3")): ("person", "mixed", 0),
    ("ann", ("c1",)): ("person", "wrong", 0),
    ("ann", ("d1",)): ("person", "unknown", 2),
    ("ann", ("a5",)): ("face", "right", 0),
    ("ann", ("y1",)): ("face", "wrong", 0),
    ("bo", ("a1", "a2")): ("person", "wrong", 0),
    ("bo", ("a3",)): ("person", "wrong", 1),
    ("bo", ("a4", "b3")): ("person", "mixed", 0),
    ("bo", ("c1",)): ("person", "unknown", 1),
    ("bo", ("d1",)): ("person", "unknown", 2),
    ("bo", ("a5",)): ("face", "wrong", 0),
    ("bo", ("y1",)): ("face", "unknown", 1),
}


def check_the_sums(
    report: dict[str, Any], stub: StubImmich, matched: Mapping[str, Mapping[str, Sequence[str]]]
) -> None:
    """Each known person's matched faces are on the target, never proposed, or proposed, and in one of those only.

    `matched` holds, for each person and each of its faces in the file, the faces here that it is.
    """
    people = report["people"]
    for name in ("faces", "matched", "on_target"):
        assert people["faces"][name] == sum(each[name] for each in people["known"])
    for each in people["known"]:
        person_id = each["person_id"]
        own = matched[person_id]
        target = uid(f"here {TARGETS[person_id]}") if each["has_target"] else None
        on_target = {face for face, here in own.items() if all(on(stub, label) == target for label in here)}
        on_target = on_target if target else set[str]()
        shown = {face for row in people["candidates"] if row["person_id"] == person_id for face in row["faces"]}
        never = own.keys() & set(people["never_proposed"])
        assert (each["faces"], each["matched"], each["on_target"]) == (len(own), len(own), len(on_target))
        assert never == own.keys() - on_target - shown
        assert each["matched"] == len(on_target) + len(never) + len(own.keys() - on_target - never), person_id


def matched_one_to_one() -> dict[str, dict[str, list[str]]]:
    """What `check_the_sums` takes for `LIBRARY`, where each face of the file is the face here of its label."""
    found: dict[str, dict[str, list[str]]] = {}
    for label, (person, _) in LIBRARY.items():
        if person:
            found.setdefault(person, {})[label] = [label]
    return found


def known(report: dict[str, Any]) -> list[tuple[str, bool, int, int, int]]:
    names = ("person_id", "has_target", "faces", "matched", "on_target")
    return [tuple(each[name] for name in names) for each in report["people"]["known"]]


def test_a_graded_run_grades_each_candidate_once_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client, stub, export = scoring_world(tmp_path)
    before = state_rows(tmp_path / "cfg")
    sent: list[httpx2.Request] = []
    client.event_hooks = {"request": [sent.append]}

    assert run(client, tmp_path, export) == 0

    assert {r.url.path for r in sent if r.method != "GET"} == {"/api/replay/plan"}
    assert not [r for r in stub.requests if r.method != "GET"]
    assert state_rows(tmp_path / "cfg") == before
    report = report_of(tmp_path)
    assert (report["format"], report["mode"], report["seeds"], report["cap"]) == (1, "graded", None, 0.6)
    assert report["tool"]["api_version"] == API_VERSION
    assert rows(report) == FIRST_ROUND
    people = report["people"]
    assert people["counts"] == {"right": 2, "wrong": 5, "mixed": 3, "unknown": 4}
    assert {each["round"] for each in people["candidates"]} == {1}
    assert sorted(each["rank"] for each in people["candidates"] if each["person_id"] == "ann") == list(range(1, 8))
    assert people["never_proposed"] == ["a6"]
    assert known(report) == [("ann", True, 7, 7, 2), ("bo", True, 3, 3, 2)]
    assert people["faces"] == {"faces": 10, "matched": 10, "on_target": 4}
    check_the_sums(report, stub, matched_one_to_one())
    assert people["misplaced"] == [{"face_id": "a7", "person_id": "ann", "on": "bo"}]
    assert people["split"] == [{"person_id": "ann", "parts": 5}, {"person_id": "bo", "parts": 2}]
    assert report["turns"] == {
        "counts": {"right": 0, "wrong": 0, "missed": 0, "unknown": 0},
        "queue_empty": True,
        "photos": [],
    }
    output = capsys.readouterr().out
    assert "people: 2, faces: 10 in the export, 10 matched, 4 on their person" in output
    assert "candidates: 2 right, 5 wrong, 3 mixed, 4 unknown" in output
    assert "the Orientation queue is empty" in output
    assert "Ann" not in output


def test_an_accepted_run_merges_what_is_right_dismisses_what_is_wrong_and_leaves_the_rest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client, stub, export = scoring_world(tmp_path)
    sent: list[httpx2.Request] = []
    client.event_hooks = {"request": [sent.append]}

    assert run(client, tmp_path, export, "--live", "--seeds", seeds_file(tmp_path, "a1", "b1")) == 0

    report = report_of(tmp_path)
    assert report["mode"] == "accepted"
    assert report["seeds"] == {"placed": ["a1", "b1"], "not_placed": []}
    assert rows(report) == FIRST_ROUND
    assert {on(stub, each) for each in ("a1", "a2", "a3", "x1", "a5")} == {uid("here A")}
    for label in ("a4", "b3", "c1", "d1", "x2", "a6", "y1", "a7", "b1", "b2"):
        assert on(stub, label) == (None if LIBRARY[label][1] is None else uid(f"here {LIBRARY[label][1]}")), label
    writes = [r for r in sent if r.method != "GET" and r.url.path != "/api/replay/plan"]
    paths = [r.url.path for r in writes]
    assert paths == ["/api/merge", "/api/merge", *["/api/dismissals"] * 5, "/api/merge"]
    assert {r.headers["ImmichMerge-Client"] for r in writes} == {"replay"}
    merge = json.loads(writes[-1].content)
    assert (merge["anchor_id"], merge["person_ids"], merge["face_ids"]) == (
        uid("here A"),
        [uid("here R")],
        [uid("here a5")],
    )
    dismissed = [json.loads(r.content) for r in writes if r.url.path == "/api/dismissals"]
    assert sorted(each["kind"] for each in dismissed) == ["face", "face", "person", "person", "person"]
    assert report["people"]["never_proposed"] == ["a6"]
    assert known(report) == [("ann", True, 7, 7, 4), ("bo", True, 3, 3, 2)]
    check_the_sums(report, stub, matched_one_to_one())
    assert report["people"]["split"] == [{"person_id": "ann", "parts": 4}, {"person_id": "bo", "parts": 2}]
    assert "requests sent: 8" in capsys.readouterr().out


def test_an_answered_person_without_a_seed_keeps_the_plans_target_in_the_measures(tmp_path: Path) -> None:
    client, _, export = scoring_world(tmp_path)

    assert run(client, tmp_path, export, "--live", "--seeds", seeds_file(tmp_path, "a1")) == 0

    report = report_of(tmp_path)
    assert {each["person_id"] for each in report["people"]["candidates"]} == {"ann"}
    assert report["people"]["misplaced"] == [{"face_id": "a7", "person_id": "ann", "on": "bo"}]
    assert report["people"]["never_proposed"] == ["a6"]
    assert known(report) == [("ann", True, 7, 7, 4)]


def test_a_merged_candidate_that_is_proposed_again_stops_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client, _, export = scoring_world(tmp_path)
    first: dict[str, bytes] = {}

    def repeat_the_first_answer(response: httpx2.Response) -> None:
        if response.request.url.path == "/api/candidates":
            response.read()
            kept = first.setdefault(response.request.url.params["anchor"], response.content)
            response._content = kept  # pyright: ignore[reportPrivateUsage]  # httpx has no public way to set a body

    client.event_hooks = {"response": [repeat_the_first_answer]}

    assert run(client, tmp_path, export, "--live", "--seeds", seeds_file(tmp_path, "a1")) == 1

    assert "proposed again" in capsys.readouterr().err
    assert not (tmp_path / "report.json").exists()


def test_a_candidate_that_shows_only_after_a_merge_is_graded_in_its_own_round(tmp_path: Path) -> None:
    faces = {"a1": ("a1", "A", 0), "a2": ("a2", "R", 0), "a3": ("a3", "S", 0)}
    client, stub = world(tmp_path, {"A": None, "R": None, "S": None}, faces, far=[])
    export = document({"ann": ("Ann", False)}, {label: (label, "ann", 0) for label in faces})
    hidden = {uid("here S")}

    def hide_until_merged(response: httpx2.Response) -> None:
        if response.request.url.path == "/api/candidates" and on(stub, "a2") != uid("here A"):
            response.read()
            answer = response.json()
            answer["candidates"] = [each for each in answer["candidates"] if each["id"] not in hidden]
            response._content = json.dumps(answer).encode()  # pyright: ignore[reportPrivateUsage]  # no public setter

    client.event_hooks = {"response": [hide_until_merged]}

    assert run(client, tmp_path, export, "--live", "--seeds", seeds_file(tmp_path, "a1")) == 0

    report = report_of(tmp_path)
    assert [(each["faces"], each["round"]) for each in report["people"]["candidates"]] == [(["a2"], 1), (["a3"], 2)]
    assert {on(stub, label) for label in faces} == {uid("here A")}
    assert report["people"]["never_proposed"] == []
    assert report["people"]["split"] == []


def test_a_seed_that_cannot_be_placed_is_reported_and_two_on_one_person_are_parted(tmp_path: Path) -> None:
    faces = {"a1": ("a1", "Q", 0), "b1": ("b1", "Q", 0), "e1": ("e1", None, 0), "c1": ("c1", "C", 0)}
    client, stub = world(tmp_path, {"Q": None, "C": None}, faces, far=[])
    export = document(
        {"ann": ("Ann", False), "bo": ("Bo", False), "eve": ("Eve", False), "cy": (None, False)},
        {"a1": ("a1", "ann", 0), "b1": ("b1", "bo", 0), "e1": ("e1", "eve", 0), "c1": ("c1", "cy", 0)}
        | {"l1": ("l1", None, 0), "g1": ("g1", "ann", 0)},
        hidden=["ann"],
    )
    seeds = seeds_file(tmp_path, "a1", "b1", "e1", "c1", "l1", "a1", "g1")

    assert run(client, tmp_path, export, "--live", "--seeds", seeds) == 0

    report = report_of(tmp_path)
    assert report["seeds"] == {
        "placed": ["a1", "b1"],
        "not_placed": [
            {"face_id": "e1", "reason": "all_loose"},
            {"face_id": "c1", "reason": "not_an_answer"},
            {"face_id": "l1", "reason": "loose_in_file"},
            {"face_id": "g1", "reason": "photo_unmatched"},
        ],
    }
    assert stub.library is not None
    held = {label: stub.library.people[on(stub, label) or ""] for label in ("a1", "b1")}
    assert {label: (each.name, each.is_hidden) for label, each in held.items()} == {
        "a1": ("Ann", False),
        "b1": ("Bo", False),
    }
    assert on(stub, "e1") is None
    assert known(report) == [("ann", True, 2, 1, 1), ("bo", True, 1, 1, 1), ("eve", False, 1, 1, 0)]
    assert report["people"]["never_proposed"] == ["e1"]


@pytest.mark.parametrize(("other", "reason"), [(False, "no_face"), (True, "not_on_target")])
def test_a_seed_whose_face_the_full_export_gives_to_another_is_not_placed(
    tmp_path: Path, other: bool, reason: str
) -> None:
    faces: dict[str, tuple[str, str | None, float]] = {"a1": ("a1", "A", 0), "x": ("x", "B", 0), "a8": ("a8", "B", 0)}
    if other:
        faces["y"] = ("x", "Y", 0.2)
    client, stub = world(tmp_path, {"A": None, "B": None, "Y": None}, faces, far=[])
    export = document(
        {"ann": ("Ann", False), "bo": ("Bo", False)},
        {"a1": ("a1", "ann", 0), "a9": ("x", "ann", 0), "b1": ("x", "bo", 0.08), "a8": ("a8", "ann", 0)},
    )

    assert run(client, tmp_path, export, "--live", "--seeds", seeds_file(tmp_path, "a1", "b1")) == 0

    report = report_of(tmp_path)
    assert report["seeds"] == {"placed": ["a1"], "not_placed": [{"face_id": "b1", "reason": reason}]}
    assert {each["person_id"] for each in report["people"]["candidates"]} == {"ann"}
    assert {on(stub, "x"), on(stub, "a8")} == {uid("here A")}
    assert [(each["person_id"], each["has_target"]) for each in report["people"]["known"]] == [
        ("ann", True),
        ("bo", False),
    ]


@pytest.mark.parametrize("alone", [False, True])
def test_a_seed_never_moves_a_face_that_the_full_export_gives_to_another(tmp_path: Path, alone: bool) -> None:
    faces: dict[str, tuple[str, str | None, float]] = {"a1": ("a1", "A", 0), "x": ("x", "X", 0), "b2": ("b2", "B", 0)}
    client, stub = world(tmp_path, {"A": None, "B": None, "X": None}, faces, far=[])
    export = document(
        {"ann": ("Ann", False), "bo": ("Bo", False)},
        {"a1": ("a1", "ann", 0), "a9": ("x", "ann", 0), "b1": ("x", "bo", 0.08), "b2": ("b2", "bo", 0)},
    )
    seeds = seeds_file(tmp_path, *(["b1"] if alone else ["a1", "b2", "b1"]))
    sent: list[httpx2.Request] = []
    client.event_hooks = {"request": [sent.append]}

    assert run(client, tmp_path, export, "--live", "--seeds", seeds) == 0

    report = report_of(tmp_path)
    dropped = {"face_id": "b1", "reason": "no_face"}
    assert report["seeds"] == {"placed": [] if alone else ["a1", "b2"], "not_placed": [dropped]}
    moves = [r.content for r in sent if r.url.path in ("/api/merge", "/api/face-moves")]
    assert not [each for each in moves if uid("here B").encode() in each and uid("here X").encode() in each]
    if alone:
        assert not [r for r in stub.requests if r.method != "GET"]
        assert report["people"]["candidates"] == []
        assert known(report) == [("bo", False, 2, 1, 0)]
        assert on(stub, "x") == uid("here X")
    else:
        assert on(stub, "x") == uid("here A")


def test_placing_the_seeds_takes_no_returned_face_off_a_person(tmp_path: Path) -> None:
    faces = {"a1": ("a1", "A", 0), "a2": ("a2", "A", 0), "s": ("s", "A", 0)}
    client, stub = world(tmp_path, {"A": None}, faces, far=[])
    pair = {"person_id": "ann", "face_id": "s"}
    export = document(
        {"ann": ("Ann", False)},
        {"a1": ("a1", "ann", 0), "a2": ("a2", "ann", 0), "s": ("s", None, 0)},
        unassigned=[pair],
        not_same=[{"anchor_id": "ann", "kind": "face", "id": "s"}],
    )
    sent: list[httpx2.Request] = []
    client.event_hooks = {"request": [sent.append]}

    assert run(client, tmp_path, export, "--live", "--seeds", seeds_file(tmp_path, "a1", "s")) == 0

    not_placed = [{"face_id": "s", "reason": "loose_in_file"}]
    assert report_of(tmp_path)["seeds"] == {"placed": ["a1"], "not_placed": not_placed}
    assert "/api/face-moves" not in [r.url.path for r in sent]
    assert on(stub, "s") == uid("here A")


def test_a_face_matched_twice_is_proposed_where_a_candidate_showed_either(tmp_path: Path) -> None:
    faces = {"a0": ("a0", "A", 0), "a1": ("a1", "A", 0), "h1": ("two", "R", 0), "h2": ("copy", None, 0)}
    client, stub = world(tmp_path, {"A": None, "R": None}, faces, far=["h2"])
    stub.assets[uid("here copy")].sha1 = sha1("two")
    export = document(
        {"ann": ("Ann", False)}, {"a0": ("a0", "ann", 0), "a1": ("a1", "ann", 0), "a2": ("two", "ann", 0)}
    )

    assert run(client, tmp_path, export) == 0

    report = report_of(tmp_path)
    assert report["people"]["never_proposed"] == []
    check_the_sums(report, stub, {"ann": {"a0": ["a0"], "a1": ["a1"], "a2": ["h1", "h2"]}})


def test_a_person_without_a_target_has_every_matched_face_never_proposed(tmp_path: Path) -> None:
    client, _ = world(tmp_path, {"C": "Carol"}, {"a1": ("a1", None, 0), "b1": ("b1", "C", 0)})
    export = document(
        {"ann": ("Ann", False), "bo": ("Bo", False)},
        {"a1": ("a1", "ann", 0), "b1": ("b1", "bo", 0), "b2": ("gone", "bo", 0)},
    )

    assert run(client, tmp_path, export) == 0

    report = report_of(tmp_path)
    assert known(report) == [("ann", False, 1, 1, 0), ("bo", False, 2, 1, 0)]
    assert report["people"]["never_proposed"] == ["a1", "b1"]
    assert report["people"]["candidates"] == []


@pytest.mark.parametrize("hidden", [False, True])
def test_the_accepted_mode_writes_nothing_where_a_person_has_a_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], hidden: bool
) -> None:
    client, stub = world(tmp_path, {"A": None, "C": None}, {"a1": ("a1", "A", 0), "c1": ("c1", "C", 0)})
    assert stub.library is not None
    stub.library.people[uid("here C")].name = "Carol"
    stub.library.people[uid("here C")].is_hidden = hidden
    export = document({"ann": ("Ann", False)}, {"a1": ("a1", "ann", 0)})

    assert run(client, tmp_path, export, "--live", "--seeds", seeds_file(tmp_path, "a1")) == 1

    captured = capsys.readouterr()
    assert "only for a fresh test library" in captured.err
    assert "requests sent: 0" in captured.out
    assert not [r for r in stub.requests if r.method != "GET"]
    assert not (tmp_path / "report.json").exists()


@pytest.mark.parametrize(("path", "nth"), [("/api/merge", 1), ("/api/dismissals", 1), ("/api/merge", 3)])
def test_an_interrupt_names_this_script(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], path: str, nth: int
) -> None:
    client, _, export = scoring_world(tmp_path)
    posted: list[str] = []

    def interrupt_one(request: httpx2.Request) -> None:
        if request.url.path == path:
            posted.append(path)
            if len(posted) == nth:
                raise KeyboardInterrupt

    client.event_hooks = {"request": [interrupt_one]}

    with pytest.raises(KeyboardInterrupt):
        run(client, tmp_path, export, "--live", "--seeds", seeds_file(tmp_path, "a1", "b1"))

    printed = capsys.readouterr().err
    assert f"replay_score: the tool may have acted on POST {path}" in printed
    assert "replay: " not in printed


@pytest.mark.parametrize("turned", [True, False])
def test_a_group_of_photos_with_one_answered_and_one_not_has_no_answer(tmp_path: Path, turned: bool) -> None:
    client, _ = world(tmp_path, {}, {"f": ("f", None, 0)}, photos=["one"])
    export = document(
        {}, {}, photos=["one", "two"], edits={"one": ROTATE, "two": ROTATE} if not turned else {"one": ROTATE}
    )
    export["photos"][1]["sha1"] = export["photos"][0]["sha1"]

    assert run(client, tmp_path, export) == 0

    rows_ = report_of(tmp_path)["turns"]["photos"]
    assert [(each["answer"], each["outcome"]) for each in rows_] == ([] if turned else [(90, "missed")])


def test_the_turns_of_the_queue_are_graded_and_no_scan_is_started(tmp_path: Path) -> None:
    names = ["right", "wrong", "upright", "missed", "unknown", "unclear", "cropped", "edited", "quiet"]
    client, stub = world(tmp_path, {}, {"f": ("f", None, 0)}, photos=names)
    stub.assets[uid("here edited")].edits = [dict(ROTATE[0])]
    assert stub.library is not None
    stub.library.asset_edits[uid("here edited")] = AssetEdit.rotated(90, 1000, 800)
    crop = [{"action": "crop", "parameters": {"x": 0, "y": 0, "width": 500, "height": 400}}]
    said = {"upright": "upright", "unclear": "unclear"}
    export = document(
        {},
        {},
        photos=names,
        edits={"right": ROTATE, "wrong": HALF, "missed": ROTATE, "cropped": crop, "edited": ROTATE},
        dismissed_turns=[
            {"asset_id": name, "answer": answer, "proposed_turn": 90, "edits_fingerprint": UNTURNED}
            for name, answer in said.items()
        ],
    )
    ok(client, "POST", "/api/refresh", json={})
    user = user_state(tmp_path / "cfg")
    proposed = ["right", "wrong", "upright", "unknown", "unclear", "cropped", "edited"]
    proposals = [state.Proposal(uid(f"here {name}"), "import", None, 90, 0.5) for name in proposed]
    state.add_suspects(user, proposals, set(), state.change_mark(user))

    assert run(client, tmp_path, export, "--cap", "0.3") == 0

    assert report_of(tmp_path)["cap"] == 0.3
    turns = report_of(tmp_path)["turns"]
    assert turns["counts"] == {"right": 1, "wrong": 2, "missed": 1, "unknown": 3}
    assert not turns["queue_empty"]
    assert {each["asset_id"]: (each["proposed"], each["answer"], each["outcome"]) for each in turns["photos"]} == {
        "right": (90, 90, "right"),
        "wrong": (90, 180, "wrong"),
        "upright": (90, "upright", "wrong"),
        "missed": (None, 90, "missed"),
        "unknown": (90, None, "unknown"),
        "unclear": (90, None, "unknown"),
        "cropped": (90, None, "unknown"),
    }
    assert not [r for r in stub.requests if r.method != "GET"]


def test_a_run_that_stops_says_what_it_sent_and_writes_no_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client, stub, export = scoring_world(tmp_path)
    stub.merge_fail_ids = {uid("here R")}

    assert run(client, tmp_path, export, "--live", "--seeds", seeds_file(tmp_path, "a1", "b1")) == 1

    captured = capsys.readouterr()
    assert "replay_score: stopped: run " in captured.err
    assert "requests sent: 8" in captured.out
    assert not (tmp_path / "report.json").exists()


@pytest.mark.parametrize(
    ("seeds", "message"), [(["a1", "nobody"], "line 2 is not a face of the export"), ([], "it names no face")]
)
def test_a_seeds_file_that_is_not_one_is_refused_before_anything_is_sent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], seeds: list[str], message: str
) -> None:
    client, stub, export = scoring_world(tmp_path)

    assert run(client, tmp_path, export, "--live", "--seeds", seeds_file(tmp_path, *seeds)) == 1

    assert message in capsys.readouterr().err
    assert not [r for r in stub.requests if r.method != "GET"]


def test_a_file_of_another_format_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    client, _, export = scoring_world(tmp_path)

    assert run(client, tmp_path, {**export, "format": 2}) == 1

    assert "not an export this script reads" in capsys.readouterr().err


@pytest.mark.parametrize("extra", [["--live"], ["--seeds", "seeds.txt"]])
def test_live_and_seeds_go_together(tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: list[str]) -> None:
    client, stub, export = scoring_world(tmp_path)

    with pytest.raises(SystemExit) as ended:
        run(client, tmp_path, export, *extra)

    assert ended.value.code == 2
    assert "--live and --seeds go together" in capsys.readouterr().err
    assert not [r for r in stub.requests if r.method != "GET"]


def test_help_says_live_is_for_a_fresh_test_library_and_an_unknown_argument_is_refused() -> None:
    shown = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, check=False)
    assert shown.returncode == 0
    assert "for a fresh test library only" in shown.stdout
    refused = subprocess.run([sys.executable, str(SCRIPT), "--nope"], capture_output=True, text=True, check=False)
    assert refused.returncode == 2
