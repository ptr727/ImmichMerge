"""What the Tier 2 tests share beside their fixtures: the prepared Immich, its waits, and calls to a running tool."""

import contextlib
import os
import signal
import subprocess
import sys
import types
from collections import defaultdict
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import httpx
import numpy as np
import psycopg
from numpy.typing import NDArray
from PIL import Image
from support import free_port, isolated_environment, run_end, wait_for

from immich_merge import interrupt

TIER2 = Path(__file__).parent / "tier2"
WAIT_SECONDS = 120.0
WAIT_INTERVAL = 0.5
COMPARE_EDGE = 64
STOP_SECONDS = 30
STORE_FACES = (
    'SELECT face.id::text, face."assetId"::text, face."personGroupId"::text, face."boundingBoxX1", '
    'face."boundingBoxY1", face."boundingBoxX2", face."boundingBoxY2", face."imageWidth", face."imageHeight" '
    'FROM asset_face face JOIN asset ON asset.id = face."assetId" '
    'JOIN face_search ON face_search."faceId" = face.id '
    'WHERE face."deletedAt" IS NULL AND face."isVisible" IS TRUE '
    'AND asset.visibility = \'timeline\' AND asset."deletedAt" IS NULL AND face."ownerId" = %s'
)
"""The faces the tool holds of one owner: those Immich counts on its own pages that have an embedding."""


@dataclass(frozen=True)
class Tier2:
    """What the driver prepared."""

    url: str
    api_key: str
    database_url: str
    version: str
    min_faces: int
    state: dict[str, Any]

    @property
    def assets(self) -> dict[str, str]:
        return cast("dict[str, str]", self.state["assets"])

    @property
    def identities(self) -> dict[str, dict[str, Any]]:
        return cast("dict[str, dict[str, Any]]", self.state["identities"])

    @property
    def owner_id(self) -> str:
        """The admin's user id, the owner the Postgres source reads for."""
        return str(self.state["owner_id"])

    @property
    def admin_email(self) -> str:
        return str(self.state["admin_email"])

    @property
    def admin_password(self) -> str:
        return str(self.state["admin_password"])

    @property
    def portraits(self) -> dict[str, str]:
        """Each single-person portrait's image key, mapped to the identity it shows."""
        return cast("dict[str, str]", self.state["portraits"])

    @property
    def exif_photos(self) -> dict[str, dict[str, Any]]:
        """Each image uploaded with turned pixels: its EXIF `orientation`, its `face_center`, and its `upright` file."""
        return cast("dict[str, dict[str, Any]]", self.state["exif_photos"])

    @property
    def key_permissions(self) -> list[str]:
        return cast("list[str]", self.state["key_permissions"])

    @property
    def probe_keys(self) -> dict[str, str]:
        """A key holding only one permission, mapped from that permission, for finding which one a route checks."""
        return cast("dict[str, str]", self.state["probe_keys"])


def call(client: httpx.Client, method: str, path: str, **kwargs: Any) -> Any:
    response = client.request(method, path, **kwargs)
    assert response.is_success, f"{method} {path} answered {response.status_code}: {response.text}"
    return response.json() if response.content else None


def run(tool: httpx.Client, path: str, body: dict[str, Any]) -> dict[str, Any]:
    """Start a run, wait for its end, and return its last state document."""
    started = call(tool, "POST", path, json=body)
    return finished(lambda run_id: call(tool, "GET", f"/api/merge/{run_id}"), started["run_id"])


def first_row(cursor: psycopg.Cursor[Any]) -> tuple[Any, ...]:
    """The next row of a query that must have one."""
    row: tuple[Any, ...] | None = cursor.fetchone()
    assert row is not None
    return row


def finished(get: Callable[[str], dict[str, Any] | None], run_id: str) -> dict[str, Any]:
    """A run's last document, waiting for it as long as a real Immich may take."""
    return run_end(lambda: get(run_id), WAIT_SECONDS, WAIT_INTERVAL)


def settled(what: str, condition: Callable[[], bool]) -> None:
    """Wait for something the tool or Immich does in the background, for as long as a real Immich may take."""
    wait_for(condition, WAIT_SECONDS, what, WAIT_INTERVAL)


@contextlib.contextmanager
def signal_guard() -> Generator[None]:
    """Hold signals while a child starts or a teardown runs, then raise the first one that arrived during it.

    A second Ctrl-C then cannot leave a child or a project behind, and a first one is not lost.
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


def stop_tool(process: subprocess.Popen[bytes]) -> None:
    """Terminate the tool, and kill it where it outlasts that."""
    if process.returncode is not None:
        return
    with signal_guard():
        try:
            process.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(STOP_SECONDS)
        finally:
            if process.returncode is None:
                process.kill()
                process.wait()


@contextlib.contextmanager
def running_tool(
    url: str, api_key: str, database_url: str, folder: Path, extra: Mapping[str, str] | None = None
) -> Generator[httpx.Client]:
    """The tool as its own process, configured as a deployment is, with its scheduled scans off."""
    port = free_port()
    environment = {
        **isolated_environment(os.environ, folder),
        "IMMICH_URL": url,
        "IMMICH_API_KEY": api_key,
        "IMMICH_ADMIN_API_KEY": api_key,
        "DATABASE_URL": database_url,
        "IMMICHMERGE_PORT": str(port),
        "IMMICHMERGE_SCAN_INTERVAL": "0",
        **(extra or {}),
    }
    log = folder / "tool.log"
    process: subprocess.Popen[bytes] | None = None
    try:
        # A raise inside Popen would leave the tool running with nothing bound to stop it.
        with log.open("wb") as output, signal_guard():
            process = subprocess.Popen(
                [sys.executable, "-m", "immich_merge"], env=environment, stdout=output, stderr=subprocess.STDOUT
            )
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60) as client:

            def answers() -> bool:
                assert process.poll() is None, log.read_text()
                try:
                    return client.get("/healthz").is_success
                except httpx.TransportError:
                    return False

            settled("the tool answering", answers)
            yield client
    finally:
        if process is not None:
            # A first signal can raise before the first call holds it, and the second call then stops the tool.
            try:
                stop_tool(process)
            finally:
                stop_tool(process)
                print(log.read_text())


def pixels(image: Image.Image) -> NDArray[np.float64]:
    return np.asarray(image.resize((COMPARE_EDGE, COMPARE_EDGE), Image.Resampling.BOX), dtype=np.float64)


def turn_errors(before: Image.Image, after: Image.Image) -> dict[int, float]:
    """The mean pixel error of each clockwise turn of one grayscale picture against another.

    numpy's `rot90` with a negative count turns clockwise.
    It stands apart from the app's own transposes, so an error in those cannot hide one in the direction.
    """
    first, second = pixels(before), pixels(after)
    return {turn: float(np.abs(np.rot90(first, -turn // 90) - second).mean()) for turn in (0, 90, 180, 270)}


def portrait_people(db: psycopg.Connection[Any], tier2: Tier2) -> dict[str, set[str]]:
    """Each identity's people that hold faces from its single-person portraits and from no other photo."""
    key_of = {asset: key for key, asset in tier2.assets.items()}
    with db.cursor() as cur:
        cur.execute(
            'SELECT "assetId"::text, "personGroupId"::text FROM asset_face '
            'WHERE "deletedAt" IS NULL AND "personGroupId" IS NOT NULL'
        )
        rows = cur.fetchall()
    owners: dict[str, set[str | None]] = defaultdict(set)
    for asset_id, person_id in rows:
        owners[str(person_id)].add(tier2.portraits.get(key_of[str(asset_id)]))
    pure: dict[str, set[str]] = defaultdict(set)
    for person_id, identities in owners.items():
        if len(identities) == 1 and None not in identities:
            (identity,) = identities
            pure[str(identity)].add(person_id)
    return pure
