"""Merging people and moving faces for real, undoing each through the app's own run, and reading Immich's database.

The test changes the library, so like the other write tests it runs after the read-only ones.
It puts the anchor's name and birth date back before it ends.
"""

from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import psycopg
import pytest
from conftest import Tier2, finished
from support import user_state

from immich_merge import state
from immich_merge.immich_client import ImmichClient, ImmichError
from immich_merge.merge import MergeEnvironment, MergeManager, RunManager
from immich_merge.moves import MOVE, MOVE_UNDO, MoveManager, NewPerson
from immich_merge.undo import HOLDING_NAME, UNDO_KIND, UndoManager
from immich_merge.workbench import Workbench

FIRST_NAME, FIRST_BIRTH, FIRST_COLOR = "Undo Source A", "1990-04-05", "#336699"
PERSON_FIELDS = 'name, "birthDate"::text, "isFavorite", color, "isHidden", "faceAssetId"::text'


def person_rows(db: psycopg.Connection[Any], people: list[str]) -> dict[str, tuple[Any, ...]]:
    with db.cursor() as cur:
        cur.execute(
            f'SELECT "personGroupId"::text, {PERSON_FIELDS} FROM person WHERE "personGroupId" = ANY(%s::uuid[])',
            (people,),
        )
        return {str(row[0]): (row[1] or "", *row[2:]) for row in cur.fetchall()}


def faces_of(db: psycopg.Connection[Any], person: str) -> set[str]:
    with db.cursor() as cur:
        cur.execute(
            'SELECT id::text FROM asset_face WHERE "deletedAt" IS NULL AND "personGroupId" = %s::uuid', (person,)
        )
        return {str(row[0]) for row in cur.fetchall()}


def unassigned(db: psycopg.Connection[Any], faces: list[str]) -> int:
    with db.cursor() as cur:
        cur.execute(
            'SELECT count(*) FROM asset_face WHERE "deletedAt" IS NULL AND "personGroupId" IS NULL '
            "AND id = ANY(%s::uuid[])",
            (faces,),
        )
        return int(cur.fetchone()[0])  # pyright: ignore[reportOptionalSubscript]


def spare_faces(db: psycopg.Connection[Any], avoid: set[str], count: int) -> list[str]:
    """Faces of people outside `avoid`, which a test may take, in a stable order.

    No two share a photo, and no photo holds a face of a person in `avoid`.
    Immich sets a cover by photo and may pick any of the person's faces there, so a test's cover needs one choice.
    """
    with db.cursor() as cur:
        cur.execute(
            'SELECT "personGroupId"::text, "assetId"::text, id::text FROM asset_face WHERE "deletedAt" IS NULL '
            'AND "personGroupId" IS NOT NULL ORDER BY "personGroupId", id'
        )
        rows = cur.fetchall()
    used = {str(asset) for person, asset, _ in rows if str(person) in avoid}
    faces: list[str] = []
    for _, asset, face in rows:
        if len(faces) < count and str(asset) not in used:
            used.add(str(asset))
            faces.append(str(face))
    assert len(faces) == count, "too few faces of other people to build the scenario from"
    return faces


def make_loose(db: psycopg.Connection[Any], client: ImmichClient, faces: list[str]) -> None:
    """Unassign faces by the route the undo relies on: move them to a new person, then delete it."""
    temporary = client.create_person({"name": "tier2 temporary", "isHidden": True})
    for face in faces:
        client.reassign_face(temporary, face)
    client.delete_person(temporary)
    assert unassigned(db, faces) == len(faces)


def make_source(db: psycopg.Connection[Any], client: ImmichClient, faces: list[str]) -> str:
    """A new person holding the given faces, with its feature face set to the first one."""
    person = client.create_person({"name": ""})
    for face in faces:
        client.reassign_face(person, face)
    with db.cursor() as cur:
        cur.execute('SELECT "assetId"::text FROM asset_face WHERE id = %s::uuid', (faces[0],))
        asset = str(cur.fetchone()[0])  # pyright: ignore[reportOptionalSubscript]
    client.update_person(person, {"featureFaceAssetId": asset})
    return person


def test_undoing_a_real_merge_restores_each_person_its_faces_and_the_loose_faces(
    db: psycopg.Connection[Any], tier2: Tier2, tmp_path: Path, workbench: Workbench, client: ImmichClient
) -> None:
    anchor = next(identity["person_id"] for identity in tier2.identities.values() if identity["person_id"] is not None)
    taken = spare_faces(db, {anchor}, 6)
    loose = taken[:2]
    make_loose(db, client, loose)
    sources = [make_source(db, client, taken[2:4]), make_source(db, client, taken[4:6])]
    workbench.refresh()
    first = sources[0]
    anchor_before = person_rows(db, [anchor])[anchor]
    client.update_person(
        first, {"name": FIRST_NAME, "birthDate": FIRST_BIRTH, "isFavorite": True, "color": FIRST_COLOR}
    )
    client.update_person(anchor, {"name": "", "birthDate": None})
    before = person_rows(db, [anchor, *sources])
    assert before[first][:4] == (FIRST_NAME, FIRST_BIRTH, True, FIRST_COLOR)
    assert before[anchor][:2] == ("", None)
    faces_before = {person: faces_of(db, person) for person in (anchor, *sources)}
    permissions = tier2.key_permissions
    environment = MergeEnvironment(
        user=user_state(tmp_path),
        settings=lambda: (False, 50),
        permissions=lambda: permissions,
        live_executor=lambda: ImmichClient(tier2.url, tier2.api_key),
        server_version=client.server_version_or_none,
        allow_untested_version=False,
    )
    manager = MergeManager(workbench, environment)
    undo = UndoManager(workbench, environment, manager.runs)
    try:
        merged = finished(manager.get, manager.start(anchor, sources, loose)["run_id"])
        assert merged["outcome"] == "completed", merged
        assert person_rows(db, sources) == {}
        assert faces_of(db, anchor) >= set().union(*(faces_before[person] for person in (anchor, *sources)), loose)
        assert person_rows(db, [anchor])[anchor][:2] == (FIRST_NAME, FIRST_BIRTH)
        borrowed = sorted(faces_before[first])[0]
        with db.cursor() as cur:
            cur.execute('SELECT "assetId"::text FROM asset_face WHERE id = %s::uuid', (borrowed,))
            borrowed_asset = str(cur.fetchone()[0])  # pyright: ignore[reportOptionalSubscript]
        client.update_person(anchor, {"featureFaceAssetId": borrowed_asset})
        assert person_rows(db, [anchor])[anchor][5] != before[anchor][5]
        document = finished(manager.get, undo.start(str(merged["journal_id"]))["run_id"])
        assert document["kind"] == UNDO_KIND
        assert document["outcome"] == "completed", document
        assert document["failed"] == [] and document["not_attempted"] == [] and document["skipped"] == []
        restored = {item["old_id"]: item["new_id"] for item in document["restored"]}
        assert set(restored) == set(sources)
        assert person_rows(db, sources) == {}
        after = person_rows(db, list(restored.values()))
        for source in sources:
            new_id = restored[source]
            assert new_id != source
            assert faces_of(db, new_id) == faces_before[source]
            assert after[new_id][:5] == before[source][:5], f"fields of {source}"
            assert after[new_id][5] == before[source][5], f"feature face of {source}: {document}"
        assert faces_of(db, anchor) == faces_before[anchor]
        after_anchor = person_rows(db, [anchor])[anchor]
        assert after_anchor[:2] == ("", None)
        assert after_anchor[5] == before[anchor][5], document
        assert document["anchor"]["feature_face"] in ("restored", "unchanged")
        assert document["anchor"]["name"] == "restored" and document["anchor"]["birth_date"] == "restored"
        with db.cursor() as cur:
            cur.execute("SELECT count(*) FROM person WHERE name = %s", (HOLDING_NAME,))
            assert cur.fetchone() == (0,)
        assert document["holding"]["id"] is not None and document["holding"]["deleted"] is True
        assert person_rows(db, [document["holding"]["id"]]) == {}
        assert unassigned(db, loose) == len(loose)
        row = state.get_merge(user_state(tmp_path), document["journal_id"])
        assert row is not None and row["outcome"] == "completed"
        assert state.undo_state(user_state(tmp_path), merged["journal_id"]).finished == document["journal_id"]
    finally:
        client.update_person(anchor, {"name": anchor_before[0], "birthDate": anchor_before[1]})


class LostAnswerClient(ImmichClient):
    """Makes a person for real and then reports a server error, as when the answer to a create is lost."""

    def create_person(self, fields: dict[str, Any]) -> str:
        super().create_person(fields)
        raise ImmichError("Immich answered HTTP 502", 502)


class StoppingClient(ImmichClient):
    """Calls `stop` after each face it moves."""

    stop: Callable[[], None] = staticmethod(lambda: None)

    def reassign_face(self, person_id: str, face_id: str) -> dict[str, Any]:
        answer = super().reassign_face(person_id, face_id)
        self.stop()
        return answer


def test_an_undo_cut_off_twice_is_resumed_onto_the_people_it_already_recreated(
    db: psycopg.Connection[Any],
    tier2: Tier2,
    tmp_path: Path,
    workbench: Workbench,
    client: ImmichClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first undo loses the answer to its first create, and the second is stopped after one face."""
    monkeypatch.setattr("immich_merge.undo.FACE_GROUP", 1)
    anchor = next(identity["person_id"] for identity in tier2.identities.values() if identity["person_id"] is not None)
    taken = spare_faces(db, {anchor}, 5)
    loose = taken[:1]
    make_loose(db, client, loose)
    sources = [make_source(db, client, taken[1:3]), make_source(db, client, taken[3:5])]
    client.update_person(sources[0], {"name": "Undo Source B", "birthDate": FIRST_BIRTH, "color": FIRST_COLOR})
    workbench.refresh()
    anchor_before = person_rows(db, [anchor])[anchor]
    before = person_rows(db, sources)
    faces_before = {person: faces_of(db, person) for person in (anchor, *sources)}
    executor: list[type[ImmichClient]] = [ImmichClient]
    environment = MergeEnvironment(
        user=user_state(tmp_path),
        settings=lambda: (False, 50),
        permissions=lambda: tier2.key_permissions,
        live_executor=lambda: executor[0](tier2.url, tier2.api_key),
        server_version=client.server_version_or_none,
        allow_untested_version=False,
    )
    manager = MergeManager(workbench, environment)
    undo = UndoManager(workbench, environment, manager.runs)

    def stop() -> None:
        running = manager.runs.current()
        assert running is not None
        manager.runs.stop(user_state(tmp_path), running["run_id"])

    monkeypatch.setattr(StoppingClient, "stop", staticmethod(stop))
    merged = finished(manager.get, manager.start(anchor, sources, loose)["run_id"])
    assert merged["outcome"] == "completed", merged
    merge_id = merged["journal_id"]
    outcomes: list[str] = []
    documents: list[dict[str, Any]] = []
    for kind in (LostAnswerClient, StoppingClient, ImmichClient):
        executor[0] = kind
        documents.append(finished(manager.get, undo.start(str(merge_id))["run_id"]))
        outcomes.append(documents[-1]["outcome"])
        if kind is not ImmichClient:
            assert state.undo_state(user_state(tmp_path), merge_id) == state.UndoState(
                None, documents[-1]["journal_id"]
            )
    assert outcomes == ["failed", "stopped", "completed"], documents
    last = documents[-1]
    assert last["resumes"] == [document["journal_id"] for document in documents[:-1]]
    pairs = {(item["old_id"], item["new_id"]) for document in documents for item in document["restored"]}
    restored = dict(pairs)
    assert len(pairs) == 2 and set(restored) == set(sources)
    after = person_rows(db, list(restored.values()))
    for source in sources:
        assert faces_of(db, restored[source]) == faces_before[source]
        assert after[restored[source]] == before[source]
    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM person WHERE name = ANY(%s)", (["Undo Source B"],))
        assert cur.fetchone() == (1,)
        cur.execute("SELECT count(*) FROM person WHERE name = %s", (HOLDING_NAME,))
        assert cur.fetchone() == (0,)
    assert faces_of(db, anchor) == faces_before[anchor]
    assert person_rows(db, [anchor])[anchor] == anchor_before
    assert unassigned(db, loose) == len(loose)
    assert state.undo_state(user_state(tmp_path), merge_id) == state.UndoState(last["journal_id"], None)


def test_a_real_face_move_and_its_undo_put_faces_and_cover_back(
    db: psycopg.Connection[Any], tier2: Tier2, tmp_path: Path, workbench: Workbench, client: ImmichClient
) -> None:
    """A move to an existing person, a named new one, and an unnamed one, each moving the cover face, then undone."""
    # The earlier tests leave faces loose, so this one takes any face, whoever holds it and whether anyone does.
    with db.cursor() as cur:
        cur.execute('SELECT "assetId"::text, id::text FROM asset_face WHERE "deletedAt" IS NULL ORDER BY id')
        taken = list(dict(cur.fetchall()).values())[:5]
    assert len(taken) == 5, "too few photos with a face to build the scenario from"
    source, target = make_source(db, client, taken[:3]), make_source(db, client, taken[3:])
    workbench.refresh()
    permissions = tier2.key_permissions
    environment = MergeEnvironment(
        user=user_state(tmp_path),
        settings=lambda: (False, 50),
        permissions=lambda: permissions,
        live_executor=lambda: ImmichClient(tier2.url, tier2.api_key),
        server_version=client.server_version_or_none,
        allow_untested_version=False,
    )
    runs = RunManager(tmp_path, [MOVE, MOVE_UNDO])
    moves = MoveManager(workbench, environment, runs)
    before = person_rows(db, [source, target])
    faces_before = {person: faces_of(db, person) for person in (source, target)}
    chosen = taken[:2]
    for new_person in (None, NewPerson("Tier2 Moved"), NewPerson(None)):
        move = finished(
            partial(runs.get, user_state(tmp_path)),
            moves.start(source, chosen, None if new_person else target, new_person)["run_id"],
        )
        assert move["outcome"] == "completed", move
        moved_to = move["target_id"]
        assert faces_of(db, moved_to) >= set(chosen)
        assert faces_of(db, source) == faces_before[source] - set(chosen)
        assert person_rows(db, [source])[source][5] != before[source][5]
        if new_person:
            assert person_rows(db, [moved_to])[moved_to][0] == (new_person.name or "")
        undo = finished(partial(runs.get, user_state(tmp_path)), moves.undo(str(move["journal_id"]))["run_id"])
        assert (undo["outcome"], undo["cover"], undo["remaining"]) == ("completed", "restored", 0), undo
        assert faces_of(db, source) == faces_before[source]
        assert person_rows(db, [source])[source][5] == before[source][5], undo
        assert state.move_undo_state(user_state(tmp_path), move["journal_id"]).finished == undo["journal_id"]
        if new_person:
            assert undo["target_emptied"] is True
            assert faces_of(db, moved_to) == set()
            client.delete_person(moved_to)
        else:
            assert faces_of(db, target) == faces_before[target]


def test_a_real_face_move_to_unassigned_and_its_undo(
    db: psycopg.Connection[Any], tier2: Tier2, tmp_path: Path, workbench: Workbench, client: ImmichClient
) -> None:
    """Two faces, the cover among them, are taken off a person by way of a holding person, then put back."""
    with db.cursor() as cur:
        cur.execute('SELECT "assetId"::text, id::text FROM asset_face WHERE "deletedAt" IS NULL ORDER BY id')
        taken = list(dict(cur.fetchall()).values())[:3]
    assert len(taken) == 3, "too few photos with a face to build the scenario from"
    source = make_source(db, client, taken)
    workbench.refresh()
    permissions = tier2.key_permissions
    environment = MergeEnvironment(
        user=user_state(tmp_path),
        settings=lambda: (False, 50),
        permissions=lambda: permissions,
        live_executor=lambda: ImmichClient(tier2.url, tier2.api_key),
        server_version=client.server_version_or_none,
        allow_untested_version=False,
    )
    runs = RunManager(tmp_path, [MOVE, MOVE_UNDO])
    moves = MoveManager(workbench, environment, runs)
    read = partial(runs.get, user_state(tmp_path))
    before = person_rows(db, [source])
    faces_before = faces_of(db, source)
    chosen = taken[:2]

    move = finished(read, moves.start(source, chosen, unassign=True)["run_id"])

    assert (move["outcome"], move["holding"]["deleted"]) == ("completed", True), move
    assert unassigned(db, chosen) == len(chosen)
    assert faces_of(db, source) == faces_before - set(chosen)
    assert person_rows(db, [move["target_id"]]) == {}
    assert person_rows(db, [source])[source][5] != before[source][5]

    undo = finished(read, moves.undo(str(move["journal_id"]))["run_id"])

    assert (undo["outcome"], undo["cover"], undo["remaining"]) == ("completed", "restored", 0), undo
    assert faces_of(db, source) == faces_before
    assert person_rows(db, [source])[source][5] == before[source][5], undo
    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM person WHERE name = %s", (HOLDING_NAME,))
        assert cur.fetchone() == (0,)
    assert state.move_undo_state(user_state(tmp_path), move["journal_id"]).finished == undo["journal_id"]
