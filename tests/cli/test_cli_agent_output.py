"""What the agent commands print, and which services `agent run` builds."""

from pathlib import Path
from typing import Literal
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from conformdag.agent import AgentOutcome, PrClient, Verdict, Verifier
from conformdag.cli import app


def test_agent_run_reports_what_it_did_and_where_the_pull_request_is(tmp_path: Path) -> None:
    outcome = AgentOutcome(
        changed=True,
        diff="diff",
        fixed_findings=["AIR-DET-003 dags/a.py"],
        manual_findings=["AIR-DET-006 dags/a.py"],
        verdict=Verdict(verdict="approve", reason_code="no-semantic-change", confidence="high"),
        pull_request_url="https://example.invalid/pr/1",
    )

    with patch("conformdag.agent.run_agent_pipeline", return_value=outcome):
        result = CliRunner().invoke(app, ["agent", "run", "--path", str(tmp_path), "--no-verifier"])

    assert result.exit_code == 0
    assert result.stdout == ""
    assert result.stderr.splitlines() == [
        "fixed: AIR-DET-003 dags/a.py",
        "manual: AIR-DET-006 dags/a.py",
        "verifier: approve (no-semantic-change)",
        "pull request: https://example.invalid/pr/1",
    ]


def test_agent_run_says_when_there_is_nothing_to_fix(tmp_path: Path) -> None:
    with patch("conformdag.agent.run_agent_pipeline", return_value=AgentOutcome(changed=False, diff="")):
        result = CliRunner().invoke(app, ["agent", "run", "--path", str(tmp_path), "--no-verifier"])

    assert result.exit_code == 0
    assert result.stderr == "agent run: nothing to fix\n"


@pytest.mark.parametrize(
    ("verdict_kind", "incomplete", "exit_code", "lines"),
    [
        pytest.param(
            "approve",
            False,
            0,
            [
                "verifier: approve (no-semantic-change)",
                "pull request: https://example.invalid/pr/1",
            ],
            id="complete-approved",
        ),
        pytest.param(
            "approve",
            True,
            3,
            [
                "verifier: approve (no-semantic-change)",
                "pull request: https://example.invalid/pr/1",
                "agent run: the scan is incomplete; not checked: [RUFF_UNAVAILABLE]; run conformdag scan for details",
            ],
            id="incomplete-approved",
        ),
        pytest.param(
            "reject",
            False,
            1,
            ["verifier: reject (behavior-change-suspected)", "pull request blocked by verifier verdict"],
            id="complete-rejected",
        ),
        pytest.param(
            "reject",
            True,
            3,
            [
                "verifier: reject (behavior-change-suspected)",
                "pull request blocked by verifier verdict",
                "agent run: the scan is incomplete; not checked: [RUFF_UNAVAILABLE]; run conformdag scan for details",
            ],
            id="incomplete-rejected",
        ),
        pytest.param(
            "escalate",
            False,
            1,
            ["verifier: escalate (other)", "pull request blocked by verifier verdict"],
            id="complete-escalated",
        ),
        pytest.param(
            "escalate",
            True,
            3,
            [
                "verifier: escalate (other)",
                "pull request blocked by verifier verdict",
                "agent run: the scan is incomplete; not checked: [RUFF_UNAVAILABLE]; run conformdag scan for details",
            ],
            id="incomplete-escalated",
        ),
    ],
)
def test_agent_run_exit_code_prefers_incompleteness_to_a_verifier_block(
    tmp_path: Path,
    verdict_kind: Literal["approve", "reject", "escalate"],
    incomplete: bool,
    exit_code: int,
    lines: list[str],
) -> None:
    blocked = verdict_kind in {"reject", "escalate"}
    if verdict_kind == "approve":
        reason_code: Literal[
            "behavior-change-suspected", "incomplete-fix", "scope-creep", "no-semantic-change", "other"
        ] = "no-semantic-change"
    elif verdict_kind == "reject":
        reason_code = "behavior-change-suspected"
    else:
        reason_code = "other"
    outcome = AgentOutcome(
        changed=True,
        diff="diff",
        blocked=blocked,
        pull_request_url=None if blocked else "https://example.invalid/pr/1",
        verdict=Verdict(verdict=verdict_kind, reason_code=reason_code, confidence="high"),
    )
    if incomplete:
        outcome.not_checked = ["[RUFF_UNAVAILABLE]"]

    with patch("conformdag.agent.run_agent_pipeline", return_value=outcome):
        result = CliRunner().invoke(app, ["agent", "run", "--path", str(tmp_path), "--no-verifier"])

    assert result.exit_code == exit_code
    assert result.stderr.splitlines() == lines


@pytest.mark.parametrize(
    ("flags", "verifier_type", "client_type"),
    [
        pytest.param([], Verifier, type(None), id="default"),
        pytest.param(["--open-pr"], Verifier, PrClient, id="open_pr"),
        pytest.param(["--no-verifier"], type(None), type(None), id="no_verifier"),
        pytest.param(["--no-verifier", "--open-pr"], type(None), PrClient, id="open_pr_without_verifier"),
    ],
)
def test_agent_run_builds_only_the_services_it_was_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str], verifier_type: type, client_type: type
) -> None:
    monkeypatch.delenv("CONFORMDAG_AGENT_API_KEY_ENV", raising=False)
    monkeypatch.setenv("CONFORMDAG_AGENT_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("CONFORMDAG_AGENT_MODEL", "fixture-model")
    monkeypatch.setenv("CONFORMDAG_MODEL_API_KEY", "fixture-key")
    monkeypatch.setenv("CONFORMDAG_GITHUB_TOKEN", "fixture-token")
    monkeypatch.setenv("CONFORMDAG_GITHUB_REPO", "owner/name")

    with patch("conformdag.agent.run_agent_pipeline", return_value=AgentOutcome(changed=False, diff="")) as pipeline:
        result = CliRunner().invoke(app, ["agent", "run", "--path", str(tmp_path), *flags])

    assert result.exit_code == 0, result.stderr
    assert type(pipeline.call_args.kwargs["verifier"]) is verifier_type
    assert type(pipeline.call_args.kwargs["pull_requests"]) is client_type


def test_agent_run_rejects_an_unusable_base_url_before_running_the_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_url = "ftp://private:secret@verifier.invalid/v1?token=secret"
    monkeypatch.setenv("CONFORMDAG_AGENT_BASE_URL", base_url)
    monkeypatch.setenv("CONFORMDAG_AGENT_MODEL", "fixture-model")
    monkeypatch.setenv("CONFORMDAG_MODEL_API_KEY", "fixture-key")
    monkeypatch.delenv("CONFORMDAG_AGENT_API_KEY_ENV", raising=False)

    with patch("conformdag.agent.run_agent_pipeline") as pipeline:
        result = CliRunner().invoke(app, ["agent", "run", "--path", str(tmp_path)])

    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr.count("\n") == 1
    assert "CONFORMDAG_AGENT_BASE_URL" in result.stderr
    assert base_url not in result.stderr
    assert "private" not in result.stderr and "secret" not in result.stderr
    pipeline.assert_not_called()


def test_agent_run_does_not_check_the_base_url_when_verifier_is_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_url = "ftp://private:secret@verifier.invalid/v1?token=secret"
    monkeypatch.setenv("CONFORMDAG_AGENT_BASE_URL", base_url)

    with patch("conformdag.agent.run_agent_pipeline", return_value=AgentOutcome(changed=False, diff="")) as pipeline:
        result = CliRunner().invoke(app, ["agent", "run", "--path", str(tmp_path), "--no-verifier"])

    assert result.exit_code == 0
    pipeline.assert_called_once()


def test_agent_policy_review_refuses_an_unknown_format(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        app, ["agent", "policy-review", str(tmp_path / "scan.json"), "--pack-id", "pack", "--format", "yaml"]
    )

    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == "error: format must be markdown or json\n"
