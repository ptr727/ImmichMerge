"""The machine-learning client against httpx.MockTransport: the request shape, the answer, and each failure."""

import json

import httpx
import numpy as np
import pytest

from immich_people_merge.immich_client import (
    ML_ENCODE_TIMEOUT,
    READ_TIMEOUT,
    MachineLearningAssetError,
    MachineLearningClient,
    MachineLearningServiceError,
    choose_ml_url,
)

MODEL = "ViT-Test__synthetic"


def answer(embedding: object) -> httpx.Response:
    return httpx.Response(200, json={"clip": embedding, "imageHeight": 2, "imageWidth": 3})


def client_for(handler: httpx.MockTransport) -> MachineLearningClient:
    return MachineLearningClient("http://ml.invalid:3003", handler)


def test_encode_posts_a_multipart_form_with_the_entries_and_the_image_and_no_credential() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer("[0.5, -1.0, 2]")

    vector = client_for(httpx.MockTransport(handler)).encode(b"\x89PNG-bytes", MODEL)
    (request,) = seen
    assert request.method == "POST"
    assert request.url.path == "/predict"
    assert request.headers["content-type"].startswith("multipart/form-data")
    assert "x-api-key" not in request.headers
    assert "authorization" not in request.headers
    body = request.content
    assert b'name="entries"' in body
    assert json.dumps({"clip": {"visual": {"modelName": MODEL}}}).encode() in body
    assert b'name="image"' in body
    assert b"\x89PNG-bytes" in body
    assert request.extensions["timeout"]["read"] == ML_ENCODE_TIMEOUT.read == 120.0
    assert vector.dtype == np.float32
    assert vector.tolist() == [0.5, -1.0, 2.0]


def test_ping_expects_pong_within_the_read_timeout() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text="pong")

    client_for(httpx.MockTransport(handler)).ping()
    assert seen[0].url.path == "/ping"
    assert seen[0].extensions["timeout"]["read"] == READ_TIMEOUT.read == 10.0
    assert "x-api-key" not in seen[0].headers


@pytest.mark.parametrize("response", [httpx.Response(200, text="nope"), httpx.Response(503), httpx.Response(404)])
def test_ping_refuses_any_other_answer(response: httpx.Response) -> None:
    with pytest.raises(MachineLearningServiceError):
        client_for(httpx.MockTransport(lambda _request: response)).ping()


def test_a_4xx_answer_is_an_error_about_that_asset() -> None:
    for status in (400, 415, 422):
        with pytest.raises(MachineLearningAssetError, match=str(status)):
            client_for(httpx.MockTransport(lambda _request, s=status: httpx.Response(s))).encode(b"x", MODEL)


def test_a_5xx_answer_is_a_service_failure() -> None:
    with pytest.raises(MachineLearningServiceError, match="503"):
        client_for(httpx.MockTransport(lambda _request: httpx.Response(503))).encode(b"x", MODEL)


@pytest.mark.parametrize("error", [httpx.ConnectError("down"), httpx.ReadTimeout("slow")])
def test_a_connection_failure_or_timeout_is_a_service_failure(error: httpx.HTTPError) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise error

    with pytest.raises(MachineLearningServiceError, match="unreachable"):
        client_for(httpx.MockTransport(handler)).encode(b"x", MODEL)
    with pytest.raises(MachineLearningServiceError, match="unreachable"):
        client_for(httpx.MockTransport(handler)).ping()


@pytest.mark.parametrize(
    "error",
    [httpx.RemoteProtocolError("Server disconnected"), httpx.ReadError("reset by peer"), httpx.WriteError("reset")],
)
def test_a_dropped_connection_is_retried_once(error: httpx.HTTPError) -> None:
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise error
        return answer("[0.5, 0.25]")

    vector = client_for(httpx.MockTransport(handler)).encode(b"x", MODEL)
    assert vector.tolist() == [0.5, 0.25]
    assert len(calls) == 2


def test_a_connection_dropped_twice_is_a_service_failure() -> None:
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.RemoteProtocolError("Server disconnected")

    with pytest.raises(MachineLearningServiceError, match="RemoteProtocolError"):
        client_for(httpx.MockTransport(handler)).encode(b"x", MODEL)
    assert len(calls) == 2


def test_a_refused_connection_or_timeout_is_not_retried() -> None:
    for error in (httpx.ConnectError("down"), httpx.ReadTimeout("slow")):
        calls: list[int] = []

        def handler(
            _request: httpx.Request, failure: httpx.HTTPError = error, seen: list[int] = calls
        ) -> httpx.Response:
            seen.append(1)
            raise failure

        with pytest.raises(MachineLearningServiceError):
            client_for(httpx.MockTransport(handler)).encode(b"x", MODEL)
        assert len(calls) == 1


@pytest.mark.parametrize(
    "embedding",
    [
        "not json",
        "[]",
        "{}",
        '["a", 1]',
        "[1, [2]]",
        "[1, null]",
        [0.5, 1.0],
        None,
        7,
    ],
)
def test_an_answer_that_is_no_array_of_numbers_is_a_service_failure(embedding: object) -> None:
    with pytest.raises(MachineLearningServiceError, match=r"array|parseable"):
        client_for(httpx.MockTransport(lambda _request: answer(embedding))).encode(b"x", MODEL)


def test_an_answer_with_no_clip_field_or_json_is_a_service_failure() -> None:
    for response in (
        httpx.Response(200, json={"other": 1}),
        httpx.Response(200, text="plain"),
        httpx.Response(200, json=[1]),
    ):
        with pytest.raises(MachineLearningServiceError, match="parseable"):
            client_for(httpx.MockTransport(lambda _request, r=response: r)).encode(b"x", MODEL)


def test_the_dimension_is_left_to_the_caller() -> None:
    vector = client_for(httpx.MockTransport(lambda _request: answer("[1, 2, 3]"))).encode(b"x", MODEL)
    assert vector.shape == (3,)


def pings(answering: set[str]) -> tuple[httpx.MockTransport, list[str]]:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url.copy_with(path="")).rstrip("/"))
        up = str(request.url.copy_with(path="")).rstrip("/") in answering
        return httpx.Response(200, text="pong") if up else httpx.Response(503)

    return httpx.MockTransport(handler), asked


def test_each_url_that_fails_its_ping_is_named_with_the_pings_own_reason() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "down.invalid":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with pytest.raises(MachineLearningServiceError) as error:
        choose_ml_url(["http://down.invalid:3003", "http://server.invalid:2283"], None, transport)
    assert str(error.value) == (
        "No machine-learning service answered at: "
        "http://down.invalid:3003 (The service is unreachable: ConnectError), "
        "http://server.invalid:2283 (The service answered HTTP 404 to its ping)"
    )


def test_the_first_configured_url_that_answers_wins() -> None:
    transport, asked = pings({"http://b.invalid:3003"})
    urls = ["http://a.invalid:3003/", "http://b.invalid:3003", "http://c.invalid:3003"]
    assert choose_ml_url(urls, None, transport) == "http://b.invalid:3003"
    assert asked == ["http://a.invalid:3003", "http://b.invalid:3003"]


def test_a_non_blank_override_is_the_only_candidate() -> None:
    transport, asked = pings({"http://a.invalid:3003", "http://o.invalid:9"})
    assert choose_ml_url(["http://a.invalid:3003"], " http://o.invalid:9/ ", transport) == "http://o.invalid:9"
    assert asked == ["http://o.invalid:9"]
    down, _ = pings(set())
    with pytest.raises(MachineLearningServiceError, match=r"o\.invalid"):
        choose_ml_url(["http://a.invalid:3003"], "http://o.invalid:9", down)


def test_a_blank_override_falls_back_to_the_configured_urls() -> None:
    transport, _ = pings({"http://a.invalid:3003"})
    assert choose_ml_url(["http://a.invalid:3003"], "   ", transport) == "http://a.invalid:3003"


def test_no_answering_url_is_an_error_naming_each_one_tried() -> None:
    transport, asked = pings(set())
    with pytest.raises(MachineLearningServiceError) as caught:
        choose_ml_url(["http://a.invalid:3003", "http://b.invalid:3003"], None, transport)
    assert "http://a.invalid:3003" in str(caught.value)
    assert "http://b.invalid:3003" in str(caught.value)
    assert len(asked) == 2


def test_no_url_at_all_is_an_error() -> None:
    with pytest.raises(MachineLearningServiceError, match="No machine-learning"):
        choose_ml_url([], None)


def test_a_lone_slash_is_dropped_rather_than_tried() -> None:
    transport, asked = pings({"http://a.invalid:3003"})
    assert choose_ml_url(["/", "http://a.invalid:3003/"], "/", transport) == "http://a.invalid:3003"
    assert len(asked) == 1


def test_a_malformed_url_is_skipped_and_the_next_one_is_tried() -> None:
    transport, asked = pings({"http://b.invalid:3003"})
    assert choose_ml_url(["http://ml:30o3", "http://b.invalid:3003"], None, transport) == "http://b.invalid:3003"
    assert asked == ["http://b.invalid:3003"]
    with pytest.raises(MachineLearningServiceError, match=r"http://ml:30o3 \(not a valid URL\)"):
        choose_ml_url(["http://ml:30o3"], None, transport)
    with pytest.raises(
        MachineLearningServiceError,
        match=r"ml:30o3 \(not a valid URL\), http://c\.invalid:3003 \(The service answered HTTP 503 to its ping\)",
    ):
        choose_ml_url(["http://ml:30o3", "http://c.invalid:3003"], None, transport)
    with pytest.raises(MachineLearningServiceError, match="not a valid URL"):
        MachineLearningClient("http://ml:30o3")
