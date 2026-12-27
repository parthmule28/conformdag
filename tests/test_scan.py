"""End-to-end tests for the source-only scan path."""

import hashlib
from collections.abc import Iterable, Sequence
from pathlib import Path
from shutil import copyfile, which
from typing import Any, cast

import pytest
from ruamel.yaml import YAML

from conformdag.analysis import SourceFile, analyze_source
from conformdag.benchmark.roundtrip import RoundtripResult, run_fix_roundtrip
from conformdag.evaluator import evaluate_deterministic
from conformdag.fixing import run_fix
from conformdag.gates import evaluate_gate
from conformdag.models import (
    AirflowProfile,
    Confidence,
    FindingStatus,
    Policy,
    QualityGate,
    ScanReport,
    SemanticRequest,
    SemanticResponse,
)
from conformdag.policy import load_policy_pack, policy_contract_hash
from conformdag.ruff_adapter import RuffError
from conformdag.scan import scan_repository


def _write_yaml(path: Path, payload: dict[str, Any]) -> None:
    yaml = YAML(typ="safe")
    with path.open("w", encoding="utf-8") as stream:
        yaml.dump(payload, stream)  # pyright: ignore[reportUnknownMemberType]


def _ruff_repository(root: Path, policy_specs: list[tuple[str, list[str]]]) -> Path:
    (root / "dags").mkdir()
    (root / "standards").mkdir()
    document = root / "standards/dag-authoring.md"
    document.write_text("# DAG Authoring Standards\n\n## Ownership and metadata\n", encoding="utf-8")
    content_hash = hashlib.sha256(document.read_bytes()).hexdigest()
    policies = [
        {
            "id": policy_id,
            "title": "Ruff AIR",
            "version": "1.0.0",
            "status": "ACTIVE",
            "severity": "medium",
            "airflow_profiles": ["3.3.0"],
            "ownership": {"owner": "platform"},
            "source": {
                "document": "standards/dag-authoring.md",
                "section": "Ownership and metadata",
                "version": "1",
                "content_hash": content_hash,
            },
            "invariant": "Ruff AIR violations are reported.",
            "safe_path": "Review the Ruff violation.",
            "enforcement": {
                "type": "deterministic",
                "deterministic_checks": ["ruff-air"],
                "blocking": True,
            },
            "configuration": {"kind": "ruff-air", "rules": rules},
        }
        for policy_id, rules in policy_specs
    ]
    pack_path = root / "pack.yaml"
    _write_yaml(
        pack_path,
        {
            "schema_version": "1",
            "id": "ruff-tests",
            "version": "1",
            "policies": policies,
        },
    )
    (root / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")
    return pack_path


def _ruff_source(root: Path) -> None:
    (root / "dags/dag.py").write_text(
        "from airflow import DAG\ndag = DAG(dag_id='x')\n",
        encoding="utf-8",
    )


def _tags_repository(root: Path, policy_id: str, checks: list[str] | None = None) -> Path:
    (root / "dags").mkdir(parents=True)
    (root / "standards").mkdir()
    document = root / "standards/dag-authoring.md"
    document.write_text("# DAG Authoring Standards\n\n## Ownership and metadata\n", encoding="utf-8")
    content_hash = hashlib.sha256(document.read_bytes()).hexdigest()
    _write_yaml(
        root / "pack.yaml",
        {
            "schema_version": "1",
            "id": "tag-routing",
            "version": "1",
            "policies": [
                {
                    "id": policy_id,
                    "title": "Required DAG tags",
                    "version": "1.0.0",
                    "status": "ACTIVE",
                    "severity": "medium",
                    "ownership": {"owner": "platform"},
                    "source": {
                        "document": "standards/dag-authoring.md",
                        "section": "Ownership and metadata",
                        "version": "1",
                        "content_hash": content_hash,
                    },
                    "invariant": "DAGs have required tags.",
                    "safe_path": "Add the required tags.",
                    "enforcement": {
                        "type": "deterministic",
                        "deterministic_checks": checks if checks is not None else ["tags"],
                        "blocking": True,
                    },
                    "configuration": {
                        "kind": "required-tags",
                        "required_keys": ["domain"],
                    },
                }
            ],
        },
    )
    (root / "dags/dag.py").write_text(
        "from airflow import DAG\ndag = DAG(dag_id='x', tags=['owner:platform'])\n",
        encoding="utf-8",
    )
    (root / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")
    return root / "pack.yaml"


def _tag_roundtrip(root: Path, pack_path: Path) -> RoundtripResult:
    fixture = root / "fixtures/dag.py"
    fixture.parent.mkdir()
    fixture.write_text(
        "from airflow import DAG\ndag = DAG(dag_id='x', tags=['owner:platform'])\n",
        encoding="utf-8",
    )
    _write_yaml(
        root / "manifest.yaml",
        {
            "schema_version": "1",
            "dataset_id": "tag-routing",
            "dataset_version": "1",
            "license": {"name": "Apache-2.0"},
            "cases": [
                {
                    "id": "missing-domain-tag",
                    "fixture": "fixtures/dag.py",
                    "fixture_sha256": hashlib.sha256(fixture.read_bytes()).hexdigest(),
                    "policy_id": "AIR-DET-002",
                    "source_id": "synthetic",
                    "label": "violation",
                    "expected_applicable": True,
                    "expected_status": "FAIL",
                }
            ],
        },
    )
    return run_fix_roundtrip(root / "manifest.yaml", pack_path, root)


def _stable_report_wire(report: ScanReport) -> dict[str, object]:
    wire = cast(dict[str, object], report.model_dump(mode="json"))
    run = wire["run"]
    assert isinstance(run, dict)
    cast(dict[str, object], run).pop("timestamp", None)
    return wire


@pytest.mark.parametrize("policy_id", ["AIR-DET-012", "AIR-TST-012"])
def test_tags_policy_routing_does_not_select_ruff_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy_id: str
) -> None:
    pack_path = _tags_repository(tmp_path, policy_id)
    pack = load_policy_pack(pack_path, tmp_path)

    def unexpected_ruff(*_args: object, **_kwargs: object) -> None:
        pytest.fail("a tags policy must not invoke Ruff")

    monkeypatch.setattr("conformdag.scan.collect_ruff_violations", unexpected_ruff)

    report = scan_repository(tmp_path, pack_path)

    assert report.complete is True
    assert report.policies_evaluated == [policy_id]
    assert report.policies_skipped == []
    assert report.issues == []
    assert [(item.policy_id, item.status) for item in report.findings] == [(policy_id, FindingStatus.FAIL)]
    assert report.findings[0].explanation == "missing tags=['domain']; invalid tags=[]"

    source_path = tmp_path / "dags/dag.py"
    source_file = SourceFile(
        Path("dags/dag.py"),
        "dags/dag.py",
        source_path.read_text(encoding="utf-8"),
        "input-hash",
    )
    model, issue = analyze_source(source_file)
    assert issue is None
    assert model is not None

    monkeypatch.setattr("conformdag.checks.airflow.safety.run_ruff", unexpected_ruff)
    findings, evaluated, skipped = evaluate_deterministic(pack.policies, [model], repository_root=tmp_path)

    assert evaluated == [policy_id]
    assert skipped == []
    assert [(item.policy_id, item.status) for item in findings] == [(policy_id, FindingStatus.FAIL)]
    assert findings[0].explanation == "missing tags=['domain']; invalid tags=[]"


def test_legacy_and_explicit_tag_routes_keep_scan_gate_suppression_and_fix_parity(tmp_path: Path) -> None:
    legacy_root = tmp_path / "legacy"
    modern_root = tmp_path / "modern"
    legacy_pack_path = _tags_repository(legacy_root, "AIR-DET-002", [])
    modern_pack_path = _tags_repository(modern_root, "AIR-DET-002", ["tags"])
    legacy_pack = load_policy_pack(legacy_pack_path, legacy_root)
    modern_pack = load_policy_pack(modern_pack_path, modern_root)
    legacy_report = scan_repository(legacy_root, legacy_pack_path)
    modern_report = scan_repository(modern_root, modern_pack_path)

    assert policy_contract_hash(legacy_pack.policies[0]) == policy_contract_hash(modern_pack.policies[0])
    assert legacy_report.complete is modern_report.complete is True
    assert legacy_report.policies_evaluated == modern_report.policies_evaluated == ["AIR-DET-002"]
    assert legacy_report.policies_skipped == modern_report.policies_skipped == []
    assert legacy_report.findings == modern_report.findings
    assert legacy_report.result_fingerprint == modern_report.result_fingerprint
    assert _stable_report_wire(legacy_report) == _stable_report_wire(modern_report)

    gate = QualityGate.model_validate({"id": "tags-parity", "rules": [{"type": "max-findings", "count": 1}]})
    assert evaluate_gate(gate, legacy_report) == evaluate_gate(gate, modern_report)

    legacy_fix = run_fix(legacy_root, legacy_pack_path)
    modern_fix = run_fix(modern_root, modern_pack_path)
    assert legacy_fix.patches == modern_fix.patches
    assert legacy_fix.residuals == modern_fix.residuals == []
    assert legacy_fix.verification_report is not None
    assert modern_fix.verification_report is not None
    assert legacy_fix.verification_report.findings == modern_fix.verification_report.findings
    assert not any(finding.status is FindingStatus.FAIL for finding in legacy_fix.verification_report.findings)
    legacy_roundtrip = _tag_roundtrip(legacy_root, legacy_pack_path)
    modern_roundtrip = _tag_roundtrip(modern_root, modern_pack_path)
    assert legacy_roundtrip.total_cases == modern_roundtrip.total_cases == 1
    assert legacy_roundtrip.cases == modern_roundtrip.cases
    assert legacy_roundtrip.passed is modern_roundtrip.passed is True

    finding = legacy_report.findings[0]
    suppression = {
        "suppressions": [
            {
                "fingerprint": finding.fingerprint,
                "policy_id": finding.policy_id,
                "reason": "tracked compatibility parity",
                "owner": "platform",
                "created_at": "2026-01-01T00:00:00Z",
                "expires_at": "2099-01-01T00:00:00Z",
            }
        ]
    }
    for root in (legacy_root, modern_root):
        (root / ".conformdag").mkdir()
        _write_yaml(root / ".conformdag/suppressions.yaml", suppression)

    legacy_suppressed = scan_repository(legacy_root, legacy_pack_path)
    modern_suppressed = scan_repository(modern_root, modern_pack_path)

    assert legacy_suppressed.findings == modern_suppressed.findings
    assert legacy_suppressed.findings[0].suppressed is True
    assert legacy_suppressed.findings[0].fingerprint == finding.fingerprint
    assert legacy_suppressed.findings[0].suppression is not None
    assert legacy_suppressed.findings[0].suppression.reason == "tracked compatibility parity"
    assert not any(issue.code == "SUPPRESSION_UNMATCHED" for issue in legacy_suppressed.issues)
    assert legacy_suppressed.result_fingerprint == modern_suppressed.result_fingerprint
    assert _stable_report_wire(legacy_suppressed) == _stable_report_wire(modern_suppressed)
    assert evaluate_gate(gate, legacy_suppressed) == evaluate_gate(gate, modern_suppressed)
    assert legacy_pack.policies[0].enforcement.deterministic_checks == []
    assert modern_pack.policies[0].enforcement.deterministic_checks == ["tags"]


def test_scan_supports_airflow_two_three_style_sources_without_execution(tmp_path: Path) -> None:
    (tmp_path / "policies").mkdir()
    (tmp_path / "standards").mkdir()
    (tmp_path / "dags").mkdir()
    copyfile("policies/pack.yaml", tmp_path / "policies/pack.yaml")
    copyfile("standards/dag-authoring.md", tmp_path / "standards/dag-authoring.md")
    (tmp_path / "conformdag.yaml").write_text(
        'config_version: "1"\nscan:\n  policy_pack: policies/pack.yaml\n',
        encoding="utf-8",
    )
    (tmp_path / "dags" / "airflow2.py").write_text(
        "from airflow import DAG\n"
        "default_args = {'owner': 'platform'}\n"
        "dag = DAG(default_args=default_args)\n"
        "raise RuntimeError('this module must not execute')\n",
        encoding="utf-8",
    )
    (tmp_path / "dags" / "airflow3.py").write_text(
        "from airflow.sdk import DAG\ndag = DAG(default_args={'owner': 'unknown'})\n",
        encoding="utf-8",
    )

    report = scan_repository(tmp_path)

    assert report.complete is True
    owner_findings = [item for item in report.findings if item.policy_id == "AIR-DET-001"]
    assert [item.status for item in owner_findings] == [FindingStatus.PASS, FindingStatus.FAIL]
    assert len(report.files_scanned) == 2
    assert report.issues == []


def test_scan_marks_parse_failures_incomplete(tmp_path: Path) -> None:
    (tmp_path / "policies").mkdir()
    (tmp_path / "standards").mkdir()
    (tmp_path / "dags").mkdir()
    copyfile("policies/pack.yaml", tmp_path / "policies/pack.yaml")
    copyfile("standards/dag-authoring.md", tmp_path / "standards/dag-authoring.md")
    (tmp_path / "dags" / "broken.py").write_text("def broken(:\n", encoding="utf-8")

    report = scan_repository(tmp_path)

    assert report.complete is False
    assert report.issues[0].code == "PARSE_ERROR"


@pytest.mark.parametrize(
    ("source", "message"),
    [
        pytest.param("a = 1\ndef broken(:\n", "invalid syntax (line 2)", id="the parser gives a line"),
        pytest.param("a = 1\nb = \x002\n", "source code string cannot contain null bytes", id="no line"),
    ],
)
def test_scan_says_on_which_line_a_file_does_not_parse(tmp_path: Path, source: str, message: str) -> None:
    (tmp_path / "policies").mkdir()
    (tmp_path / "standards").mkdir()
    (tmp_path / "dags").mkdir()
    copyfile("policies/pack.yaml", tmp_path / "policies/pack.yaml")
    copyfile("standards/dag-authoring.md", tmp_path / "standards/dag-authoring.md")
    (tmp_path / "dags" / "broken.py").write_text(source, encoding="utf-8")

    report = scan_repository(tmp_path)

    assert [(issue.code, issue.message) for issue in report.issues] == [("PARSE_ERROR", message)]


def test_scan_marks_unresolved_static_evaluation_incomplete(tmp_path: Path) -> None:
    (tmp_path / "policies").mkdir()
    (tmp_path / "standards").mkdir()
    (tmp_path / "dags").mkdir()
    copyfile("policies/pack.yaml", tmp_path / "policies/pack.yaml")
    copyfile("standards/dag-authoring.md", tmp_path / "standards/dag-authoring.md")
    (tmp_path / "dags" / "dynamic.py").write_text(
        "from airflow.decorators import task\n"
        "from airflow import DAG\n"
        "\n"
        "with DAG(dag_id='dynamic'):\n"
        "    @task(retries=RETRIES)\n"
        "    def work(): ...\n",
        encoding="utf-8",
    )

    report = scan_repository(tmp_path)

    retry = next(finding for finding in report.findings if finding.policy_id == "AIR-DET-004")
    assert retry.status is FindingStatus.ERROR
    assert report.complete is False
    evaluation_issues = [issue for issue in report.issues if issue.code == "EVALUATION_ERROR"]
    assert len(evaluation_issues) == 1
    assert evaluation_issues[0].fatal is True


class _SemanticProvider:
    def evaluate_many(
        self,
        requests: Sequence[SemanticRequest],
        max_concurrency: int = 4,
    ) -> list[SemanticResponse]:
        assert max_concurrency == 4
        return [
            SemanticResponse(
                status="NEEDS_REVIEW",
                evidence="bounded evidence",
                explanation="manual review is required",
                confidence=Confidence.MEDIUM,
                served_model="deepseek/deepseek-v4-flash",
                usage={"total_tokens": 10},
            )
            for _ in requests
        ]


def test_scan_merges_opt_in_semantic_findings_and_audit_metadata(tmp_path: Path) -> None:
    (tmp_path / "policies").mkdir()
    (tmp_path / "standards").mkdir()
    (tmp_path / "dags").mkdir()
    copyfile("policies/pack.yaml", tmp_path / "policies/pack.yaml")
    copyfile("standards/dag-authoring.md", tmp_path / "standards/dag-authoring.md")
    (tmp_path / "dags" / "example.py").write_text(
        "from airflow import DAG\ndag = DAG(default_args={'owner': 'platform'})\n",
        encoding="utf-8",
    )

    report = scan_repository(
        tmp_path,
        semantic_provider=_SemanticProvider(),
        semantic_provider_name="openrouter.ai",
        semantic_model="deepseek/deepseek-v4-flash",
    )

    semantic_findings = [finding for finding in report.findings if finding.enforcement.value == "semantic"]
    assert len(semantic_findings) == 4
    assert report.run.semantic_provider == "openrouter.ai"
    assert report.run.semantic_model == "deepseek/deepseek-v4-flash"
    assert len(report.run.semantic_runs) == 4
    assert all(run.usage == {"total_tokens": 10} for run in report.run.semantic_runs)
    assert all(policy_id not in report.policies_skipped for policy_id in report.run.prompt_hashes)


def test_scan_delegates_semantic_execution_to_canonical_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "policies").mkdir()
    (tmp_path / "standards").mkdir()
    (tmp_path / "dags").mkdir()
    copyfile("policies/pack.yaml", tmp_path / "policies/pack.yaml")
    copyfile("standards/dag-authoring.md", tmp_path / "standards/dag-authoring.md")
    (tmp_path / "dags" / "example.py").write_text(
        "from airflow import DAG\ndag = DAG(default_args={'owner': 'platform'})\n", encoding="utf-8"
    )
    calls: list[int] = []
    from conformdag.semantic import SemanticContext
    from conformdag.semantic_evaluator import SemanticEvaluationResult, SemanticProvider, run_semantic_evaluation

    def wrapped(
        policies: Sequence[Policy],
        context: SemanticContext,
        provider: SemanticProvider,
        source_path: Path | None = None,
        max_concurrency: int = 4,
        temperature: float = 0.0,
        max_output_tokens: int = 4000,
    ) -> SemanticEvaluationResult:
        calls.append(1)
        return run_semantic_evaluation(
            policies, context, provider, source_path, max_concurrency, temperature, max_output_tokens
        )

    monkeypatch.setattr("conformdag.scan.run_semantic_evaluation", wrapped)

    report = scan_repository(
        tmp_path,
        semantic_provider=_SemanticProvider(),
        semantic_provider_name="provider",
        semantic_model="model",
    )

    assert report.complete is True
    assert calls == [1]


def test_scan_accepts_external_policy_pack_from_working_directory(tmp_path: Path) -> None:
    foreign = tmp_path / "foreign-repo"
    (foreign / "dags").mkdir(parents=True)
    (foreign / "dags" / "example.py").write_text(
        "from airflow import DAG\ndag = DAG(default_args={'owner': 'platform'}, tags=['domain:data', 'owner:platform'])\n",
        encoding="utf-8",
    )

    report = scan_repository(foreign, Path.cwd() / "policies/pack.yaml")

    assert report.complete is True
    assert len(report.files_scanned) == 1


def test_scan_accepts_bundled_community_pack_from_any_working_directory(tmp_path: Path) -> None:
    foreign = tmp_path / "foreign-repo"
    (foreign / "dags").mkdir(parents=True)
    (foreign / "dags" / "example.py").write_text(
        "from airflow import DAG\n"
        "from airflow.operators.empty import EmptyOperator\n"
        "with DAG(dag_id='example', default_args={'execution_timeout': 3600}) as dag:\n"
        "    EmptyOperator(task_id='start')\n",
        encoding="utf-8",
    )

    report = scan_repository(foreign, Path("community"))

    assert report.complete is True
    assert report.run.policy_pack_id == "conformdag-community"
    assert report.policies_evaluated == ["COM-DET-001", "COM-DET-002", "COM-DET-003"]


def test_scan_fails_closed_when_ruff_is_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack_path = _ruff_repository(tmp_path, [("AIR-TST-002", ["AIR002"])])
    _ruff_source(tmp_path)

    monkeypatch.setattr("conformdag.ruff_adapter.ruff_binary", lambda: None)

    report = scan_repository(tmp_path, pack_path)

    unavailable = [issue for issue in report.issues if issue.code == "RUFF_UNAVAILABLE"]
    assert [(issue.message, issue.phase, issue.fatal) for issue in unavailable] == [
        ("ruff binary not found; the ruff-air check was skipped", "deterministic", True)
    ]
    assert report.complete is False


def test_scan_runs_ruff_once_with_union_rules_and_filters_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack_path = _ruff_repository(
        tmp_path,
        [("AIR-TST-002", ["AIR002"]), ("AIR-TST-003", ["AIR003"])],
    )
    _ruff_source(tmp_path)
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
    calls: list[tuple[Path, list[str], list[Path]]] = []

    def fake_run_ruff(root: Path, rules: list[str], files: list[Path]) -> list[dict[str, Any]]:
        calls.append((root, rules, files))
        return payload

    monkeypatch.setattr("conformdag.scan.collect_ruff_violations", fake_run_ruff)

    report = scan_repository(tmp_path, pack_path)

    assert calls == [(tmp_path.resolve(), ["AIR002", "AIR003"], [tmp_path / "dags/dag.py"])]
    findings = {
        finding.policy_id: (finding.location.file, finding.explanation)
        for finding in report.findings
        if finding.policy_id.startswith("AIR-TST-")
    }
    assert findings == {
        "AIR-TST-002": (Path("dags/dag.py"), "AIR002: schedule is missing"),
        "AIR-TST-003": (Path("dags/dag.py"), "AIR003: owner is missing"),
    }
    assert not any(issue.code == "RUFF_UNAVAILABLE" for issue in report.issues)


def test_scan_fails_closed_when_ruff_invocation_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack_path = _ruff_repository(tmp_path, [("AIR-TST-002", ["AIR002"])])
    _ruff_source(tmp_path)

    def failing_ruff(_root: Path, _rules: list[str], _files: list[Path]) -> None:
        raise RuffError("ruff invocation failed (killed by signal 9)")

    monkeypatch.setattr("conformdag.scan.collect_ruff_violations", failing_ruff)

    report = scan_repository(tmp_path, pack_path)

    unavailable = [issue for issue in report.issues if issue.code == "RUFF_UNAVAILABLE"]
    assert [(issue.message, issue.phase, issue.fatal) for issue in unavailable] == [
        ("ruff invocation failed (killed by signal 9); the ruff-air check was skipped", "deterministic", True)
    ]
    assert report.complete is False


def test_scan_keeps_ruff_findings_suppressible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack_path = _ruff_repository(tmp_path, [("AIR-TST-002", ["AIR002"])])
    _ruff_source(tmp_path)
    payload: list[dict[str, Any]] = [
        {
            "filename": str(tmp_path / "dags/dag.py"),
            "location": {"row": 2},
            "code": "AIR002",
            "message": "schedule is missing",
        }
    ]

    def fake_run_ruff(_root: Path, _rules: list[str], _files: list[Path]) -> list[dict[str, Any]]:
        return payload

    monkeypatch.setattr("conformdag.scan.collect_ruff_violations", fake_run_ruff)
    first = scan_repository(tmp_path, pack_path)
    finding = next(item for item in first.findings if item.policy_id == "AIR-TST-002")
    suppressions = tmp_path / ".conformdag/suppressions.yaml"
    suppressions.parent.mkdir()
    _write_yaml(
        suppressions,
        {
            "suppressions": [
                {
                    "fingerprint": finding.fingerprint,
                    "policy_id": finding.policy_id,
                    "reason": "known until the DAG is updated",
                    "owner": "platform",
                    "created_at": "2026-01-01T00:00:00Z",
                    "expires_at": "2099-01-01T00:00:00Z",
                }
            ]
        },
    )

    second = scan_repository(tmp_path, pack_path)

    suppressed = next(item for item in second.findings if item.policy_id == "AIR-TST-002")
    assert suppressed.suppressed is True
    assert not any(issue.code == "SUPPRESSION_UNMATCHED" for issue in second.issues)


@pytest.mark.skipif(which("ruff") is None, reason="ruff binary not installed")
def test_ruff_air_integration_catches_air002(tmp_path: Path) -> None:
    pack_path = _ruff_repository(tmp_path, [("AIR-TST-002", ["AIR002"])])
    _ruff_source(tmp_path)

    report = scan_repository(tmp_path, pack_path)

    ruff_findings = [finding for finding in report.findings if finding.policy_id == "AIR-TST-002"]
    assert any("AIR002" in (finding.explanation or "") for finding in ruff_findings)


@pytest.mark.skipif(which("ruff") is None, reason="ruff binary not installed")
def test_ruff_air_catches_violation_reachable_only_through_internal_symlink(tmp_path: Path) -> None:
    pack_path = _ruff_repository(tmp_path, [("AIR-TST-002", ["AIR002"])])
    (tmp_path / "legacy").mkdir()
    (tmp_path / "legacy/target.py").write_text(
        "from airflow import DAG\ndag = DAG(dag_id='x')\n",
        encoding="utf-8",
    )
    (tmp_path / "dags/link.py").symlink_to(tmp_path / "legacy/target.py")
    (tmp_path / "conformdag.yaml").write_text(
        'config_version: "1"\nscan:\n  follow_internal_symlinks: true\n',
        encoding="utf-8",
    )

    report = scan_repository(tmp_path, pack_path)

    assert report.complete is True
    assert report.files_scanned == [Path("dags/link.py")]
    ruff_findings = [finding for finding in report.findings if finding.policy_id == "AIR-TST-002"]
    assert len(ruff_findings) == 1
    assert ruff_findings[0].status is FindingStatus.FAIL
    assert ruff_findings[0].location.file == Path("dags/link.py")
    assert "AIR002" in (ruff_findings[0].explanation or "")


@pytest.mark.skipif(which("ruff") is None, reason="ruff binary not installed")
def test_scan_ignores_repository_ruff_configuration(tmp_path: Path) -> None:
    pack_path = _ruff_repository(tmp_path, [("AIR-TST-002", ["AIR002"])])
    _ruff_source(tmp_path)
    (tmp_path / "ruff.toml").write_text('[lint.per-file-ignores]\n"dags/*.py" = ["AIR002"]\n', encoding="utf-8")

    report = scan_repository(tmp_path, pack_path)

    ruff_findings = [finding for finding in report.findings if finding.policy_id == "AIR-TST-002"]
    assert len(ruff_findings) == 1
    assert ruff_findings[0].status is FindingStatus.FAIL


@pytest.mark.skipif(which("ruff") is None, reason="ruff binary not installed")
def test_real_ruff_air_finding_is_suppressible(tmp_path: Path) -> None:
    pack_path = _ruff_repository(tmp_path, [("AIR-TST-002", ["AIR002"])])
    _ruff_source(tmp_path)

    first = scan_repository(tmp_path, pack_path)

    finding = next(item for item in first.findings if item.policy_id == "AIR-TST-002")
    assert finding.suppressed is False
    assert "AIR002" in (finding.explanation or "")
    suppressions = tmp_path / ".conformdag/suppressions.yaml"
    suppressions.parent.mkdir()
    _write_yaml(
        suppressions,
        {
            "suppressions": [
                {
                    "fingerprint": finding.fingerprint,
                    "policy_id": finding.policy_id,
                    "reason": "known until the DAG is updated",
                    "owner": "platform",
                    "created_at": "2026-01-01T00:00:00Z",
                    "expires_at": "2099-01-01T00:00:00Z",
                }
            ]
        },
    )

    second = scan_repository(tmp_path, pack_path)

    suppressed = next(item for item in second.findings if item.policy_id == "AIR-TST-002")
    assert suppressed.suppressed is True
    assert suppressed.suppression is not None
    assert not any(issue.code == "SUPPRESSION_UNMATCHED" for issue in second.issues)


def test_scan_repository_distinguishes_omitted_and_explicit_none_airflow_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pack_path = _ruff_repository(tmp_path, [("AIR-TST-001", ["AIR001"])])
    _ruff_source(tmp_path)
    (tmp_path / "conformdag.yaml").write_text(
        'config_version: "1"\nruntime:\n  airflow_version: "3.3.0"\n',
        encoding="utf-8",
    )
    selected_profiles: list[AirflowProfile | None] = []

    def capture_profile(_policies: Iterable[Policy], airflow_profile: AirflowProfile | None) -> list[str]:
        selected_profiles.append(airflow_profile)
        return []

    monkeypatch.setattr("conformdag.scan.ruff_rules_for_policies", capture_profile)

    scan_repository(tmp_path, pack_path)
    scan_repository(tmp_path, pack_path, airflow_profile=None)

    assert selected_profiles == [AirflowProfile.AIRFLOW_3_3_0, None]
