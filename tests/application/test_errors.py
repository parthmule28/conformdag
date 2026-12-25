"""Callers catch some of these errors through their base, so the bases are part of the contract."""

import pytest

from conformdag.application import RuntimeExecutionError, ScanInputError
from conformdag.policy import PolicyValidationError
from conformdag.policy.editing import PolicyEditingError, PolicyMemberNotFoundError
from conformdag.runtime import RuntimePhaseError, RuntimeReleaseError
from conformdag.semantic import SemanticProviderError


@pytest.mark.parametrize(
    ("error_type", "caught_as"),
    [
        (ScanInputError, ValueError),
        (PolicyValidationError, ValueError),
        (PolicyEditingError, ValueError),
        (PolicyMemberNotFoundError, PolicyEditingError),
        (RuntimeExecutionError, RuntimeError),
        (RuntimePhaseError, RuntimeError),
        (RuntimeReleaseError, RuntimeError),
        (SemanticProviderError, RuntimeError),
    ],
)
def test_error_stays_catchable_through_its_base(error_type: type[Exception], caught_as: type[Exception]) -> None:
    assert issubclass(error_type, caught_as)
