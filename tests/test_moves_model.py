"""Random sequences of merges, face moves, their undos, and changes made in Immich, against a model of the claims.

The model keeps, for each face, the runs that moved it and have not given it back, each with where it put the face.
An undo may return a face only where the run's own entry is there and the face is where that run put it.
No newer run may hold it either. For a move's undo that is any newer run. For a merge's it is one that put the face
on the same person.
"""

import random
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from synthetic import Corpus
from test_moves import Mover

Doc = dict[str, Any]


@dataclass
class Ran:
    """A run of the sequence: a move from `source` to `target`, or a merge of `source` into `target`."""

    kind: str
    document: Doc
    source: str
    target: str
    took: set[str]
    returned: set[str] = field(default_factory=lambda: set[str]())
    merge_undone: bool = False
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

    def people(self) -> list[str]:
        return [person for person in dict.fromkeys(self.pool) if person in self.mover.library.people]

    def faces(self, person: str) -> list[str]:
        return [face for face, owner in self.owner.items() if owner == person]

    def held(self, face: str, after: Ran, onto: str | None = None) -> bool:
        """Whether a run newer than `after` holds the face, only those that put it on `onto` where one is given."""
        newer = self.runs[next(index for index, run in enumerate(self.runs) if run is after) + 1 :]
        return any(
            face in run.took - run.returned and not run.merge_undone and (onto is None or run.target == onto)
            for run in newer
        )

    def step(self) -> None:
        choice = self.random.choices(("move", "merge", "undo", "hand", "delete"), (30, 10, 35, 20, 5))[0]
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
        self.runs.append(Ran("move", document, source, target, set(chosen)))

    def merge(self) -> None:
        people = self.people()
        if len(people) < 3:
            return
        anchor, source = self.random.sample(people, 2)
        self.mover.anchor = anchor
        faces = set(self.faces(source))
        document = self.mover.run([source])
        assert document["outcome"] == "completed", (document, self.log)
        self.log.append(f"merge {document['journal_id']} {source[-4:]}->{anchor[-4:]}")
        self.counts["merges"] += 1
        for face in faces:
            self.owner[face] = anchor
        self.runs.append(Ran("merge", document, source, anchor, faces))

    def undo(self) -> None:
        if not self.runs:
            return
        # Mostly a run that still holds a face, since a finished one only answers 409.
        holding = [run for run in self.runs if run.took - run.returned and not run.merge_undone]
        run = self.random.choice(holding if holding and self.random.random() < 0.8 else self.runs)
        if run.kind == "move":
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
        document = self.wait(response.json())
        expected = {face for face in left if self.owner[face] == run.target and not self.held(face, run)}
        returned = {item["id"] for item in document["returned"]}
        # A failed cover leaves the undo to run again, though every face is back.
        run.cover_failed = document["cover"] == "failed"
        assert returned == expected, (returned ^ expected, document["skipped"], self.log)
        self.counts["move undos"] += 1
        self.counts["faces returned by a move undo"] += len(returned)
        self.counts["faces left by a move undo"] += len(left - returned)
        for face in returned:
            self.owner[face] = run.source
        run.returned |= returned

    def undo_merge(self, run: Ran) -> None:
        response = self.mover.post_undo(run.document)
        self.log.append(f"undo merge {run.document['journal_id']} -> {response.status_code}")
        if run.merge_undone or run.target not in self.mover.library.people:
            assert response.status_code == 409, (response.text, self.log)
            self.counts["refused"] += 1
            return
        assert response.status_code == 202, (response.text, self.log)
        document = self.wait(response.json())
        expected = {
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
        after = self.mover.client.get(f"/api/merge/{run.document['run_id']}").json()
        run.merge_undone = after["undo_run_id"] is not None

    def wait(self, document: Doc) -> Doc:
        from test_merge import wait_done

        return wait_done(self.mover.client, document["run_id"])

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


def run_sequence(tmp_path: Path, corpus: Corpus, seed: int, steps: int, counts: Counter[str]) -> None:
    mover = Mover(tmp_path, corpus)
    model = Model(mover, mover.people_of_size(5), seed, counts)
    for _ in range(steps):
        model.step()


@pytest.mark.parametrize("seed", range(6))
def test_each_undo_returns_only_what_is_still_its_own(tmp_path: Path, corpus: Corpus, seed: int) -> None:
    run_sequence(tmp_path, corpus, seed, 30, Counter())
