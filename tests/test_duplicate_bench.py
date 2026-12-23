"""The duplicate benchmark's scoring, cutoffs, refusals, and report on synthetic images, and its command line."""

import csv
import importlib
import io
import json
import math
import re
import statistics
import subprocess
import sys
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import numpy as np
import pytest
from numpy.typing import NDArray
from PIL import Image, ImageEnhance
from synthetic_images import render_scene

from immich_merge.immich_client import ImageBytes, ImmichError
from immich_merge.postgres_source import EmbeddingChunk

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "duplicate_bench.py"


@pytest.fixture
def bench(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return importlib.import_module("duplicate_bench")


def asset(number: int) -> str:
    return str(uuid.UUID(int=number + 1))


def line(first: str, second: str, category: str) -> str:
    return json.dumps({"first": first, "second": second, "category": category})


def scene(seed: int = 1) -> Image.Image:
    return render_scene(seed, 320, 240)


def jpeg(image: Image.Image, quality: int = 90) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=quality)
    return buffer.getvalue()


def scores(bench: ModuleType, first: Image.Image, second: Image.Image) -> Any:
    clip = np.ones(4, dtype=np.float32)
    return bench.score_pair(
        bench.Pair(asset(0), asset(1), "identical"),
        bench.extract(first, clip, {}),
        bench.extract(second, clip, {}),
    )


def graded(image: Image.Image) -> Image.Image:
    return ImageEnhance.Color(ImageEnhance.Brightness(image).enhance(1.2)).enhance(0.3)


@pytest.mark.parametrize(
    "copy",
    [
        lambda image: image.copy(),
        lambda image: image.resize((160, 120), Image.Resampling.LANCZOS),
        lambda image: Image.open(io.BytesIO(jpeg(image, 60))).convert("RGB"),
        graded,
        lambda image: image.transpose(Image.Transpose.ROTATE_90),
        lambda image: image.transpose(Image.Transpose.ROTATE_180),
        lambda image: image.transpose(Image.Transpose.ROTATE_270),
    ],
    ids=["copy", "resized", "recompressed", "graded", "turned 90", "turned 180", "turned 270"],
)
def test_a_copy_outscores_an_unrelated_photo_on_every_pixel_method(
    bench: ModuleType, copy: Callable[[Image.Image], Image.Image]
) -> None:
    original = scene(1)
    found = scores(bench, copy(original), original)
    other = scores(bench, scene(2), original)
    for method in bench.VERIFIED_METHODS:
        assert found.scores[method] > 0.9
        assert found.scores[method] > other.scores[method]


@pytest.mark.parametrize("degrees", [90, 180, 270])
def test_the_color_of_a_turned_copy_is_compared_at_the_turn_that_matches(bench: ModuleType, degrees: int) -> None:
    original = scene(1)
    turn = bench.CLOCKWISE[degrees]
    assert scores(bench, original.transpose(turn), original).color < 0.01
    assert scores(bench, graded(original), original).color > 0.03


def test_a_uniform_image_has_no_correlation_and_a_fixed_hash(bench: ModuleType) -> None:
    flat, other = Image.new("RGB", (64, 48), (90, 90, 90)), Image.new("RGB", (64, 48), (200, 200, 200))
    against_scene = scores(bench, flat, scene())
    assert against_scene.scores["signature"] == 0.0
    both = scores(bench, flat, other)
    assert both.scores["signature"] == 0.0
    assert both.scores["hash"] == 1.0
    assert both.scores["mean"] == 0.5
    assert both.color == pytest.approx(110 / 255)


def test_each_scoring_function_on_known_arrays(bench: ModuleType) -> None:
    ramp = np.arange(1024, dtype=np.float32).reshape(32, 32)
    assert bench.correlation(ramp, ramp * 2 + 3) == pytest.approx(1.0)
    assert bench.correlation(ramp, -ramp) == pytest.approx(-1.0)
    assert bench.correlation(ramp, np.full((32, 32), 5, np.float32)) == 0.0
    bits = bench.perceptual_hash(bench.gray_square(scene()))
    assert bits.shape == (63,)
    assert bench.hash_similarity(bits, bits) == 1.0
    assert bench.hash_similarity(bits, ~bits) == 0.0
    black, white = np.zeros((32, 32, 3), np.float32), np.full((32, 32, 3), 255, np.float32)
    assert bench.color_difference(black, white) == 1.0


def test_the_hash_bits_match_the_double_sum_form_of_the_dct(bench: ModuleType) -> None:
    signature = np.random.default_rng(3).integers(0, 256, (32, 32)).astype(np.float32)
    values = signature.tolist()
    waves = [[math.cos(math.pi * (2 * n + 1) * k / 64) for n in range(32)] for k in range(8)]
    block = [
        sum(values[y][x] * waves[u][y] * waves[v][x] for y in range(32) for x in range(32))
        for u in range(8)
        for v in range(8)
    ][1:]
    middle = statistics.median(block)
    assert bench.perceptual_hash(signature).tolist() == [value > middle for value in block]


def test_clip_is_the_cosine_of_the_stored_vectors(bench: ModuleType) -> None:
    pair = bench.Pair(asset(0), asset(1), "identical")
    first = bench.extract(scene(), np.array([1, 0], np.float32), {})
    second = bench.extract(scene(), np.array([3, 4], np.float32), {})
    assert bench.score_pair(pair, first, second).scores["clip"] == pytest.approx(0.6)


def test_a_model_score_is_the_best_cosine_over_the_turns(bench: ModuleType) -> None:
    def encode(image: Image.Image) -> NDArray[np.float32]:
        """The corner colors tell the four turns apart."""
        corners = np.asarray(image.resize((2, 2), Image.Resampling.BOX), np.float32).ravel()
        centered = corners - corners.mean()
        return (centered / np.linalg.norm(centered)).astype(np.float32)

    original = scene()
    clip = np.ones(4, np.float32)
    encoders = {"sscd": encode}
    result = bench.score_pair(
        bench.Pair(asset(0), asset(1), "rotated"),
        bench.extract(original.transpose(Image.Transpose.ROTATE_90), clip, encoders),
        bench.extract(original, clip, encoders),
    )
    assert result.scores["sscd"] == pytest.approx(1.0)


def test_a_pair_scores_the_same_in_either_order(bench: ModuleType) -> None:
    def encode(image: Image.Image) -> NDArray[np.float32]:
        """Weighting the pixels by position makes the answer to a turned image more than a reordering."""
        pixels = np.asarray(image.convert("L").resize((4, 4), Image.Resampling.BOX), np.float32).ravel()
        weighted = (pixels - pixels.mean()) * np.arange(1, 17, dtype=np.float32)
        return (weighted / np.linalg.norm(weighted)).astype(np.float32)

    clip = np.ones(4, np.float32)
    encoders = {"sscd": encode}
    for seed in range(1, 9):
        first = bench.extract(graded(scene(seed)).transpose(Image.Transpose.ROTATE_90), clip, encoders)
        second = bench.extract(scene(seed + 1), clip, encoders)
        forward = bench.score_pair(bench.Pair(asset(0), asset(1), "control"), first, second)
        backward = bench.score_pair(bench.Pair(asset(1), asset(0), "control"), second, first)
        assert forward.scores == pytest.approx(backward.scores)
        assert forward.color == pytest.approx(backward.color)


def row(bench: ModuleType, number: int, category: str, clip: float, value: float, color: float = 0.0) -> Any:
    scored = {"clip": clip, "hash": value, "signature": value, "mean": value}
    return bench.PairScores(bench.Pair(asset(2 * number), asset(2 * number + 1), category), scored, color)


def test_a_pair_is_caught_only_strictly_above_the_highest_control(bench: ModuleType) -> None:
    rows = [
        row(bench, 0, "control", 0.9, 0.5),
        row(bench, 1, "control", 0.6, 0.7),
        row(bench, 2, "resized", 0.99, 0.7),
        row(bench, 3, "resized", 0.99, 0.71),
    ]
    result = bench.catch(rows, "hash")
    assert result.cutoff == 0.7
    assert result.shares["resized"] == 0.5
    assert result.shares["control"] == 0.0
    assert result.shares["graded"] is None


def test_a_floor_drops_controls_from_the_cutoff_and_counts_pairs_under_it_as_missed(bench: ModuleType) -> None:
    rows = [
        row(bench, 0, "control", 0.60, 0.9),
        row(bench, 1, "control", 0.85, 0.5),
        row(bench, 2, "graded", 0.85, 0.6),
        row(bench, 3, "graded", 0.84, 1.0),
    ]
    assert bench.catch(rows, "hash").cutoff == 0.9
    floored = bench.catch(rows, "hash", 0.85)
    assert floored.cutoff == 0.5
    assert floored.shares["graded"] == 0.5


def test_with_no_control_left_every_pair_at_or_above_the_floor_is_caught(bench: ModuleType) -> None:
    rows = [
        row(bench, 0, "control", 0.5, 1.0),
        row(bench, 1, "identical", 0.99, 0.0),
        row(bench, 2, "identical", 0.5, 1.0),
    ]
    result = bench.catch(rows, "mean", 0.95)
    assert result.cutoff is None
    assert result.shares["identical"] == 0.5
    assert "| mean | 0.95 | none (few) | 50.0% |" in bench.render(rows)


@pytest.mark.parametrize(("at_floor", "marked"), [(100, False), (99, True), (0, True)])
def test_a_floor_with_few_controls_is_marked_though_the_controls_are_many(
    bench: ModuleType, at_floor: int, marked: bool
) -> None:
    rows = [row(bench, i, "control", 0.99 if i < at_floor else 0.5, 0.1) for i in range(200)]
    rows.append(row(bench, 200, "resized", 0.99, 0.9))
    text = bench.render(rows)
    lines = [one for one in text.splitlines() if one.startswith("| hash | ")]
    assert [bench.FEW_MARK in one for one in lines] == [False, *[marked] * len(bench.FLOORS)]
    assert text.count("so the share may be optimistic") == int(marked)
    assert "Every cutoff rests on few control pairs." not in text


def test_the_share_of_graded_pairs_above_the_ungraded_color_differences(bench: ModuleType) -> None:
    rows = [row(bench, i, category, 1, 1, 0.01) for i, category in enumerate(bench.UNGRADED)]
    rows += [row(bench, 10, "graded", 1, 1, 0.01), row(bench, 11, "graded", 1, 1, 0.2)]
    rows += [row(bench, 12, "control", 0, 0, 0.9)]
    assert bench.graded_above_ungraded(rows) == 0.5
    assert bench.graded_above_ungraded(rows[:3]) is None


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ("{", "not JSON"),
        ("[" * 100_000, "not JSON"),
        ("[1]", "not an object"),
        (json.dumps({"first": asset(1), "second": asset(2)}), "category is missing"),
        (
            json.dumps({"first": asset(1), "second": asset(2), "category": "resized", "note": "x"}),
            "unknown field",
        ),
        (line(asset(1), asset(2), "mirrored"), "category is not one of"),
        (line("not-an-id", asset(2), "resized"), "not a UUID"),
        (line(uuid.UUID(int=5).hex, asset(2), "resized"), "not a UUID"),
        (line(asset(2), asset(2), "resized"), "one asset with itself"),
        (line(asset(0).upper(), asset(9), "resized"), "listed twice"),
        (line(asset(9), asset(0), "resized"), "listed twice"),
    ],
)
def test_a_bad_pair_line_exits_2_naming_the_line(
    bench: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], bad: str, message: str
) -> None:
    path = tmp_path / "pairs.jsonl"
    path.write_text(f"{line(asset(0), asset(9), 'control')}\n{bad}\n", encoding="utf-8")
    assert bench.run(bench.build_parser().parse_args(["--pairs", str(path)])) == 2
    named = capsys.readouterr().err
    assert "Line 2 of the pair file" in named
    assert message in named
    assert "Traceback" not in named


@pytest.mark.parametrize("content", [None, b"\xff\xfe", line(asset(0), asset(1), "resized").encode()])
def test_a_pair_file_with_no_control_or_that_cannot_be_read_exits_2(
    bench: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], content: bytes | None
) -> None:
    path = tmp_path / "pairs.jsonl"
    if content is not None:
        path.write_bytes(content)
    assert bench.run(bench.build_parser().parse_args(["--pairs", str(path)])) == 2
    assert "pair file" in capsys.readouterr().err


def test_missing_settings_are_named_and_no_admin_key_is_asked_for(
    bench: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("IMMICH_URL", "IMMICH_API_KEY", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(f"{name}_FILE", raising=False)
    path = tmp_path / "pairs.jsonl"
    path.write_text(line(asset(0), asset(1), "control"), encoding="utf-8")
    assert bench.run(bench.build_parser().parse_args(["--pairs", str(path)])) == 2
    named = capsys.readouterr().err
    for name in ("IMMICH_URL", "IMMICH_API_KEY", "DATABASE_URL"):
        assert name in named
    assert "ADMIN" not in named


def test_a_model_without_openvino_exits_2_naming_how_to_add_it(
    bench: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "openvino", None)
    path = tmp_path / "pairs.jsonl"
    path.write_text(line(asset(0), asset(1), "control"), encoding="utf-8")
    args = bench.build_parser().parse_args(["--pairs", str(path), "--model", "sscd=model.onnx"])
    assert bench.run(args) == 2
    assert "uv run --with openvino" in capsys.readouterr().err


def fake_openvino(output: NDArray[np.float32], seen: list[tuple[str, str]]) -> SimpleNamespace:
    def compile_model(model: str, device: str, options: dict[str, object]) -> SimpleNamespace:
        assert options == {}
        seen.append((model, device))
        request = SimpleNamespace(infer=lambda _inputs: [output, output * -1])
        return SimpleNamespace(create_infer_request=lambda: request)

    return SimpleNamespace(Core=lambda: SimpleNamespace(read_model=lambda path: path, compile_model=compile_model))


def test_a_model_is_compiled_for_the_cpu_and_its_first_output_is_normalized(
    bench: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "model.xml"
    path.write_text("synthetic", encoding="utf-8")
    seen: list[tuple[str, str]] = []
    monkeypatch.setitem(sys.modules, "openvino", fake_openvino(np.array([[3.0, 4.0]], np.float32), seen))
    encode = bench.make_encoder("sscd", bench.load_model(path))
    assert encode(scene()).tolist() == pytest.approx([0.6, 0.8])
    assert seen == [(str(path), "CPU")]
    with pytest.raises(bench.InputError, match="no model file"):
        bench.load_model(tmp_path / "absent.xml")


def test_an_output_that_is_not_one_vector_ends_the_run(bench: ModuleType) -> None:
    encode = bench.make_encoder("dinov2", lambda _batch: np.zeros((1, 5, 8), np.float32))
    with pytest.raises(bench.RunEndedError, match="not one vector"):
        encode(scene())


@pytest.mark.parametrize("value", ["sscd", "other=model.onnx", "sscd=model.pt"])
def test_a_model_argument_that_names_no_known_model_file_is_refused(bench: ModuleType, value: str) -> None:
    with pytest.raises(SystemExit) as refused:
        bench.build_parser().parse_args(["--pairs", "p", "--model", value])
    assert refused.value.code == 2


@pytest.mark.parametrize(("name", "edge"), [("sscd", 288), ("dinov2", 224)])
def test_preprocessing_gives_one_normalized_nchw_image(bench: ModuleType, name: str, edge: int) -> None:
    batch = bench.PREPROCESS[name](Image.new("RGB", (400, 300), (255, 0, 51)))
    assert batch.shape == (1, 3, edge, edge)
    assert batch.dtype == np.float32
    expected = [(1.0 - 0.485) / 0.229, (0.0 - 0.456) / 0.224, (0.2 - 0.406) / 0.225]
    for channel, value in enumerate(expected):
        assert batch[0, channel] == pytest.approx(np.full((edge, edge), value), abs=1e-5)


@pytest.mark.parametrize("portrait", [False, True])
def test_dinov2_resizes_the_short_edge_to_256_and_takes_the_center(bench: ModuleType, portrait: bool) -> None:
    """A 1000x500 image becomes 512x256, so the crop starts at (144, 16) and the block lands inside it.

    The block spans x 400 to 500 and y 100 to 200.
    In the crop that is x 61 to 112 and y 35 to 86.
    """
    image = Image.new("RGB", (1000, 500), (255, 255, 255))
    image.paste((0, 0, 0), (400, 100, 500, 200))
    if portrait:
        image = image.transpose(Image.Transpose.TRANSPOSE)
    red = bench.preprocess_dinov2(image)[0, 0]
    if portrait:
        red = red.T
    black, white = (0.0 - 0.485) / 0.229, (1.0 - 0.485) / 0.229
    for x, y in [(65, 40), (86, 61), (108, 82)]:
        assert red[y, x] == pytest.approx(black, abs=1e-5)
    for x, y in [(56, 61), (117, 61), (86, 30), (86, 91)]:
        assert red[y, x] == pytest.approx(white, abs=1e-5)


@pytest.mark.parametrize("portrait", [False, True])
def test_sscd_resizes_the_whole_image_and_crops_nothing(bench: ModuleType, portrait: bool) -> None:
    image = Image.new("RGB", (576, 288), (255, 255, 255))
    image.paste((0, 0, 0), (0, 0, 40, 288))
    image.paste((0, 0, 0), (536, 0, 576, 288))
    if portrait:
        image = image.transpose(Image.Transpose.TRANSPOSE)
    red = bench.preprocess_sscd(image)[0, 0]
    if portrait:
        red = red.T
    black, white = (0.0 - 0.485) / 0.229, (1.0 - 0.485) / 0.229
    for x, value in [(8, black), (144, white), (280, black)]:
        assert red[:, x] == pytest.approx(np.full(288, value), abs=1e-5)


def stored(ids: Sequence[str]) -> dict[str, NDArray[np.float32]]:
    return {asset_id: np.ones(4, np.float32) for asset_id in ids}


def test_each_asset_is_fetched_once_and_one_that_fails_on_its_own_is_skipped(bench: ModuleType) -> None:
    ids = [asset(i) for i in range(5)]
    fetched: list[str] = []
    preview = jpeg(scene())

    def fetch(asset_id: str) -> bytes:
        fetched.append(asset_id)
        if asset_id == ids[1]:
            raise ImmichError("gone", 404)
        return b"not an image" if asset_id == ids[2] else preview

    reported: list[int] = []
    features, skipped = bench.collect(
        ids, lambda chunk: stored(chunk[:4]), fetch, {}, lambda done, _total: reported.append(done)
    )
    assert fetched == ids[:4]
    assert list(features) == [ids[0], ids[3]]
    assert skipped == {"immich refused the preview": 1, "undecodable preview": 1, bench.NOT_READ: 1}
    assert reported == [1, 2, 3, 4, 5]


def test_an_immich_failure_with_no_status_ends_the_run(bench: ModuleType) -> None:
    def fetch(_asset_id: str) -> bytes:
        raise ImmichError("Immich is unreachable: ConnectError")

    with pytest.raises(bench.RunEndedError, match="Immich failed"):
        bench.collect([asset(0)], stored, fetch, {})


def test_ten_skips_in_a_row_end_the_run_but_a_success_resets_the_count(bench: ModuleType) -> None:
    ids = [asset(i) for i in range(19)]
    preview = jpeg(scene())

    def fetch(asset_id: str) -> bytes:
        if asset_id != ids[9]:
            raise ImmichError("gone", 404)
        return preview

    _, skipped = bench.collect(ids, stored, fetch, {})
    assert skipped == {"immich refused the preview": 18}
    with pytest.raises(bench.RunEndedError, match="in a row"):
        bench.collect([*ids, asset(19)], stored, fetch, {})


def test_assets_left_out_of_the_read_neither_end_the_run_nor_reset_the_count(bench: ModuleType) -> None:
    preview = jpeg(scene())
    left_out = [asset(i) for i in range(12)]
    good = [asset(100), asset(101)]

    def read_all_but_left_out(chunk: Sequence[str]) -> dict[str, NDArray[np.float32]]:
        return stored([one for one in chunk if one not in left_out])

    features, skipped = bench.collect([*left_out, *good], read_all_but_left_out, lambda _asset: preview, {})
    assert list(features) == good
    assert skipped == {bench.NOT_READ: 12}

    def refuse(_asset_id: str) -> bytes:
        raise ImmichError("gone", 404)

    refused = [asset(i) for i in range(200, 210)]
    with pytest.raises(bench.RunEndedError, match="in a row"):
        bench.collect([*refused[:5], left_out[0], *refused[5:]], read_all_but_left_out, refuse, {})


def test_the_report_holds_no_count_id_or_path(bench: ModuleType) -> None:
    """Every CLIP score is above each floor, so no cutoff here rests on few controls."""
    sizes = {"identical": 41, "resized": 43, "graded": 47, "rotated": 53, "control": 137}
    rows: list[Any] = []
    for category, size in sizes.items():
        for _ in range(size):
            value = 0.2 if category == "control" else 0.9
            rows.append(row(bench, len(rows), category, 0.99, value))
    text = bench.render(rows)
    for scored in rows:
        assert scored.pair.first not in text
        assert scored.pair.second not in text
    for count in (*sizes.values(), len(rows), 2 * len(rows)):
        assert not re.search(rf"(?<![\d.]){count}(?![\d.])", text)
    assert "/" not in text.replace("n/a", "")
    assert "rest on" not in text
    assert "rests on" not in text
    assert text.isascii()


@pytest.mark.parametrize(
    ("identical", "controls", "few_identical", "few_controls"),
    [(29, 100, True, False), (30, 99, False, True), (0, 100, False, False)],
)
def test_few_pairs_are_said_without_the_number(
    bench: ModuleType, identical: int, controls: int, few_identical: bool, few_controls: bool
) -> None:
    rows = [row(bench, i, "identical", 1, 1) for i in range(identical)]
    rows += [row(bench, identical + i, "control", 0, 0) for i in range(controls)]
    text = bench.render(rows)
    assert ("The `identical` rates rest on few pairs." in text) is few_identical
    assert ("Every cutoff rests on few control pairs." in text) is few_controls
    assert "| resized | n/a | n/a | n/a |" in text


def fake_library(bench: ModuleType, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Stand in for Immich and its database, holding assets 0 to 3, and return the record of the client's closing."""
    monkeypatch.setenv("IMMICH_URL", "http://immich.example")
    monkeypatch.setenv("IMMICH_API_KEY", "synthetic")
    monkeypatch.setenv("DATABASE_URL", "postgresql://db.example/immich")
    images = {asset(0): scene(1), asset(1): scene(1).resize((160, 120)), asset(2): scene(2), asset(3): scene(3)}
    closed: list[bool] = []

    def asset_image(asset_id: str, size: str, edited: bool = False) -> ImageBytes:
        assert (size, edited) == ("preview", True)
        if asset_id not in images:
            raise ImmichError("gone", 404)
        return ImageBytes(jpeg(images[asset_id]), "image/jpeg")

    client = SimpleNamespace(
        my_user=lambda: {"id": asset(100)}, asset_image=asset_image, close=lambda: closed.append(True)
    )
    monkeypatch.setattr(bench, "ImmichClient", lambda _url, _key: client)

    def read(ids: Sequence[str]) -> EmbeddingChunk:
        return EmbeddingChunk(list(ids), np.stack([np.eye(8, dtype=np.float32)[uuid.UUID(i).int] for i in ids]))

    monkeypatch.setattr(bench, "SmartSearchReads", lambda _url, _owner: SimpleNamespace(read=read))
    return closed


def test_a_run_with_no_usable_control_exits_1_with_the_scores_and_no_report(
    bench: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_library(bench, monkeypatch)
    pairs = tmp_path / "pairs.jsonl"
    pairs.write_text(
        f"{line(asset(0), asset(1), 'resized')}\n{line(asset(2), asset(4), 'control')}\n", encoding="utf-8"
    )
    out, table = tmp_path / "report.md", tmp_path / "scores.csv"
    args = ["--pairs", str(pairs), "--out", str(out), "--scores", str(table)]
    assert bench.run(bench.build_parser().parse_args(args)) == 1
    assert "No control pair was usable" in capsys.readouterr().err
    assert not out.exists()
    with table.open(encoding="utf-8", newline="") as handle:
        assert [one["category"] for one in csv.DictReader(handle)] == ["resized"]
    assert bench.run(bench.build_parser().parse_args(["--pairs", str(pairs)])) == 1
    assert capsys.readouterr().out == ""


def test_a_run_writes_rates_to_the_report_ids_to_the_scores_and_counts_to_stderr(
    bench: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    closed = fake_library(bench, monkeypatch)
    pairs = tmp_path / "pairs.jsonl"
    pairs.write_text(
        "\n".join(
            [
                line(asset(0), asset(1), "resized"),
                line(asset(2), asset(3), "control"),
                line(asset(0), asset(4), "graded"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    out, table = tmp_path / "report.md", tmp_path / "scores.csv"
    args = ["--pairs", str(pairs), "--out", str(out), "--scores", str(table)]
    assert bench.run(bench.build_parser().parse_args(args)) == 0
    assert closed == [True]
    said = capsys.readouterr().err
    assert "Assets: 5 listed, 4 used, skipped: immich refused the preview 1" in said
    assert "Pairs, graded: 1 listed, 0 used" in said
    assert "| resized |" in out.read_text(encoding="utf-8")
    assert asset(0) not in out.read_text(encoding="utf-8")
    with table.open(encoding="utf-8", newline="") as handle:
        held = list(csv.DictReader(handle))
    assert [(one["first"], one["category"]) for one in held] == [(asset(0), "resized"), (asset(2), "control")]
    assert float(held[0]["hash"]) > float(held[1]["hash"])


def test_help_lists_every_option_and_says_the_scores_file_holds_ids() -> None:
    done = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0
    for option in ("--pairs", "--model", "--out", "--scores"):
        assert option in done.stdout
    assert "outside the repository" in " ".join(done.stdout.split())


def test_the_engines_are_scored_in_a_second_pass_over_the_ordered_pair(bench: ModuleType) -> None:
    first, second, gone = asset(0), asset(1), asset(2)
    preview = jpeg(scene())
    fetched: list[str] = []

    def fetch(asset_id: str) -> bytes:
        fetched.append(asset_id)
        if asset_id == gone:
            raise ImmichError("gone", 404)
        return preview

    rows = [
        bench.PairScores(bench.Pair(second, first, "identical"), {"clip": 1.0}, 0.0),
        bench.PairScores(bench.Pair(first, gone, "control"), {"clip": 0.5}, 0.0),
    ]
    scored, skipped = bench.score_engines(rows, fetch)
    assert [row.pair for row in scored] == [rows[0].pair]
    assert set(scored[0].scores) == {"clip", *bench.ENGINE_METHODS}
    assert fetched[:2] == [first, second]
    assert skipped == {"immich refused the preview": 1}


def test_the_report_holds_a_row_for_each_engine(bench: ModuleType) -> None:
    rows = [row(bench, 0, "control", 0.9, 0.1), row(bench, 1, "cropped", 0.9, 0.9)]
    rows = [bench.PairScores(one.pair, {**one.scores, "alignment": one.scores["mean"]}, 0.0) for one in rows]
    text = bench.render(rows, engines=bench.ENGINE_METHODS)
    assert "| alignment | none | 0.1000 (few) | n/a | n/a | n/a | 100.0% |" in text
