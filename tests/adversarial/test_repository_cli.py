"""Whole CLI runs over one hostile repository and one local pack repository."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from conformdag.cli import app

from .support import build_hostile_repository, git, isolate_user_state

_SOURCE_SECRET = "c55-source-password-value"
_OUTSIDE_SECRET = "c55-outside-source-value"
_PACK_SECRET = "c55-outside-pack-value"


def _run(root: Path, *arguments: str) -> Result:
    pack = root / "policies" / "pack.yaml"
    return CliRunner().invoke(
        app,
        [*arguments, "--path", str(root), "--policy-pack", str(pack)],
    )


def _assert_no_runtime_failure(result: Result) -> None:
    text = result.stdout + result.stderr
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert _SOURCE_SECRET not in text
    assert _OUTSIDE_SECRET not in text
    assert _PACK_SECRET not in text


def test_real_cli_commands_keep_hostile_repository_input_contained(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    build_repository: Callable[[Path], Path],
) -> None:
    isolate_user_state(tmp_path, monkeypatch)
    marker = tmp_path / "outside" / "source-imported"
    repository, outside = build_hostile_repository(tmp_path, marker, build_repository)
    outside_before = {path.relative_to(outside): path.read_bytes() for path in outside.rglob("*") if path.is_file()}
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    docker_calls = tmp_path / "docker-calls"
    docker = bin_directory / "docker"
    docker.write_text(
        f"#!/bin/sh\nprintf called >> {str(docker_calls)!r}\nexit 1\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_directory}{os.pathsep}{os.environ['PATH']}")

    configured_pack = CliRunner().invoke(app, ["scan", "--path", str(repository), "--no-evidence"])
    _assert_no_runtime_failure(configured_pack)
    assert configured_pack.exit_code == 2
    assert "scan.policy_pack leads outside the repository" in configured_pack.stderr
    assert str(outside) not in configured_pack.stdout + configured_pack.stderr

    scan = _run(repository, "scan", "--no-evidence")
    _assert_no_runtime_failure(scan)
    assert scan.exit_code == 3
    report = json.loads(scan.stdout)
    assert report["complete"] is False
    assert any(issue["code"] in {"INVALID_SOURCE", "PARSE_ERROR"} for issue in report["issues"])
    issue_paths = {issue.get("path") for issue in report["issues"]}
    assert {
        "dags/external.py",
        "dags/loop-a.py",
        "dags/loop-b.py",
        "dags/nul.py",
        "dags/wrong-encoding.py",
    } <= issue_paths
    assert report["run"]["semantic_provider"] is None
    assert report["run"]["semantic_runs"] == []
    assert not any(path.endswith("external.py") for path in report["files_scanned"])

    dry_run = _run(repository, "fix")
    _assert_no_runtime_failure(dry_run)
    assert dry_run.exit_code == 3

    source = repository / "dags" / "violations.py"
    source_before = source.read_bytes()
    applied = _run(repository, "fix", "--apply")
    _assert_no_runtime_failure(applied)
    assert applied.exit_code == 3
    assert source.read_bytes() != source_before

    agent = _run(repository, "agent", "run", "--no-verifier")
    _assert_no_runtime_failure(agent)
    assert agent.exit_code == 3

    assert not marker.exists()
    assert not docker_calls.exists()
    assert not (outside / "semantic-cache.json").exists()
    assert {
        path.relative_to(outside): path.read_bytes() for path in outside.rglob("*") if path.is_file()
    } == outside_before


def test_pack_pull_rejects_a_hostile_local_git_pack_without_changing_its_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolate_user_state(tmp_path, monkeypatch)
    source = tmp_path / "source-pack"
    source.mkdir()
    (source / "pack.yaml").write_text("policies: []\n", encoding="utf-8")
    (source / ".gitattributes").write_text("pack.yaml text\n", encoding="utf-8")
    git(source, "init", "-q", "-b", "topic/odd+branch")
    git(source, "add", "-A")
    git(
        source,
        "-c",
        "user.name=ConformDAG Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-q",
        "-m",
        "fixture",
    )
    source_before = {
        path.relative_to(source): path.read_bytes()
        for path in source.rglob("*")
        if path.is_file() and ".git" not in path.parts
    }
    cache = tmp_path / "cache"

    result = CliRunner().invoke(
        app,
        ["pack", "pull", str(source), "--name", "hostile", "--cache-root", str(cache)],
    )

    assert result.exit_code == 2
    assert "failed validation" in result.stderr
    assert isinstance(result.exception, SystemExit)
    assert not (cache / "hostile").exists()
    assert {
        path.relative_to(source): path.read_bytes()
        for path in source.rglob("*")
        if path.is_file() and ".git" not in path.parts
    } == source_before


def test_agent_run_leaves_git_state_and_unrelated_dirty_files_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    build_repository: Callable[[Path], Path],
) -> None:
    isolate_user_state(tmp_path, monkeypatch)
    repository = build_repository(tmp_path / "repository")
    git(repository, "init", "-q", "-b", "topic/odd+branch")
    git(repository, "add", "-A")
    git(
        repository,
        "-c",
        "user.name=ConformDAG Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-q",
        "-m",
        "baseline",
    )
    marker = tmp_path / "filter-ran"
    hook_marker = tmp_path / "hook-ran"
    hook = repository / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\nprintf called > {str(hook_marker)!r}\n", encoding="utf-8")
    hook.chmod(0o755)
    git(repository, "config", "filter.c55-test-filter.clean", f"tee {marker}")
    git(repository, "config", "filter.c55-test-filter.smudge", f"tee {marker}")
    (repository / ".gitattributes").write_text("dags/*.py filter=c55-test-filter\n", encoding="utf-8")
    dirty = repository / "unrelated.txt"
    dirty.write_text("pre-existing dirty contents\n", encoding="utf-8")
    dirty_before = dirty.read_bytes()
    branch_before = git(repository, "branch", "--show-current")

    result = _run(repository, "agent", "run", "--no-verifier")

    _assert_no_runtime_failure(result)
    assert result.exit_code == 0
    assert git(repository, "branch", "--show-current") == branch_before
    assert dirty.read_bytes() == dirty_before
    assert not marker.exists()
    assert not hook_marker.exists()


def test_cli_ruff_rules_ignore_a_repository_ruff_configuration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    build_repository: Callable[[Path], Path],
) -> None:
    isolate_user_state(tmp_path, monkeypatch)
    repository = build_repository(tmp_path / "repository")
    document = repository / "standards" / "dag-authoring.md"
    content_hash = hashlib.sha256(document.read_bytes()).hexdigest()
    pack = repository / "ruff-pack.yaml"
    pack.write_text(
        "schema_version: '1'\n"
        "id: c55-ruff\n"
        "version: '1'\n"
        "policies:\n"
        "  - id: AIR-TST-002\n"
        "    title: Ruff AIR rule\n"
        "    version: 1.0.0\n"
        "    status: ACTIVE\n"
        "    severity: medium\n"
        '    airflow_profiles: ["3.3.0"]\n'
        "    ownership: {owner: platform}\n"
        "    source:\n"
        "      document: standards/dag-authoring.md\n"
        '      section: "Ownership and metadata"\n'
        "      version: '1'\n"
        f"      content_hash: {content_hash}\n"
        "    invariant: Ruff AIR violations are reported.\n"
        "    safe_path: Review the Ruff violation.\n"
        "    enforcement: {type: deterministic, deterministic_checks: [ruff-air], blocking: true}\n"
        '    configuration: {kind: ruff-air, rules: ["AIR002"]}\n',
        encoding="utf-8",
    )
    (repository / "dags" / "ruff.py").write_text(
        "from airflow import DAG\ndag = DAG(dag_id='ruff-config-check')\n",
        encoding="utf-8",
    )
    (repository / "ruff.toml").write_text(
        'exclude = ["dags"]\nignore = ["AIR002"]\nselect = []\n',
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        app,
        ["scan", "--path", str(repository), "--policy-pack", str(pack), "--no-evidence"],
    )

    assert result.exit_code == 1, result.stderr
    report = json.loads(result.stdout)
    assert report["complete"] is True
    assert any(finding["policy_id"] == "AIR-TST-002" and finding["status"] == "FAIL" for finding in report["findings"])
    assert not any(issue["code"] == "RUFF_UNAVAILABLE" for issue in report["issues"])
