"""Face Settings explorer: Immich's face options, what they mean, and the gated single-field write."""

import copy
import json
import math
import threading
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, cast

from immich_people_merge.fingerprint import fingerprint
from immich_people_merge.immich_client import ImmichError, has_permission
from immich_people_merge.state import record_config_change, set_config_change_outcome

Scope = Literal["admin", "user"]
Kind = Literal["bool", "int", "float", "str"]

# Citations below are to Immich's repository at the v3.4.2 and v4.0.0-rc.0 tags.
# They are written "3.4.2 / 4.0" where the line numbers differ.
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
    # The isMachineLearningEnabled helper gates isFacialRecognitionEnabled: s/utils/misc.ts:94,99-100 / :93,98-99.
    # Every detection and recognition handler returns Skipped on it.
    # See s/services/person.service.ts:361,387,509,565 / :439,465,582,638.
    # Its schema has no bounds: s/dtos/config.dto.ts:222 / :235.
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
    # See s/utils/misc.ts:99-100 / :98-99.
    # The admin Job Queues page disables both queue cards on it.
    # See web/src/routes/admin/queues/QueuePanel.svelte:63-72 / :56-65.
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
    # The model is passed only at detect time: s/services/person.service.ts:401-403 / :479-481.
    # No config update handler reads it, so saving starts nothing.
    # Detection with force true deletes machine learning faces and cleans up people.
    # See s/services/person.service.ts:365-375 / :443-453.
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
    # Bounds 0.1 to 1: s/dtos/config.dto.ts:240-258 / :253-271.
    # "Missing" sends force false and takes only assets never processed.
    # See s/repositories/asset-job.repository.ts:446-452 / :430-436.
    # "Refresh" sends force undefined and re-queues every asset keeping faces.
    # See s/services/person.service.ts:365-379 / :443-457.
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
    # Bounds 0.1 to 2: s/dtos/config.dto.ts:240-258 / :253-271.
    # Recognition with force false takes only faces on no person (s/services/person.service.ts:545-548 / :618-621).
    # Force true takes every machine learning face off its person (:529-532 / :602-605).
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
    # Integer, at least 1: s/dtos/config.dto.ts:240-258 / :253-271.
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
    # Stored and merged by the server but never read there (s/services/user.service.ts:84-93 at 3.4.2).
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

    def server_features(self) -> dict[str, Any]: ...
    def admin_config(self) -> dict[str, Any]: ...
    def admin_config_defaults(self) -> dict[str, Any]: ...
    def admin_config_fields(self) -> list[dict[str, Any]] | None: ...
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
    """What says whether Immich accepts a change: 4.0's field sources, or 3.x's config-file flag."""

    fields: list[dict[str, Any]] | None = None
    config_file: bool | None = None
    error: str | None = None


def read_lock_state(client: SettingsClient) -> LockState:
    """Read the field sources, falling back to the config-file flag only where the fields route is absent."""
    try:
        fields = client.admin_config_fields()
    except ImmichError as error:
        return LockState(error=f"Reading Immich's setting sources: {error}")
    if fields is not None:
        return LockState(fields=fields)
    # 3.x has no fields route.
    # Its /server/features, deprecated since 3.2.0, is the only report of a config file in use.
    # The configFile field appears in no other 3.4.2 response.
    # 4.0 never reaches this call.
    try:
        features = client.server_features()
    except ImmichError as error:
        return LockState(error=f"Reading Immich's feature flags: {error}")
    flag = features.get("configFile")
    return LockState(config_file=flag if isinstance(flag, bool) else None)


def admin_lock(state: LockState, key: str) -> str | None:
    """Why an admin field cannot be written, or None when nothing locks it."""
    if state.error is not None:
        return "Whether Immich accepts changes to this setting could not be read."
    if state.fields is not None:
        # On 4.0 a field set by the config file or an environment variable is locked.
        # A PUT changing it is refused: s/utils/config.ts:59-60 and s/services/system-config.service.ts:97-106.
        for field in state.fields:
            if field.get("key") == key:
                if field.get("isEditable") is False:
                    return "Set by Immich's config file or an environment variable, so Immich refuses changes."
                return None
        return "Immich did not report this field's source."
    if state.config_file:
        # On 3.4.2 every PUT is refused while IMMICH_CONFIG_FILE is in use: s/services/system-config.service.ts:85-88.
        return "Immich is using a config file, so it refuses every settings change."
    if state.config_file is None:
        return "Immich did not say whether a config file is in use."
    return None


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
    if state.fields is None:
        # 3.x reports no per-field source, and a config file in use there owns every field.
        return "file" if state.config_file else "unknown"
    for field in state.fields:
        if field.get("key") == spec.key:
            sources = field.get("sources")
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
    links = None
    if external_url is not None:
        links = {
            "settings": f"{external_url}/admin/system-settings?isOpen=machine-learning",
            "queues": f"{external_url}/admin/queues",
        }
    rows = None if queues is None else queue_rows(queues)
    return {
        "settings": settings,
        "sources_known": lock_state.fields is not None,
        "config_file": lock_state.config_file,
        "queues": rows,
        "recognition_running": rows is not None and any(row["running"] for row in rows),
        "links": links,
        "errors": errors,
    }


def _read(spec: SettingSpec, client: SettingsClient) -> dict[str, Any]:
    return client.admin_config() if spec.scope == "admin" else client.my_preferences()


def preview(spec: SettingSpec, client: SettingsClient, value: object) -> dict[str, Any]:
    """Show the one-field change a write would make, with the fingerprint its confirmation must match."""
    wanted = coerce(spec, value)
    current = _read(spec, client)
    changed = with_value(current, spec.path, wanted)
    changes = diff(current, changed)
    if not changes:
        raise WriteRefused(f"{spec.key} already has that value", 409)
    return {"key": spec.key, "value": wanted, "changes": changes, "fingerprint": fingerprint(current)}


def _partial(path: tuple[str, ...], value: object) -> dict[str, Any]:
    body: dict[str, Any] = {path[-1]: value}
    for part in reversed(path[:-1]):
        body = {part: body}
    return body


# One write at a time, since two applies built from the same config would each PUT the full object.
# The later one would put the earlier one's field back while both re-reads still matched.
_WRITE_LOCK = threading.Lock()


def apply(spec: SettingSpec, client: SettingsClient, value: object, expected: str, config_dir: Path) -> dict[str, Any]:
    """Write one field: re-read, refuse on any change since the preview, journal, write, and verify by re-reading."""
    wanted = coerce(spec, value)
    with _WRITE_LOCK:
        before = _read(spec, client)
        if fingerprint(before) != expected:
            raise WriteRefused("Immich's settings changed since the preview. Review the change again.", 409)
        after = with_value(before, spec.path, wanted)
        old = lookup(before, spec.path)
        if old == wanted:
            raise WriteRefused(f"{spec.key} already has that value", 409)
        # The journal row is written before the write, so a crash mid-write still leaves the attempt recorded.
        change_id = record_config_change(config_dir, spec.key, old, wanted, "sent")
        unanswered: str | None = None
        try:
            if spec.scope == "admin":
                client.update_admin_config(after)
            else:
                client.update_my_preferences(_partial(spec.path, wanted))
        except ImmichError as error:
            if error.status is not None:
                set_config_change_outcome(config_dir, change_id, f"refused: {error}")
                raise WriteRefused(f"Immich refused the change: {error}", 502) from error
            # No answer arrived, so Immich may still have applied the write; the re-read below decides.
            unanswered = str(error)
        try:
            reread = _read(spec, client)
        except ImmichError as error:
            set_config_change_outcome(config_dir, change_id, f"unknown: the re-read failed: {error}")
            raise WriteRefused(
                f"The change was sent, but Immich could not be read back to check it ({error}). "
                "Reload the page to see Immich's current value.",
                502,
            ) from error
        changes = diff(before, reread)
        path = ".".join(spec.path)
        if changes == [{"path": path, "before": old, "after": wanted}]:
            set_config_change_outcome(config_dir, change_id, "verified")
            return {
                "key": spec.key,
                "before": old,
                "after": wanted,
                "change_id": change_id,
                "follow_up": spec.follow_up,
            }
        if unanswered is not None and not changes:
            set_config_change_outcome(config_dir, change_id, f"not applied: {unanswered}")
            raise WriteRefused(f"Immich did not answer, and the change is not applied: {unanswered}", 502)
        # Only paths are kept for other fields, since Immich's config also holds secrets such as the SMTP password.
        others = sorted(str(change["path"]) for change in changes if change["path"] != path)
        seen = json.dumps(lookup(reread, spec.path))
        outcome = f"mismatch: {path} reads {seen}; also changed: {', '.join(others) or 'none'}"
        set_config_change_outcome(config_dir, change_id, outcome[:500])
        raise WriteRefused(
            "Immich's settings after the write do not show exactly this one change. The journal holds what it read.",
            502,
        )
