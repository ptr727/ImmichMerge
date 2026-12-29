import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from stub_immich import KeyRecord, StubAsset, StubImmich

from immich_merge.fingerprint import edits_fingerprint
from immich_merge.immich_client import ImmichClient, ImmichError


def client_for(handler: httpx.MockTransport) -> ImmichClient:
    return ImmichClient("http://immich-server.example.invalid:2283", "key-value", transport=handler)


def test_success_and_headers() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/server/version":
            return httpx.Response(200, json={"major": 4, "minor": 0, "patch": 0})
        if request.url.path == "/api/users/me":
            return httpx.Response(200, json={"id": "u1"})
        return httpx.Response(200, json={"permissions": ["person.merge", "person.read"]})

    client = client_for(httpx.MockTransport(handler))
    assert client.server_version() == "4.0.0"
    assert client.my_user() == {"id": "u1"}
    assert client.api_key_info().permissions == ["person.merge", "person.read"]
    client.close()
    assert seen[0].headers["x-api-key"] == "key-value"
    assert seen[0].headers["accept"] == "application/json"


def test_missing_permissions_field_is_reported() -> None:
    client = client_for(httpx.MockTransport(lambda _r: httpx.Response(200, json={"name": "k"})))
    assert client.api_key_info().permissions is None


def test_unauthorized() -> None:
    client = client_for(httpx.MockTransport(lambda _r: httpx.Response(401, json={})))
    with pytest.raises(ImmichError, match="rejected"):
        client.server_version()


def test_server_error_and_bad_body() -> None:
    with pytest.raises(ImmichError, match="HTTP 500"):
        client_for(httpx.MockTransport(lambda _r: httpx.Response(500))).server_version()
    with pytest.raises(ImmichError, match="invalid JSON"):
        client_for(httpx.MockTransport(lambda _r: httpx.Response(200, text="nope"))).server_version()
    with pytest.raises(ImmichError, match="unexpected body"):
        client_for(httpx.MockTransport(lambda _r: httpx.Response(200, json=[1]))).server_version()


def test_unreachable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ImmichError, match="unreachable"):
        client_for(httpx.MockTransport(handler)).server_version()


def dropping_once(calls: list[str], answer: httpx.Response) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if len(calls) == 1:
            raise httpx.RemoteProtocolError("Server disconnected", request=request)
        return answer

    return httpx.MockTransport(handler)


def test_a_get_whose_connection_dropped_is_retried_once() -> None:
    calls: list[str] = []
    version = httpx.Response(200, json={"major": 2, "minor": 5, "patch": 0})
    assert client_for(dropping_once(calls, version)).server_version() == "2.5.0"
    assert calls == ["GET", "GET"]


def test_a_get_or_an_image_whose_connection_drops_twice_is_unreachable() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        raise httpx.RemoteProtocolError("Server disconnected", request=request)

    with pytest.raises(ImmichError, match="RemoteProtocolError"):
        client_for(httpx.MockTransport(handler)).server_version()
    assert len(calls) == 2
    with pytest.raises(ImmichError, match="RemoteProtocolError"):
        client_for(httpx.MockTransport(handler)).asset_image(str(uuid.uuid4()), "preview")
    assert len(calls) == 4


def test_a_write_whose_connection_dropped_is_not_retried() -> None:
    calls: list[str] = []
    with pytest.raises(ImmichError, match="RemoteProtocolError"):
        client_for(dropping_once(calls, httpx.Response(200, json=[]))).merge_people([str(uuid.uuid4())])
    assert calls == ["POST"]


def test_an_image_whose_connection_dropped_is_retried_once() -> None:
    calls: list[str] = []
    image = httpx.Response(200, content=b"png", headers={"content-type": "image/png"})
    fetched = client_for(dropping_once(calls, image)).asset_image(str(uuid.uuid4()), "preview")
    assert fetched.content == b"png"
    assert calls == ["GET", "GET"]


class DroppingBody(httpx.SyncByteStream):
    def __iter__(self) -> Any:
        yield b"pn"
        raise httpx.ReadError("Connection reset")


def test_an_image_whose_body_read_dropped_is_fetched_again_once() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if len(calls) == 1:
            return httpx.Response(200, stream=DroppingBody(), headers={"content-type": "image/png"})
        return httpx.Response(200, content=b"png", headers={"content-type": "image/png"})

    fetched = client_for(httpx.MockTransport(handler)).asset_image(str(uuid.uuid4()), "preview")
    assert fetched.content == b"png"
    assert calls == ["GET", "GET"]


def test_an_image_fetch_retries_its_send_and_its_body_read_once_each() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if len(calls) == 1:
            raise httpx.RemoteProtocolError("Server disconnected", request=request)
        if len(calls) == 2:
            return httpx.Response(200, stream=DroppingBody(), headers={"content-type": "image/png"})
        return httpx.Response(200, content=b"png", headers={"content-type": "image/png"})

    fetched = client_for(httpx.MockTransport(handler)).asset_image(str(uuid.uuid4()), "preview")
    assert fetched.content == b"png"
    assert calls == ["GET", "GET", "GET"]


def test_an_image_fetch_without_a_redirect_never_sends_more_than_three_requests() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if len(calls) == 1:
            raise httpx.RemoteProtocolError("Server disconnected", request=request)
        if len(calls) == 2:
            return httpx.Response(200, stream=DroppingBody(), headers={"content-type": "image/png"})
        raise httpx.RemoteProtocolError("Server disconnected", request=request)

    with pytest.raises(ImmichError, match="RemoteProtocolError"):
        client_for(httpx.MockTransport(handler)).asset_image(str(uuid.uuid4()), "preview")
    assert calls == ["GET", "GET", "GET"]


def test_forbidden_names_immichs_reason() -> None:
    body = {"message": "Missing required permission: queue.read"}
    client = client_for(httpx.MockTransport(lambda _r: httpx.Response(403, json=body)))
    with pytest.raises(ImmichError, match=r"HTTP 403\): Missing required permission: queue.read") as caught:
        client.queues()
    assert caught.value.status == 403


@pytest.mark.parametrize(
    ("response", "suffix"),
    [
        (httpx.Response(400, json={"message": ["a", "b"]}), "HTTP 400 for /api/admin/config: a; b"),
        (httpx.Response(400, json={"message": ""}), "HTTP 400 for /api/admin/config"),
        (httpx.Response(400, json=["x"]), "HTTP 400 for /api/admin/config"),
        (httpx.Response(400, text="plain"), "HTTP 400 for /api/admin/config"),
    ],
)
def test_error_reason_forms(response: httpx.Response, suffix: str) -> None:
    client = client_for(httpx.MockTransport(lambda _r: response))
    with pytest.raises(ImmichError) as caught:
        client.update_admin_config({"a": 1})
    assert str(caught.value).endswith(suffix)


def test_a_missing_fields_route_is_an_error() -> None:
    missing = client_for(httpx.MockTransport(lambda _r: httpx.Response(404, json={"message": "Cannot GET"})))
    with pytest.raises(ImmichError, match="HTTP 404"):
        missing.admin_config_fields()
    failing = client_for(httpx.MockTransport(lambda _r: httpx.Response(500)))
    with pytest.raises(ImmichError, match="HTTP 500"):
        failing.admin_config_fields()


@pytest.mark.parametrize("call", ["admin_config_fields", "queues"])
def test_list_routes_refuse_an_object(call: str) -> None:
    client = client_for(httpx.MockTransport(lambda _r: httpx.Response(200, json={"a": 1})))
    with pytest.raises(ImmichError, match="unexpected body"):
        getattr(client, call)()


def test_list_routes_skip_non_objects() -> None:
    client = client_for(httpx.MockTransport(lambda _r: httpx.Response(200, json=[{"name": "q"}, 3])))
    assert client.queues() == [{"name": "q"}]


def test_writes_get_a_long_read_timeout_and_reads_keep_the_short_one() -> None:
    timeouts: dict[tuple[str, str], float | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        timeouts[(request.method, request.url.path)] = request.extensions["timeout"]["read"]
        if request.url.path == "/api/people/merge":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"major": 4, "minor": 0, "patch": 0})

    client = client_for(httpx.MockTransport(handler))
    person, face = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
    client.server_version()
    client.merge_people([person])
    client.reassign_face(person, face)
    assert timeouts == {
        ("GET", "/api/server/version"): 10.0,
        ("POST", "/api/people/merge"): 300.0,
        ("PUT", f"/api/faces/{person}"): 300.0,
    }


ASSET, OTHER, FOREIGN, SHARED, EDIT_ID = (str(uuid.UUID(int=n, version=4)) for n in (11, 12, 13, 14, 15))
EDIT_PERMISSIONS = ["asset.edit.get", "asset.edit.create", "asset.edit.delete", "job.create", "asset.read"]
CROP = {"action": "crop", "parameters": {"x": 10, "y": 20, "width": 300, "height": 200}}
ROTATE = {"action": "rotate", "parameters": {"angle": 90}}
MIRROR = {"action": "mirror", "parameters": {"axis": "horizontal"}}


def stub_with_assets(permissions: list[str] | None = None) -> StubImmich:
    stub = StubImmich()
    stub.keys["key-value"] = KeyRecord(EDIT_PERMISSIONS if permissions is None else permissions, admin=False)
    stub.assets = {
        ASSET: StubAsset(),
        OTHER: StubAsset(),
        FOREIGN: StubAsset(owned=False),
        SHARED: StubAsset(edits=[{"id": EDIT_ID, **ROTATE}], owned=False, shared=True),
    }
    return stub


def client_over(stub: StubImmich) -> ImmichClient:
    return ImmichClient("http://immich-server.example.invalid:2283", "key-value", transport=stub.transport())


def test_edits_are_replaced_read_back_and_cleared() -> None:
    stub = stub_with_assets()
    client = client_over(stub)
    assert client.asset_edits(ASSET) == []
    stored = client.replace_asset_edits(ASSET, [CROP, ROTATE, MIRROR])
    assert [(edit["action"], edit["parameters"]) for edit in stored] == [
        (CROP["action"], CROP["parameters"]),
        (ROTATE["action"], ROTATE["parameters"]),
        (MIRROR["action"], MIRROR["parameters"]),
    ]
    assert len({edit["id"] for edit in stored}) == 3
    read = client.asset_edits(ASSET)
    assert read == stored
    assert edits_fingerprint(read) == edits_fingerprint([CROP, ROTATE, MIRROR])
    client.delete_asset_edits(ASSET)
    assert client.asset_edits(ASSET) == []
    assert stub.assets[OTHER].edits == []


def test_a_replace_sends_each_edit_as_its_action_and_parameters_only() -> None:
    stub = stub_with_assets()
    client = client_over(stub)
    first = client.replace_asset_edits(ASSET, [ROTATE])
    client.replace_asset_edits(ASSET, [*first, MIRROR])
    put = [request for request in stub.requests if request.method == "PUT"][-1]
    assert json.loads(put.content) == {"edits": [ROTATE, MIRROR]}
    assert put.extensions["timeout"]["read"] == 300.0


def test_an_empty_replace_is_refused_before_anything_is_sent() -> None:
    stub = stub_with_assets()
    with pytest.raises(ValueError, match="delete_asset_edits"):
        client_over(stub).replace_asset_edits(ASSET, [])
    assert stub.requests == []


@pytest.mark.parametrize(
    ("edits", "reason"),
    [
        ([ROTATE, CROP], "Crop action must be the first edit action"),
        ([ROTATE, {"action": "rotate", "parameters": {"angle": 180}}], "Duplicate edit actions are not allowed"),
        ([MIRROR, MIRROR], "Duplicate edit actions are not allowed"),
        ([{"action": "rotate", "parameters": {"angle": 45}}], "Validation failed"),
        ([{"action": "crop", "parameters": {"x": 3900, "y": 0, "width": 200, "height": 10}}], "out of bounds"),
    ],
)
def test_immich_refuses_an_invalid_edit_list(edits: list[dict[str, Any]], reason: str) -> None:
    stub = stub_with_assets()
    with pytest.raises(ImmichError, match=reason) as caught:
        client_over(stub).replace_asset_edits(ASSET, edits)
    assert caught.value.status == 400
    assert stub.assets[ASSET].edits == []


def test_two_mirrors_on_different_axes_are_allowed() -> None:
    other_axis = {"action": "mirror", "parameters": {"axis": "vertical"}}
    stored = client_over(stub_with_assets()).replace_asset_edits(ASSET, [MIRROR, other_axis])
    assert [edit["parameters"]["axis"] for edit in stored] == ["horizontal", "vertical"]


@pytest.mark.parametrize(
    ("asset", "reason"),
    [
        (StubAsset(refusal="Only images can be edited"), "Only images can be edited"),
        (StubAsset(size=None), "Asset dimensions are not available for editing"),
        (StubAsset(owned=False), "no asset.edit.create access"),
    ],
)
def test_immich_refuses_an_edit_to_an_asset_it_cannot_edit(asset: StubAsset, reason: str) -> None:
    stub = stub_with_assets()
    stub.assets[ASSET] = asset
    with pytest.raises(ImmichError, match=reason):
        client_over(stub).replace_asset_edits(ASSET, [ROTATE])


def test_a_shared_asset_reads_its_edits_and_refuses_every_write() -> None:
    stub = stub_with_assets()
    client = client_over(stub)
    assert client.asset_edits(SHARED) == [{"id": EDIT_ID, **ROTATE}]
    with pytest.raises(ImmichError, match=r"no asset\.edit\.create access"):
        client.replace_asset_edits(SHARED, [MIRROR])
    with pytest.raises(ImmichError, match=r"no asset\.edit\.delete access"):
        client.delete_asset_edits(SHARED)
    with pytest.raises(ImmichError, match=r"no asset\.update access"):
        client.refresh_faces([SHARED])
    assert stub.assets[SHARED].edits == [{"id": EDIT_ID, **ROTATE}]


def test_another_users_asset_is_refused_on_every_edit_route() -> None:
    client = client_over(stub_with_assets())
    with pytest.raises(ImmichError, match=r"no asset\.read access"):
        client.asset_edits(FOREIGN)
    with pytest.raises(ImmichError, match=r"no asset\.edit\.delete access"):
        client.delete_asset_edits(FOREIGN)


PERMISSION_CALLS: list[tuple[Callable[[ImmichClient], object], str]] = [
    (lambda client: client.asset_edits(ASSET), "asset.edit.get"),
    (lambda client: client.replace_asset_edits(ASSET, [ROTATE]), "asset.edit.create"),
    (lambda client: client.delete_asset_edits(ASSET), "asset.edit.delete"),
    (lambda client: client.refresh_faces([ASSET]), "job.create"),
    (lambda client: client.smart_search("a sideways photo", 10), "asset.read"),
]


@pytest.mark.parametrize(("call", "permission"), PERMISSION_CALLS)
def test_each_call_needs_its_permission(call: Callable[[ImmichClient], object], permission: str) -> None:
    stub = stub_with_assets([item for item in EDIT_PERMISSIONS if item != permission])
    with pytest.raises(ImmichError, match=f"HTTP 403\\): Missing required permission: {permission}"):
        call(client_over(stub))


def test_an_edit_answer_of_the_wrong_shape_is_refused() -> None:
    bodies: list[object] = [
        {"assetId": ASSET},
        {"edits": [3]},
        {"edits": [{"id": "e", "action": "rotate"}]},
        {"edits": [{"id": 1, "action": "rotate", "parameters": {"angle": 90}}]},
    ]
    for body in bodies:
        client = client_for(httpx.MockTransport(lambda _r, body=body: httpx.Response(200, json=body)))
        with pytest.raises(ImmichError, match="unexpected body"):
            client.asset_edits(ASSET)


def test_an_asset_id_that_is_not_a_uuid_is_refused_before_anything_is_sent() -> None:
    stub = stub_with_assets()
    client = client_over(stub)
    for call in (
        lambda: client.asset_edits("../server/version"),
        lambda: client.replace_asset_edits("nope", [ROTATE]),
        lambda: client.delete_asset_edits("nope"),
        lambda: client.refresh_faces([ASSET, "nope"]),
    ):
        with pytest.raises(ValueError, match="asset id is not a UUID"):
            call()
    assert stub.requests == []


def test_a_delete_that_answers_200_is_not_taken_as_done() -> None:
    client = client_for(httpx.MockTransport(lambda _r: httpx.Response(200, json={})))
    with pytest.raises(ImmichError, match="HTTP 200"):
        client.delete_asset_edits(ASSET)


def test_refresh_faces_queues_the_detection_job() -> None:
    stub = stub_with_assets()
    client_over(stub).refresh_faces([ASSET, OTHER])
    assert stub.asset_jobs == [{"assetIds": [ASSET, OTHER], "name": "refresh-faces"}]


def test_refresh_faces_is_refused_where_any_asset_is_not_the_owners() -> None:
    stub = stub_with_assets()
    with pytest.raises(ImmichError, match=r"no asset\.update access"):
        client_over(stub).refresh_faces([ASSET, FOREIGN])
    assert stub.asset_jobs == []


def test_smart_search_sends_the_current_shape_and_answers_ids_best_first() -> None:
    stub = stub_with_assets()
    stub.smart_results = [OTHER, ASSET, FOREIGN]
    client = client_over(stub)
    assert client.smart_search("a sideways photo", 2) == [OTHER, ASSET]
    assert client.smart_search("a sideways photo", 1000, {"type": {"eq": "IMAGE"}}) == [OTHER, ASSET, FOREIGN]
    sent = [json.loads(request.content) for request in stub.requests]
    assert sent == [
        {"query": "a sideways photo", "size": 2, "filter": {}},
        {"query": "a sideways photo", "size": 1000, "filter": {"type": {"eq": "IMAGE"}}},
    ]


def test_smart_search_names_immichs_reason_where_it_is_off() -> None:
    stub = stub_with_assets()
    stub.smart_search_enabled = False
    with pytest.raises(ImmichError, match="HTTP 400 for /api/search/smart: Smart search is not enabled") as caught:
        client_over(stub).smart_search("a sideways photo", 10)
    assert caught.value.status == 400


@pytest.mark.parametrize(
    "search_filter",
    [
        {"createdAfter": "2024-01-01T00:00:00.000Z"},
        {"createdAt": {}},
        {"createdAt": {"since": "2024-01-01T00:00:00.000Z"}},
        {"createdAt": {"gte": "2024-01-01T00:00:00"}},
    ],
)
def test_smart_search_refuses_a_filter_immich_would_refuse(search_filter: dict[str, Any]) -> None:
    stub = stub_with_assets()
    with pytest.raises(ImmichError, match="Validation failed") as caught:
        client_over(stub).smart_search("a sideways photo", 10, search_filter)
    assert caught.value.status == 400


@pytest.mark.parametrize("size", [0, 1001])
def test_smart_search_refuses_a_size_immich_would_refuse(size: int) -> None:
    stub = stub_with_assets()
    with pytest.raises(ValueError, match="size must be 1 to 1000"):
        client_over(stub).smart_search("a sideways photo", size)
    assert stub.requests == []


@pytest.mark.parametrize(
    "body",
    [
        {"albums": {}},
        {"assets": []},
        {"assets": {"items": {}}},
        {"assets": {"items": [3]}},
        {"assets": {"items": [{"id": 5}]}},
    ],
)
def test_a_smart_search_answer_of_the_wrong_shape_is_refused(body: object) -> None:
    client = client_for(httpx.MockTransport(lambda _r: httpx.Response(200, json=body)))
    with pytest.raises(ImmichError, match="unexpected body"):
        client.smart_search("a sideways photo", 10)


PERSON = "00000000-0000-4000-8000-000000000001"


def test_create_person_sends_the_fields_and_answers_the_new_id() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"id": PERSON})

    client = client_for(httpx.MockTransport(handler))
    assert client.create_person({"name": "Ada", "isHidden": True}) == PERSON
    assert (seen[0].method, seen[0].url.path) == ("POST", "/api/people")
    assert json.loads(seen[0].content) == {"name": "Ada", "isHidden": True}
    assert seen[0].extensions["timeout"]["read"] == 300.0


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"id": PERSON}),
        httpx.Response(201, content=b"not json"),
        httpx.Response(201, json=[PERSON]),
        httpx.Response(201, json={"id": 3}),
    ],
)
def test_create_person_refuses_an_unexpected_answer(response: httpx.Response) -> None:
    client = client_for(httpx.MockTransport(lambda _r: response))
    with pytest.raises(ImmichError):
        client.create_person({})


def test_update_person_patches_the_given_fields_and_clears_with_empty_and_null() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": PERSON})

    client = client_for(httpx.MockTransport(handler))
    assert client.update_person(PERSON, {"name": "", "birthDate": None}) == {"id": PERSON}
    assert (seen[0].method, seen[0].url.path) == ("PATCH", f"/api/people/{PERSON}")
    assert json.loads(seen[0].content) == {"name": "", "birthDate": None}
    with pytest.raises(ValueError, match="person id"):
        client.update_person("not-a-uuid", {"name": "x"})


def test_delete_person_expects_204() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    client = client_for(httpx.MockTransport(handler))
    client.delete_person(PERSON)
    assert (seen[0].method, seen[0].url.path) == ("DELETE", f"/api/people/{PERSON}")
    refused = client_for(httpx.MockTransport(lambda _r: httpx.Response(400, json={"message": "no"})))
    with pytest.raises(ImmichError) as error:
        refused.delete_person(PERSON)
    assert error.value.status == 400
    with pytest.raises(ValueError, match="person id"):
        client.delete_person("nope")
