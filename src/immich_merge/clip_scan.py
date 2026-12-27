"""The CLIP detector's scan (ARCHITECTURE.md section 14, CLIP Detector).

It is a background thread with a stop flag, its own lock, and a state document held in memory.
It is not a merge run, so training for many minutes never holds the slot that merges and applies need.
A scan checks the model, finds or trains a classifier, scores every stored embedding, and confirms the likeliest.
It writes nothing to Immich.
Each confirmed candidate's check, opinion, and proposal land in one `state.db` transaction.
"""

import contextlib
import itertools
import json
import threading
import time
import uuid
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

import numpy as np
import psycopg
from numpy.typing import NDArray
from PIL import Image

from immich_merge import state
from immich_merge.clip_detector import (
    ImageDecodeError,
    TurnClassifier,
    choose_turn,
    cosine_rows,
    median_cosine,
    split_assets,
    train,
    turn_labels,
    turned_pngs,
)
from immich_merge.face_settings import lookup
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.immich_client import (
    ImageBytes,
    ImmichError,
    MachineLearningAssetError,
    MachineLearningClient,
    MachineLearningError,
    MachineLearningServiceError,
    choose_ml_url,
)
from immich_merge.immich_schema import (
    SMART_SEARCH_GRANTED,
    SMART_SEARCH_MISSING,
    check_smart_search,
    connect_read_only,
)
from immich_merge.orientation import (
    Orientation,
    PostgresSuspectReads,
    ReadFailedError,
    SuspectError,
    database_failure,
    resolve_owner_id,
)
from immich_merge.postgres_source import EmbeddingChunk, SmartSearchReads
from immich_merge.state import Proposal, UserState

CLASSIFIER_FLOOR = 0.40
MODEL_CHECK_FLOOR = 0.98
STAGE1_THRESHOLD = 0.25
CONFIRM_CAP = 500
TRAINING_SAMPLE = 2000
TRAINING_MINIMUM = 100
MODEL_CHECK_SAMPLE = 20
MODEL_CHECK_MINIMUM = 5
REFERENCE_COUNT = 20
REFERENCE_MINIMUM = 12
SKIP_RUN_LIMIT = 10
READ_CHUNK = 500
SEED_RANGE = 2**31
STOP_JOIN_SECONDS = 5.0
REMEDY = "Run smart search again on all assets in Immich to renew the stored embeddings."
IDLE = "idle"
RUNNING = "running"
FINISHED = "finished"
STOPPED = "stopped"
FAILED = "failed"
SETTINGS = ("machineLearning.enabled", "machineLearning.clip.enabled")


def disabled_setting(config: dict[str, Any]) -> str | None:
    """The first of the settings the scan needs that is not on in Immich's config, or None where all are."""
    for name in SETTINGS:
        if lookup(config, tuple(name.split("."))) is not True:
            return name
    return None


class MachineLearningApi(Protocol):
    """The machine-learning calls a scan makes, bound to the service it found."""

    def encode(self, image_bytes: bytes, model_name: str) -> NDArray[np.float32]:
        """Encode one image and return its embedding."""
        ...

    def close(self) -> None:
        """Release the connection pool."""
        ...


class ImageClient(Protocol):
    """The one Immich call a scan makes."""

    def asset_image(self, asset_id: str, size: str, edited: bool = False) -> ImageBytes:
        """Fetch an asset image, the edited one when `edited`."""
        ...

    def close(self) -> None:
        """Release resources."""
        ...


class ClipReads(Protocol):
    """The owner-scoped database reads of a scan, over the admitted assets that have an embedding and no edit."""

    def smart_search_state(self) -> str:
        """Whether `smart_search` is granted, missing, or not granted."""
        ...

    def count(self) -> int:
        """How many assets a scan can score."""
        ...

    def edited(self, asset_ids: Sequence[str]) -> set[str]:
        """The named assets that now carry an edit."""
        ...

    def sample(self, size: int, seed: int | str = 0) -> list[str]:
        """Up to `size` of their ids, in an order that one seed repeats."""
        ...

    def read(self, asset_ids: Sequence[str]) -> EmbeddingChunk:
        """The stored embeddings of the named assets."""
        ...

    def stream(self, rows: int) -> Generator[EmbeddingChunk]:
        """Every embedding in chunks of at most `rows`."""
        ...


AdminConfig = Callable[[], dict[str, Any] | None]
MachineLearningConnect = Callable[[Sequence[str]], MachineLearningApi]


@dataclass(frozen=True)
class ClipEnvironment:
    """What a scan reads and calls, each replaceable in tests.

    `admin_config` returns None where there is no admin key.
    `connect` returns a client bound to the first service that answers.
    `version` reads the Immich server version and raises `ImmichError` where it cannot.
    """

    reads: ClipReads
    admin_config: AdminConfig
    connect: MachineLearningConnect
    client: Callable[[], ImageClient]
    version: Callable[[], str]


class PostgresClipReads:
    """The production reads, which resolve the key's owner on each call and map a failure to `ReadFailedError`."""

    def __init__(self, url: str, resolve_owner: Callable[[], str]) -> None:
        self._url = url
        self._resolve = resolve_owner

    def _reads(self) -> SmartSearchReads:
        return SmartSearchReads(self._url, resolve_owner_id(self._resolve))

    def smart_search_state(self) -> str:
        """Read the table's presence and grant."""
        try:
            with connect_read_only(self._url) as conn, conn.cursor() as cur:
                return check_smart_search(cur)
        except psycopg.Error as error:
            raise database_failure(error) from error

    def count(self) -> int:
        """Count the assets a scan can score."""
        return self._guarded(lambda reads: reads.count())

    def edited(self, asset_ids: Sequence[str]) -> set[str]:
        """Find the named assets that carry an edit."""
        with PostgresSuspectReads(self._url, self._resolve).open() as session:
            return set(session.edits(list(asset_ids)))

    def sample(self, size: int, seed: int | str = 0) -> list[str]:
        """Sample their ids."""
        return self._guarded(lambda reads: reads.sample(size, seed))

    def read(self, asset_ids: Sequence[str]) -> EmbeddingChunk:
        """Read the named assets' embeddings."""
        return self._guarded(lambda reads: reads.read(asset_ids))

    def stream(self, rows: int) -> Generator[EmbeddingChunk]:
        """Stream every embedding, mapping a database failure to `ReadFailedError`."""
        try:
            yield from self._reads().stream(rows)
        except psycopg.Error as error:
            raise database_failure(error) from error

    def _guarded[T](self, work: Callable[[SmartSearchReads], T]) -> T:
        reads = self._reads()
        try:
            return work(reads)
        except psycopg.Error as error:
            raise database_failure(error) from error


def connect_machine_learning(override: str | None) -> MachineLearningConnect:
    """A connector that picks the service by `choose_ml_url` and binds a client to it."""

    def connect(urls: Sequence[str]) -> MachineLearningApi:
        return MachineLearningClient(choose_ml_url(urls, override))

    return connect


class AssetSkippedError(Exception):
    """One asset failed on its own, with the reason the report counts it under."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ScanEndedError(Exception):
    """The run cannot go on, since Immich or the service is failing rather than one asset."""


@dataclass(frozen=True)
class AssetEncodes:
    """The service's answers for one asset: the preview as fetched, and the leading turned PNGs, each as asked."""

    as_fetched: NDArray[np.float32] | None
    turns: list[NDArray[np.float32]]


def encode_asset(
    fetch: Callable[[str], bytes],
    encode: Callable[[bytes], NDArray[np.float32]],
    asset_id: str,
    *,
    as_fetched: bool,
    turns: int,
    before_request: Callable[[], None] = lambda: None,
) -> AssetEncodes:
    """Fetch an asset's preview and encode it as fetched and turned, for the first `turns` of 0, 90, 180, and 270.

    `before_request` runs before the preview fetch and before each encode, so a caller can stop between requests.

    The preview is always decoded first, so a corrupt one never reaches the service.
    A 4xx or 5xx from Immich, an undecodable preview, and a 4xx from the service skip the asset.
    A failure of Immich with no status raises `ScanEndedError`, and so does a failure of the service.
    """
    try:
        before_request()
        preview = fetch(asset_id)
        pngs = turned_pngs(preview)
        before_request()
        first = encode(preview) if as_fetched else None
        encoded: list[NDArray[np.float32]] = []
        for png in pngs[:turns]:
            before_request()
            encoded.append(encode(png))
        return AssetEncodes(first, encoded)
    except ImmichError as error:
        if error.status is None:
            raise ScanEndedError(f"Immich failed: {error}") from error
        raise AssetSkippedError("immich refused the preview") from error
    except (ImageDecodeError, Image.DecompressionBombError) as error:
        raise AssetSkippedError("undecodable preview") from error
    except MachineLearningAssetError as error:
        raise AssetSkippedError("service refused the image") from error
    except MachineLearningServiceError as error:
        raise ScanEndedError(f"The machine-learning service failed: {error}") from error


class ScanHandle:
    """The scan one `begin` started: its thread, its own stop event, and its final state document once it ended."""

    def __init__(self) -> None:
        self.thread: threading.Thread | None = None
        self.final: dict[str, Any] | None = None
        self.stop = threading.Event()
        self.ended = False

    def join(self, timeout: float | None = None) -> None:
        """Wait for this scan's thread, never another scan's."""
        if self.thread is not None:
            self.thread.join(timeout)


class _EndedError(Exception):
    """A scan's end before its last step: `outcome` is finished or failed, with the message the tab shows."""

    def __init__(self, outcome: str, message: str) -> None:
        super().__init__(message)
        self.outcome = outcome
        self.message = message


class _StoppedError(Exception):
    """The user stopped the scan, which is noticed between two requests."""


@dataclass
class _Plan:
    """What the preflight found, which the thread then uses."""

    model: str
    version: str
    machine_learning: MachineLearningApi
    images: ImageClient
    user: UserState
    seed: int = 0
    dimension: int = 0
    stop: threading.Event = field(default_factory=threading.Event)


@dataclass
class _Active:
    """The classifier the scan scores with, and its row in `state.db`."""

    classifier: TurnClassifier
    row_id: int
    info: dict[str, Any]


@dataclass
class _Progress:
    """The state document's moving parts, guarded by the scan's guard."""

    run: str | None = None
    state: str = IDLE
    phase: str | None = None
    done: int = 0
    total: int = 0
    added: int = 0
    updated: int = 0
    kept: int = 0
    unscored: int = 0
    error: str | None = None
    classifier: dict[str, Any] | None = None
    model_check: dict[str, Any] | None = None


def pack_weights(classifier: TurnClassifier) -> bytes:
    """The weights then the bias as little-endian float64, which `unpack_weights` reads back."""
    return np.concatenate([classifier.weights.ravel(), classifier.bias]).astype("<f8").tobytes()


def unpack_weights(data: bytes, dimension: int) -> TurnClassifier:
    """The classifier `pack_weights` stored, or a `ValueError` where the bytes do not fit the dimension."""
    values = np.frombuffer(data, dtype="<f8").astype(np.float64)
    if values.size != dimension * 4 + 4:
        raise ValueError("the stored weights do not fit the stored dimension")
    return TurnClassifier(values[: dimension * 4].reshape(dimension, 4).copy(), values[dimension * 4 :].copy())


def _classifier_info(model: str, version: str, holdout_accuracy: float) -> dict[str, Any]:
    """The classifier shape of the running and the idle document, so the two cannot drift apart."""
    return {"model": model, "version": version, "holdout_accuracy": holdout_accuracy}


def _classifier_json(row: state.ClipClassifier) -> dict[str, Any]:
    return _classifier_info(row.model_name, row.immich_version, row.holdout_accuracy)


class ClipScan:
    """The CLIP scan: one at a time, in the background, with a state document the routes read.

    `queue` and `environment` are None while the tab is unconfigured, and `unconfigured` then says why.
    """

    def __init__(
        self,
        user: UserState,
        queue: Orientation | None,
        environment: ClipEnvironment | None,
        unconfigured: str,
        seed: Callable[[], int] = lambda: time.time_ns() % SEED_RANGE,
    ) -> None:
        self._seed = seed
        self._user = user
        self._queue = queue
        self._environment = environment
        self._unconfigured = unconfigured
        self._lock = threading.Lock()
        self._guard = threading.Lock()
        self._current: ScanHandle | None = None
        self._closed = False
        self._thread: threading.Thread | None = None
        self._progress = _Progress()
        self._streak = 0
        self._mark = state.ChangeMark(0, frozenset())
        self._fixed: set[str] = set()

    @property
    def running(self) -> bool:
        """Whether a scan holds the lock."""
        return self._lock.locked()

    def document(self) -> dict[str, Any]:
        """`{run, state, phase, done, total, added, updated, kept, unscored, error, classifier, model_check}`.

        `run` is a random mark each scan gets as it starts, so a reader can tell one scan from the next.
        """
        with self._guard:
            document = self._snapshot()
        if document["state"] == IDLE:
            latest = state.latest_clip_classifier(self._user)
            document["classifier"] = None if latest is None else _classifier_json(latest)
        return document

    def _snapshot(self) -> dict[str, Any]:
        """The progress as the state document holds it, read under the guard the caller holds."""
        progress = self._progress
        return {
            "run": progress.run,
            "state": progress.state,
            "phase": progress.phase,
            "done": progress.done,
            "total": progress.total,
            "added": progress.added,
            "updated": progress.updated,
            "kept": progress.kept,
            "unscored": progress.unscored,
            "error": progress.error,
            "classifier": progress.classifier,
            "model_check": progress.model_check,
        }

    def start(self) -> dict[str, Any]:
        """Start a scan in the background and answer its state document, with the refusals of `begin`."""
        self.begin()
        return self.document()

    def begin(self) -> ScanHandle:
        """Check what the scan needs and start it in the background, handing back the scan it started.

        It raises `SuspectError` with 409 while a scan runs, 503 naming what is missing, and 502 for a failed read.
        """
        if self._queue is None or self._environment is None:
            raise SuspectError(503, self._unconfigured)
        if not self._lock.acquire(blocking=False):
            raise SuspectError(409, "A CLIP scan is already running")
        handle = ScanHandle()
        plan: _Plan | None = None
        with self._guard:
            previous = self._progress
            previous_thread = self._thread
            closed = self._closed
            if not closed:
                self._progress = _Progress(run=uuid.uuid4().hex, state=RUNNING, phase="checking")
                self._current = handle
        if closed:
            self._lock.release()
            raise SuspectError(503, "The app is shutting down, so no CLIP scan starts")
        try:
            plan = self._prepare(self._environment)
            plan.stop = handle.stop
            self._streak = 0
            thread = threading.Thread(target=self._run, args=(plan, handle), name="clip-scan", daemon=True)
            with self._guard:
                handle.thread = thread
                self._thread = thread
                thread.start()
        except BaseException:
            if plan is not None:
                for close in (plan.machine_learning.close, plan.images.close):
                    with contextlib.suppress(Exception):
                        close()
            with self._guard:
                handle.ended = True
                handle.thread = None
                self._thread = previous_thread
                self._progress = previous
            self._lock.release()
            raise
        return handle

    def stop(self) -> dict[str, Any]:
        """Ask the scan to stop after its current request. It raises `SuspectError` with 409 where none runs.

        The answer is read before the guard is released, so it is always of the scan asked to stop.
        """
        with self._guard:
            handle = self._current
            if handle is None or handle.ended:
                raise SuspectError(409, "No CLIP scan is running")
            handle.stop.set()
            return self._snapshot()

    def join(self, timeout: float | None = None) -> None:
        """Wait for the latest scan's thread, which the app's shutdown does within its deadline."""
        with self._guard:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def begin_shutdown(self) -> None:
        """Refuse every later start and ask a running scan to stop, which also frees a tick waiting on it."""
        with self._guard:
            self._closed = True
            handle = self._current
            if handle is not None and not handle.ended:
                handle.stop.set()

    def _prepare(self, environment: ClipEnvironment) -> _Plan:
        try:
            config = environment.admin_config()
        except ImmichError as error:
            if error.status in (401, 403):
                raise SuspectError(
                    503, f"The admin API key cannot read Immich's config, since it needs adminConfig.read: {error}"
                ) from error
            raise SuspectError(502, f"Reading Immich's config failed: {error}") from error
        if config is None:
            raise SuspectError(503, "The admin API key is not set, so the CLIP scan is unavailable")
        off = disabled_setting(config)
        if off is not None:
            raise SuspectError(503, f"The setting {off} is off in Immich, so there is nothing to encode with")
        model = lookup(config, ("machineLearning", "clip", "modelName"))
        if not isinstance(model, str) or not model:
            raise SuspectError(503, "Immich's config names no CLIP model")
        try:
            table = environment.reads.smart_search_state()
        except ReadFailedError as error:
            raise SuspectError(502, str(error)) from error
        if table == SMART_SEARCH_MISSING:
            raise SuspectError(503, "The smart_search table is missing from Immich's database")
        if table != SMART_SEARCH_GRANTED:
            raise SuspectError(503, "The database role has no SELECT on smart_search, which the CLIP scan reads")
        try:
            version = environment.version()
        except ImmichError as error:
            raise SuspectError(502, f"Reading Immich's version failed: {error}") from error
        urls = lookup(config, ("machineLearning", "urls"))
        listed = [str(url) for url in cast("list[object]", urls)] if isinstance(urls, list) else []
        try:
            service = environment.connect(listed)
        except MachineLearningError as error:
            raise SuspectError(503, str(error)) from error
        try:
            images = environment.client()
        except BaseException:
            service.close()
            raise
        return _Plan(model, version, service, images, self._user.fixed(), self._seed())

    def _run(self, plan: _Plan, handle: ScanHandle) -> None:
        outcome: str | None = FAILED
        message: str | None = "The CLIP scan ended unexpectedly"
        try:
            try:
                self._scan(plan)
                outcome, message = FINISHED, None
            except _EndedError as ended:
                outcome, message = ended.outcome, ended.message
            except _StoppedError:
                outcome, message = STOPPED, None
            except ScanEndedError as error:
                outcome, message = FAILED, str(error)
            except (ReadFailedError, psycopg.Error, OSError, ValueError) as error:
                outcome, message = FAILED, str(error) or type(error).__name__
            except Exception as error:
                outcome, message = FAILED, f"The CLIP scan crashed: {type(error).__name__}"
        finally:
            for close in (plan.machine_learning.close, plan.images.close):
                with contextlib.suppress(Exception):
                    close()
            with self._guard:
                self._progress.state = outcome or FAILED
                self._progress.error = message
                handle.ended = True
            handle.final = self.document()
            self._lock.release()

    def _set(self, **changes: Any) -> None:
        with self._guard:
            for name, value in changes.items():
                setattr(self._progress, name, value)

    def _add(self, **amounts: int) -> None:
        with self._guard:
            for name, amount in amounts.items():
                setattr(self._progress, name, getattr(self._progress, name) + amount)

    @staticmethod
    def _checkpoint(plan: _Plan) -> None:
        if plan.stop.is_set():
            raise _StoppedError

    def _scan(self, plan: _Plan) -> None:
        assert self._environment is not None
        self._checkpoint(plan)
        reads = self._environment.reads
        count = reads.count()
        if count == 0:
            raise _EndedError(
                FINISHED, "There is nothing to score, since no admitted asset has a stored embedding and no edit"
            )
        if count < MODEL_CHECK_MINIMUM:
            raise _EndedError(FINISHED, f"Only {count} assets can be scored, too few to check the model against")
        plan.dimension = self._model_check(plan)
        active = self._stored_classifier(plan) or self._train(plan)
        self._set(classifier=active.info)
        candidates = self._score(plan, active, count)
        self._confirm(plan, active, candidates)

    def _encode(self, plan: _Plan, asset_id: str, *, as_fetched: bool, turns: int) -> AssetEncodes | None:
        """Fetch and encode one asset, or None where it was skipped, which also counts it and watches the streak.

        The stop flag is read before every request, so a stop lands after the request in flight.
        """
        try:
            result = encode_asset(
                lambda asset: plan.images.asset_image(asset, "preview", edited=True).content,
                lambda image: plan.machine_learning.encode(image, plan.model),
                asset_id,
                as_fetched=as_fetched,
                turns=turns,
                before_request=lambda: self._checkpoint(plan),
            )
        except AssetSkippedError:
            self._streak += 1
            self._add(unscored=1)
            if self._streak >= SKIP_RUN_LIMIT:
                raise _EndedError(
                    FAILED, f"{SKIP_RUN_LIMIT} assets in a row were skipped, so Immich looks to be failing"
                ) from None
            return None
        self._streak = 0
        return result

    @staticmethod
    def _expect_dimension(plan: _Plan, views: Sequence[NDArray[np.float32]]) -> None:
        """End the scan as a service failure where an answer after the model check has another dimension."""
        for view in views:
            if view.shape != (plan.dimension,):
                raise _EndedError(
                    FAILED,
                    f"The service answered {view.shape[0]} dimensions, where the stored embeddings hold "
                    f"{plan.dimension}",
                )

    def _model_check(self, plan: _Plan) -> int:
        """Compare unturned previews with their stored embeddings, and return the stored dimension."""
        assert self._environment is not None
        self._set(phase="checking", done=0)
        ids = self._environment.reads.sample(MODEL_CHECK_SAMPLE, plan.seed)
        chunk = self._environment.reads.read(ids)
        stored = dict(zip(chunk.ids, chunk.matrix, strict=True))
        self._set(total=len(ids))
        pairs: list[tuple[NDArray[np.float32], NDArray[np.float32]]] = []
        for asset_id in ids:
            try:
                found = None if asset_id not in stored else self._encode(plan, asset_id, as_fetched=True, turns=0)
            except ScanEndedError, _EndedError, _StoppedError:
                self._set(model_check={"answers": len(pairs), "median_cosine": None, "below_floor_share": None})
                raise
            if found is not None and found.as_fetched is not None:
                if found.as_fetched.shape != stored[asset_id].shape:
                    self._set(model_check={"answers": len(pairs), "median_cosine": None, "below_floor_share": None})
                    raise _EndedError(
                        FAILED,
                        f"Model mismatch: the service answered {found.as_fetched.shape[0]} dimensions and the "
                        f"stored embeddings hold {stored[asset_id].shape[0]}. {REMEDY}",
                    )
                pairs.append((stored[asset_id], found.as_fetched))
            self._add(done=1)
        if len(pairs) < MODEL_CHECK_MINIMUM:
            self._set(model_check={"answers": len(pairs), "median_cosine": None, "below_floor_share": None})
            raise _EndedError(
                FAILED, f"The model could not be checked, since {len(pairs)} of {len(ids)} sampled assets answered"
            )
        left, right = np.stack([left for left, _ in pairs]), np.stack([right for _, right in pairs])
        median = median_cosine(left, right)
        share = float((cosine_rows(left, right) < MODEL_CHECK_FLOOR).mean())
        self._set(model_check={"answers": len(pairs), "median_cosine": median, "below_floor_share": share})
        if median < MODEL_CHECK_FLOOR:
            raise _EndedError(
                FAILED,
                f"Model mismatch: the median cosine between the stored embeddings and the service's is {median:.3f}, "
                f"below {MODEL_CHECK_FLOOR}. {REMEDY}",
            )
        return int(pairs[0][0].shape[0])

    def _stored_classifier(self, plan: _Plan) -> _Active | None:
        """The classifier stored for the key, unless the reference check retires it.

        The check stops once too few references are left to reach REFERENCE_MINIMUM, as with a classifier stored with
        five. That takes fewer failures than SKIP_RUN_LIMIT, so lost references retrain rather than end every scan.
        So each phase of a scan counts its skips in a row from zero.
        """
        self._streak = 0
        row = state.clip_classifier(plan.user, plan.model, plan.version)
        if row is None or row.dimension != plan.dimension:
            return None
        references = cast("list[dict[str, Any]]", json.loads(row.reference_json)["assets"])
        self._set(done=0, total=len(references))
        cosines: list[float] = []
        assert self._environment is not None
        edited = self._environment.reads.edited([str(reference["asset_id"]) for reference in references])
        usable = [reference for reference in references if str(reference["asset_id"]) not in edited]
        self._add(done=len(references) - len(usable))
        for position, reference in enumerate(usable):
            if len(cosines) + len(usable) - position < REFERENCE_MINIMUM:
                return None
            kept = np.asarray(reference["embedding"], dtype=np.float32)
            found = self._encode(plan, str(reference["asset_id"]), as_fetched=False, turns=1)
            self._add(done=1)
            if found is None or not found.turns:
                continue
            self._expect_dimension(plan, found.turns)
            cosines.append(float(cosine_rows(kept[None], found.turns[0][None])[0]))
        if len(cosines) < REFERENCE_MINIMUM or float(np.median(cosines)) < MODEL_CHECK_FLOOR:
            return None
        return _Active(unpack_weights(row.weights, row.dimension), row.id, _classifier_json(row))

    def _train(self, plan: _Plan) -> _Active:
        """Train on up to 2,000 assets that are not queued, and store the classifier where it clears the floor."""
        assert self._environment is not None
        self._streak = 0
        self._set(phase="training", done=0, total=0)
        queued = {row.asset_id for row in state.suspects(plan.user)}
        drawn = self._environment.reads.sample(2 * TRAINING_SAMPLE + len(queued), plan.seed)
        pool = [asset_id for asset_id in drawn if asset_id not in queued]
        if len(pool) < TRAINING_MINIMUM:
            raise _EndedError(FINISHED, f"Only {len(pool)} assets can be sampled, too few to train on")
        self._set(total=min(len(pool), TRAINING_SAMPLE))
        ids: list[str] = []
        views: list[list[NDArray[np.float32]]] = []
        for asset_id in pool:
            if len(ids) >= TRAINING_SAMPLE:
                break
            found = self._encode(plan, asset_id, as_fetched=False, turns=4)
            if found is None:
                continue
            self._expect_dimension(plan, found.turns)
            ids.append(asset_id)
            views.append(found.turns)
            self._set(done=len(ids))
        if len(ids) < TRAINING_MINIMUM:
            raise _EndedError(FINISHED, f"Only {len(ids)} assets could be encoded, too few to train on")
        by_id = dict(zip(ids, views, strict=True))
        training, held = split_assets(ids, plan.seed)

        def features(assets: Sequence[str]) -> tuple[NDArray[np.float32], NDArray[np.int64]]:
            matrix = np.stack([np.stack(by_id[asset]) for asset in assets]).reshape(-1, plan.dimension)
            return matrix, turn_labels(len(assets))

        classifier = train(*features(training))
        accuracy = classifier.accuracy(*features(held))
        if accuracy < CLASSIFIER_FLOOR:
            raise _EndedError(
                FAILED,
                f"The classifier's held-out accuracy of {accuracy:.1%} is below the floor of {CLASSIFIER_FLOOR:.0%}, "
                "so it was not stored",
            )
        references = [
            {"asset_id": asset, "embedding": [float(value) for value in by_id[asset][0]]}
            for asset in training[:REFERENCE_COUNT]
        ]
        row_id = state.store_clip_classifier(
            plan.user,
            plan.model,
            plan.version,
            plan.dimension,
            pack_weights(classifier),
            json.dumps({"assets": references}),
            len(ids),
            accuracy,
        )
        return _Active(classifier, row_id, _classifier_info(plan.model, plan.version, accuracy))

    def _score(self, plan: _Plan, active: _Active, count: int) -> dict[str, str]:
        """Stage 1: score each stored embedding in chunks, and return the candidates still worth confirming.

        Each queued photo it scores as upright, and the classifier has not checked, takes an opinion that says so.
        Each candidate comes with the fingerprint of its edits, read before stage 2 fetches its preview.
        """
        assert self._environment is not None and self._queue is not None
        self._set(phase="scoring", done=0, total=count)
        scored: list[tuple[float, str]] = []
        queued = {row.asset_id for row in state.suspects(plan.user) if row.status == "pending"}
        upright_mark = state.change_mark(plan.user)
        upright_queued: list[str] = []
        with closing(self._environment.reads.stream(READ_CHUNK)) as chunks:
            for chunk in chunks:
                self._checkpoint(plan)
                if chunk.matrix.shape[1] != plan.dimension:
                    raise _EndedError(FAILED, "The stored embeddings changed dimension during the scan")
                upright = active.classifier.upright_probability(chunk.matrix)
                scored.extend(
                    (float(score), asset_id)
                    for asset_id, score in zip(chunk.ids, upright, strict=True)
                    if score < STAGE1_THRESHOLD
                )
                upright_queued.extend(
                    asset_id
                    for asset_id, score in zip(chunk.ids, upright, strict=True)
                    if score >= STAGE1_THRESHOLD and asset_id in queued
                )
                self._add(done=len(chunk.ids))
        checked = state.clip_checked_ids(plan.user, active.row_id)
        unchecked = [asset_id for asset_id in upright_queued if asset_id not in checked]
        self._record_upright(plan, active, unchecked, upright_mark)
        likeliest = [asset_id for _, asset_id in sorted(scored) if asset_id not in checked]
        self._mark = state.change_mark(plan.user)
        candidates, self._fixed = self._queue.bound(plan.user).confirmable(likeliest)
        return dict(itertools.islice(candidates.items(), CONFIRM_CAP))

    @staticmethod
    def _detector(active: _Active) -> dict[str, Any]:
        """What a proposal and an opinion of this classifier name as their detector."""
        return {"name": "clip", "classifier_id": active.row_id, **active.info, "threshold": STAGE1_THRESHOLD}

    def _record_upright(self, plan: _Plan, active: _Active, asset_ids: list[str], mark: state.ChangeMark) -> None:
        """Store stage 1's upright opinion of each named photo.

        The stored embeddings scored are of photos with no edit, so each opinion is against an empty edit list.
        """
        assert self._queue is not None
        if not asset_ids:
            return
        fixed = self._queue.bound(plan.user).fixed_among(asset_ids)
        detail = {**self._detector(active), "stage": 1}
        unedited = edits_fingerprint([])
        opinions = [state.Opinion(asset_id, "clip", 0, None, unedited, detail) for asset_id in asset_ids]
        state.record_upright_opinions(plan.user, opinions, fixed, mark)

    def _confirm(self, plan: _Plan, active: _Active, candidates: Mapping[str, str]) -> None:
        """Stage 2: encode each candidate turned four ways, and write its check, opinion, and proposal."""
        self._streak = 0
        self._set(phase="confirming", done=0, total=len(candidates))
        for asset_id, fingerprint in candidates.items():
            found = self._encode(plan, asset_id, as_fetched=False, turns=4)
            self._add(done=1)
            if found is None:
                continue
            self._expect_dimension(plan, found.turns)
            choice = choose_turn(active.classifier.predict_proba(np.stack(found.turns)))
            turn = 90 * choice.turn
            confidence = min(max(choice.confidence or 0.0, 0.0), 1.0)
            detector = self._detector(active)
            proposal = None if turn == 0 else Proposal(asset_id, "clip", None, turn, confidence, fingerprint, detector)
            opinion = state.Opinion(
                asset_id,
                "clip",
                turn,
                None if proposal is None else confidence,
                fingerprint,
                {**detector, "stage": 2},
            )
            outcome = state.record_clip_check(plan.user, active.row_id, opinion, proposal, self._fixed, self._mark)
            if outcome is not None:
                self._add(**{outcome: 1})
