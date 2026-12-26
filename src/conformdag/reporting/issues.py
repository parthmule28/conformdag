"""How people are shown the issues of a report: redacted, one line each, nothing unprintable."""

from __future__ import annotations

from pathlib import Path

from conformdag.models import RunIssue
from conformdag.security.redaction import redact_credentials


def _escaped(text: str) -> str:
    """Write out each unprintable character, so that no terminal or viewer acts on it."""
    return "".join(char if char.isprintable() else char.encode("unicode_escape").decode("ascii") for char in text)


def display_text(text: str, *, one_line: bool = False) -> str:
    """Redact credentials and keep displayed text printable, optionally on one line."""
    safe = redact_credentials(text)
    if one_line:
        safe = " ".join(safe.split())
    return _escaped(safe)


def display_path(path: Path | None) -> str:
    """Return the redacted, printable path to show, or ``""`` for no path."""
    return display_text(path.as_posix()) if path else ""


def limit_items[T](items: list[T], limit: int) -> tuple[list[T], int]:
    """Return a visible prefix and the number of omitted items."""
    visible = items[:limit]
    return visible, len(items) - len(visible)


def split_issues(issues: list[RunIssue]) -> tuple[list[RunIssue], list[RunIssue]]:
    """Return the fatal issues and the others, each in report order."""
    return [issue for issue in issues if issue.fatal], [issue for issue in issues if not issue.fatal]


def issue_path(issue: RunIssue) -> str:
    """Return the path to show, or ``""`` for an issue about no file."""
    return display_path(issue.path)


def issue_message(issue: RunIssue) -> str:
    """Return the message to show, on one line."""
    return display_text(issue.message, one_line=True)
