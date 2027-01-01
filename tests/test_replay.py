"""`POST /api/replay/plan`, over HTTP against the stub: the plan of one library's export, sent to another."""

import random
import sqlite3
import uuid
from collections.abc import Collection, Mapping, Sequence, Set
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from stub_immich import KeyRecord, Library, StubAsset, StubImmich
from support import KEY, run_end, user_state
from synthetic import Corpus
from synthetic_images import render_scene
from test_orientation_api import make_client

from immich_merge import replay, state
from immich_merge.face_store import AssetEdit, AssetRecord, AssignmentSnapshot, FaceSnapshot, PersonRecord
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.orientation import turned_edits
from immich_merge.workbench import Workbench

REPLAY = {"ImmichMerge-Client": "replay"}
ROTATE = [{"action": "rotate", "parameters": {"angle": 90}}]
HALF = [{"action": "rotate", "parameters": {"angle": 180}}]
MIRRORS = [{"action": "mirror", "parameters": {"axis": axis}} for axis in ("horizontal", "vertical")]
CROP = [{"action": "crop", "parameters": {"x": 0, "y": 0, "width": 500, "height": 400}}]
UNTURNED = edits_fingerprint([])
SIZE = (1000, 800)


def app(tmp_path: Path, stub: StubImmich) -> TestClient:
    stub.keys[KEY] = KeyRecord(["all"], admin=False)
    workbench = Workbench(stub.face_source())
    workbench.load()
    client = make_client(tmp_path, stub, workbench)
    assert client.put("/api/settings", json={"dry_run": False}).status_code == 200
    return client


def ok(client: TestClient, method: str, path: str, **kwargs: Any) -> Any:
    response = client.request(method, path, **kwargs)
    assert response.is_success, (method, path, response.text)
    return response.json()


def plan_of(client: TestClient, export: Mapping[str, Any], **tables: Mapping[str, str]) -> dict[str, Any]:
    plan: dict[str, Any] = ok(client, "POST", "/api/replay/plan", json={"export": export, **tables})
    return plan


def send(client: TestClient, plan: Mapping[str, Any]) -> None:
    for request in plan["requests"]:
        answer = ok(client, "POST", request["path"], json=request["body"], headers=REPLAY)
        if request["run"]:
            done = run_end(partial(ok, client, "GET", f"/api/merge/{answer['run_id']}"))
            assert done["outcome"] == "completed", done


def replay_all(client: TestClient, export: Mapping[str, Any], **tables: Mapping[str, str]) -> list[dict[str, Any]]:
    """Plan and send until a plan holds no request, and return every plan, the last one among them."""
    plans: list[dict[str, Any]] = []
    for _ in range(10):
        plan = plan_of(client, export, **tables)
        plans.append(plan)
        if not plan["requests"]:
            assert plan["waiting"] == 0
            return plans
        send(client, plan)
    pytest.fail(f"the plans never ran out of requests: {plans[-1]['requests']}")


def listed(plan: Mapping[str, Any]) -> dict[tuple[str, str], list[list[str]]]:
    return {(each["kind"], each["reason"]): each["ids"] for each in plan["unmatched"]}


def state_rows(config_dir: Path) -> list[str]:
    with closing(sqlite3.connect(config_dir / "state.db")) as conn:
        return list(conn.iterdump())


# The same photos in two libraries, with other ids and another grouping of the faces.


def _other_id(value: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_OID, value))


def _library_stub(corpus: Corpus, sha1_offset: int = 0) -> StubImmich:
    stub = StubImmich(library=Library.from_corpus(corpus))
    picture = render_scene(1, 40, 30)
    for number, asset in enumerate(corpus.faces.assets):
        row = int(np.flatnonzero(corpus.faces.face_asset == number)[0])
        width, height = corpus.faces.image_sizes[row].tolist()
        sha1 = f"{number + sha1_offset:040x}"
        stub.assets[asset.id] = StubAsset(size=(width, height), sha1=sha1, picture=picture)
    return stub


def _regrouped(corpus: Corpus, grouping: Mapping[str, str | None], seed: int = 1) -> Corpus:
    """The corpus with new ids, its faces grouped as Immich might have grouped them on a fresh import.

    `grouping` is each face's person in the first library. Each person's faces go to a few unnamed people.
    A tenth of the faces are loose, and some of those people also take faces of a second person.
    """
    rng = random.Random(seed)
    face_person: dict[str, str | None] = {}
    by_person: dict[str, list[str]] = {}
    for face_id, person_id in grouping.items():
        face_person[_other_id(face_id)] = None
        if person_id is not None:
            by_person.setdefault(person_id, []).append(_other_id(face_id))
    groups: list[str] = []
    for number, (_, faces) in enumerate(sorted(by_person.items())):
        parts = [_other_id(f"group {number} {part}") for part in range(1 + len(faces) // 4)]
        for position, face_id in enumerate(faces):
            if position and rng.random() < 0.1:
                continue
            # Every third person leaks a few faces into the group before it, which then holds two people's.
            leak = groups and number % 3 == 0 and position % len(parts) == 1
            face_person[face_id] = groups[-1] if leak else parts[position % len(parts)]
        groups.extend(parts)
    people = [PersonRecord(each, None, False) for each in groups if each in face_person.values()]
    snapshot = corpus.faces
    return replace(
        corpus,
        faces=replace(
            snapshot,
            face_ids=[_other_id(each) for each in snapshot.face_ids],
            assets=[AssetRecord(_other_id(each.id), each.local_datetime) for each in snapshot.assets],
        ),
        assignments=AssignmentSnapshot(people, face_person),
    )


@dataclass
class Pair:
    """Two libraries of the same photos: one answered in and exported, and one to replay the export into."""

    export: dict[str, Any]
    client: TestClient
    stub: StubImmich
    config_dir: Path
    face: dict[str, str]
    """The face of the second library that each face of the first is."""
    asset: dict[str, str]
    not_same: tuple[str, str]
    confirmed: tuple[str, str]
    turned: str
    dismissed: str
    not_same_face: str
    """The loose face of the first library that was marked not the same as the anchor of `not_same`."""


def _answer(
    client: TestClient, stub: StubImmich, corpus: Corpus
) -> tuple[tuple[str, str], tuple[str, str], str, str, str]:
    """A merge, a name and hide, an unnamed person put together, a face move, and each kind of answer."""
    assert stub.library is not None
    library = stub.library
    faces_of: dict[str, list[str]] = {}
    for face_id, person_id in library.face_person.items():
        if person_id is not None:
            faces_of.setdefault(person_id, []).append(face_id)
    named = sorted((p for p, person in library.people.items() if person.name), key=lambda p: -len(faces_of[p]))
    unnamed = sorted((p for p in faces_of if not library.people[p].name), key=lambda p: (-len(faces_of[p]), p))
    loose = sorted(face for face, person in library.face_person.items() if person is None)

    def run(path: str, body: dict[str, Any]) -> None:
        send(client, {"requests": [{"path": path, "body": body, "run": True}]})

    run("/api/merge", {"anchor_id": named[0], "person_ids": unnamed[:2], "face_ids": loose[:3]})
    run("/api/merge", {"anchor_id": named[1], "hide": True})
    run("/api/merge", {"anchor_id": unnamed[2], "person_ids": unnamed[3:5]})
    run("/api/face-moves", {"person_id": named[2], "face_ids": faces_of[named[2]][:2], "target_id": unnamed[5]})

    dismissal = (named[0], named[3])
    ok(client, "POST", "/api/dismissals", json={"anchor_id": named[0], "kind": "person", "id": named[3]})
    ok(client, "POST", "/api/dismissals", json={"anchor_id": named[0], "kind": "face", "id": loose[3]})
    confirmation = (named[3], faces_of[named[3]][0])
    ok(client, "POST", "/api/confirmations", json={"person_id": confirmation[0], "face_ids": [confirmation[1]]})

    turned, dismissed = corpus.faces.assets[0].id, corpus.faces.assets[1].id
    for asset_id in (turned, dismissed):
        ok(client, "POST", "/api/orientation/flags", json={"asset_id": asset_id})
    turn = {"asset_id": turned, "turn": 90, "edits_fingerprint": UNTURNED}
    ok(client, "POST", "/api/orientation/turns", json=turn)
    run("/api/orientation/apply", {"items": [turn]})
    ok(
        client,
        "POST",
        "/api/orientation/dismiss",
        json={"items": [{"asset_id": dismissed, "edits_fingerprint": UNTURNED}], "answer": "unclear"},
    )
    return dismissal, confirmation, turned, dismissed, loose[3]


def build_pair(tmp_path: Path, corpus: Corpus) -> Pair:
    first = _library_stub(corpus)
    source = app(tmp_path / "first", first)
    not_same, confirmed, turned, dismissed, not_same_face = _answer(source, first, corpus)
    export = ok(source, "GET", "/api/export")
    assert first.library is not None
    second = _library_stub(_regrouped(corpus, first.library.face_person))
    return Pair(
        export,
        app(tmp_path / "second", second),
        second,
        tmp_path / "second" / "cfg",
        {each: _other_id(each) for each in corpus.faces.face_ids},
        {each.id: _other_id(each.id) for each in corpus.faces.assets},
        not_same,
        confirmed,
        turned,
        dismissed,
        not_same_face,
    )


@pytest.fixture
def pair(tmp_path: Path, corpus: Corpus) -> Pair:
    return build_pair(tmp_path, corpus)


def check_replayed(pair: Pair, skipped_faces: Set[str] = frozenset()) -> None:
    """Each answered person of the export is one person of the second library, with its faces, name, and hiding."""
    library = pair.stub.library
    assert library is not None
    people = {each["person_id"]: each for each in pair.export["people"]}
    answers = {each for each, person in people.items() if person["name"] or person["assembled"]}
    target: dict[str, str] = {}
    for face in pair.export["faces"]:
        person_id = face["person_id"]
        if person_id not in answers or face["face_id"] in skipped_faces:
            continue
        here = library.face_person[pair.face[face["face_id"]]]
        assert here is not None
        assert target.setdefault(person_id, here) == here
    assert set(target) == answers
    assert len(set(target.values())) == len(target)
    for person_id, here in target.items():
        person = library.people[here]
        assert (person.name, person.is_hidden) == (people[person_id]["name"], people[person_id]["is_hidden"])
    anchor, other = (target[each] for each in pair.not_same)
    stored = ok(pair.client, "GET", "/api/candidates", params={"anchor": anchor})["dismissed"]
    assert {"kind": "person", "id": other} in stored
    person_id, face_id = pair.confirmed
    faces = ok(
        pair.client,
        "GET",
        f"/api/people/{target[person_id]}/outliers",
        params={"confirmed": True, "limit": 500},
    )
    assert [each["confirmed"] for each in faces["faces"] if each["id"] == pair.face[face_id]] == [True]


def test_the_plans_of_an_export_bring_another_library_to_its_answers(pair: Pair) -> None:
    before = state_rows(pair.config_dir)
    assert pair.stub.library is not None
    started = dict(pair.stub.library.face_person)
    first = plan_of(pair.client, pair.export)
    assert state_rows(pair.config_dir) == before
    assert not [r for r in pair.stub.requests if r.method != "GET"]

    plans = replay_all(pair.client, pair.export)

    assert len(plans) > 2
    paths = {request["path"] for plan in plans for request in plan["requests"]}
    assert paths == {
        "/api/orientation/flags",
        "/api/orientation/turns",
        "/api/orientation/dismiss",
        "/api/orientation/apply",
        "/api/merge",
        "/api/face-moves",
        "/api/dismissals",
        "/api/confirmations",
    }
    assert first["waiting"] > 0
    check_replayed(pair)
    assert pair.stub.assets[pair.asset[pair.turned]].edits[0]["parameters"] == {"angle": 90}
    record = ok(pair.client, "GET", "/api/decisions", params={"limit": 1000})["decisions"]
    assert [each["client"] for each in record if each["action"] == "dismiss"] == ["replay"]
    again = plan_of(pair.client, pair.export)
    assert again["requests"] == [] and again["waiting"] == 0
    assert again["unmatched"] == plans[-1]["unmatched"]
    people = {each["person_id"]: each for each in pair.export["people"]}
    for face in pair.export["faces"]:
        person = people.get(face["person_id"])
        if person is None or not (person["name"] or person["assembled"]):
            here = pair.face[face["face_id"]]
            assert pair.stub.library.face_person[here] == started[here], face
    # The face marked not the same stands for no face here where Immich put its face on a person.
    held = pair.stub.library.face_person[pair.face[pair.not_same_face]] is not None
    unreachable = {("not_same", "no_target"): [[pair.not_same[0], pair.not_same_face]]} if held else {}
    assert listed(again) == unreachable


def test_the_key_tables_match_photos_whose_checksums_differ_and_a_missing_one_is_listed(
    tmp_path: Path, corpus: Corpus, pair: Pair
) -> None:
    library = pair.stub.library
    assert library is not None
    for number, asset in enumerate(corpus.faces.assets):
        pair.stub.assets[pair.asset[asset.id]].sha1 = f"{number + 10_000:040x}"
    keys = range(len(corpus.faces.assets))
    export_keys = {f"{number:040X}": f"key {number}" for number in keys}
    import_keys = {f"{number + 10_000:040x}": f"key {number}" for number in keys}
    without = plan_of(pair.client, pair.export)
    assert without["matched"] == {"photos": 0, "faces": 0, "people": 0}
    assert without["requests"] == []
    kept = {pair.confirmed[1]}
    missing = next(
        each["asset_id"]
        for each in pair.export["faces"]
        if each["asset_id"] not in (pair.turned, pair.dismissed)
        and each["face_id"] not in kept
        and not kept & {other["face_id"] for other in pair.export["faces"] if other["asset_id"] == each["asset_id"]}
    )
    del pair.stub.assets[pair.asset[missing]]

    plans = replay_all(pair.client, pair.export, export_keys=export_keys, import_keys=import_keys)

    assert listed(plans[-1])[("photo", "not_in_library")] == [[missing]]
    lost = {each["face_id"] for each in pair.export["faces"] if each["asset_id"] == missing}
    assert [[face] for face in sorted(lost)] == listed(plans[-1])[("face", "photo_unmatched")]
    check_replayed(pair, lost)


# Small libraries built by hand, with the file beside them.


def uid(label: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, label))


def box(slot: float) -> list[int]:
    return [round(100 * slot), 100, round(100 * slot) + 80, 180]


def sha1(photo: str) -> str:
    return uuid.uuid5(uuid.NAMESPACE_URL, photo).hex + "00000000"


Faces = Mapping[str, tuple[str, str | None, float]]
"""Each face by label: its photo, its person, and which of the photo's places it sits in."""


def world(
    tmp_path: Path,
    people: Mapping[str, str | None],
    faces: Faces,
    photos: Sequence[str] = (),
    far: Collection[str] | None = None,
) -> tuple[TestClient, StubImmich]:
    """A library of those people and faces, every photo 1000 by 800.

    With `far`, every face is close to every other but those of `far`, which are close to none of the rest.
    """
    labels = list(faces)
    names = sorted({photo for photo, _, _ in faces.values()} | set(photos))
    records = [AssetRecord(uid(f"here {name}"), datetime(2024, 1, 1)) for name in names]
    embeddings = np.random.default_rng(0).standard_normal((len(labels), 8), dtype=np.float32)
    if far is not None:
        sides = np.array([-1.0 if label in far else 1.0 for label in labels], dtype=np.float32)
        embeddings = embeddings * 0.05 + sides[:, None]
    embeddings /= np.linalg.norm(embeddings, axis=1, keepdims=True)
    snapshot = FaceSnapshot(
        face_ids=[uid(f"here {label}") for label in labels],
        embeddings=embeddings,
        face_asset=np.array([names.index(faces[label][0]) for label in labels], dtype=np.int32),
        boxes=np.array([box(faces[label][2]) for label in labels], dtype=np.int32),
        image_sizes=np.array([SIZE] * len(labels), dtype=np.int32),
        assets=records,
    )
    assignments = AssignmentSnapshot(
        [PersonRecord(uid(f"here {label}"), name, False) for label, name in people.items()],
        {
            uid(f"here {label}"): None if person is None else uid(f"here {person}")
            for label, (_, person, _) in faces.items()
        },
    )
    corpus = Corpus(snapshot, assignments, np.zeros(len(labels), dtype=np.int32), (), (), {})
    stub = StubImmich(library=Library.from_corpus(corpus))
    picture = render_scene(1, 40, 30)
    for name in names:
        stub.assets[uid(f"here {name}")] = StubAsset(size=SIZE, sha1=sha1(name), picture=picture)
    return app(tmp_path, stub), stub


def document(
    people: Mapping[str, tuple[str | None, bool]],
    faces: Faces,
    *,
    photos: Sequence[str] = (),
    hidden: Sequence[str] = (),
    edits: Mapping[str, list[dict[str, Any]]] | None = None,
    **lists: list[dict[str, Any]],
) -> dict[str, Any]:
    """An export of another library. A person is its name and whether it is assembled, and ids are the labels."""
    names = sorted({photo for photo, _, _ in faces.values()} | set(photos) | set(edits or {}))
    empty: dict[str, list[dict[str, Any]]] = {
        key: [] for key in ("not_same", "confirmed", "unassigned", "dismissed_turns", "accepted_turns", "duplicates")
    }
    return {
        "format": 1,
        "photos": [
            {
                "asset_id": name,
                "sha1": sha1(name),
                "exif_orientation": 1,
                "original_width": SIZE[0],
                "original_height": SIZE[1],
                "edits": (edits or {}).get(name, []),
            }
            for name in names
        ],
        "people": [
            {"person_id": label, "name": name, "is_hidden": label in hidden, "assembled": assembled}
            for label, (name, assembled) in people.items()
        ],
        "faces": [
            {
                "face_id": label,
                "asset_id": photo,
                "person_id": person,
                "box": box(slot),
                "image_width": SIZE[0],
                "image_height": SIZE[1],
                "box_edited": False,
            }
            for label, (photo, person, slot) in faces.items()
        ],
        **empty,
        **lists,
    }


def merge(anchor: str, people: Sequence[str] = (), faces: Sequence[str] = (), **update: Any) -> dict[str, Any]:
    body = {
        "anchor_id": uid(f"here {anchor}"),
        "person_ids": sorted(uid(f"here {each}") for each in people),
        "face_ids": sorted(uid(f"here {each}") for each in faces),
        **update,
    }
    return {"step": "people", "path": "/api/merge", "body": body, "run": True}


def move(source: str, faces: Sequence[str], **to: Any) -> dict[str, Any]:
    body = {"person_id": uid(f"here {source}"), "face_ids": sorted(uid(f"here {each}") for each in faces), **to}
    return {"step": "people", "path": "/api/face-moves", "body": body, "run": True}


def on(stub: StubImmich, face: str) -> str | None:
    assert stub.library is not None
    return stub.library.face_person[uid(f"here {face}")]


def test_two_answers_on_one_person_leave_it_to_the_one_with_more_faces(tmp_path: Path) -> None:
    faces = {f"f{n}": (f"photo {n}", "Q", 0) for n in range(5)}
    client, stub = world(tmp_path, {"Q": None}, faces)
    export = document(
        {"small": ("Bo", False), "big": ("Ann", False)},
        {label: (photo, "big" if n < 3 else "small", 0) for n, (label, (photo, _, _)) in enumerate(faces.items())},
    )

    plan = plan_of(client, export)

    assert plan["requests"] == [move("Q", ["f3", "f4"], new_person={"name": "Bo"}), merge("Q", name="Ann")]
    assert [(each["person_id"], each["target_id"]) for each in plan["people"]] == [
        ("big", uid("here Q")),
        ("small", None),
    ]
    assert plan["people"][0]["extra"] == 2
    replay_all(client, export)
    assert stub.library is not None
    names = {stub.library.people[on(stub, label) or ""].name for label in ("f3", "f4")}
    assert names == {"Bo"}
    assert on(stub, "f0") == uid("here Q")


def test_a_person_holding_two_answers_keeps_the_largest_part_for_the_next_plan(tmp_path: Path) -> None:
    faces = {f"a{n}": (f"a{n}", "A", 0) for n in range(4)} | {f"b{n}": (f"b{n}", "B", 0) for n in range(4)}
    faces |= {f"q{n}": (f"q{n}", "Q", 0) for n in range(5)}
    client, stub = world(tmp_path, {"A": None, "B": None, "Q": None}, faces)
    of = {label: "first" if label[0] == "a" else "second" if label[0] == "b" else None for label in faces}
    of |= {"q0": "first", "q1": "first", "q2": "first", "q3": "second", "q4": "second"}
    export = document(
        {"first": ("Ann", False), "second": ("Bo", False)},
        {label: (photo, of[label], 0) for label, (photo, _, _) in faces.items()},
    )

    plan = plan_of(client, export)

    assert move("Q", ["q3", "q4"], target_id=uid("here B")) in plan["requests"]
    assert [each["body"]["person_id"] for each in plan["requests"] if each["path"] == "/api/face-moves"] == [
        uid("here Q")
    ]
    assert plan["waiting"] == 3
    plans = replay_all(client, export)
    assert merge("A", people=["Q"]) in plans[1]["requests"]
    assert {on(stub, f"q{n}") for n in (0, 1, 2)} == {uid("here A")}


def test_a_move_is_split_where_it_holds_more_faces_than_one_request_takes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(replay, "MAX_FACES", 2)
    faces = {f"a{n}": (f"a{n}", "A", 0) for n in range(6)} | {f"q{n}": (f"q{n}", "Q", 0) for n in range(4)}
    client, _ = world(tmp_path, {"A": "Ann", "Q": None}, faces)
    export = document(
        {"first": ("Ann", False)},
        {label: (photo, None if label == "q3" else "first", 0) for label, (photo, _, _) in faces.items()},
    )
    plan = plan_of(client, export)
    assert [len(each["body"]["face_ids"]) for each in plan["requests"]] == [2, 1]


def mixed(tmp_path: Path) -> tuple[TestClient, dict[str, Any]]:
    """A library and a file that between them meet every reason and each way of asking."""
    here = {
        "t1": ("p1", "T", 0),
        "t2": ("p2", "T", 0),
        "q1": ("p3", "Q", 0),
        "o1": ("p4", "O", 0),
        "o2": ("p5", "O", 0),
        "n1": ("p6", "N", 0),
        "n2": ("p7", "N", 0),
        "l1": ("p8", None, 0),
        "l2": ("p9", None, 0),
        "m1": ("p10", "M", 0),
        "c1": ("copy1", "C", 0),
        "s1": ("p11", "S", 0),
    }
    photos = ["half", "mirrors", "edited", "cropped", "video", "dismissed", "plain", "group", "other", "said", "asked"]
    photos += ["still", "judged", "both"]
    in_file = [*photos, "p2"]
    people = {"T": None, "Q": "Quin", "O": "Olaf", "N": None, "M": None, "C": None, "S": None}
    client, stub = world(tmp_path, people, here, photos)
    stub.assets[uid("here edited")].edits = list(HALF)
    stub.assets[uid("here video")].kind = "VIDEO"
    stub.assets[uid("here still")].kind = "VIDEO"
    for name, answer in (("dismissed", "upright"), ("said", "unclear"), ("judged", "unclear")):
        ok(client, "POST", "/api/orientation/flags", json={"asset_id": uid(f"here {name}")})
        item = {"asset_id": uid(f"here {name}"), "edits_fingerprint": UNTURNED}
        ok(client, "POST", "/api/orientation/dismiss", json={"items": [item], "answer": answer})

    file = {
        "ann1": ("p1", "ann", 0),
        "ann2": ("p3", "ann", 0),
        "ann3": ("p8", "ann", 0),
        "olaf1": ("p4", "olga", 0),
        "olaf2": ("p5", "olga", 0),
        "nameless": ("p6", "u", 0),
        "u1": ("p7", "u", 0),
        "lee1": ("p9", "lee", 0),
        "far": ("p10", "mo", 5),
        "lost": ("nowhere", "mo", 0),
        "copy a": ("twin a", "cass", 0),
        "copy b": ("twin b", "dan", 0),
        "s1": ("p11", "sam", 0),
    }
    export = document(
        {
            "ann": ("Ann", False),
            "olga": ("Olga", False),
            "u": (None, False),
            "lee": ("Lee", False),
            "mo": ("Mo", False),
            "cass": ("Cass", False),
            "dan": ("Dan", False),
            "sam": ("Sam", False),
        },
        file,
        photos=in_file,
        hidden=["sam"],
        edits={
            "half": HALF,
            "mirrors": MIRRORS,
            "edited": ROTATE,
            "cropped": CROP,
            "video": ROTATE,
            "dismissed": ROTATE,
            "plain": [],
            "group": ROTATE,
        },
        accepted_turns=[
            {"asset_id": "asked", "turn": 90, "edits_fingerprint": UNTURNED},
            {"asset_id": "plain", "turn": 90, "edits_fingerprint": "before"},
            {"asset_id": "absent", "turn": 90, "edits_fingerprint": UNTURNED},
        ],
        dismissed_turns=[
            {"asset_id": "other", "answer": "upright", "edits_fingerprint": "before"},
            {"asset_id": "said", "answer": "unclear", "edits_fingerprint": UNTURNED},
            {"asset_id": "plain", "answer": None, "edits_fingerprint": None},
            {"asset_id": "nowhere", "answer": "upright", "edits_fingerprint": UNTURNED},
            {"asset_id": "still", "answer": "upright", "edits_fingerprint": UNTURNED},
            {"asset_id": "judged", "answer": "upright", "edits_fingerprint": UNTURNED},
            {"asset_id": "group", "answer": "upright", "edits_fingerprint": UNTURNED},
            {"asset_id": "both", "answer": "upright", "edits_fingerprint": UNTURNED},
            {"asset_id": "both copy", "answer": "unclear", "edits_fingerprint": UNTURNED},
        ],
        not_same=[
            {"anchor_id": "olga", "kind": "face", "id": "lee1"},
            {"anchor_id": "u", "kind": "person", "id": "u"},
            {"anchor_id": "lee", "kind": "person", "id": "ann"},
            {"anchor_id": "ann", "kind": "person", "id": "u"},
        ],
        confirmed=[{"person_id": "ann", "face_id": "ann1"}, {"person_id": "lee", "face_id": "lee1"}],
        duplicates=[{"first": "half", "second": "plain", "answer": "same"}],
    )
    for photo in export["photos"]:
        if photo["asset_id"] == "group":
            export["photos"].append({**photo, "asset_id": "group copy", "edits": []})
            break
    both = next(each for each in export["photos"] if each["asset_id"] == "both")
    export["photos"].append({**both, "asset_id": "both copy"})
    for photo in export["photos"]:
        if photo["asset_id"] == "both copy":
            photo["sha1"] = sha1("both")
        if photo["asset_id"].startswith("twin"):
            photo["sha1"] = sha1("copy1")
        if photo["asset_id"] == "group copy":
            photo["sha1"] = sha1("group")
    export["photos"].append({**export["photos"][0], "asset_id": "external", "sha1": None})
    export["faces"].append(
        {
            **export["faces"][0],
            "face_id": "flat",
            "asset_id": "p2",
            "person_id": None,
            "image_width": 0,
        }
    )
    return client, export


def test_everything_of_a_mixed_file_is_asked_for_or_listed_with_its_reason(tmp_path: Path) -> None:
    client, export = mixed(tmp_path)

    plan = plan_of(client, export)

    assert listed(plan) == {
        ("accepted_turn", "edits_differ"): [["plain"]],
        ("accepted_turn", "photo_unmatched"): [["absent"]],
        ("confirmed", "no_target"): [["lee", "lee1"]],
        ("dismissed_turn", "answer_unknown"): [["plain"]],
        ("dismissed_turn", "cannot_turn"): [["still"]],
        ("dismissed_turn", "conflicting_answers"): [["both"], ["both copy"]],
        ("dismissed_turn", "conflicting_edits"): [["group"]],
        ("dismissed_turn", "dismissed_here"): [["judged"]],
        ("dismissed_turn", "edits_differ"): [["other"]],
        ("dismissed_turn", "photo_unmatched"): [["nowhere"]],
        ("duplicate", "not_supported"): [["half", "plain"]],
        ("face", "conflicting_people"): [["copy a"], ["copy b"]],
        ("face", "named_otherwise"): [["ann2"]],
        ("face", "no_face"): [["far"]],
        ("face", "photo_unmatched"): [["lost"]],
        ("face", "unplaceable_box"): [["flat"]],
        ("not_same", "no_target"): [["olga", "lee1"]],
        ("not_same", "same_person"): [["u", "u"]],
        ("person", "all_loose"): [["lee"]],
        ("person", "named_otherwise"): [["olga"]],
        ("person", "no_matched_face"): [["cass"], ["dan"], ["mo"]],
        ("photo", "cannot_turn"): [["video"]],
        ("photo", "conflicting_edits"): [["group"], ["group copy"]],
        ("photo", "dismissed_here"): [["dismissed"]],
        ("photo", "edits_differ"): [["cropped"], ["edited"]],
        ("photo", "no_identity"): [["external"]],
        ("photo", "not_in_library"): [["nowhere"]],
    }
    listed_faces = plan_of(client, export)
    assert listed_faces == plan
    turns = [each for each in plan["requests"] if each["step"] == "turns"]
    asked = {uid("here half"): 180, uid("here mirrors"): 180, uid("here asked"): 90}
    items = [
        {"asset_id": asset_id, "turn": turn, "edits_fingerprint": UNTURNED} for asset_id, turn in sorted(asked.items())
    ]
    assert [(each["path"], each["body"], each["run"]) for each in turns] == [
        *(("/api/orientation/flags", {"asset_id": each["asset_id"]}, False) for each in items),
        *(("/api/orientation/turns", each, False) for each in items),
        ("/api/orientation/apply", {"items": items}, True),
    ]
    # Quin holds one of Ann's faces and is named otherwise, so that face is listed and stays.
    people = [each for each in plan["requests"] if each["step"] == "people"]
    assert people == [merge("T", faces=["l1"], name="Ann"), merge("S", name="Sam", hide=True)]
    assert [each["step"] for each in plan["requests"] if each["step"] == "answers"] == []
    # Both pairs naming Ann and her confirmation wait for her merge.
    assert plan["waiting"] == 3

    plans = replay_all(client, export)

    answered = [each["body"] for each in plans[1]["requests"] if each["step"] == "answers"]
    assert answered == [
        {"anchor_id": uid("here T"), "kind": "person", "id": uid("here N")},
        {"person_id": uid("here T"), "face_ids": [uid("here t1")]},
    ]
    last = plans[-1]
    assert listed(last)[("not_same", "no_target")] == [["lee", "ann"], ["olga", "lee1"]]
    assert listed(last).keys() == listed(plan).keys()
    assert plan_of(client, export)["requests"] == []


def test_the_order_of_the_files_lists_does_not_change_the_plan(tmp_path: Path) -> None:
    client, export = mixed(tmp_path)
    plan = plan_of(client, export)
    for value in export.values():
        if isinstance(value, list):
            value.reverse()
    assert plan_of(client, export) == plan


def test_an_answer_waits_until_its_people_need_no_request_and_is_then_asked(tmp_path: Path) -> None:
    here = {"a1": ("a1", "A", 0), "a2": ("a2", "A2", 0), "b1": ("b1", "B", 0), "c1": ("c1", None, 0)}
    client, _ = world(tmp_path, {"A": None, "A2": None, "B": "Bo"}, here)
    export = document(
        {"ann": ("Ann", False), "bo": ("Bo", False)},
        {"a1": ("a1", "ann", 0), "a2": ("a2", "ann", 0), "b1": ("b1", "bo", 0), "c1": ("c1", None, 0)},
        not_same=[{"anchor_id": "bo", "kind": "person", "id": "ann"}, {"anchor_id": "bo", "kind": "face", "id": "c1"}],
        confirmed=[{"person_id": "ann", "face_id": "a2"}, {"person_id": "bo", "face_id": "b1"}],
    )

    first = plan_of(client, export)

    confirm_bo = {"person_id": uid("here B"), "face_ids": [uid("here b1")]}
    assert [each["body"] for each in first["requests"] if each["step"] == "answers"] == [
        {"anchor_id": uid("here B"), "kind": "face", "id": uid("here c1")},
        confirm_bo,
    ]
    assert first["waiting"] == 2
    send(client, first)
    second = plan_of(client, export)
    assert [each["path"] for each in second["requests"]] == ["/api/dismissals", "/api/confirmations"]
    send(client, second)
    assert plan_of(client, export)["requests"] == []
    # A pair of people is stored either way round.
    export["not_same"] = [{"anchor_id": "ann", "kind": "person", "id": "bo"}]
    assert plan_of(client, export)["requests"] == []


def test_a_photo_turned_after_it_was_dismissed_is_turned_and_its_dismissal_listed(tmp_path: Path) -> None:
    client, stub = world(tmp_path, {}, {}, ["after", "other"])
    export = document(
        {},
        {},
        edits={"after": ROTATE, "other": ROTATE},
        dismissed_turns=[{"asset_id": "after", "answer": "upright", "edits_fingerprint": UNTURNED}],
    )

    plans = replay_all(client, export)

    assert "/api/orientation/dismiss" not in {each["path"] for plan in plans for each in plan["requests"]}
    assert listed(plans[-1]) == {("dismissed_turn", "edits_differ"): [["after"]]}
    for name in ("after", "other"):
        assert stub.assets[uid(f"here {name}")].edits[0]["parameters"] == {"angle": 90}


def test_a_dismissal_of_the_turned_picture_waits_for_the_turn_of_its_photo(tmp_path: Path) -> None:
    client, _ = world(tmp_path, {}, {}, ["p"])
    fingerprint = edits_fingerprint(ROTATE)
    export = document(
        {},
        {},
        edits={"p": ROTATE},
        dismissed_turns=[{"asset_id": "p", "answer": "upright", "edits_fingerprint": fingerprint}],
    )

    first = plan_of(client, export)

    assert first["waiting"] == 1
    assert "/api/orientation/dismiss" not in {each["path"] for each in first["requests"]}
    # The tab shows the photo fixed once it is turned, so it takes no dismissal.
    assert listed(replay_all(client, export)[-1]) == {("dismissed_turn", "cannot_turn"): [["p"]]}


@pytest.mark.parametrize(
    ("file_edits", "here_edits", "reported"),
    [
        ([], ROTATE, {("dismissed_turn", "edits_differ"): [["p"]]}),
        (ROTATE, [], {("dismissed_turn", "edits_differ"): [["p"]], ("photo", "dismissed_here"): [["p"]]}),
        # The photo has the file's edits by now, and the answer stored here was given of the picture before them.
        (ROTATE, ROTATE, {("dismissed_turn", "edits_differ"): [["p"]]}),
    ],
    ids=["edited here since", "edited in the file, so also asked to turn", "edited here to the file's edits since"],
)
def test_the_same_answer_about_another_picture_is_listed(
    tmp_path: Path,
    file_edits: list[dict[str, Any]],
    here_edits: list[dict[str, Any]],
    reported: dict[tuple[str, str], list[list[str]]],
) -> None:
    client, stub = world(tmp_path, {}, {}, ["p"])
    asset = uid("here p")
    ok(client, "POST", "/api/orientation/flags", json={"asset_id": asset})
    item = {"asset_id": asset, "edits_fingerprint": UNTURNED}
    ok(client, "POST", "/api/orientation/dismiss", json={"items": [item]})
    stub.assets[asset].edits = list(here_edits)
    export = document(
        {},
        {},
        edits={"p": file_edits},
        dismissed_turns=[{"asset_id": "p", "answer": "upright", "edits_fingerprint": edits_fingerprint(file_edits)}],
    )

    plan = plan_of(client, export)

    assert plan["requests"] == [] and plan["waiting"] == 0
    assert listed(plan) == reported


def test_a_stored_dismissal_that_names_no_edits_stays_matched(tmp_path: Path) -> None:
    client, stub = world(tmp_path, {}, {}, ["p"])
    asset = uid("here p")
    ok(client, "POST", "/api/orientation/flags", json={"asset_id": asset})
    item = {"asset_id": asset, "edits_fingerprint": UNTURNED}
    ok(client, "POST", "/api/orientation/dismiss", json={"items": [item]})
    with closing(sqlite3.connect(tmp_path / "cfg" / "state.db")) as conn, conn:
        conn.execute("UPDATE decisions SET detail_json = json_remove(detail_json, '$.edits_fingerprint')")
    stub.assets[asset].edits = list(ROTATE)
    export = document(
        {},
        {},
        edits={"p": ROTATE},
        dismissed_turns=[{"asset_id": "p", "answer": "upright", "edits_fingerprint": edits_fingerprint(ROTATE)}],
    )

    plan = plan_of(client, export)

    assert plan["requests"] == [] and listed(plan) == {}


def test_a_planned_dismissal_names_the_edits_its_photo_has_here(tmp_path: Path) -> None:
    client, stub = world(tmp_path, {}, {}, ["p"])
    stub.assets[uid("here p")].edits = list(ROTATE)
    fingerprint = edits_fingerprint(ROTATE)
    export = document(
        {},
        {},
        edits={"p": ROTATE},
        dismissed_turns=[{"asset_id": "p", "answer": "unclear", "edits_fingerprint": fingerprint}],
    )

    plans = replay_all(client, export)

    bodies = [each["body"] for each in plans[0]["requests"] if each["path"] == "/api/orientation/dismiss"]
    item = {"asset_id": uid("here p"), "edits_fingerprint": fingerprint}
    assert bodies == [{"items": [item], "answer": "unclear"}]
    # A plan made once the dismissal is stored asks and lists nothing.
    assert plans[-1]["unmatched"] == []
    record = ok(client, "GET", "/api/decisions")["decisions"]
    assert [each["detail"]["edits_fingerprint"] for each in record if each["action"] == "dismiss"] == [fingerprint]


def test_a_planned_dismissal_over_two_requests_keeps_each_photo_with_its_own_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("immich_merge.replay.ASSET_IDS_MAX", 2)
    edits = {name: turned_edits([], turn) for name, turn in (("p", 90), ("q", 180), ("r", 270))}
    client, stub = world(tmp_path, {}, {}, list(edits))
    for name, turned_here in edits.items():
        stub.assets[uid(f"here {name}")].edits = turned_here
    export = document(
        {},
        {},
        edits=edits,
        dismissed_turns=[
            {"asset_id": name, "answer": "upright", "edits_fingerprint": edits_fingerprint(each)}
            for name, each in edits.items()
        ],
    )

    plan = plan_of(client, export)

    bodies = [each["body"] for each in plan["requests"] if each["path"] == "/api/orientation/dismiss"]
    assert [len(body["items"]) for body in bodies] == [2, 1]
    sent = {item["asset_id"]: item["edits_fingerprint"] for body in bodies for item in body["items"]}
    assert sent == {uid(f"here {name}"): edits_fingerprint(each) for name, each in edits.items()}


def linked(tmp_path: Path, *pairs: tuple[str, str]) -> None:
    """Link each pair of photos here as duplicates, on the first one's row alone."""
    user = user_state(tmp_path / "cfg")
    proposals = [state.Proposal(uid(f"here {a}"), "duplicates", uid(f"here {b}")) for a, b in pairs]
    state.add_suspects(user, proposals, set(), state.change_mark(user))


def by_id(*names: str) -> list[str]:
    return sorted(names, key=lambda name: uid(f"here {name}"))


def turned(plan: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """The photos a plan asks to turn, and those it asks to flag."""
    applied: list[str] = []
    flagged: list[str] = []
    for request in plan["requests"]:
        if request["path"] == "/api/orientation/apply":
            applied += [each["asset_id"] for each in request["body"]["items"]]
        elif request["path"] == "/api/orientation/flags":
            flagged.append(request["body"]["asset_id"])
    return applied, flagged


@pytest.mark.parametrize(
    ("links", "kept", "left"),
    [
        ([(0, 1)], [0], [1]),
        ([(0, 1), (1, 2)], [0, 2], [1]),
        ([(1, 0), (0, 2)], [0], [1, 2]),
    ],
)
def test_only_one_photo_of_a_linked_pair_is_asked_to_turn(
    tmp_path: Path, links: list[tuple[int, int]], kept: list[int], left: list[int]
) -> None:
    names = by_id(*"pqr"[: len(kept) + len(left)])
    client, stub = world(tmp_path, {}, {}, names)
    linked(tmp_path, *((names[a], names[b]) for a, b in links))
    export = document({}, {}, edits={name: ROTATE for name in names})
    cannot = sorted([names[each]] for each in left)

    first = plan_of(client, export)

    applied, flagged = turned(first)
    assert applied == [uid(f"here {names[each]}") for each in kept]
    assert set(flagged) <= set(applied)
    assert listed(first) == {("photo", "cannot_turn"): cannot}

    assert listed(replay_all(client, export)[-1]) == {("photo", "cannot_turn"): cannot}
    assert [bool(stub.assets[uid(f"here {name}")].edits) for name in names] == [n in kept for n in range(len(names))]


def test_two_people_both_holding_a_third_answers_faces_are_emptied_of_them(tmp_path: Path) -> None:
    faces = {f"b{n}": (f"b{n}", "X", 0) for n in range(4)} | {f"c{n}": (f"c{n}", "Y", 0) for n in range(4)}
    faces |= {"a0": ("a0", "X", 0), "a1": ("a1", "X", 0), "a2": ("a2", "Y", 0), "a3": ("a3", "Y", 0)}
    client, stub = world(tmp_path, {"X": None, "Y": None}, faces)
    of = {"a": "alice", "b": "bob", "c": "carol"}
    export = document(
        {"alice": ("Alice", False), "bob": ("Bob", False), "carol": ("Carol", False)},
        {label: (photo, of[label[0]], 0) for label, (photo, _, _) in faces.items()},
    )

    last = replay_all(client, export)[-1]

    assert last["unmatched"] == []
    assert stub.library is not None
    for letter, person in of.items():
        (here,) = {on(stub, label) for label in faces if label[0] == letter}
        assert here is not None
        assert stub.library.people[here].name == person.title()


def test_an_answer_larger_than_one_request_leaves_a_claimed_person_over_several_plans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(replay, "MAX_FACES", 2)
    faces = {f"b{n}": (f"b{n}", "X", 0) for n in range(8)} | {f"a{n}": (f"a{n}", "X", 0) for n in range(5)}
    client, stub = world(tmp_path, {"X": None}, faces)
    export = document(
        {"alice": ("Alice", False), "bob": ("Bob", False)},
        {label: (photo, "alice" if label[0] == "a" else "bob", 0) for label, (photo, _, _) in faces.items()},
    )

    last = replay_all(client, export)[-1]

    assert last["unmatched"] == []
    (alice,) = {on(stub, f"a{n}") for n in range(5)}
    assert alice != uid("here X")
    assert {on(stub, f"b{n}") for n in range(8)} == {uid("here X")}


def test_a_face_returned_to_unassigned_is_taken_off_its_person_in_another_library(tmp_path: Path) -> None:
    faces: Faces = {f"a{n}": (f"p{n}", "A", 0) for n in range(3)}
    source, _ = world(tmp_path / "first", {"A": "Ann"}, faces)
    body = {"person_id": uid("here A"), "face_ids": [uid("here a2")], "unassign": True}
    run = ok(source, "POST", "/api/face-moves", json=body)
    end = run_end(partial(ok, source, "GET", f"/api/merge/{run['run_id']}"))
    assert end["outcome"] == "completed", end
    export = ok(source, "GET", "/api/export")
    assert export["unassigned"] == [{"person_id": uid("here A"), "face_id": uid("here a2")}]
    client, stub = world(tmp_path / "second", {"X": None}, {f"x{n}": (f"p{n}", "X", 0) for n in range(3)})

    plans = replay_all(client, export)

    assert [plan["requests"] for plan in plans] == [[merge("X", name="Ann")], [move("X", ["x2"], unassign=True)], []]
    assert [plan["waiting"] for plan in plans] == [2, 1, 0]
    assert plans[-1]["unmatched"] == []
    assert [on(stub, f"x{n}") for n in range(3)] == [uid("here X"), uid("here X"), None]
    assert stub.library is not None
    stub.library.face_person[uid("here x2")] = uid("here X")
    recognized = plan_of(client, export)
    assert (recognized["requests"], recognized["waiting"]) == ([], 0)
    assert listed(recognized) == {("unassigned", "dismissed_here"): [[uid("here A"), uid("here a2")]]}
    undo = ok(source, "POST", f"/api/face-moves/{run['run_id']}/undo", json={})
    assert run_end(partial(ok, source, "GET", f"/api/merge/{undo['run_id']}"))["outcome"] == "completed"
    assert ok(source, "GET", "/api/export")["unassigned"] == []


@pytest.mark.parametrize(
    ("holder", "reason"),
    [(None, None), ("Y", None), ("absent", "no_target"), ("twin", "conflicting_answers"), ("A", "ask")],
    ids=["on_nobody", "on_another_person", "not_found_here", "a_copy_is_still_on_the_person", "on_the_person"],
)
def test_a_returned_face_is_asked_for_only_on_the_person_it_was_returned_from(
    tmp_path: Path, holder: str | None, reason: str | None
) -> None:
    here: dict[str, tuple[str, str | None, float]] = {"a1": ("a1", "A", 0), "y1": ("y1", "Y", 0)}
    if holder != "absent":
        here["s"] = ("s", "A" if holder == "twin" else holder, 0)
    client, stub = world(tmp_path, {"A": "Ann", "Y": None}, here, photos=["s"])
    file = {"a1": ("a1", "ann", 0), "s": ("s", None, 0)}
    if holder == "twin":
        file["twin"] = ("copy", "ann", 0)
    export = document({"ann": ("Ann", False)}, file, unassigned=[{"person_id": "ann", "face_id": "s"}])
    for photo in export["photos"]:
        if photo["asset_id"] == "copy":
            photo["sha1"] = sha1("s")

    plan = plan_of(client, export)

    assert plan["requests"] == ([move("A", ["s"], unassign=True)] if reason == "ask" else [])
    assert plan["waiting"] == 0
    found = {key: ids for key, ids in listed(plan).items() if key[0] == "unassigned"}
    assert found == ({} if reason in (None, "ask") else {("unassigned", reason): [["ann", "s"]]})
    replay_all(client, export)
    if holder != "absent":
        assert on(stub, "s") == {None: None, "Y": uid("here Y"), "twin": uid("here A"), "A": None}[holder]


@pytest.mark.parametrize(("name", "matched"), [("Ann", False), (None, False), (None, True)])
def test_a_person_here_never_loses_its_last_face_to_a_returned_one(
    tmp_path: Path, name: str | None, matched: bool
) -> None:
    here = {"s": ("s", "A", 0), "a1": ("a1", "B" if matched else None, 0)}
    client, stub = world(tmp_path, {"A": None, "B": None}, here)
    export = document(
        {"ann": (name, False)},
        {"s": ("s", None, 0), "a1": ("a1", "ann", 0)},
        unassigned=[{"person_id": "ann", "face_id": "s"}],
    )

    plan = plan_of(client, export)

    assert (plan["requests"], plan["waiting"]) == ([], 0)
    assert listed(plan).get(("unassigned", "no_target")) == (None if matched else [["ann", "s"]])
    assert on(stub, "s") == uid("here A")


def test_a_returned_face_waits_while_its_person_or_its_holder_has_another_request(tmp_path: Path) -> None:
    here = {"a1": ("a1", "A", 0), "a2": ("a2", "A", 0), "a3": ("a3", "A2", 0), "s": ("s", "A", 0)}
    here |= {"b1": ("b1", "B", 0), "b2": ("b2", "B", 0), "b3": ("b3", "A", 0)}
    here |= {"c1": ("c1", "C", 0), "c2": ("c2", "C", 0), "t": ("t", "C", 0), "b4": ("b4", "C", 0)}
    here |= {"d": ("d", "D", 0)}
    client, stub = world(tmp_path, {"A": "Ann", "A2": None, "B": "Bo", "C": "Cy", "D": None}, here)
    of = {"a": "ann", "b": "bo", "c": "cy"}
    export = document(
        {"ann": ("Ann", False), "bo": ("Bo", False), "cy": ("Cy", False)},
        {label: (photo, of.get(label[0]), 0) for label, (photo, _, _) in here.items()},
        unassigned=[
            {"person_id": person_id, "face_id": face_id}
            for person_id, face_id in (("ann", "s"), ("ann", "d"), ("cy", "t"))
        ],
    )

    plans = replay_all(client, export)

    assert plans[0]["requests"] == [
        *sorted(
            [move("A", ["b3"], target_id=uid("here B")), move("C", ["b4"], target_id=uid("here B"))],
            key=lambda each: str(each["body"]["person_id"]),
        ),
        merge("A", people=["A2"]),
    ]
    assert plans[0]["waiting"] == 3
    assert [each["requests"] for each in plans[1:]] == [
        sorted(
            [move("A", ["s"], unassign=True), move("C", ["t"], unassign=True)],
            key=lambda each: str(each["body"]["person_id"]),
        ),
        [],
    ]
    assert (on(stub, "s"), on(stub, "t"), on(stub, "d")) == (None, None, uid("here D"))


def test_a_returned_face_that_another_answer_is_about_to_take_is_not_taken_off_first(tmp_path: Path) -> None:
    here = {"a1": ("a1", "A", 0), "a2": ("a2", "A", 0), "q3": ("q3", "A", 0)}
    here |= {f"r{n}": (f"r{n}", "R", 0) for n in range(3)} | {f"q{n}": (f"q{n}", "R", 0) for n in (1, 2)}
    client, stub = world(tmp_path, {"A": "Ann", "R": "Rob"}, here)
    of = {"a": "ann", "r": "rob", "q": "quin"}
    export = document(
        {"ann": ("Ann", False), "rob": ("Rob", False), "quin": ("Quin", False)},
        {label: (photo, of[label[0]], 0) for label, (photo, _, _) in here.items()},
        unassigned=[{"person_id": "ann", "face_id": "q3"}],
    )

    plans = replay_all(client, export)

    assert plans[0]["requests"] == [move("R", ["q1", "q2"], new_person={"name": "Quin"})]
    assert plans[1]["requests"] == [move("A", ["q3"], target_id=on(stub, "q1"))]
    assert len(plans) == 3


def test_a_returned_face_on_nobody_is_right_also_where_nobody_stands_for_its_person(tmp_path: Path) -> None:
    client, _ = world(tmp_path, {}, {"s": ("s", None, 0)})
    export = document({"ann": ("Ann", False)}, {"s": ("s", None, 0)}, unassigned=[{"person_id": "ann", "face_id": "s"}])
    assert listed(plan_of(client, export)) == {("person", "no_matched_face"): [["ann"]]}


def test_the_returned_faces_of_a_person_are_split_where_one_request_does_not_take_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(replay, "MAX_FACES", 2)
    here = {"a1": ("a1", "A", 0)} | {f"s{n}": (f"s{n}", "A", 0) for n in range(5)}
    client, stub = world(tmp_path, {"A": "Ann"}, here)
    export = document(
        {"ann": ("Ann", False)},
        {label: (photo, "ann" if label == "a1" else None, 0) for label, (photo, _, _) in here.items()},
        unassigned=[{"person_id": "ann", "face_id": f"s{n}"} for n in range(5)],
    )

    plans = replay_all(client, export)

    assert [[len(each["body"]["face_ids"]) for each in plan["requests"]] for plan in plans] == [[2, 2, 1], []]
    assert [on(stub, label) for label in here] == [uid("here A"), None, None, None, None, None]


def test_a_face_returned_on_two_copies_of_a_photo_is_asked_for_once(tmp_path: Path) -> None:
    client, _ = world(tmp_path, {"A": "Ann"}, {"a1": ("a1", "A", 0), "s": ("s", "A", 0)})
    export = document(
        {"ann": ("Ann", False)},
        {"a1": ("a1", "ann", 0), "s": ("s", None, 0), "s copy": ("copy", None, 0)},
        unassigned=[{"person_id": "ann", "face_id": "s"}, {"person_id": "ann", "face_id": "s copy"}],
    )
    next(each for each in export["photos"] if each["asset_id"] == "copy")["sha1"] = sha1("s")
    assert [plan["requests"] for plan in replay_all(client, export)] == [[move("A", ["s"], unassign=True)], []]


@pytest.mark.parametrize("stranger", [False, True])
def test_an_unnamed_person_loses_a_returned_face_only_where_the_rest_of_its_faces_are_the_files(
    tmp_path: Path, stranger: bool
) -> None:
    here = {"u1": ("u1", "U", 0), "s": ("s", "U", 0)} | ({"z": ("z", "U", 0)} if stranger else {})
    client, stub = world(tmp_path, {"U": None}, here)
    export = document(
        {"u": (None, False)},
        {"u1": ("u1", "u", 0), "s": ("s", None, 0)},
        unassigned=[{"person_id": "u", "face_id": "s"}],
    )

    plans = replay_all(client, export)

    assert plans[0]["requests"] == ([] if stranger else [move("U", ["s"], unassign=True)])
    assert listed(plans[-1]) == ({("unassigned", "no_target"): [["u", "s"]]} if stranger else {})
    assert on(stub, "s") == (uid("here U") if stranger else None)


@pytest.mark.parametrize("hidden", [False, True])
@pytest.mark.parametrize("name", ["Bob", None])
@pytest.mark.parametrize("wanted", [False, True])
def test_a_person_here_with_a_name_of_its_own_keeps_a_face_returned_from_an_unnamed_one(
    tmp_path: Path, wanted: bool, name: str | None, hidden: bool
) -> None:
    here = {"x": ("x", "B", 0), "p": ("p", "B", 0), "a": ("a", "A", 0)}
    client, stub = world(tmp_path, {"B": name, "A": "Ann"}, here)
    assert stub.library is not None
    stub.library.people[uid("here B")].is_hidden = hidden
    pair = {"person_id": "unnamed", "face_id": "p"}
    export = document(
        {"unnamed": (None, False), "ann": ("Ann", False)},
        {"x": ("x", "unnamed", 0), "p": ("p", "ann" if wanted else None, 0), "a": ("a", "ann", 0)},
        unassigned=[pair],
    )

    plans = replay_all(client, export)

    if name is None:
        request = move("B", ["p"], target_id=uid("here A")) if wanted else move("B", ["p"], unassign=True)
        assert [plan["requests"] for plan in plans] == [[request], []]
        assert plans[-1]["unmatched"] == []
        assert on(stub, "p") == (uid("here A") if wanted else None)
    else:
        assert [plan["requests"] for plan in plans] == [[]]
        listed_too = {("face", "named_otherwise"): [["p"]]} if wanted else {}
        assert listed(plans[0]) == {("unassigned", "named_otherwise"): [["unnamed", "p"]], **listed_too}
        assert on(stub, "p") == uid("here B")


def test_the_answers_about_a_person_never_name_a_returned_face_that_is_on_it_again(tmp_path: Path) -> None:
    here = {"u1": ("u1", "U", 0), "s": ("s", "U", 0), "q": ("q", "Q", 0)}
    client, stub = world(tmp_path, {"U": None, "Q": "Quin"}, here)
    returned = {"person_id": "u", "face_id": "s"}
    file_faces: Faces = {"u1": ("u1", "u", 0), "s": ("s", None, 0), "q": ("q", "quin", 0)}
    people: dict[str, tuple[str | None, bool]] = {"u": (None, False), "quin": ("Quin", False)}
    replay_all(client, document(people, file_faces, unassigned=[returned]))
    assert on(stub, "s") is None
    assert stub.library is not None
    stub.library.face_person[uid("here s")] = uid("here U")
    export = document(
        people,
        file_faces,
        unassigned=[returned],
        not_same=[
            {"anchor_id": "quin", "kind": "person", "id": "u"},
            {"anchor_id": "u", "kind": "face", "id": "s"},
        ],
        confirmed=[{"person_id": "u", "face_id": "u1"}],
    )

    plans = replay_all(client, export)

    assert [[(each["path"], each["body"]) for each in plan["requests"]] for plan in plans] == [
        [
            ("/api/dismissals", {"anchor_id": uid("here Q"), "kind": "person", "id": uid("here U")}),
            ("/api/confirmations", {"person_id": uid("here U"), "face_ids": [uid("here u1")]}),
        ],
        [],
    ]
    assert listed(plans[0]) == {("unassigned", "dismissed_here"): [["u", "s"]]}


def test_a_returned_face_stays_on_the_person_that_the_file_has_it_on_now(tmp_path: Path) -> None:
    client, stub = world(tmp_path, {"U": None}, {"u1": ("u1", "U", 0), "s": ("s", "U", 0)})
    export = document(
        {"u": (None, False), "ann": ("Ann", False)},
        {"u1": ("u1", "u", 0), "s": ("s", "ann", 0)},
        unassigned=[{"person_id": "u", "face_id": "s"}],
    )

    plans = replay_all(client, export)

    assert [plan["requests"] for plan in plans] == [[merge("U", name="Ann")], []]
    assert listed(plans[-1]) == {("unassigned", "no_target"): [["u", "s"]]}
    assert on(stub, "s") == uid("here U")


def test_two_unnamed_people_that_each_lost_a_face_to_the_other_do_not_empty_a_person_here(tmp_path: Path) -> None:
    client, stub = world(tmp_path, {"U": None}, {"u": ("u", "U", 0), "v": ("v", "U", 0)})
    export = document(
        {"first": (None, False), "second": (None, False)},
        {"u": ("u", "first", 0), "v": ("v", "second", 0)},
        unassigned=[{"person_id": "first", "face_id": "v"}, {"person_id": "second", "face_id": "u"}],
    )

    plans = replay_all(client, export)

    assert [plan["requests"] for plan in plans] == [[move("U", ["v"], unassign=True)], []]
    assert (on(stub, "u"), on(stub, "v")) == (uid("here U"), None)


@pytest.mark.parametrize(("name", "stored"), [("Ann ", "Ann"), ("   ", None)])
def test_a_name_is_taken_without_the_space_around_it(tmp_path: Path, name: str, stored: str | None) -> None:
    faces: dict[str, tuple[str, str | None, int]] = {f"a{n}": (f"a{n}", "A", 0) for n in range(3)}
    faces |= {"q0": ("q0", "Q", 0), "q1": ("q1", "Q", 0)}
    faces |= {"l": ("l", None, 0)}
    client, stub = world(tmp_path, {"A": None, "Q": None}, faces)
    export = document(
        {"ann": (name, True)},
        {label: (photo, None if label == "q1" else "ann", 0) for label, (photo, _, _) in faces.items()},
        confirmed=[{"person_id": "ann", "face_id": "a0"}],
    )

    last = replay_all(client, export)[-1]

    assert last["unmatched"] == []
    assert stub.library is not None
    assert (stub.library.people[uid("here A")].name or None) == stored
    assert {on(stub, label) for label in ("a0", "q0", "l")} == {uid("here A")}
    assert on(stub, "q1") == uid("here Q")


def test_a_box_in_the_edited_space_is_mapped_back_before_it_is_compared(tmp_path: Path) -> None:
    client, _ = world(tmp_path, {"A": None}, {"a1": ("p", "A", 1)})
    export = document({"ann": ("Ann", False)}, {"a1": ("p", "ann", 1)}, edits={"p": ROTATE})
    turned = AssetEdit.rotated(90, SIZE[1], SIZE[0])
    face = export["faces"][0]
    left, top, right, bottom = face["box"]
    face.update(box=[SIZE[1] - bottom, left, SIZE[1] - top, right], image_width=SIZE[1], image_height=SIZE[0])
    face["box_edited"] = True
    assert turned.width == SIZE[1]
    plan = plan_of(client, export)
    assert plan["matched"]["faces"] == 1
    face["box_edited"] = False
    assert plan_of(client, export)["matched"]["faces"] == 0


def test_a_plan_names_what_it_matched_only_where_it_is_asked_to(tmp_path: Path) -> None:
    client, _ = world(tmp_path, {"Q": None}, {"f0": ("one", "Q", 0), "f1": ("two", None, 0)}, photos=["three"])
    export = document(
        {"first": ("Ann", False)},
        {"a": ("one", "first", 0), "b": ("two", None, 0), "c": ("one", "first", 3)},
        photos=["gone"],
    )

    assert plan_of(client, export)["matches"] is None
    matches = ok(client, "POST", "/api/replay/plan", json={"export": export, "matches": True})["matches"]

    assert matches == {
        "photos": sorted(
            [{"file": [name], "here": [uid(f"here {name}")]} for name in ("one", "two")],
            key=lambda each: sha1(each["file"][0]),
        ),
        "faces": [
            {"face_id": "a", "here": [{"face_id": uid("here f0"), "person_id": uid("here Q")}]},
            {"face_id": "b", "here": [{"face_id": uid("here f1"), "person_id": None}]},
        ],
    }


def test_a_plan_of_another_format_or_a_body_that_is_not_one_is_refused(tmp_path: Path) -> None:
    client, _ = world(tmp_path, {}, {}, ["p"])
    bodies: tuple[dict[str, Any], ...] = ({"export": {"format": 2}}, {"export": {}}, {}, {"export": [], "extra": 1})
    for body in bodies:
        assert client.post("/api/replay/plan", json=body).status_code == 422, body


def test_an_export_that_lacks_a_list_a_plan_reads_is_refused_by_that_lists_name(tmp_path: Path) -> None:
    client, _ = world(tmp_path, {}, {}, ["p"])
    export = document({}, {})
    names = [name for name in export if name != "format"]
    assert len(names) == 9
    for name in names:
        for body in ({key: value for key, value in export.items() if key != name}, {**export, name: None}):
            response = client.post("/api/replay/plan", json={"export": body})
            assert (response.status_code, response.json()["detail"].endswith(f": no list `{name}`")) == (422, True)


def test_a_plan_waits_for_the_store_and_a_failed_read_answers_502(tmp_path: Path, corpus: Corpus) -> None:
    stub = _library_stub(corpus)
    waiting = make_client(tmp_path / "waiting", stub, Workbench(stub.face_source()))
    export = document({}, {})
    assert waiting.post("/api/replay/plan", json={"export": export}).status_code == 503
    client = app(tmp_path / "ready", stub)
    stub.reads_fail = "Reading Immich's database failed: OperationalError"
    response = client.post("/api/replay/plan", json={"export": export})
    assert (response.status_code, response.json()) == (502, {"detail": stub.reads_fail})


def one_face(tmp_path: Path) -> tuple[TestClient, StubImmich, dict[str, Any]]:
    """One photo with one face, unnamed here and named in the file."""
    client, stub = world(tmp_path, {"A": None}, {"a1": ("p", "A", 1)})
    return client, stub, document({"ann": ("Ann", False)}, {"a1": ("p", "ann", 1)})


def tables(photo: str) -> dict[str, dict[str, str]]:
    return {"export_keys": {sha1(photo): "one key"}, "import_keys": {sha1(photo): "one key"}}


KEYED = pytest.mark.parametrize("given", [{}, tables("p")], ids=["by checksum", "by key table"])


@KEYED
def test_a_photo_matches_and_pairs_its_faces_whatever_size_is_stored(
    tmp_path: Path, given: dict[str, dict[str, str]]
) -> None:
    client, stub, export = one_face(tmp_path)
    stub.assets[uid("here p")].original_size = (990, 790)

    plan = plan_of(client, export, **given)

    assert plan["matched"] == {"photos": 1, "faces": 1, "people": 1}
    assert listed(plan) == {}


@KEYED
def test_a_photo_with_another_orientation_does_not_match(tmp_path: Path, given: dict[str, dict[str, str]]) -> None:
    client, stub, export = one_face(tmp_path)
    stub.assets[uid("here p")].exif_orientation = "6"

    plan = plan_of(client, export, **given)

    assert plan["matched"] == {"photos": 0, "faces": 0, "people": 0}
    assert listed(plan)[("photo", "not_in_library")] == [["p"]]


@KEYED
def test_a_photo_of_the_file_with_no_size_has_no_identity(tmp_path: Path, given: dict[str, dict[str, str]]) -> None:
    client, _, export = one_face(tmp_path)
    export["photos"][0].update(exif_orientation=None, original_width=None, original_height=None)

    plan = plan_of(client, export, **given)

    assert plan["matched"]["photos"] == 0
    assert listed(plan)[("photo", "no_identity")] == [["p"]]
