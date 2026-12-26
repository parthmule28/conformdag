"""Typed rendering and destination rules for scan CLI output."""

import json
from collections import Counter
from enum import StrEnum
from pathlib import Path

import typer

from conformdag.application import ExecutionOutcome, classify_report
from conformdag.models import Finding, FindingStatus, RunIssue, ScanReport
from conformdag.reporting import render_html, render_sarif
from conformdag.reporting.issues import (
    display_path,
    display_text,
    issue_message,
    issue_path,
    limit_items,
    split_issues,
)
from conformdag.semantic.context import SemanticContext

from .common import ExitCode, emit_text

OUTCOME_EXIT_CODES: dict[ExecutionOutcome, ExitCode] = {
    ExecutionOutcome.SUCCESS: ExitCode.SUCCESS,
    ExecutionOutcome.POLICY_FAILURE: ExitCode.COMMAND_FAILURE,
    ExecutionOutcome.INCOMPLETE: ExitCode.INCOMPLETE,
}
# Of each code that is not fatal, so that a common one does not bury the rest.
_TERMINAL_LINES_PER_CODE = 20
# Keep large finding lists bounded so the final status counts stay in view.
_TERMINAL_FINDING_LIMIT = 50
_TERMINAL_STATUS_ORDER = (
    FindingStatus.ERROR,
    FindingStatus.FAIL,
    FindingStatus.NEEDS_REVIEW,
    FindingStatus.PASS,
    FindingStatus.NOT_APPLICABLE,
    FindingStatus.SKIPPED,
)
_ACTIONABLE_STATUSES = frozenset({FindingStatus.ERROR, FindingStatus.FAIL, FindingStatus.NEEDS_REVIEW})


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
    """List every fatal issue, then up to twenty of each other code."""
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
            visible, hidden = limit_items(same_code, _TERMINAL_LINES_PER_CODE)
            lines += [f"  {_issue_line(issue)}" for issue in visible]
            if hidden > 0:
                lines.append(f"  and {hidden} more {code}; --format json lists every one")
    return "".join(f"{line}\n" for line in lines)


def _finding_path(finding: Finding) -> str:
    return finding.location.file.as_posix() if finding.location.file else ""


def _finding_order(finding: Finding) -> tuple[bool, str, int, str, str, str, str, str]:
    return (
        not finding.blocking,
        _finding_path(finding),
        finding.location.start_line or 0,
        finding.policy_id,
        finding.status.value,
        finding.severity.value,
        finding.fingerprint,
        finding.explanation or "",
    )


def _terminal_findings(findings: list[Finding]) -> str:
    actionable = [finding for finding in findings if finding.status in _ACTIONABLE_STATUSES and not finding.suppressed]
    prioritized = sorted(actionable, key=_finding_order)
    visible, hidden = limit_items(prioritized, _TERMINAL_FINDING_LIMIT)
    by_file: dict[str, list[Finding]] = {}
    for finding in visible:
        by_file.setdefault(_finding_path(finding), []).append(finding)

    lines = [f"Findings needing action: {len(actionable)}"]
    for path in sorted(by_file):
        lines.append(f"  {display_path(Path(path)) if path else '(no file)'}")
        for finding in sorted(
            by_file[path],
            key=lambda item: (
                item.location.start_line or 0,
                item.policy_id,
                item.status.value,
                item.severity.value,
                item.fingerprint,
                item.explanation or "",
                item.blocking,
            ),
        ):
            line = finding.location.start_line if finding.location.start_line is not None else "?"
            policy_id = display_text(finding.policy_id, one_line=True) or "(no policy ID)"
            explanation = display_text(finding.explanation or "", one_line=True) or "(no explanation)"
            blocking = " [BLOCKING]" if finding.blocking else ""
            lines.append(
                f"    line {line} | {finding.status.value} | {finding.severity.value} | "
                f"{policy_id}{blocking} | {explanation}"
            )
    if hidden:
        noun = "finding" if hidden == 1 else "findings"
        lines.append(f"  and {hidden} more actionable {noun} not shown; --format json lists all findings")
    return "".join(f"{line}\n" for line in lines)


def _terminal_status_counts(findings: list[Finding]) -> str:
    counts = Counter(finding.status for finding in findings)
    by_status = " ".join(f"{status.value}={counts[status]}" for status in _TERMINAL_STATUS_ORDER)
    suppressed = sum(finding.suppressed for finding in findings)
    return f"Status counts (all findings, including suppressed): {by_status}; suppressed={suppressed}\n"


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
        f"{_terminal_findings(projected.findings)}"
        f"{_terminal_issues(report.issues)}"
        f"{_terminal_status_counts(report.findings)}"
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
