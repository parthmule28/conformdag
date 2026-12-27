"""A Ruff run that fails yields no result and says why, and a violation that cannot be placed yields no finding."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from conformdag.checks.airflow.safety import RuffAirEvaluator
from conformdag.checks.common import EvaluationContext
from conformdag.ruff_adapter import RuffError, collect_ruff_violations, run_ruff

from .evaluator_support import model, ruff_policy

Outcome = str | BaseException | subprocess.CompletedProcess[str]


def _source(repository: Path, name: str = "dags/dag.py") -> Path:
    source = repository / name
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("from airflow import DAG\n", encoding="utf-8")
    return source


def _fake_ruff(monkeypatch: pytest.MonkeyPatch, outcome: Outcome) -> None:
    """Make Ruff print ``outcome`` with exit status 1, or end the way it says."""

    def fake_run(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, subprocess.CompletedProcess):
            return outcome
        return subprocess.CompletedProcess(arguments, 1, stdout=outcome, stderr="")

    monkeypatch.setattr("conformdag.ruff_adapter.ruff_binary", lambda: "/usr/bin/ruff")
    monkeypatch.setattr("conformdag.ruff_adapter.subprocess.run", fake_run)


def _ended(status: int, stderr: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], status, stdout="[]", stderr=stderr)


def _failure(repository: Path, sources: list[Path]) -> str:
    """The reason Ruff gives no result for ``sources``."""
    assert run_ruff(repository, ["AIR002"], sources) is None
    with pytest.raises(RuffError) as raised:
        collect_ruff_violations(repository, ["AIR002"], sources)
    return str(raised.value)


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        pytest.param(subprocess.TimeoutExpired("ruff", 120), "no result after 120 seconds", id="timed_out"),
        pytest.param(
            subprocess.TimeoutExpired("ruff", 120, stderr=b"warning: slow\n"),
            "no result after 120 seconds: warning: slow",
            id="timed_out_after_a_warning",
        ),
        pytest.param(
            PermissionError(13, "Permission denied", "/usr/bin/ruff"),
            "could not start: Permission denied",
            id="could_not_start",
        ),
        pytest.param(_ended(2, "Ruff could not run\n"), "exit status 2: Ruff could not run", id="error_exit"),
        pytest.param(_ended(2, ""), "exit status 2", id="error_exit_without_a_word"),
        pytest.param(_ended(-9, ""), "killed by signal 9", id="killed"),
        pytest.param("", "output is not a list of violations", id="no_output"),
        pytest.param("{}", "output is not a list of violations", id="output_is_not_a_list"),
        pytest.param('["AIR002"]', "output is not a list of violations", id="output_entries_are_not_objects"),
    ],
)
def test_a_failed_ruff_run_has_no_result_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: Outcome, reason: str
) -> None:
    _fake_ruff(monkeypatch, outcome)

    assert _failure(tmp_path, [_source(tmp_path)]) == f"ruff invocation failed ({reason})"


def test_what_ruff_printed_is_one_short_line_with_relative_paths_and_no_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    printed = f"ruff failed\n  Cause: cannot open {tmp_path.resolve()}/dags/dag.py api_key=abc123def\n" + "x" * 1000
    _fake_ruff(monkeypatch, _ended(2, printed))

    message = _failure(tmp_path, [_source(tmp_path)])

    assert message.startswith(
        "ruff invocation failed (exit status 2: ruff failed Cause: cannot open dags/dag.py api_key=[REDACTED] xxx"
    )
    assert "abc123def" not in message
    assert len(message) < 300


def test_files_ruff_cannot_read_are_named_by_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sources = [_source(tmp_path, f"dags/{name}.py") for name in ("b", "c", "a")]
    reasons = ["stream did not contain valid UTF-8", "Permission denied (os error 13)"]
    violations = [
        {"code": "E902", "filename": str(source.resolve()), "message": reasons[source.stem == "c"]}
        for source in sources
    ]
    _fake_ruff(monkeypatch, json.dumps(violations))

    assert _failure(tmp_path, sources) == (
        "ruff cannot read dags/c.py (Permission denied (os error 13)); "
        "dags/a.py, dags/b.py (stream did not contain valid UTF-8)"
    )


def test_no_ruff_binary_is_no_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("conformdag.ruff_adapter.ruff_binary", lambda: None)

    assert _failure(tmp_path, [_source(tmp_path)]) == "ruff binary not found"


@pytest.mark.parametrize(
    ("source", "name"),
    [
        pytest.param("dags", "dags", id="directory"),
        pytest.param("dags/gone.py", "dags/gone.py", id="missing"),
        pytest.param("../elsewhere.py", "../elsewhere.py", id="outside"),
    ],
)
def test_a_source_that_is_not_a_file_in_the_repository_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, name: str
) -> None:
    repository = tmp_path / "repository"
    _source(repository)
    _source(tmp_path, "elsewhere.py")
    _fake_ruff(monkeypatch, "[]")

    message = _failure(repository, [repository / source])

    assert message == f"ruff invocation failed ({name} is not a file inside the repository)"


def test_a_source_path_resolves_symlinks_before_parent_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (repository / "link").symlink_to(outside, target_is_directory=True)
    (repository / "target.py").write_text("inside = True\n", encoding="utf-8")
    (tmp_path / "target.py").write_text("outside = True\n", encoding="utf-8")
    _fake_ruff(monkeypatch, "[]")

    message = _failure(repository, [repository / "link/../target.py"])

    assert message == "ruff invocation failed (target.py is not a file inside the repository)"


@pytest.mark.parametrize("filename", [None, "elsewhere.py"])
def test_a_violation_for_no_scanned_source_keeps_its_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str | None
) -> None:
    violation = '{"code": "AIR002", "filename": %s}' % ("null" if filename is None else f'"{filename}"')
    _fake_ruff(monkeypatch, f"[{violation}]")

    violations = run_ruff(tmp_path, ["AIR002"], [_source(tmp_path)])

    assert violations == [{"code": "AIR002", "filename": filename}]


def _violation(**changes: object) -> dict[str, Any]:
    return {"code": "AIR002", "filename": "dags/dag.py", "location": {"row": 1}, "message": "no schedule"} | changes


def _finding_lines(repository: Path, violation: dict[str, Any]) -> list[int | None]:
    context = EvaluationContext(
        ruff_policy(),
        [model("from airflow import DAG\n", "dags/dag.py")],
        repository_root=repository,
        ruff_violations=[violation],
    )
    return [finding.location.start_line for finding in RuffAirEvaluator().evaluate(context)]


def test_a_violation_in_a_scanned_source_becomes_a_finding(tmp_path: Path) -> None:
    assert _finding_lines(tmp_path, _violation()) == [1]


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"code": None}, id="no_code"),
        pytest.param({"filename": None}, id="no_filename"),
        pytest.param({"filename": ""}, id="empty_filename"),
        pytest.param({"filename": "dags/other.py"}, id="file_that_was_not_scanned"),
        pytest.param({"filename": "/elsewhere/dags/dag.py"}, id="absolute_path_outside_the_repository"),
        pytest.param({"filename": "../dags/dag.py"}, id="relative_path_outside_the_repository"),
        pytest.param({"location": None}, id="no_location"),
        pytest.param({"location": {"row": 0}}, id="row_zero"),
        pytest.param({"location": {"row": "1"}}, id="row_as_text"),
        pytest.param({"location": {"row": True}}, id="row_as_a_flag"),
    ],
)
def test_a_violation_that_cannot_be_placed_is_not_a_finding(tmp_path: Path, changes: dict[str, object]) -> None:
    assert _finding_lines(tmp_path, _violation(**changes)) == []
