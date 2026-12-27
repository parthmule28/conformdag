"""Compatibility imports for the former semantic benchmark module."""

from conformdag.benchmark.semantic import (
    BenchmarkBaselineError,
    SemanticBaselineResult,
    build_generic_reviewer_request,
    run_semantic_baseline,
)

__all__ = [
    "BenchmarkBaselineError",
    "SemanticBaselineResult",
    "build_generic_reviewer_request",
    "run_semantic_baseline",
]
