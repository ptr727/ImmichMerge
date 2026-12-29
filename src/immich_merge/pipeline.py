"""The pipeline home page's document: setup checks, Immich's job queues, and the six steps.

Every function here is pure.
The API route does the reads and passes their results in, a failed read included, so nothing here raises for one.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, cast

from immich_merge.face_settings import immich_admin_links, lookup, queue_rows
from immich_merge.immich_client import has_permission
from immich_merge.orientation import DETECTION_PERMISSION, EDIT_PERMISSIONS, busy_queues
from immich_merge.undo import UNDO_PERMISSIONS

CheckState = Literal["pass", "fail", "unknown", "later"]
StepId = Literal["setup", "jobs", "analyze", "orientation", "duplicates", "people"]
StepState = Literal["ready", "attention", "busy", "unknown", "not_built"]

PIPELINE_QUEUES = (
    "thumbnailGeneration",
    "metadataExtraction",
    "smartSearch",
    "faceDetection",
    "facialRecognition",
    "duplicateDetection",
)
PERMISSION_GROUPS: tuple[tuple[str, str, tuple[str, ...], tuple[StepId, ...], tuple[StepId, ...], str], ...] = (
    (
        "permissions_photos",
        "Permissions to read photos",
        ("user.read", "asset.view"),
        ("analyze", "orientation", "duplicates", "people"),
        ("analyze", "orientation", "duplicates", "people"),
        "Finds your account and shows photos.",
    ),
    (
        "permissions_full_photos",
        "Permission to zoom to full resolution",
        ("asset.download",),
        ("duplicates", "people"),
        (),
        "Without it a zoomed photo stays at preview resolution.",
    ),
    (
        "permissions_search",
        "Permission to search photos",
        ("asset.read",),
        ("orientation",),
        (),
        "Without it the Orientation tab's smart search is refused.",
    ),
    (
        "permissions_merge",
        "Permission to merge people",
        ("person.merge",),
        ("people",),
        ("people",),
        "Without it every merge is a dry run.",
    ),
    (
        "permissions_loose_faces",
        "Permission to merge loose faces",
        ("face.update",),
        ("people",),
        (),
        "Without it loose faces are view-only, and an undo is refused. So is a face move.",
    ),
    (
        "permissions_undo",
        "Permissions to undo a merge",
        UNDO_PERMISSIONS,
        ("people",),
        (),
        "An undo is refused without all of them.",
    ),
    (
        "permissions_rotate",
        "Permissions to turn photos",
        EDIT_PERMISSIONS,
        ("orientation",),
        ("orientation",),
        "Without all of them every fix and undo is a dry run.",
    ),
    (
        "permissions_detect",
        "Permission to detect faces again",
        (DETECTION_PERMISSION,),
        ("orientation",),
        (),
        "Without it that request is off.",
    ),
    (
        "permissions_preferences",
        "Permissions for your People preferences",
        ("userPreference.read", "userPreference.update"),
        (),
        (),
        "Without userPreference.read the Settings page cannot show your People preferences,"
        " and without userPreference.update it cannot change them.",
    ),
)
"""README.md's permission table: each group, the steps that use it, and the steps that cannot work without it."""

PHOTO_PERMISSIONS = (
    "duplicate.read",
    "duplicate.delete",
    "asset.delete",
    "albumAsset.create",
    "tag.asset",
    "asset.share",
)
"""Held or not, these block nothing until the step that uses them exists."""

EDIT_KEY_HINT = "Edit the API key in Immich, under Account Settings, API Keys."
"""Said in place of a link to that page, which needs IMMICH_EXTERNAL_URL."""

ADMIN_KEY_HINT = (
    "Reading this setting needs an admin key with adminConfig.read,"
    " set as IMMICH_ADMIN_API_KEY or IMMICH_ADMIN_API_KEY_FILE."
)
"""Added to a config read error only where the admin key is missing or Immich refused it."""

NOTHING_FAILED = "No setup item it needs has failed."


def _link(label: str, href: str) -> dict[str, str]:
    return {"label": label, "href": href}


def _check(
    key: str,
    title: str,
    state: CheckState,
    detail: str,
    needed_by: Sequence[StepId],
    required_by: Sequence[StepId] = (),
    fix: dict[str, str] | None = None,
    missing: Sequence[str] = (),
    use: str = "",
) -> dict[str, Any]:
    """One setup item. `required_by` names the steps of `needed_by` whose page cannot do its job without it."""
    return {
        "key": key,
        "title": title,
        "state": state,
        "detail": detail,
        "needed_by": list(needed_by),
        "required_by": list(required_by),
        "fix": None if state == "pass" else fix,
        "missing": list(missing),
        "use": use,
    }


def _with_hint(detail: str, hint: str) -> str:
    return f"{detail.removesuffix('.')}. {hint}"


def _status_link() -> dict[str, str]:
    return _link("Open Status", "#/status")


def _key_link(external_url: str | None) -> dict[str, str]:
    if external_url is None:
        return _status_link()
    return _link("Edit the API key in Immich", f"{external_url}/user-settings?isOpen=api-keys")


def _immich_check(immich: Mapping[str, Any]) -> dict[str, Any]:
    state: CheckState = "pass" if immich["reachable"] else "fail"
    detail = f"Version {immich['version']} answered." if immich["reachable"] else str(immich["error"])
    if not immich["reachable"]:
        hint = "Check IMMICH_URL, and that Immich is running."
        detail = _with_hint(detail, hint if immich["url"] is not None else "Set it to Immich's address.")
    return _check(
        "immich",
        "Immich is reachable",
        state,
        detail,
        ("jobs", "analyze", "orientation", "duplicates", "people"),
        ("analyze", "orientation", "duplicates", "people"),
        _status_link(),
    )


def _version_check(immich: Mapping[str, Any], check: Mapping[str, Any]) -> dict[str, Any]:
    state: CheckState
    tested = f"{check['tested_lowest']} to {check['tested_highest']}"
    if check["tested_lowest"] == check["tested_highest"]:
        tested = str(check["tested_lowest"])
    if immich["version"] is None:
        state, detail = "unknown", "Immich's version could not be read."
    elif check["in_range"]:
        state, detail = "pass", f"Version {immich['version']} is tested."
    elif check["override"]:
        state, detail = "pass", f"Version {immich['version']} is untested, and the override allows writes."
    else:
        state = "fail"
        detail = f"Version {immich['version']} is outside the tested {tested}, so live writes are refused."
        detail = _with_hint(detail, "Set IMMICHMERGE_ALLOW_UNTESTED_VERSION=true to lift this.")
    steps: tuple[StepId, ...] = ("orientation", "people")
    return _check("version", "Immich version", state, detail, steps, steps, _status_link())


def _key_check(key: Mapping[str, Any], reachable: bool, external_url: str | None) -> dict[str, Any]:
    state: CheckState
    permissions = cast("list[str] | None", key["permissions"])
    if not key["present"]:
        state, detail = "fail", "No API key is configured. Set IMMICH_API_KEY or IMMICH_API_KEY_FILE."
    elif permissions is not None:
        state = "pass"
        detail = "Present, with full access." if "all" in permissions else f"Present, {len(permissions)} permissions."
    elif not reachable:
        state, detail = "unknown", "Immich is not reachable, so the key's permissions could not be read."
    else:
        state, detail = "fail", str(key["error"])
        if "(HTTP 401)" in detail:
            detail = _with_hint(detail, "Set a current key in IMMICH_API_KEY or IMMICH_API_KEY_FILE.")
        elif "(HTTP 403)" in detail and external_url is None:
            detail = _with_hint(detail, EDIT_KEY_HINT)
    steps: tuple[StepId, ...] = ("analyze", "orientation", "duplicates", "people")
    return _check("api_key", "API key", state, detail, steps, steps, _key_link(external_url))


def _permission_checks(permissions: list[str] | None, external_url: str | None) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for key, title, wanted, needed_by, required_by, use in PERMISSION_GROUPS:
        missing = [name for name in wanted if not has_permission(permissions, name)]
        state: CheckState
        if permissions is None:
            state, detail = "unknown", "The API key's permissions could not be read."
        elif missing:
            state, detail = "fail", f"Not granted: {', '.join(missing)}. {use}"
            if key == "permissions_undo" and "person.update" in missing:
                detail += " A merge that names or hides the kept person is refused too."
            if external_url is None:
                detail += f" {EDIT_KEY_HINT}"
        else:
            state, detail = "pass", f"Granted: {', '.join(wanted)}."
        lacked = missing if permissions is not None else []
        link = _key_link(external_url)
        checks.append(_check(key, title, state, detail, needed_by, required_by, link, lacked, use))
    missing = [name for name in PHOTO_PERMISSIONS if not has_permission(permissions, name)]
    fix: dict[str, str] | None = _key_link(external_url)
    if permissions is None:
        detail = "The API key's permissions could not be read."
    elif missing:
        detail = f"Not granted: {', '.join(missing)}. Nothing uses them yet."
    else:
        detail, fix = "All granted. Nothing uses them yet.", None
    checks.append(
        _check("permissions_duplicates", "Permissions for duplicate photos", "later", detail, ("duplicates",), fix=fix)
    )
    return checks


def _database_check(database: Mapping[str, Any]) -> dict[str, Any]:
    state: CheckState = "pass" if database["reachable"] and database["schema_ok"] else "fail"
    if state == "pass":
        detail = "Reachable, and the schema check passes."
    elif database["missing"]:
        detail = f"The schema check fails. Missing or not granted: {', '.join(database['missing'])}."
    else:
        detail = str(database["error"] or "The database could not be read.")
    if state == "fail":
        hint = "Check DATABASE_URL and the role's grants, as the README's Setup section says."
        detail = _with_hint(detail, hint)
    steps: tuple[StepId, ...] = ("analyze", "orientation", "duplicates", "people")
    return _check("database", "Database", state, detail, steps, steps, _status_link())


def _smart_search_check(database: Mapping[str, Any]) -> dict[str, Any]:
    state: CheckState
    found = database["smart_search"]
    if found == "granted":
        state, detail = "pass", "The role can read smart_search."
    elif found == "missing":
        state, detail = "fail", "The smart_search table is missing from Immich's database."
    elif found == "not_granted":
        state = "fail"
        detail = "The database role cannot read smart_search. Run GRANT SELECT ON smart_search TO peoplemerge_ro;."
    else:
        state, detail = "unknown", "Whether the role can read smart_search could not be checked."
    return _check(
        "smart_search",
        "Access to search embeddings",
        state,
        detail,
        ("orientation", "duplicates"),
        ("duplicates",),
        _status_link(),
    )


def _config_checks(
    config: Mapping[str, Any] | None, config_error: str | None, external_url: str | None
) -> list[dict[str, Any]]:
    items: tuple[tuple[str, str, tuple[str, ...]], ...] = (
        ("machine_learning", "Machine learning", ("machineLearning", "enabled")),
        ("clip", "CLIP search", ("machineLearning", "clip", "enabled")),
        ("face_recognition", "Face recognition", ("machineLearning", "facialRecognition", "enabled")),
    )
    links = immich_admin_links(external_url)
    checks: list[dict[str, Any]] = []
    for key, title, path in items:
        state: CheckState
        fix = _status_link()
        value = None if config is None else lookup(dict(config), path)
        if config is None:
            state, detail = "unknown", str(config_error)
        elif value is None:
            state, detail = "unknown", "Immich's config does not report this setting."
        elif value is True:
            state, detail = "pass", "Enabled."
        else:
            state, detail = "fail", "Turned off in Immich."
            if links is None:
                detail += " Turn it on in Immich, under Administration, System Settings, Machine Learning Settings."
            else:
                fix = _link("Open Immich's machine learning settings", links["settings"])
        checks.append(_check(key, title, state, detail, ("orientation",), fix=fix))
    return checks


def build_checks(
    status: Mapping[str, Any], config: Mapping[str, Any] | None, config_error: str | None
) -> list[dict[str, Any]]:
    """The setup items, from `/api/status`'s document and the admin config, or the reason it was not read."""
    immich = status["immich"]
    external_url = immich["external_url"]
    key = status["key"]
    return [
        _immich_check(immich),
        _version_check(immich, status["version_check"]),
        _key_check(key, immich["reachable"], external_url),
        *_permission_checks(key["permissions"], external_url),
        _database_check(status["database"]),
        _smart_search_check(status["database"]),
        *_config_checks(config, config_error, external_url),
    ]


def queue_table(queues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The pipeline's queues in their order, each with its counts and whether its work holds the jobs step."""
    busy = set(busy_queues(queues, PIPELINE_QUEUES))
    held: dict[object, int] = {}
    for queue in queues:
        stats = cast("dict[str, Any]", queue.get("statistics") or {})
        held[queue.get("name")] = int(stats.get("paused", 0) or 0)
    rows = {row["name"]: row for row in queue_rows(queues, PIPELINE_QUEUES)}
    return [
        {
            "name": name,
            "active": rows[name]["active"],
            "waiting": rows[name]["waiting"],
            "held": held.get(name, 0),
            "paused": rows[name]["paused"],
            "busy": name in busy,
        }
        for name in PIPELINE_QUEUES
        if name in rows
    ]


def _step(
    step: StepId,
    title: str,
    state: StepState,
    detail: str,
    work: str | None = None,
    link: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {"id": step, "title": title, "state": state, "detail": detail, "work": work, "link": link}


def _counted(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


def _setup_step(checks: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    failed = [c for c in checks if c["state"] == "fail"]
    required = sum(1 for c in failed if c["required_by"])
    optional = len(failed) - required
    unread = sum(1 for c in checks if c["state"] == "unknown")
    parts: list[str] = []
    if required:
        parts.append(f"{_counted(required, 'required item needs', 'required items need')} attention.")
    if optional:
        parts.append(f"{_counted(optional, 'optional item is', 'optional items are')} off.")
    if not parts:
        parts.append("No item has failed.")
    if unread:
        parts.append(f"{_counted(unread, 'item', 'items')} could not be read.")
    state: StepState = "attention" if required else "ready"
    link = _link("Open Status for all setup items", "#/status")
    return _step("setup", "Check setup", state, " ".join(parts), link=link)


def _jobs_step(
    rows: Sequence[Mapping[str, Any]] | None, queues_error: str | None, queues_url: str | None
) -> dict[str, Any]:
    title = "Wait for Immich's jobs"
    link = None if queues_url is None else _link("Open Immich's job queues", queues_url)
    if rows is None:
        return _step("jobs", title, "unknown", str(queues_error), link=link)
    busy = sum(1 for row in rows if row["busy"])
    if busy:
        return _step("jobs", title, "busy", f"{_counted(busy, 'queue has', 'queues have')} work left.", link=link)
    return _step("jobs", title, "ready", "The queues are idle.", link=link)


def _page_step(
    step: StepId, title: str, checks: Sequence[Mapping[str, Any]], work: str | None, link: dict[str, str]
) -> dict[str, Any]:
    failed = [c for c in checks if c["state"] == "fail" and step in c["needed_by"]]
    required = [c["title"] for c in failed if step in c["required_by"]]
    optional = [c["title"] for c in failed if step not in c["required_by"]]
    parts: list[str] = []
    if required:
        parts.append(f"Setup items need attention: {', '.join(required)}.")
    if optional:
        parts.append(f"Limited without: {', '.join(optional)}.")
    detail = " ".join(parts) or NOTHING_FAILED
    return _step(step, title, "attention" if required else "ready", detail, work, link)


def _analyze_step(checks: Sequence[Mapping[str, Any]], photos: int | None, running: bool) -> dict[str, Any]:
    work = None if photos is None else f"{_counted(photos, 'photo', 'photos')} to analyze"
    step = _page_step("analyze", "Analyze the library", checks, work, _link("Open Duplicates", "#/duplicates"))
    unused = "Finding duplicates does not use the result yet."
    if not running:
        return {**step, "detail": f"{step['detail']} {unused}"}
    said = "" if step["detail"] == NOTHING_FAILED else f" {step['detail']}"
    return {**step, "state": "busy", "detail": f"The photo analysis is running.{said} {unused}"}


def build_document(
    status: Mapping[str, Any],
    config: Mapping[str, Any] | None,
    config_error: str | None,
    queues: list[dict[str, Any]] | None,
    queues_error: str | None,
    suspects_waiting: int | None,
    unnamed_people: int | None,
    photos_to_analyze: int | None,
    analyzing: bool,
) -> dict[str, Any]:
    """The pipeline document. A count that could not be read cheaply is None, and its step shows none."""
    links = immich_admin_links(status["immich"]["external_url"])
    queues_url = None if links is None else links["queues"]
    checks = build_checks(status, config, config_error)
    rows = None if queues is None else queue_table(queues)
    orientation_work = None
    if suspects_waiting is not None:
        orientation_work = f"{_counted(suspects_waiting, 'queued photo', 'queued photos')} to review"
    people_work = None
    if unnamed_people is not None:
        people_work = _counted(unnamed_people, "person with no name", "people with no name")
    return {
        "checks": checks,
        "queues": rows,
        "queues_error": queues_error if rows is None else None,
        "queues_url": queues_url,
        "steps": [
            _setup_step(checks),
            _jobs_step(rows, queues_error, queues_url),
            _analyze_step(checks, photos_to_analyze, analyzing),
            _page_step(
                "orientation",
                "Fix orientation",
                checks,
                orientation_work,
                _link("Open Orientation", "#/orientation"),
            ),
            _step(
                "duplicates",
                "Merge duplicate photos",
                "not_built",
                "Not built yet. The Duplicates page records same or different answers only.",
                link=_link("Open Duplicates", "#/duplicates"),
            ),
            _page_step("people", "Merge people", checks, people_work, _link("Open the workbench", "#/workbench")),
        ],
    }
