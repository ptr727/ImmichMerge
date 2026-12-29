"""Signing in against a real Immich, with the admin the driver signed up."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from support import make_env
from tier2_support import Tier2

from immich_merge.api import Dependencies, create_app
from immich_merge.config import SettingsStore
from immich_merge.immich_client import ImmichClient, ImmichError


def test_the_admin_signs_in_and_a_wrong_password_is_refused(tier2: Tier2, tmp_path: Path) -> None:
    env = make_env(tmp_path, immich_url=tier2.url, api_key=tier2.api_key, sign_in=True)
    client = TestClient(create_app(Dependencies(env=env, settings=SettingsStore(env.config_dir))))
    refused = client.post("/api/session", json={"email": tier2.admin_email, "password": "not-the-password"})
    assert refused.status_code == 401
    assert client.get("/api/status").status_code == 401
    accepted = client.post("/api/session", json={"email": tier2.admin_email, "password": tier2.admin_password})
    assert accepted.status_code == 200, accepted.text
    assert client.get("/api/status").status_code == 200


def test_immich_ends_the_session_a_sign_in_opened(tier2: Tier2) -> None:
    immich = ImmichClient(tier2.url, None)
    try:
        login = immich.login(tier2.admin_email, tier2.admin_password)
        assert login.is_admin
        immich.logout(login.token)
        with pytest.raises(ImmichError) as ended:
            immich.logout(login.token)
        assert ended.value.status == 401
    finally:
        immich.close()
