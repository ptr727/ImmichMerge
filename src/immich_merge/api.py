"""FastAPI application: health, status, pipeline, workbench, merge, orientation, duplicate and image routes, and UI."""

import asyncio
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, MutableMapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Annotated, Any, Literal, Protocol

import psycopg
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, WithJsonSchema
from starlette.types import ASGIApp, Receive, Scope, Send

from immich_merge import api_models as models
from immich_merge import face_settings, get_version, pipeline
from immich_merge.api_models import EmptyBody, answers
from immich_merge.clip_scan import (
    STOP_JOIN_SECONDS,
    ClipEnvironment,
    ClipReads,
    ClipScan,
    MachineLearningConnect,
    PostgresClipReads,
    connect_machine_learning,
)
from immich_merge.config import MAX_DISTANCE_CAP, Environment, SettingsFileError, SettingsStore
from immich_merge.duplicates import DuplicateEnvironment, Duplicates
from immich_merge.duplicates_api import build_router as build_duplicates_router
from immich_merge.face_settings import Gates, SettingsClient, WriteRefused
from immich_merge.face_store import AssetEdit
from immich_merge.grouping import (
    DEFAULT_GROUPING_CAP,
    DEFAULT_METHOD,
    MAX_GROUPING_CAP,
    GroupingResult,
    GroupingStatus,
    Method,
)
from immich_merge.immich_client import (
    BulkIdResult,
    ImageBytes,
    ImmichClient,
    ImmichError,
    KeyInfo,
    has_permission,
)
from immich_merge.immich_schema import DatabaseStatus, check_database
from immich_merge.media import (
    CACHE_MAX_BYTES,
    ImageCache,
    check_image_size,
    crop_face,
    plan_crop,
    view_box,
)
from immich_merge.merge import MERGE, MergeEnvironment, MergeManager, ProposalReader, RunManager, RunRefused
from immich_merge.moves import MAX_FACES, MOVE, MOVE_UNDO, MoveManager, NewPerson
from immich_merge.orientation import (
    APPLY,
    UNDO,
    Orientation,
    PostgresSuspectReads,
    ReadFailedError,
    RunEnvironment,
    SuspectReads,
    database_failure,
    detection_running,
)
from immich_merge.orientation_api import ClientHeader, build_router
from immich_merge.orientation_schedule import ScanSchedule
from immich_merge.outliers import Order
from immich_merge.postgres_source import OwnerLookupError, PostgresSource
from immich_merge.state import (
    Photo,
    add_confirmations,
    add_dismissal,
    clear_confirmations,
    clear_dismissal,
    clear_dismissals,
    config_changes,
    confirmed_faces,
    dismissed_for,
    list_decisions,
    record_settings_change,
)
from immich_merge.tested_versions import TESTED_HIGHEST, TESTED_LOWEST, format_version, judge, write_refusal
from immich_merge.undo import UNDO as MERGE_UNDO
from immich_merge.undo import UndoManager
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
KEY_CANNOT_READ_USER = (
    "The API key cannot read its user, so the owner of the faces is unknown (the key needs user.read)"
)
FACE_MODEL_PATH = ("machineLearning", "facialRecognition", "modelName")
FACE_SIZES = (160, 320)
# Only raster types a browser displays safely are relayed, so a proxied image can never carry script.
DISPLAYABLE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/avif", "image/gif")
FACE_CACHE_CONTROL = "no-cache"
"""A face crop changes when its asset is edited in Immich, so a browser revalidates it against its ETag."""
ASSET_CACHE_CONTROL = "private, max-age=86400"
# An asset whose Orientation tab change Immich has not yet redrawn is revalidated, so the old preview is not kept.
ASSET_REVALIDATE = "no-cache"


class ImmichApi(SettingsClient, Protocol):
    """The client surface the app uses."""

    def server_version(self) -> str:
        """Return the server version."""
        ...

    def server_version_or_none(self) -> str | None:
        """Return the server version, or None when it cannot be read."""
        ...

    def my_user(self) -> dict[str, Any]:
        """Return the user that owns the API key."""
        ...

    def api_key_info(self) -> KeyInfo:
        """Return the key's permissions."""
        ...

    def merge_people(self, ids: list[str]) -> list[BulkIdResult]:
        """Merge every id after the first into the first."""
        ...

    def reassign_face(self, person_id: str, face_id: str) -> dict[str, Any]:
        """Put one face on a person."""
        ...

    def create_person(self, fields: dict[str, Any]) -> str:
        """Create a person and return its id."""
        ...

    def update_person(self, person_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Change fields of a person."""
        ...

    def delete_person(self, person_id: str) -> None:
        """Delete a person, which leaves its faces unassigned."""
        ...

    def asset_image(self, asset_id: str, size: str, edited: bool = False) -> ImageBytes:
        """Fetch an asset image, the edited one when `edited`."""
        ...

    def stream_asset_image(
        self, asset_id: str, size: str, edited: bool = False
    ) -> AbstractContextManager[tuple[str, Iterator[bytes]]]:
        """Open an asset image as a stream, the edited one when `edited`."""
        ...

    def smart_search(self, query: str, size: int, search_filter: dict[str, Any] | None = None) -> list[str]:
        """The ids of the assets a smart search ranks first."""
        ...

    def asset_edits(self, asset_id: str) -> list[dict[str, Any]]:
        """An asset's edits in Immich's sequence order."""
        ...

    def replace_asset_edits(self, asset_id: str, edits: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Replace an asset's whole edit list."""
        ...

    def delete_asset_edits(self, asset_id: str) -> None:
        """Remove every edit of an asset."""
        ...

    def refresh_faces(self, asset_ids: list[str]) -> None:
        """Queue face detection again for each asset."""
        ...

    def close(self) -> None:
        """Release resources."""
        ...


ClientFactory = Callable[[str, str | None], ImmichApi]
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


def _closing[T](client: ImmichApi, read: Callable[[ImmichApi], T]) -> T:
    """One read with `client`, closing it after. An `ImmichError` is the caller's to map."""
    try:
        return read(client)
    finally:
        client.close()


def _key_status(deps: Dependencies, key: str | None) -> dict[str, Any]:
    result: dict[str, Any] = {"present": key is not None, "permissions": None, "error": None}
    if key is None or deps.env.immich_url is None:
        return result
    try:
        info = _with_client(deps.env, deps.client_factory, key, _key_info)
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
            immich["version"] = _server_version(env, deps.client_factory)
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
            config = _with_client(env, deps.client_factory, env.admin_api_key, lambda client: client.admin_config())
        except ImmichError as error:
            config_error = f"Reading Immich's config failed: {str(error).rstrip('.')}."
            if error.status in (401, 403):
                config_error += f" {pipeline.ADMIN_KEY_HINT}"
        try:
            queues = _with_client(env, deps.client_factory, env.admin_api_key, lambda client: client.queues())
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
        return _with_client(deps.env, deps.client_factory, key, _key_info).permissions, None
    except ImmichError as error:
        return None, f"Reading the {name}'s permissions: {error}"


def _with_client[T](
    env: Environment, client_factory: ClientFactory, key: str | None, read: Callable[[ImmichApi], T]
) -> T:
    """One read with a client for `key` that is closed after it, raising `ImmichError` where `IMMICH_URL` is unset."""
    if env.immich_url is None:
        raise ImmichError("IMMICH_URL is not set")
    return _closing(client_factory(env.immich_url, key), read)


def _key_info(client: ImmichApi) -> KeyInfo:
    """The key's own info, read with `client`."""
    return client.api_key_info()


def _server_version(env: Environment, client_factory: ClientFactory) -> str:
    """The Immich version read now with the main key, raising `ImmichError` where it cannot be read."""
    return _with_client(env, client_factory, env.api_key, lambda client: client.server_version())


def _server_version_or_none(env: Environment, client_factory: ClientFactory) -> str | None:
    """The Immich version read now with the main key, or None when it cannot be read."""
    if env.immich_url is None:
        return None
    return _with_client(env, client_factory, env.api_key, lambda client: client.server_version_or_none())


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
            lambda: _server_version_or_none(deps.env, deps.client_factory), deps.env.allow_untested_version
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
    """A merge request. A model, never a raw body, so a non-JSON content type is refused (version 1 has no login)."""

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
    """A move of faces off a person, to `target_id` or to a new person, one of the two."""

    model_config = ConfigDict(extra="forbid")

    person_id: str = Field(min_length=1)
    face_ids: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1, max_length=MAX_FACES)
    target_id: str | None = None
    new_person: NewPersonBody | None = None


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


class _ScheduledScans:
    """The app's lifespan: the Orientation tab's scheduled scans run while the app serves."""

    def __init__(self, schedule: ScanSchedule, clip: ClipScan, duplicates: Duplicates) -> None:
        self._schedule = schedule
        self._clip = clip
        self._duplicates = duplicates

    async def __aenter__(self) -> None:
        self._schedule.start()

    async def __aexit__(self, *_exc: object) -> None:
        deadline = time.monotonic() + STOP_JOIN_SECONDS
        self._clip.begin_shutdown()
        self._duplicates.begin_shutdown()
        await asyncio.to_thread(self._schedule.stop, STOP_JOIN_SECONDS)
        await asyncio.to_thread(self._clip.join, max(0.0, deadline - time.monotonic()))
        await asyncio.to_thread(self._duplicates.join, max(0.0, deadline - time.monotonic()))


def create_app(deps: Dependencies) -> FastAPI:
    """Build the app around injected dependencies.

    A route described with `answers` is supported for scripts, and `/openapi.json` lists those alone.
    """
    app = FastAPI(title="ImmichMerge", version=str(models.API_VERSION), docs_url=None, redoc_url=None)
    app.add_middleware(_NoSniff)
    workbench = deps.workbench
    cache_holder: list[ImageCache] = []
    cache_lock = threading.Lock()

    def face_cache() -> ImageCache:
        # The cache directory is created on first use, so an app that never serves a crop never writes to it.
        with cache_lock:
            if not cache_holder:
                cache_holder.append(ImageCache(deps.env.cache_dir / "faces", deps.cache_max_bytes))
            return cache_holder[0]

    def immich_client() -> ImmichApi:
        if deps.env.immich_url is None or deps.env.api_key is None:
            raise HTTPException(status_code=502, detail="IMMICH_URL or the API key is not set")
        return deps.client_factory(deps.env.immich_url, deps.env.api_key)

    def key_permissions() -> list[str] | None:
        """The main key's permissions as Immich reports them now."""
        try:
            return _closing(immich_client(), _key_info).permissions
        except ImmichError as error:
            raise RunRefused(502, f"Reading the API key's permissions: {error}") from error

    def tool_settings() -> tuple[bool, int]:
        current = deps.settings.get()
        return current.dry_run, current.merge_chunk_size

    runs = RunManager(deps.env.config_dir, [MERGE, MERGE_UNDO, MOVE, MOVE_UNDO, APPLY, UNDO])
    merge_environment = MergeEnvironment(
        deps.env.config_dir,
        tool_settings,
        key_permissions,
        immich_client,
        lambda: _server_version_or_none(deps.env, deps.client_factory),
        deps.env.allow_untested_version,
    )

    def original_photos(asset_ids: Sequence[str]) -> Mapping[str, Photo]:
        """What identifies each asset's original file, from the reads that are configured with the face store's."""
        if deps.orientation_reads is None:
            return {}
        try:
            with deps.orientation_reads.open() as session:
                return session.photos(asset_ids)
        except ReadFailedError as error:
            raise HTTPException(status_code=502, detail=str(error)) from error

    def face_model() -> str | None:
        """The face model Immich is set to now, None where no admin key is set or Immich refuses it the config."""
        try:
            config = admin_config()
        except ImmichError as error:
            if error.refused:
                return None
            raise HTTPException(status_code=502, detail=f"Reading Immich's face model: {error}") from error
        model = None if config is None else face_settings.lookup(config, FACE_MODEL_PATH)
        return model if isinstance(model, str) else None

    proposals = ProposalReader(workbench, original_photos, face_model, lambda: deps.settings.get().default_distance_cap)
    merges = MergeManager(workbench, merge_environment, runs, proposals)
    undos = UndoManager(workbench, merge_environment, runs)
    moves = MoveManager(workbench, merge_environment, runs, proposals)

    def queue_status() -> list[dict[str, Any]] | None:
        """Immich's queue status, None where the admin key is not set or cannot read queues."""
        if deps.env.immich_url is None or deps.env.admin_api_key is None:
            return None
        try:
            return _with_client(deps.env, deps.client_factory, deps.env.admin_api_key, lambda client: client.queues())
        except ImmichError:
            return None

    def face_detection_running() -> bool | None:
        """Whether the queue status shows face detection running, None where the admin key cannot read queues."""
        queues = queue_status()
        return None if queues is None else detection_running(queues)

    def require_store() -> None:
        """Raise `NotReady` while the face store is not ready, as every workbench route answers 503 then."""
        current = workbench.status()
        if current.state != "ready":
            raise NotReady(current.state, current.error)

    def store_reread() -> None:
        """Read the store's assignments after an apply or undo run, as a merge chunk does, where the store is ready."""
        try:
            require_store()
            workbench.refresh()
        except NotReady:
            return

    queue = (
        None
        if deps.orientation_reads is None
        else Orientation(
            deps.env.config_dir,
            deps.orientation_reads,
            immich_client,
            RunEnvironment(
                runs,
                lambda: deps.settings.get().dry_run,
                key_permissions,
                lambda: _server_version_or_none(deps.env, deps.client_factory),
                deps.env.allow_untested_version,
                face_detection_running,
                store_reread,
                require_store,
            ),
        )
    )

    def orientation() -> Orientation:
        if queue is None:
            raise HTTPException(status_code=503, detail=_unconfigured_reason(deps.env))
        return queue

    def queued_image(asset_id: str) -> bool:
        """The asset proxy's queue rule, which reads state.db and the database, so it answers while the store loads."""
        if queue is None:
            return False
        try:
            return queue.is_queued_image(asset_id)
        except ReadFailedError as error:
            raise HTTPException(status_code=502, detail=str(error)) from error

    def asset_cache_control(asset_id: str) -> str:
        """The proxy's cache header: `no-cache` while the asset's current Orientation tab change awaits its redraw."""
        if queue is not None and queue.needs_revalidation(asset_id):
            return ASSET_REVALIDATE
        return ASSET_CACHE_CONTROL

    def admin_config() -> dict[str, Any] | None:
        """Immich's config with the admin key, None where the key is not set."""
        if deps.env.immich_url is None or deps.env.admin_api_key is None:
            return None
        return _with_client(deps.env, deps.client_factory, deps.env.admin_api_key, lambda client: client.admin_config())

    clip = ClipScan(
        deps.env.config_dir,
        queue,
        None
        if queue is None or deps.clip_reads is None
        else ClipEnvironment(
            deps.clip_reads,
            admin_config,
            deps.machine_learning or connect_machine_learning(deps.env.ml_url),
            immich_client,
            lambda: _server_version(deps.env, deps.client_factory),
        ),
        _unconfigured_reason(deps.env),
    )
    schedule = ScanSchedule(
        deps.env.config_dir,
        deps.env.scan_interval_hours,
        queue,
        _unconfigured_reason(deps.env),
        queue_status,
        clip=clip,
    )

    embeddings = deps.duplicate_reads or deps.clip_reads
    duplicates = Duplicates(
        deps.env.config_dir,
        None
        if deps.orientation_reads is None or embeddings is None
        else DuplicateEnvironment(embeddings, deps.orientation_reads, immich_client),
        _unconfigured_reason(deps.env),
        photos=original_photos,
    )

    app.router.lifespan_context = lambda _app: _ScheduledScans(schedule, clip, duplicates)
    app.include_router(build_router(orientation, schedule, clip))
    app.include_router(build_duplicates_router(duplicates), include_in_schema=False)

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

    def suspects_waiting() -> int | None:
        """The queued photos still to review, None where the Orientation tab's reads cannot count them."""
        if queue is None:
            return None
        try:
            return int(queue.page(None, "pending", "any", 0, 0)["total"])
        except ReadFailedError, psycopg.Error, sqlite3.Error:
            return None

    @app.get("/api/decisions", **answers(models.DecisionsPage, 422))
    def get_decisions(  # pyright: ignore[reportUnusedFunction]
        after: int = Query(0, ge=0, le=2**63 - 1), limit: int = Query(500, ge=1, le=1000)
    ) -> dict[str, Any]:
        found, newest = list_decisions(deps.env.config_dir, after, limit)
        return {"decisions": found, "newest": newest}

    @app.get("/api/pipeline", include_in_schema=False)
    def get_pipeline(work: bool = True) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        """`work=false` leaves out the orientation count, whose cost grows with the queue, for the banner's poll."""
        return build_pipeline(deps, suspects_waiting if work else lambda: None, workbench.status)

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
    def store_status() -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return _status_json(workbench.status())

    @app.post("/api/store/cancel", **answers(models.StoreAnswer, 409, 422))
    def cancel_store_load(_body: EmptyBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return _status_json(workbench.cancel())
        except NotLoading as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.post("/api/refresh", **answers(models.StoreAnswer, 422, 502, 503))
    def refresh(_body: EmptyBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return _status_json(workbench.refresh())

    @app.post("/api/merge", status_code=202, **answers(models.MergeRun, 403, 404, 409, 422, 502, 503))
    def start_merge(body: MergeBody, client: ClientHeader = "script") -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return merges.start(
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
        run_id: str, _body: EmptyBody, client: ClientHeader = "script"
    ) -> dict[str, Any]:
        try:
            return undos.start(run_id, client)
        except RunRefused as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @app.post("/api/face-moves", status_code=202, **answers(models.FaceMoveRun, 403, 404, 409, 422, 502, 503))
    def start_face_move(body: FaceMoveBody, client: ClientHeader = "script") -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return moves.start(
                body.person_id,
                body.face_ids,
                body.target_id,
                None if body.new_person is None else NewPerson(body.new_person.name),
                client,
            )
        except RunRefused as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @app.post(
        "/api/face-moves/{run_id}/undo",
        status_code=202,
        **answers(models.FaceMoveUndoRun, 403, 404, 409, 422, 502, 503),
    )
    def start_face_move_undo(  # pyright: ignore[reportUnusedFunction]
        run_id: str, _body: EmptyBody, client: ClientHeader = "script"
    ) -> dict[str, Any]:
        try:
            return moves.undo(run_id, client)
        except RunRefused as error:
            raise HTTPException(status_code=error.status, detail=error.detail) from error

    @app.get("/api/merge/current", **answers(models.ActiveRun, 404))
    def current_merge() -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        document = runs.current()
        if document is None:
            raise HTTPException(status_code=404, detail="No run is active")
        return document

    @app.get("/api/merge/{run_id}", **answers(models.Run, 404, 422))
    def get_merge_run(run_id: str) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        document = runs.get(run_id)
        if document is None:
            raise HTTPException(status_code=404, detail=f"{run_id} is not a run")
        return document

    @app.post("/api/merge/{run_id}/stop", **answers(models.Run, 404, 422))
    def stop_merge_run(run_id: str, _body: EmptyBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        document = runs.stop(run_id)
        if document is None:
            raise HTTPException(status_code=404, detail=f"{run_id} is not a run")
        return document

    @app.get("/api/merges", **answers(list[models.Run], 422))
    def list_merges(  # pyright: ignore[reportUnusedFunction]
        limit: int = Query(50, ge=1, le=500), kind: str = MERGE.name
    ) -> list[dict[str, Any]]:
        if not runs.knows(kind):
            raise HTTPException(status_code=422, detail=f"{kind} is not a run kind")
        return runs.history(limit, kind)

    @app.get("/api/people", **answers(models.PeoplePage, 422, 503))
    def list_people(  # pyright: ignore[reportUnusedFunction]
        q: str = "",
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
        named: NamedFilter = "all",
        hidden: bool = True,
        min_faces: int = Query(1, ge=1),
        sort: PeopleSort = "name",
    ) -> dict[str, Any]:
        page = workbench.people(q, limit, offset=offset, named=named, hidden=hidden, min_faces=min_faces, sort=sort)
        return {"total": page.total, "people": [_person_json(person) for person in page.people]}

    @app.get("/api/people/{person_id}", **answers(models.Person, 404, 422, 503))
    def get_person(person_id: str) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            return _person_json(workbench.person(person_id))
        except UnknownIdError as error:
            raise _not_found(error) from error

    @app.get("/api/people/{person_id}/faces", **answers(models.PersonFaces, 404, 422, 503))
    def get_person_faces(  # pyright: ignore[reportUnusedFunction]
        person_id: str, near: datetime | None = None, limit: int = Query(100, ge=1, le=1000)
    ) -> dict[str, Any]:
        try:
            result = workbench.person_faces(person_id, near, limit)
        except UnknownIdError as error:
            raise _not_found(error) from error
        return {
            "person_id": result.person_id,
            "total": result.total,
            "faces": [_face_json(face) for face in result.faces],
        }

    @app.get("/api/people/{person_id}/outliers", **answers(models.OutliersAnswer, 404, 422, 502, 503))
    def get_outliers(  # pyright: ignore[reportUnusedFunction]
        person_id: str,
        order: Order = "unlike",
        limit: int = Query(500, ge=1, le=5000),
        confirmed: bool = False,
    ) -> dict[str, Any]:
        stored = confirmed_faces(deps.env.config_dir, person_id)
        try:
            result = workbench.outliers(person_id, order, limit, stored, include_confirmed=confirmed)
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
    def add_confirmation(body: ConfirmationsBody, client: ClientHeader = "script") -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        face_ids = list(dict.fromkeys(body.face_ids))
        try:
            k, shown = workbench.shown_faces(body.person_id, face_ids)
        except NotOnPerson as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        add_confirmations(deps.env.config_dir, body.person_id, proposals.shown(k, shown), client)
        return {"person_id": body.person_id, "face_ids": face_ids}

    @app.post("/api/confirmations/clear", **answers(models.ClearedConfirmations, 422))
    def clear_confirmation(body: ConfirmationsBody, client: ClientHeader = "script") -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        face_ids = list(dict.fromkeys(body.face_ids))
        cleared = clear_confirmations(deps.env.config_dir, body.person_id, face_ids, client)
        return {"person_id": body.person_id, "face_ids": face_ids, "cleared": cleared}

    def _cap(cap: float | None, maximum: float, default: float) -> float:
        """An explicit cap in (0, maximum], else `default`."""
        if cap is not None and not 0 < cap <= maximum:
            raise HTTPException(status_code=422, detail=f"cap must be above 0 and at most {maximum:g}")
        return default if cap is None else cap

    @app.get("/api/candidates", **answers(models.CandidatesAnswer, 404, 422, 502, 503))
    def get_candidates(anchor: str, cap: float | None = None) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        used = _cap(cap, MAX_DISTANCE_CAP, deps.settings.get().default_distance_cap)
        try:
            searched = workbench.search(anchor, used)
        except UnknownIdError as error:
            raise _not_found(error) from error
        result = searched.result
        stored = dismissed_for(deps.env.config_dir, result.anchor_id)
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
    def start_groups(body: GroupingBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return _grouping_status_json(
            workbench.start_grouping(_cap(body.cap, MAX_GROUPING_CAP, DEFAULT_GROUPING_CAP), body.method)
        )

    @app.get("/api/groups/status", **answers(models.GroupingAnswer))
    def groups_status() -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return _grouping_status_json(workbench.grouping_status())

    @app.post("/api/groups/stop", **answers(models.GroupingAnswer, 422))
    def stop_groups(_body: EmptyBody) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return _grouping_status_json(workbench.stop_grouping())

    @app.get("/api/groups", **answers(models.GroupsAnswer, 404, 422, 502, 503))
    def get_groups(  # pyright: ignore[reportUnusedFunction]
        cap: float | None = None, method: Method = DEFAULT_METHOD
    ) -> dict[str, Any]:
        result = workbench.grouping_result(_cap(cap, MAX_GROUPING_CAP, DEFAULT_GROUPING_CAP), method)
        if result is None:
            raise HTTPException(status_code=404, detail="no grouping result for this cap, method, and library state")
        return _grouping_json(result)

    @app.post("/api/dismissals", **answers(models.StoredDismissal, 422, 502, 503))
    def add_dismissals(body: NewDismissalBody, client: ClientHeader = "script") -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        people, faces = ([body.id], []) if body.kind == "person" else ([], [body.id])
        found_by = None if body.found_by is None else body.found_by.model_dump()
        proposed = proposals.read(body.anchor_id, people, faces, found_by).get((body.kind, body.id))
        add_dismissal(deps.env.config_dir, body.anchor_id, body.kind, body.id, client, proposed)
        return {"anchor_id": body.anchor_id, "kind": body.kind, "id": body.id}

    @app.post("/api/dismissals/clear", **answers(models.ClearedDismissal, 422))
    def clear_one_dismissal(  # pyright: ignore[reportUnusedFunction]
        body: DismissalBody, client: ClientHeader = "script"
    ) -> dict[str, str | int]:
        cleared = clear_dismissal(deps.env.config_dir, body.anchor_id, body.kind, body.id, client)
        return {"anchor_id": body.anchor_id, "kind": body.kind, "id": body.id, "cleared": cleared}

    @app.post("/api/dismissals/clear-all", **answers(models.Cleared, 422))
    def clear_all_dismissals(body: DismissalsBody, client: ClientHeader = "script") -> dict[str, int]:  # pyright: ignore[reportUnusedFunction]
        return {"cleared": clear_dismissals(deps.env.config_dir, body.anchor_id, client)}

    @app.get("/api/assets/{asset_id}/faces", include_in_schema=False)
    def get_asset_faces(asset_id: str) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        try:
            result = workbench.asset_faces(asset_id)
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
    def face_image(request: Request, face_id: str, s: int = 160) -> Response:  # pyright: ignore[reportUnusedFunction]
        if s not in FACE_SIZES:
            raise HTTPException(status_code=422, detail="s must be 160 or 320")
        try:
            face = workbench.face(face_id)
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
        client = immich_client()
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
        asset_id: str, size: Literal["preview", "fullsize"] = "preview", edited: bool = False
    ) -> Response:
        """Proxy a face store asset, an image in the orientation queue or in a duplicate pair, and no other asset.

        So the browser cannot make the server fetch an arbitrary asset.
        """
        try:
            in_store = workbench.has_asset(asset_id)
        except NotReady:
            if not duplicates.has_asset(asset_id) and not queued_image(asset_id):
                raise
        else:
            if not in_store and not duplicates.has_asset(asset_id) and not queued_image(asset_id):
                raise HTTPException(
                    status_code=404,
                    detail=f"{asset_id} is not in the face store, the orientation queue, or a duplicate pair",
                )
        cache_control = asset_cache_control(asset_id)
        client = immich_client()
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
    reads = _database_reads(env, client_factory)
    return Dependencies(
        env=env,
        settings=SettingsStore(env.config_dir),
        client_factory=client_factory,
        workbench=Workbench(None, unconfigured_reason=_unconfigured_reason(env))
        if reads is None
        else Workbench(reads[0]),
        orientation_reads=None if reads is None else reads[1],
        clip_reads=None if reads is None else reads[2],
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


def _database_reads(
    env: Environment, client_factory: ClientFactory
) -> tuple[PostgresSource, SuspectReads, ClipReads] | None:
    """The face store's source, the Orientation tab's reads, and the CLIP scan's, sharing one owner lookup.

    It answers None while unconfigured.
    """
    if env.database_url is None or env.immich_url is None or env.api_key is None:
        return None
    owner = _remembered(_owner_resolver(env.immich_url, env.api_key, client_factory))
    source = PostgresSource(env.database_url, owner)
    return source, PostgresSuspectReads(env.database_url, owner), PostgresClipReads(env.database_url, owner)


def _remembered(resolve: Callable[[], str]) -> Callable[[], str]:
    """A resolver that keeps the first owner it finds, so the face store and the Orientation tab look it up once."""
    lock = threading.Lock()
    found: list[str] = []

    def remembered() -> str:
        with lock:
            if not found:
                found.append(resolve())
            return found[0]

    return remembered


def _owner_resolver(url: str, key: str, client_factory: ClientFactory) -> Callable[[], str]:
    """A resolver for the key's user id, classifying each failure as one a later attempt may fix or not."""

    def resolve() -> str:
        client = client_factory(url, key)
        try:
            owner_id = client.my_user().get("id")
        except ImmichError as error:
            # Unreachable (no status), a timeout, or a 5xx may pass once Immich is up.
            # Any answer that names the key, or any other 4xx, will not.
            retryable = error.status is None or error.status >= 500
            if error.status in (401, 403):
                raise OwnerLookupError(f"{KEY_CANNOT_READ_USER}: {error}", retryable=False) from error
            raise OwnerLookupError(
                f"The API key's user could not be looked up: {error}", retryable=retryable
            ) from error
        finally:
            client.close()
        if not isinstance(owner_id, str):
            raise OwnerLookupError(f"{KEY_CANNOT_READ_USER}: the user has no id", retryable=False)
        return owner_id

    return resolve
