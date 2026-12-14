"""Measure the CLIP mis-rotation detector on a real library, read-only.

Run it as `uv run python scripts/clip_spike.py --help`, then with the environment below set.
It reads Immich's database and previews and calls the machine-learning service. It writes nothing to Immich.
It never opens `state.db`, so the "not in the queue" training condition of the design is not applied here.

Environment, read as the tool itself reads it:
  IMMICH_URL, IMMICH_API_KEY (or IMMICH_API_KEY_FILE), IMMICH_ADMIN_API_KEY (or its _FILE), DATABASE_URL (or _FILE).
  PEOPLEMERGE_ML_URL replaces the machine-learning URLs of the admin config, as it does in the tool.

The Markdown report holds aggregates only, so it can be pasted into docs. Errors on stderr may name a URL.
"""

import argparse
import contextlib
import os
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import numpy as np
from numpy.typing import NDArray

from immich_people_merge import interrupt
from immich_people_merge.clip_detector import (
    ImageDecodeError,
    cosine_rows,
    split_assets,
    train,
    turn_label,
    turn_probabilities,
    turned_pngs,
)
from immich_people_merge.config import load_environment
from immich_people_merge.immich_client import (
    ImmichClient,
    ImmichError,
    MachineLearningAssetError,
    MachineLearningClient,
    MachineLearningError,
    MachineLearningServiceError,
    choose_ml_url,
)
from immich_people_merge.postgres_source import SmartSearchReads

MIN_ASSETS = 100
SKIP_RUN_LIMIT = 10
DEFAULT_SAMPLE = 2000
THRESHOLDS = [round(0.05 * step, 2) for step in range(1, 20)]
COSINE_FLOORS = (0.90, 0.95, 0.98, 0.99)
READ_CHUNK = 500
PROGRESS_EVERY = 100


@dataclass
class Encodes:
    """What the run collected for the usable assets, in one order.

    `stored` is each asset's embedding from the database. `as_fetched` is the encode of its preview as fetched.
    `turns[i, r]` is the encode of the preview turned clockwise by `r` quarter turns.
    `seconds` is the time of every `/predict` call in the order made, the first call being the model load.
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
class Measurements:
    """Every figure of the report, with no asset id in it."""

    assets: int
    held_out: int
    dimension: int
    stored_dimension: int
    accuracy: float
    cosine: dict[str, float] | None
    below_floor: dict[float, float] | None
    stage1: list[tuple[float, float, float, float | None]]
    angle_share: dict[int, float]
    not_queued_share: float
    confidence_correct: Summary | None
    confidence_wrong: Summary | None
    encode_first: float | None
    encode_rest: dict[str, float] | None


def summarize(values: Sequence[float]) -> Summary | None:
    """The spread of the values, or None where there are none."""
    if not len(values):
        return None
    low, p10, median, p90, high = np.percentile(np.asarray(values, dtype=np.float64), [0, 10, 50, 90, 100])
    return Summary(len(values), float(low), float(p10), float(median), float(p90), float(high))


def measure(encodes: Encodes, seed: int) -> Measurements:
    """Everything after the encodes are in hand, as a pure function of the arrays and the split seed."""
    ids = encodes.asset_ids
    train_ids, held_ids = split_assets(ids, seed)
    row = {asset: index for index, asset in enumerate(ids)}
    train_rows = [row[asset] for asset in train_ids]
    held_rows = [row[asset] for asset in held_ids]
    dimension = int(encodes.turns.shape[2])
    labels = np.array([turn_label(90 * r) for r in range(4)], dtype=np.int64)
    model = train(encodes.turns[train_rows].reshape(-1, dimension), np.tile(labels, len(train_rows)))
    held = encodes.turns[held_rows]
    proba = model.predict_proba(held.reshape(-1, dimension)).reshape(len(held_rows), 4, 4)
    accuracy = float((proba.argmax(axis=2) == labels[None, :]).mean())

    stored_dimension = int(encodes.stored.shape[1])
    dims_match = stored_dimension == dimension
    cosine: dict[str, float] | None = None
    below: dict[float, float] | None = None
    if dims_match:
        cosines = cosine_rows(encodes.stored, encodes.as_fetched)
        p5, p25, p75 = np.percentile(cosines, [5, 25, 75])
        cosine = {
            "median": float(np.median(cosines)),
            "min": float(cosines.min()),
            "p5": float(p5),
            "p25": float(p25),
            "p75": float(p75),
        }
        below = {floor: float((cosines < floor).mean()) for floor in COSINE_FLOORS}

    upright_turned = proba[:, 0, 0]
    mis_turned = proba[:, 1:, 0].reshape(-1)
    upright_stored = model.upright_probability(encodes.stored[held_rows]) if dims_match else None
    stage1 = [
        (
            threshold,
            float((mis_turned < threshold).mean()),
            float((upright_turned < threshold).mean()),
            None if upright_stored is None else float((upright_stored < threshold).mean()),
        )
        for threshold in THRESHOLDS
    ]

    angle_share: dict[int, float] = {}
    correct_confidence: list[float] = []
    wrong_confidence: list[float] = []
    not_queued = 0.0
    for t in range(4):
        views = proba[:, [(t + r) % 4 for r in range(4)], :]
        p = turn_probabilities(views)
        best = p.argmax(axis=1)
        needed = (4 - t) % 4
        angle_share[t] = float((best == needed).mean())
        if t == 0:
            not_queued = float((best == 0).mean())
        for index in range(len(best)):
            if best[index] == 0:
                continue
            confidence = float(p[index, best[index]] - p[index, 0])
            (correct_confidence if best[index] == needed else wrong_confidence).append(confidence)

    seconds = encodes.seconds
    rest = np.asarray(seconds[1:], dtype=np.float64)
    return Measurements(
        assets=len(ids),
        held_out=len(held_ids),
        dimension=dimension,
        stored_dimension=stored_dimension,
        accuracy=accuracy,
        cosine=cosine,
        below_floor=below,
        stage1=stage1,
        angle_share=angle_share,
        not_queued_share=not_queued,
        confidence_correct=summarize(correct_confidence),
        confidence_wrong=summarize(wrong_confidence),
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


def render(m: Measurements, model: str, sampled: int, skipped: dict[str, int], total_seconds: float) -> str:
    """The Markdown report. It holds counts and rates only."""
    out = ["# CLIP spike report", ""]
    out.append(f"- model: `{model}`, {m.dimension} dimensions, stored rows {m.stored_dimension} dimensions")
    skipped_text = ", ".join(f"{reason} {count}" for reason, count in sorted(skipped.items())) or "none"
    out.append(f"- assets: {sampled} sampled, {m.assets} used ({m.held_out} held out), skipped: {skipped_text}")
    out += ["", "## Classifier", "", f"Held-out accuracy of the four-class classifier: {percent(m.accuracy)}", ""]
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
    out += ["", "## Stage 1", ""]
    out.append("A candidate has P(upright) below the threshold. Positives are the 90, 180, and 270 degree turns.")
    out.append("")
    out.append("| threshold | recall | false positives (upright encode) | false positives (stored) |")
    out.append("| --- | --- | --- | --- |")
    for threshold, recall, fpr, fpr_stored in m.stage1:
        stored_text = "n/a" if fpr_stored is None else percent(fpr_stored)
        out.append(f"| {threshold:.2f} | {percent(recall)} | {percent(fpr)} | {stored_text} |")
    out += ["", "## Stage 2", "", "| turn applied | share choosing the turn that undoes it |", "| --- | --- |"]
    out += [f"| {90 * t} | {percent(share)} |" for t, share in m.angle_share.items()]
    out.append("")
    out.append(f"Unturned photos left out of the queue: {percent(m.not_queued_share)}")
    out.append("")
    for name, summary in (("correct", m.confidence_correct), ("wrong", m.confidence_wrong)):
        if summary is None:
            out.append(f"Confidence of {name} proposals: none")
        else:
            out.append(
                f"Confidence of {name} proposals ({summary.count}): min {summary.low:.3f}, 10th {summary.p10:.3f}, "
                f"median {summary.median:.3f}, 90th {summary.p90:.3f}, max {summary.high:.3f}"
            )
    out += ["", "## Timing", ""]
    first = "n/a" if m.encode_first is None else f"{m.encode_first:.2f} s"
    out.append(f"- first encode (model load): {first}")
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
    Ten skips in a row, a connection failure, or a timeout end the run with `RunEndedError`.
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
                preview = fetch(asset_id)
                pngs = turned_pngs(preview)
                vectors = [timed(preview), *(timed(png) for png in pngs)]
            except ImmichError as error:
                if error.status is None:
                    raise RunEndedError("Immich could not be reached") from error
                reason = "immich refused the preview"
            except ImageDecodeError:
                reason = "undecodable preview"
            except MachineLearningAssetError:
                reason = "service refused the image"
            except MachineLearningServiceError as error:
                raise RunEndedError(f"The machine-learning service failed: {error}") from error
        if reason is not None:
            skipped[reason] = skipped.get(reason, 0) + 1
            in_a_row += 1
            if in_a_row >= SKIP_RUN_LIMIT:
                raise RunEndedError(f"{SKIP_RUN_LIMIT} assets in a row were skipped, so the run ends")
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
    dimensions = {vector.shape[0] for vector in as_fetched}
    if len(dimensions) != 1:
        raise RunEndedError("the service answered with more than one dimension")
    return Encodes(kept, np.stack(stored), np.stack(as_fetched), np.stack(turns), seconds, skipped)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ml-url", help="the machine-learning service URL, else the admin config's URLs are tried")
    parser.add_argument("--model", help="the CLIP model name, else machineLearning.clip.modelName of the admin config")
    parser.add_argument("--sample", type=int, default=DEFAULT_SAMPLE, help="assets to sample (default %(default)s)")
    parser.add_argument("--seed", type=int, default=0, help="seed of the sample and the held-out split")
    parser.add_argument("--out", type=Path, help="write the Markdown report here, else print it")
    return parser


def write_report(path: Path, text: str) -> None:
    """Write the report beside its target, then rename it over, so an interrupt leaves no half file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".clip-spike-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        Path(temp).replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            Path(temp).unlink()
        raise


def setting(config: dict[str, Any], *path: str) -> Any:
    """A nested value of the admin config, None where any step is absent."""
    value: Any = config
    for key in path:
        if not isinstance(value, dict):
            return None
        value = cast("dict[str, Any]", value).get(key)
    return value


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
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
        for name in ("machineLearning.enabled", "machineLearning.clip.enabled"):
            if setting(config, *name.split(".")) is not True:
                print(f"The setting {name} is off, so there is nothing to encode with", file=sys.stderr)
                return 1
        model = args.model or setting(config, "machineLearning", "clip", "modelName")
        if not isinstance(model, str) or not model:
            print("No CLIP model name: pass --model", file=sys.stderr)
            return 1
        urls = setting(config, "machineLearning", "urls")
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
        report = render(measure(encodes, args.seed), model, len(ids), encodes.skipped, time.perf_counter() - started)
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
