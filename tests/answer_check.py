"""Checks each answer the app gives in a test against what the supported HTTP API declares for it.

The app describes its answers without checking them, so `conftest.py` runs this around every test instead.
A route is supported when the committed `openapi.json` holds it, so a route cannot leave the check by losing its model.
"""

import json
from collections.abc import Callable, Collection, Generator
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from typing import Any, TypeIs
from unittest.mock import patch

from fastapi import FastAPI
from pydantic import TypeAdapter, ValidationError
from starlette.types import Message, Receive, Scope, Send

from immich_merge.api_models import Described

OPENAPI_FILE = Path(__file__).parents[1] / "openapi.json"
METHODS = {"get", "put", "post", "delete", "patch"}
SHOWN = 10


def operations(document: dict[str, Any]) -> set[str]:
    """Each route of an OpenAPI document, as `GET /api/status`."""
    return {f"{method.upper()} {path}" for path, item in document["paths"].items() for method in item.keys() & METHODS}


@cache
def supported() -> frozenset[str]:
    return frozenset(operations(json.loads(OPENAPI_FILE.read_text())) if OPENAPI_FILE.exists() else ())


@cache
def adapter(model: Any) -> TypeAdapter[Any]:
    return TypeAdapter(model)


def declared_model(route: Any, status: int) -> Any:
    """The model a route declares for a status, or None."""
    if status != (route.status_code or 200):
        return route.responses.get(status, {}).get("model")
    described = [each for each in getattr(route.response_model, "__metadata__", ()) if isinstance(each, Described)]
    return described[0].model if described else None


def is_object(value: object) -> TypeIs[dict[str, Any]]:
    return isinstance(value, dict)


def is_array(value: object) -> TypeIs[list[Any]]:
    return isinstance(value, list)


def differences(sent: Any, declared: Any, where: str = "") -> list[str]:
    """The fields in which an answer differs from the same answer read and written through its model."""
    if is_object(sent) and is_object(declared):
        found = [f"{where}{key} is not declared" for key in sent if key not in declared]
        found += [f"{where}{key} is declared and was not sent" for key in declared if key not in sent]
        for key in sent.keys() & declared.keys():
            found += differences(sent[key], declared[key], f"{where}{key}.")
        return found
    if is_array(sent) and is_array(declared) and len(sent) == len(declared):
        return [
            text
            for index, pair in enumerate(zip(sent, declared, strict=True))
            for text in differences(*pair, f"{where}{index}.")
        ]
    same = type(sent) is type(declared) and sent == declared
    return [] if same else [f"{where.rstrip('.') or 'the answer'} is {sent!r}, declared as {declared!r}"]


def misfits(model: Any, body: bytes) -> list[str]:
    """What in an answer's JSON does not fit its model exactly, naming each field."""
    try:
        read = adapter(model).validate_json(body, strict=True)
    except ValidationError as error:
        return [
            f"{'.'.join(map(str, each['loc'])) or 'the answer'}: {each['msg']}"
            for each in error.errors(include_url=False)
        ]
    return differences(json.loads(body), adapter(model).dump_python(read, mode="json"))


class AnswerCheck:
    """What the answers of the supported routes showed: each that does not fit, and each route that answered well."""

    def __init__(self, exempt: Collection[str] = ()) -> None:
        self.exempt = exempt
        self.excused: set[str] = set()
        self.problems: list[str] = []
        self.answered: set[str] = set()

    def check(self, scope: Scope, status: int, body: bytes) -> None:
        route = scope["route"]
        name = f"{scope['method']} {route.path}"
        model = declared_model(route, status)
        if model is None:
            found = [f"{name} answered {status}, for which it declares no model"]
        else:
            found = [f"{name} answered {status}: {text}" for text in misfits(model, body)]
        if found and name in self.exempt:
            self.excused.add(name)
        elif found:
            self.problems += found
        elif status == (route.status_code or 200):
            self.answered.add(name)

    def report(self) -> list[str]:
        """The first problems and how many more there are, with each exemption that excused nothing."""
        unused = [name for name in self.exempt if name not in self.excused]
        stale = [f"{name} is exempt, and no answer of it needed that" for name in unused]
        more = len(self.problems) - SHOWN
        return self.problems[:SHOWN] + ([f"and {more} more"] if more > 0 else []) + stale

    @contextmanager
    def watching(self) -> Generator[None]:
        """Check every answer any app gives while the context is open.

        A route that crashes sends a plain 500 and raises through the app, so that 500 is not checked as an answer.
        """
        serve: Callable[..., Any] = FastAPI.__call__

        async def watched(app: FastAPI, scope: Scope, receive: Receive, send: Send) -> None:
            status, body = 0, bytearray()

            async def keep(message: Message) -> None:
                nonlocal status
                if message["type"] == "http.response.start":
                    status = message["status"]
                elif message["type"] == "http.response.body" and is_supported(scope):
                    body.extend(message.get("body", b""))
                await send(message)

            await serve(app, scope, receive, keep)
            if is_supported(scope):
                self.check(scope, status, bytes(body))

        with patch.object(FastAPI, "__call__", watched):
            yield


def is_supported(scope: Scope) -> bool:
    route = scope.get("route")
    return route is not None and f"{scope['method']} {getattr(route, 'path', '')}" in supported()
