"""The `/api/orientation` router, which `api` includes (docs/DESIGN.md section 14, State and Routes).

Every body is a pydantic model, so a request whose content type is not JSON is refused with 422.
Only the fixed list needs the face store, for its crops, so every other route answers while the store loads.
The apply and undo routes start runs, which the merge run routes read.
The face detection request holds the run slot while it sends, which `GET /api/merge/current` answers then.
"""

from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from immich_people_merge.clip_scan import ClipScan
from immich_people_merge.immich_client import SMART_SEARCH_MAX
from immich_people_merge.merge import RunRefused
from immich_people_merge.orientation import (
    ASSET_IDS_MAX,
    FaceFilter,
    Orientation,
    ReadFailedError,
    Source,
    Status,
    SuspectError,
)
from immich_people_merge.orientation_schedule import ScanSchedule


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScanBody(_Body):
    """A scan request; the duplicate scan is the one source that scans."""

    source: Literal["duplicates"]


class SearchBody(_Body):
    """A smart search prompt and how many results to queue at most."""

    prompt: Annotated[str, Field(min_length=1, max_length=1000, pattern=r"\S")]
    limit: Annotated[int, Field(ge=1, le=SMART_SEARCH_MAX)]


class FlagBody(_Body):
    """The asset the user flagged from the workbench."""

    asset_id: str


class AssetIdsBody(_Body):
    """The assets a dismiss, a restore, an unpair, an undo, or a face detection request acts on."""

    asset_ids: Annotated[list[str], Field(min_length=1, max_length=ASSET_IDS_MAX)]


class ApplyItem(_Body):
    """One accepted turn, with the edit fingerprint its card showed."""

    asset_id: str
    turn: Literal[90, 180, 270]
    edits_fingerprint: Annotated[str, Field(min_length=1, max_length=128)]


class ApplyBody(_Body):
    """The accepted turns an apply run sends, in the order they were accepted."""

    items: Annotated[list[ApplyItem], Field(min_length=1, max_length=ASSET_IDS_MAX)]


def build_router(orientation: Callable[[], Orientation], schedule: ScanSchedule, clip: ClipScan) -> APIRouter:
    """The suspect routes over the queue `orientation` returns, which raises an HTTP error while unconfigured.

    The schedule routes answer while unconfigured, where a tick records itself as skipped.
    The CLIP routes answer 503 while unconfigured, except the state document, which reads memory and `state.db`.
    """
    router = APIRouter(prefix="/api/orientation")

    def run[T](work: Callable[[Orientation], T]) -> T:
        try:
            return work(orientation())
        except SuspectError as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error
        except ReadFailedError as error:
            raise HTTPException(status_code=502, detail=str(error)) from error
        except RunRefused as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @router.get("/suspects")
    def suspects(  # pyright: ignore[reportUnusedFunction]
        source: Source | None = None,
        status: Status | None = None,
        faces: FaceFilter = "any",
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        return run(lambda queue: queue.page(source, status, faces, limit, offset))

    @router.post("/scan")
    def scan(_body: ScanBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(lambda queue: queue.scan_duplicates())

    @router.post("/clip", status_code=202)
    def start_clip(_body: _Body) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return clip.start()
        except SuspectError as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @router.get("/clip")
    def get_clip() -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return clip.document()

    @router.post("/clip/stop")
    def stop_clip(_body: _Body) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return clip.stop()
        except SuspectError as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @router.post("/search")
    def search(body: SearchBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(lambda queue: queue.search(body.prompt.strip(), body.limit))

    @router.post("/flags")
    def flag(body: FlagBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(lambda queue: queue.flag(body.asset_id))

    @router.post("/dismiss")
    def dismiss(body: AssetIdsBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(lambda queue: queue.dismiss(body.asset_ids))

    @router.post("/restore")
    def restore(body: AssetIdsBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(lambda queue: queue.restore(body.asset_ids))

    @router.post("/unpair")
    def unpair(body: AssetIdsBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(lambda queue: queue.unpair(body.asset_ids))

    @router.post("/apply", status_code=202)
    def apply(body: ApplyBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        items = [(item.asset_id, item.turn, item.edits_fingerprint) for item in body.items]
        return run(lambda queue: queue.apply(items))

    @router.post("/undo", status_code=202)
    def undo(body: AssetIdsBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(lambda queue: queue.undo(body.asset_ids))

    @router.get("/fixed")
    def fixed(  # pyright: ignore[reportUnusedFunction]
        limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)
    ) -> dict[str, Any]:
        return run(lambda queue: queue.fixed(limit, offset))

    @router.post("/refresh-faces")
    def refresh_faces(body: AssetIdsBody) -> list[dict[str, Any]]:  # pyright: ignore[reportUnusedFunction]
        return run(lambda queue: queue.refresh_faces(body.asset_ids))

    @router.get("/schedule")
    def get_schedule() -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return schedule.document()

    @router.post("/schedule/run")
    def run_schedule(_body: _Body) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return schedule.run_now()
        except SuspectError as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @router.get("/detection")
    def detection() -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(lambda queue: queue.detection_warning())

    @router.get("/changes")
    def changes(  # pyright: ignore[reportUnusedFunction]
        asset_id: str | None = None, limit: int = Query(50, ge=1, le=500)
    ) -> list[dict[str, Any]]:
        return run(lambda queue: queue.changes(asset_id, limit))

    return router
