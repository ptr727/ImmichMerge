"""The rotation model's scan (ARCHITECTURE.md section 14, Rotation Model).

It runs in the background by the lifecycle of `background_scan`, beside a CLIP scan where one runs.
It looks once at each photo's stored thumbnail, and writes nothing to Immich.
Each judged photo's opinion, and its proposal where there is one, land in one `state.db` transaction.
"""

import contextlib
import hashlib
import itertools
import os
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from PIL import Image

from immich_merge import rotation_model, state
from immich_merge.background_scan import (
    FAILED,
    FINISHED,
    RUNNING,
    BackgroundScan,
    EndedError,
    Progress,
    ScanEndedError,
)
from immich_merge.clip_detector import ImageDecodeError
from immich_merge.clip_scan import SKIP_RUN_LIMIT, ImageClient
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.immich_client import ImmichError
from immich_merge.orientation import Orientation, ReadFailedError, Source, SuspectError
from immich_merge.rotation_model import Judgment, RotationModel, RotationModelError
from immich_merge.state import Proposal, UserState

SOURCE: Source = "rotation"
LIMIT = 300
"""The scan proposes no more while this many of its proposals wait for an answer."""
BATCH = 100
"""How many photos one read of the edits, the fixes, and the change mark covers."""
UNSET = "The rotation model is unavailable, since IMMICHMERGE_ROTATION_MODEL is not set"


class RotationJudge(Protocol):
    """The one call a scan makes of the model."""

    def judge(self, image_bytes: bytes) -> Judgment:
        """The turn for a picture."""
        ...


@dataclass(frozen=True)
class RotationEnvironment:
    """What a scan loads and calls, each replaceable in tests. `model_path` is None where none is configured."""

    model_path: Path | None
    client: Callable[[], ImageClient]
    load: Callable[[Path], RotationJudge] = RotationModel


def position(asset_id: str) -> float:
    """The photo's place in the scan's order, from 0 to 1, a fixed pseudo-random number from its id alone."""
    digest = hashlib.sha256(asset_id.encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


@dataclass
class _Plan:
    """What the preflight found, which the thread then uses."""

    model: RotationJudge
    images: ImageClient
    user: UserState
    stop: threading.Event = field(default_factory=threading.Event)


class RotationScan(BackgroundScan[_Plan, Progress]):
    """The rotation scan: one at a time, in the background, with a state document the routes read.

    `queue` is None while the tab is unconfigured, and `unconfigured` then says why.
    """

    name = "rotation model scan"
    thread_name = "rotation-scan"

    def __init__(
        self, user: UserState, queue: Orientation | None, environment: RotationEnvironment, unconfigured: str
    ) -> None:
        super().__init__(Progress(), unconfigured)
        self._user = user
        self._queue = queue
        self._environment = environment
        self._streak = 0
        self._passed = 0.0

    def document(self) -> dict[str, Any]:
        """`{run, state, phase, done, total, added, updated, kept, unscored, error, waiting, limit, unavailable}`.

        `waiting` counts its proposals that wait for an answer, None where Immich's database cannot be read.
        `unavailable` says why no scan can start for lack of the model file, None where the file is there.
        """
        return self._described(super().document())

    def _final(self) -> dict[str, Any]:
        with self._guard:
            return self._snapshot()

    def _described(self, document: dict[str, Any]) -> dict[str, Any]:
        waiting: int | None = None
        if self._queue is not None:
            with contextlib.suppress(ReadFailedError):
                waiting = self._queue.bound(self._user.fixed()).waiting(SOURCE)
        return {**document, "waiting": waiting, "limit": LIMIT, "unavailable": self._unavailable()}

    def _unavailable(self) -> str | None:
        path = self._environment.model_path
        if path is None:
            return UNSET
        if path.is_file() and os.access(path, os.R_OK):
            return None
        try:
            self._environment.load(path)
        except RotationModelError as error:
            return str(error)
        return None

    def stop(self) -> dict[str, Any]:
        return self._described(super().stop())

    def _configured(self) -> bool:
        return self._queue is not None

    def _started(self, run: str) -> Progress:
        return Progress(run=run, state=RUNNING)

    def _prepare(self) -> _Plan:
        path = self._environment.model_path
        if path is None:
            raise SuspectError(503, UNSET)
        try:
            model = self._environment.load(path)
        except RotationModelError as error:
            raise SuspectError(503, str(error)) from error
        user = self._user.fixed()
        return _Plan(model, self._environment.client(), user)

    def _close(self, plan: _Plan) -> None:
        plan.images.close()

    def _scan(self, plan: _Plan) -> None:
        """Judge the queued photos, then the rest by rising position, until the pause or the end."""
        assert self._queue is not None
        self._checkpoint(plan)
        queue = self._queue.bound(plan.user)
        unedited = queue.unedited_images()
        judged = state.judged_ids(plan.user, SOURCE, rotation_model.REVISION)
        rows = {row.asset_id: row.status for row in state.suspects(plan.user)}
        wanted = [each for each in unedited if each not in judged and rows.get(each) != "dismissed"]
        wanted.sort(key=position)
        queued = [each for each in wanted if each in rows]
        rest = [each for each in wanted if each not in rows]
        stored = state.rotation_mark(plan.user)
        self._passed = 0.0 if stored is None or stored.revision != rotation_model.REVISION else stored.position
        self._streak = 0
        self._set(total=len(wanted))
        self._pass(plan, queue, queued, in_order=False)
        self._pass(plan, queue, rest, in_order=True)

    def _pass(self, plan: _Plan, queue: Orientation, asset_ids: Sequence[str], *, in_order: bool) -> None:
        """Judge one phase's photos. `in_order` is the phase the mark and the pause are of.

        A skip holds the mark until a later photo is judged, so the failures that end a scan stay ahead of it.
        A phase that runs out has judged all it could, so the mark then passes the photos it skipped last.
        """
        phase: Literal["queued", "library"] = "library" if in_order else "queued"
        if asset_ids:
            self._set(phase=phase)
        for batch in itertools.batched(asset_ids, BATCH, strict=False):
            self._checkpoint(plan)
            mark = state.change_mark(plan.user)
            open_ids, fixed = queue.unedited(batch)
            for asset_id in batch:
                self._checkpoint(plan)
                if in_order:
                    self._pause(queue)
                if asset_id in open_ids:
                    judged = self._judge(plan, asset_id, fixed, mark)
                    self._add(done=1)
                    if not judged:
                        continue
                    self._streak = 0
                else:
                    self._add(done=1)
                if in_order and self._streak == 0:
                    state.advance_rotation_mark(plan.user, rotation_model.REVISION, position(asset_id))
        if in_order and asset_ids:
            state.advance_rotation_mark(plan.user, rotation_model.REVISION, position(asset_ids[-1]))

    def _pause(self, queue: Orientation) -> None:
        """End the scan while the limit of its proposals waits for an answer.

        The stored rows bound that count, so Immich's database is read only once they reach the limit.
        """
        if len(queue.proposals(SOURCE)) < LIMIT:
            return
        waiting = queue.waiting(SOURCE)
        if waiting >= LIMIT:
            raise EndedError(
                FINISHED,
                f"{waiting} of its proposals wait for an answer. Answer some, and start it again to continue.",
            )

    def _judge(self, plan: _Plan, asset_id: str, fixed: set[str], mark: state.ChangeMark) -> bool:
        """Judge one photo and store what the model says, or count it skipped and return False.

        A skip behind the mark is a retry of a photo an earlier scan already passed.
        It does not count toward the run of skips that ends the scan, so those cannot end every later one.
        """
        try:
            content = plan.images.asset_image(asset_id, "thumbnail", edited=True).content
            judgment = plan.model.judge(content)
        except ImmichError as error:
            if error.status is None:
                raise ScanEndedError(f"Immich failed: {error}") from error
            self._skip(asset_id)
            return False
        except ImageDecodeError, Image.DecompressionBombError:
            self._skip(asset_id)
            return False
        except RotationModelError as error:
            raise ScanEndedError(str(error)) from error
        place = position(asset_id)
        unedited = edits_fingerprint([])
        detector = rotation_model.detector()
        proposed = rotation_model.is_proposal(judgment)
        proposal = (
            Proposal(asset_id, SOURCE, None, judgment.turn, judgment.confidence, unedited, detector)
            if proposed
            else None
        )
        opinion = state.Opinion(
            asset_id,
            SOURCE,
            judgment.turn,
            judgment.confidence,
            unedited,
            {**detector, "position": place, "proposed": proposed},
        )
        outcome = state.record_rotation_look(plan.user, opinion, proposal, fixed, mark)
        if outcome is not None:
            self._add(**{outcome: 1})
        return True

    def _skip(self, asset_id: str) -> None:
        self._add(unscored=1)
        if position(asset_id) <= self._passed:
            return
        self._streak += 1
        if self._streak >= SKIP_RUN_LIMIT:
            raise EndedError(
                FAILED,
                f"{SKIP_RUN_LIMIT} photos in a row were skipped, so Immich looks to be failing",
            )
