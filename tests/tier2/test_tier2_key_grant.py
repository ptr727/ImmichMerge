"""Granting a real Immich key a permission it lacks, through a sign-in of its owner."""

from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from support import make_env
from tier2_support import Tier2

from immich_merge.api import Dependencies, create_app
from immich_merge.config import SettingsStore
from immich_merge.immich_client import ImmichClient

HELD = ["asset.view"]


def test_a_grant_adds_a_permission_that_immich_then_reports(tier2: Tier2, tmp_path: Path) -> None:
    """The key is the test's own, made and deleted here, so the suite's keys stay as the driver made them."""
    owner = {"email": tier2.admin_email, "password": tier2.admin_password}
    with httpx.Client(base_url=tier2.url, timeout=30.0) as immich:
        token = immich.post("/api/auth/login", json=owner).raise_for_status().json()["accessToken"]
        immich.headers["Authorization"] = f"Bearer {token}"
        made = immich.post("/api/api-keys", json={"name": "tier2 key grant", "permissions": HELD})
        secret, key_id = made.raise_for_status().json()["secret"], made.json()["id"]
        try:
            env = make_env(tmp_path, immich_url=tier2.url, api_key=secret)
            client = TestClient(create_app(Dependencies(env=env, settings=SettingsStore(env.config_dir))))
            answer = client.post("/api/key/permissions", json={**owner, "permissions": ["person.merge"]})
            assert answer.status_code == 200, answer.text
            reader = ImmichClient(tier2.url, secret)
            try:
                held = reader.api_key_info().permissions
            finally:
                reader.close()
            assert held is not None
            assert sorted(held) == ["asset.view", "person.merge"]
            assert sorted(answer.json()["permissions"]) == sorted(held)
        finally:
            immich.delete(f"/api/api-keys/{key_id}").raise_for_status()
            immich.post("/api/auth/logout").raise_for_status()
