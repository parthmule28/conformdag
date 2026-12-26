"""A Ruff run that fails yields no result, and a violation that cannot be placed yields no finding."""

import subprocess
from pathlib import Path
from typing import Any

import pytest

from conformdag.checks.airflow.safety import RuffAirEvaluator
from conformdag.checks.common import EvaluationContext
from conformdag.ruff_adapter import run_ruff

from .evaluator_support import model, ruff_policy


def _source(repository: Path) -> Path:
    source = repository / "dags/dag.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("from airflow import DAG\n", encoding="utf-8")
    return source


def _fake_ruff(monkeypatch: pytest.MonkeyPatch, outcome: str | BaseException) -> None:
    def fake_run(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if isinstance(outcome, BaseException):
            raise outcome
        return subprocess.CompletedProcess(arguments, 1, stdout=outcome, stderr="")

    monkeypatch.setattr("conformdag.ruff_adapter.ruff_binary", lambda: "/usr/bin/ruff")
    monkeypatch.setattr("conformdag.ruff_adapter.subprocess.run", fake_run)


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(subprocess.TimeoutExpired("ruff", 120), id="timed_out"),
        pytest.param(PermissionError(13, "Permission denied"), id="could_not_start"),
        pytest.param("{}", id="output_is_not_a_list"),
        pytest.param('["AIR002"]', id="output_entries_are_not_objects"),
    ],
)
def test_a_failed_ruff_run_has_no_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str | BaseException
) -> None:
    _fake_ruff(monkeypatch, outcome)

    assert run_ruff(tmp_path, ["AIR002"], [_source(tmp_path)]) is None


def test_no_ruff_binary_is_no_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("conformdag.ruff_adapter.ruff_binary", lambda: None)

    assert run_ruff(tmp_path, ["AIR002"], [_source(tmp_path)]) is None


def test_a_ruff_invocation_error_is_not_a_clean_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def failed(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 2, stdout="[]", stderr="Ruff could not run the check")

    monkeypatch.setattr("conformdag.ruff_adapter.ruff_binary", lambda: "/usr/bin/ruff")
    monkeypatch.setattr("conformdag.ruff_adapter.subprocess.run", failed)

    assert run_ruff(tmp_path, ["AIR002"], [_source(tmp_path)]) is None


def test_a_source_that_is_not_a_file_is_no_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_ruff(monkeypatch, "[]")

    assert run_ruff(tmp_path, ["AIR002"], [tmp_path]) is None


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
