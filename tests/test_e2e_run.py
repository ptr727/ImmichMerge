import contextlib
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from support import default_signals

SCRIPT = Path(__file__).resolve().parent.parent / "frontend" / "e2e" / "run.sh"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None or shutil.which("node") is None,
    reason="needs bash and node, and a test cannot send SIGINT or SIGTERM on Windows",
)

FAKE_DOCKER = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_DIR/calls"
case "$1 $2" in
"ps -a") echo "${FAKE_LEFT:-}" ;;
"ps "*) echo "$FAKE_CONTAINER" ;;
"network ls") echo "${FAKE_NETWORK_LEFT:-}" ;;
"rm -f" | "network rm") [[ -z "${FAKE_RM_FAIL:-}" ]] || exit 1 ;;
"logs "*) echo "app: up" ;;
"run --rm")
    # Not touch: a SIGINT that lands while bash waits for a child which then exits normally is ignored.
    : > "$FAKE_DIR/ready"
    if [[ -n "${FAKE_RUN_IGNORES_TERM:-}" ]]; then
        trap '' TERM
        while :; do sleep 1; done
    fi
    [[ -z "${FAKE_RUN_EXITS:-}" ]] || exit 0
    exec sleep 60
    ;;
esac
"""


def run_script(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=30, check=False)


def test_help_exits_zero_and_names_the_statuses() -> None:
    result = run_script("--help")
    assert result.returncode == 0
    assert "64" in result.stdout
    assert result.stdout.startswith("Usage: frontend/e2e/run.sh")


@pytest.mark.parametrize(
    "arguments", [("--bogus",), ("--out",), ("--grep", "--no-build"), ("--timeout", "abc"), ("--timeout", "0")]
)
def test_a_refused_argument_exits_64(arguments: tuple[str, ...]) -> None:
    result = run_script(*arguments)
    assert result.returncode == 64
    assert "run.sh:" in result.stderr


def wait_for(marker: Path) -> bool:
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        if marker.exists():
            return True
        time.sleep(0.05)
    return marker.exists()


def fake_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    docker = fake_bin / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    return {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "FAKE_DIR": str(tmp_path),
        "FAKE_CONTAINER": "still-listed",
        **extra,
    }


def run_fake(tmp_path: Path, env: dict[str, str], *args: str, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), "--no-build", "--no-large", "--no-merge", "--out", str(tmp_path / "out"), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        preexec_fn=default_signals,
    )


def test_cleanup_attempts_every_removal_and_a_leftover_fails_the_run(tmp_path: Path) -> None:
    env = fake_env(
        tmp_path,
        E2E_RUN_BOUNDED="1",
        FAKE_RUN_EXITS="1",
        FAKE_RM_FAIL="1",
        FAKE_LEFT="ipm-e2e-1-2-small",
        FAKE_NETWORK_LEFT="ipm-e2e-1-2",
    )
    result = run_fake(tmp_path, env)
    calls = (tmp_path / "calls").read_text()
    assert result.returncode == 1
    assert calls.count("rm -f") == 2
    assert "network rm ipm-e2e-" in calls
    assert "could not remove container" in result.stderr
    assert "could not remove network" in result.stderr
    assert "ipm-e2e-1-2-small" in result.stdout
    assert "ipm-e2e-1-2\n" in result.stdout + "\n"


def test_a_clean_run_with_nothing_left_exits_zero(tmp_path: Path) -> None:
    result = run_fake(tmp_path, fake_env(tmp_path, E2E_RUN_BOUNDED="1", FAKE_RUN_EXITS="1"))
    assert result.returncode == 0
    assert "left over after the run" in result.stdout


def test_a_stub_installs_the_uv_version_of_the_dockerfile_from_line(tmp_path: Path) -> None:
    """Dependabot updates only the images that FROM lines name, so the pin has to stay on one."""
    dockerfile = (SCRIPT.parents[2] / "Docker" / "Dockerfile").read_text(encoding="utf-8")
    (version,) = re.findall(r"^FROM ghcr\.io/astral-sh/uv:(\S+) AS uv$", dockerfile, flags=re.MULTILINE)
    assert run_fake(tmp_path, fake_env(tmp_path, E2E_RUN_BOUNDED="1", FAKE_RUN_EXITS="1")).returncode == 0
    assert f"pip install -q uv=={version} " in (tmp_path / "calls").read_text()


def test_a_child_that_ignores_term_is_killed_after_the_grace(tmp_path: Path) -> None:
    env = fake_env(tmp_path, FAKE_RUN_IGNORES_TERM="1", E2E_KILL_GRACE="2")
    started = time.monotonic()
    sink = (tmp_path / "sink").open("w")
    process = subprocess.Popen(
        [
            "bash",
            str(SCRIPT),
            "--no-build",
            "--no-large",
            "--no-merge",
            "--timeout",
            "5",
            "--out",
            str(tmp_path / "out"),
        ],
        env=env,
        stdout=sink,
        stderr=sink,
        start_new_session=True,
        preexec_fn=default_signals,
    )
    try:
        assert (tmp_path / "ready").exists() or wait_for(tmp_path / "ready")
        process.wait(timeout=30)
        assert process.returncode in (137, -signal.SIGKILL)
        assert time.monotonic() - started < 15
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=10)
        sink.close()


@pytest.mark.parametrize("sent", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_cleans_up_then_ends_the_script_by_that_signal(sent: signal.Signals, tmp_path: Path) -> None:
    env = fake_env(tmp_path, E2E_RUN_BOUNDED="1")
    process = subprocess.Popen(
        ["bash", str(SCRIPT), "--no-build", "--no-large", "--no-merge", "--out", str(tmp_path / "out")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        preexec_fn=default_signals,
    )
    try:
        deadline = time.monotonic() + 30
        while not (tmp_path / "ready").exists():
            assert process.poll() is None, process.communicate()
            assert time.monotonic() < deadline, "the script never reached the tests"
            time.sleep(0.05)
        os.killpg(process.pid, sent)
        output, errors = process.communicate(timeout=30)
        assert process.returncode == -sent
        assert f"interrupted by SIG{sent.name[3:]}" in errors
        calls = (tmp_path / "calls").read_text()
        assert "rm -f" in calls
        assert "network rm ipm-e2e-" in calls
        assert "left over after the run" in output
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=10)
