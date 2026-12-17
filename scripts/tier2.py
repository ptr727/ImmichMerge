"""Run the Tier 2 suite against a disposable real Immich.

Run it as `uv run python scripts/tier2.py`. For each Immich version and each minimum-recognized-faces setting, it
starts an isolated Compose project and prepares a library from the public-domain corpus. It then runs
`pytest -m tier2` against it and removes the project with `down -v`.
A project name is unique per run and every Compose command
names it, so no other container, network, or volume is ever touched.

Every wait is bounded and ends in one of three outcomes: met, timed out, or the check itself failing.
`--help` lists the options. The sections of docs/DESIGN.md section 8 "Tier 2" describe the procedure.
"""

import argparse
import contextlib
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import types
from collections import Counter
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, cast

import httpx
import psycopg
from PIL import ExifTags, Image

from immich_people_merge import interrupt
from immich_people_merge.immich_client import MachineLearningServiceError, choose_ml_url

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
import tier2_corpus
from synthetic_images import UNDO_ORIENTATION

ROOT = Path(__file__).resolve().parent.parent
TIER2_DIR = ROOT / "tests" / "tier2"
COMPOSE_FILE = TIER2_DIR / "compose.yml"
COMPOSE_ML_FILE = TIER2_DIR / "compose.ml-revision.yml"
VERSIONS_FILE = TIER2_DIR / "versions.json"
PROJECT_PREFIX = "ipm-tier2-"
ADMIN_EMAIL = "tier2-admin@example.invalid"
ADMIN_NAME = "Tier 2 Admin"
# Everything the tool calls, and nothing else: the key is the tool's own, never the driver's.
TOOL_KEY_PERMISSIONS = [
    "person.read",
    "person.merge",
    "face.read",
    "face.update",
    "asset.read",
    "asset.view",
    "asset.download",
    "asset.edit.get",
    "asset.edit.create",
    "asset.edit.delete",
    "job.create",
    "user.read",
    "userPreference.read",
    "userPreference.update",
    "adminConfig.read",
    "adminConfig.update",
    "queue.read",
]
PROBE_KEY_PERMISSIONS = ("face.update", "person.update")
# The recognition distance the corpus is recognized at, strict enough that one identity splits into several people.
MAX_DISTANCE = 0.3
# Features the run does not need and would only slow down on a CPU.
DISABLED_FEATURES = (("machineLearning", "ocr"), ("machineLearning", "duplicateDetection"))
IDLE_POLLS = 4
STALLED_POLLS = 24
DATABASE_TESTS = ("tests/test_postgres_source.py", "tests/test_orientation_database.py")
FACE_QUEUES = ("faceDetection", "facialRecognition")
SMART_SEARCH_QUEUE = "smartSearch"
DELAYED_COUNTS = (*FACE_QUEUES, SMART_SEARCH_QUEUE)
UPLOAD_WORKERS = 4


class Outcome(Enum):
    """How a bounded wait ended."""

    MET = "met"
    TIMED_OUT = "timed out"
    CHECK_FAILED = "the check itself failed"


class HarnessError(Exception):
    """A failure of the harness or of the environment it runs in, as opposed to a failing test."""


class CheckFailed(Exception):  # noqa: N818 - the name is the wait's vocabulary
    """Raised by a wait's check when the check cannot work, as opposed to the condition not holding yet."""


def log(message: str) -> None:
    print(f"[tier2 {time.strftime('%H:%M:%S')}] {message}", flush=True)


def wait_until(what: str, check: Callable[[], bool], timeout: float, interval: float = 2.0) -> None:
    """Poll a check until it holds, the bound passes, or it raises CheckFailed; report which, and raise unless met.

    A connection that is not up yet counts as the condition not holding. A check returns False, or lets
    httpx.TransportError, psycopg.OperationalError, or MachineLearningServiceError out, for that.
    Any other failure reaches the caller as it is.
    """
    started = time.monotonic()
    deadline = started + timeout
    outcome = Outcome.TIMED_OUT
    detail = ""
    while True:
        try:
            if check():
                outcome = Outcome.MET
                break
        except CheckFailed as error:
            outcome, detail = Outcome.CHECK_FAILED, str(error)
            break
        except (httpx.TransportError, psycopg.OperationalError) as error:
            detail = type(error).__name__
        except MachineLearningServiceError as error:
            detail = str(error)
        if time.monotonic() + interval > deadline:
            break
        time.sleep(interval)
    log(f"wait for {what}: {outcome.value} after {time.monotonic() - started:.1f}s{f' ({detail})' if detail else ''}")
    if outcome is not Outcome.MET:
        raise HarnessError(f"wait for {what}: {outcome.value}{f' ({detail})' if detail else ''}")


@dataclass(frozen=True)
class VersionSpec:
    """One supported Immich version: the tag to run and the images its own Compose file names."""

    name: str
    tag: str
    reported: str
    database_image: str
    redis_image: str
    ml_model_revision: str | None


def load_versions() -> dict[str, VersionSpec]:
    document = cast("dict[str, Any]", json.loads(VERSIONS_FILE.read_text(encoding="utf-8")))
    versions: dict[str, VersionSpec] = {}
    for name, item in cast("dict[str, dict[str, Any]]", document["versions"]).items():
        versions[name] = VersionSpec(
            name=name,
            tag=str(item["tag"]),
            reported=str(item["reported"]),
            database_image=str(item["database_image"]),
            redis_image=str(item["redis_image"]),
            ml_model_revision=cast("str | None", item["ml_model_revision"]),
        )
    return versions


def docker(
    *args: str, timeout: float, env: dict[str, str] | None = None, new_session: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run one docker command to completion under a bound, capturing its output.

    A command in a session of its own does not receive the Ctrl-C that reaches this script's process group.
    """
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
        start_new_session=new_session,
    )


class Stack:
    """One Compose project: every command names the project, and teardown removes what the project made."""

    def __init__(self, spec: VersionSpec, tag: str, root_timeout: float) -> None:
        slug = re.sub(r"[^a-z0-9]+", "", spec.name.lower())
        self.project = f"{PROJECT_PREFIX}{slug}-{tag}-{secrets.token_hex(3)}"
        self.password = secrets.token_hex(16)
        self.timeout = root_timeout
        self._env = {
            **os.environ,
            "TIER2_PROJECT": self.project,
            "IMMICH_VERSION": spec.tag,
            "TIER2_DB_IMAGE": spec.database_image,
            "TIER2_REDIS_IMAGE": spec.redis_image,
            "TIER2_DB_PASSWORD": self.password,
            "TIER2_ML_MODEL_REVISION": spec.ml_model_revision or "",
        }
        self._files = ["-f", str(COMPOSE_FILE)]
        if spec.ml_model_revision:
            self._files += ["-f", str(COMPOSE_ML_FILE)]
        self.started = False

    def compose(
        self, *args: str, timeout: float | None = None, new_session: bool = False
    ) -> subprocess.CompletedProcess[str]:
        return docker(
            "compose",
            "-p",
            self.project,
            *self._files,
            *args,
            timeout=timeout or self.timeout,
            env=self._env,
            new_session=new_session,
        )

    def up(self) -> None:
        self.started = True
        result = self.compose("up", "-d", "--quiet-pull", timeout=self.timeout)
        if result.returncode != 0:
            raise HarnessError(f"compose up failed: {result.stderr.strip()[-600:]}")

    def host_port(self, service: str, container_port: int) -> int:
        result = self.compose("port", service, str(container_port), timeout=30)
        match = re.search(r":(\d+)\s*$", result.stdout.strip().splitlines()[0] if result.stdout.strip() else "")
        if result.returncode != 0 or match is None:
            raise HarnessError(f"no published port for {service}:{container_port}: {result.stderr.strip()[-300:]}")
        return int(match.group(1))

    def down(self) -> None:
        """Remove the project's containers, network, and volumes, then prove nothing carrying its name remains."""
        if not self.started:
            return
        result = self.compose("down", "-v", "--remove-orphans", "--timeout", "10", timeout=180, new_session=True)
        if result.returncode != 0:
            log(f"compose down reported: {result.stderr.strip()[-400:]}")
        leftovers = self.leftovers()
        if leftovers:
            raise HarnessError(f"teardown left behind: {', '.join(leftovers)}")
        log(f"teardown of {self.project}: containers, networks, and volumes are gone")

    def leftovers(self) -> list[str]:
        """Every container, network, and volume labelled with this project's name."""
        label = f"label=com.docker.compose.project={self.project}"
        found: list[str] = []
        for kind, command in (
            ("container", ["ps", "-a", "--filter", label, "--format", "{{.Names}}"]),
            ("network", ["network", "ls", "--filter", label, "--format", "{{.Name}}"]),
            ("volume", ["volume", "ls", "--filter", label, "--format", "{{.Name}}"]),
        ):
            result = docker(*command, timeout=60, new_session=True)
            if result.returncode != 0:
                raise HarnessError(f"could not list {kind}s to prove teardown: {result.stderr.strip()[-300:]}")
            found += [f"{kind} {line}" for line in result.stdout.split() if line]
        return found


@dataclass
class Library:
    """What preparing a library produced, passed to the suite through one JSON file."""

    version: VersionSpec
    min_faces: int
    url: str
    database_url: str
    ml_url: str
    api_key: str
    assets: dict[str, str] = field(default_factory=lambda: {})
    identities: dict[str, dict[str, Any]] = field(default_factory=lambda: {})
    portraits: dict[str, str] = field(default_factory=lambda: {})
    exif_photos: dict[str, dict[str, Any]] = field(default_factory=lambda: {})
    owner_id: str = ""
    probe_keys: dict[str, str] = field(default_factory=lambda: {})


class Immich:
    """The driver's own small client, on the admin's session; the tool's client is under test, so it is not used."""

    def __init__(self, url: str) -> None:
        self.http = httpx.Client(base_url=url, timeout=httpx.Timeout(60.0, connect=5.0))

    def get(self, path: str, **kwargs: Any) -> Any:
        return self._ok(self.http.get(path, **kwargs))

    def post(self, path: str, body: object = None, **kwargs: Any) -> Any:
        return self._ok(self.http.post(path, json=body, **kwargs))

    def put(self, path: str, body: object = None, **kwargs: Any) -> Any:
        return self._ok(self.http.put(path, json=body, **kwargs))

    @staticmethod
    def _ok(response: httpx.Response) -> Any:
        if response.status_code >= 400:
            raise HarnessError(
                f"{response.request.method} {response.request.url.path} answered "
                f"{response.status_code}: {response.text[:300]}"
            )
        return response.json() if response.content else None

    def ping(self) -> bool:
        response = self.http.get("/api/server/ping")
        return response.status_code == 200 and response.json().get("res") == "pong"


def ml_ready(url: str, transport: httpx.BaseTransport | None = None) -> bool:
    """Hold once the machine-learning service answers its ping, or raise MachineLearningServiceError naming why not.

    A face or smart search job that runs before it does ends at 3.x recorded as completed, with no row written.
    """
    choose_ml_url([url], transport=transport)
    return True


def prepare_config(config: dict[str, Any], min_faces: int) -> dict[str, Any]:
    """Return the admin config with strict recognition and the unneeded jobs off, touching only keys Immich reports."""
    updated = json.loads(json.dumps(config))
    ml = cast("dict[str, Any]", updated["machineLearning"])
    recognition = cast("dict[str, Any]", ml["facialRecognition"])
    recognition["maxDistance"] = MAX_DISTANCE
    recognition["minFaces"] = min_faces
    for section, name in DISABLED_FEATURES:
        node = cast("dict[str, Any] | None", cast("dict[str, Any]", updated[section]).get(name))
        if isinstance(node, dict) and "enabled" in node:
            node["enabled"] = False
    return updated


def create_admin(immich: Immich) -> None:
    password = secrets.token_hex(12)
    immich.post("/api/auth/admin-sign-up", {"email": ADMIN_EMAIL, "name": ADMIN_NAME, "password": password})
    login = immich.post("/api/auth/login", {"email": ADMIN_EMAIL, "password": password})
    immich.http.headers["Authorization"] = f"Bearer {login['accessToken']}"


def create_tool_key(immich: Immich) -> str:
    created = immich.post("/api/api-keys", {"name": "tier2-tool", "permissions": TOOL_KEY_PERMISSIONS})
    return str(created["secret"])


def create_probe_keys(immich: Immich) -> dict[str, str]:
    """Create a key holding only each probe permission, mapped from the permission to the key's secret."""
    return {
        permission: str(
            immich.post("/api/api-keys", {"name": f"tier2-probe-{permission}", "permissions": [permission]})["secret"]
        )
        for permission in PROBE_KEY_PERMISSIONS
    }


def store_exif_photos(corpus: tier2_corpus.Corpus, paths: dict[str, Path], folder: Path) -> dict[str, Path]:
    """Write a copy of each image the manifest gives an EXIF orientation, with its pixels turned to match."""
    written: dict[str, Path] = {}
    for image in corpus.images:
        if image.exif_orientation is None:
            continue
        with Image.open(paths[image.key]) as upright:
            exif = Image.Exif()
            exif[ExifTags.Base.Orientation] = image.exif_orientation
            written[image.key] = folder / f"{image.key}.jpg"
            stored = upright.transpose(UNDO_ORIENTATION[image.exif_orientation])
            stored.save(written[image.key], "JPEG", quality=95, exif=exif)
    return written


def upload(immich_url: str, token: str, image: tier2_corpus.CorpusImage, path: Path) -> str:
    """Upload one image under its manifest key as the file name and return the asset id Immich assigned."""
    stamp = f"{image.year or 2000}-06-15T12:00:00.000Z"
    with (
        path.open("rb") as handle,
        httpx.Client(base_url=immich_url, timeout=httpx.Timeout(300.0, connect=5.0)) as http,
    ):
        response = http.post(
            "/api/assets",
            headers={"Authorization": f"Bearer {token}"},
            data={
                "deviceAssetId": image.key,
                "deviceId": "tier2",
                "fileCreatedAt": stamp,
                "fileModifiedAt": stamp,
                "filename": f"{image.key}{image.extension}",
            },
            files={"assetData": (f"{image.key}{image.extension}", handle, "image/jpeg")},
        )
    if response.status_code not in (200, 201):
        raise HarnessError(f"upload of {image.key} answered {response.status_code}: {response.text[:300]}")
    body = cast("dict[str, Any]", response.json())
    if body.get("status") not in ("created", "duplicate"):
        raise HarnessError(f"upload of {image.key} answered {body}")
    return str(body["id"])


def upload_corpus(immich: Immich, corpus: tier2_corpus.Corpus, paths: dict[str, Path]) -> dict[str, str]:
    from concurrent.futures import ThreadPoolExecutor

    token = str(immich.http.headers["Authorization"]).removeprefix("Bearer ")
    base = str(immich.http.base_url).rstrip("/")
    with ThreadPoolExecutor(UPLOAD_WORKERS) as pool:
        futures = {image.key: pool.submit(upload, base, token, image, paths[image.key]) for image in corpus.images}
        return {key: future.result() for key, future in futures.items()}


def queue_load(queues: list[dict[str, Any]]) -> int:
    """The jobs still to do: active and waiting in every queue, and delayed in the face and smart search queues.

    A scheduled job of another queue may sit delayed for hours, but a delayed face or smart search job is work to do.
    A failed job in any queue can hold back a count for good, so it raises CheckFailed naming each such queue.
    """
    try:
        counts = {
            str(q["name"]): {key: int(q["statistics"][key]) for key in ("active", "waiting", "delayed", "failed")}
            for q in queues
        }
    except (KeyError, TypeError, ValueError) as error:
        raise CheckFailed(f"GET /api/queues answered a shape the harness does not know: {error!r}") from error
    if not counts:
        raise CheckFailed("GET /api/queues answered no queues")
    failed = {name: c["failed"] for name, c in counts.items() if c["failed"]}
    if failed:
        raise CheckFailed(f"jobs failed in the queues: {failed}")
    return sum(
        c["active"] + c["waiting"] + (c["delayed"] if name in DELAYED_COUNTS else 0) for name, c in counts.items()
    )


class Drain:
    """The check that the queues are done: every queue idle and the face and embedding counts holding still.

    Immich 3.x records a job that throws as completed, so no failed count names it.
    Idle queues whose counts stay short of the assets for STALLED_POLLS polls therefore raise CheckFailed.
    """

    def __init__(self, immich: Immich, connection: Callable[[], psycopg.Connection[Any]], assets: int) -> None:
        self._immich = immich
        self._connection = connection
        self._assets = assets
        self._quiet = 0
        self._stalled = 0
        self._last: tuple[int, int, int] | None = None

    def __call__(self) -> bool:
        busy = queue_load(cast("list[dict[str, Any]]", self._immich.get("/api/queues")))
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute('SELECT count(*) FROM asset_job_status WHERE "facesRecognizedAt" IS NOT NULL')
            detected = int(cast("tuple[int]", cur.fetchone())[0])
            cur.execute('SELECT count(*) FROM asset_face WHERE "deletedAt" IS NULL')
            faces = int(cast("tuple[int]", cur.fetchone())[0])
            cur.execute("SELECT count(*) FROM smart_search")
            embedded = int(cast("tuple[int]", cur.fetchone())[0])
        state = (detected, faces, embedded)
        steady = busy == 0 and state == self._last
        complete = detected >= self._assets and embedded >= self._assets
        self._quiet = self._quiet + 1 if steady and complete else 0
        self._stalled = self._stalled + 1 if steady and not complete else 0
        self._last = state
        if self._stalled >= STALLED_POLLS:
            raise CheckFailed(
                f"the queues are idle, but only {detected} of {self._assets} assets are recognized "
                f"and {embedded} are embedded"
            )
        return self._quiet >= IDLE_POLLS


def name_clusters(
    connection: Callable[[], psycopg.Connection[Any]],
    immich: Immich,
    corpus: tier2_corpus.Corpus,
    assets: dict[str, str],
) -> dict[str, dict[str, Any]]:
    """Name, for each identity, the person holding most faces from that identity's single-person portraits."""
    portraits: dict[str, str] = {}
    for image in corpus.images:
        if image.is_portrait:
            portraits[assets[image.key]] = image.identities[0]
    counts: dict[str, Counter[str]] = {label: Counter() for label in corpus.identities}
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "assetId"::text, "personGroupId"::text FROM asset_face '
            'WHERE "deletedAt" IS NULL AND "personGroupId" IS NOT NULL'
        )
        for asset_id, person_id in cur.fetchall():
            label = portraits.get(str(asset_id))
            if label is not None:
                counts[label][str(person_id)] += 1
    named: dict[str, dict[str, Any]] = {}
    taken: set[str] = set()
    for label, display in corpus.identities.items():
        # Ties go to the lowest id, so a rerun on the same data names the same person.
        ranked = [
            person
            for _, person in sorted((-count, person) for person, count in counts[label].items() if person not in taken)
        ]
        if not ranked:
            log(f"identity {label}: no person holds a portrait face, so nothing is named")
            named[label] = {"name": display, "person_id": None, "faces": 0}
            continue
        person = ranked[0]
        immich.put(f"/api/people/{person}", {"name": display})
        taken.add(person)
        named[label] = {"name": display, "person_id": person, "faces": counts[label][person]}
        log(f"identity {label}: named person {person[:8]} holding {counts[label][person]} portrait faces")
    return named


def split_identity(connection: Callable[[], psycopg.Connection[Any]], immich: Immich, library: Library) -> None:
    """Move half the portrait faces of the identity whose named person holds the most to a new person.

    Recognition leaves few identities split when it needs several faces per person, and on some runs none.
    The ranking and merge tests need one, so the driver makes one through Immich's own routes.
    """
    label = max(library.identities, key=lambda name: (library.identities[name]["faces"], name))
    person = library.identities[label]["person_id"]
    portraits = [library.assets[key] for key, identity in library.portraits.items() if identity == label]
    with connection() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT id::text FROM asset_face WHERE "deletedAt" IS NULL AND "personGroupId" = %s::uuid '
            'AND "assetId" = ANY(%s::uuid[]) ORDER BY id',
            (person, portraits),
        )
        faces = [str(row[0]) for row in cur.fetchall()]
    moved = faces[: len(faces) // 2]
    if not moved:
        raise HarnessError("no identity's named person holds two portrait faces, so none can be split")
    created = str(immich.post("/api/people", {})["id"])
    for face in moved:
        immich.put(f"/api/faces/{created}", {"id": face})
    library.identities[label]["faces"] -= len(moved)
    log(f"identity {label}: moved {len(moved)} of {len(faces)} portrait faces to new person {created[:8]}")


def run_suite(library: Library, pytest_args: list[str], state_path: Path, timeout: float) -> int:
    state_path.write_text(
        json.dumps(
            {
                "version": library.version.name,
                "reported_version": library.version.reported,
                "min_faces": library.min_faces,
                "assets": library.assets,
                "portraits": library.portraits,
                "exif_photos": library.exif_photos,
                "owner_id": library.owner_id,
                "key_permissions": TOOL_KEY_PERMISSIONS,
                "probe_keys": library.probe_keys,
                "identities": library.identities,
            },
            indent=1,
        ),
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PEOPLEMERGE_TEST_IMMICH_URL": library.url,
        "PEOPLEMERGE_TEST_API_KEY": library.api_key,
        "PEOPLEMERGE_TEST_DATABASE_URL": library.database_url,
        "PEOPLEMERGE_TEST_ML_URL": library.ml_url,
        "PEOPLEMERGE_TEST_IMMICH_VERSION": library.version.reported,
        "PEOPLEMERGE_TEST_MIN_FACES": str(library.min_faces),
        "PEOPLEMERGE_TEST_CORPUS_STATE": str(state_path),
    }
    command = [
        sys.executable,
        "-m",
        "pytest",
        "tests/tier2",
        "-m",
        "tier2",
        "-rP",
        "--no-cov",
        "-p",
        "no:cacheprovider",
        *pytest_args,
    ]
    log(f"pytest: {' '.join(command[3:])}")
    code = subprocess.run(command, cwd=ROOT, env=env, timeout=timeout, check=False).returncode
    # The database-gated tests of the ordinary suite create and drop a schema of their own in this database.
    # They read only their own schema, so the Tier 2 tests that changed the library do not affect them.
    gated = [sys.executable, "-m", "pytest", *DATABASE_TESTS, "--no-cov", "-p", "no:cacheprovider", *pytest_args]
    log(f"pytest: {' '.join(gated[3:])}")
    gated_code = subprocess.run(gated, cwd=ROOT, env=env, timeout=timeout, check=False).returncode
    return code or gated_code


@dataclass
class RunResult:
    version: str
    min_faces: int
    seconds: float
    exit_code: int
    note: str = ""


def one_run(
    spec: VersionSpec,
    min_faces: int,
    args: argparse.Namespace,
    corpus: tier2_corpus.Corpus,
    paths: dict[str, Path],
    results: list[RunResult],
) -> RunResult:
    """Prepare, test, and tear down one project; a signal that lands only in teardown still records this result."""
    started = time.monotonic()
    stack = Stack(spec, f"m{min_faces}", args.command_timeout)
    log(f"run {spec.name} with minimum recognized faces {min_faces}: project {stack.project}")
    note = ""
    code = 1
    cut_short = False
    try:
        stack.up()
        immich_url = f"http://127.0.0.1:{stack.host_port('immich-server', 2283)}"
        database_url = f"postgresql://postgres:{stack.password}@127.0.0.1:{stack.host_port('database', 5432)}/immich"
        ml_url = f"http://127.0.0.1:{stack.host_port('immich-machine-learning', 3003)}"
        immich = Immich(immich_url)
        wait_until("the server to answer ping", immich.ping, args.start_timeout)

        def connect() -> psycopg.Connection[Any]:
            return psycopg.connect(database_url, connect_timeout=5)

        def database_ready() -> bool:
            # The server creates the schema as it starts, so a missing table means the migrations are still running.
            try:
                with connect() as conn, conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM asset_job_status LIMIT 1")
            except psycopg.errors.UndefinedTable:
                return False
            return True

        wait_until("the database schema", database_ready, args.start_timeout)
        wait_until("the machine-learning service to answer ping", lambda: ml_ready(ml_url), args.start_timeout)
        create_admin(immich)
        config = prepare_config(cast("dict[str, Any]", immich.get("/api/admin/config")), min_faces)
        immich.put("/api/admin/config", config)
        version = cast("dict[str, Any]", immich.get("/api/server/version"))
        reported = f"{version['major']}.{version['minor']}.{version['patch']}"
        if reported != spec.reported:
            raise HarnessError(f"the server reports {reported}, not {spec.reported}")
        library = Library(spec, min_faces, immich_url, database_url, ml_url, create_tool_key(immich))
        library.owner_id = str(immich.get("/api/users/me")["id"])
        library.probe_keys = create_probe_keys(immich)
        library.exif_photos = {
            image.key: {
                "orientation": image.exif_orientation,
                "face_center": image.face_center,
                "upright": str(paths[image.key]),
            }
            for image in corpus.images
            if image.exif_orientation is not None
        }
        with tempfile.TemporaryDirectory(prefix="ipm-tier2-exif-") as turned:
            library.assets = upload_corpus(immich, corpus, {**paths, **store_exif_photos(corpus, paths, Path(turned))})
        log(f"uploaded {len(library.assets)} images")
        drain = Drain(immich, connect, len(library.assets))
        wait_until("detection, recognition, and smart search to drain", drain, args.drain_timeout, interval=5.0)
        library.portraits = {image.key: image.identities[0] for image in corpus.images if image.is_portrait}
        library.identities = name_clusters(connect, immich, corpus, library.assets)
        if min_faces > 1:
            split_identity(connect, immich, library)
        with tempfile.TemporaryDirectory(prefix="ipm-tier2-state-") as scratch:
            code = run_suite(library, args.pytest_args, Path(scratch) / "corpus-state.json", args.suite_timeout)
    except KeyboardInterrupt:
        cut_short = True
        raise
    except HarnessError as error:
        note = str(error)
        log(f"harness failure: {note}")
    except subprocess.TimeoutExpired as error:
        note = f"timed out running {error.cmd[:3] if isinstance(error.cmd, list) else error.cmd}"
        log(note)
    finally:
        try:
            with signal_guard():
                try:
                    stack.down()
                except (HarnessError, subprocess.TimeoutExpired) as error:
                    note = f"{note}; {error}".strip("; ")
                    code = code or 1
                    log(f"teardown problem: {error}")
        except KeyboardInterrupt:
            if not cut_short:
                results.append(RunResult(spec.name, min_faces, time.monotonic() - started, code, note))
            raise
    return RunResult(spec.name, min_faces, time.monotonic() - started, code, note)


@contextlib.contextmanager
def signal_guard() -> Generator[None]:
    """Hold signals while teardown runs, then raise the first one that arrived during it.

    A second Ctrl-C then cannot leave the project behind, and a first one is not lost.
    """
    arrived: list[int] = []

    def hold(signum: int, _frame: types.FrameType | None) -> None:
        if not arrived:
            arrived.append(signum)

    previous = {
        sig: signal.signal(sig, hold)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        if signal.getsignal(sig) is not signal.SIG_IGN
    }
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if arrived and not interrupt.received:
        interrupt.received.append(arrived[0])
        raise KeyboardInterrupt


def build_parser(versions: dict[str, VersionSpec]) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--version",
        action="append",
        dest="versions",
        metavar="V",
        help=f"Immich version, one of {', '.join(versions)}; repeatable (default: all)",
    )
    parser.add_argument(
        "--min-faces",
        action="append",
        type=int,
        dest="min_faces",
        metavar="N",
        help="minimum recognized faces; repeatable (default: 1 and 3)",
    )
    parser.add_argument(
        "--start-timeout",
        type=float,
        default=600.0,
        help="bound on the server, database, and machine-learning service coming up, in seconds",
    )
    parser.add_argument(
        "--drain-timeout",
        type=float,
        default=1800.0,
        help="bound on detection, recognition, and smart search finishing, in seconds",
    )
    parser.add_argument("--suite-timeout", type=float, default=900.0, help="bound on one pytest run, in seconds")
    parser.add_argument(
        "--command-timeout", type=float, default=900.0, help="bound on one docker compose command, in seconds"
    )
    parser.add_argument("--manifest", type=Path, default=tier2_corpus.MANIFEST, help="corpus manifest to upload")
    parser.add_argument(
        "--cache-dir", type=Path, default=None, help="corpus cache directory (default: under XDG_CACHE_HOME)"
    )
    parser.add_argument("pytest_args", nargs="*", help="after --, extra arguments for pytest")
    return parser


def main(argv: list[str] | None = None) -> int:
    versions = load_versions()
    args = build_parser(versions).parse_args(argv)
    chosen = args.versions or list(versions)
    unknown = [name for name in chosen if name not in versions]
    if unknown:
        print(
            f"tier2: unknown version {unknown}; add its entry to tests/tier2/versions.json"
            " from its own docker-compose.yml",
            file=sys.stderr,
        )
        return 2
    settings = args.min_faces or [1, 3]
    corpus = tier2_corpus.load_manifest(args.manifest)
    paths = tier2_corpus.fetch_all(corpus, args.cache_dir)
    log(f"corpus: {len(paths)} images verified")
    results: list[RunResult] = []
    try:
        for name in chosen:
            for min_faces in settings:
                results.append(one_run(versions[name], min_faces, args, corpus, paths, results))
    finally:
        for result in results:
            status = "pass" if result.exit_code == 0 and not result.note else "FAIL"
            log(
                f"result {result.version} min-faces {result.min_faces}: {status} in {result.seconds:.0f}s {result.note}"
            )
    return 0 if all(r.exit_code == 0 and not r.note for r in results) else 1


if __name__ == "__main__":
    sys.exit(interrupt.run_interruptible(main, "tier2", (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)))
