"""The rotation model benchmark: its preprocessing, methods, report, and command line, on synthetic photos."""

import gzip
import hashlib
import importlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest
from numpy.typing import NDArray
from PIL import Image

from immich_merge.clip_detector import TurnClassifier, split_assets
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


@pytest.fixture
def bench(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return importlib.import_module("rotation_bench")


def photo(bench: ModuleType, image_id: str, turn: int = 0, source: str = "https://photos.example/x"):
    return bench.Photo(image_id, "test", turn, "https://license.example", "A Photographer", source)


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


def store(bench: ModuleType, cache: Path, photos: list, contents: list[bytes]) -> Path:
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


def test_a_letterbox_keeps_the_shape_and_pads_with_the_fill(bench: ModuleType) -> None:
    kind = bench.ModelKind(40, "letterbox", "probabilities", True, fill=(255, 0, 0), mean=(0, 0, 0), std=(1, 1, 1))
    batch = bench.prepare(Image.new("RGB", (80, 40), (0, 0, 255)), kind)
    assert batch.shape == (1, 3, 40, 40)
    assert batch.dtype == np.float32
    assert batch[0, :, 0, 20].tolist() == [1, 0, 0]
    assert batch[0, :, 9, 20].tolist() == [1, 0, 0]
    assert batch[0, :, 10, 0].tolist() == [0, 0, 1]
    assert batch[0, :, 30, 20].tolist() == [1, 0, 0]


def test_a_squash_shows_the_ends_that_a_short_edge_resize_cuts_off(bench: ModuleType) -> None:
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


def test_pixels_are_normalized_by_the_kind(bench: ModuleType) -> None:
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
def test_an_answer_becomes_the_turn_needed(bench: ModuleType, answer: str, applied: bool, output, needed: int) -> None:
    kind = bench.ModelKind(8, "letterbox", answer, applied)
    row = bench.needed_probabilities(np.array([output]), kind)
    assert row.argmax() == needed
    assert row.sum() == pytest.approx(1)


@pytest.mark.parametrize(
    "output",
    [[0.5, 0.5], [np.nan, 0, 0, 1], [0, 0, 0, 0], [-0.5, 0.5, 0.5, 0.5], [2, 1, 1, 1], [0.2, 0.1, 0.1, 0.1]],
)
def test_an_answer_that_is_not_four_probabilities_ends_the_run(bench: ModuleType, output: list[float]) -> None:
    kind = bench.ModelKind(8, "letterbox", "probabilities", True)
    with pytest.raises(bench.StepError, match="4 numbers"):
        bench.needed_probabilities(np.array([output]), kind)


@pytest.mark.parametrize("degrees", [{0: 2.0, 90: 1.0}, {0: 0.3, 90: 0.2}])
def test_an_answer_that_is_not_360_probabilities_ends_the_run(bench: ModuleType, degrees: dict[int, float]) -> None:
    kind = bench.ModelKind(8, "letterbox", "degrees", True)
    output = np.zeros(360)
    output[list(degrees)] = list(degrees.values())
    with pytest.raises(bench.StepError, match="360 numbers"):
        bench.needed_probabilities(output, kind)


@pytest.mark.parametrize("output", [[1.01, 0, 0, 0], [0.99, 0, 0, 0], [0.7, 0.1, 0.1, 0.11]])
def test_an_answer_off_by_rounding_is_scaled_to_probabilities(bench: ModuleType, output: list[float]) -> None:
    kind = bench.ModelKind(8, "letterbox", "probabilities", True)
    assert bench.needed_probabilities(np.array([output]), kind).sum() == pytest.approx(1)


def test_the_tested_photos_are_the_ones_training_holds_out_and_every_turned_one(bench: ModuleType) -> None:
    upright = [f"u{i:02}" for i in range(20)]
    photos = [*(photo(bench, image_id) for image_id in upright), photo(bench, "t1", 90)]
    tested = [entry.image_id for entry in bench.tested_photos(photos, seed=0)]
    assert tested == [*split_assets(upright, 0)[1], "t1"]


def test_a_thumbnail_has_a_short_edge_of_250_and_never_grows(bench: ModuleType) -> None:
    def size(width: int, height: int) -> tuple[int, int]:
        buffer = io.BytesIO()
        Image.new("RGB", (width, height)).save(buffer, format="PNG")
        with Image.open(io.BytesIO(bench.thumbnail(buffer.getvalue()))) as small:
            assert small.format == "WEBP"
            return small.size

    assert size(1000, 500) == (500, 250)
    assert size(100, 200) == (100, 200)


def test_a_turned_copy_is_the_same_answers_read_from_another_turn(bench: ModuleType) -> None:
    level = sure(0, 0)
    for turn in range(4):
        copies = bench.views(level, turn)
        assert bench.one_look(copies).tolist() == [(4 - turn) % 4] * 2
        assert bench.four_looks(copies).tolist() == [(4 - turn) % 4] * 2


def test_four_looks_outvote_one_wrong_look(bench: ModuleType) -> None:
    answers = sure(0)
    answers[0, 0] = [0.2, 0.6, 0.1, 0.1]
    assert bench.one_look(answers).tolist() == [1]
    assert bench.four_looks(answers).tolist() == [0]


def test_the_first_pass_picks_the_photos_and_the_second_answers_them(bench: ModuleType) -> None:
    then = np.array([2, 2])
    assert bench.first_pass(sure(1, 0), then, 0.25).tolist() == [2, 0]


def test_two_methods_that_differ_send_the_photo_to_review(bench: ModuleType) -> None:
    decided = bench.agreement(np.array([0, 1, 2]), np.array([0, 1, 3]))
    assert decided.tolist() == [0, 1, bench.REVIEW]


def table_rows(report: str) -> dict[str, list[str]]:
    """The cells of each table row by its first cell, the last row of that name winning."""
    rows = [line.strip("| ").split(" | ") for line in report.splitlines() if line.startswith("| ")]
    return {cells[0]: cells[1:] for cells in rows}


def test_the_report_scores_each_method(bench: ModuleType) -> None:
    sample = bench.Sample.of([photo(bench, "u1"), photo(bench, "u2"), photo(bench, "t1", 90), photo(bench, "t2", 180)])
    right = sure(0, 0, 1, 2)
    wrong = sure(0, 3, 1, 1)
    rows = table_rows(bench.render({"right": right, "wrong": wrong}, sample, "wrong", [("right", "wrong")]))

    assert rows["right, one look"] == ["1", "0.0%", "0.0%", "100.0%", "0.0%", "100.0%", "0.0%", "0.0%"]
    assert rows["wrong, four looks"] == ["4", "50.0%", "0.0%", "50.0%", "0.0%", "50.0%", "50.0%", "0.0%"]
    assert rows["right and wrong, one look"] == ["2", "0.0%", "50.0%", "50.0%", "50.0%", "50.0%", "0.0%", "50.0%"]
    behind = rows["wrong first, then right, four looks"]
    assert behind[0] == "4 on a candidate"
    assert behind[1:4] == ["0.0%", "0.0%", "83.3%"]


def test_the_classifier_measures_match_the_ones_training_reports(bench: ModuleType) -> None:
    """The committed figures come from `turn_classifier.py`, so both scripts have to agree on one set of encodes."""
    training = importlib.import_module("turn_classifier")
    rng = np.random.default_rng(3)
    classifier = TurnClassifier(rng.normal(size=(6, 4)) * 4, np.zeros(4))
    encodes = rng.normal(size=(40, 4, 6)).astype(np.float32)
    needed = [0] * 25 + [90] * 5 + [180] * 5 + [270] * 5
    answers = classifier.predict_proba(encodes.reshape(-1, 6)).reshape(40, 4, 4)
    sample = bench.Sample.of([photo(bench, f"p{i}", turn) for i, turn in enumerate(needed)])

    scores = training.score(classifier, encodes[:25])
    turned = training.score_turned(classifier, encodes[25:], needed[25:])
    expected = [
        scores.accuracy,
        np.mean(list(scores.angle_share.values())),
        scores.caught,
        scores.upright_candidates,
        np.mean([entry.caught for entry in turned]),
        np.mean([entry.right for entry in turned]),
    ]
    row = bench.classifier_row("clip", answers, sample, 0.25)
    assert row.strip("| ").split(" | ")[1:] == [bench.percent(float(value)) for value in expected]


def test_the_matched_row_allows_no_more_upright_photos_than_asked(bench: ModuleType) -> None:
    answers = sure(*[0] * 100, 1)
    answers[:100, 0, 0] = np.linspace(0.5, 0.99, 100)
    sample = bench.Sample.of([*(photo(bench, f"u{i}") for i in range(100)), photo(bench, "t1", 90)])
    _, allowed, cut, copies, turned = bench.matched_row("run", answers, sample, 0.04).strip("| ").split(" | ")
    assert allowed == "4.0%"
    assert (answers[:100, 0, 0] < float(cut)).sum() <= 4
    assert (copies, turned) == ("100.0%", "100.0%")


def test_the_confident_row_gives_a_turn_to_no_more_upright_photos_than_asked(bench: ModuleType) -> None:
    answers = sure(*[0] * 97, 1, 1, 1, 1, 1)
    for row, chosen in ((97, 0.5), (98, 0.6), (99, 0.9), (100, 0.55), (101, 0.95)):
        answers[row, 0] = [0.9 - chosen, chosen, 0.05, 0.05]
    needed = [photo(bench, "t1", 90), photo(bench, "t2", 90)]
    sample = bench.Sample.of([*(photo(bench, f"u{i}") for i in range(100)), *needed])
    cells = [bench.confident_row("run", answers, sample, allowed).strip("| ").split(" | ") for allowed in (0.03, 0.025)]
    assert cells[0] == ["run", "0.0000", "3.0%", "97.0%", "100.0%"]
    assert cells[1] == ["run", "0.1000", "2.0%", "97.0%", "100.0%"]
    strict = bench.confident_row("run", answers, sample, 0.015).strip("| ").split(" | ")
    assert strict == ["run", "0.3000", "1.0%", "97.0%", "50.0%"]


def test_a_manifest_names_a_photo_by_either_id_or_as_replaced(bench: ModuleType) -> None:
    photos = [
        photo(bench, "aa", source="https://www.flickr.com/photos/someone/111"),
        photo(bench, "bb", source="https://www.flickr.com/photos/someone/222"),
        photo(bench, "cc", source="https://www.flickr.com/photos/someone/333"),
        photo(bench, "ee", source="https://www.flickr.com/photos/someone/444"),
        photo(bench, "ff"),
        photo(bench, "gg"),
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
    with pytest.raises(bench.StepError, match="not a row"):
        bench.named_photos(["[1]"], photos)


def test_a_runtime_that_is_missing_says_how_to_add_it(
    bench: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    model = tmp_path / "model.onnx"
    model.write_bytes(b"x")
    monkeypatch.setitem(sys.modules, "openvino", None)
    with pytest.raises(bench.StepError, match="uv run --with openvino"):
        bench.load_model(model, "openvino", 1)
    with pytest.raises(bench.StepError, match="opencv cannot load"):
        bench.load_model(model, "opencv", 1)


def test_openvino_runs_the_model_at_the_thread_count_given(
    bench: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[tuple[str, str, dict[str, object]]] = []

    def compile_model(model: str, device: str, options: dict[str, object]) -> SimpleNamespace:
        seen.append((model, device, options))
        return SimpleNamespace(create_infer_request=lambda: SimpleNamespace(infer=lambda inputs: [inputs[0] * 2]))

    core = SimpleNamespace(read_model=lambda path: path, compile_model=compile_model)
    monkeypatch.setitem(sys.modules, "openvino", SimpleNamespace(Core=lambda: core))
    model = tmp_path / "model.onnx"
    infer = bench.load_model(model, "openvino", 3)
    assert infer(np.ones((1, 2), np.float32)).tolist() == [[2, 2]]
    assert seen == [(str(model), "CPU", {"INFERENCE_NUM_THREADS": 3})]


def test_a_file_the_table_does_not_list_is_refused(bench: ModuleType, tmp_path: Path) -> None:
    model, table = tmp_path / "model.onnx", tmp_path / "files.jsonl"
    model.write_bytes(b"one")
    write_table(table, model)
    assert bench.check_listed(model, table) == hashlib.sha256(b"one").hexdigest()
    model.write_bytes(b"two")
    with pytest.raises(bench.StepError, match="does not list"):
        bench.check_listed(model, table)
    with pytest.raises(bench.StepError, match="no file at"):
        bench.check_listed(tmp_path / "none.onnx", table)
    split = tmp_path / "model.xml"
    split.write_bytes(b"one")
    with pytest.raises(bench.StepError, match="second file"):
        bench.check_listed(split, table)
    table.write_text("[1]\n", encoding="utf-8")
    with pytest.raises(bench.StepError, match="not a file entry"):
        bench.check_listed(model, table)


def test_the_committed_table_says_where_each_file_came_from(bench: ModuleType) -> None:
    rows = [json.loads(line) for line in bench.FILES.read_text(encoding="utf-8").splitlines()]
    for row in rows:
        assert set(row) == {"source", "revision", "file", "sha256"}
        assert re.fullmatch(r"https://(huggingface\.co|github\.com)/[^/]+/[^/]+", row["source"])
        assert re.fullmatch(r"[0-9a-f]{40}", row["revision"])
        assert re.fullmatch(r"[0-9a-f]{64}", row["sha256"])
    assert len({row["sha256"] for row in rows}) == len(rows)


def test_predict_then_report_from_the_command_line(bench: ModuleType, tmp_path: Path) -> None:
    turns = [0] * 10 + [90, 180, 270, 90]
    photos = [photo(bench, f"p{i:02}", turn) for i, turn in enumerate(turns)]
    contents = [scene(turn) for turn in turns[:-1]] + [scene(90, exif=6)]
    cache = tmp_path / "cache"
    listed = store(bench, cache, photos, contents)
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


def test_openvino_is_what_runs_a_model_when_no_runtime_is_named(bench: ModuleType, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    listed = store(bench, cache, [photo(bench, "t1", 90)], [scene(90)])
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


def test_clip_encodes_become_a_run(bench: ModuleType, tmp_path: Path) -> None:
    training = importlib.import_module("turn_classifier")
    photos = [*(photo(bench, f"u{i}") for i in range(5)), photo(bench, "t1", 90)]
    cache = tmp_path / "cache"
    listed = store(bench, cache, photos, [b""] * 6)
    encodes = np.eye(4, dtype=np.float32)
    for entry in photos:
        needed = [(entry.turn // 90 - applied) % 4 for applied in range(4)]
        target = bench.embedding_path(tmp_path / "encodes" / "v2", "Clip", entry.image_id)
        bench.replace_file(target, lambda path, needed=needed: bench.save_array(path, encodes[needed]))
    classifier = tmp_path / "classifier.npz"
    training.save_classifier(classifier, "Clip", "v2", TurnClassifier(np.eye(4) * 9, np.zeros(4)))

    common = ["--photos", str(listed), "--cache-dir", str(cache)]
    arguments = ["clip", *common, "--run", "clip", "--classifier", str(classifier)]
    done = run_script(*arguments, "--encodes", str(tmp_path / "encodes"))
    assert done.stdout == "2 photos answered by Clip, v2\n", done.stderr
    rows = table_rows(run_script("report", *common, "--first", "clip").stdout)
    assert rows["clip first, then clip, four looks"][5] == "100.0%"
    none = run_script(*arguments, "--encodes", str(tmp_path / "elsewhere"))
    assert none.returncode == 1
    assert "no tested photo is encoded" in none.stderr


def test_seen_reads_plain_and_compressed_manifests(bench: ModuleType, tmp_path: Path) -> None:
    listed = store(bench, tmp_path / "cache", [photo(bench, "t1", 90), photo(bench, "t2", 90)], [b"", b""])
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
def test_a_report_with_nothing_to_score_is_refused(
    bench: ModuleType, tmp_path: Path, arguments: list[str], message: str
) -> None:
    listed = store(bench, tmp_path / "cache", [photo(bench, "t1", 90)], [b""])
    done = run_script("report", "--photos", str(listed), "--cache-dir", str(tmp_path / "cache"), *arguments)
    assert done.returncode == 1
    assert message in done.stderr


@pytest.mark.parametrize("command", [[], ["predict"], ["clip"], ["seen"], ["report"], ["time"]])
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
def test_a_signal_during_a_run_leaves_no_partial_file(bench: ModuleType, tmp_path: Path) -> None:
    photos = [photo(bench, f"t{i}", 90) for i in range(60)]
    cache = tmp_path / "cache"
    listed = store(bench, cache, photos, [scene(90)] * 60)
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
