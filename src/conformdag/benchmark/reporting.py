"""Human-readable benchmark report rendering."""

from __future__ import annotations

from conformdag.benchmark.models import BenchmarkRunResult


def render_benchmark_report(result: BenchmarkRunResult) -> str:
    """Render a concise human-readable benchmark report from normalized results."""
    lines = [
        "# ConformDAG Benchmark Report",
        "",
        f"- Dataset: `{result.dataset_id}` `{result.dataset_version}`",
        f"- Identity: `{result.benchmark_identity}`",
        f"- Result: **{'PASS' if result.passed else 'FAIL'}**",
        f"- Cases: {result.passed_cases}/{result.total_cases} passed",
        "",
        "## Deterministic metrics",
        "",
        "| Population | Cases | Precision | Recall | F1 | Gate |",
        "|---|---:|---:|---:|---:|---|",
    ]
    gate_by_name = {gate.population: gate for gate in result.quality_gates}
    for name, metrics in result.metrics.items():
        gate = gate_by_name[name]
        lines.append(
            f"| {name} | {metrics.applicable_cases} | "
            f"{metrics.precision if metrics.precision is not None else 'unknown'} | "
            f"{metrics.recall if metrics.recall is not None else 'unknown'} | "
            f"{metrics.f1 if metrics.f1 is not None else 'unknown'} | "
            f"{'PASS' if gate.passed else 'FAIL'} |"
        )
        if gate.reasons:
            lines.append(f"  - {name}: {'; '.join(gate.reasons)}")
    lines.extend(
        [
            "",
            "## Baselines",
            "",
            "| Baseline | Mode | Status | Reason |",
            "|---|---|---|---|",
        ]
    )
    for baseline in result.baselines:
        lines.append(f"| {baseline.name} | {baseline.mode} | {baseline.status} | {baseline.reason or ''} |")
    lines.append("")
    return "\n".join(lines)
