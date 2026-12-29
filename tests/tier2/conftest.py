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
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from support import free_port, isolated_environment
from tier2_support import Tier2, settled

from immich_merge.immich_client import ImmichClient
from immich_merge.postgres_source import PostgresSource
from immich_merge.workbench import Workbench

HERE = Path(__file__).parent
STOP_SECONDS = 30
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


@pytest.fixture
def tool(tier2: Tier2, tmp_path: Path) -> Iterator[httpx.Client]:
    """The tool as its own process, configured as a deployment is, with its scheduled scans off."""
    port = free_port()
    environment = {
        **isolated_environment(os.environ, tmp_path),
        "IMMICH_URL": tier2.url,
        "IMMICH_API_KEY": tier2.api_key,
        "IMMICH_ADMIN_API_KEY": tier2.api_key,
        "DATABASE_URL": tier2.database_url,
        "IMMICHMERGE_PORT": str(port),
        "IMMICHMERGE_SCAN_INTERVAL": "0",
    }
    log = tmp_path / "tool.log"
    with log.open("wb") as output:
        process = subprocess.Popen(
            [sys.executable, "-m", "immich_merge"], env=environment, stdout=output, stderr=subprocess.STDOUT
        )
    try:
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
        process.terminate()
        try:
            process.wait(STOP_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        print(log.read_text())
