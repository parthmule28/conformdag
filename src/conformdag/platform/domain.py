"""Typed scan lifecycle, trigger, and timestamp values for the platform."""

from datetime import UTC, datetime
from enum import StrEnum


class ScanStatus(StrEnum):
    """Lifecycle status persisted for a platform scan."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ScanTrigger(StrEnum):
    """Existing source that requested a platform scan."""

    DASHBOARD = "dashboard"
    DEMO = "demo"


ACTIVE_SCAN_STATUSES: frozenset[ScanStatus] = frozenset({ScanStatus.QUEUED, ScanStatus.RUNNING})
TERMINAL_SCAN_STATUSES: frozenset[ScanStatus] = frozenset(
    {ScanStatus.SUCCEEDED, ScanStatus.FAILED, ScanStatus.CANCELLED}
)


def as_utc(value: datetime) -> datetime:
    """Return the same instant in UTC, reading a timestamp without an offset as UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
