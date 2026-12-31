"""The rotation model's scan (ARCHITECTURE.md section 14, Rotation Model).

It runs in the background by the lifecycle of `background_scan`, beside a CLIP scan where one runs.
It looks once at each photo's unedited thumbnail, and writes nothing to Immich.
Each judged photo's opinion, and its proposal where there is one, land in one `state.db` transaction.
Before it reads a picture, it proposes what stored opinions of photos with no queue row already say.
"""

import hashlib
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
    RUNNING,
    SKIP_RUN_LIMIT,
    BackgroundScan,
    EndedError,
    ImageClient,
    ProposalProgress,
    ScanEndedError,
)
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.immich_client import ImmichError
from immich_merge.media import ImageDecodeError
from immich_merge.orientation import Orientation, Source, SuspectError
from immich_merge.rotation_model import Judgment, RotationModel, RotationModelError
from immich_merge.state import Proposal, UserState

SOURCE: Source = "rotation"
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


@dataclass
class RotationProgress(ProposalProgress):
    """The scan's progress, and who started it."""

    started_by: Literal["schedule", "person"] | None = None


class RotationScan(BackgroundScan[_Plan, RotationProgress]):
    """The rotation scan: one at a time, in the background, with a state document the routes read.

    `queue` is None while the tab is unconfigured, and `unconfigured` then says why.
    """

    name = "rotation model scan"
    thread_name = "rotation-scan"

    def __init__(
        self, user: UserState, queue: Orientation | None, environment: RotationEnvironment, unconfigured: str
    ) -> None:
        super().__init__(RotationProgress(), unconfigured)
        self._user = user
        self._queue = queue
        self._environment = environment
        self._streak = 0
        self._passed = 0.0

    def document(self) -> dict[str, Any]:
        """The progress as `api_models.RotationAnswer` describes it.

        `unavailable` says why no scan can start for lack of the model file, None where the file is there.
        """
        return self._described(super().document())

    def _described(self, document: dict[str, Any]) -> dict[str, Any]:
        return {**document, "unavailable": self._unavailable()}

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

    def stop(self, run: str | None = None) -> dict[str, Any]:
        return self._described(super().stop(run))

    def _configured(self) -> bool:
        return self._queue is not None

    def _started(self, run: str) -> RotationProgress:
        return RotationProgress(run=run, state=RUNNING, started_by="person")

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
        """Propose from stored opinions, then judge the queued photos and then the rest by rising position.

        The mark covers every position below it, so queued photos the first phase left join the rest by theirs.
        A scan that runs out has judged all it could, so the mark then covers every photo it read.
        """
        assert self._queue is not None
        self._checkpoint(plan)
        queue = self._queue.bound(plan.user)
        self._propose_stored(plan, queue)
        images = queue.image_ids()
        judged = state.judged_ids(plan.user, SOURCE, rotation_model.REVISION)
        wanted = sorted((each for each in images if each not in judged), key=position)
        rows = {row.asset_id: row.status for row in state.suspects(plan.user)}
        pending = [each for each in wanted if rows.get(each) == "pending"]
        fixed = queue.fixed_among(pending)
        queued = [each for each in pending if each not in fixed]
        first = set(queued)
        rest = [each for each in wanted if each not in first]
        stored = state.rotation_mark(plan.user)
        self._passed = 0.0 if stored is None or stored.revision != rotation_model.REVISION else stored.position
        self._streak = 0
        self._set(total=len(wanted))
        unread = self._pass(plan, queue, queued, in_order=False)
        self._streak = 0
        self._pass(plan, queue, sorted([*rest, *unread], key=position), in_order=True)
        if images:
            state.advance_rotation_mark(plan.user, rotation_model.REVISION, max(map(position, images)))

    def _propose_stored(self, plan: _Plan, queue: Orientation) -> None:
        """Propose each stored opinion that the threshold makes a proposal, of a photo with no queue row.

        The photo is admitted as a newly judged one is, so one edited or fixed since gets none.
        """
        wanted = [
            opinion
            for opinion in state.unqueued_opinions(plan.user, SOURCE, rotation_model.REVISION)
            if rotation_model.is_proposal(Judgment(opinion.turn, opinion.confidence))
        ]
        detector = rotation_model.detector()
        for start in range(0, len(wanted), BATCH):
            self._checkpoint(plan)
            batch = wanted[start : start + BATCH]
            mark = state.change_mark(plan.user)
            _, proposable, fixed = queue.proposable([opinion.asset_id for opinion in batch])
            proposals = [
                Proposal(
                    opinion.asset_id,
                    SOURCE,
                    None,
                    opinion.turn,
                    opinion.confidence,
                    opinion.edits_fingerprint,
                    detector,
                )
                for opinion in batch
                if opinion.asset_id in proposable
            ]
            counts = state.add_suspects(plan.user, proposals, fixed, mark)
            self._add(added=counts.added, updated=counts.updated, kept=counts.kept)

    def _pass(self, plan: _Plan, queue: Orientation, asset_ids: Sequence[str], *, in_order: bool) -> Sequence[str]:
        """Judge one phase's photos, and give back those it left. `in_order` is the phase of the mark.

        Ten skips in a row end the scan in that phase, and only end the phase of the queued photos.
        A skip holds the mark until a later photo is judged, or the tenth in a row ends the scan.
        The mark then passes them, so the next scan does not stop at the same place.
        """
        phase: Literal["queued", "library"] = "library" if in_order else "queued"
        if asset_ids:
            self._set(phase=phase)
        for start in range(0, len(asset_ids), BATCH):
            self._checkpoint(plan)
            batch = asset_ids[start : start + BATCH]
            mark = state.change_mark(plan.user)
            admitted, proposable, fixed = queue.proposable(batch)
            for index, asset_id in enumerate(batch, start):
                self._checkpoint(plan)
                if asset_id in admitted:
                    judged = self._judge(plan, asset_id, asset_id in proposable, fixed, mark)
                    self._add(done=1)
                    if not judged:
                        if self._streak < SKIP_RUN_LIMIT:
                            continue
                        if not in_order:
                            return asset_ids[index + 1 :]
                        state.advance_rotation_mark(plan.user, rotation_model.REVISION, position(asset_id))
                        raise EndedError(
                            FAILED,
                            f"{SKIP_RUN_LIMIT} photos in a row were skipped, so Immich looks to be failing",
                        )
                    self._streak = 0
                else:
                    self._add(done=1)
                if in_order and self._streak == 0:
                    state.advance_rotation_mark(plan.user, rotation_model.REVISION, position(asset_id))
        return ()

    def _judge(self, plan: _Plan, asset_id: str, proposable: bool, fixed: set[str], mark: state.ChangeMark) -> bool:
        """Judge one photo and store what the model says, or count it skipped and return False.

        A skip behind the mark is a retry of a photo an earlier scan already passed.
        It does not count toward the run of skips that ends the scan, so those cannot end every later one.
        """
        try:
            content = plan.images.asset_image(asset_id, "thumbnail", edited=False).content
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
        above = rotation_model.is_proposal(judgment)
        proposal = (
            Proposal(asset_id, SOURCE, None, judgment.turn, judgment.confidence, unedited, detector)
            if above and proposable
            else None
        )
        opinion = state.Opinion(
            asset_id,
            SOURCE,
            judgment.turn,
            judgment.confidence,
            unedited,
            {**detector, "position": place, "above_threshold": above},
        )
        outcome = state.record_rotation_look(plan.user, opinion, proposal, fixed, mark)
        if outcome is not None:
            self._add(**{outcome: 1})
        return True

    def _skip(self, asset_id: str) -> None:
        self._add(unscored=1)
        if position(asset_id) > self._passed:
            self._streak += 1
