"""Checks on what the image build takes in: test-only code stays out of it, and the other toolchain pins agree with it.

Docker/Dockerfile is the one source for the uv, Python, and Node versions, because Dependabot's docker ecosystem
rewrites only that file. It reads only the images that FROM lines name. frontend/e2e/run.sh reads the uv version from
the Dockerfile. run.sh, .python-version, and the workflows repeat the rest. So these tests fail when a Dependabot bump
leaves a copy behind. They also hold a publish to the frontend checks.
"""

import json
import re
from pathlib import Path

import pytest

from immich_merge.rotation_model import REVISION

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "src" / "immich_merge"
TEST_ONLY_MODULES = ("synthetic", "synthetic_images")


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def only_match(pattern: str, text: str, where: str) -> str:
    """Return the single distinct value the pattern's group captures, failing on none or on two that disagree."""
    values: set[str] = set(re.findall(pattern, text, flags=re.MULTILINE))
    assert len(values) == 1, f"{where}: expected one value for {pattern!r}, found {sorted(values)}"
    return values.pop()


def dockerfile_pins() -> tuple[str, str]:
    """Return the Python image and the Node major the Dockerfile builds with."""
    text = read("Docker/Dockerfile")
    python_image = only_match(r"^FROM\s+(python:\S+)", text, "Docker/Dockerfile")
    node_major = only_match(r"^FROM\s+(?:--platform=\S+\s+)?node:(\d+)", text, "Docker/Dockerfile")
    return python_image, node_major


def test_the_package_holds_no_test_only_module() -> None:
    """The image installs only the package directory, so a module absent here is absent from the image."""
    present = sorted(path.name for path in PACKAGE.rglob("*.py") if path.stem in TEST_ONLY_MODULES)
    assert present == []


def test_the_image_holds_the_rotation_model_file_that_was_measured() -> None:
    text = read("Docker/Dockerfile")
    url = r"https://huggingface\.co/ortusai/rightwayup/resolve/"
    revision = only_match(url + r"([0-9a-f]+)/", text, "Docker/Dockerfile")
    model = only_match(r"^ENV[\s\S]*?IMMICHMERGE_ROTATION_MODEL=\S*/(\S+\.onnx)", text, "Docker/Dockerfile")
    add = r"^ADD --checksum=sha256:(\w+) .*\\\n\s+" + url + r"\w+/(\S+)"
    added = {name: digest for digest, name in re.findall(add, text, flags=re.MULTILINE)}
    rows = [json.loads(line) for line in read("scripts/rotation_bench_files.jsonl").splitlines()]
    (row,) = [row for row in rows if row["source"].endswith("/ortusai/rightwayup") and row["file"] == model]
    assert revision == row["revision"] == REVISION
    assert added[model] == row["sha256"]
    assert set(added) == {model, "LICENSE", "NOTICE"}


def test_the_run_sh_python_image_matches_the_dockerfile() -> None:
    python_image, _ = dockerfile_pins()
    text = read("frontend/e2e/run.sh")
    assert only_match(r'^python_image="([^"]+)"', text, "frontend/e2e/run.sh") == python_image


def test_the_dockerfile_node_major_is_an_lts_line() -> None:
    """Only even Node majors become LTS, and .github/dependabot.yml is carried fleet content, so this test holds it."""
    _, node_major = dockerfile_pins()
    assert int(node_major) % 2 == 0, f"Docker/Dockerfile builds on Node {node_major}, an odd major that is never LTS"


@pytest.mark.parametrize("workflow", ["test-frontend-task.yml", "test-immich-tier2.yml"])
def test_the_workflow_node_major_matches_the_dockerfile(workflow: str) -> None:
    _, node_major = dockerfile_pins()
    text = read(f".github/workflows/{workflow}")
    assert only_match(r"^\s*node-version:\s*'?(\d+)'?\s*$", text, workflow) == node_major


def test_a_publish_needs_the_unfiltered_frontend_checks() -> None:
    text = read(".github/workflows/publish-release.yml")
    jobs = dict(re.findall(r"^  ([\w-]+):\n((?:(?:    .*)?\n)+)", text, flags=re.MULTILINE))
    assert "    uses: ./.github/workflows/test-frontend-task.yml\n" in jobs["frontend"]
    assert "    needs: [plan]\n    if: ${{ needs.plan.outputs.publish == 'true' }}\n" in jobs["frontend"]
    assert re.search(r"^    needs: \[.*\bfrontend\b.*\]$", jobs["publish"], flags=re.MULTILINE)
    assert re.search(r"^    if: .* && needs\.frontend\.result == 'success' \}\}$", jobs["publish"], flags=re.MULTILINE)


def test_the_tested_python_line_matches_the_image() -> None:
    python_image, _ = dockerfile_pins()
    image_minor = only_match(r"^python:(\d+\.\d+)\b", python_image, "Docker/Dockerfile")
    assert read(".python-version").strip() == image_minor
    assert only_match(r'^requires-python = ">=(\d+\.\d+)"', read("pyproject.toml"), "pyproject.toml") == image_minor
    # A python-versions list may name more lines, so the check reads the first, the line the lint job runs on.
    workflows = read(".github/workflows/test-pull-request.yml") + read(".github/workflows/publish-release.yml")
    assert only_match(r"^\s*python-versions:\s*'\[\"([^\"]+)\"", workflows, "the workflows") == image_minor
