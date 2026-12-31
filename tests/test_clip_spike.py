"""The spike script's measurement and collection on synthetic arrays, and its command line."""

import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import clip_spike as spike
import numpy as np
import pytest
from numpy.typing import NDArray
from support import answering

from immich_merge import clip_scan
from immich_merge.clip_detector import TurnClassifier, train, turn_labels
from immich_merge.immich_client import (
    ImmichError,
    MachineLearningAssetError,
    MachineLearningError,
    MachineLearningServiceError,
)
from immich_merge.media import ImageDecodeError

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "clip_spike.py"
DIMENSION = 24
StoredOf = Callable[[Sequence[str]], dict[str, NDArray[np.float32]]]
Fetch = Callable[[str], bytes]


def synthetic_encodes(count: int, noise: float = 0.02) -> spike.Encodes:
    rng = np.random.default_rng(5)
    q, _ = np.linalg.qr(rng.normal(size=(DIMENSION, DIMENSION)))
    common = rng.normal(size=DIMENSION)
    bases = common + 0.6 * rng.normal(size=(count, DIMENSION))
    turns = np.zeros((count, 4, DIMENSION), dtype=np.float32)
    for r in range(4):
        turns[:, r] = bases @ np.linalg.matrix_power(q, r).T + rng.normal(scale=noise, size=(count, DIMENSION))
    stored = (turns[:, 0] + rng.normal(scale=noise, size=(count, DIMENSION))).astype(np.float32)
    return spike.Encodes(
        [f"asset-{i:03d}" for i in range(count)],
        stored,
        turns[:, 0].copy(),
        turns,
        [3.0, 0.4, 0.5, 0.45, 0.6],
    )


def test_the_measurements_on_separable_synthetic_embeddings() -> None:
    result = spike.measure(synthetic_encodes(150), seed=1)
    assert result.assets == 150
    assert result.held_out == 30
    assert result.supplied is None
    assert result.local.accuracy > 0.95
    assert result.cosine is not None
    assert result.below_floor is not None
    assert result.cosine["median"] > 0.95
    assert result.below_floor[0.90] < 0.2
    thresholds = [row[0] for row in result.local.stage1]
    assert thresholds[0] == 0.05
    assert thresholds[-1] == 0.95
    assert len(thresholds) == 19
    recall_at_half = next(row for row in result.local.stage1 if row[0] == 0.5)
    assert recall_at_half[1] > 0.9
    assert recall_at_half[2] < 0.1
    assert recall_at_half[3] is not None
    recalls = [row[1] for row in result.local.stage1]
    assert recalls == sorted(recalls)
    assert all(share > 0.9 for share in result.local.angle_share.values())
    assert result.local.not_queued_share > 0.9
    assert result.local.confidence_correct is not None
    assert result.local.confidence_correct.median > 0.5
    assert result.encode_first == 3.0
    assert result.encode_rest is not None
    assert result.encode_rest["max"] == 0.6


def test_a_supplied_classifier_is_held_to_the_match_bar() -> None:
    """The blind classifier gives each turn 0.25, so nothing is below the threshold and no photo is turned."""
    encodes = synthetic_encodes(150)
    fit = encodes.turns.reshape(-1, DIMENSION)
    good = train(fit, turn_labels(150))
    blind = TurnClassifier(np.zeros((DIMENSION, 4)), np.zeros(4))
    matched = spike.measure(encodes, 1, good)
    assert matched.supplied is not None
    assert [row[4] for row in spike.match_bar(matched.local, matched.supplied)] == [True] * 4
    assert "Match bar met: yes" in spike.render(matched, "ViT-Test__synthetic", 150, {}, 5.0)
    for served, warned in (("v2", False), ("main", True)):
        text = spike.render(matched, "ViT-Test__synthetic", 150, {}, 5.0, ("v2", served))
        assert f"trained on the `v2` model files, and the service is stated to run `{served}`" in text
        assert ("The model files differ" in text) is warned
    missed = spike.measure(encodes, 1, blind)
    assert missed.supplied is not None
    assert [row[4] for row in spike.match_bar(missed.local, missed.supplied)] == [False, False, True, False]
    assert "Match bar met: no" in spike.render(missed, "ViT-Test__synthetic", 150, {}, 5.0)
    flooded = spike.measure(encodes, 1, blind, supplied_threshold=0.3)
    assert flooded.supplied is not None
    assert flooded.supplied.upright_candidates == 1.0
    assert flooded.local.threshold == 0.25


@pytest.mark.parametrize(("loss", "met"), [(0.02, True), (0.021, False)])
def test_the_match_bar_admits_a_loss_of_exactly_its_limit(loss: float, met: bool) -> None:
    encodes = synthetic_encodes(120)
    local = replace(spike.measure(encodes, 1).local, angle_share=dict.fromkeys(range(4), 0.985))
    supplied = replace(local, angle_share=dict.fromkeys(range(4), 0.985 - loss))
    assert spike.match_bar(local, supplied)[0][4] is met


def test_a_file_that_is_no_classifier_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "classifier.npz"
    path.write_bytes(b"not a classifier")
    assert spike.run(spike.build_parser().parse_args(["--classifier", str(path)])) == 2
    assert "is not a classifier file" in capsys.readouterr().err
    np.savez(
        path, model=np.array("ViT-Test__synthetic"), revision=np.array("v2"), weights=np.zeros((3, 2)), bias=np.zeros(4)
    )
    with pytest.raises(ValueError, match="is not a classifier file"):
        spike.load_classifier(path)


def test_a_dimension_mismatch_skips_the_stored_comparison() -> None:
    encodes = synthetic_encodes(120)
    encodes.stored = encodes.stored[:, :10]
    result = spike.measure(encodes, seed=1)
    assert result.cosine is None
    assert result.below_floor is None
    assert all(row[3] is None for row in result.local.stage1)
    assert "model mismatch" in spike.render(result, "model", 130, {}, 5.0)


def test_the_report_has_aggregates_only() -> None:
    encodes = synthetic_encodes(120)
    text = spike.render(spike.measure(encodes, seed=1), "ViT-Test__synthetic", 130, {"undecodable preview": 3}, 12.0)
    for heading in ("# CLIP spike report", "## Classifier", "## Stage 1", "## Stage 2", "## Timing"):
        assert heading in text
    assert "asset-" not in text
    assert "http" not in text
    assert "undecodable preview 3" in text
    assert text.isascii()


@pytest.mark.parametrize(
    ("configured", "message"),
    [("immich-app/ViT-Test", "no service here"), ("ViT-Test", "no service here"), ("ViT-Other", "is for ViT-Test")],
)
def test_a_supplied_classifier_must_be_for_the_configured_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    configured: str,
    message: str,
) -> None:
    """The service drops an owner prefix, so a name with one is the same model."""
    path = tmp_path / "classifier.npz"
    np.savez(path, model=np.array("ViT-Test"), revision=np.array("v2"), weights=np.zeros((3, 4)), bias=np.zeros(4))
    for name in ("IMMICH_API_KEY", "IMMICH_ADMIN_API_KEY"):
        monkeypatch.setenv(name, "synthetic")
    monkeypatch.setenv("IMMICH_URL", "http://immich.example")
    monkeypatch.setenv("DATABASE_URL", "postgresql://db.example/immich")
    monkeypatch.delenv("IMMICHMERGE_ML_URL", raising=False)
    config: dict[str, Any] = {
        "machineLearning": {"enabled": True, "clip": {"enabled": True, "modelName": configured}, "urls": []}
    }
    client = SimpleNamespace(admin_config=lambda: config, my_user=lambda: {"id": "u1"}, close=lambda: None)
    monkeypatch.setattr(spike, "ImmichClient", answering(client))

    def refuse(_urls: list[str], _override: str | None) -> str:
        raise MachineLearningError("no service here")

    monkeypatch.setattr(spike, "choose_ml_url", refuse)
    assert spike.run(spike.build_parser().parse_args(["--classifier", str(path)])) == 2
    assert "is for the v2 model files" in capsys.readouterr().err
    assert spike.run(spike.build_parser().parse_args(["--classifier", str(path), "--revision", "v2"])) == 1
    assert message in capsys.readouterr().err


def test_the_machine_learning_variable_overrides_the_config(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("IMMICH_API_KEY", "IMMICH_ADMIN_API_KEY"):
        monkeypatch.setenv(name, "synthetic")
    monkeypatch.setenv("IMMICH_URL", "http://immich.example")
    monkeypatch.setenv("DATABASE_URL", "postgresql://db.example/immich")
    monkeypatch.setenv("IMMICHMERGE_ML_URL", "http://ml.example:3003")
    config: dict[str, Any] = {
        "machineLearning": {"enabled": True, "clip": {"enabled": True, "modelName": "ViT-Test"}, "urls": []}
    }
    client = SimpleNamespace(admin_config=lambda: config, my_user=lambda: {"id": "u1"}, close=lambda: None)
    monkeypatch.setattr(spike, "ImmichClient", answering(client))
    overrides: list[str | None] = []

    def record(_urls: list[str], override: str | None) -> str:
        overrides.append(override)
        raise MachineLearningError("no service here")

    monkeypatch.setattr(spike, "choose_ml_url", record)
    assert spike.run(spike.build_parser().parse_args([])) == 1
    assert overrides == ["http://ml.example:3003"]


def fakes(failures: dict[str, Exception] | None = None, count: int = 4) -> tuple[list[str], StoredOf, Fetch]:
    ids = [f"a{i}" for i in range(count)]
    stored = {i: np.full(3, 1.0, dtype=np.float32) for i in ids}
    failing = failures or {}

    def fetch(asset_id: str) -> bytes:
        if asset_id in failing:
            raise failing[asset_id]
        return asset_id.encode()

    def stored_of(chunk: Sequence[str]) -> dict[str, NDArray[np.float32]]:
        return {i: stored[i] for i in chunk if i in stored}

    return ids, stored_of, fetch


def png_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clip_scan, "turned_pngs", answering([b"0", b"1", b"2", b"3"]))


def encode_of(image: bytes) -> NDArray[np.float32]:
    return np.full(3, float(len(image)), dtype=np.float32)


def test_collect_skips_an_asset_that_fails_on_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    png_stub(monkeypatch)
    failures: dict[str, Exception] = {"a1": ImmichError("gone", 404), "a2": ImmichError("broken", 500)}
    ids, stored_of, fetch = fakes(failures, count=5)
    reported: list[int] = []
    result = spike.collect(ids, stored_of, fetch, encode_of, lambda done, _total: reported.append(done))
    assert reported == [1, 2, 3, 4, 5]
    assert result.asset_ids == ["a0", "a3", "a4"]
    assert result.skipped == {"immich refused the preview": 2}
    assert result.turns.shape == (3, 4, 3)
    assert len(result.seconds) == 15


def test_collect_skips_an_undecodable_preview_and_a_service_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    ids, stored_of, fetch = fakes({"a1": ImmichError("gone", 404)}, count=4)

    def turned(image: bytes) -> list[bytes]:
        if image == b"a2":
            raise ImageDecodeError("bad")
        return [b"0", b"1", b"2", b"3"]

    def encode(image: bytes) -> NDArray[np.float32]:
        if image == b"a3":
            raise MachineLearningAssetError("refused")
        return encode_of(image)

    monkeypatch.setattr(clip_scan, "turned_pngs", turned)
    result = spike.collect(ids, stored_of, fetch, encode)
    assert result.asset_ids == ["a0"]
    assert result.skipped == {
        "immich refused the preview": 1,
        "undecodable preview": 1,
        "service refused the image": 1,
    }


@pytest.mark.parametrize(
    "error", [ImmichError("Immich is unreachable: ConnectError"), MachineLearningServiceError("down")]
)
def test_collect_ends_on_a_connection_failure_or_a_service_failure(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    png_stub(monkeypatch)
    ids, stored_of, _ = fakes()

    def fetch(asset_id: str) -> bytes:
        if isinstance(error, ImmichError) and asset_id == "a1":
            raise error
        return asset_id.encode()

    def encode(image: bytes) -> NDArray[np.float32]:
        if isinstance(error, MachineLearningServiceError) and image == b"a1":
            raise error
        return encode_of(image)

    with pytest.raises(spike.RunEndedError):
        spike.collect(ids, stored_of, fetch, encode)


def test_ten_skips_in_a_row_end_the_run_but_a_success_resets_the_count(monkeypatch: pytest.MonkeyPatch) -> None:
    png_stub(monkeypatch)
    ids = [f"a{i}" for i in range(25)]
    bad = {f"a{i}" for i in range(0, 9)} | {f"a{i}" for i in range(10, 19)}

    def stored_of(chunk: Sequence[str]) -> dict[str, NDArray[np.float32]]:
        return {i: np.ones(3, dtype=np.float32) for i in chunk}

    def fetch(asset_id: str) -> bytes:
        if asset_id in bad:
            raise ImmichError("gone", 404)
        return asset_id.encode()

    result = spike.collect(ids, stored_of, fetch, encode_of)
    assert result.skipped == {"immich refused the preview": 18}
    with pytest.raises(spike.RunEndedError, match="in a row"):
        spike.collect(ids, stored_of, lambda _asset: (_ for _ in ()).throw(ImmichError("gone", 404)), encode_of)


def run_script(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *arguments], capture_output=True, text=True, timeout=60, check=False
    )


def test_help_lists_every_option_and_changes_nothing() -> None:
    for flag in ("--help", "-h"):
        done = run_script(flag)
        assert done.returncode == 0
        assert done.stdout.startswith("usage: clip_spike.py")
        for option in (
            "--ml-url",
            "--model",
            "--sample",
            "--seed",
            "--classifier",
            "--revision",
            "--classifier-threshold",
            "--out",
        ):
            assert option in done.stdout


def test_an_unknown_argument_is_refused_before_any_work() -> None:
    done = run_script("--bogus")
    assert done.returncode == 2
    assert "unrecognized arguments" in done.stderr


def test_an_interrupted_report_write_leaves_the_old_report(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    report = tmp_path / "reports" / "report.md"
    spike.write_report(report, "old report\n")
    written = Path.write_text

    def interrupted(path: Path, text: str, encoding: str | None = None) -> int:
        written(path, text[:3], encoding=encoding)
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "write_text", interrupted)
    with pytest.raises(KeyboardInterrupt):
        spike.write_report(report, "new report\n")
    assert report.read_text(encoding="utf-8") == "old report\n"
    assert list(report.parent.iterdir()) == [report]


def test_missing_settings_are_named_and_the_run_stops(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in ("IMMICH_URL", "IMMICH_API_KEY", "IMMICH_ADMIN_API_KEY", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(f"{name}_FILE", raising=False)
    assert spike.run(spike.build_parser().parse_args([])) == 2
    named = capsys.readouterr().err
    for name in ("IMMICH_URL", "IMMICH_API_KEY", "IMMICH_ADMIN_API_KEY", "DATABASE_URL"):
        assert name in named
