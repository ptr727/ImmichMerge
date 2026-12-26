"""The `/api/duplicates` router, which `api` includes (ARCHITECTURE.md section 15, State and Routes).

Every body is a pydantic model, so a request whose content type is not JSON is refused with 422.
Every route answers while the face store loads, since none needs it.
"""

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict

from immich_merge.orientation import SuspectError
from immich_merge.orientation_api import ClientHeader
from immich_merge.state import DuplicateChoice
from immich_merge.user_context import CurrentUser

QUEUE_LIMIT = 20
QUEUE_MAX = 200
EXPORT_NAME = "duplicate-pairs.jsonl"


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AnswerBody(_Body):
    """What the user says of one proposed pair."""

    first: str
    second: str
    answer: DuplicateChoice


def build_router() -> APIRouter:
    """The duplicate routes over the request's user's search."""
    router = APIRouter(prefix="/api/duplicates")

    def run[T](work: Callable[[], T]) -> T:
        try:
            return work()
        except SuspectError as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @router.get("")
    def get_document(user: CurrentUser) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user.duplicates.document)

    @router.post("/find", status_code=202)
    def find(user: CurrentUser, _body: _Body) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user.duplicates.find)

    @router.post("/stop")
    def stop(user: CurrentUser, _body: _Body) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(user.duplicates.stop)

    @router.get("/queue")
    def queue(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser,
        limit: int = Query(QUEUE_LIMIT, ge=1, le=QUEUE_MAX),
    ) -> dict[str, Any]:
        return {"pairs": run(lambda: user.duplicates.queue(limit))}

    @router.post("/answers")
    def answers(user: CurrentUser, body: AnswerBody, client: ClientHeader = "script") -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return run(lambda: user.duplicates.answer(body.first, body.second, body.answer, client))

    @router.get("/export")
    def export(user: CurrentUser) -> Response:  # pyright: ignore[reportUnusedFunction]
        return Response(
            run(user.duplicates.export),
            media_type="application/jsonl",
            headers={"Content-Disposition": f'attachment; filename="{EXPORT_NAME}"'},
        )

    return router
