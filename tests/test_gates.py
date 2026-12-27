"""Quality-gate evaluation: pure-function tests for every rule type."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from conformdag.baselines import baseline_from_fingerprints, baseline_from_report
from conformdag.gates import blocking_findings, evaluate_gate, evaluate_pack_gates, validate_quality_gates
from conformdag.models import (
    EnforcementConfig,
    EnforcementType,
    Finding,
    FindingLocation,
    FindingStatus,
    LifecycleStatus,
    Ownership,
    Policy,
    PolicyPack,
    PolicySource,
    QualityGate,
    RequiredOwnerConfig,
    RunMetadata,
    ScanReport,
    Severity,
)


def _finding(
    policy_id: str,
    status: FindingStatus,
    fingerprint: str,
    *,
    suppressed: bool = False,
    enforcement: EnforcementType = EnforcementType.DETERMINISTIC,
    blocking: bool = False,
) -> Finding:
    return Finding(
        policy_id=policy_id,
        policy_version="1.0.0",
        status=status,
        severity=Severity.HIGH,
        enforcement=enforcement,
        location=FindingLocation(file=Path("dags/a.py"), start_line=1),
        fingerprint=fingerprint,
        blocking=blocking,
        suppressed=suppressed,
    )


def _report(*findings: Finding) -> ScanReport:
    return ScanReport(
        complete=True,
        result_fingerprint="f" * 64,
        findings=list(findings),
        run=RunMetadata(
            tool_version="0",
            policy_pack_id="x",
            policy_pack_version="1",
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        ),
    )


def _pack(*gates: QualityGate) -> PolicyPack:
    return PolicyPack(schema_version="1", id="x", version="1", policies=[], quality_gates=list(gates))


def test_no_new_findings_rule_compares_fingerprints_against_baseline() -> None:
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "no-new-findings"}]})
    baseline = _report(_finding("AIR-DET-001", FindingStatus.FAIL, "known"))
    current = _report(
        _finding("AIR-DET-001", FindingStatus.FAIL, "known"), _finding("AIR-DET-002", FindingStatus.FAIL, "brand-new")
    )
    result = evaluate_gate(gate, current, baseline)
    assert not result.passed
    rule = result.rules[0]
    assert rule.rule_type == "no-new-findings"
    assert rule.matching_findings == 1

    only_known = _report(_finding("AIR-DET-001", FindingStatus.FAIL, "known"))
    assert evaluate_gate(gate, only_known, baseline).passed


def test_legacy_baseline_report_wins_over_fingerprints_for_positional_and_keyword_calls() -> None:
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "no-new-findings"}]})
    baseline = _report(_finding("AIR-DET-001", FindingStatus.FAIL, "known"))
    current = _report(_finding("AIR-DET-001", FindingStatus.FAIL, "known"))

    positional = evaluate_gate(gate, current, baseline, baseline_fingerprints={"other"})
    keyword = evaluate_gate(gate, current, baseline_report=baseline, baseline_fingerprints={"other"})

    assert positional.passed
    assert keyword.passed


def test_canonical_report_and_fingerprint_baselines_have_equivalent_gate_results() -> None:
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "no-new-findings"}]})
    baseline_report = _report(_finding("AIR-DET-001", FindingStatus.FAIL, "known"))
    current = _report(_finding("AIR-DET-001", FindingStatus.FAIL, "known"))
    report_baseline = baseline_from_report(baseline_report)
    fingerprint_baseline = baseline_from_fingerprints(["known"])

    gate_from_report = evaluate_gate(gate, current, report_baseline)
    gate_from_fingerprints = evaluate_gate(gate, current, fingerprint_baseline)
    pack_from_report = evaluate_pack_gates(_pack(gate), current, report_baseline)
    pack_from_fingerprints = evaluate_pack_gates(_pack(gate), current, fingerprint_baseline)

    assert gate_from_report == gate_from_fingerprints
    assert pack_from_report == pack_from_fingerprints


def test_none_and_empty_canonical_baselines_both_compare_against_no_fingerprints() -> None:
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "no-new-findings"}]})
    current = _report(_finding("AIR-DET-001", FindingStatus.FAIL, "new"))
    empty_baseline = baseline_from_fingerprints(())

    no_baseline = evaluate_gate(gate, current, None)
    empty_baseline_result = evaluate_gate(gate, current, empty_baseline)

    assert not no_baseline.passed
    assert not empty_baseline_result.passed
    assert no_baseline.rules[0].matching_findings == 1
    assert empty_baseline_result.rules[0].matching_findings == 1


def test_legacy_baseline_report_and_fingerprint_keyword_forms_remain_supported() -> None:
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "no-new-findings"}]})
    baseline = _report(_finding("AIR-DET-001", FindingStatus.FAIL, "known"))
    current = _report(_finding("AIR-DET-001", FindingStatus.FAIL, "known"))

    report_result = evaluate_gate(gate, current, baseline_report=baseline)
    fingerprints_result = evaluate_gate(gate, current, None, baseline_fingerprints={"known"})

    assert report_result.passed
    assert fingerprints_result.passed


def test_legacy_report_wins_for_both_gate_helpers() -> None:
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "no-new-findings"}]})
    baseline = _report(_finding("AIR-DET-001", FindingStatus.FAIL, "known"))
    current = _report(_finding("AIR-DET-001", FindingStatus.FAIL, "known"))
    pack = _pack(gate)

    positional = evaluate_pack_gates(pack, current, baseline, baseline_fingerprints={"other"})
    keyword = evaluate_pack_gates(pack, current, baseline_report=baseline, baseline_fingerprints={"other"})

    assert positional is not None and positional.passed
    assert keyword is not None and keyword.passed


def test_canonical_baseline_cannot_be_mixed_with_legacy_gate_sources() -> None:
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "no-new-findings"}]})
    baseline_report = _report(_finding("AIR-DET-001", FindingStatus.FAIL, "known"))
    current = _report(_finding("AIR-DET-001", FindingStatus.FAIL, "known"))
    canonical = baseline_from_report(baseline_report)

    with pytest.raises(ValueError):
        evaluate_gate(gate, current, canonical, baseline_fingerprints={"known"})
    with pytest.raises(ValueError):
        evaluate_pack_gates(_pack(gate), current, canonical, baseline_report=baseline_report)


def test_max_severity_blocks_at_or_above_threshold() -> None:
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "max-severity", "severity": "high"}]})
    critical = _finding("A", FindingStatus.FAIL, "f1").model_copy(update={"severity": Severity.CRITICAL})
    assert not evaluate_gate(gate, _report(critical), None).passed

    medium = _finding("A", FindingStatus.FAIL, "f1").model_copy(update={"severity": Severity.MEDIUM})
    assert evaluate_gate(gate, _report(medium), None).passed


def test_max_severity_blocks_findings_at_the_threshold() -> None:
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "max-severity", "severity": "high"}]})
    at_threshold = _finding("A", FindingStatus.FAIL, "at-threshold").model_copy(update={"severity": Severity.HIGH})

    result = evaluate_gate(gate, _report(at_threshold), None)

    assert not result.passed
    assert result.rules[0].matching_findings == 1


def test_max_findings_fails_at_the_count() -> None:
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "max-findings", "count": 2}]})
    two = _report(_finding("A", FindingStatus.FAIL, "f1"), _finding("B", FindingStatus.FAIL, "f2"))
    assert not evaluate_gate(gate, two, None).passed
    assert evaluate_gate(gate, _report(_finding("A", FindingStatus.FAIL, "f1")), None).passed


def test_always_block_lists_policy_ids() -> None:
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "always-block", "policy_ids": ["AIR-DET-005"]}]})
    assert not evaluate_gate(gate, _report(_finding("AIR-DET-005", FindingStatus.FAIL, "f1")), None).passed
    assert evaluate_gate(gate, _report(_finding("AIR-DET-001", FindingStatus.FAIL, "f2")), None).passed


def test_always_block_includes_nonblocking_semantic_failures() -> None:
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "always-block", "policy_ids": ["AIR-SEM-001"]}]})
    finding = _finding("AIR-SEM-001", FindingStatus.FAIL, "f1", enforcement=EnforcementType.SEMANTIC, blocking=False)
    result = evaluate_gate(gate, _report(finding), None)
    assert result.passed is False

    passing = _finding("AIR-SEM-001", FindingStatus.PASS, "f2", enforcement=EnforcementType.SEMANTIC, blocking=False)
    assert evaluate_gate(gate, _report(passing), None).passed


def test_always_block_honors_suppressions() -> None:
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "always-block", "policy_ids": ["AIR-DET-005"]}]})
    finding = _finding("AIR-DET-005", FindingStatus.FAIL, "f1", suppressed=True)
    result = evaluate_gate(gate, _report(finding), None)
    assert result.passed is True
    rule = result.rules[0]
    assert rule.rule_type == "always-block"
    assert rule.matching_findings == 0


def test_failure_rate_uses_failing_over_total() -> None:
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "failure-rate", "max_percent": 50.0}]})
    half = _report(
        _finding("A", FindingStatus.FAIL, "f1"),
        _finding("B", FindingStatus.PASS, "f2"),
    )
    assert not evaluate_gate(gate, half, None).passed

    clean = _report(_finding("B", FindingStatus.PASS, "f2"))
    assert evaluate_gate(gate, clean, None).passed
    assert evaluate_gate(gate, _report(), None).passed


def test_error_findings_block_like_failures() -> None:
    error = _finding("AIR-DET-004", FindingStatus.ERROR, "f1")
    suppressed = _finding("AIR-DET-004", FindingStatus.ERROR, "f2", suppressed=True)
    report = _report(error, suppressed)

    assert blocking_findings(report) == [error]
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "max-findings", "count": 1}]})
    assert not evaluate_gate(gate, report, None).passed


def test_suppressed_findings_never_block() -> None:
    gate = QualityGate.model_validate({"id": "g", "rules": [{"type": "max-findings", "count": 0}]})
    report = _report(_finding("A", FindingStatus.FAIL, "f1", suppressed=True))
    assert blocking_findings(report) == []
    assert evaluate_gate(gate, report, None).passed


def test_all_gates_must_pass_and_first_failure_is_reported() -> None:
    pack = _pack(
        QualityGate.model_validate({"id": "ok", "rules": [{"type": "max-findings", "count": 0}]}),
        QualityGate.model_validate({"id": "strict", "rules": [{"type": "max-findings", "count": 1}]}),
    )
    result = evaluate_pack_gates(pack, _report(_finding("A", FindingStatus.FAIL, "f1")), None)
    assert result is not None
    assert result.gate_id == "ok"
    assert not result.passed


def test_pack_without_gates_evaluates_to_none() -> None:
    assert evaluate_pack_gates(_pack(), _report(), None) is None


def test_validate_quality_gates_rejects_duplicate_ids_and_unknown_policies() -> None:
    pack = _pack(
        QualityGate.model_validate({"id": "g", "rules": [{"type": "max-findings", "count": 1}]}),
        QualityGate.model_validate({"id": "g", "rules": [{"type": "max-findings", "count": 2}]}),
    )
    issues = validate_quality_gates(pack)
    assert any("unique" in issue for issue in issues)

    referencing = _pack(
        QualityGate.model_validate({"id": "g", "rules": [{"type": "always-block", "policy_ids": ["AIR-DET-999"]}]})
    )
    assert any("AIR-DET-999" in issue for issue in validate_quality_gates(referencing))


def test_validate_policy_pack_reports_unknown_check_and_unknown_gate() -> None:
    from conformdag.policy import validate_policy_pack

    policy = Policy(
        id="AIR-TST-100",
        title="Owner policy",
        version="1.0.0",
        status=LifecycleStatus.ACTIVE,
        severity=Severity.HIGH,
        airflow_profiles=[],
        ownership=Ownership(owner="platform"),
        source=PolicySource(document=Path("standards/dag-authoring.md"), section="x", content_hash="x"),
        invariant="Every DAG declares an owner.",
        enforcement=EnforcementConfig(type=EnforcementType.DETERMINISTIC, deterministic_checks=["missing-check"]),
        configuration=RequiredOwnerConfig(allowed_values=["platform"]),
    )
    pack = PolicyPack(
        schema_version="1",
        id="boundary",
        version="1",
        policies=[policy],
        quality_gates=[
            QualityGate.model_validate(
                {"id": "g", "rules": [{"type": "always-block", "policy_ids": ["AIR-MISSING-001"]}]}
            )
        ],
    )

    issues = validate_policy_pack(pack)

    assert any("unknown deterministic check" in issue for issue in issues)
    assert any("unknown policy ids" in issue for issue in issues)
