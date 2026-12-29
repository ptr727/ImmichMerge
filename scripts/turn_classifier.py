"""Train a turn classifier on public Open Images photos, and score it on photos recorded as needing a turn.

Run it as `uv run python scripts/turn_classifier.py COMMAND`, one command per step:

  select   write the photo list from the Open Images metadata files, which are downloaded by hand.
           Only photos recorded as CC BY 2.0 are taken.
           They are a seeded sample of those recorded upright, and every one recorded as needing a turn.
  encode   download each listed photo and encode it turned four ways.
           An Immich machine-learning service does the encoding.
           What is done is kept in the cache by revision, so a stopped run goes on where it ended.
           One photo is encoded again first, and the run ends where the service no longer answers the same.
  train    train on the upright photos, with a share held out.
           It scores the held-out ones and the ones needing a turn, then writes the classifier file and a report.
  compare  compare the encodes of two model-file revisions.

`--revision` names the model files the service runs, its `MACHINE_LEARNING_MODEL_REVISION`, which it does not report.

It reads no Immich library and no database. `encode` sends about four requests per photo, so point it at a service
that is not serving a live Immich. `scripts/clip_spike.py --classifier` scores the classifier file on a real library.
"""

import argparse
import csv
import html
import io
import json
import struct
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import cast

import httpx
import numpy as np
from clip_spike import Scores, bare_model, percent, render_scores, score, write_report
from numpy.typing import NDArray
from PIL import Image
from tier2_corpus import cache_dir, replace_file

from immich_merge import interrupt
from immich_merge.background_scan import ScanEndedError
from immich_merge.clip_detector import (
    TurnClassifier,
    choose_turn,
    cosine_rows,
    split_assets,
    train,
    turn_labels,
)
from immich_merge.clip_scan import (
    MODEL_CHECK_FLOOR,
    SKIP_RUN_LIMIT,
    STAGE1_THRESHOLD,
    TRAINING_MINIMUM,
    AssetSkippedError,
    encode_asset,
)
from immich_merge.immich_client import MachineLearningClient, MachineLearningError

LICENSE = "https://creativecommons.org/licenses/by/2.0/"
PHOTO_HOST = "https://open-images-dataset.s3.amazonaws.com"
DEFAULT_UPRIGHT = 5000
DEFAULT_WORKERS = 4
PROGRESS_EVERY = 100
EXIF_ORIENTATION = 0x0112
TURNED_BY_EXIF = "EXIF orientation"
SAME_FILES_FLOOR = 0.995


class StepError(Exception):
    """The command cannot go on, with the reason."""


@dataclass(frozen=True)
class Photo:
    """One row of the photo list. `turn` is the clockwise turn, in degrees, that makes the photo upright."""

    image_id: str
    subset: str
    turn: int
    license: str
    author: str
    source: str


def clockwise_turn(rotation: str) -> int:
    """The clockwise turn that Open Images' `Rotation` asks for.

    The dataset states the counterclockwise turn that makes the photo upright, so its 90 is 270 here.
    """
    try:
        degrees = float(rotation)
    except (TypeError, ValueError) as error:
        raise StepError(f"a Rotation of {rotation!r} is not a number") from error
    if degrees not in (0, 90, 180, 270):
        raise StepError(f"a Rotation of {rotation} is not a quarter turn")
    return int(360 - degrees) % 360


def select_photos(rows: Iterable[dict[str, str]], upright: int, seed: int) -> list[Photo]:
    """Every photo recorded as needing a turn, and a seeded sample of those recorded upright, in order of id.

    A row with no `Rotation`, or with another license, is left out. The ids are random, so the order mixes the two.
    The metadata holds author names HTML-escaped, so they are unescaped.
    """
    level: list[Photo] = []
    turned: list[Photo] = []
    for row in rows:
        if row["Rotation"] == "" or row["License"] != LICENSE:
            continue
        turn = clockwise_turn(row["Rotation"])
        author = html.unescape(row["Author"])
        photo = Photo(row["ImageID"], row["Subset"], turn, row["License"], author, row["OriginalLandingURL"])
        (turned if turn else level).append(photo)
    if len(level) < upright:
        raise StepError(f"only {len(level)} photos are recorded upright, fewer than the {upright} asked for")
    level.sort(key=lambda photo: photo.image_id)
    chosen = np.random.default_rng(seed).permutation(len(level))[:upright]
    return sorted([*turned, *(level[int(i)] for i in chosen)], key=lambda photo: photo.image_id)


def write_photos(path: Path, photos: Sequence[Photo]) -> None:
    """Write the photo list as JSON Lines, one photo a line, with any non-ASCII letter of a name escaped."""

    def write(target: Path) -> None:
        with target.open("w", encoding="ascii", newline="\n") as handle:
            handle.writelines(json.dumps(asdict(photo)) + "\n" for photo in photos)

    replace_file(path, write)


def read_photos(path: Path) -> list[Photo]:
    """The photo list, refusing one with other fields, a repeated id, or an id unfit for a path."""
    try:
        photos = [Photo(**json.loads(line)) for line in path.read_text(encoding="utf-8").splitlines()]
    except (ValueError, TypeError) as error:
        raise StepError(f"{path} is not a photo list: {error}") from error
    if len({photo.image_id for photo in photos}) != len(photos):
        raise StepError(f"{path} lists a photo twice")
    for photo in photos:
        if not photo.image_id.isalnum() or not photo.subset.isalnum():
            raise StepError(f"{path} lists an id or a subset that is not letters and digits")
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
        raise AssetSkippedError(TURNED_BY_EXIF)


def encode_photos(
    photos: Sequence[Photo],
    fetch: Callable[[Photo], bytes],
    encode: Callable[[bytes], NDArray[np.float32]],
    path_of: Callable[[str], Path],
    workers: int,
    progress: Callable[[int, int], None] = lambda _done, _total: None,
) -> dict[str, int]:
    """Encode each photo that has no file yet, turned 0, 90, 180, and 270 degrees, and return the skips by reason.

    A photo that fails on its own is skipped, and a failure of a service ends the run with `StepError`.
    So do ten skips in a row, in the order the photos finish.
    A skip for the EXIF orientation is not counted among those, since it says nothing of a service.
    A resumed run meets every earlier one of them first, so counting them would end it.
    """

    def work(photo: Photo) -> None:
        image = fetch(photo)
        check_orientation(image)
        encoded = encode_asset(lambda _id: image, encode, photo.image_id, as_fetched=False, turns=4)
        turns = np.stack(encoded.turns)
        replace_file(path_of(photo.image_id), lambda path: save_array(path, turns))

    waiting = [photo for photo in photos if not path_of(photo.image_id).is_file()]
    skipped: Counter[str] = Counter()
    in_a_row = 0
    pool = ThreadPoolExecutor(workers)
    try:
        futures = [pool.submit(work, photo) for photo in waiting]
        for done, future in enumerate(as_completed(futures), start=1):
            try:
                future.result()
                in_a_row = 0
            except AssetSkippedError as skip:
                skipped[skip.reason] += 1
                in_a_row += skip.reason != TURNED_BY_EXIF
                if in_a_row >= SKIP_RUN_LIMIT:
                    raise StepError(f"{SKIP_RUN_LIMIT} photos in a row were skipped, so the run ends") from skip
            except ScanEndedError as error:
                raise StepError(str(error)) from error
            progress(done, len(waiting))
    finally:
        pool.shutdown(cancel_futures=True)
    return dict(skipped)


def save_array(path: Path, array: NDArray[np.float32]) -> None:
    """Write an array to exactly this path, since `np.save` adds a suffix to a path given by name."""
    with path.open("wb") as handle:
        np.save(handle, array)


def load_turns(photos: Sequence[Photo], path_of: Callable[[str], Path]) -> tuple[list[Photo], NDArray[np.float32]]:
    """The photos that were encoded, and their encodes as (photo, turn applied, dimension)."""
    encoded = [photo for photo in photos if path_of(photo.image_id).is_file()]
    if not encoded:
        return [], np.zeros((0, 4, 0), np.float32)
    return encoded, np.stack([np.load(path_of(photo.image_id), allow_pickle=False) for photo in encoded])


@dataclass(frozen=True)
class TurnedScores:
    """What a classifier scores on photos recorded as needing one turn.

    `caught` is the share made a candidate as they are, and `right` the share given the recorded turn.
    """

    turn: int
    photos: int
    caught: float
    right: float


def score_turned(
    model: TurnClassifier, turns: NDArray[np.float32], needed: Sequence[int], threshold: float = STAGE1_THRESHOLD
) -> list[TurnedScores]:
    """Score photos that really are mis-rotated, one entry per recorded turn in `needed`, in clockwise degrees."""
    proba = model.predict_proba(turns.reshape(-1, turns.shape[2])).reshape(len(turns), 4, 4)
    caught = proba[:, 0, 0] < threshold
    right = np.array([choose_turn(view).turn * 90 for view in proba]) == np.asarray(needed)
    scores: list[TurnedScores] = []
    for turn in sorted(set(needed)):
        rows = np.asarray(needed) == turn
        scores.append(TurnedScores(turn, int(rows.sum()), float(caught[rows].mean()), float(right[rows].mean())))
    return scores


def render_public(
    model: str, revision: str, trained: int, held: int, scores: Scores, turned: Sequence[TurnedScores]
) -> str:
    """The Markdown report of a training run on public photos."""
    out = ["# Turn Classifier Report", "", f"- model: `{model}`, model files `{revision}`"]
    out.append(f"- photos recorded upright: {trained} trained on, {held} held out")
    out.append(f"- photos recorded as needing a turn: {sum(entry.photos for entry in turned)}, none trained on")
    out += ["", "## Photos Recorded Upright", "", *render_scores(scores, "###")]
    out += ["## Photos Recorded as Needing a Turn", ""]
    out.append(f"Caught is the share with P(upright) below {scores.threshold:.2f} as they are.")
    out += ["", "| clockwise turn needed | photos | caught | given the recorded turn |", "| --- | --- | --- | --- |"]
    out += [f"| {entry.turn} | {entry.photos} | {percent(entry.caught)} | {percent(entry.right)} |" for entry in turned]
    total = sum(entry.photos for entry in turned)
    if total:
        caught, right = (
            sum(share * entry.photos for share, entry in zip(shares, turned, strict=True)) / total
            for shares in ([entry.caught for entry in turned], [entry.right for entry in turned])
        )
        out.append(f"| all | {total} | {percent(caught)} | {percent(right)} |")
    return "\n".join(out) + "\n"


def save_classifier(path: Path, model: str, revision: str, classifier: TurnClassifier) -> None:
    """Write the classifier file `clip_spike.load_classifier` reads."""

    def write(target: Path) -> None:
        with target.open("wb") as handle:
            np.savez(
                handle,
                model=np.array(model),
                revision=np.array(revision),
                weights=classifier.weights,
                bias=classifier.bias,
            )

    replace_file(path, write)


def run_select(args: argparse.Namespace) -> None:
    def rows() -> Iterable[dict[str, str]]:
        for path in cast("list[Path]", args.metadata):
            with path.open(encoding="utf-8", newline="") as handle:
                yield from csv.DictReader(handle)

    try:
        photos = select_photos(rows(), args.upright, args.seed)
    except KeyError as error:
        raise StepError(f"the metadata has no {error} column") from error
    write_photos(args.photos, photos)
    counts = Counter(photo.turn for photo in photos)
    print(f"{len(photos)} photos: " + ", ".join(f"{counts[turn]} at {turn}" for turn in sorted(counts)))


def embeddings_dir(args: argparse.Namespace, revision: str) -> Path:
    return cast("Path", args.cache_dir) / "embeddings" / revision


def check_same_files(
    photos: Sequence[Photo],
    fetch: Callable[[Photo], bytes],
    encode: Callable[[bytes], NDArray[np.float32]],
    path_of: Callable[[str], Path],
) -> None:
    """Encode one finished photo again, and refuse a service that no longer answers the same.

    The two revisions of `ViT-B-32__openai` gave a cosine of at most 0.9915, which is below the floor.
    Both SigLIP2 models encode the same on either revision, so they pass, and mixing theirs changes nothing.
    """
    done = next((photo for photo in photos if path_of(photo.image_id).is_file()), None)
    if done is None:
        return
    try:
        again = encode_asset(lambda _id: fetch(done), encode, done.image_id, as_fetched=False, turns=1).turns[0]
    except (AssetSkippedError, ScanEndedError) as error:
        raise StepError(f"a finished photo could not be encoded again: {error}") from error
    kept = np.load(path_of(done.image_id), allow_pickle=False)[0]
    if kept.shape != again.shape or float(cosine_rows(kept[None], again[None])[0]) < SAME_FILES_FLOOR:
        raise StepError("the service answers differently from the finished photos, so it runs other model files")


def run_encode(args: argparse.Namespace) -> None:
    photos = read_photos(args.photos)[: args.limit]
    embeddings = embeddings_dir(args, args.revision)
    ml = MachineLearningClient(args.ml_url)

    def path_of(image_id: str) -> Path:
        return embedding_path(embeddings, args.model, image_id)

    def encode(image: bytes) -> NDArray[np.float32]:
        return ml.encode(image, args.model)

    def progress(done: int, total: int) -> None:
        if done % PROGRESS_EVERY == 0 or done == total:
            print(f"{done}/{total} photos", file=sys.stderr)

    try:
        ml.ping()
        with httpx.Client(timeout=60.0, transport=httpx.HTTPTransport(retries=3)) as http:

            def fetch(photo: Photo) -> bytes:
                return fetch_photo(http, photo, args.cache_dir / "photos")

            check_same_files(photos, fetch, encode, path_of)
            skipped = encode_photos(photos, fetch, encode, path_of, args.workers, progress)
    finally:
        ml.close()
    reasons = ", ".join(f"{reason} {count}" for reason, count in sorted(skipped.items())) or "none"
    print(f"{len(photos)} photos listed, skipped: {reasons}")


def run_train(args: argparse.Namespace) -> None:
    embeddings = embeddings_dir(args, args.revision)
    photos, turns = load_turns(
        read_photos(args.photos), lambda image_id: embedding_path(embeddings, args.model, image_id)
    )
    row = {photo.image_id: index for index, photo in enumerate(photos)}
    upright = [photo.image_id for photo in photos if photo.turn == 0]
    if len(upright) < TRAINING_MINIMUM:
        raise StepError(f"only {len(upright)} upright photos are encoded for {args.model}. Run encode first")
    train_ids, held_ids = split_assets(upright, args.seed)
    fit = turns[[row[image_id] for image_id in train_ids]]
    classifier = train(fit.reshape(-1, turns.shape[2]), turn_labels(len(train_ids)))
    scores = score(classifier, turns[[row[image_id] for image_id in held_ids]], threshold=args.threshold)
    wrong = [photo for photo in photos if photo.turn != 0]
    turned = (
        score_turned(
            classifier,
            turns[[row[photo.image_id] for photo in wrong]],
            [photo.turn for photo in wrong],
            args.threshold,
        )
        if wrong
        else []
    )
    save_classifier(args.out, args.model, args.revision, classifier)
    report = render_public(args.model, args.revision, len(train_ids), len(held_ids), scores, turned)
    if args.report:
        write_report(args.report, report)
    else:
        sys.stdout.write(report)


def run_compare(args: argparse.Namespace) -> None:
    listed = read_photos(args.photos)
    sides = [
        load_turns(listed, partial(embedding_path, folder, args.model))
        for folder in (embeddings_dir(args, args.revision), embeddings_dir(args, args.other_revision))
    ]
    (left_photos, left), (right_photos, right) = sides
    left_row, right_row = ({photo.image_id: i for i, photo in enumerate(side)} for side in (left_photos, right_photos))
    shared = [image_id for image_id in left_row if image_id in right_row]
    if not shared:
        raise StepError("no photo is encoded in both revisions")
    cosines = cosine_rows(left[[left_row[i] for i in shared], 0], right[[right_row[i] for i in shared], 0])
    low, median, high = np.percentile(cosines, [0, 50, 100])
    print(
        f"{len(shared)} unturned photos: cosine min {low:.4f}, median {median:.4f}, max {high:.4f}, "
        f"{percent(float((cosines < MODEL_CHECK_FLOOR).mean()))} below {MODEL_CHECK_FLOOR}"
    )


def positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    listing = argparse.ArgumentParser(add_help=False)
    listing.add_argument("--photos", type=Path, required=True, help="the photo list")
    cached = argparse.ArgumentParser(add_help=False, parents=[listing])
    cached.add_argument("--model", type=bare_model, required=True, help="the CLIP model name, as Immich names it")
    cached.add_argument(
        "--cache-dir", type=Path, default=cache_dir("turn-classifier"), help="the cache (default %(default)s)"
    )
    cached.add_argument("--revision", required=True, help="the model files the service runs, such as v2 or main")

    select = commands.add_parser("select", parents=[listing], help="write the photo list")
    select.add_argument("metadata", type=Path, nargs="+", help="Open Images' images-with-rotation CSV files")
    select.add_argument("--upright", type=positive, default=DEFAULT_UPRIGHT, help="upright photos to sample")
    select.add_argument("--seed", type=int, default=0, help="seed of the sample")
    select.set_defaults(run=run_select)

    encode = commands.add_parser("encode", parents=[cached], help="download and encode the listed photos")
    encode.add_argument("--ml-url", required=True, help="the machine-learning service URL")
    encode.add_argument("--limit", type=positive, help="stop after this many photos of the list")
    encode.add_argument("--workers", type=positive, default=DEFAULT_WORKERS, help="photos encoded at once")
    encode.set_defaults(run=run_encode)

    fit = commands.add_parser("train", parents=[cached], help="train and score a classifier")
    fit.add_argument("--out", type=Path, required=True, help="write the classifier file here")
    fit.add_argument("--report", type=Path, help="write the Markdown report here, else print it")
    fit.add_argument("--seed", type=int, default=0, help="seed of the held-out split")
    fit.add_argument("--threshold", type=float, default=STAGE1_THRESHOLD, help="the candidate threshold")
    fit.set_defaults(run=run_train)

    compare = commands.add_parser("compare", parents=[cached], help="compare two model-file revisions")
    compare.add_argument("--other-revision", required=True, help="the revision to compare with")
    compare.set_defaults(run=run_compare)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        args.run(args)
    except (StepError, MachineLearningError, OSError) as error:
        print(f"turn_classifier: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(interrupt.run_interruptible(main, "turn_classifier"))
