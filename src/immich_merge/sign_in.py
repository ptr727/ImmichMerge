"""The optional sign-in: only an Immich admin gets to the routes under /api and /img.

It decides who may use the tool and nothing else.
Everyone signed in works with the one configured API key, face store, and settings.
The sign-ins are held in memory, so a restart signs everyone out.
"""

import hashlib
import logging
import secrets
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Receive, Scope, Send

from immich_merge.api_models import EmptyBody
from immich_merge.config import Environment
from immich_merge.immich_api import ClientFactory, ImmichApi, with_client
from immich_merge.immich_client import ImmichError, Login

logger = logging.getLogger(__name__)

COOKIE = "immichmerge_session"
SESSION_SECONDS = 7 * 24 * 60 * 60
KEY_SECONDS = 60
SESSION_PATHS = ("/api/session", "/api/session/end")
"""The routes that answer without a sign-in."""
PROTECTED_PREFIXES = ("/api/", "/img/")
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
UNFIT = "Signing in takes an email address and a password"


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


@dataclass(frozen=True)
class _Session:
    name: str
    expires: float


class Sessions:
    """The sign-ins, each held by the SHA-256 of its token."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: dict[str, _Session] = {}

    def add(self, name: str) -> str:
        """Start a sign-in and return its token, dropping those that have expired."""
        token = secrets.token_urlsafe(32)
        with self._lock:
            now = self._clock()
            self._sessions = {digest: each for digest, each in self._sessions.items() if each.expires > now}
            self._sessions[_digest(token)] = _Session(name, now + SESSION_SECONDS)
        return token

    def name(self, token: str) -> str | None:
        """The name of the user signed in with `token`, or None."""
        with self._lock:
            session = self._sessions.get(_digest(token))
            return None if session is None or session.expires <= self._clock() else session.name

    def drop(self, token: str) -> None:
        with self._lock:
            self._sessions.pop(_digest(token), None)


class Credentials(BaseModel):
    """An Immich user's email and password."""

    model_config = ConfigDict(extra="forbid")

    email: str
    password: SecretStr


def read_credentials[T: Credentials](body: object, model: type[T], unfit: str) -> T:
    """The request's credentials, as `model`, refused with `unfit` where they do not fit it.

    They are checked here, since FastAPI's own refusal of a body repeats what was sent.
    JSON can carry a lone surrogate, which cannot be sent on to Immich, so that is refused too.
    """
    try:
        credentials = model.model_validate(body)
        credentials.email.encode()
        credentials.password.get_secret_value().encode()
    except ValidationError, UnicodeEncodeError:
        raise HTTPException(status_code=422, detail=unfit) from None
    return credentials


@contextmanager
def immich_session(
    env: Environment, client_factory: ClientFactory, credentials: Credentials, purpose: str
) -> Generator[tuple[ImmichApi, Login]]:
    """A session of the user's own in Immich, ended on the way out, a failure included.

    A failed logout is logged, naming `purpose`, and raises nothing.
    """
    if env.immich_url is None:
        raise HTTPException(status_code=502, detail="IMMICH_URL is not set")
    client = client_factory(env.immich_url, None)
    try:
        try:
            login = client.login(credentials.email, credentials.password.get_secret_value())
        except ImmichError as error:
            if error.status == 400:
                raise HTTPException(status_code=422, detail=UNFIT) from error
            raise HTTPException(status_code=401 if error.status == 401 else 502, detail=str(error)) from error
        try:
            yield client, login
        finally:
            try:
                client.logout(login.token)
            except ImmichError as error:
                logger.warning("Ending the Immich session of a %s failed: %s", purpose, error)
    finally:
        client.close()


def _cross_site(request: Request) -> bool:
    """Whether a browser says, or shows, that another site sent the request."""
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None:
        return fetch_site not in ("same-origin", "none")
    origin = request.headers.get("origin")
    if origin is None:
        return False
    return urlsplit(origin).netloc.lower() != request.headers.get("host", "").lower()


def _refusal(status: int, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": detail})


def _document(required: bool, name: str | None) -> dict[str, bool | str | None]:
    return {"required": required, "signed_in": name is not None, "name": name}


class SignIn:
    """The sign-ins, the accepted API keys, and the session routes."""

    def __init__(self, env: Environment, client_factory: ClientFactory, clock: Callable[[], float]) -> None:
        self._env = env
        self._client_factory = client_factory
        self._clock = clock
        self._lock = threading.Lock()
        self._keys: dict[str, float] = {}
        self.sessions = Sessions(clock)

    def signed_in_name(self, request: Request) -> str | None:
        """The name of the user the request's cookie signs in, or None."""
        token = request.cookies.get(COOKIE)
        return None if token is None else self.sessions.name(token)

    def check_key(self, key: str) -> JSONResponse | None:
        """Why an API key does not let a request in, or None where it is an admin's.

        An accepted key is not asked about again for `KEY_SECONDS`, and a refused one every time.
        Only printable ASCII fits in the header that carries a key to Immich, so no other key is sent there.
        """
        if not (key and key.isascii() and key.isprintable()):
            return _refusal(401, "Immich does not accept this API key")
        digest = _digest(key)
        with self._lock:
            if self._keys.get(digest, 0.0) > self._clock():
                return None
        try:
            user = with_client(self._env, self._client_factory, key, lambda client: client.my_user())
        except ImmichError as error:
            if error.status == 401:
                return _refusal(401, "Immich does not accept this API key")
            if error.status == 403:
                return _refusal(403, "This API key cannot read its user, which takes the user.read permission")
            return _refusal(502, f"The API key could not be checked: {error}")
        if user.get("isAdmin") is not True:
            return _refusal(403, "This API key does not belong to an Immich admin")
        with self._lock:
            now = self._clock()
            self._keys = {each: expires for each, expires in self._keys.items() if expires > now}
            self._keys[digest] = now + KEY_SECONDS
        return None

    def _log_in(self, credentials: Credentials) -> str:
        """The name of the admin the credentials belong to. The Immich session it takes is ended before answering."""
        with immich_session(self._env, self._client_factory, credentials, "sign-in") as (_client, login):
            pass
        if not login.is_admin:
            raise HTTPException(status_code=403, detail="Only an Immich admin can sign in")
        return login.name

    def router(self) -> APIRouter:
        """The session routes, which are there whether or not sign-in is required."""
        router = APIRouter()

        @router.get("/api/session")
        def read_session(request: Request) -> dict[str, bool | str | None]:  # pyright: ignore[reportUnusedFunction]
            required = self._env.sign_in
            return _document(required, self.signed_in_name(request) if required else None)

        @router.post("/api/session")
        def start_session(request: Request, body: object = Body(None)) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
            if not self._env.sign_in:
                raise HTTPException(status_code=409, detail="Sign-in is not turned on")
            name = self._log_in(read_credentials(body, Credentials, UNFIT))
            response = JSONResponse(_document(True, name))
            response.set_cookie(
                COOKIE,
                self.sessions.add(name),
                max_age=SESSION_SECONDS,
                httponly=True,
                samesite="strict",
                secure=request.headers.get("origin", "").startswith("https://"),
            )
            return response

        @router.post("/api/session/end")
        def end_session(request: Request, _body: EmptyBody) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
            token = request.cookies.get(COOKIE)
            if token is not None:
                self.sessions.drop(token)
            response = JSONResponse(_document(self._env.sign_in, None))
            response.delete_cookie(COOKIE, httponly=True, samesite="strict")
            return response

        return router


class SignInGate:
    """ASGI middleware refusing every request under /api and /img that carries no accepted credential.

    It reads `scope["path"]`, which the router matches on, so no spelling of a path gets one past the gate and not
    the other.
    """

    def __init__(self, app: ASGIApp, sign_in: SignIn) -> None:
        self._app = app
        self._sign_in = sign_in

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            refusal = await self._check(Request(scope))
            if refusal is not None:
                await refusal(scope, receive, send)
                return
        await self._app(scope, receive, send)

    async def _check(self, request: Request) -> JSONResponse | None:
        path: str = request.scope["path"]
        changes = request.method not in SAFE_METHODS
        cross_site = _refusal(403, "The request came from another site")
        if path in SESSION_PATHS:
            return cross_site if changes and _cross_site(request) else None
        if not path.startswith(PROTECTED_PREFIXES):
            return None
        if self._sign_in.signed_in_name(request) is not None:
            return cross_site if changes and _cross_site(request) else None
        key = request.headers.get("x-api-key")
        if key is None:
            return _refusal(401, "Sign in first")
        return await run_in_threadpool(self._sign_in.check_key, key)
