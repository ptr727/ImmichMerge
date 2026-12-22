"""The duplicate engines and the derived pair category, on synthetic pictures built with fixed seeds."""

import io
from collections.abc import Callable

import numpy as np
import pytest
from PIL import Image, ImageEnhance
from synthetic_images import render_scene

from immich_merge.duplicate_engines import (
    CATEGORY_ENGINE,
    ENGINES,
    GRADED_LAB,
    TURN_VIEWS,
    Verdict,
    pair_category,
)

SIZE = (640, 480)


def textured_scene(seed: int, width: int = SIZE[0], height: int = SIZE[1]) -> Image.Image:
    """A scene with detail all over it, which matching needs and a flat drawing lacks."""
    rng = np.random.default_rng(seed)
    coarse = rng.uniform(38, 218, (height // 12, width // 12, 3)).astype(np.uint8)
    noise = np.asarray(Image.fromarray(coarse).resize((width, height), Image.Resampling.BICUBIC), np.float32)
    scene = np.asarray(render_scene(seed, width, height), np.float32)
    return Image.fromarray((scene + noise - 128).clip(0, 255).astype(np.uint8))


def graded(image: Image.Image) -> Image.Image:
    return ImageEnhance.Color(ImageEnhance.Brightness(image).enhance(1.15)).enhance(0.5)


def recompressed(image: Image.Image, quality: int) -> Image.Image:
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=quality)
    return Image.open(buffer).convert("RGB")


def compare(engine: str, copy: Image.Image, original: Image.Image) -> Verdict:
    return ENGINES[engine].compare(original, copy)


COPIES: dict[str, tuple[Callable[[Image.Image], Image.Image], str, int]] = {
    "copy": (lambda image: image.copy(), "identical", 0),
    "resized": (lambda image: image.resize((320, 240), Image.Resampling.LANCZOS), "resized", 0),
    "recompressed": (lambda image: recompressed(image, 60), "resized", 0),
    "regraded": (graded, "graded", 0),
    "cropped": (lambda image: image.crop((64, 48, 576, 432)), "cropped", 0),
    "turned 90": (lambda image: image.transpose(Image.Transpose.ROTATE_270), "rotated", 270),
    "turned 180": (lambda image: image.transpose(Image.Transpose.ROTATE_180), "rotated", 180),
    "turned 270": (lambda image: image.transpose(Image.Transpose.ROTATE_90), "rotated", 90),
}
"""Each copy of a scene, the category it falls in, and the clockwise turn of the copy that matches the scene."""


@pytest.mark.parametrize("name", COPIES)
def test_alignment_accepts_a_copy_and_its_measures_give_the_category(name: str) -> None:
    make, category, turn = COPIES[name]
    original = textured_scene(1)
    copy = make(original)
    found = compare(CATEGORY_ENGINE, copy, original)
    assert found.outcome == "same"
    assert found.score > 0.9
    assert found.turn == turn
    assert pair_category("same", found.measures, original.size, copy.size) == category


@pytest.mark.parametrize("name", [name for name in COPIES if name != "cropped"])
def test_the_signature_accepts_a_whole_copy_at_its_turn(name: str) -> None:
    make, _, turn = COPIES[name]
    original = textured_scene(1)
    found = compare("signature", make(original), original)
    assert found.outcome == "same"
    assert found.turn == turn


@pytest.mark.parametrize("engine", ENGINES)
def test_a_different_picture_is_refused(engine: str) -> None:
    found = compare(engine, textured_scene(2), textured_scene(1))
    assert found.outcome == "different"
    assert 0.0 <= found.score < 0.9


@pytest.mark.parametrize("engine", ENGINES)
def test_a_flat_picture_scores_nothing_and_has_no_turn(engine: str) -> None:
    flat = Image.new("RGB", SIZE, (90, 90, 90))
    found = compare(engine, flat, textured_scene(1))
    assert (found.outcome, found.score, found.turn) == ("different", 0.0, None)


@pytest.mark.parametrize("engine", ENGINES)
def test_a_pair_scores_the_same_every_time(engine: str) -> None:
    original = textured_scene(3)
    copy = graded(original.crop((10, 10, 600, 440)))
    first, second = (compare(engine, copy, original) for _ in range(2))
    assert first == second


@pytest.mark.parametrize("name", ["resized", "recompressed", "regraded"])
def test_only_a_regrade_reaches_the_graded_color_difference(name: str) -> None:
    original = textured_scene(1)
    found = compare(CATEGORY_ENGINE, COPIES[name][0](original), original)
    assert (found.measures["lab"] >= GRADED_LAB) == (name == "regraded")


def test_a_large_picture_is_aligned_after_it_is_shrunk() -> None:
    original = textured_scene(4, 1600, 1200)
    found = compare(CATEGORY_ENGINE, original.resize((800, 600), Image.Resampling.LANCZOS), original)
    assert found.outcome == "same"


@pytest.mark.parametrize("width", [320, 240])
@pytest.mark.parametrize("turned", [False, True])
def test_a_downscaled_copy_is_judged_alike_in_either_order(width: int, turned: bool) -> None:
    original = textured_scene(5, 960, 720)
    copy = original.resize((width, width * 3 // 4), Image.Resampling.LANCZOS)
    if turned:
        copy = copy.transpose(Image.Transpose.ROTATE_270)
    forward = ENGINES[CATEGORY_ENGINE].compare(original, copy)
    backward = ENGINES[CATEGORY_ENGINE].compare(copy, original)
    categories = {
        pair_category("same", forward.measures, original.size, copy.size),
        pair_category("same", backward.measures, copy.size, original.size),
    }
    assert categories == {"rotated" if turned else "resized"}
    assert (forward.turn, backward.turn) == ((270, 90) if turned else (0, 0))


def test_the_views_turn_one_side_at_a_time() -> None:
    assert all(0 in view for view in TURN_VIEWS)


MEASURED = {"inliers": 100.0, "tiles": 50.0, "cover": 1.0, "area": 1.0, "lab": 0.0, "turn": 0.0}


@pytest.mark.parametrize(
    ("change", "sizes", "category"),
    [
        ({"inliers": 29.0}, None, "unaligned"),
        ({"tiles": 0.0}, None, "unaligned"),
        ({"cover": 0.97, "lab": 9.0}, None, "cropped"),
        ({"area": 0.5}, None, "cropped"),
        ({"lab": 4.0, "turn": 90.0}, None, "graded"),
        ({"turn": 180.0, "lab": 1.0}, None, "rotated"),
        ({}, (20, 10), "resized"),
        ({"lab": 0.3}, None, "resized"),
        ({"lab": 0.29}, None, "identical"),
    ],
)
def test_the_category_is_the_first_rule_that_fits(
    change: dict[str, float], sizes: tuple[int, int] | None, category: str
) -> None:
    assert pair_category("same", {**MEASURED, **change}, (40, 20), sizes or (40, 20)) == category


def test_a_pair_said_to_differ_is_a_control_whatever_was_measured() -> None:
    assert pair_category("different", MEASURED, (4, 3), (4, 3)) == "control"


def test_a_pair_with_no_measures_is_unaligned_and_a_skip_has_no_category() -> None:
    assert pair_category("same", None, (4, 3), (4, 3)) == "unaligned"
    with pytest.raises(ValueError, match="no category"):
        pair_category("skip", MEASURED, (4, 3), (4, 3))
