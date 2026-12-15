"""Shared helpers for the evaluator tests."""

from pathlib import Path
from types import SimpleNamespace

from conformdag.analysis import SourceFile, analyze_source
from conformdag.models import (
    EnforcementConfig,
    EnforcementType,
    LifecycleStatus,
    Ownership,
    Policy,
    PolicySource,
    Severity,
)


def model(source: str, relative_path: str = "dag.py"):
    source_file = SourceFile(Path(relative_path), relative_path, source, "input-hash")
    model, issue = analyze_source(source_file)
    assert issue is None
    assert model is not None
    return model


def ruff_policy(policy_id: str = "AIR-TST-002", rules: list[str] | None = None) -> Policy:
    return Policy.model_construct(
        id=policy_id,
        title="Ruff AIR",
        version="1.0.0",
        status=LifecycleStatus.ACTIVE,
        severity=Severity.MEDIUM,
        airflow_profiles=[],
        ownership=Ownership(owner="platform"),
        source=PolicySource(document=Path("standards.md"), section="Ruff", content_hash="hash"),
        invariant="Ruff AIR violations are reported.",
        safe_path="Review the Ruff violation.",
        enforcement=EnforcementConfig(
            type=EnforcementType.DETERMINISTIC,
            deterministic_checks=["ruff-air"],
            blocking=True,
        ),
        configuration=SimpleNamespace(kind="ruff-air", rules=rules or ["AIR002"]),
    )
