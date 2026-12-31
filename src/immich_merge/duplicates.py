"""The duplicate photo pairs the tool proposes, and the user's answers on them (ARCHITECTURE.md section 15).

A search is a background thread with a stop flag, its own lock, and a progress document held in memory.
It takes pairs from Immich's duplicate groups and from CLIP neighbors, and has every engine judge each one.
It reads Immich's database and previews and writes nothing to Immich, so it takes no merge gate and no dry run.
The queue never shows what the engines said, so an answer is the user's own.
Each answer is kept in the decision record (ARCHITECTURE.md section 5).
"""

import hashlib
import itertools
import json
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

import cv2
import numpy as np
import psycopg
from numpy.typing import NDArray
from PIL import Image

from immich_merge import state
from immich_merge.background_scan import (
    FAILED,
    FINISHED,
    IDLE,
    RUNNING,
    SKIP_RUN_LIMIT,
    STOPPED,
    ImageClient,
)
from immich_merge.duplicate_engines import (
    ANSWER_DIFFERENT,
    ANSWER_SAME,
    CATEGORY_ENGINE,
    DIFFERENT,
    ENGINES,
    SAME,
    UNSURE,
    PairEngine,
    pair_category,
)
from immich_merge.immich_client import ImmichError, check_uuid
from immich_merge.immich_schema import SMART_SEARCH_GRANTED, SMART_SEARCH_MISSING
from immich_merge.media import decode_rgb
from immich_merge.orientation import DuplicateImage, ReadFailedError, SuspectError, SuspectReads
from immich_merge.postgres_source import EmbeddingChunk, EmbeddingReads
from immich_merge.state import Client, DuplicateAnswer, DuplicateChoice, DuplicatePair, UserState

ANSWER_SKIP = "skip"
ANSWERS = (ANSWER_SAME, ANSWER_DIFFERENT, ANSWER_SKIP)
FROM_IMMICH = "immich"
FROM_CLIP = "clip"

COMPARE_PAIRS = 2000
"""How many new pairs one search compares at most."""
RUN_PAIRS = 300
"""How many of the compared pairs one search queues at most."""
GROUP_PAIRS = COMPARE_PAIRS // 2
LIKELY_IDENTICAL_COSINE = 0.999
"""At or above it, a pair of equal recorded sizes is likely an identical one."""
LIKELY_IDENTICAL_PAIRS = 30
"""How many likely identical pairs one search compares, from both sources together."""
GROUP_PAIR_CAP = 6
"""The pairs one Immich duplicate group can give a search, so a large group cannot fill it."""
GROUP_BATCH = 200
QUERY_SAMPLE = 10_000
READ_CHUNK = 500
NEIGHBORS = 3
STREAM_CHUNK = 1000
"""A chunk's similarities to every query are held at once, so it is what bounds the memory of the search."""
CLIP_BANDS = (0.85, 0.90, 0.93, 0.96)
"""The lower edge of each band of CLIP cosine. A neighbor under the first is not a candidate."""
LOWER_BAND_PAIRS = 50
"""How many pairs each band under the top one gives a search, the top band taking the rest."""
CAPPED_IDENTICAL = "identical"
CAPPED_DIFFERENT = "different"
CAPPED_UNALIGNED = "unaligned"
QUEUE_CAPS: Mapping[str, int] = MappingProxyType({CAPPED_IDENTICAL: 30, CAPPED_DIFFERENT: 70, CAPPED_UNALIGNED: 30})
"""How many pairs of each kind that every engine agrees on one search queues. `capped_kind` names the kind.

They add up to less than `RUN_PAIRS`, so these kinds cannot fill the queue alone.
"""
STRATUM_SEED = -1
ROUND_SEED = -2
"""The queue's own shuffles. A search's seed is never negative, so neither repeats the order that chose its pairs."""

PairKey = tuple[str, str]
Checkpoint = Callable[[], None]


@dataclass(frozen=True)
class DuplicateEnvironment:
    """What a search reads and calls, each replaceable in tests."""

    reads: EmbeddingReads
    suspects: SuspectReads
    client: Callable[[], ImageClient]


@dataclass(frozen=True)
class Candidate:
    """A pair to judge, with where it came from and its two recorded sizes."""

    key: PairKey
    source: str
    clip_score: float
    first_size: tuple[int, int]
    second_size: tuple[int, int]


def pair_key(one: str, other: str) -> PairKey:
    """The two ids in order, which is how a pair is stored and compared."""
    return (one, other) if one < other else (other, one)


def hash_order(*ids: str, seed: int) -> bytes:
    """A repeatable shuffle of photos or pairs, which follows neither the ids nor the scores."""
    return hashlib.sha256(" ".join((str(seed), *ids)).encode()).digest()


def group_pairs(images: Iterable[DuplicateImage], known: Collection[PairKey], seed: int) -> list[PairKey]:
    """Up to `GROUP_PAIR_CAP` unknown pairs of each of Immich's duplicate groups, shuffled.

    A group's members are put in an order the seed chooses, and its pairs are the neighbors in that order.
    So the work grows with the group's size and not with its square, and another seed reaches other pairs.
    """
    found: list[PairKey] = []
    for _, members in itertools.groupby(images, key=lambda image: image.duplicate_id):
        ids = sorted((image.asset_id for image in members), key=lambda asset_id: hash_order(asset_id, seed=seed))
        unknown = (key for one, other in itertools.pairwise(ids) if (key := pair_key(one, other)) not in known)
        found.extend(itertools.islice(unknown, GROUP_PAIR_CAP))
    return sorted(set(found), key=lambda key: hash_order(*key, seed=seed))


def normalize_rows(embeddings: NDArray[np.floating]) -> NDArray[np.float32]:
    """Each row scaled to unit length, a zero row staying zero.

    It is apart from the face store's in-place normalizer because it returns a copy and must keep a zero row finite.
    """
    matrix = np.asarray(embeddings, dtype=np.float32)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    return (matrix / np.where(norms > 0, norms, 1.0)).astype(np.float32)


def neighbor_pairs(
    query_ids: Sequence[str],
    queries: NDArray[np.float32],
    chunks: Iterable[EmbeddingChunk],
    checkpoint: Checkpoint = lambda: None,
) -> dict[PairKey, float]:
    """Each query's `NEIGHBORS` nearest other assets at or above the lowest band, as pairs with their cosine.

    Only one chunk of the library's vectors is held at a time.
    """
    if not query_ids:
        return {}
    units = normalize_rows(queries)
    row_of = {asset_id: row for row, asset_id in enumerate(query_ids)}
    best = np.full((len(query_ids), NEIGHBORS), -np.inf, dtype=np.float32)
    best_ids = np.full((len(query_ids), NEIGHBORS), "", dtype="<U36")
    for chunk in chunks:
        checkpoint()
        if chunk.matrix.shape[1] != units.shape[1]:
            raise ReadFailedError("The stored embeddings changed dimension during the search")
        similar = units @ normalize_rows(chunk.matrix).T
        for column, asset_id in enumerate(chunk.ids):
            row = row_of.get(asset_id)
            if row is not None:
                similar[row, column] = -np.inf
        count = min(NEIGHBORS, len(chunk.ids))
        top = np.argpartition(similar, -count, axis=1)[:, -count:]
        scores = np.concatenate([best, np.take_along_axis(similar, top, axis=1)], axis=1)
        ids = np.concatenate([best_ids, np.asarray(chunk.ids, dtype="<U36")[top]], axis=1)
        keep = np.argsort(-scores, axis=1, kind="stable")[:, :NEIGHBORS]
        best = np.take_along_axis(scores, keep, axis=1)
        best_ids = np.take_along_axis(ids, keep, axis=1)
    found: dict[PairKey, float] = {}
    for query, rank in zip(*np.nonzero(best >= CLIP_BANDS[0]), strict=True):
        key = pair_key(query_ids[int(query)], str(best_ids[query, rank]))
        found[key] = min(float(best[query, rank]), 1.0)
    return found


def spread(available: Sequence[int], total: int) -> list[int]:
    """How many to take from each band: an even share of `total`, a short band's rest going to the others."""
    taken = [0] * len(available)
    left = total
    order = sorted(range(len(available)), key=lambda band: available[band])
    for position, band in enumerate(order):
        taken[band] = min(available[band], left // (len(order) - position))
        left -= taken[band]
    return taken


def band_counts(available: Sequence[int], total: int) -> list[int]:
    """How many of `total` to take from each band, the lowest first.

    Each band under the top one gives up to `LOWER_BAND_PAIRS`, and the top one the rest.
    Where the top band runs short, its unused room goes to the others.
    """
    *lower, top = available
    first = spread([min(count, LOWER_BAND_PAIRS) for count in lower], total)
    taken_top = min(top, total - sum(first))
    left = [count - taken for count, taken in zip(lower, first, strict=True)]
    extra = spread(left, total - sum(first) - taken_top)
    return [*(taken + more for taken, more in zip(first, extra, strict=True)), taken_top]


def band_pairs(scored: Mapping[PairKey, float], total: int, seed: int) -> list[PairKey]:
    """Up to `total` of the scored pairs, shared over the CLIP bands by `band_counts` and shuffled across them.

    The shuffle takes another hash than the choice does, which would put a band that gave few of many first.
    """
    bands: list[list[PairKey]] = [[] for _ in CLIP_BANDS]
    for key, score in scored.items():
        bands[max(band for band, edge in enumerate(CLIP_BANDS) if score >= edge)].append(key)
    taken = band_counts([len(band) for band in bands], total)
    chosen = [
        key
        for band, count in zip(bands, taken, strict=True)
        for key in sorted(band, key=lambda key: hash_order(*key, seed=seed))[:count]
    ]
    return sorted(chosen, key=lambda key: hash_order("mix", *key, seed=seed))


def likely_identical(score: float, first_size: tuple[int, int], second_size: tuple[int, int]) -> bool:
    """Whether a pair's CLIP cosine and recorded sizes make it likely an identical one, before any engine sees it."""
    return score >= LIKELY_IDENTICAL_COSINE and first_size == second_size


def alternated(first: Sequence[Candidate], second: Sequence[Candidate]) -> list[Candidate]:
    """One of each in turn, then the rest of the longer, so a search that ends early has compared both sources."""
    turns = itertools.zip_longest(first, second)
    return [candidate for candidate in itertools.chain.from_iterable(turns) if candidate is not None]


def engine_key(engines: Mapping[str, PairEngine]) -> str:
    """What names the engines and versions a pair was judged by."""
    return ",".join(sorted(f"{name}:{engine.version}" for name, engine in engines.items()))


def judge(engines: Mapping[str, PairEngine], first: Image.Image, second: Image.Image) -> dict[str, dict[str, Any]]:
    """Every engine's verdict on the pair, in the shape it is stored and answered in."""
    found: dict[str, dict[str, Any]] = {}
    for name, engine in engines.items():
        verdict = engine.compare(first, second)
        found[name] = {
            "version": engine.version,
            "outcome": verdict.outcome,
            "score": verdict.score,
            "turn": verdict.turn,
            "measures": dict(verdict.measures),
        }
    return found


def _measured_category(
    answer: str, verdicts: Mapping[str, Any], first_size: tuple[int, int], second_size: tuple[int, int]
) -> str:
    measured = verdicts.get(CATEGORY_ENGINE)
    return pair_category(answer, None if measured is None else measured["measures"], first_size, second_size)


def capped_kind(verdicts: Mapping[str, Any], first_size: tuple[int, int], second_size: tuple[int, int]) -> str | None:
    """Which of `QUEUE_CAPS` a compared pair counts against, or None where it is queued whatever the counts are."""
    outcomes = {verdict["outcome"] for verdict in verdicts.values()}
    if outcomes != {SAME} and outcomes != {DIFFERENT}:
        return None
    measured = _measured_category(ANSWER_SAME, verdicts, first_size, second_size)
    if outcomes == {SAME}:
        return CAPPED_IDENTICAL if measured == "identical" else None
    return CAPPED_UNALIGNED if measured == "unaligned" else CAPPED_DIFFERENT


def _category(answer: str, pair: DuplicatePair) -> str | None:
    if answer == ANSWER_SKIP:
        return None
    return _measured_category(answer, json.loads(pair.verdicts_json), pair.first_size, pair.second_size)


def _answer_document(pair: DuplicatePair, answer: str, superseded_by: int | None) -> dict[str, Any]:
    return {
        "first": pair.first,
        "second": pair.second,
        "answer": answer,
        "category": _category(answer, pair),
        "verdicts": None if answer == ANSWER_SKIP else json.loads(pair.verdicts_json),
        "superseded_by": superseded_by,
    }


def _exported(held: DuplicateAnswer) -> bool:
    """Whether the export holds the answer, which a skipped or a revised one is not."""
    return not held.revised and held.answer != ANSWER_SKIP


def _stratum(pair: DuplicatePair) -> int:
    """The queue's strata: the engines disagree, any is unsure, all say same, all say different."""
    outcomes = {verdict["outcome"] for verdict in json.loads(pair.verdicts_json).values()}
    if {SAME, DIFFERENT} <= outcomes:
        return 0
    if UNSURE in outcomes:
        return 1
    return 2 if SAME in outcomes else 3


def queue_order(pairs: Iterable[tuple[DuplicatePair, str | None]]) -> list[DuplicatePair]:
    """The waiting pairs, one of each stratum a round, so the queue is a mix and not a list of likely copies.

    The order within a round is shuffled apart from the order within a stratum.
    So a pair's place does not tell its stratum, which the verdicts shown after each answer would otherwise teach.
    An answered pair keeps its place in its round, so answering one does not move those waiting.
    """
    strata: list[list[tuple[DuplicatePair, str | None]]] = [[], [], [], []]
    for pair, answer in pairs:
        strata[_stratum(pair)].append((pair, answer))
    for stratum in strata:
        stratum.sort(key=lambda entry: hash_order(entry[0].first, entry[0].second, seed=STRATUM_SEED))
    rounds = (
        sorted(
            (entry for entry in turn if entry is not None),
            key=lambda entry: hash_order(entry[0].first, entry[0].second, seed=ROUND_SEED),
        )
        for turn in itertools.zip_longest(*strata)
    )
    return [pair for pair, answer in itertools.chain.from_iterable(rounds) if answer is None]


class _StoppedError(Exception):
    """The user stopped the search, which is noticed between two requests."""


class _EndedError(Exception):
    """The search cannot go on, with the message the document shows."""


@dataclass
class _Progress:
    """The document's moving parts, guarded by the search's guard."""

    run: str | None = None
    state: str = IDLE
    done: int = 0
    total: int = 0
    queued: int = 0
    skipped: dict[str, int] = field(default_factory=dict[str, int])
    error: str | None = None
    started_at: str | None = None
    ended_at: str | None = None


class Duplicates:
    """The search, one at a time and in the background, with the queue and the answers it feeds.

    `environment` is None while the database, Immich, or the key is not set, and `unconfigured` then says which.
    `photos` identifies the original file of each asset for the decision record, and raises where its read fails.
    """

    def __init__(
        self,
        user: UserState,
        environment: DuplicateEnvironment | None,
        unconfigured: str,
        engines: Mapping[str, PairEngine] = ENGINES,
        *,
        photos: Callable[[Sequence[str]], Mapping[str, state.Photo]],
    ) -> None:
        self._user = user
        self._environment = environment
        self._unconfigured = unconfigured
        self._engines = engines
        self._photos = photos
        self._lock = threading.Lock()
        self._guard = threading.Lock()
        self._answering = threading.Lock()
        self._presses: dict[tuple[PairKey, str], int] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._progress = _Progress()
        self._closed = False

    def document(self) -> dict[str, Any]:
        """The search's progress and the counts of the answers (ARCHITECTURE.md section 15, State and Routes).

        `total` counts the pairs the search chose to compare.
        `done` counts those it has finished with, failed ones included, and not one that the run's end cut short.
        `queued` counts the pairs it added to the queue.
        A search also ends once it has queued `limit` pairs, so a finished one can have `done` under `total`.
        `exportable` counts the answers the export would hold, which the other counts cannot give.
        """
        with self._guard:
            shown = self._snapshot()
        return self._counted(shown)

    def _snapshot(self) -> dict[str, Any]:
        """The progress of the latest search, read under the guard."""
        progress = self._progress
        return {
            "run": progress.run,
            "state": progress.state,
            "done": progress.done,
            "total": progress.total,
            "queued": progress.queued,
            "skipped": dict(progress.skipped),
            "error": progress.error,
            "started_at": progress.started_at,
            "ended_at": progress.ended_at,
            "limit": RUN_PAIRS,
        }

    def _counted(self, document: dict[str, Any]) -> dict[str, Any]:
        """The snapshot with the counts of the answers and of the pairs that wait."""
        answered = state.duplicate_answers(self._user)
        answers = [held.answer for held in answered]
        document.update({answer: answers.count(answer) for answer in ANSWERS})
        document["revised"] = sum(held.revised for held in answered)
        document["exportable"] = sum(map(_exported, answered))
        pairs = state.duplicate_pairs(self._user, engine_key(self._engines))
        document["waiting"] = sum(answer is None for _, answer in pairs)
        return document

    def find(self) -> dict[str, Any]:
        """Start a search and answer the document. It raises `SuspectError` with 409 while one runs.

        A search that cannot start for want of a setting is a failed one, so the document says what is missing.
        The progress is read before the guard is released, so it is always that of the search started.
        """
        if not self._lock.acquire(blocking=False):
            raise SuspectError(409, "A duplicate search is already running")
        started = False
        try:
            with self._guard:
                if self._closed:
                    raise SuspectError(503, "The app is shutting down, so no duplicate search starts")
                self._progress = _Progress(run=uuid.uuid4().hex, state=RUNNING, started_at=state.now())
                if self._environment is None:
                    self._progress.state = FAILED
                    self._progress.error = self._unconfigured
                    self._progress.ended_at = self._progress.started_at
                else:
                    self._stop = threading.Event()
                    self._thread = threading.Thread(
                        target=self._run,
                        args=(self._environment, self._user.fixed(), self._stop),
                        name="duplicates",
                        daemon=True,
                    )
                    self._thread.start()
                    started = True
                shown = self._snapshot()
        finally:
            if not started:
                self._lock.release()
        return self._counted(shown)

    def stop(self, run: str | None = None) -> dict[str, Any]:
        """Ask the search to stop after its current request. It raises `SuspectError` with 409 where none runs.

        A `run` that is given names the search to stop, and another one that runs meanwhile is refused with 409 too.
        The progress is read before the guard is released, so it is always that of the search asked to stop.
        """
        with self._guard:
            if self._progress.state != RUNNING:
                raise SuspectError(409, "No duplicate search is running")
            if run is not None and run != self._progress.run:
                raise SuspectError(409, "Another duplicate search is running")
            self._stop.set()
            shown = self._snapshot()
        return self._counted(shown)

    def join(self, timeout: float | None = None) -> None:
        """Wait for the latest search's thread, which the app's shutdown does within its deadline."""
        with self._guard:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def begin_shutdown(self) -> None:
        """Refuse every later search and ask a running one to stop."""
        with self._guard:
            self._closed = True
            self._stop.set()

    def queue(self, limit: int) -> list[dict[str, Any]]:
        """The next pairs to answer, with their ids and recorded sizes and nothing the engines said."""
        pairs = queue_order(state.duplicate_pairs(self._user, engine_key(self._engines)))
        return [
            {
                "first": pair.first,
                "second": pair.second,
                "first_size": list(pair.first_size),
                "second_size": list(pair.second_size),
            }
            for pair in pairs[:limit]
        ]

    def answer(
        self,
        one: str,
        other: str,
        answer: DuplicateChoice,
        client: Client = "script",
        press: tuple[str, int] | None = None,
    ) -> dict[str, Any]:
        """Store an answer, then say what the engines made of the pair and which category it is.

        A skip says neither, so a pair skipped and answered later is still answered blind.
        `press` is a page load's id and the number of its press.
        An answer older than one stored from the same page is not stored.
        The document is then the answer held, with the newer press in `superseded_by`.
        While unconfigured it raises `SuspectError` with 503 and stores nothing, as no record could identify the files.
        """
        try:
            key = pair_key(check_uuid(one, "an asset id"), check_uuid(other, "an asset id"))
        except ValueError as error:
            raise SuspectError(422, str(error)) from error
        if self._environment is None:
            raise SuspectError(503, self._unconfigured)
        photos = self._photos(key)
        with self._answering:
            newest = None if press is None else self._presses.get((key, press[0]))
            if press is not None and newest is not None and press[1] < newest:
                held = next(
                    each for each in state.duplicate_answers(self._user) if (each.pair.first, each.pair.second) == key
                )
                return _answer_document(held.pair, held.answer, newest)
            pair = state.answer_duplicate_pair(self._user, *key, answer, client, photos)
            if pair is None:
                raise SuspectError(404, "That pair is not one the tool proposed")
            if press is not None:
                self._presses[key, press[0]] = press[1]
        return _answer_document(pair, answer, None)

    def export(self) -> str:
        """The answered pairs as the JSON Lines the duplicate benchmark reads.

        Skipped pairs are left out, and so are revised answers, which were not given blind.
        """
        lines = [
            json.dumps({"first": held.pair.first, "second": held.pair.second, "category": category})
            for held in state.duplicate_answers(self._user)
            if _exported(held) and (category := _category(held.answer, held.pair)) is not None
        ]
        return "".join(f"{line}\n" for line in lines)

    def has_asset(self, asset_id: str) -> bool:
        """Whether a proposed or answered pair holds the asset, so its picture can be shown."""
        return state.is_duplicate_asset(self._user, asset_id)

    def _run(self, environment: DuplicateEnvironment, user: UserState, stop: threading.Event) -> None:
        def checkpoint() -> None:
            if stop.is_set():
                raise _StoppedError

        outcome: str = FAILED
        message: str | None = "The duplicate search ended unexpectedly"
        try:
            try:
                self._search(environment, user, checkpoint)
                outcome, message = FINISHED, None
            except _StoppedError:
                outcome, message = STOPPED, None
            except (_EndedError, ReadFailedError, psycopg.Error, OSError, ValueError) as error:
                outcome, message = FAILED, str(error) or type(error).__name__
            except Exception as error:
                outcome, message = FAILED, f"The duplicate search crashed: {type(error).__name__}"
        finally:
            with self._guard:
                self._progress.state = outcome
                self._progress.error = message
                self._progress.ended_at = state.now()
            self._lock.release()

    def _search(self, environment: DuplicateEnvironment, user: UserState, checkpoint: Checkpoint) -> None:
        table = environment.reads.smart_search_state()
        if table == SMART_SEARCH_MISSING:
            raise _EndedError("The smart_search table is missing from Immich's database")
        if table != SMART_SEARCH_GRANTED:
            raise _EndedError("The database role has no SELECT on smart_search, which finding duplicates reads")
        key = engine_key(self._engines)
        state.drop_stale_duplicate_pairs(user, key)
        known = state.known_duplicate_pairs(user)
        seed = state.take_duplicate_seed(user)
        group = self._group_candidates(environment, known, seed, checkpoint)
        known |= {candidate.key for candidate in group}
        identical = sum(likely_identical(pair.clip_score, pair.first_size, pair.second_size) for pair in group)
        clip = self._clip_candidates(
            environment, known, seed, COMPARE_PAIRS - len(group), LIKELY_IDENTICAL_PAIRS - identical, checkpoint
        )
        candidates = alternated(group, clip)
        with self._guard:
            self._progress.total = len(candidates)
        kept: Counter[str] = Counter()
        queued = 0
        with closing(environment.client()) as client, closing(self._judged(client, candidates, checkpoint)) as judged:
            for candidate, verdicts in judged:
                stored = False
                kind = capped_kind(verdicts, candidate.first_size, candidate.second_size)
                if kind is None or kept[kind] < QUEUE_CAPS[kind]:
                    state.store_duplicate_pair(
                        user,
                        DuplicatePair(
                            *candidate.key,
                            candidate.source,
                            candidate.clip_score,
                            candidate.first_size,
                            candidate.second_size,
                            json.dumps(verdicts),
                            key,
                        ),
                    )
                    if kind is not None:
                        kept[kind] += 1
                    stored = True
                queued += stored
                with self._guard:
                    self._progress.done += 1
                    self._progress.queued = queued
                if queued >= RUN_PAIRS:
                    break

    def _group_candidates(
        self, environment: DuplicateEnvironment, known: Collection[PairKey], seed: int, checkpoint: Checkpoint
    ) -> list[Candidate]:
        """Up to `GROUP_PAIRS` pairs from Immich's duplicate groups whose two assets have a stored embedding.

        At most `LIKELY_IDENTICAL_PAIRS` of them are likely identical ones.
        """
        checkpoint()
        with environment.suspects.open() as session:
            images = session.duplicate_images()
        sizes = {image.asset_id: (image.width, image.height) for image in images}
        found: list[Candidate] = []
        identical = 0
        for batch in itertools.batched(group_pairs(images, known, seed), GROUP_BATCH, strict=False):
            checkpoint()
            chunk = environment.reads.read(list(dict.fromkeys(itertools.chain.from_iterable(batch))))
            if not chunk.ids:
                continue
            units = dict(zip(chunk.ids, normalize_rows(chunk.matrix), strict=True))
            for one, other in batch:
                if one in units and other in units:
                    score = min(float(units[one] @ units[other]), 1.0)
                    if likely_identical(score, sizes[one], sizes[other]):
                        if identical >= LIKELY_IDENTICAL_PAIRS:
                            continue
                        identical += 1
                    found.append(Candidate((one, other), FROM_IMMICH, score, sizes[one], sizes[other]))
                    if len(found) >= GROUP_PAIRS:
                        return found
        return found

    def _clip_candidates(
        self,
        environment: DuplicateEnvironment,
        known: Collection[PairKey],
        seed: int,
        total: int,
        identical: int,
        checkpoint: Checkpoint,
    ) -> list[Candidate]:
        """Up to `total` pairs of CLIP neighbors, from a sample of assets the seed chooses.

        At most `identical` of them are likely identical ones.
        """
        checkpoint()
        chunks: list[EmbeddingChunk] = []
        for batch in itertools.batched(environment.reads.sample(QUERY_SAMPLE, seed), READ_CHUNK, strict=False):
            checkpoint()
            chunk = environment.reads.read(list(batch))
            if chunk.ids:
                chunks.append(chunk)
        if not chunks:
            return []
        ids = [asset_id for chunk in chunks for asset_id in chunk.ids]
        queries = np.concatenate([chunk.matrix for chunk in chunks])
        with closing(environment.reads.stream(STREAM_CHUNK)) as library:
            scored = neighbor_pairs(ids, queries, library, checkpoint)
        unknown = {key: score for key, score in scored.items() if key not in known}
        unknown = self._limit_identical(environment, unknown, identical, seed, checkpoint)
        keys = band_pairs(unknown, total, seed)
        with environment.suspects.open() as session:
            sizes = session.admitted(list(dict.fromkeys(itertools.chain.from_iterable(keys))))
        return [
            Candidate(key, FROM_CLIP, unknown[key], sizes[key[0]], sizes[key[1]])
            for key in keys
            if key[0] in sizes and key[1] in sizes
        ]

    def _limit_identical(
        self,
        environment: DuplicateEnvironment,
        scored: Mapping[PairKey, float],
        limit: int,
        seed: int,
        checkpoint: Checkpoint,
    ) -> dict[PairKey, float]:
        """The scored pairs with no more than `limit` likely identical ones, which the seed chooses.

        Sizes are read for the pairs close enough to be one, which are at most `NEIGHBORS` for each query.
        """
        close = [key for key, score in scored.items() if score >= LIKELY_IDENTICAL_COSINE]
        sizes: dict[str, tuple[int, int]] = {}
        with environment.suspects.open() as session:
            for batch in itertools.batched(
                dict.fromkeys(itertools.chain.from_iterable(close)), READ_CHUNK, strict=False
            ):
                checkpoint()
                sizes |= session.admitted(list(batch))
        identical = [
            (one, other)
            for one, other in close
            if one in sizes and other in sizes and likely_identical(scored[one, other], sizes[one], sizes[other])
        ]
        identical.sort(key=lambda key: hash_order("identical", *key, seed=seed))
        passed_over = set(identical[limit:])
        return {key: score for key, score in scored.items() if key not in passed_over}

    def _judged(
        self, client: ImageClient, candidates: Sequence[Candidate], checkpoint: Checkpoint
    ) -> Generator[tuple[Candidate, dict[str, dict[str, Any]]]]:
        """Each candidate every engine could judge, with its verdicts. A pair that fails is counted by reason."""

        def fetch(asset_id: str) -> Image.Image:
            checkpoint()
            return decode_rgb(client.asset_image(asset_id, "preview", edited=True).content)

        in_a_row = 0
        for candidate in candidates:
            verdicts: dict[str, dict[str, Any]] | None = None
            reason = ""
            try:
                first, second = (fetch(asset_id) for asset_id in candidate.key)
                verdicts = judge(self._engines, first, second)
            except ImmichError as error:
                if error.status is None:
                    raise _EndedError(f"Immich failed: {error}") from error
                reason = "immich refused the preview"
            except OSError, ValueError, Image.DecompressionBombError:
                reason = "undecodable preview"
            except cv2.error:
                reason = "the pictures could not be compared"
            if verdicts is None:
                in_a_row += 1
                with self._guard:
                    self._progress.skipped[reason] = self._progress.skipped.get(reason, 0) + 1
                    self._progress.done += 1
                if in_a_row >= SKIP_RUN_LIMIT:
                    raise _EndedError(f"{SKIP_RUN_LIMIT} pairs in a row failed, so the search ends")
            else:
                in_a_row = 0
                yield candidate, verdicts
