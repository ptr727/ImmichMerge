"""The CLIP mis-rotation detector's numpy core: the turn classifier, the angle choice, and the image turning.

A class is the clockwise quarter turn, 0, 90, 180, or 270 degrees, that makes the encoded image upright.
It is stored as the index 0 to 3, so a label of 1 means one clockwise quarter turn.
"""

import io
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from immich_merge.media import CLOCKWISE, decode_rgb

QUARTER_TURNS = 4
LOG_FLOOR = 1e-12
PNG_PROFILE_MAX = 2**20
HOLDOUT_FRACTION = 0.2
DEFAULT_L2 = 1e-4
DEFAULT_ITERATIONS = 400
DEFAULT_LEARNING_RATE = 0.05

Matrix = NDArray[np.float32]


class ImageDecodeError(ValueError):
    """The bytes are not an image Pillow can decode."""


def turn_label(degrees_clockwise: int) -> int:
    """The class of an image that was turned clockwise by `degrees_clockwise`, a multiple of 90.

    The turn that undoes it is the rest of the circle, so a quarter turn applied gives the label 3.
    """
    if degrees_clockwise % 90 != 0:
        raise ValueError("a turn is a multiple of 90 degrees")
    return ((360 - degrees_clockwise) % 360) // 90


def turn_labels(photos: int) -> NDArray[np.int64]:
    """The labels of `photos` upright photos, each turned as `turned_pngs` turns it, in that order."""
    return np.tile(np.array([turn_label(90 * r) for r in range(QUARTER_TURNS)], dtype=np.int64), photos)


def normalize_rows(embeddings: NDArray[np.floating]) -> Matrix:
    """Each row scaled to unit length, a zero row staying zero.

    It is apart from the face store's in-place normalizer because it returns a copy and must keep a zero row finite.
    """
    matrix = np.asarray(embeddings, dtype=np.float32)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    return (matrix / np.where(norms > 0, norms, 1.0)).astype(np.float32)


def cosine_rows(left: NDArray[np.floating], right: NDArray[np.floating]) -> NDArray[np.float64]:
    """The cosine between each row of `left` and the same row of `right`, 0 where either row is zero."""
    a = normalize_rows(left).astype(np.float64)
    b = normalize_rows(right).astype(np.float64)
    if a.shape != b.shape:
        raise ValueError(f"the matrices differ in shape: {a.shape} and {b.shape}")
    return (a * b).sum(axis=1)


def median_cosine(left: NDArray[np.floating], right: NDArray[np.floating]) -> float:
    """The median of the row-wise cosines, the statistic the model check uses."""
    return float(np.median(cosine_rows(left, right)))


def _softmax(logits: NDArray[np.float64]) -> NDArray[np.float64]:
    shifted = logits - logits.max(axis=-1, keepdims=True)
    exponents = np.exp(shifted)
    return exponents / exponents.sum(axis=-1, keepdims=True)


@dataclass(frozen=True)
class TurnClassifier:
    """A trained four-class linear classifier. `weights` is (dimension, 4) and `bias` is (4,)."""

    weights: NDArray[np.float64]
    bias: NDArray[np.float64]

    def __post_init__(self) -> None:
        if self.weights.ndim != 2 or self.weights.shape[1] != QUARTER_TURNS or self.bias.shape != (QUARTER_TURNS,):
            raise ValueError("the weights must be (dimension, 4) and the bias (4,)")
        self.weights.setflags(write=False)
        self.bias.setflags(write=False)

    @property
    def dimension(self) -> int:
        """The embedding length the classifier takes."""
        return int(self.weights.shape[0])

    def predict_proba(self, embeddings: NDArray[np.floating]) -> NDArray[np.float64]:
        """The probability of each class for each row, shape (n, 4). Rows are normalized first."""
        features = normalize_rows(embeddings)
        if features.ndim != 2 or features.shape[1] != self.dimension:
            raise ValueError(f"the classifier takes {self.dimension} dimensions, got shape {features.shape}")
        return _softmax(features.astype(np.float64) @ self.weights + self.bias)

    def upright_probability(self, embeddings: NDArray[np.floating]) -> NDArray[np.float64]:
        """The probability that each row needs no turn, which is stage 1's score."""
        return self.predict_proba(embeddings)[:, 0]

    def accuracy(self, embeddings: NDArray[np.floating], labels: NDArray[np.integer]) -> float:
        """The share of rows whose most probable class is the label."""
        return float((self.predict_proba(embeddings).argmax(axis=1) == labels).mean())


def train(
    features: NDArray[np.floating],
    labels: NDArray[np.integer],
    *,
    l2: float = DEFAULT_L2,
    iterations: int = DEFAULT_ITERATIONS,
    learning_rate: float = DEFAULT_LEARNING_RATE,
) -> TurnClassifier:
    """Fit a multinomial logistic regression with a small L2 penalty on the weights.

    The optimizer is full-batch Adam from zero weights with a fixed iteration count, so one input gives one result.
    Adam rather than plain gradient descent, since unit-length rows give gradients too small for a fixed step.
    """
    x = normalize_rows(features).astype(np.float64)
    y = np.asarray(labels, dtype=np.int64)
    if x.ndim != 2 or len(x) != len(y) or len(y) == 0:
        raise ValueError("the features must be a non-empty matrix with one label per row")
    if y.min() < 0 or y.max() >= QUARTER_TURNS:
        raise ValueError("a label is a class from 0 to 3")
    count, dimension = x.shape
    onehot = np.zeros((count, QUARTER_TURNS))
    onehot[np.arange(count), y] = 1.0
    weights = np.zeros((dimension, QUARTER_TURNS))
    bias = np.zeros(QUARTER_TURNS)
    moments = [np.zeros_like(weights), np.zeros_like(bias)]
    squares = [np.zeros_like(weights), np.zeros_like(bias)]
    beta1, beta2, epsilon = 0.9, 0.999, 1e-8
    for step in range(1, iterations + 1):
        error = (_softmax(x @ weights + bias) - onehot) / count
        gradients = [x.T @ error + l2 * weights, error.sum(axis=0)]
        for index, (parameter, gradient) in enumerate(zip((weights, bias), gradients, strict=True)):
            moments[index] = beta1 * moments[index] + (1 - beta1) * gradient
            squares[index] = beta2 * squares[index] + (1 - beta2) * gradient**2
            corrected = moments[index] / (1 - beta1**step)
            scale = np.sqrt(squares[index] / (1 - beta2**step)) + epsilon
            parameter -= learning_rate * corrected / scale
    return TurnClassifier(weights, bias)


def split_assets(
    asset_ids: Sequence[str], seed: int, fraction: float = HOLDOUT_FRACTION
) -> tuple[list[str], list[str]]:
    """Split distinct asset ids into (training, held out), by asset, so one asset's four turns stay together.

    The split depends on the set of ids and the seed alone, not on their order. A set of two or more holds out one.
    """
    ordered = sorted(set(asset_ids))
    order = np.random.default_rng(seed).permutation(len(ordered))
    held_count = min(len(ordered) - 1, max(1, round(len(ordered) * fraction))) if len(ordered) > 1 else 0
    held = {ordered[int(i)] for i in order[:held_count]}
    return [a for a in ordered if a not in held], [a for a in ordered if a in held]


@dataclass(frozen=True)
class AngleChoice:
    """The stage 2 answer for one photo.

    `turn` is the best clockwise quarter turn, 0 to 3. `probabilities` is p(k) for the four turns.
    `confidence` is p(turn) - p(0) where `turn` is not 0, and None where the best turn is 0, which is not queued.
    """

    turn: int
    probabilities: NDArray[np.float64]
    confidence: float | None


def turn_probabilities(probabilities: NDArray[np.float64]) -> NDArray[np.float64]:
    """p(k) for each photo, from the classifier output of its four turned images, shape (n, 4, 4).

    Entry [i, r, c] is the probability that turn `c` makes photo i, turned clockwise by `r` quarter turns, upright.
    If the photo needs turn `k`, the image turned by `r` needs `(k - r) mod 4`.
    So `k` scores the sum over `r` of the log of that entry.
    The entry is floored at LOG_FLOOR, so a zero never gives minus infinity.
    A softmax over the four scores gives p(k).
    """
    if probabilities.ndim != 3 or probabilities.shape[1:] != (QUARTER_TURNS, QUARTER_TURNS):
        raise ValueError("the classifier outputs must have shape (n, 4, 4)")
    logs = np.log(np.maximum(probabilities, LOG_FLOOR))
    needed = (np.arange(QUARTER_TURNS)[None, :] - np.arange(QUARTER_TURNS)[:, None]) % QUARTER_TURNS
    scores = np.stack([logs[:, r, :][:, needed[r]] for r in range(QUARTER_TURNS)]).sum(axis=0)
    return _softmax(scores)


def choose_turn(probabilities: NDArray[np.float64]) -> AngleChoice:
    """The stage 2 choice for one photo, from a 4 by 4 array where row r is the output for the image turned by r.

    A tie goes to the lower turn, so a tie with 0 is never queued.
    """
    p = turn_probabilities(np.asarray(probabilities, dtype=np.float64)[None])[0]
    best = int(p.argmax())
    return AngleChoice(best, p, None if best == 0 else float(p[best] - p[0]))


def turned_pngs(image_bytes: bytes) -> list[bytes]:
    """The image turned clockwise by 0, 90, 180, and 270 degrees, each as lossless PNG, in that order.

    The EXIF orientation is deliberately not applied, since the machine-learning service ignores it.
    The unturned image is re-encoded too, so no class is told apart by its file format.
    The color profile is kept, since from Immich 4.0.1 the service applies it, as it does to the preview Immich encodes.
    One over PNG_PROFILE_MAX, or not of RGB, is dropped, since the service answers 500 to an RGB PNG that carries it.
    """
    try:
        image = decode_rgb(image_bytes)
    except (OSError, ValueError) as error:
        raise ImageDecodeError("the image could not be decoded") from error
    profile = image.info.get("icc_profile")
    if profile is not None and (len(profile) > PNG_PROFILE_MAX or profile[16:20] != b"RGB "):
        profile = None
    methods = (None, CLOCKWISE[90], CLOCKWISE[180], CLOCKWISE[270])
    encoded: list[bytes] = []
    for method in methods:
        buffer = io.BytesIO()
        turned = image if method is None else image.transpose(method)
        turned.save(buffer, format="PNG", compress_level=1, icc_profile=profile)
        encoded.append(buffer.getvalue())
    return encoded
