"""The terminal scan report lists actionable findings and keeps its summary visible."""

from pathlib import Path

import pytest
from cli_test_support import application_report
from typer.testing import CliRunner

from conformdag.application import ScanExecutionResult
from conformdag.cli import app
from conformdag.models import (
    EnforcementType,
    Finding,
    FindingEvidence,
    FindingLocation,
    FindingStatus,
    Severity,
)


def _finding(
    policy_id: str,
    status: FindingStatus,
    *,
    file: Path | None,
    line: int | None,
    explanation: str,
    severity: Severity = Severity.MEDIUM,
    enforcement: EnforcementType = EnforcementType.DETERMINISTIC,
    blocking: bool = False,
    suppressed: bool = False,
    evidence: str | None = None,
) -> Finding:
    return Finding(
        policy_id=policy_id,
        policy_version="1.0.0",
        status=status,
        severity=severity,
        enforcement=enforcement,
        location=FindingLocation(file=file, start_line=line),
        explanation=explanation,
        evidence=FindingEvidence(text=evidence) if evidence is not None else None,
        fingerprint=f"{policy_id}-{line}",
        blocking=blocking,
        suppressed=suppressed,
    )


def _scan(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    findings: list[Finding],
    *,
    expected_exit: int = 0,
    no_evidence: bool = False,
) -> str:
    report = application_report().model_copy(
        update={"findings": findings, "files_scanned": [Path("dags/a.py"), Path("dags/b.py")]}
    )

    def execute(*_args: object, **_kwargs: object) -> ScanExecutionResult:
        return ScanExecutionResult(report, None)

    monkeypatch.setattr("conformdag.cli.scan.execute_scan", execute)
    arguments = ["scan", "--path", str(root), "--policy-pack", "community", "--format", "terminal"]
    if no_evidence:
        arguments.append("--no-evidence")
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == expected_exit, result.stderr
    assert result.stderr == f"scan complete: 2 files, {len(findings)} findings\n"
    return result.stdout


def test_terminal_lists_actionable_findings_by_file_and_counts_all_statuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    findings = [
        _finding(
            "AIR-DET-002",
            FindingStatus.FAIL,
            file=Path("dags/b.py"),
            line=9,
            explanation="Missing retries",
            severity=Severity.HIGH,
            blocking=True,
        ),
        _finding(
            "AIR-DET-003",
            FindingStatus.NEEDS_REVIEW,
            file=Path("dags/a.py"),
            line=12,
            explanation="Review the task settings",
            blocking=True,
        ),
        _finding(
            "AIR-DET-004",
            FindingStatus.PASS,
            file=Path("dags/a.py"),
            line=2,
            explanation="The policy passed",
        ),
        _finding(
            "AIR-DET-001",
            FindingStatus.ERROR,
            file=Path("dags/a.py"),
            line=4,
            explanation="Unable to evaluate",
            severity=Severity.CRITICAL,
        ),
        _finding(
            "AIR-DET-005",
            FindingStatus.FAIL,
            file=Path("dags/a.py"),
            line=1,
            explanation="Suppressed finding",
            suppressed=True,
        ),
        _finding(
            "AIR-SEM-001",
            FindingStatus.FAIL,
            file=Path("dags/b.py"),
            line=10,
            explanation="Advisory policy",
            enforcement=EnforcementType.SEMANTIC,
        ),
    ]

    output = _scan(monkeypatch, tmp_path, findings, expected_exit=1)

    assert output.splitlines() == [
        "ConformDAG scan complete",
        "Files: 2",
        "Findings: 6",
        "Result fingerprint: application-service-fingerprint",
        "Findings needing action: 4",
        "  dags/a.py",
        "    line 4 | ERROR | critical | AIR-DET-001 [BLOCKING] | Unable to evaluate",
        "    line 12 | NEEDS_REVIEW | medium | AIR-DET-003 | Review the task settings",
        "  dags/b.py",
        "    line 9 | FAIL | high | AIR-DET-002 [BLOCKING] | Missing retries",
        "    line 10 | FAIL | medium | AIR-SEM-001 | Advisory policy",
        "Status counts (all findings, including suppressed): ERROR=1 FAIL=3 NEEDS_REVIEW=1 PASS=1 "
        "NOT_APPLICABLE=0 SKIPPED=0; suppressed=1",
    ]


def test_terminal_limit_keeps_blocking_findings_and_explains_how_to_see_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    findings = [
        _finding(
            f"AIR-DET-{number:03}",
            FindingStatus.NEEDS_REVIEW,
            file=Path(f"dags/{number:03}.py"),
            line=1,
            explanation="Review",
        )
        for number in range(51)
    ]
    findings.append(
        _finding(
            "AIR-BLOCKING",
            FindingStatus.FAIL,
            file=Path("dags/z.py"),
            line=99,
            explanation="This blocks the scan",
        )
    )

    output = _scan(monkeypatch, tmp_path, findings, expected_exit=1)
    lines = output.splitlines()
    finding_lines = [line for line in lines if line.startswith("    line ")]

    assert len(finding_lines) == 50
    assert any("AIR-BLOCKING [BLOCKING]" in line for line in finding_lines)
    assert "AIR-DET-050" not in output
    assert "and 2 more actionable findings not shown; --format json lists all findings" in output
    assert lines[-1].startswith("Status counts (all findings, including suppressed):")


def test_terminal_escapes_and_redacts_finding_text_and_keeps_explanation_without_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    finding = _finding(
        "AIR-token=hunter2\nID",
        FindingStatus.FAIL,
        file=Path("dags/token=hunter2\x1b\nINJECTED.py"),
        line=1,
        explanation="token=hunter2 needs \x1b[2J\nmanual review",
        blocking=True,
        evidence="PRIVATE_EVIDENCE",
    )

    output = _scan(monkeypatch, tmp_path, [finding], expected_exit=1, no_evidence=True)

    assert "hunter2" not in output
    assert "\x1b" not in output
    assert "PRIVATE_EVIDENCE" not in output
    assert "AIR-token=[REDACTED] ID" in output
    assert r"dags/token=[REDACTED]\nINJECTED.py" in output
    assert r"token=[REDACTED] needs \x1b[2J manual review" in output
    assert output.count("INJECTED") == 1
    assert len(output.splitlines()) == 8


def test_terminal_keeps_a_long_explanation_on_one_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    explanation = "review this task " * 200
    finding = _finding(
        "AIR-DET-LONG",
        FindingStatus.NEEDS_REVIEW,
        file=Path("dags/a.py"),
        line=7,
        explanation=explanation,
    )

    output = _scan(monkeypatch, tmp_path, [finding])

    finding_lines = [line for line in output.splitlines() if "AIR-DET-LONG" in line]
    assert finding_lines == [f"    line 7 | NEEDS_REVIEW | medium | AIR-DET-LONG | {explanation.strip()}"]
