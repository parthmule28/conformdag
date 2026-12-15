"""Shared helpers for the cli tests."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

from conformdag.models import (
    EnforcementType,
    Finding,
    FindingEvidence,
    FindingLocation,
    FindingStatus,
    RunMetadata,
    ScanReport,
    Severity,
)


def write_yaml(path: Path, payload: dict[str, Any]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        YAML(typ="safe").dump(payload, handle)  # pyright: ignore[reportUnknownMemberType]


def application_report(*, include_finding: bool = False) -> ScanReport:
    findings = (
        [
            Finding(
                policy_id="AIR-TST-001",
                policy_version="1.0.0",
                status=FindingStatus.PASS,
                severity=Severity.HIGH,
                enforcement=EnforcementType.DETERMINISTIC,
                location=FindingLocation(file=Path("dags/dag.py"), start_line=1),
                evidence=FindingEvidence(text="DAG owner='sensitive-value'", start_line=1),
                fingerprint="f" * 64,
            )
        ]
        if include_finding
        else []
    )
    return ScanReport(
        complete=True,
        result_fingerprint="application-service-fingerprint",
        findings=findings,
        issues=[],
        run=RunMetadata(
            tool_version="test",
            policy_pack_id="test-pack",
            policy_pack_version="1",
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        ),
    )
