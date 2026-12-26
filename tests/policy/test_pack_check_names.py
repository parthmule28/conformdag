"""A pack that 1.0.0b1 loaded and this version refuses is told what to write instead."""

import shutil
from pathlib import Path

import pytest

from conformdag.checks.registry import executable_check_kind
from conformdag.models import (
    EnforcementConfig,
    EnforcementType,
    IdempotenceConfig,
    LifecycleStatus,
    Ownership,
    Policy,
    PolicyConfiguration,
    PolicyPack,
    PolicySource,
    RequiredOwnerConfig,
    Severity,
)
from conformdag.policy import PolicyValidationError, load_policy_pack, validate_policy_pack

PACK_1_0_0B1 = Path(__file__).parents[1] / "fixtures" / "pack_1_0_0b1"
OWNER = RequiredOwnerConfig(allowed_values=["platform"])
IDEMPOTENCE = IdempotenceConfig(external_write_markers=["insert"])
NO_CHECKS: list[str] = []


def _pack(policy_id: str, checks: list[str], configuration: PolicyConfiguration) -> PolicyPack:
    policy = Policy(
        id=policy_id,
        title="Policy",
        version="1.0.0",
        status=LifecycleStatus.ACTIVE,
        severity=Severity.HIGH,
        ownership=Ownership(owner="platform"),
        source=PolicySource(document=Path("standards/dag-authoring.md"), section="x", content_hash="x"),
        invariant="An invariant.",
        enforcement=EnforcementConfig(type=EnforcementType.HYBRID, deterministic_checks=checks),
        configuration=configuration,
    )
    return PolicyPack(id="pack", version="1", policies=[policy])


def test_the_pack_of_1_0_0b1_loads_once_the_word_in_the_message_is_changed(tmp_path: Path) -> None:
    shutil.copytree(PACK_1_0_0B1, tmp_path, dirs_exist_ok=True)
    pack_path = tmp_path / "policies" / "pack.yaml"

    with pytest.raises(PolicyValidationError) as refused:
        load_policy_pack(pack_path)

    assert refused.value.issues == [
        "AIR-SEM-003: unknown deterministic check 'logging-calls', write 'sensitive-logging' instead"
    ]

    text = pack_path.read_text(encoding="utf-8")
    assert text.count("logging-calls") == 1
    pack_path.write_text(text.replace("logging-calls", "sensitive-logging"), encoding="utf-8")

    assert len(load_policy_pack(pack_path).policies) == 10


def test_no_check_runs_under_a_renamed_name() -> None:
    assert executable_check_kind(["logging-calls"], "AIR-SEM-003") is None


@pytest.mark.parametrize(
    ("refused", "message", "accepted"),
    [
        pytest.param(
            ("AIR-TST-001", ["required-owner"], OWNER),
            "unknown deterministic check 'required-owner', write 'effective-owner' instead",
            ("AIR-TST-001", ["effective-owner"], OWNER),
            id="configuration-kind-as-check",
        ),
        pytest.param(
            ("AIR-TST-001", ["effective-ownr"], OWNER),
            "unknown deterministic check 'effective-ownr', did you mean 'effective-owner'?",
            ("AIR-TST-001", ["effective-owner"], OWNER),
            id="misspelled",
        ),
        pytest.param(
            ("AIR-SEM-001", ["idempotence"], IDEMPOTENCE),
            "unknown deterministic check 'idempotence', remove it, only semantic review covers it",
            ("AIR-SEM-001", NO_CHECKS, IDEMPOTENCE),
            id="semantic-kind-as-check",
        ),
        pytest.param(
            ("AIR-TST-001", ["tags"], OWNER),
            "deterministic check 'tags' requires configuration kind 'required-tags', got 'required-owner', "
            "set deterministic_checks: [effective-owner]",
            ("AIR-TST-001", ["effective-owner"], OWNER),
            id="check-for-another-configuration",
        ),
        pytest.param(
            ("AIR-TST-001", ["effective-owner", "tags"], OWNER),
            "deterministic check 'tags' requires configuration kind 'required-tags', got 'required-owner', "
            "set deterministic_checks: [effective-owner]",
            ("AIR-TST-001", ["effective-owner"], OWNER),
            id="two-checks-one-configuration",
        ),
        pytest.param(
            ("AIR-DET-012", NO_CHECKS, OWNER),
            "legacy evaluator requires configuration kind 'ruff-air', got 'required-owner', "
            "set deterministic_checks: [effective-owner]",
            ("AIR-DET-012", ["effective-owner"], OWNER),
            id="id-that-selects-a-check",
        ),
        pytest.param(
            ("AIR-SEM-001", ["tags"], IDEMPOTENCE),
            "deterministic check 'tags' requires configuration kind 'required-tags', got 'idempotence', "
            "remove deterministic_checks, no check reads that configuration",
            ("AIR-SEM-001", NO_CHECKS, IDEMPOTENCE),
            id="check-on-a-semantic-configuration",
        ),
        pytest.param(
            ("AIR-DET-003", NO_CHECKS, IDEMPOTENCE),
            "legacy evaluator requires configuration kind 'execution-timeout', got 'idempotence', "
            "give this policy another ID",
            ("AIR-SEM-001", NO_CHECKS, IDEMPOTENCE),
            id="id-that-selects-a-check-on-a-semantic-configuration",
        ),
    ],
)
def test_a_refused_policy_loads_when_written_as_the_message_says(
    refused: tuple[str, list[str], PolicyConfiguration],
    message: str,
    accepted: tuple[str, list[str], PolicyConfiguration],
) -> None:
    assert validate_policy_pack(_pack(*refused)) == [f"{refused[0]}: {message}"]
    assert validate_policy_pack(_pack(*accepted)) == []


def test_a_name_unlike_any_check_is_answered_with_the_deterministic_checks() -> None:
    [issue] = validate_policy_pack(_pack("AIR-TST-001", ["my-org-check"], OWNER))

    start = "AIR-TST-001: unknown deterministic check 'my-org-check', known checks: "
    assert issue.startswith(start)
    listed = issue.removeprefix(start).split(", ")
    assert listed == sorted(listed)
    assert {"effective-owner", "sensitive-logging", "ruff-air", "tags"} <= set(listed)
    assert not {"idempotence", "orchestration-boundary", "approved-abstractions", "logging-calls"} & set(listed)
