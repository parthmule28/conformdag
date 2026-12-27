"""Tests for suppression matching and canonical report normalization."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from conformdag.analysis import SourceFile, analyze_source
from conformdag.evaluator import EvaluationContext, OwnerEvaluator
from conformdag.models import EnforcementType, RunMetadata, ScanReport, Suppression
from conformdag.policy import load_policy_pack
from conformdag.reporting import (
    apply_suppressions,
    has_blocking_failures,
    render_html,
    render_sarif,
)


def _finding():
    pack = load_policy_pack(Path("policies/pack.yaml"), Path.cwd())
    policy = next(item for item in pack.policies if item.id == "AIR-DET-001")
    source = SourceFile(
        Path("dag.py"), "dag.py", "from airflow import DAG\nDAG(default_args={'owner': 'bad'})\n", "hash"
    )
    model, issue = analyze_source(source)
    assert issue is None
    assert model is not None
    return OwnerEvaluator().evaluate(EvaluationContext(policy, [model]))[0]


def _suppression(fingerprint: str, expires_at: datetime) -> Suppression:
    return Suppression(
        fingerprint=fingerprint,
        policy_id="AIR-DET-001",
        reason="tracked migration",
        owner="platform",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        expires_at=expires_at,
    )


def test_applies_nonexpired_suppression_and_removes_blocking_exit() -> None:
    finding = _finding()
    current = datetime(2026, 7, 30, tzinfo=UTC)

    findings, issues = apply_suppressions(
        [finding], [_suppression(finding.fingerprint, current + timedelta(days=1))], current
    )

    assert findings[0].suppressed is True
    assert issues == []
    report = ScanReport(
        complete=True,
        result_fingerprint="result",
        findings=findings,
        run=RunMetadata(
            tool_version="test",
            policy_pack_id="default",
            policy_pack_version="1",
            timestamp=current,
        ),
    )
    assert has_blocking_failures(report) is False


def test_expired_and_unmatched_suppressions_are_diagnostic() -> None:
    finding = _finding()
    current = datetime(2026, 7, 30, tzinfo=UTC)

    findings, issues = apply_suppressions(
        [finding],
        [
            _suppression(finding.fingerprint, current - timedelta(days=1)),
            _suppression("missing-fingerprint", current + timedelta(days=1)),
        ],
        current,
    )

    assert findings[0].suppressed is False
    assert {issue.code for issue in issues} == {"SUPPRESSION_EXPIRED", "SUPPRESSION_UNMATCHED"}


def test_suppression_requires_both_policy_id_and_fingerprint_to_match() -> None:
    finding = _finding()
    current = datetime(2026, 7, 30, tzinfo=UTC)
    wrong_policy = _suppression(finding.fingerprint, current + timedelta(days=1)).model_copy(
        update={"policy_id": "AIR-DET-002"}
    )
    wrong_fingerprint = _suppression("different-fingerprint", current + timedelta(days=1))

    findings, issues = apply_suppressions([finding], [wrong_policy, wrong_fingerprint], current)

    assert findings[0].suppressed is False
    assert findings[0].suppression is None
    assert [issue.code for issue in issues] == ["SUPPRESSION_UNMATCHED", "SUPPRESSION_UNMATCHED"]


def test_suppression_expiring_now_is_already_expired() -> None:
    finding = _finding()
    current = datetime(2026, 7, 30, tzinfo=UTC)

    findings, issues = apply_suppressions([finding], [_suppression(finding.fingerprint, current)], current)

    assert findings[0].suppressed is False
    assert [issue.code for issue in issues] == ["SUPPRESSION_EXPIRED"]


def test_local_duplicate_suppressions_keep_last_provenance_by_default() -> None:
    finding = _finding()
    current = datetime(2026, 7, 30, tzinfo=UTC)
    first = _suppression(finding.fingerprint, current + timedelta(days=1))
    second = _suppression(finding.fingerprint, current + timedelta(days=2)).model_copy(
        update={"reason": "later local suppression"}
    )

    findings, issues = apply_suppressions([finding], [first, second], current)

    assert findings[0].suppressed is True
    assert findings[0].suppression is second
    assert [issue.code for issue in issues] == ["SUPPRESSION_DUPLICATE"]


def test_operational_suppression_preserves_existing_provenance() -> None:
    finding = _finding()
    current = datetime(2026, 7, 30, tzinfo=UTC)
    local = _suppression(finding.fingerprint, current + timedelta(days=1)).model_copy(
        update={"reason": "repository-local waiver"}
    )
    operational = _suppression(finding.fingerprint, current + timedelta(days=2))
    locally_suppressed = finding.model_copy(update={"suppressed": True, "suppression": local})

    findings, issues = apply_suppressions(
        [locally_suppressed], [operational], current, preserve_existing_provenance=True
    )

    assert findings[0].suppressed is True
    assert findings[0].suppression is local
    assert issues == []


def test_duplicate_operational_suppressions_remain_diagnostic_in_preserve_mode() -> None:
    finding = _finding()
    current = datetime(2026, 7, 30, tzinfo=UTC)
    first = _suppression(finding.fingerprint, current + timedelta(days=1))
    second = _suppression(finding.fingerprint, current + timedelta(days=2))

    findings, issues = apply_suppressions([finding], [first, second], current, preserve_existing_provenance=True)

    assert findings[0].suppressed is True
    assert [issue.code for issue in issues] == ["SUPPRESSION_DUPLICATE"]


def test_expired_operational_match_does_not_claim_local_suppression_reopened() -> None:
    finding = _finding()
    current = datetime(2026, 7, 30, tzinfo=UTC)
    local = _suppression(finding.fingerprint, current + timedelta(days=1))
    expired_operational = _suppression(finding.fingerprint, current - timedelta(days=1))
    locally_suppressed = finding.model_copy(update={"suppressed": True, "suppression": local})

    findings, issues = apply_suppressions(
        [locally_suppressed], [expired_operational], current, preserve_existing_provenance=True
    )

    assert findings[0].suppressed is True
    assert findings[0].suppression is local
    assert [issue.code for issue in issues] == ["SUPPRESSION_EXPIRED"]
    assert "already-suppressed" in issues[0].message
    assert "reopened" not in issues[0].message


def test_sarif_and_html_render_from_the_same_canonical_finding() -> None:
    finding = _finding()
    current = datetime(2026, 7, 30, tzinfo=UTC)
    report = ScanReport(
        complete=True,
        result_fingerprint="result",
        findings=[finding],
        run=RunMetadata(
            tool_version="test",
            policy_pack_id="default",
            policy_pack_version="1",
            timestamp=current,
        ),
    )

    sarif = render_sarif(report)
    html = render_html(report, include_evidence=False)

    assert sarif["version"] == "2.1.0"
    runs = cast(list[dict[str, object]], sarif["runs"])
    run = runs[0]
    results = cast(list[dict[str, object]], run["results"])
    assert results[0]["ruleId"] == "AIR-DET-001"
    assert '<html lang="en">' in html
    assert "DAG owner=" not in html
    assert '<th scope="col">Policy</th>' in html


def test_report_projections_redact_free_text_without_changing_projection_shape() -> None:
    finding = _finding()
    assert finding.evidence is not None
    finding = finding.model_copy(
        update={
            "explanation": "password=c15-test-report-explanation",
            "remediation": "credential=c15-test-report-remediation",
            "evidence": finding.evidence.model_copy(update={"text": "api_key=c15-test-report-evidence"}),
        }
    )
    report = ScanReport(
        complete=True,
        result_fingerprint="result",
        findings=[finding],
        run=RunMetadata(
            tool_version="test",
            policy_pack_id="default",
            policy_pack_version="1",
            timestamp=datetime(2026, 7, 30, tzinfo=UTC),
        ),
    )

    sarif = render_sarif(report)
    html = render_html(report)

    for secret in (
        "c15-test-report-explanation",
        "c15-test-report-remediation",
        "c15-test-report-evidence",
    ):
        assert secret not in str(sarif)
        assert secret not in html
    runs = cast(list[dict[str, object]], sarif["runs"])
    run = runs[0]
    driver = cast(dict[str, object], run["tool"])
    driver_info = cast(dict[str, object], driver["driver"])
    rules = cast(list[dict[str, object]], driver_info["rules"])
    results = cast(list[dict[str, object]], run["results"])
    message = cast(dict[str, object], results[0]["message"])
    help_text = cast(dict[str, object], rules[0]["help"])
    assert message["text"] == "password=[REDACTED]"
    assert help_text["text"] == "credential=[REDACTED]"
    assert "api_key=[REDACTED]" in html


def test_explicitly_blocking_semantic_failure_blocks() -> None:
    finding = _finding().model_copy(update={"enforcement": EnforcementType.SEMANTIC, "blocking": True})
    report = ScanReport(
        complete=True,
        result_fingerprint="result",
        findings=[finding],
        run=RunMetadata(
            tool_version="test",
            policy_pack_id="default",
            policy_pack_version="1",
            timestamp=datetime(2026, 7, 30, tzinfo=UTC),
        ),
    )

    assert has_blocking_failures(report) is True
