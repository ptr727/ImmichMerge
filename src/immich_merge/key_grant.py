"""Add permissions to the configured API key, through a sign-in of the account that owns it.

Immich lets an API key grant only what it holds itself.
It lets a signed-in user set any permission on their own key.
So the grant takes that user's email and password, used once.
It only ever adds: what the key holds is read in the same session, right before the write.
"""

import threading

from fastapi import HTTPException

from immich_merge.config import Environment
from immich_merge.immich_api import ClientFactory, ImmichApi, key_info, with_client
from immich_merge.immich_client import ImmichError, KeyInfo, has_permission
from immich_merge.pipeline import PERMISSION_GROUPS
from immich_merge.sign_in import Credentials, immich_session, read_credentials

GRANTABLE = frozenset(name for group in PERMISSION_GROUPS for name in group[2])
"""The permissions the tool uses, which are all a grant may add."""
UNFIT = "Granting permissions takes an email address, a password, and a list of permissions"
UNUSED = "Choose at least one permission, each one the tool uses"
NOT_OWNER = (
    "The signed-in account does not own this tool's API key, so nothing was changed."
    " Sign in with the account that created the key."
)

# Two grants at once would each write the union with what it read, and the later one would drop the earlier one's.
_granting = threading.Lock()


class GrantRequest(Credentials):
    """The key owner's email and password, and the permissions to add."""

    permissions: list[str]


def grant(env: Environment, client_factory: ClientFactory, body: object) -> list[str]:
    """Add the request's permissions to the configured key, and return what it holds then."""
    request = read_credentials(body, GrantRequest, UNFIT)
    chosen = list(dict.fromkeys(request.permissions))
    if not chosen or not GRANTABLE.issuperset(chosen):
        raise HTTPException(status_code=422, detail=UNUSED)
    key_id = _key_id(env, client_factory)
    with immich_session(env, client_factory, request, "permission grant") as (client, login), _granting:
        held = _owned_permissions(client, login.token, key_id)
        added = [name for name in chosen if not has_permission(held, name)]
        if not added:
            return held
        failure: ImmichError | None = None
        try:
            client.update_api_key(login.token, key_id, [*held, *added])
        except ImmichError as error:
            if error.refused:
                raise HTTPException(status_code=502, detail=str(error)) from error
            # No answer, or a server error, can follow a change that was made, so the key is read either way.
            failure = error
        return _confirmed(env, client_factory, chosen, failure)


def _read_key(env: Environment, client_factory: ClientFactory) -> KeyInfo:
    return with_client(env, client_factory, env.api_key, key_info)


def _key_id(env: Environment, client_factory: ClientFactory) -> str:
    """The configured key's id, read before any password is sent on."""
    if env.api_key is None:
        raise HTTPException(status_code=502, detail="No API key is configured")
    try:
        info = _read_key(env, client_factory)
    except ImmichError as error:
        raise HTTPException(status_code=502, detail=f"The API key could not be read: {error}") from error
    if info.id is None or info.permissions is None:
        raise HTTPException(status_code=502, detail="Immich did not report this API key's permissions")
    return info.id


def _owned_permissions(client: ImmichApi, token: str, key_id: str) -> list[str]:
    """What the key holds, from the signed-in user's own keys, which shows that the key is theirs."""
    try:
        keys = client.api_keys(token)
    except ImmichError as error:
        detail = f"The account's API keys could not be read, so nothing was changed: {error}"
        raise HTTPException(status_code=502, detail=detail) from error
    owned = next((key for key in keys if key.id == key_id), None)
    if owned is None:
        raise HTTPException(status_code=403, detail=NOT_OWNER)
    if owned.permissions is None:
        detail = "Immich did not report this API key's permissions, so nothing was changed"
        raise HTTPException(status_code=502, detail=detail)
    return owned.permissions


def _confirmed(
    env: Environment, client_factory: ClientFactory, chosen: list[str], failure: ImmichError | None
) -> list[str]:
    """The key's permissions read again after a write, raising where they cannot show that it took."""
    try:
        held = _read_key(env, client_factory).permissions
        unread = "Immich did not report the key's permissions"
    except ImmichError as error:
        held, unread = None, str(error)
    if held is None:
        detail = f"The change was sent to Immich and could not be confirmed: {unread}"
        raise HTTPException(status_code=502, detail=detail)
    missing = [name for name in chosen if not has_permission(held, name)]
    if missing:
        said = "Immich accepted the change" if failure is None else str(failure)
        detail = f"{said}, but the key does not hold: {', '.join(missing)}"
        raise HTTPException(status_code=502, detail=detail)
    return held
