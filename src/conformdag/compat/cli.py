"""Historical CLI command forwarding."""

from pathlib import Path


def explain(policy_id: str, path: Path | None = None) -> None:
    """Backward-compatible alias for the machine-readable policy contract."""
    from conformdag.cli.policy import policy_explain

    policy_explain(policy_id, path)
