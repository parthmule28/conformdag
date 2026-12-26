"""A container that a scan stops waiting for is removed, and no other one.

A stand-in ``docker`` program records its calls, so these tests need no Docker.
"""

from __future__ import annotations

import logging
import os
import re
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

import conformdag.runtime.docker as docker_owner
from conformdag.models import ProjectRuntimeConfig, RuntimeManifest
from conformdag.runtime import RuntimePhaseError, build_runtime_manifest

IMAGE = "registry.example/airflow@sha256:" + "f" * 64
HANG = "exec sleep 30"
INTERRUPT = "kill -INT $PPID; exec sleep 30"  # like Ctrl-C, but only the Python process gets it
REFUSE = "echo 'Error: device is busy' >&2; exit 1"
# A test run in the background ignores SIGINT, and its children inherit that.
RUN_CLI = (
    "import signal; signal.signal(signal.SIGINT, signal.default_int_handler); from conformdag.cli import app; app()"
)


def _stand_in(directory: Path, *, run: str = "echo '[]'", rm: str = ":") -> Path:
    """Write a ``docker`` that records its arguments and then does what the test asks."""
    program = directory / "docker"
    program.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" --end-- >> "{directory / "calls"}"\n'
        f'case "$1" in\n  run) {run} ;;\n  rm) {rm} ;;\nesac\n',
        encoding="utf-8",
    )
    program.chmod(0o755)
    return program


def _calls(directory: Path) -> list[list[str]]:
    recorded = (directory / "calls").read_text(encoding="utf-8")
    return [call.splitlines() for call in recorded.split("--end--\n") if call]


def _name_of(run_call: list[str]) -> str:
    return run_call[run_call.index("--name") + 1]


def _manifest(root: Path) -> RuntimeManifest:
    config = ProjectRuntimeConfig(enabled=True, image=IMAGE)
    return build_runtime_manifest(root, config, ["AIR-DET-001"], ["dags/**/*.py"], [])


@pytest.fixture(name="ctrl_c")
def ctrl_c_fixture() -> Iterator[None]:
    """Make SIGINT raise ``KeyboardInterrupt``, also in a test run that ignores it."""
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, previous)


def test_timeout_removes_the_container_this_run_started(tmp_path: Path) -> None:
    runner = docker_owner.DockerRunner(str(_stand_in(tmp_path, run=HANG)))

    with pytest.raises(RuntimePhaseError) as caught:
        runner.run_manifest(_manifest(tmp_path), IMAGE, 1)

    assert str(caught.value) == "runtime analysis timed out after 1 seconds"
    run_call, remove_call = _calls(tmp_path)
    name = _name_of(run_call)
    assert re.fullmatch(r"conformdag-runtime-[0-9a-f]{32}", name)
    assert remove_call == ["rm", "--force", "--volumes", name]


def test_each_run_names_its_own_container_and_removes_nothing(tmp_path: Path) -> None:
    runner = docker_owner.DockerRunner(str(_stand_in(tmp_path)))
    manifest = _manifest(tmp_path)

    runner.run_manifest(manifest, IMAGE, 30)
    runner.run_manifest(manifest, IMAGE, 30)

    first, second = _calls(tmp_path)
    assert _name_of(first) != _name_of(second)


@pytest.mark.parametrize(
    ("remove", "reason"),
    [(REFUSE, "Error: device is busy"), (HANG, "no answer after 1 seconds")],
    ids=["removal-fails", "removal-hangs"],
)
def test_timeout_stays_the_error_and_names_a_container_that_may_remain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remove: str, reason: str
) -> None:
    monkeypatch.setattr(docker_owner, "_REMOVE_TIMEOUT_SECONDS", 1)
    program = _stand_in(tmp_path, run=HANG, rm=remove)

    with pytest.raises(RuntimePhaseError) as caught:
        docker_owner.DockerRunner(str(program)).run_manifest(_manifest(tmp_path), IMAGE, 1)

    name = _name_of(_calls(tmp_path)[0])
    message = str(caught.value)
    assert message.startswith("runtime analysis timed out after 1 seconds. ")
    assert reason in message
    assert message.endswith(f"{program} rm --force {name}")


@pytest.mark.usefixtures("ctrl_c")
def test_interrupt_removes_the_container_and_stays_an_interrupt(tmp_path: Path) -> None:
    runner = docker_owner.DockerRunner(str(_stand_in(tmp_path, run=INTERRUPT)))

    with pytest.raises(KeyboardInterrupt):
        runner.run_manifest(_manifest(tmp_path), IMAGE, 30)

    run_call, remove_call = _calls(tmp_path)
    assert remove_call == ["rm", "--force", "--volumes", _name_of(run_call)]


@pytest.mark.usefixtures("ctrl_c")
@pytest.mark.parametrize("run", [HANG, INTERRUPT], ids=["after-a-timeout", "after-an-interrupt"])
def test_interrupt_during_removal_names_the_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, run: str
) -> None:
    # The platform worker stops this logger from reaching the handler that caplog reads.
    monkeypatch.setattr(logging.getLogger("conformdag"), "propagate", True)
    program = _stand_in(tmp_path, run=run, rm=INTERRUPT)

    with pytest.raises(KeyboardInterrupt):
        docker_owner.DockerRunner(str(program)).run_manifest(_manifest(tmp_path), IMAGE, 1)

    name = _name_of(_calls(tmp_path)[0])
    assert f"{program} rm --force {name}" in caplog.text


def test_a_docker_that_cannot_start_keeps_its_error_and_removes_nothing(tmp_path: Path) -> None:
    with (
        patch("conformdag.runtime.subprocess.run", side_effect=OSError("docker missing")) as mocked,
        pytest.raises(RuntimePhaseError, match="^Docker command failed: docker missing$"),
    ):
        docker_owner.DockerRunner().run_manifest(_manifest(tmp_path), IMAGE, 30)

    assert mocked.call_count == 1


@pytest.mark.parametrize(("remove", "warns"), [(":", False), (REFUSE, True)], ids=["removed", "not-removed"])
def test_ctrl_c_ends_the_scan_command_with_130_and_removes_the_container(
    tmp_path: Path, build_repository: Callable[[Path], Path], remove: str, warns: bool
) -> None:
    repository = build_repository(tmp_path / "repo")
    _stand_in(tmp_path, run=INTERRUPT, rm=remove)

    completed = subprocess.run(
        [sys.executable, "-c", RUN_CLI, "scan", "--path", str(repository), "--runtime-image", IMAGE],
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert completed.returncode == 130, completed.stderr
    run_call, remove_call = [call for call in _calls(tmp_path) if call[0] in {"run", "rm"}]
    name = _name_of(run_call)
    assert remove_call == ["rm", "--force", "--volumes", name]
    assert (f"docker rm --force {name}" in completed.stderr) is warns
