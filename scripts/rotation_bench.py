"""Compare ready-made image rotation models on public photos.

Run it as `uv run --with openvino python scripts/rotation_bench.py COMMAND`, one command per step:

  predict  run a model file on the held-out upright photos and the ones recorded as needing a turn.
           Each photo is answered at all four quarter turns, and a stopped run goes on where it ended.
  seen     list the photos a training manifest names, so the report can leave them out.
  report   score the answers, one method a row, for one or more models and for models combined.
  time     time a model on the CPU at each thread count.

A run is a folder of answers under the cache, named by `--run`. A run holds one model file, one runtime, and one size.

`--runtime openvino`, the default, and `--runtime onnxruntime` need that package, which the project does not depend on.
`--runtime opencv` uses the OpenCV the project already holds, which cannot run every model.

It reads no Immich library and calls no service but the photo host. Model files are downloaded by hand.
`--photos` takes a list of Open Images photos, such as `turn_classifier_photos.jsonl`.
`rotation_bench_files.jsonl` names the source, revision, and SHA-256 of each one. A file it does not list is refused.
Use an ONNX file, since a pickled checkpoint can run code when it is loaded.
"""

import argparse
import gzip
import importlib
import io
import itertools
import json
import re
import struct
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import numpy as np
from bench_common import (
    PROGRESS_EVERY,
    Array,
    Infer,
    RunEndedError,
    compile_openvino,
    percent,
    positive,
    turned,
    write_report,
)
from numpy.typing import NDArray
from PIL import Image
from tier2_corpus import cache_dir, replace_file, sha256_of

from immich_merge import interrupt
from immich_merge.background_scan import ScanEndedError
from immich_merge.media import decode_rgb
from immich_merge.rotation_model import (
    FILL,
    MEAN,
    NEEDED_FROM_APPLIED,
    ROUNDING,
    STD,
    RotationModelError,
    applied_probabilities,
    letterbox,
    normalized_batch,
)

Answers = NDArray[np.float64]
"""P(turn needed) for each photo at each turn applied, as (photo, turn applied, turn needed)."""
Turns = NDArray[np.int64]

FILES = Path(__file__).resolve().with_name("rotation_bench_files.jsonl")
PHOTO_HOST = "https://open-images-dataset.s3.amazonaws.com"
EXIF_ORIENTATION = 0x0112
HOLDOUT_FRACTION = 0.2
LOG_FLOOR = 1e-12
CANDIDATE_THRESHOLD = 0.25
"""A photo with P(upright) below this as it is stored is a candidate, unless the report is given another."""
RUNTIMES = ("openvino", "onnxruntime", "opencv")
REVIEW = -1
"""The answer of two models that disagree."""
UPRIGHT_SHARES = (0.01, 0.04, 0.08)
PROPOSED_SHARES = (0.025, 0.015)
"""The most upright photos given a turn, for the rows that set a confidence threshold."""
THUMBNAIL_EDGE = 250
THUMBNAIL_QUALITY = 80
DEFAULT_WORKERS = 4
DEFAULT_THREADS = 4
WARM_UP = 5
FLICKR_ID = re.compile(r"/(\d+)(?:/?|_\w+\.\w+)$")


class AssetSkippedError(Exception):
    """One photo failed on its own, with the reason the run counts it under."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Photo:
    """One row of the photo list. `turn` is the clockwise turn, in degrees, that makes the photo upright."""

    image_id: str
    subset: str
    turn: int
    license: str
    author: str
    source: str


def read_photos(path: Path) -> list[Photo]:
    """The photo list, refusing one with other fields, a repeated id, or an id unfit for a path."""
    try:
        photos = [Photo(**json.loads(line)) for line in path.read_text(encoding="utf-8").splitlines()]
    except (ValueError, TypeError) as error:
        raise RunEndedError(f"{path} is not a photo list: {error}") from error
    if len({photo.image_id for photo in photos}) != len(photos):
        raise RunEndedError(f"{path} lists a photo twice")
    for photo in photos:
        if not photo.image_id.isalnum() or not photo.subset.isalnum():
            raise RunEndedError(f"{path} lists an id or a subset that is not letters and digits")
    return photos


def embedding_path(embeddings: Path, model: str, image_id: str) -> Path:
    return embeddings / model / f"{image_id}.npy"


def fetch_photo(http: httpx.Client, photo: Photo, folder: Path) -> bytes:
    """The photo's bytes, from the cache or the dataset's host.

    A 4xx skips the photo. Any other failure ends the run, since the next photo would meet it too.
    """
    target = folder / f"{photo.image_id}.jpg"
    if target.is_file():
        return target.read_bytes()
    try:
        response = http.get(f"{PHOTO_HOST}/{photo.subset}/{photo.image_id}.jpg")
    except httpx.HTTPError as error:
        raise ScanEndedError(f"The photo host failed: {type(error).__name__}") from error
    if 400 <= response.status_code < 500:
        raise AssetSkippedError("photo host refused the photo")
    if response.status_code != 200:
        raise ScanEndedError(f"The photo host answered HTTP {response.status_code}")
    replace_file(target, lambda path: path.write_bytes(response.content))
    return response.content


def check_orientation(image: bytes) -> None:
    """Skip a photo whose EXIF asks for a turn, since the list does not say whether its own turn counts that one.

    Pillow raises `SyntaxError` or `struct.error` on malformed EXIF, and such a photo is skipped too.
    """
    try:
        with Image.open(io.BytesIO(image)) as opened:
            orientation = opened.getexif().get(EXIF_ORIENTATION, 1)
    except (OSError, ValueError, SyntaxError, struct.error, Image.DecompressionBombError) as error:
        raise AssetSkippedError("undecodable photo") from error
    if orientation not in (0, 1):
        raise AssetSkippedError("EXIF orientation")


def save_array(path: Path, array: NDArray[np.float32]) -> None:
    """Write an array to exactly this path, since `np.save` adds a suffix to a path given by name."""
    with path.open("wb") as handle:
        np.save(handle, array)


def load_turns(photos: Sequence[Photo], path_of: Callable[[str], Path]) -> tuple[list[Photo], NDArray[np.float32]]:
    """The photos that have a file, and their arrays stacked in that order."""
    kept = [photo for photo in photos if path_of(photo.image_id).is_file()]
    if not kept:
        return [], np.zeros((0, 4, 0), np.float32)
    return kept, np.stack([np.load(path_of(photo.image_id), allow_pickle=False) for photo in kept])


@dataclass(frozen=True)
class ModelKind:
    """How one published model takes a picture and states its answer.

    `fit` is `letterbox`, padding with `fill`, `squash`, which ignores the aspect ratio, or `short`, which keeps it.
    The last two resize to `resize` and then cut the central `size` square.
    `answer` is `probabilities`, `logits`, or `degrees`, which is one probability per clockwise degree.
    `applied` says that a class names the turn the picture was given, rather than the one it needs.
    """

    size: int
    fit: str
    answer: str
    applied: bool
    resize: int = 0
    fill: tuple[int, int, int] = (0, 0, 0)
    mean: tuple[float, float, float] = MEAN
    std: tuple[float, float, float] = STD


def tinylens() -> ModelKind:
    return ModelKind(224, "letterbox", "probabilities", True, fill=(128, 128, 128), mean=(0, 0, 0), std=(1, 1, 1))


def rightwayup(size: int) -> ModelKind:
    return ModelKind(size, "letterbox", "degrees", True, fill=FILL)


KINDS = {
    "tinylens": tinylens(),
    "duarte": ModelKind(384, "squash", "logits", False, resize=416),
    "paddle": ModelKind(224, "short", "probabilities", True, resize=256),
    "rightwayup-nano": rightwayup(112),
    "rightwayup-fast": rightwayup(224),
    "rightwayup-max": rightwayup(280),
}


def prepare(image: Image.Image, kind: ModelKind) -> Array:
    """The picture as the model takes it, a batch of one in channel, row, and column order."""
    if kind.fit == "letterbox":
        square = letterbox(image, kind.size, kind.fill)
    else:
        scale = kind.resize / min(image.size)
        short = (round(image.width * scale), round(image.height * scale))
        resized = image.resize((kind.resize, kind.resize) if kind.fit == "squash" else short, Image.Resampling.BILINEAR)
        left, top = (resized.width - kind.size) // 2, (resized.height - kind.size) // 2
        square = resized.crop((left, top, left + kind.size, top + kind.size))
    return normalized_batch(square, kind.mean, kind.std)


def needed_probabilities(output: NDArray[np.floating], kind: ModelKind) -> Array:
    """P(turn needed) for clockwise turns of 0, 90, 180, and 270 degrees, from the model's one row of output."""
    if kind.answer == "degrees":
        try:
            row = applied_probabilities(output)
        except RotationModelError as error:
            raise RunEndedError(str(error)) from error
    else:
        row = np.asarray(output, dtype=np.float64).reshape(-1)
        if row.shape != (4,) or not np.isfinite(row).all():
            raise RunEndedError("the model did not answer with 4 numbers")
        if kind.answer != "logits" and (row.min() < 0 or abs(row.sum() - 1) > ROUNDING):
            raise RunEndedError("the model did not answer with 4 numbers that are probabilities")
        if kind.answer == "logits":
            row = np.exp(row - row.max())
        row = row / row.sum()
    return np.asarray(row[NEEDED_FROM_APPLIED] if kind.applied else row, dtype=np.float32)


def check_listed(path: Path, table: Path) -> str:
    """The file's SHA-256, or a refusal where the table does not say where a file with that hash came from."""
    if not path.is_file():
        raise RunEndedError(f"there is no file at {path}")
    if path.suffix == ".xml":
        raise RunEndedError(
            f"{path} is an OpenVINO model, whose weights are in a second file. Give the ONNX file instead"
        )
    digest = sha256_of(path)
    try:
        listed = {json.loads(line)["sha256"] for line in table.read_text(encoding="utf-8").splitlines()}
    except (ValueError, KeyError, TypeError) as error:
        raise RunEndedError(f"{table} holds a line that is not a file entry: {error}") from error
    if digest not in listed:
        raise RunEndedError(f"{table} does not list {path}. Add its source, revision, name, and SHA-256: {digest}")
    return digest


def load_runtime(name: str) -> ModuleType:
    """Import a runtime here, since the project depends on neither ONNX Runtime nor OpenVINO."""
    module = "cv2" if name == "opencv" else name
    try:
        return importlib.import_module(module)
    except ImportError as error:
        raise RunEndedError(
            f"--runtime {name} needs a package. Run it as `uv run --with {name} python scripts/rotation_bench.py`"
        ) from error


def load_model(path: Path, runtime: str, threads: int) -> Infer:
    """Load a model file for the CPU with a fixed thread count. The answer is its first output."""
    loaders: dict[str, Callable[[ModuleType, Path, int], Infer]] = {
        "onnxruntime": load_onnxruntime,
        "openvino": load_openvino,
        "opencv": load_opencv,
    }
    module = load_runtime(runtime)
    try:
        run = loaders[runtime](module, path, threads)
    except Exception as error:
        raise RunEndedError(f"{runtime} cannot load {path}: {error}") from error

    def infer(batch: Array) -> NDArray[np.floating]:
        try:
            return run(batch)
        except Exception as error:
            raise RunEndedError(f"{runtime} failed on {path}: {error}") from error

    return infer


def load_onnxruntime(runtime: ModuleType, path: Path, threads: int) -> Infer:
    options: Any = runtime.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    session: Any = runtime.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
    name: str = session.get_inputs()[0].name
    return lambda batch: session.run(None, {name: batch})[0]


def load_openvino(runtime: ModuleType, path: Path, threads: int) -> Infer:
    return compile_openvino(runtime, path, {"INFERENCE_NUM_THREADS": threads})


def load_opencv(runtime: ModuleType, path: Path, threads: int) -> Infer:
    """OpenCV's thread count is one setting for the process, and a network answers one caller at a time."""
    runtime.setNumThreads(threads)
    network: Any = runtime.dnn.readNetFromONNX(str(path))

    def infer(batch: Array) -> NDArray[np.floating]:
        network.setInput(batch)
        return np.array(network.forward())

    return infer


def held_out(image_ids: Sequence[str], seed: int) -> set[str]:
    """A seeded share of the distinct ids, at least one of two or more.

    The share depends on the set of ids and the seed alone, not on their order.
    """
    ordered = sorted(set(image_ids))
    order = np.random.default_rng(seed).permutation(len(ordered))
    count = min(len(ordered) - 1, max(1, round(len(ordered) * HOLDOUT_FRACTION))) if len(ordered) > 1 else 0
    return {ordered[int(i)] for i in order[:count]}


def tested_photos(photos: Sequence[Photo], seed: int) -> list[Photo]:
    """The upright photos held out at this seed, and every one needing a turn."""
    wanted = held_out([photo.image_id for photo in photos if photo.turn == 0], seed)
    return [photo for photo in photos if photo.turn != 0 or photo.image_id in wanted]


def thumbnail(image: bytes) -> bytes:
    """The picture as Immich makes a thumbnail by default, a WebP with a short edge of 250 pixels."""
    picture = decode_rgb(image)
    scale = min(1.0, THUMBNAIL_EDGE / min(picture.size))
    small = picture.resize(
        (max(1, round(picture.width * scale)), max(1, round(picture.height * scale))), Image.Resampling.LANCZOS
    )
    buffer = io.BytesIO()
    small.save(buffer, format="WEBP", quality=THUMBNAIL_QUALITY)
    return buffer.getvalue()


def claim_run(folder: Path, settings: dict[str, str]) -> None:
    """Record what a run holds, or refuse one that holds something else, so no run mixes two models."""
    record = folder / "run.json"
    text = json.dumps(settings, sort_keys=True) + "\n"
    if not record.is_file():
        replace_file(record, lambda path: path.write_text(text, encoding="utf-8"))
    elif record.read_text(encoding="utf-8") != text:
        raise RunEndedError(f"the run {folder.name} holds another model or setting. Give this one another --run")


def answer_photos(
    photos: Sequence[Photo],
    fetch: Callable[[Photo], bytes],
    answer: Callable[[Image.Image], Array],
    path_of: Callable[[str], Path],
    workers: int,
) -> dict[str, int]:
    """Answer each photo that has no file yet, turned 0, 90, 180, and 270 degrees, and return the skips by reason.

    A photo that fails on its own is skipped, and a failure of the host or the model ends the run.
    """

    def work(photo: Photo) -> None:
        content = fetch(photo)
        try:
            image = decode_rgb(content)
        except (OSError, ValueError, Image.DecompressionBombError) as error:
            raise AssetSkippedError("undecodable photo") from error
        answers = np.stack([answer(view) for view in turned(image)])
        replace_file(path_of(photo.image_id), lambda path: save_array(path, answers))

    waiting = [photo for photo in photos if not path_of(photo.image_id).is_file()]
    skipped: Counter[str] = Counter()
    pool = ThreadPoolExecutor(workers)
    try:
        futures = [pool.submit(work, photo) for photo in waiting]
        for done, future in enumerate(as_completed(futures), start=1):
            try:
                future.result()
            except AssetSkippedError as skip:
                skipped[skip.reason] += 1
            if done % PROGRESS_EVERY == 0 or done == len(waiting):
                print(f"{done}/{len(waiting)} photos", file=sys.stderr)
    finally:
        pool.shutdown(cancel_futures=True)
    return dict(skipped)


def load_answers(photos: Sequence[Photo], runs: Path, names: Sequence[str]) -> tuple[list[Photo], dict[str, Answers]]:
    """The photos every named run answered, in one order, and each run's answers for them."""
    shared = list(photos)
    for name in names:
        shared = [photo for photo in shared if embedding_path(runs, name, photo.image_id).is_file()]
    if not shared:
        raise RunEndedError("no photo is answered by every run named")
    answers: dict[str, Answers] = {}
    for name in names:
        _, turns = load_turns(shared, partial(embedding_path, runs, name))
        if turns.shape[1:] != (4, 4):
            raise RunEndedError(f"the run {name} does not hold four answers of four turns")
        answers[name] = turns.astype(np.float64)
    return shared, answers


def views(answers: Answers, turn: int) -> Answers:
    """The answers for the same photos had each been stored turned clockwise by `turn` quarter turns."""
    return answers[:, [(turn + r) % 4 for r in range(4)], :]


def turn_probabilities(probabilities: Answers) -> Answers:
    """P(turn needed) for each photo, from the answers for its four turned images, shape (n, 4, 4).

    Entry [i, r, c] is the probability that turn `c` makes photo i, turned clockwise by `r` quarter turns, upright.
    If the photo needs turn `k`, the image turned by `r` needs `(k - r) mod 4`.
    So `k` scores the sum over `r` of the log of that entry.
    The entry is floored at LOG_FLOOR, so a zero never gives minus infinity.
    A softmax over the four scores gives P(k).
    """
    if probabilities.ndim != 3 or probabilities.shape[1:] != (4, 4):
        raise ValueError("the answers must have shape (n, 4, 4)")
    logs = np.log(np.maximum(probabilities, LOG_FLOOR))
    needed = (np.arange(4)[None, :] - np.arange(4)[:, None]) % 4
    scores = np.stack([logs[:, r, :][:, needed[r]] for r in range(4)]).sum(axis=0)
    exponents = np.exp(scores - scores.max(axis=1, keepdims=True))
    return exponents / exponents.sum(axis=1, keepdims=True)


def one_look(answers: Answers) -> Turns:
    """The turn chosen from the picture as it is stored."""
    return answers[:, 0].argmax(axis=1)


def four_looks(answers: Answers) -> Turns:
    """The turn chosen from all four quarter turns compared."""
    return turn_probabilities(answers).argmax(axis=1)


def first_pass(first: Answers, then: Turns, threshold: float) -> Turns:
    """The second method's answer for each photo the first one doubts is upright, and no turn for the rest."""
    return np.where(first[:, 0, 0] < threshold, then, 0)


def agreement(left: Turns, right: Turns) -> Turns:
    """The answer both methods give, or `REVIEW` where they differ."""
    return np.where(left == right, left, REVIEW)


@dataclass(frozen=True)
class Method:
    """One way to answer a photo. `decide` takes each run's answers, and `cost` says what a photo costs."""

    name: str
    cost: str
    decide: Callable[[dict[str, Answers]], Turns]


def single_methods(name: str) -> list[Method]:
    return [
        Method(f"{name}, one look", "1", lambda runs: one_look(runs[name])),
        Method(f"{name}, four looks", "4", lambda runs: four_looks(runs[name])),
    ]


def behind(first: str, method: Method, threshold: float) -> Method:
    """The first run picks the photos, and the method answers each picked one."""
    return Method(
        f"{first} first, then {method.name}",
        f"{method.cost} on a candidate",
        lambda runs: first_pass(runs[first], method.decide(runs), threshold),
    )


def pair_methods(left: str, right: str) -> list[Method]:
    """Two runs compared, by one look and by four."""
    looks = (("one look", 2, one_look), ("four looks", 8, four_looks))
    methods: list[Method] = []
    for label, count, look in looks:

        def agreed(runs: dict[str, Answers], look: Callable[[Answers], Turns] = look) -> Turns:
            return agreement(look(runs[left]), look(runs[right]))

        methods.append(Method(f"{left} and {right}, {label}", str(count), agreed))
    return methods


@dataclass(frozen=True)
class Sample:
    """The tested photos in one order, split into the held-out upright rows and the ones needing a turn."""

    upright: NDArray[np.bool_]
    needed: Turns

    @classmethod
    def of(cls, photos: Sequence[Photo]) -> Sample:
        needed = np.array([photo.turn // 90 for photo in photos], dtype=np.int64)
        return cls(needed == 0, needed)


def share(mask: NDArray[np.bool_]) -> str:
    return percent(float(mask.mean())) if mask.size else "none"


def method_row(method: Method, runs: dict[str, Answers], sample: Sample) -> str:
    """What a method does to upright photos, to copies of them turned on purpose, and to photos needing a turn."""
    rows = {name: answers[sample.upright] for name, answers in runs.items()}
    level = method.decide(rows)
    copies = [method.decide({name: views(answers, t) for name, answers in rows.items()}) for t in (1, 2, 3)]
    right = np.concatenate([decided == 4 - t for t, decided in enumerate(copies, start=1)])
    turned = method.decide({name: answers[~sample.upright] for name, answers in runs.items()})
    needed = sample.needed[~sample.upright]
    cells = [
        share(level > 0),
        share(level == REVIEW),
        share(right),
        share(np.concatenate(copies) == REVIEW),
        share(turned == needed),
        share((turned > 0) & (turned != needed)),
        share(turned == REVIEW),
    ]
    return f"| {method.name} | {method.cost} | " + " | ".join(cells) + " |"


def classifier_row(name: str, answers: Answers, sample: Sample, threshold: float) -> str:
    """How often a model is right on each group, and how many photos it makes candidates at the threshold."""
    level = answers[sample.upright]
    wrong = answers[~sample.upright]
    needed = sample.needed[~sample.upright]
    chosen = np.concatenate([four_looks(views(level, t)) == (4 - t) % 4 for t in range(4)])
    cells = [
        share(level.reshape(-1, 4).argmax(axis=1) == np.tile(NEEDED_FROM_APPLIED, len(level))),
        share(chosen),
        share(level[:, 1:, 0].reshape(-1) < threshold),
        share(level[:, 0, 0] < threshold),
        share(wrong[:, 0, 0] < threshold),
        share(four_looks(wrong) == needed),
    ]
    return f"| {name} | " + " | ".join(cells) + " |"


def matched_row(name: str, answers: Answers, sample: Sample, allowed: float) -> str:
    """The turned photos caught at the threshold that makes this share of upright photos candidates."""
    level = answers[sample.upright]
    cut = float(np.quantile(level[:, 0, 0], allowed, method="lower"))
    return (
        f"| {name} | {percent(allowed)} | {cut:.4f} | {share(level[:, 1:, 0].reshape(-1) < cut)} "
        f"| {share(answers[~sample.upright][:, 0, 0] < cut)} |"
    )


def confidence(answers: Answers) -> Answers:
    """How much likelier one look finds its turn than upright."""
    return answers[:, 0].max(axis=1) - answers[:, 0, 0]


def confident_row(name: str, answers: Answers, sample: Sample, allowed: float) -> str:
    """One look that proposes a turn only above the confidence that gives at most this share of upright photos one."""
    level, turned = answers[sample.upright], answers[~sample.upright]
    cut = float(np.sort(confidence(level))[::-1][int(allowed * len(level))])
    copies = [(views(level, t), 4 - t) for t in (1, 2, 3)]
    right = [(one_look(copy) == needed) & (confidence(copy) > cut) for copy, needed in copies]
    found = (one_look(turned) == sample.needed[~sample.upright]) & (confidence(turned) > cut)
    return (
        f"| {name} | {cut:.4f} | {share(confidence(level) > cut)} | {share(np.concatenate(right))} | {share(found)} |"
    )


def render(
    runs: dict[str, Answers],
    sample: Sample,
    first: str | None = None,
    pairs: Sequence[tuple[str, str]] = (),
    threshold: float = CANDIDATE_THRESHOLD,
) -> str:
    """The Markdown report."""
    upright, turned = int(sample.upright.sum()), int((~sample.upright).sum())
    out = ["# Rotation Model Report", ""]
    out.append(f"Photos: {upright} upright, held out, and {turned} recorded as needing a turn.")
    out += ["", f"## Classifier Measures at {threshold:.2f}", ""]
    out.append(
        "| run | four-class accuracy | right turn chosen | turned copies made candidates "
        "| upright made candidates | needing a turn, made candidates | needing a turn, given the recorded turn |"
    )
    out.append("| --- | --- | --- | --- | --- | --- | --- |")
    out += [classifier_row(name, answers, sample, threshold) for name, answers in runs.items()]
    out += ["", "## Turned Photos Caught at One Share of Upright Candidates", ""]
    out.append("| run | upright made candidates | P(upright) below | turned copies caught | needing a turn, caught |")
    out.append("| --- | --- | --- | --- | --- |")
    out += [matched_row(name, answers, sample, cut) for cut in UPRIGHT_SHARES for name, answers in runs.items()]
    out += ["", "## One Look Above a Confidence Threshold", ""]
    out.append("Each threshold is chosen and scored on the same photos, which flatters it.")
    out.append("")
    out.append(
        "| run | confidence above | upright, turn proposed "
        "| turned copies, right turn | needing a turn, recorded turn |"
    )
    out.append("| --- | --- | --- | --- | --- |")
    out += [confident_row(name, answers, sample, cut) for cut in PROPOSED_SHARES for name, answers in runs.items()]
    methods = [method for name in runs for method in single_methods(name)]
    methods += [method for left, right in pairs for method in pair_methods(left, right)]
    if first is not None:
        methods += [behind(first, method, threshold) for method in methods]
    out += ["", "## Methods", ""]
    out.append(
        "| method | model runs per photo | upright, turn proposed | upright, review "
        "| turned copies, right turn | turned copies, review "
        "| needing a turn, recorded turn | needing a turn, another turn | needing a turn, review |"
    )
    out.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    out += [method_row(method, runs, sample) for method in methods]
    return "\n".join(out) + "\n"


def named_photos(lines: Iterable[str], photos: Sequence[Photo]) -> set[str]:
    """The listed photos a training manifest names, by Open Images ID or by Flickr photo ID.

    One Flickr photo can sit in several datasets, so its Flickr ID finds it where another dataset names it.
    A manifest gives the photo's page, or its image file, whose name opens with the same ID.
    A row can also name the photo it `replaces`, which trained the weights that the released model started from.
    A row the manifest marks as not used in training counts only for the photo it replaces.
    """
    listed = {photo.image_id for photo in photos}
    flickr = {found[1]: photo.image_id for photo in photos if (found := FLICKR_ID.search(photo.source))}
    named: set[str] = set()
    for line in lines:
        try:
            row: dict[str, Any] = json.loads(line)
            replaced = (row.get("replaces") or "").rpartition(":")[2]
            if replaced in listed:
                named.add(replaced)
            if not row.get("used_in_training", True):
                continue
            locator: dict[str, Any] = row.get("locator") or {}
            attribution: dict[str, Any] = row.get("attribution") or {}
            image_id = locator.get("openimages_id")
            source = attribution.get("source_url") or ""
        except (ValueError, AttributeError) as error:
            raise RunEndedError(f"the manifest holds a line that is not a row: {error}") from error
        if image_id in listed:
            named.add(image_id)
        if (found := FLICKR_ID.search(source)) and found[1] in flickr:
            named.add(flickr[found[1]])
    return named


def runs_dir(args: argparse.Namespace) -> Path:
    folder: Path = args.cache_dir / "predictions"
    return folder


def run_predict(args: argparse.Namespace) -> None:
    kind = KINDS[args.kind]
    photos = tested_photos(read_photos(args.photos), args.seed)[: args.limit]
    settings = {"kind": args.kind, "runtime": args.runtime, "sha256": check_listed(args.model, args.files)}
    infer = load_model(args.model, args.runtime, args.threads)
    claim_run(runs_dir(args) / args.run_name, settings | {"input": "thumbnail" if args.thumbnail else "photo"})

    def answer(image: Image.Image) -> Array:
        return needed_probabilities(infer(prepare(image, kind)), kind)

    workers = 1 if args.runtime == "opencv" else args.workers
    with httpx.Client(timeout=60.0, transport=httpx.HTTPTransport(retries=3)) as http:

        def fetch(photo: Photo) -> bytes:
            image = fetch_photo(http, photo, args.cache_dir / "photos")
            check_orientation(image)
            return thumbnail(image) if args.thumbnail else image

        def path_of(image_id: str) -> Path:
            return embedding_path(runs_dir(args), args.run_name, image_id)

        skipped = answer_photos(photos, fetch, answer, path_of, workers)
    reasons = ", ".join(f"{reason} {count}" for reason, count in sorted(skipped.items())) or "none"
    print(f"{len(photos)} photos listed, skipped: {reasons}")


def run_seen(args: argparse.Namespace) -> None:
    photos = tested_photos(read_photos(args.photos), args.seed)
    named: set[str] = set()
    for path in args.manifest:
        check_listed(path, args.files)
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8") as lines:
            named |= named_photos(lines, photos)
    text = "".join(f"{image_id}\n" for image_id in sorted(named))
    replace_file(args.out, lambda path: path.write_text(text, encoding="utf-8"))
    upright = sum(photo.turn == 0 for photo in photos if photo.image_id in named)
    print(f"{len(named)} of {len(photos)} tested photos are named: {upright} upright, {len(named) - upright} turned")


def run_report(args: argparse.Namespace) -> None:
    pairs: list[tuple[str, str]] = [(left, right) for left, right in args.pair]
    first: list[str] = [] if args.first is None else [args.first]
    names = list(dict.fromkeys([*first, *args.run_name, *itertools.chain.from_iterable(pairs)]))
    if not names:
        raise RunEndedError("name at least one run with --run")
    photos = tested_photos(read_photos(args.photos), args.seed)
    left_out: set[str] = set(args.exclude.read_text(encoding="utf-8").split()) if args.exclude else set()
    kept = [photo for photo in photos if photo.image_id not in left_out]
    shared, runs = load_answers(kept, runs_dir(args), names)
    sample = Sample.of(shared)
    if sample.upright.all() or not sample.upright.any():
        raise RunEndedError("the runs share no upright photo, or none needing a turn")
    report = render(runs, sample, args.first, pairs, args.threshold)
    if args.out:
        write_report(args.out, report)
    else:
        sys.stdout.write(report)


def median_milliseconds[Given, Made](work: Callable[[Given], Made], items: Sequence[Given]) -> tuple[float, list[Made]]:
    """The median time of the work on one item, and what it made of each."""
    taken: list[float] = []
    made: list[Made] = []
    for item in items:
        started = time.perf_counter()
        made.append(work(item))
        taken.append((time.perf_counter() - started) * 1000)
    return float(np.median(taken)), made


def run_time(args: argparse.Namespace) -> None:
    """Time decoding and resizing one photo, and one run of the model on it, each as the median over the photos."""
    kind = KINDS[args.kind]
    check_listed(args.model, args.files)
    photos = tested_photos(read_photos(args.photos), args.seed)[: args.limit]
    with httpx.Client(timeout=60.0, transport=httpx.HTTPTransport(retries=3)) as http:
        images = [fetch_photo(http, photo, args.cache_dir / "photos") for photo in photos]
    ready, batches = median_milliseconds(lambda image: prepare(decode_rgb(image), kind), images)
    print(f"{len(images)} photos, decode and resize: {ready:.1f} ms")
    for threads in args.threads:
        infer = load_model(args.model, args.runtime, threads)
        median_milliseconds(infer, batches[:WARM_UP])
        taken, _ = median_milliseconds(infer, batches)
        print(f"{args.runtime}, {threads} threads, one run: {taken:.1f} ms")


def share_of_one(text: str) -> float:
    value = float(text)
    if not 0 < value < 1:
        raise argparse.ArgumentTypeError("must be between 0 and 1")
    return value


def run_name(text: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", text):
        raise argparse.ArgumentTypeError("must be letters, digits, dots, dashes, and underscores")
    return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    listing = argparse.ArgumentParser(add_help=False)
    listing.add_argument("--photos", type=Path, required=True, help="the photo list, as JSON Lines")
    listing.add_argument("--seed", type=int, default=0, help="seed of the held-out split")
    cached = argparse.ArgumentParser(add_help=False, parents=[listing])
    cached.add_argument(
        "--cache-dir", type=Path, default=cache_dir("rotation-bench"), help="the cache (default %(default)s)"
    )
    named = argparse.ArgumentParser(add_help=False)
    named.add_argument("--run", dest="run_name", type=run_name, required=True, help="the name of the run to write")
    sourced = argparse.ArgumentParser(add_help=False)
    sourced.add_argument(
        "--files", type=Path, default=FILES, help="the table of known downloads, by SHA-256 (default %(default)s)"
    )
    model = argparse.ArgumentParser(add_help=False, parents=[sourced])
    model.add_argument("--kind", choices=KINDS, required=True, help="how the model takes a picture and answers")
    model.add_argument("--model", type=Path, required=True, help="the model file, an .onnx")
    model.add_argument("--runtime", choices=RUNTIMES, default=RUNTIMES[0], help="what runs it (default %(default)s)")

    predict = commands.add_parser("predict", parents=[cached, named, model], help="run a model on the photos")
    predict.add_argument("--threads", type=positive, default=DEFAULT_THREADS, help="threads for one model run")
    predict.add_argument("--workers", type=positive, default=DEFAULT_WORKERS, help="photos answered at once")
    predict.add_argument("--limit", type=positive, help="stop after this many of the tested photos")
    predict.add_argument("--thumbnail", action="store_true", help="shrink each photo to Immich's thumbnail first")
    predict.set_defaults(run=run_predict)

    seen = commands.add_parser("seen", parents=[listing, sourced], help="list the photos a training manifest names")
    seen.add_argument("manifest", type=Path, nargs="+", help="JSON Lines files, plain or .gz")
    seen.add_argument("--out", type=Path, required=True, help="write the photo ids here, one a line")
    seen.set_defaults(run=run_seen)

    report = commands.add_parser("report", parents=[cached], help="score the runs")
    report.add_argument(
        "--run", dest="run_name", type=run_name, action="append", default=[], help="a run to score; repeatable"
    )
    report.add_argument("--first", type=run_name, help="the run that picks the candidates the others confirm")
    report.add_argument(
        "--pair",
        type=run_name,
        nargs=2,
        action="append",
        default=[],
        metavar="RUN",
        help="two runs to compare with each other; repeatable",
    )
    report.add_argument("--exclude", type=Path, help="leave out the photo ids in this file, one a line")
    report.add_argument(
        "--threshold",
        type=share_of_one,
        default=CANDIDATE_THRESHOLD,
        help="the candidate threshold (default %(default)s)",
    )
    report.add_argument("--out", type=Path, help="write the Markdown report here, else print it")
    report.set_defaults(run=run_report)

    timing = commands.add_parser("time", parents=[cached, model], help="time a model on the CPU")
    timing.add_argument("--threads", type=positive, nargs="+", default=[1, 4], help="thread counts to time")
    timing.add_argument("--limit", type=positive, default=100, help="photos to time (default %(default)s)")
    timing.set_defaults(run=run_time)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        args.run(args)
    except (RunEndedError, ScanEndedError, OSError) as error:
        print(f"rotation_bench: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(interrupt.run_interruptible(main, "rotation_bench"))
