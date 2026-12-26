"""CLI workspace initialization and diagnostics tests."""

import hashlib
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from cli_test_support import write_yaml as _write_yaml
from typer.testing import CliRunner

from conformdag.cli import app
from conformdag.models import ProjectConfig
from conformdag.packpull import DEFAULT_CACHE_ROOT
from conformdag.semantic.cache import semantic_cache_lock_path


def _recording_which(result: str | None) -> tuple[Callable[[str], str | None], list[str]]:
    calls: list[str] = []

    def which(command: str) -> str | None:
        calls.append(command)
        return result

    return which, calls


def test_init_writes_quoted_scan_globs(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["init", "--path", str(tmp_path)])

    assert result.exit_code == 0
    config = (tmp_path / "conformdag.yaml").read_text(encoding="utf-8")
    assert '"dags/**/*.py"' in config
    assert "policy_pack: policies/pack.yaml" in config


def test_init_writes_workspace_scaffold(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["init", "--path", str(tmp_path)])

    assert result.exit_code == 0
    workspace = (tmp_path / "conformdag-workspace.yaml").read_text(encoding="utf-8")
    assert "schema_version" in workspace
    assert "policy_packs:" in workspace


def test_init_ignores_what_conformdag_generates_and_keeps_suppressions(tmp_path: Path) -> None:
    def git(*arguments: str) -> str:
        command = ["git", "-c", f"core.excludesFile={os.devnull}", *arguments]
        return subprocess.run(command, cwd=tmp_path, check=True, capture_output=True, text=True).stdout

    git("init", "-q")
    assert CliRunner().invoke(app, ["init", "--path", str(tmp_path)]).exit_code == 0
    cache = tmp_path / ProjectConfig().semantic.cache_path
    state = cache.parent
    generated = [
        cache,
        semantic_cache_lock_path(cache),
        cache.with_name(f".{cache.name}.k3fj9.tmp"),  # left behind when a write is interrupted
        state / "agent-verdict-cache.json",
        tmp_path / DEFAULT_CACHE_ROOT / ".org-version-1" / "pack.yaml",
        tmp_path / DEFAULT_CACHE_ROOT / ".org.lock",
        state / "report.sarif",  # written by the GitHub Action
        state / "benchmark-report.json",  # the paths the user guide gives `benchmark`
        state / "benchmark-report.md",
    ]
    for path in generated:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("generated\n", encoding="utf-8")

    git("add", "-A")

    assert git("ls-files", ".conformdag").splitlines() == [".conformdag/.gitignore", ".conformdag/suppressions.yaml"]


def test_doctor_reports_healthy_tmp_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert CliRunner().invoke(app, ["init", "--path", str(tmp_path)]).exit_code == 0
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CONFORMDAG_PLATFORM_DSN", raising=False)
    which, which_calls = _recording_which(None)
    monkeypatch.setattr("conformdag.cli.utility.shutil.which", which)

    result = CliRunner().invoke(app, ["doctor"])

    assert which_calls == ["docker"]
    assert result.exit_code == 0
    assert "config" in result.stdout
    assert "pack" in result.stdout
    assert "WARN docker" in result.stdout


def test_doctor_reports_platform_dsn_reachability(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert CliRunner().invoke(app, ["init", "--path", str(tmp_path)]).exit_code == 0
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", f"sqlite:///{tmp_path / 'platform.db'}")
    which, which_calls = _recording_which("/usr/bin/docker")
    monkeypatch.setattr("conformdag.cli.utility.shutil.which", which)

    result = CliRunner().invoke(app, ["doctor"])

    assert which_calls == ["docker"]
    assert result.exit_code == 0
    assert "platform-dsn" in result.stdout
    assert "reachable" in result.stdout


def test_doctor_uses_configured_policy_pack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "policies").mkdir()
    (tmp_path / "configured").mkdir()
    _write_yaml(
        tmp_path / "policies" / "pack.yaml",
        {"schema_version": "1", "id": "implicit", "version": "1", "policies": []},
    )
    _write_yaml(
        tmp_path / "configured" / "pack.yaml",
        {"schema_version": "1", "id": "configured", "version": "1", "policies": []},
    )
    (tmp_path / "conformdag.yaml").write_text(
        'config_version: "1"\nscan:\n  policy_pack: configured/pack.yaml\n', encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CONFORMDAG_PLATFORM_DSN", raising=False)
    which, which_calls = _recording_which("/usr/bin/docker")
    monkeypatch.setattr("conformdag.cli.utility.shutil.which", which)

    result = CliRunner().invoke(app, ["doctor"])

    assert which_calls == ["docker"]
    assert result.exit_code == 0
    assert "PASS pack: configured 1" in result.stdout


def test_doctor_accepts_the_real_org_pack(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    monkeypatch.delenv("CONFORMDAG_PLATFORM_DSN", raising=False)
    which, which_calls = _recording_which("/usr/bin/docker")
    monkeypatch.setattr("conformdag.cli.utility.shutil.which", which)

    result = CliRunner().invoke(app, ["doctor"])

    assert which_calls == ["docker"]
    assert result.exit_code == 0, result.stderr
    assert "PASS pack: conformdag-default" in result.stdout


def test_doctor_reports_unknown_hybrid_deterministic_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "policies").mkdir()
    standards = tmp_path / "standards" / "dag-authoring.md"
    standards.parent.mkdir()
    standards.write_text("# DAG Authoring Standards\n\n## Ownership and metadata\n", encoding="utf-8")
    content_hash = hashlib.sha256(standards.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    _write_yaml(
        tmp_path / "policies" / "pack.yaml",
        {
            "schema_version": "1",
            "id": "hybrid-pack",
            "version": "1",
            "policies": [
                {
                    "id": "AIR-TST-900",
                    "title": "Hybrid policy",
                    "version": "1.0.0",
                    "status": "ACTIVE",
                    "severity": "medium",
                    "airflow_profiles": ["3.3.0"],
                    "ownership": {"owner": "platform"},
                    "source": {
                        "document": "standards/dag-authoring.md",
                        "section": "Ownership and metadata",
                        "version": "1",
                        "content_hash": content_hash,
                    },
                    "invariant": "Hybrid checks use registered deterministic evaluators.",
                    "safe_path": "Use a registered deterministic check.",
                    "enforcement": {
                        "type": "hybrid",
                        "deterministic_checks": ["unknown-hybrid"],
                        "model_check": True,
                    },
                    "configuration": {"kind": "required-owner", "allowed_values": ["platform"]},
                }
            ],
        },
    )
    (tmp_path / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CONFORMDAG_PLATFORM_DSN", raising=False)
    which, which_calls = _recording_which("/usr/bin/docker")
    monkeypatch.setattr("conformdag.cli.utility.shutil.which", which)

    result = CliRunner().invoke(app, ["doctor"])

    assert which_calls == ["docker"]
    assert result.exit_code == 1
    assert "unknown deterministic check 'unknown-hybrid'" in result.stdout


def test_doctor_fails_when_configured_platform_dsn_is_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert CliRunner().invoke(app, ["init", "--path", str(tmp_path)]).exit_code == 0
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", "postgresql://invalid-host.invalid/conformdag")
    which, which_calls = _recording_which("/usr/bin/docker")
    monkeypatch.setattr("conformdag.cli.utility.shutil.which", which)

    result = CliRunner().invoke(app, ["doctor"])

    assert which_calls == ["docker"]
    assert result.exit_code == 1
    assert "FAIL platform-dsn" in result.stdout
