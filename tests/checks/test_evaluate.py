"""Direct characterization tests for deterministic routing orchestration."""

from pathlib import Path

from conformdag.checks.evaluate import evaluate_deterministic, policy_configuration_issues
from conformdag.models import (
    EnforcementConfig,
    EnforcementType,
    LifecycleStatus,
    Ownership,
    Policy,
    PolicySource,
    RequiredOwnerConfig,
    RequiredTagsConfig,
    Severity,
)


def _configuration_policy(policy_id: str, checks: list[str], configuration: object) -> Policy:
    return Policy.model_construct(
        id=policy_id,
        title="configuration",
        version="1",
        status=LifecycleStatus.ACTIVE,
        severity=Severity.MEDIUM,
        airflow_profiles=[],
        ownership=Ownership(owner="platform"),
        source=PolicySource(document=Path("standards.md"), section="checks", content_hash="hash"),
        invariant="configuration routing",
        enforcement=EnforcementConfig(type=EnforcementType.DETERMINISTIC, deterministic_checks=checks),
        configuration=configuration,
    )


def test_deterministic_orchestration_handles_an_empty_policy_set() -> None:
    findings, evaluated, skipped = evaluate_deterministic([], [])

    assert findings == []
    assert evaluated == []
    assert skipped == []


def test_configuration_validation_keeps_explicit_precedence_and_legacy_diagnostic() -> None:
    legacy_wrong_configuration = _configuration_policy("AIR-DET-001", [], RequiredTagsConfig(required_keys=["domain"]))
    explicit_tags = _configuration_policy("AIR-DET-001", ["tags"], RequiredTagsConfig(required_keys=["domain"]))
    explicit_wrong_configuration = _configuration_policy(
        "AIR-DET-001", ["tags"], RequiredOwnerConfig(allowed_values=["platform"])
    )

    assert policy_configuration_issues(legacy_wrong_configuration) == [
        "AIR-DET-001: legacy evaluator requires configuration kind 'required-owner', got 'required-tags'"
    ]
    assert policy_configuration_issues(explicit_tags) == []
    assert policy_configuration_issues(explicit_wrong_configuration) == [
        "AIR-DET-001: deterministic check 'tags' requires configuration kind 'required-tags', got 'required-owner'"
    ]
