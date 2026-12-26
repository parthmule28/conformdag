"""Retry settings that are not set have Airflow's defaults, and fingerprints stay as they were."""

from collections.abc import Callable
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from conformdag.models import Finding
from conformdag.scan import scan_repository


def _finding(
    root: Path, build_repository: Callable[[Path], Path], arguments: str, bounds: dict[str, object], setup: str = ""
) -> Finding:
    build_repository(root)
    (root / "dags" / "violations.py").write_text(f'{setup}EmptyOperator(task_id="t"{arguments})\n', encoding="utf-8")
    yaml = YAML(typ="safe")
    pack = yaml.load(root / "policies" / "pack.yaml")  # pyright: ignore[reportUnknownMemberType]
    for policy in pack["policies"]:
        if policy["id"] == "AIR-DET-004":
            policy["configuration"] = {"kind": "retry-bounds", "max_retries": 5, **bounds}
    with (root / "policies" / "pack.yaml").open("w", encoding="utf-8") as stream:
        yaml.dump(pack, stream)  # pyright: ignore[reportUnknownMemberType]
    [found] = [item for item in scan_repository(root).findings if item.policy_id == "AIR-DET-004"]
    return found


@pytest.mark.parametrize(
    ("arguments", "bounds", "status", "detail"),
    [
        (", retries=2", {"min_delay_seconds": 60}, "PASS", "retries=2 retry_delay=300 seconds"),
        (", retries=2", {"max_delay_seconds": 60}, "FAIL", "retries=2 retry_delay=300 seconds"),
        (", retries=2, retry_delay=None", {"min_delay_seconds": 60}, "PASS", "retries=2 retry_delay=300 seconds"),
        (", retries=None", {"allow_zero_retries": False}, "FAIL", "retries=0 retry_delay=300 seconds"),
        (", retries=None", {}, "PASS", "retries=0 retry_delay=300 seconds"),
        # A task that is never retried never waits.
        ("", {"min_delay_seconds": 600, "max_delay_seconds": 900}, "PASS", "retries=0 retry_delay=300 seconds"),
        (", retry_delay=30", {"min_delay_seconds": 60}, "FAIL", "retries=0 retry_delay=30 seconds"),
    ],
)
def test_unset_retry_settings(
    tmp_path: Path,
    build_repository: Callable[[Path], Path],
    arguments: str,
    bounds: dict[str, object],
    status: str,
    detail: str,
) -> None:
    found = _finding(tmp_path, build_repository, arguments, bounds)

    assert found.status == status
    assert found.evidence is not None and found.evidence.text.endswith(detail)


# As cdc63e7 computed them, for the same source and the same status.
EARLIER_FINGERPRINTS: list[tuple[str, dict[str, object], str, str]] = [
    (", retries=2", {}, "PASS", "fd11e0d812dbf4ce13f7617054e0dfb9d9b4b1ba42540815240c7dddfea835af"),
    (", retries=9", {}, "FAIL", "452a1aeee21190ce27b5b24b233ba2b2d980250e935dc27cacdd6b5a712dd3fe"),
    ("", {}, "PASS", "56cb49089b56fd0166b128b8b082538c8043695e6fbf41143554aae66741abbc"),
    (
        ", retries=None",
        {"allow_zero_retries": False},
        "FAIL",
        "f5029d950db4651e54ced408cfc8057854036d6d19de69cbf6d4bde9c2198605",
    ),
    (
        ", retries=2, retry_delay=None",
        {"max_delay_seconds": 60},
        "FAIL",
        "2989b92a00689d246f82fdd7d97609de4b891babc00c7dd001a6bf830a3b6d39",
    ),
]


@pytest.mark.parametrize(("arguments", "bounds", "status", "fingerprint"), EARLIER_FINGERPRINTS)
def test_the_fingerprint_does_not_change(
    tmp_path: Path,
    build_repository: Callable[[Path], Path],
    arguments: str,
    bounds: dict[str, object],
    status: str,
    fingerprint: str,
) -> None:
    found = _finding(tmp_path, build_repository, arguments, bounds)

    assert (found.status, found.fingerprint) == (status, fingerprint)


@pytest.mark.parametrize("arguments", [", retries=2, **load()", ", retries=2, default_args=load()"])
def test_a_delay_that_may_not_matter_is_read_as_before(
    tmp_path: Path, build_repository: Callable[[Path], Path], arguments: str
) -> None:
    found = _finding(tmp_path, build_repository, arguments, {"max_delay_seconds": 60})

    assert found.status == "PASS"
    assert found.evidence is not None and found.evidence.text.endswith("retry_delay=0 seconds")


def test_a_task_that_may_never_be_retried_is_not_failed_for_its_delay(
    tmp_path: Path, build_repository: Callable[[Path], Path]
) -> None:
    setup = "N = 2\nif check():\n    N = 0\n"

    found = _finding(tmp_path, build_repository, ", retries=N", {"max_delay_seconds": 60}, setup)

    assert found.status == "PASS"
