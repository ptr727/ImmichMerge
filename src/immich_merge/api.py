"""FastAPI application: health, status, pipeline, workbench, merge, orientation, duplicate and image routes, and UI."""

import threading
import time
from collections.abc import Callable, Iterator, MutableMapping
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import psycopg
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, WithJsonSchema
from starlette.types import ASGIApp, Receive, Scope, Send

from immich_merge import api_models as models
from immich_merge import face_settings, get_version, key_grant, pipeline
from immich_merge.api_models import EmptyBody, answers
from immich_merge.clip_scan import ClipReads, MachineLearningConnect, PostgresClipReads
from immich_merge.config import MAX_DISTANCE_CAP, Environment, SettingsFileError, SettingsStore
from immich_merge.duplicates_api import build_router as build_duplicates_router
from immich_merge.face_settings import Gates, WriteRefused
from immich_merge.face_store import AssetEdit
from immich_merge.grouping import (
    DEFAULT_GROUPING_CAP,
    DEFAULT_METHOD,
    MAX_GROUPING_CAP,
    GroupingResult,
    GroupingStatus,
    Method,
)
from immich_merge.immich_api import (
    ClientFactory,
    ImmichApi,
    key_info,
    server_version,
    server_version_or_none,
    with_client,
)
from immich_merge.immich_client import ImmichClient, ImmichError, has_permission
from immich_merge.immich_schema import DatabaseStatus, check_database
from immich_merge.key_owner import KeyOwner, owner_resolver
from immich_merge.media import (
    CACHE_MAX_BYTES,
    ImageCache,
    check_image_size,
    crop_face,
    plan_crop,
    view_box,
)
from immich_merge.merge import MERGE, RunManager, RunRefused
from immich_merge.moves import MAX_FACES, MOVE, MOVE_UNDO, NewPerson
from immich_merge.orientation import (
    APPLY,
    UNDO,
    PostgresSuspectReads,
    SuspectReads,
    database_failure,
)
from immich_merge.orientation_api import ClientHeader, build_router
from immich_merge.outliers import Order
from immich_merge.postgres_source import PostgresSource
from immich_merge.replay import ReplayRefused
from immich_merge.rotation_model import RotationModel
from immich_merge.rotation_scan import RotationJudge
from immich_merge.sign_in import SignIn, SignInGate
from immich_merge.state import (
    UserState,
    add_confirmations,
    add_dismissal,
    clear_confirmations,
    clear_dismissal,
    clear_dismissals,
    config_changes,
    confirmed_faces,
    dismissed_for,
    holding_ids,
    holding_sources,
    list_decisions,
    record_settings_change,
)
from immich_merge.tested_versions import TESTED_HIGHEST, TESTED_LOWEST, format_version, judge, write_refusal
from immich_merge.undo import UNDO as MERGE_UNDO
from immich_merge.user_context import CurrentUser, UserContext
from immich_merge.workbench import (
    AssetFace,
    FaceRow,
    NamedFilter,
    NotLoading,
    NotOnPerson,
    NotReady,
    OutlierFace,
    PeopleSort,
    PersonRow,
    StoreStatus,
    UnknownIdError,
    Workbench,
)

NO_DATABASE_URL = "No database URL is configured, so there is no face source"
NO_IMMICH_URL = "No Immich URL is configured (IMMICH_URL), so the owner of the faces cannot be resolved"
NO_OWNER_KEY = "No Immich API key is configured, so the owner of the faces cannot be resolved"
FACE_SIZES = (160, 320)
# Only raster types a browser displays safely are relayed, so a proxied image can never carry script.
DISPLAYABLE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/avif", "image/gif")
FACE_CACHE_CONTROL = "no-cache"
"""A face crop changes when its asset is edited in Immich, so a browser revalidates it against its ETag."""


DatabaseCheck = Callable[[str | None], DatabaseStatus]


def _default_client(url: str, key: str | None) -> ImmichApi:
    return ImmichClient(url, key)


@dataclass
class Dependencies:
    """Everything the app needs from outside, replaceable in tests.

    `orientation_reads` is the Orientation tab's owner-scoped database reads, None where the database, Immich, or
    the key is not set. `clip_reads` is the CLIP scan's, under the same rule.
    `duplicate_reads` is the duplicate search's embeddings, `clip_reads` where it is None.
    `machine_learning` finds and binds the machine-learning service, which production reads from the admin config.
    `load_rotation_model` loads the model file the rotation scan judges with.
    `key_owner` owns the rows of `state.db`, and the database reads resolve their owner through it.
    `clock` counts the seconds a sign-in and an accepted key last.
    """

    env: Environment
    settings: SettingsStore
    client_factory: ClientFactory = _default_client
    database_check: DatabaseCheck = check_database
    workbench: Workbench = field(default_factory=Workbench)
    cache_max_bytes: int = CACHE_MAX_BYTES
    orientation_reads: SuspectReads | None = None
    clip_reads: ClipReads | None = None
    duplicate_reads: ClipReads | None = None
    machine_learning: MachineLearningConnect | None = None
    load_rotation_model: Callable[[Path], RotationJudge] = RotationModel
    key_owner: KeyOwner = field(default_factory=KeyOwner)
    clock: Callable[[], float] = time.monotonic


def _key_status(deps: Dependencies, key: str | None) -> dict[str, Any]:
    result: dict[str, Any] = {"present": key is not None, "permissions": None, "error": None}
    if key is None or deps.env.immich_url is None:
        return result
    try:
        info = with_client(deps.env, deps.client_factory, key, key_info)
        result["permissions"] = info.permissions
        if info.permissions is None:
            result["error"] = "Immich did not report permissions for this key"
    except ImmichError as error:
        result["error"] = str(error)
    return result


def build_status(deps: Dependencies) -> dict[str, Any]:
    """Collect the status document; every failure is reported in the document, never raised."""
    settings = deps.settings.get()
    env = deps.env
    immich: dict[str, Any] = {
        "url": env.immich_url,
        "external_url": env.immich_external_url,
        "reachable": False,
        "version": None,
        "error": None,
    }
    if env.immich_url is None:
        immich["error"] = "IMMICH_URL is not set"
    else:
        try:
            immich["version"] = server_version(env, deps.client_factory)
            immich["reachable"] = True
        except ImmichError as error:
            immich["error"] = str(error)
    key = _key_status(deps, env.api_key)
    admin = _key_status(deps, env.admin_api_key)
    key_perms: list[str] = key["permissions"] or []
    admin_perms: list[str] = admin["permissions"] or []
    database = deps.database_check(env.database_url)
    verdict = judge(immich["version"], env.allow_untested_version)
    return {
        "api_version": models.API_VERSION,
        "tool": {"version": get_version(), "config_dir": str(env.config_dir), "settings_error": deps.settings.error},
        "settings": settings.model_dump(),
        "immich": immich,
        "key": key,
        "admin_key": admin,
        "modes": {
            "merge_enabled": has_permission(key_perms, "person.merge")
            and not settings.dry_run
            and verdict.writes_allowed,
            "settings_readable": has_permission(admin_perms, "adminConfig.read"),
            "settings_writable": has_permission(admin_perms, "adminConfig.update")
            and settings.allow_immich_config_writes
            and verdict.writes_allowed,
        },
        "version_check": {
            "tested_lowest": format_version(TESTED_LOWEST),
            "tested_highest": format_version(TESTED_HIGHEST),
            "in_range": verdict.in_range,
            "override": verdict.override,
            "merge_allowed": verdict.writes_allowed,
        },
        "database": {
            "reachable": database.reachable,
            "schema_ok": database.schema_ok,
            "missing": database.missing,
            "counts": database.counts,
            "smart_search": database.smart_search,
            "error": database.error,
        },
    }


def build_pipeline(
    deps: Dependencies, suspects_waiting: Callable[[], int | None], store: Callable[[], StoreStatus]
) -> dict[str, Any]:
    """The pipeline document; every failure is reported in it, never raised."""
    status = build_status(deps)
    env = deps.env
    reachable = status["immich"]["reachable"]
    database = status["database"]
    config: dict[str, Any] | None = None
    queues: list[dict[str, Any]] | None = None
    config_error: str | None = None
    queues_error: str | None = None
    if env.admin_api_key is None:
        queues_error = "No admin API key is configured."
        config_error = f"{queues_error} {pipeline.ADMIN_KEY_HINT}"
    elif not reachable:
        config_error = queues_error = "Immich is not reachable."
    else:
        try:
            config = with_client(env, deps.client_factory, env.admin_api_key, lambda client: client.admin_config())
        except ImmichError as error:
            config_error = f"Reading Immich's config failed: {str(error).rstrip('.')}."
            if error.status in (401, 403):
                config_error += f" {pipeline.ADMIN_KEY_HINT}"
        try:
            queues = with_client(env, deps.client_factory, env.admin_api_key, lambda client: client.queues())
        except ImmichError as error:
            queues_error = f"Reading Immich's job queues failed: {error}"
    loaded = store()
    return pipeline.build_document(
        status,
        config,
        config_error,
        queues,
        queues_error,
        suspects_waiting() if database["reachable"] and database["schema_ok"] else None,
        loaded.unnamed_people if loaded.state == "ready" else None,
    )


class GroupingBody(BaseModel):
    """A grouping request: the distance cap, which defaults to the setting, and the method."""

    model_config = ConfigDict(extra="forbid")

    cap: float | None = None
    method: Method = DEFAULT_METHOD


class SettingValue(BaseModel):
    """A requested value for one explorer setting."""

    key: str
    value: bool | int | float | str


class SettingsChange(BaseModel):
    """A batch of explorer changes; the fingerprints, one per scope, are required to apply it."""

    changes: list[SettingValue]
    fingerprints: dict[str, str] | None = None


def _permissions(deps: Dependencies, key: str | None, name: str) -> tuple[list[str] | None, str | None]:
    """A key's permissions, or the reason they could not be read; an unset key or URL is no error here."""
    if key is None or deps.env.immich_url is None:
        return None, None
    try:
        return with_client(deps.env, deps.client_factory, key, key_info).permissions, None
    except ImmichError as error:
        return None, f"Reading the {name}'s permissions: {error}"


def _gates(deps: Dependencies) -> Gates:
    admin, admin_error = _permissions(deps, deps.env.admin_api_key, "admin key")
    user, user_error = _permissions(deps, deps.env.api_key, "API key")
    return Gates(
        admin_permissions=admin,
        user_permissions=user,
        writes_allowed=deps.settings.get().allow_immich_config_writes,
        admin_error=admin_error,
        user_error=user_error,
        version_refusal=write_refusal(
            lambda: server_version_or_none(deps.env, deps.client_factory), deps.env.allow_untested_version
        ),
    )


def build_face_settings(deps: Dependencies) -> dict[str, Any]:
    """The explorer document; every failure is reported in it, never raised."""
    env = deps.env
    if env.immich_url is None:
        document = face_settings.build_document(None, None, _gates(deps), env.immich_external_url)
        document["errors"].insert(0, "IMMICH_URL is not set")
        return document
    admin = None if env.admin_api_key is None else deps.client_factory(env.immich_url, env.admin_api_key)
    user = None if env.api_key is None else deps.client_factory(env.immich_url, env.api_key)
    try:
        return face_settings.build_document(admin, user, _gates(deps), env.immich_external_url)
    finally:
        for client in (admin, user):
            if client is not None:
                client.close()


def change_settings(deps: Dependencies, batch: SettingsChange, *, confirm: bool) -> dict[str, Any]:
    """Preview or apply a batch of setting changes after re-checking every write gate for every change."""
    requests: list[face_settings.Request] = []
    for change in batch.changes:
        spec = face_settings.SPEC_BY_KEY.get(change.key)
        if spec is None:
            raise WriteRefused(f"{change.key} is not a setting this tool covers", 404)
        requests.append((spec, change.value))
    requests = face_settings.checked_requests(requests)
    if confirm and batch.fingerprints is None:
        raise WriteRefused("Applying a change needs the fingerprints from its preview", 422)
    env = deps.env
    keys = {"admin": env.admin_api_key, "user": env.api_key}
    for spec, _value in requests:
        if env.immich_url is None or keys[spec.scope] is None:
            raise WriteRefused(f"{spec.key}: Immich or the key this setting needs is not configured", 409)
    assert env.immich_url is not None
    clients: dict[face_settings.Scope, ImmichApi] = {}
    try:
        for scope in face_settings.scopes_of(requests):
            clients[scope] = deps.client_factory(env.immich_url, keys[scope])
        lock_state = face_settings.read_lock_state(clients["admin"]) if "admin" in clients else None
        gates = _gates(deps)
        for spec, _value in requests:
            lock = (
                None if lock_state is None or spec.scope != "admin" else face_settings.admin_lock(lock_state, spec.key)
            )
            block = face_settings.write_block(spec, gates, lock)
            if block is not None:
                raise WriteRefused(f"{spec.key}: {block}", 409)
        if not confirm:
            return face_settings.preview(clients, requests)
        assert batch.fingerprints is not None
        return face_settings.apply(clients, requests, batch.fingerprints, env.config_dir)
    except ImmichError as error:
        raise WriteRefused(f"Reading Immich failed: {error}", 502) from error
    finally:
        for client in clients.values():
            client.close()


def update_tool_settings(deps: Dependencies, changes: dict[str, Any]) -> dict[str, Any]:
    """Apply a partial change to the tool's own settings and audit it."""
    try:
        before, after = deps.settings.update(changes)
    except SettingsFileError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValidationError as error:
        problems = "; ".join(f"{'.'.join(str(p) for p in item['loc'])}: {item['msg']}" for item in error.errors())
        raise HTTPException(status_code=422, detail=problems) from error
    if before != after:
        record_settings_change(deps.env.config_dir, before.model_dump(), after.model_dump())
    return after.model_dump()


class FoundBy(BaseModel):
    """Where the candidates of a decision were found, and the distance cap they were shown at, for its record."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["candidates", "groups"]
    cap: float = Field(ge=0, le=MAX_DISTANCE_CAP)


class MergeBody(BaseModel):
    """A merge request. A model, never a raw body, so a non-JSON content type is refused (sign-in is off by default)."""

    model_config = ConfigDict(extra="forbid")

    anchor_id: str
    person_ids: list[str] = []
    face_ids: list[str] = []
    name: str | None = None
    hide: bool = False
    found_by: FoundBy | None = None


class NewPersonBody(BaseModel):
    """The person a face move creates, named or not."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None


class FaceMoveBody(BaseModel):
    """A move of faces off a person, to `target_id`, to a new person, or to none with `unassign`, one of the three."""

    model_config = ConfigDict(extra="forbid")

    person_id: str = Field(min_length=1)
    face_ids: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1, max_length=MAX_FACES)
    target_id: str | None = None
    new_person: NewPersonBody | None = None
    unassign: bool = False


class DismissalBody(BaseModel):
    """One dismissed candidate, or the pair to clear. A model, so a non-JSON content type is refused like a merge's."""

    model_config = ConfigDict(extra="forbid")

    anchor_id: str = Field(min_length=1)
    kind: Literal["person", "face"]
    id: str = Field(min_length=1)


class NewDismissalBody(DismissalBody):
    """One candidate to dismiss, and where it was found."""

    found_by: FoundBy | None = None


class DismissalsBody(BaseModel):
    """The anchor whose stored dismissals are all cleared."""

    model_config = ConfigDict(extra="forbid")

    anchor_id: str = Field(min_length=1)


class ConfirmationsBody(BaseModel):
    """Faces stored as being a person, or those answers to take back."""

    model_config = ConfigDict(extra="forbid")

    person_id: str = Field(min_length=1)
    face_ids: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1, max_length=500)


class ReplayPlanBody(BaseModel):
    """An export of another library, with the table of each side that gives a file's SHA-1 a key, where there is one."""

    model_config = ConfigDict(extra="forbid")

    export: dict[str, Any]
    export_keys: dict[str, str] | None = None
    import_keys: dict[str, str] | None = None
    matches: bool = False


class _AssetProxy:
    """One proxied asset: the client and its open stream, closed exactly once whether or not the body is read."""

    def __init__(self, client: ImmichApi, stream: AbstractContextManager[tuple[str, Iterator[bytes]]]) -> None:
        self._client = client
        self._stream = stream
        self._lock = threading.Lock()
        self._chunks: Iterator[bytes] = iter(())
        self._entered = False
        self._closed = False

    def open(self) -> str:
        """Open the stream and return its content type."""
        content_type, self._chunks = self._stream.__enter__()
        self._entered = True
        return content_type

    def chunks(self) -> Iterator[bytes]:
        try:
            yield from self._chunks
        finally:
            self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            if self._entered:
                self._stream.__exit__(None, None, None)
        finally:
            self._client.close()


class _ClosingStreamingResponse(StreamingResponse):
    """A streaming response that closes its proxy however the exchange ends, including a disconnect before any body."""

    def __init__(self, proxy: _AssetProxy, content: Iterator[bytes], **kwargs: Any) -> None:
        super().__init__(content, **kwargs)
        self._proxy = proxy

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._proxy.close()


class _NoSniff:
    """ASGI middleware adding X-Content-Type-Options: nosniff to every /img response."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/img/"):
            await self._app(scope, receive, send)
            return

        async def guarded(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), (b"x-content-type-options", b"nosniff")]
            await send(message)

        await self._app(scope, receive, guarded)


def _status_json(status: StoreStatus) -> dict[str, Any]:
    return {
        "state": status.state,
        "error": status.error,
        "faces": status.faces,
        "people": status.people,
        "named_people": status.named_people,
        "loose_faces": status.loose_faces,
        "dimension": status.dimension,
        "assignment_generation": status.assignment_generation,
        "expected_faces": status.expected_faces,
    }


def _box_json(box: tuple[int, int, int, int]) -> list[int]:
    return list(box)


def _asset_face_json(face: AssetFace, edit: AssetEdit | None) -> dict[str, Any]:
    """One face of an asset, with its stored box and the same box on the preview the verify views show."""
    box_edited = plan_crop((face.image_width, face.image_height), edit).edited
    shown, (view_width, view_height) = view_box(face.box, (face.image_width, face.image_height), edit, box_edited)
    return {
        "id": face.id,
        "box": _box_json(face.box),
        "image_width": face.image_width,
        "image_height": face.image_height,
        "person_id": face.person_id,
        "name": face.name,
        "is_hidden": face.is_hidden,
        "box_edited": box_edited,
        "view_box": None if shown is None else _box_json(shown),
        "view_width": view_width,
        "view_height": view_height,
    }


def _grouping_status_json(status: GroupingStatus) -> dict[str, Any]:
    return {
        "run": status.run,
        "state": status.state,
        "cap": status.cap,
        "method": status.method,
        "assignment_generation": status.assignment_generation,
        "done": status.done,
        "total": status.total,
        "seconds": status.seconds,
        "error": status.error,
        "groups": status.groups,
    }


def _grouping_json(result: GroupingResult) -> dict[str, Any]:
    return {
        "cap": result.cap,
        "method": result.method,
        "assignment_generation": result.assignment_generation,
        "eligible_people": result.eligible_people,
        "eligible_faces": result.eligible_faces,
        "links": result.links,
        "seconds": result.seconds,
        "groups": [
            {
                "target_id": group.target_id,
                "total_faces": group.total_faces,
                "max_distance": group.max_distance,
                "people": [
                    {
                        "id": person.id,
                        "face_count": person.face_count,
                        "face": {
                            "id": person.face.id,
                            "asset_id": person.face.asset_id,
                            "box": _box_json(person.face.box),
                        },
                    }
                    for person in group.people
                ],
            }
            for group in result.groups
        ],
    }


def _not_found(error: UnknownIdError) -> HTTPException:
    return HTTPException(status_code=404, detail=f"{error.args[0]} is not in the face store")


def create_app(deps: Dependencies) -> FastAPI:
    """Build the app around injected dependencies.

    A route described with `answers` is supported for scripts, and `/openapi.json` lists those alone.
    """
    app = FastAPI(title="ImmichMerge", version=str(models.API_VERSION), docs_url=None, redoc_url=None)
    sign_in = SignIn(deps.env, deps.client_factory, deps.clock)
    if deps.env.sign_in:
        app.add_middleware(SignInGate, sign_in=sign_in)
    app.add_middleware(_NoSniff)
    cache_holder: list[ImageCache] = []
    cache_lock = threading.Lock()

    def face_cache() -> ImageCache:
        # The cache directory is created on first use, so an app that never serves a crop never writes to it.
        with cache_lock:
            if not cache_holder:
                cache_holder.append(ImageCache(deps.env.cache_dir / "faces", deps.cache_max_bytes))
            return cache_holder[0]

    def admin_config() -> dict[str, Any] | None:
        """Immich's config with the admin key, None where the key is not set."""
        if deps.env.immich_url is None or deps.env.admin_api_key is None:
            return None
        return with_client(deps.env, deps.client_factory, deps.env.admin_api_key, lambda client: client.admin_config())

    def queue_status() -> list[dict[str, Any]] | None:
        """Immich's queue status, None where the admin key is not set or cannot read queues."""
        if deps.env.immich_url is None or deps.env.admin_api_key is None:
            return None
        try:
            return with_client(deps.env, deps.client_factory, deps.env.admin_api_key, lambda client: client.queues())
        except ImmichError:
            return None

    state = UserState(deps.env.config_dir, deps.key_owner.known)
    runs = RunManager(deps.env.config_dir, [MERGE, MERGE_UNDO, MOVE, MOVE_UNDO, APPLY, UNDO])
    context = UserContext(
        state,
        env=deps.env,
        settings=deps.settings,
        client_factory=deps.client_factory,
        runs=runs,
        workbench=deps.workbench,
        orientation_reads=deps.orientation_reads,
        clip_reads=deps.clip_reads,
        duplicate_reads=deps.duplicate_reads,
        machine_learning=deps.machine_learning,
        admin_config=admin_config,
        queue_status=queue_status,
        unconfigured_reason=_unconfigured_reason(deps.env),
        load_rotation_model=deps.load_rotation_model,
    )
    app.state.user = context
    app.router.lifespan_context = lambda _app: context
    app.include_router(sign_in.router(), include_in_schema=False)
    app.include_router(build_router())
    app.include_router(build_duplicates_router(), include_in_schema=False)

    @app.exception_handler(NotReady)
    def not_ready(_request: Request, error: NotReady) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        return JSONResponse(status_code=503, content={"detail": {"state": error.state, "error": error.error}})

    @app.exception_handler(psycopg.Error)
    def database_read_failed(_request: Request, error: psycopg.Error) -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        return JSONResponse(status_code=502, content={"detail": str(database_failure(error))})

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        return {"status": "ok"}

    @app.get("/api/status", **answers(models.StatusAnswer))
    def status() -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return build_status(deps)

    @app.post("/api/key/permissions", include_in_schema=False)
    def grant_key_permissions(body: object = Body(None)) -> dict[str, list[str]]:  # pyright: ignore[reportUnusedFunction]
        return {"permissions": key_grant.grant(deps.env, deps.client_factory, body)}

    @app.get("/api/decisions", **answers(models.DecisionsPage, 422))
    def get_decisions(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser,
        after: int = Query(0, ge=0, le=2**63 - 1),
        limit: int = Query(500, ge=1, le=1000),
    ) -> dict[str, Any]:
        found, newest = list_decisions(user.state, after, limit)
        return {"decisions": found, "newest": newest}

    @app.get("/api/export", **answers(models.Export, 502, 503))
    def get_export(user: CurrentUser) -> Response:  # pyright: ignore[reportUnusedFunction]
        headers = {"Content-Disposition": 'attachment; filename="immichmerge-export.json"', "Cache-Control": "no-store"}
        return Response(user.export(), media_type="application/json", headers=headers)

    @app.post("/api/replay/plan", **answers(models.ReplayPlan, 422, 502, 503))
    def plan_replay(user: CurrentUser, body: ReplayPlanBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return user.replay_plan(body.export, body.export_keys, body.import_keys, body.matches)
        except ReplayRefused as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.get("/api/pipeline", include_in_schema=False)
    def get_pipeline(user: CurrentUser, work: bool = True) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        """`work=false` leaves out the orientation count, whose cost grows with the queue, for the banner's poll."""
        return build_pipeline(deps, user.suspects_waiting if work else lambda: None, user.workbench.status)

    @app.get("/api/face-settings", include_in_schema=False)
    def get_face_settings() -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return build_face_settings(deps)

    @app.post("/api/face-settings/preview", include_in_schema=False)
    def preview_face_settings(batch: SettingsChange) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return change_settings(deps, batch, confirm=False)
        except WriteRefused as error:
            raise HTTPException(status_code=error.status, detail=str(error)) from error

    @app.post("/api/face-settings/apply", include_in_schema=False)
    def apply_face_settings(batch: SettingsChange) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return change_settings(deps, batch, confirm=True)
        except WriteRefused as error:
            raise HTTPException(status_code=error.status, detail=str(error)) from error

    @app.get("/api/face-settings/changes", include_in_schema=False)
    def face_setting_changes() -> list[dict[str, Any]]:  # pyright: ignore[reportUnusedFunction]
        return config_changes(deps.env.config_dir)

    @app.put("/api/settings", **answers(models.ToolSettings, 409, 422))
    def put_settings(  # pyright: ignore[reportUnusedFunction]
        changes: Annotated[
            dict[str, Any], Body(), WithJsonSchema(TypeAdapter(models.SettingsUpdate).json_schema(), mode="validation")
        ],
    ) -> dict[str, Any]:
        return update_tool_settings(deps, changes)

    @app.get("/api/store", **answers(models.StoreAnswer))
    def store_status(user: CurrentUser) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return _status_json(user.workbench.status())

    @app.post("/api/store/cancel", **answers(models.StoreAnswer, 409, 422))
    def cancel_store_load(user: CurrentUser, _body: EmptyBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return _status_json(user.workbench.cancel())
        except NotLoading as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.post("/api/refresh", **answers(models.StoreAnswer, 422, 502, 503))
    def refresh(user: CurrentUser, _body: EmptyBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return _status_json(user.workbench.refresh())

    @app.post("/api/merge", status_code=202, **answers(models.MergeRun, 403, 404, 409, 422, 502, 503))
    def start_merge(user: CurrentUser, body: MergeBody, client: ClientHeader = "script") -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return user.merges.start(
                body.anchor_id,
                body.person_ids,
                body.face_ids,
                body.name,
                hide=body.hide,
                client=client,
                found_by=None if body.found_by is None else body.found_by.model_dump(),
            )
        except RunRefused as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @app.post("/api/merge/{run_id}/undo", status_code=202, **answers(models.MergeUndoRun, 403, 404, 409, 422, 502, 503))
    def start_merge_undo(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser,
        run_id: str,
        _body: EmptyBody,
        client: ClientHeader = "script",
    ) -> dict[str, Any]:
        try:
            return user.undos.start(run_id, client)
        except RunRefused as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @app.post("/api/face-moves", status_code=202, **answers(models.FaceMoveRun, 403, 404, 409, 422, 502, 503))
    def start_face_move(user: CurrentUser, body: FaceMoveBody, client: ClientHeader = "script") -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return user.moves.start(
                body.person_id,
                body.face_ids,
                body.target_id,
                None if body.new_person is None else NewPerson(body.new_person.name),
                client,
                body.unassign,
            )
        except RunRefused as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @app.post(
        "/api/face-moves/{run_id}/undo",
        status_code=202,
        **answers(models.FaceMoveUndoRun, 403, 404, 409, 422, 502, 503),
    )
    def start_face_move_undo(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser,
        run_id: str,
        _body: EmptyBody,
        client: ClientHeader = "script",
    ) -> dict[str, Any]:
        try:
            return user.moves.undo(run_id, client)
        except RunRefused as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @app.get("/api/merge/current", **answers(models.ActiveRun, 404))
    def current_merge() -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        document = runs.current()
        if document is None:
            raise HTTPException(status_code=404, detail="No run is active")
        return document

    @app.get("/api/merge/{run_id}", **answers(models.Run, 404, 422))
    def get_merge_run(user: CurrentUser, run_id: str) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        document = runs.get(user.state, run_id)
        if document is None:
            raise HTTPException(status_code=404, detail=f"{run_id} is not a run")
        return document

    @app.post("/api/merge/{run_id}/stop", **answers(models.Run, 404, 422))
    def stop_merge_run(user: CurrentUser, run_id: str, _body: EmptyBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        document = runs.stop(user.state, run_id)
        if document is None:
            raise HTTPException(status_code=404, detail=f"{run_id} is not a run")
        return document

    @app.get("/api/merges", **answers(list[models.Run], 422))
    def list_merges(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser,
        limit: int = Query(50, ge=1, le=500),
        kind: str = MERGE.name,
    ) -> list[dict[str, Any]]:
        if not runs.knows(kind):
            raise HTTPException(status_code=422, detail=f"{kind} is not a run kind")
        return runs.history(user.state, limit, kind)

    @app.get("/api/people", **answers(models.PeoplePage, 422, 503))
    def list_people(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser,
        q: str = "",
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
        named: NamedFilter = "all",
        hidden: bool = True,
        min_faces: int = Query(1, ge=1),
        sort: PeopleSort = "name",
        holding: bool = True,
    ) -> dict[str, Any]:
        page = user.workbench.people(
            q,
            limit,
            offset=offset,
            named=named,
            hidden=hidden,
            min_faces=min_faces,
            sort=sort,
            without_holdings=None if holding else lambda: holding_ids(user.state),
        )
        return {"total": page.total, "people": [_person_json(person) for person in page.people]}

    @app.get("/api/people/{person_id}", **answers(models.Person, 404, 422, 503))
    def get_person(user: CurrentUser, person_id: str) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return _person_json(user.workbench.person(person_id))
        except UnknownIdError as error:
            raise _not_found(error) from error

    @app.get("/api/people/{person_id}/faces", **answers(models.PersonFaces, 404, 422, 503))
    def get_person_faces(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser,
        person_id: str,
        near: datetime | None = None,
        limit: int = Query(100, ge=1, le=1000),
    ) -> dict[str, Any]:
        try:
            result = user.workbench.person_faces(person_id, near, limit)
        except UnknownIdError as error:
            raise _not_found(error) from error
        return {
            "person_id": result.person_id,
            "total": result.total,
            "faces": [_face_json(face) for face in result.faces],
        }

    @app.get("/api/people/{person_id}/outliers", **answers(models.OutliersAnswer, 404, 422, 502, 503))
    def get_outliers(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser,
        person_id: str,
        order: Order = "unlike",
        limit: int = Query(500, ge=1, le=5000),
        confirmed: bool = False,
    ) -> dict[str, Any]:
        stored = confirmed_faces(user.state, person_id)
        try:
            result = user.workbench.outliers(
                person_id,
                order,
                limit,
                stored,
                include_confirmed=confirmed,
                holdings=lambda: holding_ids(user.state),
            )
        except UnknownIdError as error:
            raise _not_found(error) from error
        return {
            "person_id": result.person_id,
            "assignment_generation": result.assignment_generation,
            "k": result.k,
            "total": result.total,
            "confirmed": result.confirmed,
            "seconds": result.seconds,
            "faces": [_outlier_json(each) for each in result.faces],
        }

    @app.post("/api/confirmations", **answers(models.Confirmations, 422, 502, 503))
    def add_confirmation(user: CurrentUser, body: ConfirmationsBody, client: ClientHeader = "script") -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        face_ids = list(dict.fromkeys(body.face_ids))
        try:
            k, shown = user.workbench.shown_faces(body.person_id, face_ids, lambda: holding_ids(user.state))
        except NotOnPerson as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        add_confirmations(user.state, body.person_id, user.proposals.shown(k, shown), client)
        return {"person_id": body.person_id, "face_ids": face_ids}

    @app.post("/api/confirmations/clear", **answers(models.ClearedConfirmations, 422))
    def clear_confirmation(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser, body: ConfirmationsBody, client: ClientHeader = "script"
    ) -> dict[str, Any]:
        face_ids = list(dict.fromkeys(body.face_ids))
        cleared = clear_confirmations(user.state, body.person_id, face_ids, client)
        return {"person_id": body.person_id, "face_ids": face_ids, "cleared": cleared}

    def _cap(cap: float | None, maximum: float, default: float) -> float:
        """An explicit cap in (0, maximum], else `default`."""
        if cap is not None and not 0 < cap <= maximum:
            raise HTTPException(status_code=422, detail=f"cap must be above 0 and at most {maximum:g}")
        return default if cap is None else cap

    @app.get("/api/candidates", **answers(models.CandidatesAnswer, 404, 422, 502, 503))
    def get_candidates(user: CurrentUser, anchor: str, cap: float | None = None) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        used = _cap(cap, MAX_DISTANCE_CAP, deps.settings.get().default_distance_cap)
        try:
            searched = user.workbench.search(anchor, used, lambda: holding_sources(user.state))
        except UnknownIdError as error:
            raise _not_found(error) from error
        result = searched.result
        stored = dismissed_for(user.state, result.anchor_id)
        return {
            "anchor_id": result.anchor_id,
            "cap": result.cap,
            "method": result.method,
            "anchor_faces": result.anchor_faces,
            "candidate_faces": result.candidate_faces,
            "survivors": result.survivors,
            "seconds": result.seconds,
            "assignment_generation": searched.assignment_generation,
            "dismissed": [{"kind": kind, "id": candidate_id} for kind, candidate_id in stored],
            "candidates": [
                {
                    "kind": candidate.kind,
                    "id": candidate.id,
                    "person_id": candidate.person_id,
                    "name": candidate.name,
                    "is_hidden": candidate.is_hidden,
                    "face_count": candidate.face_count,
                    "best_distance": candidate.best_distance,
                    "best_face": {
                        "id": candidate.best_face.id,
                        "asset_id": candidate.best_face.asset_id,
                        "box": _box_json(candidate.best_face.box),
                    },
                    "anchor_face_id": candidate.anchor_face_id,
                    "in_cap_count": candidate.in_cap_count,
                    "photo_date": candidate.photo_date.isoformat(),
                    "co_occurrence": candidate.co_occurrence,
                    "in_cap_distances": list(candidate.in_cap_distances),
                    "known_companions": candidate.known_companions,
                    "also_close_to": None if candidate.also_close_to is None else asdict(candidate.also_close_to),
                }
                for candidate in result.candidates
            ],
        }

    @app.post("/api/groups", status_code=202, **answers(models.GroupingAnswer, 422, 502, 503))
    def start_groups(user: CurrentUser, body: GroupingBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return _grouping_status_json(
            user.workbench.start_grouping(_cap(body.cap, MAX_GROUPING_CAP, DEFAULT_GROUPING_CAP), body.method)
        )

    @app.get("/api/groups/status", **answers(models.GroupingAnswer))
    def groups_status(user: CurrentUser) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return _grouping_status_json(user.workbench.grouping_status())

    @app.post("/api/groups/stop", **answers(models.GroupingAnswer, 422))
    def stop_groups(user: CurrentUser, _body: EmptyBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return _grouping_status_json(user.workbench.stop_grouping())

    @app.get("/api/groups", **answers(models.GroupsAnswer, 404, 422, 502, 503))
    def get_groups(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser,
        cap: float | None = None,
        method: Method = DEFAULT_METHOD,
    ) -> dict[str, Any]:
        result = user.workbench.grouping_result(_cap(cap, MAX_GROUPING_CAP, DEFAULT_GROUPING_CAP), method)
        if result is None:
            raise HTTPException(status_code=404, detail="no grouping result for this cap, method, and library state")
        return _grouping_json(result)

    @app.post("/api/dismissals", **answers(models.StoredDismissal, 422, 502, 503))
    def add_dismissals(user: CurrentUser, body: NewDismissalBody, client: ClientHeader = "script") -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        people, faces = ([body.id], []) if body.kind == "person" else ([], [body.id])
        found_by = None if body.found_by is None else body.found_by.model_dump()
        proposed = user.proposals.read(body.anchor_id, people, faces, found_by).get((body.kind, body.id))
        add_dismissal(user.state, body.anchor_id, body.kind, body.id, client, proposed)
        return {"anchor_id": body.anchor_id, "kind": body.kind, "id": body.id}

    @app.post("/api/dismissals/clear", **answers(models.ClearedDismissal, 422))
    def clear_one_dismissal(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser,
        body: DismissalBody,
        client: ClientHeader = "script",
    ) -> dict[str, str | int]:
        cleared = clear_dismissal(user.state, body.anchor_id, body.kind, body.id, client)
        return {"anchor_id": body.anchor_id, "kind": body.kind, "id": body.id, "cleared": cleared}

    @app.post("/api/dismissals/clear-all", **answers(models.Cleared, 422))
    def clear_all_dismissals(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser, body: DismissalsBody, client: ClientHeader = "script"
    ) -> dict[str, int]:
        return {"cleared": clear_dismissals(user.state, body.anchor_id, client)}

    @app.get("/api/assets/{asset_id}/faces", include_in_schema=False)
    def get_asset_faces(user: CurrentUser, asset_id: str) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            result = user.workbench.asset_faces(asset_id)
        except UnknownIdError as error:
            raise _not_found(error) from error
        return {
            "asset_id": result.asset_id,
            "photo_date": result.photo_date.isoformat(),
            "edited": result.edit is not None,
            "edits_key": "" if result.edit is None else result.edit.key,
            "faces": [_asset_face_json(face, result.edit) for face in result.faces],
        }

    @app.get("/img/face/{face_id}", include_in_schema=False)
    def face_image(request: Request, user: CurrentUser, face_id: str, s: int = 160) -> Response:  # pyright: ignore[reportUnusedFunction]
        if s not in FACE_SIZES:
            raise HTTPException(status_code=422, detail="s must be 160 or 320")
        try:
            face = user.workbench.face(face_id)
        except UnknownIdError as error:
            raise _not_found(error) from error
        plan = plan_crop((face.image_width, face.image_height), face.edit)
        # The URL names the face and size, so the plan alone tells one crop of it from another.
        etag = f'"{plan.key}"'
        headers = {"Cache-Control": FACE_CACHE_CONTROL, "ETag": etag}
        if etag in (tag.strip() for tag in request.headers.get("if-none-match", "").split(",")):
            return Response(status_code=304, headers=headers)
        cache = face_cache()
        key = f"{face.id}-{plan.key}-{s}.jpg"
        cached = cache.get(key)
        if cached is not None:
            return Response(cached, media_type="image/jpeg", headers=headers)
        client = user.immich_client()
        try:
            check_image_size(face.id, face.image_width, face.image_height)
            preview = client.asset_image(face.asset_id, "preview", edited=plan.edited)
            crop = crop_face(
                preview.content, face.box, (face.image_width, face.image_height), s, face.id, plan.transpose
            )
        except ImmichError as error:
            raise HTTPException(status_code=502, detail=str(error)) from error
        except (OSError, ValueError) as error:
            raise HTTPException(
                status_code=502, detail=f"Immich sent an image that cannot be cropped: {error}"
            ) from error
        finally:
            client.close()
        cache.put(key, crop)
        return Response(crop, media_type="image/jpeg", headers=headers)

    @app.get("/img/asset/{asset_id}", include_in_schema=False)
    def asset_image(  # pyright: ignore[reportUnusedFunction]
        user: CurrentUser,
        asset_id: str,
        size: Literal["preview", "fullsize"] = "preview",
        edited: bool = False,
    ) -> Response:
        """Proxy a face store asset, an image in the orientation queue or in a duplicate pair, and no other asset.

        So the browser cannot make the server fetch an arbitrary asset.
        """
        try:
            in_store = user.workbench.has_asset(asset_id)
        except NotReady:
            if not user.duplicates.has_asset(asset_id) and not user.queued_image(asset_id):
                raise
        else:
            if not in_store and not user.duplicates.has_asset(asset_id) and not user.queued_image(asset_id):
                raise HTTPException(
                    status_code=404,
                    detail=f"{asset_id} is not in the face store, the orientation queue, or a duplicate pair",
                )
        cache_control = user.asset_cache_control(asset_id)
        client = user.immich_client()
        proxy = _AssetProxy(client, client.stream_asset_image(asset_id, size, edited))
        try:
            content_type = proxy.open()
            if content_type.split(";")[0].strip().lower() not in DISPLAYABLE_TYPES:
                raise ImmichError(f"Immich returned {content_type}, which the tool does not display")
        except (ImmichError, ValueError) as error:
            proxy.close()
            raise HTTPException(status_code=502, detail=str(error)) from error
        except BaseException:
            proxy.close()
            raise
        return _ClosingStreamingResponse(
            proxy, proxy.chunks(), media_type=content_type, headers={"Cache-Control": cache_control}
        )

    static_dir = deps.env.static_dir
    if static_dir.is_dir():
        index = static_dir / "index.html"

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str) -> Response:  # pyright: ignore[reportUnusedFunction]
            candidate = (static_dir / path).resolve()
            if path and candidate.is_file() and candidate.is_relative_to(static_dir.resolve()):
                return FileResponse(candidate)
            return FileResponse(index)

        assets = static_dir / "assets"
        if assets.is_dir():
            app.mount("/assets", StaticFiles(directory=assets), name="assets")

    return app


def _face_json(face: FaceRow) -> dict[str, Any]:
    return {
        "id": face.id,
        "asset_id": face.asset_id,
        "box": _box_json(face.box),
        "image_width": face.image_width,
        "image_height": face.image_height,
        "photo_date": face.photo_date.isoformat(),
    }


def _outlier_json(each: OutlierFace) -> dict[str, Any]:
    other = each.other
    return {
        **_face_json(each.face),
        "own_distance": each.own_distance,
        "closest_own_face_id": None if each.closest_own_face is None else each.closest_own_face.id,
        "confirmed": each.confirmed,
        "other": None
        if other is None
        else {
            "person_id": other.person_id,
            "name": other.name,
            "is_hidden": other.is_hidden,
            "face_id": other.face.id,
            "distance": other.distance,
            "typical_distance": other.typical_distance,
        },
    }


def _person_json(person: PersonRow) -> dict[str, Any]:
    return {
        "id": person.id,
        "name": person.name,
        "is_hidden": person.is_hidden,
        "face_count": person.face_count,
        "thumbnail_face_id": person.thumbnail_face_id,
    }


def default_app_dependencies(env: Environment, client_factory: ClientFactory = _default_client) -> Dependencies:
    """Wire the production dependencies.

    The face source reads Postgres for the API key's owner, so it needs the database URL and an API key. Without them
    the workbench stays unconfigured and says which is missing. The owner is looked up when the load runs. An
    Immich that is down at startup therefore delays the load and never leaves the workbench unconfigured.
    """
    lookup = None
    if env.immich_url is not None and env.api_key is not None:
        lookup = owner_resolver(env.immich_url, env.api_key, client_factory)
    owner = KeyOwner(env.config_dir, env.api_key, lookup)
    reads = _database_reads(env, owner)
    return Dependencies(
        env=env,
        settings=SettingsStore(env.config_dir),
        client_factory=client_factory,
        workbench=Workbench(None, unconfigured_reason=_unconfigured_reason(env))
        if reads is None
        else Workbench(reads[0]),
        orientation_reads=None if reads is None else reads[1],
        clip_reads=None if reads is None else reads[2],
        key_owner=owner,
    )


def _unconfigured_reason(env: Environment) -> str:
    """Why the owner-scoped reads cannot run, naming a missing Immich URL before a missing key."""
    if env.database_url is None:
        return NO_DATABASE_URL
    if env.immich_url is None:
        return NO_IMMICH_URL
    if env.api_key is None:
        return NO_OWNER_KEY
    return "The Orientation tab's database reads are not configured"


def _database_reads(env: Environment, owner: KeyOwner) -> tuple[PostgresSource, SuspectReads, ClipReads] | None:
    """The face store's source, the Orientation tab's reads, and the CLIP scan's, sharing one `KeyOwner`.

    It answers None while unconfigured.
    """
    if env.database_url is None or env.immich_url is None or env.api_key is None:
        return None
    source = PostgresSource(env.database_url, owner.resolve)
    return (
        source,
        PostgresSuspectReads(env.database_url, owner.resolve),
        PostgresClipReads(env.database_url, owner.resolve),
    )
