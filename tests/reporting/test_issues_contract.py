"""The HTML and SARIF projections of what a scan could not check."""

import json
from html.parser import HTMLParser
from pathlib import Path
from typing import cast

from conformdag.models import RunIssue, ScanReport
from conformdag.reporting import render_html, render_sarif

from .fixtures import fixed_report

_PARSE_ERROR = RunIssue(
    code="PARSE_ERROR", message="invalid syntax", path=Path("dags/b.py"), phase="analysis", fatal=True
)
_UNCHECKED = RunIssue(code="SETTINGS_NOT_CHECKED", message="check by hand", path=Path("dags/a.py"), phase="analysis")
_UNRESOLVED = RunIssue(code="EVALUATION_ERROR", message="1 finding(s)", phase="evaluation", fatal=True)
_REPOSITORY_TEXT = RunIssue(
    code="PARSE_ERROR",
    message="token=hunter2 <script>\x1b[31m\nsecond line",
    path=Path("dags/a b<i>\x1b\udcff token=swordfish"),
    phase="analysis",
    fatal=True,
)


def _report(issues: list[RunIssue], *, complete: bool) -> ScanReport:
    return fixed_report().model_copy(update={"complete": complete, "issues": issues})


def _invocation(report: ScanReport) -> dict[str, object]:
    [run] = cast(list[dict[str, object]], render_sarif(report)["runs"])
    [invocation] = cast(list[dict[str, object]], run["invocations"])
    return invocation


def _location(uri: str) -> list[object]:
    return [{"physicalLocation": {"artifactLocation": {"uri": uri}}}]


class _Tables(HTMLParser):
    """Collect the text of each table's rows, keyed by the table's caption."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.rows: dict[str, list[list[str]]] = {}
        self._caption = ""
        self._open: str | None = None
        self._cells: list[str] = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"caption", "td"}:
            self._open = tag
            if tag == "td":
                self._cells.append("")

    def handle_data(self, data: str) -> None:
        if self._open == "caption":
            self._caption = data
            self.rows[data] = []
        elif self._open == "td":
            self._cells[-1] += data

    def handle_endtag(self, tag: str) -> None:
        if tag in {"caption", "td"}:
            self._open = None
        elif tag == "tr" and self._cells:
            self.rows[self._caption].append(self._cells)
            self._cells = []


def test_sarif_reports_each_issue_as_a_tool_execution_notification() -> None:
    invocation = _invocation(_report([_PARSE_ERROR, _UNRESOLVED, _UNCHECKED], complete=False))

    assert invocation == {
        "executionSuccessful": False,
        "toolExecutionNotifications": [
            {
                "descriptor": {"id": "PARSE_ERROR"},
                "level": "error",
                "message": {"text": "invalid syntax"},
                "locations": _location("dags/b.py"),
            },
            {"descriptor": {"id": "EVALUATION_ERROR"}, "level": "error", "message": {"text": "1 finding(s)"}},
            {
                "descriptor": {"id": "SETTINGS_NOT_CHECKED"},
                "level": "warning",
                "message": {"text": "check by hand"},
                "locations": _location("dags/a.py"),
            },
        ],
    }


def test_sarif_execution_succeeds_only_for_a_complete_report_without_fatal_issues() -> None:
    assert _invocation(_report([], complete=True)) == {
        "executionSuccessful": True,
        "toolExecutionNotifications": [],
    }
    assert _invocation(_report([_UNCHECKED], complete=True))["executionSuccessful"] is True
    assert _invocation(_report([_PARSE_ERROR], complete=True))["executionSuccessful"] is False
    assert _invocation(_report([], complete=False))["executionSuccessful"] is False


def test_html_lists_fatal_issues_apart_from_the_others_and_before_the_findings() -> None:
    tables = _Tables(render_html(_report([_UNCHECKED, _PARSE_ERROR, _UNRESOLVED], complete=False))).rows

    assert list(tables) == ["Why the scan is incomplete", "Other issues", "Policy findings"]
    assert tables["Why the scan is incomplete"] == [
        ["PARSE_ERROR", "dags/b.py", "invalid syntax"],
        ["EVALUATION_ERROR", "", "1 finding(s)"],
    ]
    assert tables["Other issues"] == [["SETTINGS_NOT_CHECKED", "dags/a.py", "check by hand"]]


def test_html_of_a_report_without_issues_has_only_the_findings() -> None:
    assert list(_Tables(render_html(_report([], complete=True))).rows) == ["Policy findings"]


def test_html_escapes_and_redacts_repository_text_in_issues() -> None:
    html = render_html(_report([_REPOSITORY_TEXT], complete=False))

    assert _Tables(html).rows["Why the scan is incomplete"] == [
        ["PARSE_ERROR", "dags/a b<i>\\x1b\\udcff token=[REDACTED]", "token=[REDACTED] <script>\\x1b[31m second line"]
    ]
    assert "<script>" not in html
    assert "<i>" not in html
    assert "hunter2" not in html
    assert "swordfish" not in html
    assert "\x1b" not in html
    html.encode("utf-8")


def test_sarif_encodes_issue_paths_and_redacts_issue_messages() -> None:
    [notification] = cast(
        list[dict[str, object]],
        _invocation(_report([_REPOSITORY_TEXT], complete=False))["toolExecutionNotifications"],
    )

    assert notification["locations"] == _location("dags/a%20b%3Ci%3E%1B%FF%20token%3D%5BREDACTED%5D")
    assert notification["message"] == {"text": "token=[REDACTED] <script>\x1b[31m\nsecond line"}
    assert "hunter2" not in json.dumps(notification)
