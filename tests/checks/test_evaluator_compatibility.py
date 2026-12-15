"""Evaluator compatibility and check routing tests."""

from pathlib import Path

import pytest

from conformdag.evaluator import (
    evaluate_deterministic,
)
from conformdag.models import (
    EnforcementConfig,
    EnforcementType,
    FindingStatus,
    LifecycleStatus,
    Ownership,
    Policy,
    PolicySource,
    RequiredOwnerConfig,
    Severity,
)
from conformdag.policy import load_policy_pack, resolve_policy_pack_path

from .evaluator_support import model as _model


def test_deterministic_routing_uses_registry_after_compatibility_globals_are_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conformdag.evaluator as evaluator_module

    policy = Policy.model_construct(
        id="AIR-TST-001",
        title="Owner",
        version="1.0.0",
        status=LifecycleStatus.ACTIVE,
        severity=Severity.MEDIUM,
        airflow_profiles=[],
        ownership=Ownership(owner="platform"),
        source=PolicySource(document=Path("standards.md"), section="Owners", content_hash="hash"),
        invariant="An owner is present.",
        safe_path="Add an owner.",
        enforcement=EnforcementConfig(
            type=EnforcementType.DETERMINISTIC,
            deterministic_checks=["effective-owner"],
            blocking=True,
        ),
        configuration=RequiredOwnerConfig(allowed_values=["platform"]),
    )
    for name in (
        "CHECK_EVALUATORS",
        "CHECK_CONFIGURATION_KINDS",
        "LEGACY_POLICY_EVALUATORS",
        "LEGACY_POLICY_CONFIGURATION_KINDS",
    ):
        monkeypatch.delitem(evaluator_module.__dict__, name, raising=False)

    findings, evaluated, skipped = evaluate_deterministic([policy], [])

    assert findings == []
    assert evaluated == ["AIR-TST-001"]
    assert skipped == []


def test_evaluate_deterministic_routes_community_policies_by_check_kind() -> None:
    pack = load_policy_pack(resolve_policy_pack_path(Path("community")), Path.cwd())
    model = _model(
        "from airflow import DAG\n"
        "from airflow.operators.empty import EmptyOperator\n"
        "with DAG(dag_id='example', default_args={'execution_timeout': 3600}) as dag:\n"
        "    EmptyOperator(task_id='start')\n"
    )

    findings, evaluated, skipped = evaluate_deterministic(pack.policies, [model])

    assert skipped == []
    assert evaluated == ["COM-DET-001", "COM-DET-002", "COM-DET-003"]
    assert any(item.policy_id == "COM-DET-001" and item.status is FindingStatus.PASS for item in findings)
