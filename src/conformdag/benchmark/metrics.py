"""Deterministic benchmark metrics and quality gates."""

from __future__ import annotations

from conformdag.benchmark.models import BenchmarkCaseResult, BenchmarkMetrics, BenchmarkQualityGate


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def metrics_for_cases(
    cases: list[BenchmarkCaseResult],
    labels: dict[str, str],
    elapsed_seconds: float,
) -> BenchmarkMetrics:
    violations = sum(labels[case.case_id] == "violation" for case in cases)
    valid = sum(labels[case.case_id] in {"valid", "safe-counterexample"} for case in cases)
    true_positives = sum(labels[case.case_id] == "violation" and case.actual_status == "FAIL" for case in cases)
    true_negatives = sum(
        labels[case.case_id] in {"valid", "safe-counterexample"} and case.actual_status == "PASS" for case in cases
    )
    false_positives = sum(
        labels[case.case_id] in {"valid", "safe-counterexample"} and case.actual_status == "FAIL" for case in cases
    )
    false_negatives = sum(labels[case.case_id] == "violation" and case.actual_status != "FAIL" for case in cases)
    precision = _ratio(true_positives, true_positives + false_positives)
    recall = _ratio(true_positives, true_positives + false_negatives)
    f1 = (
        2 * precision * recall / (precision + recall)
        if precision is not None and recall is not None and precision + recall
        else None
    )
    count = len(cases)
    return BenchmarkMetrics(
        applicable_cases=count,
        violations=violations,
        valid_or_safe_counterexamples=valid,
        true_positives=true_positives,
        true_negatives=true_negatives,
        false_positives=false_positives,
        false_negatives=false_negatives,
        precision=precision,
        recall=recall,
        f1=f1,
        false_positive_rate=_ratio(false_positives, false_positives + true_negatives),
        false_negative_rate=_ratio(false_negatives, false_negatives + true_positives),
        abstention_rate=sum(case.actual_status == "NEEDS_REVIEW" for case in cases) / count,
        invalid_output_rate=sum(case.actual_status == "ERROR" for case in cases) / count,
        repeatability=None,
        latency_seconds=elapsed_seconds,
        memory_bytes=None,
        input_tokens=None,
        output_tokens=None,
        cost=None,
        pricing_provenance="not-applicable: deterministic offline baseline",
        cache_reuse_rate=None,
        remediation_usefulness=None,
    )


def benchmark_quality_gate(population: str, metrics: BenchmarkMetrics) -> BenchmarkQualityGate:
    reasons: list[str] = []
    if metrics.applicable_cases < 40:
        reasons.append("fewer than 40 applicable cases")
    if metrics.violations < 20:
        reasons.append("fewer than 20 violation cases")
    if metrics.valid_or_safe_counterexamples < 20:
        reasons.append("fewer than 20 valid or safe-counterexample cases")
    if metrics.precision is None or metrics.precision < 0.95:
        reasons.append("precision below 0.95")
    if metrics.recall is None or metrics.recall < 0.90:
        reasons.append("recall below 0.90")
    return BenchmarkQualityGate(population, not reasons, reasons)
