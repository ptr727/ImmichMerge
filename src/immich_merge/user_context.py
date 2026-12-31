"""Everything the app holds for one user, and the dependency a route reaches it through."""

import asyncio
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any

import psycopg
from fastapi import Depends, HTTPException, Request

from immich_merge import face_settings
from immich_merge.background_scan import RUNNING, STOP_JOIN_SECONDS
from immich_merge.clip_scan import (
    ClipEnvironment,
    ClipScan,
    MachineLearningConnect,
    connect_machine_learning,
)
from immich_merge.config import Environment, SettingsStore
from immich_merge.duplicates import DuplicateEnvironment, Duplicates
from immich_merge.export import export_json
from immich_merge.immich_api import (
    ClientFactory,
    ImmichApi,
    key_info,
    read_and_close,
    server_version,
    server_version_or_none,
)
from immich_merge.immich_client import ImmichError
from immich_merge.merge import MergeEnvironment, MergeManager, ProposalReader, RunManager, RunRefused
from immich_merge.moves import MoveManager
from immich_merge.orientation import (
    Orientation,
    ReadFailedError,
    RunEnvironment,
    SuspectReads,
    detection_running,
)
from immich_merge.orientation_schedule import ScanSchedule
from immich_merge.photo_analysis import AnalysisEnvironment, PhotoAnalysis, photos_to_analyze
from immich_merge.postgres_source import EmbeddingReads
from immich_merge.replay import replay_plan
from immich_merge.rotation_model import RotationModel
from immich_merge.rotation_scan import RotationEnvironment, RotationJudge, RotationScan
from immich_merge.state import Photo, UserState, holding_ids
from immich_merge.undo import UndoManager
from immich_merge.workbench import NotReady, Workbench

FACE_MODEL_PATH = ("machineLearning", "facialRecognition", "modelName")
ASSET_CACHE_CONTROL = "private, max-age=86400"
ASSET_REVALIDATE = "no-cache"
"""An asset whose tab change Immich has not yet redrawn is revalidated, so the old preview is not kept."""


class UserContext:
    """One user's state, reads, and work, built from what the server passes in.

    As the app's lifespan, it runs the Orientation tab's scheduled scans while the app serves.
    """

    def __init__(
        self,
        state: UserState,
        *,
        env: Environment,
        settings: SettingsStore,
        client_factory: ClientFactory,
        runs: RunManager,
        workbench: Workbench,
        orientation_reads: SuspectReads | None,
        clip_reads: EmbeddingReads | None,
        duplicate_reads: EmbeddingReads | None,
        machine_learning: MachineLearningConnect | None,
        admin_config: Callable[[], dict[str, Any] | None],
        queue_status: Callable[[], list[dict[str, Any]] | None],
        unconfigured_reason: str,
        load_rotation_model: Callable[[Path], RotationJudge] = RotationModel,
    ) -> None:
        self.state = state
        self.workbench = workbench
        self._env = env
        self._settings = settings
        self._client_factory = client_factory
        self._orientation_reads = orientation_reads
        self._admin_config = admin_config
        self._queue_status = queue_status
        self._unconfigured_reason = unconfigured_reason

        merge_environment = MergeEnvironment(
            state,
            self._tool_settings,
            self._key_permissions,
            self.immich_client,
            self._server_version_or_none,
            env.allow_untested_version,
        )
        self.proposals = ProposalReader(
            workbench,
            self._original_photos,
            self._face_model,
            lambda: settings.get().default_distance_cap,
            lambda: holding_ids(state),
        )
        self.merges = MergeManager(workbench, merge_environment, runs, self.proposals)
        self.undos = UndoManager(workbench, merge_environment, runs)
        self.moves = MoveManager(workbench, merge_environment, runs, self.proposals)

        self._queue = (
            None
            if orientation_reads is None
            else Orientation(
                state,
                orientation_reads,
                self.immich_client,
                RunEnvironment(
                    runs,
                    lambda: settings.get().dry_run,
                    self._key_permissions,
                    self._server_version_or_none,
                    env.allow_untested_version,
                    self._face_detection_running,
                    self._store_reread,
                    self._require_store,
                ),
            )
        )
        self.clip = ClipScan(
            state,
            self._queue,
            None
            if self._queue is None or clip_reads is None
            else ClipEnvironment(
                clip_reads,
                admin_config,
                machine_learning or connect_machine_learning(env.ml_url),
                self.immich_client,
                lambda: server_version(env, client_factory),
            ),
            unconfigured_reason,
        )
        self.rotation = RotationScan(
            state,
            self._queue,
            RotationEnvironment(env.rotation_model, self.immich_client, load_rotation_model),
            unconfigured_reason,
        )
        self.analysis = PhotoAnalysis(
            state,
            None
            if orientation_reads is None
            else AnalysisEnvironment(orientation_reads, self.immich_client, queue_status),
            unconfigured_reason,
        )
        self.schedule = ScanSchedule(
            state,
            env.scan_interval_hours,
            self._queue,
            unconfigured_reason,
            queue_status,
            rotation=self.rotation,
        )

        embeddings = duplicate_reads or clip_reads
        self.duplicates = Duplicates(
            state,
            None
            if orientation_reads is None or embeddings is None
            else DuplicateEnvironment(embeddings, orientation_reads, self.immich_client),
            unconfigured_reason,
            photos=self._original_photos,
        )

    async def __aenter__(self) -> None:
        self.schedule.start()

    async def __aexit__(self, *_exc: object) -> None:
        deadline = time.monotonic() + STOP_JOIN_SECONDS
        self.clip.begin_shutdown()
        self.rotation.begin_shutdown()
        self.duplicates.begin_shutdown()
        self.analysis.begin_shutdown()
        await asyncio.to_thread(self.schedule.stop, STOP_JOIN_SECONDS)
        await asyncio.to_thread(self.clip.join, max(0.0, deadline - time.monotonic()))
        await asyncio.to_thread(self.rotation.join, max(0.0, deadline - time.monotonic()))
        await asyncio.to_thread(self.duplicates.join, max(0.0, deadline - time.monotonic()))
        await asyncio.to_thread(self.analysis.join, max(0.0, deadline - time.monotonic()))

    def immich_client(self) -> ImmichApi:
        if self._env.immich_url is None or self._env.api_key is None:
            raise HTTPException(status_code=502, detail="IMMICH_URL or the API key is not set")
        return self._client_factory(self._env.immich_url, self._env.api_key)

    def orientation(self) -> Orientation:
        """The Orientation tab's queue, or a 503 saying why it is unconfigured."""
        if self._queue is None:
            raise HTTPException(status_code=503, detail=self._unconfigured_reason)
        return self._queue

    def export(self) -> str:
        """The export as JSON text, a 503 until the store is ready and a 502 where Immich's database cannot be read."""
        self._require_store()
        if self._orientation_reads is None:
            raise HTTPException(status_code=503, detail=self._unconfigured_reason)
        try:
            return export_json(self.state.fixed(), self.workbench, self._orientation_reads)
        except ReadFailedError as error:
            raise HTTPException(status_code=502, detail=str(error)) from error

    def replay_plan(
        self,
        export: Mapping[str, Any],
        export_keys: Mapping[str, str] | None,
        import_keys: Mapping[str, str] | None,
        matches: bool,
    ) -> dict[str, Any]:
        """The requests that replay an export here, with the 503 and 502 of `export`."""
        self._require_store()
        if self._orientation_reads is None:
            raise HTTPException(status_code=503, detail=self._unconfigured_reason)
        try:
            return replay_plan(
                self.state.fixed(), self.workbench, self._orientation_reads, export, export_keys, import_keys, matches
            )
        except ReadFailedError as error:
            raise HTTPException(status_code=502, detail=str(error)) from error

    def queued_image(self, asset_id: str) -> bool:
        """The asset proxy's queue rule, which reads state.db and the database, so it answers while the store loads."""
        if self._queue is None:
            return False
        try:
            return self._queue.is_queued_image(asset_id)
        except ReadFailedError as error:
            raise HTTPException(status_code=502, detail=str(error)) from error

    def asset_cache_control(self, asset_id: str) -> str:
        """The proxy's cache header: `no-cache` while the asset's current Orientation tab change awaits its redraw."""
        if self._queue is not None and self._queue.needs_revalidation(asset_id):
            return ASSET_REVALIDATE
        return ASSET_CACHE_CONTROL

    def suspects_waiting(self) -> int | None:
        """The queued photos still to review, None where the Orientation tab's reads cannot count them."""
        if self._queue is None:
            return None
        try:
            return int(self._queue.page(None, "pending", "any", 0, 0)["total"])
        except ReadFailedError, psycopg.Error, sqlite3.Error:
            return None

    def photos_to_analyze(self) -> int | None:
        """The photos the analysis has left to do, None where they cannot be counted."""
        if self._orientation_reads is None:
            return None
        try:
            return photos_to_analyze(self.state.fixed(), self._orientation_reads)
        except ReadFailedError, psycopg.Error, sqlite3.Error:
            return None

    def analysis_running(self) -> bool:
        return str(self.analysis.document()["state"]) == RUNNING

    def _tool_settings(self) -> tuple[bool, int]:
        current = self._settings.get()
        return current.dry_run, current.merge_chunk_size

    def _key_permissions(self) -> list[str] | None:
        """The main key's permissions as Immich reports them now."""
        try:
            return read_and_close(self.immich_client(), key_info).permissions
        except ImmichError as error:
            raise RunRefused(502, f"Reading the API key's permissions: {error}") from error

    def _server_version_or_none(self) -> str | None:
        return server_version_or_none(self._env, self._client_factory)

    def _original_photos(self, asset_ids: Sequence[str]) -> Mapping[str, Photo]:
        """What identifies each asset's original file, from the reads that are configured with the face store's."""
        if self._orientation_reads is None:
            return {}
        try:
            with self._orientation_reads.open() as session:
                return session.photos(asset_ids)
        except ReadFailedError as error:
            raise HTTPException(status_code=502, detail=str(error)) from error

    def _face_model(self) -> str | None:
        """The face model Immich is set to now, None where no admin key is set or Immich refuses it the config."""
        try:
            config = self._admin_config()
        except ImmichError as error:
            if error.refused:
                return None
            raise HTTPException(status_code=502, detail=f"Reading Immich's face model: {error}") from error
        model = None if config is None else face_settings.lookup(config, FACE_MODEL_PATH)
        return model if isinstance(model, str) else None

    def _face_detection_running(self) -> bool | None:
        """Whether the queue status shows face detection running, None where the admin key cannot read queues."""
        queues = self._queue_status()
        return None if queues is None else detection_running(queues)

    def _require_store(self) -> None:
        """Raise `NotReady` while the face store is not ready, as every workbench route answers 503 then."""
        current = self.workbench.status()
        if current.state != "ready":
            raise NotReady(current.state, current.error)

    def _store_reread(self) -> None:
        """Read the store's assignments after an apply or undo run, as a merge chunk does, where the store is ready."""
        try:
            self._require_store()
            self.workbench.refresh()
        except NotReady:
            return


async def current_user(request: Request) -> UserContext:
    """The context of the request's user, which is the one the app holds; async keeps it off the thread pool."""
    context: UserContext = request.app.state.user
    return context


CurrentUser = Annotated[UserContext, Depends(current_user)]
