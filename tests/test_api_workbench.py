import asyncio
import io
import threading
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import psycopg
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from stub_immich import STUB_USER_ID, HeldSource, StubImmich
from support import KEY, URL, library_stub, make_app
from synthetic import Corpus
from synthetic_images import identity_look

from immich_people_merge import state
from immich_people_merge.api import VERSION_FAILURE_TTL, VERSION_TTL, Dependencies, VersionCache
from immich_people_merge.candidates import CandidateEngine
from immich_people_merge.face_store import (
    AssetEdit,
    AssignmentSnapshot,
    EditStep,
    FaceSnapshot,
    FaceSource,
    FaceStore,
    FixtureSource,
)
from immich_people_merge.fingerprint import edits_fingerprint
from immich_people_merge.immich_client import ImmichClient
from immich_people_merge.media import CROP_RULES_VERSION
from immich_people_merge.state import NewChange
from immich_people_merge.workbench import Searched, Workbench


def image_calls(stub: StubImmich) -> int:
    return sum(1 for request in stub.requests if "/api/assets/" in request.url.path)


def test_store_status_and_counts(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    body = client.get("/api/store").json()
    assert body["state"] == "ready"
    assert body["faces"] == len(corpus.faces.face_ids)
    assert body["people"] == len(corpus.assignments.people)
    assert body["named_people"] == 6
    assert body["dimension"] == 256
    assert set(body) == {
        "state",
        "error",
        "faces",
        "people",
        "named_people",
        "loose_faces",
        "dimension",
        "assignment_generation",
        "expected_faces",
    }
    assert body["expected_faces"] is None


ROUTES = [
    "/api/people",
    "/api/people/x",
    "/api/people/x/faces",
    "/api/candidates?anchor=x",
    "/api/assets/x/faces",
    "/img/face/x",
    "/img/asset/x",
]


@pytest.mark.parametrize("route", ROUTES)
def test_not_ready_answers_503_with_state(tmp_path: Path, corpus: Corpus, route: str) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus), Workbench(None, "reading faces is not built"))
    response = client.get(route)
    assert response.status_code == 503
    assert response.json() == {"detail": {"state": "unconfigured", "error": "reading faces is not built"}}
    assert client.get("/api/store").json()["error"] == "reading faces is not built"
    assert client.post("/api/refresh", json={}).status_code == 503


def test_refresh_after_a_failed_load_restarts_it(tmp_path: Path, corpus: Corpus) -> None:
    source = FixtureSource(corpus.faces, corpus.assignments)
    state = {"fail": True}

    class Flaky:
        def load_faces(
            self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None
        ) -> FaceSnapshot:
            if state["fail"]:
                state["fail"] = False
                raise RuntimeError("database is gone")
            return source.load_faces(checkpoint, expect)

        def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
            return source.load_faces_by_id(face_ids)

        def load_person_faces(self, person_ids: Sequence[str]) -> Mapping[str, Sequence[str]]:
            return source.load_person_faces(person_ids)

        def load_assignments(self) -> AssignmentSnapshot:
            return source.load_assignments()

    bench = Workbench(Flaky())
    client, _ = make_app(tmp_path, library_stub(corpus), bench)
    assert bench.load().state == "error"
    assert client.get("/api/store").json()["state"] == "error"
    assert client.get("/api/people").status_code == 503
    assert client.post("/api/refresh", json={}).json()["state"] in ("loading", "ready")
    assert bench.wait(10)
    assert client.get("/api/store").json()["state"] == "ready"
    assert client.get("/api/people").status_code == 200


def test_people_listing_search_and_paging(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    body = client.get("/api/people").json()
    assert body["total"] == len(corpus.assignments.people)
    assert len(body["people"]) == 50
    first = body["people"][0]
    assert set(first) == {"id", "name", "is_hidden", "face_count", "thumbnail_face_id"}
    assert first["name"] == "Person 0"
    assert len(client.get("/api/people?limit=3").json()["people"]) == 3
    found = client.get("/api/people?q=PERSON 2").json()
    assert found["total"] >= 1
    assert all("person 2" in person["name"].lower() for person in found["people"])
    assert client.get(f"/api/people?q={first['id']}").json()["total"] == 1


@pytest.mark.parametrize("limit", [0, 501, -1, "many"])
def test_people_limit_bounds(tmp_path: Path, corpus: Corpus, limit: object) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    assert client.get(f"/api/people?limit={limit}").status_code == 422
    assert client.get("/api/people?limit=500").status_code == 200
    assert client.get("/api/people?limit=1").status_code == 200


def test_one_person_and_404(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    person = corpus.largest_person[0]
    body = client.get(f"/api/people/{person}").json()
    assert body["id"] == person
    assert body["name"] == "Person 0"
    assert client.get("/api/people/nobody").status_code == 404
    assert client.get("/api/people/nobody/faces").status_code == 404


def test_person_faces_default_and_near(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    person = corpus.largest_person[0]
    body = client.get(f"/api/people/{person}/faces?limit=1000").json()
    assert body["person_id"] == person
    assert body["total"] == len(body["faces"])
    face = body["faces"][0]
    assert set(face) == {"id", "asset_id", "box", "image_width", "image_height", "photo_date"}
    assert len(face["box"]) == 4
    datetime.fromisoformat(face["photo_date"])
    dates = [item["photo_date"] for item in body["faces"]]
    assert dates == sorted(dates)
    near = client.get(f"/api/people/{person}/faces", params={"near": dates[-1], "limit": 2}).json()
    assert near["faces"][0]["photo_date"] == dates[-1]
    assert len(near["faces"]) == 2
    assert near["total"] == body["total"]
    assert client.get(f"/api/people/{person}/faces?near=yesterday").status_code == 422
    assert client.get(f"/api/people/{person}/faces?limit=0").status_code == 422


def test_candidates_match_the_engine(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    client, _ = make_app(tmp_path, stub)
    anchor = corpus.largest_person[0]
    body = client.get("/api/candidates", params={"anchor": anchor, "cap": 0.4}).json()
    expected = CandidateEngine(FaceStore.from_source(stub.face_source())).search(anchor, 0.4)
    assert body["anchor_id"] == anchor
    assert body["cap"] == 0.4
    assert body["method"] == expected.method
    assert body["anchor_faces"] == expected.anchor_faces
    assert body["candidate_faces"] == expected.candidate_faces
    assert body["survivors"] == expected.survivors
    assert body["assignment_generation"] == 0
    assert body["seconds"] >= 0
    assert len(body["candidates"]) == len(expected.candidates) > 0
    for row, candidate in zip(body["candidates"], expected.candidates, strict=True):
        assert row == {
            "kind": candidate.kind,
            "id": candidate.id,
            "person_id": candidate.person_id,
            "name": candidate.name,
            "is_hidden": candidate.is_hidden,
            "face_count": candidate.face_count,
            "best_distance": candidate.best_distance,
            "best_face": {
                "id": candidate.best_face.id,
                "asset_id": candidate.best_face.asset_id,
                "box": list(candidate.best_face.box),
            },
            "anchor_face_id": candidate.anchor_face_id,
            "in_cap_count": candidate.in_cap_count,
            "photo_date": candidate.photo_date.isoformat(),
            "co_occurrence": candidate.co_occurrence,
            "in_cap_distances": list(candidate.in_cap_distances),
            "known_companions": candidate.known_companions,
        }


def test_candidates_cap_defaults_to_the_setting_and_is_bounded(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    anchor = corpus.largest_person[0]
    assert client.get("/api/candidates", params={"anchor": anchor}).json()["cap"] == 0.6
    assert client.get("/api/candidates", params={"anchor": anchor, "cap": 1}).status_code == 200
    for cap in ("0", "-0.1", "1.01", "2", "abc"):
        assert client.get("/api/candidates", params={"anchor": anchor, "cap": cap}).status_code == 422
    assert client.get("/api/candidates").status_code == 422
    assert client.get("/api/candidates?anchor=nobody").status_code == 404


def test_settings_refuse_a_cap_the_query_would_refuse(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    assert client.put("/api/settings", json={"default_distance_cap": 3.0}).status_code == 422


def test_a_search_sees_a_merge_made_through_immich(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    client, _ = make_app(tmp_path, stub)
    anchor = corpus.largest_person[0]
    before = client.get("/api/candidates", params={"anchor": anchor, "cap": 0.6}).json()
    absorbed = next(row for row in before["candidates"] if row["kind"] == "person")
    ImmichClient(URL, KEY, transport=stub.transport()).merge_people([anchor, absorbed["person_id"]])
    after = client.get("/api/candidates", params={"anchor": anchor, "cap": 0.6}).json()
    assert absorbed["person_id"] not in {row["person_id"] for row in after["candidates"]}
    assert after["anchor_faces"] == before["anchor_faces"] + absorbed["face_count"]
    assert after["assignment_generation"] == 1


def test_refresh_rereads_assignments(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    client, _ = make_app(tmp_path, stub)
    assert client.post("/api/refresh", json={}).json()["assignment_generation"] == 0
    people = client.get("/api/people?limit=500").json()["people"]
    ImmichClient(URL, KEY, transport=stub.transport()).merge_people([people[-1]["id"], people[-2]["id"]])
    body = client.post("/api/refresh", json={}).json()
    assert body["assignment_generation"] == 1
    assert body["people"] == len(corpus.assignments.people) - 1
    assert client.get(f"/api/people/{people[-2]['id']}").status_code == 404


@pytest.mark.parametrize("failing", ["load_assignments", "load_person_faces"])
def test_a_failed_database_read_answers_502_with_its_reason(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """A merge start reads the assignments and then every face of its people, and a refresh only the assignments."""
    source = FixtureSource(corpus.faces, corpus.assignments)
    bench = Workbench(source)
    assert bench.load().state == "ready"
    client, _ = make_app(tmp_path, library_stub(corpus), bench)
    anchor, other = (person["id"] for person in client.get("/api/people").json()["people"][:2])

    def down(*_args: object) -> None:
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(source, failing, down)
    merge = {"anchor_id": anchor, "person_ids": [other], "face_ids": []}
    answers = [client.post("/api/merge", json=merge)]
    if failing == "load_assignments":
        answers.append(client.post("/api/refresh", json={}))
    for answer in answers:
        assert answer.status_code == 502
        assert answer.json() == {"detail": "Reading Immich's database failed: OperationalError"}
    assert client.get("/api/merges").json() == []
    monkeypatch.undo()
    assert client.post("/api/refresh", json={}).json()["state"] == "ready"
    assert client.post("/api/merge", json=merge).status_code == 202


def test_asset_faces(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    faces = corpus.faces
    asset = faces.assets[int(faces.face_asset[0])]
    body = client.get(f"/api/assets/{asset.id}/faces").json()
    assert body["asset_id"] == asset.id
    assert body["photo_date"] == asset.local_datetime.isoformat()
    ids = {face["id"] for face in body["faces"]}
    assert faces.face_ids[0] in ids
    face = next(item for item in body["faces"] if item["id"] == faces.face_ids[0])
    assert set(face) == {
        "id",
        "box",
        "image_width",
        "image_height",
        "person_id",
        "name",
        "is_hidden",
        "box_edited",
        "view_box",
        "view_width",
        "view_height",
    }
    assert face["person_id"] == corpus.assignments.face_person[faces.face_ids[0]]
    assert (body["edited"], body["edits_key"], face["box_edited"]) == (False, "", False)
    assert (face["view_box"], face["view_width"], face["view_height"]) == (
        face["box"],
        face["image_width"],
        face["image_height"],
    )
    assert client.get("/api/assets/nope/faces").status_code == 404


@pytest.mark.parametrize(
    ("angle", "swapped", "box_edited"),
    [(90, True, False), (90, False, True), (180, False, False), (270, True, False), (270, False, True)],
)
def test_asset_faces_names_the_rotate_edit_and_the_space_of_each_box(
    tmp_path: Path, corpus: Corpus, angle: int, swapped: bool, box_edited: bool
) -> None:
    stub = library_stub(corpus)
    client, workbench = make_app(tmp_path, stub)
    asset = corpus.faces.assets[int(corpus.faces.face_asset[0])].id
    width, height = (int(value) for value in corpus.faces.image_sizes[0])
    assert width != height
    assert stub.library is not None
    stub.library.asset_edits[asset] = AssetEdit.rotated(angle, *((height, width) if swapped else (width, height)))
    workbench.refresh()
    body = client.get(f"/api/assets/{asset}/faces").json()
    assert (body["edited"], body["edits_key"]) == (True, stub.library.asset_edits[asset].key)
    assert {face["box_edited"] for face in body["faces"]} == {box_edited}
    original_width, original_height = (width, height) if swapped or angle == 180 else (height, width)
    assert body["faces"]
    for face in body["faces"]:
        x1, y1, x2, y2 = face["box"]
        expected = {
            (90, False): (original_height - y2, x1, original_height - y1, x2),
            (180, False): (original_width - x2, original_height - y2, original_width - x1, original_height - y1),
            (270, False): (y1, original_width - x2, y2, original_width - x1),
        }.get((angle, box_edited), (x1, y1, x2, y2))
        assert face["view_box"] == list(expected)
        assert (face["view_width"], face["view_height"]) in {(width, height), (height, width)}


def test_asset_faces_gives_a_mirrored_asset_its_boxes_mirrored_on_the_edited_preview(
    tmp_path: Path, corpus: Corpus
) -> None:
    stub = library_stub(corpus)
    client, workbench = make_app(tmp_path, stub)
    asset = corpus.faces.assets[int(corpus.faces.face_asset[0])].id
    width, height = (int(value) for value in corpus.faces.image_sizes[0])
    assert stub.library is not None
    edit = AssetEdit(None, (EditStep("mirror", axis="horizontal"),), width, height, width, height)
    stub.library.asset_edits[asset] = edit
    workbench.refresh()
    body = client.get(f"/api/assets/{asset}/faces").json()
    assert (body["edited"], body["edits_key"]) == (True, edit.key)
    for face in body["faces"]:
        x1, y1, x2, y2 = face["box"]
        assert face["box_edited"] is False
        assert (face["view_width"], face["view_height"]) == (width, height)
        assert face["view_box"] == [width - x2, y1, width - x1, y2]


def journal(config_dir: Path, asset_id: str, after: list[dict[str, Any]], face_ids: list[str], outcome: str) -> int:
    change = NewChange(None, asset_id, "live", [], after, "baseline", face_ids, outcome)
    return state.journal_change(config_dir, change, clear_proposal=False)


def rotated(angle: int) -> list[dict[str, Any]]:
    return [{"action": "rotate", "parameters": {"angle": angle}}]


ROTATED = rotated(90)


class JournalSource:
    """The stub's face source with the version and edit fingerprints an assignments read records for the journal."""

    def __init__(self, inner: FaceSource) -> None:
        self.inner = inner
        self.version: str | None = "3.4.2"
        self.fingerprints: dict[str, str] = {}
        self.manual: frozenset[str] = frozenset()

    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        return self.inner.load_faces(checkpoint, expect)

    def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
        return self.inner.load_faces_by_id(face_ids)

    def load_person_faces(self, person_ids: Sequence[str]) -> Mapping[str, Sequence[str]]:
        return self.inner.load_person_faces(person_ids)

    def load_assignments(self) -> AssignmentSnapshot:
        snapshot = self.inner.load_assignments()
        return replace(
            snapshot, edit_fingerprints=dict(self.fingerprints), immich_version=self.version, manual_faces=self.manual
        )


@dataclass
class Journaled:
    """An asset of two faces or more, whose first face its current change journaled and whose others came later."""

    client: TestClient
    stub: StubImmich
    source: JournalSource
    workbench: Workbench
    asset: str
    first: str
    later: list[str]


def journaled_asset(tmp_path: Path, corpus: Corpus, angle: int, edit_size: tuple[int, int] | None = None) -> Journaled:
    stub = library_stub(corpus)
    source = JournalSource(stub.face_source())
    bench = Workbench(source)
    bench.load()
    client, _ = make_app(tmp_path, stub, workbench=bench)
    faces = corpus.faces
    counts = np.bincount(faces.face_asset)
    row = int(np.flatnonzero(counts >= 2)[0])
    asset = faces.assets[row].id
    rows = np.flatnonzero(faces.face_asset == row).tolist()
    ids = [faces.face_ids[index] for index in rows]
    width, height = (int(value) for value in faces.image_sizes[rows[0]])
    assert stub.library is not None
    stub.library.asset_edits[asset] = AssetEdit.rotated(angle, *(edit_size or (width, height)))
    journal(tmp_path / "cfg", asset, rotated(angle), [ids[0]], "verified")
    source.fingerprints[asset] = edits_fingerprint(rotated(angle))
    bench.refresh()
    return Journaled(client, stub, source, bench, asset, ids[0], ids[1:])


def crop_edited(subject: Journaled, face_id: str) -> bool:
    """Fetch the face's crop and say whether it was cut from the edited preview."""
    assert subject.client.get(f"/img/face/{face_id}").status_code == 200
    preview = [request for request in subject.stub.requests if request.url.path.endswith("/thumbnail")][-1]
    return dict(preview.url.params)["edited"] == "true"


def boxes_edited(subject: Journaled) -> dict[str, bool]:
    body = subject.client.get(f"/api/assets/{subject.asset}/faces").json()
    return {face["id"]: face["box_edited"] for face in body["faces"]}


@pytest.mark.parametrize(
    ("angle", "edit_size"), [(90, None), (180, None), (270, None), (90, (500, 500)), (180, (500, 500))]
)
def test_the_journal_decides_each_face_space_below_4_0_where_the_size_test_cannot(
    tmp_path: Path, corpus: Corpus, angle: int, edit_size: tuple[int, int] | None
) -> None:
    """The size test takes every face here for one space: edited for a quarter turn, unedited otherwise."""
    subject = journaled_asset(tmp_path, corpus, angle, edit_size)
    assert crop_edited(subject, subject.first) is False
    assert all(crop_edited(subject, face) for face in subject.later)
    assert boxes_edited(subject) == {subject.first: False} | dict.fromkeys(subject.later, True)
    first = subject.client.get(f"/img/face/{subject.first}").headers["etag"]
    later = subject.client.get(f"/img/face/{subject.later[0]}").headers["etag"]
    key = subject.stub.library.asset_edits[subject.asset].key if subject.stub.library else ""
    assert (first, later) == (f'"r{CROP_RULES_VERSION}-u-{key}"', f'"r{CROP_RULES_VERSION}-e-{key}"')


def test_a_hand_drawn_face_is_taken_as_pre_edit_whatever_the_journal_holds(tmp_path: Path, corpus: Corpus) -> None:
    subject = journaled_asset(tmp_path, corpus, 90)
    drawn, detected = subject.later[0], subject.later[1:]
    subject.source.manual = frozenset({drawn})
    subject.workbench.refresh()
    assert crop_edited(subject, drawn) is False
    assert all(crop_edited(subject, face) for face in detected)
    assert boxes_edited(subject) == dict.fromkeys([subject.first, drawn], False) | dict.fromkeys(detected, True)


def test_a_journal_decided_crop_answers_304_with_no_immich_call(tmp_path: Path, corpus: Corpus) -> None:
    subject = journaled_asset(tmp_path, corpus, 180)
    etag = subject.client.get(f"/img/face/{subject.later[0]}").headers["etag"]
    before = len(subject.stub.requests)
    response = subject.client.get(f"/img/face/{subject.later[0]}", headers={"If-None-Match": etag})
    assert response.status_code == 304
    assert len(subject.stub.requests) == before


@pytest.mark.parametrize("version", [None, "4.0.0", "4.1.2", "not a version"])
def test_a_read_that_recorded_no_version_below_4_0_keeps_the_size_test(
    tmp_path: Path, corpus: Corpus, version: str | None
) -> None:
    subject = journaled_asset(tmp_path, corpus, 180)
    subject.source.version = version
    subject.workbench.refresh()
    assert not any(crop_edited(subject, face) for face in [subject.first, *subject.later])
    assert set(boxes_edited(subject).values()) == {False}


def test_an_asset_whose_edits_match_no_change_keeps_the_size_test(tmp_path: Path, corpus: Corpus) -> None:
    subject = journaled_asset(tmp_path, corpus, 180)
    subject.source.fingerprints[subject.asset] = edits_fingerprint(rotated(270))
    subject.workbench.refresh()
    assert not crop_edited(subject, subject.later[0])
    assert set(boxes_edited(subject).values()) == {False}


def test_the_newest_landed_change_matching_the_edits_decides(tmp_path: Path, corpus: Corpus) -> None:
    """The size test takes every face here as edited, so only the newest landed change cuts them all unedited."""
    subject = journaled_asset(tmp_path, corpus, 90)
    config = tmp_path / "cfg"
    journal(config, subject.asset, rotated(90), [subject.first, *subject.later], "unknown")
    journal(config, subject.asset, rotated(90), [], "refused")
    assert not any(crop_edited(subject, face) for face in [subject.first, *subject.later])


@pytest.mark.parametrize("edited", [False, True])
def test_asset_proxy_relays_the_edited_preview_only_when_asked(tmp_path: Path, corpus: Corpus, edited: bool) -> None:
    stub = library_stub(corpus)
    client, _ = make_app(tmp_path, stub)
    asset = corpus.faces.assets[int(corpus.faces.face_asset[0])].id
    assert stub.library is not None
    stub.library.asset_edits[asset] = AssetEdit.rotated(90, 1, 2)
    unedited = decode(client.get(f"/img/asset/{asset}").content)
    response = client.get(f"/img/asset/{asset}", params={"edited": edited} if edited else {})
    assert response.status_code == 200
    calls = [dict(request.url.params) for request in stub.requests if request.url.path.endswith("/thumbnail")]
    assert calls[-1] == {"size": "preview", "edited": "true" if edited else "false"}
    width, height = unedited.size
    assert decode(response.content).size == ((height, width) if edited else (width, height))


def decode(content: bytes) -> Image.Image:
    return Image.open(io.BytesIO(content)).convert("RGB")


def test_face_crop_size_header_and_a_single_immich_fetch(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    client, _ = make_app(tmp_path, stub)
    face_id = corpus.faces.face_ids[3]
    response = client.get(f"/img/face/{face_id}")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == "no-cache"
    assert decode(response.content).size == (160, 160)
    fetched = image_calls(stub)
    assert fetched == 1
    preview = next(r for r in stub.requests if "/thumbnail" in r.url.path)
    assert dict(preview.url.params) == {"size": "preview", "edited": "false"}
    again = client.get(f"/img/face/{face_id}")
    assert again.content == response.content
    assert again.headers["cache-control"] == response.headers["cache-control"]
    assert image_calls(stub) == fetched
    big = client.get(f"/img/face/{face_id}?s=320")
    assert decode(big.content).size == (320, 320)
    assert image_calls(stub) == fetched + 1


def test_face_crop_center_is_the_identitys_skin_tone(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    for row in (0, 17, 101, 333):
        image = decode(client.get(f"/img/face/{corpus.faces.face_ids[row]}").content)
        skin = identity_look(int(corpus.identity_of_face[row])).skin
        pixel = image.getpixel((80, 80))
        assert isinstance(pixel, tuple)
        assert all(abs(a - b) <= 28 for a, b in zip(pixel, skin, strict=True)), (row, pixel, skin)


@pytest.mark.parametrize("size", ["0", "159", "640", "abc"])
def test_face_crop_size_must_be_known(tmp_path: Path, corpus: Corpus, size: str) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    assert client.get(f"/img/face/{corpus.faces.face_ids[0]}?s={size}").status_code == 422


def test_face_crop_unknown_face_is_404_without_an_immich_call(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    client, _ = make_app(tmp_path, stub)
    assert client.get("/img/face/00000000-0000-4000-8000-0000000000ff").status_code == 404
    assert client.get("/img/face/..%2F..%2Fetc").status_code == 404
    assert image_calls(stub) == 0


def test_face_crop_immich_failures_are_502(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    client, _ = make_app(tmp_path, stub)
    face = corpus.faces.face_ids[1]
    stub.image_fail_ids.add(corpus.faces.assets[int(corpus.faces.face_asset[1])].id)
    response = client.get(f"/img/face/{face}")
    assert response.status_code == 502
    assert "HTTP 500" in response.json()["detail"]
    stub.image_fail_ids.clear()
    stub.unreachable = True
    assert "unreachable" in client.get(f"/img/face/{face}").json()["detail"]
    assert client.get(f"/img/face/{face}").status_code == 502


def test_face_crop_of_an_unreadable_image_is_502(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    stub.handle = lambda _request: httpx.Response(200, content=b"not an image")  # type: ignore[method-assign]
    client, _ = make_app(tmp_path, stub)
    response = client.get(f"/img/face/{corpus.faces.face_ids[0]}")
    assert response.status_code == 502
    assert "cannot be cropped" in response.json()["detail"]


def test_images_need_immich_configured(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus), api_key=None)
    assert client.get(f"/img/face/{corpus.faces.face_ids[0]}").status_code == 502
    asset = corpus.faces.assets[0].id
    assert client.get(f"/img/asset/{asset}").status_code == 502


def test_asset_proxy_streams_the_stub_bytes_and_content_type(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    created: list[ImmichClient] = []
    client, _ = make_app(tmp_path, stub, created=created)
    asset = corpus.faces.assets[int(corpus.faces.face_asset[0])].id
    response = client.get(f"/img/asset/{asset}")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == "private, max-age=86400"
    direct = ImmichClient(URL, KEY, transport=stub.transport()).asset_image(asset, "preview")
    assert response.content == direct.content
    assert created[0]._http.is_closed  # pyright: ignore[reportPrivateUsage]
    full = client.get(f"/img/asset/{asset}?size=fullsize")
    assert full.status_code == 200
    assert max(decode(full.content).size) > 1440


def test_asset_proxy_refuses_assets_outside_the_store(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    client, _ = make_app(tmp_path, stub)
    assert client.get("/img/asset/00000000-0000-4000-8000-0000000000ff").status_code == 404
    assert client.get("/img/asset/..%2Fapi%2Fadmin").status_code == 404
    assert client.get(f"/img/asset/{corpus.faces.assets[0].id}?size=original").status_code == 422
    assert image_calls(stub) == 0


def test_asset_proxy_immich_failure_is_502_and_closes_the_client(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    created: list[ImmichClient] = []
    client, _ = make_app(tmp_path, stub, created=created)
    asset = corpus.faces.assets[int(corpus.faces.face_asset[0])].id
    stub.image_fail_ids.add(asset)
    response = client.get(f"/img/asset/{asset}")
    assert response.status_code == 502
    assert "HTTP 500" in response.json()["detail"]
    assert created[0]._http.is_closed  # pyright: ignore[reportPrivateUsage]


def test_asset_proxy_without_download_permission_is_502_for_fullsize_only(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus, ["asset.view"]))
    asset = corpus.faces.assets[int(corpus.faces.face_asset[0])].id
    assert client.get(f"/img/asset/{asset}").status_code == 200
    response = client.get(f"/img/asset/{asset}?size=fullsize")
    assert response.status_code == 502
    assert "asset.download" in response.json()["detail"]


def test_img_routes_win_over_the_spa_fallback(tmp_path: Path, corpus: Corpus) -> None:
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<html>index</html>", encoding="utf-8")
    client, _ = make_app(tmp_path, library_stub(corpus))
    assert client.get("/img/face/00000000-0000-4000-8000-0000000000ff").status_code == 404
    assert client.get("/img/face/00000000-0000-4000-8000-0000000000ff").headers["content-type"] == "application/json"
    assert client.get("/some/route").text == "<html>index</html>"
    assert client.get(f"/img/face/{corpus.faces.face_ids[0]}").headers["content-type"] == "image/jpeg"


def test_cache_directory_is_created_on_first_crop_only(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    client.get("/api/people")
    assert not (tmp_path / "cache").exists()
    client.get(f"/img/face/{corpus.faces.face_ids[0]}")
    assert (tmp_path / "cache" / "faces").is_dir()


def test_the_cache_bound_is_applied_to_crops(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus), cache_max_bytes=20_000)
    for face in corpus.faces.face_ids[:30]:
        assert client.get(f"/img/face/{face}").status_code == 200
    assert sum(path.stat().st_size for path in (tmp_path / "cache" / "faces").iterdir()) <= 20_000


def test_every_workbench_route_uses_the_main_key(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    client, _ = make_app(tmp_path, stub, admin_api_key="admin-key")
    client.get(f"/img/face/{corpus.faces.face_ids[0]}")
    client.get(f"/img/asset/{corpus.faces.assets[0].id}")
    keys = {request.headers["x-api-key"] for request in stub.requests}
    assert keys == {KEY}


def production_deps(tmp_path: Path, stub: StubImmich, **env: object) -> Dependencies:
    from support import make_env

    from immich_people_merge.api import default_app_dependencies

    def factory(url: str, key: str | None) -> ImmichClient:
        return ImmichClient(url, key, transport=stub.transport())

    return default_app_dependencies(make_env(tmp_path, **env), factory)


def test_production_wiring_without_a_database_stays_unconfigured(tmp_path: Path, corpus: Corpus) -> None:
    status = production_deps(tmp_path, library_stub(corpus)).workbench.status()
    assert status.state == "unconfigured"
    assert status.error == "No database URL is configured, so there is no face source"


def test_production_wiring_without_a_key_stays_unconfigured(tmp_path: Path, corpus: Corpus) -> None:
    deps = production_deps(tmp_path, library_stub(corpus), database_url="postgresql://db.invalid/x", api_key=None)
    status = deps.workbench.status()
    assert status.state == "unconfigured"
    assert status.error is not None
    assert "No Immich API key" in status.error


def test_production_wiring_without_an_immich_url_names_the_url(tmp_path: Path, corpus: Corpus) -> None:
    deps = production_deps(tmp_path, library_stub(corpus), database_url="postgresql://db.invalid/x", immich_url=None)
    status = deps.workbench.status()
    assert status.state == "unconfigured"
    assert status.error is not None
    assert "IMMICH_URL" in status.error
    assert "API key" not in status.error


def test_production_wiring_without_a_url_or_a_key_names_the_url_first(tmp_path: Path, corpus: Corpus) -> None:
    deps = production_deps(
        tmp_path, library_stub(corpus), database_url="postgresql://db.invalid/x", immich_url=None, api_key=None
    )
    status = deps.workbench.status()
    assert status.error is not None
    assert "IMMICH_URL" in status.error


def test_production_wiring_reads_postgres_for_the_key_owner(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[tuple[str, Callable[[], str]]] = []
    hooks: list[tuple[Callable[[], Collection[str]], Callable[[], str | None]]] = []

    class Recording:
        def __init__(
            self,
            url: str,
            owner: Callable[[], str],
            *,
            journaled: Callable[[], Collection[str]],
            server_version: Callable[[], str | None],
        ) -> None:
            built.append((url, owner))
            hooks.append((journaled, server_version))

    monkeypatch.setattr("immich_people_merge.api.PostgresSource", Recording)
    deps = production_deps(tmp_path, library_stub(corpus), database_url="postgresql://db.invalid/x")
    assert [url for url, _ in built] == ["postgresql://db.invalid/x"]
    assert built[0][1]() == STUB_USER_ID
    assert deps.workbench._source is not None  # pyright: ignore[reportPrivateUsage]
    journaled, server_version = hooks[0]
    assert not journaled()
    asset = corpus.faces.assets[0].id
    journal(deps.env.config_dir, asset, ROTATED, [], "verified")
    journal(deps.env.config_dir, corpus.faces.assets[1].id, ROTATED, [], "refused")
    assert set(journaled()) == {asset}
    assert server_version() == "3.4.2"


def test_production_wiring_names_a_key_that_cannot_read_its_user(tmp_path: Path, corpus: Corpus) -> None:
    deps = production_deps(
        tmp_path, library_stub(corpus), database_url="postgresql://db.invalid/x", api_key="a-key-immich-refuses"
    )
    status = deps.workbench.load()
    assert status.state == "error"
    assert status.error is not None
    assert "user.read" in status.error


def test_production_wiring_refuses_an_owner_id_that_is_not_a_uuid(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = library_stub(corpus)
    monkeypatch.setattr(ImmichClient, "my_user", lambda _self: {"id": "user-1"})
    status = production_deps(tmp_path, stub, database_url="postgresql://db.invalid/x").workbench.load()
    assert status.state == "error"
    assert status.error is not None
    assert "user.read" in status.error
    assert "owner id is not a UUID" in status.error
    monkeypatch.setattr(ImmichClient, "my_user", lambda _self: {})
    status = production_deps(tmp_path, stub, database_url="postgresql://db.invalid/x").workbench.load()
    assert status.error is not None
    assert "user has no id" in status.error


def test_candidates_report_the_generation_their_search_used(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, bench = make_app(tmp_path, library_stub(corpus))
    original = bench.search
    anchor = corpus.largest_person[0]

    def search_then_move_on(anchor_id: str, cap: float) -> Searched:
        searched = original(anchor_id, cap)
        bench._store.assignment_generation += 5  # pyright: ignore[reportPrivateUsage, reportOptionalMemberAccess]
        return searched

    monkeypatch.setattr(bench, "search", search_then_move_on)
    assert client.get("/api/candidates", params={"anchor": anchor}).json()["assignment_generation"] == 0


class DroppedBody(httpx.SyncByteStream):
    def __iter__(self) -> Generator[bytes]:
        raise httpx.ReadTimeout("timed out")
        yield b""


def serve_answer(stub: StubImmich, response: httpx.Response) -> None:
    stub.handle = lambda _request: response  # type: ignore[method-assign]


@pytest.mark.parametrize("route", ["/img/face/{face}", "/img/asset/{asset}"])
def test_an_unreadable_error_body_is_502_and_closes_the_client(tmp_path: Path, corpus: Corpus, route: str) -> None:
    stub = library_stub(corpus)
    serve_answer(stub, httpx.Response(500, stream=DroppedBody()))
    created: list[ImmichClient] = []
    client, _ = make_app(tmp_path, stub, created=created)
    face = corpus.faces.face_ids[0]
    asset = corpus.faces.assets[int(corpus.faces.face_asset[0])].id
    response = client.get(route.format(face=face, asset=asset))
    assert response.status_code == 502
    assert "unreachable" in response.json()["detail"]
    assert created[0]._http.is_closed  # pyright: ignore[reportPrivateUsage]


def test_the_proxy_closes_the_client_when_the_browser_leaves_before_the_body(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    created: list[ImmichClient] = []
    app = make_app(tmp_path, stub, created=created)[0].app
    asset = corpus.faces.assets[int(corpus.faces.face_asset[0])].id
    sent: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        return {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "path": f"/img/asset/{asset}",
        "raw_path": f"/img/asset/{asset}".encode(),
        "query_string": b"",
        "headers": [],
        "scheme": "http",
        "server": ("test", 80),
        "client": ("test", 1),
        "root_path": "",
    }
    asyncio.run(app(scope, receive, send))  # type: ignore[arg-type]
    assert created
    assert all(client._http.is_closed for client in created)  # pyright: ignore[reportPrivateUsage]


def test_the_proxy_closes_the_client_when_the_stream_never_starts(tmp_path: Path, corpus: Corpus) -> None:
    from immich_people_merge.api import _AssetProxy  # pyright: ignore[reportPrivateUsage]

    stub = library_stub(corpus)
    client = ImmichClient(URL, KEY, transport=stub.transport())
    asset = corpus.faces.assets[0].id
    proxy = _AssetProxy(client, client.stream_asset_image(asset, "preview"))
    proxy.close()
    proxy.close()
    assert client._http.is_closed  # pyright: ignore[reportPrivateUsage]


def test_a_content_type_that_is_not_a_raster_image_is_refused(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    serve_answer(stub, httpx.Response(200, content=b"<svg/>", headers={"content-type": "image/svg+xml"}))
    created: list[ImmichClient] = []
    client, _ = make_app(tmp_path, stub, created=created)
    asset = corpus.faces.assets[int(corpus.faces.face_asset[0])].id
    response = client.get(f"/img/asset/{asset}")
    assert response.status_code == 502
    assert response.json()["detail"] == "Immich returned image/svg+xml, which the tool does not display"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert created[0]._http.is_closed  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("kind", ["image/png", "image/webp", "image/avif", "image/gif", "image/jpeg; charset=x"])
def test_raster_types_pass_through(tmp_path: Path, corpus: Corpus, kind: str) -> None:
    stub = library_stub(corpus)
    serve_answer(stub, httpx.Response(200, content=b"bytes", headers={"content-type": kind}))
    client, _ = make_app(tmp_path, stub)
    asset = corpus.faces.assets[int(corpus.faces.face_asset[0])].id
    response = client.get(f"/img/asset/{asset}")
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == kind.split(";")[0]


def test_every_img_response_is_nosniff_and_other_routes_are_not(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    face = corpus.faces.face_ids[0]
    asset = corpus.faces.assets[int(corpus.faces.face_asset[0])].id
    for route in (
        f"/img/face/{face}",
        f"/img/face/{face}?s=320",
        f"/img/asset/{asset}",
        "/img/face/nope",
        "/img/face/x?s=9",
    ):
        assert client.get(route).headers["x-content-type-options"] == "nosniff", route
    assert "x-content-type-options" not in client.get("/api/store").headers


def test_a_zero_stored_image_size_is_502_naming_the_face(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)
    faces = corpus.faces
    sizes = faces.image_sizes.copy()
    sizes[0] = (0, 3000)
    broken = FixtureSource(replace(faces, image_sizes=sizes), corpus.assignments)
    bench = Workbench(broken)
    bench.load()
    client, _ = make_app(tmp_path, stub, bench)
    response = client.get(f"/img/face/{faces.face_ids[0]}")
    assert response.status_code == 502
    assert faces.face_ids[0] in response.json()["detail"]
    assert "0x3000" in response.json()["detail"]
    assert image_calls(stub) == 0


def test_an_unexpected_error_opening_the_stream_still_closes_the_client(tmp_path: Path, corpus: Corpus) -> None:
    stub = library_stub(corpus)

    def explode(_request: httpx.Request) -> httpx.Response:
        raise RuntimeError("transport bug")

    stub.handle = explode  # type: ignore[method-assign]
    created: list[ImmichClient] = []
    client, _ = make_app(tmp_path, stub, created=created)
    asset = corpus.faces.assets[int(corpus.faces.face_asset[0])].id
    with pytest.raises(RuntimeError, match="transport bug"):
        client.get(f"/img/asset/{asset}")
    assert created[0]._http.is_closed  # pyright: ignore[reportPrivateUsage]


def everyone(client: TestClient, **params: object) -> list[dict[str, Any]]:
    """Every person of a filter, read in pages of 7 so paging is part of what the caller checks."""
    found: list[dict[str, Any]] = []
    while True:
        body = client.get("/api/people", params={**params, "limit": 7, "offset": len(found)}).json()
        found += body["people"]
        if not body["people"] or len(found) >= body["total"]:
            return found


def test_people_offset_pages_without_gaps_or_overlap(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    whole = client.get("/api/people?limit=500").json()
    assert [p["id"] for p in everyone(client)] == [p["id"] for p in whole["people"]]
    past = client.get("/api/people", params={"offset": whole["total"], "limit": 5}).json()
    assert past == {"total": whole["total"], "people": []}
    assert client.get("/api/people", params={"offset": 3, "limit": 2}).json()["people"] == whole["people"][3:5]


@pytest.mark.parametrize("offset", [-1, "x"])
def test_people_offset_bounds(tmp_path: Path, corpus: Corpus, offset: object) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    assert client.get("/api/people", params={"offset": offset}).status_code == 422


def test_people_named_filter(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    total = client.get("/api/people").json()["total"]
    named = everyone(client, named="named")
    unnamed = everyone(client, named="unnamed")
    assert named and unnamed
    assert all(p["name"] for p in named)
    assert all(p["name"] is None for p in unnamed)
    assert len(named) + len(unnamed) == total
    assert client.get("/api/people", params={"named": "named"}).json()["total"] == len(named)
    assert client.get("/api/people", params={"named": "all"}).json()["total"] == total
    assert client.get("/api/people", params={"named": "both"}).status_code == 422


def test_people_hidden_filter(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    included = everyone(client)
    hidden = [p for p in included if p["is_hidden"]]
    assert hidden
    assert client.get("/api/people", params={"hidden": "true"}).json()["total"] == len(included)
    shown = everyone(client, hidden="false")
    assert not any(p["is_hidden"] for p in shown)
    assert len(shown) == len(included) - len(hidden)
    assert client.get("/api/people", params={"hidden": "maybe"}).status_code == 422


def test_people_min_faces_filter(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    counts = [p["face_count"] for p in everyone(client)]
    assert max(counts) > 3 > min(counts)
    kept = everyone(client, min_faces=3)
    assert all(p["face_count"] >= 3 for p in kept)
    assert len(kept) == sum(1 for count in counts if count >= 3)
    assert client.get("/api/people", params={"min_faces": 3}).json()["total"] == len(kept)
    for bad in (0, -2, "few"):
        assert client.get("/api/people", params={"min_faces": bad}).status_code == 422


def test_people_sort(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    by_faces = everyone(client, sort="faces")
    counts = [p["face_count"] for p in by_faces]
    assert counts == sorted(counts, reverse=True)
    assert {p["id"] for p in by_faces} == {p["id"] for p in everyone(client, sort="name")}
    # The name sort keeps the original order, which is also the default.
    by_name = everyone(client, sort="name")
    assert [p["id"] for p in by_name] == [p["id"] for p in everyone(client)]
    assert all(p["name"] for p in by_name[: next(i for i, p in enumerate(by_name) if not p["name"])])
    assert client.get("/api/people", params={"sort": "age"}).status_code == 422


def test_people_filters_combine_with_the_query_and_the_total(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    body = client.get("/api/people", params={"q": "person", "named": "named", "min_faces": 2, "limit": 2}).json()
    assert len(body["people"]) <= 2
    assert body["total"] == len(everyone(client, q="person", named="named", min_faces=2))
    assert body["total"] >= len(body["people"])


def test_store_reports_the_count_the_load_reads_while_loading(tmp_path: Path, corpus: Corpus) -> None:
    release = threading.Event()
    source = HeldSource(FixtureSource(corpus.faces, corpus.assignments), release, after_count=True)
    bench = Workbench(source)
    client, _ = make_app(tmp_path, library_stub(corpus), bench)
    bench.start()
    assert source.counted.wait(10)
    body = client.get("/api/store").json()
    assert (body["state"], body["expected_faces"]) == ("loading", len(corpus.assignments.face_person))
    release.set()
    assert bench.wait(10)
    body = client.get("/api/store").json()
    assert (body["state"], body["expected_faces"]) == ("ready", None)


def test_store_cancel_reports_cancelled_and_refresh_restarts(tmp_path: Path, corpus: Corpus) -> None:
    release = threading.Event()
    bench = Workbench(HeldSource(FixtureSource(corpus.faces, corpus.assignments), release))
    client, _ = make_app(tmp_path, library_stub(corpus), bench)
    bench.start()
    assert client.get("/api/store").json()["state"] == "loading"
    assert client.post("/api/store/cancel", json={}).json()["state"] == "loading"
    release.set()
    assert bench.wait(10)
    body = client.get("/api/store").json()
    assert (body["state"], body["error"]) == ("cancelled", None)
    assert client.get("/api/people").json() == {"detail": {"state": "cancelled", "error": None}}
    assert client.post("/api/refresh", json={}).json()["state"] == "loading"
    assert bench.wait(10)
    assert client.get("/api/store").json()["state"] == "ready"
    assert client.get("/api/people").status_code == 200


def test_store_cancel_when_not_loading_answers_409(tmp_path: Path, corpus: Corpus) -> None:
    client, _ = make_app(tmp_path, library_stub(corpus))
    response = client.post("/api/store/cancel", json={})
    assert response.status_code == 409
    assert "ready" in response.json()["detail"]
    unconfigured, _ = make_app(tmp_path, library_stub(corpus), Workbench(None, "no source"))
    assert unconfigured.post("/api/store/cancel", json={}).status_code == 409


@pytest.mark.parametrize(
    ("kwargs", "status"),
    [
        ({"content": "{}", "headers": {"content-type": "text/plain"}}, 422),
        ({"content": "{}", "headers": {"content-type": "application/x-www-form-urlencoded"}}, 422),
        ({"content": ""}, 422),
        ({"json": {"force": True}}, 422),
    ],
)
def test_store_cancel_refuses_a_body_a_cross_site_form_could_send(
    tmp_path: Path, corpus: Corpus, kwargs: dict[str, Any], status: int
) -> None:
    release = threading.Event()
    bench = Workbench(HeldSource(FixtureSource(corpus.faces, corpus.assignments), release))
    client, _ = make_app(tmp_path, library_stub(corpus), bench)
    bench.start()
    assert client.post("/api/store/cancel", **kwargs).status_code == status
    release.set()
    assert bench.wait(10)
    # The refused request never set the flag.
    assert client.get("/api/store").json()["state"] == "ready"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"content": "{}", "headers": {"content-type": "text/plain"}},
        {"content": "{}", "headers": {"content-type": "application/x-www-form-urlencoded"}},
        {"content": ""},
        {"json": {"force": True}},
    ],
)
def test_refresh_refuses_a_body_a_cross_site_form_could_send(
    tmp_path: Path, corpus: Corpus, kwargs: dict[str, Any]
) -> None:
    stub = library_stub(corpus)
    client, _ = make_app(tmp_path, stub)
    people = client.get("/api/people?limit=500").json()["people"]
    ImmichClient(URL, KEY, transport=stub.transport()).merge_people([people[-1]["id"], people[-2]["id"]])
    assert client.post("/api/refresh", **kwargs).status_code == 422
    assert client.get("/api/store").json()["assignment_generation"] == 0
    assert client.post("/api/refresh", json={}).json()["assignment_generation"] == 1


def test_the_version_cache_makes_one_call_per_burst_and_keeps_a_failure_briefly() -> None:
    now = [0.0]
    answers: list[str | None] = ["3.4.2", None, "3.5.0"]
    calls: list[int] = []

    def read() -> str | None:
        calls.append(1)
        return answers[len(calls) - 1]

    cache = VersionCache(read, lambda: now[0])
    assert [cache() for _ in range(5)] == ["3.4.2"] * 5
    assert len(calls) == 1
    now[0] = VERSION_TTL + 1
    assert cache() is None
    now[0] += VERSION_FAILURE_TTL - 1
    assert cache() is None
    assert len(calls) == 2
    now[0] += 2
    assert cache() == "3.5.0"
    assert len(calls) == 3


def test_landed_asset_ids_are_kept_until_the_journal_is_written(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    queries: list[str] = []
    real_open = state.open_state

    def counting(path: Path) -> Any:
        queries.append("open")
        return real_open(path)

    state.open_state = counting  # pyright: ignore[reportAttributeAccessIssue]
    try:
        assert state.landed_asset_ids(config_dir) == frozenset()
        assert state.landed_asset_ids(config_dir) == frozenset()
        assert len(queries) == 1
        change = journal(config_dir, "asset-1", ROTATED, [], "verified")
        journal(config_dir, "asset-2", ROTATED, [], "refused")
        before = len(queries)
        assert state.landed_asset_ids(config_dir) == {"asset-1"}
        assert state.landed_asset_ids(config_dir) == {"asset-1"}
        assert len(queries) == before + 1
        state.set_change_outcome(config_dir, change, "failed", None)
        assert state.landed_asset_ids(config_dir) == frozenset()
    finally:
        state.open_state = real_open  # pyright: ignore[reportAttributeAccessIssue]
