"""The rotation model's input, answer, and failures, with a stub network since no model file is in the tree."""

import io
import json
import threading
from collections.abc import Callable
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image
from support import answering

from immich_merge import rotation_model as rm
from immich_merge.clip_detector import ImageDecodeError


def jpeg(
    width: int = 40, height: int = 20, color: tuple[int, int, int] = (0, 0, 255), exif: int | None = None
) -> bytes:
    buffer = io.BytesIO()
    tags = Image.Exif()
    if exif is not None:
        tags[0x0112] = exif
    Image.new("RGB", (width, height), color).save(buffer, format="JPEG", quality=95, exif=tags)
    return buffer.getvalue()


def degrees(**weights: float) -> np.ndarray:
    """An answer of one probability per degree, with the weight of `d90` and the like at that degree."""
    output = np.zeros((1, 360), dtype=np.float32)
    for name, weight in weights.items():
        output[0, int(name[1:])] = weight
    return output


class StubNetwork:
    def __init__(self, output: np.ndarray) -> None:
        self.output = output
        self.batches: list[np.ndarray] = []
        self.setInput = self.batches.append

    def forward(self) -> np.ndarray:
        return self.output


@pytest.fixture
def load(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[object], rm.RotationModel]:
    path = tmp_path / "model.onnx"
    path.write_bytes(b"stub")

    def make(network: object) -> rm.RotationModel:
        monkeypatch.setattr(cv2.dnn, "readNetFromONNX", answering(network))
        return rm.RotationModel(path)

    return make


@pytest.mark.parametrize(
    ("degree", "turn"),
    [(0, 0), (44, 0), (45, 270), (90, 270), (180, 180), (270, 90), (314, 90), (315, 0), (359, 0)],
)
def test_the_turn_needed_undoes_the_turn_the_model_names(
    load: Callable[[object], rm.RotationModel], degree: int, turn: int
) -> None:
    network = StubNetwork(degrees(**{f"d{degree}": 1.0}))
    assert load(network).judge(jpeg()).turn == turn
    assert network.batches[0].shape == (1, 3, 224, 224)


def test_the_confidence_is_the_turn_less_upright(load: Callable[[object], rm.RotationModel]) -> None:
    judgment = load(StubNetwork(degrees(d0=0.2, d270=0.7, d180=0.1))).judge(jpeg())
    assert judgment.turn == 90
    assert judgment.confidence == pytest.approx(0.5)


@pytest.mark.parametrize("output", [degrees(d0=1.0), degrees(d0=0.5, d90=0.5)])
def test_a_turn_of_zero_has_no_confidence_and_is_no_proposal(
    load: Callable[[object], rm.RotationModel], output: np.ndarray
) -> None:
    judgment = load(StubNetwork(output)).judge(jpeg())
    assert judgment == rm.Judgment(0, None)
    assert not rm.is_proposal(judgment)


@pytest.mark.parametrize(("confidence", "proposed"), [(0.356, False), (rm.THRESHOLD, False), (0.358, True)])
def test_only_a_confidence_above_the_threshold_is_a_proposal(confidence: float, proposed: bool) -> None:
    assert rm.is_proposal(rm.Judgment(90, confidence)) is proposed


def test_the_picture_is_letterboxed_and_normalized() -> None:
    batch = rm.model_input(Image.new("RGB", (80, 40), (255, 255, 255)))
    mean, std = np.array(rm.MEAN), np.array(rm.STD)
    assert batch.dtype == np.float32
    assert batch[0, :, 112, 112] == pytest.approx((1 - mean) / std, abs=1e-5)
    assert batch[0, :, 0, 0] == pytest.approx((np.array(rm.FILL) / 255 - mean) / std, abs=1e-5)
    assert batch[0, :, 56, 0] == pytest.approx((1 - mean) / std, abs=1e-5)


def test_an_exif_orientation_is_not_applied(load: Callable[[object], rm.RotationModel]) -> None:
    network = StubNetwork(degrees(d0=1.0))
    model = load(network)
    model.judge(jpeg(color=(255, 255, 255)))
    model.judge(jpeg(color=(255, 255, 255), exif=6))
    assert np.array_equal(network.batches[0], network.batches[1])


def test_bytes_that_are_no_picture_raise_the_shared_decode_error(load: Callable[[object], rm.RotationModel]) -> None:
    with pytest.raises(ImageDecodeError):
        load(StubNetwork(degrees(d0=1.0))).judge(b"not a picture")


@pytest.mark.parametrize(
    "output",
    [
        np.full((1, 4), 0.25),
        np.zeros((1, 360)),
        np.full((1, 360), np.nan),
        np.full((1, 360), 2 / 360),
        degrees(d0=1.5, d90=-0.5),
    ],
)
def test_an_answer_that_is_not_360_probabilities_raises(
    load: Callable[[object], rm.RotationModel], output: np.ndarray
) -> None:
    with pytest.raises(rm.RotationModelError, match="360 numbers"):
        load(StubNetwork(output)).judge(jpeg())


@pytest.mark.parametrize("total", [0.99, 1.01])
def test_an_answer_off_by_rounding_is_scaled(total: float) -> None:
    assert rm.applied_probabilities(degrees(d90=total)).sum() == pytest.approx(1)


def test_a_network_that_fails_on_a_picture_raises(load: Callable[[object], rm.RotationModel]) -> None:
    class Failing(StubNetwork):
        def forward(self) -> np.ndarray:
            raise cv2.error("boom")

    with pytest.raises(rm.RotationModelError, match="failed on a picture"):
        load(Failing(degrees())).judge(jpeg())


@pytest.mark.parametrize("content", [None, b"not a model"])
def test_a_model_file_that_cannot_be_loaded_says_what_to_set(tmp_path: Path, content: bytes | None) -> None:
    path = tmp_path / "model.onnx"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(rm.RotationModelError, match="IMMICHMERGE_ROTATION_MODEL"):
        rm.RotationModel(path)


def test_the_network_answers_one_caller_at_a_time(load: Callable[[object], rm.RotationModel]) -> None:
    entered, release, second_in = threading.Event(), threading.Event(), threading.Event()

    class Slow(StubNetwork):
        def forward(self) -> np.ndarray:
            if entered.is_set():
                second_in.set()
            else:
                entered.set()
                assert release.wait(10)
            return self.output

    model = load(Slow(degrees(d0=1.0)))
    threads = [threading.Thread(target=model.judge, args=(jpeg(),)) for _ in range(2)]
    threads[0].start()
    assert entered.wait(10)
    threads[1].start()
    overlapped = second_in.wait(0.3)
    release.set()
    for thread in threads:
        thread.join(10)
    assert not overlapped
    assert second_in.is_set()


def test_the_padding_and_normalization_are_the_ones_the_model_card_names() -> None:
    assert rm.FILL == (124, 116, 104)
    assert rm.MEAN == (0.485, 0.456, 0.406)
    assert rm.STD == (0.229, 0.224, 0.225)


def test_the_detector_is_stored_as_json_and_names_the_model_and_the_threshold() -> None:
    assert json.loads(json.dumps(rm.detector())) == {
        "name": "rotation",
        "model": "rightwayup-fast-int8",
        "revision": rm.REVISION,
        "threshold": 0.357,
    }
    assert rm.detector() is not rm.detector()
