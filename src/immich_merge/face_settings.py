"""Face Settings explorer: Immich's face options, what they mean, and the gated batch write."""

import copy
import json
import math
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, cast

from immich_merge.fingerprint import fingerprint
from immich_merge.immich_client import ImmichError, has_permission
from immich_merge.state import record_config_change, set_config_change_outcome

Scope = Literal["admin", "user"]
Kind = Literal["bool", "int", "float", "str"]

# Citations below are to Immich's repository at the v4.0.0-rc.0 tag.
# "s/" stands for server/src/.
# Each statement shown to the user is sourced there.


@dataclass(frozen=True)
class SettingSpec:
    """One setting the explorer covers, with the text shown beside it."""

    key: str
    scope: Scope
    path: tuple[str, ...]
    kind: Kind
    minimum: float | None
    maximum: float | None
    title: str
    meaning: str
    effect: str
    follow_up: str
    destructive_follow_up: bool = False


SPECS: tuple[SettingSpec, ...] = (
    # The isMachineLearningEnabled helper gates isFacialRecognitionEnabled: s/utils/misc.ts:93,98-99.
    # Every detection and recognition handler returns Skipped on it.
    # See s/services/person.service.ts:439,465,582,638.
    # Its schema has no bounds: s/dtos/config.dto.ts:235.
    SettingSpec(
        key="machineLearning.enabled",
        scope="admin",
        path=("machineLearning", "enabled"),
        kind="bool",
        minimum=None,
        maximum=None,
        title="Machine learning",
        meaning="Turns every machine learning feature on or off, face detection and face recognition included.",
        effect="While off, face detection and face recognition jobs are skipped, so new photos get no faces.",
        follow_up=(
            'After turning it back on, run Face Detection "Missing" and then Face Recognition "Missing" '
            "to process the photos added while it was off."
        ),
    ),
    # The same helper reads facialRecognition.enabled, so one flag gates detection and recognition together.
    # See s/utils/misc.ts:98-99.
    # The admin Job Queues page disables both queue cards on it.
    # See web/src/routes/admin/queues/QueuePanel.svelte:56-65.
    SettingSpec(
        key="machineLearning.facialRecognition.enabled",
        scope="admin",
        path=("machineLearning", "facialRecognition", "enabled"),
        kind="bool",
        minimum=None,
        maximum=None,
        title="Facial recognition",
        meaning="Turns face detection and face recognition on or off together.",
        effect="While off, both jobs are skipped. Existing faces and people stay as they are.",
        follow_up=(
            'After turning it back on, run Face Detection "Missing" and then Face Recognition "Missing" '
            "to process the photos added while it was off."
        ),
    ),
    # The model is passed only at detect time: s/services/person.service.ts:479-481.
    # No config update handler reads it, so saving starts nothing.
    # Detection with force true deletes machine learning faces and cleans up people.
    # See s/services/person.service.ts:443-453.
    SettingSpec(
        key="machineLearning.facialRecognition.modelName",
        scope="admin",
        path=("machineLearning", "facialRecognition", "modelName"),
        kind="str",
        minimum=None,
        maximum=None,
        title="Face model",
        meaning="The model that finds faces and computes their embeddings.",
        effect=(
            "Embeddings from different models cannot be compared, so every existing face belongs to the old "
            "model. Saving starts no job."
        ),
        follow_up=(
            'Run Face Detection "Reset", which deletes every machine learning face and the people left '
            "empty, named ones included, then Face Recognition. Rarely wanted."
        ),
        destructive_follow_up=True,
    ),
    # Bounds 0.1 to 1: s/dtos/config.dto.ts:253-271.
    # "Missing" sends force false and takes only assets never processed.
    # See s/repositories/asset-job.repository.ts:430-436.
    # "Refresh" sends force undefined and re-queues every asset keeping faces.
    # See s/services/person.service.ts:443-457.
    # The button mapping is web/src/routes/admin/queues/QueueCard.svelte:156,162,167.
    SettingSpec(
        key="machineLearning.facialRecognition.minScore",
        scope="admin",
        path=("machineLearning", "facialRecognition", "minScore"),
        kind="float",
        minimum=0.1,
        maximum=1.0,
        title="Minimum detection score",
        meaning="How confident the model must be that a region is a face before Immich keeps it.",
        effect="Applies to detection from now on. Existing faces are kept.",
        follow_up=(
            'Face Detection "Missing" applies it to photos never processed. "Refresh" re-detects every '
            'photo and keeps existing faces. "Reset" deletes every machine learning face first.'
        ),
    ),
    # Bounds 0.1 to 2: s/dtos/config.dto.ts:253-271.
    # Recognition with force false takes only faces on no person (s/services/person.service.ts:618-621).
    # Force true takes every machine learning face off its person (:602-605).
    SettingSpec(
        key="machineLearning.facialRecognition.maxDistance",
        scope="admin",
        path=("machineLearning", "facialRecognition", "maxDistance"),
        kind="float",
        minimum=0.1,
        maximum=2.0,
        title="Maximum recognition distance",
        meaning="The largest embedding distance at which two faces are treated as the same person.",
        effect="Applies to faces recognized from now on. Existing people keep their faces.",
        follow_up=(
            'Face Recognition "Missing" applies it to faces on no person. "Reset" takes every face off '
            "its person and clusters again, which can delete people left empty, named ones included."
        ),
    ),
    # Integer, at least 1: s/dtos/config.dto.ts:253-271.
    # A migration copied it into each user's people.minimumFaces.
    # See s/schema/migrations/1784836013770-MinFacePreferenceMigration.ts:3-20.
    SettingSpec(
        key="machineLearning.facialRecognition.minFaces",
        scope="admin",
        path=("machineLearning", "facialRecognition", "minFaces"),
        kind="int",
        minimum=1,
        maximum=None,
        title="Minimum recognized faces",
        meaning="How many similar faces recognition needs before it creates a new person from them.",
        effect=(
            "Applies to faces recognized from now on. Faces short of it stay on no person. It does not decide "
            "which people the People page shows, which the per-user minimum below does."
        ),
        follow_up=(
            'Face Recognition "Missing" applies it to faces on no person. "Reset" takes every face off '
            "its person and clusters again, which can delete people left empty, named ones included."
        ),
    ),
    # Stored and merged by the server but never read there (s/services/user.service.ts:84-93).
    # The web app reads it for the sidebar entry and the command palette.
    # See web/src/lib/components/shared-components/side-bar/UserSidebar.svelte:59 and web/src/lib/commands.ts:103.
    SettingSpec(
        key="people.enabled",
        scope="user",
        path=("people", "enabled"),
        kind="bool",
        minimum=None,
        maximum=None,
        title="People feature (your account)",
        meaning="Shows or hides People in the web app's sidebar and command palette for this account.",
        effect="Changes only what this account's web app shows. Faces and people are untouched.",
        follow_up="None. No job is needed.",
    ),
    # Integer, at least 1: s/dtos/user-preferences.dto.ts:45-53.
    # The People query keeps a person with a name or with at least this many faces, defaulting to 3.
    # See s/repositories/person.repository.ts:154-161 and :425.
    SettingSpec(
        key="people.minimumFaces",
        scope="user",
        path=("people", "minimumFaces"),
        kind="int",
        minimum=1,
        maximum=None,
        title="People page minimum faces (your account)",
        meaning="The fewest faces an unnamed person needs to appear on this account's People page.",
        effect="Changes only which unnamed people the People page lists. Named people always appear.",
        follow_up="None. No job is needed.",
    ),
)

SPEC_BY_KEY: dict[str, SettingSpec] = {spec.key: spec for spec in SPECS}

# The People query's fallback when the preference is unset: s/repositories/person.repository.ts:154-161.
USER_DEFAULTS: dict[str, object] = {"people.enabled": True, "people.minimumFaces": 3}

WATCHED_QUEUES = ("faceDetection", "facialRecognition")


class SettingsClient(Protocol):
    """The Immich calls the explorer makes."""

    def admin_config(self) -> dict[str, Any]: ...
    def admin_config_defaults(self) -> dict[str, Any]: ...
    def admin_config_fields(self) -> list[dict[str, Any]]: ...
    def update_admin_config(self, config: dict[str, Any]) -> dict[str, Any]: ...
    def my_preferences(self) -> dict[str, Any]: ...
    def update_my_preferences(self, changes: dict[str, Any]) -> dict[str, Any]: ...
    def queues(self) -> list[dict[str, Any]]: ...
    def close(self) -> None: ...


class WriteRefused(Exception):  # noqa: N818
    """A write the gates or the input do not allow; status is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


def lookup(document: dict[str, Any], path: tuple[str, ...]) -> object:
    """Return the value at a path, or None where any step is missing."""
    node: object = document
    for part in path:
        if not isinstance(node, dict):
            return None
        node = cast("dict[str, object]", node).get(part)
    return node


def flatten(document: object, prefix: str = "") -> dict[str, object]:
    """Flatten nested objects to dotted keys; lists and scalars are leaves."""
    if not isinstance(document, dict) or (prefix and not document):
        return {prefix: document}
    flat: dict[str, object] = {}
    for key, value in cast("dict[str, object]", document).items():
        flat.update(flatten(value, f"{prefix}.{key}" if prefix else key))
    return flat


def diff(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, object]]:
    """Every dotted key whose value differs between two documents."""
    old, new = flatten(before), flatten(after)
    return [
        {"path": key, "before": old.get(key), "after": new.get(key)}
        for key in sorted(old.keys() | new.keys())
        if old.get(key) != new.get(key)
    ]


def coerce(spec: SettingSpec, value: object) -> object:
    """Validate a requested value against the setting's type and bounds."""
    if spec.kind == "bool":
        if not isinstance(value, bool):
            raise WriteRefused(f"{spec.key} takes true or false", 422)
        return value
    if spec.kind == "str":
        if not isinstance(value, str) or not value.strip():
            raise WriteRefused(f"{spec.key} takes a non-empty name", 422)
        return value.strip()
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise WriteRefused(f"{spec.key} takes a number", 422)
    number = float(value)
    if not math.isfinite(number):
        raise WriteRefused(f"{spec.key} takes a finite number", 422)
    if spec.kind == "int":
        if not number.is_integer():
            raise WriteRefused(f"{spec.key} takes a whole number", 422)
        number = int(number)
    if spec.minimum is not None and number < spec.minimum:
        raise WriteRefused(f"{spec.key} must be at least {spec.minimum:g}", 422)
    if spec.maximum is not None and number > spec.maximum:
        raise WriteRefused(f"{spec.key} must be at most {spec.maximum:g}", 422)
    return number


def with_value(document: dict[str, Any], path: tuple[str, ...], value: object) -> dict[str, Any]:
    """A deep copy of a document with one leaf replaced; refuses a path the document does not hold."""
    changed = copy.deepcopy(document)
    node: dict[str, Any] = changed
    for part in path[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            raise WriteRefused(f"Immich's settings hold no {'.'.join(path)}", 409)
        node = cast("dict[str, Any]", child)
    node[path[-1]] = value
    return changed


@dataclass(frozen=True)
class Gates:
    """The inputs every write gate reads; an error says why a key's permissions could not be read."""

    admin_permissions: list[str] | None
    user_permissions: list[str] | None
    writes_allowed: bool
    admin_error: str | None = None
    user_error: str | None = None
    version_refusal: str | None = None


@dataclass(frozen=True)
class LockState:
    """What says whether Immich accepts a change: each admin field's sources and editability."""

    fields: list[dict[str, Any]] = field(default_factory=lambda: [])
    error: str | None = None


def read_lock_state(client: SettingsClient) -> LockState:
    """Read the field sources, answering an error state where the read fails."""
    try:
        return LockState(fields=client.admin_config_fields())
    except ImmichError as error:
        return LockState(error=f"Reading Immich's setting sources: {error}")


def admin_lock(state: LockState, key: str) -> str | None:
    """Why an admin field cannot be written, or None when nothing locks it."""
    if state.error is not None:
        return "Whether Immich accepts changes to this setting could not be read."
    # A field set by the config file or an environment variable is locked.
    # A PUT changing it is refused: s/utils/config.ts:59-60 and s/services/system-config.service.ts:97-106.
    for each in state.fields:
        if each.get("key") == key:
            if each.get("isEditable") is False:
                return "Set by Immich's config file or an environment variable, so Immich refuses changes."
            return None
    return "Immich did not report this field's source."


def write_block(spec: SettingSpec, gates: Gates, lock: str | None) -> str | None:
    """Why the explorer will not write a setting, or None when every gate holds."""
    if spec.scope == "admin":
        if gates.admin_error is not None:
            return "The admin key's permissions could not be read."
        if not has_permission(gates.admin_permissions, "adminConfig.update"):
            return "The admin key lacks adminConfig.update."
    if spec.scope == "user":
        if gates.user_error is not None:
            return "The API key's permissions could not be read."
        if not has_permission(gates.user_permissions, "userPreference.update"):
            return "The API key lacks userPreference.update."
    if not gates.writes_allowed:
        return "Immich settings writes are turned off in this tool's settings."
    if gates.version_refusal is not None:
        return gates.version_refusal
    return lock


def _source(state: LockState, spec: SettingSpec) -> str:
    if spec.scope == "user":
        return "user preference"
    for each in state.fields:
        if each.get("key") == spec.key:
            sources = each.get("sources")
            if isinstance(sources, list) and sources:
                # Sources are listed lowest priority first, so the last one decides the value.
                last = cast("list[object]", sources)[-1]
                if isinstance(last, dict):
                    return str(cast("dict[str, object]", last).get("source", "unknown"))
    return "unknown"


def queue_rows(queues: list[dict[str, Any]], names: Collection[str] = WATCHED_QUEUES) -> list[dict[str, Any]]:
    """The named queues' rows, the face queues where no names are given, each with its counts and whether it runs."""
    rows: list[dict[str, Any]] = []
    for queue in queues:
        if queue.get("name") not in names:
            continue
        raw = queue.get("statistics")
        stats = cast("dict[str, object]", raw) if isinstance(raw, dict) else {}
        active = int(cast("int", stats.get("active", 0)) or 0)
        waiting = int(cast("int", stats.get("waiting", 0)) or 0)
        rows.append(
            {
                "name": queue["name"],
                "active": active,
                "waiting": waiting,
                "paused": bool(queue.get("isPaused", False)),
                "running": active > 0 or waiting > 0,
            }
        )
    return rows


def _attempt[T](call: Callable[[], T], errors: list[str], what: str) -> T | None:
    try:
        return call()
    except ImmichError as error:
        errors.append(f"{what}: {error}")
        return None


def immich_admin_links(external_url: str | None) -> dict[str, str] | None:
    """Immich's machine learning settings and job queues pages, None without an external URL."""
    if external_url is None:
        return None
    return {
        "settings": f"{external_url}/admin/system-settings?isOpen=machine-learning",
        "queues": f"{external_url}/admin/queues",
    }


def build_document(
    admin: SettingsClient | None,
    user: SettingsClient | None,
    gates: Gates,
    external_url: str | None,
) -> dict[str, Any]:
    """Read every covered setting and describe it; each failure is reported in the document, never raised."""
    errors = [error for error in (gates.admin_error, gates.user_error) if error is not None]
    config = defaults = None
    lock_state = LockState()
    queues: list[dict[str, Any]] | None = None
    if admin is None:
        errors.append("No admin API key is configured, so Immich's server settings cannot be read.")
    else:
        config = _attempt(admin.admin_config, errors, "Reading Immich's settings")
        defaults = _attempt(admin.admin_config_defaults, errors, "Reading Immich's default settings")
        lock_state = read_lock_state(admin)
        if lock_state.error is not None:
            errors.append(lock_state.error)
        queues = _attempt(admin.queues, errors, "Reading Immich's job queues")
    preferences = None
    if user is not None:
        preferences = _attempt(user.my_preferences, errors, "Reading your Immich preferences")

    settings: list[dict[str, Any]] = []
    for spec in SPECS:
        if spec.scope == "admin":
            value = None if config is None else lookup(config, spec.path)
            default = None if defaults is None else lookup(defaults, spec.path)
            readable = config is not None
            lock = admin_lock(lock_state, spec.key)
        else:
            value = None if preferences is None else lookup(preferences, spec.path)
            default = USER_DEFAULTS.get(spec.key)
            readable = preferences is not None
            lock = None
        block = write_block(spec, gates, lock) if readable else "The current value could not be read."
        settings.append(
            {
                "key": spec.key,
                "scope": spec.scope,
                "kind": spec.kind,
                "minimum": spec.minimum,
                "maximum": spec.maximum,
                "title": spec.title,
                "meaning": spec.meaning,
                "effect": spec.effect,
                "follow_up": spec.follow_up,
                "destructive_follow_up": spec.destructive_follow_up,
                "readable": readable,
                "value": value,
                "default": default,
                "source": _source(lock_state, spec),
                "writable": block is None,
                "write_block": block,
            }
        )
    links = immich_admin_links(external_url)
    rows = None if queues is None else queue_rows(queues)
    return {
        "settings": settings,
        "queues": rows,
        "recognition_running": rows is not None and any(row["running"] for row in rows),
        "links": links,
        "errors": errors,
    }


def _read_scope(scope: Scope, client: SettingsClient) -> dict[str, Any]:
    return client.admin_config() if scope == "admin" else client.my_preferences()


Request = tuple[SettingSpec, object]
SCOPES: tuple[Scope, ...] = ("admin", "user")


def checked_requests(requests: Sequence[Request]) -> list[Request]:
    """Validate a batch: not empty, no key twice, every value inside its bounds; answers the coerced values."""
    if not requests:
        raise WriteRefused("A change needs at least one setting", 422)
    seen: set[str] = set()
    checked: list[Request] = []
    for spec, value in requests:
        if spec.key in seen:
            raise WriteRefused(f"{spec.key} appears more than once in the change", 422)
        seen.add(spec.key)
        checked.append((spec, coerce(spec, value)))
    return checked


def scopes_of(requests: Sequence[Request]) -> list[Scope]:
    """The scopes a batch touches, admin first, since the admin write goes first."""
    return [scope for scope in SCOPES if any(spec.scope == scope for spec, _ in requests)]


def preview(clients: Mapping[Scope, SettingsClient], requests: Sequence[Request]) -> dict[str, Any]:
    """Show every field change a batch would make, with one fingerprint per scope its confirmation must match."""
    wanted = checked_requests(requests)
    documents = {scope: _read_scope(scope, clients[scope]) for scope in scopes_of(wanted)}
    rows: list[dict[str, Any]] = []
    for spec, value in wanted:
        current = documents[spec.scope]
        if not diff(current, with_value(current, spec.path, value)):
            raise WriteRefused(f"{spec.key} already has that value", 409)
        rows.append(
            {
                "key": spec.key,
                "path": ".".join(spec.path),
                "before": lookup(current, spec.path),
                "after": value,
                "follow_up": spec.follow_up,
                "destructive_follow_up": spec.destructive_follow_up,
            }
        )
    return {"changes": rows, "fingerprints": {scope: fingerprint(document) for scope, document in documents.items()}}


def _partial(items: Sequence[Request]) -> dict[str, Any]:
    """One partial body holding every change, so a scope is written once."""
    body: dict[str, Any] = {}
    for spec, value in items:
        node = body
        for part in spec.path[:-1]:
            node = node.setdefault(part, {})
        node[spec.path[-1]] = value
    return body


# One write at a time, since two applies built from the same config would each PUT the full object.
# The later one would put the earlier one's field back while both re-reads still matched.
_WRITE_LOCK = threading.Lock()


def _result(
    spec: SettingSpec, old: object, value: object, change_id: int | None, error: str | None, status: str = "failed"
) -> dict[str, Any]:
    """One change's result: `failed` was refused or not applied, `unverified` was sent and may be in Immich."""
    return {
        "key": spec.key,
        "path": ".".join(spec.path),
        "before": old,
        "after": value,
        "change_id": change_id,
        "status": "verified" if error is None else status,
        "error": error,
        "follow_up": spec.follow_up,
        "destructive_follow_up": spec.destructive_follow_up,
    }


def _write_scope(
    scope: Scope, client: SettingsClient, before: dict[str, Any], items: Sequence[Request], config_dir: Path
) -> list[dict[str, Any]]:
    """Journal, write once, and verify one scope; every change in it gets the same outcome unless it verified."""
    after = before
    rows: list[tuple[SettingSpec, object, object, int]] = []
    for spec, value in items:
        old = lookup(before, spec.path)
        after = with_value(after, spec.path, value)
        # The journal row is written before the write, so a crash mid-write still leaves the attempt recorded.
        rows.append((spec, value, old, record_config_change(config_dir, spec.key, old, value, "sent")))

    def settle(outcome: str, error: str | None, status: str = "failed") -> list[dict[str, Any]]:
        for _spec, _value, _old, change_id in rows:
            set_config_change_outcome(config_dir, change_id, outcome[:500])
        return [_result(spec, old, value, change_id, error, status) for spec, value, old, change_id in rows]

    unconfirmed: str | None = None
    try:
        if scope == "admin":
            client.update_admin_config(after)
        else:
            client.update_my_preferences(_partial(items))
    except ImmichError as error:
        if error.refused:
            return settle(f"refused: {error}", f"Immich refused the change: {error}")
        # With no answer or a 5xx, Immich may have applied the write; the re-read below decides.
        unconfirmed = str(error)
    try:
        reread = _read_scope(scope, client)
    except ImmichError as error:
        return settle(
            f"unknown: the re-read failed: {error}",
            f"The change was sent, but Immich could not be read back to check it ({error}). "
            "Reload the page to see Immich's current value.",
            "unverified",
        )
    changes = diff(before, reread)
    expected = sorted(
        ({"path": ".".join(spec.path), "before": old, "after": value} for spec, value, old, _ in rows),
        key=lambda change: str(change["path"]),
    )
    if sorted(changes, key=lambda change: str(change["path"])) == expected:
        return settle("verified", None)
    if unconfirmed is not None and not changes:
        return settle(
            f"not applied: {unconfirmed}", f"Immich did not confirm the change, and it is not applied: {unconfirmed}"
        )
    # Only paths are kept for other fields, since Immich's config also holds secrets such as the SMTP password.
    own = {str(change["path"]) for change in expected}
    others = sorted(str(change["path"]) for change in changes if change["path"] not in own)
    results: list[dict[str, Any]] = []
    for spec, value, old, change_id in rows:
        path = ".".join(spec.path)
        now = lookup(reread, spec.path)
        seen = json.dumps(now)
        also = f"also changed: {', '.join(others) or 'none'}"
        if now == old:
            # Immich silently kept the old value, so this change is not in Immich and may be tried again.
            outcome = f"not applied: {path} still reads {seen}; {also}"
            problem = "Immich kept the old value, so the change is not applied."
            status = "failed"
        else:
            outcome = f"mismatch: {path} reads {seen}; {also}"
            problem = (
                "Immich's settings after the write do not show exactly these changes. "
                "The journal holds what it read. Check Immich's current value."
            )
            status = "unverified"
        set_config_change_outcome(config_dir, change_id, outcome[:500])
        results.append(_result(spec, old, value, change_id, problem, status))
    return results


def apply(
    clients: Mapping[Scope, SettingsClient],
    requests: Sequence[Request],
    expected: Mapping[str, str],
    config_dir: Path,
) -> dict[str, Any]:
    """Write a batch: re-read each scope, refuse on any change since the preview, then one write per scope.

    The admin scope goes first, and a failure there leaves the user scope unattempted.
    """
    wanted = checked_requests(requests)
    scopes = scopes_of(wanted)
    for scope in scopes:
        if scope not in expected:
            raise WriteRefused(f"Applying a change needs the {scope} fingerprint from its preview", 422)
    with _WRITE_LOCK:
        before = {scope: _read_scope(scope, clients[scope]) for scope in scopes}
        # Every scope is checked before any is written, so a stale one writes nothing at all.
        for scope in scopes:
            if fingerprint(before[scope]) != expected[scope]:
                raise WriteRefused("Immich's settings changed since the preview. Review the change again.", 409)
        for spec, value in wanted:
            if lookup(before[spec.scope], spec.path) == value:
                raise WriteRefused(f"{spec.key} already has that value", 409)
        by_key: dict[str, dict[str, Any]] = {}
        failed = False
        for scope in scopes:
            items = [item for item in wanted if item[0].scope == scope]
            if failed:
                for spec, value in items:
                    unattempted = _result(spec, lookup(before[scope], spec.path), value, None, None)
                    unattempted.update(
                        status="not_attempted", error="Not attempted, since the admin changes were not all verified."
                    )
                    by_key[spec.key] = unattempted
                continue
            for result in _write_scope(scope, clients[scope], before[scope], items, config_dir):
                by_key[result["key"]] = result
            failed = any(by_key[spec.key]["status"] != "verified" for spec, _ in items)
    return {"results": [by_key[spec.key] for spec, _ in wanted]}
