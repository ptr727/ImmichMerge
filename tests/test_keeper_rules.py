"""The keeper rules: each preset's pick on synthetic groups, its reason, and the tie-breaking."""

import itertools
from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest

from immich_merge.keeper_rules import (
    BEST_QUALITY,
    DEFAULT_PRESET,
    KEEP_EDITED,
    KEEP_OLDEST,
    PRESETS,
    CopyFacts,
    Criterion,
    KeeperRule,
    choose_keeper,
)

EARLY = datetime(2020, 5, 1, 12, 0)
LATE = datetime(2021, 5, 1, 12, 0)


def photo(asset_id: str, extension: str = "jpg", width: int = 4000, height: int = 3000, **facts: Any) -> CopyFacts:
    """A camera photo, alike in every fact but its id and path unless told otherwise."""
    held: dict[str, Any] = {"size": 3_000_000, "camera": True, "exif_fields": 12, "capture_date": EARLY, **facts}
    return replace(CopyFacts(asset_id, f"/photos/{asset_id}.{extension}", width, height), **held)


def test_an_heic_original_beats_a_larger_jpeg() -> None:
    heic = photo("heic", "HEIC", size=2_000_000)
    jpeg = photo("jpeg", size=6_000_000)
    choice = choose_keeper([jpeg, heic])
    assert (choice.keeper_id, choice.rule) == ("heic", "best_quality")
    assert choice.reason == "Kept for its format"
    size, decision = choice.decisions
    assert (size.criterion, size.decided) == ("full_size", False)
    assert decision.criterion == "format"
    assert decision.values == {"heic": "HEIC", "jpeg": "JPG"}
    assert decision.left == ("heic",)
    assert decision.decided


@pytest.mark.parametrize(
    ("kept", "other", "reason"),
    [
        (photo("a", "dng", 160, 120), photo("b", "heic"), "its format"),
        (photo("a"), photo("b", "png", size=20_000_000), "its format"),
        (photo("a", "png", size=300_000, camera=False), photo("b", size=600_000, camera=False), "its format"),
        (photo("a", "tif", size=60_000_000), photo("b"), "the largest file"),
        (photo("a", "png", camera=False), photo("b", "heic", camera=False), "its format"),
        (photo("a", "heic", 3900, 2925), photo("b"), "its format"),
        (photo("a"), photo("b", "heic", 3896, 2922), "its full size"),
        (photo("a", "png"), photo("b", "jpg", 2900, 2175), "its full size"),
        (photo("a", exif_fields=0, camera=False), photo("b", width=3000), "its full size"),
        (photo("a"), photo("b", width=3999), "the most pixels"),
        (photo("a"), photo("b", size=2_999_999), "the largest file"),
        (photo("a"), photo("b", exif_fields=3), "the most EXIF fields"),
    ],
    ids=[
        "raw at its preview's size",
        "jpeg over its png export",
        "png screenshot over its larger jpeg",
        "tiff over its jpeg export",
        "png screenshot over its heic",
        "heic just above the floor",
        "jpeg over an heic just below the floor",
        "png over a smaller jpeg",
        "larger jpeg without its exif",
        "pixels",
        "bytes",
        "exif",
    ],
)
def test_best_quality(kept: CopyFacts, other: CopyFacts, reason: str) -> None:
    choice = choose_keeper([other, kept])
    assert choice.keeper_id == "a"
    assert choice.reason == f"Kept for {reason}"


def test_an_edited_copy_too_small_to_count_says_so() -> None:
    small = photo("small", "heic", 1000, 750, edited=True)
    choice = choose_keeper([small, photo("large")], KEEP_EDITED)
    assert choice.keeper_id == "large"
    values = {decision.criterion: decision.values["small"] for decision in choice.decisions}
    assert values == {"edited": "yes, too small", "full_size": "1000 x 750"}


@pytest.mark.parametrize(("width", "keeper"), [(2000, "edited"), (1999, "original")], ids=["half", "under half"])
def test_keep_edited_takes_a_smaller_edit_down_to_half_the_pixels(width: int, keeper: str) -> None:
    edited = photo("edited", width=width, size=900_000, edited=True)
    original = photo("original", "heic")
    assert choose_keeper([original, edited], KEEP_EDITED).keeper_id == keeper
    assert choose_keeper([original, edited], BEST_QUALITY).keeper_id == "original"


def test_keep_edited_ranks_two_edits_and_no_edit_by_quality() -> None:
    small, large = photo("small", width=3000, edited=True), photo("large", edited=True)
    assert choose_keeper([small, large, photo("original", "dng")], KEEP_EDITED).keeper_id == "large"
    assert choose_keeper([photo("jpeg"), photo("raw", "dng")], KEEP_EDITED).keeper_id == "raw"


def test_an_edited_raw_file_is_not_judged_by_its_preview_size() -> None:
    raw = photo("raw", "dng", 160, 120, edited=True)
    choice = choose_keeper([raw, photo("jpeg", edited=True)], KEEP_EDITED)
    assert choice.keeper_id == "raw"
    assert choice.decisions[0].values == {"jpeg": "yes", "raw": "yes"}
    assert choose_keeper([raw, photo("original", "dng")], KEEP_EDITED).keeper_id == "raw"


def test_full_size_is_judged_among_the_copies_still_competing() -> None:
    copies = [
        photo("original"),
        photo("large", width=3700, height=2775, edited=True),
        photo("small", "heic", 2900, 2175, edited=True),
    ]
    choice = choose_keeper(copies, KEEP_EDITED)
    assert (choice.keeper_id, choice.reason) == ("large", "Kept for its edit, then its full size")


def test_two_raw_files_are_not_told_apart_by_pixels() -> None:
    copies = [photo("original", "nef", 160, 120, size=30_000_000), photo("converted", "dng", 6000, 4000)]
    choice = choose_keeper(copies)
    assert (choice.keeper_id, choice.reason) == ("original", "Kept for the largest file")


def test_a_lost_fraction_of_a_second_does_not_make_a_copy_older() -> None:
    original = photo("original", "heic", capture_date=EARLY.replace(microsecond=437_000))
    assert choose_keeper([photo("export"), original], KEEP_OLDEST).keeper_id == "original"


def test_keep_oldest_takes_the_earliest_known_date() -> None:
    oldest = photo("oldest", width=800, height=600)
    copies = [photo("later", capture_date=LATE), photo("undated", "dng", capture_date=None), oldest]
    choice = choose_keeper(copies, KEEP_OLDEST)
    assert choice.keeper_id == "oldest"
    assert choice.reason == "Kept for the earliest capture date"
    assert choice.decisions[0].values == {
        "later": "2021-05-01 12:00:00",
        "oldest": "2020-05-01 12:00:00",
        "undated": "unknown",
    }


def test_keep_oldest_falls_back_to_quality() -> None:
    undated = [photo("small", width=3000, capture_date=None), photo("large", capture_date=None)]
    assert choose_keeper(undated, KEEP_OLDEST).keeper_id == "large"
    assert choose_keeper([photo("small", width=3000), photo("large")], KEEP_OLDEST).keeper_id == "large"


def test_a_missing_value_loses_to_a_known_one() -> None:
    known = photo("known", width=10, height=10, size=1)
    unknown = replace(photo("unknown"), width=None, height=None, size=None)
    assert choose_keeper([unknown, known]).keeper_id == "known"
    heic = replace(photo("heic", "heic"), width=None, height=None)
    assert choose_keeper([heic, photo("jpeg")]).reason == "Kept for its format"
    sized = replace(known, width=None, height=None)
    choice = choose_keeper([unknown, sized])
    assert choice.keeper_id == "known"
    assert [decision.decided for decision in choice.decisions] == [False, False, False, True]


@pytest.mark.parametrize(
    ("better", "reason"),
    [
        ({"favorite": True}, "being a favorite"),
        ({"rating": 1}, "the highest rating"),
        ({"albums": 1}, "being in the most albums"),
        ({"tags": 1}, "the most tags"),
        ({"faces": 1}, "the most faces"),
        ({"capture_date": datetime(2019, 1, 1)}, "the earliest capture date"),
        ({"path": "/photos/z.jpg"}, "the shortest path"),
    ],
    ids=["favorite", "rating", "albums", "tags", "faces", "date", "path"],
)
def test_the_tie_breakers(better: dict[str, Any], reason: str) -> None:
    first, second = photo("first"), photo("other")
    choice = choose_keeper([first, replace(second, **better)])
    assert choice.keeper_id == "other"
    assert choice.reason == f"Kept for {reason}"


def test_the_asset_id_settles_a_full_tie() -> None:
    copies = [replace(photo(asset_id), path="/photos/same.jpg") for asset_id in ("b", "a", "c")]
    choice = choose_keeper(copies)
    assert (choice.keeper_id, choice.reason) == ("a", "Kept for the first asset id")


def test_the_reason_names_every_criterion_that_ruled_a_copy_out() -> None:
    copies = [
        photo("jpeg", width=4100),
        photo("tiny", "heic", 400, 300),
        photo("small", "heic", width=3950),
        photo("kept", "heic"),
    ]
    choice = choose_keeper(copies)
    assert choice.keeper_id == "kept"
    assert choice.reason == "Kept for its full size, then its format, then the most pixels"
    assert [decision.left for decision in choice.decisions] == [("jpeg", "kept", "small"), ("kept", "small"), ("kept",)]


@pytest.mark.parametrize("rule", PRESETS.values(), ids=PRESETS)
def test_the_order_of_the_copies_does_not_matter(rule: KeeperRule) -> None:
    copies = [
        photo("a", "heic", 1000, 750),
        photo("b", width=3000, edited=True, capture_date=None),
        photo("c", "png", capture_date=LATE),
        photo("d", camera=False, edited=True),
    ]
    first = choose_keeper(copies, rule)
    assert all(choose_keeper(order, rule) == first for order in itertools.permutations(copies))


def test_a_rule_that_decides_nothing_is_left_to_the_tie_breakers() -> None:
    blind = KeeperRule("blind", (Criterion("same", lambda copy, group: 0, lambda copy, group: "", "nothing"),))
    choice = choose_keeper([photo("a"), photo("b", favorite=True)], blind)
    assert (choice.keeper_id, choice.reason) == ("b", "Kept for being a favorite")
    assert [decision.criterion for decision in choice.decisions] == ["same", "favorite"]


def test_no_criterion_is_consulted_twice() -> None:
    copies = [replace(photo(asset_id), path="/photos/same.jpg") for asset_id in ("a", "b")]
    for rule in PRESETS.values():
        consulted = [decision.criterion for decision in choose_keeper(copies, rule).decisions]
        assert len(consulted) == len(set(consulted))


def test_the_default_preset_is_best_quality() -> None:
    assert PRESETS[DEFAULT_PRESET] is BEST_QUALITY


@pytest.mark.parametrize("copies", [[], [photo("a")], [photo("a"), photo("a")]], ids=["none", "one", "repeated"])
def test_a_group_needs_two_different_assets(copies: list[CopyFacts]) -> None:
    with pytest.raises(ValueError, match="two or more"):
        choose_keeper(copies)
