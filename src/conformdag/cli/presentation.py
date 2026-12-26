"""Typed rendering and destination rules for scan CLI output."""

import json
from enum import StrEnum
from pathlib import Path

import typer

from conformdag.application import ExecutionOutcome, classify_report
from conformdag.models import RunIssue, ScanReport
from conformdag.reporting import render_html, render_sarif
from conformdag.reporting.issues import issue_message, issue_path, split_issues
from conformdag.semantic.context import SemanticContext

from .common import ExitCode, emit_text

OUTCOME_EXIT_CODES: dict[ExecutionOutcome, ExitCode] = {
    ExecutionOutcome.SUCCESS: ExitCode.SUCCESS,
    ExecutionOutcome.POLICY_FAILURE: ExitCode.COMMAND_FAILURE,
    ExecutionOutcome.INCOMPLETE: ExitCode.INCOMPLETE,
}
# Of each code that is not fatal, so that a common one does not bury the rest.
_TERMINAL_LINES_PER_CODE = 20


class ReportFormat(StrEnum):
    """Supported machine and human-readable scan output formats."""

    JSON = "json"
    SARIF = "sarif"
    HTML = "html"
    TERMINAL = "terminal"


def parse_report_format(value: str) -> ReportFormat:
    """Parse the case-sensitive scan format while retaining its CLI diagnostic."""
    try:
        return ReportFormat(value)
    except ValueError as exc:
        raise ValueError("format must be one of: json, sarif, html, terminal") from exc


def validate_scan_destination(report_format: ReportFormat, destination: Path | None) -> None:
    """Validate format-specific scan destination constraints."""
    if report_format is ReportFormat.HTML and destination is None:
        raise ValueError("HTML output requires --output")
    if report_format is ReportFormat.TERMINAL and destination is not None:
        raise ValueError("terminal output cannot be written with --output")


def project_evidence(report: ScanReport, *, no_evidence: bool) -> ScanReport:
    """Return a report copy with only finding evidence removed when requested."""
    if not no_evidence:
        return report
    return report.model_copy(
        update={
            "findings": [
                finding.model_copy(update={"evidence": None, "audit_evidence": []}) for finding in report.findings
            ]
        }
    )


def _issue_line(issue: RunIssue) -> str:
    return " ".join(part for part in (issue_path(issue), f"[{issue.code}]", issue_message(issue)) if part)


def _terminal_issues(issues: list[RunIssue]) -> str:
    """List every fatal issue, then the first of each other code."""
    fatal, other = split_issues(issues)
    lines: list[str] = []
    if fatal:
        count = f"{len(fatal)} issue{'' if len(fatal) == 1 else 's'}"
        lines += [f"Why the scan is incomplete: {count}", *(f"  {_issue_line(issue)}" for issue in fatal)]
    if other:
        lines.append(f"Other issues: {len(other)}")
        by_code: dict[str, list[RunIssue]] = {}
        for issue in other:
            by_code.setdefault(issue.code, []).append(issue)
        for code, same_code in by_code.items():
            lines += [f"  {_issue_line(issue)}" for issue in same_code[:_TERMINAL_LINES_PER_CODE]]
            if (hidden := len(same_code) - _TERMINAL_LINES_PER_CODE) > 0:
                lines.append(f"  and {hidden} more {code}; --format json lists every one")
    return "".join(f"{line}\n" for line in lines)


def render_scan_report(report: ScanReport, report_format: ReportFormat, *, no_evidence: bool) -> str:
    """Render a scan report without mutating the application result."""
    projected = project_evidence(report, no_evidence=no_evidence)
    if report_format is ReportFormat.JSON:
        return projected.model_dump_json(indent=2) + "\n"
    if report_format is ReportFormat.SARIF:
        return json.dumps(render_sarif(projected), indent=2, sort_keys=True) + "\n"
    if report_format is ReportFormat.HTML:
        return render_html(projected, include_evidence=not no_evidence)
    return (
        f"ConformDAG scan {'complete' if report.complete else 'incomplete'}\n"
        f"Files: {len(report.files_scanned)}\n"
        f"Findings: {len(report.findings)}\n"
        f"Result fingerprint: {report.result_fingerprint}\n"
        f"{_terminal_issues(report.issues)}"
    )


def present_scan_report(
    report: ScanReport,
    report_format: ReportFormat,
    *,
    destination: Path | None,
    no_evidence: bool,
) -> None:
    """Render, emit, summarize, and classify one canonical report for the CLI."""
    rendered = render_scan_report(report, report_format, no_evidence=no_evidence)
    emit_text(rendered, destination)
    # A log shows why a scan is incomplete, also when the report went to a file.
    # The terminal report already says it on the same screen.
    if report_format is not ReportFormat.TERMINAL:
        for issue in report.issues:
            if issue.fatal:
                typer.echo(f"fatal: {_issue_line(issue)}", err=True)
    typer.echo(
        f"scan {'complete' if report.complete else 'incomplete'}: "
        f"{len(report.files_scanned)} files, {len(report.findings)} findings",
        err=True,
    )
    exit_code = OUTCOME_EXIT_CODES[classify_report(report)]
    if exit_code is not ExitCode.SUCCESS:
        raise typer.Exit(code=exit_code)


def render_context_preview(preview: SemanticContext) -> str:
    """Serialize the already-built local context preview as its existing JSON payload."""
    return (
        json.dumps(
            {
                "context_hash": preview.context_hash,
                "included_files": preview.included_files,
                "omitted_files": preview.omitted_files,
                "redacted_context": preview.text,
            },
            indent=2,
        )
        + "\n"
    )
