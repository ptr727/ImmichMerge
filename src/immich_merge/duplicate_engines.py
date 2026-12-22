"""Whether two pictures are copies of one photo: the engines that judge a pair, and the category of an answered one.

This is pure image code with no I/O, and the caller handles a picture that cannot be decoded.
`ENGINES` holds the engines behind the `PairEngine` protocol, so one can be replaced without touching a caller.
The caller passes a pair in the order of its asset ids, so a pair always gets the same verdicts.

OpenCV runs on one thread, so a pair scores the same on every machine and the app keeps its other cores.
No cutoff here is validated against pairs labeled independently of these methods.
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal, Protocol, cast

import cv2
import numpy as np
from numpy.typing import NDArray
from PIL import Image

from immich_merge.orientation import COMPARE_EDGE, gray_square

cv2.setNumThreads(1)

Outcome = Literal["same", "different", "unsure"]
Turn = Literal[0, 90, 180, 270]
Array = NDArray[np.float32]

SAME: Outcome = "same"
DIFFERENT: Outcome = "different"
UNSURE: Outcome = "unsure"
TURNS: tuple[Turn, ...] = (0, 90, 180, 270)

CATEGORIES = ("identical", "resized", "graded", "cropped", "rotated", "unaligned", "control")
"""The kinds of pair the duplicate benchmark reports, `control` being two different photos."""
CONTROL = "control"
ANSWER_SAME = "same"
ANSWER_DIFFERENT = "different"

TURN_VIEWS = ((0, 0), (1, 0), (2, 0), (3, 0), (0, 1), (0, 2), (0, 3))
"""The quarter turns of the first and the second image that a pair is compared at.

A hash and a model answer a turned image a little differently, so turning one side alone would score by pair order.
"""

SIGNATURE_SAME = 0.98
SIGNATURE_DIFFERENT = 0.90

ALIGN_EDGE = 1000
SIFT_FEATURES = 3000
SIFT_CONTRAST = 0.02
CLAHE_CLIP = 3.0
RATIO_TEST = 0.75
MINIMUM_MATCHES = 8
RANSAC_THRESHOLD = 2.0
RANSAC_ITERATIONS = 5000
RANSAC_CONFIDENCE = 0.999
SCALE_RANGE = (0.2, 5.0)
TILES_ACROSS = 16
BASE_TEXTURE = 5.0
WARPED_TEXTURE = 3.0
TILE_SIGMA = 1.5
COLOR_SIGMA = 3.0
MINIMUM_INLIERS = 30
SAME_LOW_TILE = 0.9
SAME_MEDIAN_TILE = 0.97
DIFFERENT_LOW_TILE = 0.5
RNG_SEED = 0

FULL_COVER = 0.97
GRADED_LAB = 4.0
RESIZED_LAB = 0.3


@dataclass(frozen=True)
class Verdict:
    """What one engine says of a pair.

    `score` runs from 0 to 1, higher being more alike.
    `turn` is the clockwise quarter turn of the second picture that matches the first, None where none was found.
    """

    outcome: Outcome
    score: float
    turn: Turn | None
    measures: Mapping[str, float]


class PairEngine(Protocol):
    """One way of judging whether two pictures are copies. A changed rule raises `version`."""

    @property
    def name(self) -> str: ...

    @property
    def version(self) -> int: ...

    def compare(self, first: Image.Image, second: Image.Image) -> Verdict:
        """Judge the pair."""
        ...


def color_square(image: Image.Image) -> Array:
    return np.asarray(image.convert("RGB").resize((COMPARE_EDGE, COMPARE_EDGE), Image.Resampling.BOX), dtype=np.float32)


def correlation(first: Array | NDArray[np.uint8], second: Array | NDArray[np.uint8]) -> float:
    """The Pearson correlation of two arrays of one shape, 0 where either is uniform, which has none."""
    if np.ptp(first) == 0 or np.ptp(second) == 0:
        return 0.0
    a = first.astype(np.float64).ravel() - float(first.mean(dtype=np.float64))
    b = second.astype(np.float64).ravel() - float(second.mean(dtype=np.float64))
    return float(np.clip(a @ b / np.sqrt((a @ a) * (b @ b)), -1.0, 1.0))


def color_difference(first: Array, second: Array) -> float:
    return float(np.mean(np.abs(first - second)) / 255.0)


class SignatureEngine:
    """The correlation of two small gray squares at their best quarter turn.

    `SIGNATURE_SAME` and `SIGNATURE_DIFFERENT` only sort pairs for labeling, and neither is validated.
    A uniform square correlates with nothing, so such a pair has no turn.
    """

    name = "signature"
    version = 1

    def compare(self, first: Image.Image, second: Image.Image) -> Verdict:
        """Judge the pair by the best correlation over `TURN_VIEWS`."""
        firsts, seconds = _turns(gray_square(first)), _turns(gray_square(second))
        found = [correlation(firsts[a], seconds[b]) for a, b in TURN_VIEWS]
        best = int(np.argmax(found))
        a, b = TURN_VIEWS[best]
        score = min(max(found[best], 0.0), 1.0)
        colors, other = color_square(first), color_square(second)
        measures = {
            "correlation": found[best],
            "color": color_difference(np.rot90(colors, -a), np.rot90(other, -b)),
        }
        if score >= SIGNATURE_SAME:
            outcome = SAME
        elif score < SIGNATURE_DIFFERENT:
            outcome = DIFFERENT
        else:
            outcome = UNSURE
        turn = None if found[best] == 0.0 else TURNS[(b - a) % 4]
        return Verdict(outcome, score, turn, measures)


def _turns(square: Array) -> list[Array]:
    """The square at 0 to 3 clockwise quarter turns. A negative count of `rot90` turns clockwise."""
    return [np.rot90(square, -r) for r in range(4)]


class AlignmentEngine:
    """Lay one picture over the other by matching details, then compare the two tile by tile.

    It follows a crop, a turn, and a resize, which a comparison of whole pictures does not.
    The two are compared in the frame of the picture with the coarser detail, so neither is upscaled to be judged.
    `cover` stays the share of the first picture and `area` that of the second, and `turn` stays the second's.
    """

    name = "alignment"
    version = 1

    def compare(self, first: Image.Image, second: Image.Image) -> Verdict:
        """Judge the pair by how well the overlapping tiles agree."""
        one, two = _scaled(first), _scaled(second)
        found = _transform(_gray(one), _gray(two))
        if found is None:
            return Verdict(DIFFERENT, 0.0, None, {"inliers": 0.0, "tiles": 0.0})
        matrix, inliers = found
        angle = math.degrees(math.atan2(float(matrix[1, 0]), float(matrix[0, 0])))
        turn = TURNS[round(angle / 90) % 4]
        scale = math.hypot(float(matrix[0, 0]), float(matrix[1, 0]))
        swapped = scale > 1
        base, moving = (two, one) if swapped else (one, two)
        if swapped:
            matrix, scale = cast("NDArray[np.float64]", cv2.invertAffineTransform(matrix)), 1 / scale
        height, width = base.shape[:2]
        warped = _warp(moving, matrix, (width, height), cv2.INTER_LINEAR)
        mask = np.full(moving.shape[:2], 255, np.uint8)
        covered = _warp(mask, matrix, (width, height), cv2.INTER_NEAREST) == 255
        tiles = _tile_correlations(_blurred(_gray(base), TILE_SIGMA), _blurred(_gray(warped), TILE_SIGMA), covered)
        base_share = float(covered.mean())
        moving_share = float(np.count_nonzero(covered) / (mask.size * scale**2))
        measures = {
            "inliers": float(inliers),
            "tiles": float(len(tiles)),
            "cover": moving_share if swapped else base_share,
            "area": base_share if swapped else moving_share,
        }
        if covered.any():
            difference = _lab(base) - _lab(warped)
            measures["lab"] = float(np.linalg.norm(difference[covered], axis=1).mean())
        low: float | None = None
        median = 0.0
        if tiles:
            low, median = (float(value) for value in np.percentile(tiles, [5, 50]))
            measures["p5"], measures["median"] = low, median
        score = 0.0 if low is None or inliers < MINIMUM_INLIERS else min(max(low, 0.0), 1.0)
        if inliers >= MINIMUM_INLIERS and low is not None and low > SAME_LOW_TILE and median > SAME_MEDIAN_TILE:
            outcome = SAME
        elif inliers < MINIMUM_INLIERS or (low is not None and low < DIFFERENT_LOW_TILE):
            outcome = DIFFERENT
        else:
            outcome = UNSURE
        measures["turn"] = float(turn)
        return Verdict(outcome, score, turn, measures)


def _scaled(image: Image.Image) -> NDArray[np.uint8]:
    """The picture as RGB pixels, shrunk so its longer side is at most `ALIGN_EDGE`."""
    pixels = np.asarray(image.convert("RGB"), dtype=np.uint8)
    height, width = pixels.shape[:2]
    scale = ALIGN_EDGE / max(height, width)
    if scale >= 1:
        return pixels
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    return cast("NDArray[np.uint8]", cv2.resize(pixels, size, interpolation=cv2.INTER_AREA))


def _gray(pixels: NDArray[np.uint8]) -> NDArray[np.uint8]:
    return cast("NDArray[np.uint8]", cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY))


def _blurred(pixels: NDArray[np.uint8], sigma: float) -> NDArray[np.uint8]:
    return cast("NDArray[np.uint8]", cv2.GaussianBlur(pixels, (0, 0), sigma))


def _lab(pixels: NDArray[np.uint8]) -> Array:
    """The blurred picture in 8 bit Lab, as floats so that two can be subtracted."""
    return np.asarray(cv2.cvtColor(_blurred(pixels, COLOR_SIGMA), cv2.COLOR_RGB2LAB), dtype=np.float32)


def _warp(pixels: NDArray[np.uint8], matrix: Any, size: tuple[int, int], flags: int) -> NDArray[np.uint8]:
    return cast("NDArray[np.uint8]", cv2.warpAffine(pixels, matrix, size, flags=flags))


def _transform(first: NDArray[np.uint8], second: NDArray[np.uint8]) -> tuple[NDArray[np.float64], int] | None:
    """The similarity transform taking the second gray picture onto the first, with its inlier count.

    None where either picture holds no detail, too few details match, or no plausible transform fits them.
    """
    sift = cv2.SIFT.create(nfeatures=SIFT_FEATURES, contrastThreshold=SIFT_CONTRAST)
    contrast = cv2.createCLAHE(clipLimit=CLAHE_CLIP, tileGridSize=(8, 8))
    points_one, details_one = sift.detectAndCompute(contrast.apply(first), None)
    points_two, details_two = sift.detectAndCompute(contrast.apply(second), None)
    if len(points_one) < 2 or len(points_two) < 2:
        return None
    matches = cv2.BFMatcher(cv2.NORM_L2).knnMatch(details_two, details_one, k=2)
    good = [pair[0] for pair in matches if len(pair) == 2 and pair[0].distance < RATIO_TEST * pair[1].distance]
    if len(good) < MINIMUM_MATCHES:
        return None
    source = np.array([points_two[match.queryIdx].pt for match in good], dtype=np.float32)
    target = np.array([points_one[match.trainIdx].pt for match in good], dtype=np.float32)
    cv2.setRNGSeed(RNG_SEED)
    matrix, inliers = cv2.estimateAffinePartial2D(
        source,
        target,
        method=cv2.RANSAC,
        ransacReprojThreshold=RANSAC_THRESHOLD,
        maxIters=RANSAC_ITERATIONS,
        confidence=RANSAC_CONFIDENCE,
    )
    found = cast("NDArray[np.float64] | None", matrix)
    if found is None:
        return None
    scale = math.hypot(float(found[0, 0]), float(found[1, 0]))
    if not SCALE_RANGE[0] <= scale <= SCALE_RANGE[1]:
        return None
    return found, int(np.count_nonzero(inliers))


def _tile_correlations(first: NDArray[np.uint8], second: NDArray[np.uint8], covered: NDArray[np.bool_]) -> list[float]:
    """The correlation of each fully covered tile that holds enough texture in both pictures to have one."""
    height, width = covered.shape
    side = max(height, width) // TILES_ACROSS
    if side < 2:
        return []
    found: list[float] = []
    for top in range(0, height - side + 1, side):
        for left in range(0, width - side + 1, side):
            tile = (slice(top, top + side), slice(left, left + side))
            if not covered[tile].all():
                continue
            one, two = first[tile], second[tile]
            if float(one.std()) > BASE_TEXTURE and float(two.std()) > WARPED_TEXTURE:
                found.append(correlation(one, two))
    return found


CATEGORY_ENGINE = AlignmentEngine.name
"""The engine whose measures `pair_category` reads."""
ENGINES: Mapping[str, PairEngine] = MappingProxyType(
    {engine.name: engine for engine in (SignatureEngine(), AlignmentEngine())}
)


def pair_category(
    answer: str,
    measures: Mapping[str, float] | None,
    first_size: tuple[int, int],
    second_size: tuple[int, int],
) -> str:
    """The benchmark category of a pair answered same or different, from what was measured, so no one is asked.

    `measures` are those of `CATEGORY_ENGINE`, and the sizes are the ones Immich records.
    """
    if answer == ANSWER_DIFFERENT:
        return CONTROL
    if answer != ANSWER_SAME:
        raise ValueError(f"a pair answered {answer} has no category")
    held = measures or {}
    if held.get("inliers", 0) < MINIMUM_INLIERS or held.get("tiles", 0) == 0:
        return "unaligned"
    if min(held["cover"], held["area"]) <= FULL_COVER:
        return "cropped"
    if held["lab"] >= GRADED_LAB:
        return "graded"
    turn = held.get("turn", 0)
    if turn:
        return "rotated"
    if first_size != second_size or held["lab"] >= RESIZED_LAB:
        return "resized"
    return "identical"
