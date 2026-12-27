"""Invalid input is reported as one error with exit code 2."""

import functools
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from cli_test_support import application_report
from invalid_input_support import assert_one_error
from typer.testing import CliRunner

from conformdag.agent import Verifier
from conformdag.benchmark import BenchmarkRunResult
from conformdag.cli import app


def _scan(root: Path) -> tuple[int, dict[str, Any]]:
    result = CliRunner().invoke(app, ["scan", "--path", str(root)])
    assert result.exception is None or isinstance(result.exception, SystemExit), repr(result.exception)
    return result.exit_code, cast("dict[str, Any]", json.loads(result.stdout))


def _write_suppression(root: Path, finding: dict[str, Any], expires_at: str) -> None:
    (root / ".conformdag").mkdir(exist_ok=True)
    (root / ".conformdag" / "suppressions.yaml").write_text(
        f"suppressions:\n  - policy_id: {finding['policy_id']}\n    fingerprint: {finding['fingerprint']}\n"
        f"    reason: r\n    owner: o\n    created_at: 2026-01-01T00:00:00\n    expires_at: {expires_at}\n",
        encoding="utf-8",
    )


def test_scan_reads_suppression_times_without_an_offset_as_utc(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    root = build_repository(tmp_path / "repo")
    finding = next(item for item in _scan(root)[1]["findings"] if item["status"] == "FAIL")
    reports: list[dict[str, Any]] = []
    for expires_at in ("2999-01-01T00:00:00", "2999-01-01T00:00:00Z"):
        _write_suppression(root, finding, expires_at)
        exit_code, report = _scan(root)
        assert exit_code == 1, "the other findings still fail the scan"
        reports.append(report)

    assert [item["suppressed"] for item in reports[0]["findings"]].count(True) == 1
    assert reports[0]["result_fingerprint"] == reports[1]["result_fingerprint"]

    _write_suppression(root, finding, "2020-01-01T00:00:00")
    expired = _scan(root)[1]
    assert [item["suppressed"] for item in expired["findings"]].count(True) == 0
    assert "SUPPRESSION_EXPIRED" in [issue["code"] for issue in expired["issues"]]


@pytest.mark.parametrize("command", ["scan", "fix"])
def test_an_absolute_include_pattern_names_the_setting(
    build_repository: Callable[[Path], Path], tmp_path: Path, command: str
) -> None:
    root = build_repository(tmp_path / "repo")
    (root / "conformdag.yaml").write_text(
        'config_version: "1"\nscan:\n  policy_pack: policies/pack.yaml\n  include: ["/srv/dags/*.py"]\n',
        encoding="utf-8",
    )

    result = CliRunner().invoke(app, [command, "--path", str(root)])

    assert_one_error(result, "scan.include", "'/srv/dags/*.py'")


def test_policy_hash_reports_a_document_that_is_not_utf8(tmp_path: Path) -> None:
    document = tmp_path / "standard.md"
    document.write_bytes(b"\xff\xfe\x00")

    result = CliRunner().invoke(app, ["policy", "hash", str(document)])

    assert_one_error(result, f"cannot read document {document}", "utf-8")


@pytest.mark.parametrize("output", [".", "missing/out.md", "file/out.md"])
def test_policy_review_reports_an_output_it_cannot_write(tmp_path: Path, output: str) -> None:
    (tmp_path / "file").write_text("", encoding="utf-8")
    report = tmp_path / "scan.json"
    report.write_text(application_report().model_dump_json(), encoding="utf-8")

    result = CliRunner().invoke(app, ["agent", "policy-review", str(report), "--output", str(tmp_path / output)])

    assert_one_error(result, str(tmp_path / output))


@pytest.mark.parametrize(
    ("option", "output"),
    [
        ("--output", "."),
        ("--output", "missing/out"),
        ("--output", "file/out"),
        ("--technical-report", "."),
        ("--technical-report", "file/out"),
    ],
)
def test_benchmark_reports_an_output_it_cannot_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, output: str
) -> None:
    (tmp_path / "file").write_text("", encoding="utf-8")
    run = BenchmarkRunResult("fixture", "1", "fixture-id", 1, 1, 0, [], {}, [], [])

    def finished(*_: object) -> BenchmarkRunResult:
        return run

    monkeypatch.setattr("conformdag.cli.benchmark.run_deterministic_benchmark", finished)
    arguments = ["benchmark", option, str(tmp_path / output)]
    if option != "--output":
        arguments += ["--output", str(tmp_path / "result.json")]

    assert_one_error(CliRunner().invoke(app, arguments), str(tmp_path / output))


def test_agent_run_ignores_a_verdict_cache_that_is_not_utf8(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = build_repository(tmp_path / "repo")
    cache = tmp_path / "cache" / "conformdag" / "agent-verdicts.json"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b"\xff\xfe\x00")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    verdict = {"verdict": "approve", "reason_code": "no-semantic-change", "confidence": "high"}
    answer = {"choices": [{"message": {"content": json.dumps(verdict)}}]}
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=answer))
    monkeypatch.setattr("conformdag.agent.Verifier", functools.partial(Verifier, transport=transport))
    monkeypatch.setenv("CONFORMDAG_AGENT_BASE_URL", "https://provider.invalid")
    monkeypatch.setenv("CONFORMDAG_AGENT_MODEL", "m")
    monkeypatch.setenv("CONFORMDAG_MODEL_API_KEY", "synthetic-key")
    monkeypatch.delenv("CONFORMDAG_AGENT_API_KEY_ENV", raising=False)

    result = CliRunner().invoke(app, ["agent", "run", "--path", str(root)])

    assert result.exit_code == 0, result.stderr
    assert "verifier: approve" in result.stderr
    assert list(json.loads(cache.read_text(encoding="utf-8")).values())[0]["verdict"] == "approve"
