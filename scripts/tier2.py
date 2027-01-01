"""Run the Tier 2 suite against a disposable real Immich.

Run it as `uv run python scripts/tier2.py`. For each Immich version and each minimum-recognized-faces setting, it
starts an isolated Compose project and prepares a library from the public-domain corpus. It then runs
`pytest -m tier2` against it and removes the project with `down -v`.
A project name is unique per run and every Compose command
names it, so no other container, network, or volume is ever touched.

A version's run with minimum faces 1 also proves a replay between two libraries.
After its suite, answers are given through the tool and exported.
A second project then holds the same photos with three files rewritten and one left out.
There `scripts/replay.py` brings the library to the answers of the export.

With `--screenshots` it runs no test. It makes the README screenshots from one library of the highest tested version.

Every wait is bounded and ends in one of three outcomes: met, timed out, or the check itself failing.
`--help` lists the options. Section 8 "Tier 2" of ARCHITECTURE.md describes the procedure.
"""

import argparse
import contextlib
import csv
import dataclasses
import hashlib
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
from PIL import ExifTags, Image, ImageEnhance

from immich_merge import interrupt

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
import tier2_corpus
import tier2_support
from synthetic_images import UNDO_ORIENTATION

ROOT = Path(__file__).resolve().parent.parent
TIER2_DIR = ROOT / "tests" / "tier2"
COMPOSE_FILE = TIER2_DIR / "compose.yml"
VERSIONS_FILE = TIER2_DIR / "versions.json"
PROJECT_PREFIX = "ipm-tier2-"
ADMIN_EMAIL = "tier2-admin@example.invalid"
ADMIN_NAME = "Tier 2 Admin"
# Everything the tool calls, and nothing else: the key is the tool's own, never the driver's.
TOOL_KEY_PERMISSIONS = [
    "person.read",
    "person.merge",
    "person.create",
    "person.update",
    "person.delete",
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
PROOF_MIN_FACES = 1
"""The replay proof takes the library of the run at this setting, and recognizes its second library at it."""
ANSWERS_TEST = "tests/tier2/test_tier2_replay_answers.py"
PROOF_TEST = "tests/tier2/test_tier2_replay.py"
FRONTEND = ROOT / "frontend"
SCREENSHOTS_MANIFEST = TIER2_DIR / "screenshots.json"
SCREENSHOT_NAMES = ("pipeline", "workbench", "orientation", "duplicates")
SCREENSHOT_SPEC = "readme.e2e.ts"
WEBP_QUALITY = 80
PLAYWRIGHT_CLI = "node_modules/@playwright/test/cli.js"
# Covers the stop of the tool in running_tool, which a pytest child runs as it cleans up.
CHILD_STOP_SECONDS = 2 * tier2_support.STOP_SECONDS
ROTATION_FILES = ROOT / "scripts" / "rotation_bench_files.jsonl"
ROTATION_MODEL_FILE = "fast-s224-int8.onnx"
BROWSER_PROBE = (
    "require('@playwright/test').chromium.launch({args:['--no-sandbox']}).then(b=>b.close())"
    ".catch(e=>{console.error(e.message);process.exit(1)})"
)


class Outcome(Enum):
    """How a bounded wait ended."""

    MET = "met"
    TIMED_OUT = "timed out"
    CHECK_FAILED = "the check itself failed"


class HarnessError(Exception):
    """A failure of the harness or of the environment it runs in, as opposed to a failing test."""


class MachineLearningNotReady(Exception):  # noqa: N818 - the name is the wait's vocabulary
    """The machine-learning service did not answer its ping."""


class CheckFailed(Exception):  # noqa: N818 - the name is the wait's vocabulary
    """Raised by a wait's check when the check cannot work, as opposed to the condition not holding yet."""


def log(message: str) -> None:
    print(f"[tier2 {time.strftime('%H:%M:%S')}] {message}", flush=True)


def wait_until(what: str, check: Callable[[], bool], timeout: float, interval: float = 2.0) -> None:
    """Poll a check until it holds, the bound passes, or it raises CheckFailed; report which, and raise unless met.

    A connection that is not up yet counts as the condition not holding. A check returns False, or lets
    httpx.TransportError, psycopg.OperationalError, or MachineLearningNotReady out, for that.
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
        except MachineLearningNotReady as error:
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
        }
        self._files = ["-f", str(COMPOSE_FILE)]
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
    api_key: str
    admin_password: str = ""
    assets: dict[str, str] = field(default_factory=lambda: {})
    identities: dict[str, dict[str, Any]] = field(default_factory=lambda: {})
    portraits: dict[str, str] = field(default_factory=lambda: {})
    exif_photos: dict[str, dict[str, Any]] = field(default_factory=lambda: {})
    sha1s: dict[str, str] = field(default_factory=lambda: {})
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
    """Hold once the machine-learning service answers its ping, or raise MachineLearningNotReady naming why not.

    A face or smart search job that runs before it does can end recorded as completed, with no row written.
    """
    with httpx.Client(base_url=url, timeout=httpx.Timeout(10.0, connect=5.0), transport=transport) as client:
        try:
            response = client.get("/ping")
        except httpx.HTTPError as error:
            reason = f"The service is unreachable: {type(error).__name__}"
        else:
            if response.status_code == 200 and response.text.strip().strip('"') == "pong":
                return True
            reason = f"The service answered HTTP {response.status_code} to its ping"
    raise MachineLearningNotReady(f"No machine-learning service answered at: {url} ({reason})")


def prepare_config(config: dict[str, Any], min_faces: int, max_distance: float = MAX_DISTANCE) -> dict[str, Any]:
    """Return the admin config with strict recognition and the unneeded jobs off, touching only keys Immich reports."""
    updated: dict[str, Any] = json.loads(json.dumps(config))
    ml = cast("dict[str, Any]", updated["machineLearning"])
    recognition = cast("dict[str, Any]", ml["facialRecognition"])
    recognition["maxDistance"] = max_distance
    recognition["minFaces"] = min_faces
    for section, name in DISABLED_FEATURES:
        node = cast("dict[str, Any] | None", cast("dict[str, Any]", updated[section]).get(name))
        if isinstance(node, dict) and "enabled" in node:
            node["enabled"] = False
    return updated


def create_admin(immich: Immich) -> str:
    """Sign up the admin, sign the driver in as it, and return its password."""
    password = secrets.token_hex(12)
    immich.post("/api/auth/admin-sign-up", {"email": ADMIN_EMAIL, "name": ADMIN_NAME, "password": password})
    login = immich.post("/api/auth/login", {"email": ADMIN_EMAIL, "password": password})
    immich.http.headers["Authorization"] = f"Bearer {login['accessToken']}"
    return password


def create_key(immich: Immich, name: str, permissions: list[str]) -> str:
    created = immich.post("/api/api-keys", {"name": name, "permissions": permissions})
    return str(created["secret"])


def create_probe_keys(immich: Immich) -> dict[str, str]:
    """Create a key holding only each probe permission, mapped from the permission to the key's secret."""
    return {
        permission: create_key(immich, f"tier2-probe-{permission}", [permission])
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


def upload(immich_url: str, token: str, image: tier2_corpus.CorpusImage, path: Path, filename: str) -> str:
    """Upload one image under the file name and return the asset id Immich assigned."""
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
                "filename": filename,
            },
            files={"assetData": (filename, handle, "image/jpeg")},
        )
    if response.status_code not in (200, 201):
        raise HarnessError(f"upload of {image.key} answered {response.status_code}: {response.text[:300]}")
    body = cast("dict[str, Any]", response.json())
    if body.get("status") not in ("created", "duplicate"):
        raise HarnessError(f"upload of {image.key} answered {body}")
    return str(body["id"])


def upload_corpus(
    immich: Immich, corpus: tier2_corpus.Corpus, paths: dict[str, Path], names: dict[str, str] | None = None
) -> dict[str, str]:
    """Upload every image, named by its manifest key unless `names` gives the key another file name."""
    from concurrent.futures import ThreadPoolExecutor

    token = str(immich.http.headers["Authorization"]).removeprefix("Bearer ")
    base = str(immich.http.base_url).rstrip("/")
    with ThreadPoolExecutor(UPLOAD_WORKERS) as pool:
        futures = {
            image.key: pool.submit(
                upload,
                base,
                token,
                image,
                paths[image.key],
                (names or {}).get(image.key, f"{image.key}{image.extension}"),
            )
            for image in corpus.images
        }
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

    Immich can record a job that throws as completed, so no failed count names it.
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


def retagged(content: bytes) -> bytes:
    """A JPEG with one comment tag more, after its application segments: the same pixels with another SHA-1."""
    if content[:2] != b"\xff\xd8":
        raise HarnessError("only a JPEG can be given a comment tag")
    end = 2
    while content[end] == 0xFF and 0xE0 <= content[end + 1] <= 0xEF:
        end += 2 + int.from_bytes(content[end + 2 : end + 4])
    comment = b"tier2 replay"
    return content[:end] + b"\xff\xfe" + (len(comment) + 2).to_bytes(2) + comment + content[end:]


def second_library(
    corpus: tier2_corpus.Corpus, files: dict[str, Path], proof: Path, folder: Path
) -> tuple[tier2_corpus.Corpus, dict[str, Path]]:
    """The corpus and files of the proof's second library, as the answers step chose them.

    Each file it names as `rewritten` is retagged into `folder`, and the one it names as `missing` is left out.
    """
    chosen = cast("dict[str, Any]", json.loads((proof / "answers.json").read_text(encoding="utf-8")))
    written = dict(files)
    for key in cast("list[str]", chosen["rewritten"]):
        written[key] = folder / f"retagged-{key}.jpg"
        written[key].write_bytes(retagged(files[key].read_bytes()))
    images = tuple(image for image in corpus.images if image.key != chosen["missing"])
    return dataclasses.replace(corpus, images=images), written


def write_table(path: Path, corpus: tier2_corpus.Corpus, sha1s: dict[str, str]) -> None:
    """A key table of the uploaded files, keyed by each corpus image's own SHA-256."""
    with path.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerows((sha1s[image.key], image.sha256) for image in corpus.images)


def suite_environment(library: Library, state_path: Path) -> dict[str, str]:
    """Write what was prepared to the state file, and return the environment the suite reads it with."""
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
                "admin_email": ADMIN_EMAIL,
                "admin_password": library.admin_password,
                "key_permissions": TOOL_KEY_PERMISSIONS,
                "probe_keys": library.probe_keys,
                "identities": library.identities,
            },
            indent=1,
        ),
        encoding="utf-8",
    )
    return {
        **os.environ,
        "IMMICHMERGE_TEST_IMMICH_URL": library.url,
        "IMMICHMERGE_TEST_API_KEY": library.api_key,
        "IMMICHMERGE_TEST_DATABASE_URL": library.database_url,
        "IMMICHMERGE_TEST_IMMICH_VERSION": library.version.reported,
        "IMMICHMERGE_TEST_MIN_FACES": str(library.min_faces),
        "IMMICHMERGE_TEST_CORPUS_STATE": str(state_path),
    }


def run_child(
    command: list[str], *, cwd: Path, env: dict[str, str], timeout: float, grace: float = CHILD_STOP_SECONDS
) -> int:
    """Run a child to its exit status, and on a timeout or an interrupt let it clean up before it is killed."""
    process: subprocess.Popen[bytes] | None = None
    try:
        # A raise inside Popen would leave a child that no Ctrl-C reaches, in its session of its own.
        with signal_guard():
            process = subprocess.Popen(command, cwd=cwd, env=env, start_new_session=True)
        return process.wait(timeout)
    finally:
        if process is not None:
            # A first signal can raise before the first call holds it, and the second call then stops the child.
            try:
                stop_child(process, grace)
            finally:
                stop_child(process, grace)


def stop_child(process: subprocess.Popen[bytes], grace: float) -> None:
    """Send one SIGINT, wait out the cleanup, then kill what is left of the child's process group."""
    if sys.platform == "win32" or process.returncode is not None:
        return
    with signal_guard():
        try:
            process.send_signal(signal.SIGINT)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(grace)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def run_pytest(arguments: list[str], env: dict[str, str], timeout: float) -> int:
    command = [sys.executable, "-m", "pytest", *arguments]
    log(f"pytest: {' '.join(command[3:])}")
    return run_child(command, cwd=ROOT, env=env, timeout=timeout)


def run_suite(library: Library, pytest_args: list[str], state_path: Path, timeout: float) -> int:
    env = suite_environment(library, state_path)
    suite = ["tests/tier2", "-m", "tier2", "-rP", "--no-cov", "-p", "no:cacheprovider", *pytest_args]
    code = run_pytest(suite, env, timeout)
    # The database-gated tests of the ordinary suite create and drop a schema of their own in this database.
    # They read only their own schema, so the Tier 2 tests that changed the library do not affect them.
    gated_code = run_pytest([*DATABASE_TESTS, "--no-cov", "-p", "no:cacheprovider", *pytest_args], env, timeout)
    return code or gated_code


def run_proof_step(
    test: str, variable: str, result: str, library: Library, proof: Path, state_path: Path, timeout: float
) -> int:
    """Run one file of the replay proof, which skips itself without its variable and writes `result` when done."""
    env = {**suite_environment(library, state_path), variable: str(proof)}
    code = run_pytest([test, "-rP", "--no-cov", "-p", "no:cacheprovider"], env, timeout)
    if code == 0 and not (proof / result).is_file():
        raise HarnessError(f"{test} passed without writing {result}, so it did not run")
    return code


@dataclass(frozen=True)
class Screenshots:
    """The screenshot manifest, and where the pictures go."""

    corpus: tier2_corpus.Corpus
    turned: str
    clockwise: int
    copied: str
    brightness: float
    crop: float
    max_distance: float
    output: Path = Path()
    model: Path = Path()

    @property
    def copy_key(self) -> str:
        return f"{self.copied}-copy"


def load_screenshots(path: Path = SCREENSHOTS_MANIFEST) -> Screenshots:
    """Read the screenshot manifest, and refuse a turned or copied photo that it does not list."""
    corpus = tier2_corpus.load_manifest(path)
    document = cast("dict[str, Any]", json.loads(path.read_text(encoding="utf-8")))
    turned, copied = document["turned"], document["copied"]
    keys = {image.key for image in corpus.images}
    unknown = [entry["key"] for entry in (turned, copied) if entry["key"] not in keys]
    if unknown:
        raise ValueError(f"the screenshot manifest turns or copies an image it does not list: {unknown}")
    return Screenshots(
        corpus,
        str(turned["key"]),
        int(turned["clockwise"]),
        str(copied["key"]),
        float(copied["brightness"]),
        float(copied["crop"]),
        float(document["max_distance"]),
    )


def stage_screenshots(
    shots: Screenshots, paths: dict[str, Path], folder: Path
) -> tuple[tier2_corpus.Corpus, dict[str, Path], dict[str, str]]:
    """The images to upload, their files, and their neutral file names, with the turned photo and the copy made."""
    files = dict(paths)
    clockwise = {
        90: Image.Transpose.ROTATE_270,
        180: Image.Transpose.ROTATE_180,
        270: Image.Transpose.ROTATE_90,
    }[shots.clockwise]
    files[shots.turned] = folder / "turned.jpg"
    with Image.open(paths[shots.turned]) as upright:
        upright.transpose(clockwise).save(files[shots.turned], "JPEG", quality=95)
    images: list[tier2_corpus.CorpusImage] = []
    for image in shots.corpus.images:
        images.append(image)
        if image.key != shots.copied:
            continue
        files[shots.copy_key] = folder / "copy.jpg"
        with Image.open(paths[image.key]) as original:
            margin_x, margin_y = round(original.width * shots.crop), round(original.height * shots.crop)
            cropped = original.crop((margin_x, margin_y, original.width - margin_x, original.height - margin_y))
            ImageEnhance.Brightness(cropped).enhance(shots.brightness).save(files[shots.copy_key], "JPEG", quality=90)
        images.append(dataclasses.replace(image, key=shots.copy_key))
    names = {image.key: f"photo-{number:02d}.jpg" for number, image in enumerate(images, start=1)}
    return dataclasses.replace(shots.corpus, images=tuple(images)), files, names


def highest_version(versions: dict[str, VersionSpec]) -> VersionSpec:
    """The highest tested version, leaving out an entry that repeats a version on another database."""
    plain = [spec for spec in versions.values() if spec.name == spec.reported]
    return max(plain, key=lambda spec: tuple(int(part) for part in spec.reported.split(".")))


def screenshot_prerequisites() -> None:
    """Refuse to start where the frontend is not built or the browser does not start."""
    if not (FRONTEND / "dist" / "index.html").is_file():
        raise HarnessError("frontend/dist is missing: run `npm ci` and `npm run build` in frontend/")
    remedy = "run `npm ci` and `npx playwright install --with-deps chromium` in frontend/"
    try:
        probe = subprocess.run(
            ["node", "-e", BROWSER_PROBE], cwd=FRONTEND, capture_output=True, text=True, timeout=120, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise HarnessError(f"the Playwright browser cannot be checked, {remedy}: {error}") from error
    if probe.returncode != 0:
        raise HarnessError(f"the Playwright browser does not start, {remedy}: {probe.stderr.strip()[:800]}")


def rotation_model_file(cache: Path) -> Path:
    """The rotation model the image ships, downloaded and verified by its row in the table of pinned files."""
    rows = [json.loads(line) for line in ROTATION_FILES.read_text(encoding="utf-8").splitlines()]
    row = next(row for row in rows if row["file"] == ROTATION_MODEL_FILE)
    url = f"{row['source']}/resolve/{row['revision']}/{row['file']}"
    return tier2_corpus.fetch_verified(url, row["sha256"], cache / row["file"], row["file"])


def compress_screenshots(folder: Path) -> None:
    """Write a WebP copy of each screenshot beside it."""
    for name in SCREENSHOT_NAMES:
        png = folder / f"{name}.png"
        if not png.is_file():
            raise HarnessError(f"the spec passed without writing {png.name}")
        with Image.open(png) as image:
            image.convert("RGB").save(png.with_suffix(".webp"), "WEBP", quality=WEBP_QUALITY, method=6)
        log(f"{png.name}: {png.stat().st_size} bytes, WebP {png.with_suffix('.webp').stat().st_size} bytes")


def take_screenshots(library: Library, shots: Screenshots, timeout: float) -> int:
    """Start the tool on the prepared library, run the screenshot spec against it, and compress what it wrote."""
    shots.output.mkdir(parents=True, exist_ok=True)
    # A picture of an earlier run must not pass for one of this run.
    for name in SCREENSHOT_NAMES:
        for suffix in (".png", ".webp"):
            (shots.output / f"{name}{suffix}").unlink(missing_ok=True)
    extra = {
        "IMMICHMERGE_STATIC_DIR": str(FRONTEND / "dist"),
        "IMMICHMERGE_ROTATION_MODEL": str(shots.model),
    }
    with (
        tempfile.TemporaryDirectory(prefix="ipm-tier2-tool-") as folder,
        tier2_support.running_tool(library.url, library.api_key, library.database_url, Path(folder), extra) as client,
    ):
        env = {
            **os.environ,
            "E2E_README_URL": str(client.base_url).rstrip("/"),
            "E2E_README_TURNED": library.assets[shots.turned],
            "E2E_README_TURN": str(360 - shots.clockwise),
            "E2E_README_PAIR": ",".join((library.assets[shots.copied], library.assets[shots.copy_key])),
            "E2E_OUT": str(shots.output),
        }
        command = ["node", PLAYWRIGHT_CLI, "test", SCREENSHOT_SPEC]
        code = run_child(command, cwd=FRONTEND, env=env, timeout=timeout)
    if code == 0:
        compress_screenshots(shots.output)
    return code


@dataclass
class RunResult:
    version: str
    what: str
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
    proof: Path | None = None,
    second: bool = False,
    shots: Screenshots | None = None,
) -> RunResult:
    """Prepare, test, and tear down one project; a signal that lands only in teardown still records this result.

    With a `proof` folder the run takes part in the replay proof.
    It gives the answers after its suite, a failed one too, so that one run shows what the proof does.
    As the `second` library it holds the altered corpus, names nobody, and runs the proof alone.
    With `shots` it prepares the screenshot library and takes the screenshots in place of the suite.
    """
    started = time.monotonic()
    what = "replay proof" if second else "screenshots" if shots else f"min-faces {min_faces}"
    stack = Stack(spec, "replay" if second else f"m{min_faces}", args.command_timeout)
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
        admin_password = create_admin(immich)
        config = prepare_config(
            cast("dict[str, Any]", immich.get("/api/admin/config")),
            min_faces,
            shots.max_distance if shots else MAX_DISTANCE,
        )
        immich.put("/api/admin/config", config)
        version = cast("dict[str, Any]", immich.get("/api/server/version"))
        reported = f"{version['major']}.{version['minor']}.{version['patch']}"
        if reported != spec.reported:
            raise HarnessError(f"the server reports {reported}, not {spec.reported}")
        library = Library(
            spec, min_faces, immich_url, database_url, create_key(immich, "tier2-tool", TOOL_KEY_PERMISSIONS)
        )
        library.admin_password = admin_password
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
            files = {**paths, **store_exif_photos(corpus, paths, Path(turned))}
            names = None
            if shots is not None:
                corpus, files, names = stage_screenshots(shots, files, Path(turned))
            if second:
                assert proof is not None
                corpus, files = second_library(corpus, files, proof, Path(turned))
            library.sha1s = {
                image.key: hashlib.sha1(files[image.key].read_bytes()).hexdigest() for image in corpus.images
            }
            library.assets = upload_corpus(immich, corpus, files, names)
        log(f"uploaded {len(library.assets)} images")
        drain = Drain(immich, connect, len(library.assets))
        wait_until("detection, recognition, and smart search to drain", drain, args.drain_timeout, interval=5.0)
        library.portraits = {image.key: image.identities[0] for image in corpus.images if image.is_portrait}
        if not second:
            library.identities = name_clusters(connect, immich, corpus, library.assets)
            if min_faces > 1:
                split_identity(connect, immich, library)
        if proof is not None:
            write_table(proof / ("import_keys.csv" if second else "export_keys.csv"), corpus, library.sha1s)
        with tempfile.TemporaryDirectory(prefix="ipm-tier2-state-") as scratch:
            state_path = Path(scratch) / "corpus-state.json"
            timeout = args.suite_timeout
            if shots is not None:
                code = take_screenshots(library, shots, timeout)
            elif second:
                assert proof is not None
                variable = "IMMICHMERGE_TEST_REPLAY_PROOF"
                code = run_proof_step(PROOF_TEST, variable, "proved", library, proof, state_path, timeout)
            else:
                code = run_suite(library, args.pytest_args, state_path, timeout)
                if proof is not None:
                    variable = "IMMICHMERGE_TEST_REPLAY_ANSWERS"
                    answered = run_proof_step(
                        ANSWERS_TEST, variable, "export.json", library, proof, state_path, timeout
                    )
                    code = code or answered
    except KeyboardInterrupt:
        cut_short = True
        raise
    except HarnessError as error:
        note = str(error)
        log(f"harness failure: {note}")
    except subprocess.TimeoutExpired as error:
        cmd = cast("list[str] | str", error.cmd)
        note = f"timed out running {cmd[:3] if isinstance(cmd, list) else cmd}"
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
                results.append(RunResult(spec.name, what, time.monotonic() - started, code, note))
            raise
    return RunResult(spec.name, what, time.monotonic() - started, code, note)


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
        # Raised here so that an error from the block does not swallow the signal.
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
    parser.add_argument(
        "--screenshots",
        type=Path,
        metavar="DIR",
        help="write the README screenshots into DIR, from their own manifest, and run no test;"
        " needs frontend/dist and the Playwright browser",
    )
    parser.add_argument("pytest_args", nargs="*", help="after --, extra arguments for pytest")
    return parser


def report(results: list[RunResult]) -> int:
    for result in results:
        status = "pass" if result.exit_code == 0 and not result.note else "FAIL"
        log(f"result {result.version} {result.what}: {status} in {result.seconds:.0f}s {result.note}")
    return 0 if all(r.exit_code == 0 and not r.note for r in results) else 1


def screenshots_run(args: argparse.Namespace, versions: dict[str, VersionSpec]) -> int:
    try:
        screenshot_prerequisites()
    except HarnessError as error:
        print(f"tier2: {error}", file=sys.stderr)
        return 2
    shots = load_screenshots()
    paths = tier2_corpus.fetch_all(shots.corpus, args.cache_dir)
    model = rotation_model_file(args.cache_dir or tier2_corpus.cache_dir())
    log(f"screenshots: {len(paths)} images and the rotation model verified")
    shots = dataclasses.replace(shots, output=args.screenshots.resolve(), model=model)
    results: list[RunResult] = []
    try:
        results.append(one_run(highest_version(versions), 1, args, shots.corpus, paths, results, shots=shots))
    finally:
        code = report(results)
    return code


def main(argv: list[str] | None = None) -> int:
    versions = load_versions()
    parser = build_parser(versions)
    args = parser.parse_args(argv)
    if args.screenshots is not None:
        given = args.versions or args.min_faces or args.pytest_args or args.manifest != tier2_corpus.MANIFEST
        if given:
            parser.error("--screenshots takes no --version, --min-faces, --manifest, or pytest arguments")
        return screenshots_run(args, versions)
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
    if PROOF_MIN_FACES not in settings:
        log(f"the replay proof is left out: it needs the run with minimum recognized faces {PROOF_MIN_FACES}")
    try:
        for name in chosen:
            spec = versions[name]
            for min_faces in settings:
                if min_faces != PROOF_MIN_FACES:
                    results.append(one_run(spec, min_faces, args, corpus, paths, results))
                    continue
                with tempfile.TemporaryDirectory(prefix="ipm-tier2-replay-") as folder:
                    proof = Path(folder)
                    results.append(one_run(spec, min_faces, args, corpus, paths, results, proof))
                    if (proof / "export.json").is_file():
                        results.append(one_run(spec, min_faces, args, corpus, paths, results, proof, second=True))
                    else:
                        log(f"{name}: the replay proof is left out, since the answers step wrote no export")
    finally:
        code = report(results)
    return code


if __name__ == "__main__":
    sys.exit(interrupt.run_interruptible(main, "tier2", (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)))
