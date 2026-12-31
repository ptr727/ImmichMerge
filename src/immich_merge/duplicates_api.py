"""The `/api/duplicates` router, which `api` includes (ARCHITECTURE.md section 15, State and Routes).

Every body is a pydantic model, so a request whose content type is not JSON is refused with 422.
Every route answers while the face store loads, since none needs it.
"""

from collections.abc import Callable
from typing import Any, Self

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from immich_merge.api_models import StopBody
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
    """What the user says of one proposed pair.

    `press` rises with every press and resend of the page load that `page` names. A script sends neither.
    """

    first: str
    second: str
    answer: DuplicateChoice
    page: str | None = Field(None, min_length=1, max_length=64)
    press: int | None = Field(None, ge=1)

    @model_validator(mode="after")
    def _both_or_neither(self) -> Self:
        if (self.page is None) != (self.press is None):
            raise ValueError("page and press are given together or not at all")
        return self


def build_router() -> APIRouter:
    """The duplicate routes over the request's user's search."""
    router = APIRouter(prefix="/api/duplicates")

    def run[T](work: Callable[[], T]) -> T:
        try:
            return work()
        except SuspectError as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @router.get("")
    def get_document(user: CurrentUser) -> dict[str, Any]:
        return run(user.duplicates.document)

    @router.post("/find", status_code=202)
    def find(user: CurrentUser, _body: _Body) -> dict[str, Any]:
        return run(user.duplicates.find)

    @router.post("/stop")
    def stop(user: CurrentUser, body: StopBody) -> dict[str, Any]:
        return run(lambda: user.duplicates.stop(body.run))

    @router.get("/queue")
    def queue(
        user: CurrentUser,
        limit: int = Query(QUEUE_LIMIT, ge=1, le=QUEUE_MAX),
    ) -> dict[str, Any]:
        return {"pairs": run(lambda: user.duplicates.queue(limit))}

    @router.post("/answers")
    def answers(user: CurrentUser, body: AnswerBody, client: ClientHeader = "script") -> dict[str, Any]:
        press = None if body.page is None or body.press is None else (body.page, body.press)
        return run(lambda: user.duplicates.answer(body.first, body.second, body.answer, client, press))

    @router.get("/export")
    def export(user: CurrentUser) -> Response:
        return Response(
            run(user.duplicates.export),
            media_type="application/jsonl",
            headers={"Content-Disposition": f'attachment; filename="{EXPORT_NAME}"'},
        )

    return router
