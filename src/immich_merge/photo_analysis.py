"""The photo analysis (ARCHITECTURE.md section 15, Analysis).

It runs in the background by the lifecycle of `background_scan`, beside any other scan and any run.
It looks once at each photo's edited preview, stores small features of it in `state.db`, and writes nothing to Immich.
A later run analyzes only the photos whose preview or whose features changed, and those that failed.
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np
from PIL import Image

from immich_merge import state
from immich_merge.background_scan import (
    FAILED,
    RUNNING,
    BackgroundScan,
    EndedError,
    Progress,
    ScanEndedError,
)
from immich_merge.clip_scan import SKIP_RUN_LIMIT, ImageClient
from immich_merge.duplicate_engines import color_square
from immich_merge.immich_client import ImmichError
from immich_merge.media import decode_rgb
from immich_merge.orientation import SuspectError, SuspectReads, busy_queues, gray_square
from immich_merge.state import HeldFeatures, PhotoFeatures, UserState

FEATURES_VERSION = 1
"""Raised whenever the features change, so the next run analyzes every photo again."""
BATCH = 100
"""How many photos' rows one transaction stores, and how often the queues are looked at."""
QUEUE_WAIT_SECONDS = 30.0
"""How long the run waits before it looks at Immich's busy queues again."""


def gray_signature(image: Image.Image) -> bytes:
    """The gray square the signature engine compares, one byte a pixel, whose values are whole numbers."""
    return gray_square(image).astype(np.uint8).tobytes()


def color_statistics(image: Image.Image) -> bytes:
    """The mean of each channel, then the standard deviation of each, in OpenCV's 8 bit Lab, as little-endian float32.

    They are taken over the small color square, so turning the picture moves them by rounding at most.
    """
    lab = cv2.cvtColor(color_square(image).astype(np.uint8), cv2.COLOR_RGB2LAB).astype(np.float64)
    return np.concatenate((lab.mean(axis=(0, 1)), lab.std(axis=(0, 1)))).astype("<f4").tobytes()


def not_current(versions: dict[str, str], held: dict[str, HeldFeatures]) -> tuple[list[str], list[str]]:
    """The photos whose stored row is not of the current versions, then those whose failure is.

    A run does both. Only the first are left to analyze, since a failed photo has been looked at.
    """
    changed: list[str] = []
    failed: list[str] = []
    for asset_id, preview_version in versions.items():
        row = held.get(asset_id)
        if row is None or row.preview_version != preview_version or row.features_version != FEATURES_VERSION:
            changed.append(asset_id)
        elif row.failed:
            failed.append(asset_id)
    return changed, failed


def photos_to_analyze(user: UserState, reads: SuspectReads) -> int:
    """How many photos of the library are left to analyze."""
    with reads.open() as session:
        versions = session.preview_versions()
    changed, _failed = not_current(versions, state.held_features(user))
    return len(changed)


@dataclass(frozen=True)
class AnalysisEnvironment:
    """What a run reads and calls. `queue_status` answers None where the admin key cannot read queues."""

    reads: SuspectReads
    client: Callable[[], ImageClient]
    queue_status: Callable[[], list[dict[str, Any]] | None]


@dataclass
class AnalysisProgress(Progress):
    """What the analysis's document adds. `total` counts the photos this run has to do.

    `unchanged` is None until the run has read the library.
    """

    unchanged: int | None = None
    skipped: int = 0
    waiting_for: list[str] = field(default_factory=list[str])


@dataclass
class _Plan:
    """What the preflight found, which the thread then uses."""

    environment: AnalysisEnvironment
    images: ImageClient
    user: UserState
    stop: threading.Event = field(default_factory=threading.Event)


class PhotoAnalysis(BackgroundScan[_Plan, AnalysisProgress]):
    """The photo analysis: one at a time, in the background, with a state document the routes read.

    `environment` is None while the analysis is unconfigured, and `unconfigured` then says why.
    """

    name = "photo analysis"
    thread_name = "photo-analysis"

    def __init__(self, user: UserState, environment: AnalysisEnvironment | None, unconfigured: str) -> None:
        super().__init__(AnalysisProgress(), unconfigured)
        self._user = user
        self._environment = environment

    def read(self) -> dict[str, Any]:
        """`{run, state, done, total, unchanged, skipped, waiting_for, error}`, with 503 while unconfigured."""
        if self._environment is None:
            raise SuspectError(503, self._unconfigured)
        return self.document()

    def _configured(self) -> bool:
        return self._environment is not None

    def _started(self, run: str) -> AnalysisProgress:
        return AnalysisProgress(run=run, state=RUNNING)

    def _prepare(self) -> _Plan:
        environment = self._environment
        assert environment is not None
        user = self._user.fixed()
        return _Plan(environment, environment.client(), user)

    def _close(self, plan: _Plan) -> None:
        self._set(waiting_for=[])
        plan.images.close()

    def _scan(self, plan: _Plan) -> None:
        """Drop the rows of photos that are gone, then analyze the photos whose stored row is not current.

        The versions are read once. A photo that changes during the run is stored under its older one,
        so the next run analyzes it again.
        """
        self._wait(plan)
        with plan.environment.reads.open() as session:
            versions = session.preview_versions()
        state.drop_missing_features(plan.user, versions.keys())
        held = state.held_features(plan.user)
        changed, failed = not_current(versions, held)
        wanted = [*sorted(changed), *sorted(failed)]
        self._set(total=len(wanted), unchanged=len(versions) - len(wanted))
        self._analyze_all(plan, wanted, versions, held)

    def _analyze_all(
        self, plan: _Plan, asset_ids: list[str], versions: dict[str, str], held: dict[str, HeldFeatures]
    ) -> None:
        """Analyze the photos in order, storing each batch however it ends.

        Too many failures in a row end the run. A photo that failed before does not count among them,
        so a few broken photos never end every later run.
        """
        streak = 0
        for start in range(0, len(asset_ids), BATCH):
            self._wait(plan)
            rows: list[PhotoFeatures] = []
            try:
                for asset_id in asset_ids[start : start + BATCH]:
                    self._checkpoint(plan)
                    row = self._analyze(plan.images, asset_id, versions[asset_id])
                    rows.append(row)
                    if row.failure is None:
                        streak = 0
                        self._add(done=1)
                        continue
                    self._add(done=1, skipped=1)
                    earlier = held.get(asset_id)
                    if earlier is None or not earlier.failed:
                        streak += 1
                    if streak >= SKIP_RUN_LIMIT:
                        raise EndedError(
                            FAILED, f"{SKIP_RUN_LIMIT} photos in a row were skipped, so Immich looks to be failing"
                        )
            finally:
                if rows:
                    state.store_features(plan.user, rows)

    def _wait(self, plan: _Plan) -> None:
        """Wait while Immich works on a queue that changes previews or competes with the reads."""
        while True:
            self._checkpoint(plan)
            queues = plan.environment.queue_status()
            busy = [] if queues is None else busy_queues(queues)
            self._set(waiting_for=busy)
            if not busy:
                return
            plan.stop.wait(QUEUE_WAIT_SECONDS)

    def _analyze(self, images: ImageClient, asset_id: str, preview_version: str) -> PhotoFeatures:
        """The features of one photo's edited preview, or why it has none."""
        try:
            image = decode_rgb(images.asset_image(asset_id, "preview", edited=True).content)
        except ImmichError as error:
            if error.status is None:
                raise ScanEndedError(f"Immich failed: {error}") from error
            return PhotoFeatures(asset_id, preview_version, FEATURES_VERSION, str(error))
        except (OSError, ValueError, Image.DecompressionBombError) as error:
            return PhotoFeatures(asset_id, preview_version, FEATURES_VERSION, f"{type(error).__name__}: {error}")
        return PhotoFeatures(
            asset_id,
            preview_version,
            FEATURES_VERSION,
            color=color_statistics(image),
            gray=gray_signature(image),
        )
