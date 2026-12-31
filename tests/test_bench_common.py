"""The helpers more than one benchmark script uses."""

import argparse
from pathlib import Path

import bench_common
import pytest


@pytest.mark.parametrize("text", ["0", "-1"])
def test_a_count_below_one_is_refused(text: str) -> None:
    assert bench_common.positive("3") == 3
    with pytest.raises(argparse.ArgumentTypeError, match="at least 1"):
        bench_common.positive(text)


def test_an_interrupted_report_write_leaves_the_old_report(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    report = tmp_path / "reports" / "report.md"
    bench_common.write_report(report, "old report\n")
    written = Path.write_text

    def interrupted(path: Path, text: str, encoding: str | None = None) -> int:
        written(path, text[:3], encoding=encoding)
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "write_text", interrupted)
    with pytest.raises(KeyboardInterrupt):
        bench_common.write_report(report, "new report\n")
    assert report.read_text(encoding="utf-8") == "old report\n"
    assert list(report.parent.iterdir()) == [report]
