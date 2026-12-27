"""Compatibility imports for the former semantic benchmark module."""

from conformdag.benchmark.semantic import (
    GENERIC_REVIEWER_PROMPT,
    BenchmarkBaselineError,
    SemanticBaselineResult,
    build_generic_reviewer_request,
    run_semantic_baseline,
)

__all__ = [
    "GENERIC_REVIEWER_PROMPT",
    "BenchmarkBaselineError",
    "SemanticBaselineResult",
    "build_generic_reviewer_request",
    "run_semantic_baseline",
]
