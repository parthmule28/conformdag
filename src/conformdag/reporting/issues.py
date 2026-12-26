"""How people are shown the issues of a report: redacted, one line each, nothing unprintable."""

from __future__ import annotations

from conformdag.models import RunIssue
from conformdag.security.redaction import redact_credentials


def _escaped(text: str) -> str:
    """Write out each unprintable character, so that no terminal or viewer acts on it."""
    return "".join(char if char.isprintable() else char.encode("unicode_escape").decode("ascii") for char in text)


def split_issues(issues: list[RunIssue]) -> tuple[list[RunIssue], list[RunIssue]]:
    """Return the fatal issues and the others, each in report order."""
    return [issue for issue in issues if issue.fatal], [issue for issue in issues if not issue.fatal]


def issue_path(issue: RunIssue) -> str:
    """Return the path to show, or ``""`` for an issue about no file."""
    return _escaped(redact_credentials(issue.path.as_posix())) if issue.path else ""


def issue_message(issue: RunIssue) -> str:
    """Return the message to show, on one line."""
    return _escaped(" ".join(redact_credentials(issue.message).split()))
