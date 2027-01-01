"""The pipeline document, built from already-read inputs, and the route that reads them."""

import copy
import re
import threading
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from stub_immich import KeyRecord, StepSource, StubAsset, StubImmich, queue_row
from support import KEY, make_env, wait_for
from synthetic_images import render_scene

from immich_merge import photo_analysis, pipeline
from immich_merge.api import Dependencies, create_app
from immich_merge.config import SettingsStore
from immich_merge.face_store import AssignmentSnapshot, FaceSnapshot, FixtureSource, PersonRecord
from immich_merge.fingerprint import edits_fingerprint
from immich_merge.immich_client import ImmichClient
from immich_merge.immich_schema import DatabaseStatus
from immich_merge.orientation import BUSY_QUEUES, DETECTION_PERMISSION, EDIT_PERMISSIONS, busy_queues
from immich_merge.undo import UNDO_PERMISSIONS
from immich_merge.workbench import Workbench

ADMIN = "admin-key"
EXTERNAL = "http://immich.example.invalid"
ADMIN_PERMISSIONS = ["adminConfig.read", "queue.read"]
EVERY_PERMISSION = [name for group in pipeline.PERMISSION_GROUPS for name in group[2]]
STEP_IDS = ["setup", "jobs", "analyze", "orientation", "duplicates", "people"]
GOOD_DATABASE = DatabaseStatus(reachable=True, schema_ok=True, smart_search="granted")


def make_stub(permissions: list[str] | None = None, admin: list[str] | None = None) -> StubImmich:
    stub = StubImmich()
    stub.keys[KEY] = KeyRecord(EVERY_PERMISSION if permissions is None else permissions, admin=False)
    stub.keys[ADMIN] = KeyRecord(ADMIN_PERMISSIONS if admin is None else admin)
    stub.queues = [queue_row(name) for name in pipeline.PIPELINE_QUEUES]
    return stub


def make_client(
    tmp_path: Path,
    stub: StubImmich,
    database: DatabaseStatus = GOOD_DATABASE,
    workbench: Workbench | None = None,
    **env: Any,
) -> TestClient:
    environment = make_env(tmp_path, **{"admin_api_key": ADMIN, "immich_external_url": EXTERNAL, **env})
    transport = stub.transport()

    def factory(url: str, key: str | None) -> ImmichClient:
        return ImmichClient(url, key, transport=transport)

    deps = Dependencies(
        env=environment,
        settings=SettingsStore(environment.config_dir),
        client_factory=factory,
        database_check=lambda _url: database,
        workbench=workbench or Workbench(),
        orientation_reads=stub.suspect_reads(),
    )
    return TestClient(create_app(deps))


def read(client: TestClient) -> dict[str, Any]:
    response = client.get("/api/pipeline")
    assert response.status_code == 200
    document: dict[str, Any] = response.json()
    return document


def checks(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {check["key"]: check for check in document["checks"]}


def steps(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {step["id"]: step for step in document["steps"]}


def failing(document: dict[str, Any]) -> set[str]:
    return {check["key"] for check in document["checks"] if check["state"] == "fail"}


def test_every_item_passes_on_a_complete_setup(tmp_path: Path) -> None:
    document = read(make_client(tmp_path, make_stub()))
    assert {key: check["state"] for key, check in checks(document).items()} == {
        "immich": "pass",
        "version": "pass",
        "api_key": "pass",
        "permissions_photos": "pass",
        "permissions_full_photos": "pass",
        "permissions_search": "pass",
        "permissions_merge": "pass",
        "permissions_loose_faces": "pass",
        "permissions_undo": "pass",
        "permissions_rotate": "pass",
        "permissions_detect": "pass",
        "permissions_preferences": "pass",
        "permissions_duplicates": "later",
        "database": "pass",
        "smart_search": "pass",
        "machine_learning": "pass",
        "clip": "pass",
        "face_recognition": "pass",
    }
    assert [step["id"] for step in document["steps"]] == STEP_IDS
    assert {step["id"]: step["state"] for step in document["steps"]} == {
        "setup": "ready",
        "jobs": "ready",
        "analyze": "ready",
        "orientation": "ready",
        "duplicates": "not_built",
        "people": "ready",
    }
    assert [row["name"] for row in document["queues"]] == list(pipeline.PIPELINE_QUEUES)
    assert document["queues_url"] == f"{EXTERNAL}/admin/queues"
    assert all(check["fix"] is None for check in document["checks"] if check["state"] == "pass")
    assert KEY not in str(document) and ADMIN not in str(document)


def test_the_photo_permissions_are_later_and_named_while_missing(tmp_path: Path) -> None:
    item = checks(read(make_client(tmp_path, make_stub())))["permissions_duplicates"]
    assert item["state"] == "later"
    assert item["needed_by"] == ["duplicates"]
    for name in pipeline.PHOTO_PERMISSIONS:
        assert name in item["detail"]
    assert "albumAsset.create" in pipeline.PHOTO_PERMISSIONS
    assert item["fix"]["href"] == f"{EXTERNAL}/user-settings?isOpen=api-keys"


def test_full_access_grants_every_permission(tmp_path: Path) -> None:
    document = read(make_client(tmp_path, make_stub(["all"])))
    assert not failing(document)
    later = checks(document)["permissions_duplicates"]
    assert later["state"] == "later"
    assert later["detail"].startswith("All granted")
    assert later["fix"] is None


def test_a_missing_permission_fails_only_the_steps_that_use_it(tmp_path: Path) -> None:
    permissions = [name for name in EVERY_PERMISSION if name != "job.create"]
    document = read(make_client(tmp_path, make_stub(permissions)))
    assert failing(document) == {"permissions_detect"}
    assert "job.create" in checks(document)["permissions_detect"]["detail"]
    assert checks(document)["permissions_detect"]["missing"] == ["job.create"]
    assert steps(document)["setup"]["state"] == "ready"
    assert steps(document)["setup"]["detail"] == "1 optional item is off."
    assert steps(document)["orientation"]["state"] == "ready"
    assert steps(document)["orientation"]["detail"] == "Limited without: Permission to detect faces again."
    assert steps(document)["people"]["state"] == "ready"


def test_the_items_name_only_permissions_the_code_uses() -> None:
    named = {key: wanted for key, _title, wanted, *_ in pipeline.PERMISSION_GROUPS}
    assert named == {
        "permissions_photos": ("user.read", "asset.view"),
        "permissions_full_photos": ("asset.download",),
        "permissions_search": ("asset.read",),
        "permissions_merge": ("person.merge",),
        "permissions_loose_faces": ("face.update",),
        "permissions_undo": UNDO_PERMISSIONS,
        "permissions_rotate": EDIT_PERMISSIONS,
        "permissions_detect": (DETECTION_PERMISSION,),
        "permissions_preferences": ("userPreference.read", "userPreference.update"),
    }


def test_the_items_name_the_permissions_of_the_readme_table() -> None:
    readme = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    table = readme.split("| Permission | What it is for |", 1)[1].split("\n\n", 1)[0]
    listed = {name for row in table.splitlines() for name in re.findall(r"`([^`]+)`", row.split("|")[1] if row else "")}
    assert listed == set(EVERY_PERMISSION)


@pytest.mark.parametrize(("permission", "refused"), [("person.create", False), ("person.update", True)])
def test_undo_says_naming_is_refused_only_without_person_update(tmp_path: Path, permission: str, refused: bool) -> None:
    permissions = [name for name in EVERY_PERMISSION if name != permission]
    detail = checks(read(make_client(tmp_path, make_stub(permissions))))["permissions_undo"]["detail"]
    assert ("names or hides" in detail) is refused


def test_loose_face_permission_also_stops_an_undo(tmp_path: Path) -> None:
    permissions = [name for name in EVERY_PERMISSION if name != "face.update"]
    found = checks(read(make_client(tmp_path, make_stub(permissions))))
    assert "view-only, and an undo is refused" in found["permissions_loose_faces"]["detail"]
    assert found["permissions_undo"]["state"] == "fail"


CONFIG_KEYS = ("machine_learning", "clip", "face_recognition")


def unread_settings(document: dict[str, Any]) -> set[str]:
    """The one detail the three config items share, each of them unknown and linked to the Status page."""
    found = [checks(document)[key] for key in CONFIG_KEYS]
    assert {(check["state"], check["fix"]["href"]) for check in found} == {("unknown", "#/status")}
    return {check["detail"] for check in found}


def answering(status: int) -> StubImmich:
    stub = make_stub()
    stub.before = lambda request: httpx.Response(status) if request.url.path == "/api/admin/config" else None
    return stub


def test_a_missing_admin_key_is_named(tmp_path: Path) -> None:
    (detail,) = unread_settings(read(make_client(tmp_path, make_stub(), admin_api_key=None)))
    assert detail == f"No admin API key is configured. {pipeline.ADMIN_KEY_HINT}"


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_admin_key_is_named_after_the_error(tmp_path: Path, status: int) -> None:
    (detail,) = unread_settings(read(make_client(tmp_path, answering(status))))
    assert detail.startswith("Reading Immich's config failed: ")
    assert detail.endswith(f". {pipeline.ADMIN_KEY_HINT}")
    assert ".." not in detail


def test_a_server_error_shows_only_the_error(tmp_path: Path) -> None:
    (detail,) = unread_settings(read(make_client(tmp_path, answering(500))))
    assert detail.startswith("Reading Immich's config failed: ")
    assert detail.endswith(".")
    assert "admin key" not in detail


def test_an_unreachable_immich_names_no_key(tmp_path: Path) -> None:
    stub = make_stub()
    stub.unreachable = True
    assert unread_settings(read(make_client(tmp_path, stub))) == {"Immich is not reachable."}


def test_a_setting_the_config_does_not_report_names_no_key(tmp_path: Path) -> None:
    stub = make_stub()
    stub.config = {}
    assert unread_settings(read(make_client(tmp_path, stub))) == {"Immich's config does not report this setting."}


@pytest.mark.parametrize(
    ("external_url", "href"),
    [(EXTERNAL, f"{EXTERNAL}/admin/system-settings?isOpen=machine-learning"), (None, "#/status")],
)
def test_a_setting_turned_off_links_to_it(tmp_path: Path, external_url: str | None, href: str) -> None:
    stub = make_stub()
    stub.config = copy.deepcopy(stub.config)
    stub.config["machineLearning"]["enabled"] = False
    document = read(make_client(tmp_path, stub, immich_external_url=external_url))
    assert checks(document)["machine_learning"]["fix"]["href"] == href


@pytest.mark.parametrize("env", [{}, {"admin_api_key": None}, {"immich_url": None}, {"api_key": None}])
def test_every_failed_or_unread_item_has_a_link(tmp_path: Path, env: dict[str, Any]) -> None:
    stub = make_stub(["user.read"])
    document = read(make_client(tmp_path, stub, DatabaseStatus(), immich_external_url=None, **env))
    assert failing(document)
    for check in document["checks"]:
        if check["state"] in ("fail", "unknown"):
            assert check["fix"] is not None, check["key"]


def test_unreachable_immich_fails_that_item_and_leaves_the_rest_unread(tmp_path: Path) -> None:
    stub = make_stub()
    stub.unreachable = True
    document = read(make_client(tmp_path, stub))
    found = checks(document)
    assert failing(document) == {"immich"}
    for key in ("version", "api_key", "permissions_merge", "machine_learning", "clip", "face_recognition"):
        assert found[key]["state"] == "unknown", key
    assert document["queues"] is None
    assert steps(document)["jobs"]["state"] == "unknown"
    assert steps(document)["jobs"]["detail"] == "Immich is not reachable."


def test_a_missing_immich_url_is_reported(tmp_path: Path) -> None:
    document = read(make_client(tmp_path, make_stub(), immich_url=None, immich_external_url=None))
    assert checks(document)["immich"]["detail"] == "IMMICH_URL is not set. Set it to Immich's address."
    assert document["queues_url"] is None
    assert steps(document)["jobs"]["link"] is None


def test_an_untested_version_fails_and_the_override_passes(tmp_path: Path) -> None:
    stub = make_stub()
    stub.version = (4, 1, 0)
    refused = read(make_client(tmp_path, stub))
    assert failing(refused) == {"version"}
    assert "4.1.0" in checks(refused)["version"]["detail"]
    allowed = read(make_client(tmp_path / "other", stub, allow_untested_version=True))
    assert checks(allowed)["version"]["state"] == "pass"
    assert "override" in checks(allowed)["version"]["detail"]


def test_a_missing_api_key_fails(tmp_path: Path) -> None:
    document = read(make_client(tmp_path, make_stub(), api_key=None))
    assert checks(document)["api_key"]["state"] == "fail"
    assert checks(document)["permissions_photos"]["state"] == "unknown"


@pytest.mark.parametrize("reported", [False, True])
def test_unreadable_permissions_fail_the_key_and_leave_the_groups_unknown(tmp_path: Path, reported: bool) -> None:
    stub = make_stub()
    if reported:
        stub.before = lambda request: httpx.Response(403) if request.url.path == "/api/api-keys/me" else None
    else:
        stub.report_permissions = False
    document = read(make_client(tmp_path, stub))
    assert checks(document)["api_key"]["state"] == "fail"
    assert checks(document)["permissions_merge"]["state"] == "unknown"
    assert checks(document)["permissions_duplicates"]["state"] == "later"


@pytest.mark.parametrize(
    ("database", "key", "word"),
    [
        (DatabaseStatus(error="connection refused"), "database", "connection refused"),
        (DatabaseStatus(reachable=True, missing=["asset_face.personGroupId"]), "database", "personGroupId"),
        (DatabaseStatus(reachable=True, schema_ok=True, smart_search="not_granted"), "smart_search", "cannot read"),
        (DatabaseStatus(reachable=True, schema_ok=True, smart_search="missing"), "smart_search", "missing"),
    ],
)
def test_each_database_failure(tmp_path: Path, database: DatabaseStatus, key: str, word: str) -> None:
    document = read(make_client(tmp_path, make_stub(), database))
    assert key in failing(document)
    assert word in checks(document)[key]["detail"]


@pytest.mark.parametrize(
    ("path", "key"),
    [
        (("machineLearning", "enabled"), "machine_learning"),
        (("machineLearning", "clip", "enabled"), "clip"),
        (("machineLearning", "facialRecognition", "enabled"), "face_recognition"),
    ],
)
def test_each_setting_turned_off_in_immich(tmp_path: Path, path: tuple[str, ...], key: str) -> None:
    stub = make_stub()
    stub.config = copy.deepcopy(stub.config)
    node = stub.config
    for part in path[:-1]:
        node = node[part]
    node[path[-1]] = False
    document = read(make_client(tmp_path, stub))
    assert failing(document) == {key}
    assert steps(document)["people"]["state"] == "ready"


def test_no_admin_key_leaves_the_config_and_queues_unknown(tmp_path: Path) -> None:
    document = read(make_client(tmp_path, make_stub(), admin_api_key=None))
    for key in ("machine_learning", "clip", "face_recognition"):
        assert checks(document)[key]["state"] == "unknown"
    assert document["queues"] is None
    assert document["queues_error"] == "No admin API key is configured."
    assert steps(document)["jobs"]["state"] == "unknown"
    assert steps(document)["setup"]["state"] == "ready"
    assert "3 items could not be read" in steps(document)["setup"]["detail"]


def test_a_failed_admin_read_is_reported(tmp_path: Path) -> None:
    document = read(make_client(tmp_path, make_stub(admin=["server.about"])))
    assert checks(document)["clip"]["state"] == "unknown"
    assert "Reading Immich's config failed" in checks(document)["clip"]["detail"]
    assert document["queues"] is None
    assert "Reading Immich's job queues failed" in document["queues_error"]


def test_a_paused_queue_holding_work_is_busy_and_recognition_counts_here() -> None:
    queues = [queue_row("smartSearch", held=4, paused=True), queue_row("facialRecognition", waiting=2)]
    rows = {row["name"]: row for row in pipeline.queue_table(queues)}
    assert rows["smartSearch"] == {
        "name": "smartSearch",
        "active": 0,
        "waiting": 0,
        "held": 4,
        "paused": True,
        "busy": True,
    }
    assert rows["facialRecognition"]["busy"] is True
    assert "facialRecognition" not in BUSY_QUEUES
    assert busy_queues(queues) == ["smartSearch"]


def test_a_busy_queue_makes_the_jobs_step_busy(tmp_path: Path) -> None:
    stub = make_stub()
    stub.queues = [queue_row("thumbnailGeneration", active=1), queue_row("faceDetection")]
    document = read(make_client(tmp_path, stub))
    assert steps(document)["jobs"]["state"] == "busy"
    assert steps(document)["jobs"]["detail"] == "1 queue has work left."
    assert {request.method for request in stub.requests} == {"GET"}


def test_the_queued_orientation_photos_still_to_review_are_counted(tmp_path: Path) -> None:
    stub = make_stub(["all"])
    upright = render_scene(1, 400, 300)
    first, second = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
    stub.assets[first] = StubAsset(size=(300, 400), duplicate_id="g1", picture=upright.rotate(90, expand=True))
    stub.assets[second] = StubAsset(size=(400, 300), duplicate_id="g1", picture=upright)
    client = make_client(tmp_path, stub)
    assert steps(read(client))["orientation"]["work"] == "0 queued photos to review"
    assert client.post("/api/orientation/scan", json={"source": "duplicates"}).json()["added"] == 2
    assert (
        client.post(
            "/api/orientation/dismiss",
            json={"items": [{"asset_id": first, "edits_fingerprint": edits_fingerprint([])}]},
        ).status_code
        == 200
    )
    assert steps(read(client))["orientation"]["work"] == "1 queued photo to review"
    stub.reads_fail = "the database is away"
    assert steps(read(client))["orientation"]["work"] is None


def faceless_source(people: list[PersonRecord]) -> FixtureSource:
    faces = FaceSnapshot(
        face_ids=[],
        embeddings=np.zeros((0, 4), dtype=np.float32),
        face_asset=np.zeros(0, dtype=np.int32),
        boxes=np.zeros((0, 4), dtype=np.int32),
        image_sizes=np.zeros((0, 2), dtype=np.int32),
        assets=[],
    )
    return FixtureSource(faces, AssignmentSnapshot(people, {}))


def test_the_route_answers_while_the_store_loads_and_never_starts_a_load(tmp_path: Path) -> None:
    release = threading.Event()
    source = StepSource(faceless_source([]), release, after_count=True)
    workbench = Workbench(source)
    client = make_client(tmp_path, make_stub(), workbench=workbench)
    assert steps(read(client))["people"]["work"] is None
    assert source.calls == []
    workbench.start()
    try:
        assert source.counted.wait(10)
        document = read(client)
        assert workbench.status().state == "loading"
        assert steps(document)["people"]["work"] is None
        assert source.calls == ["faces"]
    finally:
        release.set()
        workbench.wait(30)


def test_each_item_names_the_steps_that_cannot_work_without_it(tmp_path: Path) -> None:
    everywhere = ["analyze", "orientation", "duplicates", "people"]
    found = checks(read(make_client(tmp_path, make_stub())))
    assert {key: check["required_by"] for key, check in found.items()} == {
        "immich": everywhere,
        "version": ["orientation", "people"],
        "api_key": everywhere,
        "permissions_photos": everywhere,
        "permissions_full_photos": [],
        "permissions_search": [],
        "permissions_merge": ["people"],
        "permissions_loose_faces": [],
        "permissions_undo": [],
        "permissions_rotate": ["orientation"],
        "permissions_detect": [],
        "permissions_preferences": [],
        "permissions_duplicates": [],
        "database": everywhere,
        "smart_search": ["duplicates"],
        "machine_learning": [],
        "clip": [],
        "face_recognition": [],
    }
    for check in found.values():
        assert set(check["required_by"]) <= set(check["needed_by"]), check["key"]
    assert found["smart_search"]["needed_by"] == ["duplicates"]


@pytest.mark.parametrize(
    ("permission", "key", "optional"),
    [
        ("job.create", "permissions_detect", True),
        ("face.update", "permissions_loose_faces", True),
        ("person.merge", "permissions_merge", False),
    ],
)
def test_a_failed_item_no_step_requires_is_counted_as_optional(
    tmp_path: Path, permission: str, key: str, optional: bool
) -> None:
    permissions = [name for name in EVERY_PERMISSION if name != permission]
    document = read(make_client(tmp_path, make_stub(permissions)))
    item = checks(document)[key]
    assert item["state"] == "fail"
    assert item["detail"].startswith("Not granted: ")
    assert (not item["required_by"]) is optional
    assert steps(document)["setup"]["state"] == ("ready" if optional else "attention")


def test_the_people_with_no_name_are_counted_without_the_hidden_ones(tmp_path: Path) -> None:
    people = [PersonRecord("a", "Named", False), PersonRecord("b", None, False), PersonRecord("c", None, True)]
    source = faceless_source(people)
    workbench = Workbench(source)
    client = make_client(tmp_path, make_stub(), workbench=workbench)
    workbench.load()
    assert steps(read(client))["people"]["work"] == "1 person with no name"
    source.assignments = AssignmentSnapshot([people[0], PersonRecord("b", None, True), people[2]], {})
    workbench.refresh()
    assert steps(read(client))["people"]["work"] == "0 people with no name"


def test_the_banner_read_leaves_the_counts_of_the_library_out(tmp_path: Path) -> None:
    stub = make_stub(["all"])
    client = make_client(tmp_path, stub)
    document = read(client)
    assert steps(document)["orientation"]["work"] == "0 queued photos to review"
    assert steps(document)["analyze"]["work"] == "0 photos to analyze"
    stub.read_calls.clear()
    brief = client.get("/api/pipeline", params={"work": "false"}).json()
    assert steps(brief)["orientation"]["work"] is None
    assert steps(brief)["analyze"]["work"] is None
    assert stub.read_calls == []


def test_a_key_without_person_merge_names_it_and_links_its_fix(tmp_path: Path) -> None:
    lacked = {"person.merge", "job.create", "face.update"}
    permissions = [name for name in EVERY_PERMISSION if name not in lacked]
    document = read(make_client(tmp_path, make_stub(permissions)))
    setup = steps(document)["setup"]
    assert setup["state"] == "attention"
    assert setup["link"] == {"label": "Open Status for all setup items", "href": "#/status"}
    assert setup["detail"] == "1 required item needs attention. 3 optional items are off."
    merge = checks(document)["permissions_merge"]
    assert merge["missing"] == ["person.merge"]
    assert merge["fix"]["href"] == f"{EXTERNAL}/user-settings?isOpen=api-keys"
    assert checks(document)["permissions_undo"]["missing"] == ["face.update"]


def test_only_a_read_permission_check_names_what_is_missing(tmp_path: Path) -> None:
    stub = make_stub(["user.read"])
    stub.report_permissions = False
    document = read(make_client(tmp_path, stub))
    assert all(check["missing"] == [] for check in document["checks"])


FIX = re.compile(r"(^|\. )(Set|Check|Run|Edit the API key|Turn it on) ")
"""A detail sentence that says what to do."""


def failing_setups() -> list[tuple[StubImmich, DatabaseStatus, dict[str, Any]]]:
    """Setups that between them fail every item that can fail."""
    off = make_stub(["user.read"])
    off.version = (4, 1, 0)
    off.config = copy.deepcopy(off.config)
    machine = off.config["machineLearning"]
    machine["enabled"] = machine["clip"]["enabled"] = machine["facialRecognition"]["enabled"] = False
    unreachable = make_stub()
    unreachable.unreachable = True
    ungranted = DatabaseStatus(reachable=True, schema_ok=True, smart_search="not_granted")
    setups: list[tuple[StubImmich, DatabaseStatus, dict[str, Any]]] = [
        (off, DatabaseStatus(reachable=True, missing=["asset_face.personGroupId"]), {}),
        (make_stub(), DatabaseStatus(error="Database check failed: OperationalError"), {}),
        (make_stub(), ungranted, {}),
        (unreachable, GOOD_DATABASE, {}),
        (make_stub(), GOOD_DATABASE, {"immich_url": None}),
        (make_stub(), GOOD_DATABASE, {"api_key": None}),
    ]
    for status in (401, 403):
        refused = make_stub()
        refused.before = lambda request, status=status: (
            httpx.Response(status) if request.url.path == "/api/api-keys/me" else None
        )
        setups.append((refused, GOOD_DATABASE, {}))
    return setups


def test_without_an_external_url_each_failed_item_says_its_fix(tmp_path: Path) -> None:
    """The duplicate photo permissions are only ever `later`, so that item cannot fail."""
    failed: set[str] = set()
    keys: set[str] = set()
    for number, (stub, database, env) in enumerate(failing_setups()):
        client = make_client(tmp_path / str(number), stub, database, immich_external_url=None, **env)
        for check in read(client)["checks"]:
            keys.add(check["key"])
            if check["state"] == "fail":
                failed.add(check["key"])
                assert FIX.search(check["detail"]), (check["key"], check["detail"])
    assert failed == keys - {"permissions_duplicates"}


@pytest.mark.parametrize("case", ["no smart_search table", "a server error", "no permissions reported"])
def test_the_failures_with_no_known_fix(tmp_path: Path, case: str) -> None:
    """Immich's own table, an error inside Immich, and a key Immich describes incompletely are beyond a setting."""
    stub = make_stub()
    database, key = GOOD_DATABASE, "api_key"
    if case == "no smart_search table":
        database, key = DatabaseStatus(reachable=True, schema_ok=True, smart_search="missing"), "smart_search"
    elif case == "a server error":
        stub.before = lambda request: httpx.Response(500) if request.url.path == "/api/api-keys/me" else None
    else:
        stub.report_permissions = False
    item = checks(read(make_client(tmp_path, stub, database, immich_external_url=None)))[key]
    assert item["state"] == "fail"
    assert not FIX.search(item["detail"])


def test_a_missing_key_and_an_unreachable_immich_say_what_to_set(tmp_path: Path) -> None:
    keyless = checks(read(make_client(tmp_path, make_stub(), api_key=None)))
    assert "Set IMMICH_API_KEY or IMMICH_API_KEY_FILE." in keyless["api_key"]["detail"]
    stub = make_stub()
    stub.unreachable = True
    unreachable = checks(read(make_client(tmp_path / "other", stub)))
    assert unreachable["immich"]["detail"].endswith(". Check IMMICH_URL, and that Immich is running.")


@pytest.mark.parametrize(
    ("lacked", "state", "detail"),
    [
        (
            {"face.update"},
            "ready",
            "Limited without: Permission to merge loose faces, Permissions to undo a merge.",
        ),
        (
            {"person.merge", "person.create"},
            "attention",
            "Setup items need attention: Permission to merge people. Limited without: Permissions to undo a merge.",
        ),
        ({"userPreference.update"}, "ready", "No setup item it needs has failed."),
    ],
)
def test_a_page_step_needs_attention_only_for_an_item_it_requires(
    tmp_path: Path, lacked: set[str], state: str, detail: str
) -> None:
    permissions = [name for name in EVERY_PERMISSION if name not in lacked]
    step = steps(read(make_client(tmp_path, make_stub(permissions))))["people"]
    assert (step["state"], step["detail"]) == (state, detail)


def test_the_preferences_permissions_are_optional_and_named_while_missing(tmp_path: Path) -> None:
    permissions = [name for name in EVERY_PERMISSION if not name.startswith("userPreference.")]
    document = read(make_client(tmp_path, make_stub(permissions)))
    item = checks(document)["permissions_preferences"]
    assert (item["state"], item["needed_by"], item["required_by"]) == ("fail", [], [])
    assert item["missing"] == ["userPreference.read", "userPreference.update"]
    assert steps(document)["setup"]["state"] == "ready"


UNUSED = "Finding duplicates does not use the result yet."


def analyze_step(client: TestClient) -> dict[str, Any]:
    return steps(read(client))["analyze"]


def run_analysis(client: TestClient) -> None:
    assert client.post("/api/analysis", json={}).status_code == 202
    wait_for(lambda: client.get("/api/analysis").json()["state"] == "finished", what="the analysis")


def test_the_analyze_step_counts_what_a_run_has_left_to_do(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub = make_stub()
    picture = render_scene(1, 96, 64)
    first, broken, third = (f"00000000-0000-4000-8000-00000000000{n}" for n in (1, 2, 3))
    stub.assets = {each: StubAsset(picture=picture) for each in (first, broken)}
    stub.before = lambda request: httpx.Response(404) if f"{broken}/thumbnail" in request.url.path else None
    client = make_client(tmp_path, stub)
    step = analyze_step(client)
    assert (step["state"], step["work"]) == ("ready", "2 photos to analyze")
    assert step["link"] == {"label": "Open Duplicates", "href": "#/duplicates"}
    run_analysis(client)
    assert client.get("/api/analysis").json()["skipped"] == 1
    assert analyze_step(client)["work"] == "0 photos to analyze"
    stub.assets[first].updated_at = "2025-05-05 05:05:05+00"
    assert analyze_step(client)["work"] == "1 photo to analyze"
    stub.assets[third] = StubAsset(picture=picture)
    assert analyze_step(client)["work"] == "2 photos to analyze"
    monkeypatch.setattr(photo_analysis, "FEATURES_VERSION", photo_analysis.FEATURES_VERSION + 1)
    assert analyze_step(client)["work"] == "3 photos to analyze"
    stub.reads_fail = "the database is away"
    assert analyze_step(client)["work"] is None


def test_the_analyze_step_counts_nothing_where_the_database_cannot_be_read(tmp_path: Path) -> None:
    database = DatabaseStatus(reachable=False, schema_ok=False, error="refused")
    step = analyze_step(make_client(tmp_path, make_stub(), database))
    assert (step["state"], step["work"]) == ("attention", None)


@pytest.mark.parametrize(
    ("lacked", "state", "detail"),
    [
        (set[str](), "busy", f"The photo analysis is running. {UNUSED}"),
        (
            {"asset.view"},
            "busy",
            f"The photo analysis is running. Setup items need attention: Permissions to read photos. {UNUSED}",
        ),
    ],
)
def test_the_analyze_step_is_busy_while_a_run_goes_on(
    tmp_path: Path, lacked: set[str], state: str, detail: str
) -> None:
    stub = make_stub([name for name in EVERY_PERMISSION if name not in lacked])
    stub.queues = [queue_row("thumbnailGeneration", active=1)]
    with make_client(tmp_path, stub) as client:
        assert client.post("/api/analysis", json={}).status_code == 202
        step = analyze_step(client)
        assert (step["state"], step["detail"]) == (state, detail)
        brief = client.get("/api/pipeline", params={"work": "false"}).json()
        assert steps(brief)["analyze"]["state"] == "busy"
        assert client.post("/api/analysis/stop", json={}).status_code == 200
        wait_for(lambda: client.get("/api/analysis").json()["state"] == "stopped", what="the stop")
        assert analyze_step(client)["detail"] != detail


def test_the_analyze_step_needs_none_of_the_search_or_machine_learning_items(tmp_path: Path) -> None:
    stub = make_stub()
    stub.config["machineLearning"]["enabled"] = False
    database = DatabaseStatus(reachable=True, schema_ok=True, smart_search="not_granted")
    document = read(make_client(tmp_path, stub, database))
    assert failing(document) == {"smart_search", "machine_learning"}
    step = steps(document)["analyze"]
    assert (step["state"], step["detail"]) == ("ready", f"No setup item it needs has failed. {UNUSED}")
