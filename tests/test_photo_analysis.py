"""The photo analysis on stub photos, with drawn previews in place of Immich's."""

import io
import sqlite3
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager, closing
from pathlib import Path
from typing import Any, cast

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from stub_immich import KeyRecord, StubAsset, StubImmich, queue_row
from support import KEY, assert_timed, make_env, user_state, wait_for
from synthetic_images import textured_scene

from immich_merge import photo_analysis, state
from immich_merge.api import Dependencies, create_app
from immich_merge.background_scan import SKIP_RUN_LIMIT
from immich_merge.config import SettingsStore
from immich_merge.duplicate_engines import correlation
from immich_merge.immich_client import ImageBytes, ImmichClient, ImmichError
from immich_merge.immich_schema import DatabaseStatus
from immich_merge.key_owner import KeyOwner
from immich_merge.orientation import SuspectError, SuspectSession, gray_square
from immich_merge.photo_analysis import AnalysisEnvironment, PhotoAnalysis, color_statistics, gray_signature
from immich_merge.state import UNCLAIMED, UserState, open_state
from immich_merge.user_context import UserContext

OWNER_A = "a1111111-1111-4111-8111-111111111111"
OWNER_B = "b2222222-2222-4222-8222-222222222222"
NEWER = "2025-05-05 05:05:05.000001+00"


def asset_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def png(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


PICTURE = textured_scene(1, 96, 64)


class FakeImages:
    """The preview route: one drawn picture for every asset, with a failure or other bytes to set per asset."""

    def __init__(self) -> None:
        self.answers: dict[str, bytes | Exception] = {}
        self.fetched: list[str] = []
        self.hook: Callable[[str], object] = lambda _asset: None
        self.closed = 0

    def asset_image(self, asset_id: str, size: str, edited: bool = False) -> ImageBytes:
        assert (size, edited) == ("preview", True)
        self.fetched.append(asset_id)
        self.hook(asset_id)
        answer = self.answers.get(asset_id, png(PICTURE))
        if isinstance(answer, Exception):
            raise answer
        return ImageBytes(answer, "image/png")

    def close(self) -> None:
        self.closed += 1


class Library:
    """A stub library of photos, with the analysis over it."""

    def __init__(self, config_dir: Path, count: int = 5, owner: str | None = None) -> None:
        self.config_dir = config_dir
        self.user = user_state(config_dir) if owner is None else UserState(config_dir, owner)
        self.ids = [asset_id(n) for n in range(1, count + 1)]
        self.stub = StubImmich(assets={identifier: StubAsset() for identifier in self.ids})
        self.images = FakeImages()
        self.queues: list[dict[str, Any]] | None = None
        self.looks = 0
        self.analysis = self.build()

    def queue_status(self) -> list[dict[str, Any]] | None:
        self.looks += 1
        return self.queues

    def build(self) -> PhotoAnalysis:
        environment = AnalysisEnvironment(self.stub.suspect_reads(), lambda: self.images, self.queue_status)
        return PhotoAnalysis(self.user, environment, "not configured")

    def run(self) -> dict[str, Any]:
        self.images.fetched.clear()
        self.analysis.start()
        self.analysis.join(30)
        assert not self.analysis.running
        return self.analysis.read()

    def rows(self) -> dict[str, dict[str, Any]]:
        with closing(open_state(self.config_dir)) as conn:
            conn.row_factory = sqlite3.Row
            query = "SELECT * FROM photo_features WHERE owner_id = ?"
            return {row["asset_id"]: dict(row) for row in conn.execute(query, (self.user.owner_id,))}


@pytest.fixture
def library(tmp_path: Path) -> Library:
    return Library(tmp_path)


def counts(document: dict[str, Any]) -> tuple[str, int, int, int, int]:
    return (
        document["state"],
        document["done"],
        document["total"],
        document["unchanged"],
        document["skipped"],
    )


def test_the_gray_signature_is_what_the_signature_engine_compares() -> None:
    held = np.frombuffer(gray_signature(PICTURE), np.uint8)
    assert held.size == 1024
    assert np.array_equal(held.astype(np.float32), gray_square(PICTURE).ravel())


def test_a_resized_copy_has_nearly_the_same_gray_signature() -> None:
    copy = PICTURE.resize((60, 40), Image.Resampling.LANCZOS)
    first, second = (np.frombuffer(gray_signature(each), np.uint8) for each in (PICTURE, copy))
    assert correlation(first, second) > 0.98


def test_the_color_statistics_are_the_mean_and_deviation_of_each_lab_channel() -> None:
    halves = Image.new("RGB", (64, 64), (0, 0, 0))
    halves.paste((255, 255, 255), (0, 0, 32, 64))
    held = color_statistics(halves)
    assert len(held) == 24
    assert np.frombuffer(held, "<f4").tolist() == [127.5, 128.0, 128.0, 127.5, 0.0, 0.0]
    red = np.frombuffer(color_statistics(Image.new("RGB", (64, 64), (255, 0, 0))), "<f4")
    assert red.tolist() == [136.0, 208.0, 195.0, 0.0, 0.0, 0.0]


def test_the_color_statistics_are_the_same_after_a_quarter_turn() -> None:
    turned = PICTURE.transpose(Image.Transpose.ROTATE_90)
    first, second = (np.frombuffer(color_statistics(each), "<f4") for each in (PICTURE, turned))
    assert second == pytest.approx(first, abs=0.5)
    assert gray_signature(turned) != gray_signature(PICTURE)


def test_a_run_stores_every_photo_and_a_rerun_does_none(library: Library) -> None:
    assert counts(library.run()) == ("finished", 5, 5, 0, 0)
    assert library.images.fetched == library.ids
    rows = library.rows()
    assert sorted(rows) == library.ids
    first = rows[library.ids[0]]
    assert (first["preview_version"], first["features_version"], first["failure"]) == (
        "2024-01-01 00:00:00+00",
        photo_analysis.FEATURES_VERSION,
        None,
    )
    assert (first["gray"], first["color"]) == (gray_signature(PICTURE), color_statistics(PICTURE))
    document = library.run()
    assert counts(document) == ("finished", 0, 0, 5, 0)
    assert (document["waiting_for"], document["error"]) == ([], None)
    assert library.images.fetched == []
    assert library.images.closed == 2


def test_a_rerun_analyzes_only_a_changed_and_a_new_photo(library: Library) -> None:
    library.run()
    changed, new = library.ids[2], asset_id(9)
    library.stub.assets[changed].updated_at = NEWER
    library.stub.assets[new] = StubAsset()
    assert counts(library.run()) == ("finished", 2, 2, 4, 0)
    assert library.images.fetched == [changed, new]
    assert library.rows()[changed]["preview_version"] == NEWER


def test_changed_features_analyze_every_photo_again(library: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    library.run()
    monkeypatch.setattr(photo_analysis, "FEATURES_VERSION", 2)
    assert counts(library.run()) == ("finished", 5, 5, 0, 0)
    assert {row["features_version"] for row in library.rows().values()} == {2}


def test_the_photos_read_are_the_owners_images_on_the_timeline(library: Library) -> None:
    live, gif, trashed, video, shared = library.ids
    library.stub.assets[live].live_photo = True
    library.stub.assets[gif].file_name = "moving.gif"
    library.stub.assets[trashed].trashed = True
    library.stub.assets[video].kind = "VIDEO"
    library.stub.assets[shared].owned = False
    library.run()
    assert sorted(library.rows()) == [live, gif]


def test_a_trashed_photos_row_is_dropped(library: Library) -> None:
    library.run()
    library.stub.assets[library.ids[1]].trashed = True
    assert counts(library.run()) == ("finished", 0, 0, 4, 0)
    assert sorted(library.rows()) == [each for each in library.ids if each != library.ids[1]]


def test_stop_keeps_what_was_done_and_the_next_run_does_the_rest(library: Library) -> None:
    """The stop comes while the third preview is fetched, so it lands after that one request."""
    third = library.ids[2]
    library.images.hook = lambda asset: library.analysis.stop() if asset == third else None
    stopped = library.run()
    assert counts(stopped) == ("stopped", 3, 5, 0, 0)
    assert_timed(stopped)
    assert library.images.fetched == library.ids[:3]
    assert sorted(library.rows()) == library.ids[:3]
    library.images.hook = lambda _asset: None
    finished = library.run()
    assert counts(finished) == ("finished", 2, 2, 3, 0)
    assert_timed(finished)
    assert library.images.fetched == library.ids[3:]


def test_each_batch_is_stored_before_the_next(library: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(photo_analysis, "BATCH", 2)
    stored: list[int] = []
    library.images.hook = lambda _asset: stored.append(len(library.rows()))
    library.run()
    assert stored == [0, 0, 2, 2, 4]


def test_a_crash_keeps_what_the_batch_had_done(library: Library) -> None:
    library.images.answers[library.ids[2]] = RuntimeError("boom")
    document = library.run()
    assert (document["state"], document["error"]) == ("failed", "The photo analysis crashed: RuntimeError")
    assert_timed(document)
    assert sorted(library.rows()) == library.ids[:2]


def test_a_refused_or_undecodable_preview_is_stored_as_a_failure(library: Library) -> None:
    refused, broken = library.ids[1], library.ids[3]
    library.images.answers = {refused: ImmichError("Not found", status=404), broken: b"not a picture"}
    assert counts(library.run()) == ("finished", 5, 5, 0, 2)
    rows = library.rows()
    assert rows[refused]["failure"] == "Not found"
    assert rows[broken]["failure"].startswith("UnidentifiedImageError: ")
    assert [(rows[each]["gray"], rows[each]["color"]) for each in (refused, broken)] == [(None, None)] * 2
    assert rows[library.ids[0]]["failure"] is None


def test_an_earlier_failure_is_tried_again_last(library: Library) -> None:
    broken = library.ids[0]
    library.images.answers[broken] = b"not a picture"
    library.run()
    library.stub.assets[library.ids[4]].updated_at = NEWER
    assert counts(library.run()) == ("finished", 2, 2, 3, 1)
    assert library.images.fetched == [library.ids[4], broken]
    library.images.answers = {}
    assert counts(library.run()) == ("finished", 1, 1, 4, 0)
    assert library.rows()[broken]["failure"] is None


def test_ten_failures_in_a_row_end_the_run_and_earlier_ones_do_not_count(tmp_path: Path) -> None:
    library = Library(tmp_path, count=SKIP_RUN_LIMIT + 2)
    library.images.answers = {each: b"not a picture" for each in library.ids}
    document = library.run()
    assert counts(document) == ("failed", SKIP_RUN_LIMIT, SKIP_RUN_LIMIT + 2, 0, SKIP_RUN_LIMIT)
    assert document["error"] == f"{SKIP_RUN_LIMIT} photos in a row were skipped, so Immich looks to be failing"
    assert len(library.rows()) == SKIP_RUN_LIMIT
    again = library.run()
    assert counts(again) == ("finished", SKIP_RUN_LIMIT + 2, SKIP_RUN_LIMIT + 2, 0, SKIP_RUN_LIMIT + 2)
    assert counts(library.run())[0] == "finished"


def test_a_success_between_failures_starts_the_count_again(tmp_path: Path) -> None:
    library = Library(tmp_path, count=2 * SKIP_RUN_LIMIT)
    library.images.answers = {
        each: b"not a picture" for number, each in enumerate(library.ids) if number != SKIP_RUN_LIMIT - 1
    }
    del library.images.answers[library.ids[-1]]
    assert counts(library.run())[0] == "finished"


def test_a_failed_connection_ends_the_run_at_once(library: Library) -> None:
    library.images.answers[library.ids[1]] = ImmichError("Connection refused")
    document = library.run()
    assert (document["state"], document["error"]) == ("failed", "Immich failed: Connection refused")
    assert library.images.fetched == library.ids[:2]
    assert sorted(library.rows()) == library.ids[:1]


def test_a_failed_database_read_ends_the_run(library: Library) -> None:
    library.stub.reads_fail = "Reading Immich's database failed: OperationalError"
    document = library.run()
    assert (document["state"], document["error"]) == ("failed", library.stub.reads_fail)
    assert document["unchanged"] is None


def test_the_run_waits_while_immich_is_busy(library: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(photo_analysis, "QUEUE_WAIT_SECONDS", 0.01)
    library.queues = [queue_row("thumbnailGeneration", active=1), queue_row("facialRecognition", active=1)]
    library.analysis.start()
    wait_for(lambda: library.looks > 3, what="several looks at the queues")
    document = library.analysis.read()
    assert (document["state"], document["waiting_for"], document["total"]) == ("running", ["thumbnailGeneration"], 0)
    assert library.stub.read_calls == []
    assert document["unchanged"] is None
    library.queues = [queue_row("thumbnailGeneration")]
    library.analysis.join(30)
    assert counts(library.analysis.read()) == ("finished", 5, 5, 0, 0)
    assert library.analysis.read()["waiting_for"] == []


def test_the_run_waits_again_before_a_batch(library: Library, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(photo_analysis, "BATCH", 2)
    monkeypatch.setattr(photo_analysis, "QUEUE_WAIT_SECONDS", 0.01)

    def busy_after_the_first_batch(asset: str) -> None:
        if asset == library.ids[1]:
            library.queues = [queue_row("faceDetection", waiting=1)]

    library.images.hook = busy_after_the_first_batch
    library.analysis.start()
    wait_for(lambda: library.analysis.read()["waiting_for"] == ["faceDetection"], what="the wait")
    assert library.images.fetched == library.ids[:2]
    assert sorted(library.rows()) == library.ids[:2]
    library.queues = None
    library.analysis.join(30)
    assert counts(library.analysis.read()) == ("finished", 5, 5, 0, 0)


@pytest.mark.parametrize("ended_by", ["stop", "shutdown"])
def test_a_wait_ends_at_once(library: Library, ended_by: str) -> None:
    library.queues = [queue_row("smartSearch", active=1)]
    library.analysis.start()
    wait_for(lambda: library.analysis.read()["waiting_for"] == ["smartSearch"], what="the wait")
    if ended_by == "stop":
        library.analysis.stop()
    else:
        library.analysis.begin_shutdown()
    library.analysis.join(5)
    assert not library.analysis.running
    document = library.analysis.read()
    assert (document["state"], document["waiting_for"], document["unchanged"]) == ("stopped", [], None)


def test_one_run_at_a_time_and_none_after_shutdown(library: Library) -> None:
    release = threading.Event()
    library.images.hook = lambda _asset: release.wait(5)
    library.analysis.start()
    with pytest.raises(SuspectError) as second:
        library.analysis.start()
    assert (second.value.status, second.value.detail) == (409, "A photo analysis is already running")
    library.analysis.begin_shutdown()
    release.set()
    library.analysis.join(5)
    assert library.analysis.read()["state"] == "stopped"
    with pytest.raises(SuspectError) as after:
        library.analysis.start()
    assert after.value.status == 503


def test_a_first_run_stores_its_rows_for_the_user_it_learns_on_the_way(tmp_path: Path) -> None:
    library = Library(tmp_path, count=2)
    owner = KeyOwner(tmp_path, KEY, lambda: OWNER_A)
    library.user = UserState(tmp_path, owner.known)
    reads = library.stub.suspect_reads()

    class ResolvingReads:
        """Reads that look the key's user up as they open, as the database reads do."""

        def open(self) -> AbstractContextManager[SuspectSession]:
            owner.resolve()
            return reads.open()

    environment = AnalysisEnvironment(ResolvingReads(), lambda: library.images, library.queue_status)
    library.analysis = PhotoAnalysis(library.user, environment, "not configured")
    assert library.user.owner_id == UNCLAIMED
    assert counts(library.run()) == ("finished", 2, 2, 0, 0)
    assert library.user.owner_id == OWNER_A
    assert sorted(library.rows()) == library.ids
    assert state.held_features(UserState(tmp_path, UNCLAIMED)) == {}
    assert counts(library.run()) == ("finished", 0, 0, 2, 0)


def test_two_users_rows_stay_apart(tmp_path: Path) -> None:
    first, second = Library(tmp_path, count=3, owner=OWNER_A), Library(tmp_path, count=2, owner=OWNER_B)
    first.run()
    theirs = first.rows()
    second.stub.assets[second.ids[0]].updated_at = NEWER
    assert counts(second.run()) == ("finished", 2, 2, 0, 0)
    assert first.rows() == theirs
    del second.stub.assets[second.ids[1]]
    second.run()
    assert (sorted(first.rows()), sorted(second.rows())) == (first.ids, second.ids[:1])


def test_reading_what_is_current_never_reads_a_blob(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    statements: list[str] = []

    def traced(config_dir: Path) -> sqlite3.Connection:
        conn = open_state(config_dir)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(state, "open_state", traced)
    state.held_features(user_state(tmp_path))
    (query,) = [each for each in statements if "photo_features" in each]
    with closing(open_state(tmp_path)) as conn:
        plan = conn.execute(f"EXPLAIN QUERY PLAN {query}").fetchall()
    assert "USING COVERING INDEX photo_features_versions" in plan[0][-1]


def app(tmp_path: Path, stub: StubImmich, *, configured: bool = True) -> TestClient:
    environment = make_env(tmp_path, admin_api_key="admin-key")
    transport = stub.transport()
    deps = Dependencies(
        env=environment,
        settings=SettingsStore(environment.config_dir),
        client_factory=lambda url, key: ImmichClient(url, key, transport=transport),
        database_check=lambda _url: DatabaseStatus(reachable=True, schema_ok=True),
        orientation_reads=stub.suspect_reads() if configured else None,
    )
    return TestClient(create_app(deps))


def test_the_routes_start_read_and_stop_a_run_while_the_store_is_not_loaded(tmp_path: Path) -> None:
    stub = StubImmich(assets={asset_id(1): StubAsset(picture=PICTURE)})
    stub.keys[KEY] = KeyRecord(["asset.view"], admin=False)
    stub.keys["admin-key"] = KeyRecord(["queue.read"])
    stub.queues = [queue_row("thumbnailGeneration", active=1)]
    client = app(tmp_path, stub)
    with client:
        idle = client.get("/api/analysis")
        assert idle.status_code == 200
        assert idle.json() == {
            "run": None,
            "state": "idle",
            "done": 0,
            "total": 0,
            "unchanged": None,
            "skipped": 0,
            "waiting_for": [],
            "error": None,
            "started_at": None,
            "ended_at": None,
        }
        assert client.post("/api/analysis/stop", json={}).status_code == 409
        started = client.post("/api/analysis", json={})
        assert (started.status_code, started.json()["state"]) == (202, "running")
        assert client.post("/api/analysis", json={}).status_code == 409
        wait_for(lambda: client.get("/api/analysis").json()["waiting_for"] != [], what="the wait")
        other = client.post("/api/analysis/stop", json={"run": "0" * 32})
        assert (other.status_code, other.json()["detail"]) == (409, "Another photo analysis is running")
        assert client.post("/api/analysis/stop", json={"run": started.json()["run"]}).status_code == 200
        wait_for(lambda: client.get("/api/analysis").json()["state"] == "stopped", what="the stop")
        stub.queues = []
        assert client.post("/api/analysis", json={}).status_code == 202
        wait_for(lambda: client.get("/api/analysis").json()["state"] == "finished", what="the run")
        assert client.get("/api/analysis").json()["done"] == 1
    held = state.held_features(user_state(tmp_path / "cfg"))
    assert list(held) == [asset_id(1)]


def test_the_apps_shutdown_ends_a_waiting_run(tmp_path: Path) -> None:
    stub = StubImmich()
    stub.keys["admin-key"] = KeyRecord(["queue.read"])
    stub.queues = [queue_row("thumbnailGeneration", active=1)]
    client = app(tmp_path, stub)
    with client:
        assert client.post("/api/analysis", json={}).status_code == 202
    user: UserContext = cast("FastAPI", client.app).state.user
    analysis = user.analysis
    assert not analysis.running
    assert analysis.read()["state"] == "stopped"


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [("get", "/api/analysis", 503), ("post", "/api/analysis", 503), ("post", "/api/analysis/stop", 409)],
)
def test_the_routes_while_unconfigured(tmp_path: Path, method: str, path: str, status: int) -> None:
    client = app(tmp_path, StubImmich(), configured=False)
    response = client.get(path) if method == "get" else client.post(path, json={})
    assert response.status_code == status
