"""The Immich client surface the app uses, and one read with a client that is closed after it."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from typing import Any, Protocol

from immich_merge.config import Environment
from immich_merge.face_settings import SettingsClient
from immich_merge.immich_client import BulkIdResult, ImageBytes, ImmichError, KeyInfo, Login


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

    def login(self, email: str, password: str) -> Login:
        """Open an Immich session with a user's email and password."""
        ...

    def logout(self, token: str) -> None:
        """End an Immich session."""
        ...

    def api_key_info(self) -> KeyInfo:
        """Return the key's permissions."""
        ...

    def api_keys(self, token: str) -> list[KeyInfo]:
        """Return the signed-in user's API keys."""
        ...

    def update_api_key(self, token: str, key_id: str, permissions: list[str]) -> None:
        """Replace the permissions of a signed-in user's API key."""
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


def read_and_close[T](client: ImmichApi, read: Callable[[ImmichApi], T]) -> T:
    """One read with `client`, closing it after. An `ImmichError` is the caller's to map."""
    try:
        return read(client)
    finally:
        client.close()


def with_client[T](
    env: Environment, client_factory: ClientFactory, key: str | None, read: Callable[[ImmichApi], T]
) -> T:
    """One read with a client for `key` that is closed after it, raising `ImmichError` where `IMMICH_URL` is unset."""
    if env.immich_url is None:
        raise ImmichError("IMMICH_URL is not set")
    return read_and_close(client_factory(env.immich_url, key), read)


def key_info(client: ImmichApi) -> KeyInfo:
    """The key's own info, read with `client`."""
    return client.api_key_info()


def server_version(env: Environment, client_factory: ClientFactory) -> str:
    """The Immich version read now with the main key, raising `ImmichError` where it cannot be read."""
    return with_client(env, client_factory, env.api_key, lambda client: client.server_version())


def server_version_or_none(env: Environment, client_factory: ClientFactory) -> str | None:
    """The Immich version read now with the main key, or None when it cannot be read."""
    if env.immich_url is None:
        return None
    return with_client(env, client_factory, env.api_key, lambda client: client.server_version_or_none())
