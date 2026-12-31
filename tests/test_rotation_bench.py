"""The rotation model benchmark: its preprocessing, methods, report, and command line, on synthetic photos."""

import gzip
import hashlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
import rotation_bench as bench
from bench_common import RunEndedError
from numpy.typing import ArrayLike, NDArray
from PIL import Image
from rotation_bench import Photo

from immich_merge.background_scan import ScanEndedError
from immich_merge.media import CLOCKWISE

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "rotation_bench.py"

FAKE_RUNTIME = '''
"""Stands in for ONNX Runtime: the brightest edge of the picture is its top, and it says how far that was turned."""
import os
import time
from pathlib import Path

import numpy as np


class SessionOptions:
    pass


class Input:
    name = "pixels"


class InferenceSession:
    def __init__(self, path, options, providers):
        assert providers == ["CPUExecutionProvider"]
        assert options.intra_op_num_threads >= 1

    def get_inputs(self):
        return [Input()]

    def run(self, outputs, feed):
        if started := os.environ.get("FAKE_STARTED"):
            Path(started).touch()
            time.sleep(0.2)
        gray = feed["pixels"][0].mean(axis=0)
        third = len(gray) // 3
        edges = [gray[:third].mean(), gray[:, -third:].mean(), gray[-third:].mean(), gray[:, :third].mean()]
        answer = np.full((1, 4), 0.01, dtype=np.float32)
        answer[0, int(np.argmax(edges))] = 0.97
        return [answer]
'''


def photo(image_id: str, turn: int = 0, source: str = "https://photos.example/x") -> Photo:
    return Photo(image_id, "test", turn, "https://license.example", "A Photographer", source)


def scene(turn: int = 0, exif: int | None = None) -> bytes:
    """A dark JPEG with a bright sky, stored so that it needs `turn` degrees clockwise to be upright."""
    image = Image.new("RGB", (96, 96), (20, 20, 20))
    image.paste((250, 250, 250), (0, 0, 96, 32))
    if turn:
        image = image.transpose(CLOCKWISE[360 - turn])
    buffer = io.BytesIO()
    tags = Image.Exif()
    if exif is not None:
        tags[0x0112] = exif
    image.save(buffer, format="JPEG", quality=95, exif=tags)
    return buffer.getvalue()


def sure(*turns: int) -> NDArray[np.float64]:
    """The answers of a model that is right about photos needing these quarter turns, whatever turn was applied."""
    answers = np.full((len(turns), 4, 4), 0.01)
    for row, turn in enumerate(turns):
        for applied in range(4):
            answers[row, applied, (turn - applied) % 4] = 0.97
    return answers


def store(cache: Path, photos: list[Photo], contents: list[bytes]) -> Path:
    """Write a photo list and put its photos in the cache, so no test reaches the photo host."""
    listed = cache.parent / "photos.jsonl"
    entries = "".join(json.dumps(vars(entry)) + "\n" for entry in photos)
    listed.write_text(entries, encoding="ascii")
    (cache / "photos").mkdir(parents=True)
    for entry, content in zip(photos, contents, strict=True):
        (cache / "photos" / f"{entry.image_id}.jpg").write_bytes(content)
    return listed


def write_table(table: Path, *files: Path) -> None:
    """A table of known downloads that lists these files as they are now."""
    rows = [{"file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()} for path in files]
    table.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def fake_environment(folder: Path, **extra: str) -> dict[str, str]:
    """An environment where `import onnxruntime` finds the fake."""
    folder.mkdir()
    (folder / "onnxruntime.py").write_text(FAKE_RUNTIME, encoding="utf-8")
    return {**os.environ, "PYTHONPATH": str(folder), **extra}


def run_script(*arguments: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *arguments], capture_output=True, text=True, timeout=120, env=env
    )


def test_a_letterbox_keeps_the_shape_and_pads_with_the_fill() -> None:
    kind = bench.ModelKind(40, "letterbox", "probabilities", True, fill=(255, 0, 0), mean=(0, 0, 0), std=(1, 1, 1))
    batch = bench.prepare(Image.new("RGB", (80, 40), (0, 0, 255)), kind)
    assert batch.shape == (1, 3, 40, 40)
    assert batch.dtype == np.float32
    assert batch[0, :, 0, 20].tolist() == [1, 0, 0]
    assert batch[0, :, 9, 20].tolist() == [1, 0, 0]
    assert batch[0, :, 10, 0].tolist() == [0, 0, 1]
    assert batch[0, :, 30, 20].tolist() == [1, 0, 0]


def test_a_squash_shows_the_ends_that_a_short_edge_resize_cuts_off() -> None:
    image = Image.new("RGB", (120, 40), (0, 0, 0))
    image.paste((255, 255, 255), (0, 0, 40, 40))
    kinds = [
        bench.ModelKind(36, fit, "probabilities", True, resize=40, mean=(0, 0, 0), std=(1, 1, 1))
        for fit in ("squash", "short")
    ]
    squashed, short = (bench.prepare(image, kind)[0, 0] for kind in kinds)
    assert squashed.shape == short.shape == (36, 36)
    assert squashed[18, 0] > 0.9
    assert short.max() < 0.1


def test_pixels_are_normalized_by_the_kind() -> None:
    kind = bench.KINDS["rightwayup-fast"]
    batch = bench.prepare(Image.new("RGB", (10, 10), (255, 255, 255)), kind)
    assert batch[0, :, 0, 0] == pytest.approx((1 - np.array(kind.mean)) / np.array(kind.std), abs=1e-5)


@pytest.mark.parametrize(
    ("answer", "applied", "output", "needed"),
    [
        ("probabilities", True, [0.1, 0.7, 0.1, 0.1], 3),
        ("probabilities", False, [0.1, 0.7, 0.1, 0.1], 1),
        ("logits", False, [0.0, 1.0, 9.0, 1.0], 2),
        ("degrees", True, np.eye(360)[92], 3),
        ("degrees", True, np.eye(360)[350], 0),
        ("degrees", False, np.eye(360)[268], 3),
    ],
)
def test_an_answer_becomes_the_turn_needed(answer: str, applied: bool, output: ArrayLike, needed: int) -> None:
    kind = bench.ModelKind(8, "letterbox", answer, applied)
    row = bench.needed_probabilities(np.array([output]), kind)
    assert row.argmax() == needed
    assert row.sum() == pytest.approx(1)


@pytest.mark.parametrize(
    "output",
    [[0.5, 0.5], [np.nan, 0, 0, 1], [0, 0, 0, 0], [-0.5, 0.5, 0.5, 0.5], [2, 1, 1, 1], [0.2, 0.1, 0.1, 0.1]],
)
def test_an_answer_that_is_not_four_probabilities_ends_the_run(output: list[float]) -> None:
    kind = bench.ModelKind(8, "letterbox", "probabilities", True)
    with pytest.raises(RunEndedError, match="4 numbers"):
        bench.needed_probabilities(np.array([output]), kind)


@pytest.mark.parametrize("degrees", [{0: 2.0, 90: 1.0}, {0: 0.3, 90: 0.2}])
def test_an_answer_that_is_not_360_probabilities_ends_the_run(degrees: dict[int, float]) -> None:
    kind = bench.ModelKind(8, "letterbox", "degrees", True)
    output = np.zeros(360)
    output[list(degrees)] = list(degrees.values())
    with pytest.raises(RunEndedError, match="360 numbers"):
        bench.needed_probabilities(output, kind)


@pytest.mark.parametrize("output", [[1.01, 0, 0, 0], [0.99, 0, 0, 0], [0.7, 0.1, 0.1, 0.11]])
def test_an_answer_off_by_rounding_is_scaled_to_probabilities(output: list[float]) -> None:
    kind = bench.ModelKind(8, "letterbox", "probabilities", True)
    assert bench.needed_probabilities(np.array([output]), kind).sum() == pytest.approx(1)


def test_the_tested_photos_are_the_held_out_upright_ones_and_every_turned_one() -> None:
    photos = [*(photo(f"u{i:02}") for i in range(20)), photo("t1", 90)]
    tested = [entry.image_id for entry in bench.tested_photos(photos, seed=0)]
    assert tested == ["u02", "u04", "u06", "u19", "t1"]


def test_the_held_out_share_is_by_id_deterministic_and_order_free() -> None:
    ids = [f"photo{i}" for i in range(50)]
    held = bench.held_out(ids, 7)
    assert len(held) == 10
    assert held <= set(ids)
    assert bench.held_out(list(reversed(ids)), 7) == held
    assert bench.held_out(ids, 8) != held
    assert bench.held_out([i for i in ids for _ in range(4)], 7) == held


@pytest.mark.parametrize(("ids", "count"), [([], 0), (["a"], 0), (["a", "b"], 1)])
def test_a_tiny_set_holds_one_out_where_another_stays(ids: list[str], count: int) -> None:
    assert len(bench.held_out(ids, 0)) == count


def test_zero_probabilities_do_not_break_the_four_looks_and_a_tie_is_upright() -> None:
    zeros = np.zeros((1, 4, 4))
    zeros[:, :, 0] = 1.0
    assert np.isfinite(bench.turn_probabilities(zeros)).all()
    flat = np.full((1, 4, 4), 0.25)
    assert bench.turn_probabilities(flat).tolist() == [[0.25, 0.25, 0.25, 0.25]]
    assert bench.four_looks(flat).tolist() == [0]
    with pytest.raises(ValueError, match="shape"):
        bench.turn_probabilities(np.ones((2, 3, 4)))


def photo_list(path: Path, photos: list[Photo]) -> str:
    text = "".join(json.dumps(vars(entry)) + "\n" for entry in photos)
    path.write_text(text, encoding="ascii")
    return text


def test_the_photo_list_reads_back_and_a_bad_one_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "photos.jsonl"
    named = Photo("a2", "test", 90, "https://license.example", "\u5199\u771f\u5bb6 \u00e9", "https://photos.example/x")
    photos = [photo("a1"), named]
    good = photo_list(path, photos)
    assert bench.read_photos(path) == photos
    for bad, reason in (
        (good.replace("image_id", "id"), "not a photo list"),
        ("image_id,subset\n", "not a photo list"),
        (good.replace("a2", "a1"), "twice"),
        (good.replace("a2", "../a2"), "letters and digits"),
    ):
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(RunEndedError, match=reason):
            bench.read_photos(path)


def test_the_committed_photo_list_reads() -> None:
    photos = bench.read_photos(SCRIPT.with_name("turn_classifier_photos.jsonl"))
    assert {entry.turn for entry in photos} == {0, 90, 180, 270}


def fetch_with(
    folder: Path, handler: Callable[[httpx.Request], httpx.Response], calls: list[str] | None = None
) -> bytes:
    def answer(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(str(request.url))
        return handler(request)

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        return bench.fetch_photo(http, photo("a1"), folder)


def test_a_photo_is_downloaded_once(tmp_path: Path) -> None:
    calls: list[str] = []
    for _ in range(2):
        assert fetch_with(tmp_path, lambda _r: httpx.Response(200, content=b"jpeg"), calls) == b"jpeg"
    assert calls == [f"{bench.PHOTO_HOST}/test/a1.jpg"]


def test_a_refused_photo_is_skipped_and_a_failed_host_ends_the_run(tmp_path: Path) -> None:
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with pytest.raises(bench.AssetSkippedError):
        fetch_with(tmp_path, lambda _r: httpx.Response(404))
    with pytest.raises(ScanEndedError, match="503"):
        fetch_with(tmp_path, lambda _r: httpx.Response(503))
    with pytest.raises(ScanEndedError, match="ConnectError"):
        fetch_with(tmp_path, unreachable)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("exif", [b"Exif\0\0XXXXXXXXXXXX", b"Exif\0\0II*\0"])
def test_a_photo_with_malformed_exif_is_skipped(exif: bytes) -> None:
    """The JPEG states a density, since Pillow reads the EXIF on opening one that does not."""
    buffer = io.BytesIO()
    Image.new("RGB", (8, 6), "navy").save(buffer, format="JPEG", dpi=(72, 72), exif=exif)
    with pytest.raises(bench.AssetSkippedError):
        bench.check_orientation(buffer.getvalue())


def test_bytes_that_are_no_picture_are_skipped_by_the_orientation_check() -> None:
    with pytest.raises(bench.AssetSkippedError):
        bench.check_orientation(b"not an image")


def test_answering_skips_a_photo_that_fails_alone_and_resumes(tmp_path: Path) -> None:
    images = {"a1": scene(), "a2": b"not an image", "a3": scene(exif=6), "a4": scene(exif=1)}
    photos = [photo(image_id) for image_id in images]
    looks: list[tuple[int, int]] = []

    def fetch(entry: Photo) -> bytes:
        if entry.image_id != "a2":
            bench.check_orientation(images[entry.image_id])
        return images[entry.image_id]

    def answer(image: Image.Image) -> NDArray[np.float32]:
        looks.append(image.size)
        return np.full(4, 0.25, dtype=np.float32)

    def path_of(image_id: str) -> Path:
        return tmp_path / f"{image_id}.npy"

    def run() -> dict[str, int]:
        return bench.answer_photos(photos, fetch, answer, path_of, 2)

    assert run() == {"EXIF orientation": 1, "undecodable photo": 1}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a1.npy", "a4.npy"]
    assert len(looks) == 8
    run()
    assert len(looks) == 8
    kept, turns = bench.load_turns(photos, path_of)
    assert [entry.image_id for entry in kept] == ["a1", "a4"]
    assert turns.shape == (2, 4, 4)


def test_a_thumbnail_has_a_short_edge_of_250_and_never_grows() -> None:
    def size(width: int, height: int) -> tuple[int, int]:
        buffer = io.BytesIO()
        Image.new("RGB", (width, height)).save(buffer, format="PNG")
        with Image.open(io.BytesIO(bench.thumbnail(buffer.getvalue()))) as small:
            assert small.format == "WEBP"
            return small.size

    assert size(1000, 500) == (500, 250)
    assert size(100, 200) == (100, 200)


def test_a_turned_copy_is_the_same_answers_read_from_another_turn() -> None:
    level = sure(0, 0)
    for turn in range(4):
        copies = bench.views(level, turn)
        assert bench.one_look(copies).tolist() == [(4 - turn) % 4] * 2
        assert bench.four_looks(copies).tolist() == [(4 - turn) % 4] * 2


def test_four_looks_outvote_one_wrong_look() -> None:
    answers = sure(0)
    answers[0, 0] = [0.2, 0.6, 0.1, 0.1]
    assert bench.one_look(answers).tolist() == [1]
    assert bench.four_looks(answers).tolist() == [0]


def test_the_first_pass_picks_the_photos_and_the_second_answers_them() -> None:
    then = np.array([2, 2])
    assert bench.first_pass(sure(1, 0), then, 0.25).tolist() == [2, 0]


def test_two_methods_that_differ_send_the_photo_to_review() -> None:
    decided = bench.agreement(np.array([0, 1, 2]), np.array([0, 1, 3]))
    assert decided.tolist() == [0, 1, bench.REVIEW]


def table_rows(report: str) -> dict[str, list[str]]:
    """The cells of each table row by its first cell, the last row of that name winning."""
    rows = [line.strip("| ").split(" | ") for line in report.splitlines() if line.startswith("| ")]
    return {cells[0]: cells[1:] for cells in rows}


def test_the_report_scores_each_method() -> None:
    sample = bench.Sample.of([photo("u1"), photo("u2"), photo("t1", 90), photo("t2", 180)])
    right = sure(0, 0, 1, 2)
    wrong = sure(0, 3, 1, 1)
    rows = table_rows(bench.render({"right": right, "wrong": wrong}, sample, "wrong", [("right", "wrong")]))

    assert rows["right, one look"] == ["1", "0.0%", "0.0%", "100.0%", "0.0%", "100.0%", "0.0%", "0.0%"]
    assert rows["wrong, four looks"] == ["4", "50.0%", "0.0%", "50.0%", "0.0%", "50.0%", "50.0%", "0.0%"]
    assert rows["right and wrong, one look"] == ["2", "0.0%", "50.0%", "50.0%", "50.0%", "50.0%", "0.0%", "50.0%"]
    behind = rows["wrong first, then right, four looks"]
    assert behind[0] == "4 on a candidate"
    assert behind[1:4] == ["0.0%", "0.0%", "83.3%"]


def test_the_classifier_measures_are_shares_of_each_group() -> None:
    answers = sure(0, 0, 1, 2, 2)
    answers[1, 0] = [0.1, 0.7, 0.1, 0.1]
    answers[3, 0] = [0.5, 0.1, 0.3, 0.1]
    answers[4, 0] = [0.3, 0.4, 0.2, 0.1]
    needed = [photo("t1", 90), photo("t2", 270), photo("t3", 180)]
    sample = bench.Sample.of([photo("u1"), photo("u2"), *needed])
    row = bench.classifier_row("run", answers, sample, 0.25)
    assert row.strip("| ").split(" | ")[1:] == ["87.5%", "100.0%", "100.0%", "50.0%", "33.3%", "66.7%"]


def test_the_matched_row_allows_no_more_upright_photos_than_asked() -> None:
    answers = sure(*[0] * 100, 1)
    answers[:100, 0, 0] = np.linspace(0.5, 0.99, 100)
    sample = bench.Sample.of([*(photo(f"u{i}") for i in range(100)), photo("t1", 90)])
    _, allowed, cut, copies, turned = bench.matched_row("run", answers, sample, 0.04).strip("| ").split(" | ")
    assert allowed == "4.0%"
    assert (answers[:100, 0, 0] < float(cut)).sum() <= 4
    assert (copies, turned) == ("100.0%", "100.0%")


def test_the_confident_row_gives_a_turn_to_no_more_upright_photos_than_asked() -> None:
    answers = sure(*[0] * 97, 1, 1, 1, 1, 1)
    for row, chosen in ((97, 0.5), (98, 0.6), (99, 0.9), (100, 0.55), (101, 0.95)):
        answers[row, 0] = [0.9 - chosen, chosen, 0.05, 0.05]
    needed = [photo("t1", 90), photo("t2", 90)]
    sample = bench.Sample.of([*(photo(f"u{i}") for i in range(100)), *needed])
    cells = [bench.confident_row("run", answers, sample, allowed).strip("| ").split(" | ") for allowed in (0.03, 0.025)]
    assert cells[0] == ["run", "0.0000", "3.0%", "97.0%", "100.0%"]
    assert cells[1] == ["run", "0.1000", "2.0%", "97.0%", "100.0%"]
    strict = bench.confident_row("run", answers, sample, 0.015).strip("| ").split(" | ")
    assert strict == ["run", "0.3000", "1.0%", "97.0%", "50.0%"]


def test_a_manifest_names_a_photo_by_either_id_or_as_replaced() -> None:
    photos = [
        photo("aa", source="https://www.flickr.com/photos/someone/111"),
        photo("bb", source="https://www.flickr.com/photos/someone/222"),
        photo("cc", source="https://www.flickr.com/photos/someone/333"),
        photo("ee", source="https://www.flickr.com/photos/someone/444"),
        photo("ff"),
        photo("gg"),
    ]
    rows = [
        {"locator": {"openimages_id": "aa"}},
        {"locator": None, "attribution": {"source_url": "https://www.flickr.com/photos/other-name/222/"}},
        {"used_in_training": False, "locator": {"openimages_id": "cc"}},
        {"locator": {"openimages_id": "dd"}, "attribution": {}},
        {"attribution": {"source_url": "https://live.example/333/444_0ab1_b.jpg"}},
        {"locator": {"openimages_id": "dd"}, "replaces": "openimages_test:ff"},
        {"used_in_training": False, "replaces": "openimages_train:gg"},
        {"replaces": None},
    ]
    assert bench.named_photos([json.dumps(row) for row in rows], photos) == {"aa", "bb", "ee", "ff", "gg"}
    with pytest.raises(RunEndedError, match="not a row"):
        bench.named_photos(["[1]"], photos)


def test_a_runtime_that_is_missing_says_how_to_add_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    model = tmp_path / "model.onnx"
    model.write_bytes(b"x")
    monkeypatch.setitem(sys.modules, "openvino", None)
    with pytest.raises(RunEndedError, match="uv run --with openvino"):
        bench.load_model(model, "openvino", 1)
    with pytest.raises(RunEndedError, match="opencv cannot load"):
        bench.load_model(model, "opencv", 1)


def test_openvino_runs_the_model_at_the_thread_count_given(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[tuple[str, str, dict[str, object]]] = []

    def compile_model(model: str, device: str, options: dict[str, object]) -> SimpleNamespace:
        seen.append((model, device, options))
        return SimpleNamespace(create_infer_request=lambda: SimpleNamespace(infer=infer_doubled))

    def infer_doubled(inputs: list[NDArray[np.float32]]) -> list[NDArray[np.float32]]:
        return [inputs[0] * 2]

    def read_model(path: str) -> str:
        return path

    core = SimpleNamespace(read_model=read_model, compile_model=compile_model)
    monkeypatch.setitem(sys.modules, "openvino", SimpleNamespace(Core=lambda: core))
    model = tmp_path / "model.onnx"
    infer = bench.load_model(model, "openvino", 3)
    assert infer(np.ones((1, 2), np.float32)).tolist() == [[2, 2]]
    assert seen == [(str(model), "CPU", {"INFERENCE_NUM_THREADS": 3})]


def test_a_file_the_table_does_not_list_is_refused(tmp_path: Path) -> None:
    model, table = tmp_path / "model.onnx", tmp_path / "files.jsonl"
    model.write_bytes(b"one")
    write_table(table, model)
    assert bench.check_listed(model, table) == hashlib.sha256(b"one").hexdigest()
    model.write_bytes(b"two")
    with pytest.raises(RunEndedError, match="does not list"):
        bench.check_listed(model, table)
    with pytest.raises(RunEndedError, match="no file at"):
        bench.check_listed(tmp_path / "none.onnx", table)
    split = tmp_path / "model.xml"
    split.write_bytes(b"one")
    with pytest.raises(RunEndedError, match="second file"):
        bench.check_listed(split, table)
    table.write_text("[1]\n", encoding="utf-8")
    with pytest.raises(RunEndedError, match="not a file entry"):
        bench.check_listed(model, table)


def test_the_committed_table_says_where_each_file_came_from() -> None:
    rows = [json.loads(line) for line in bench.FILES.read_text(encoding="utf-8").splitlines()]
    for row in rows:
        assert set(row) == {"source", "revision", "file", "sha256"}
        assert re.fullmatch(r"https://(huggingface\.co|github\.com)/[^/]+/[^/]+", row["source"])
        assert re.fullmatch(r"[0-9a-f]{40}", row["revision"])
        assert re.fullmatch(r"[0-9a-f]{64}", row["sha256"])
    assert len({row["sha256"] for row in rows}) == len(rows)


def test_predict_then_report_from_the_command_line(tmp_path: Path) -> None:
    turns = [0] * 10 + [90, 180, 270, 90]
    photos = [photo(f"p{i:02}", turn) for i, turn in enumerate(turns)]
    contents = [scene(turn) for turn in turns[:-1]] + [scene(90, exif=6)]
    cache = tmp_path / "cache"
    listed = store(cache, photos, contents)
    model = tmp_path / "model.onnx"
    model.write_bytes(b"one")
    table = tmp_path / "files.jsonl"
    write_table(table, model)
    env = fake_environment(tmp_path / "fake")
    common = ["--photos", str(listed), "--cache-dir", str(cache)]
    using = ["--runtime", "onnxruntime", "--kind", "tinylens", "--model", str(model), "--files", str(table)]
    predict = ["predict", *common, *using, "--run"]

    done = run_script(*predict, "whole", env=env)
    assert done.returncode == 0, done.stderr
    assert done.stdout == "6 photos listed, skipped: EXIF orientation 1\n"
    assert run_script(*predict, "small", "--thumbnail", env=env).stdout == done.stdout

    report = run_script("report", *common, "--run", "whole", "--pair", "whole", "small")
    assert "Photos: 2 upright, held out, and 3 recorded as needing a turn." in report.stdout
    rows = table_rows(report.stdout)
    assert rows["whole, one look"] == ["1", "0.0%", "0.0%", "100.0%", "0.0%", "100.0%", "0.0%", "0.0%"]
    assert rows["whole and small, four looks"][0] == "8"

    left_out = tmp_path / "seen.txt"
    left_out.write_text("p11\np12\n", encoding="utf-8")
    fewer = run_script("report", *common, "--run", "whole", "--exclude", str(left_out))
    assert "and 1 recorded as needing a turn." in fewer.stdout

    model.write_bytes(b"two")
    for command in ([*predict, "other"], ["time", *common, *using]):
        unlisted = run_script(*command, env=env)
        assert unlisted.returncode == 1
        assert "does not list" in unlisted.stderr
    write_table(table, model)
    refused = run_script(*predict, "whole", env=env)
    assert refused.returncode == 1
    assert "holds another model or setting" in refused.stderr

    timed = run_script("time", *common, *using, "--threads", "1", env=env)
    assert "onnxruntime, 1 threads, one run:" in timed.stdout


def test_openvino_is_what_runs_a_model_when_no_runtime_is_named(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    listed = store(cache, [photo("t1", 90)], [scene(90)])
    model = tmp_path / "model.onnx"
    model.write_bytes(b"one")
    table = tmp_path / "files.jsonl"
    write_table(table, model)
    env = fake_environment(tmp_path / "fake")
    (tmp_path / "fake" / "openvino.py").write_text("raise ImportError\n", encoding="utf-8")
    using = ["--photos", str(listed), "--cache-dir", str(cache), "--kind", "tinylens", "--model", str(model)]
    for command in (["predict", "--run", "default"], ["time"]):
        ended = run_script(*command, *using, "--files", str(table), env=env)
        assert ended.returncode == 1
        assert "--runtime openvino needs a package. Run it as `uv run --with openvino " in ended.stderr


def test_seen_reads_plain_and_compressed_manifests(tmp_path: Path) -> None:
    listed = store(tmp_path / "cache", [photo("t1", 90), photo("t2", 90)], [b"", b""])
    plain, compressed = tmp_path / "a.jsonl", tmp_path / "b.jsonl.gz"
    plain.write_text(json.dumps({"locator": {"openimages_id": "t1"}}) + "\n", encoding="utf-8")
    with gzip.open(compressed, "wt", encoding="utf-8") as handle:
        handle.write(json.dumps({"locator": {"openimages_id": "t2"}}) + "\n")
    out, table = tmp_path / "seen.txt", tmp_path / "files.jsonl"
    seen = ["seen", str(plain), str(compressed), "--photos", str(listed), "--out", str(out), "--files", str(table)]
    write_table(table, plain)
    assert "does not list" in run_script(*seen).stderr
    assert not out.exists()
    write_table(table, plain, compressed)
    done = run_script(*seen)
    assert done.stdout == "2 of 2 tested photos are named: 0 upright, 2 turned\n", done.stderr
    assert out.read_text(encoding="utf-8") == "t1\nt2\n"


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ([], "name at least one run"),
        (["--run", "none"], "no photo is answered by every run"),
    ],
)
def test_a_report_with_nothing_to_score_is_refused(tmp_path: Path, arguments: list[str], message: str) -> None:
    listed = store(tmp_path / "cache", [photo("t1", 90)], [b""])
    done = run_script("report", "--photos", str(listed), "--cache-dir", str(tmp_path / "cache"), *arguments)
    assert done.returncode == 1
    assert message in done.stderr


@pytest.mark.parametrize("command", [[], ["predict"], ["seen"], ["report"], ["time"]])
def test_help_changes_nothing_and_an_unknown_argument_is_refused(command: list[str]) -> None:
    for flag in ("--help", "-h"):
        done = run_script(*command, flag)
        assert done.returncode == 0
        assert done.stdout.startswith("usage: rotation_bench.py")
    assert run_script(*command, "--bogus").returncode == 2


@pytest.mark.parametrize("name", ["../up", "", ".hidden", "a/b"])
def test_a_run_name_unfit_for_a_folder_is_refused(name: str) -> None:
    assert run_script("report", "--photos", "none", "--run", name).returncode == 2


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGTERM to send")
def test_a_signal_during_a_run_leaves_no_partial_file(tmp_path: Path) -> None:
    photos = [photo(f"t{i}", 90) for i in range(60)]
    cache = tmp_path / "cache"
    listed = store(cache, photos, [scene(90)] * 60)
    model = tmp_path / "model.onnx"
    model.write_bytes(b"one")
    started, table = tmp_path / "started", tmp_path / "files.jsonl"
    write_table(table, model)
    arguments = ["predict", "--photos", str(listed), "--cache-dir", str(cache), "--run", "slow", "--files", str(table)]
    process = subprocess.Popen(
        [
            sys.executable,
            str(SCRIPT),
            *arguments,
            "--runtime",
            "onnxruntime",
            "--kind",
            "tinylens",
            "--model",
            str(model),
        ],
        stderr=subprocess.PIPE,
        text=True,
        env=fake_environment(tmp_path / "fake", FAKE_STARTED=str(started)),
    )
    try:
        deadline = time.monotonic() + 30
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.exists()
        process.send_signal(signal.SIGTERM)
        _, errors = process.communicate(timeout=30)
    finally:
        process.kill()
        process.wait()
    assert process.returncode == -signal.SIGTERM
    assert "rotation_bench: interrupted by SIGTERM" in errors
    assert "Traceback" not in errors
    assert [path for path in cache.rglob("*") if path.name.endswith(".part")] == []
    assert len(list(cache.rglob("*.npy"))) < 60
