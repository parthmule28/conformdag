"""What the policy commands print, and how they refuse input they cannot use."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conformdag.cli import app
from conformdag.policy import load_policy_pack

SECTIONS = ["outcomes", "exit-codes", "runtime", "reports"]


def test_list_policies_prints_one_row_per_policy() -> None:
    pack = load_policy_pack(Path("policies/pack.yaml"), Path.cwd())

    result = CliRunner().invoke(app, ["list-policies", "--path", "policies/pack.yaml"])

    assert result.exit_code == 0
    for policy in pack.policies:
        [row] = [line for line in result.stdout.splitlines() if policy.id in line]
        cells = {policy.version, policy.status.value, policy.severity.value, policy.enforcement.type.value}
        assert cells <= set(row.split())


def test_policy_reference_covers_every_topic_by_default() -> None:
    text = CliRunner().invoke(app, ["policy", "reference"])
    machine = CliRunner().invoke(app, ["policy", "reference", "--format", "json"])

    assert text.exit_code == machine.exit_code == 0
    assert [line for line in text.stdout.splitlines() if line.lower() in SECTIONS] == [s.title() for s in SECTIONS]
    assert sorted(json.loads(machine.stdout)) == sorted(SECTIONS)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        pytest.param(
            ["bogus"],
            "reference topic must be one of: all, outcomes, exit-codes, runtime, reports",
            id="unknown_topic",
        ),
        pytest.param(["--format", "yaml"], "format must be one of: terminal, json", id="unknown_format"),
    ],
)
def test_policy_reference_names_the_accepted_values(arguments: list[str], message: str) -> None:
    result = CliRunner().invoke(app, ["policy", "reference", *arguments])

    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == f"error: {message}\n"


@pytest.mark.parametrize(
    ("command", "written", "message"),
    [
        pytest.param(["hash"], None, "cannot read document", id="hash_of_a_missing_file"),
        pytest.param(["new", "AIR-TST-001"], None, "cannot read document", id="scaffold_from_a_missing_file"),
        pytest.param(["new", "AIR-TST-001"], "\n\n", "non-empty section", id="scaffold_from_a_blank_file"),
    ],
)
def test_an_unusable_standards_document_prints_nothing(
    tmp_path: Path, command: list[str], written: str | None, message: str
) -> None:
    document = tmp_path / "standards.md"
    if written is not None:
        document.write_text(written, encoding="utf-8")
    target = [str(document)] if command == ["hash"] else ["--kind", "retry-bounds", "--document", str(document)]

    result = CliRunner().invoke(app, ["policy", *command, *target])

    assert result.exit_code == 2
    assert result.stdout == ""
    assert message in result.stderr
