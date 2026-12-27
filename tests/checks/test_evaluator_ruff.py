"""Ruff check routing and adapter tests."""

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
from ruamel.yaml import YAML
from typer.testing import CliRunner

from conformdag.analysis import SourceFile, analyze_source
from conformdag.cli import app
from conformdag.evaluator import (
    CHECK_EVALUATORS,
    EvaluationContext,
    evaluate_deterministic,
    ruff_policies_for_scan,
    ruff_rules_for_policies,
)
from conformdag.models import (
    AirflowProfile,
    EnforcementConfig,
    EnforcementType,
    FindingStatus,
    LifecycleStatus,
    RequiredTagsConfig,
    ScanReport,
)
from conformdag.policy import PolicyValidationError, load_policy_pack
from conformdag.ruff_adapter import ruff_rule_matches, run_ruff, validate_ruff_selector

from .evaluator_support import model as _model
from .evaluator_support import ruff_policy as _ruff_policy


def test_ruff_air_check_kind_is_registered() -> None:
    assert "ruff-air" in CHECK_EVALUATORS


def test_ruff_air_evaluator_maps_violations_to_findings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model("from airflow import DAG\ndag = DAG(dag_id='x')\n", "dags/dag.py")
    policy = _ruff_policy()
    context = EvaluationContext(policy, [model], repository_root=tmp_path)
    payload: list[dict[str, Any]] = [
        {
            "filename": str(tmp_path / "dags/dag.py"),
            "location": {"row": 2, "column": 7},
            "code": "AIR002",
            "message": "`dag` lacks a schedule argument",
        }
    ]

    def fake_run_ruff(_root: Path, _rules: list[str], _files: list[Path]) -> list[dict[str, Any]]:
        return payload

    monkeypatch.setattr("conformdag.checks.airflow.safety.run_ruff", fake_run_ruff)

    findings = CHECK_EVALUATORS["ruff-air"].evaluate(context)

    assert len(findings) == 1
    finding = findings[0]
    assert finding.policy_id == "AIR-TST-002"
    assert finding.status is FindingStatus.FAIL
    assert finding.location.file == Path("dags/dag.py")
    assert finding.location.start_line == 2
    assert finding.evidence is not None
    assert "AIR002" in finding.evidence.text
    assert finding.explanation is not None
    assert "AIR002" in finding.explanation


def test_ruff_air_evaluator_reports_symlinked_violation_under_scan_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dags = tmp_path / "dags"
    dags.mkdir()
    target = dags / "target.py"
    source_text = "from airflow import DAG\ndag = DAG(dag_id='x')\n"
    target.write_text(source_text, encoding="utf-8")
    link = dags / "link.py"
    link.symlink_to(target)
    source_file = SourceFile(link, "dags/link.py", source_text, "input-hash")
    model, issue = analyze_source(source_file)
    assert issue is None
    assert model is not None
    policy = _ruff_policy()
    context = EvaluationContext(policy, [model], repository_root=tmp_path)
    payload: list[dict[str, Any]] = [
        {
            "filename": "dags/link.py",
            "location": {"row": 2, "column": 7},
            "code": "AIR002",
            "message": "`DAG` or `@dag` should have an explicit `schedule` argument",
        }
    ]

    def fake_run_ruff(_root: Path, _rules: list[str], _files: list[Path]) -> list[dict[str, Any]]:
        return payload

    monkeypatch.setattr("conformdag.checks.airflow.safety.run_ruff", fake_run_ruff)

    findings = CHECK_EVALUATORS["ruff-air"].evaluate(context)

    assert len(findings) == 1
    assert findings[0].location.file == Path("dags/link.py")
    assert findings[0].location.start_line == 2


def test_ruff_air_evaluator_skips_when_binary_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    model = _model("from airflow import DAG\ndag = DAG(dag_id='x')\n")
    policy = _ruff_policy()
    context = EvaluationContext(policy, [model], repository_root=tmp_path)

    def fake_run_ruff(_root: Path, _rules: list[str], _files: list[Path]) -> None:
        return None

    monkeypatch.setattr("conformdag.checks.airflow.safety.run_ruff", fake_run_ruff)

    assert CHECK_EVALUATORS["ruff-air"].evaluate(context) == []


def test_evaluate_deterministic_runs_one_ruff_union_and_filters_by_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = _model("from airflow import DAG\ndag = DAG(dag_id='x')\n", "dags/dag.py")
    first = _ruff_policy("AIR-TST-002", ["AIR002"])
    second = _ruff_policy("AIR-TST-003", ["AIR003"])
    calls: list[tuple[Path, list[str]]] = []
    payload: list[dict[str, Any]] = [
        {
            "filename": str(tmp_path / "dags/dag.py"),
            "location": {"row": 2},
            "code": "AIR002",
            "message": "schedule is missing",
        },
        {
            "filename": str(tmp_path / "dags/dag.py"),
            "location": {"row": 2},
            "code": "AIR003",
            "message": "owner is missing",
        },
    ]

    def fake_run_ruff(root: Path, rules: list[str], _files: list[Path]) -> list[dict[str, Any]]:
        calls.append((root, rules))
        return payload

    monkeypatch.setattr("conformdag.checks.airflow.safety.run_ruff", fake_run_ruff)

    findings, evaluated, skipped = evaluate_deterministic([first, second], [model], repository_root=tmp_path)

    assert calls == [(tmp_path, ["AIR002", "AIR003"])]
    assert evaluated == ["AIR-TST-002", "AIR-TST-003"]
    assert skipped == []
    assert [(finding.policy_id, finding.explanation) for finding in findings] == [
        ("AIR-TST-002", "AIR002: schedule is missing"),
        ("AIR-TST-003", "AIR003: owner is missing"),
    ]


def test_evaluate_deterministic_reuses_supplied_ruff_violations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = _model("from airflow import DAG\ndag = DAG(dag_id='x')\n", "dags/dag.py")
    policy = _ruff_policy("AIR-TST-204", ["AIR002"])
    violations: list[dict[str, Any]] = [
        {
            "filename": str(tmp_path / "dags/dag.py"),
            "location": {"row": 2},
            "code": "AIR002",
            "message": "schedule is missing",
        }
    ]

    def unexpected_ruff(*_args: object, **_kwargs: object) -> None:
        pytest.fail("supplied Ruff violations must be reused without invoking Ruff")

    monkeypatch.setattr("conformdag.checks.airflow.safety.ruff_rules_for_policies", unexpected_ruff)
    monkeypatch.setattr("conformdag.checks.airflow.safety.run_ruff", unexpected_ruff)

    findings, evaluated, skipped = evaluate_deterministic(
        [policy],
        [model],
        repository_root=tmp_path,
        ruff_violations=violations,
    )

    assert evaluated == ["AIR-TST-204"]
    assert skipped == []
    assert len(findings) == 1
    assert findings[0].policy_id == "AIR-TST-204"
    shifted_model = _model("# harmless header\nfrom airflow import DAG\ndag = DAG(dag_id='x')\n", "dags/dag.py")
    shifted_findings, shifted_evaluated, shifted_skipped = evaluate_deterministic(
        [policy],
        [shifted_model],
        repository_root=tmp_path,
        ruff_violations=[
            {
                "filename": str(tmp_path / "dags/dag.py"),
                "location": {"row": 3},
                "code": "AIR002",
                "message": "schedule is missing",
            }
        ],
    )
    assert shifted_evaluated == evaluated
    assert shifted_skipped == skipped
    assert shifted_findings[0].fingerprint == findings[0].fingerprint


def test_ruff_preflight_uses_resolved_kind_and_preserves_policy_and_selector_order() -> None:
    legacy_tags = _ruff_policy("AIR-DET-012").model_copy(
        update={
            "enforcement": EnforcementConfig(
                type=EnforcementType.DETERMINISTIC,
                deterministic_checks=["tags"],
                blocking=True,
            ),
            "configuration": RequiredTagsConfig(required_keys=["domain"]),
        }
    )
    explicit_ruff = _ruff_policy("AIR-TST-200", ["AIR002", "AIR001", "AIR002"]).model_copy(
        update={"airflow_profiles": [AirflowProfile.AIRFLOW_3_3_0]}
    )
    legacy_ruff = _ruff_policy("AIR-DET-012", ["AIR003", "AIR001"]).model_copy(
        update={"enforcement": EnforcementConfig(type=EnforcementType.DETERMINISTIC, deterministic_checks=[])}
    )
    non_ruff_wins = _ruff_policy("AIR-TST-201").model_copy(
        update={
            "enforcement": EnforcementConfig(
                type=EnforcementType.DETERMINISTIC,
                deterministic_checks=["tags", "ruff-air"],
                blocking=True,
            )
        }
    )
    profile_mismatch = _ruff_policy("AIR-TST-204").model_copy(
        update={"airflow_profiles": [cast(AirflowProfile, "synthetic-nonmatching-profile")]}
    )
    inactive = _ruff_policy("AIR-TST-202").model_copy(update={"status": LifecycleStatus.DEPRECATED})
    semantic_only = _ruff_policy("AIR-TST-203").model_copy(
        update={"enforcement": EnforcementConfig(type=EnforcementType.SEMANTIC, deterministic_checks=["ruff-air"])}
    )
    policies = [legacy_tags, explicit_ruff, non_ruff_wins, profile_mismatch, inactive, legacy_ruff, semantic_only]

    selected = ruff_policies_for_scan(policies, AirflowProfile.AIRFLOW_3_3_0)

    assert selected == [explicit_ruff, legacy_ruff]
    assert profile_mismatch not in selected
    assert ruff_rules_for_policies(policies, AirflowProfile.AIRFLOW_3_3_0) == [
        "AIR001",
        "AIR002",
        "AIR003",
    ]


def test_pack_rejects_mixed_tags_and_ruff_checks_with_configuration_diagnostic(tmp_path: Path) -> None:
    standards = tmp_path / "standards.md"
    standards.write_text("# Standards\nRuff\n", encoding="utf-8")
    content_hash = hashlib.sha256(standards.read_bytes()).hexdigest()
    pack_path = tmp_path / "pack.json"
    pack_path.write_text(
        json.dumps(
            {
                "schema_version": "1",
                "id": "mixed-checks",
                "version": "1",
                "policies": [
                    {
                        "id": "AIR-TST-MIXED",
                        "title": "Mixed check policy",
                        "version": "1.0.0",
                        "status": "ACTIVE",
                        "severity": "medium",
                        "ownership": {"owner": "platform"},
                        "source": {
                            "document": "standards.md",
                            "section": "Ruff",
                            "content_hash": content_hash,
                        },
                        "invariant": "Ruff findings are reported.",
                        "safe_path": "Resolve the check mismatch.",
                        "enforcement": {
                            "type": "deterministic",
                            "deterministic_checks": ["tags", "ruff-air"],
                            "blocking": True,
                        },
                        "configuration": {"kind": "ruff-air", "rules": ["AIR002"]},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(PolicyValidationError) as exc_info:
        load_policy_pack(pack_path, tmp_path)

    assert exc_info.value.issues == [
        "AIR-TST-MIXED: deterministic check 'tags' requires configuration kind 'required-tags', got 'ruff-air', "
        "set deterministic_checks: [ruff-air]"
    ]


def test_run_ruff_disables_source_fixes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.ruff_adapter import run_ruff

    source = tmp_path / "dag.py"
    source.write_text("from airflow import DAG\n", encoding="utf-8")
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(arguments: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((arguments, kwargs))
        return subprocess.CompletedProcess(arguments, 1, stdout="[]", stderr="")

    monkeypatch.setattr("conformdag.ruff_adapter.ruff_binary", lambda: "/usr/bin/ruff")
    monkeypatch.setattr("conformdag.ruff_adapter.subprocess.run", fake_run)

    assert run_ruff(tmp_path, ["AIR002"], [source]) == []
    assert len(calls) == 1
    arguments, kwargs = calls[0]
    assert "--no-fix" in arguments
    assert "--isolated" in arguments
    assert "--no-respect-gitignore" in arguments
    assert "--no-cache" in arguments
    assert arguments[arguments.index("--select") + 1] == "AIR002,E902"
    assert arguments[-1] == str(source)
    assert kwargs["check"] is False


def test_run_ruff_reports_internal_symlink_sources_under_scan_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conformdag.ruff_adapter import run_ruff

    legacy = tmp_path / "legacy"
    legacy.mkdir()
    target = legacy / "target.py"
    target.write_text("from airflow import DAG\ndag = DAG(dag_id='x')\n", encoding="utf-8")
    dags = tmp_path / "dags"
    dags.mkdir()
    link = dags / "link.py"
    link.symlink_to(target)
    payload = json.dumps(
        [
            {
                "filename": str(target.resolve()),
                "location": {"row": 2, "column": 7},
                "code": "AIR002",
                "message": "`DAG` or `@dag` should have an explicit `schedule` argument",
            }
        ]
    )

    def fake_run(arguments: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 1, stdout=payload, stderr="")

    monkeypatch.setattr("conformdag.ruff_adapter.ruff_binary", lambda: "/usr/bin/ruff")
    monkeypatch.setattr("conformdag.ruff_adapter.subprocess.run", fake_run)

    violations = run_ruff(tmp_path, ["AIR002"], [link])

    assert violations is not None
    assert [item["filename"] for item in violations] == ["dags/link.py"]


def test_run_ruff_deduplicates_real_paths_and_keeps_the_first_scan_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conformdag.ruff_adapter import run_ruff

    target = tmp_path / "legacy/target.py"
    target.parent.mkdir()
    target.write_text("from airflow import DAG\n", encoding="utf-8")
    link = tmp_path / "dags/link.py"
    link.parent.mkdir()
    link.symlink_to(target)
    captured: list[list[str]] = []
    payload = json.dumps(
        [
            {
                "filename": str(target.resolve()),
                "location": {"row": 1, "column": 1},
                "code": "AIR002",
                "message": "missing schedule",
            }
        ]
    )

    def fake_run(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.append(arguments)
        return subprocess.CompletedProcess(arguments, 1, stdout=payload, stderr="")

    monkeypatch.setattr("conformdag.ruff_adapter.ruff_binary", lambda: "/usr/bin/ruff")
    monkeypatch.setattr("conformdag.ruff_adapter.subprocess.run", fake_run)

    violations = run_ruff(tmp_path, ["AIR002"], [link, target])

    assert violations is not None
    assert [item["filename"] for item in violations] == ["dags/link.py"]
    assert len(captured) == 1
    assert captured[0][-1] == str(target.resolve())


def test_run_ruff_rejects_source_paths_outside_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("conformdag.ruff_adapter.ruff_binary", lambda: "/usr/bin/ruff")

    assert run_ruff(tmp_path, ["AIR002"], [tmp_path.parent / "outside.py"]) is None


def test_run_ruff_does_not_scan_repository_when_no_sources_are_selected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    def fake_run(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, stdout="[]", stderr="")

    monkeypatch.setattr("conformdag.ruff_adapter.ruff_binary", lambda: "/usr/bin/ruff")
    monkeypatch.setattr("conformdag.ruff_adapter.subprocess.run", fake_run)

    assert run_ruff(tmp_path, ["AIR002"], []) == []
    assert calls == []


def test_ruff_selector_supports_exact_family_and_bounded_prefix_matching() -> None:
    assert ruff_rule_matches("AIR002", "AIR002")
    assert not ruff_rule_matches("AIR003", "AIR002")
    assert ruff_rule_matches("AIR002", "AIR")
    assert ruff_rule_matches("AIR002", "AIR0")
    assert not ruff_rule_matches("AIRFLOW002", "AIR")
    assert not ruff_rule_matches("A002", "AIR")


@pytest.mark.parametrize("selector", ["", "AIR*", "AIR-002", "2AIR", "AIR 002"])
def test_ruff_selector_rejects_invalid_values(selector: str) -> None:
    with pytest.raises(ValueError, match="invalid Ruff selector"):
        validate_ruff_selector(selector)


def test_run_ruff_returns_none_on_invocation_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.ruff_adapter import run_ruff

    source = tmp_path / "dag.py"
    source.write_text("from airflow import DAG\n", encoding="utf-8")

    def fake_run(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 2, stdout="", stderr="ruff failed")

    monkeypatch.setattr("conformdag.ruff_adapter.ruff_binary", lambda: "/usr/bin/ruff")
    monkeypatch.setattr("conformdag.ruff_adapter.subprocess.run", fake_run)

    assert run_ruff(tmp_path, ["AIR002"], [source]) is None


def test_run_ruff_rejects_empty_json_on_violation_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.ruff_adapter import run_ruff

    source = tmp_path / "dag.py"
    source.write_text("from airflow import DAG\n", encoding="utf-8")

    def fake_run(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 1, stdout="", stderr="")

    monkeypatch.setattr("conformdag.ruff_adapter.ruff_binary", lambda: "/usr/bin/ruff")
    monkeypatch.setattr("conformdag.ruff_adapter.subprocess.run", fake_run)

    assert run_ruff(tmp_path, ["AIR002"], [source]) is None


DAG_SOURCE = b"from airflow import DAG\ndag = DAG(dag_id='x')\n"
LATIN_1_SOURCE = b"# coding: latin-1\nfrom airflow import DAG\n# caf\xe9\ndag = DAG(dag_id='x')\n"


def _ruff_project(root: Path, policies: dict[str, list[str]], sources: dict[str, bytes]) -> Path:
    for directory in ("dags", "standards"):
        (root / directory).mkdir(parents=True)
    document = root / "standards/dags.md"
    document.write_bytes(b"# Standards\n\n## Ruff\n")
    source = {
        "document": "standards/dags.md",
        "section": "Ruff",
        "version": "1",
        "content_hash": hashlib.sha256(document.read_bytes()).hexdigest(),
    }
    pack = [
        {
            "id": policy_id,
            "title": policy_id,
            "version": "1.0.0",
            "status": "ACTIVE",
            "severity": "medium",
            "airflow_profiles": ["3.3.0"],
            "ownership": {"owner": "platform"},
            "source": source,
            "invariant": "Ruff violations are reported.",
            "safe_path": "Review the violation.",
            "enforcement": {"type": "deterministic", "deterministic_checks": ["ruff-air"], "blocking": True},
            "configuration": {"kind": "ruff-air", "rules": rules},
        }
        for policy_id, rules in policies.items()
    ]
    with (root / "pack.yaml").open("w", encoding="utf-8") as stream:
        YAML(typ="safe").dump(  # pyright: ignore[reportUnknownMemberType]
            {"schema_version": "1", "id": "ruff", "version": "1.0.0", "policies": pack}, stream
        )
    (root / "conformdag.yaml").write_text(
        'config_version: "1"\nruntime:\n  airflow_version: "3.3.0"\n', encoding="utf-8"
    )
    for name, data in sources.items():
        (root / "dags" / name).write_bytes(data)
    return root


def _cli_scan(root: Path) -> tuple[int, ScanReport]:
    result = CliRunner().invoke(app, ["scan", "--path", str(root), "--policy-pack", str(root / "pack.yaml")])
    return result.exit_code, ScanReport.model_validate_json(result.stdout)


def _ruff_results(report: ScanReport) -> set[tuple[str, str, str]]:
    """(policy, file, Ruff code) of every finding."""
    return {
        (finding.policy_id, str(finding.location.file), str(finding.explanation).split(":")[0])
        for finding in report.findings
    }


AIR_CODES = ("AIR002", "AIR311")


def _air(policy: str, file: str) -> set[tuple[str, str, str]]:
    return {(policy, file, code) for code in AIR_CODES}


def test_cli_scan_is_incomplete_when_ruff_cannot_read_a_file(tmp_path: Path) -> None:
    sources = {"latin.py": LATIN_1_SOURCE, "latin_too.py": LATIN_1_SOURCE, "plain.py": DAG_SOURCE}
    root = _ruff_project(tmp_path, {"ORG-AIR": ["AIR"]}, sources)

    code, report = _cli_scan(root)

    assert (code, report.complete) == (3, False)
    assert [(issue.code, issue.phase, issue.fatal) for issue in report.issues] == [
        ("RUFF_UNAVAILABLE", "deterministic", True)
    ]
    assert report.issues[0].message == (
        "ruff cannot read dags/latin.py, dags/latin_too.py (stream did not contain valid UTF-8); "
        "the ruff-air check was skipped"
    )
    assert report.findings == []


def test_cli_scan_says_what_ruff_said_about_a_rule_it_does_not_know(tmp_path: Path) -> None:
    root = _ruff_project(tmp_path, {"ORG-AIR": ["ZZZ999"]}, {"plain.py": DAG_SOURCE})

    code, report = _cli_scan(root)

    assert (code, report.complete) == (3, False)
    assert [(issue.code, issue.phase, issue.fatal) for issue in report.issues] == [
        ("RUFF_UNAVAILABLE", "deterministic", True)
    ]
    message = report.issues[0].message
    assert message.startswith("ruff invocation failed (exit status 2: ")
    assert "ZZZ999" in message  # Ruff's wording differs between versions
    assert message.endswith("); the ruff-air check was skipped")


def test_cli_scan_of_utf_8_files_reports_only_the_selected_rules(tmp_path: Path) -> None:
    sources = {
        "plain.py": DAG_SOURCE,
        "bom.py": b"\xef\xbb\xbf" + DAG_SOURCE,
        "crlf.py": DAG_SOURCE.replace(b"\n", b"\r\n"),
        "cookie.py": b"# coding: latin-1\n" + DAG_SOURCE,
    }
    root = _ruff_project(tmp_path, {"ORG-AIR": ["AIR"]}, sources)

    code, report = _cli_scan(root)

    assert (code, report.complete, report.issues) == (1, True, [])
    assert _ruff_results(report) == {item for name in sources for item in _air("ORG-AIR", f"dags/{name}")}


@pytest.mark.parametrize("selector", ["E902", "E9", "E"])
def test_a_policy_that_selects_e902_gets_the_unread_file_as_a_finding(tmp_path: Path, selector: str) -> None:
    sources = {"latin.py": LATIN_1_SOURCE, "plain.py": DAG_SOURCE}
    root = _ruff_project(tmp_path, {"ORG-AIR": ["AIR"], "ORG-IO": [selector]}, sources)

    code, report = _cli_scan(root)

    assert (code, report.complete, report.issues) == (1, True, [])
    assert _ruff_results(report) == {("ORG-IO", "dags/latin.py", "E902"), *_air("ORG-AIR", "dags/plain.py")}
