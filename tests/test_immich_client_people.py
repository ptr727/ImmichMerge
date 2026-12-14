import json
import uuid
from collections.abc import Generator

import httpx
import pytest

from immich_people_merge.immich_client import BulkIdResult, ImageBytes, ImmichClient, ImmichError, check_uuid

BASE = "http://immich-server.example.invalid:2283"
A, B, C = (str(uuid.UUID(int=n, version=4)) for n in (1, 2, 3))


def client_for(handler: httpx.MockTransport) -> ImmichClient:
    return ImmichClient(BASE, "key-value", transport=handler)


def answer(response: httpx.Response) -> ImmichClient:
    return client_for(httpx.MockTransport(lambda _r: response))


def test_merge_sends_ids_and_parses_results() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[{"id": A, "success": True}, {"id": B, "success": False, "error": "not_found"}])

    results = client_for(httpx.MockTransport(handler)).merge_people([A, B])
    assert results == [BulkIdResult(A, True, None), BulkIdResult(B, False, "not_found")]
    assert (seen[0].method, seen[0].url.path) == ("POST", "/api/people/merge")
    assert json.loads(seen[0].content) == {"ids": [A, B]}


@pytest.mark.parametrize(
    "body",
    [
        {"id": A},
        ["x"],
        [{"id": A}],
        [{"id": 5, "success": True}],
        [{"id": A, "success": "yes"}],
        [{"id": A, "success": False, "error": 7}],
    ],
)
def test_merge_rejects_unexpected_shapes(body: object) -> None:
    with pytest.raises(ImmichError, match="unexpected body"):
        answer(httpx.Response(200, json=body)).merge_people([A, B])


def test_merge_surfaces_immichs_400() -> None:
    client = answer(httpx.Response(400, json={"message": "Cannot merge a person into themselves"}))
    with pytest.raises(ImmichError, match="Cannot merge a person into themselves") as caught:
        client.merge_people([A, B])
    assert caught.value.status == 400


def test_reassign_puts_the_person_in_the_path_and_the_face_in_the_body() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": A, "name": "", "isHidden": False})

    result = client_for(httpx.MockTransport(handler)).reassign_face(A, B)
    assert result["id"] == A
    assert (seen[0].method, seen[0].url.path) == ("PUT", f"/api/faces/{A}")
    assert json.loads(seen[0].content) == {"id": B}


def test_check_uuid_accepts_only_canonical_form() -> None:
    assert check_uuid(A.upper(), "id") == A
    for bad in ("", "abc", A.replace("-", ""), f"{A}/..", f"{{{A}}}"):
        with pytest.raises(ValueError, match="UUID"):
            check_uuid(bad, "id")


def test_asset_image_sends_edited_false_and_the_size() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"jpeg-bytes", headers={"content-type": "image/jpeg"})

    image = client_for(httpx.MockTransport(handler)).asset_image(A, "preview")
    assert image == ImageBytes(b"jpeg-bytes", "image/jpeg")
    assert seen[0].url.path == f"/api/assets/{A}/thumbnail"
    assert dict(seen[0].url.params) == {"size": "preview", "edited": "false"}
    assert seen[0].headers["x-api-key"] == "key-value"


def test_unknown_size_is_refused() -> None:
    with pytest.raises(ValueError, match="size"):
        client_for(httpx.MockTransport(lambda _r: httpx.Response(200))).asset_image(A, "huge")


def test_image_without_content_type_is_octet_stream() -> None:
    assert (
        answer(httpx.Response(200, content=b"x")).asset_image(A, "preview").content_type == "application/octet-stream"
    )


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(401), "rejected the API key"),
        (httpx.Response(403, json={"message": "Missing required permission: asset.view"}), r"HTTP 403\): Missing"),
        (httpx.Response(400, json={"message": "Not found or no asset.view access"}), "HTTP 400 for .*: Not found"),
        (httpx.Response(204), "HTTP 204"),
        (httpx.Response(500), "HTTP 500"),
    ],
)
def test_image_errors_share_the_json_wording(response: httpx.Response, message: str) -> None:
    with pytest.raises(ImmichError, match=message):
        answer(response).asset_image(A, "preview")


def test_image_unreachable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ImmichError, match="unreachable"):
        client_for(httpx.MockTransport(handler)).asset_image(A, "preview")


def test_same_origin_redirect_is_followed_with_the_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/thumbnail"):
            return httpx.Response(302, headers={"location": f"/api/assets/{A}/original"})
        return httpx.Response(200, content=b"original", headers={"content-type": "image/jpeg"})

    image = client_for(httpx.MockTransport(handler)).asset_image(A, "fullsize")
    assert image.content == b"original"
    assert [request.url.path for request in seen] == [f"/api/assets/{A}/thumbnail", f"/api/assets/{A}/original"]
    assert seen[1].headers["x-api-key"] == "key-value"


def test_cross_origin_redirect_is_refused() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"location": "http://elsewhere.example.invalid/steal"})

    with pytest.raises(ImmichError, match="another origin"):
        client_for(httpx.MockTransport(handler)).asset_image(A, "fullsize")
    assert len(seen) == 1


def test_redirect_loop_and_missing_location_are_refused() -> None:
    loop = client_for(httpx.MockTransport(lambda _r: httpx.Response(302, headers={"location": "/again"})))
    with pytest.raises(ImmichError, match="too many times"):
        loop.asset_image(A, "fullsize")
    bare = answer(httpx.Response(302))
    with pytest.raises(ImmichError, match="without a location"):
        bare.asset_image(A, "fullsize")


class TrackedBody(httpx.SyncByteStream):
    def __init__(self) -> None:
        self.closed = False

    def __iter__(self) -> Generator[bytes]:
        yield b"abc"
        yield b"def"

    def close(self) -> None:
        self.closed = True


def test_stream_yields_type_and_chunks_then_closes() -> None:
    body = TrackedBody()
    client = answer(httpx.Response(200, stream=body, headers={"content-type": "image/webp"}))
    with client.stream_asset_image(B, "thumbnail") as (content_type, chunks):
        assert content_type == "image/webp"
        assert b"".join(chunks) == b"abcdef"
    assert body.closed


@pytest.mark.parametrize("edited", [False, True])
def test_stream_asks_for_the_edited_image_only_when_told(edited: bool) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"jpeg-bytes", headers={"content-type": "image/jpeg"})

    with client_for(httpx.MockTransport(handler)).stream_asset_image(B, "preview", edited=edited) as (_, chunks):
        assert b"".join(chunks) == b"jpeg-bytes"
    assert dict(seen[0].url.params) == {"size": "preview", "edited": "true" if edited else "false"}


class BrokenErrorBody(httpx.SyncByteStream):
    def __iter__(self) -> Generator[bytes]:
        raise httpx.ReadTimeout("timed out")
        yield b""


@pytest.mark.parametrize("call", ["asset", "stream"])
def test_an_error_body_that_cannot_be_read_is_an_immich_error(call: str) -> None:
    client = answer(httpx.Response(500, stream=BrokenErrorBody()))
    with pytest.raises(ImmichError, match="unreachable"):
        if call == "asset":
            client.asset_image(A, "preview")
        else:
            with client.stream_asset_image(A, "preview"):
                pytest.fail("the stream opened")


def test_stream_raises_on_error_status_when_opened() -> None:
    client = answer(httpx.Response(403, json={"message": "Missing required permission: asset.view"}))
    with pytest.raises(ImmichError, match="HTTP 403"), client.stream_asset_image(C, "preview"):
        pytest.fail("the stream opened")


class BrokenBody(httpx.SyncByteStream):
    def __iter__(self) -> Generator[bytes]:
        yield b"abc"
        raise httpx.ReadError("connection dropped")


def test_a_body_that_breaks_while_reading_is_unreachable() -> None:
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, stream=BrokenBody(), headers={"content-type": "image/jpeg"})

    client = ImmichClient(
        "http://immich-server.example.invalid:2283", "key-value", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(ImmichError, match="unreachable"):
        client.asset_image(A, "preview")
    assert len(calls) == 2


def test_leaving_the_stream_unread_still_closes_it() -> None:
    body = TrackedBody()
    client = answer(httpx.Response(200, stream=body, headers={"content-type": "image/webp"}))
    with client.stream_asset_image(B, "thumbnail"):
        assert not body.closed
    assert body.closed
