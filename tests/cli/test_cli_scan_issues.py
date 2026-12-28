"""The terminal report and stderr name what a scan could not check."""

import json
import os
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from cli_test_support import application_report
from typer.testing import CliRunner

from conformdag.application import ScanExecutionResult
from conformdag.cli import app
from conformdag.models import RunIssue

_UNCERTAIN_SETTINGS = """from airflow import DAG
from airflow.operators.bash import BashOperator
from shared import BASE

with DAG("a", default_args=BASE, tags=["x"]) as dag:
    BashOperator(task_id="t", bash_command="true", **BASE)
"""
_PARSE_FAILURE = "dags/b.py [PARSE_ERROR] invalid syntax (line 1)"
_SUMMARY = "scan incomplete: 2 files, 2 findings"


def _incomplete_repository(root: Path) -> Path:
    """Write one DAG with settings to check by hand, and one file that does not parse."""
    (root / "dags").mkdir(parents=True)
    (root / "dags" / "a.py").write_text(_UNCERTAIN_SETTINGS, encoding="utf-8")
    (root / "dags" / "b.py").write_text("def broken(:\n", encoding="utf-8")
    return root


def _scan_with_issues(monkeypatch: pytest.MonkeyPatch, root: Path, issues: list[RunIssue]) -> list[str]:
    """Make ``scan --format terminal`` report ``issues``, and return its arguments."""
    report = application_report().model_copy(
        update={"complete": not any(issue.fatal for issue in issues), "issues": issues}
    )

    def execute(*_args: object, **_kwargs: object) -> ScanExecutionResult:
        return ScanExecutionResult(report, None)

    monkeypatch.setattr("conformdag.cli.scan.execute_scan", execute)
    return ["scan", "--path", str(root), "--policy-pack", "community", "--format", "terminal"]


def _issue(code: str, number: int, *, fatal: bool) -> RunIssue:
    return RunIssue(code=code, message="m", path=Path(f"dags/{number:02}.py"), phase="analysis", fatal=fatal)


@pytest.mark.parametrize("output_format", ["json", "sarif", "html", "terminal"])
def test_invalid_utf8_dag_names_are_reported_in_every_scan_format(
    tmp_path: Path,
    build_repository: Callable[[Path], Path],
    output_format: str,
) -> None:
    root = build_repository(tmp_path / "repo")
    invalid = root / "dags" / os.fsdecode(b"caf\xe9.py")
    try:
        invalid.write_bytes(b"value = 1\n")
    except OSError as exc:
        pytest.skip(f"file system does not support invalid UTF-8 path names: {exc}")

    arguments = ["scan", "--path", str(root), "--policy-pack", "community", "--format", output_format]
    output_path = tmp_path / "report"
    if output_format == "html":
        arguments.extend(["--output", str(output_path)])

    result = CliRunner().invoke(app, arguments)

    assert result.exit_code == 3, result.exception or result.stderr
    rendered = output_path.read_text(encoding="utf-8") if output_format == "html" else result.stdout
    assert r"dags/caf\xe9.py" in rendered + result.stderr
    assert "INVALID_PATH_ENCODING" in rendered + result.stderr
    assert "is not valid UTF-8; rename the file or its folder" in rendered + result.stderr
    if output_format == "json":
        report = json.loads(result.stdout)
        assert Path("dags/caf\\xe9.py") not in [Path(path) for path in report["files_scanned"]]


def test_the_terminal_report_shows_fatal_issues_apart_from_the_others(tmp_path: Path) -> None:
    root = _incomplete_repository(tmp_path / "repo")

    result = CliRunner().invoke(
        app, ["scan", "--path", str(root), "--policy-pack", "community", "--format", "terminal"]
    )

    assert result.exit_code == 3, result.stderr
    lines = result.stdout.splitlines()
    assert lines[:3] == ["ConformDAG scan incomplete", "Files: 2", "Findings: 2"]
    issue_start = lines.index("Why the scan is incomplete: 1 issue")
    assert lines[4] == "Findings needing action: 0"
    assert lines[issue_start : issue_start + 3] == [
        "Why the scan is incomplete: 1 issue",
        f"  {_PARSE_FAILURE}",
        "Other issues: 2",
    ]
    assert [line.split(" by hand: ")[0] for line in lines[issue_start + 3 : -1]] == [
        "  dags/a.py [SETTINGS_NOT_CHECKED] check the DAG at line 5",
        "  dags/a.py [SETTINGS_NOT_CHECKED] check the task t at line 6",
    ]
    assert lines[-1] == (
        "Status counts (all findings, including suppressed): ERROR=0 FAIL=0 NEEDS_REVIEW=0 PASS=2 "
        "NOT_APPLICABLE=0 SKIPPED=0; suppressed=0"
    )
    # The terminal report names them on the same screen.
    assert result.stderr == f"{_SUMMARY}\n"


@pytest.mark.parametrize(
    ("output_format", "to_file"),
    [("json", False), ("json", True), ("sarif", False), ("sarif", True), ("html", True)],
)
def test_a_machine_or_file_format_names_the_fatal_issues_on_stderr(
    tmp_path: Path, output_format: str, to_file: bool
) -> None:
    root = _incomplete_repository(tmp_path / "repo")
    arguments = ["scan", "--path", str(root), "--policy-pack", "community", "--format", output_format]
    if to_file:
        arguments += ["--output", str(tmp_path / "report")]

    result = CliRunner().invoke(app, arguments)

    assert result.exit_code == 3
    assert result.stderr == f"fatal: {_PARSE_FAILURE}\n{_SUMMARY}\n"


def test_each_other_code_is_cut_at_twenty_lines_and_fatal_issues_never(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issues = [
        *[_issue("PARSE_ERROR", number, fatal=True) for number in range(30)],
        *[_issue("SETTINGS_NOT_CHECKED", number, fatal=False) for number in range(25)],
        *[_issue("SUPPRESSION_EXPIRED", number, fatal=False) for number in range(20)],
        RunIssue(code="SUPPRESSION_UNMATCHED", message="m", phase="suppression"),
    ]
    arguments = _scan_with_issues(monkeypatch, tmp_path, issues)

    result = CliRunner().invoke(app, arguments)

    fatal = [f"dags/{number:02}.py [PARSE_ERROR] m" for number in range(30)]
    assert result.stdout.splitlines()[4:] == [
        "Findings needing action: 0",
        "Why the scan is incomplete: 30 issues",
        *[f"  {line}" for line in fatal],
        "Other issues: 46",
        *[f"  dags/{number:02}.py [SETTINGS_NOT_CHECKED] m" for number in range(20)],
        "  and 5 more SETTINGS_NOT_CHECKED; --format json lists every one",
        *[f"  dags/{number:02}.py [SUPPRESSION_EXPIRED] m" for number in range(20)],
        "  [SUPPRESSION_UNMATCHED] m",
        "Status counts (all findings, including suppressed): ERROR=0 FAIL=0 NEEDS_REVIEW=0 PASS=0 "
        "NOT_APPLICABLE=0 SKIPPED=0; suppressed=0",
    ]
    as_json = CliRunner().invoke(app, [*arguments[:-1], "json"])
    assert as_json.stderr.splitlines() == [
        *[f"fatal: {line}" for line in fatal],
        "scan incomplete: 0 files, 0 findings",
    ]


def test_control_characters_from_the_repository_are_printed_escaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue = RunIssue(
        code="PARSE_ERROR",
        message="password=hunter2 then \x1b]0;title\x07\x9b2J\r\n\tnext  line \u202egnp",
        path=Path("dags/a  b\x1b[2J\nscan complete: 0 files, 0 findings\udcff.py"),
        phase="analysis",
        fatal=True,
    )
    arguments = _scan_with_issues(monkeypatch, tmp_path, [issue])

    # CliRunner removes colour codes from the output unless it is told to keep them.
    result = CliRunner().invoke(app, arguments, color=True)

    line = (
        "dags/a  b\\x1b[2J\\nscan complete: 0 files, 0 findings\\udcff.py [PARSE_ERROR] "
        "password=[REDACTED] then \\x1b]0;title\\x07\\x9b2J next line \\u202egnp"
    )
    assert result.stdout.split("\n")[4:] == [
        "Findings needing action: 0",
        "Why the scan is incomplete: 1 issue",
        f"  {line}",
        "Status counts (all findings, including suppressed): ERROR=0 FAIL=0 NEEDS_REVIEW=0 PASS=0 "
        "NOT_APPLICABLE=0 SKIPPED=0; suppressed=0",
        "",
    ]
    as_sarif = CliRunner().invoke(app, [*arguments[:-1], "sarif"], color=True)
    assert as_sarif.stderr.split("\n") == [f"fatal: {line}", "scan incomplete: 0 files, 0 findings", ""]


@pytest.mark.parametrize("scanned", [".", "dags"])
def test_a_scan_that_finds_no_file_is_incomplete_and_says_where_it_looked(tmp_path: Path, scanned: str) -> None:
    (tmp_path / "dags").mkdir()
    (tmp_path / "dags" / "a.py").write_text("value = 1\n", encoding="utf-8")

    result = CliRunner().invoke(
        app, ["scan", "--path", str(tmp_path / scanned), "--policy-pack", "community", "--format", "terminal"]
    )

    assert result.exit_code == (3 if scanned == "dags" else 0)
    assert ("[NO_SOURCE_FILES]" in result.stdout) is (scanned == "dags")
    assert ("below the scanned path: dags/**/*.py" in result.stdout) is (scanned == "dags")


def test_a_scan_whose_only_file_was_left_out_is_incomplete(tmp_path: Path) -> None:
    (tmp_path / "dags").mkdir()
    (tmp_path / "elsewhere.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "dags" / "a.py").symlink_to(tmp_path / "elsewhere.py")

    result = CliRunner().invoke(app, ["scan", "--path", str(tmp_path), "--policy-pack", "community"])

    issues = json.loads(result.stdout)["issues"]
    assert result.exit_code == 3
    assert {issue["code"]: issue["fatal"] for issue in issues}["NO_SOURCE_FILES"] is True
    assert [issue["code"] for issue in issues if not issue["fatal"]], "the skipped link is reported too"


@pytest.mark.parametrize("command", ["fix", "agent"])
def test_fix_and_agent_do_not_pass_without_a_file(tmp_path: Path, command: str) -> None:
    arguments = ["agent", "run", "--no-verifier"] if command == "agent" else ["fix", "--policy-pack", "community"]
    if command == "agent":
        assert CliRunner().invoke(app, ["init", "--path", str(tmp_path)]).exit_code == 0

    result = CliRunner().invoke(app, [*arguments, "--path", str(tmp_path)])

    assert result.exit_code == 3, result.output


def test_a_scan_with_the_empty_pack_of_a_new_project_warns_and_passes(tmp_path: Path) -> None:
    assert CliRunner().invoke(app, ["init", "--path", str(tmp_path)]).exit_code == 0
    (tmp_path / "dags").mkdir(exist_ok=True)
    (tmp_path / "dags" / "a.py").write_text("value = 1\n", encoding="utf-8")

    empty = CliRunner().invoke(app, ["scan", "--path", str(tmp_path), "--format", "terminal"])
    community = CliRunner().invoke(app, ["scan", "--path", str(tmp_path), "--policy-pack", "community"])

    assert empty.exit_code == 0
    assert "[NO_POLICIES_CHECKED] no policy was checked, because the policy pack" in empty.stdout
    assert "NO_POLICIES_CHECKED" not in community.stdout


def test_a_pack_whose_policies_are_all_left_out_warns(tmp_path: Path) -> None:
    pack = Path("policies/pack.yaml").read_text(encoding="utf-8").replace("status: ACTIVE", "status: DRAFT")
    (tmp_path / "policies").mkdir()
    (tmp_path / "policies" / "pack.yaml").write_text(pack, encoding="utf-8")
    shutil.copytree("standards", tmp_path / "standards")
    (tmp_path / "dags").mkdir()
    (tmp_path / "dags" / "a.py").write_text("value = 1\n", encoding="utf-8")

    result = CliRunner().invoke(
        app, ["scan", "--path", str(tmp_path), "--policy-pack", str(tmp_path / "policies" / "pack.yaml")]
    )

    report = json.loads(result.stdout)
    assert result.exit_code == 0
    assert report["policies_evaluated"] == []
    assert [issue["message"] for issue in report["issues"] if issue["code"] == "NO_POLICIES_CHECKED"] == [
        f"none of the {len(report['policies_skipped'])} policies in the policy pack {report['run']['policy_pack_id']} "
        "was checked; see policies_skipped"
    ]
