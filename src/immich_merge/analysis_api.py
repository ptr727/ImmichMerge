"""The `/api/analysis` router, which `api` includes (ARCHITECTURE.md section 15, State and Routes).

Every body is a pydantic model, so a request whose content type is not JSON is refused with 422.
Every route answers while the face store loads, since none needs it.
"""

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException

from immich_merge.api_models import EmptyBody, StopBody
from immich_merge.orientation import SuspectError
from immich_merge.user_context import CurrentUser


def build_router() -> APIRouter:
    """The routes of the request's user's photo analysis."""
    router = APIRouter(prefix="/api/analysis")

    def run[T](work: Callable[[], T]) -> T:
        try:
            return work()
        except SuspectError as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @router.get("")
    def get_document(user: CurrentUser) -> dict[str, Any]:
        return run(user.analysis.read)

    @router.post("", status_code=202)
    def start(user: CurrentUser, _body: EmptyBody) -> dict[str, Any]:
        return run(user.analysis.start)

    @router.post("/stop")
    def stop(user: CurrentUser, body: StopBody) -> dict[str, Any]:
        return run(lambda: user.analysis.stop(body.run))

    return router
