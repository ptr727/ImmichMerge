"""Measure the CLIP mis-rotation detector on a real library, read-only.

Run it as `uv run python scripts/clip_spike.py --help`, then with the environment below set.
It reads Immich's database and previews and calls the machine-learning service. It writes nothing to Immich.
It never opens `state.db`, so the "not in the queue" training condition of the design is not applied here.

Environment, read as the tool itself reads it:
  IMMICH_URL, IMMICH_API_KEY (or IMMICH_API_KEY_FILE), IMMICH_ADMIN_API_KEY (or its _FILE), DATABASE_URL (or _FILE).
  PEOPLEMERGE_ML_URL replaces the machine-learning URLs of the admin config.
  Only this script reads it, until P18 adds it to the tool.

`--classifier` also scores a classifier file `scripts/turn_classifier.py train` wrote, on the same held-out photos.
The report then compares it with the one trained on the library, against the match bar of `docs/DESIGN.md` section 14.

The Markdown report holds aggregates only, so it can be pasted into docs. Errors on stderr may name a URL.
"""

import argparse
import os
import sys
import time
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import numpy as np
from numpy.typing import NDArray
from tier2_corpus import replace_file

from immich_people_merge import interrupt
from immich_people_merge.clip_detector import (
    TurnClassifier,
    choose_turn,
    cosine_rows,
    median_cosine,
    split_assets,
    train,
    turn_labels,
)
from immich_people_merge.clip_scan import (
    CLASSIFIER_FLOOR,
    SKIP_RUN_LIMIT,
    STAGE1_THRESHOLD,
    TRAINING_MINIMUM,
    TRAINING_SAMPLE,
    AssetSkippedError,
    ScanEndedError,
    disabled_setting,
    encode_asset,
)
from immich_people_merge.config import load_environment
from immich_people_merge.face_settings import lookup
from immich_people_merge.immich_client import (
    ImmichClient,
    ImmichError,
    MachineLearningClient,
    MachineLearningError,
    choose_ml_url,
)
from immich_people_merge.postgres_source import SmartSearchReads

MIN_ASSETS = TRAINING_MINIMUM
DEFAULT_SAMPLE = TRAINING_SAMPLE
THRESHOLDS = [round(0.05 * step, 2) for step in range(1, 20)]
COSINE_FLOORS = (0.90, 0.95, 0.98, 0.99)
READ_CHUNK = 500
PROGRESS_EVERY = 100
BAR_RIGHT_TURN_LOSS = 0.02
BAR_CAUGHT_LOSS = 0.05
BAR_UPRIGHT_CANDIDATES = 0.08
BAR_TOLERANCE = 1e-9


@dataclass
class Encodes:
    """What the run collected for the usable assets, in one order.

    `stored` is each asset's embedding from the database. `as_fetched` is the encode of its preview as fetched.
    `turns[i, r]` is the encode of the preview turned clockwise by `r` quarter turns.
    `seconds` is the time of every `/predict` call in the order made.
    The first call may load the model, unless the service already holds it.
    """

    asset_ids: list[str]
    stored: NDArray[np.float32]
    as_fetched: NDArray[np.float32]
    turns: NDArray[np.float32]
    seconds: list[float]
    skipped: dict[str, int] = field(default_factory=lambda: {})


@dataclass(frozen=True)
class Summary:
    """The spread of a list of numbers."""

    count: int
    low: float
    p10: float
    median: float
    p90: float
    high: float


@dataclass(frozen=True)
class Scores:
    """What one classifier scores on held-out upright photos, each turned four ways.

    `stage1` holds, per threshold, the recall, the false positives, and the false positives on the stored rows.
    `caught` and `upright_candidates` are the recall and the false positives at `threshold`.
    """

    accuracy: float
    threshold: float
    caught: float
    upright_candidates: float
    stage1: list[tuple[float, float, float, float | None]]
    angle_share: dict[int, float]
    not_queued_share: float
    confidence_correct: Summary | None
    confidence_wrong: Summary | None


@dataclass(frozen=True)
class Measurements:
    """Every figure of the report, with no asset id in it."""

    assets: int
    held_out: int
    dimension: int
    stored_dimension: int
    cosine: dict[str, float] | None
    below_floor: dict[float, float] | None
    local: Scores
    supplied: Scores | None
    encode_first: float | None
    encode_rest: dict[str, float] | None


@dataclass(frozen=True)
class SuppliedClassifier:
    """A classifier file's content: the classifier, and the CLIP model and model files whose embeddings it takes."""

    model: str
    revision: str
    classifier: TurnClassifier


def bare_model(name: str) -> str:
    """The model name with no owner prefix, such as `immich-app/`, which Immich's service drops too."""
    return name.rsplit("/", 1)[-1]


def load_classifier(path: Path) -> SuppliedClassifier:
    """Read a classifier file, or raise a `ValueError` naming the path where it is not one."""
    try:
        with np.load(path, allow_pickle=False) as held:
            return SuppliedClassifier(
                str(held["model"]), str(held["revision"]), TurnClassifier(held["weights"], held["bias"])
            )
    except (OSError, ValueError, KeyError, EOFError, zipfile.BadZipFile) as error:
        raise ValueError(f"{path} is not a classifier file: {error}") from error


def score(
    model: TurnClassifier,
    held: NDArray[np.float32],
    stored: NDArray[np.float32] | None = None,
    threshold: float = STAGE1_THRESHOLD,
) -> Scores:
    """Score a classifier on upright photos it was not trained on.

    `held[i, r]` is the encode of photo `i` turned clockwise by `r` quarter turns. `stored` is each one's stored row.
    """
    dimension = int(held.shape[2])
    proba = model.predict_proba(held.reshape(-1, dimension)).reshape(len(held), 4, 4)
    accuracy = model.accuracy(held.reshape(-1, dimension), turn_labels(len(held)))
    upright_turned = proba[:, 0, 0]
    mis_turned = proba[:, 1:, 0].reshape(-1)
    upright_stored = None if stored is None else model.upright_probability(stored)
    stage1 = [
        (
            step,
            float((mis_turned < step).mean()),
            float((upright_turned < step).mean()),
            None if upright_stored is None else float((upright_stored < step).mean()),
        )
        for step in THRESHOLDS
    ]

    angle_share: dict[int, float] = {}
    correct_confidence: list[float] = []
    wrong_confidence: list[float] = []
    not_queued = 0.0
    for t in range(4):
        views = proba[:, [(t + r) % 4 for r in range(4)], :]
        choices = [choose_turn(view) for view in views]
        needed = (4 - t) % 4
        angle_share[t] = float(np.mean([choice.turn == needed for choice in choices]))
        if t == 0:
            not_queued = float(np.mean([choice.turn == 0 for choice in choices]))
        for choice in choices:
            if choice.confidence is not None:
                (correct_confidence if choice.turn == needed else wrong_confidence).append(choice.confidence)
    return Scores(
        accuracy=accuracy,
        threshold=threshold,
        caught=float((mis_turned < threshold).mean()),
        upright_candidates=float((upright_turned < threshold).mean()),
        stage1=stage1,
        angle_share=angle_share,
        not_queued_share=not_queued,
        confidence_correct=summarize(correct_confidence),
        confidence_wrong=summarize(wrong_confidence),
    )


def match_bar(local: Scores, supplied: Scores) -> list[tuple[str, float, float, str, bool]]:
    """Each part of the match bar as (measure, local, supplied, limit, whether the supplied classifier meets it).

    The tolerance keeps float noise in a difference of two shares from deciding a part. One photo moves a share by more.
    """

    def at_least(measure: str, ours: float, theirs: float, floor: float) -> tuple[str, float, float, str, bool]:
        return measure, ours, theirs, f"at least {percent(floor)}", theirs >= floor - BAR_TOLERANCE

    right_local, right_supplied = (float(np.mean(list(s.angle_share.values()))) for s in (local, supplied))
    return [
        at_least("photos given the right turn", right_local, right_supplied, right_local - BAR_RIGHT_TURN_LOSS),
        at_least("turned photos caught", local.caught, supplied.caught, local.caught - BAR_CAUGHT_LOSS),
        (
            "upright photos made candidates",
            local.upright_candidates,
            supplied.upright_candidates,
            f"at most {percent(BAR_UPRIGHT_CANDIDATES)}",
            supplied.upright_candidates <= BAR_UPRIGHT_CANDIDATES + BAR_TOLERANCE,
        ),
        at_least("single-image accuracy", local.accuracy, supplied.accuracy, CLASSIFIER_FLOOR),
    ]


def summarize(values: Sequence[float]) -> Summary | None:
    """The spread of the values, or None where there are none."""
    if not len(values):
        return None
    low, p10, median, p90, high = np.percentile(np.asarray(values, dtype=np.float64), [0, 10, 50, 90, 100])
    return Summary(len(values), float(low), float(p10), float(median), float(p90), float(high))


def measure(
    encodes: Encodes,
    seed: int,
    supplied: TurnClassifier | None = None,
    supplied_threshold: float = STAGE1_THRESHOLD,
) -> Measurements:
    """Everything after the encodes are in hand, as a pure function of the arrays, the split seed, and the classifier.

    The held-out photos are ones neither classifier was trained on, since the supplied one never saw this library.
    """
    ids = encodes.asset_ids
    train_ids, held_ids = split_assets(ids, seed)
    row = {asset: index for index, asset in enumerate(ids)}
    train_rows = [row[asset] for asset in train_ids]
    held_rows = [row[asset] for asset in held_ids]
    dimension = int(encodes.turns.shape[2])
    model = train(encodes.turns[train_rows].reshape(-1, dimension), turn_labels(len(train_rows)))
    held = encodes.turns[held_rows]

    stored_dimension = int(encodes.stored.shape[1])
    dims_match = stored_dimension == dimension
    cosine: dict[str, float] | None = None
    below: dict[float, float] | None = None
    if dims_match:
        cosines = cosine_rows(encodes.stored, encodes.as_fetched)
        p5, p25, p75 = np.percentile(cosines, [5, 25, 75])
        cosine = {
            "median": median_cosine(encodes.stored, encodes.as_fetched),
            "min": float(cosines.min()),
            "p5": float(p5),
            "p25": float(p25),
            "p75": float(p75),
        }
        below = {floor: float((cosines < floor).mean()) for floor in COSINE_FLOORS}
    stored_held = encodes.stored[held_rows] if dims_match else None

    seconds = encodes.seconds
    rest = np.asarray(seconds[1:], dtype=np.float64)
    return Measurements(
        assets=len(ids),
        held_out=len(held_ids),
        dimension=dimension,
        stored_dimension=stored_dimension,
        cosine=cosine,
        below_floor=below,
        local=score(model, held, stored_held),
        supplied=None if supplied is None else score(supplied, held, stored_held, supplied_threshold),
        encode_first=seconds[0] if seconds else None,
        encode_rest=(
            {
                "median": float(np.median(rest)),
                "p95": float(np.percentile(rest, 95)),
                "max": float(rest.max()),
            }
            if len(rest)
            else None
        ),
    )


def percent(value: float) -> str:
    return f"{100 * value:.1f}%"


def render_scores(scores: Scores, level: str = "##") -> list[str]:
    """The report lines for one classifier, its headings at `level`."""
    out = [f"Held-out accuracy of the four-class classifier: {percent(scores.accuracy)}", "", f"{level} Stage 1", ""]
    out.append("A candidate has P(upright) below the threshold. Positives are the 90, 180, and 270 degree turns.")
    out.append("")
    out.append("| threshold | recall | false positives (upright encode) | false positives (stored) |")
    out.append("| --- | --- | --- | --- |")
    for threshold, recall, fpr, fpr_stored in scores.stage1:
        stored_text = "n/a" if fpr_stored is None else percent(fpr_stored)
        out.append(f"| {threshold:.2f} | {percent(recall)} | {percent(fpr)} | {stored_text} |")
    out += ["", f"{level} Stage 2", "", "| turn applied | share choosing the turn that undoes it |", "| --- | --- |"]
    out += [f"| {90 * t} | {percent(share)} |" for t, share in scores.angle_share.items()]
    out.append("")
    out.append(f"Unturned photos left out of the queue: {percent(scores.not_queued_share)}")
    out.append("")
    for name, summary in (("correct", scores.confidence_correct), ("wrong", scores.confidence_wrong)):
        if summary is None:
            out.append(f"Confidence of {name} proposals: none")
        else:
            out.append(
                f"Confidence of {name} proposals ({summary.count}): min {summary.low:.3f}, 10th {summary.p10:.3f}, "
                f"median {summary.median:.3f}, 90th {summary.p90:.3f}, max {summary.high:.3f}"
            )
    return [*out, ""]


def render_match(local: Scores, supplied: Scores, revisions: tuple[str, str] | None = None) -> list[str]:
    """The report lines that set a supplied classifier against the match bar, then its own figures.

    `revisions` is the model files the classifier was trained on, then those the service runs.
    """
    out = ["## Supplied Classifier", ""]
    if revisions is not None:
        trained, served = revisions
        out += [f"It was trained on the `{trained}` model files, and the service is stated to run `{served}`.", ""]
        if trained != served:
            out += [
                "**The model files differ, so this result holds only for a model that encodes the same on both.**",
                "",
            ]
    out.append(
        f"Candidates are counted at a threshold of {local.threshold:.2f} for local training "
        f"and {supplied.threshold:.2f} for the supplied classifier."
    )
    out += ["", "| measure | local training | supplied | limit | met |", "| --- | --- | --- | --- | --- |"]
    bar = match_bar(local, supplied)
    out += [
        f"| {measure} | {percent(ours)} | {percent(theirs)} | {limit} | {'yes' if met else 'no'} |"
        for measure, ours, theirs, limit, met in bar
    ]
    out += ["", f"Match bar met: {'yes' if all(row[4] for row in bar) else 'no'}", ""]
    return out + render_scores(supplied, "###")


def render(
    m: Measurements,
    model: str,
    sampled: int,
    skipped: dict[str, int],
    total_seconds: float,
    revisions: tuple[str, str] | None = None,
) -> str:
    """The Markdown report. It holds counts and rates only."""
    out = ["# CLIP spike report", ""]
    out.append(f"- model: `{model}`, {m.dimension} dimensions, stored rows {m.stored_dimension} dimensions")
    skipped_text = ", ".join(f"{reason} {count}" for reason, count in sorted(skipped.items())) or "none"
    out.append(f"- assets: {sampled} sampled, {m.assets} used ({m.held_out} held out), skipped: {skipped_text}")
    out.append("")
    out += ["## Stored versus re-encoded", ""]
    if m.cosine is None or m.below_floor is None:
        out.append("The dimensions differ, so the stored rows cannot be compared. That is a model mismatch.")
    else:
        c = m.cosine
        out.append(
            f"Cosine median {c['median']:.4f}, min {c['min']:.4f}, "
            f"5th {c['p5']:.4f}, 25th {c['p25']:.4f}, 75th {c['p75']:.4f}."
        )
        out.append("")
        out.append("| floor | share below |")
        out.append("| --- | --- |")
        out += [f"| {floor:.2f} | {percent(share)} |" for floor, share in m.below_floor.items()]
    out += ["", "## Classifier", "", *render_scores(m.local)]
    if m.supplied is not None:
        out += render_match(m.local, m.supplied, revisions)
    out += ["## Timing", ""]
    first = "n/a" if m.encode_first is None else f"{m.encode_first:.2f} s"
    out.append(f"- first encode (includes the model load unless it was already loaded): {first}")
    if m.encode_rest is not None:
        r = m.encode_rest
        out.append(f"- later encodes: median {r['median']:.3f} s, p95 {r['p95']:.3f} s, max {r['max']:.3f} s")
    out.append(f"- total run: {total_seconds:.0f} s")
    return "\n".join(out) + "\n"


class RunEndedError(Exception):
    """The run cannot go on, with the reason."""


def collect(
    ids: Sequence[str],
    stored_of: Callable[[Sequence[str]], dict[str, NDArray[np.float32]]],
    fetch: Callable[[str], bytes],
    encode: Callable[[bytes], NDArray[np.float32]],
    progress: Callable[[int, int], None] = lambda _done, _total: None,
) -> Encodes:
    """Fetch and encode each asset, skipping one that fails on its own and ending the run on a failure of a service.

    An asset is skipped on a 4xx or 5xx from Immich, an undecodable preview, or a 4xx from the service.
    These end the run with `RunEndedError`: ten skips in a row and a failure of the service.
    So does a failure of Immich with no HTTP status, such as a connection failure, a timeout, or a refused redirect.
    An error answer whose body could not be read raises an `ImmichError` with no status, so it ends the run too.
    """
    stored_by_id: dict[str, NDArray[np.float32]] = {}
    for start in range(0, len(ids), READ_CHUNK):
        stored_by_id.update(stored_of(ids[start : start + READ_CHUNK]))
    kept: list[str] = []
    stored: list[NDArray[np.float32]] = []
    as_fetched: list[NDArray[np.float32]] = []
    turns: list[NDArray[np.float32]] = []
    skipped: dict[str, int] = {}
    in_a_row = 0
    seconds: list[float] = []

    def timed(image: bytes) -> NDArray[np.float32]:
        started = time.perf_counter()
        try:
            return encode(image)
        finally:
            seconds.append(time.perf_counter() - started)

    for done, asset_id in enumerate(ids, start=1):
        reason: str | None = None
        vectors: list[NDArray[np.float32]] = []
        if asset_id not in stored_by_id:
            reason = "no stored row"
        else:
            try:
                got = encode_asset(fetch, timed, asset_id, as_fetched=True, turns=4)
                vectors = [cast("NDArray[np.float32]", got.as_fetched), *got.turns]
            except AssetSkippedError as skip:
                reason = skip.reason
            except ScanEndedError as error:
                raise RunEndedError(str(error)) from error
        if reason is not None:
            skipped[reason] = skipped.get(reason, 0) + 1
            in_a_row += 1
            if in_a_row >= SKIP_RUN_LIMIT:
                raise RunEndedError(f"{SKIP_RUN_LIMIT} assets in a row were skipped, so the run ends")
            progress(done, len(ids))
            continue
        in_a_row = 0
        kept.append(asset_id)
        stored.append(stored_by_id[asset_id])
        as_fetched.append(vectors[0])
        turns.append(np.stack(vectors[1:]))
        progress(done, len(ids))
    if not kept:
        return Encodes(
            [],
            np.zeros((0, 0), np.float32),
            np.zeros((0, 0), np.float32),
            np.zeros((0, 4, 0), np.float32),
            seconds,
            skipped,
        )
    return Encodes(kept, np.stack(stored), np.stack(as_fetched), np.stack(turns), seconds, skipped)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--ml-url",
        help="the machine-learning service URL, else PEOPLEMERGE_ML_URL, else the admin config's URLs are tried",
    )
    parser.add_argument("--model", help="the CLIP model name, else machineLearning.clip.modelName of the admin config")
    parser.add_argument("--sample", type=int, default=DEFAULT_SAMPLE, help="assets to sample (default %(default)s)")
    parser.add_argument("--seed", type=int, default=0, help="seed of the sample and the held-out split")
    parser.add_argument("--classifier", type=Path, help="also score this classifier file beside local training")
    parser.add_argument("--revision", help="the model files the service runs, such as v2, required with --classifier")
    parser.add_argument(
        "--classifier-threshold",
        type=float,
        default=STAGE1_THRESHOLD,
        help="the supplied classifier's candidate threshold (default %(default)s)",
    )
    parser.add_argument("--out", type=Path, help="write the Markdown report here, else print it")
    return parser


def write_report(path: Path, text: str) -> None:
    """Write the report to its path, creating the folder it names. An interrupt leaves the old report or the new."""
    replace_file(path, lambda target: target.write_text(text, encoding="utf-8"))


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    try:
        supplied = None if args.classifier is None else load_classifier(args.classifier)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    if supplied is not None and args.revision is None:
        print(
            f"The classifier file is for the {supplied.revision} model files. Pass the service's own as --revision",
            file=sys.stderr,
        )
        return 2
    env = load_environment()
    missing = [
        name
        for name, value in (
            ("IMMICH_URL", env.immich_url),
            ("IMMICH_API_KEY", env.api_key),
            ("IMMICH_ADMIN_API_KEY", env.admin_api_key),
            ("DATABASE_URL", env.database_url),
        )
        if not value
    ]
    if missing:
        print(f"Set {', '.join(missing)} first", file=sys.stderr)
        return 2
    assert env.immich_url and env.api_key and env.admin_api_key and env.database_url
    admin = ImmichClient(env.immich_url, env.admin_api_key)
    user = ImmichClient(env.immich_url, env.api_key)
    ml: MachineLearningClient | None = None
    try:
        try:
            config = admin.admin_config()
            owner = str(user.my_user()["id"])
        except ImmichError as error:
            print(f"Immich refused a read: {error}", file=sys.stderr)
            return 1
        off = disabled_setting(config)
        if off is not None:
            print(f"The setting {off} is off, so there is nothing to encode with", file=sys.stderr)
            return 1
        model = args.model or lookup(config, ("machineLearning", "clip", "modelName"))
        if not isinstance(model, str) or not model:
            print("No CLIP model name: pass --model", file=sys.stderr)
            return 1
        if supplied is not None and bare_model(supplied.model) != bare_model(model):
            print(f"The classifier file is for {supplied.model}, not {model}", file=sys.stderr)
            return 1
        urls = lookup(config, ("machineLearning", "urls"))
        override = args.ml_url or os.environ.get("PEOPLEMERGE_ML_URL")
        try:
            url = choose_ml_url(
                [str(u) for u in cast("list[object]", urls)] if isinstance(urls, list) else [], override
            )
        except MachineLearningError as error:
            print(str(error), file=sys.stderr)
            return 1
        reads = SmartSearchReads(env.database_url, owner)
        count = reads.count()
        print(f"{count} admitted assets have a stored embedding and no edit", file=sys.stderr)
        if count < MIN_ASSETS:
            print("Too few to train on", file=sys.stderr)
            return 1
        ids = reads.sample(args.sample, args.seed)
        ml = MachineLearningClient(url)

        def stored_of(chunk: Sequence[str]) -> dict[str, NDArray[np.float32]]:
            read = reads.read(chunk)
            return dict(zip(read.ids, read.matrix, strict=True))

        def progress(done: int, total: int) -> None:
            if done % PROGRESS_EVERY == 0:
                print(f"{done}/{total} assets", file=sys.stderr)

        assert ml is not None
        client = ml
        try:
            encodes = collect(
                ids,
                stored_of,
                lambda asset_id: user.asset_image(asset_id, "preview", edited=True).content,
                lambda image: client.encode(image, model),
                progress,
            )
        except RunEndedError as error:
            print(str(error), file=sys.stderr)
            return 1
        if len(encodes.asset_ids) < MIN_ASSETS:
            print(f"Only {len(encodes.asset_ids)} assets were usable. Too few to train on", file=sys.stderr)
            return 1
        dimension = int(encodes.turns.shape[2])
        if supplied is not None and supplied.classifier.dimension != dimension:
            print(
                f"The classifier file takes {supplied.classifier.dimension} dimensions, not {dimension}",
                file=sys.stderr,
            )
            return 1
        measured = measure(
            encodes, args.seed, None if supplied is None else supplied.classifier, args.classifier_threshold
        )
        revisions = None if supplied is None else (supplied.revision, args.revision)
        report = render(measured, model, len(ids), encodes.skipped, time.perf_counter() - started, revisions)
    finally:
        admin.close()
        user.close()
        if ml is not None:
            ml.close()
    if args.out:
        write_report(args.out, report)
    else:
        sys.stdout.write(report)
    return 0


def main() -> int:
    return run(build_parser().parse_args())


if __name__ == "__main__":
    sys.exit(interrupt.run_interruptible(main, "clip_spike"))
