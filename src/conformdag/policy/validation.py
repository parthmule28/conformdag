"""Policy and quality-gate authoring validation."""

from __future__ import annotations

from difflib import get_close_matches

from conformdag.models import LifecycleStatus, Policy, PolicyPack, RuffAirConfig


def _unknown_check_advice(name: str) -> str:
    """Say what to write instead of a check name that is not executable."""
    from conformdag.checks.registry import CHECK_EVALUATORS, CHECK_SPECS, RENAMED_CHECKS, check_for_configuration

    replacement = RENAMED_CHECKS.get(name) or check_for_configuration(name)
    if replacement is not None:
        return f"write {replacement!r} instead"
    if name in CHECK_SPECS:
        return "remove it, only semantic review covers it"
    close = get_close_matches(name, CHECK_EVALUATORS, n=1, cutoff=0.8)
    if close:
        return f"did you mean {close[0]!r}?"
    return f"known checks: {', '.join(sorted(CHECK_EVALUATORS))}"


def _configuration_advice(policy: Policy) -> str:
    """Say what to write when a check and the policy's configuration kind do not belong together."""
    from conformdag.checks.registry import check_for_configuration

    check = check_for_configuration(policy.configuration.kind)
    if check is not None:
        return f"set deterministic_checks: [{check}]"
    if policy.enforcement.deterministic_checks:
        return "remove deterministic_checks, no check reads that configuration"
    return "give this policy another ID"


def validate_policy_pack(pack: PolicyPack) -> list[str]:
    """Return registry and quality-gate issues that make a pack unrunnable."""
    from conformdag.checks.evaluate import policy_configuration_issues
    from conformdag.checks.registry import CHECK_EVALUATORS
    from conformdag.gates import validate_quality_gates
    from conformdag.ruff_adapter import validate_ruff_selectors

    issues = validate_quality_gates(pack)
    for policy in pack.policies:
        issues.extend(f"{issue}, {_configuration_advice(policy)}" for issue in policy_configuration_issues(policy))
        if isinstance(policy.configuration, RuffAirConfig):
            try:
                validate_ruff_selectors(policy.configuration.rules)
            except ValueError as exc:
                issues.append(f"{policy.id}: {exc}")
        for check in policy.enforcement.deterministic_checks:
            if check not in CHECK_EVALUATORS:
                issues.append(f"{policy.id}: unknown deterministic check {check!r}, {_unknown_check_advice(check)}")
    return issues


def active_policies(pack: PolicyPack) -> list[Policy]:
    """Return only policies that are eligible for evaluation."""
    return [policy for policy in pack.policies if policy.status is LifecycleStatus.ACTIVE]
