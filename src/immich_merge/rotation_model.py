"""The ready-made rotation model: its input, its answer, and the turn it gives one picture (ARCHITECTURE.md section 14).

A turn is the clockwise quarter turn, 0, 90, 180, or 270 degrees, that makes the picture upright.
"""

import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple

import cv2
import numpy as np
from numpy.typing import NDArray
from PIL import Image

from immich_merge.clip_detector import ImageDecodeError
from immich_merge.media import decode_rgb

Array = NDArray[np.float32]

MODEL_NAME = "rightwayup-fast-int8"
REVISION = "69076d99f16fafbc3d7e12958390972b5f291e81"
THRESHOLD = 0.357
"""A turn is proposed only above this confidence, which was chosen on public photos (DOMAIN.md)."""
INPUT_SIZE = 224
FILL = (124, 116, 104)
"""The color of the padding that makes a picture square."""
MEAN = (0.485, 0.456, 0.406)
STD = (0.229, 0.224, 0.225)
DEGREES = 360
NEEDED_FROM_APPLIED = [0, 3, 2, 1]
"""The model names the turn a picture was given, and the turn it needs is the rest of the circle."""
ROUNDING = 0.02
"""How far from 1 the probabilities may sum, since a quantized model rounds each one."""


class RotationModelError(Exception):
    """The model file cannot be loaded, or the model did not answer as it should."""


class Judgment(NamedTuple):
    """The turn for one picture, and P(turn) - P(upright), which is None where the turn is 0."""

    turn: int
    confidence: float | None


def detector() -> dict[str, Any]:
    """What a proposal and an opinion of this model name as their detector."""
    return {"name": "rotation", "model": MODEL_NAME, "revision": REVISION, "threshold": THRESHOLD}


def is_proposal(judgment: Judgment) -> bool:
    return judgment.confidence is not None and judgment.confidence > THRESHOLD


def letterbox(image: Image.Image, size: int, fill: tuple[int, int, int] = FILL) -> Image.Image:
    """The picture resized to fit a square of `size`, centered, with the rest filled."""
    scale = size / max(image.size)
    width, height = (max(1, round(edge * scale)) for edge in image.size)
    square = Image.new("RGB", (size, size), fill)
    square.paste(image.resize((width, height), Image.Resampling.BICUBIC), ((size - width) // 2, (size - height) // 2))
    return square


def normalized_batch(image: Image.Image, mean: Sequence[float] = MEAN, std: Sequence[float] = STD) -> Array:
    """The picture as a batch of one in channel, row, and column order, normalized for each channel."""
    pixels = np.asarray(image, dtype=np.float32) / 255.0
    pixels = (pixels - np.array(mean, dtype=np.float32)) / np.array(std, dtype=np.float32)
    return np.asarray(pixels.transpose(2, 0, 1)[np.newaxis], dtype=np.float32)


def model_input(image: Image.Image) -> Array:
    """The picture as the model takes it."""
    return normalized_batch(letterbox(image, INPUT_SIZE))


def applied_probabilities(output: NDArray[np.floating]) -> NDArray[np.float64]:
    """P(turn applied) for each quarter turn, from the model's one probability per clockwise degree."""
    row = np.asarray(output, dtype=np.float64).reshape(-1)
    if row.shape != (DEGREES,) or not np.isfinite(row).all():
        raise RotationModelError(f"the model did not answer with {DEGREES} numbers")
    if row.min() < 0 or abs(row.sum() - 1) > ROUNDING:
        raise RotationModelError(f"the model did not answer with {DEGREES} numbers that are probabilities")
    quarters = np.roll(row, 45).reshape(4, 90).sum(axis=1)
    return np.asarray(quarters / quarters.sum(), dtype=np.float64)


class RotationModel:
    """The model file, loaded by OpenCV."""

    def __init__(self, path: Path) -> None:
        unusable = (
            f"The rotation model at {path} could not be loaded. "
            "Set IMMICHMERGE_ROTATION_MODEL to the model file the image holds, and check that it can be read."
        )
        if not path.is_file():
            raise RotationModelError(unusable)
        try:
            self._network = cv2.dnn.readNetFromONNX(str(path))
        except cv2.error as error:
            raise RotationModelError(unusable) from error
        self._lock = threading.Lock()

    def judge(self, image_bytes: bytes) -> Judgment:
        """The turn for a picture, read as it is stored, with no EXIF orientation applied.

        Raises `ImageDecodeError` for bytes that are not an image, and lets a decompression bomb error through.
        """
        try:
            image = decode_rgb(image_bytes)
        except (OSError, ValueError) as error:
            raise ImageDecodeError("the image could not be decoded") from error
        batch = model_input(image)
        try:
            with self._lock:
                self._network.setInput(batch)
                output = np.asarray(self._network.forward(), dtype=np.float32)
        except cv2.error as error:
            raise RotationModelError("the rotation model failed on a picture") from error
        needed = applied_probabilities(output)[NEEDED_FROM_APPLIED].astype(np.float32)
        best = int(needed.argmax())
        return Judgment(90 * best, None if best == 0 else float(needed[best]) - float(needed[0]))
