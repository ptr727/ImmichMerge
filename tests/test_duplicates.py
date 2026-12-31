"""The duplicate search, its candidates, its queue and answers, and the `/api/duplicates` routes."""

import json
import sqlite3
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any, Literal

import duplicate_bench as bench
import numpy as np
import pytest
import stub_server
from fake_reads import FakeReads
from fastapi.testclient import TestClient
from numpy.typing import NDArray
from PIL import Image
from stub_immich import KeyRecord, StubAsset, StubImmich
from support import KEY, FakeImages, assert_timed, asset_id, make_env, png, user_state, wait_for
from test_duplicate_engines import graded, textured_scene

from immich_merge import duplicates, state
from immich_merge.api import NO_DATABASE_URL, Dependencies, create_app
from immich_merge.config import SettingsStore
from immich_merge.duplicate_engines import ENGINES, Verdict
from immich_merge.duplicates import DuplicateEnvironment, Duplicates
from immich_merge.immich_client import ImmichClient, ImmichError
from immich_merge.immich_schema import SMART_SEARCH_MISSING, SMART_SEARCH_NOT_GRANTED, DatabaseStatus
from immich_merge.orientation import DuplicateImage, SuspectError
from immich_merge.postgres_source import EmbeddingChunk
from immich_merge.state import MIGRATIONS, DuplicateChoice, DuplicatePair, open_state
from immich_merge.workbench import Workbench

DIMENSION = 64


def unit(*values: tuple[int, float]) -> NDArray[np.float32]:
    vector = np.zeros(DIMENSION, dtype=np.float32)
    for index, value in values:
        vector[index] = value
    return vector


def random_vectors(count: int, dimension: int = 256) -> dict[str, NDArray[np.float32]]:
    rows = np.random.default_rng(1).normal(size=(count, dimension)).astype(np.float32)
    return {asset_id(n + 1): row for n, row in enumerate(rows)}


def test_normalize_gives_unit_rows_and_keeps_a_zero_row() -> None:
    out = duplicates.normalize_rows(np.array([[3.0, 4.0], [0.0, 0.0]]))
    assert out[0].tolist() == pytest.approx([0.6, 0.8])
    assert out[1].tolist() == [0.0, 0.0]


class FakeEngine:
    """An engine that answers at once, with `outcome` chosen per call."""

    def __init__(self, name: str = "alignment", version: int = 1) -> None:
        self.name = name
        self.version = version
        self.calls = 0
        self.outcome: Any = "same"
        self.measures: dict[str, float] = {"inliers": 0.0, "tiles": 0.0}
        self.release = threading.Event()
        self.release.set()
        self.reached = threading.Event()

    def compare(self, first: Image.Image, second: Image.Image) -> Verdict:
        del first, second
        self.calls += 1
        self.reached.set()
        assert self.release.wait(10)
        return Verdict(self.outcome, 0.5, None, dict(self.measures))


PREVIEW = png(textured_scene(1, 64, 48))


class Library:
    """Assets with chosen vectors and duplicate groups, and a search over them with one instant engine.

    It creates `state.db` first, as the app does at startup, so no search meets one that is not there yet.
    """

    def __init__(
        self,
        config_dir: Path,
        vectors: Mapping[str, NDArray[np.float32]],
        groups: Mapping[str, str] | None = None,
        engines: Sequence[FakeEngine] | None = None,
    ) -> None:
        held = groups or {}
        self.config_dir = config_dir
        open_state(config_dir).close()
        self.reads = FakeReads(dict(vectors))
        self.stub = StubImmich(
            assets={asset: StubAsset(size=(64, 48), duplicate_id=held.get(asset)) for asset in vectors}
        )
        self.images = FakeImages({asset: PREVIEW for asset in vectors})
        self.engines = {engine.name: engine for engine in engines or [FakeEngine()]}
        self.search = self.build()

    def build(self, photos: Callable[[Sequence[str]], Mapping[str, state.Photo]] | None = None) -> Duplicates:
        environment = DuplicateEnvironment(self.reads, self.stub.suspect_reads(), lambda: self.images)
        return Duplicates(
            user_state(self.config_dir), environment, "not configured", self.engines, photos=photos or self.photos
        )

    def photos(self, asset_ids: Sequence[str]) -> Mapping[str, state.Photo]:
        with self.stub.suspect_reads().open() as session:
            return session.photos(asset_ids)

    def run(self) -> dict[str, Any]:
        self.search.find()
        self.search.join(60)
        return self.search.document()

    def pairs(self) -> list[DuplicatePair]:
        return [
            pair for pair, _ in state.duplicate_pairs(user_state(self.config_dir), duplicates.engine_key(self.engines))
        ]


def twins(cosines: Sequence[float]) -> dict[str, NDArray[np.float32]]:
    """One pair of assets for each cosine, orthogonal to every other pair."""
    vectors: dict[str, NDArray[np.float32]] = {}
    for n, cosine in enumerate(cosines):
        vectors[asset_id(2 * n + 1)] = unit((2 * n, 1.0))
        vectors[asset_id(2 * n + 2)] = unit((2 * n, cosine), (2 * n + 1, float(np.sqrt(1 - cosine**2))))
    return vectors


def key(one: int, other: int) -> tuple[str, str]:
    return duplicates.pair_key(asset_id(one), asset_id(other))


@pytest.mark.parametrize(
    ("available", "total", "taken"),
    [
        ([100, 100, 100, 100], 40, [10, 10, 10, 10]),
        ([100, 1, 100, 100], 40, [13, 1, 13, 13]),
        ([0, 0, 2, 100], 40, [0, 0, 2, 38]),
        ([1, 1, 1, 1], 40, [1, 1, 1, 1]),
        ([5, 5, 5, 5], 0, [0, 0, 0, 0]),
    ],
)
def test_a_short_band_gives_its_share_to_the_others(available: list[int], total: int, taken: list[int]) -> None:
    assert duplicates.spread(available, total) == taken


def test_each_lower_band_gives_at_most_its_share() -> None:
    scored = {key(2 * n, 2 * n + 1): score for n, score in enumerate([0.86] * 80 + [0.91, 0.94] + [0.99] * 300)}
    chosen = duplicates.band_pairs(scored, 200, 0)
    assert sorted(scored[pair] for pair in chosen) == [0.86] * 50 + [0.91, 0.94] + [0.99] * 148


def test_a_group_gives_at_most_its_cap_of_unknown_pairs() -> None:
    images = [DuplicateImage(asset_id(n), 4, 3, "large") for n in range(1, 11)]
    images += [DuplicateImage(asset_id(n), 4, 3, "small") for n in (20, 21)]
    found = duplicates.group_pairs(images, set(), 0)
    assert len(found) == duplicates.GROUP_PAIR_CAP + 1
    assert key(20, 21) in found
    again = duplicates.group_pairs(images, set(found), 1)
    assert again
    assert not set(again) & set(found)


def test_a_large_group_is_walked_once_and_each_seed_reaches_other_pairs() -> None:
    images = [DuplicateImage(asset_id(n), 4, 3, "large") for n in range(1, 20_001)]
    first = duplicates.group_pairs(images, set(), 0)
    assert len(first) == duplicates.GROUP_PAIR_CAP
    assert duplicates.group_pairs(images, set(), 0) == first
    assert not set(duplicates.group_pairs(images, set(), 1)) & set(first)
    later = duplicates.group_pairs(images, set(first), 0)
    assert len(later) == duplicates.GROUP_PAIR_CAP
    assert not set(later) & set(first)


def test_neighbors_are_the_nearest_three_above_the_floor_and_never_the_asset_itself() -> None:
    ids = [asset_id(n) for n in range(1, 8)]
    cosines = [1.0, 0.99, 0.98, 0.97, 0.96, 0.84, 0.0]
    matrix = np.stack([unit((0, c), (n + 1, float(np.sqrt(1 - c**2)))) for n, c in enumerate(cosines)])
    chunks = [EmbeddingChunk(ids[start : start + 2], matrix[start : start + 2]) for start in range(0, len(ids), 2)]
    found = duplicates.neighbor_pairs(ids[:1], matrix[:1], chunks)
    assert set(found) == {key(1, 2), key(1, 3), key(1, 4)}
    assert found[key(1, 2)] == pytest.approx(0.99)


def test_a_search_queues_group_pairs_and_clip_neighbors_once(tmp_path: Path) -> None:
    library = Library(tmp_path, twins([0.87, 0.91, 0.5]), {asset_id(5): "g", asset_id(6): "g"})
    document = library.run()
    assert (document["state"], document["done"], document["total"], document["error"]) == ("finished", 3, 3, None)
    assert_timed(document)
    assert document["limit"] == duplicates.RUN_PAIRS
    found = {(pair.first, pair.second): pair for pair in library.pairs()}
    assert set(found) == {key(1, 2), key(3, 4), key(5, 6)}
    assert found[key(5, 6)].source == "immich"
    assert found[key(5, 6)].clip_score == pytest.approx(0.5)
    assert found[key(1, 2)].source == "clip"
    assert found[key(1, 2)].first_size == (64, 48)
    assert document["waiting"] == 3


def test_an_asset_with_no_stored_vector_is_not_paired(tmp_path: Path) -> None:
    library = Library(tmp_path, twins([0.9]), {asset_id(1): "g", asset_id(2): "g"})
    del library.reads.stored[asset_id(2)]
    assert library.run()["total"] == 0


def test_the_next_search_takes_the_next_seed_and_proposes_no_pair_twice(tmp_path: Path) -> None:
    library = Library(tmp_path, twins([0.9, 0.95]))
    assert library.run()["total"] == 2
    library.search.answer(*key(1, 2), "skip")
    document = library.run()
    assert (document["total"], library.reads.seeds) == (0, [0, 1])
    restarted = library.build()
    restarted.find()
    restarted.join(10)
    assert library.reads.seeds == [0, 1, 2]


def measured(**changed: float) -> dict[str, float]:
    """The alignment measures of two copies of one size with nothing changed between them."""
    return {"inliers": 100.0, "tiles": 10.0, "cover": 1.0, "area": 1.0, "lab": 0.0, "turn": 0.0} | changed


UNALIGNED = {"inliers": 0.0, "tiles": 0.0}
EDITED = [measured(lab=1.0), measured(lab=9.0), measured(cover=0.5), measured(turn=90.0)]
"""The measures of a resized, a graded, a cropped, and a rotated copy."""


def verdicts(outcomes: Sequence[str], measures: Mapping[str, float]) -> dict[str, Any]:
    return {
        name: {"outcome": outcome, "measures": dict(measures)}
        for name, outcome in zip(("alignment", "signature"), outcomes, strict=True)
    }


def shrink_budgets(monkeypatch: pytest.MonkeyPatch, compare: int, queue: int) -> None:
    monkeypatch.setattr(duplicates, "COMPARE_PAIRS", compare)
    monkeypatch.setattr(duplicates, "GROUP_PAIRS", compare // 2)
    monkeypatch.setattr(duplicates, "RUN_PAIRS", queue)


def grouped_and_neighbors(grouped: int, neighbors: int) -> tuple[dict[str, NDArray[np.float32]], dict[str, str]]:
    """Pairs in duplicate groups that are no CLIP neighbors, then pairs of CLIP neighbors that are in no group."""
    vectors = twins([0.5] * grouped + [0.97] * neighbors)
    groups = {asset_id(n): f"group {(n - 1) // 2}" for n in range(1, 2 * grouped + 1)}
    return vectors, groups


def test_a_search_compares_no_more_than_its_cap_and_half_from_groups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shrink_budgets(monkeypatch, compare=12, queue=100)
    vectors, groups = grouped_and_neighbors(10, 10)
    library = Library(tmp_path, vectors, groups)
    document = library.run()
    assert (document["done"], document["total"], document["queued"]) == (12, 12, 12)
    sources = [pair.source for pair in library.pairs()]
    assert (sources.count("immich"), sources.count("clip")) == (6, 6)


def test_a_search_ends_once_it_has_queued_its_cap_with_both_sources_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shrink_budgets(monkeypatch, compare=100, queue=4)
    vectors, groups = grouped_and_neighbors(8, 8)
    engine = FakeEngine()
    library = Library(tmp_path, vectors, groups, engines=[engine])
    document = library.run()
    assert [document[name] for name in ("state", "done", "total", "queued")] == ["finished", 4, 16, 4]
    assert engine.calls == 4
    sources = [pair.source for pair in library.pairs()]
    assert (sources.count("immich"), sources.count("clip")) == (2, 2)


def test_the_sources_are_compared_in_turn_and_the_longer_ends_the_list() -> None:
    def candidates(*numbers: int) -> list[duplicates.Candidate]:
        return [duplicates.Candidate(key(n, n + 1), "clip", 0.9, (1, 1), (1, 1)) for n in numbers]

    mixed = duplicates.alternated(candidates(1, 3, 5), candidates(11))
    assert mixed == candidates(1, 11, 3, 5)
    assert duplicates.alternated([], candidates(11, 13)) == candidates(11, 13)


@pytest.mark.parametrize(
    ("outcome", "measures", "kind"),
    [
        ("same", measured(), duplicates.CAPPED_IDENTICAL),
        ("different", measured(), duplicates.CAPPED_DIFFERENT),
        ("different", measured(cover=0.5), duplicates.CAPPED_DIFFERENT),
        ("different", UNALIGNED, duplicates.CAPPED_UNALIGNED),
    ],
)
def test_each_cap_holds_back_its_kind_past_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, measures: dict[str, float], kind: str
) -> None:
    monkeypatch.setattr(duplicates, "QUEUE_CAPS", {**duplicates.QUEUE_CAPS, kind: 2})
    engine = FakeEngine()
    engine.outcome, engine.measures = outcome, measures
    library = Library(tmp_path, twins([0.97] * 5), engines=[engine])
    document = library.run()
    assert [document[name] for name in ("state", "done", "total", "queued", "waiting")] == ["finished", 5, 5, 2, 2]
    again = library.run()
    assert (again["total"], again["queued"]) == (3, 2)


@pytest.mark.parametrize(
    ("outcomes", "measures"),
    [
        (("unsure", "unsure"), measured()),
        (("same", "unsure"), measured()),
        (("different", "unsure"), UNALIGNED),
        (("same", "different"), measured()),
        (("different", "same"), UNALIGNED),
        (("same", "same"), UNALIGNED),
        *[(("same", "same"), edited) for edited in EDITED],
    ],
)
def test_no_cap_holds_a_pair_that_may_be_an_edited_copy(outcomes: tuple[str, str], measures: dict[str, float]) -> None:
    assert duplicates.capped_kind(verdicts(outcomes, measures), (64, 48), (64, 48)) is None


def test_two_copies_of_different_recorded_sizes_are_not_capped_as_identical() -> None:
    assert duplicates.capped_kind(verdicts(("same", "same"), measured()), (64, 48), (32, 24)) is None


def test_the_capped_kinds_cannot_fill_the_queue_alone() -> None:
    assert sum(duplicates.QUEUE_CAPS.values()) < duplicates.RUN_PAIRS


def test_a_search_takes_few_likely_identical_group_pairs_and_leaves_the_rest_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(duplicates, "LIKELY_IDENTICAL_PAIRS", 2)
    vectors = twins([1.0] * 5 + [0.998, 1.0])
    groups = {asset_id(n): f"group {(n - 1) // 2}" for n in range(1, 15)}
    library = Library(tmp_path, vectors, groups)
    library.stub.assets[asset_id(14)].size = (32, 24)
    assert library.run()["total"] == 4
    found = {(pair.first, pair.second): pair.source for pair in library.pairs()}
    assert set(found.values()) == {"immich"}
    assert {key(11, 12), key(13, 14)} <= set(found)


def test_likely_identical_neighbors_are_limited_with_no_duplicate_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(duplicates, "LIKELY_IDENTICAL_PAIRS", 2)
    library = Library(tmp_path, twins([1.0] * 6 + [1.0, 0.998]))
    library.stub.assets[asset_id(14)].size = (32, 24)
    assert library.run()["total"] == 4
    found = {(pair.first, pair.second) for pair in library.pairs()}
    assert {key(13, 14), key(15, 16)} <= found


@pytest.mark.parametrize("identical_groups", [1, 2])
def test_the_likely_identical_limit_holds_across_both_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, identical_groups: int
) -> None:
    """A group of three copies has a third pair that only the neighbors give."""
    monkeypatch.setattr(duplicates, "LIKELY_IDENTICAL_PAIRS", 2 * identical_groups)
    vectors = {asset_id(3 * group + n + 1): unit((group, 1.0)) for group in range(3) for n in range(3)}
    groups = {asset_id(n): f"group {(n - 1) // 3}" for n in range(1, 10)}
    library = Library(tmp_path, vectors, groups)
    assert library.run()["total"] == 2 * identical_groups


def test_group_pairs_left_unread_stay_within_the_likely_identical_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(duplicates, "LIKELY_IDENTICAL_PAIRS", 3)
    shrink_budgets(monkeypatch, compare=8, queue=100)
    monkeypatch.setattr(duplicates, "GROUP_PAIRS", 2)
    groups = {asset_id(n): f"group {(n - 1) // 2}" for n in range(1, 13)}
    library = Library(tmp_path, twins([1.0] * 6), groups)
    assert library.run()["total"] == 3
    sources = [pair.source for pair in library.pairs()]
    assert (sources.count("immich"), sources.count("clip")) == (2, 1)


@pytest.mark.parametrize(
    ("available", "total", "taken"),
    [
        ([500, 500, 500, 5000], 1000, [50, 50, 50, 850]),
        ([10, 500, 500, 5000], 1000, [10, 50, 50, 890]),
        ([500, 500, 500, 100], 1000, [300, 300, 300, 100]),
        ([20, 500, 500, 100], 1000, [20, 440, 440, 100]),
        ([10, 10, 10, 10], 1000, [10, 10, 10, 10]),
        ([500, 500, 500, 500], 90, [30, 30, 30, 0]),
    ],
)
def test_the_top_band_takes_what_the_lower_ones_leave(available: list[int], total: int, taken: list[int]) -> None:
    assert duplicates.band_counts(available, total) == taken


def test_the_chosen_neighbors_are_mixed_across_the_bands() -> None:
    low = {key(2 * n, 2 * n + 1): 0.86 for n in range(1, 2001)}
    high = {key(2 * n, 2 * n + 1): 0.99 for n in range(2001, 2051)}
    chosen = duplicates.band_pairs(low | high, 100, 0)
    assert chosen == duplicates.band_pairs(low | high, 100, 0)
    assert 10 < sum(pair in high for pair in chosen[:50]) < 40


def test_a_stop_ends_the_search_after_the_pair_in_hand(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.release.clear()
    library = Library(tmp_path, twins([0.9, 0.95, 0.97]), engines=[engine])
    library.search.find()
    assert engine.reached.wait(10)
    with pytest.raises(SuspectError) as refused:
        library.search.find()
    assert refused.value.status == 409
    with pytest.raises(SuspectError, match="Another duplicate search is running"):
        library.search.stop("0" * 32)
    library.search.stop(library.search.document()["run"])
    engine.release.set()
    library.search.join(10)
    document = library.search.document()
    assert (document["state"], document["done"], document["total"]) == ("stopped", 1, 3)
    assert_timed(document)
    assert (document["queued"], document["waiting"]) == (1, 1)
    with pytest.raises(SuspectError):
        library.search.stop()


class HandoverGuard:
    """A guard whose first release in the thread that made it ends the running search and starts another."""

    def __init__(self, search: Duplicates, engine: FakeEngine) -> None:
        self.search = search
        self.engine = engine
        self.lock = threading.Lock()
        self.owner = threading.get_ident()
        self.next: str | None = None
        self.used = False

    def __enter__(self) -> None:
        self.lock.acquire()

    def __exit__(self, *_error: object) -> None:
        self.lock.release()
        if self.used or threading.get_ident() != self.owner:
            return
        self.used = True
        self.engine.release.set()
        self.search.join(10)
        self.next = self.search.find()["run"]


@pytest.mark.parametrize("request_name", ["find", "stop"])
def test_a_request_answers_for_its_own_search_where_another_starts_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request_name: Literal["find", "stop"]
) -> None:
    engine = FakeEngine()
    engine.release.clear()
    library = Library(tmp_path, twins([0.9, 0.95]), engines=[engine])
    run = None
    if request_name == "stop":
        run = library.search.find()["run"]
        assert engine.reached.wait(10)
    guard = HandoverGuard(library.search, engine)
    monkeypatch.setattr(library.search, "_guard", guard)
    document = library.search.find() if run is None else library.search.stop(run)
    library.search.join(10)
    assert document["state"] == "running"
    assert guard.next not in (None, document["run"])
    assert run in (None, document["run"])
    assert library.search.document()["run"] == guard.next


def test_a_shutdown_stops_a_search_and_refuses_the_next(tmp_path: Path) -> None:
    engine = FakeEngine()
    engine.release.clear()
    library = Library(tmp_path, twins([0.9, 0.95]), engines=[engine])
    library.search.find()
    assert engine.reached.wait(10)
    library.search.begin_shutdown()
    engine.release.set()
    library.search.join(10)
    assert library.search.document()["state"] == "stopped"
    with pytest.raises(SuspectError) as refused:
        library.search.find()
    assert refused.value.status == 503


def test_ten_failed_pairs_in_a_row_end_the_search(tmp_path: Path) -> None:
    library = Library(tmp_path, twins([0.9] * 12))
    library.images.failures = {asset: ImmichError("gone", 404) for asset in library.images.previews}
    document = library.run()
    assert document["state"] == "failed"
    assert "in a row" in document["error"]
    assert_timed(document)
    assert document["skipped"] == {"immich refused the preview": 10}
    assert document["done"] == 10


def test_a_failed_pair_is_counted_and_the_search_goes_on(tmp_path: Path) -> None:
    library = Library(tmp_path, twins([0.9, 0.95]))
    library.images.previews[asset_id(1)] = b"not a picture"
    document = library.run()
    assert (document["state"], document["done"], document["queued"]) == ("finished", 2, 1)
    assert document["waiting"] == 1
    assert document["skipped"] == {"undecodable preview": 1}


class ReadingGuard:
    """A guard that reads the document after each release, so no state between two updates goes unread."""

    def __init__(self, search: Duplicates) -> None:
        self.search = search
        self.lock = threading.Lock()
        self.reading = False
        self.counts: list[tuple[int, int]] = []

    def __enter__(self) -> None:
        self.lock.acquire()

    def __exit__(self, *_error: object) -> None:
        self.lock.release()
        if not self.reading:
            self.reading = True
            document = self.search.document()
            self.counts.append((document["done"], sum(document["skipped"].values())))
            self.reading = False


@pytest.mark.parametrize("failing", [(1, 5), tuple(range(1, 24, 2))])
def test_no_document_counts_more_failed_pairs_than_done_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: tuple[int, ...]
) -> None:
    library = Library(tmp_path, twins([0.9] * 12))
    library.images.failures = {asset_id(n): ImmichError("gone", 404) for n in failing}
    guard = ReadingGuard(library.search)
    monkeypatch.setattr(library.search, "_guard", guard)
    document = library.run()
    assert any(failed for _, failed in guard.counts)
    assert all(done >= failed for done, failed in guard.counts)
    assert document["done"] == (10 if len(failing) > 10 else 12)


def test_immich_that_cannot_be_reached_ends_the_search(tmp_path: Path) -> None:
    library = Library(tmp_path, twins([0.9]))
    library.images.failures = {asset: ImmichError("unreachable") for asset in library.images.previews}
    document = library.run()
    assert document["state"] == "failed"
    assert "Immich failed" in document["error"]


@pytest.mark.parametrize(
    ("table", "message"),
    [(SMART_SEARCH_MISSING, "missing from Immich's database"), (SMART_SEARCH_NOT_GRANTED, "no SELECT")],
)
def test_an_unreadable_smart_search_is_the_documents_error(tmp_path: Path, table: str, message: str) -> None:
    library = Library(tmp_path, twins([0.9]))
    library.reads.table = table
    document = library.run()
    assert document["state"] == "failed"
    assert message in document["error"]


def test_a_search_with_no_database_says_what_is_missing(tmp_path: Path) -> None:
    search = Duplicates(user_state(tmp_path), None, NO_DATABASE_URL, photos=lambda _ids: {})
    document = search.find()
    assert (document["state"], document["error"]) == ("failed", NO_DATABASE_URL)
    assert_timed(document)
    assert search.find()["state"] == "failed"
    assert search.queue(5) == []


def test_a_newer_engine_drops_the_old_pairs_and_judges_them_again(tmp_path: Path) -> None:
    library = Library(tmp_path, twins([0.9, 0.95]))
    library.run()
    library.search.answer(*key(1, 2), "same")
    library.engines = {"alignment": FakeEngine(version=2)}
    library.search = library.build()
    assert library.search.document()["waiting"] == 0
    assert library.search.queue(10) == []
    assert library.run()["waiting"] == 1
    assert [(pair.first, pair.second) for pair in library.pairs()] == [key(3, 4)]
    assert library.search.document()["same"] == 1


def stored_pair(n: int, outcomes: tuple[str, str]) -> DuplicatePair:
    verdicts: dict[str, dict[str, Any]] = {
        name: {"outcome": outcome, "measures": {}} for name, outcome in zip("ab", outcomes, strict=True)
    }
    return DuplicatePair(*key(2 * n, 2 * n + 1), "clip", 0.9, (4, 3), (4, 3), json.dumps(verdicts), "key")


STRATA = [("same", "different"), ("unsure", "same"), ("same", "same"), ("different", "different")]


def test_the_queue_takes_each_stratum_once_a_round_and_answering_keeps_the_order() -> None:
    pairs = [stored_pair(n, STRATA[n % 4]) for n in range(12)]
    waiting: list[tuple[DuplicatePair, str | None]] = [(pair, None) for pair in pairs]
    order = duplicates.queue_order(waiting)
    strata = [pairs.index(pair) % 4 for pair in order]
    assert [sorted(strata[start : start + 4]) for start in range(0, 12, 4)] == [[0, 1, 2, 3]] * 3
    assert duplicates.queue_order(list(reversed(waiting))) == order
    answered = [(pair, "same" if pair == order[0] else None) for pair in pairs]
    assert duplicates.queue_order(answered) == order[1:]


def test_a_pairs_place_in_its_round_does_not_tell_its_stratum() -> None:
    pairs = [stored_pair(n, STRATA[n % 4]) for n in range(160)]
    order = duplicates.queue_order([(pair, None) for pair in pairs])
    strata = [pairs.index(pair) % 4 for pair in order]
    assert [set(strata[place::4]) for place in range(4)] == [{0, 1, 2, 3}] * 4


@pytest.mark.parametrize("seed", range(4))
def test_the_search_that_chose_the_pairs_leaves_no_pattern_in_the_queue(seed: int) -> None:
    low = {key(n, n + 50_000): (0.86, 0.91, 0.94)[n % 3] for n in range(8000)}
    high = {key(n, n + 50_000): 0.97 for n in range(10_000, 10_150)}
    chosen = duplicates.band_pairs(low | high, 300, seed)

    def queued(outcome_of: Mapping[bool, str]) -> list[bool]:
        """Whether each pair in the queue came from the low band, with the outcome its band is given."""
        pairs = [
            DuplicatePair(
                *pair, "clip", 0.9, (1, 1), (1, 1), json.dumps({"a": {"outcome": outcome_of[pair in low]}}), "k"
            )
            for pair in chosen
        ]
        return [(pair.first, pair.second) in low for pair in duplicates.queue_order([(pair, None) for pair in pairs])]

    by_band = queued({True: "different", False: "same"})
    assert 50 < sum(by_band[::2]) < 100
    one_stratum = queued({True: "same", False: "same"})
    assert 50 < sum(one_stratum[:150]) < 100


def test_the_export_holds_each_answer_but_a_skip_and_the_benchmark_reads_it(tmp_path: Path) -> None:
    library = Library(tmp_path, twins([0.9, 0.95, 0.97]))
    library.run()
    assert library.search.answer(asset_id(2), asset_id(1), "same")["category"] == "unaligned"
    library.search.answer(*key(3, 4), "skip")
    assert library.search.answer(*key(5, 6), "skip")["category"] is None
    assert library.search.answer(*key(5, 6), "different")["category"] == "control"
    document = library.search.document()
    assert [document[name] for name in ("same", "different", "skip", "revised", "waiting")] == [1, 1, 1, 0, 0]
    assert document["exportable"] == 2
    path = tmp_path / "pairs.jsonl"
    path.write_text(library.search.export(), encoding="utf-8")
    assert [(pair.first, pair.second, pair.category) for pair in bench.load_pairs(path)] == [
        (*key(1, 2), "unaligned"),
        (*key(5, 6), "control"),
    ]


def test_a_skip_shows_nothing_and_the_answer_after_it_is_still_blind(tmp_path: Path) -> None:
    library = Library(tmp_path, twins([0.9]))
    library.run()
    skipped = library.search.answer(*key(1, 2), "skip")
    assert (skipped["verdicts"], skipped["category"]) == (None, None)
    answered = library.search.answer(*key(1, 2), "different")
    assert answered["verdicts"] is not None
    assert library.search.document()["revised"] == 0
    library.search.answer(*key(1, 2), "different")
    assert library.search.document()["revised"] == 0
    assert "control" in library.search.export()


@pytest.mark.parametrize("changed", ["same", "different", "skip"])
def test_a_changed_answer_is_revised_for_good_and_not_exported(
    tmp_path: Path, changed: Literal["same", "different", "skip"]
) -> None:
    library = Library(tmp_path, twins([0.9]))
    library.run()
    given: Literal["same", "different"] = "different" if changed == "same" else "same"
    library.search.answer(*key(1, 2), given)
    library.search.answer(*key(1, 2), changed)
    assert library.search.document()["revised"] == 1
    assert library.search.export() == ""
    assert library.search.document()["exportable"] == 0
    library.search.answer(*key(1, 2), given)
    assert library.search.document()["revised"] == 1
    assert library.search.export() == ""


def records(config_dir: Path) -> list[dict[str, Any]]:
    return state.list_decisions(user_state(config_dir), 0, 100)[0]


def answered_blind(config_dir: Path) -> list[tuple[str, bool]]:
    return [(record["action"], record["detail"]["blind"]) for record in records(config_dir)]


def test_an_answer_is_recorded_with_both_photos_and_what_the_engines_said(tmp_path: Path) -> None:
    library = Library(tmp_path, twins([0.9]))
    library.run()
    library.stub.assets[asset_id(1)].sha1 = "ab" * 20
    del library.stub.assets[asset_id(2)]
    library.search.answer(*key(1, 2), "same", "page")
    (record,) = records(tmp_path)
    (pair,) = library.pairs()
    assert (record["kind"], record["action"], record["client"]) == ("duplicate", "same", "page")
    assert (record["bulk"], record["mode"], record["run_id"]) == (False, None, None)
    assert record["detail"] == {
        "first": {"asset_id": asset_id(1), "sha1": "ab" * 20, "width": 64, "height": 48},
        "second": {"asset_id": asset_id(2), "sha1": None, "width": 64, "height": 48},
        "blind": True,
        "proposed": {
            "source": pair.source,
            "clip_score": pair.clip_score,
            "engine_key": pair.engine_key,
            "verdicts": json.loads(pair.verdicts_json),
        },
    }


@pytest.mark.parametrize(
    ("given", "recorded"),
    [
        (["same", "same"], [("same", True)]),
        (["same", "different", "same", "same"], [("same", True), ("different", False), ("same", False)]),
        (["skip", "skip", "different"], [("skip", True), ("different", True)]),
        (["same", "skip", "same"], [("same", True), ("skip", False), ("same", False)]),
    ],
)
def test_each_answer_unlike_the_last_is_recorded(
    tmp_path: Path, given: list[Literal["same", "different", "skip"]], recorded: list[tuple[str, bool]]
) -> None:
    library = Library(tmp_path, twins([0.9]))
    library.run()
    for answer in given:
        library.search.answer(*key(1, 2), answer)
    assert answered_blind(tmp_path) == recorded


def test_an_answer_that_cannot_be_recorded_is_not_stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    library = Library(tmp_path, twins([0.9]))
    library.run()

    def refuse(*_args: object) -> None:
        raise sqlite3.OperationalError("disk is full")

    monkeypatch.setattr(state, "record_decisions", refuse)
    with pytest.raises(sqlite3.OperationalError):
        library.search.answer(*key(1, 2), "same")
    assert state.duplicate_answers(user_state(tmp_path)) == []


class StalledReads:
    """Photo reads of a library, the first of which stalls until released."""

    def __init__(self, library: Library) -> None:
        self._photos = library.photos
        self.stalled = threading.Event()
        self.release = threading.Event()

    def __call__(self, asset_ids: Sequence[str]) -> Mapping[str, state.Photo]:
        if not self.stalled.is_set():
            self.stalled.set()
            assert self.release.wait(10)
        return self._photos(asset_ids)


class LateAnswer(threading.Thread):
    """An answer given on a thread of its own."""

    def __init__(self, search: Duplicates, answer: DuplicateChoice, press: tuple[str, int] | None) -> None:
        super().__init__(daemon=True)
        self._search = search
        self._given = (answer, press)
        self.reply: dict[str, Any] = {}
        self.start()

    def run(self) -> None:
        answer, press = self._given
        self.reply = self._search.answer(*key(1, 2), answer, "page", press)


def stored_answer(config_dir: Path) -> tuple[str, bool]:
    (held,) = state.duplicate_answers(user_state(config_dir))
    return held.answer, held.revised


@pytest.mark.parametrize("newer", ["skip", "different", "same"])
def test_an_answer_that_a_newer_press_of_its_page_overtook_is_not_stored(
    tmp_path: Path, newer: DuplicateChoice
) -> None:
    library = Library(tmp_path, twins([0.9]))
    library.run()
    reads = StalledReads(library)
    search = library.build(reads)
    late = LateAnswer(search, "same", ("a", 1))
    assert reads.stalled.wait(10)
    held = search.answer(*key(1, 2), newer, "page", ("a", 2))
    assert held["superseded_by"] is None
    reads.release.set()
    late.join(10)
    assert late.reply == {**held, "superseded_by": 2}
    assert stored_answer(tmp_path) == (newer, False)
    assert answered_blind(tmp_path) == [(newer, True)]


@pytest.mark.parametrize("press", [None, ("b", 1)])
def test_an_answer_of_another_page_or_a_script_has_no_order(tmp_path: Path, press: tuple[str, int] | None) -> None:
    library = Library(tmp_path, twins([0.9]))
    library.run()
    reads = StalledReads(library)
    search = library.build(reads)
    late = LateAnswer(search, "same", press)
    assert reads.stalled.wait(10)
    search.answer(*key(1, 2), "skip", "page", ("a", 2))
    reads.release.set()
    late.join(10)
    assert late.reply["superseded_by"] is None
    assert stored_answer(tmp_path) == ("same", False)
    overtaken = search.answer(*key(1, 2), "different", "page", ("a", 1))
    assert (overtaken["answer"], overtaken["superseded_by"]) == ("same", 2)
    assert stored_answer(tmp_path) == ("same", False)


def test_an_equal_or_a_newer_press_is_stored_and_each_pair_has_its_own_order(tmp_path: Path) -> None:
    library = Library(tmp_path, twins([0.9, 0.95]))
    library.run()
    given: list[tuple[DuplicateChoice, int]] = [("skip", 3), ("skip", 3), ("same", 4)]
    for answer, number in given:
        assert library.search.answer(*key(1, 2), answer, "page", ("a", number))["superseded_by"] is None
    library.search.answer(*key(3, 4), "different", "page", ("a", 1))
    assert [held.answer for held in state.duplicate_answers(user_state(tmp_path))] == ["same", "different"]


def test_two_answers_past_their_reads_are_compared_and_stored_one_after_the_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = Library(tmp_path, twins([0.9]))
    library.run()
    store = state.answer_duplicate_pair
    storing, release = threading.Event(), threading.Event()

    def held_store(user: state.UserState, first: str, second: str, answer: DuplicateChoice, *rest: Any) -> Any:
        if answer == "same":
            storing.set()
            assert release.wait(10)
        return store(user, first, second, answer, *rest)

    monkeypatch.setattr(state, "answer_duplicate_pair", held_store)
    older = LateAnswer(library.search, "same", ("a", 1))
    assert storing.wait(10)
    newer = LateAnswer(library.search, "skip", ("a", 2))
    newer.join(0.3)
    release.set()
    older.join(10)
    newer.join(10)
    assert stored_answer(tmp_path)[0] == "skip"


def test_an_unknown_pair_is_not_answered(tmp_path: Path) -> None:
    library = Library(tmp_path, twins([0.9]))
    with pytest.raises(SuspectError) as refused:
        library.search.answer(*key(1, 2), "same")
    assert refused.value.status == 404
    with pytest.raises(SuspectError) as malformed:
        library.search.answer("x", asset_id(2), "same")
    assert malformed.value.status == 422


def test_migration_upgrades_a_database_one_version_behind(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "state.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    for version, script in enumerate(MIGRATIONS[:-1], start=1):
        conn.executescript(f"BEGIN;{script}INSERT INTO schema_version (version) VALUES ({version});COMMIT;")
    conn.close()
    with closing(open_state(tmp_path)) as upgraded:
        for table in ("duplicate_pairs", "duplicate_answers", "duplicate_seed"):
            assert upgraded.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        with pytest.raises(sqlite3.IntegrityError):
            upgraded.execute(
                "INSERT INTO duplicate_answers VALUES ('', 'b', 'a', 'same', 't', 'clip', 1, 1, 1, 1, 1, '{}', 'k', 0)"
            )
    assert [state.take_duplicate_seed(user_state(tmp_path)) for _ in range(3)] == [0, 1, 2]


def make_client(
    tmp_path: Path, stub: StubImmich, reads: FakeReads, *, photo_reads: bool = True, sign_in: bool = False
) -> TestClient:
    environment = make_env(tmp_path, sign_in=sign_in)
    open_state(environment.config_dir).close()
    transport = stub.transport()
    return TestClient(
        create_app(
            Dependencies(
                env=environment,
                settings=SettingsStore(environment.config_dir),
                client_factory=lambda url, api_key: ImmichClient(url, api_key, transport=transport),
                database_check=lambda _url: DatabaseStatus(reachable=True, schema_ok=True),
                workbench=Workbench(None, unconfigured_reason=NO_DATABASE_URL),
                orientation_reads=stub.suspect_reads() if photo_reads else None,
                duplicate_reads=reads,
            )
        )
    )


def stub_with_a_copy() -> tuple[StubImmich, FakeReads]:
    """A scene, its graded copy, and another scene, the first two with near vectors."""
    pictures = [textured_scene(1), graded(textured_scene(1)), textured_scene(2)]
    stub = StubImmich(
        assets={asset_id(n): StubAsset(size=picture.size, picture=picture) for n, picture in enumerate(pictures, 1)}
    )
    stub.keys[KEY] = KeyRecord(["all"], admin=False)
    reads = FakeReads({**twins([0.95]), asset_id(3): unit((9, 1.0))})
    return stub, reads


def find_and_wait(client: TestClient) -> dict[str, Any]:
    assert client.post("/api/duplicates/find", json={}).status_code == 202
    wait_for(lambda: client.get("/api/duplicates").json()["state"] != "running", 60, "the search ending")
    found: dict[str, Any] = client.get("/api/duplicates").json()
    return found


def test_the_routes_queue_a_pair_without_saying_what_the_engines_said(tmp_path: Path) -> None:
    stub, reads = stub_with_a_copy()
    with make_client(tmp_path, stub, reads) as client:
        assert client.get("/img/asset/" + asset_id(1)).status_code != 200
        document = find_and_wait(client)
        assert (document["state"], document["waiting"]) == ("finished", 1)
        queue = client.get("/api/duplicates/queue").json()["pairs"]
        assert queue == [
            {"first": asset_id(1), "second": asset_id(2), "first_size": [640, 480], "second_size": [640, 480]}
        ]
        assert client.get("/img/asset/" + asset_id(2)).status_code == 200
        assert client.get("/img/asset/" + asset_id(3)).status_code != 200
        answered = client.post(
            "/api/duplicates/answers", json={"first": asset_id(1), "second": asset_id(2), "answer": "same"}
        ).json()
        assert answered["category"] == "graded"
        assert {name: verdict["outcome"] for name, verdict in answered["verdicts"].items()} == {
            "signature": "same",
            "alignment": "same",
        }
        export = client.get("/api/duplicates/export")
        assert "attachment" in export.headers["content-disposition"]
        assert json.loads(export.text) == {"first": asset_id(1), "second": asset_id(2), "category": "graded"}


@pytest.mark.parametrize("route", ["find", "stop", "answers"])
def test_a_cross_site_form_post_is_refused(tmp_path: Path, route: str) -> None:
    stub, reads = stub_with_a_copy()
    with make_client(tmp_path, stub, reads) as client:
        response = client.post(
            f"/api/duplicates/{route}",
            content="{}",
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        assert response.status_code == 422


def test_the_routes_answer_their_refusals(tmp_path: Path) -> None:
    stub, reads = stub_with_a_copy()
    with make_client(tmp_path, stub, reads) as client:
        assert client.post("/api/duplicates/stop", json={}).status_code == 409
        body = {"first": asset_id(1), "second": asset_id(2), "answer": "same"}
        assert client.post("/api/duplicates/answers", json=body).status_code == 404
        assert client.post("/api/duplicates/answers", json={**body, "answer": "maybe"}).status_code == 422
        assert client.get("/api/duplicates/queue?limit=0").status_code == 422
        assert client.get("/api/duplicates/export").text == ""


def test_an_answer_whose_photos_cannot_be_read_is_refused_and_not_stored(tmp_path: Path) -> None:
    stub, reads = stub_with_a_copy()
    body = {"first": asset_id(1), "second": asset_id(2), "answer": "same"}
    with make_client(tmp_path, stub, reads) as client:
        find_and_wait(client)
        stub.reads_fail = "Reading Immich's database failed: OperationalError"
        refused = client.post("/api/duplicates/answers", json=body)
        assert (refused.status_code, refused.json()) == (502, {"detail": stub.reads_fail})
        assert client.get("/api/duplicates").json()["same"] == 0
        assert client.get("/api/decisions").json()["decisions"] == []
        stub.reads_fail = None
        assert client.post("/api/duplicates/answers", json=body).status_code == 200
        (record,) = client.get("/api/decisions").json()["decisions"]
        assert (record["client"], record["detail"]["blind"]) == ("script", True)


@pytest.mark.parametrize(
    "order",
    [{"page": "a"}, {"press": 1}, {"page": "", "press": 1}, {"page": "a", "press": 0}, {"page": "a" * 65, "press": 1}],
)
def test_an_answer_takes_its_page_and_press_together_or_neither(tmp_path: Path, order: dict[str, Any]) -> None:
    stub, reads = stub_with_a_copy()
    body = {"first": asset_id(1), "second": asset_id(2), "answer": "same"}
    with make_client(tmp_path, stub, reads) as client:
        find_and_wait(client)
        assert client.post("/api/duplicates/answers", json={**body, **order}).status_code == 422
        assert client.get("/api/duplicates").json()["same"] == 0
        newest = {**body, "answer": "skip", "page": "a", "press": 2}
        assert client.post("/api/duplicates/answers", json=newest).json()["superseded_by"] is None
        overtaken = client.post("/api/duplicates/answers", json={**body, "page": "a", "press": 1}).json()
        assert (overtaken["answer"], overtaken["verdicts"], overtaken["superseded_by"]) == ("skip", None, 2)
        assert client.post("/api/duplicates/answers", json=body).json()["superseded_by"] is None


def test_every_response_carries_the_apps_header(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub, reads = stub_with_a_copy()
    body = {"first": asset_id(1), "second": asset_id(2), "answer": "same"}
    name, value = "ImmichMerge-Answer", "app"
    with make_client(tmp_path, stub, reads) as client:
        find_and_wait(client)
        served = TestClient(client.app, raise_server_exceptions=False)

        def answered(sent: Any = body) -> tuple[int, str | None]:
            response = served.post("/api/duplicates/answers", json=sent)
            return response.status_code, response.headers.get(name)

        assert answered({**body, "first": asset_id(9)}) == (404, value)
        assert answered({}) == (422, value)
        stub.reads_fail = "Reading Immich's database failed: OperationalError"
        assert answered() == (502, value)
        stub.reads_fail = None
        assert answered() == (200, value)
        for path, status in (("/healthz", 200), ("/no-such-file", 404), ("/img/face/x", 503)):
            response = served.get(path)
            assert (response.status_code, response.headers.get(name)) == (status, value), path

        def crash(*_args: object) -> None:
            raise sqlite3.OperationalError("disk is full")

        monkeypatch.setattr(state, "answer_duplicate_pair", crash)
        assert answered() == (500, value)


def test_a_sign_in_refusal_carries_the_apps_header(tmp_path: Path) -> None:
    stub, reads = stub_with_a_copy()
    refused = make_client(tmp_path, stub, reads, sign_in=True).post("/api/duplicates/answers", json={})
    assert (refused.status_code, refused.headers.get("ImmichMerge-Answer")) == (401, "app")


def test_an_answer_names_its_sender_and_no_other_value_is_taken(tmp_path: Path) -> None:
    stub, reads = stub_with_a_copy()
    body = {"first": asset_id(1), "second": asset_id(2), "answer": "same"}
    with make_client(tmp_path, stub, reads) as client:
        find_and_wait(client)
        journal = client.post("/api/duplicates/answers", json=body, headers={"ImmichMerge-Client": "journal"})
        assert journal.status_code == 422
        client.post("/api/duplicates/answers", json=body, headers={"ImmichMerge-Client": "page"})
        assert [record["client"] for record in client.get("/api/decisions").json()["decisions"]] == ["page"]


@pytest.mark.parametrize("answer", ["same", "different", "skip"])
def test_an_answer_with_no_photo_reads_configured_is_refused_and_not_stored(tmp_path: Path, answer: str) -> None:
    stub, reads = stub_with_a_copy()
    with make_client(tmp_path, stub, reads) as client:
        find_and_wait(client)
    with make_client(tmp_path, stub, reads, photo_reads=False) as client:
        body = {"first": asset_id(1), "second": asset_id(2), "answer": answer}
        refused = client.post("/api/duplicates/answers", json=body)
        assert (refused.status_code, refused.json()) == (503, {"detail": NO_DATABASE_URL})
        assert client.get("/api/decisions").json()["decisions"] == []
    assert state.duplicate_answers(user_state(tmp_path / "cfg")) == []


def test_the_stub_library_proposes_pairs_on_which_the_engines_disagree(tmp_path: Path) -> None:
    stub = StubImmich()
    stub_server.seed_duplicates(stub)
    open_state(tmp_path).close()

    def client() -> ImmichClient:
        return ImmichClient("http://immich.invalid", KEY, transport=stub.transport())

    stub.keys[KEY] = KeyRecord(["asset.view"])
    search = Duplicates(
        user_state(tmp_path),
        DuplicateEnvironment(stub.clip_reads(), stub.suspect_reads(), client),
        "not configured",
        photos=lambda _ids: {},
    )
    search.find()
    search.join(120)
    assert search.document()["state"] == "finished"
    outcomes = {
        (pair.first, pair.second): {name: found["outcome"] for name, found in json.loads(pair.verdicts_json).items()}
        for pair, _ in state.duplicate_pairs(user_state(tmp_path), duplicates.engine_key(ENGINES))
    }
    names = [(stub_server.duplicate_asset(n), stub_server.duplicate_asset(n + 1)) for n in (1, 3, 5, 7)]
    assert [outcomes[name] for name in names] == [
        {"signature": "same", "alignment": "same"},
        {"signature": "different", "alignment": "same"},
        {"signature": "different", "alignment": "different"},
        {"signature": "same", "alignment": "same"},
    ]
