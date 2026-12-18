import contextlib
import itertools
import threading
import time
import weakref
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta

import numpy as np
import pytest
from stub_immich import HeldSource
from support import KEY, URL, library_stub
from synthetic import Corpus

from immich_people_merge.face_store import (
    AssetEdit,
    AssignmentPrefetch,
    AssignmentSnapshot,
    FaceSnapshot,
    FaceSource,
    FaceStore,
    FixtureSource,
    PersonRecord,
)
from immich_people_merge.fingerprint import edits_fingerprint
from immich_people_merge.immich_client import ImmichClient
from immich_people_merge.state import EditChange
from immich_people_merge.workbench import (
    NotLoading,
    NotReady,
    Searched,
    UnknownIdError,
    Workbench,
    journal_space,
    journaled_faces,
)


def loaded(corpus: Corpus) -> Workbench:
    bench = Workbench(FixtureSource(corpus.faces, corpus.assignments))
    assert bench.load().state == "ready"
    return bench


class FailingSource:
    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        raise RuntimeError("database is gone")

    def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
        raise AssertionError("not reached")

    def load_person_faces(self, person_ids: Sequence[str]) -> Mapping[str, Sequence[str]]:
        raise AssertionError("not reached")

    def load_assignments(self) -> AssignmentSnapshot:
        raise AssertionError("not reached")


def test_unconfigured_has_a_reason_and_refuses_calls() -> None:
    bench = Workbench(None, "no source here")
    status = bench.status()
    assert (status.state, status.error) == ("unconfigured", "no source here")
    bench.start()
    assert bench.load().state == "unconfigured"
    assert bench.wait(0.1)
    with pytest.raises(NotReady) as caught:
        bench.people()
    assert caught.value.state == "unconfigured"
    assert caught.value.error == "no source here"


def test_every_read_refuses_before_ready() -> None:
    bench = Workbench(None)
    calls = [
        lambda: bench.search("x", 0.3),
        bench.refresh,
        lambda: bench.person("x"),
        lambda: bench.person_faces("x"),
        lambda: bench.asset_faces("x"),
        lambda: bench.face("x"),
        lambda: bench.has_asset("x"),
        lambda: bench.merge_view(["x"], ["y"]),
    ]
    for call in calls:
        with pytest.raises(NotReady):
            call()


def test_loading_then_ready_in_the_background(corpus: Corpus) -> None:
    release = threading.Event()
    bench = Workbench(HeldSource(FixtureSource(corpus.faces, corpus.assignments), release))
    bench.start()
    assert bench.status().state == "loading"
    with pytest.raises(NotReady) as caught:
        bench.people()
    assert caught.value.state == "loading"
    bench.start()
    release.set()
    assert bench.wait(10)
    status = bench.status()
    assert status.state == "ready"
    assert status.faces == len(corpus.faces.face_ids)
    assert status.people == len(corpus.assignments.people)
    assert status.named_people == sum(1 for person in corpus.assignments.people if person.name)
    assert status.loose_faces == sum(1 for person in corpus.assignments.face_person.values() if person is None)
    assert status.dimension == corpus.faces.embeddings.shape[1]
    bench.start()
    assert bench.status().state == "ready"
    assert bench.load().state == "ready"


def test_a_failing_load_becomes_the_error_state() -> None:
    bench = Workbench(FailingSource())
    status = bench.load()
    assert status.state == "error"
    assert status.error == "RuntimeError: database is gone"
    with pytest.raises(NotReady) as caught:
        bench.people()
    assert caught.value.state == "error"
    assert "database is gone" in str(caught.value)


class FlakySource:
    """Fails its first face load, then answers from the wrapped source."""

    def __init__(self, inner: FaceSource) -> None:
        self.inner, self.failures = inner, 1

    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        if self.failures:
            self.failures -= 1
            raise RuntimeError("database is gone")
        return self.inner.load_faces(checkpoint, expect)

    def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
        return self.inner.load_faces_by_id(face_ids)

    def load_person_faces(self, person_ids: Sequence[str]) -> Mapping[str, Sequence[str]]:
        return self.inner.load_person_faces(person_ids)

    def load_assignments(self) -> AssignmentSnapshot:
        return self.inner.load_assignments()


def test_refresh_after_a_failed_load_restarts_the_load(corpus: Corpus) -> None:
    bench = Workbench(FlakySource(FixtureSource(corpus.faces, corpus.assignments)))
    assert bench.load().state == "error"
    release = bench.refresh()
    assert release.state in ("loading", "ready")
    assert bench.wait(10)
    assert bench.status().state == "ready"
    assert bench.status().faces == len(corpus.faces.face_ids)


def test_refresh_while_unconfigured_still_refuses() -> None:
    with pytest.raises(NotReady):
        Workbench(None, "no source").refresh()


def test_a_failed_load_can_start_again(corpus: Corpus) -> None:
    source = FixtureSource(corpus.faces, corpus.assignments)
    bench = Workbench(source)
    assert bench.load().state == "ready"
    broken = Workbench(FailingSource())
    broken.load()
    broken._source = source  # pyright: ignore[reportPrivateUsage]
    broken.start()
    assert broken.wait(10)
    assert broken.status().state == "ready"


@pytest.mark.parametrize("restart", [Workbench.start, Workbench.refresh], ids=["start", "refresh"])
def test_concurrent_restarts_start_one_load(
    corpus: Corpus, monkeypatch: pytest.MonkeyPatch, restart: Callable[[Workbench], object]
) -> None:
    release = threading.Event()
    source = StepSource(FixtureSource(corpus.faces, corpus.assignments), release)
    bench = Workbench(FailingSource())
    assert bench.load().state == "error"
    bench._source = source  # pyright: ignore[reportPrivateUsage]
    begin = bench._begin_background_load  # pyright: ignore[reportPrivateUsage]
    entered: list[str] = []
    both_in = threading.Barrier(2)

    def held_begin() -> None:
        """Wait for the other restart, which only an unserialized state check lets in."""
        entered.append(threading.current_thread().name)
        with contextlib.suppress(threading.BrokenBarrierError):
            both_in.wait(0.5)
        begin()

    def call() -> None:
        """Restart, where a refresh that finds the other caller's load already running is refused."""
        with contextlib.suppress(NotReady):
            restart(bench)

    monkeypatch.setattr(bench, "_begin_background_load", held_begin)
    callers = [threading.Thread(target=call) for _ in range(2)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(10)
    release.set()
    assert bench.wait(10)
    assert bench.status().state == "ready"
    assert len(entered) == 1
    assert source.calls == ["faces", "assignments"]


def test_people_order_named_first_then_by_face_count(corpus: Corpus) -> None:
    bench = loaded(corpus)
    page = bench.people(limit=500)
    names = [person.name for person in page.people if person.name]
    assert names == sorted(names, key=str.casefold)
    first_unnamed = next(i for i, person in enumerate(page.people) if person.name is None)
    assert all(person.name is not None for person in page.people[:first_unnamed])
    counts = [person.face_count for person in page.people[first_unnamed:]]
    assert counts == sorted(counts, reverse=True)
    assert all(person.face_count >= 1 for person in page.people)
    assert all(person.thumbnail_face_id for person in page.people)


def test_people_without_faces_are_left_out_and_feature_face_wins(corpus: Corpus) -> None:
    people = list(corpus.assignments.people)
    empty = PersonRecord("00000000-0000-4000-8000-0000000000aa", "Nobody", False)
    target = people[0]
    own_faces = [face for face, person in corpus.assignments.face_person.items() if person == target.id]
    featured = PersonRecord(target.id, target.name, target.is_hidden, own_faces[-1])
    assignments = AssignmentSnapshot([featured, empty, *people[1:]], corpus.assignments.face_person)
    bench = Workbench(FixtureSource(corpus.faces, assignments))
    bench.load()
    page = bench.people(limit=500)
    assert empty.id not in {person.id for person in page.people}
    assert page.total == len(people)
    assert bench.person(target.id).thumbnail_face_id == own_faces[-1]
    other = people[1]
    first_face = next(face for face, person in corpus.assignments.face_person.items() if person == other.id)
    assert bench.person(other.id).thumbnail_face_id == first_face


def test_people_query_matches_name_substring_or_id_prefix(corpus: Corpus) -> None:
    bench = loaded(corpus)
    assert {person.name for person in bench.people("person 1").people} >= {"Person 1"}
    assert all("person 1" in (person.name or "").casefold() for person in bench.people("PERSON 1").people)
    some = bench.people(limit=1).people[0]
    assert [person.id for person in bench.people(some.id).people] == [some.id]
    assert bench.people("no such name anywhere").total == 0


def test_people_paging_reports_the_total(corpus: Corpus) -> None:
    bench = loaded(corpus)
    everyone = bench.people(limit=500)
    page = bench.people(limit=10)
    assert page.total == everyone.total
    assert len(page.people) == 10
    assert page.people == everyone.people[:10]


def test_person_lookup(corpus: Corpus) -> None:
    bench = loaded(corpus)
    person = bench.person(corpus.largest_person[0])
    assert person.name == "Person 0"
    assert person.face_count == sum(1 for p in corpus.assignments.face_person.values() if p == person.id)
    with pytest.raises(UnknownIdError):
        bench.person("nobody")


def test_person_faces_by_date_then_by_distance_from_a_date(corpus: Corpus) -> None:
    bench = loaded(corpus)
    person_id = corpus.largest_person[0]
    by_date = bench.person_faces(person_id, None, 1000)
    dates = [face.photo_date for face in by_date.faces]
    assert dates == sorted(dates)
    assert by_date.total == len(by_date.faces) == bench.person(person_id).face_count
    middle = dates[len(dates) // 2]
    near = bench.person_faces(person_id, middle + timedelta(seconds=1), 1000)
    gaps = [abs(face.photo_date - (middle + timedelta(seconds=1))) for face in near.faces]
    assert gaps == sorted(gaps)
    assert {face.id for face in near.faces} == {face.id for face in by_date.faces}
    aware = datetime(2010, 1, 1, tzinfo=middle.astimezone().tzinfo)
    assert bench.person_faces(person_id, aware, 3).faces
    limited = bench.person_faces(person_id, None, 2)
    assert len(limited.faces) == 2
    assert limited.total == by_date.total
    with pytest.raises(UnknownIdError):
        bench.person_faces("nobody")


def test_asset_faces_lists_every_face_with_its_person(corpus: Corpus) -> None:
    bench = loaded(corpus)
    faces = corpus.faces
    multi = next(row for row in range(len(faces.assets)) if (faces.face_asset == row).sum() > 1)
    asset = faces.assets[multi]
    result = bench.asset_faces(asset.id)
    expected = {faces.face_ids[row] for row in range(len(faces.face_ids)) if faces.face_asset[row] == multi}
    assert {face.id for face in result.faces} == expected
    assert result.photo_date == asset.local_datetime
    by_name = {person.id: person for person in corpus.assignments.people}
    for face in result.faces:
        owner = corpus.assignments.face_person[face.id]
        assert face.person_id == owner
        if owner is not None:
            assert face.name == by_name[owner].name
            assert face.is_hidden == by_name[owner].is_hidden
        else:
            assert (face.name, face.is_hidden) == (None, False)
    with pytest.raises(UnknownIdError):
        bench.asset_faces("nope")


def test_face_and_has_asset(corpus: Corpus) -> None:
    bench = loaded(corpus)
    faces = corpus.faces
    row = 5
    face = bench.face(faces.face_ids[row])
    assert face.asset_id == faces.assets[int(faces.face_asset[row])].id
    assert face.box == tuple(int(v) for v in faces.boxes[row])
    assert (face.image_width, face.image_height) == tuple(int(v) for v in faces.image_sizes[row])
    assert bench.has_asset(face.asset_id)
    assert not bench.has_asset("nope")
    with pytest.raises(UnknownIdError):
        bench.face("nope")


def test_search_rereads_assignments_after_a_merge(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    bench = Workbench(stub.face_source())
    bench.load()
    anchor = corpus.largest_person[0]
    before = bench.search(anchor, 0.6).result
    person_candidates = [c for c in before.candidates if c.kind == "person" and c.person_id != anchor]
    assert person_candidates
    absorbed = person_candidates[0]
    generation = bench.status().assignment_generation
    client = ImmichClient(URL, KEY, transport=stub.transport())
    client.merge_people([anchor, str(absorbed.person_id)])
    after = bench.search(anchor, 0.6).result
    assert absorbed.person_id not in {c.person_id for c in after.candidates}
    assert after.anchor_faces == before.anchor_faces + absorbed.face_count
    assert bench.status().assignment_generation == generation + 1
    assert bench.status().people == len(corpus.assignments.people) - 1


def test_a_faces_rotate_edit_is_read_at_load_and_follows_every_refresh(corpus: Corpus) -> None:
    face_id = corpus.faces.face_ids[0]
    asset_id = corpus.faces.assets[int(corpus.faces.face_asset[0])].id
    edit = AssetEdit.rotated(270, 30, 40)
    source = FixtureSource(corpus.faces, replace(corpus.assignments, asset_edits={asset_id: edit}))
    bench = Workbench(source)
    assert bench.load().state == "ready"
    generation = bench.status().assignment_generation
    assert bench.face(face_id).edit == edit
    assert bench.asset_faces(asset_id).edit == edit
    other = next(asset.id for asset in corpus.faces.assets if asset.id != asset_id)
    assert bench.asset_faces(other).edit is None
    person = corpus.assignments.face_person[face_id]
    assert person is not None
    rows = bench.person_faces(person, limit=10_000).faces
    assert {row.id: row.edit for row in rows}[face_id] == edit
    assert all(row.edit == (edit if row.asset_id == asset_id else None) for row in rows)
    published = bench._lookup  # pyright: ignore[reportPrivateUsage]
    assert published is not None
    source.assignments = corpus.assignments
    assert bench.refresh().assignment_generation == generation
    assert bench.face(face_id).edit is None
    # A reader still holding the earlier snapshot sees that read's faces and edits together.
    assert published.face(face_id).edit == edit
    assert all(row.edit is None for row in bench.person_faces(person, limit=10_000).faces)


@pytest.mark.parametrize(
    ("version", "decides"),
    [("3.4.2", True), ("3.99.0", True), ("4.0.0", False), ("4.1.0", False), (None, False), ("garbled", False)],
)
def test_the_journal_fingerprint_follows_the_assignments_read_and_its_version(
    corpus: Corpus, version: str | None, decides: bool
) -> None:
    face_id = corpus.faces.face_ids[0]
    asset_id = corpus.faces.assets[int(corpus.faces.face_asset[0])].id
    journaled = replace(corpus.assignments, edit_fingerprints={asset_id: "print"}, immich_version=version)
    source = FixtureSource(corpus.faces, journaled)
    bench = Workbench(source)
    assert bench.load().state == "ready"
    expected = "print" if decides else None
    assert bench.face(face_id).journal_fingerprint == expected
    assert bench.asset_faces(asset_id).journal_fingerprint == expected
    other = next(asset.id for asset in corpus.faces.assets if asset.id != asset_id)
    assert bench.asset_faces(other).journal_fingerprint is None
    person = corpus.assignments.face_person[face_id]
    assert person is not None
    rows = bench.person_faces(person, limit=10_000).faces
    assert all(row.journal_fingerprint == (expected if row.asset_id == asset_id else None) for row in rows)
    source.assignments = corpus.assignments
    bench.refresh()
    assert bench.face(face_id).journal_fingerprint is None
    assert bench.asset_faces(asset_id).journal_fingerprint is None


def change(
    change_id: int, after: list[dict[str, object]], face_ids: list[str], outcome: str = "verified"
) -> EditChange:
    return EditChange(
        change_id, None, "2026-01-01T00:00:00+00:00", "a", "live", [], after, None, None, face_ids, outcome, None, None
    )


def test_journaled_faces_are_those_of_the_newest_landed_change_matching_the_edits() -> None:
    turned = [{"action": "rotate", "parameters": {"angle": 90}}]
    halved = [{"action": "rotate", "parameters": {"angle": 180}}]
    changes = [
        change(5, turned, ["refused"], "refused"),
        change(4, halved, ["half"]),
        change(3, turned, ["newest"], "interrupted"),
        change(2, turned, ["older"]),
    ]
    assert journaled_faces(changes, edits_fingerprint(turned)) == {"newest"}
    assert journaled_faces(changes, edits_fingerprint(halved)) == {"half"}
    assert journaled_faces(changes, edits_fingerprint([])) is None
    assert journaled_faces([], edits_fingerprint(turned)) is None


def test_the_journal_space_is_unedited_for_a_journaled_face_and_edited_for_a_later_one() -> None:
    assert journal_space("f1", frozenset({"f1"}), manual=False) == "unedited"
    assert journal_space("f2", frozenset({"f1"}), manual=False) == "edited"
    assert journal_space("f2", frozenset(), manual=False) == "edited"
    assert journal_space("f1", None, manual=False) is None


def test_the_journal_space_is_unedited_for_a_hand_drawn_face_whatever_the_journal_holds() -> None:
    assert journal_space("f2", frozenset({"f1"}), manual=True) == "unedited"
    assert journal_space("f2", frozenset(), manual=True) == "unedited"
    assert journal_space("f1", frozenset({"f1"}), manual=True) == "unedited"
    assert journal_space("f2", None, manual=True) is None


def test_a_hand_drawn_face_carries_its_source_on_each_face_read(corpus: Corpus) -> None:
    face_id = corpus.faces.face_ids[0]
    asset_id = corpus.faces.assets[int(corpus.faces.face_asset[0])].id
    bench = Workbench(FixtureSource(corpus.faces, replace(corpus.assignments, manual_faces=frozenset({face_id}))))
    assert bench.load().state == "ready"
    assert bench.face(face_id).manual
    assert {face.id for face in bench.asset_faces(asset_id).faces if face.manual} == {face_id}
    person = corpus.assignments.face_person[face_id]
    assert person is not None
    assert {row.id for row in bench.person_faces(person, limit=10_000).faces if row.manual} == {face_id}


def test_refresh_rereads_without_searching(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    bench = Workbench(stub.face_source())
    bench.load()
    generation = bench.refresh().assignment_generation
    assert bench.refresh().assignment_generation == generation
    people = bench.people(limit=500).people
    anchor, absorbed = (person.id for person in people[-2:])
    ImmichClient(URL, KEY, transport=stub.transport()).merge_people([anchor, absorbed])
    assert bench.refresh().assignment_generation == generation + 1
    with pytest.raises(UnknownIdError):
        bench.person(absorbed)


def test_search_unknown_anchor_and_bad_cap(corpus: Corpus) -> None:
    bench = loaded(corpus)
    with pytest.raises(UnknownIdError):
        bench.search("nobody", 0.3)
    with pytest.raises(ValueError, match="distance cap"):
        bench.search(corpus.largest_person[0], 0.0)


class RecordingSource:
    """Records every assignment snapshot the workbench reads, in the order it read them."""

    def __init__(self, inner: FaceSource) -> None:
        self.inner = inner
        self.seen: list[AssignmentSnapshot] = []

    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        return self.inner.load_faces(checkpoint, expect)

    def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
        return self.inner.load_faces_by_id(face_ids)

    def load_person_faces(self, person_ids: Sequence[str]) -> Mapping[str, Sequence[str]]:
        return self.inner.load_person_faces(person_ids)

    def load_assignments(self) -> AssignmentSnapshot:
        snapshot = self.inner.load_assignments()
        self.seen.append(snapshot)
        return snapshot


def snapshots_by_generation(seen: list[AssignmentSnapshot]) -> dict[int, AssignmentSnapshot]:
    """The generation moves exactly when a read differs from the one before it, and reads are serialized."""
    by_generation = {0: seen[0]}
    generation = 0
    for before, after in itertools.pairwise(seen):
        if after.people != before.people or after.face_person != before.face_person:
            generation += 1
        by_generation[generation] = after
    return by_generation


def test_searches_stay_consistent_while_assignments_change(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    assert stub.library is not None
    source = RecordingSource(stub.face_source())
    bench = Workbench(source)
    bench.load()
    anchors = [corpus.largest_person[i] for i in range(3)]
    pool = [pid for pid, person in stub.library.people.items() if person.name is None]
    client = ImmichClient(URL, KEY, transport=stub.transport())
    results: list[tuple[str, Searched]] = []
    errors: list[BaseException] = []
    merging = threading.Event()
    merging.set()

    def merge() -> None:
        try:
            for step in range(30):
                target = anchors[step % 3] if step % 2 == 0 else pool[2 * step]
                client.merge_people([target, pool[2 * step + 1]])
                time.sleep(0.003)
        except BaseException as error:
            errors.append(error)
        finally:
            merging.clear()

    def search(index: int) -> None:
        try:
            step = 0
            while merging.is_set() or step < 5:
                anchor = anchors[(index + step) % 3]
                step += 1
                try:
                    results.append((anchor, bench.search(anchor, 0.6)))
                except UnknownIdError:
                    continue
        except BaseException as error:
            errors.append(error)

    def refresh() -> None:
        try:
            while merging.is_set():
                bench.refresh()
                bench.people(limit=5)
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=merge), threading.Thread(target=refresh)]
    threads += [threading.Thread(target=search, args=(index,)) for index in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert errors == []
    by_generation = snapshots_by_generation(source.seen)
    assert len(results) > 10
    assert len({searched.assignment_generation for _, searched in results}) > 1
    for anchor, searched in results:
        snapshot = by_generation[searched.assignment_generation]
        holders = Counter(owner for owner in snapshot.face_person.values() if owner is not None)
        assert searched.result.anchor_faces == holders[anchor]
        for candidate in searched.result.candidates:
            if candidate.kind == "person":
                assert candidate.person_id is not None
                assert candidate.person_id in holders
                assert candidate.face_count == holders[candidate.person_id]
            else:
                assert snapshot.face_person[candidate.best_face.id] is None


def test_face_and_asset_lookups_do_not_wait_for_a_search(corpus: Corpus) -> None:
    bench = loaded(corpus)
    face = corpus.faces.face_ids[0]
    asset = corpus.faces.assets[0].id
    answers: list[object] = []
    with bench._lock:  # pyright: ignore[reportPrivateUsage]
        worker = threading.Thread(target=lambda: answers.extend([bench.face(face).id, bench.has_asset(asset)]))
        worker.start()
        worker.join(5)
        assert not worker.is_alive()
    assert answers == [face, True]


def test_assignment_reads_do_wait_for_the_lock(corpus: Corpus) -> None:
    bench = loaded(corpus)
    done = threading.Event()
    with bench._lock:  # pyright: ignore[reportPrivateUsage]
        worker = threading.Thread(target=lambda: (bench.people(), done.set()))
        worker.start()
        assert not done.wait(0.3)
    worker.join(5)
    assert done.is_set()


def test_a_moved_feature_face_is_no_thumbnail(corpus: Corpus) -> None:
    people = list(corpus.assignments.people)
    first, second = people[0], people[1]
    first_faces = [face for face, owner in corpus.assignments.face_person.items() if owner == first.id]
    second_faces = [face for face, owner in corpus.assignments.face_person.items() if owner == second.id]
    # The second person names a face that belongs to the first.
    stale = PersonRecord(second.id, second.name, second.is_hidden, first_faces[0])
    assignments = AssignmentSnapshot([people[0], stale, *people[2:]], corpus.assignments.face_person)
    bench = Workbench(FixtureSource(corpus.faces, assignments))
    bench.load()
    assert bench.person(second.id).thumbnail_face_id == second_faces[0]
    assert bench.person(second.id).thumbnail_face_id != first_faces[0]


class StepSource(HeldSource):
    """Holds the face load until released, and records which loads ran."""

    def __init__(self, inner: FaceSource, release: threading.Event) -> None:
        super().__init__(inner, release)
        self.calls: list[str] = []

    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        self.calls.append("faces")
        return super().load_faces(checkpoint, expect)

    def load_assignments(self) -> AssignmentSnapshot:
        self.calls.append("assignments")
        return super().load_assignments()


def test_cancel_during_a_load_ends_in_the_cancelled_state(corpus: Corpus) -> None:
    release = threading.Event()
    source = StepSource(FixtureSource(corpus.faces, corpus.assignments), release)
    bench = Workbench(source)
    bench.start()
    assert bench.status().expected_faces is None
    assert bench.cancel().state == "loading"
    release.set()
    assert bench.wait(10)
    status = bench.status()
    assert (status.state, status.error, status.faces) == ("cancelled", None, 0)
    # The flag is read between steps, so the step after the cancelled one never ran.
    assert source.calls == ["faces"]
    with pytest.raises(NotReady) as caught:
        bench.people()
    assert caught.value.state == "cancelled"


def test_the_loading_status_carries_the_count_the_source_reads(corpus: Corpus) -> None:
    release = threading.Event()
    source = HeldSource(FixtureSource(corpus.faces, corpus.assignments), release, after_count=True)
    bench = Workbench(source)
    bench.start()
    assert source.counted.wait(10)
    status = bench.status()
    assert (status.state, status.expected_faces) == ("loading", len(corpus.assignments.face_person))
    release.set()
    assert bench.wait(10)
    status = bench.status()
    assert (status.state, status.faces, status.expected_faces) == ("ready", len(corpus.faces.face_ids), None)


def test_a_cancelled_load_restarts_through_refresh_and_start(corpus: Corpus) -> None:
    release = threading.Event()
    source = StepSource(FixtureSource(corpus.faces, corpus.assignments), release)
    bench = Workbench(source)
    bench.start()
    bench.cancel()
    release.set()
    assert bench.wait(10)
    assert bench.refresh().state == "loading"
    assert bench.wait(10)
    assert bench.status().state == "ready"
    assert bench.status().faces == len(corpus.faces.face_ids)
    # A restart gets a fresh flag, so the earlier cancel does not stop it.
    assert source.calls == ["faces", "faces", "assignments"]


def test_cancel_when_not_loading_is_refused(corpus: Corpus) -> None:
    for bench in (Workbench(None, "no source"), loaded(corpus), Workbench(FailingSource())):
        bench.load()
        state = bench.status().state
        with pytest.raises(NotLoading) as caught:
            bench.cancel()
        assert caught.value.state == state


def without(snapshot: AssignmentSnapshot, face_ids: set[str]) -> AssignmentSnapshot:
    return AssignmentSnapshot(
        snapshot.people, {face: person for face, person in snapshot.face_person.items() if face not in face_ids}
    )


def assert_store_matches_source(bench: Workbench, source: FixtureSource) -> None:
    """Every face the source lists is in the store, with its own embedding and person, and no other face is."""
    store = bench._store  # pyright: ignore[reportPrivateUsage]
    assert store is not None
    listed = source.load_assignments()
    assert sorted(store.face_ids) == sorted(listed.face_person)
    assert store.face_index == {face_id: row for row, face_id in enumerate(store.face_ids)}
    database = {face_id: row for row, face_id in enumerate(source.faces.face_ids)}
    for face_id, row in store.face_index.items():
        raw = source.faces.embeddings[database[face_id]]
        assert np.allclose(store.embeddings[row], raw / np.linalg.norm(raw), atol=1e-6)
        person = listed.face_person[face_id]
        assert (store.people[int(store.face_person[row])].id if store.face_person[row] >= 0 else None) == person
        asset = source.faces.assets[int(source.faces.face_asset[database[face_id]])]
        assert store.assets[int(store.face_asset[row])] == asset
        assert store.boxes[row].tolist() == source.faces.boxes[database[face_id]].tolist()
    assert bench.status().faces == len(store.face_ids)
    assert bench._asset_index == {asset.id: row for row, asset in enumerate(store.assets)}  # pyright: ignore[reportPrivateUsage]


def churn_bench(corpus: Corpus, held_back: set[str], spare: int) -> tuple[Workbench, FixtureSource]:
    source = FixtureSource(corpus.faces, without(corpus.assignments, held_back), spare_rows=spare)
    bench = Workbench(source)
    assert bench.load().state == "ready"
    return bench, source


def test_a_refresh_appends_new_faces_into_spare_rows(corpus: Corpus) -> None:
    held_back = set(corpus.faces.face_ids[-3:])
    bench, source = churn_bench(corpus, held_back, spare=3)
    before = bench.status()
    anchor = corpus.largest_person[0]
    first = bench.search(anchor, 0.5)
    source.assignments = corpus.assignments
    status = bench.refresh()
    assert status.faces == before.faces + 3
    assert status.assignment_generation > before.assignment_generation
    assert_store_matches_source(bench, source)
    for face_id in held_back:
        assert bench.face(face_id).id == face_id
        assert bench.has_asset(bench.face(face_id).asset_id)
    again = bench.search(anchor, 0.5)
    assert again.assignment_generation > first.assignment_generation
    assert again.result is not first.result


def test_a_refresh_drops_vanished_faces_by_swap_remove(corpus: Corpus) -> None:
    bench, source = churn_bench(corpus, set(), spare=0)
    before = bench.status()
    gone = {corpus.faces.face_ids[0], corpus.faces.face_ids[5], corpus.faces.face_ids[-1]}
    assets_before = len(bench._store.assets)  # type: ignore[union-attr]  # pyright: ignore[reportPrivateUsage, reportOptionalMemberAccess]
    source.assignments = without(corpus.assignments, gone)
    status = bench.refresh()
    assert status.faces == before.faces - 3
    assert status.assignment_generation > before.assignment_generation
    assert_store_matches_source(bench, source)
    for face_id in gone:
        with pytest.raises(UnknownIdError):
            bench.face(face_id)
    # An asset left with no faces stays in the asset list.
    assert len(bench._store.assets) == assets_before  # type: ignore[union-attr]  # pyright: ignore[reportPrivateUsage, reportOptionalMemberAccess]


def test_new_and_vanished_faces_in_one_refresh(corpus: Corpus) -> None:
    ids = list(corpus.faces.face_ids)
    held_back = set(ids[-2:])
    bench, source = churn_bench(corpus, held_back, spare=2)
    source.assignments = without(corpus.assignments, set(ids[:3]))
    bench.refresh()
    assert_store_matches_source(bench, source)
    assert bench.face(ids[-1]).id == ids[-1]
    with pytest.raises(UnknownIdError):
        bench.face(ids[0])
    people = bench.people(limit=5)
    assert people.total > 0


def test_a_face_that_vanishes_between_the_two_reads_is_left_out(corpus: Corpus) -> None:
    ids = list(corpus.faces.face_ids)
    bench, source = churn_bench(corpus, {ids[-1]}, spare=1)

    class Racing:
        """Lists a face in the assignments but no longer has it when the face is fetched by id."""

        def __getattr__(self, name: str) -> object:
            return getattr(source, name)

        def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
            return source.load_faces_by_id([face_id for face_id in face_ids if face_id != ids[-1]])

        def load_person_faces(self, person_ids: Sequence[str]) -> Mapping[str, Sequence[str]]:
            return source.load_person_faces(person_ids)

    racing = Racing()
    bench._source = racing  # type: ignore[assignment]  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]
    edit = AssetEdit.rotated(90, 20, 10)
    source.assignments = replace(corpus.assignments, asset_edits={bench.face(ids[0]).asset_id: edit})
    bench.refresh()
    with pytest.raises(UnknownIdError):
        bench.face(ids[-1])
    assert bench.status().state == "ready"
    assert bench.face(ids[0]).edit == edit


class ReleasedFirst:
    """Checks, as the reload reads its faces, that the previous store is already gone."""

    def __init__(self, inner: FixtureSource) -> None:
        self.inner = inner
        self.previous: weakref.ref[FaceStore] | None = None
        self.freed: bool | None = None

    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        if self.previous is not None:
            self.freed = self.previous() is None
        return self.inner.load_faces(checkpoint, expect)

    def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
        return self.inner.load_faces_by_id(face_ids)

    def load_person_faces(self, person_ids: Sequence[str]) -> Mapping[str, Sequence[str]]:
        return self.inner.load_person_faces(person_ids)

    def load_assignments(self) -> AssignmentSnapshot:
        return self.inner.load_assignments()


def test_exhausted_capacity_releases_the_store_and_reloads(corpus: Corpus) -> None:
    held_back = set(corpus.faces.face_ids[-4:])
    inner = FixtureSource(corpus.faces, without(corpus.assignments, held_back), spare_rows=1)
    source = ReleasedFirst(inner)
    bench = Workbench(source)
    assert bench.load().state == "ready"
    store = bench._store  # pyright: ignore[reportPrivateUsage]
    assert store is not None
    source.previous = weakref.ref(store)
    del store
    inner.assignments = corpus.assignments
    inner.spare_rows = 2
    status = bench.refresh()
    assert status.state == "loading"
    with pytest.raises(NotReady) as caught:
        bench.people()
    assert caught.value.state == "loading"
    assert bench.wait(10)
    assert source.freed is True
    assert bench.status().state == "ready"
    assert bench.status().faces == len(corpus.faces.face_ids)
    assert_store_matches_source(bench, inner)
    assert bench._store.spare_rows == 2  # type: ignore[union-attr]  # pyright: ignore[reportPrivateUsage, reportOptionalMemberAccess]


def test_exhausted_capacity_on_a_search_answers_not_ready(corpus: Corpus) -> None:
    ids = list(corpus.faces.face_ids)
    bench, source = churn_bench(corpus, set(ids[-2:]), spare=0)
    source.assignments = corpus.assignments
    with pytest.raises(NotReady) as caught:
        bench.search(corpus.largest_person[0], 0.5)
    assert caught.value.state == "loading"
    assert bench.wait(10)
    assert bench.status().state == "ready"
    assert bench.status().faces == len(ids)


def test_an_empty_store_reloads_when_faces_appear(corpus: Corpus) -> None:
    source = FixtureSource(corpus.faces, AssignmentSnapshot([], {}), spare_rows=10)
    bench = Workbench(source)
    assert bench.load().state == "ready"
    assert bench.status().faces == 0
    source.assignments = corpus.assignments
    assert bench.refresh().state == "loading"
    assert bench.wait(10)
    assert bench.status().faces == len(corpus.faces.face_ids)


class CheckpointSource:
    """A face load that calls its checkpoint in a loop until released, as a long COPY does."""

    def __init__(self, inner: FixtureSource) -> None:
        self.inner = inner
        self.entered = threading.Event()
        self.release = threading.Event()
        self.checkpoints = 0

    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        self.entered.set()
        deadline = time.monotonic() + 5
        while not self.release.is_set() and time.monotonic() < deadline:
            checkpoint()
            self.checkpoints += 1
            time.sleep(0.005)
        return self.inner.load_faces(checkpoint, expect)

    def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
        return self.inner.load_faces_by_id(face_ids)

    def load_person_faces(self, person_ids: Sequence[str]) -> Mapping[str, Sequence[str]]:
        return self.inner.load_person_faces(person_ids)

    def load_assignments(self) -> AssignmentSnapshot:
        raise AssertionError("a cancelled load never reaches the assignments")


def test_cancel_stops_a_load_inside_the_faces_read(corpus: Corpus) -> None:
    source = CheckpointSource(FixtureSource(corpus.faces, corpus.assignments))
    bench = Workbench(source)
    bench.start()
    assert source.entered.wait(5)
    bench.cancel()
    assert bench.wait(5)
    assert bench.status().state == "cancelled"
    assert source.checkpoints > 0
    with pytest.raises(NotReady):
        bench.people()


def test_a_merge_view_lists_every_face_the_source_holds_for_a_person(corpus: Corpus) -> None:
    person, other = corpus.largest_person[0], corpus.largest_person[1]
    hidden = "f0f0f0f0-0000-4000-8000-000000000001"
    bench = Workbench(FixtureSource(corpus.faces, corpus.assignments, outside_store={hidden: person}))
    assert bench.load().state == "ready"
    store_faces = [face for face, owner in corpus.assignments.face_person.items() if owner == person]
    other_faces = [face for face, owner in corpus.assignments.face_person.items() if owner == other]
    view = bench.merge_view([person, other, "missing"], [hidden], every_face_of=[person])
    assert view.people[person].face_ids == (*store_faces, hidden)
    assert view.people[other].face_ids == tuple(other_faces)
    assert "missing" not in view.people
    assert hidden not in view.faces
    assert bench.merge_view([person], []).people[person].face_ids == tuple(store_faces)


def test_exhausted_capacity_on_a_merge_view_answers_not_ready(corpus: Corpus) -> None:
    ids = list(corpus.faces.face_ids)
    bench, source = churn_bench(corpus, {ids[-1]}, spare=0)
    source.assignments = corpus.assignments
    with pytest.raises(NotReady) as caught:
        bench.merge_view([corpus.largest_person[0]], [ids[0]])
    assert caught.value.state == "loading"
    assert bench.wait(10)
    assert bench.merge_view([], [ids[-1]]).faces[ids[-1]].id == ids[-1]


class ChangingDuringLoad:
    """Changes the assignments each time the faces are read, as Immich does while a long COPY runs."""

    def __init__(self, inner: FixtureSource, changes: list[AssignmentSnapshot]) -> None:
        self.inner = inner
        self.changes = changes
        self.face_loads = 0

    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        snapshot = self.inner.load_faces(checkpoint, expect)
        self.face_loads += 1
        if self.changes:
            self.inner.assignments = self.changes.pop(0)
        return snapshot

    def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
        return self.inner.load_faces_by_id(face_ids)

    def load_person_faces(self, person_ids: Sequence[str]) -> Mapping[str, Sequence[str]]:
        return self.inner.load_person_faces(person_ids)

    def load_assignments(self) -> AssignmentSnapshot:
        return self.inner.load_assignments()


def test_a_face_added_between_the_two_load_reads_still_loads(corpus: Corpus) -> None:
    held_back = set(corpus.faces.face_ids[-2:])
    inner = FixtureSource(corpus.faces, without(corpus.assignments, held_back), spare_rows=2)
    bench = Workbench(ChangingDuringLoad(inner, [corpus.assignments]))
    status = bench.load()
    assert (status.state, status.faces) == ("ready", len(corpus.faces.face_ids))
    assert status.assignment_generation == 0
    assert_store_matches_source(bench, inner)


def test_a_face_removed_between_the_two_load_reads_still_loads(corpus: Corpus) -> None:
    gone = set(corpus.faces.face_ids[:2])
    inner = FixtureSource(corpus.faces, corpus.assignments)
    bench = Workbench(ChangingDuringLoad(inner, [without(corpus.assignments, gone)]))
    status = bench.load()
    assert (status.state, status.faces) == ("ready", len(corpus.faces.face_ids) - 2)
    assert_store_matches_source(bench, inner)


def test_faces_added_beyond_the_spare_rows_run_the_load_again(corpus: Corpus) -> None:
    held_back = set(corpus.faces.face_ids[-3:])
    inner = FixtureSource(corpus.faces, without(corpus.assignments, held_back), spare_rows=1)
    source = ChangingDuringLoad(inner, [corpus.assignments])
    bench = Workbench(source)
    status = bench.load()
    assert (status.state, status.faces) == ("ready", len(corpus.faces.face_ids))
    assert source.face_loads == 2
    assert_store_matches_source(bench, inner)


def test_a_face_set_that_never_settles_ends_in_the_error_state(corpus: Corpus) -> None:
    held_back = list(corpus.faces.face_ids[-4:])
    inner = FixtureSource(corpus.faces, without(corpus.assignments, set(held_back)), spare_rows=0)
    growing = [without(corpus.assignments, set(held_back[n:])) for n in range(1, 4)]
    source = ChangingDuringLoad(inner, growing)
    status = Workbench(source).load()
    assert status.state == "error"
    assert status.error is not None
    assert "kept changing" in status.error
    assert source.face_loads == 3


class SlowLookupSource:
    """A prefetching source whose lookup blocks until released, as a slow or unreachable Immich does."""

    def __init__(self, inner: FaceSource, entered: threading.Event, release: threading.Event) -> None:
        self.inner = inner
        self.entered = entered
        self.release = release
        self.reads: list[AssignmentPrefetch | None] = []
        self.armed = False

    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        return self.inner.load_faces(checkpoint, expect)

    def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
        return self.inner.load_faces_by_id(face_ids)

    def load_person_faces(self, person_ids: Sequence[str]) -> Mapping[str, Sequence[str]]:
        return self.inner.load_person_faces(person_ids)

    def prefetch_assignments(self) -> AssignmentPrefetch:
        if self.armed:
            self.entered.set()
            assert self.release.wait(10)
        return AssignmentPrefetch(["asset-1"], "3.4.2")

    def load_assignments(self, prefetched: AssignmentPrefetch | None = None) -> AssignmentSnapshot:
        self.reads.append(prefetched)
        return self.inner.load_assignments()


def test_a_slow_lookup_does_not_hold_the_lock_and_its_answer_reaches_the_read(corpus: Corpus) -> None:
    entered, release = threading.Event(), threading.Event()
    source = SlowLookupSource(FixtureSource(corpus.faces, corpus.assignments), entered, release)
    bench = Workbench(source)
    assert bench.load().state == "ready"
    source.reads.clear()
    source.armed = True
    anchor = corpus.largest_person[0]
    searches = [threading.Thread(target=bench.search, args=(anchor, 0.6)) for _ in range(2)]
    for thread in searches:
        thread.start()
    try:
        assert entered.wait(10)
        done = threading.Event()

        def other_route() -> None:
            bench.people()
            done.set()

        threading.Thread(target=other_route).start()
        assert done.wait(5), "the lookup holds the workbench lock"
        assert source.reads == []
    finally:
        release.set()
        for thread in searches:
            thread.join(10)
    assert source.reads == [AssignmentPrefetch(["asset-1"], "3.4.2")] * 2


class OrderedLookupSource(SlowLookupSource):
    """A source whose first lookup stalls and answers an older journal than the second."""

    def __init__(self, inner: FaceSource, entered: threading.Event, release: threading.Event) -> None:
        super().__init__(inner, entered, release)
        self.lookups = 0
        self.second_applied = threading.Event()

    def prefetch_assignments(self) -> AssignmentPrefetch:
        if not self.armed:
            return AssignmentPrefetch([], None)
        self.lookups += 1
        if self.lookups == 1:
            self.entered.set()
            assert self.release.wait(10)
            return AssignmentPrefetch(["old"], None, 1)
        return AssignmentPrefetch(["new"], None, 2)

    def load_assignments(self, prefetched: AssignmentPrefetch | None = None) -> AssignmentSnapshot:
        if prefetched is not None and prefetched.journaled == ["new"]:
            self.second_applied.set()
        return super().load_assignments(prefetched)


def test_a_read_that_waited_does_not_apply_lookups_older_than_the_last_read(corpus: Corpus) -> None:
    entered, release = threading.Event(), threading.Event()
    source = OrderedLookupSource(FixtureSource(corpus.faces, corpus.assignments), entered, release)
    bench = Workbench(source)
    assert bench.load().state == "ready"
    source.reads.clear()
    source.armed = True
    first = threading.Thread(target=bench.refresh)
    first.start()
    try:
        assert entered.wait(10)
        bench.refresh()
        assert source.second_applied.is_set()
    finally:
        release.set()
        first.join(10)
    assert source.reads == [AssignmentPrefetch(["new"], None, 2)] * 2


class DescendingLookupSource(SlowLookupSource):
    """A source whose each lookup answers an older journal read than the one before."""

    def __init__(self, inner: FaceSource) -> None:
        super().__init__(inner, threading.Event(), threading.Event())
        self.lookups = 0

    def prefetch_assignments(self) -> AssignmentPrefetch:
        self.lookups += 1
        return AssignmentPrefetch([f"lookup-{self.lookups}"], None, 10 - self.lookups)


def test_a_load_records_its_lookups_so_a_later_read_with_older_ones_reuses_them(corpus: Corpus) -> None:
    source = DescendingLookupSource(FixtureSource(corpus.faces, corpus.assignments))
    bench = Workbench(source)
    assert bench.load().state == "ready"
    bench.refresh()
    assert [read.journaled for read in source.reads if read is not None] == [["lookup-1"], ["lookup-1"]]


class AscendingLookupSource(DescendingLookupSource):
    """A source whose each lookup answers a newer journal read than the one before."""

    def prefetch_assignments(self) -> AssignmentPrefetch:
        self.lookups += 1
        return AssignmentPrefetch([f"lookup-{self.lookups}"], None, self.lookups)


def test_a_read_that_met_a_loading_store_takes_its_lookups_again_once_ready(
    corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = AscendingLookupSource(FixtureSource(corpus.faces, corpus.assignments))
    bench = Workbench(source)
    assert bench.load().state == "ready"
    source.reads.clear()
    real_prefetch = bench._prefetch
    calls: list[int] = []

    def raced_prefetch() -> AssignmentPrefetch | None:
        calls.append(1)
        if len(calls) == 1:
            return None
        assert not bench._lock.locked()
        return real_prefetch()

    monkeypatch.setattr(bench, "_prefetch", raced_prefetch)
    bench.refresh()
    assert len(calls) == 2
    assert source.lookups == 2
    assert [read.journaled for read in source.reads if read is not None] == [["lookup-2"]]


def test_a_read_on_a_store_that_is_not_ready_is_refused_without_taking_lookups(corpus: Corpus) -> None:
    source = AscendingLookupSource(FixtureSource(corpus.faces, corpus.assignments))
    bench = Workbench(source)
    refused: list[type[BaseException]] = []

    def read() -> None:
        for call in (lambda: bench.search(corpus.largest_person[0], 0.6), lambda: bench.merge_view([], [])):
            try:
                call()
            except NotReady:
                refused.append(NotReady)

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    thread.join(10)
    assert not thread.is_alive(), "a read on a store that is not ready did not return"
    assert refused == [NotReady, NotReady]
    assert source.lookups == 0


def test_a_read_that_found_the_store_ready_takes_its_lookups_once(corpus: Corpus) -> None:
    source = AscendingLookupSource(FixtureSource(corpus.faces, corpus.assignments))
    bench = Workbench(source)
    assert bench.load().state == "ready"
    assert source.lookups == 1
    bench.refresh()
    assert source.lookups == 2


def test_a_read_retakes_its_lookups_at_most_once(corpus: Corpus, monkeypatch: pytest.MonkeyPatch) -> None:
    source = AscendingLookupSource(FixtureSource(corpus.faces, corpus.assignments))
    bench = Workbench(source)
    assert bench.load().state == "ready"
    source.reads.clear()
    calls: list[int] = []

    def empty_prefetch() -> AssignmentPrefetch | None:
        calls.append(1)
        return None

    monkeypatch.setattr(bench, "_prefetch", empty_prefetch)
    thread = threading.Thread(target=bench.refresh, daemon=True)
    thread.start()
    thread.join(10)
    assert not thread.is_alive(), "the retake did not stop"
    assert len(calls) == 2
    assert [read.journaled for read in source.reads if read is not None] == [["lookup-1"]]
