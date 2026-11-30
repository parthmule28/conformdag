"""Compatibility projections derived from the authoritative check catalogue."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Protocol


class _CheckSpec(Protocol):
    @property
    def kind(self) -> str: ...

    @property
    def legacy_policy_ids(self) -> tuple[str, ...]: ...


def derive_legacy_policy_checks(check_specs: Mapping[str, _CheckSpec]) -> dict[str, str]:
    """Derive the historical policy-ID lookup from catalogue metadata."""
    return {policy_id: spec.kind for spec in check_specs.values() for policy_id in spec.legacy_policy_ids}


def legacy_executable_check_kind(
    policy_id: str,
    legacy_policy_checks: Mapping[str, str],
    executable_check_kinds: Collection[str],
) -> str | None:
    """Resolve an executable kind for a legacy policy identifier, if present."""
    kind = legacy_policy_checks.get(policy_id)
    return kind if kind is not None and kind in executable_check_kinds else None
