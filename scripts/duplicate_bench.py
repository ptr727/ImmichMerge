"""Score how well each method finds copies of one photo, from a labeled list of asset pairs, read-only.

Run it as `uv run python scripts/duplicate_bench.py --help`, then with the environment below set.
It reads Immich's database and previews. It writes nothing to Immich and calls no machine-learning service.

Environment, read as the tool itself reads it:
  IMMICH_URL, IMMICH_API_KEY (or IMMICH_API_KEY_FILE), DATABASE_URL (or DATABASE_URL_FILE).

`--pairs` is a JSON Lines file, one pair per line:
  {"first": "<asset id>", "second": "<asset id>", "category": "<category>"}
The category is one of identical, resized, graded, cropped, rotated, unaligned, or control.
A control pair is two different photos, and an unaligned one is a copy the alignment engine could not measure.
One mislabeled control sets every cutoff, so `--scores` writes each pair's scores for finding it.

A stored CLIP vector is read only for the key owner's image on the timeline that has one and has no Immich edit.
An archived, hidden, locked, or trashed asset is left out, and so is a video, a live photo, a GIF, or an SVG.
An image with no recorded dimensions is left out too. A pair holding a left out asset is not scored.

The `alignment` engine of `immich_merge.duplicate_engines` is scored in a second pass over the pairs.
It fetches each pair's previews again, so no more than two pictures are held at once.
A pair that pass cannot fetch is left out of every method.
Pairs that alignment itself labeled, as the set measured on 2026-12-22 was, cannot test it.

`--model` adds a copy detection model, run through OpenVINO, which the project does not depend on:
  uv run --with openvino python scripts/duplicate_bench.py --pairs pairs.jsonl --model sscd=model.onnx

The Markdown report holds rates and cutoffs only, so it can be pasted into docs.
The `--scores` file holds asset ids, so keep it outside the repository. Errors on stderr may name a URL.
"""

import argparse
import csv
import importlib
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np
from clip_spike import PROGRESS_EVERY, READ_CHUNK, RunEndedError, percent, write_report
from numpy.typing import NDArray
from PIL import Image
from tier2_corpus import replace_file

from immich_merge import interrupt
from immich_merge.clip_detector import cosine_rows, normalize_rows
from immich_merge.clip_scan import SKIP_RUN_LIMIT
from immich_merge.config import load_environment
from immich_merge.duplicate_engines import (
    CATEGORIES,
    CATEGORY_ENGINE,
    CONTROL,
    ENGINES,
    TURN_VIEWS,
    color_difference,
    color_square,
    correlation,
)
from immich_merge.immich_client import ImmichClient, ImmichError, check_uuid
from immich_merge.media import CLOCKWISE, decode_rgb
from immich_merge.orientation import COMPARE_EDGE, gray_square
from immich_merge.postgres_source import SmartSearchReads

UNGRADED = ("identical", "resized", "rotated")
"""The copies that keep their colors, which is what a graded copy's color difference is set against."""
VERIFIED_METHODS = ("hash", "signature", "mean")
ENGINE_METHODS = (CATEGORY_ENGINE,)
"""The duplicate engines scored beside the pixel methods, which `score_engines` adds to each pair."""
FLOORS = (0.70, 0.80, 0.85, 0.90, 0.95)
FEW_PAIRS = 30
FEW_CONTROLS = 100
FEW_MARK = "(few)"
SIDE = COMPARE_EDGE
HASH_EDGE = 8
DCT_NOISE = 1e-6
"""A flat image has no frequency content, and without this its hash bits would follow float noise."""
NOT_READ = "no stored CLIP row, or left out of the read"
MODEL_NAMES = ("sscd", "dinov2")
MODEL_SUFFIXES = (".xml", ".onnx")
SSCD_EDGE = 288
DINO_RESIZE = 256
DINO_CROP = 224
MEAN = (0.485, 0.456, 0.406)
STD = (0.229, 0.224, 0.225)

Array = NDArray[np.float32]
Infer = Callable[[Array], NDArray[np.floating]]
"""A model: one NCHW batch of one image in, its first output out."""
Encoder = Callable[[Image.Image], Array]
"""One image in, its unit vector out."""


class InputError(ValueError):
    """What the run was given cannot be used."""


@dataclass(frozen=True)
class Pair:
    first: str
    second: str
    category: str


@dataclass(frozen=True)
class Features:
    """What is kept of one asset once its image is dropped. Index `r` of each array is `r` clockwise quarter turns."""

    hashes: NDArray[np.bool_]
    signatures: Array
    colors: Array
    models: dict[str, Array]
    clip: Array


@dataclass(frozen=True)
class PairScores:
    """One pair's scores by method, where higher is more alike, and its color difference from 0 to 1."""

    pair: Pair
    scores: dict[str, float]
    color: float


@dataclass(frozen=True)
class Catch:
    """A method's cutoff, None where no control was left, and the share of each category it catches.

    `few_controls` says the cutoff rests on fewer than `FEW_CONTROLS` controls.
    """

    cutoff: float | None
    shares: dict[str, float | None]
    few_controls: bool


def parse_pair(line: str) -> Pair:
    """One line of the pair file, or an `InputError` naming what is wrong with it."""
    try:
        held = json.loads(line)
    except (ValueError, RecursionError) as error:
        raise InputError("it is not JSON") from error
    if not isinstance(held, dict):
        raise InputError("it is not an object")
    fields = {"first", "second", "category"}
    if missing := sorted(fields - set(held)):
        raise InputError(f"the field {missing[0]} is missing")
    if set(held) - fields:
        raise InputError("it holds an unknown field")
    if held["category"] not in CATEGORIES:
        raise InputError(f"the category is not one of {', '.join(CATEGORIES)}")
    try:
        first, second = check_uuid(held["first"], "an id"), check_uuid(held["second"], "an id")
    except ValueError as error:
        raise InputError(str(error)) from error
    if first == second:
        raise InputError("the pair is one asset with itself")
    return Pair(first, second, held["category"])


def load_pairs(path: Path) -> list[Pair]:
    """The pairs of the file. A line of only whitespace is passed over."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise InputError(f"The pair file cannot be read: {error}") from error
    pairs: list[Pair] = []
    seen: set[frozenset[str]] = set()
    for number, line in enumerate(text.split("\n"), start=1):
        if not line.strip():
            continue
        try:
            pair = parse_pair(line)
            key = frozenset((pair.first, pair.second))
            if key in seen:
                raise InputError("the pair is listed twice")
        except InputError as error:
            raise InputError(f"Line {number} of the pair file: {error}") from error
        seen.add(key)
        pairs.append(pair)
    if not any(pair.category == CONTROL for pair in pairs):
        raise InputError("The pair file has no control pair, so there is no cutoff to set")
    return pairs


def perceptual_hash(signature: Array) -> NDArray[np.bool_]:
    """The bits of the low 8x8 DCT block against their median, the DC term left out of both."""
    index = np.arange(SIDE)
    basis = np.cos(np.pi * np.outer(np.arange(HASH_EDGE), 2 * index + 1) / (2 * SIDE))
    block = (basis @ signature.astype(np.float64) @ basis.T).ravel()[1:]
    block[np.abs(block) < DCT_NOISE] = 0.0
    return block > np.median(block)


def hash_similarity(first: NDArray[np.bool_], second: NDArray[np.bool_]) -> float:
    return float(1.0 - np.mean(first != second))


def turned(image: Image.Image) -> list[Image.Image]:
    return [image, *(image.transpose(CLOCKWISE[degrees]) for degrees in (90, 180, 270))]


def normalized_batch(image: Image.Image, mean: Sequence[float] = MEAN, std: Sequence[float] = STD) -> Array:
    """The picture as a batch of one in channel, row, and column order, normalized for each channel."""
    pixels = np.asarray(image, dtype=np.float32) / 255.0
    pixels = (pixels - np.array(mean, dtype=np.float32)) / np.array(std, dtype=np.float32)
    return pixels.transpose(2, 0, 1)[np.newaxis].astype(np.float32)


def preprocess_sscd(image: Image.Image) -> Array:
    return normalized_batch(image.convert("RGB").resize((SSCD_EDGE, SSCD_EDGE), Image.Resampling.BILINEAR))


def preprocess_dinov2(image: Image.Image) -> Array:
    width, height = image.size
    short = min(width, height)
    size = (DINO_RESIZE * width // short, DINO_RESIZE * height // short)
    resized = image.convert("RGB").resize(size, Image.Resampling.BICUBIC)
    left, top = round((size[0] - DINO_CROP) / 2), round((size[1] - DINO_CROP) / 2)
    return normalized_batch(resized.crop((left, top, left + DINO_CROP, top + DINO_CROP)))


PREPROCESS: dict[str, Callable[[Image.Image], Array]] = {"sscd": preprocess_sscd, "dinov2": preprocess_dinov2}


def make_encoder(name: str, infer: Infer) -> Encoder:
    """The model behind `infer` as an encoder of one image.

    An output that is not one vector is refused.
    A token sequence flattened into one vector would score without error and measure something else.
    """

    def encode(image: Image.Image) -> Array:
        output = np.asarray(infer(PREPROCESS[name](image)))
        if output.ndim != 2 or output.shape[0] != 1:
            raise RunEndedError(f"The first output of the {name} model is not one vector per image")
        return normalize_rows(output)[0]

    return encode


def compile_openvino(openvino, path: Path, options: Mapping[str, object] | None = None) -> Infer:
    """Compile a model for the CPU. Each call makes its own request, so threads can share the model."""
    core = openvino.Core()
    compiled = core.compile_model(core.read_model(str(path)), "CPU", dict(options or {}))
    return lambda batch: np.array(compiled.create_infer_request().infer([batch])[0])


def load_model(path: Path) -> Infer:
    """Compile a model for the CPU. OpenVINO is loaded here, since the project does not depend on it."""
    try:
        openvino = importlib.import_module("openvino")
    except ImportError as error:
        raise InputError(
            "--model needs OpenVINO. Run it as `uv run --with openvino python scripts/duplicate_bench.py`"
        ) from error
    if not path.is_file():
        raise InputError(f"There is no model file at {path}")
    try:
        run = compile_openvino(openvino, path)
    except RuntimeError as error:
        raise InputError(f"OpenVINO cannot load {path}: {error}") from error

    def infer(batch: Array) -> NDArray[np.floating]:
        try:
            return run(batch)
        except RuntimeError as error:
            raise RunEndedError(f"OpenVINO failed on {path}: {error}") from error

    return infer


def extract(image: Image.Image, clip: Array, encoders: Mapping[str, Encoder]) -> Features:
    """One asset's features at each turn. A negative count of `rot90` turns clockwise."""
    gray = gray_square(image)
    color = color_square(image)
    signatures = np.stack([np.rot90(gray, -r) for r in range(4)])
    colors = np.stack([np.rot90(color, -r) for r in range(4)])
    images = turned(image) if encoders else []
    return Features(
        hashes=np.stack([perceptual_hash(signature) for signature in signatures]),
        signatures=signatures,
        colors=colors,
        models={name: np.stack([encode(view) for view in images]) for name, encode in encoders.items()},
        clip=clip,
    )


def score_pair(pair: Pair, first: Features, second: Features) -> PairScores:
    """Every method's score, each the best over the turns of either image against the other as it is.

    A hash and a model answer a turned image a little differently, so turning one side alone would score by pair order.
    """
    hashes = [hash_similarity(first.hashes[a], second.hashes[b]) for a, b in TURN_VIEWS]
    signatures = [correlation(first.signatures[a], second.signatures[b]) for a, b in TURN_VIEWS]
    scores = {
        "clip": float(cosine_rows(first.clip[np.newaxis], second.clip[np.newaxis])[0]),
        "hash": max(hashes),
        "signature": max(signatures),
        "mean": max((h + s) / 2 for h, s in zip(hashes, signatures, strict=True)),
    }
    ours, theirs = (list(turns) for turns in zip(*TURN_VIEWS, strict=True))
    for name, vectors in first.models.items():
        scores[name] = float(cosine_rows(vectors[ours], second.models[name][theirs]).max())
    a, b = TURN_VIEWS[int(np.argmax(signatures))]
    return PairScores(pair, scores, color_difference(first.colors[a], second.colors[b]))


def collect(
    ids: Sequence[str],
    stored_of: Callable[[Sequence[str]], dict[str, Array]],
    fetch: Callable[[str], bytes],
    encoders: Mapping[str, Encoder],
    progress: Callable[[int, int], None] = lambda _done, _total: None,
) -> tuple[dict[str, Features], dict[str, int]]:
    """Each usable asset's features, and how many were skipped for each reason.

    An asset is skipped where the stored vectors hold none for it, on a 4xx or 5xx from Immich,
    or on an undecodable preview.
    Ten failed previews in a row end the run with `RunEndedError`, and so does a failure of Immich with no HTTP status.
    An asset with no stored vector says nothing about a failing service, so it neither adds to that count nor resets it.
    """
    stored: dict[str, Array] = {}
    for start in range(0, len(ids), READ_CHUNK):
        stored.update(stored_of(ids[start : start + READ_CHUNK]))
    features: dict[str, Features] = {}
    skipped: dict[str, int] = {}
    in_a_row = 0
    for done, asset_id in enumerate(ids, start=1):
        reason: str | None = None
        if asset_id not in stored:
            skipped[NOT_READ] = skipped.get(NOT_READ, 0) + 1
            progress(done, len(ids))
            continue
        try:
            features[asset_id] = extract(decode_rgb(fetch(asset_id)), stored[asset_id], encoders)
        except ImmichError as error:
            if error.status is None:
                raise RunEndedError(f"Immich failed: {error}") from error
            reason = "immich refused the preview"
        except OSError, ValueError, Image.DecompressionBombError:
            reason = "undecodable preview"
        if reason is None:
            in_a_row = 0
        else:
            skipped[reason] = skipped.get(reason, 0) + 1
            in_a_row += 1
            if in_a_row >= SKIP_RUN_LIMIT:
                raise RunEndedError(f"{SKIP_RUN_LIMIT} previews in a row failed, so the run ends")
        progress(done, len(ids))
    return features, skipped


def score_engines(rows: Sequence[PairScores], fetch: Callable[[str], bytes]) -> tuple[list[PairScores], dict[str, int]]:
    """Each pair with the engines' scores added, and how many were left out for each reason.

    The two ids are compared in order, as the app compares them, whatever order the file lists them in.
    It ends the run as `collect` does.
    """
    scored: list[PairScores] = []
    skipped: dict[str, int] = {}
    in_a_row = 0
    for row in rows:
        try:
            first, second = (decode_rgb(fetch(asset_id)) for asset_id in sorted((row.pair.first, row.pair.second)))
        except ImmichError as error:
            if error.status is None:
                raise RunEndedError(f"Immich failed: {error}") from error
            reason = "immich refused the preview"
        except OSError, ValueError, Image.DecompressionBombError:
            reason = "undecodable preview"
        else:
            found = {name: ENGINES[name].compare(first, second).score for name in ENGINE_METHODS}
            scored.append(replace(row, scores={**row.scores, **found}))
            in_a_row = 0
            continue
        skipped[reason] = skipped.get(reason, 0) + 1
        in_a_row += 1
        if in_a_row >= SKIP_RUN_LIMIT:
            raise RunEndedError(f"{SKIP_RUN_LIMIT} pairs in a row failed, so the run ends")
    return scored, skipped


def catch(rows: Sequence[PairScores], method: str, floor: float | None = None) -> Catch:
    """The cutoff is the highest score of a control at or above the CLIP floor, and a pair is caught strictly above it.

    A pair under the floor counts as missed in its category's share.
    """

    def considered(row: PairScores) -> bool:
        return floor is None or row.scores["clip"] >= floor

    controls = [row.scores[method] for row in rows if row.pair.category == CONTROL and considered(row)]
    cutoff = max(controls) if controls else None
    return Catch(
        cutoff,
        shares_of(rows, lambda row: considered(row) and (cutoff is None or row.scores[method] > cutoff)),
        len(controls) < FEW_CONTROLS,
    )


def shares_of(rows: Sequence[PairScores], holds: Callable[[PairScores], bool]) -> dict[str, float | None]:
    """The share of each category's pairs that `holds`, None for a category with no pair."""
    out: dict[str, float | None] = {}
    for category in CATEGORIES:
        members = [row for row in rows if row.pair.category == category]
        out[category] = sum(holds(row) for row in members) / len(members) if members else None
    return out


def graded_above_ungraded(rows: Sequence[PairScores]) -> float | None:
    """The share of graded pairs whose color difference is above the 95th percentile of the ungraded copies'."""
    ungraded = [row.color for row in rows if row.pair.category in UNGRADED]
    graded = [row.color for row in rows if row.pair.category == "graded"]
    if not ungraded or not graded:
        return None
    limit = float(np.percentile(ungraded, 95))
    return sum(color > limit for color in graded) / len(graded)


def _share(value: float | None) -> str:
    return "n/a" if value is None else percent(value)


def _table(headings: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    lines = [headings, ["---"] * len(headings), *rows]
    return [f"| {' | '.join(line)} |" for line in lines] + [""]


def _catch_cells(result: Catch, *, mark_few: bool = False) -> list[str]:
    cutoff = "none" if result.cutoff is None else f"{result.cutoff:.4f}"
    if mark_few and result.few_controls:
        cutoff = f"{cutoff} {FEW_MARK}"
    return [cutoff, *(_share(result.shares[category]) for category in CATEGORIES)]


def render(rows: Sequence[PairScores], models: Sequence[str] = (), engines: Sequence[str] = ()) -> str:
    """The Markdown report. It holds rates and cutoffs only, with no count and nothing naming an asset or a file."""
    out = ["# Duplicate photo benchmark report", ""]
    out += [
        "A pair is caught where its score is strictly above the cutoff, the highest score any control pair reaches.",
        "",
    ]
    for category in CATEGORIES:
        members = sum(row.pair.category == category for row in rows)
        if category == CONTROL and members < FEW_CONTROLS:
            out += ["Every cutoff rests on few control pairs.", ""]
        elif category != CONTROL and 0 < members < FEW_PAIRS:
            out += [f"The `{category}` rates rest on few pairs.", ""]

    out += ["## CLIP Alone", ""]
    out += _table(["method", "cutoff", *CATEGORIES], [["clip", *_catch_cells(catch(rows, "clip"))]])
    out += ["## Verified Methods", ""]
    out += ["A pair under the CLIP floor counts as missed, and only controls at or above it set the cutoff.", ""]
    verified = [
        (method, floor, catch(rows, method, floor))
        for method in (*VERIFIED_METHODS, *engines)
        for floor in (None, *FLOORS)
    ]
    out += _table(
        ["method", "CLIP floor", "cutoff", *CATEGORIES],
        [
            [method, "none" if floor is None else f"{floor:.2f}", *_catch_cells(result, mark_few=True)]
            for method, floor, result in verified
        ],
    )
    if any(result.few_controls for _, _, result in verified):
        out += [f"`{FEW_MARK}`: the cutoff rests on few control pairs, so the share may be optimistic.", ""]
    if models:
        out += ["## Models", ""]
        out += _table(["method", "cutoff", *CATEGORIES], [[name, *_catch_cells(catch(rows, name))] for name in models])

    out += ["## At or Above Each CLIP Floor", "", "This is what candidate search can reach at all.", ""]
    reach: list[list[str]] = []
    for floor in FLOORS:
        shares = shares_of(rows, lambda row, floor=floor: row.scores["clip"] >= floor)
        reach.append([f"{floor:.2f}", *(_share(shares[category]) for category in CATEGORIES)])
    out += _table(["CLIP floor", *CATEGORIES], reach)

    out += ["## Color Difference", "", "The mean absolute RGB difference at the best turn, from 0 to 1.", ""]
    colors: list[list[str]] = []
    for category in CATEGORIES:
        values = [row.color for row in rows if row.pair.category == category]
        if values:
            colors.append([category, *(f"{value:.4f}" for value in np.percentile(values, [10, 50, 90]))])
        else:
            colors.append([category, "n/a", "n/a", "n/a"])
    out += _table(["category", "10th percentile", "median", "90th percentile"], colors)
    out.append(
        f"Share of graded pairs above the 95th percentile of the {', '.join(UNGRADED)} pairs together: "
        f"{_share(graded_above_ungraded(rows))}"
    )
    return "\n".join(out) + "\n"


def write_scores(path: Path, rows: Sequence[PairScores], methods: Sequence[str]) -> None:
    """A CSV of every pair's scores with its ids."""

    def write(target: Path) -> None:
        with target.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["first", "second", "category", *methods, "color_difference"])
            for row in rows:
                scores = [f"{row.scores[method]:.6f}" for method in methods]
                writer.writerow([row.pair.first, row.pair.second, row.pair.category, *scores, f"{row.color:.6f}"])

    replace_file(path, write)


def model_argument(value: str) -> tuple[str, Path]:
    name, separator, path = value.partition("=")
    if not separator or name not in MODEL_NAMES or Path(path).suffix not in MODEL_SUFFIXES:
        raise argparse.ArgumentTypeError(
            f"expected NAME=PATH, NAME one of {', '.join(MODEL_NAMES)}, PATH ending {' or '.join(MODEL_SUFFIXES)}"
        )
    return name, Path(path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--pairs", type=Path, required=True, help="the labeled pairs, as JSON Lines")
    parser.add_argument(
        "--model",
        type=model_argument,
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="also score a model, sscd or dinov2, from an OpenVINO .xml or an .onnx file; repeatable",
    )
    parser.add_argument("--out", type=Path, help="write the Markdown report here, else print it")
    parser.add_argument(
        "--scores",
        type=Path,
        help="write every pair's scores here as CSV; the file holds asset ids, so keep it outside the repository",
    )
    return parser


def run(args: argparse.Namespace) -> int:
    try:
        pairs = load_pairs(args.pairs)
        models: list[str] = [name for name, _ in args.model]
        if len(set(models)) != len(models):
            raise InputError("A model name is given twice")
        encoders = {name: make_encoder(name, load_model(path)) for name, path in args.model}
    except InputError as error:
        print(str(error), file=sys.stderr)
        return 2
    env = load_environment()
    missing = [
        name
        for name, value in (
            ("IMMICH_URL", env.immich_url),
            ("IMMICH_API_KEY", env.api_key),
            ("DATABASE_URL", env.database_url),
        )
        if not value
    ]
    if missing:
        print(f"Set {', '.join(missing)} first", file=sys.stderr)
        return 2
    assert env.immich_url and env.api_key and env.database_url
    user = ImmichClient(env.immich_url, env.api_key)
    try:
        try:
            owner = str(user.my_user()["id"])
        except ImmichError as error:
            print(f"Immich refused a read: {error}", file=sys.stderr)
            return 1
        reads = SmartSearchReads(env.database_url, owner)

        def stored_of(chunk: Sequence[str]) -> dict[str, Array]:
            read = reads.read(chunk)
            return dict(zip(read.ids, read.matrix, strict=True))

        def progress(done: int, total: int) -> None:
            if done % PROGRESS_EVERY == 0:
                print(f"{done}/{total} assets", file=sys.stderr)

        ids = list(dict.fromkeys(asset_id for pair in pairs for asset_id in (pair.first, pair.second)))

        def fetch(asset_id: str) -> bytes:
            return user.asset_image(asset_id, "preview", edited=True).content

        try:
            features, skipped = collect(ids, stored_of, fetch, encoders, progress)
            rows, unscored = score_engines(
                [
                    score_pair(pair, features[pair.first], features[pair.second])
                    for pair in pairs
                    if pair.first in features and pair.second in features
                ],
                fetch,
            )
        except RunEndedError as error:
            print(str(error), file=sys.stderr)
            return 1
    finally:
        user.close()
    skipped_text = ", ".join(f"{reason} {count}" for reason, count in sorted(skipped.items())) or "none"
    print(f"Assets: {len(ids)} listed, {len(features)} used, skipped: {skipped_text}", file=sys.stderr)
    if unscored:
        print(f"Pairs left out: {', '.join(f'{r} {n}' for r, n in sorted(unscored.items()))}", file=sys.stderr)
    for category in CATEGORIES:
        listed = sum(pair.category == category for pair in pairs)
        used = sum(row.pair.category == category for row in rows)
        print(f"Pairs, {category}: {listed} listed, {used} used", file=sys.stderr)
    if args.scores:
        write_scores(args.scores, rows, ["clip", *VERIFIED_METHODS, *ENGINE_METHODS, *models])
    if not any(row.pair.category == CONTROL for row in rows):
        print("No control pair was usable, so there is no cutoff to set and no report", file=sys.stderr)
        return 1
    report = render(rows, models, ENGINE_METHODS)
    if args.out:
        write_report(args.out, report)
    else:
        sys.stdout.write(report)
    return 0


def main() -> int:
    return run(build_parser().parse_args())


if __name__ == "__main__":
    sys.exit(interrupt.run_interruptible(main, "duplicate_bench"))
