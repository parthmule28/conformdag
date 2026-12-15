"""CLI policy and pack command tests."""

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import pytest
from ruamel.yaml import YAML
from typer.testing import CliRunner

from conformdag.cli import app


def test_policy_hash_prints_sha256_of_document(tmp_path: Path) -> None:
    document = tmp_path / "standards.md"
    document.write_text("hello\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["policy", "hash", str(document)])

    assert result.exit_code == 0
    assert result.stdout.strip() == hashlib.sha256(b"hello\n").hexdigest()


def test_policy_new_rejects_unknown_kind() -> None:
    result = CliRunner().invoke(app, ["policy", "new", "AIR-TST-999", "--kind", "nope"])

    assert result.exit_code != 0
    assert "unknown check kind" in result.stderr


@pytest.mark.parametrize("kind", ["idempotence", "orchestration-boundary", "approved-abstractions"])
def test_policy_new_rejects_non_executable_catalogue_kind(kind: str) -> None:
    result = CliRunner().invoke(app, ["policy", "new", "AIR-TST-999", "--kind", kind])

    assert result.exit_code != 0
    assert "unknown check kind" in result.stderr


def test_policy_configuration_delegates_to_catalogue(monkeypatch: pytest.MonkeyPatch) -> None:
    import conformdag.cli.policy as cli_policy

    expected = {"kind": "required-owner", "allowed_values": ["catalogue"]}
    calls: list[str] = []

    def fake_check_spec(kind: str) -> SimpleNamespace:
        calls.append(kind)
        assert kind == "effective-owner"
        return SimpleNamespace(evaluator=object(), scaffold_factory=lambda: expected.copy())

    monkeypatch.setattr(cli_policy, "check_spec", fake_check_spec)
    policy_configuration = cast(Callable[[str], dict[str, object]], cli_policy.__dict__["_policy_configuration"])

    assert policy_configuration("effective-owner") == expected
    assert calls == ["effective-owner"]


def test_policy_new_scaffolds_valid_policy_for_every_registered_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conformdag.evaluator import CHECK_EVALUATORS
    from conformdag.models import Policy, PolicyPack
    from conformdag.policy import validate_policy_provenance

    document = tmp_path / "standards" / "dag-authoring.md"
    document.parent.mkdir()
    document.write_text(
        "# DAG Authoring Standards\n\n## Execution safety\n\nUse safe defaults.\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    for index, kind in enumerate(CHECK_EVALUATORS):
        result = CliRunner().invoke(app, ["policy", "new", f"AIR-TST-{index:03d}", "--kind", kind])

        assert result.exit_code == 0, result.stderr
        block = YAML(typ="safe").load(result.stdout)  # pyright: ignore[reportUnknownMemberType]
        policy = Policy.model_validate(block)
        pack = PolicyPack(schema_version="1", id="test", version="1", policies=[policy])
        assert (
            validate_policy_provenance(
                pack,
                pack_path=tmp_path / "policies" / "pack.yaml",
                repository_root=tmp_path,
            )
            == []
        )
        if kind == "ruff-air":
            assert block["configuration"]["rules"] == ["AIR001", "AIR002", "AIR301", "AIR302", "AIR311", "AIR312"]


def test_validate_policies_accepts_bundled_community_alias() -> None:
    result = CliRunner().invoke(app, ["validate-policies", "--path", "community"])

    assert result.exit_code == 0
    assert "valid policy pack: conformdag-community" in result.stdout


def test_validate_policies_rejects_unknown_gate_policy_references(tmp_path: Path) -> None:
    (tmp_path / "policies").mkdir()
    (tmp_path / "standards").mkdir()
    (tmp_path / "standards/dag-authoring.md").write_text("# DAG Authoring Standards\n", encoding="utf-8")
    (tmp_path / "policies/pack.yaml").write_text(
        "schema_version: '1'\n"
        "id: x\n"
        "version: '1'\n"
        "policies: []\n"
        "quality_gates:\n"
        "  - id: default\n"
        "    rules:\n"
        "      - type: always-block\n"
        "        policy_ids: [AIR-DET-999]\n",
        encoding="utf-8",
    )
    (tmp_path / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")

    result = CliRunner().invoke(app, ["validate-policies", "--path", str(tmp_path / "policies" / "pack.yaml")])

    assert result.exit_code != 0
    assert "AIR-DET-999" in result.stderr


def test_validate_policies_fails_closed_on_unknown_check(tmp_path: Path) -> None:
    (tmp_path / "policies").mkdir()
    (tmp_path / "standards").mkdir()
    content = "# DAG Authoring Standards\n\n## Ownership and metadata\n"
    (tmp_path / "standards/dag-authoring.md").write_text(content, encoding="utf-8")
    content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    (tmp_path / "policies/pack.yaml").write_text(
        "schema_version: '1'\n"
        "id: x\n"
        "version: '1'\n"
        "policies:\n"
        "  - id: AIR-TST-901\n"
        "    title: Owner policy\n"
        "    version: '1.0.0'\n"
        "    status: ACTIVE\n"
        "    severity: high\n"
        "    airflow_profiles: ['3.3.0']\n"
        "    ownership: {owner: platform}\n"
        "    source:\n"
        "      document: standards/dag-authoring.md\n"
        "      section: Ownership and metadata\n"
        f"      content_hash: '{content_hash}'\n"
        "    invariant: Every DAG declares an owner.\n"
        "    safe_path: An owner is present.\n"
        "    enforcement: {type: deterministic, deterministic_checks: [missing-check]}\n"
        "    configuration: {kind: required-owner, allowed_values: [platform]}\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(app, ["validate-policies", "--path", str(tmp_path / "policies" / "pack.yaml")])

    assert result.exit_code == 2
    assert "unknown deterministic check" in result.stderr


def test_policy_show_is_human_readable() -> None:
    result = CliRunner().invoke(
        app,
        ["policy", "show", "AIR-DET-001", "--path", "policies/pack.yaml"],
    )

    assert result.exit_code == 0
    assert "ID: AIR-DET-001" in result.stdout
    assert "Enforcement: deterministic" in result.stdout


def test_policy_review_contains_contract_and_provenance() -> None:
    result = CliRunner().invoke(
        app,
        ["policy", "review", "AIR-DET-001", "--path", "policies/pack.yaml"],
    )

    assert result.exit_code == 0
    assert "Policy review: AIR-DET-001" in result.stdout
    assert "Invariant:" in result.stdout
    assert "content hash:" in result.stdout
    assert "Enforcement configuration:" in result.stdout


def test_policy_explain_is_machine_readable_json() -> None:
    result = CliRunner().invoke(
        app,
        ["policy", "explain", "AIR-DET-001", "--path", "policies/pack.yaml"],
    )

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["id"] == "AIR-DET-001"
    assert result.stderr == ""
    alias = CliRunner().invoke(app, ["explain", "AIR-DET-001", "--path", "policies/pack.yaml"])
    assert alias.exit_code == 0
    assert alias.stdout_bytes == result.stdout_bytes
    assert alias.stderr == ""


def test_legacy_explain_matches_policy_explain_bytes(tmp_path: Path) -> None:
    cases = (
        ("AIR-DET-001", Path("policies/pack.yaml"), 0),
        ("AIR-TST-MISSING", Path("policies/pack.yaml"), 2),
        ("AIR-DET-001", tmp_path / "missing-pack.yaml", 2),
    )

    for policy_id, pack_path, expected_exit_code in cases:
        path_argument = pack_path.as_posix()
        legacy = CliRunner().invoke(app, ["explain", policy_id, "--path", path_argument])
        canonical = CliRunner().invoke(app, ["policy", "explain", policy_id, "--path", path_argument])

        assert legacy.exit_code == canonical.exit_code == expected_exit_code
        assert legacy.stdout_bytes == canonical.stdout_bytes
        assert legacy.stderr_bytes == canonical.stderr_bytes


def test_policy_reference_describes_outcomes_and_supports_json() -> None:
    result = CliRunner().invoke(app, ["policy", "reference", "outcomes"])

    assert result.exit_code == 0
    assert "Outcomes" in result.stdout
    assert "NEEDS_REVIEW" in result.stdout
    assert result.stderr == ""

    machine = CliRunner().invoke(
        app,
        ["policy", "reference", "runtime", "--format", "json"],
    )

    assert machine.exit_code == 0
    assert json.loads(machine.stdout)["runtime"][0]["key"] == "manifest"
    assert machine.stderr == ""
    assert machine.stdout == json.dumps(json.loads(machine.stdout), indent=2, sort_keys=True) + "\n"


def test_pack_pull_routes_success_and_failure(tmp_path: Path) -> None:
    from conformdag.packpull import PackPullError, PulledPack

    source = "https://example.invalid/pack"
    path = tmp_path / "demo"
    pulled = PulledPack("demo", path, source, "fixture-ref")
    args = ["pack", "pull", source, "--name", "demo", "--cache-root", str(tmp_path)]
    with patch("conformdag.packpull.pull_pack", return_value=pulled) as pull:
        result = CliRunner().invoke(app, args)
    pull.assert_called_once_with(source, cache_root=tmp_path, name="demo")
    assert result.exit_code == 0
    assert result.stdout == (
        f"pulled demo at fixture-ref -> {path}\n"
        "re-pull to update; committing and tagging the pack stays a git operation\n"
    )
    assert result.stderr == ""

    with patch("conformdag.packpull.pull_pack", side_effect=PackPullError("fixture pack rejected")):
        failure = CliRunner().invoke(app, args)
    assert failure.exit_code == 2
    assert failure.stdout == ""
    assert failure.stderr == "error: fixture pack rejected\n"
