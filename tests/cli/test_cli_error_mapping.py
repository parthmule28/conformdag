"""CLI commands turn each error type into its exit code and output channel."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn, cast

import pytest
from sqlalchemy.exc import SQLAlchemyError
from typer.testing import CliRunner

from conformdag.agent import VerdictError
from conformdag.agent.pr import PrError
from conformdag.application import ScanInputError
from conformdag.benchmark import BenchmarkValidationError
from conformdag.cli import app
from conformdag.packpull import PackPullError
from conformdag.platform.persistence.migrations import PlatformError
from conformdag.policy import PolicyValidationError
from conformdag.runtime import RuntimePhaseError
from conformdag.semantic import SemanticProviderError

# The second message suggests the other exit codes.
_MESSAGES = ("plain", "policy failure; scan incomplete; exit 1")

# command, operation that raises, error types the command reports as invalid input
_COMMANDS: list[tuple[list[str], str, tuple[type[Exception], ...]]] = [
    (
        ["scan"],
        "conformdag.cli.scan.execute_scan",
        (ScanInputError, PolicyValidationError, RuntimePhaseError, ValueError),
    ),
    (["validate-policies"], "conformdag.cli.policy.select_policy_pack", (PolicyValidationError,)),
    (["list-policies"], "conformdag.cli.policy.select_policy_pack", (PolicyValidationError,)),
    (["policy", "show", "AIR-DET-001"], "conformdag.cli.policy.select_policy_pack", (PolicyValidationError,)),
    (["fix"], "conformdag.cli.fix.run_fix", (PolicyValidationError, ValueError, OSError)),
    (
        ["benchmark"],
        "conformdag.cli.benchmark.run_deterministic_benchmark",
        (BenchmarkValidationError, ValueError, OSError),
    ),
    (
        ["pack", "pull", "https://example.invalid/pack.git"],
        "conformdag.packpull.pull_pack",
        (PackPullError, PolicyValidationError, OSError),
    ),
    (
        ["agent", "run", "--no-verifier"],
        "conformdag.agent.run_agent_pipeline",
        (PolicyValidationError, ValueError, OSError, RuntimeError, PrError, VerdictError),
    ),
    (["agent", "policy-review", "report.json"], "conformdag.agent.load_reports", (OSError, ValueError)),
    (
        ["baseline", "set", "scan1"],
        "conformdag.platform.app.load_settings",
        (OSError, RuntimeError, SQLAlchemyError, ValueError, PlatformError),
    ),
]


def _raiser(error: Exception) -> Callable[..., NoReturn]:
    def fail(*_args: object, **_kwargs: object) -> NoReturn:
        raise error

    return fail


def _error(error_type: type[Exception], message: str) -> Exception:
    if error_type in (PolicyValidationError, BenchmarkValidationError):
        return cast("Callable[[list[str]], Exception]", error_type)([message])
    return error_type(message)


@pytest.mark.parametrize(
    ("argv", "operation", "error_type"),
    [
        pytest.param(argv, operation, error_type, id=f"{'-'.join(argv[:2])}-{error_type.__name__}")
        for argv, operation, error_types in _COMMANDS
        for error_type in error_types
    ],
)
def test_each_error_type_is_reported_as_invalid_input_on_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    operation: str,
    error_type: type[Exception],
) -> None:
    monkeypatch.chdir(tmp_path)

    for message in _MESSAGES:
        monkeypatch.setattr(operation, _raiser(_error(error_type, message)))
        result = CliRunner().invoke(app, argv)

        assert (result.exit_code, result.stdout, result.stderr) == (2, "", f"error: {message}\n")


def _fatal_issues(stdout: str) -> list[tuple[str, str]]:
    report = cast("dict[str, Any]", json.loads(stdout))
    return [(issue["code"], issue["message"]) for issue in report["issues"] if issue["fatal"]]


@pytest.mark.parametrize("message", _MESSAGES)
def test_runtime_execution_failure_is_an_incomplete_scan_on_stdout(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    root = build_repository(tmp_path / "repo")
    monkeypatch.setattr("conformdag.cli.scan.execute_runtime", _raiser(RuntimePhaseError(message)))

    result = CliRunner().invoke(app, ["scan", "--path", str(root), "--runtime", "3.3.0"])

    assert result.exit_code == 3, result.stderr
    assert _fatal_issues(result.stdout) == [("RUNTIME_EXECUTION_ERROR", message)]
    assert result.stderr.startswith(f"fatal: [RUNTIME_EXECUTION_ERROR] {message}\nscan incomplete: ")


class _UnavailableProvider:
    message = ""

    def __init__(self, base_url: str, *_args: object, **_kwargs: object) -> None:
        self.base_url = base_url

    def evaluate_many(self, *_args: object, **_kwargs: object) -> NoReturn:
        raise SemanticProviderError(self.message)


@pytest.mark.parametrize("message", _MESSAGES)
def test_semantic_provider_failure_is_an_incomplete_scan_on_stdout(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    root = build_repository(tmp_path / "repo")
    monkeypatch.setenv("CONFORMDAG_MODEL_API_KEY", "synthetic-key")
    monkeypatch.setattr(_UnavailableProvider, "message", message)
    monkeypatch.setattr("conformdag.cli.scan.OpenAICompatibleProvider", _UnavailableProvider)

    result = CliRunner().invoke(
        app,
        ["scan", "--path", str(root), "--semantic", "--semantic-model", "m"]
        + ["--semantic-base-url", "https://provider.invalid/v1"],
    )

    assert result.exit_code == 3, result.stderr
    assert _fatal_issues(result.stdout) == [("SEMANTIC_PROVIDER_ERROR", message)]
    assert result.stderr.startswith(f"fatal: [SEMANTIC_PROVIDER_ERROR] {message}\nscan incomplete: ")
