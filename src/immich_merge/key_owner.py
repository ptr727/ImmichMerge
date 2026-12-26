"""The user of the configured API key, who owns that key's rows in `state.db`."""

import hashlib
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from immich_merge import state
from immich_merge.immich_client import ImmichError, check_uuid
from immich_merge.postgres_source import OwnerLookupError

KEY_CANNOT_READ_USER = (
    "The API key cannot read its user, so the owner of the faces is unknown (the key needs user.read)"
)


class UserClient(Protocol):
    """The Immich calls the lookup makes."""

    def my_user(self) -> dict[str, Any]:
        """The user the key belongs to."""
        ...

    def close(self) -> None:
        """Release resources."""
        ...


class KeyOwner:
    """The configured key's user, looked up once per process and remembered in `state.db`.

    With no key it has no user, and its rows are the unclaimed ones.
    """

    def __init__(
        self, config_dir: Path | None = None, key: str | None = None, lookup: Callable[[], str] | None = None
    ) -> None:
        self._stored = (
            None if config_dir is None or key is None else (config_dir, hashlib.sha256(key.encode()).hexdigest())
        )
        self._lookup = lookup
        self._resolved: str | None = None
        self._remembered: str | None = None
        self._resolving = threading.Lock()
        self._remembering = threading.Lock()

    def resolve(self) -> str:
        """The owner id, from Immich on the first success, which also gives that user every unclaimed row."""
        with self._resolving:
            if self._resolved is None:
                if self._stored is None or self._lookup is None:
                    raise OwnerLookupError("No Immich URL or API key is configured", retryable=False)
                try:
                    owner = check_uuid(self._lookup(), "the owner id")
                except ValueError as error:
                    raise OwnerLookupError(f"{KEY_CANNOT_READ_USER}: {error}", retryable=False) from error
                try:
                    state.claim_rows(*self._stored, owner)
                except (sqlite3.Error, OSError) as error:
                    raise OwnerLookupError(
                        f"The stored rows could not be given to the API key's user: {error}", retryable=True
                    ) from error
                self._resolved = owner
            return self._resolved

    def known(self) -> str:
        """The owner id as far as it is known without Immich: resolved, else remembered, else `UNCLAIMED`.

        It takes a lock of its own, since `resolve` holds the other one while it waits for Immich.
        """
        if self._resolved is not None:
            return self._resolved
        with self._remembering:
            if self._remembered is None:
                found = None if self._stored is None else state.remembered_owner(*self._stored)
                self._remembered = state.UNCLAIMED if found is None else found
            return self._remembered


def owner_resolver(url: str, key: str, client_factory: Callable[[str, str | None], UserClient]) -> Callable[[], str]:
    """A resolver for the key's user id, classifying each failure as one a later attempt may fix or not.

    An unreachable Immich (no status), a timeout, or a 5xx may pass once Immich is up.
    Any answer that names the key, or any other 4xx, will not.
    """

    def resolve() -> str:
        client = client_factory(url, key)
        try:
            owner_id = client.my_user().get("id")
        except ImmichError as error:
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
