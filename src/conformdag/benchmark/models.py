"""Typed benchmark manifest, result, and gate values."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from conformdag.models import ConformModel, FindingStatus


class BenchmarkValidationError(ValueError):
    """Raised when a benchmark manifest or fixture cannot be trusted."""

    def __init__(self, issues: list[str]) -> None:
        self.issues = issues
        super().__init__("; ".join(issues))


class BenchmarkLicense(ConformModel):
    name: str
    url: str | None = None
    attribution: str | None = None


class BenchmarkSourceAdmission(ConformModel):
    source_id: str
    kind: Literal["synthetic", "public"]
    url: str
    revision: str
    paths: list[str] = Field(default_factory=list)
    license: BenchmarkLicense
    redistribution: Literal["redistributable", "fetch-only", "derived-only"]
    transformation: str
    privacy_review: str
    secrets_review: str
    derived_from: list[str] = Field(default_factory=list)


class BenchmarkExpectedLocation(ConformModel):
    file: str | None = None
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)


def _empty_source_admissions() -> list[BenchmarkSourceAdmission]:
    return []


class BenchmarkCase(ConformModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]+$")
    fixture: Path
    fixture_sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    policy_id: str
    source_id: str
    label: Literal[
        "violation",
        "valid",
        "safe-counterexample",
        "ambiguous",
        "exception",
        "adversarial",
    ]
    expected_applicable: bool
    expected_status: FindingStatus
    expected_location: BenchmarkExpectedLocation | None = None
    expected_evidence: str | None = None
    mutation_recipe: str | None = None
    seed: int | None = None


class BenchmarkManifest(ConformModel):
    schema_version: Literal["1"] = "1"
    dataset_id: str
    dataset_version: str
    license: BenchmarkLicense
    policy_versions: dict[str, str] = Field(default_factory=dict)
    policy_contract_hashes: dict[str, str] = Field(default_factory=dict)
    enforcement_hashes: dict[str, str] = Field(default_factory=dict)
    source_admissions: list[BenchmarkSourceAdmission] = Field(default_factory=_empty_source_admissions)
    cases: list[BenchmarkCase] = Field(min_length=1)


@dataclass(frozen=True)
class BenchmarkCaseResult:
    """Normalized result for one offline deterministic benchmark case."""

    case_id: str
    policy_id: str
    expected_status: str
    actual_status: str
    passed: bool
    finding_count: int
    error: str | None = None


@dataclass(frozen=True)
class BenchmarkMetrics:
    """Normalized quality and operational metrics for one benchmark population."""

    applicable_cases: int
    violations: int
    valid_or_safe_counterexamples: int
    true_positives: int
    true_negatives: int
    false_positives: int
    false_negatives: int
    precision: float | None
    recall: float | None
    f1: float | None
    false_positive_rate: float | None
    false_negative_rate: float | None
    abstention_rate: float
    invalid_output_rate: float
    repeatability: float | None
    latency_seconds: float | None
    memory_bytes: int | None
    input_tokens: int | None
    output_tokens: int | None
    cost: float | None
    pricing_provenance: str | None
    cache_reuse_rate: float | None
    remediation_usefulness: float | None


@dataclass(frozen=True)
class BenchmarkQualityGate:
    """Per-population deterministic release-gate decision and explanation."""

    population: str
    passed: bool
    reasons: list[str]


@dataclass(frozen=True)
class BenchmarkBaseline:
    """Execution/provenance record for one benchmark baseline."""

    name: str
    mode: str
    status: str
    requested_model: str | None
    served_model: str | None
    prompt_hash: str | None
    cache_state: str
    reason: str | None = None


@dataclass(frozen=True)
class BenchmarkRunResult:
    """Offline benchmark outcome with stable, machine-readable fields."""

    dataset_id: str
    dataset_version: str
    benchmark_identity: str
    total_cases: int
    passed_cases: int
    failed_cases: int
    cases: list[BenchmarkCaseResult]
    metrics: dict[str, BenchmarkMetrics]
    quality_gates: list[BenchmarkQualityGate]
    baselines: list[BenchmarkBaseline]

    @property
    def passed(self) -> bool:
        return self.failed_cases == 0 and all(gate.passed for gate in self.quality_gates)

    def as_dict(self) -> dict[str, Any]:
        return {
            "report_version": "1",
            "dataset_id": self.dataset_id,
            "dataset_version": self.dataset_version,
            "benchmark_identity": self.benchmark_identity,
            "total_cases": self.total_cases,
            "passed_cases": self.passed_cases,
            "failed_cases": self.failed_cases,
            "passed": self.passed,
            "cases": [asdict(case) for case in self.cases],
            "metrics": {name: asdict(value) for name, value in self.metrics.items()},
            "quality_gates": [asdict(gate) for gate in self.quality_gates],
            "baselines": [asdict(baseline) for baseline in self.baselines],
        }
