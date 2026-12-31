import math
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from support import library_stub, make_app, wait_for
from synthetic import Corpus

from immich_merge import grouping, workbench
from immich_merge.candidates import FaceRef
from immich_merge.face_store import AssignmentSnapshot, FixtureSource
from immich_merge.grouping import (
    Grouper,
    GroupingInput,
    TooManyLinks,
    build_groups,
    compute_groups,
    group_majority,
    group_single,
    link_people,
)
from immich_merge.workbench import NotReady, Workbench

CAPS = (0.3, 0.45)


def circle(
    counts_and_ids: list[tuple[str, int]], angles: list[float], created: list[float] | None = None
) -> GroupingInput:
    """One face per listed angle on the unit circle, in a 2-D space, one person per entry."""
    vectors = np.array([[np.cos(a), np.sin(a)] for a in angles], dtype=np.float32)
    return GroupingInput(
        generation=0,
        embeddings=vectors,
        person_of_face=np.arange(len(angles), dtype=np.intp),
        person_ids=tuple(person for person, _ in counts_and_ids),
        face_counts=tuple(count for _, count in counts_and_ids),
        created=tuple(created or [math.inf] * len(angles)),
        representatives=tuple(FaceRef(f"face-{person}", "asset", (0, 0, 1, 1)) for person, _ in counts_and_ids),
        dimension=2,
    )


def names(data: GroupingInput, members: list[list[int]]) -> set[frozenset[str]]:
    return {frozenset(data.person_ids[p] for p in group) for group in members}


def chain() -> GroupingInput:
    """Three people in a row. Neighbors are 0.134 apart and the ends 0.5, so at cap 0.2 only neighbors link."""
    step = np.pi / 6
    return circle([("a", 5), ("b", 5), ("c", 5)], [0.0, step, 2 * step])


def test_single_linkage_chains_unlike_people_and_majority_does_not() -> None:
    data = chain()
    edges = link_people(data, 0.2)
    assert set(edges.to_dict()) == {(0, 1), (1, 2)}
    assert names(data, group_single(data, edges)) == {frozenset("abc")}
    assert names(data, group_majority(data, edges)) == {frozenset("ab"), frozenset("c")}


def test_majority_needs_more_than_half_of_the_members() -> None:
    step = np.pi / 12
    data = circle([("a", 9), ("b", 8), ("c", 7), ("d", 1)], [0.0, step, 2 * step, 3 * step])
    edges = link_people(data, 0.2)
    assert names(data, group_majority(data, edges)) == {frozenset("abcd")}
    assert (0, 3) not in edges.to_dict()
    narrow = link_people(data, 0.06)
    assert names(data, group_majority(data, narrow)) == {frozenset("ab"), frozenset("cd")}


def test_groups_are_sorted_with_target_and_max_distance() -> None:
    step = np.pi / 30
    data = circle(
        [("p3", 4), ("p1", 10), ("p2", 10), ("x", 3), ("y", 2), ("z", 40)],
        [0.0, step, 2 * step, 1.5, 1.5 + step, 3.0],
        created=[5.0, 200.0, 100.0, math.inf, math.inf, math.inf],
    )
    edges = link_people(data, 0.2)
    groups = build_groups(data, edges, group_single(data, edges))
    assert [[person.id for person in group.people] for group in groups] == [["p2", "p1", "p3"], ["x", "y"]]
    assert [group.total_faces for group in groups] == [24, 5]
    assert [group.target_id for group in groups] == ["p2", "x"]
    assert groups[1].max_distance == pytest.approx(1 - np.cos(step), abs=1e-5)
    assert groups[0].max_distance == pytest.approx(1 - np.cos(2 * step), abs=1e-5)
    assert groups[0].people[0].face.id == "face-p2"


def test_a_tie_with_no_creation_time_goes_to_the_lowest_id() -> None:
    step = np.pi / 30
    data = circle([("p2", 7), ("p1", 7)], [0.0, step], created=[math.inf, math.inf])
    links = link_people(data, 0.2)
    assert build_groups(data, links, group_single(data, links))[0].target_id == "p1"
    older = circle([("p2", 7), ("p1", 7)], [0.0, step], created=[1.0, math.inf])
    assert build_groups(older, links, group_single(older, links))[0].target_id == "p2"


def test_a_lone_person_is_not_a_group() -> None:
    data = circle([("a", 1), ("b", 1)], [0.0, 3.0])
    assert compute_groups(data, 0.3, "majority").groups == ()
    assert compute_groups(data, 0.3, "single").groups == ()


def test_no_faces_gives_no_links() -> None:
    data = replace(chain(), embeddings=np.empty((0, 2), dtype=np.float32), person_of_face=np.empty(0, dtype=np.intp))
    assert len(link_people(data, 0.3)) == 0


def eligible(bench: Workbench) -> GroupingInput:
    with bench._lock:  # pyright: ignore[reportPrivateUsage]
        store = bench._store  # pyright: ignore[reportPrivateUsage]
        assert store is not None
        return bench._grouping_input(store)  # pyright: ignore[reportPrivateUsage]


def loaded(corpus: Corpus) -> Workbench:
    bench = Workbench(FixtureSource(corpus.faces, corpus.assignments))
    assert bench.load().state == "ready"
    return bench


def brute_links(data: GroupingInput, cap: float) -> dict[tuple[int, int], float]:
    faces = data.embeddings.astype(np.float64)
    distance = 1.0 - faces @ faces.T
    owner = data.person_of_face
    best: dict[tuple[int, int], float] = {}
    for row, column in zip(*np.nonzero(distance <= cap), strict=True):
        first, second = sorted((int(owner[int(row)]), int(owner[int(column)])))
        if first != second:
            key = (first, second)
            best[key] = min(best.get(key, 2.0), float(distance[row, column]))
    return best


@pytest.mark.parametrize("cap", CAPS)
@pytest.mark.parametrize("block_cells", [64 * 1024 * 1024, 9000])
def test_links_match_brute_force(corpus: Corpus, cap: float, block_cells: int) -> None:
    data = eligible(loaded(corpus))
    found = link_people(data, cap, block_cells).to_dict()
    expected = brute_links(data, cap)
    edge_zone = {key for key, value in brute_links(data, cap + 1e-4).items() if value > cap - 1e-4}
    assert set(found) | edge_zone >= set(expected)
    assert set(found) <= set(brute_links(data, cap + 1e-4))
    assert len(expected) > 50
    everything = brute_links(data, 2.0)
    for key, value in found.items():
        assert value == pytest.approx(everything[key], abs=1e-5)


def test_only_unnamed_visible_people_with_faces_are_grouped(corpus: Corpus) -> None:
    bench = loaded(corpus)
    data = eligible(bench)
    people = {person.id: person for person in corpus.assignments.people}
    assert any(person.name for person in people.values())
    assert any(person.is_hidden for person in people.values())
    assert set(data.person_ids) == {p for p, person in people.items() if person.name is None and not person.is_hidden}
    assert data.embeddings.shape[0] == sum(data.face_counts)
    result = compute_groups(data, 0.45, "majority")
    for group in result.groups:
        for person in group.people:
            assert people[person.id].name is None
            assert not people[person.id].is_hidden


def test_loose_faces_are_left_out(corpus: Corpus) -> None:
    data = eligible(loaded(corpus))
    loose = sum(1 for person in corpus.assignments.face_person.values() if person is None)
    assert loose > 0
    assert data.embeddings.shape[0] <= len(corpus.faces.face_ids) - loose


def test_the_groups_recover_identities_at_a_tight_cap(corpus: Corpus) -> None:
    bench = loaded(corpus)
    result = compute_groups(eligible(bench), 0.3, "majority")
    identity = {
        corpus.faces.face_ids[row]: int(corpus.identity_of_face[row]) for row in range(len(corpus.faces.face_ids))
    }
    assert result.groups
    for group in result.groups:
        assert len({identity[person.face.id] for person in group.people}) == 1


def test_a_running_run_reports_progress_and_the_result_is_cached(corpus: Corpus) -> None:
    bench = loaded(corpus)
    started = bench.start_grouping(0.3, "majority")
    assert started.state == "running"
    assert bench.start_grouping(0.3, "majority").state in ("running", "done")
    wait_for(lambda: bench.grouping_status().state == "done", what="the grouping run")
    status = bench.grouping_status()
    assert status.groups is not None
    result = bench.grouping_result(0.3, "majority")
    assert result is not None
    assert len(result.groups) == status.groups
    assert bench.grouping_result(0.45, "majority") is None
    assert bench.grouping_result(0.3, "single") is None
    assert bench.start_grouping(0.3, "majority").state == "done"
    assert bench.grouping_result(0.3, "majority") is result


def test_a_change_of_assignments_drops_the_cached_result(corpus: Corpus) -> None:
    source = FixtureSource(corpus.faces, corpus.assignments)
    bench = Workbench(source)
    bench.load()
    bench.start_grouping(0.3, "majority")
    wait_for(lambda: bench.grouping_status().state == "done", what="the grouping run")
    before = bench.grouping_result(0.3, "majority")
    assert before is not None
    group = before.groups[0]
    donor, receiver = group.people[1].id, group.people[0].id
    moved = {face: (receiver if person == donor else person) for face, person in source.assignments.face_person.items()}
    source.assignments = AssignmentSnapshot(
        people=[person for person in source.assignments.people if person.id != donor],
        face_person=moved,
        asset_edits=source.assignments.asset_edits,
    )
    assert bench.grouping_result(0.3, "majority") is None
    assert bench.start_grouping(0.3, "majority").state == "running"
    wait_for(lambda: bench.grouping_status().state == "done", what="the second run")
    after = bench.grouping_result(0.3, "majority")
    assert after is not None
    assert after.assignment_generation > before.assignment_generation
    assert all(donor not in {p.id for p in g.people} for g in after.groups)


def hold_runs(monkeypatch: pytest.MonkeyPatch, release: threading.Event, fail: bool = False) -> None:
    """Make a run wait for `release` before it links, then link as usual or fail."""
    original = grouping.link_people

    def held(*args: Any, **kwargs: Any) -> Any:
        release.wait(5)
        if fail:
            raise RuntimeError("the product failed")
        return original(*args, **kwargs)

    monkeypatch.setattr(grouping, "link_people", held)


def test_a_new_request_replaces_a_run_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    hold_runs(monkeypatch, release)
    data = chain()
    grouper = Grouper()
    grouper.start(0.2, "majority", 0, lambda: data)
    assert grouper.status().state == "running"
    grouper.start(0.2, "single", 0, lambda: data)
    release.set()
    wait_for(lambda: grouper.status().state == "done", what="the replacing run")
    assert grouper.wait(5)
    assert grouper.status().method == "single"
    assert grouper.cached(0.2, "majority", 0) is None
    assert grouper.cached(0.2, "single", 0) is not None


def test_a_failed_run_is_an_error_state(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    release.set()
    hold_runs(monkeypatch, release, fail=True)
    grouper = Grouper()
    grouper.start(0.2, "majority", 0, chain)
    wait_for(lambda: grouper.status().state == "error", what="the failed run")
    assert grouper.status().error == "the product failed"


def test_stop_cancels_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    hold_runs(monkeypatch, release)
    grouper = Grouper()
    started = grouper.start(0.2, "majority", 0, chain).run
    assert grouper.stop().state == "running"
    release.set()
    wait_for(lambda: grouper.status().state == "cancelled", what="the stopped run")
    assert grouper.status().run == started
    assert grouper.cached(0.2, "majority", 0) is None


def test_grouping_before_the_store_is_ready_is_refused() -> None:
    with pytest.raises(NotReady):
        Workbench(None, "not built").start_grouping(0.3, "majority")


def test_endpoints(tmp_path: Path, corpus: Corpus) -> None:
    client, bench = make_app(tmp_path, library_stub(corpus))
    assert client.get("/api/groups/status").json()["state"] == "idle"
    assert client.get("/api/groups?cap=0.3").status_code == 404
    started = client.post("/api/groups", json={"cap": 0.3})
    assert started.status_code == 202
    assert started.json()["cap"] == 0.3
    assert started.json()["method"] == "majority"
    wait_for(lambda: client.get("/api/groups/status").json()["state"] == "done", what="the grouping run")
    status = client.get("/api/groups/status").json()
    assert set(status) == {
        "run",
        "state",
        "cap",
        "method",
        "assignment_generation",
        "done",
        "total",
        "seconds",
        "error",
        "groups",
    }
    body = client.get("/api/groups?cap=0.3").json()
    assert body["cap"] == 0.3
    assert len(body["groups"]) == status["groups"] > 0
    totals = [group["total_faces"] for group in body["groups"]]
    assert totals == sorted(totals, reverse=True)
    first = body["groups"][0]
    assert first["target_id"] == first["people"][0]["id"]
    assert set(first["people"][0]) == {"id", "face_count", "face"}
    assert set(first["people"][0]["face"]) == {"id", "asset_id", "box"}
    assert len(first["people"]) >= 2
    assert body["assignment_generation"] == bench.status().assignment_generation
    assert client.post("/api/groups/stop", json={}).json()["state"] == "done"


def test_endpoint_errors(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    assert client.post("/api/groups", json={"cap": 0}).status_code == 422
    assert client.post("/api/groups", json={"cap": 1.5}).status_code == 422
    assert client.post("/api/groups", json={"method": "other"}).status_code == 422
    assert client.post("/api/groups", json={"nope": 1}).status_code == 422
    assert client.get("/api/groups?cap=2").status_code == 422
    assert client.post("/api/groups/stop", json={"x": 1}).status_code == 422
    unready, _ = make_app(tmp_path, library_stub(corpus), Workbench(None, "reading faces is not built"))
    assert unready.post("/api/groups", json={}).status_code == 503
    assert unready.get("/api/groups").status_code == 503


def reload_bench(corpus: Corpus) -> tuple[Workbench, FixtureSource]:
    """A bench whose next refresh exhausts the spare rows, so it releases the store and reloads."""
    held_back = set(corpus.faces.face_ids[-4:])
    snapshot = corpus.assignments
    source = FixtureSource(
        corpus.faces,
        AssignmentSnapshot(
            snapshot.people, {face: person for face, person in snapshot.face_person.items() if face not in held_back}
        ),
        spare_rows=1,
    )
    bench = Workbench(source)
    assert bench.load().state == "ready"
    return bench, source


def test_a_reload_drops_the_grouping_result(corpus: Corpus) -> None:
    bench, source = reload_bench(corpus)
    bench.start_grouping(0.3, "majority")
    wait_for(lambda: bench.grouping_status().state == "done", what="the grouping run")
    assert bench.grouping_result(0.3, "majority") is not None
    source.assignments = corpus.assignments
    source.spare_rows = 2
    assert bench.refresh().state == "loading"
    assert bench.grouping_status().state == "idle"
    assert bench.wait(10)
    assert bench.grouping_result(0.3, "majority") is None
    assert bench.grouping_status().state == "idle"


def test_a_run_in_flight_across_a_reset_never_caches() -> None:
    reached = threading.Event()
    release = threading.Event()

    def before_store() -> None:
        reached.set()
        release.wait(5)

    grouper = Grouper(before_store=before_store)
    grouper.start(0.2, "majority", 0, chain)
    assert reached.wait(5)
    grouper.reset()
    release.set()
    assert grouper.wait(5)
    assert grouper.status().state == "idle"
    assert grouper.cached(0.2, "majority", 0) is None


def test_a_stop_during_the_final_reduce_ends_the_link_step(monkeypatch: pytest.MonkeyPatch, corpus: Corpus) -> None:
    data = eligible(loaded(corpus))
    original = grouping._reduce  # pyright: ignore[reportPrivateUsage]
    calls: list[int] = []

    def counting(*args: Any) -> Any:
        calls.append(1)
        return original(*args)

    monkeypatch.setattr(grouping, "_reduce", counting)
    link_people(data, 0.3, 9000)
    last = len(calls)
    assert last > 2
    stopped = threading.Event()
    calls.clear()

    def stopping(*args: Any) -> Any:
        calls.append(1)
        if len(calls) == last:
            stopped.set()
        return original(*args)

    def checkpoint() -> None:
        if stopped.is_set():
            raise grouping.GroupingCancelled

    monkeypatch.setattr(grouping, "_reduce", stopping)
    with pytest.raises(grouping.GroupingCancelled):
        link_people(data, 0.3, 9000, checkpoint=checkpoint)
    assert stopped.is_set()


def test_single_linkage_checks_for_a_stop_each_round_and_along_the_walk() -> None:
    links = link_people(chain(), 0.2)

    def stop() -> None:
        raise grouping.GroupingCancelled

    with pytest.raises(grouping.GroupingCancelled):
        group_single(chain(), links, stop)
    count = 2500
    people = [(f"p{number:05d}", 1) for number in range(count)]
    data = circle(people, [number * 2 * np.pi / count for number in range(count)])
    calls: list[int] = []
    group_single(data, link_people(data, 0.00001), lambda: calls.append(1))
    assert len(calls) >= 4


def test_a_reset_during_the_grouping_phase_ends_the_run_before_the_groups_are_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grouper = Grouper()
    original = grouping.METHODS["majority"]
    built: list[int] = []

    def resetting(data: GroupingInput, links: grouping.Links, checkpoint: Any) -> Any:
        grouper.reset()
        return original(data, links, checkpoint)

    def building(*_args: object) -> None:
        built.append(1)

    monkeypatch.setitem(grouping.METHODS, "majority", resetting)
    monkeypatch.setattr(grouping, "build_groups", building)
    grouper.start(0.2, "majority", 0, chain)
    assert grouper.wait(5)
    assert grouper.status().state == "idle"
    assert built == []


def test_the_link_limit_ends_a_run_in_the_error_state() -> None:
    grouper = Grouper(max_links=1)
    grouper.start(0.2, "majority", 0, chain)
    wait_for(lambda: grouper.status().state == "error", what="the limited run")
    assert "lower the distance cap" in (grouper.status().error or "")
    with pytest.raises(TooManyLinks):
        link_people(chain(), 0.2, max_links=1)
    assert len(link_people(chain(), 0.2, max_links=2)) == 2


def test_faces_with_no_people_group_to_nothing(tmp_path: Path, corpus: Corpus) -> None:
    source = FixtureSource(corpus.faces, AssignmentSnapshot([], dict.fromkeys(corpus.faces.face_ids)))
    bench = Workbench(source)
    assert bench.load().state == "ready"
    assert bench.status().faces > 0
    bench.start_grouping(0.3, "majority")
    wait_for(lambda: bench.grouping_status().state == "done", what="the grouping run")
    result = bench.grouping_result(0.3, "majority")
    assert result is not None
    assert (result.eligible_people, result.groups) == (0, ())
    client, _ = make_app(tmp_path, library_stub(corpus), bench)
    assert client.post("/api/groups", json={"cap": 0.3}).status_code == 202
    wait_for(lambda: client.get("/api/groups/status").json()["state"] == "done", what="the endpoint run")
    assert client.get("/api/groups?cap=0.3").json()["groups"] == []


def test_a_start_right_after_a_stop_launches_a_new_run(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    hold_runs(monkeypatch, release)
    grouper = Grouper()
    first = grouper.start(0.2, "majority", 0, chain).run
    assert grouper.stop().run == first
    assert grouper.status().state == "running"
    second = grouper.start(0.2, "majority", 0, chain).run
    assert first is not None and second is not None and first != second
    release.set()
    wait_for(lambda: grouper.status().state == "done", what="the new run")
    assert grouper.status().run == second
    assert grouper.cached(0.2, "majority", 0) is not None


def test_progress_is_reported_while_a_run_is_held(monkeypatch: pytest.MonkeyPatch, corpus: Corpus) -> None:
    reached = threading.Event()
    release = threading.Event()
    original = grouping.link_people

    def watched(data: GroupingInput, cap: float, block_cells: int, progress: Any, max_links: int, **rest: Any) -> Any:
        def held(done: int, total: int) -> None:
            progress(done, total)
            reached.set()
            release.wait(5)

        return original(data, cap, block_cells, held, max_links, **rest)

    monkeypatch.setattr(grouping, "link_people", watched)
    data = eligible(loaded(corpus))
    grouper = Grouper(block_cells=9000)
    grouper.start(0.3, "majority", 0, lambda: data)
    assert reached.wait(5)
    status = grouper.status()
    assert status.state == "running"
    assert 0 < status.done <= status.total
    assert status.total > 1
    release.set()
    wait_for(lambda: grouper.status().state == "done", what="the released run")


def test_the_grouping_cap_is_held_to_the_limit_with_its_own_default(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    assert client.post("/api/groups", json={"cap": 0.51}).status_code == 422
    assert client.get("/api/groups?cap=0.51").status_code == 422
    assert client.post("/api/groups", json={"cap": 0.5}).status_code == 202
    assert client.post("/api/groups", json={}).json()["cap"] == 0.3
    wait_for(lambda: client.get("/api/groups/status").json()["state"] == "done", what="the default run")
    assert client.get("/api/groups").json()["cap"] == 0.3


def test_a_reload_waits_for_a_held_grouping_run_before_it_reads_the_faces(
    monkeypatch: pytest.MonkeyPatch, corpus: Corpus
) -> None:
    seen: list[bool] = []

    class Watching(FixtureSource):
        def load_faces(self, checkpoint: Any, expect: Any = None) -> Any:
            thread = bench._grouper._thread  # pyright: ignore[reportPrivateUsage]
            seen.append(thread is not None and thread.is_alive())
            return super().load_faces(checkpoint, expect)

    held_back = set(corpus.faces.face_ids[-4:])
    snapshot = corpus.assignments
    source = Watching(
        corpus.faces,
        AssignmentSnapshot(
            snapshot.people, {face: person for face, person in snapshot.face_person.items() if face not in held_back}
        ),
        spare_rows=1,
    )
    bench = Workbench(source)
    assert bench.load().state == "ready"
    seen.clear()
    release = threading.Event()
    hold_runs(monkeypatch, release)
    joins: list[bool] = []
    wait = bench._grouper.wait  # pyright: ignore[reportPrivateUsage]

    def joining(timeout: float | None = None) -> bool:
        thread = bench._grouper._thread  # pyright: ignore[reportPrivateUsage]
        joins.append(thread is not None and thread.is_alive())
        release.set()
        return wait(timeout)

    monkeypatch.setattr(bench._grouper, "wait", joining)  # pyright: ignore[reportPrivateUsage]
    bench.start_grouping(0.3, "majority")
    assert bench.grouping_status().state == "running"
    source.assignments = corpus.assignments
    source.spare_rows = 2
    assert bench.refresh().state == "loading"
    assert bench.wait(10)
    assert joins == [True]
    assert seen == [False]
    assert bench.grouping_status().state == "idle"


def test_a_cached_start_supersedes_a_run_in_flight_for_other_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    grouper = Grouper()
    grouper.start(0.2, "single", 0, chain)
    wait_for(lambda: grouper.status().state == "done", what="the first run")
    release = threading.Event()
    hold_runs(monkeypatch, release)
    grouper.start(0.2, "majority", 0, chain)
    assert grouper.status().method == "majority"
    served = grouper.start(0.2, "single", 0, chain)
    assert (served.state, served.method) == ("done", "single")
    release.set()
    assert grouper.wait(5)
    assert (grouper.status().state, grouper.status().method) == ("done", "single")
    assert grouper.cached(0.2, "majority", 0) is None


def test_the_stub_library_keeps_creation_times(corpus: Corpus) -> None:
    people = {person.id: person.created_at for person in library_stub(corpus).face_source().load_assignments().people}
    assert people == {person.id: person.created_at for person in corpus.assignments.people}
    assert all(created is not None for created in people.values())


def test_a_change_of_assignments_cancels_a_run_in_flight(monkeypatch: pytest.MonkeyPatch, corpus: Corpus) -> None:
    source = FixtureSource(corpus.faces, corpus.assignments)
    bench = Workbench(source)
    bench.load()
    release = threading.Event()
    hold_runs(monkeypatch, release)
    bench.start_grouping(0.3, "majority")
    assert bench.grouping_status().state == "running"
    thread = bench._grouper._thread  # pyright: ignore[reportPrivateUsage]
    assert thread is not None
    donor = next(person.id for person in corpus.assignments.people if person.name is None and not person.is_hidden)
    receiver = next(
        person.id
        for person in corpus.assignments.people
        if person.id != donor and person.name is None and not person.is_hidden
    )
    source.assignments = AssignmentSnapshot(
        people=[person for person in source.assignments.people if person.id != donor],
        face_person={
            face: (receiver if person == donor else person) for face, person in source.assignments.face_person.items()
        },
        asset_edits=source.assignments.asset_edits,
    )
    assert bench.refresh().state == "ready"
    assert bench.grouping_status().state == "idle"
    release.set()
    thread.join(5)
    assert not thread.is_alive()
    assert bench.grouping_result(0.3, "majority") is None


def test_the_reduce_matches_a_brute_force_minimum_per_key() -> None:
    rng = np.random.default_rng(3)
    keys = rng.integers(0, 400, 5000).astype(np.int64)
    distance = rng.random(5000).astype(np.float32)
    found_keys, found = grouping._reduce(keys, distance)  # pyright: ignore[reportPrivateUsage]
    expected = {int(key): float(distance[keys == key].min()) for key in np.unique(keys)}
    assert dict(zip(found_keys.tolist(), found.tolist(), strict=True)) == expected
    assert found_keys.tolist() == sorted(expected)
    empty_keys, empty = grouping._reduce(keys[:0], distance[:0])  # pyright: ignore[reportPrivateUsage]
    assert empty_keys.size == empty.size == 0


def test_a_reload_keeps_waiting_through_slices_and_warns(
    monkeypatch: pytest.MonkeyPatch, corpus: Corpus, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[bool] = []

    class Watching(FixtureSource):
        def load_faces(self, checkpoint: Any, expect: Any = None) -> Any:
            thread = bench._grouper._thread  # pyright: ignore[reportPrivateUsage]
            seen.append(thread is not None and thread.is_alive())
            return super().load_faces(checkpoint, expect)

    held_back = set(corpus.faces.face_ids[-4:])
    snapshot = corpus.assignments
    source = Watching(
        corpus.faces,
        AssignmentSnapshot(
            snapshot.people, {face: person for face, person in snapshot.face_person.items() if face not in held_back}
        ),
        spare_rows=1,
    )
    bench = Workbench(source)
    assert bench.load().state == "ready"
    seen.clear()
    release = threading.Event()
    hold_runs(monkeypatch, release)
    monkeypatch.setattr(workbench, "GROUPING_JOIN_SECONDS", 0.05)
    waits: list[bool] = []
    wait = bench._grouper.wait  # pyright: ignore[reportPrivateUsage]

    def slicing(timeout: float | None = None) -> bool:
        ended = wait(timeout)
        waits.append(ended)
        if not ended:
            release.set()
        return ended

    monkeypatch.setattr(bench._grouper, "wait", slicing)  # pyright: ignore[reportPrivateUsage]
    bench.start_grouping(0.3, "majority")
    source.assignments = corpus.assignments
    source.spare_rows = 2
    with caplog.at_level("WARNING", logger=workbench.logger.name):
        assert bench.refresh().state == "loading"
        assert bench.wait(10)
    assert waits[0] is False
    assert waits[-1] is True
    assert any("still stopping" in record.message for record in caplog.records)
    assert seen == [False]


def test_a_reload_waits_for_a_replaced_run_too(monkeypatch: pytest.MonkeyPatch, corpus: Corpus) -> None:
    seen: list[bool] = []
    captured: list[Any] = []

    class Watching(FixtureSource):
        def load_faces(self, checkpoint: Any, expect: Any = None) -> Any:
            seen.append(any(thread.is_alive() for thread in captured))
            return super().load_faces(checkpoint, expect)

    held_back = set(corpus.faces.face_ids[-4:])
    snapshot = corpus.assignments
    source = Watching(
        corpus.faces,
        AssignmentSnapshot(
            snapshot.people, {face: person for face, person in snapshot.face_person.items() if face not in held_back}
        ),
        spare_rows=1,
    )
    bench = Workbench(source)
    assert bench.load().state == "ready"
    seen.clear()
    release = threading.Event()
    hold_runs(monkeypatch, release)
    bench.start_grouping(0.3, "majority")
    bench.start_grouping(0.3, "single")
    captured.extend(bench._grouper._threads)  # pyright: ignore[reportPrivateUsage]
    assert len(captured) == 2
    wait = bench._grouper.wait  # pyright: ignore[reportPrivateUsage]

    def joining(timeout: float | None = None) -> bool:
        release.set()
        return wait(timeout)

    monkeypatch.setattr(bench._grouper, "wait", joining)  # pyright: ignore[reportPrivateUsage]
    source.assignments = corpus.assignments
    source.spare_rows = 2
    assert bench.refresh().state == "loading"
    assert bench.wait(10)
    assert seen == [False]


def test_a_replacing_run_waits_for_its_predecessor_before_it_links(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    entered = threading.Event()
    threads: list[threading.Thread] = []
    alive_at_entry: list[bool] = []
    original = grouping.link_people

    def tracked(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.current_thread())
        if len(threads) == 1:
            entered.set()
            release.wait(5)
        else:
            alive_at_entry.append(threads[0].is_alive())
        return original(*args, **kwargs)

    monkeypatch.setattr(grouping, "link_people", tracked)
    grouper = Grouper()
    grouper.start(0.2, "majority", 0, chain)
    assert entered.wait(5)
    grouper.start(0.2, "single", 0, chain)
    assert grouper.status().state == "running"
    release.set()
    wait_for(lambda: grouper.status().state == "done", what="the replacing run")
    assert alive_at_entry == [False]
    assert grouper.wait(5)


def test_a_wait_counts_a_finished_run_until_its_thread_has_ended(monkeypatch: pytest.MonkeyPatch) -> None:
    finished = threading.Event()
    release = threading.Event()
    original = Grouper._run  # pyright: ignore[reportPrivateUsage]

    def lingering(self: Grouper, *args: Any) -> None:
        original(self, *args)
        finished.set()
        release.wait(5)

    monkeypatch.setattr(Grouper, "_run", lingering)
    grouper = Grouper()
    grouper.start(0.2, "majority", 0, chain)
    assert finished.wait(5)
    assert grouper.status().state == "done"
    assert not grouper.wait(0)
    release.set()
    assert grouper.wait(5)
    grouper.start(0.2, "single", 0, chain)
    assert len(grouper._threads) == 1  # pyright: ignore[reportPrivateUsage]
    assert grouper.wait(5)
