"""Fixtures for the Tier 2 suite, which runs against a real Immich prepared by scripts/tier2.py.

Every test here is marked `tier2` and is skipped unless the driver's environment is present. An ordinary
`pytest` run therefore stays fast and never needs Docker. The driver passes everything by environment:

- IMMICHMERGE_TEST_IMMICH_URL: the server's base URL
- IMMICHMERGE_TEST_API_KEY: the key holding the permissions the tool needs
- IMMICHMERGE_TEST_DATABASE_URL: the stack's Postgres, which the Postgres source reads
- IMMICHMERGE_TEST_ML_URL: the machine-learning service's base URL
- IMMICHMERGE_TEST_IMMICH_VERSION: the major.minor.patch the server must report
- IMMICHMERGE_TEST_MIN_FACES: the minimum recognized faces the library was recognized with
- IMMICHMERGE_TEST_CORPUS_STATE: a JSON file naming the assets, the people, the probe keys, and the admin's sign-in
"""

import json
import os
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import numpy as np
import psycopg
import pytest
from numpy.typing import NDArray
from PIL import Image
from support import run_end, wait_for

from immich_merge.immich_client import ImmichClient
from immich_merge.postgres_source import PostgresSource
from immich_merge.workbench import Workbench

HERE = Path(__file__).parent
WAIT_SECONDS = 120.0
WAIT_INTERVAL = 0.5
COMPARE_EDGE = 64
STORE_FACES = (
    'SELECT face.id::text, face."assetId"::text, face."personGroupId"::text, face."boundingBoxX1", '
    'face."boundingBoxY1", face."boundingBoxX2", face."boundingBoxY2", face."imageWidth", face."imageHeight" '
    'FROM asset_face face JOIN asset ON asset.id = face."assetId" '
    'JOIN face_search ON face_search."faceId" = face.id '
    'WHERE face."deletedAt" IS NULL AND face."isVisible" IS TRUE '
    'AND asset.visibility = \'timeline\' AND asset."deletedAt" IS NULL AND face."ownerId" = %s'
)
"""The faces the tool holds of one owner: those Immich counts on its own pages that have an embedding."""
REQUIRED = (
    "IMMICHMERGE_TEST_IMMICH_URL",
    "IMMICHMERGE_TEST_API_KEY",
    "IMMICHMERGE_TEST_DATABASE_URL",
    "IMMICHMERGE_TEST_ML_URL",
    "IMMICHMERGE_TEST_IMMICH_VERSION",
    "IMMICHMERGE_TEST_MIN_FACES",
    "IMMICHMERGE_TEST_CORPUS_STATE",
)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Mark every test in this directory tier2, and skip them all when the driver's environment is absent."""
    missing = [name for name in REQUIRED if not os.environ.get(name)]
    skip = pytest.mark.skip(
        reason=f"Tier 2 needs a prepared Immich; run scripts/tier2.py (unset: {', '.join(missing)})"
    )
    for item in items:
        if HERE not in Path(str(item.fspath)).parents:
            continue
        item.add_marker(pytest.mark.tier2)
        if missing:
            item.add_marker(skip)


@dataclass(frozen=True)
class Tier2:
    """What the driver prepared."""

    url: str
    api_key: str
    database_url: str
    ml_url: str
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


@pytest.fixture(scope="session")
def tier2() -> Tier2:
    state = json.loads(Path(os.environ["IMMICHMERGE_TEST_CORPUS_STATE"]).read_text(encoding="utf-8"))
    return Tier2(
        url=os.environ["IMMICHMERGE_TEST_IMMICH_URL"],
        api_key=os.environ["IMMICHMERGE_TEST_API_KEY"],
        database_url=os.environ["IMMICHMERGE_TEST_DATABASE_URL"],
        ml_url=os.environ["IMMICHMERGE_TEST_ML_URL"],
        version=os.environ["IMMICHMERGE_TEST_IMMICH_VERSION"],
        min_faces=int(os.environ["IMMICHMERGE_TEST_MIN_FACES"]),
        state=state,
    )


@pytest.fixture(scope="session")
def database_url(tier2: Tier2) -> str:
    """The stack's Postgres URL, for the schema check and for the Postgres source."""
    return tier2.database_url


@pytest.fixture(scope="session")
def api_key(tier2: Tier2) -> str:
    """The key holding the permissions the tool needs; the driver's own session is never exposed."""
    return tier2.api_key


@pytest.fixture
def client(tier2: Tier2) -> Iterator[ImmichClient]:
    immich = ImmichClient(tier2.url, tier2.api_key)
    yield immich
    immich.close()


@pytest.fixture
def db(tier2: Tier2) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(tier2.database_url, autocommit=True) as conn:
        yield conn


@pytest.fixture
def workbench(tier2: Tier2) -> Workbench:
    loaded = Workbench(PostgresSource(tier2.database_url, tier2.owner_id))
    assert loaded.load().state == "ready"
    return loaded


def finished(get: Callable[[str], dict[str, Any] | None], run_id: str) -> dict[str, Any]:
    """A run's last document, waiting for it as long as a real Immich may take."""
    return run_end(lambda: get(run_id), WAIT_SECONDS, WAIT_INTERVAL)


def settled(what: str, condition: Callable[[], bool]) -> None:
    """Wait for something the tool or Immich does in the background, for as long as a real Immich may take."""
    wait_for(condition, WAIT_SECONDS, what, WAIT_INTERVAL)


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
