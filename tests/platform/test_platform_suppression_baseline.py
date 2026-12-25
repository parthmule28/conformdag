"""Platform suppression and baseline tests."""

import hashlib
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient
from platform_api_support import as_httpx as _as_httpx
from platform_api_support import factory, load_scan
from platform_api_support import get as _get
from platform_api_support import patch as _patch
from platform_api_support import platform_state as _platform_state
from platform_api_support import post as _post
from platform_api_support import register as _register
from platform_api_support import write_yaml as _write_yaml
from sqlalchemy import select

from conformdag.platform.db import (
    FindingRow,
    RepositoryRow,
    ScanRow,
    SuppressionRow,
    initialize_session_factory,
    new_suppression_id,
    utcnow,
)


def test_suppression_lifecycle_is_audited(client: TestClient) -> None:
    created = _post(
        client,
        "/api/v1/suppressions",
        json={
            "policy_id": "AIR-DET-001",
            "fingerprint": "a" * 64,
            "reason": "legacy DAG, remediation scheduled",
            "owner": "platform",
            "expires_at": "2027-01-01T00:00:00Z",
        },
        headers={"Authorization": "Bearer secret-token"},
    )
    assert created.status_code == 200
    suppression = created.json()
    assert suppression["source"] == "platform"

    updated = _patch(
        client,
        f"/api/v1/suppressions/{suppression['id']}",
        json={"reason": "remediation moved to Q4"},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert updated.status_code == 200
    assert updated.json()["reason"] == "remediation moved to Q4"

    listed = _get(client, "/api/v1/suppressions")
    assert [row["id"] for row in listed.json()] == [suppression["id"]]


def test_baseline_set_and_listed(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(
            ScanRow(
                id="scan1",
                repository_id=repository_id,
                status="succeeded",
                complete=True,
                result_fingerprint="f" * 64,
            )
        )
        session.commit()

    response = _as_httpx(client).put(
        f"/api/v1/repos/{repository_id}/baseline",
        json={"scan_id": "scan1"},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert response.status_code == 200

    listed = _get(client, "/api/v1/repos").json()
    repo = next(row for row in listed if row["id"] == repository_id)
    assert repo["baseline_scan_id"] == "scan1"


def test_baseline_rejects_scan_from_another_repository(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(
            ScanRow(id="scan9", repository_id="somewhere-else", status="succeeded", result_fingerprint="f" * 64)
        )
        session.commit()

    response = _as_httpx(client).put(
        f"/api/v1/repos/{repository_id}/baseline",
        json={"scan_id": "scan9"},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert response.status_code == 404


def test_baseline_eligibility_rejects_ineligible_scans(platform_env: str) -> None:
    from conformdag.platform.db import eligible_baseline

    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(RepositoryRow(id="repo2", name="other", path="."))
        session.add(ScanRow(id="scan-ok", repository_id="repo1", status="succeeded", complete=True))
        for status in ("queued", "running", "failed", "cancelled"):
            session.add(ScanRow(id=f"scan-{status}", repository_id="repo1", status=status, complete=True))
        session.add(ScanRow(id="scan-incomplete", repository_id="repo1", status="succeeded", complete=False))
        session.add(ScanRow(id="scan-null-complete", repository_id="repo1", status="succeeded"))
        session.add(ScanRow(id="scan-elsewhere", repository_id="repo2", status="succeeded", complete=True))
        session.commit()

        assert eligible_baseline(session, "repo1", "scan-ok") is not None
        for scan_id in (
            "scan-queued",
            "scan-running",
            "scan-failed",
            "scan-cancelled",
            "scan-incomplete",
            "scan-null-complete",
            "scan-elsewhere",
            "scan-missing",
        ):
            assert eligible_baseline(session, "repo1", scan_id) is None


@pytest.mark.parametrize(
    ("status", "complete"),
    [("queued", None), ("running", None), ("failed", None), ("cancelled", None), ("succeeded", False)],
)
def test_baseline_eligibility_rejects_queued_failed_cancelled_and_incomplete_scans(
    client: TestClient, tmp_path: Path, status: str, complete: bool | None
) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(ScanRow(id="scan1", repository_id=repository_id, status=status, complete=complete))
        session.commit()

    response = _as_httpx(client).put(
        f"/api/v1/repos/{repository_id}/baseline",
        json={"scan_id": "scan1"},
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 409
    with _platform_state(client)[0]() as session:
        repository = session.get(RepositoryRow, repository_id)
        assert repository is not None
        assert repository.baseline_scan_id is None


def _seed_error_scan(platform_env: str, tmp_path: Path) -> str:
    """Seed one repository whose single task carries an unresolved retry value."""
    (tmp_path / "standards").mkdir(parents=True)
    document = tmp_path / "standards/dag-authoring.md"
    document.write_text("# DAG Authoring Standards\n\n## Execution safety\n", encoding="utf-8")
    content_hash = hashlib.sha256(document.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    (tmp_path / "dags").mkdir()
    (tmp_path / "dags/dynamic.py").write_text(
        "from airflow.decorators import task\n"
        "from airflow import DAG\n"
        "\n"
        "with DAG(dag_id='dynamic'):\n"
        "    @task(retries=RETRIES)\n"
        "    def work(): ...\n",
        encoding="utf-8",
    )
    pack: dict[str, Any] = {
        "schema_version": "1",
        "id": "unresolved",
        "version": "1",
        "quality_gates": [{"id": "default", "rules": [{"type": "max-findings", "count": 0}]}],
        "policies": [
            {
                "id": "AIR-DET-004",
                "title": "Task retries are bounded",
                "version": "1.0.0",
                "status": "ACTIVE",
                "severity": "medium",
                "airflow_profiles": ["3.3.0"],
                "ownership": {"owner": "platform"},
                "source": {
                    "document": "standards/dag-authoring.md",
                    "section": "Execution safety",
                    "content_hash": content_hash,
                },
                "invariant": "Retry count and delay remain within policy bounds.",
                "enforcement": {"type": "deterministic", "deterministic_checks": ["retry-bounds"]},
                "configuration": {
                    "kind": "retry-bounds",
                    "min_retries": 0,
                    "max_retries": 5,
                    "min_delay_seconds": 0,
                    "max_delay_seconds": 3600,
                    "allow_zero_retries": True,
                },
            }
        ],
    }
    _write_yaml(tmp_path / "pack.yaml", pack)
    (tmp_path / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")

    session_factory = factory(platform_env)
    with session_factory() as session:
        session.add(
            RepositoryRow(
                id="repo-unresolved",
                name="unresolved",
                path=str(tmp_path),
                policy_pack=str(tmp_path / "pack.yaml"),
            )
        )
        scan = ScanRow(id="scan1", repository_id="repo-unresolved", status="running")
        session.add(scan)
        session.commit()
        return scan.id


def _add_platform_suppression(
    platform_env: str, template_scan_id: str, follow_up_scan_id: str, *, expires_at: datetime
) -> None:
    """Suppress the error finding of one scan and queue a follow-up scan."""
    with factory(platform_env)() as session:
        finding = session.scalars(select(FindingRow).where(FindingRow.scan_id == template_scan_id)).one()
        session.add(
            SuppressionRow(
                id=new_suppression_id(),
                policy_id=finding.policy_id,
                fingerprint=finding.fingerprint,
                reason="dynamic retry remediation scheduled",
                owner="platform",
                expires_at=expires_at,
            )
        )
        session.add(ScanRow(id=follow_up_scan_id, repository_id="repo-unresolved", status="running"))
        session.commit()


def test_platform_suppression_waives_error_before_gate_and_completion(platform_env: str, tmp_path: Path) -> None:
    from conformdag.platform.runner import execute_scan

    scan_id = _seed_error_scan(platform_env, tmp_path)

    assert execute_scan(scan_id, platform_env) == 1
    first = load_scan(platform_env, scan_id)
    assert first.error is not None and "EVALUATION_ERROR" in first.error

    _add_platform_suppression(platform_env, scan_id, "scan2", expires_at=utcnow() + timedelta(days=1))

    assert execute_scan("scan2", platform_env) == 0

    with factory(platform_env)() as session:
        suppressed = session.scalars(select(FindingRow).where(FindingRow.scan_id == "scan2")).one()
        assert suppressed.suppressed is True
        scan = session.get(ScanRow, "scan2")
        assert scan is not None and scan.status == "succeeded"
        assert scan.complete is True
        assert scan.report_json is not None
        assert scan.report_json["complete"] is True
        issues = cast("list[dict[str, object]]", scan.report_json["issues"])
        assert not any(issue["fatal"] for issue in issues)
        gate = scan.report_json.get("gate_result")
        assert isinstance(gate, dict)
        assert gate["passed"] is True


def test_platform_suppression_preserves_unrelated_parse_failure(platform_env: str, tmp_path: Path) -> None:
    from conformdag.platform.runner import execute_scan

    scan_id = _seed_error_scan(platform_env, tmp_path)
    assert execute_scan(scan_id, platform_env) == 1

    (tmp_path / "dags/broken.py").write_text("def broken(:\n", encoding="utf-8")
    _add_platform_suppression(platform_env, scan_id, "scan-with-parse-error", expires_at=utcnow() + timedelta(days=1))

    assert execute_scan("scan-with-parse-error", platform_env) == 1

    scan = load_scan(platform_env, "scan-with-parse-error")
    assert scan.status == "failed"
    assert scan.complete is False
    assert scan.report_json is not None
    assert scan.report_json["complete"] is False
    assert scan.report_json.get("gate_result") is None
    issues = cast("list[dict[str, object]]", scan.report_json["issues"])
    assert any(issue["code"] == "PARSE_ERROR" and issue["fatal"] for issue in issues)
    assert not any(issue["code"] == "EVALUATION_ERROR" and issue["fatal"] for issue in issues)
    findings = cast("list[dict[str, object]]", scan.report_json["findings"])
    assert any(finding["suppressed"] is True for finding in findings)


def test_expired_platform_suppression_does_not_waive_error(platform_env: str, tmp_path: Path) -> None:
    from conformdag.platform.runner import execute_scan

    scan_id = _seed_error_scan(platform_env, tmp_path)

    assert execute_scan(scan_id, platform_env) == 1

    _add_platform_suppression(platform_env, scan_id, "scan3", expires_at=utcnow() - timedelta(days=1))

    assert execute_scan("scan3", platform_env) == 1

    with factory(platform_env)() as session:
        scan = session.get(ScanRow, "scan3")
        assert scan is not None and scan.status == "failed"
        assert scan.complete is False
        assert scan.report_json is not None
        assert scan.report_json["complete"] is False
        assert scan.report_json.get("gate_result") is None
        issues = cast("list[dict[str, object]]", scan.report_json["issues"])
        assert any(issue["code"] == "EVALUATION_ERROR" and issue["fatal"] for issue in issues)


def test_suppression_identity_is_unique(client: TestClient) -> None:
    payload = {
        "policy_id": "AIR-DET-001",
        "fingerprint": "u" * 64,
        "reason": "duplicate test",
        "owner": "platform",
        "expires_at": "2027-01-01T00:00:00Z",
    }
    headers = {"Authorization": "Bearer secret-token"}

    first = _post(client, "/api/v1/suppressions", json=payload, headers=headers)
    second = _post(client, "/api/v1/suppressions", json=payload, headers=headers)

    assert first.status_code == 200
    assert second.status_code == 409


_EXPIRY_INPUTS = pytest.mark.parametrize(
    "sent",
    [
        "2030-06-01T12:00:00.125000Z",
        "2030-06-01T17:30:00.125000+05:30",
        "2030-06-01T04:00:00.125000-08:00",
        "2030-06-01T12:00:00.125000",
    ],
    ids=["utc", "positive-offset", "negative-offset", "no-offset-means-utc"],
)


def _stored_expiry(client: TestClient) -> datetime:
    """Read the only stored expiry back, treating an offset-less timestamp as UTC."""
    (row,) = _get(client, "/api/v1/suppressions").json()
    value = datetime.fromisoformat(row["expires_at"])
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _create_suppression(client: TestClient, expires_at: str) -> httpx.Response:
    return _post(
        client,
        "/api/v1/suppressions",
        json={
            "policy_id": "AIR-DET-001",
            "fingerprint": "e" * 64,
            "reason": "expiry normalization",
            "owner": "platform",
            "expires_at": expires_at,
        },
        headers={"Authorization": "Bearer secret-token"},
    )


@_EXPIRY_INPUTS
def test_created_suppression_expiry_keeps_its_instant(client: TestClient, sent: str) -> None:
    created = _create_suppression(client, sent)

    assert created.status_code == 200
    assert created.json()["expires_at"] == "2030-06-01T12:00:00.125000Z"
    assert _stored_expiry(client) == datetime(2030, 6, 1, 12, 0, 0, 125000, tzinfo=UTC)


@_EXPIRY_INPUTS
def test_edited_suppression_expiry_keeps_its_instant(client: TestClient, sent: str) -> None:
    created = _create_suppression(client, "2029-01-01T00:00:00Z")

    updated = _patch(
        client,
        f"/api/v1/suppressions/{created.json()['id']}",
        json={"expires_at": sent},
        headers={"Authorization": "Bearer secret-token"},
    )

    assert updated.status_code == 200
    assert _stored_expiry(client) == datetime(2030, 6, 1, 12, 0, 0, 125000, tzinfo=UTC)


@pytest.mark.parametrize("sent", ["9999-12-31T23:59:59-08:00", "0001-01-01T00:00:00+05:30"])
def test_suppression_expiry_outside_the_utc_range_is_rejected(client: TestClient, sent: str) -> None:
    rejected = _create_suppression(client, sent)

    assert rejected.status_code == 422
    assert rejected.json()["detail"][0]["loc"] == ["body", "expires_at"]
    assert _get(client, "/api/v1/suppressions").json() == []


@pytest.mark.parametrize(
    ("offset_hours", "remaining_hours", "exit_code"),
    [(5.5, -1, 1), (-8, 1, 0)],
    ids=["expired-positive-offset-does-not-waive", "active-negative-offset-waives"],
)
def test_scan_honors_the_instant_of_an_offset_expiry(
    client: TestClient,
    platform_env: str,
    tmp_path: Path,
    offset_hours: float,
    remaining_hours: int,
    exit_code: int,
) -> None:
    from conformdag.platform.runner import execute_scan

    scan_id = _seed_error_scan(platform_env, tmp_path)
    assert execute_scan(scan_id, platform_env) == 1
    with factory(platform_env)() as session:
        finding = session.scalars(select(FindingRow).where(FindingRow.scan_id == scan_id)).one()
        policy_id, fingerprint = finding.policy_id, finding.fingerprint
        session.add(ScanRow(id="offset-scan", repository_id="repo-unresolved", status="running"))
        session.commit()
    expires_at = (utcnow() + timedelta(hours=remaining_hours)).astimezone(timezone(timedelta(hours=offset_hours)))

    created = _post(
        client,
        "/api/v1/suppressions",
        json={
            "policy_id": policy_id,
            "fingerprint": fingerprint,
            "reason": "offset expiry",
            "owner": "platform",
            "expires_at": expires_at.isoformat(),
        },
        headers={"Authorization": "Bearer secret-token"},
    )

    assert created.status_code == 200
    assert execute_scan("offset-scan", platform_env) == exit_code
