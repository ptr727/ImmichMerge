"""Random sequences of merges, face moves, their undos, and changes made in Immich, against what really happened.

A face move goes to a person or, unassigning, to none, and Immich may assign a face that is on none by itself.

Each model watches Immich itself, never the tool's account of what it did.

`Model` runs without faults and states exactly what each undo returns.
It keeps, for each face, the runs that moved it and have not given it back, each with where it put the face.
An undo may return a face only where the run's own entry is there and the face is where that run put it.
No newer run may hold it either. For a move's undo that is any newer run. For a merge's it is one that put the face
on the same person.
An unassigning move's undo takes a face that is on no person, and settles one found back where it came from.
Nor may an undo of an older run have returned it since the run: that was a newer decision.

`Faulted` breaks a run at one of its writes: a stop, the process ending, a refusal, or an answer that is lost.
An exact expectation would restate the journal there, so it checks what no fault may ever cause.
An undo takes no face that a newer run or an older undo put where it is, and none that its own run never moved.
Where only merges and moves ran, undoing all of them newest first puts every face and cover back.
"""

import random
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from support import make_app
from synthetic import Corpus
from test_merge import wait_done
from test_moves import Mover

from immich_merge.face_store import HOLDING_NAME

pytestmark = pytest.mark.filterwarnings(
    "error::pytest.PytestUnhandledThreadExceptionWarning",
    r"ignore:(?s)Exception in thread (face_move|merge).*\nSystemExit\n:pytest.PytestUnhandledThreadExceptionWarning",
)

Doc = dict[str, Any]


@dataclass
class Ran:
    """A run of the sequence: a move from `source` to `target`, or a merge of `source` into `target`.

    An `unassign` move's `target` is its holding person.
    """

    kind: str
    document: Doc
    source: str
    target: str
    took: set[str]
    covers: dict[str, str | None]
    returned: set[str] = field(default_factory=lambda: set[str]())
    merge_undone: bool = False
    wrote: bool = False
    recreated: str | None = None
    cover_failed: bool = False


class Model:
    def __init__(self, mover: Mover, pool: list[str], seed: int, counts: Counter[str]) -> None:
        self.mover = mover
        self.random = random.Random(seed)
        self.pool = list(pool)
        self.runs: list[Ran] = []
        self.counts = counts
        self.log: list[str] = []
        self.owner = dict(mover.library.face_person)
        # Each undo's returned faces, with the run it undid and how many runs had been made by then.
        self.undone: list[tuple[int, int, set[str]]] = []

    def people(self) -> list[str]:
        return [person for person in dict.fromkeys(self.pool) if person in self.mover.library.people]

    def faces(self, person: str) -> list[str]:
        return [face for face, owner in self.owner.items() if owner == person]

    def cover(self, person: str) -> str | None:
        found = self.mover.library.people.get(person)
        return None if found is None else found.feature_face_id

    def place(self, run: Ran) -> int:
        return next(index for index, other in enumerate(self.runs) if other is run)

    def held(self, face: str, after: Ran, onto: str | None = None) -> bool:
        """Whether a run newer than `after` holds the face, only those that put it on `onto` where one is given."""
        place = self.place(after)
        newer = self.runs[place + 1 :]
        if any(older < place < made and face in faces for older, made, faces in self.undone):
            return True
        return any(
            face in run.took - run.returned and not run.merge_undone and (onto is None or run.target == onto)
            for run in newer
        )

    def step(self) -> None:
        steps = ("move", "unassign", "merge", "undo", "hand", "recognize", "delete")
        choice = self.random.choices(steps, (22, 14, 10, 38, 16, 10, 5))[0]
        getattr(self, choice)()
        actual = {face: owner for face, owner in self.mover.library.face_person.items() if face in self.owner}
        differ = {face: (self.owner[face], owner) for face, owner in actual.items() if self.owner[face] != owner}
        assert not differ, (differ, self.log)

    def move(self) -> None:
        sources = [person for person in self.people() if len(self.faces(person)) >= 2]
        if not sources:
            return
        source = self.random.choice(sources)
        faces = self.faces(source)
        chosen = self.random.sample(faces, self.random.randint(1, min(3, len(faces) - 1)))
        others = [person for person in self.people() if person != source]
        covers = {source: self.cover(source)}
        if others and self.random.random() < 0.8:
            document = self.mover.move(source, chosen, self.random.choice(others))
        else:
            document = self.mover.move(source, chosen, new=None)
            self.pool.append(document["target_id"])
        assert document["outcome"] == "completed", (document, self.log)
        target = document["target_id"]
        self.log.append(f"move {document['journal_id']} {source[-4:]}->{target[-4:]} {[f[-4:] for f in chosen]}")
        self.counts["moves"] += 1
        for face in chosen:
            self.owner[face] = target
        self.runs.append(Ran("move", document, source, target, set(chosen), covers))

    def unassign(self) -> None:
        sources = [person for person in self.people() if len(self.faces(person)) >= 2]
        if not sources:
            return
        source = self.random.choice(sources)
        faces = self.faces(source)
        chosen = self.random.sample(faces, self.random.randint(1, min(3, len(faces) - 1)))
        covers = {source: self.cover(source)}
        document = self.mover.unassign(source, chosen)
        assert document["outcome"] == "completed", (document, self.log)
        self.log.append(f"unassign {document['journal_id']} {source[-4:]} {[f[-4:] for f in chosen]}")
        self.counts["unassigns"] += 1
        for face in chosen:
            self.owner[face] = None
        self.runs.append(Ran("unassign", document, source, document["target_id"], set(chosen), covers))

    def recognize(self) -> None:
        """Assign one face that is on no person, as Immich's recognition does, mostly one a run took off a person."""
        loose = [face for face, owner in self.owner.items() if owner is None]
        people = self.people()
        if not loose or not people:
            return
        taken = [(face, run.source) for run in self.runs if run.kind == "unassign" for face in run.took - run.returned]
        aimed = [(face, person) for face, person in taken if face in loose and person in people]
        if aimed and self.random.random() < 0.8:
            face, person = self.random.choice(aimed)
            person = person if self.random.random() < 0.6 else self.random.choice(people)
        else:
            face, person = self.random.choice(loose), self.random.choice(people)
        self.log.append(f"recognize {face[-4:]} -> {person[-4:]}")
        self.counts["faces recognized"] += 1
        self.mover.library.face_person[face] = person
        self.owner[face] = person

    def merge(self) -> None:
        people = self.people()
        if len(people) < 3:
            return
        anchor, source = self.random.sample(people, 2)
        self.mover.anchor = anchor
        faces = set(self.faces(source))
        covers = {anchor: self.cover(anchor), source: self.cover(source)}
        document = self.mover.run([source])
        assert document["outcome"] == "completed", (document, self.log)
        self.log.append(f"merge {document['journal_id']} {source[-4:]}->{anchor[-4:]}")
        self.counts["merges"] += 1
        for face in faces:
            self.owner[face] = anchor
        self.runs.append(Ran("merge", document, source, anchor, faces, covers))

    def undo(self) -> None:
        if not self.runs:
            return
        # Mostly a run that still holds a face, since a finished one only answers 409.
        holding = [run for run in self.runs if run.took - run.returned and not run.merge_undone]
        run = self.random.choice(holding if holding and self.random.random() < 0.8 else self.runs)
        if run.kind != "merge":
            self.undo_move(run)
        else:
            self.undo_merge(run)

    def undo_move(self, run: Ran) -> None:
        response = self.mover.post_back(run.document)
        left = run.took - run.returned
        gone = run.source not in self.mover.library.people
        self.log.append(f"undo move {run.document['journal_id']} -> {response.status_code}")
        if (not left and not run.cover_failed) or gone:
            assert response.status_code == 409, (response.text, self.log)
            self.counts["refused"] += 1
            return
        assert response.status_code == 202, (response.text, self.log)
        document = wait_done(self.mover.client, response.json()["run_id"])
        there = None if run.kind == "unassign" else run.target
        expected = {face for face in left if self.owner[face] == there and not self.held(face, run)}
        back = set[str]()
        if run.kind == "unassign":
            back = {face for face in left if self.owner[face] == run.source and not self.held(face, run)}
        assert set(document["returned_before"]) == back, (document["returned_before"], back, self.log)
        returned = {item["id"] for item in document["returned"]}
        # A failed cover leaves the undo to run again, though every face is back.
        run.cover_failed = document["cover"] == "failed"
        assert returned == expected, (returned ^ expected, document["skipped"], self.log)
        self.counts["move undos"] += 1
        self.counts["faces returned by a move undo"] += len(returned)
        self.counts["faces left by a move undo"] += len(left - returned - back)
        self.counts["faces settled by an unassign undo"] += len(back)
        for face in returned:
            self.owner[face] = run.source
        run.returned |= returned | back
        self.undone.append((self.place(run), len(self.runs), returned | back))

    def undo_merge(self, run: Ran) -> None:
        covered: set[str] = set()

        def watch(request: httpx.Request, _response: httpx.Response) -> None:
            if request.method != "GET" and request.url.path.startswith(("/api/people", "/api/faces")):
                run.wrote = True
            if request.method != "GET" and b"featureFaceAssetId" in request.content:
                covered.add(request.url.path.rsplit("/", 1)[-1])

        self.mover.stub.after = watch
        response = self.mover.post_undo(run.document)
        self.log.append(f"undo merge {run.document['journal_id']} -> {response.status_code}")
        if run.merge_undone or run.target not in self.mover.library.people:
            self.mover.stub.after = None
            assert response.status_code == 409, (response.text, self.log)
            self.counts["refused"] += 1
            return
        assert response.status_code == 202, (response.text, self.log)
        document = wait_done(self.mover.client, response.json()["run_id"])
        self.mover.stub.after = None
        expected: set[str] = {
            face
            for face in run.took - run.returned
            if self.owner[face] == run.target and not self.held(face, run, onto=run.target)
        }
        # A resume leaves the faces on the anchor where the person the merge's undo recreated is gone.
        if run.recreated is not None and run.recreated not in self.mover.library.people:
            expected = set()
        returned = {face for entry in document["restored"] for face in entry["face_ids"]}
        assert returned == expected, (returned ^ expected, document["skipped"], self.log)
        self.counts["merge undos"] += 1
        self.counts["faces returned by a merge undo"] += len(returned)
        for entry in document["restored"]:
            run.recreated = entry["new_id"]
            self.pool.append(entry["new_id"])
            for face in entry["face_ids"]:
                self.owner[face] = entry["new_id"]
        run.returned |= returned
        self.undone.append((self.place(run), len(self.runs), returned))
        # The merge is undone once its undo has written something, unless a cover it wrote did not take.
        wanted = {run.target: run.covers[run.target]}
        if run.recreated is not None:
            wanted[run.recreated] = run.covers[run.source]
        run.merge_undone = run.wrote and all(self.cover(person) == wanted.get(person) for person in covered)

    def hand(self) -> None:
        """Move one face in Immich itself, which records nothing.

        Mostly a face that runs still hold, to where one of them put it, which is where a stale claim would show.
        """
        owned = [face for face, owner in self.owner.items() if owner in self.people()]
        holding = [(face, run.target) for run in self.runs for face in run.took - run.returned]
        aimed = [(face, person) for face, person in holding if face in owned and person in self.mover.library.people]
        if aimed and self.random.random() < 0.8:
            face, person = self.random.choice(aimed)
        elif owned:
            face, person = self.random.choice(owned), self.random.choice(self.people())
        else:
            return
        self.log.append(f"hand {face[-4:]} -> {person[-4:]}")
        self.counts["hand moves"] += 1
        self.mover.library.face_person[face] = person
        self.owner[face] = person

    def delete(self) -> None:
        people = self.people()
        if len(people) < 4:
            return
        person = self.random.choice(people)
        self.log.append(f"delete {person[-4:]}")
        self.counts["people deleted by hand"] += 1
        self.mover.delete_by_hand(person)
        for face, owner in self.owner.items():
            if owner == person:
                self.owner[face] = None


FAULTS = ("none", "killed before", "killed after", "500 before", "lost answer", "400", "stop")
WEIGHTS = (40, 10, 14, 7, 10, 3, 8)


@dataclass
class Seen:
    """What Immich saw of one merge or move: the faces it moved, and what its undo runs have taken back."""

    id: int
    kind: str
    document: Doc
    source: str
    faulted: bool
    landed: set[str]
    # The faces each undo run took, in order, and whether that run was broken.
    undos: list[tuple[list[str], bool]] = field(default_factory=lambda: [])


class Faulted:
    """A sequence whose runs break, checked against the writes Immich applied."""

    def __init__(self, mover: Mover, seed: int, counts: Counter[str], size: int = 6) -> None:
        self.mover = mover
        self.random = random.Random(seed)
        self.counts = counts
        self.log: list[str] = []
        self.runs: list[Seen] = []
        self.pool = [person for person in mover.people if 2 <= len(mover.faces[person]) <= 8][:size]
        self.loose = mover.loose[:3]
        library = mover.library
        self.watched = [face for face, owner in library.face_person.items() if owner in self.pool] + self.loose
        self.owners = {face: library.face_person[face] for face in self.watched}
        self.covers = {person: library.people[person].feature_face_id for person in self.pool}
        self.writer: dict[str, tuple[str, int]] = {}
        self.recognized: set[tuple[str, str]] = set()
        self.alias: dict[str, str] = {}
        self.broken = False

    def people(self) -> list[str]:
        return [person for person in dict.fromkeys(self.pool) if person in self.mover.library.people]

    def on(self, person: str) -> list[str]:
        return [face for face in self.watched if self.mover.library.face_person.get(face) == person]

    def run(self, post: Callable[[], httpx2.Response], who: str, run: Seen | None, broken: bool) -> tuple[int, Doc]:
        """Post a run, breaking it at one of its writes where `broken` says to, and record what each write moved."""
        stub = self.mover.stub
        kind = self.random.choices(FAULTS, WEIGHTS)[0] if broken else "none"
        at = self.random.randint(1, 5)
        writes, run_id, taken = [0], [""], list[str]()
        before = dict(self.mover.library.face_person)

        def saw() -> None:
            nonlocal before
            now = dict(self.mover.library.face_person)
            for face in self.watched:
                if now.get(face) != before.get(face):
                    self.event(face, before.get(face), who, run, taken)
            before = now

        def write(request: httpx.Request) -> bool:
            return request.method != "GET" and request.url.path.startswith(("/api/people", "/api/faces"))

        def first(request: httpx.Request) -> httpx.Response | None:
            if not write(request):
                return None
            saw()
            writes[0] += 1
            if writes[0] == at:
                if kind == "killed before":
                    raise SystemExit
                if kind == "500 before":
                    return httpx.Response(500, json={"message": "no"})
                if kind == "400":
                    return httpx.Response(400, json={"message": "no"})
            return None

        def then(request: httpx.Request, _response: httpx.Response) -> None:
            if not write(request):
                return
            saw()
            if writes[0] == at:
                if kind == "killed after":
                    raise SystemExit
                if kind == "lost answer":
                    raise httpx.ReadTimeout("lost")
                if kind == "stop" and run_id[0]:
                    self.mover.client.post(f"/api/merge/{run_id[0]}/stop", json={})

        stub.before, stub.after = first, then
        response = post()
        if response.status_code != 202:
            stub.before = stub.after = None
            return response.status_code, response.json()
        run_id[0] = response.json()["run_id"]
        name = f"{response.json()['kind']}-{run_id[0]}"
        deadline = time.monotonic() + 30
        while any(thread.name == name for thread in threading.enumerate()):
            assert time.monotonic() < deadline, (name, self.log)
            time.sleep(0.002)
        saw()
        stub.before = stub.after = None
        document = self.mover.client.get(f"/api/merge/{run_id[0]}").json()
        if document["outcome"] is None:
            self.mover.client, self.mover.workbench = make_app(self.mover.tmp_path, stub)
            document = self.mover.client.get(f"/api/merge/{run_id[0]}").json()
        self.broken = kind != "none" and writes[0] >= at
        self.counts[f"{response.json()['kind']} {document['outcome']}"] += 1
        if run is not None and who == "undo":
            run.undos.append((taken, self.broken))
        return 202, document

    def event(self, face: str, was: str | None, who: str, run: Seen | None, taken: list[str]) -> None:
        """One face that changed person during a run, checked where an undo took it."""
        assert run is not None
        writer = self.writer.get(face)
        if who == "run":
            run.landed.add(face)
        elif not (run.kind == "merge" and self.holding(was)):
            assert writer is None or writer[0] != "run" or writer[1] <= run.id, ("newer run's", face, self.log)
            assert writer is None or writer[0] != "undo" or writer[1] >= run.id, ("older undo's", face, self.log)
            # Neither can be told from a journal where the undo that returned it was broken at that very face.
            again = [(order, broke) for order, broke in run.undos if face in order]
            assert not again or self.unprovable(run, face, again[-1]), ("taken again", face, self.log)
            assert face in run.landed or run.faulted, ("never moved", face, self.log)
            taken.append(face)
        self.writer[face] = (who, run.id)

    def unprovable(self, run: Seen, face: str, undo: tuple[list[str], bool]) -> bool:
        """Whether an undo that took the face was broken with no face it sent afterwards still back."""
        order, broke = undo
        after = order[order.index(face) + 1 :]
        return broke and not any(self.mover.library.face_person.get(other) == run.source for other in after)

    def holding(self, person: str | None) -> bool:
        """Whether a merge's undo passes its loose faces through this person, which it deletes again."""
        found = None if person is None else self.mover.library.people.get(person)
        return person is not None and (found is None or found.name == HOLDING_NAME)

    def next_id(self) -> int:
        rows = self.mover.rows()
        return (rows[-1][0] if rows else 0) + 1

    def recognize(self) -> None:
        loose = [face for face in self.watched if self.mover.library.face_person.get(face, "") is None]
        if not loose or not self.people():
            return
        face, person = self.random.choice(loose), self.random.choice(self.people())
        self.mover.library.face_person[face] = person
        self.writer[face] = ("hand", 0)
        self.recognized.add((face, person))
        self.counts["faces recognized"] += 1
        self.log.append(f"recognize {face[-4:]} -> {person[-4:]}")

    def move(self, broken: bool, unassign: bool = False) -> None:
        sources = [person for person in self.people() if len(self.mover.faces_of(person)) >= 2 and self.on(person)]
        if not sources:
            return
        source = self.random.choice(sources)
        faces = self.on(source)
        chosen = self.random.sample(faces, self.random.randint(1, min(4, len(faces))))
        if len(chosen) == len(self.mover.faces_of(source)):
            chosen = chosen[:-1]
        if not chosen:
            return
        if unassign:
            self.launch("unassign", source, lambda: self.mover.post_move(source, chosen, unassign=True), broken)
            return
        others = [person for person in self.people() if person != source]
        target = self.random.choice(others) if others and self.random.random() < 0.7 else None
        post = lambda: self.mover.post_move(source, chosen, target, new=False if target else None)  # noqa: E731
        document = self.launch("move", source, post, broken)
        if document is not None and document["target_id"]:
            self.pool.append(document["target_id"])

    def merge(self, broken: bool, restricted: bool) -> None:
        people = self.people()
        if len(people) < 4:
            return
        anchor, *sources = self.random.sample(people, self.random.choice((2, 2, 3)))
        # A move cannot be undone to a person that a merge's undo recreated under a new id.
        moved = {run.source for run in self.runs if run.kind != "merge"}
        moved |= {run.document["target_id"] for run in self.runs if run.kind == "move"}
        if restricted and moved.intersection(sources):
            return
        self.mover.anchor = anchor
        free = [face for face in self.loose if self.mover.library.face_person[face] is None]
        loose = free[: self.random.randint(0, 2)]
        self.launch("merge", anchor, lambda: self.mover.start(sources, loose), broken)

    def launch(self, kind: str, source: str, post: Callable[[], httpx2.Response], broken: bool) -> Doc | None:
        run = Seen(self.next_id(), kind, {}, source, False, set())
        status, run.document = self.run(post, "run", run, broken)
        self.log.append(f"{kind} {run.id} -> {status} {run.document.get('outcome')}")
        if status != 202:
            return None
        run.faulted = self.broken
        self.runs.append(run)
        return run.document

    def undo(self, run: Seen, broken: bool) -> tuple[int, str]:
        post = (
            (lambda: self.mover.post_back(run.document))
            if run.kind != "merge"
            else (lambda: self.mover.post_undo(run.document))
        )
        status, document = self.run(post, "undo", run, broken)
        self.log.append(f"undo {run.kind} {run.id} -> {status} {document.get('outcome', document.get('detail'))}")
        if status == 202 and document["outcome"] in ("completed", "partial"):
            self.left_behind(run, document)
        if status == 202 and run.kind == "merge":
            for entry in document["restored"]:
                self.alias[entry["old_id"]] = entry["new_id"]
                self.pool.append(entry["new_id"])
        return status, str(document.get("detail", ""))

    def left_behind(self, run: Seen, document: Doc) -> None:
        """Check that a finished undo left no face on the run's target that the run was the last to put there.

        The undo of a newer run that returned a face there hands it back to this run, so that counts as well.
        Where that undo was broken, the newer run still claims the face until its undo runs again.
        A cut-off undo of an unassigning move reads a face recognition put on the source as proof of earlier sends.
        The faces it then skips as moved are left.
        """
        move = run.kind != "merge"
        if move and run.source not in self.mover.library.people:
            return
        target = run.document["target_id"] if move else run.source
        places = {target, None} if run.kind == "unassign" else {target}
        gone = {item["id"] for item in document["skipped"] if item.get("reason") == "restored_person_gone"}
        # A face this run's undo already took back is never taken again, wherever it went since.
        returned_once = {face for taken, _ in run.undos for face in taken}
        # A newer run that moved a face claims it until its own undo takes it back, whoever put it where it is now.
        claimed = {face for face in run.landed if self.claimed_after(run.id, face)}
        misread = set[str]()
        proof = any(person == run.source and face in run.landed for face, person in self.recognized)
        if run.kind == "unassign" and proof and any(broke for _, broke in run.undos):
            misread = {item["id"] for item in document["skipped"] if item.get("reason") == "moved_since"}
        for face in run.landed - gone - returned_once - claimed - misread:
            who, number = self.writer.get(face, ("", 0))
            returned = who == "undo" and number > run.id and not self.broke(number, face)
            own = (who, number) == ("run", run.id) or returned
            left = own and self.mover.library.face_person[face] in places
            assert not left, ("left behind", face, document["skipped"], self.log)

    def claimed_after(self, number: int, face: str) -> bool:
        """Whether a run newer than this one moved the face, and no undo of that run has taken it back."""
        newer = (run for run in self.runs if run.id > number and face in run.landed)
        return any(all(face not in taken for taken, _ in run.undos) for run in newer)

    def broke(self, number: int, face: str) -> bool:
        """Whether the run's undo that last took the face was broken, and none since has finished unbroken."""
        run = next(run for run in self.runs if run.id == number)
        last = max(index for index, (taken, _) in enumerate(run.undos) if face in taken)
        return all(broken for _, broken in run.undos[last:])

    def hand(self) -> None:
        faces = [face for face in self.watched if self.mover.library.face_person.get(face) in self.people()]
        aim = [
            (face, run.document["target_id"])
            for run in self.runs
            if run.kind == "move"
            for face in run.landed
            if face in faces and run.document["target_id"] in self.mover.library.people
        ]
        if not faces:
            return
        if aim and self.random.random() < 0.7:
            face, person = self.random.choice(aim)
        else:
            face, person = self.random.choice(faces), self.random.choice(self.people())
        if self.mover.library.face_person[face] == person:
            return
        self.mover.library.face_person[face] = person
        self.writer[face] = ("hand", 0)
        self.counts["hand moves"] += 1
        self.log.append(f"hand {face[-4:]} -> {person[-4:]}")

    def mixed(self, steps: int) -> None:
        for _ in range(steps):
            kinds = ("move", "unassign", "merge", "undo", "hand", "recognize")
            choice = self.random.choices(kinds, (22, 16, 12, 40, 12, 8))[0]
            if choice in ("move", "unassign"):
                self.move(True, unassign=choice == "unassign")
            elif choice == "recognize":
                self.recognize()
            elif choice == "merge":
                self.merge(True, restricted=False)
            elif choice == "hand":
                self.hand()
            elif self.runs:
                self.undo(self.random.choice(self.runs), True)
        # Running every undo to its end, without faults, reaches what a broken run left for a later one.
        for _ in range(3):
            for run in reversed(self.runs):
                self.undo(run, False)

    def cut_release(self) -> None:
        """Merge loose faces, break the undo, and run it again after a change to those faces.

        Some runs first unassign faces and let recognition put them back, before the undo that is broken.
        The change is an unassign of faces still on the anchor, or one face the undo released put back by hand.
        One put back before another that is still released was sent before it, so it must stay.
        """
        anchor = self.random.choice(self.people())
        self.mover.anchor = anchor
        self.launch("merge", anchor, lambda: self.mover.start([], self.loose), False)
        merge = self.runs[-1]
        if self.random.random() < 0.5:
            early = self.random.sample(self.loose, self.random.randint(1, len(self.loose)))
            self.launch("unassign", anchor, lambda: self.mover.post_move(anchor, early, unassign=True), False)
            for face in early:
                self.mover.library.face_person[face] = anchor
                self.writer[face] = ("hand", 0)
        self.undo(merge, True)
        left = [face for face in self.loose if self.mover.library.face_person[face] == anchor]
        sent = merge.undos[-1][0] if merge.undos else []
        holders = {None, *(p for p, record in self.mover.library.people.items() if record.name == HOLDING_NAME)}
        proven = [
            face
            for index, face in enumerate(sent)
            if any(self.mover.library.face_person[later] in holders for later in sent[index + 1 :])
        ]
        if proven and self.random.random() < 0.5:
            face = self.random.choice(proven)
            self.mover.library.face_person[face] = anchor
            self.writer[face] = ("hand", 0)
            self.log.append(f"hand {face[-4:]} -> {anchor[-4:]}")
            self.undo(merge, False)
            assert self.mover.library.face_person[face] == anchor, ("released again", face, self.log)
            return
        if left:
            chosen = self.random.sample(left, self.random.randint(1, len(left)))
            self.launch("unassign", anchor, lambda: self.mover.post_move(anchor, chosen, unassign=True), False)
        self.undo(merge, False)

    def newest_first(self, broken: bool) -> None:
        """Run merges and moves, undo them all newest first until none answers, and compare with the start."""
        for _ in range(self.random.randint(2, 6)):
            if self.random.random() < 0.7:
                self.move(broken, unassign=self.random.random() < 0.4)
            else:
                self.merge(broken, restricted=True)
        for run in reversed(self.runs):
            for attempt in range(8):
                status, detail = self.undo(run, broken and attempt < 3)
                if status != 202:
                    break
            else:
                # An undo may stay unfinished, as where a cover does not take.
                self.counts["undos never finished"] += 1
                return
            # A person that a merge's undo recreated has a new id, so an older run that named the old one is refused.
            if not any(words in detail for words in ("already undone", "moved no face")):
                self.counts["sequences ended by a recreated person"] += 1
                return
        self.counts["sequences undone to the start"] += 1

        def now(person: str) -> str:
            while person in self.alias and person not in self.mover.library.people:
                person = self.alias[person]
            return person

        owners = {face: self.mover.library.face_person[face] for face in self.watched}
        before = {face: None if owner is None else now(owner) for face, owner in self.owners.items()}
        assert owners == before, self.log
        # A broken move may not know which cover it left, which the undo then leaves.
        if not broken:
            covers = {now(person): cover for person, cover in self.covers.items()}
            assert {person: self.mover.library.people[person].feature_face_id for person in covers} == covers, self.log


def run_sequence(tmp_path: Path, corpus: Corpus, seed: int, steps: int, counts: Counter[str]) -> None:
    mover = Mover(tmp_path, corpus)
    model = Model(mover, mover.people_of_size(5), seed, counts)
    for _ in range(steps):
        model.step()


def small_groups(patch: Callable[[str, int], None], seed: int) -> None:
    size = random.Random(seed).choice((1, 2, 50))
    for module in ("merge", "undo", "moves"):
        patch(f"immich_merge.{module}.FACE_GROUP", size)


@pytest.mark.parametrize("seed", range(6))
def test_each_undo_returns_only_what_is_still_its_own(tmp_path: Path, corpus: Corpus, seed: int) -> None:
    run_sequence(tmp_path, corpus, seed, 30, Counter())


@pytest.mark.parametrize("size", [3, 6])
@pytest.mark.parametrize("seed", range(4))
def test_no_fault_makes_an_undo_take_a_face_that_is_not_its_own(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch, seed: int, size: int
) -> None:
    small_groups(monkeypatch.setattr, seed)
    Faulted(Mover(tmp_path, corpus), seed, Counter(), size).mixed(14)


@pytest.mark.parametrize("broken", [True, False])
@pytest.mark.parametrize("seed", range(3))
def test_undoing_everything_newest_first_puts_it_all_back(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch, seed: int, broken: bool
) -> None:
    small_groups(monkeypatch.setattr, seed)
    Faulted(Mover(tmp_path, corpus), seed, Counter()).newest_first(broken)


@pytest.mark.parametrize("seed", [*range(40), 90, 191])
def test_no_cut_off_release_leaves_a_loose_face_on_the_anchor(tmp_path: Path, corpus: Corpus, seed: int) -> None:
    Faulted(Mover(tmp_path, corpus), seed, Counter()).cut_release()
