"""The `/api/orientation` router, which `api` includes (ARCHITECTURE.md section 14, State and Routes).

Every body is a pydantic model, so a request whose content type is not JSON is refused with 422.
Only the fixed list needs the face store, for its crops, so every other route answers while the store loads.
The apply and undo routes start runs, which the merge run routes read.
The face detection request holds the run slot while it sends, which `GET /api/merge/current` answers then.
"""

from collections.abc import Callable, Sequence
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from immich_merge import api_models as models
from immich_merge.api_models import EmptyBody, answers
from immich_merge.immich_client import SMART_SEARCH_MAX
from immich_merge.merge import RunRefused
from immich_merge.orientation import (
    ASSET_IDS_MAX,
    FaceFilter,
    Orientation,
    ReadFailedError,
    Source,
    Status,
    SuspectError,
)
from immich_merge.state import Client, DismissAnswer
from immich_merge.user_context import CurrentUser, UserContext

ClientHeader = Annotated[
    Client,
    Header(alias="ImmichMerge-Client", description="Who sends the decision, which the decision record holds."),
]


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
    """The assets a dismiss, a restore, an unpair, an undo, a face detection request, or a turn's removal acts on."""

    asset_ids: Annotated[list[str], Field(min_length=1, max_length=ASSET_IDS_MAX)]


class DismissBody(AssetIdsBody):
    """The assets a dismiss acts on, and what it says of them: already the right way up, or no clear way up."""

    answer: DismissAnswer = "upright"


class TurnBody(_Body):
    """One accepted turn, with the edit fingerprint its card showed."""

    asset_id: str
    turn: Literal[90, 180, 270]
    edits_fingerprint: Annotated[str, Field(min_length=1, max_length=128)]


class ApplyBody(_Body):
    """The accepted turns an apply run sends, in the order they were accepted."""

    items: Annotated[list[TurnBody], Field(min_length=1, max_length=ASSET_IDS_MAX)]


class BulkBody(_Body):
    """The proposed turns a bulk accept takes, which may be none, since they replace those of an earlier one."""

    items: Annotated[list[TurnBody], Field(max_length=ASSET_IDS_MAX)]


def _items(items: Sequence[TurnBody]) -> list[tuple[str, int, str]]:
    return [(item.asset_id, item.turn, item.edits_fingerprint) for item in items]


def build_router() -> APIRouter:
    """The suspect routes over the request's user's queue, which raises an HTTP error while unconfigured.

    The schedule routes answer while unconfigured, where a tick records itself as skipped.
    The CLIP and rotation routes answer 503 while unconfigured, as every route but the schedule's does.
    """
    router = APIRouter(prefix="/api/orientation")

    def run[T](user: UserContext, work: Callable[[Orientation], T]) -> T:
        try:
            return work(user.orientation())
        except SuspectError as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error
        except ReadFailedError as error:
            raise HTTPException(status_code=502, detail=str(error)) from error
        except RunRefused as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @router.get("/suspects", **answers(models.SuspectsPage, 422, 502, 503))
    def suspects(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser,
        source: Source | None = None,
        status: Status | None = None,
        faces: FaceFilter = "any",
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        return run(user, lambda queue: queue.page(source, status, faces, limit, offset))

    @router.post("/scan", **answers(models.ScanAnswer, 409, 422, 502, 503))
    def scan(user: CurrentUser, _body: ScanBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda queue: queue.scan_duplicates())

    @router.post("/clip", status_code=202, **answers(models.ClipAnswer, 409, 422, 502, 503))
    def start_clip(user: CurrentUser, _body: EmptyBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return user.clip.start()
        except SuspectError as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @router.get("/clip", **answers(models.ClipAnswer, 503))
    def get_clip(user: CurrentUser) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda _queue: user.clip.document())

    @router.post("/clip/stop", **answers(models.ClipAnswer, 409, 422, 503))
    def stop_clip(user: CurrentUser, _body: EmptyBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda _queue: user.clip.stop())

    @router.post("/rotation", status_code=202, **answers(models.RotationAnswer, 409, 422, 503))
    def start_rotation(user: CurrentUser, _body: EmptyBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda _queue: user.rotation.start())

    @router.get("/rotation", **answers(models.RotationAnswer, 503))
    def get_rotation(user: CurrentUser) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda _queue: user.rotation.document())

    @router.post("/rotation/stop", **answers(models.RotationAnswer, 409, 422, 503))
    def stop_rotation(user: CurrentUser, _body: EmptyBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda _queue: user.rotation.stop())

    @router.post("/search", **answers(models.SearchAnswer, 422, 502, 503))
    def search(user: CurrentUser, body: SearchBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda queue: queue.search(body.prompt.strip(), body.limit))

    @router.post("/flags", **answers(models.Flagged, 422, 502, 503))
    def flag(user: CurrentUser, body: FlagBody, client: ClientHeader = "script") -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda queue: queue.flag(body.asset_id, client))

    @router.post("/dismiss", **answers(models.StatusChanged, 422, 502, 503))
    def dismiss(user: CurrentUser, body: DismissBody, client: ClientHeader = "script") -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda queue: queue.dismiss(body.asset_ids, body.answer, client))

    @router.post("/restore", **answers(models.StatusChanged, 422, 502, 503))
    def restore(user: CurrentUser, body: AssetIdsBody, client: ClientHeader = "script") -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda queue: queue.restore(body.asset_ids, client))

    @router.post("/unpair", **answers(models.Unpaired, 422, 503))
    def unpair(user: CurrentUser, body: AssetIdsBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda queue: queue.unpair(body.asset_ids))

    @router.get("/turns", **answers(models.TurnsAnswer, 502, 503))
    def turns(user: CurrentUser) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda queue: queue.turns())

    @router.post("/turns", **answers(models.AcceptedTurn, 409, 422, 502, 503))
    def accept(user: CurrentUser, body: TurnBody, client: ClientHeader = "script") -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda queue: queue.accept(body.asset_id, body.turn, body.edits_fingerprint, client))

    @router.post("/turns/bulk", **answers(models.TurnsAnswer, 422, 502, 503))
    def accept_bulk(user: CurrentUser, body: BulkBody, client: ClientHeader = "script") -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda queue: queue.accept_bulk(_items(body.items), client))

    @router.post("/turns/remove", **answers(models.RemovedTurns, 422, 503))
    def remove_turns(user: CurrentUser, body: AssetIdsBody, client: ClientHeader = "script") -> dict[str, int]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda queue: queue.remove_turns(body.asset_ids, client))

    @router.post("/apply", status_code=202, **answers(models.ApplyRun, 403, 409, 422, 502, 503))
    def apply(user: CurrentUser, body: ApplyBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda queue: queue.apply(_items(body.items), accepted_only=True))

    @router.post("/undo", status_code=202, **answers(models.UndoRun, 403, 409, 422, 502, 503))
    def undo(user: CurrentUser, body: AssetIdsBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda queue: queue.undo(body.asset_ids))

    @router.get("/fixed", **answers(models.FixedPage, 422, 502, 503))
    def fixed(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        return run(user, lambda queue: queue.fixed(limit, offset))

    @router.post("/refresh-faces", **answers(list[models.DetectionRequest], 403, 409, 422, 502, 503))
    def refresh_faces(user: CurrentUser, body: AssetIdsBody) -> list[dict[str, Any]]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda queue: queue.refresh_faces(body.asset_ids))

    @router.get("/schedule", **answers(models.ScheduleAnswer))
    def get_schedule(user: CurrentUser) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return user.schedule.document()

    @router.post("/schedule/run", **answers(models.ScheduleAnswer, 409, 422))
    def run_schedule(user: CurrentUser, _body: EmptyBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return user.schedule.run_now()
        except SuspectError as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @router.get("/detection", **answers(models.DetectionAnswer, 503))
    def detection(user: CurrentUser) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user, lambda queue: queue.detection_warning())

    @router.get("/changes", **answers(list[models.EditChange], 422, 502, 503))
    def changes(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser,
        asset_id: str | None = None,
        limit: int = Query(50, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        return run(user, lambda queue: queue.changes(asset_id, limit))

    return router
