"""Real merges and the real loose-face assignment, through the app's own merge flow.

These tests change the library, so they run after the read-only ones (pytest orders the files by name).
"""

from pathlib import Path
from typing import Any

import psycopg
import pytest
from conftest import Tier2, finished, portrait_people

from immich_people_merge import state
from immich_people_merge.immich_client import ImmichClient
from immich_people_merge.merge import MergeEnvironment, MergeManager
from immich_people_merge.postgres_source import PostgresSource
from immich_people_merge.workbench import Workbench


def server_version_or_none(tier2: Tier2) -> str | None:
    """The server version now, read by the same client method the app's write gates use."""
    client = ImmichClient(tier2.url, tier2.api_key)
    try:
        return client.server_version_or_none()
    finally:
        client.close()


@pytest.fixture
def workbench(tier2: Tier2) -> Workbench:
    loaded = Workbench(PostgresSource(tier2.database_url, tier2.owner_id))
    assert loaded.load().state == "ready"
    return loaded


@pytest.fixture
def manager(tier2: Tier2, tmp_path: Path, workbench: Workbench) -> MergeManager:
    permissions = tier2.key_permissions
    return MergeManager(
        workbench,
        MergeEnvironment(
            config_dir=tmp_path,
            settings=lambda: (False, 50),
            permissions=lambda: permissions,
            live_executor=lambda: ImmichClient(tier2.url, tier2.api_key),
            server_version=lambda: server_version_or_none(tier2),
            allow_untested_version=False,
        ),
    )


def test_a_real_merge_moves_every_face_and_writes_the_journal(
    manager: MergeManager, workbench: Workbench, db: psycopg.Connection[Any], tier2: Tier2, tmp_path: Path
) -> None:
    pure = portrait_people(db, tier2)
    candidates = [
        (label, identity["person_id"], [p for p in pure.get(label, set()) if p != identity["person_id"]])
        for label, identity in tier2.identities.items()
        if identity["person_id"] is not None
    ]
    label, anchor, others = max(candidates, key=lambda item: len(item[2]))
    assert others, "no named identity has a second person holding only its own portrait faces"
    sources = sorted(others)[:3]
    with db.cursor() as cur:
        cur.execute('SELECT count(*) FROM asset_face WHERE "personGroupId" = ANY(%s::uuid[])', ([anchor, *sources],))
        expected_faces = int(cur.fetchone()[0])  # pyright: ignore[reportOptionalSubscript]
    started = manager.start(anchor, sources, [])
    assert started["mode"] == "live"
    document = finished(manager.get, started["run_id"])
    assert document["outcome"] == "completed", document
    assert sorted(item["id"] for item in document["merged"]) == sources
    assert document["failed"] == [] and document["not_attempted"] == []
    row = state.get_merge(tmp_path, document["journal_id"])
    assert row is not None
    assert (row["outcome"], row["mode"], row["anchor_id"]) == ("completed", "live", anchor)
    assert sorted(item["id"] for item in row["results"]["merged"]) == sources
    # The refresh a new Workbench read shows what the next real read of Immich shows.
    workbench.refresh()
    view = workbench.merge_view([anchor, *sources], [])
    assert set(view.people) == {anchor}
    assert len(view.people[anchor].face_ids) == expected_faces
    with db.cursor() as cur:
        cur.execute('SELECT count(*) FROM person WHERE "personGroupId" = ANY(%s::uuid[])', (sources,))
        assert cur.fetchone() == (0,), f"{label}: a merged person still exists"
        cur.execute('SELECT count(*) FROM asset_face WHERE "personGroupId" = %s::uuid', (anchor,))
        assert cur.fetchone() == (expected_faces,)


def test_a_face_is_assigned_to_a_person_through_the_real_route(
    manager: MergeManager, db: psycopg.Connection[Any], tier2: Tier2, tmp_path: Path
) -> None:
    pure = portrait_people(db, tier2)
    portrait_label = tier2.portraits
    named = {label: identity["person_id"] for label, identity in tier2.identities.items() if identity["person_id"]}
    with db.cursor() as cur:
        cur.execute(
            'SELECT id::text, "assetId"::text FROM asset_face WHERE "deletedAt" IS NULL AND "personGroupId" IS NULL'
        )
        loose = {str(face): str(asset) for face, asset in cur.fetchall()}
    by_asset = {asset: key for key, asset in tier2.assets.items()}
    pick = next(
        (
            (portrait_label[by_asset[asset]], face)
            for face, asset in sorted(loose.items())
            if by_asset.get(asset) in portrait_label and portrait_label[by_asset[asset]] in named
        ),
        None,
    )
    if pick is None:
        # At minimum recognized faces 1 there are no loose faces.
        # The route is the same for any face.
        # So move a face of one person's portrait to another identity's named person and check Immich took it.
        assert tier2.min_faces == 1, "loose faces exist, but none is a portrait face of a named identity"
        label = next(iter(named))
        donor = next(person for other, people in sorted(pure.items()) if other != label for person in sorted(people))
        with db.cursor() as cur:
            cur.execute(
                'SELECT id::text FROM asset_face WHERE "personGroupId" = %s::uuid ORDER BY id LIMIT 1', (donor,)
            )
            face = str(cur.fetchone()[0])  # pyright: ignore[reportOptionalSubscript]
        target = named[label]
        executor = ImmichClient(tier2.url, tier2.api_key)
        try:
            executor.reassign_face(target, face)
        finally:
            executor.close()
    else:
        label, face = pick
        target = named[label]
        started = manager.start(target, [], [face])
        document = finished(manager.get, started["run_id"])
        assert document["outcome"] == "completed", document
        assert [item["id"] for item in document["merged"]] == [face]
        row = state.get_merge(tmp_path, document["journal_id"])
        assert row is not None and row["outcome"] == "completed"
    with db.cursor() as cur:
        cur.execute('SELECT "personGroupId"::text FROM asset_face WHERE id = %s::uuid', (face,))
        assert cur.fetchone() == (target,)
