"""What more than one benchmark script uses. It is imported, and never run."""

import argparse
from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np
from numpy.typing import NDArray
from PIL import Image
from tier2_corpus import replace_file

from immich_merge.media import CLOCKWISE

PROGRESS_EVERY = 100

Array = NDArray[np.float32]
Infer = Callable[[Array], NDArray[np.floating]]
"""A model: one NCHW batch of one image in, its first output out."""


class RunEndedError(Exception):
    """The run cannot go on, with the reason."""


def positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def percent(value: float) -> str:
    return f"{100 * value:.1f}%"


def write_report(path: Path, text: str) -> None:
    """Write the report to its path, creating the folder it names. An interrupt leaves the old report or the new."""
    replace_file(path, lambda target: target.write_text(text, encoding="utf-8"))


def turned(image: Image.Image) -> list[Image.Image]:
    """The image turned clockwise by 0, 90, 180, and 270 degrees, in that order."""
    return [image, *(image.transpose(CLOCKWISE[degrees]) for degrees in (90, 180, 270))]


def compile_openvino(openvino: ModuleType, path: Path, options: Mapping[str, object] | None = None) -> Infer:
    """Compile a model for the CPU. Each call makes its own request, so threads can share the model."""
    core: Any = openvino.Core()
    compiled: Any = core.compile_model(core.read_model(str(path)), "CPU", dict(options or {}))
    return lambda batch: np.array(compiled.create_infer_request().infer([batch])[0])
