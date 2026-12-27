"""CLI agent, fix, and benchmark command tests."""

import json
import os
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest
from cli_test_support import application_report as _application_report
from typer.testing import CliRunner

from conformdag.cli import app


def test_agent_run_preserves_blocked_verifier_as_cli_failure(tmp_path: Path) -> None:
    from conformdag.agent import AgentOutcome

    blocked = AgentOutcome(changed=True, diff="verified diff", blocked=True)
    with patch("conformdag.agent.run_agent_pipeline", return_value=blocked):
        result = CliRunner().invoke(app, ["agent", "run", "--path", str(tmp_path), "--no-verifier"])

    assert result.exit_code == 1
    assert "pull request blocked by verifier verdict" in result.stderr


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
            assert write_failure.exit_code == 2
            assert write_failure.stdout_bytes == expected
            assert write_failure.stderr.startswith("error:")
            assert args[-1] in write_failure.stderr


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


def test_fix_reports_an_invalid_utf8_dag_name_without_a_raw_error(
    tmp_path: Path, build_repository: Callable[[Path], Path]
) -> None:
    root = build_repository(tmp_path / "repo")
    invalid = root / "dags" / os.fsdecode(b"caf\xe9.py")
    try:
        invalid.write_bytes(b"value = 1\n")
    except OSError as exc:
        pytest.skip(f"file system does not support invalid UTF-8 path names: {exc}")

    result = CliRunner().invoke(app, ["fix", "--path", str(root), "--policy-pack", str(root / "policies/pack.yaml")])

    assert result.exit_code == 0, result.exception or result.stderr
    assert r"dags/caf\xe9.py [INVALID_PATH_ENCODING]" in result.stderr
    assert "is not valid UTF-8" not in result.stderr


def test_agent_run_handles_an_invalid_utf8_dag_name_without_verifier(
    tmp_path: Path, build_repository: Callable[[Path], Path]
) -> None:
    root = build_repository(tmp_path / "repo")
    invalid = root / "dags" / os.fsdecode(b"caf\xe9.py")
    try:
        invalid.write_bytes(b"value = 1\n")
    except OSError as exc:
        pytest.skip(f"file system does not support invalid UTF-8 path names: {exc}")

    result = CliRunner().invoke(app, ["agent", "run", "--path", str(root), "--no-verifier"])

    assert result.exit_code == 0, result.exception or result.stderr
    assert r"dags/caf\xe9.py [INVALID_PATH_ENCODING]" in result.stderr
    assert "PydanticSerializationError" not in (result.stdout + result.stderr)
