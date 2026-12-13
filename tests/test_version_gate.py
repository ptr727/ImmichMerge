"""The untested-Immich-version gate on every write: merges here, settings changes in test_face_settings."""

import json
from pathlib import Path

import pytest
from synthetic import Corpus
from test_merge import Live

from immich_people_merge.config import load_environment
from immich_people_merge.state import list_merges
from immich_people_merge.tested_versions import (
    TESTED_HIGHEST,
    TESTED_LOWEST,
    Version,
    format_version,
    in_tested_range,
    judge,
    parse_version,
    stores_pre_edit,
    write_refusal,
)

VERSIONS_FILE = Path(__file__).parent / "tier2" / "versions.json"


def test_the_packaged_range_matches_the_tier2_matrix() -> None:
    reported = [
        parse_version(entry["reported"]) for entry in json.loads(VERSIONS_FILE.read_text("utf-8"))["versions"].values()
    ]
    assert None not in reported
    versions: list[Version] = [version for version in reported if version is not None]
    assert (min(versions), max(versions)) == (TESTED_LOWEST, TESTED_HIGHEST)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("3.4.2", True),
        ("3.9.0", True),
        ("4.0.0", True),
        ("3.4.1", False),
        ("3.3.9", False),
        ("4.0.1", False),
        ("4.1.0", False),
        ("10.0.0", False),
        ("2.0.0", False),
        (None, False),
        ("None.None.None", False),
        ("", False),
    ],
)
def test_range_is_inclusive_and_compared_as_integers(text: str | None, expected: bool) -> None:
    assert in_tested_range(text) is expected


def test_the_verdict_names_the_version_the_range_and_the_variable() -> None:
    detail = judge("4.1.0", override=False).refusal()
    assert "4.1.0" in detail
    assert f"{format_version(TESTED_LOWEST)} to {format_version(TESTED_HIGHEST)}" in detail
    assert "PEOPLEMERGE_ALLOW_UNTESTED_VERSION=true" in detail
    assert "merges and settings changes alike" in detail
    assert "could not be read" in judge(None, override=False).refusal()


def test_write_refusal_reads_the_version_only_without_the_override() -> None:
    def unread() -> str | None:
        raise AssertionError("the override skips the read")

    assert write_refusal(unread, override=True) is None
    assert write_refusal(lambda: "4.0.0", override=False) is None
    assert write_refusal(lambda: "4.1.0", override=False) == judge("4.1.0", override=False).refusal()
    assert write_refusal(lambda: None, override=False) == judge(None, override=False).refusal()


@pytest.mark.parametrize(
    ("value", "expected"),
    [("true", True), ("TRUE", True), (" True ", True), ("1", False), ("yes", False), ("false", False), ("", False)],
)
def test_only_the_word_true_lifts_the_gate(value: str, expected: bool) -> None:
    assert load_environment({"PEOPLEMERGE_ALLOW_UNTESTED_VERSION": value}).allow_untested_version is expected
    assert load_environment({}).allow_untested_version is False


def gated(tmp_path: Path, corpus: Corpus, version: tuple[int, int, int], allow_untested_version: bool = False) -> Live:
    """A live-mode app whose stub reports a version."""
    return Live(tmp_path, corpus, version=version, allow_untested_version=allow_untested_version)


@pytest.mark.parametrize("version", [(3, 4, 2), (3, 9, 1), (4, 0, 0)])
def test_a_version_in_range_merges_live(tmp_path: Path, corpus: Corpus, version: tuple[int, int, int]) -> None:
    live = gated(tmp_path, corpus, version)
    assert live.run(live.sources[:2])["mode"] == "live"


@pytest.mark.parametrize("version", [(3, 4, 1), (4, 0, 1), (4, 1, 0)])
def test_a_version_outside_the_range_is_refused_before_the_journal(
    tmp_path: Path, corpus: Corpus, version: tuple[int, int, int]
) -> None:
    live = gated(tmp_path, corpus, version)
    response = live.start(live.sources[:2])
    assert response.status_code == 403
    detail = response.json()["detail"]
    assert format_version(version) in detail
    assert "PEOPLEMERGE_ALLOW_UNTESTED_VERSION" in detail
    assert not live.writes()
    assert list_merges(tmp_path / "cfg") == []
    # Browsing still works.
    assert live.client.get("/api/status").status_code == 200


def test_an_unreadable_version_is_refused(tmp_path: Path, corpus: Corpus) -> None:
    live = gated(tmp_path, corpus, (3, 4, 2))
    live.stub.fail_routes = {"/api/server/version"}
    response = live.start(live.sources[:2])
    assert response.status_code == 403
    assert "could not be read" in response.json()["detail"]
    assert not live.writes()
    assert list_merges(tmp_path / "cfg") == []


def test_the_override_lifts_the_gate(tmp_path: Path, corpus: Corpus) -> None:
    live = gated(tmp_path, corpus, (4, 1, 0), allow_untested_version=True)
    assert live.run(live.sources[:2])["mode"] == "live"
    assert live.stub.requests  # the run reached Immich


def test_the_override_also_lifts_an_unreadable_version(tmp_path: Path, corpus: Corpus) -> None:
    live = gated(tmp_path, corpus, (3, 4, 2), allow_untested_version=True)
    live.stub.fail_routes = {"/api/server/version"}
    assert live.run(live.sources[:2])["mode"] == "live"


def test_a_dry_run_is_allowed_on_an_untested_version(tmp_path: Path, corpus: Corpus) -> None:
    live = gated(tmp_path, corpus, (4, 1, 0))
    assert live.client.put("/api/settings", json={"dry_run": True}).status_code == 200
    document = live.run(live.sources[:2])
    assert (document["mode"], document["outcome"]) == ("dry_run", "simulated")
    assert not live.writes()


def test_the_version_is_read_at_each_run_start(tmp_path: Path, corpus: Corpus) -> None:
    live = gated(tmp_path, corpus, (4, 1, 0))
    assert live.start(live.sources[:2]).status_code == 403
    live.stub.version = (4, 0, 0)
    assert live.run(live.sources[:2])["mode"] == "live"


def test_status_exposes_the_verdict(tmp_path: Path, corpus: Corpus) -> None:
    live = gated(tmp_path, corpus, (4, 1, 0))
    body = live.client.get("/api/status").json()
    assert body["version_check"] == {
        "tested_lowest": "3.4.2",
        "tested_highest": "4.0.0",
        "in_range": False,
        "override": False,
        "merge_allowed": False,
    }
    assert body["modes"]["merge_enabled"] is False
    overridden = gated(tmp_path / "other", corpus, (4, 1, 0), allow_untested_version=True)
    check = overridden.client.get("/api/status").json()["version_check"]
    assert (check["in_range"], check["override"], check["merge_allowed"]) == (False, True, True)


@pytest.mark.parametrize(
    ("version", "expected"),
    [("3.4.2", False), ("v3.99.9", False), ("4.0.0", True), ("4.1.0", True), (None, None), ("garbled", None)],
)
def test_a_version_from_4_0_stores_a_box_detected_after_an_edit_pre_edit(
    version: str | None, expected: bool | None
) -> None:
    assert stores_pre_edit(version) is expected
