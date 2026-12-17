"""The public-photo training script: its photo list, its encoding loop, its scores, and its command line."""

import csv
import importlib
import io
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType

import httpx
import numpy as np
import pytest
from numpy.typing import NDArray
from PIL import Image

from immich_people_merge import clip_scan
from immich_people_merge.clip_detector import train
from immich_people_merge.immich_client import MachineLearningAssetError, MachineLearningServiceError

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "turn_classifier.py"
DIMENSION = 24
MODEL = "ViT-Test__synthetic"


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return importlib.import_module("turn_classifier")


def metadata_row(script: ModuleType, image_id: str, rotation: str, **changes: str) -> dict[str, str]:
    return {
        "ImageID": image_id,
        "Subset": "test",
        "OriginalLandingURL": f"https://photos.example/{image_id}",
        "License": script.LICENSE,
        "Author": "A, Photographer",
        "Rotation": rotation,
        **changes,
    }


def jpeg_with_exif(exif: bytes) -> bytes:
    """A JPEG that states a density, since Pillow reads the EXIF on opening one that does not."""
    buffer = io.BytesIO()
    Image.new("RGB", (8, 6), "navy").save(buffer, format="JPEG", dpi=(72, 72), exif=exif)
    return buffer.getvalue()


def jpeg(orientation: int | None = None) -> bytes:
    exif = Image.Exif()
    if orientation is not None:
        exif[0x0112] = orientation
    buffer = io.BytesIO()
    Image.new("RGB", (8, 6), "navy").save(buffer, format="JPEG", exif=exif)
    return buffer.getvalue()


def synthetic_turns(count: int, seed: int = 5, noise: float = 0.02) -> NDArray[np.float32]:
    """Encodes of upright photos turned 0 to 3 quarter turns, where a turn is one fixed rotation of the space."""
    space = np.random.default_rng(1)
    q, _ = np.linalg.qr(space.normal(size=(DIMENSION, DIMENSION)))
    common = space.normal(size=DIMENSION)
    rng = np.random.default_rng(seed)
    bases = common + 0.6 * rng.normal(size=(count, DIMENSION))
    turns = [bases @ np.linalg.matrix_power(q, r).T + rng.normal(scale=noise, size=bases.shape) for r in range(4)]
    return np.stack(turns, axis=1).astype(np.float32)


def photo(script: ModuleType, image_id: str, turn: int = 0) -> object:
    return script.Photo(image_id, "test", turn, script.LICENSE, "A, Photographer", "https://photos.example/1")


@pytest.mark.parametrize(("rotation", "turn"), [("0.0", 0), ("90.0", 270), ("180.0", 180), ("270.0", 90)])
def test_a_counterclockwise_rotation_becomes_the_clockwise_turn(script: ModuleType, rotation: str, turn: int) -> None:
    assert script.clockwise_turn(rotation) == turn


def test_a_rotation_that_is_no_quarter_turn_is_refused(script: ModuleType) -> None:
    with pytest.raises(script.StepError, match="quarter turn"):
        script.clockwise_turn("45.0")
    for bad in ("sideways", None):
        with pytest.raises(script.StepError, match="not a number"):
            script.clockwise_turn(bad)


def test_the_selection_keeps_every_turned_photo_and_samples_the_upright_ones(script: ModuleType) -> None:
    rows = [metadata_row(script, f"u{i:02d}", "0.0") for i in range(20)]
    rows += [metadata_row(script, "t1", "90.0"), metadata_row(script, "t2", "270.0")]
    rows += [metadata_row(script, "none", ""), metadata_row(script, "other", "90.0", License="https://example/other")]
    chosen = script.select_photos(rows, 5, seed=3)
    assert chosen == script.select_photos(reversed(rows), 5, seed=3)
    assert [p.image_id for p in chosen] == sorted(p.image_id for p in chosen)
    assert {p.image_id: p.turn for p in chosen if p.turn} == {"t1": 270, "t2": 90}
    assert sum(p.turn == 0 for p in chosen) == 5
    with pytest.raises(script.StepError, match="only 20"):
        script.select_photos(rows, 21, seed=3)


def test_the_selection_unescapes_author_names(script: ModuleType) -> None:
    rows = [metadata_row(script, "u1", "0.0", Author="A &amp; B &#39;C&#39;")]
    assert script.select_photos(rows, 1, seed=3)[0].author == "A & B 'C'"


def test_a_name_in_any_script_reads_back_from_an_ascii_list(script: ModuleType, tmp_path: Path) -> None:
    rows = [metadata_row(script, "u1", "0.0", Author="\u5199\u771f\u5bb6 \u00e9")]
    photos = script.select_photos(rows, 1, seed=3)
    script.write_photos(tmp_path / "photos.jsonl", photos)
    assert (tmp_path / "photos.jsonl").read_bytes().isascii()
    assert script.read_photos(tmp_path / "photos.jsonl") == photos


def test_the_photo_list_reads_back_and_a_bad_one_is_refused(script: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "photos.jsonl"
    photos = [photo(script, "a1"), photo(script, "a2", 90)]
    script.write_photos(path, photos)
    assert script.read_photos(path) == photos
    assert [p.name for p in tmp_path.iterdir()] == ["photos.jsonl"]
    good = path.read_text(encoding="utf-8")
    for bad, reason in (
        (good.replace("image_id", "id"), "not a photo list"),
        ("image_id,subset\n", "not a photo list"),
        (good.replace("a2", "a1"), "twice"),
        (good.replace("a2", "../a2"), "letters and digits"),
    ):
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(script.StepError, match=reason):
            script.read_photos(path)


def fetch_with(script: ModuleType, folder: Path, handler: object, calls: list[str] | None = None) -> bytes:
    def answer(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(str(request.url))
        return handler(request)  # type: ignore[operator]

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        return script.fetch_photo(http, photo(script, "a1"), folder)


def test_a_photo_is_downloaded_once(script: ModuleType, tmp_path: Path) -> None:
    calls: list[str] = []
    for _ in range(2):
        assert fetch_with(script, tmp_path, lambda _r: httpx.Response(200, content=b"jpeg"), calls) == b"jpeg"
    assert calls == [f"{script.PHOTO_HOST}/test/a1.jpg"]


def test_a_refused_photo_is_skipped_and_a_failed_host_ends_the_run(script: ModuleType, tmp_path: Path) -> None:
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with pytest.raises(clip_scan.AssetSkippedError):
        fetch_with(script, tmp_path, lambda _r: httpx.Response(404))
    with pytest.raises(clip_scan.ScanEndedError, match="503"):
        fetch_with(script, tmp_path, lambda _r: httpx.Response(503))
    with pytest.raises(clip_scan.ScanEndedError, match="ConnectError"):
        fetch_with(script, tmp_path, unreachable)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("exif", [b"Exif\0\0XXXXXXXXXXXX", b"Exif\0\0II*\0"])
def test_a_photo_with_malformed_exif_is_skipped(script: ModuleType, exif: bytes) -> None:
    with pytest.raises(clip_scan.AssetSkippedError):
        script.check_orientation(jpeg_with_exif(exif))


def test_encoding_skips_a_photo_that_fails_alone_and_resumes(script: ModuleType, tmp_path: Path) -> None:
    images = {"a1": jpeg(), "a2": jpeg(6), "a3": b"not an image", "a4": jpeg(1)}
    photos = [photo(script, image_id) for image_id in images]
    encodes: list[int] = []

    def encode(image: bytes) -> NDArray[np.float32]:
        encodes.append(len(image))
        return np.ones(3, dtype=np.float32)

    def run() -> dict[str, int]:
        return script.encode_photos(
            photos, lambda p: images[p.image_id], encode, lambda image_id: tmp_path / f"{image_id}.npy", 2
        )

    assert run() == {"EXIF orientation": 1, "undecodable photo": 1}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a1.npy", "a4.npy"]
    assert len(encodes) == 8
    run()
    assert len(encodes) == 8
    loaded, turns = script.load_turns(photos, lambda image_id: tmp_path / f"{image_id}.npy")
    assert [p.image_id for p in loaded] == ["a1", "a4"]
    assert turns.shape == (2, 4, 3)


def test_a_run_resumes_past_many_photos_with_an_exif_orientation(script: ModuleType, tmp_path: Path) -> None:
    photos = [photo(script, f"a{i:02d}") for i in range(13)]
    skipped = script.encode_photos(
        photos,
        lambda p: jpeg(None if p.image_id == "a12" else 6),
        lambda _image: np.ones(3, dtype=np.float32),
        lambda image_id: tmp_path / f"{image_id}.npy",
        1,
    )
    assert skipped == {"EXIF orientation": 12}
    assert [p.name for p in tmp_path.iterdir()] == ["a12.npy"]


@pytest.mark.parametrize("command", ["encode", "train", "compare"])
def test_the_owner_prefix_of_a_model_name_is_dropped(script: ModuleType, command: str) -> None:
    more = {
        "encode": ["--ml-url", "http://ml.example"],
        "train": ["--out", "c.npz"],
        "compare": ["--other-revision", "main"],
    }
    arguments = [command, "--photos", "p.jsonl", "--model", f"immich-app/{MODEL}", "--revision", "v2"]
    parsed = script.build_parser().parse_args([*arguments, *more[command]])
    assert parsed.model == MODEL
    assert parsed.cache_dir.name == "turn-classifier"


@pytest.mark.parametrize(
    ("error", "reason"),
    [(MachineLearningServiceError("down"), "down"), (MachineLearningAssetError("refused"), "in a row")],
)
def test_encoding_ends_on_a_service_failure_or_ten_skips_in_a_row(
    script: ModuleType, tmp_path: Path, error: Exception, reason: str
) -> None:
    def encode(_image: bytes) -> NDArray[np.float32]:
        raise error

    photos = [photo(script, f"a{i}") for i in range(12)]
    with pytest.raises(script.StepError, match=reason):
        script.encode_photos(photos, lambda _p: jpeg(), encode, lambda image_id: tmp_path / f"{image_id}.npy", 2)
    assert list(tmp_path.iterdir()) == []


def test_a_resumed_run_refuses_a_service_with_other_model_files(script: ModuleType, tmp_path: Path) -> None:
    photos = [photo(script, "a1"), photo(script, "a2")]
    answer = np.array([1.0, 0.0], dtype=np.float32)

    def path_of(image_id: str) -> Path:
        return tmp_path / f"{image_id}.npy"

    def check(vector: NDArray[np.float32]) -> None:
        script.check_same_files(photos, lambda _p: jpeg(), lambda _image: vector, path_of)

    check(answer)
    script.encode_photos(photos[1:], lambda _p: jpeg(), lambda _image: answer, path_of, 1)
    check(answer)
    for other in (np.array([1.0, 0.13], dtype=np.float32), np.ones(3, dtype=np.float32)):
        with pytest.raises(script.StepError, match="other model files"):
            check(other)


def test_photos_needing_a_turn_are_scored_by_the_recorded_turn(script: ModuleType) -> None:
    """A photo needing a clockwise turn `k` is the upright one already turned by the rest of the circle."""
    fit = synthetic_turns(200)
    classifier = train(fit.reshape(-1, DIMENSION), script.turn_labels(len(fit)))
    upright = synthetic_turns(30, seed=9)
    needed = [90, 180, 270] * 10
    turns = np.stack([np.roll(upright[i], needed[i] // 90, axis=0) for i in range(30)])
    scores = script.score_turned(classifier, turns, needed)
    assert [(entry.turn, entry.photos) for entry in scores] == [(90, 10), (180, 10), (270, 10)]
    assert all(entry.caught > 0.9 and entry.right > 0.9 for entry in scores)
    mislabeled = script.score_turned(classifier, turns, [0] * 30)
    assert mislabeled[0].right < 0.1


def prepare(script: ModuleType, folder: Path, count: int = 120) -> list[str]:
    photos = [photo(script, f"u{i:03d}") for i in range(count)] + [photo(script, f"w{i}", 90) for i in range(8)]
    script.write_photos(folder / "photos.jsonl", photos)
    turns = np.concatenate([synthetic_turns(count), np.roll(synthetic_turns(8, seed=9), 1, axis=1)])
    for item, encoded in zip(photos, turns, strict=True):
        path = folder / "cache" / "embeddings" / "v2" / MODEL / f"{item.image_id}.npy"  # type: ignore[attr-defined]
        script.replace_file(path, lambda target, encoded=encoded: script.save_array(target, encoded))
    common = ["--photos", str(folder / "photos.jsonl"), "--model", MODEL, "--revision", "v2"]
    return [*common, "--cache-dir", str(folder / "cache")]


def run_script(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *arguments], capture_output=True, text=True, timeout=120, check=False
    )


def test_train_writes_a_classifier_the_spike_reads_and_a_report(script: ModuleType, tmp_path: Path) -> None:
    common = prepare(script, tmp_path)
    out, report = tmp_path / "classifier.npz", tmp_path / "report.md"
    done = run_script("train", *common, "--out", str(out), "--report", str(report))
    assert done.returncode == 0, done.stderr
    held = importlib.import_module("clip_spike").load_classifier(out)
    assert (held.model, held.revision) == (MODEL, "v2")
    assert held.classifier.dimension == DIMENSION
    text = report.read_text(encoding="utf-8")
    assert "96 trained on, 24 held out" in text
    assert "| 90 | 8 |" in text
    assert "http" not in text
    assert "Photographer" not in text


def test_train_refuses_too_few_encoded_photos(script: ModuleType, tmp_path: Path) -> None:
    common = prepare(script, tmp_path, count=99)
    done = run_script("train", *common, "--out", str(tmp_path / "classifier.npz"))
    assert done.returncode == 1
    assert "only 99 upright photos" in done.stderr
    assert not (tmp_path / "classifier.npz").exists()


def test_compare_reports_the_cosine_of_the_unturned_encodes(script: ModuleType, tmp_path: Path) -> None:
    common = prepare(script, tmp_path)
    same = run_script("compare", *common, "--other-revision", "v2")
    assert "128 unturned photos: cosine min 1.0000, median 1.0000" in same.stdout
    none = run_script("compare", *common, "--other-revision", "main")
    assert none.returncode == 1
    assert "no photo is encoded in both" in none.stderr


def test_select_reads_the_metadata_files(script: ModuleType, tmp_path: Path) -> None:
    source = tmp_path / "images.csv"
    rows = [metadata_row(script, "u1", "0.0"), metadata_row(script, "t1", "90.0")]
    with source.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    out = tmp_path / "photos.jsonl"
    done = run_script("select", str(source), "--photos", str(out), "--upright", "1")
    assert done.stdout == "2 photos: 1 at 0, 1 at 270\n"
    assert [p.author for p in script.read_photos(out)] == ["A, Photographer"] * 2


@pytest.mark.parametrize("command", [[], ["select"], ["encode"], ["train"], ["compare"]])
def test_help_changes_nothing_and_an_unknown_argument_is_refused(command: list[str]) -> None:
    for flag in ("--help", "-h"):
        done = run_script(*command, flag)
        assert done.returncode == 0
        assert done.stdout.startswith("usage: turn_classifier.py")
    refused = run_script(*command, "--bogus")
    assert refused.returncode == 2


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGTERM to send")
def test_a_signal_during_encoding_leaves_no_partial_file(script: ModuleType, tmp_path: Path) -> None:
    encoding = threading.Event()

    class SlowService(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"pong")

        def do_POST(self) -> None:
            encoding.set()
            self.rfile.read(int(self.headers["Content-Length"]))
            time.sleep(0.5)
            body = b'{"clip": "[1.0, 2.0]"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            """Keep the test output free of the request log."""

    cache = tmp_path / "cache"
    photos = [photo(script, f"a{i}") for i in range(40)]
    script.write_photos(tmp_path / "photos.jsonl", photos)
    for i in range(40):
        script.replace_file(cache / "photos" / f"a{i}.jpg", lambda target: target.write_bytes(jpeg()))
    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowService)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    arguments = ["encode", "--photos", str(tmp_path / "photos.jsonl"), "--model", MODEL, "--revision", "v2"]
    arguments += ["--cache-dir", str(cache)]
    process = subprocess.Popen(
        [sys.executable, str(SCRIPT), *arguments, "--ml-url", f"http://127.0.0.1:{server.server_port}"],
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert encoding.wait(30)
        process.send_signal(signal.SIGTERM)
        _, errors = process.communicate(timeout=30)
    finally:
        process.kill()
        process.wait()
        server.shutdown()
        server.server_close()
    assert process.returncode == -signal.SIGTERM
    assert "turn_classifier: interrupted by SIGTERM" in errors
    assert "Traceback" not in errors
    assert [path for path in cache.rglob("*") if path.name.endswith(".part")] == []
    assert len(list(cache.rglob("*.npy"))) < 40
