"""CLI output and diagnostic routing tests."""

import hashlib
import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace
from typing import Any, NoReturn, TextIO, cast
from unittest.mock import patch

import pytest
from ruamel.yaml import YAML
from typer.core import TyperGroup, TyperOption
from typer.main import get_command
from typer.testing import CliRunner

from conformdag.application import (
    BaselineInput,
    EffectiveScanConfiguration,
    RuntimeExecutor,
    ScanExecutionResult,
    ScanOptions,
    ScanOverrides,
    resolve_effective_configuration,
)
from conformdag.cli import app
from conformdag.models import (
    AirflowProfile,
    EnforcementType,
    Finding,
    FindingEvidence,
    FindingLocation,
    FindingStatus,
    GateResult,
    ProjectRuntimeConfig,
    RunIssue,
    RunMetadata,
    RuntimeObservation,
    ScanReport,
    SemanticAuditEvidence,
    Severity,
)
from conformdag.runtime import RuntimePhaseError
from conformdag.scan import SemanticProvider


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


def test_policy_hash_prints_sha256_of_document(tmp_path: Path) -> None:
    document = tmp_path / "standards.md"
    document.write_text("hello\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["policy", "hash", str(document)])

    assert result.exit_code == 0
    assert result.stdout.strip() == hashlib.sha256(b"hello\n").hexdigest()


def test_policy_new_rejects_unknown_kind() -> None:
    result = CliRunner().invoke(app, ["policy", "new", "AIR-TST-999", "--kind", "nope"])

    assert result.exit_code != 0
    assert "unknown check kind" in result.stderr


@pytest.mark.parametrize("kind", ["idempotence", "orchestration-boundary", "approved-abstractions"])
def test_policy_new_rejects_non_executable_catalogue_kind(kind: str) -> None:
    result = CliRunner().invoke(app, ["policy", "new", "AIR-TST-999", "--kind", kind])

    assert result.exit_code != 0
    assert "unknown check kind" in result.stderr


def test_policy_configuration_delegates_to_catalogue(monkeypatch: pytest.MonkeyPatch) -> None:
    import conformdag.cli.policy as cli_policy

    expected = {"kind": "required-owner", "allowed_values": ["catalogue"]}
    calls: list[str] = []

    def fake_check_spec(kind: str) -> SimpleNamespace:
        calls.append(kind)
        assert kind == "effective-owner"
        return SimpleNamespace(evaluator=object(), scaffold_factory=lambda: expected.copy())

    monkeypatch.setattr(cli_policy, "check_spec", fake_check_spec)
    policy_configuration = cast(Callable[[str], dict[str, object]], cli_policy.__dict__["_policy_configuration"])

    assert policy_configuration("effective-owner") == expected
    assert calls == ["effective-owner"]


def test_policy_new_scaffolds_valid_policy_for_every_registered_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conformdag.evaluator import CHECK_EVALUATORS
    from conformdag.models import Policy, PolicyPack
    from conformdag.policy import validate_policy_provenance

    document = tmp_path / "standards" / "dag-authoring.md"
    document.parent.mkdir()
    document.write_text(
        "# DAG Authoring Standards\n\n## Execution safety\n\nUse safe defaults.\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    for index, kind in enumerate(CHECK_EVALUATORS):
        result = CliRunner().invoke(app, ["policy", "new", f"AIR-TST-{index:03d}", "--kind", kind])

        assert result.exit_code == 0, result.stderr
        block = YAML(typ="safe").load(result.stdout)  # pyright: ignore[reportUnknownMemberType]
        policy = Policy.model_validate(block)
        pack = PolicyPack(schema_version="1", id="test", version="1", policies=[policy])
        assert (
            validate_policy_provenance(
                pack,
                pack_path=tmp_path / "policies" / "pack.yaml",
                repository_root=tmp_path,
            )
            == []
        )
        if kind == "ruff-air":
            assert block["configuration"]["rules"] == ["AIR001", "AIR002", "AIR301", "AIR302", "AIR311", "AIR312"]


def test_init_writes_workspace_scaffold(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["init", "--path", str(tmp_path)])

    assert result.exit_code == 0
    workspace = (tmp_path / "conformdag-workspace.yaml").read_text(encoding="utf-8")
    assert "schema_version" in workspace
    assert "policy_packs:" in workspace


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
    monkeypatch.chdir(Path(__file__).resolve().parents[1])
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


def test_baseline_set_reports_platform_initialization_sqlalchemy_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.exc import SQLAlchemyError

    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", "sqlite:///platform.db")
    monkeypatch.setenv("CONFORMDAG_PLATFORM_TOKEN", "secret-token")

    def fail_initialize_session_factory(_dsn: str) -> NoReturn:
        raise SQLAlchemyError("migration failed")

    monkeypatch.setattr(
        "conformdag.platform.persistence.migrations.initialize_session_factory",
        fail_initialize_session_factory,
    )

    result = CliRunner().invoke(app, ["baseline", "set", "scan1"])

    assert result.exit_code == 2
    assert "migration failed" in result.stderr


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


def test_baseline_set_marks_scan_in_platform_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.db import RepositoryRow, ScanRow, initialize_session_factory

    dsn = f"sqlite:///{tmp_path / 'platform.db'}"
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", dsn)
    monkeypatch.setenv("CONFORMDAG_PLATFORM_TOKEN", "secret-token")
    factory = initialize_session_factory(dsn)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="core-dags", path=str(tmp_path)))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="succeeded", complete=True))
        session.commit()

    result = CliRunner().invoke(app, ["baseline", "set", "scan1"])

    assert result.exit_code == 0
    assert "baseline set" in result.stdout
    with factory() as session:
        repository = session.get(RepositoryRow, "repo1")
        assert repository is not None
        assert repository.baseline_scan_id == "scan1"


def test_baseline_eligibility_rejects_ineligible_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.db import RepositoryRow, ScanRow, initialize_session_factory

    dsn = f"sqlite:///{tmp_path / 'platform.db'}"
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", dsn)
    monkeypatch.setenv("CONFORMDAG_PLATFORM_TOKEN", "secret-token")
    factory = initialize_session_factory(dsn)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="core-dags", path=str(tmp_path)))
        for status in ("queued", "failed", "cancelled"):
            session.add(ScanRow(id=f"scan-{status}", repository_id="repo1", status=status))
        session.add(ScanRow(id="scan-incomplete", repository_id="repo1", status="succeeded", complete=False))
        session.commit()

    for scan_id in ("scan-queued", "scan-failed", "scan-cancelled", "scan-incomplete"):
        result = CliRunner().invoke(app, ["baseline", "set", scan_id])

        assert result.exit_code == 2
        assert "eligible" in result.stderr
        assert result.stderr.count("error:") == 1, "intentional exits must not be re-caught and re-failed"

    with factory() as session:
        repository = session.get(RepositoryRow, "repo1")
        assert repository is not None
        assert repository.baseline_scan_id is None


def test_baseline_set_missing_scan_reports_single_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.db import RepositoryRow, initialize_session_factory

    dsn = f"sqlite:///{tmp_path / 'platform.db'}"
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", dsn)
    monkeypatch.setenv("CONFORMDAG_PLATFORM_TOKEN", "secret-token")
    factory = initialize_session_factory(dsn)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="core-dags", path=str(tmp_path)))
        session.commit()

    result = CliRunner().invoke(app, ["baseline", "set", "missing-scan"])

    assert result.exit_code == 2
    assert result.stderr.count("error:") == 1
    assert "scan not found: missing-scan" in result.stderr


def test_validate_policies_accepts_bundled_community_alias() -> None:
    result = CliRunner().invoke(app, ["validate-policies", "--path", "community"])

    assert result.exit_code == 0
    assert "valid policy pack: conformdag-community" in result.stdout


def test_validate_policies_rejects_unknown_gate_policy_references(tmp_path: Path) -> None:
    (tmp_path / "policies").mkdir()
    (tmp_path / "standards").mkdir()
    (tmp_path / "standards/dag-authoring.md").write_text("# DAG Authoring Standards\n", encoding="utf-8")
    (tmp_path / "policies/pack.yaml").write_text(
        "schema_version: '1'\n"
        "id: x\n"
        "version: '1'\n"
        "policies: []\n"
        "quality_gates:\n"
        "  - id: default\n"
        "    rules:\n"
        "      - type: always-block\n"
        "        policy_ids: [AIR-DET-999]\n",
        encoding="utf-8",
    )
    (tmp_path / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")

    result = CliRunner().invoke(app, ["validate-policies", "--path", str(tmp_path / "policies" / "pack.yaml")])

    assert result.exit_code != 0
    assert "AIR-DET-999" in result.stderr


def test_scan_fails_closed_on_unknown_check(tmp_path: Path) -> None:
    root = _write_gate_repo(tmp_path, with_gate=False, owner=None)
    pack: dict[str, Any] = YAML(typ="safe").load((root / "pack.yaml").read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType]
    pack["policies"][0]["enforcement"]["deterministic_checks"] = ["missing-check"]
    _write_yaml(root / "pack.yaml", pack)

    result = CliRunner().invoke(
        app, ["scan", "--path", str(root), "--policy-pack", str(root / "pack.yaml"), "--format", "json"]
    )

    assert result.exit_code == 2
    assert "unknown deterministic check" in result.stderr


def test_validate_policies_fails_closed_on_unknown_check(tmp_path: Path) -> None:
    (tmp_path / "policies").mkdir()
    (tmp_path / "standards").mkdir()
    content = "# DAG Authoring Standards\n\n## Ownership and metadata\n"
    (tmp_path / "standards/dag-authoring.md").write_text(content, encoding="utf-8")
    content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    (tmp_path / "policies/pack.yaml").write_text(
        "schema_version: '1'\n"
        "id: x\n"
        "version: '1'\n"
        "policies:\n"
        "  - id: AIR-TST-901\n"
        "    title: Owner policy\n"
        "    version: '1.0.0'\n"
        "    status: ACTIVE\n"
        "    severity: high\n"
        "    airflow_profiles: ['3.3.0']\n"
        "    ownership: {owner: platform}\n"
        "    source:\n"
        "      document: standards/dag-authoring.md\n"
        "      section: Ownership and metadata\n"
        f"      content_hash: '{content_hash}'\n"
        "    invariant: Every DAG declares an owner.\n"
        "    safe_path: An owner is present.\n"
        "    enforcement: {type: deterministic, deterministic_checks: [missing-check]}\n"
        "    configuration: {kind: required-owner, allowed_values: [platform]}\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(app, ["validate-policies", "--path", str(tmp_path / "policies" / "pack.yaml")])

    assert result.exit_code == 2
    assert "unknown deterministic check" in result.stderr


def test_terminal_scan_output_is_human_readable() -> None:
    result = CliRunner().invoke(app, ["scan", "--path", ".", "--format", "terminal"])

    assert result.exit_code == 0
    assert "ConformDAG scan complete" in result.stdout
    assert "Result fingerprint:" in result.stdout
    assert "scan complete:" in result.stderr


def test_json_scan_output_is_machine_readable_and_keeps_diagnostics_off_stdout() -> None:
    result = CliRunner().invoke(app, ["scan", "--path", ".", "--format", "json"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["report_version"] == "2"
    assert "scan complete:" not in result.stdout
    assert "scan complete:" in result.stderr


def test_sarif_and_html_outputs_are_parseable_files(tmp_path: Path) -> None:
    sarif_path = tmp_path / "report.sarif"
    sarif = CliRunner().invoke(app, ["scan", "--path", ".", "--format", "sarif", "--output", str(sarif_path)])
    assert sarif.exit_code == 0
    sarif_payload = json.loads(sarif_path.read_text(encoding="utf-8"))
    assert sarif_payload["version"] == "2.1.0"
    assert sarif_payload["runs"][0]["automationDetails"]["id"]

    html_path = tmp_path / "report.html"
    html = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            ".",
            "--format",
            "html",
            "--output",
            str(html_path),
            "--no-evidence",
        ],
    )
    assert html.exit_code == 0
    rendered = html_path.read_text(encoding="utf-8")
    assert '<html lang="en">' in rendered
    assert '<th scope="col">Policy</th>' in rendered
    assert "DAG owner=" not in rendered


def test_html_scan_requires_an_explicit_destination() -> None:
    result = CliRunner().invoke(app, ["scan", "--path", ".", "--format", "html"])

    assert result.exit_code == 2
    assert "HTML output requires --output" in result.output


def test_preview_model_context_is_local_and_provider_free() -> None:
    result = CliRunner().invoke(app, ["scan", "--path", ".", "--preview-model-context"])

    assert result.exit_code == 0
    assert '"context_hash"' in result.stdout
    assert '"redacted_context"' in result.stdout


def test_runtime_profile_is_explicitly_selectable() -> None:
    digest = "ghcr.io/example/conformdag@sha256:" + "a" * 64
    runtime_calls: list[tuple[Path, ProjectRuntimeConfig]] = []

    def fake_runtime(
        root: Path,
        config: ProjectRuntimeConfig,
        _policy_ids: list[str],
        _include: list[str],
        _exclude: list[str],
    ) -> tuple[list[RuntimeObservation], str]:
        runtime_calls.append((root, config))
        return [RuntimeObservation(status=FindingStatus.PASS, policy_id="AIR-DET-001")], digest

    with patch("conformdag.cli.scan.execute_runtime", fake_runtime):
        result = CliRunner().invoke(app, ["scan", "--path", ".", "--runtime", "3.3.0"])

    assert len(runtime_calls) == 1
    assert runtime_calls[0][0] == Path(".").resolve()
    assert runtime_calls[0][1].airflow_version is AirflowProfile.AIRFLOW_3_3_0
    assert result.exit_code == 0
    assert "scan complete:" in result.stderr
    assert json.loads(result.stdout)["run"]["runtime_image_digest"] == digest


def test_runtime_profile_and_custom_image_are_mutually_exclusive() -> None:
    result = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            ".",
            "--runtime",
            "3.3.0",
            "--runtime-image",
            "airflow@sha256:" + "a" * 64,
        ],
    )

    assert result.exit_code == 2
    assert "cannot be used together" in result.output


def test_runtime_execution_failure_is_a_structured_incomplete_report() -> None:
    runtime_calls: list[bool] = []

    def fail_runtime(*_args: object, **_kwargs: object) -> NoReturn:
        runtime_calls.append(True)
        raise RuntimePhaseError("Docker daemon is unavailable")

    with patch("conformdag.cli.scan.execute_runtime", fail_runtime):
        result = CliRunner().invoke(app, ["scan", "--path", ".", "--runtime", "3.3.0"])

    assert runtime_calls == [True]
    assert result.exit_code == 3
    payload = json.loads(result.stdout)
    assert payload["complete"] is False
    assert payload["issues"][-1]["code"] == "RUNTIME_EXECUTION_ERROR"
    assert payload["issues"][-1]["message"] == "Docker daemon is unavailable"


def test_agent_run_preserves_blocked_verifier_as_cli_failure(tmp_path: Path) -> None:
    from conformdag.agent import AgentOutcome

    blocked = AgentOutcome(changed=True, diff="verified diff", blocked=True)
    with patch("conformdag.agent.run_agent_pipeline", return_value=blocked):
        result = CliRunner().invoke(app, ["agent", "run", "--path", str(tmp_path), "--no-verifier"])

    assert result.exit_code == 1
    assert "pull request blocked by verifier verdict" in result.stderr


def test_scan_exits_three_when_static_evaluation_is_unresolved(tmp_path: Path) -> None:
    (tmp_path / "policies").mkdir()
    (tmp_path / "standards").mkdir()
    (tmp_path / "dags").mkdir()
    copyfile("policies/pack.yaml", tmp_path / "policies/pack.yaml")
    copyfile("standards/dag-authoring.md", tmp_path / "standards/dag-authoring.md")
    (tmp_path / "dags" / "dynamic.py").write_text(
        "from airflow.decorators import task\n"
        "from airflow import DAG\n"
        "\n"
        "with DAG(dag_id='dynamic'):\n"
        "    @task(retries=RETRIES)\n"
        "    def work(): ...\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(app, ["scan", "--path", str(tmp_path)])

    assert result.exit_code == 3
    payload = json.loads(result.stdout)
    assert payload["complete"] is False
    assert any(issue["code"] == "EVALUATION_ERROR" for issue in payload["issues"])
    assert "scan incomplete" in result.stderr


def test_custom_runtime_image_requires_digest() -> None:
    result = CliRunner().invoke(
        app,
        ["scan", "--path", ".", "--runtime-image", "airflow:latest"],
    )

    assert result.exit_code == 2
    assert "immutable sha256 digest" in result.output


def test_scan_help_exposes_single_purpose_boolean_flags() -> None:
    result = CliRunner().invoke(app, ["scan", "--help"], env={"COLUMNS": "200"})

    assert result.exit_code == 0
    root_command = get_command(app)
    assert isinstance(root_command, TyperGroup)
    scan_command = root_command.commands["scan"]
    option_names = {
        option_name
        for parameter in scan_command.params
        if isinstance(parameter, TyperOption)
        for option_name in (*parameter.opts, *parameter.secondary_opts)
    }

    assert "--no-evidence" in option_names
    assert "--no-no-evidence" not in option_names
    assert "--preview-model-context" in option_names
    assert "--no-preview-model-context" not in option_names
    assert "--semantic" in option_names
    assert "--semantic-structured-output" in option_names


def test_semantic_scan_requires_environment_only_api_key() -> None:
    environment = dict(os.environ)
    environment.pop("CONFORMDAG_MODEL_API_KEY", None)
    with patch.dict(os.environ, environment, clear=True):
        result = CliRunner().invoke(
            app,
            [
                "scan",
                "--path",
                ".",
                "--semantic",
                "--semantic-base-url",
                "https://openrouter.ai/api/v1",
                "--semantic-model",
                "deepseek/deepseek-v4-flash",
            ],
        )

    assert result.exit_code == 2
    assert "CONFORMDAG_MODEL_API_KEY" in result.output


def test_semantic_scan_rejects_non_loopback_plain_http() -> None:
    with patch.dict(os.environ, {"CONFORMDAG_MODEL_API_KEY": "test-key"}):
        result = CliRunner().invoke(
            app,
            [
                "scan",
                "--path",
                ".",
                "--semantic",
                "--semantic-base-url",
                "http://model.example/v1",
                "--semantic-model",
                "test-model",
            ],
        )

    assert result.exit_code == 2
    assert "must use HTTPS" in result.output


def test_policy_show_is_human_readable() -> None:
    result = CliRunner().invoke(
        app,
        ["policy", "show", "AIR-DET-001", "--path", "policies/pack.yaml"],
    )

    assert result.exit_code == 0
    assert "ID: AIR-DET-001" in result.stdout
    assert "Enforcement: deterministic" in result.stdout


def test_policy_review_contains_contract_and_provenance() -> None:
    result = CliRunner().invoke(
        app,
        ["policy", "review", "AIR-DET-001", "--path", "policies/pack.yaml"],
    )

    assert result.exit_code == 0
    assert "Policy review: AIR-DET-001" in result.stdout
    assert "Invariant:" in result.stdout
    assert "content hash:" in result.stdout
    assert "Enforcement configuration:" in result.stdout


def test_policy_explain_is_machine_readable_json() -> None:
    result = CliRunner().invoke(
        app,
        ["policy", "explain", "AIR-DET-001", "--path", "policies/pack.yaml"],
    )

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["id"] == "AIR-DET-001"
    assert result.stderr == ""
    alias = CliRunner().invoke(app, ["explain", "AIR-DET-001", "--path", "policies/pack.yaml"])
    assert alias.exit_code == 0
    assert alias.stdout_bytes == result.stdout_bytes
    assert alias.stderr == ""


def test_legacy_explain_matches_policy_explain_bytes(tmp_path: Path) -> None:
    cases = (
        ("AIR-DET-001", Path("policies/pack.yaml"), 0),
        ("AIR-TST-MISSING", Path("policies/pack.yaml"), 2),
        ("AIR-DET-001", tmp_path / "missing-pack.yaml", 2),
    )

    for policy_id, pack_path, expected_exit_code in cases:
        path_argument = pack_path.as_posix()
        legacy = CliRunner().invoke(app, ["explain", policy_id, "--path", path_argument])
        canonical = CliRunner().invoke(app, ["policy", "explain", policy_id, "--path", path_argument])

        assert legacy.exit_code == canonical.exit_code == expected_exit_code
        assert legacy.stdout_bytes == canonical.stdout_bytes
        assert legacy.stderr_bytes == canonical.stderr_bytes


def test_policy_reference_describes_outcomes_and_supports_json() -> None:
    result = CliRunner().invoke(app, ["policy", "reference", "outcomes"])

    assert result.exit_code == 0
    assert "Outcomes" in result.stdout
    assert "NEEDS_REVIEW" in result.stdout
    assert result.stderr == ""

    machine = CliRunner().invoke(
        app,
        ["policy", "reference", "runtime", "--format", "json"],
    )

    assert machine.exit_code == 0
    assert json.loads(machine.stdout)["runtime"][0]["key"] == "manifest"
    assert machine.stderr == ""
    assert machine.stdout == json.dumps(json.loads(machine.stdout), indent=2, sort_keys=True) + "\n"


def _write_yaml(path: Path, payload: dict[str, Any]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        YAML(typ="safe").dump(payload, handle)  # pyright: ignore[reportUnknownMemberType]


def _write_gate_repo(tmp_path: Path, *, with_gate: bool, owner: str | None, count: int = 1) -> Path:
    """Create a repo + pack with one owner policy and (optionally) a max-findings gate."""
    (tmp_path / "dags").mkdir()
    owner_kwarg = f", owner='{owner}'" if owner else ""
    (tmp_path / "dags/dag.py").write_text(
        f"from airflow import DAG\ndag = DAG(dag_id='x'{owner_kwarg})\n", encoding="utf-8"
    )
    (tmp_path / "standards").mkdir()
    document = tmp_path / "standards/dag-authoring.md"
    document.write_text("# DAG Authoring Standards\n\n## Ownership and metadata\n", encoding="utf-8")
    content_hash = hashlib.sha256(document.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    pack: dict[str, Any] = {
        "schema_version": "1",
        "id": "x",
        "version": "1",
        "policies": [
            {
                "id": "AIR-TST-001",
                "title": "owner",
                "version": "1.0.0",
                "status": "ACTIVE",
                "severity": "high",
                "airflow_profiles": ["3.3.0"],
                "ownership": {"owner": "platform"},
                "source": {
                    "document": "standards/dag-authoring.md",
                    "section": "Ownership and metadata",
                    "version": "1",
                    "content_hash": content_hash,
                },
                "invariant": "Every DAG declares an owner.",
                "safe_path": "An owner is present.",
                "enforcement": {"type": "deterministic", "deterministic_checks": ["effective-owner"], "blocking": True},
                "configuration": {"kind": "required-owner", "allowed_values": ["platform"]},
            }
        ],
    }
    if with_gate:
        pack["quality_gates"] = [{"id": "default", "rules": [{"type": "max-findings", "count": count}]}]
    _write_yaml(tmp_path / "pack.yaml", pack)
    (tmp_path / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")
    return tmp_path


def test_scan_exits_zero_when_gate_passes_despite_findings(tmp_path: Path) -> None:
    root = _write_gate_repo(tmp_path, with_gate=True, owner=None, count=2)

    result = CliRunner().invoke(
        app, ["scan", "--path", str(root), "--policy-pack", str(root / "pack.yaml"), "--format", "json"]
    )

    assert result.exit_code == 0
    report = json.loads(result.stdout)
    assert report["gate_result"]["gate_id"] == "default"
    assert report["gate_result"]["passed"] is True


def test_scan_exits_one_when_gate_fails(tmp_path: Path) -> None:
    root = _write_gate_repo(tmp_path, with_gate=True, owner=None)
    (tmp_path / "dags" / "dag.py").write_text("from airflow import DAG\ndag = DAG(dag_id='x')\n", encoding="utf-8")
    second = tmp_path / "dags" / "dag2.py"
    second.write_text("from airflow import DAG\ndag2 = DAG(dag_id='y')\n", encoding="utf-8")

    result = CliRunner().invoke(
        app, ["scan", "--path", str(root), "--policy-pack", str(root / "pack.yaml"), "--format", "json"]
    )

    assert result.exit_code == 1
    report = json.loads(result.stdout)
    assert report["gate_result"]["passed"] is False


def test_scan_without_gates_keeps_legacy_exit_code(tmp_path: Path) -> None:
    root = _write_gate_repo(tmp_path, with_gate=False, owner=None)

    result = CliRunner().invoke(
        app, ["scan", "--path", str(root), "--policy-pack", str(root / "pack.yaml"), "--format", "json"]
    )

    assert result.exit_code == 1
    assert json.loads(result.stdout)["gate_result"] is None


def test_scan_baseline_satisfies_no_new_findings(tmp_path: Path) -> None:
    root = _write_gate_repo(tmp_path, with_gate=False, owner=None)
    baseline = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--policy-pack",
            str(root / "pack.yaml"),
            "--format",
            "json",
            "--output",
            str(root / "baseline.json"),
        ],
    )
    assert baseline.exit_code == 1
    pack_text = (root / "pack.yaml").read_text(encoding="utf-8")
    pack: dict[str, Any] = YAML(typ="safe").load(pack_text)  # pyright: ignore[reportUnknownMemberType]
    pack["quality_gates"] = [{"id": "default", "rules": [{"type": "no-new-findings"}]}]
    _write_yaml(root / "pack.yaml", pack)

    result = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--policy-pack",
            str(root / "pack.yaml"),
            "--baseline",
            str(root / "baseline.json"),
            "--format",
            "json",
        ],
    )

    assert result.exit_code == 0
    report = json.loads(result.stdout)
    assert report["gate_result"]["passed"] is True


def test_scan_rejects_incomplete_report_as_baseline(tmp_path: Path) -> None:
    root = _write_gate_repo(tmp_path, with_gate=True, owner=None, count=2)
    baseline = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--policy-pack",
            str(root / "pack.yaml"),
            "--format",
            "json",
            "--output",
            str(root / "baseline.json"),
        ],
    )
    assert baseline.exit_code == 0
    payload = json.loads((root / "baseline.json").read_text(encoding="utf-8"))
    payload["complete"] = False
    (root / "baseline.json").write_text(json.dumps(payload), encoding="utf-8")

    result = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--policy-pack",
            str(root / "pack.yaml"),
            "--baseline",
            str(root / "baseline.json"),
            "--format",
            "json",
        ],
    )

    assert result.exit_code == 2
    assert "incomplete" in result.stderr


def test_scan_uses_configured_pack_for_gate_evaluation(tmp_path: Path) -> None:
    root = _write_gate_repo(tmp_path, with_gate=True, owner=None, count=2)
    configured_dir = root / "configured"
    configured_dir.mkdir()
    (configured_dir / "pack.yaml").write_text((root / "pack.yaml").read_text(encoding="utf-8"), encoding="utf-8")

    implicit_dir = root / "policies"
    implicit_dir.mkdir()
    implicit_pack: dict[str, Any] = YAML(typ="safe").load(  # pyright: ignore[reportUnknownMemberType]
        (root / "pack.yaml").read_text(encoding="utf-8")
    )
    implicit_pack["quality_gates"] = [{"id": "implicit", "rules": [{"type": "max-findings", "count": 1}]}]
    _write_yaml(implicit_dir / "pack.yaml", implicit_pack)
    (root / "conformdag.yaml").write_text(
        'config_version: "1"\nscan:\n  policy_pack: configured/pack.yaml\n', encoding="utf-8"
    )

    result = CliRunner().invoke(app, ["scan", "--path", str(root), "--format", "json"])

    assert result.exit_code == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["gate_result"]["gate_id"] == "default"
    assert report["gate_result"]["passed"] is True


def test_scan_incomplete_report_does_not_embed_gate_result(tmp_path: Path) -> None:
    root = _write_gate_repo(tmp_path, with_gate=True, owner=None, count=2)
    (root / "dags" / "broken.py").write_text("def broken(:\n", encoding="utf-8")

    result = CliRunner().invoke(
        app, ["scan", "--path", str(root), "--policy-pack", str(root / "pack.yaml"), "--format", "json"]
    )

    assert result.exit_code == 3
    report = json.loads(result.stdout)
    assert report["complete"] is False
    assert report["gate_result"] is None


def _application_report(*, include_finding: bool = False) -> ScanReport:
    findings = (
        [
            Finding(
                policy_id="AIR-TST-001",
                policy_version="1.0.0",
                status=FindingStatus.PASS,
                severity=Severity.HIGH,
                enforcement=EnforcementType.DETERMINISTIC,
                location=FindingLocation(file=Path("dags/dag.py"), start_line=1),
                evidence=FindingEvidence(text="DAG owner='sensitive-value'", start_line=1),
                fingerprint="f" * 64,
            )
        ]
        if include_finding
        else []
    )
    return ScanReport(
        complete=True,
        result_fingerprint="application-service-fingerprint",
        findings=findings,
        issues=[],
        run=RunMetadata(
            tool_version="test",
            policy_pack_id="test-pack",
            policy_pack_version="1",
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        ),
    )


@pytest.mark.parametrize(
    ("changes", "expected_exit"),
    [
        ({"complete": False}, 3),
        ({"issues": [RunIssue(code="FATAL", message="broken", phase="discovery", fatal=True)]}, 3),
        ({"gate_result": GateResult(gate_id="g", passed=True, rules=[])}, 0),
        (
            {
                "gate_result": GateResult(gate_id="g", passed=True, rules=[]),
                "runtime_observations": [RuntimeObservation(status=FindingStatus.FAIL, policy_id="P")],
            },
            1,
        ),
    ],
)
def test_scan_maps_report_outcome_without_changing_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: dict[str, object], expected_exit: int
) -> None:
    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    source = _application_report(include_finding=True)
    report = source.model_copy(
        update={"findings": [source.findings[0].model_copy(update={"status": FindingStatus.FAIL})], **changes}
    )
    service_calls: list[bool] = []

    def execute_service(*_args: object, **_kwargs: object) -> ScanExecutionResult:
        service_calls.append(True)
        return ScanExecutionResult(report=report, gate_result=report.gate_result)

    monkeypatch.setattr("conformdag.cli.scan.execute_scan", execute_service)
    result = CliRunner().invoke(
        app, ["scan", "--path", str(root), "--policy-pack", str(root / "pack.yaml"), "--format", "json"]
    )

    assert service_calls == [True]
    assert result.exit_code == expected_exit, result.stderr
    payload = json.loads(result.stdout)
    assert "outcome" not in payload
    assert payload["complete"] is report.complete


@pytest.mark.parametrize("runtime_enabled", [False, True])
@pytest.mark.parametrize("report_version", ["1", "2"], ids=("baseline-v1", "baseline-v2"))
def test_scan_delegates_to_application_service_with_adapter_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runtime_enabled: bool,
    report_version: str,
) -> None:
    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    if runtime_enabled:
        _write_yaml(
            root / "conformdag.yaml",
            {"config_version": "1", "runtime": {"enabled": True, "airflow_version": "3.3.0"}},
        )
    baseline_path = root / "baseline.json"
    expected_baseline = _application_report().model_copy(update={"report_version": report_version})
    baseline_path.write_text(expected_baseline.model_dump_json(), encoding="utf-8")
    calls: list[
        tuple[
            ScanOptions,
            EffectiveScanConfiguration,
            SemanticProvider | None,
            str | None,
            RuntimeExecutor | None,
            BaselineInput | None,
        ]
    ] = []
    service_report = _application_report()

    def execute_service(
        options: ScanOptions,
        configuration: EffectiveScanConfiguration,
        *,
        semantic_provider: SemanticProvider | None = None,
        semantic_provider_name: str | None = None,
        runtime_executor: RuntimeExecutor | None = None,
        baseline: BaselineInput | None = None,
    ) -> ScanExecutionResult:
        calls.append(
            (
                options,
                configuration,
                semantic_provider,
                semantic_provider_name,
                runtime_executor,
                baseline,
            )
        )
        return ScanExecutionResult(report=service_report, gate_result=None)

    monkeypatch.setattr("conformdag.cli.scan.execute_scan", execute_service)

    def fake_runtime(
        root: Path,
        config: ProjectRuntimeConfig,
        policy_ids: list[str],
        include: list[str],
        exclude: list[str],
    ) -> tuple[list[RuntimeObservation], str]:
        return [RuntimeObservation(status=FindingStatus.PASS, policy_id="AIR-TST-001")], "sha256:test"

    if runtime_enabled:
        monkeypatch.setattr("conformdag.cli.scan.execute_runtime", fake_runtime)

    result = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--policy-pack",
            str(root / "pack.yaml"),
            "--baseline",
            str(baseline_path),
            "--format",
            "json",
        ],
    )

    assert result.exit_code == 0, result.stderr
    assert len(calls) == 1
    options, configuration, semantic_provider, provider_name, runtime_executor, baseline = calls[0]
    assert options == ScanOptions(root.resolve())
    assert configuration.resolved_policy_pack == (root / "pack.yaml").resolve()
    assert configuration.runtime.enabled is runtime_enabled
    assert configuration.runtime.airflow_version is (AirflowProfile.AIRFLOW_3_3_0 if runtime_enabled else None)
    assert (semantic_provider, provider_name) == (None, None)
    assert baseline == BaselineInput(report=expected_baseline)
    if runtime_enabled:
        assert configuration.runtime.enabled is True
        assert configuration.runtime.airflow_version is AirflowProfile.AIRFLOW_3_3_0
        assert runtime_executor is not None
    else:
        assert configuration.runtime.enabled is False
        assert runtime_executor is None


def test_runtime_image_clears_project_profile_for_core_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C07 intentionally corrects C06: an invocation image clears the project profile."""
    import conformdag.application.scan as application_scan
    import conformdag.cli.scan as cli_scan

    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    _write_yaml(
        root / "conformdag.yaml",
        {"config_version": "1", "runtime": {"airflow_version": "3.3.0"}},
    )
    image = "ghcr.io/example/conformdag@sha256:" + "a" * 64
    core_profiles: list[object] = []
    runtime_calls: list[tuple[Path, ProjectRuntimeConfig]] = []

    def scan_core(*args: object, **kwargs: object) -> ScanReport:
        core_profiles.append(kwargs["airflow_profile"])
        return _application_report()

    def fake_runtime(
        root: Path,
        config: ProjectRuntimeConfig,
        policy_ids: list[str],
        include: list[str],
        exclude: list[str],
    ) -> tuple[list[RuntimeObservation], str]:
        runtime_calls.append((root, config))
        assert config.image == image
        assert config.airflow_version is None
        return [RuntimeObservation(status=FindingStatus.PASS, policy_id="AIR-TST-001")], image

    monkeypatch.setattr(application_scan, "scan_repository", scan_core)
    monkeypatch.setattr(cli_scan, "execute_runtime", fake_runtime)

    result = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--policy-pack",
            str(root / "pack.yaml"),
            "--runtime-image",
            image,
            "--format",
            "json",
        ],
    )

    assert result.exit_code == 0, result.stderr
    assert len(runtime_calls) == 1
    assert core_profiles == [None]


def test_scan_resolves_once_with_invocation_relative_pack_and_selector_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conformdag.cli.scan as cli_scan

    repository = tmp_path / "repository"
    repository.mkdir()
    root = _write_gate_repo(repository, with_gate=False, owner="platform")
    _write_yaml(
        root / "conformdag.yaml",
        {
            "config_version": "1",
            "semantic": {"base_url": "https://project.example/v1", "model": "project-model"},
        },
    )
    caller = tmp_path / "caller"
    (caller / "local").mkdir(parents=True)
    copyfile(root / "pack.yaml", caller / "local" / "pack.yaml")
    monkeypatch.chdir(caller)
    actual_resolver = resolve_effective_configuration
    resolver_calls: list[tuple[Path, ScanOverrides, Path | None]] = []

    def resolver_spy(
        repository_root: Path,
        *,
        invocation_overrides: ScanOverrides,
        invocation_working_directory: Path | None,
    ) -> EffectiveScanConfiguration:
        resolver_calls.append((repository_root, invocation_overrides, invocation_working_directory))
        return actual_resolver(
            repository_root,
            invocation_overrides=invocation_overrides,
            invocation_working_directory=invocation_working_directory,
        )

    execution_configurations: list[EffectiveScanConfiguration] = []

    def execute_service(
        options: ScanOptions,
        configuration: EffectiveScanConfiguration,
        **_kwargs: object,
    ) -> ScanExecutionResult:
        assert options == ScanOptions(root.resolve())
        execution_configurations.append(configuration)
        return ScanExecutionResult(report=_application_report(), gate_result=None)

    monkeypatch.setattr(cli_scan, "resolve_effective_configuration", resolver_spy)
    monkeypatch.setattr(cli_scan, "execute_scan", execute_service)

    result = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--policy-pack",
            "local/pack.yaml",
            "--runtime",
            "3.3.0",
            "--semantic-base-url",
            "",
            "--semantic-model",
            "",
            "--format",
            "json",
        ],
    )

    assert result.exit_code == 0, result.stderr
    assert len(resolver_calls) == 1
    resolved_root, overrides, working_directory = resolver_calls[0]
    assert resolved_root == root.resolve()
    assert overrides.policy_pack == Path("local/pack.yaml")
    assert overrides.airflow_profile is AirflowProfile.AIRFLOW_3_3_0
    assert overrides.runtime_image is None
    assert overrides.semantic_base_url is None
    assert overrides.semantic_model is None
    assert working_directory == caller.resolve()
    assert len(execution_configurations) == 1
    configuration = execution_configurations[0]
    assert configuration.resolved_policy_pack == (caller / "local" / "pack.yaml").resolve()
    assert configuration.runtime.enabled is True
    assert configuration.runtime.airflow_version is AirflowProfile.AIRFLOW_3_3_0
    assert configuration.semantic.base_url == "https://project.example/v1"
    assert configuration.semantic.model == "project-model"


def test_scan_semantic_adapter_uses_effective_values_and_api_key_at_adapter_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conformdag.cli.scan as cli_scan

    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    _write_yaml(
        root / "conformdag.yaml",
        {
            "config_version": "1",
            "semantic": {
                "enabled": False,
                "base_url": "https://project.example/v1",
                "model": "project-model",
                "native_structured_output": True,
                "api_key_env": "C07_TEST_MODEL_KEY",
            },
        },
    )
    monkeypatch.setenv("C07_TEST_MODEL_KEY", "secret-c07-key")
    provider_inputs: list[tuple[str, str, str, bool]] = []
    cached_provider_calls: list[bool] = []
    cache_paths: list[Path] = []
    configurations: list[EffectiveScanConfiguration] = []

    class DirectProvider:
        def __init__(
            self,
            base_url: str,
            model: str,
            api_key: str,
            *,
            native_structured_output: bool,
        ) -> None:
            provider_inputs.append((base_url, model, api_key, native_structured_output))

    class CachedProvider:
        def __init__(self, *args: object, **kwargs: object) -> None:
            cached_provider_calls.append(True)

    def fake_cache(path: Path) -> object:
        cache_paths.append(path)
        return object()

    def execute_service(
        options: ScanOptions,
        configuration: EffectiveScanConfiguration,
        *,
        semantic_provider: SemanticProvider | None = None,
        semantic_provider_name: str | None = None,
        **_kwargs: object,
    ) -> ScanExecutionResult:
        assert options == ScanOptions(root.resolve())
        configurations.append(configuration)
        assert semantic_provider is not None
        assert semantic_provider_name == "invoke.example"
        return ScanExecutionResult(report=_application_report(), gate_result=None)

    monkeypatch.setattr(cli_scan, "OpenAICompatibleProvider", DirectProvider)
    monkeypatch.setattr(cli_scan, "CachedSemanticProvider", CachedProvider)
    monkeypatch.setattr(cli_scan, "SemanticCache", fake_cache)
    monkeypatch.setattr(cli_scan, "execute_scan", execute_service)

    result = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--semantic",
            "--semantic-base-url",
            "https://invoke.example/v1",
            "--semantic-model",
            "invoke-model",
            "--no-semantic-structured-output",
            "--format",
            "json",
        ],
    )

    assert result.exit_code == 0, result.stderr
    assert provider_inputs == [("https://invoke.example/v1", "invoke-model", "secret-c07-key", False)]
    assert cached_provider_calls == [True]
    assert cache_paths == [root / ".conformdag" / "semantic-cache.json"]
    assert len(configurations) == 1
    configuration = configurations[0]
    assert configuration.semantic.enabled is True
    assert configuration.semantic.base_url == "https://invoke.example/v1"
    assert configuration.semantic.model == "invoke-model"
    assert configuration.semantic.native_structured_output is False
    assert "secret-c07-key" not in repr(configuration)


_C29_MODEL_ENV = "TEST_BYOK"
_C29_MODEL_VALUE = "demo-key"


@pytest.mark.parametrize(
    ("base_url", "expected_provider_name"),
    [
        ("https://ordinary.example/v1", "ordinary.example"),
        ("https://MiXeD.Example/v1?profile=fixture", "MiXeD.Example"),
        ("https://port.example:9443/v1", "port.example:9443"),
        ("https://[2001:DB8::5]:8443/v1", "[2001:DB8::5]:8443"),
        ("https://co13-user@user.example/v1", "user.example"),
        ("https://co13-user:co13-pass@auth.example:8443/v1", "auth.example:8443"),
        ("https://co13%2Duser:co13%2Fpass@encoded.example/v1", "encoded.example"),
    ],
    ids=["ordinary", "mixed-case", "explicit-port", "ipv6", "username-only", "username-password", "encoded-userinfo"],
)
def test_scan_semantic_adapter_sanitizes_provider_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
    expected_provider_name: str,
) -> None:
    import conformdag.cli.scan as cli_scan

    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    _write_yaml(
        root / "conformdag.yaml",
        {
            "config_version": "1",
            "semantic": {"enabled": False, "api_key_env": _C29_MODEL_ENV},
        },
    )
    monkeypatch.setenv(_C29_MODEL_ENV, _C29_MODEL_VALUE)
    provider_inputs: list[tuple[str, str, str, bool]] = []
    application_provider_names: list[str | None] = []

    class DirectProvider:
        def __init__(
            self,
            selected_url: str,
            model: str,
            selected_api_key: str,
            *,
            native_structured_output: bool,
        ) -> None:
            provider_inputs.append((selected_url, model, selected_api_key, native_structured_output))

    class CachedProvider:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

    def fake_cache(_path: Path) -> object:
        return object()

    def execute_service(
        options: ScanOptions,
        configuration: EffectiveScanConfiguration,
        *,
        semantic_provider: SemanticProvider | None = None,
        semantic_provider_name: str | None = None,
        **_kwargs: object,
    ) -> ScanExecutionResult:
        if options != ScanOptions(root.resolve()) or not configuration.semantic.enabled or semantic_provider is None:
            pytest.fail("semantic adapter did not receive the expected enabled scan inputs", pytrace=False)
        application_provider_names.append(semantic_provider_name)
        report = _application_report()
        return ScanExecutionResult(report=report, gate_result=None)

    monkeypatch.setattr(cli_scan, "OpenAICompatibleProvider", DirectProvider)
    monkeypatch.setattr(cli_scan, "CachedSemanticProvider", CachedProvider)
    monkeypatch.setattr(cli_scan, "SemanticCache", fake_cache)
    monkeypatch.setattr(cli_scan, "execute_scan", execute_service)

    result = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--semantic",
            "--semantic-base-url",
            base_url,
            "--semantic-model",
            "co13-fixed-model",
            "--format",
            "json",
        ],
    )

    if result.exit_code != 0:
        pytest.fail("semantic CLI adapter invocation failed", pytrace=False)
    if provider_inputs != [(base_url, "co13-fixed-model", _C29_MODEL_VALUE, False)]:
        pytest.fail("provider transport inputs were not preserved", pytrace=False)
    if application_provider_names != [expected_provider_name]:
        pytest.fail("application received an unexpected provider identity", pytrace=False)


def _forbid_semantic_provider_call(*_args: object, **_kwargs: object) -> NoReturn:
    pytest.fail("semantic provider call is forbidden in this local integration test", pytrace=False)


def _assert_no_synthetic_credentials(text: str) -> None:
    synthetic_material = (
        "co14-user",
        "co14%2Duser",
        "co14/password",
        "co14%2Fpassword",
        _C29_MODEL_VALUE,
        "co15-user",
        "co15%2Duser",
        "co15-pass",
        "co15/password",
        "co15%2Fpassword",
        "co15-alternate-user",
        "co15-alternate-password",
        "a7-user",
        "a7-pass",
    )
    if any(value in text for value in synthetic_material):
        pytest.fail("synthetic credential material appeared in a CLI projection", pytrace=False)


def _configure_semantic_integration(
    root: Path,
    origin: str,
) -> tuple[str, str]:
    if origin == "override":
        base_url = "https://co14%2Duser:co14%2Fpassword@override.example:8443/v1"
        provider_name = "override.example:8443"
        semantic_config: dict[str, Any] = {"enabled": False, "api_key_env": _C29_MODEL_ENV}
    else:
        base_url = "https://co14%2Duser:co14%2Fpassword@project.example:9443/v1"
        provider_name = "project.example:9443"
        semantic_config = {
            "enabled": True,
            "base_url": base_url,
            "model": "co14-fixed-model",
            "api_key_env": _C29_MODEL_ENV,
        }
    _write_yaml(root / "conformdag.yaml", {"config_version": "1", "semantic": semantic_config})
    return base_url, provider_name


@pytest.mark.parametrize("origin", ["override", "project"], ids=["cli-override", "project-config"])
@pytest.mark.parametrize("destination", ["stdout", "file"], ids=["stdout", "file"])
@pytest.mark.parametrize("no_evidence", [False, True], ids=["with-evidence", "no-evidence"])
def test_semantic_url_credentials_are_redacted_from_json_cli_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
    destination: str,
    no_evidence: bool,
) -> None:
    import conformdag.semantic.provider as provider_module

    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    base_url, expected_provider_name = _configure_semantic_integration(root, origin)
    monkeypatch.setenv(_C29_MODEL_ENV, _C29_MODEL_VALUE)
    monkeypatch.setattr(provider_module.OpenAICompatibleProvider, "evaluate", _forbid_semantic_provider_call)
    monkeypatch.setattr(provider_module.OpenAICompatibleProvider, "evaluate_many", _forbid_semantic_provider_call)

    args = ["scan", "--path", str(root), "--policy-pack", str(root / "pack.yaml"), "--format", "json"]
    if origin == "override":
        args.extend(["--semantic", "--semantic-base-url", base_url, "--semantic-model", "co14-fixed-model"])
    output_path = root / "scan.json"
    if destination == "file":
        args.extend(["--output", str(output_path)])
    if no_evidence:
        args.append("--no-evidence")

    result = CliRunner().invoke(app, args)
    _assert_no_synthetic_credentials(result.stdout)
    _assert_no_synthetic_credentials(result.stderr)
    if destination == "file":
        if not output_path.is_file():
            pytest.fail("JSON output file was not created", pytrace=False)
        rendered = output_path.read_text(encoding="utf-8")
        _assert_no_synthetic_credentials(rendered)
        if result.stdout:
            pytest.fail("file output unexpectedly wrote report content to stdout", pytrace=False)
    else:
        rendered = result.stdout
        if not rendered:
            pytest.fail("JSON report was not written to stdout", pytrace=False)
    if result.exit_code != 0:
        pytest.fail("semantic JSON scan returned an unexpected exit status", pytrace=False)

    payload = json.loads(rendered)
    if payload["run"]["semantic_provider"] != expected_provider_name:
        pytest.fail("JSON report contained an unexpected provider identity", pytrace=False)


@pytest.mark.parametrize("origin", ["override", "project"], ids=["cli-override", "project-config"])
@pytest.mark.parametrize(
    ("output_format", "destination"),
    [
        ("sarif", "stdout"),
        ("sarif", "file"),
        ("html", "file"),
        ("terminal", "stdout"),
    ],
    ids=["sarif-stdout", "sarif-file", "html-file", "terminal-stdout"],
)
@pytest.mark.parametrize("no_evidence", [False, True], ids=["with-evidence", "no-evidence"])
def test_semantic_url_credentials_are_redacted_from_other_cli_projections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
    output_format: str,
    destination: str,
    no_evidence: bool,
) -> None:
    import conformdag.semantic.provider as provider_module

    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    base_url, _expected_provider_name = _configure_semantic_integration(root, origin)
    monkeypatch.setenv(_C29_MODEL_ENV, _C29_MODEL_VALUE)
    monkeypatch.setattr(provider_module.OpenAICompatibleProvider, "evaluate", _forbid_semantic_provider_call)
    monkeypatch.setattr(provider_module.OpenAICompatibleProvider, "evaluate_many", _forbid_semantic_provider_call)

    args = [
        "scan",
        "--path",
        str(root),
        "--policy-pack",
        str(root / "pack.yaml"),
        "--format",
        output_format,
    ]
    if origin == "override":
        args.extend(["--semantic", "--semantic-base-url", base_url, "--semantic-model", "co14-fixed-model"])
    output_path = root / ("scan.html" if output_format == "html" else "scan.sarif")
    if destination == "file":
        args.extend(["--output", str(output_path)])
    if no_evidence:
        args.append("--no-evidence")

    result = CliRunner().invoke(app, args)
    _assert_no_synthetic_credentials(result.stdout)
    _assert_no_synthetic_credentials(result.stderr)
    if destination == "file":
        if not output_path.is_file():
            pytest.fail("requested report projection was not written", pytrace=False)
        rendered = output_path.read_text(encoding="utf-8")
        _assert_no_synthetic_credentials(rendered)
        if result.stdout:
            pytest.fail("file output unexpectedly wrote report content to stdout", pytrace=False)
    else:
        rendered = result.stdout
        if not rendered:
            pytest.fail("report projection was not written to stdout", pytrace=False)
    if result.exit_code != 0:
        pytest.fail("semantic projection scan returned an unexpected exit status", pytrace=False)


def _report_json_shape(value: object) -> object:
    if isinstance(value, dict):
        mapping = cast(dict[str, Any], value)
        return tuple((key, _report_json_shape(child)) for key, child in sorted(mapping.items()))
    if isinstance(value, list):
        items = cast(list[Any], value)
        return ("list", _report_json_shape(items[0]) if items else None)
    return type(value).__name__


def test_semantic_credentials_converge_without_changing_nonsecret_fingerprint_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conformdag.semantic.provider as provider_module

    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    _write_yaml(
        root / "conformdag.yaml",
        {"config_version": "1", "semantic": {"api_key_env": _C29_MODEL_ENV}},
    )
    monkeypatch.setenv(_C29_MODEL_ENV, _C29_MODEL_VALUE)
    monkeypatch.setattr(provider_module.OpenAICompatibleProvider, "evaluate", _forbid_semantic_provider_call)
    monkeypatch.setattr(provider_module.OpenAICompatibleProvider, "evaluate_many", _forbid_semantic_provider_call)

    def scan_with_url(base_url: str) -> dict[str, Any]:
        result = CliRunner().invoke(
            app,
            [
                "scan",
                "--path",
                str(root),
                "--policy-pack",
                str(root / "pack.yaml"),
                "--semantic",
                "--semantic-base-url",
                base_url,
                "--semantic-model",
                "fixed-model",
                "--format",
                "json",
            ],
        )
        _assert_no_synthetic_credentials(result.stdout)
        _assert_no_synthetic_credentials(result.stderr)
        if result.exit_code != 0:
            pytest.fail("fixed-input semantic scan returned an unexpected exit status", pytrace=False)
        return json.loads(result.stdout)

    credential_free = scan_with_url("https://base.example:8443/v1")
    first_variant = scan_with_url("https://a7-user:a7-pass@base.example:8443/v1")
    second_variant = scan_with_url("https://co15%2Duser:co15%2Fpassword@base.example:8443/v1")
    expected_fingerprint = "b90024179ea8270d1f3d1092cf3b32d45e2dd3ed5f71516f54cd6c1123c09d4f"
    baseline_before_a7 = "d87a9265debfe9ee292efc3ae5f73503a4d0e163b37f7541c1fd3615a0ed969e"

    reports = [credential_free, first_variant, second_variant]
    if credential_free["result_fingerprint"] != expected_fingerprint:
        pytest.fail("credential-free report fingerprint changed from the accepted baseline", pytrace=False)
    first_variant_fingerprint = str(first_variant["result_fingerprint"])
    credential_free_fingerprint = str(credential_free["result_fingerprint"])
    if first_variant_fingerprint != credential_free_fingerprint:
        pytest.fail("first credential variant did not converge on the credential-free fingerprint", pytrace=False)
    if str(second_variant["result_fingerprint"]) != credential_free_fingerprint:
        pytest.fail("second credential variant did not converge on the credential-free fingerprint", pytrace=False)
    if first_variant_fingerprint == baseline_before_a7:
        pytest.fail("credential-bearing result fingerprint still matches the accepted leaking baseline", pytrace=False)
    if any(report["run"]["semantic_provider"] != "base.example:8443" for report in reports):
        pytest.fail("report provider identity did not preserve only the nonsecret authority", pytrace=False)

    finding_fingerprints = [[finding["fingerprint"] for finding in report["findings"]] for report in reports]
    if any(fingerprints != finding_fingerprints[0] for fingerprints in finding_fingerprints[1:]):
        pytest.fail("finding fingerprints changed across URL credential variants", pytrace=False)
    if any(_report_json_shape(report) != _report_json_shape(credential_free) for report in reports[1:]):
        pytest.fail("report JSON schema changed across URL credential variants", pytrace=False)

    def without_derived_identity(report: dict[str, Any]) -> dict[str, Any]:
        normalized = json.loads(json.dumps(report))
        normalized["result_fingerprint"] = None
        normalized["run"]["semantic_provider"] = None
        normalized["run"]["timestamp"] = "<volatile>"
        return normalized

    if any(without_derived_identity(report) != without_derived_identity(credential_free) for report in reports[1:]):
        pytest.fail("nonsecret report fields changed across URL credential variants", pytrace=False)


def test_scan_no_semantic_keeps_project_profile_inert_and_builds_no_phase_adapters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conformdag.cli.scan as cli_scan

    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    _write_yaml(
        root / "conformdag.yaml",
        {
            "config_version": "1",
            "semantic": {"enabled": True, "base_url": "https://project.example/v1", "model": "project-model"},
            "runtime": {"enabled": False, "airflow_version": "3.3.0"},
        },
    )
    configurations: list[EffectiveScanConfiguration] = []

    def unexpected_adapter(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("disabled phase adapter must not be constructed")

    def execute_service(
        options: ScanOptions,
        configuration: EffectiveScanConfiguration,
        *,
        semantic_provider: SemanticProvider | None = None,
        semantic_provider_name: str | None = None,
        runtime_executor: RuntimeExecutor | None = None,
        **_kwargs: object,
    ) -> ScanExecutionResult:
        assert options == ScanOptions(root.resolve())
        configurations.append(configuration)
        assert semantic_provider is None
        assert semantic_provider_name is None
        assert runtime_executor is None
        return ScanExecutionResult(report=_application_report(), gate_result=None)

    monkeypatch.setattr(cli_scan, "OpenAICompatibleProvider", unexpected_adapter)
    monkeypatch.setattr(cli_scan, "CachedSemanticProvider", unexpected_adapter)
    monkeypatch.setattr(cli_scan, "_CliRuntimeExecutor", unexpected_adapter)
    monkeypatch.setattr(cli_scan, "execute_scan", execute_service)

    result = CliRunner().invoke(
        app,
        ["scan", "--path", str(root), "--no-semantic", "--format", "json"],
    )

    assert result.exit_code == 0, result.stderr
    assert len(configurations) == 1
    configuration = configurations[0]
    assert configuration.semantic.enabled is False
    assert configuration.runtime.enabled is False
    assert configuration.runtime.airflow_version is AirflowProfile.AIRFLOW_3_3_0


def test_disabled_semantic_structured_output_override_preserves_project_report_metadata(
    tmp_path: Path,
) -> None:
    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    _write_yaml(
        root / "conformdag.yaml",
        {"config_version": "1", "semantic": {"enabled": False, "native_structured_output": True}},
    )

    result = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--policy-pack",
            str(root / "pack.yaml"),
            "--no-semantic",
            "--no-semantic-structured-output",
            "--format",
            "json",
        ],
    )

    assert result.exit_code == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["run"]["resolved_configuration"]["semantic"]["native_structured_output"] is True


def test_scan_no_evidence_does_not_mutate_application_report_or_fingerprint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    service_report = _application_report(include_finding=True)
    original_fingerprint = service_report.result_fingerprint
    original_evidence = service_report.findings[0].evidence
    calls: list[ScanOptions] = []

    def execute_service(
        options: ScanOptions,
        configuration: EffectiveScanConfiguration,
        *,
        semantic_provider: SemanticProvider | None = None,
        semantic_provider_name: str | None = None,
        runtime_executor: RuntimeExecutor | None = None,
        baseline: BaselineInput | None = None,
    ) -> ScanExecutionResult:
        calls.append(options)
        return ScanExecutionResult(report=service_report, gate_result=None)

    monkeypatch.setattr("conformdag.cli.scan.execute_scan", execute_service)

    result = CliRunner().invoke(
        app,
        ["scan", "--path", str(root), "--policy-pack", str(root / "pack.yaml"), "--no-evidence", "--format", "json"],
    )

    assert result.exit_code == 0, result.stderr
    assert len(calls) == 1
    rendered = json.loads(result.stdout)
    assert rendered["result_fingerprint"] == original_fingerprint
    assert rendered["findings"][0]["evidence"] is None
    assert service_report.result_fingerprint == original_fingerprint
    assert service_report.findings[0].evidence is original_evidence


def _c18_cli_report() -> ScanReport:
    from tests.reporting.fixtures import fixed_report

    return fixed_report()


class _RecordingHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.start_tags: list[tuple[str, list[tuple[str, str | None]]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.start_tags.append((tag, attrs))


def _cli_expected_projection(report: ScanReport, output_format: str, *, no_evidence: bool) -> str:
    from conformdag.reporting import render_html, render_sarif

    projected = report
    if no_evidence:
        projected = report.model_copy(
            update={
                "findings": [
                    finding.model_copy(update={"evidence": None, "audit_evidence": []}) for finding in report.findings
                ]
            }
        )
    if output_format == "json":
        return projected.model_dump_json(indent=2) + "\n"
    if output_format == "sarif":
        return json.dumps(render_sarif(projected), indent=2, sort_keys=True) + "\n"
    if output_format == "html":
        return render_html(projected, include_evidence=not no_evidence)
    assert output_format == "terminal"
    return (
        f"ConformDAG scan {'complete' if report.complete else 'incomplete'}\n"
        f"Files: {len(report.files_scanned)}\n"
        f"Findings: {len(report.findings)}\n"
        f"Result fingerprint: {report.result_fingerprint}\n"
    )


def _c18_cli_report_with_audit_evidence() -> ScanReport:
    report = _c18_cli_report()
    first = report.findings[0].model_copy(
        update={
            "audit_evidence": [
                SemanticAuditEvidence(
                    criterion="synthetic criterion",
                    source_type="provider",
                    location="provider response",
                    excerpt="synthetic audit excerpt",
                )
            ]
        }
    )
    return report.model_copy(update={"findings": [first, *report.findings[1:]]})


@pytest.mark.parametrize(
    ("format_value", "options", "expected_diagnostic"),
    [
        ("", [], "format must be one of: json, sarif, html, terminal"),
        ("markdown", [], "format must be one of: json, sarif, html, terminal"),
        (
            "JSON",
            ["--preview-model-context", "--output", "OUTPUT", "--runtime", "3.3.0", "--semantic"],
            "format must be one of: json, sarif, html, terminal",
        ),
        (
            "html",
            ["--preview-model-context", "--semantic"],
            "HTML output requires --output",
        ),
        (
            "terminal",
            ["--output", "OUTPUT", "--preview-model-context", "--runtime", "3.3.0"],
            "terminal output cannot be written with --output",
        ),
        (
            "json",
            ["--preview-model-context", "--output", "OUTPUT", "--semantic", "--runtime", "3.3.0"],
            "--preview-model-context cannot be combined with runtime, semantic, or output",
        ),
        (
            "html",
            ["--output", "OUTPUT", "--preview-model-context"],
            "--preview-model-context cannot be combined with runtime, semantic, or output",
        ),
    ],
    ids=[
        "empty-format",
        "unknown-format",
        "format-before-destination",
        "html-before-preview",
        "terminal-before-preview",
        "preview-options",
        "preview-html",
    ],
)
def test_scan_presentation_validation_precedes_all_scan_and_write_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    format_value: str,
    options: list[str],
    expected_diagnostic: str,
) -> None:
    import conformdag.cli.presentation as presentation
    import conformdag.cli.scan as cli_scan

    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    output_path = root / "must-not-be-written"
    writes: list[Path] = []
    original_write_text = Path.write_text

    def forbidden(*_args: object, **_kwargs: object) -> NoReturn:
        pytest.fail("invalid presentation arguments crossed into scan work", pytrace=False)

    def observe_write(
        path: Path,
        data: str,
        encoding: str | None = None,
        errors: str | None = None,
    ) -> int:
        writes.append(path)
        return original_write_text(path, data, encoding, errors)

    monkeypatch.setattr(cli_scan, "resolve_effective_configuration", forbidden)
    monkeypatch.setattr(cli_scan, "execute_scan", forbidden)
    monkeypatch.setattr(cli_scan, "build_model_context_preview", forbidden)
    monkeypatch.setattr(presentation, "render_scan_report", forbidden)
    monkeypatch.setattr(presentation, "render_html", forbidden)
    monkeypatch.setattr(presentation, "render_sarif", forbidden)
    monkeypatch.setattr(cli_scan, "OpenAICompatibleProvider", forbidden)
    monkeypatch.setattr(cli_scan, "CachedSemanticProvider", forbidden)
    monkeypatch.setattr(cli_scan, "SemanticCache", forbidden)
    monkeypatch.setattr(Path, "write_text", observe_write)

    args = [
        "scan",
        "--path",
        str(root),
        "--policy-pack",
        str(root / "pack.yaml"),
        "--format",
        format_value,
        *(str(output_path) if option == "OUTPUT" else option for option in options),
    ]
    result = CliRunner().invoke(app, args)

    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == f"error: {expected_diagnostic}\n"
    assert writes == []
    assert not output_path.exists()


@pytest.mark.parametrize("output_format", ["json", "sarif", "terminal"], ids=["json", "sarif", "terminal"])
def test_scan_context_preview_is_exact_json_for_each_permitted_format_without_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    output_format: str,
) -> None:
    import conformdag.cli.presentation as presentation
    import conformdag.cli.scan as cli_scan
    from conformdag.bundled import community_pack_path
    from conformdag.semantic.context import SemanticContext

    root = tmp_path / "empty"
    (root / "dags").mkdir(parents=True)
    (root / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")
    preview_calls: list[tuple[Path, Path | None]] = []
    actual_preview = cli_scan.build_model_context_preview

    def observe_preview(repository_root: Path, policy_pack: Path | None) -> SemanticContext:
        preview_calls.append((repository_root, policy_pack))
        return actual_preview(repository_root, policy_pack)

    def forbidden(*_args: object, **_kwargs: object) -> NoReturn:
        pytest.fail("context preview attempted normal scan/provider/render work", pytrace=False)

    monkeypatch.setattr(cli_scan, "build_model_context_preview", observe_preview)
    monkeypatch.setattr(cli_scan, "execute_scan", forbidden)
    monkeypatch.setattr(presentation, "render_html", forbidden)
    monkeypatch.setattr(presentation, "render_sarif", forbidden)
    monkeypatch.setattr(cli_scan, "OpenAICompatibleProvider", forbidden)
    monkeypatch.setattr(cli_scan, "CachedSemanticProvider", forbidden)
    monkeypatch.setattr(cli_scan, "SemanticCache", forbidden)

    result = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--policy-pack",
            "community",
            "--preview-model-context",
            "--format",
            output_format,
            "--no-evidence",
            "--no-semantic",
            "--semantic-model",
            "unused-preview-model",
            "--baseline",
            str(root / "unused-baseline.json"),
        ],
    )
    expected = (
        "{\n"
        '  "context_hash": "2a3e10abf044fb58fb27d15da7f0b8deabfd69aed24068da88055810295c82b0",\n'
        '  "included_files": [],\n'
        '  "omitted_files": [],\n'
        '  "redacted_context": "[POLICY]\\n"\n'
        "}\n"
    )

    assert result.exit_code == 0, result.stderr
    assert result.stdout == expected
    assert hashlib.sha256(result.stdout.encode("utf-8")).hexdigest() == (
        "98b73b43c7c5e50bfa744680f28edbcd929f29d8b99408b8ffd271150bcdc879"
    )
    assert result.stderr == ""
    assert len(preview_calls) == 1
    assert preview_calls[0][0] == root.resolve()
    assert preview_calls[0][1] == community_pack_path()


@pytest.mark.parametrize(
    ("output_format", "destination"),
    [
        ("json", "stdout"),
        ("json", "file"),
        ("sarif", "stdout"),
        ("sarif", "file"),
        ("html", "file"),
        ("terminal", "stdout"),
    ],
    ids=["json-stdout", "json-file", "sarif-stdout", "sarif-file", "html-file", "terminal-stdout"],
)
@pytest.mark.parametrize("no_evidence", [False, True], ids=["with-evidence", "no-evidence"])
def test_scan_output_bytes_match_frozen_c18_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    output_format: str,
    destination: str,
    no_evidence: bool,
) -> None:
    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    report = _c18_cli_report()
    calls: list[bool] = []

    def execute_service(*_args: object, **_kwargs: object) -> ScanExecutionResult:
        calls.append(True)
        return ScanExecutionResult(report=report, gate_result=report.gate_result)

    monkeypatch.setattr("conformdag.cli.scan.execute_scan", execute_service)
    output_path = root / f"report.{output_format}"
    args = [
        "scan",
        "--path",
        str(root),
        "--policy-pack",
        str(root / "pack.yaml"),
        "--format",
        output_format,
    ]
    if destination == "file":
        args.extend(["--output", str(output_path)])
    if no_evidence:
        args.append("--no-evidence")

    result = CliRunner().invoke(app, args)
    expected = _cli_expected_projection(report, output_format, no_evidence=no_evidence)
    expected_hashes = {
        ("json", False): "f63fca643c5b21ac0ca3c2dceecc8e760cb9e01c98c85f59ba4d4adf06a142cf",
        ("json", True): "78a2c46a1a889eeedfce94db971d5d7d46a9eec6a7445c30c7607983f9406f2e",
        ("sarif", False): "56f461dbd971c3a22df4cc92a895c6bbff8d6cc1b194c55e7bbf3272a12ef1e3",
        ("sarif", True): "56f461dbd971c3a22df4cc92a895c6bbff8d6cc1b194c55e7bbf3272a12ef1e3",
        ("html", False): "362d8a26d101b2777e48760e51e54d001ae048b0acf563028c46208063e7a411",
        ("html", True): "60ea8b57ba97818116cff42a984342ad19664191c9553fd260df05dcf4090374",
        ("terminal", False): "39cee3a4a5df7835ba46ef8debb116c104b366db5ef3eae767264eb71ed0e7f3",
        ("terminal", True): "39cee3a4a5df7835ba46ef8debb116c104b366db5ef3eae767264eb71ed0e7f3",
    }

    assert result.exit_code == 1
    assert calls == [True]
    if destination == "file":
        assert result.stdout == ""
        assert output_path.read_bytes() == expected.encode("utf-8")
        rendered = output_path.read_text(encoding="utf-8")
    else:
        rendered = result.stdout
        assert rendered.encode("utf-8") == expected.encode("utf-8")
    assert rendered == expected
    assert hashlib.sha256(rendered.encode("utf-8")).hexdigest() == expected_hashes[(output_format, no_evidence)]
    assert result.stderr == "scan complete: 3 files, 5 findings\n"
    assert result.stderr.count("scan complete:") == 1

    if output_format == "json":
        payload = json.loads(rendered)
        assert payload["report_version"] == "2"
        assert (payload["findings"][0]["evidence"] is None) is no_evidence
    elif output_format == "sarif":
        payload = json.loads(rendered)
        assert payload["version"] == "2.1.0"
    elif output_format == "html":
        parser = _RecordingHTMLParser()
        parser.feed(rendered)
        parser.close()
        assert parser.start_tags[0] == ("html", [("lang", "en")])
        assert [tag for tag, _attrs in parser.start_tags[:2]] == ["html", "head"]
        assert any(tag == "table" for tag, _attrs in parser.start_tags)
        assert '<html lang="en">' in rendered
        assert '<th scope="col">Policy</th>' in rendered
    else:
        assert rendered.splitlines() == [
            "ConformDAG scan complete",
            "Files: 3",
            "Findings: 5",
            "Result fingerprint: seed-result-fingerprint",
        ]


@pytest.mark.parametrize(("complete", "expected_exit"), [(True, 1), (False, 3)], ids=["policy-failure", "incomplete"])
@pytest.mark.parametrize("destination", ["stdout", "file"], ids=["stdout", "file"])
def test_scan_emits_report_and_single_summary_before_report_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    complete: bool,
    expected_exit: int,
    destination: str,
) -> None:
    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    report = _c18_cli_report()
    if not complete:
        report = report.model_copy(update={"complete": False})

    def execute_service(*_args: object, **_kwargs: object) -> ScanExecutionResult:
        return ScanExecutionResult(report=report, gate_result=report.gate_result)

    monkeypatch.setattr("conformdag.cli.scan.execute_scan", execute_service)
    output_path = root / "report.json"
    args = [
        "scan",
        "--path",
        str(root),
        "--policy-pack",
        str(root / "pack.yaml"),
        "--format",
        "json",
    ]
    if destination == "file":
        args.extend(["--output", str(output_path)])

    result = CliRunner().invoke(app, args)
    expected = _cli_expected_projection(report, "json", no_evidence=False)
    summary = f"scan {'complete' if complete else 'incomplete'}: 3 files, 5 findings\n"

    assert result.exit_code == expected_exit
    assert result.stderr == summary
    assert result.stderr.count("scan ") == 1
    if destination == "file":
        assert result.stdout == ""
        assert output_path.read_bytes() == expected.encode("utf-8")
    else:
        assert result.stdout.encode("utf-8") == expected.encode("utf-8")


@pytest.mark.parametrize(
    ("output_format", "destination"),
    [
        ("json", "stdout"),
        ("json", "file"),
        ("sarif", "stdout"),
        ("sarif", "file"),
        ("html", "file"),
        ("terminal", "stdout"),
    ],
    ids=["json-stdout", "json-file", "sarif-stdout", "sarif-file", "html-file", "terminal-stdout"],
)
def test_scan_no_evidence_projects_evidence_without_mutating_complete_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    output_format: str,
    destination: str,
) -> None:
    import conformdag.cli.presentation as presentation
    import conformdag.cli.scan as cli_scan

    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    report = _c18_cli_report_with_audit_evidence()
    initial_serialization = report.model_dump_json()
    initial_digest = hashlib.sha256(initial_serialization.encode("utf-8")).hexdigest()
    initial_fingerprint = report.result_fingerprint
    service_calls: list[bool] = []
    sarif_reports: list[ScanReport] = []
    html_calls: list[tuple[ScanReport, bool]] = []
    actual_sarif = presentation.render_sarif
    actual_html = presentation.render_html

    def execute_service(*_args: object, **_kwargs: object) -> ScanExecutionResult:
        service_calls.append(True)
        return ScanExecutionResult(report=report, gate_result=report.gate_result)

    def observe_sarif(projected: ScanReport) -> dict[str, object]:
        sarif_reports.append(projected)
        return actual_sarif(projected)

    def observe_html(projected: ScanReport, include_evidence: bool = True) -> str:
        html_calls.append((projected, include_evidence))
        return actual_html(projected, include_evidence=include_evidence)

    monkeypatch.setattr(cli_scan, "execute_scan", execute_service)
    monkeypatch.setattr(presentation, "render_sarif", observe_sarif)
    monkeypatch.setattr(presentation, "render_html", observe_html)
    output_path = root / f"no-evidence.{output_format}"
    args = [
        "scan",
        "--path",
        str(root),
        "--policy-pack",
        str(root / "pack.yaml"),
        "--format",
        output_format,
        "--no-evidence",
    ]
    if destination == "file":
        args.extend(["--output", str(output_path)])

    result = CliRunner().invoke(app, args)
    expected = _cli_expected_projection(report, output_format, no_evidence=True)
    expected_projected = report.model_copy(
        update={
            "findings": [
                finding.model_copy(update={"evidence": None, "audit_evidence": []}) for finding in report.findings
            ]
        }
    )

    assert result.exit_code == 1
    assert service_calls == [True]
    assert result.stderr == "scan complete: 3 files, 5 findings\n"
    if destination == "file":
        assert result.stdout == ""
        assert output_path.read_bytes() == expected.encode("utf-8")
    else:
        assert result.stdout.encode("utf-8") == expected.encode("utf-8")
    if output_format == "json":
        rendered = result.stdout if destination == "stdout" else output_path.read_text(encoding="utf-8")
        payload = json.loads(rendered)
        assert all(finding["evidence"] is None for finding in payload["findings"])
        assert all(finding["audit_evidence"] == [] for finding in payload["findings"])
    elif output_format == "sarif":
        assert len(sarif_reports) == 1
        assert sarif_reports[0] is not report
        assert sarif_reports[0].model_dump_json() == expected_projected.model_dump_json()
    elif output_format == "html":
        assert len(html_calls) == 1
        projected, include_evidence = html_calls[0]
        assert projected is not report
        assert projected.model_dump_json() == expected_projected.model_dump_json()
        assert include_evidence is False
        assert "synthetic audit excerpt" not in expected

    assert report.model_dump_json() == initial_serialization
    assert hashlib.sha256(report.model_dump_json().encode("utf-8")).hexdigest() == initial_digest
    assert report.result_fingerprint == initial_fingerprint


@pytest.mark.parametrize("no_evidence", [False, True], ids=["retain", "strip"])
def test_cli_presentation_evidence_projection_changes_only_evidence_fields(no_evidence: bool) -> None:
    from conformdag.cli.presentation import project_evidence

    report = _c18_cli_report_with_audit_evidence()
    original_json = report.model_dump_json()
    original_fingerprint = report.result_fingerprint

    projected = project_evidence(report, no_evidence=no_evidence)

    original_payload = json.loads(original_json)
    projected_payload = json.loads(projected.model_dump_json())
    if no_evidence:
        assert projected is not report
        for finding in original_payload["findings"]:
            finding["evidence"] = None
            finding["audit_evidence"] = []
    else:
        assert projected is report
    assert projected_payload == original_payload
    assert report.model_dump_json() == original_json
    assert report.result_fingerprint == original_fingerprint
    assert projected.runtime_observations == report.runtime_observations


def test_cli_presentation_format_and_destination_contract_is_typed(tmp_path: Path) -> None:
    from conformdag.cli.presentation import (
        ReportFormat,
        parse_report_format,
        validate_scan_destination,
    )

    assert [item.value for item in ReportFormat] == ["json", "sarif", "html", "terminal"]
    assert [parse_report_format(item) for item in ("json", "sarif", "html", "terminal")] == list(ReportFormat)
    with pytest.raises(ValueError, match="^format must be one of: json, sarif, html, terminal$"):
        parse_report_format("JSON")
    with pytest.raises(ValueError, match="^HTML output requires --output$"):
        validate_scan_destination(ReportFormat.HTML, None)
    with pytest.raises(ValueError, match="^terminal output cannot be written with --output$"):
        validate_scan_destination(ReportFormat.TERMINAL, tmp_path / "report.txt")
    validate_scan_destination(ReportFormat.JSON, None)
    validate_scan_destination(ReportFormat.SARIF, tmp_path / "report.sarif")
    validate_scan_destination(ReportFormat.HTML, tmp_path / "report.html")


def test_scan_parses_public_string_format_once_and_passes_typed_value_to_renderer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conformdag.cli.presentation as presentation
    import conformdag.cli.scan as cli_scan
    from conformdag.cli.presentation import ReportFormat

    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    format_values: list[str] = []
    render_formats: list[ReportFormat] = []
    report = _application_report()
    actual_parser = cli_scan.parse_report_format
    actual_renderer = presentation.render_scan_report

    def observe_format(value: str) -> ReportFormat:
        format_values.append(value)
        return actual_parser(value)

    def observe_renderer(
        selected_report: ScanReport,
        selected_format: ReportFormat,
        *,
        no_evidence: bool,
    ) -> str:
        render_formats.append(selected_format)
        return actual_renderer(selected_report, selected_format, no_evidence=no_evidence)

    def execute_service(*_args: object, **_kwargs: object) -> ScanExecutionResult:
        return ScanExecutionResult(report=report, gate_result=report.gate_result)

    monkeypatch.setattr(cli_scan, "parse_report_format", observe_format)
    monkeypatch.setattr(presentation, "render_scan_report", observe_renderer)
    monkeypatch.setattr(cli_scan, "execute_scan", execute_service)

    result = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--policy-pack",
            str(root / "pack.yaml"),
            "--format",
            "json",
        ],
    )

    assert result.exit_code == 0, result.stderr
    assert format_values == ["json"]
    assert render_formats == [ReportFormat.JSON]


def test_cli_outcome_exit_mapping_is_total_and_matches_reference() -> None:
    from conformdag.application import ExecutionOutcome
    from conformdag.cli.common import ExitCode
    from conformdag.cli.presentation import OUTCOME_EXIT_CODES
    from conformdag.reference import EXIT_CODE_REFERENCE

    expected = {
        ExecutionOutcome.SUCCESS: ExitCode.SUCCESS,
        ExecutionOutcome.POLICY_FAILURE: ExitCode.COMMAND_FAILURE,
        ExecutionOutcome.INCOMPLETE: ExitCode.INCOMPLETE,
    }
    if expected != OUTCOME_EXIT_CODES:
        pytest.fail("CLI outcome mapping is not the exact total outcome mapping", pytrace=False)
    if set(OUTCOME_EXIT_CODES) != set(ExecutionOutcome):
        pytest.fail("CLI outcome mapping does not cover every application outcome", pytrace=False)
    if tuple(item.key for item in EXIT_CODE_REFERENCE) != tuple(str(int(code)) for code in ExitCode):
        pytest.fail("CLI exit-code vocabulary diverged from the public reference", pytrace=False)


def test_scan_presentation_classifies_original_once_after_render_write_and_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import typer

    import conformdag.cli.presentation as presentation
    import conformdag.cli.scan as cli_scan
    from conformdag.application import ExecutionOutcome
    from conformdag.cli.common import emit_text

    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    report = _application_report(include_finding=True)
    output_path = root / "report.json"
    events: list[str] = []
    classified_reports: list[ScanReport] = []
    rendered_reports: list[ScanReport] = []
    actual_renderer = presentation.render_scan_report
    actual_emit = emit_text
    actual_echo = typer.echo
    original_write_text = Path.write_text

    def execute_service(*_args: object, **_kwargs: object) -> ScanExecutionResult:
        return ScanExecutionResult(report=report, gate_result=report.gate_result)

    def observe_renderer(
        selected_report: ScanReport,
        selected_format: presentation.ReportFormat,
        *,
        no_evidence: bool,
    ) -> str:
        events.append("render")
        rendered_reports.append(selected_report)
        return actual_renderer(selected_report, selected_format, no_evidence=no_evidence)

    def observe_emit(text: str, destination: Path | None = None) -> None:
        events.append("emit")
        actual_emit(text, destination)

    def observe_classifier(selected_report: ScanReport) -> ExecutionOutcome:
        events.append("classify")
        classified_reports.append(selected_report)
        return ExecutionOutcome.SUCCESS

    def observe_echo(
        message: object = None,
        file: TextIO | None = None,
        nl: bool = True,
        err: bool = False,
        color: bool | None = None,
    ) -> None:
        if err and isinstance(message, str) and message.startswith("scan "):
            events.append("summary")
        actual_echo(message, file=file, nl=nl, err=err, color=color)

    def observe_write(
        path: Path,
        data: str,
        encoding: str | None = None,
        errors: str | None = None,
    ) -> int:
        if path == output_path:
            events.append("write")
        return original_write_text(path, data, encoding, errors)

    monkeypatch.setattr(cli_scan, "execute_scan", execute_service)
    monkeypatch.setattr(presentation, "render_scan_report", observe_renderer)
    monkeypatch.setattr(presentation, "emit_text", observe_emit)
    monkeypatch.setattr(presentation, "classify_report", observe_classifier)
    monkeypatch.setattr(typer, "echo", observe_echo)
    monkeypatch.setattr(Path, "write_text", observe_write)

    result = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--policy-pack",
            str(root / "pack.yaml"),
            "--format",
            "json",
            "--no-evidence",
            "--output",
            str(output_path),
        ],
    )

    if result.exit_code != 0 or result.stdout or result.stderr != "scan complete: 0 files, 1 findings\n":
        pytest.fail("scan presentation changed its report or summary channels", pytrace=False)
    if events != ["render", "emit", "write", "summary", "classify"]:
        pytest.fail("scan presentation did not render, write, summarize, and classify in order", pytrace=False)
    if (
        len(rendered_reports) != 1
        or rendered_reports[0] is not report
        or len(classified_reports) != 1
        or classified_reports[0] is not report
    ):
        pytest.fail("scan presentation did not classify the original report exactly once", pytrace=False)
    if not output_path.is_file():
        pytest.fail("scan presentation did not write its report", pytrace=False)
    assert report.findings[0].evidence is not None
    assert json.loads(output_path.read_bytes())["findings"][0]["evidence"] is None


@pytest.mark.parametrize("exit_code", [0, 1, 2, 3], ids=["success", "command-failure", "invalid-input", "incomplete"])
@pytest.mark.parametrize("boundary", ["fail", "baseline-init", "baseline-session", "agent"])
def test_intentional_typer_exit_identity_and_code_are_preserved_without_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exit_code: int,
    boundary: str,
) -> None:
    import typer

    expected = typer.Exit(code=exit_code)
    action: Callable[[], object]
    if boundary == "fail":
        from conformdag.cli.common import fail

        def fail_action() -> NoReturn:
            fail(expected)

        action = fail_action
    elif boundary.startswith("baseline-"):
        import conformdag.cli.platform as cli_platform

        settings = SimpleNamespace(admin_token="synthetic-admin-token")

        def initialize_exit() -> NoReturn:
            raise expected

        if boundary == "baseline-init":
            monkeypatch.setattr(cli_platform, "_platform_session_factory", initialize_exit)
        else:
            from types import TracebackType

            class ExitContext:
                def __enter__(self) -> object:
                    raise expected

                def __exit__(
                    self,
                    _exc_type: type[BaseException] | None,
                    _exc: BaseException | None,
                    _traceback: TracebackType | None,
                ) -> bool:
                    return False

            def session_factory() -> ExitContext:
                return ExitContext()

            monkeypatch.setattr(cli_platform, "_platform_session_factory", lambda: (settings, session_factory))

        def baseline_action() -> None:
            cli_platform.baseline_set("scan1")

        action = baseline_action
    else:
        import conformdag.cli.agent as cli_agent

        def pipeline_exit(*_args: object, **_kwargs: object) -> NoReturn:
            raise expected

        monkeypatch.setattr("conformdag.agent.run_agent_pipeline", pipeline_exit)

        def agent_action() -> None:
            cli_agent.agent_run(path=tmp_path, open_pr=False, no_verifier=True)

        action = agent_action
    with pytest.raises(typer.Exit) as raised:
        action()
    captured = capsys.readouterr()
    if raised.value is not expected or raised.value.exit_code != exit_code or captured.out or captured.err:
        pytest.fail("intentional CLI exit was changed or emitted a diagnostic", pytrace=False)


@pytest.mark.parametrize("error_kind", ["uri", "bearer", "assignment", "ordinary"])
def test_shared_cli_failure_redacts_credentials_and_preserves_ordinary_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error_kind: str,
) -> None:
    diagnostics = {
        "uri": (
            "cannot connect to https://synthetic-user:uri-secret-c29@model.example/v1",
            "cannot connect to https://synthetic-user:[REDACTED]@model.example/v1",
            ("uri-secret-c29",),
        ),
        "bearer": (
            "request rejected: Bearer bearer-secret-c29",
            "request rejected: Bearer [REDACTED]",
            ("bearer-secret-c29",),
        ),
        "assignment": (
            "provider failed with api_key=sample42",
            "provider failed with api_key=[REDACTED]",
            ("sample42",),
        ),
        "ordinary": (
            "ordinary configuration failure",
            "ordinary configuration failure",
            (),
        ),
    }
    diagnostic, expected_diagnostic, secrets = diagnostics[error_kind]

    def invalid_configuration(*_args: object, **_kwargs: object) -> NoReturn:
        raise ValueError(diagnostic)

    monkeypatch.setattr("conformdag.cli.scan.resolve_effective_configuration", invalid_configuration)
    result = CliRunner().invoke(app, ["scan"])

    if result.exit_code != 2:
        pytest.fail("shared CLI failures no longer use the invalid-input exit code", pytrace=False)
    if result.stdout or result.stderr != f"error: {expected_diagnostic}\n":
        pytest.fail("shared CLI diagnostic did not preserve its safe canonical form", pytrace=False)
    if any(secret in result.stderr or secret in caplog.text for secret in secrets):
        pytest.fail("shared CLI diagnostic exposed synthetic credential material", pytrace=False)


@pytest.mark.parametrize("error_kind", ["input", "policy", "runtime", "value"])
def test_scan_translates_errors_at_the_existing_typed_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_kind: str,
) -> None:
    import conformdag.cli.scan as cli_scan
    from conformdag.application import ScanInputError
    from conformdag.policy import PolicyValidationError

    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    message = "application scan preflight rejected input"
    errors = {
        "input": ScanInputError(message),
        "policy": PolicyValidationError([message]),
        "runtime": RuntimePhaseError(message),
        "value": ValueError(message),
    }

    def invalid_scan(*_args: object, **_kwargs: object) -> NoReturn:
        raise errors[error_kind]

    monkeypatch.setattr(cli_scan, "execute_scan", invalid_scan)
    result = CliRunner().invoke(
        app,
        ["scan", "--path", str(root), "--policy-pack", str(root / "pack.yaml"), "--format", "json"],
    )

    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == f"error: {message}\n"


@pytest.mark.parametrize("baseline_state", ["missing", "malformed"])
def test_scan_rejects_missing_and_malformed_baselines_before_report_output(
    tmp_path: Path,
    baseline_state: str,
) -> None:
    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    baseline_path = root / "baseline.json"
    if baseline_state == "malformed":
        baseline_path.write_text("{", encoding="utf-8")

    result = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--policy-pack",
            str(root / "pack.yaml"),
            "--baseline",
            str(baseline_path),
            "--format",
            "json",
        ],
    )

    if result.exit_code != 2 or result.stdout or result.stderr.count("error: ") != 1:
        pytest.fail("invalid baseline did not remain a single input diagnostic", pytrace=False)
    if "scan " in result.stderr or str(baseline_path) not in result.stderr:
        pytest.fail("invalid baseline emitted scan output or lost its path context", pytrace=False)


def test_scan_runtime_validation_error_is_input_failure_not_incomplete_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conformdag.cli.scan as cli_scan

    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")

    def reject_manifest(*_args: object, **_kwargs: object) -> NoReturn:
        raise RuntimePhaseError("synthetic runtime manifest rejected")

    monkeypatch.setattr(cli_scan, "build_runtime_manifest", reject_manifest)
    result = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--policy-pack",
            str(root / "pack.yaml"),
            "--runtime",
            "3.3.0",
        ],
    )

    if result.exit_code != 2 or result.stdout:
        pytest.fail("runtime validation error was not classified as invalid input", pytrace=False)
    if result.stderr != "error: synthetic runtime manifest rejected\n":
        pytest.fail("runtime validation error did not remain a single diagnostic", pytrace=False)


def test_scan_output_write_failure_remains_outside_typed_translation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conformdag.cli.scan as cli_scan

    root = _write_gate_repo(tmp_path, with_gate=False, owner="platform")
    output_path = root / "report.json"
    write_error = RuntimeError("synthetic output write failure")

    def execute_service(*_args: object, **_kwargs: object) -> ScanExecutionResult:
        report = _application_report()
        return ScanExecutionResult(report=report, gate_result=report.gate_result)

    def fail_write(*_args: object, **_kwargs: object) -> NoReturn:
        raise write_error

    monkeypatch.setattr(cli_scan, "execute_scan", execute_service)
    monkeypatch.setattr(Path, "write_text", fail_write)
    result = CliRunner().invoke(
        app,
        [
            "scan",
            "--path",
            str(root),
            "--policy-pack",
            str(root / "pack.yaml"),
            "--format",
            "json",
            "--output",
            str(output_path),
        ],
    )

    if not isinstance(result.exception, RuntimeError) or result.stderr:
        pytest.fail("unexpected output-write error was translated or summarized", pytrace=False)


@pytest.mark.parametrize("output_format", ["markdown", "json"])
@pytest.mark.parametrize("write_file", [False, True], ids=["stdout", "file"])
def test_agent_policy_review_preserves_exact_output(tmp_path: Path, output_format: str, write_file: bool) -> None:
    from conformdag.agent import aggregate_reports, draft_proposal, proposal_json

    report = _application_report(include_finding=True)
    source = tmp_path / "scan.json"
    source.write_text(report.model_dump_json(), encoding="utf-8")
    destination = tmp_path / "proposal"
    args = ["agent", "policy-review", str(source), "--pack-id", "fixture-pack", "--format", output_format]
    if write_file:
        args.extend(["--output", str(destination)])

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 0
    assert result.stderr == ""
    aggregate = aggregate_reports([report])
    expected = proposal_json(aggregate) if output_format == "json" else draft_proposal(aggregate, "fixture-pack")
    payload = destination.read_bytes() if write_file else result.stdout_bytes
    assert payload == expected.encode("utf-8")
    if write_file:
        assert result.stdout_bytes == b""
    if output_format == "json":
        assert isinstance(json.loads(payload), dict)


@pytest.mark.parametrize("passed", [True, False], ids=["pass", "failure"])
@pytest.mark.parametrize("write_file", [False, True], ids=["stdout", "file"])
def test_benchmark_routes_json_before_optional_technical_report(tmp_path: Path, passed: bool, write_file: bool) -> None:
    from conformdag.benchmark import BenchmarkRunResult, render_benchmark_report

    run = BenchmarkRunResult("fixture", "1", "fixture-id", 1, int(passed), int(not passed), [], {}, [], [])
    expected = (json.dumps(run.as_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
    destination = tmp_path / "benchmark.json"
    technical = tmp_path / "technical.md"

    def render_technical(result: BenchmarkRunResult) -> str:
        if write_file:
            assert destination.read_bytes() == expected
        return render_benchmark_report(result)

    args = ["benchmark", "--technical-report", str(technical)]
    if write_file:
        args.extend(["--output", str(destination)])
    with (
        patch("conformdag.cli.benchmark.run_deterministic_benchmark", return_value=run),
        patch("conformdag.cli.benchmark.render_benchmark_report", side_effect=render_technical),
    ):
        result = CliRunner().invoke(app, args)
        assert result.exit_code == (0 if passed else 1)
        assert result.stderr == ""
        assert (destination.read_bytes() if write_file else result.stdout_bytes) == expected
        if write_file:
            assert result.stdout_bytes == b""
        assert technical.read_bytes() == render_benchmark_report(run).encode("utf-8")

        if not write_file:
            args[-1] = str(tmp_path / "missing" / "technical.md")
            write_failure = CliRunner().invoke(app, args)
            assert isinstance(write_failure.exception, FileNotFoundError)
            assert write_failure.stdout_bytes == expected
            assert write_failure.stderr == ""


def test_fix_dry_run_with_residuals_keeps_sources_and_exits_zero(
    tmp_path: Path, build_repository: Callable[[Path], Path]
) -> None:
    root = build_repository(tmp_path)
    dynamic_dag = root / "dags/var_tags.py"
    dynamic_dag.write_text(
        "from airflow import DAG\nTAGS = ['a']\ndag = DAG(dag_id='var', tags=TAGS)\n", encoding="utf-8"
    )
    before = {path: path.read_bytes() for path in (root / "dags").glob("*.py")}

    result = CliRunner().invoke(app, ["fix", "--path", str(root), "--policy-pack", str(root / "policies/pack.yaml")])

    assert result.exit_code == 0
    assert "residual: AIR-DET-002 dags/var_tags.py" in result.stderr
    assert "fix dry-run:" in result.stderr
    assert "residual:" not in result.stdout
    assert {path: path.read_bytes() for path in before} == before


def test_pack_pull_routes_success_and_failure(tmp_path: Path) -> None:
    from conformdag.packpull import PackPullError, PulledPack

    source = "https://example.invalid/pack"
    path = tmp_path / "demo"
    pulled = PulledPack("demo", path, source, "fixture-ref")
    args = ["pack", "pull", source, "--name", "demo", "--cache-root", str(tmp_path)]
    with patch("conformdag.packpull.pull_pack", return_value=pulled) as pull:
        result = CliRunner().invoke(app, args)
    pull.assert_called_once_with(source, cache_root=tmp_path, name="demo")
    assert result.exit_code == 0
    assert result.stdout == (
        f"pulled demo at fixture-ref -> {path}\n"
        "re-pull to update; committing and tagging the pack stays a git operation\n"
    )
    assert result.stderr == ""

    with patch("conformdag.packpull.pull_pack", side_effect=PackPullError("fixture pack rejected")):
        failure = CliRunner().invoke(app, args)
    assert failure.exit_code == 2
    assert failure.stdout == ""
    assert failure.stderr == "error: fixture pack rejected\n"


@pytest.mark.parametrize("command", ["serve", "worker"])
def test_platform_command_preserves_startup_and_error_channels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    database = tmp_path / "platform.db"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", f"sqlite:///{database}")
    with patch("uvicorn.run") as serve, patch("conformdag.platform.worker.run_worker") as worker:
        result = CliRunner().invoke(app, [command])
    assert result.exit_code == 0
    assert result.stdout == ""
    assert database.is_file()
    if command == "serve":
        assert result.stderr == ""
        assert serve.call_count == 1
        assert serve.call_args.kwargs == {"host": "127.0.0.1", "port": 8642, "log_level": "info"}
        worker.assert_not_called()
    else:
        assert result.stderr == "platform worker started\n"
        assert worker.call_count == 1
        assert worker.call_args.args[1] == f"sqlite:///{database}"
        serve.assert_not_called()

    startup_error = OSError("fixture startup failure")
    with patch(
        "conformdag.platform.persistence.migrations.initialize_session_factory",
        side_effect=startup_error,
    ):
        failure = CliRunner().invoke(app, [command])
    assert failure.exception is startup_error
    assert failure.stdout == failure.stderr == ""
