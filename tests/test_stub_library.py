import io
import json

import httpx
import pytest
from PIL import Image
from stub_immich import StubAsset, StubImmich
from support import KEY, URL, library_stub
from synthetic import Corpus

from immich_merge.face_store import AssetEdit
from immich_merge.immich_client import BulkIdResult, ImmichClient, ImmichError


def client(stub: StubImmich, key: str = KEY) -> ImmichClient:
    return ImmichClient(URL, key, transport=stub.transport())


def faces_of(stub: StubImmich, person_id: str) -> set[str]:
    assert stub.library is not None
    return {face for face, person in stub.library.face_person.items() if person == person_id}


def unnamed(stub: StubImmich, count: int) -> list[str]:
    assert stub.library is not None
    return [pid for pid, person in stub.library.people.items() if person.name is None][:count]


def test_merge_includes_target_in_input_order_and_moves_faces(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    target, first, second = unnamed(stub, 3)
    expected = faces_of(stub, target) | faces_of(stub, first) | faces_of(stub, second)
    results = client(stub).merge_people([target, first, second])
    assert results == [BulkIdResult(target, True), BulkIdResult(first, True), BulkIdResult(second, True)]
    assert stub.library is not None
    assert faces_of(stub, target) == expected
    assert first not in stub.library.people
    assert second not in stub.library.people


def test_merge_copies_a_name_only_to_an_unnamed_target(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    assert stub.library is not None
    named_a, named_b = corpus.largest_person[0], corpus.largest_person[1]
    blank, other = unnamed(stub, 2)
    client(stub).merge_people([blank, named_a])
    assert stub.library.people[blank].name == "Person 0"
    client(stub).merge_people([other, named_b])
    client(stub).merge_people([blank, other])
    assert stub.library.people[blank].name == "Person 0"
    stub2 = library_stub(corpus)
    assert stub2.library is not None
    target = corpus.largest_person[1]
    client(stub2).merge_people([target, corpus.largest_person[0]])
    assert stub2.library.people[target].name == "Person 1"


def test_merge_never_changes_the_target_feature_face(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    assert stub.library is not None
    target, source = unnamed(stub, 2)
    feature = stub.library.people[target].feature_face_id
    client(stub).merge_people([target, source])
    assert stub.library.people[target].feature_face_id == feature


def test_merge_validation_errors(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    a, b, _ = unnamed(stub, 3)
    with pytest.raises(ImmichError, match="At least two people are required for merging") as caught:
        client(stub).merge_people([a])
    assert caught.value.status == 400
    with pytest.raises(ImmichError, match="Cannot merge a person into themselves"):
        client(stub).merge_people([a, b, a])


def test_merge_unknown_source_is_no_permission_and_others_still_merge(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    assert stub.library is not None
    target, source = unnamed(stub, 2)
    ghost = "00000000-0000-4000-8000-0000000000ff"
    results = client(stub).merge_people([target, ghost, source])
    assert results == [
        BulkIdResult(target, True),
        BulkIdResult(ghost, False, "no_permission"),
        BulkIdResult(source, True),
    ]
    assert source not in stub.library.people


def test_merge_unknown_target_merges_into_the_first_source(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    assert stub.library is not None
    first, second = unnamed(stub, 2)
    ghost = "00000000-0000-4000-8000-0000000000ff"
    expected = faces_of(stub, first) | faces_of(stub, second)
    results = client(stub).merge_people([ghost, first, second])
    assert results == [
        BulkIdResult(ghost, False, "no_permission"),
        BulkIdResult(first, True),
        BulkIdResult(second, True),
    ]
    assert second not in stub.library.people
    assert faces_of(stub, first) == expected


def test_merge_injected_failure_leaves_the_source(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    assert stub.library is not None
    target, bad, good = unnamed(stub, 3)
    stub.merge_fail_ids.add(bad)
    before = faces_of(stub, bad)
    results = client(stub).merge_people([target, bad, good])
    assert results[1] == BulkIdResult(bad, False, "unknown")
    assert results[2].success
    assert bad in stub.library.people
    assert faces_of(stub, bad) == before


def test_merge_needs_its_permission(corpus: Corpus) -> None:
    stub = library_stub(corpus, ["person.read"])
    a, b, _ = unnamed(stub, 3)
    with pytest.raises(ImmichError, match=r"Missing required permission: person\.merge") as caught:
        client(stub).merge_people([a, b])
    assert caught.value.status == 403


def test_merge_delay_is_applied(corpus: Corpus, monkeypatch: pytest.MonkeyPatch) -> None:
    stub = library_stub(corpus)
    slept: list[float] = []
    monkeypatch.setattr("stub_immich.time.sleep", slept.append)
    stub.merge_delay = 0.25
    a, b, _ = unnamed(stub, 3)
    client(stub).merge_people([a, b])
    assert slept == [0.25]


def test_reassign_moves_one_face_and_returns_the_person(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    assert stub.library is not None
    person = corpus.largest_person[0]
    loose = next(face for face, owner in stub.library.face_person.items() if owner is None)
    result = client(stub).reassign_face(person, loose)
    assert result["id"] == person
    assert result["name"] == "Person 0"
    assert result["isHidden"] is False
    assert stub.library.face_person[loose] == person


def test_reassign_unknown_ids_and_permission(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    assert stub.library is not None
    person = corpus.largest_person[0]
    face = corpus.faces.face_ids[0]
    ghost = "00000000-0000-4000-8000-0000000000ff"
    with pytest.raises(ImmichError, match="Not found") as unknown_person:
        client(stub).reassign_face(ghost, face)
    assert unknown_person.value.status == 400
    with pytest.raises(ImmichError, match="Not found"):
        client(stub).reassign_face(person, ghost)
    read_only = library_stub(corpus, ["person.read"])
    with pytest.raises(ImmichError, match=r"face\.update"):
        client(read_only).reassign_face(person, face)


def test_reassign_with_a_swapped_path_and_body_is_refused(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    face = corpus.faces.face_ids[0]
    with pytest.raises(ImmichError, match="Not found"):
        client(stub).reassign_face(face, corpus.largest_person[0])


def asset_with_faces(corpus: Corpus) -> str:
    return corpus.faces.assets[int(corpus.faces.face_asset[0])].id


def decode(content: bytes) -> Image.Image:
    return Image.open(io.BytesIO(content))


def test_image_sizes_and_content_type(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    asset = asset_with_faces(corpus)
    library = stub.library
    assert library is not None
    width, height = library.asset_sizes[asset]
    thumb = client(stub).asset_image(asset, "thumbnail")
    assert thumb.content_type == "image/jpeg"
    assert max(decode(thumb.content).size) == 250
    preview = decode(client(stub).asset_image(asset, "preview").content)
    assert max(preview.size) == 1440
    assert preview.size[0] / preview.size[1] == pytest.approx(width / height, abs=0.01)
    assert decode(client(stub).asset_image(asset, "fullsize").content).size == (width, height)


def test_fullsize_redirects_to_original_which_needs_download(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    asset = asset_with_faces(corpus)
    request = httpx.Request("GET", f"{URL}/api/assets/{asset}/thumbnail?size=fullsize", headers={"x-api-key": KEY})
    response = stub.handle(request)
    assert response.status_code == 302
    assert response.headers["location"] == f"/api/assets/{asset}/original"
    no_download = library_stub(corpus, ["asset.view"])
    with pytest.raises(ImmichError, match=r"asset\.download"):
        client(no_download).asset_image(asset, "fullsize")
    assert client(no_download).asset_image(asset, "preview").content


def test_edited_fullsize_of_an_edited_asset_is_the_edited_render_at_full_size(corpus: Corpus) -> None:
    stub = library_stub(corpus, ["asset.view"])
    asset = asset_with_faces(corpus)
    assert stub.library is not None
    width, height = stub.library.asset_sizes[asset]
    stub.library.asset_edits[asset] = AssetEdit.rotated(90, width, height)
    image = client(stub).asset_image(asset, "fullsize", edited=True)
    assert decode(image.content).size == (height, width)


def test_edited_fullsize_of_an_unedited_asset_redirects_to_the_preview(corpus: Corpus) -> None:
    stub = library_stub(corpus, ["asset.view"])
    asset = asset_with_faces(corpus)
    url = f"{URL}/api/assets/{asset}/thumbnail?size=fullsize&edited=true"
    response = stub.handle(httpx.Request("GET", url, headers={"x-api-key": KEY}))
    assert response.status_code == 302
    assert response.headers["location"] == f"/api/assets/{asset}/thumbnail?size=preview&edited=true"
    assert max(decode(client(stub).asset_image(asset, "fullsize", edited=True).content).size) == 1440


def test_a_pictured_assets_fullsize_is_its_original_and_needs_download(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    asset = "00000000-0000-4000-8000-0000000000aa"
    stub.assets[asset] = StubAsset(picture=Image.new("RGB", (2000, 1500)))
    assert decode(client(stub).asset_image(asset, "fullsize").content).size == (2000, 1500)
    assert max(decode(client(stub).asset_image(asset, "fullsize", edited=True).content).size) == 1440
    no_download = library_stub(corpus, ["asset.view"])
    no_download.assets[asset] = stub.assets[asset]
    with pytest.raises(ImmichError, match=r"asset\.download"):
        client(no_download).asset_image(asset, "fullsize")


def test_image_routes_need_view_permission_and_known_assets(corpus: Corpus) -> None:
    asset = asset_with_faces(corpus)
    with pytest.raises(ImmichError, match=r"asset\.view"):
        client(library_stub(corpus, ["person.read"])).asset_image(asset, "preview")
    with pytest.raises(ImmichError, match="Not found") as caught:
        client(library_stub(corpus)).asset_image("00000000-0000-4000-8000-0000000000ff", "preview")
    assert caught.value.status == 400


def test_image_failure_injection(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    asset = asset_with_faces(corpus)
    stub.image_fail_ids.add(asset)
    with pytest.raises(ImmichError, match="HTTP 500"):
        client(stub).asset_image(asset, "preview")


def test_existing_failure_injection_still_applies_to_the_library_routes(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    stub.fail_routes.add("/api/people/merge")
    a, b, _ = unnamed(stub, 3)
    with pytest.raises(ImmichError, match="HTTP 500"):
        client(stub).merge_people([a, b])
    stub.unreachable = True
    with pytest.raises(ImmichError, match="unreachable"):
        client(stub).asset_image(asset_with_faces(corpus), "preview")


def test_bad_request_bodies(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    headers = {"x-api-key": KEY}
    merge = httpx.Request("POST", f"{URL}/api/people/merge", headers=headers, content=json.dumps({"ids": "x"}))
    assert stub.handle(merge).status_code == 400
    put = httpx.Request("PUT", f"{URL}/api/faces/{corpus.largest_person[0]}", headers=headers, content=b"{}")
    assert stub.handle(put).status_code == 400
    size = httpx.Request("GET", f"{URL}/api/assets/{asset_with_faces(corpus)}/thumbnail?size=big", headers=headers)
    assert stub.handle(size).status_code == 400


def test_face_source_reflects_a_merge(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    source = stub.face_source()
    loaded = source.load_faces(lambda: None)
    assert list(loaded.face_ids) == list(corpus.faces.face_ids)
    assert loaded.embeddings is not corpus.faces.embeddings
    target, absorbed = unnamed(stub, 2)
    before = source.load_assignments()
    assert absorbed in {person.id for person in before.people}
    client(stub).merge_people([target, absorbed])
    after = source.load_assignments()
    assert absorbed not in {person.id for person in after.people}
    moved = [face for face, person in before.face_person.items() if person == absorbed]
    assert moved
    assert all(after.face_person[face] == target for face in moved)
    assert all(person.feature_face_id is not None for person in after.people if person.id == target)


def test_face_source_needs_a_library() -> None:
    with pytest.raises(ValueError, match="no library"):
        StubImmich().face_source()


def test_reassign_gives_a_person_without_a_feature_face_the_moved_face(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    assert stub.library is not None
    person = corpus.largest_person[0]
    stub.library.people[person].feature_face_id = None
    loose = next(face for face, owner in stub.library.face_person.items() if owner is None)
    client(stub).reassign_face(person, loose)
    assert stub.library.people[person].feature_face_id == loose
    other = next(face for face, owner in stub.library.face_person.items() if owner is None)
    client(stub).reassign_face(person, other)
    assert stub.library.people[person].feature_face_id == loose


def test_reassign_moves_a_feature_face_off_the_person_that_lost_it(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    assert stub.library is not None
    old, new = unnamed(stub, 2)
    featured = stub.library.people[old].feature_face_id
    assert featured is not None
    client(stub).reassign_face(new, featured)
    replacement = stub.library.people[old].feature_face_id
    assert replacement != featured
    if replacement is not None:
        assert stub.library.face_person[replacement] == old


def test_reassign_off_a_one_face_person_leaves_no_feature_face(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    assert stub.library is not None
    ones = [pid for pid in stub.library.people if len(faces_of(stub, pid)) == 1]
    old = ones[0]
    new = next(pid for pid in stub.library.people if pid != old)
    (face,) = faces_of(stub, old)
    client(stub).reassign_face(new, face)
    assert stub.library.people[old].feature_face_id is None


def test_merge_answers_no_permission_for_every_unplaceable_id(corpus: Corpus) -> None:
    stub = library_stub(corpus)
    a, b, _ = unnamed(stub, 3)
    ghost = "00000000-0000-4000-8000-0000000000ff"
    results = client(stub).merge_people([ghost, a, b])
    assert results[0] == BulkIdResult(ghost, False, "no_permission")
    assert results[1].success
