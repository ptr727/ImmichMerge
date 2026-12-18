"""The face owner is resolved inside the load, so an Immich that is down at startup only delays the load."""

import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from support import make_env
from synthetic import Corpus

from immich_people_merge.api import ImmichApi, default_app_dependencies
from immich_people_merge.face_store import AssignmentPrefetch, AssignmentSnapshot, FaceSnapshot, FixtureSource
from immich_people_merge.immich_client import ImmichClient
from immich_people_merge.postgres_source import PostgresSource
from immich_people_merge.workbench import Workbench

OWNER = "11111111-2222-4333-8444-555555555555"
DATABASE = "postgresql://db.invalid/x"


class FakeClock:
    """A clock the injected sleep advances, so a backoff of minutes takes no time."""

    def __init__(self, on_sleep: Callable[[], None] | None = None) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        self._on_sleep = on_sleep

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self._on_sleep is not None:
            self._on_sleep()


class FixtureBacked(PostgresSource):
    """A `PostgresSource` whose reads come from a fixture, so only the owner resolution is real."""

    corpus: Corpus
    owners_read: list[str]

    def _read_faces(
        self, owner: str, checkpoint: Callable[[], None], expect: Callable[[int], None] | None
    ) -> FaceSnapshot:
        self.owners_read.append(owner)
        return FixtureSource(self.corpus.faces, self.corpus.assignments).load_faces(checkpoint, expect)

    def load_faces_by_id(self, face_ids: Sequence[str]) -> FaceSnapshot:
        raise AssertionError("not reached")

    def load_assignments(self, prefetched: AssignmentPrefetch | None = None) -> AssignmentSnapshot:
        return self.corpus.assignments


class Immich:
    """An Immich whose `/api/users/me` answers from a script, one entry per request."""

    def __init__(self, *script: str | int) -> None:
        self.script = list(script)
        self.requests = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        index = min(self.requests, len(self.script) - 1)
        self.requests += 1
        step = self.script[index]
        if step == "down":
            raise httpx.ConnectError("refused", request=request)
        if step == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        if step == "ok":
            return httpx.Response(200, json={"id": OWNER})
        if step == "no-id":
            return httpx.Response(200, json={"id": "user-1"})
        return httpx.Response(int(step), json={"message": "no"})

    def factory(self, url: str, key: str | None) -> ImmichApi:
        return ImmichClient(url, key, transport=httpx.MockTransport(self.handler))


def wire(
    tmp_path: Path,
    corpus: Corpus,
    immich: Immich,
    fake: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    **env: object,
) -> tuple[Workbench, list[FixtureBacked]]:
    built: list[FixtureBacked] = []

    def build(url: str, owner: Callable[[], str], **hooks: Any) -> FixtureBacked:
        source = FixtureBacked(url, owner, sleep=fake.sleep, clock=fake.clock, **hooks)
        source.corpus, source.owners_read = corpus, []
        built.append(source)
        return source

    monkeypatch.setattr("immich_people_merge.api.PostgresSource", build)
    env.setdefault("database_url", DATABASE)
    deps = default_app_dependencies(make_env(tmp_path, **env), immich.factory)
    return deps.workbench, built


def test_startup_builds_a_configured_workbench_while_immich_is_down(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    immich = Immich("down")
    bench, built = wire(tmp_path, corpus, immich, FakeClock(), monkeypatch)
    assert bench._source is built[0]  # pyright: ignore[reportPrivateUsage]
    assert bench.status().error is None
    assert immich.requests == 0


def test_an_unreachable_immich_that_comes_back_on_the_third_attempt_ends_ready(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    immich = Immich("down", "timeout", "ok")
    fake = FakeClock()
    bench, built = wire(tmp_path, corpus, immich, fake, monkeypatch)
    assert bench.load().state == "ready"
    assert immich.requests == 3
    assert fake.now == 2 + 4
    assert built[0].owners_read == [OWNER]


def test_a_server_error_retries_and_the_owner_is_cached_after_it_resolves(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    immich = Immich(503, "ok")
    bench, built = wire(tmp_path, corpus, immich, FakeClock(), monkeypatch)
    assert bench.load().state == "ready"
    built[0].load_faces(lambda: None)
    assert immich.requests == 2
    assert built[0].owners_read == [OWNER, OWNER]


def test_a_lookup_that_never_succeeds_ends_in_error_after_the_bound(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    immich = Immich("down")
    fake = FakeClock()
    bench, _ = wire(tmp_path, corpus, immich, fake, monkeypatch)
    status = bench.load()
    assert status.state == "error"
    assert status.error is not None
    assert "could not be looked up" in status.error
    assert "ConnectError" in status.error
    assert fake.now == 180
    assert immich.requests == 10


@pytest.mark.parametrize("step", [401, 403, "no-id"])
def test_a_key_that_cannot_read_its_user_fails_at_once(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch, step: str | int
) -> None:
    immich = Immich(step)
    fake = FakeClock()
    bench, _ = wire(tmp_path, corpus, immich, fake, monkeypatch)
    status = bench.load()
    assert status.state == "error"
    assert status.error is not None
    assert "user.read" in status.error
    assert immich.requests == 1
    assert fake.sleeps == []


def test_a_cancel_during_the_backoff_ends_cancelled(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder: list[Workbench] = []

    def cancel() -> None:
        holder[0].cancel()

    fake = FakeClock(on_sleep=cancel)
    immich = Immich("down")
    bench, _ = wire(tmp_path, corpus, immich, fake, monkeypatch)
    holder.append(bench)
    bench.start()
    assert bench.wait(5)
    assert bench.status().state == "cancelled"
    assert len(fake.sleeps) == 1


def test_missing_configuration_is_still_unconfigured(
    tmp_path: Path, corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_key, _ = wire(tmp_path, corpus, Immich("ok"), FakeClock(), monkeypatch, api_key=None)
    assert no_key.status().state == "unconfigured"
    no_database, _ = wire(tmp_path, corpus, Immich("ok"), FakeClock(), monkeypatch, database_url=None)
    assert no_database.status().state == "unconfigured"


class UnresolvedOwnerSource(FixtureBacked):
    """A source whose faces were read without resolving the owner.

    The first assignments read must then get the owner from the prefetch.
    """

    def load_faces(self, checkpoint: Callable[[], None], expect: Callable[[int], None] | None = None) -> FaceSnapshot:
        return FixtureSource(self.corpus.faces, self.corpus.assignments).load_faces(checkpoint, expect)

    def load_assignments(self, prefetched: AssignmentPrefetch | None = None) -> AssignmentSnapshot:
        assert prefetched is not None
        assert prefetched.owner == OWNER
        self.owners_read.append(prefetched.owner)
        return self.corpus.assignments


def test_a_stalled_owner_lookup_does_not_hold_the_lock_and_its_answer_reaches_the_read(corpus: Corpus) -> None:
    entered, release = threading.Event(), threading.Event()

    armed = threading.Event()

    def resolver() -> str:
        if armed.is_set():
            entered.set()
            assert release.wait(10)
        return OWNER

    source = UnresolvedOwnerSource(DATABASE, resolver)
    source.corpus, source.owners_read = corpus, []
    bench = Workbench(source)
    assert bench.load().state == "ready"
    source._owner = None  # pyright: ignore[reportPrivateUsage]
    source.owners_read.clear()
    armed.set()
    anchor = corpus.largest_person[0]
    search = threading.Thread(target=bench.search, args=(anchor, 0.6))
    search.start()
    try:
        assert entered.wait(10)
        done = threading.Event()

        def other_route() -> None:
            bench.people()
            done.set()

        threading.Thread(target=other_route).start()
        assert done.wait(5), "the owner lookup holds the workbench lock"
        assert source.owners_read == []
    finally:
        release.set()
        search.join(10)
    assert not search.is_alive()
    assert source.owners_read == [OWNER]


def test_the_assignments_read_takes_the_owner_from_the_prefetch_and_never_resolves(
    corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def resolver() -> str:
        calls.append("resolve")
        return OWNER

    class Conn:
        def __enter__(self) -> Conn:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Conn:
            calls.append(params[0])
            return self

        def fetchall(self) -> list[Any]:
            return []

    monkeypatch.setattr("immich_people_merge.postgres_source.connect_read_only", lambda url: Conn())
    source = PostgresSource(DATABASE, resolver)
    prefetched = source.prefetch_assignments()
    assert calls == ["resolve"]
    source._owner = None  # pyright: ignore[reportPrivateUsage]
    snapshot = source.load_assignments(prefetched)
    assert snapshot.people == []
    assert calls == ["resolve", OWNER, OWNER, OWNER, OWNER]
    with pytest.raises(ValueError, match="names the owner"):
        source.load_assignments(AssignmentPrefetch([], None))


def test_the_locked_face_and_person_reads_never_resolve_the_owner() -> None:
    def resolver() -> str:
        raise AssertionError("a locked read must not look the owner up")

    source = PostgresSource(DATABASE, resolver)
    with pytest.raises(RuntimeError, match="resolved by the faces read"):
        source.load_faces_by_id(["face-1"])
    with pytest.raises(RuntimeError, match="resolved by the faces read"):
        source.load_person_faces(["person-1"])
