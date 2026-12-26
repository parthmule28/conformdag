"""Semantic review and runtime analysis start only when the caller asks for them."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from cli_boundary_support import (
    CALLER_KEY,
    ISOLATED_NAMES,
    KEY_NAME,
    ProviderStub,
    assert_scanned,
    invoke,
    notes,
    serve_provider,
)
from typer.testing import Result

_OTHER_VALUE = "another-variable-value"
_OTHER_NAME = "FIXTURE_OTHER_SECRET"
_SEMANTIC_NOTE = "note: conformdag.yaml sets semantic.enabled, but semantic review starts only with --semantic\n"
_RUNTIME_NOTE = (
    "note: conformdag.yaml sets runtime.enabled, but runtime analysis starts only with --runtime or --runtime-image\n"
)


@pytest.fixture(name="repository_server")
def repository_server_fixture() -> Iterator[ProviderStub]:
    """A provider that only the scanned repository names."""
    yield from serve_provider()


@pytest.fixture(name="caller_server")
def caller_server_fixture() -> Iterator[ProviderStub]:
    """A provider that the caller names."""
    yield from serve_provider()


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ISOLATED_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(_OTHER_NAME, _OTHER_VALUE)


def _scan(root: Path, *arguments: str) -> Result:
    return invoke("scan", "--path", str(root), *arguments)


def _report(result: Result) -> dict[str, Any]:
    report: dict[str, Any] = json.loads(result.stdout)
    report["run"].pop("timestamp")
    return report


def _configure(root: Path, extra: str) -> None:
    (root / "conformdag.yaml").write_text(
        'config_version: "1"\nscan:\n  policy_pack: policies/pack.yaml\n' + extra, encoding="utf-8"
    )


def _requesting_settings(url: str) -> str:
    return f"semantic:\n  enabled: true\n  base_url: {url}\n  api_key_env: {_OTHER_NAME}\n  model: repo-model\n"


def test_the_project_file_alone_starts_no_semantic_review(
    build_repository: Callable[[Path], Path],
    tmp_path: Path,
    repository_server: ProviderStub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(KEY_NAME, CALLER_KEY)
    plain = build_repository(tmp_path / "plain")
    requesting = build_repository(tmp_path / "requesting")
    _configure(plain, "semantic:\n  model: repo-model\n")
    _configure(requesting, _requesting_settings(repository_server.url))

    expected = _scan(plain)
    result = _scan(requesting)

    assert repository_server.authorizations == []
    assert_scanned(result)
    assert result.exit_code == expected.exit_code
    assert _report(result) == _report(expected)
    assert notes(expected) == ""
    assert notes(result) == _SEMANTIC_NOTE


@pytest.mark.parametrize("flag", ["--no-semantic", "--preview-model-context"])
def test_a_decided_or_previewed_semantic_phase_prints_no_note(
    build_repository: Callable[[Path], Path], tmp_path: Path, repository_server: ProviderStub, flag: str
) -> None:
    root = build_repository(tmp_path / "repo")
    _configure(root, _requesting_settings(repository_server.url))

    result = _scan(root, flag)

    assert result.exit_code in (0, 1), result.stderr
    assert "note:" not in result.stderr
    assert repository_server.authorizations == []


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_semantic_without_a_base_url_option_is_invalid_input(
    build_repository: Callable[[Path], Path],
    tmp_path: Path,
    repository_server: ProviderStub,
    monkeypatch: pytest.MonkeyPatch,
    enabled: str,
) -> None:
    monkeypatch.setenv(KEY_NAME, CALLER_KEY)
    root = build_repository(tmp_path / "repo")
    _configure(root, _requesting_settings(repository_server.url).replace("enabled: true", f"enabled: {enabled}"))

    result = _scan(root, "--semantic")

    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == (
        "error: semantic evaluation requires --semantic-base-url; "
        "the semantic.base_url setting in conformdag.yaml is not used\n"
    )
    assert repository_server.authorizations == []


def test_semantic_without_a_base_url_anywhere_names_only_the_option(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    root = build_repository(tmp_path / "repo")

    result = _scan(root, "--semantic")

    assert result.exit_code == 2
    assert result.stderr == "error: semantic evaluation requires --semantic-base-url\n"


def test_the_key_comes_from_the_fixed_variable_and_the_other_name_is_not_used(
    build_repository: Callable[[Path], Path],
    tmp_path: Path,
    repository_server: ProviderStub,
    caller_server: ProviderStub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = build_repository(tmp_path / "repo")
    _configure(root, _requesting_settings(repository_server.url))

    missing = _scan(root, "--semantic", "--semantic-base-url", caller_server.url)

    assert missing.exit_code == 2
    assert missing.stderr == (
        "error: semantic evaluation requires environment variable CONFORMDAG_MODEL_API_KEY; "
        "the semantic.api_key_env setting in conformdag.yaml is not used\n"
    )
    assert caller_server.authorizations == []

    monkeypatch.setenv(KEY_NAME, CALLER_KEY)
    result = _scan(root, "--semantic", "--semantic-base-url", caller_server.url)

    assert_scanned(result)
    assert notes(result) == ""
    assert set(caller_server.authorizations) == {f"Bearer {CALLER_KEY}"}
    assert repository_server.authorizations == []
    assert json.loads(result.stdout)["run"]["semantic_model"] == "repo-model"


def test_a_file_without_another_key_name_adds_nothing_to_the_missing_key_message(
    build_repository: Callable[[Path], Path], tmp_path: Path, caller_server: ProviderStub
) -> None:
    root = build_repository(tmp_path / "repo")
    _configure(root, "semantic:\n  model: repo-model\n")

    result = _scan(root, "--semantic", "--semantic-base-url", caller_server.url)

    assert result.exit_code == 2
    assert result.stderr == "error: semantic evaluation requires environment variable CONFORMDAG_MODEL_API_KEY\n"


def test_the_documented_semantic_command_still_works(
    build_repository: Callable[[Path], Path],
    tmp_path: Path,
    caller_server: ProviderStub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    documented = (Path(__file__).parents[2] / "docs" / "user-guide.md").read_text(encoding="utf-8")
    assert (
        "conformdag scan \\\n"
        "  --path . \\\n"
        "  --semantic \\\n"
        "  --semantic-base-url https://openrouter.ai/api/v1 \\\n"
        "  --semantic-model deepseek/deepseek-v4-flash \\\n"
        "  --semantic-structured-output\n"
    ) in documented
    monkeypatch.setenv(KEY_NAME, CALLER_KEY)
    root = build_repository(tmp_path / "repo")

    result = _scan(
        root,
        "--semantic",
        "--semantic-base-url",
        caller_server.url,
        "--semantic-model",
        "deepseek/deepseek-v4-flash",
        "--semantic-structured-output",
    )

    assert_scanned(result)
    assert notes(result) == ""
    assert set(caller_server.authorizations) == {f"Bearer {CALLER_KEY}"}


@pytest.fixture(name="docker_calls")
def docker_calls_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put a ``docker`` on PATH that records each call and fails, and return the record."""
    record = tmp_path / "docker-calls"
    programs = tmp_path / "bin"
    programs.mkdir()
    docker = programs / "docker"
    docker.write_text(f'#!/bin/sh\necho "$@" >> "{record}"\nexit 1\n', encoding="utf-8")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}{os.pathsep}{os.environ['PATH']}")
    return record


_IMAGE = "registry.example.test/runtime@sha256:" + "0" * 64


@pytest.mark.parametrize(
    ("settings", "without_the_request", "note"),
    [
        (
            "runtime:\n  enabled: true\n  airflow_version: 3.3.0\n",
            "runtime:\n  airflow_version: 3.3.0\n",
            _RUNTIME_NOTE,
        ),
        (f"runtime:\n  enabled: true\n  image: {_IMAGE}\n", "", _RUNTIME_NOTE),
        (f"runtime:\n  image: {_IMAGE}\n", "", ""),
    ],
    ids=["enabled-profile", "enabled-image", "image"],
)
def test_the_project_file_alone_starts_no_container(
    build_repository: Callable[[Path], Path],
    tmp_path: Path,
    docker_calls: Path,
    settings: str,
    without_the_request: str,
    note: str,
) -> None:
    root = build_repository(tmp_path / "repo")
    _configure(root, without_the_request)
    plain = _scan(root)
    _configure(root, settings)

    result = _scan(root)

    assert not docker_calls.exists()
    assert_scanned(result)
    assert result.exit_code == plain.exit_code
    assert _report(result) == _report(plain)
    assert notes(result) == note


@pytest.mark.parametrize("option", [("--runtime", "3.3.0"), ("--runtime-image", _IMAGE)], ids=["runtime", "image"])
def test_a_runtime_option_still_starts_the_container(
    build_repository: Callable[[Path], Path], tmp_path: Path, docker_calls: Path, option: tuple[str, str]
) -> None:
    root = build_repository(tmp_path / "repo")
    _configure(root, "runtime:\n  enabled: true\n")

    result = _scan(root, *option)

    assert docker_calls.read_text(encoding="utf-8")
    assert result.exit_code == 3, result.stderr
    assert "note:" not in result.stderr


def test_init_writes_no_setting_that_does_nothing(tmp_path: Path) -> None:
    result = invoke("init", "--path", str(tmp_path))

    assert result.exit_code == 0, result.stderr
    written = (tmp_path / "conformdag.yaml").read_text(encoding="utf-8")
    assert "semantic:" not in written
    assert "runtime:" not in written


def test_the_help_says_what_starts_semantic_review() -> None:
    result = invoke("scan", "--help")

    assert result.exit_code == 0
    # Typer colors the help on GitHub Actions.
    help_text = " ".join(re.sub(r"\x1b\[[0-9;]*m", "", result.stdout).replace("\u2502", " ").split())
    assert "it is off without --semantic" in help_text
    assert "API base URL; required with --semantic" in help_text
    assert "defaults to project configuration" not in help_text
