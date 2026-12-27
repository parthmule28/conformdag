"""Versioned benchmark manifest and fixture verification primitives."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from time import perf_counter
from typing import Any

from ruamel.yaml import YAML

from conformdag.analysis import SourceFile, analyze_source
from conformdag.checks.evaluate import evaluate_deterministic
from conformdag.models import FindingStatus, PolicyPack
from conformdag.policy import load_policy_pack

from .metrics import benchmark_quality_gate, metrics_for_cases
from .models import (
    BenchmarkBaseline,
    BenchmarkCaseResult,
    BenchmarkManifest,
    BenchmarkRunResult,
    BenchmarkValidationError,
)


def _read_yaml(path: Path) -> Any:
    yaml = YAML(typ="safe")
    try:
        with path.open("r", encoding="utf-8") as stream:
            return yaml.load(stream)  # pyright: ignore[reportUnknownMemberType]
    except OSError as exc:
        raise BenchmarkValidationError([f"cannot read benchmark manifest {path}: {exc}"]) from exc
    except Exception as exc:
        raise BenchmarkValidationError([f"invalid YAML in {path}: {exc}"]) from exc


def load_benchmark_manifest(path: Path, repository_root: Path | None = None) -> BenchmarkManifest:
    """Load a manifest and verify every referenced fixture's content hash."""
    raw = _read_yaml(path)
    if not isinstance(raw, dict):
        raise BenchmarkValidationError([f"benchmark manifest {path} must contain a YAML mapping"])
    try:
        manifest = BenchmarkManifest.model_validate(raw)
    except ValueError as exc:
        raise BenchmarkValidationError([str(exc)]) from exc

    root = (repository_root or path.parent).resolve()
    issues: list[str] = []
    case_ids: set[str] = set()
    source_ids = {source.source_id for source in manifest.source_admissions}
    if len(source_ids) != len(manifest.source_admissions):
        issues.append("duplicate benchmark source admission ID")
    for case in manifest.cases:
        if case.id in case_ids:
            issues.append(f"duplicate benchmark case ID: {case.id}")
        case_ids.add(case.id)
        if case.source_id not in source_ids:
            issues.append(f"{case.id}: unknown source admission: {case.source_id}")
        fixture = case.fixture if case.fixture.is_absolute() else root / case.fixture
        if not fixture.is_file():
            issues.append(f"{case.id}: fixture does not exist: {fixture}")
            continue
        actual_hash = hashlib.sha256(fixture.read_bytes()).hexdigest()
        if actual_hash.lower() != case.fixture_sha256.lower():
            issues.append(f"{case.id}: fixture hash mismatch (expected {case.fixture_sha256}, got {actual_hash})")
    if issues:
        raise BenchmarkValidationError(issues)
    return manifest


def benchmark_manifest_payload(manifest: BenchmarkManifest) -> dict[str, Any]:
    """Return the normalized JSON-compatible manifest representation."""
    return manifest.model_dump(mode="json")


def benchmark_identity(manifest: BenchmarkManifest) -> str:
    """Return a stable identity that changes with policy or schema inputs."""
    payload = benchmark_manifest_payload(manifest)
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def run_deterministic_benchmark(
    manifest_path: Path,
    policy_pack_path: Path,
    repository_root: Path,
) -> BenchmarkRunResult:
    """Verify and execute a benchmark manifest using only local deterministic analysis."""
    fixture_root = manifest_path.parent.resolve()
    manifest = load_benchmark_manifest(manifest_path, fixture_root)
    pack: PolicyPack = load_policy_pack(policy_pack_path, repository_root.resolve())
    policies = {policy.id: policy for policy in pack.policies}
    results: list[BenchmarkCaseResult] = []
    labels = {case.id: case.label for case in manifest.cases}
    started = perf_counter()

    for case in manifest.cases:
        policy = policies.get(case.policy_id)
        if policy is None:
            results.append(
                BenchmarkCaseResult(
                    case.id,
                    case.policy_id,
                    case.expected_status.value,
                    "ERROR",
                    False,
                    0,
                    "policy is not present in the selected policy pack",
                )
            )
            continue
        fixture = case.fixture if case.fixture.is_absolute() else fixture_root / case.fixture
        relative_path = fixture.relative_to(fixture_root).as_posix()
        source = SourceFile(
            path=fixture,
            relative_path=relative_path,
            content=fixture.read_text(encoding="utf-8"),
            content_hash=case.fixture_sha256,
        )
        model, parse_issue = analyze_source(source)
        if parse_issue or model is None:
            results.append(
                BenchmarkCaseResult(
                    case.id,
                    case.policy_id,
                    case.expected_status.value,
                    "ERROR",
                    False,
                    0,
                    parse_issue.message if parse_issue else "source analysis returned no model",
                )
            )
            continue
        findings, _, _ = evaluate_deterministic([policy], [model])
        statuses = {finding.status for finding in findings}
        actual = (
            FindingStatus.FAIL
            if FindingStatus.FAIL in statuses
            else FindingStatus.PASS
            if FindingStatus.PASS in statuses or not statuses
            else FindingStatus.NEEDS_REVIEW
            if FindingStatus.NEEDS_REVIEW in statuses
            else FindingStatus.ERROR
        )
        results.append(
            BenchmarkCaseResult(
                case.id,
                case.policy_id,
                case.expected_status.value,
                actual.value,
                actual is case.expected_status,
                len(findings),
            )
        )

    passed = sum(result.passed for result in results)
    elapsed = perf_counter() - started
    by_policy = {
        policy_id: [case for case in results if case.policy_id == policy_id]
        for policy_id in sorted({case.policy_id for case in manifest.cases})
    }
    metrics = {policy_id: metrics_for_cases(cases, labels, elapsed) for policy_id, cases in by_policy.items()}
    metrics["aggregate"] = metrics_for_cases(results, labels, elapsed)
    quality_gates = [benchmark_quality_gate(policy_id, policy_metrics) for policy_id, policy_metrics in metrics.items()]
    baselines = [
        BenchmarkBaseline(
            name="deterministic",
            mode="deterministic-only",
            status="executed",
            requested_model=None,
            served_model=None,
            prompt_hash=None,
            cache_state="not-applicable",
        ),
        *[
            BenchmarkBaseline(
                name=name,
                mode=mode,
                status="not_executed",
                requested_model=None,
                served_model=None,
                prompt_hash=None,
                cache_state="not-used",
                reason="provider configuration was not supplied; benchmark is offline by default",
            )
            for name, mode in (
                ("llm-only", "llm-only"),
                ("hybrid", "hybrid"),
                ("generic-reviewer", "generic-reviewer"),
            )
        ],
    ]
    return BenchmarkRunResult(
        dataset_id=manifest.dataset_id,
        dataset_version=manifest.dataset_version,
        benchmark_identity=benchmark_identity(manifest),
        total_cases=len(results),
        passed_cases=passed,
        failed_cases=len(results) - passed,
        cases=results,
        metrics=metrics,
        quality_gates=quality_gates,
        baselines=baselines,
    )
