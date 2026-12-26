"""A suppression time without an offset is read as UTC."""

import time
from collections.abc import Iterator
from datetime import datetime

import pytest

from conformdag.models import Suppression


@pytest.fixture(autouse=True)
def local_time_ahead_of_utc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Reading a time as local time would then move it on any host."""
    monkeypatch.setenv("TZ", "Etc/GMT-5")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("2027-01-31T12:30:00", "2027-01-31T12:30:00Z"),
        ("2027-01-31", "2027-01-31T00:00:00Z"),
        (datetime(2027, 1, 31, 12, 30), "2027-01-31T12:30:00Z"),
        ("2027-01-31T12:30:00Z", "2027-01-31T12:30:00Z"),
        ("2027-01-31T12:30:00+02:00", "2027-01-31T12:30:00+02:00"),
        ("2027-01-31T12:30:00-05:00", "2027-01-31T12:30:00-05:00"),
    ],
)
def test_only_a_time_without_an_offset_is_changed(written: str | datetime, read: str) -> None:
    suppression = Suppression.model_validate(
        {
            "policy_id": "P",
            "fingerprint": "f",
            "reason": "r",
            "owner": "o",
            "created_at": written,
            "expires_at": written,
        }
    )

    dumped = suppression.model_dump(mode="json")

    assert (dumped["created_at"], dumped["expires_at"]) == (read, read)
