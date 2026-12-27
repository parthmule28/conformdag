"""The benchmark package keeps its facade names bound to the owning modules."""

from conformdag import benchmark
from conformdag.benchmark import models, reporting, roundtrip, runner, semantic
from conformdag.benchmark_semantic import GENERIC_REVIEWER_PROMPT
from conformdag.benchmark_semantic import BenchmarkBaselineError as LegacyBenchmarkBaselineError
from conformdag.roundtrip import RoundtripResult as LegacyRoundtripResult


def test_benchmark_facade_exports_owner_objects() -> None:
    assert benchmark.BenchmarkCase is models.BenchmarkCase
    assert benchmark.BenchmarkManifest is models.BenchmarkManifest
    assert benchmark.BenchmarkRunResult is models.BenchmarkRunResult
    assert benchmark.BenchmarkValidationError is models.BenchmarkValidationError
    assert benchmark.BenchmarkMetrics is models.BenchmarkMetrics
    assert benchmark.BenchmarkQualityGate is models.BenchmarkQualityGate
    assert benchmark.BenchmarkBaseline is models.BenchmarkBaseline
    assert benchmark.BenchmarkCaseResult is models.BenchmarkCaseResult
    assert benchmark.BenchmarkExpectedLocation is models.BenchmarkExpectedLocation
    assert benchmark.BenchmarkLicense is models.BenchmarkLicense
    assert benchmark.BenchmarkSourceAdmission is models.BenchmarkSourceAdmission
    assert benchmark.benchmark_identity is runner.benchmark_identity
    assert benchmark.load_benchmark_manifest is runner.load_benchmark_manifest
    assert benchmark.run_deterministic_benchmark is runner.run_deterministic_benchmark
    assert benchmark.render_benchmark_report is reporting.render_benchmark_report
    assert LegacyBenchmarkBaselineError is semantic.BenchmarkBaselineError
    assert LegacyRoundtripResult is roundtrip.RoundtripResult
    assert GENERIC_REVIEWER_PROMPT is semantic.GENERIC_REVIEWER_PROMPT
