"""The only module that knows Immich REST routes."""

import json
import uuid
from collections.abc import Callable, Generator, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from typing import Any, cast

import httpx
import numpy as np
from numpy.typing import NDArray

from immich_merge.config import clean_url

# Reads answer quickly, while a merge or a face reassignment can run for minutes inside Immich.
READ_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
WRITE_TIMEOUT = httpx.Timeout(10.0, connect=5.0, read=300.0)
ML_ENCODE_TIMEOUT = httpx.Timeout(10.0, connect=5.0, read=120.0)
"""A first encode can load or download the model, which takes far longer than a read."""
DROPPED_CONNECTION = (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)
"""A connection dropped under a request, unlike a refused connection or a timeout."""
IMMICH_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=2.0)
"""Immich's server closes a connection idle for 5 seconds by default, so the pool drops one well before."""
ML_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=1.0)
"""The machine-learning service closes a connection idle for 2 seconds by default, so the pool drops one before."""
IMAGE_SIZES = ("thumbnail", "preview", "fullsize")
# Immich takes a smart search size of 1 to 1000.
SMART_SEARCH_MAX = 1000
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
MAX_REDIRECTS = 3


class ImmichError(Exception):
    """A readable failure talking to Immich; status is the HTTP status when Immich answered."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status

    @property
    def refused(self) -> bool:
        """Whether Immich refused the call with a 4xx; any other failure may follow a write that landed."""
        return self.status is not None and 400 <= self.status < 500


class MachineLearningError(Exception):
    """A failure talking to Immich's machine-learning service."""


class MachineLearningAssetError(MachineLearningError):
    """The service refused one image with a 4xx answer, so the caller skips that asset and goes on."""


class MachineLearningServiceError(MachineLearningError):
    """The service failed: a 5xx, no connection, a timeout, or an answer that is no embedding. A scan ends."""


def has_permission(permissions: list[str] | None, permission: str) -> bool:
    """Whether a key's permission list grants one permission; a full-access key reads ["all"]."""
    return permissions is not None and ("all" in permissions or permission in permissions)


@dataclass(frozen=True)
class KeyInfo:
    """Permissions of an API key; permissions is None when Immich does not report them."""

    permissions: list[str] | None = field(default=None)
    id: str | None = None


@dataclass(frozen=True)
class Login:
    """A new Immich session and the user who owns it."""

    token: str = field(repr=False)
    name: str
    is_admin: bool


@dataclass(frozen=True)
class BulkIdResult:
    """One entry of a merge answer: the person id, whether it merged, and Immich's error word when it did not."""

    id: str
    success: bool
    error: str | None = None


@dataclass(frozen=True)
class ImageBytes:
    """A fetched image and its content type."""

    content: bytes
    content_type: str


def check_uuid(value: str, what: str) -> str:
    """Return the canonical lowercase form of a UUID, or refuse the value."""
    try:
        parsed = str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError) as error:
        raise ValueError(f"{what} is not a UUID") from error
    if parsed != value.lower():
        raise ValueError(f"{what} is not a UUID")
    return parsed


def retry_dropped(send: Callable[[], httpx.Response]) -> httpx.Response:
    """Send an idempotent request, once more where its connection dropped, as a server closing a pooled one does."""
    try:
        return send()
    except DROPPED_CONNECTION:
        return send()


class ImmichClient:
    """Thin Immich client; every route the tool calls is named here and nowhere else."""

    def __init__(self, base_url: str, api_key: str | None, transport: httpx.BaseTransport | None = None) -> None:
        headers = {"Accept": "application/json"}
        if api_key:
            headers["x-api-key"] = api_key
        self._http = httpx.Client(
            base_url=base_url, headers=headers, timeout=READ_TIMEOUT, limits=IMMICH_LIMITS, transport=transport
        )

    def close(self) -> None:
        """Release the connection pool."""
        self._http.close()

    def _send(
        self,
        method: str,
        path: str,
        body: object = None,
        timeout: httpx.Timeout = READ_TIMEOUT,
        expected: int = 200,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        def send() -> httpx.Response:
            # The httpx library sends no body for json=None.
            return self._http.request(method, path, json=body, timeout=timeout, headers=headers)

        try:
            response = retry_dropped(send) if method == "GET" else send()
        except httpx.HTTPError as error:
            raise ImmichError(f"Immich is unreachable: {type(error).__name__}") from error
        _raise_for_status(response, path, expected=expected)
        return response

    def _request(
        self, method: str, path: str, body: object = None, timeout: httpx.Timeout = READ_TIMEOUT, expected: int = 200
    ) -> Any:
        response = self._send(method, path, body, timeout, expected)
        try:
            return response.json()
        except ValueError as error:
            raise ImmichError(f"Immich returned invalid JSON for {path}") from error

    @contextmanager
    def _open_image(
        self, asset_id: str, size: str, edited: bool = False, retry_send: bool = True
    ) -> Generator[httpx.Response]:
        """Stream an asset image, unedited unless `edited`, following redirects that stay on Immich's own origin."""
        if size not in IMAGE_SIZES:
            raise ValueError(f"size must be one of {', '.join(IMAGE_SIZES)}")
        path = f"/api/assets/{asset_id}/thumbnail"
        origin = self._http.base_url
        request = self._http.build_request(
            "GET", path, params={"size": size, "edited": "true" if edited else "false"}, headers={"Accept": "image/*"}
        )
        for _ in range(MAX_REDIRECTS + 1):
            try:
                send = partial(self._http.send, request, stream=True)
                response = retry_dropped(send) if retry_send else send()
            except httpx.HTTPError as error:
                raise ImmichError(f"Immich is unreachable: {type(error).__name__}") from error
            if response.status_code not in REDIRECT_STATUSES:
                break
            location = response.headers.get("location")
            response.close()
            if not location:
                raise ImmichError(f"Immich redirected {path} without a location")
            target = request.url.join(location)
            if (target.scheme, target.host, target.port) != (origin.scheme, origin.host, origin.port):
                raise ImmichError(f"Immich redirected {path} to another origin, which is refused")
            request = self._http.build_request("GET", target, headers={"Accept": "image/*"})
        else:
            raise ImmichError(f"Immich redirected {path} too many times")
        try:
            _raise_for_status(response, request.url.path, read=True)
            yield response
        finally:
            response.close()

    def asset_image(self, asset_id: str, size: str, edited: bool = False) -> ImageBytes:
        """Fetch an asset image at one size, the edited one when `edited`; only HTTP 200 counts as an image.

        The first fetch retries each send once.
        A dropped read of the image body starts a second fetch, which retries no send.
        An error body is never refetched.
        Without a redirect the two fetches send at most three requests.
        """

        def fetch(retry_send: bool) -> ImageBytes:
            with self._open_image(asset_id, size, edited, retry_send) as response:
                content = response.read()
                return ImageBytes(content, response.headers.get("content-type", "application/octet-stream"))

        try:
            try:
                return fetch(True)
            except DROPPED_CONNECTION:
                return fetch(False)
        except httpx.HTTPError as error:
            raise ImmichError(f"Immich is unreachable: {type(error).__name__}") from error

    @contextmanager
    def stream_asset_image(
        self, asset_id: str, size: str, edited: bool = False
    ) -> Generator[tuple[str, Iterator[bytes]]]:
        """Yield the content type and the body chunks of an asset image, the edited one when `edited`, unheld."""
        with self._open_image(asset_id, size, edited) as response:
            yield response.headers.get("content-type", "application/octet-stream"), response.iter_bytes()

    def merge_people(self, ids: list[str]) -> list[BulkIdResult]:
        """Merge every id after the first into the first; the answer lists each id in input order."""
        result = self._request("POST", "/api/people/merge", {"ids": ids}, WRITE_TIMEOUT)
        if not isinstance(result, list):
            raise ImmichError("Immich returned an unexpected body for /api/people/merge")
        answers: list[BulkIdResult] = []
        for item in cast("list[object]", result):
            if not isinstance(item, dict):
                raise ImmichError("Immich returned an unexpected body for /api/people/merge")
            row = cast("dict[str, Any]", item)
            person, success, error = row.get("id"), row.get("success"), row.get("error")
            if (
                not isinstance(person, str)
                or not isinstance(success, bool)
                or not (error is None or isinstance(error, str))
            ):
                raise ImmichError("Immich returned an unexpected body for /api/people/merge")
            answers.append(BulkIdResult(person, success, error))
        return answers

    def reassign_face(self, person_id: str, face_id: str) -> dict[str, Any]:
        """Put one face on a person. The path names the person and the body names the face."""
        return self._object("PUT", f"/api/faces/{person_id}", {"id": face_id}, WRITE_TIMEOUT)

    def create_person(self, fields: dict[str, Any]) -> str:
        """Create a person from the given fields and return its new id; it needs person.create, and Immich answers 201.

        The fields are any of name, birthDate, isHidden, isFavorite, and color. A feature face is set by update_person.
        """
        person_id = self._object("POST", "/api/people", fields, WRITE_TIMEOUT, expected=201).get("id")
        if not isinstance(person_id, str):
            raise ImmichError("Immich returned an unexpected body for /api/people")
        return person_id

    def update_person(self, person_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Change the given fields of a person; it needs person.update.

        The fields are any of name, birthDate, isHidden, isFavorite, color, and featureFaceAssetId, an asset id.
        An empty name and a null birthDate clear those fields.
        """
        return self._object("PATCH", f"/api/people/{check_uuid(person_id, 'person id')}", fields, WRITE_TIMEOUT)

    def delete_person(self, person_id: str) -> None:
        """Delete a person; it needs person.delete and Immich answers 204.

        Its faces stay and become unassigned, which Immich does where no other user holds the person.
        """
        self._send("DELETE", f"/api/people/{check_uuid(person_id, 'person id')}", None, WRITE_TIMEOUT, 204)

    def _object(
        self, method: str, path: str, body: object = None, timeout: httpx.Timeout = READ_TIMEOUT, expected: int = 200
    ) -> dict[str, Any]:
        result = self._request(method, path, body, timeout, expected)
        if not isinstance(result, dict):
            raise ImmichError(f"Immich returned an unexpected body for {path}")
        return cast("dict[str, Any]", result)

    def _list(self, path: str) -> list[dict[str, Any]]:
        """GET a body that must be a list, keeping only its object entries."""
        result = self._request("GET", path)
        if not isinstance(result, list):
            raise ImmichError(f"Immich returned an unexpected body for {path}")
        return [cast("dict[str, Any]", item) for item in cast("list[object]", result) if isinstance(item, dict)]

    def _get(self, path: str) -> dict[str, Any]:
        return self._object("GET", path)

    def server_version(self) -> str:
        """Return the server version as major.minor.patch."""
        body = self._get("/api/server/version")
        return f"{body.get('major')}.{body.get('minor')}.{body.get('patch')}"

    def server_version_or_none(self) -> str | None:
        """Return the server version, or None when it cannot be read. Every write gate reads it this way."""
        try:
            return self.server_version()
        except ImmichError:
            return None

    def my_user(self) -> dict[str, Any]:
        """Return the user that owns the API key."""
        return self._get("/api/users/me")

    def login(self, email: str, password: str) -> Login:
        """Open an Immich session with a user's email and password.

        Immich answers 401 for a wrong email or password, and where password login is turned off.
        It is sent once, and only a 401 passes on Immich's own words.
        """
        path = "/api/auth/login"
        try:
            response = self._http.post(path, json={"email": email, "password": password})
        except httpx.HTTPError as error:
            raise ImmichError(f"Immich is unreachable: {type(error).__name__}") from error
        if response.status_code == 401:
            raise ImmichError(f"Immich refused the sign-in (HTTP 401){_reason(response)}", 401)
        if response.status_code != 201:
            raise ImmichError(f"Immich answered HTTP {response.status_code} for {path}", response.status_code)
        try:
            body: object = response.json()
        except ValueError:
            body = None
        row = cast("dict[str, Any]", body) if isinstance(body, dict) else {}
        token, name = row.get("accessToken"), row.get("name")
        if not isinstance(token, str) or not token:
            raise ImmichError(f"Immich returned an unexpected body for {path}")
        return Login(token, name if isinstance(name, str) else "", row.get("isAdmin") is True)

    def logout(self, token: str) -> None:
        """End the Immich session that `login` opened."""
        self._send("POST", "/api/auth/logout", headers={"Authorization": f"Bearer {token}"})

    def api_key_info(self) -> KeyInfo:
        """Return the key's permissions, or None permissions when the field is absent."""
        return _key_row(self._get("/api/api-keys/me"))

    def api_keys(self, token: str) -> list[KeyInfo]:
        """Return the API keys of the user `token` signed in."""
        path = "/api/api-keys"
        response = self._send("GET", path, headers={"Authorization": f"Bearer {token}"})
        try:
            body: object = response.json()
        except ValueError as error:
            raise ImmichError(f"Immich returned invalid JSON for {path}") from error
        if not isinstance(body, list):
            raise ImmichError(f"Immich returned an unexpected body for {path}")
        return [_key_row(cast("dict[str, Any]", row)) for row in cast("list[object]", body) if isinstance(row, dict)]

    def update_api_key(self, token: str, key_id: str, permissions: list[str]) -> None:
        """Replace the permissions of a key of the user `token` signed in. Immich takes this from no API key."""
        path = f"/api/api-keys/{check_uuid(key_id, 'the API key id')}"
        self._send("PATCH", path, {"permissions": permissions}, headers={"Authorization": f"Bearer {token}"})

    def admin_config(self) -> dict[str, Any]:
        """Return the full admin config; needs adminConfig.read on an admin's key."""
        return self._get("/api/admin/config")

    def admin_config_defaults(self) -> dict[str, Any]:
        """Return the admin config defaults; needs adminConfig.read on an admin's key."""
        return self._get("/api/admin/config/defaults")

    def admin_config_fields(self) -> list[dict[str, Any]]:
        """Return each field's value sources and editability."""
        return self._list("/api/admin/config/fields")

    def update_admin_config(self, config: dict[str, Any]) -> dict[str, Any]:
        """Replace the admin config; Immich takes only the full object."""
        return self._object("PUT", "/api/admin/config", config)

    def my_preferences(self) -> dict[str, Any]:
        """Return the key owner's preferences; needs userPreference.read."""
        return self._get("/api/users/me/preferences")

    def update_my_preferences(self, changes: dict[str, Any]) -> dict[str, Any]:
        """Update the key owner's preferences; every field of the body is optional."""
        return self._object("PUT", "/api/users/me/preferences", changes)

    def queues(self) -> list[dict[str, Any]]:
        """Return each queue's name and statistics; needs queue.read on an admin's key."""
        return self._list("/api/queues")

    def asset_edits(self, asset_id: str) -> list[dict[str, Any]]:
        """Return an asset's edits, each `{id, action, parameters}`, in Immich's sequence order.

        It needs asset.edit.get, and Immich answers it for any asset the key can read, a partner's included.
        """
        path = f"/api/assets/{check_uuid(asset_id, 'asset id')}/edits"
        return _edit_list(self._get(path), path)

    def replace_asset_edits(self, asset_id: str, edits: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Replace an asset's whole edit list in one write and return the list Immich stored, as asset_edits does.

        Each edit is sent as its action and parameters only, in the order given.
        Immich refuses an empty list, so clearing every edit is delete_asset_edits.
        It needs asset.edit.create.
        """
        if not edits:
            raise ValueError("An empty edit list is sent as delete_asset_edits")
        path = f"/api/assets/{check_uuid(asset_id, 'asset id')}/edits"
        body = {"edits": [{"action": edit["action"], "parameters": edit["parameters"]} for edit in edits]}
        return _edit_list(self._object("PUT", path, body, WRITE_TIMEOUT), path)

    def delete_asset_edits(self, asset_id: str) -> None:
        """Remove every edit of an asset; it needs asset.edit.delete, and Immich answers 204."""
        self._send("DELETE", f"/api/assets/{check_uuid(asset_id, 'asset id')}/edits", None, WRITE_TIMEOUT, 204)

    def refresh_faces(self, asset_ids: list[str]) -> None:
        """Queue face detection again for each asset; it needs job.create and Immich answers 204.

        Immich refuses the whole request where the key's owner does not own every asset.
        """
        body = {"assetIds": [check_uuid(asset_id, "asset id") for asset_id in asset_ids], "name": "refresh-faces"}
        self._send("POST", "/api/assets/jobs", body, WRITE_TIMEOUT, 204)

    def smart_search(self, query: str, size: int, search_filter: dict[str, Any] | None = None) -> list[str]:
        """Return the ids of the assets a smart search ranks first, best first, at most `size` of them.

        It sends only the body shape Immich has not deprecated, in one request with no paging.
        It needs asset.read, and Immich answers 400 where smart search or machine learning is off.
        The answer can hold a partner's assets, so a caller confirms each id it keeps.
        """
        if not 1 <= size <= SMART_SEARCH_MAX:
            raise ValueError(f"size must be 1 to {SMART_SEARCH_MAX}")
        # A filter, even an empty one, is what selects the shape Immich has not deprecated.
        body = {"query": query, "size": size, "filter": search_filter or {}}
        path = "/api/search/smart"
        # The query's embedding comes from Immich's machine learning service, which can take a while to start.
        result = self._object("POST", path, body, WRITE_TIMEOUT)
        assets = result.get("assets")
        items = cast("dict[str, Any]", assets).get("items") if isinstance(assets, dict) else None
        if not isinstance(items, list):
            raise ImmichError(f"Immich returned an unexpected body for {path}")
        ids: list[str] = []
        for item in cast("list[object]", items):
            asset_id = cast("dict[str, Any]", item).get("id") if isinstance(item, dict) else None
            if not isinstance(asset_id, str):
                raise ImmichError(f"Immich returned an unexpected body for {path}")
            ids.append(asset_id)
        return ids


class MachineLearningClient:
    """The machine-learning service's two routes, bound to its URL, sending no credential since it checks none."""

    def __init__(self, base_url: str, transport: httpx.BaseTransport | None = None) -> None:
        try:
            self._http = httpx.Client(base_url=base_url, timeout=READ_TIMEOUT, limits=ML_LIMITS, transport=transport)
        except httpx.InvalidURL as error:
            raise MachineLearningServiceError(f"The service URL {base_url!r} is not a valid URL") from error

    def close(self) -> None:
        """Release the connection pool."""
        self._http.close()

    def ping(self) -> None:
        """Check that the service answers `pong`, within the read timeout."""
        try:
            response = self._http.get("/ping")
        except httpx.HTTPError as error:
            raise MachineLearningServiceError(f"The service is unreachable: {type(error).__name__}") from error
        if response.status_code != 200 or response.text.strip().strip('"') != "pong":
            raise MachineLearningServiceError(f"The service answered HTTP {response.status_code} to its ping")

    def encode(self, image_bytes: bytes, model_name: str) -> NDArray[np.float32]:
        """Encode one image with the CLIP visual model and return its embedding as a float32 vector.

        A 4xx answer raises `MachineLearningAssetError`. Any other failure raises `MachineLearningServiceError`.
        A dropped connection is retried once, since the service may close a pooled connection as it is reused.
        The embedding's dimension is the caller's to check.
        """
        entries = json.dumps({"clip": {"visual": {"modelName": model_name}}})
        try:
            response = retry_dropped(lambda: self._predict(entries, image_bytes))
        except httpx.HTTPError as error:
            raise MachineLearningServiceError(f"The service is unreachable: {type(error).__name__}") from error
        if 400 <= response.status_code < 500:
            raise MachineLearningAssetError(f"The service refused the image with HTTP {response.status_code}")
        if response.status_code != 200:
            raise MachineLearningServiceError(f"The service answered HTTP {response.status_code}")
        return _parse_embedding(response)

    def _predict(self, entries: str, image_bytes: bytes) -> httpx.Response:
        return self._http.post(
            "/predict",
            data={"entries": entries},
            files={"image": ("image", image_bytes, "application/octet-stream")},
            timeout=ML_ENCODE_TIMEOUT,
        )


def _parse_embedding(response: httpx.Response) -> NDArray[np.float32]:
    """The `clip` field of a predict answer, a string holding a JSON array, as a vector of numbers."""
    try:
        body = response.json()
        raw = cast("dict[str, Any]", body)["clip"]
        values = json.loads(raw)
    except (ValueError, KeyError, TypeError) as error:
        raise MachineLearningServiceError("The service's answer holds no parseable embedding") from error
    if (
        not isinstance(values, list)
        or not values
        or not all(isinstance(item, (int, float)) for item in cast("list[object]", values))
    ):
        raise MachineLearningServiceError("The service's answer is not a non-empty array of numbers")
    return np.asarray(cast("list[float]", values), dtype=np.float32)


def choose_ml_url(
    configured: Sequence[str], override: str | None = None, transport: httpx.BaseTransport | None = None
) -> str:
    """The service URL a scan uses, trailing slashes removed.

    A non-blank override is the only candidate. Otherwise the configured URLs are tried in order and the first
    whose ping answers wins. The error names every URL tried with its own reason.
    """
    forced = clean_url(override)
    candidates = [forced] if forced else [url for url in map(clean_url, configured) if url]
    if not candidates:
        raise MachineLearningServiceError("No machine-learning service URL is configured")
    failures: list[str] = []
    for url in candidates:
        try:
            client = MachineLearningClient(url, transport)
        except MachineLearningError:
            failures.append(f"{url} (not a valid URL)")
            continue
        try:
            client.ping()
        except MachineLearningError as error:
            failures.append(f"{url} ({error})")
            continue
        finally:
            client.close()
        return url
    raise MachineLearningServiceError(f"No machine-learning service answered at: {', '.join(failures)}")


def _key_row(row: dict[str, Any]) -> KeyInfo:
    key_id, raw = row.get("id"), row.get("permissions")
    permissions = [str(item) for item in cast("list[object]", raw)] if isinstance(raw, list) else None
    return KeyInfo(permissions, key_id if isinstance(key_id, str) else None)


def _edit_list(body: dict[str, Any], path: str) -> list[dict[str, Any]]:
    """The edits of an edits route answer, in the order Immich gave them, or the unexpected-body error."""
    raw = body.get("edits")
    if not isinstance(raw, list):
        raise ImmichError(f"Immich returned an unexpected body for {path}")
    edits: list[dict[str, Any]] = []
    for item in cast("list[object]", raw):
        if not isinstance(item, dict):
            raise ImmichError(f"Immich returned an unexpected body for {path}")
        edit = cast("dict[str, Any]", item)
        edit_id, action, parameters = edit.get("id"), edit.get("action"), edit.get("parameters")
        if not isinstance(edit_id, str) or not isinstance(action, str) or not isinstance(parameters, dict):
            raise ImmichError(f"Immich returned an unexpected body for {path}")
        edits.append({"id": edit_id, "action": action, "parameters": cast("dict[str, Any]", parameters)})
    return edits


def _raise_for_status(response: httpx.Response, path: str, *, read: bool = False, expected: int = 200) -> None:
    """Raise the readable error for any status but the expected one; a streamed body is read first for its reason."""
    if response.status_code == expected:
        return
    if read:
        try:
            response.read()
        except httpx.HTTPError as error:
            raise ImmichError(f"Immich is unreachable: {type(error).__name__}") from error
    if response.status_code == 401:
        raise ImmichError("Immich rejected the API key (HTTP 401)", 401)
    if response.status_code == 403:
        # A 403 names the missing permission or the admin requirement, which the user needs to fix the key.
        raise ImmichError(f"Immich refused {path} for this API key (HTTP 403){_reason(response)}", 403)
    raise ImmichError(
        f"Immich answered HTTP {response.status_code} for {path}{_reason(response)}", response.status_code
    )


def _reason(response: httpx.Response) -> str:
    """Immich's own error message, which names a locked field or a config file in use."""
    try:
        body = response.json()
    except ValueError:
        return ""
    if isinstance(body, dict):
        message = cast("dict[str, Any]", body).get("message")
        if isinstance(message, str) and message:
            return f": {message[:300]}"
        if isinstance(message, list) and message:
            return f": {'; '.join(str(item) for item in cast('list[object]', message))[:300]}"
    return ""
