"""Platform scan transitions, history, findings, and export tests."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, NoReturn

import pytest
from fastapi.testclient import TestClient
from platform_api_support import get as _get
from platform_api_support import only_scan, seed_stale_running_scan
from platform_api_support import platform_state as _platform_state
from platform_api_support import post as _post
from platform_api_support import register as _register

from conformdag.models import (
    EnforcementType,
    Finding,
    FindingLocation,
    FindingStatus,
    RemediationAction,
    RemediationPayload,
    RemediationTarget,
    RunMetadata,
    ScanReport,
    Severity,
)
from conformdag.platform.db import (
    FindingRow,
    RepositoryRow,
    ScanRow,
    claim_queued_scan,
    heartbeat_running_scan,
    initialize_session_factory,
    prune_scan_artifact,
    stale_running_cutoff,
    transition_running_scan,
    transition_scan_to_cancelled,
)
from conformdag.platform.domain import ScanStatus


def test_register_and_trigger_scan_lifecycle(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)

    triggered = _post(
        client,
        f"/api/v1/repos/{repository_id}/scans",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert triggered.status_code == 200
    assert triggered.json()["status"] == "queued"
    scan_id = triggered.json()["scan_id"]

    factory, _ = _platform_state(client)
    with factory() as session:
        scan = session.get(ScanRow, scan_id)
        assert scan is not None and scan.status == "queued" and scan.trigger == "dashboard"

    history = _get(client, f"/api/v1/repos/{repository_id}/scans")
    assert [row["scan_id"] for row in history.json()] == [scan_id]

    cancelled = _post(
        client,
        f"/api/v1/scans/{scan_id}/cancel",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert cancelled.status_code == 200
    assert _get(client, f"/api/v1/scans/{scan_id}").json()["status"] == "cancelled"


def test_abandoned_running_scan_is_reclaimed_within_attempt_budget(platform_env: str) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        repository = RepositoryRow(id="repo1", name="r", path=".")
        session.add(repository)
        session.add(
            ScanRow(
                id="scan1",
                repository_id="repo1",
                status="running",
                claimed_at=datetime.now(UTC) - timedelta(hours=2),
                attempts=1,
            )
        )
        session.commit()

        claimed = claim_queued_scan(session, stale_running_cutoff(600), max_attempts=3)

        assert claimed is not None
        assert claimed.id == "scan1"
        assert claimed.attempts == 2


def test_abandoned_scan_fails_after_attempt_budget(platform_env: str) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        repository = RepositoryRow(id="repo1", name="r", path=".")
        session.add(repository)
        session.add(
            ScanRow(
                id="scan1",
                repository_id="repo1",
                status="running",
                claimed_at=datetime.now(UTC) - timedelta(hours=2),
                attempts=3,
            )
        )
        session.commit()

        claimed = claim_queued_scan(session, stale_running_cutoff(600), max_attempts=3)

        assert claimed is None
        scan = session.get(ScanRow, "scan1")
        assert scan is not None
        assert scan.status == "failed"
        assert scan.error is not None and "abandoned" in scan.error


@pytest.mark.parametrize(
    ("target", "requeue"),
    [
        (ScanStatus.QUEUED, True),
        (ScanStatus.SUCCEEDED, False),
        (ScanStatus.FAILED, False),
    ],
)
def test_running_scan_accepts_valid_transition_targets(platform_env: str, target: ScanStatus, requeue: bool) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running", attempts=1))
        session.commit()

    with factory() as session:
        assert transition_running_scan(session, "scan1", target, requeue=requeue, expected_attempt=1) is True

    scan = only_scan(platform_env)
    assert scan.status == target.value
    assert (scan.finished_at is None) is requeue


@pytest.mark.parametrize(
    ("target", "requeue"),
    [
        (ScanStatus.QUEUED, False),
        (ScanStatus.SUCCEEDED, True),
        (ScanStatus.FAILED, True),
        (ScanStatus.RUNNING, False),
        (ScanStatus.RUNNING, True),
        (ScanStatus.CANCELLED, False),
        (ScanStatus.CANCELLED, True),
    ],
)
def test_running_scan_rejects_incompatible_transition_targets(
    platform_env: str, target: ScanStatus, requeue: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running", attempts=1))
        session.commit()

    with factory() as session:

        def fail_on_execute(*_args: Any, **_kwargs: Any) -> NoReturn:
            pytest.fail("invalid transition must be rejected before SQL")

        monkeypatch.setattr(session, "execute", fail_on_execute)
        with pytest.raises(ValueError):
            transition_running_scan(session, "scan1", target, requeue=requeue, expected_attempt=1)

    assert only_scan(platform_env).status == "running"


@pytest.mark.parametrize("status", [ScanStatus.SUCCEEDED, ScanStatus.FAILED, ScanStatus.CANCELLED])
def test_terminal_scan_cannot_be_cancelled_or_transitioned(platform_env: str, status: ScanStatus) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status=status.value, attempts=1))
        session.commit()

    with factory() as session:
        assert transition_scan_to_cancelled(session, "scan1") is False
    with factory() as session:
        assert transition_running_scan(session, "scan1", ScanStatus.FAILED, expected_attempt=1) is False

    assert only_scan(platform_env).status == status.value


def test_cancel_transition_loser_rolls_back_pending_changes(platform_env: str) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running", attempts=1))
        session.commit()

    with factory() as session:
        assert transition_scan_to_cancelled(session, "scan1") is True

    with factory() as session:
        scan = session.get(ScanRow, "scan1")
        assert scan is not None
        scan.error = "stale worker result"
        assert transition_scan_to_cancelled(session, "scan1") is False

    scan = only_scan(platform_env)
    assert scan.status == ScanStatus.CANCELLED.value
    assert scan.error is None


def test_stale_worker_claim_cannot_refresh_or_finish_reclaimed_scan(platform_env: str) -> None:
    scan_id = seed_stale_running_scan(platform_env, attempts=1)
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        reclaimed = claim_queued_scan(session, stale_running_cutoff(600), max_attempts=3)
        assert reclaimed is not None
        assert reclaimed.id == scan_id
        assert reclaimed.attempts == 2
        session.commit()

    with factory() as session:
        assert heartbeat_running_scan(session, scan_id, 1) is False
    with factory() as session:
        assert transition_running_scan(session, scan_id, ScanStatus.SUCCEEDED, expected_attempt=1) is False
    with factory() as session:
        assert heartbeat_running_scan(session, scan_id, 2) is True

    scan = only_scan(platform_env)
    assert scan.status == "running"
    assert scan.attempts == 2


def test_cancel_transition_has_one_winner(platform_env: str) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running"))
        session.commit()

    with factory() as session:
        assert transition_scan_to_cancelled(session, "scan1") is True
    with factory() as session:
        assert transition_scan_to_cancelled(session, "scan1") is False

    assert only_scan(platform_env).status == "cancelled"


def test_findings_endpoint_filters_by_status(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    scan_id = _post(
        client,
        f"/api/v1/repos/{repository_id}/scans",
        headers={"Authorization": "Bearer secret-token"},
    ).json()["scan_id"]
    factory, _ = _platform_state(client)
    with factory() as session:
        scan = session.get(ScanRow, scan_id)
        assert scan is not None
        scan.report_json = {"report_version": "2", "complete": True, "result_fingerprint": "0" * 64}
        session.add(
            FindingRow(
                scan_id=scan_id,
                repository_id=repository_id,
                policy_id="AIR-DET-001",
                policy_version="1.0.0",
                status="FAIL",
                severity="high",
                file_path="dags/x.py",
                start_line=3,
                fingerprint="b" * 64,
            )
        )
        session.commit()

    failing = _get(client, f"/api/v1/scans/{scan_id}/findings?status=fail")
    assert [row["policy_id"] for row in failing.json()] == ["AIR-DET-001"]
    passing = _get(client, f"/api/v1/scans/{scan_id}/findings?status=pass")
    assert passing.json() == []


def test_findings_endpoint_paginates(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(ScanRow(id="scan1", repository_id=repository_id, status="succeeded", result_fingerprint="f" * 64))
        for index in range(3):
            session.add(
                FindingRow(
                    scan_id="scan1",
                    repository_id=repository_id,
                    policy_id="AIR-DET-001",
                    policy_version="1.0.0",
                    status="FAIL",
                    severity="high",
                    file_path=f"dags/f{index}.py",
                    start_line=index + 1,
                    fingerprint=f"{index:064d}",
                    suppressed=False,
                )
            )
        session.commit()

    page_one = _get(client, "/api/v1/scans/scan1/findings?limit=2").json()
    page_two = _get(client, "/api/v1/scans/scan1/findings?limit=2&offset=2").json()

    assert len(page_one) == 2
    assert len(page_two) == 1
    assert page_one[0]["file_path"] == "dags/f0.py"
    assert page_two[0]["file_path"] == "dags/f2.py"


def test_findings_endpoint_rejects_bad_limit(client: TestClient) -> None:
    response = _get(client, "/api/v1/scans/anything/findings?limit=0")
    assert response.status_code == 422


def test_scan_history_endpoint_paginates(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        for index in range(3):
            session.add(
                ScanRow(
                    id=f"scan{index}",
                    repository_id=repository_id,
                    status="succeeded",
                    created_at=datetime(2026, 1, index + 1, tzinfo=UTC),
                )
            )
        session.commit()

    page_one = _get(client, f"/api/v1/repos/{repository_id}/scans?limit=2").json()
    page_two = _get(client, f"/api/v1/repos/{repository_id}/scans?limit=2&offset=2").json()

    assert [row["scan_id"] for row in page_one] == ["scan2", "scan1"]
    assert [row["scan_id"] for row in page_two] == ["scan0"]


def test_scan_history_emits_complete_and_gate_passed(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(
            ScanRow(
                id="scan-summarized",
                repository_id=repository_id,
                status="succeeded",
                complete=True,
                result_fingerprint="e" * 64,
                report_json={"report_version": "2", "complete": True, "gate_result": {"passed": True}},
            )
        )
        session.commit()

    entry = next(
        row
        for row in _get(client, f"/api/v1/repos/{repository_id}/scans").json()
        if row["scan_id"] == "scan-summarized"
    )

    assert entry["status"] == "succeeded"
    assert entry["complete"] is True
    assert entry["gate_passed"] is True
    assert entry["artifact_available"] is True


def test_scan_history_marks_pruned_artifacts_unavailable(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(
            ScanRow(
                id="scan-pruned",
                repository_id=repository_id,
                status="succeeded",
                complete=True,
                result_fingerprint="p" * 64,
                report_json=None,
            )
        )
        session.commit()

    entry = next(
        row for row in _get(client, f"/api/v1/repos/{repository_id}/scans").json() if row["scan_id"] == "scan-pruned"
    )

    assert entry["artifact_available"] is False


def test_scan_history_returns_total_and_deterministic_tie_order(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        same_time = datetime(2026, 3, 1, tzinfo=UTC)
        for scan_id in ("scan-b", "scan-a", "scan-c"):
            session.add(
                ScanRow(
                    id=scan_id,
                    repository_id=repository_id,
                    status="succeeded",
                    created_at=same_time,
                )
            )
        session.commit()

    response = _get(client, f"/api/v1/repos/{repository_id}/scans?limit=2")

    assert response.headers["X-Total-Count"] == "3"
    assert [row["scan_id"] for row in response.json()] == ["scan-c", "scan-b"]


@pytest.mark.parametrize(
    "query",
    [
        "severity=high",
        "policy_id=AIR-TST-001",
        "file_path=dags/example.py",
        "suppressed=true",
        "baseline_status=new",
    ],
)
def test_findings_endpoint_filters_and_paginates(client: TestClient, tmp_path: Path, query: str) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(
            ScanRow(
                id="baseline-scan",
                repository_id=repository_id,
                status="succeeded",
                complete=True,
                result_fingerprint="b" * 64,
            )
        )
        session.add(ScanRow(id="scan1", repository_id=repository_id, status="succeeded"))
        repository = session.get(RepositoryRow, repository_id)
        assert repository is not None
        repository.baseline_scan_id = "baseline-scan"
        for index, fingerprint in enumerate(("1" * 64, "2" * 64)):
            session.add(
                FindingRow(
                    scan_id="scan1",
                    repository_id=repository_id,
                    policy_id="AIR-TST-001",
                    policy_version="1.0.0",
                    status="FAIL",
                    severity="high",
                    file_path="dags/example.py",
                    start_line=index + 1,
                    fingerprint=fingerprint,
                    suppressed=True,
                )
            )
        for fingerprint in ("3" * 64, "4" * 64):
            session.add(
                FindingRow(
                    scan_id="baseline-scan",
                    repository_id=repository_id,
                    policy_id="AIR-TST-001",
                    policy_version="1.0.0",
                    status="FAIL",
                    severity="high",
                    file_path="dags/example.py",
                    start_line=1,
                    fingerprint=fingerprint,
                    suppressed=True,
                )
            )
            session.add(
                FindingRow(
                    scan_id="scan1",
                    repository_id=repository_id,
                    policy_id="AIR-OTHER-001",
                    policy_version="1.0.0",
                    status="PASS",
                    severity="medium",
                    file_path="dags/other.py",
                    start_line=9,
                    fingerprint=fingerprint,
                    suppressed=False,
                )
            )
        session.commit()

    unpaginated = _get(client, f"/api/v1/scans/scan1/findings?{query}")
    paginated = _get(client, f"/api/v1/scans/scan1/findings?{query}&limit=1&offset=1")

    assert unpaginated.headers["X-Total-Count"] == "2"
    assert [row["fingerprint"] for row in unpaginated.json()] == ["1" * 64, "2" * 64]
    assert paginated.headers["X-Total-Count"] == "2"
    assert [row["fingerprint"] for row in paginated.json()] == ["2" * 64]


def test_findings_baseline_filter_returns_no_false_new_rows_without_baseline(
    client: TestClient, tmp_path: Path
) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(ScanRow(id="ineligible-scan", repository_id=repository_id, status="queued"))
        session.add(ScanRow(id="scan1", repository_id=repository_id, status="succeeded"))
        repository = session.get(RepositoryRow, repository_id)
        assert repository is not None
        repository.baseline_scan_id = "ineligible-scan"
        session.add(
            FindingRow(
                scan_id="scan1",
                repository_id=repository_id,
                policy_id="AIR-TST-001",
                policy_version="1.0.0",
                status="FAIL",
                severity="high",
                file_path="dags/example.py",
                start_line=1,
                fingerprint="e" * 64,
                suppressed=False,
            )
        )
        session.commit()

    for query in ("baseline_status=new", "baseline_status=existing"):
        response = _get(client, f"/api/v1/scans/scan1/findings?{query}")
        assert response.json() == []
        assert response.headers["X-Total-Count"] == "0"

    labeled = _get(client, "/api/v1/scans/scan1/findings")
    assert labeled.json()[0]["baseline_status"] is None


@pytest.mark.parametrize("bad_query", ["limit=0", "limit=501", "offset=-1"])
def test_findings_endpoint_rejects_invalid_pagination_params(client: TestClient, bad_query: str) -> None:
    response = _get(client, f"/api/v1/scans/scan1/findings?{bad_query}")

    assert response.status_code == 422


@pytest.mark.parametrize("bad_query", ["limit=0", "limit=501", "offset=-1"])
def test_scan_history_endpoint_rejects_invalid_pagination_params(client: TestClient, bad_query: str) -> None:
    response = _get(client, f"/api/v1/repos/repo1/scans?{bad_query}")

    assert response.status_code == 422


def test_findings_endpoint_labels_findings_against_repository_baseline(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(
            ScanRow(
                id="baseline-scan",
                repository_id=repository_id,
                status="succeeded",
                complete=True,
                result_fingerprint="b" * 64,
            )
        )
        session.add(
            ScanRow(
                id="current-scan",
                repository_id=repository_id,
                status="succeeded",
                result_fingerprint="c" * 64,
            )
        )
        repository = session.get(RepositoryRow, repository_id)
        assert repository is not None
        repository.baseline_scan_id = "baseline-scan"
        session.add(
            FindingRow(
                scan_id="baseline-scan",
                repository_id=repository_id,
                policy_id="AIR-DET-001",
                policy_version="1.0.0",
                status="FAIL",
                severity="high",
                file_path="dags/existing.py",
                start_line=1,
                fingerprint="e" * 64,
                suppressed=False,
            )
        )
        session.add_all(
            [
                FindingRow(
                    scan_id="current-scan",
                    repository_id=repository_id,
                    policy_id="AIR-DET-001",
                    policy_version="1.0.0",
                    status="FAIL",
                    severity="high",
                    file_path="dags/existing.py",
                    start_line=1,
                    fingerprint="e" * 64,
                    suppressed=False,
                ),
                FindingRow(
                    scan_id="current-scan",
                    repository_id=repository_id,
                    policy_id="AIR-DET-001",
                    policy_version="1.0.0",
                    status="FAIL",
                    severity="high",
                    file_path="dags/new.py",
                    start_line=1,
                    fingerprint="n" * 64,
                    suppressed=False,
                ),
            ]
        )
        session.commit()

    findings = _get(client, "/api/v1/scans/current-scan/findings").json()

    assert {row["fingerprint"]: row["baseline_status"] for row in findings} == {
        "e" * 64: "existing",
        "n" * 64: "new",
    }


def test_findings_endpoint_uses_null_baseline_status_without_usable_baseline(
    client: TestClient, tmp_path: Path
) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(ScanRow(id="current-scan", repository_id=repository_id, status="succeeded"))
        repository = session.get(RepositoryRow, repository_id)
        assert repository is not None
        repository.baseline_scan_id = "missing-baseline"
        session.add(
            FindingRow(
                scan_id="current-scan",
                repository_id=repository_id,
                policy_id="AIR-DET-001",
                policy_version="1.0.0",
                status="FAIL",
                severity="high",
                file_path="dags/finding.py",
                start_line=1,
                fingerprint="e" * 64,
                suppressed=False,
            )
        )
        session.commit()

    findings = _get(client, "/api/v1/scans/current-scan/findings").json()

    assert findings[0]["baseline_status"] is None


def test_finding_payload_emits_positions_fix_and_baseline_status(
    client: TestClient, platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conformdag.platform.runner import execute_scan

    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        repository = session.get(RepositoryRow, repository_id)
        assert repository is not None
        repository.policy_pack = str(tmp_path / "pack.yaml")
        session.commit()

    def fake_scan_repository(
        repository_root: Path,
        policy_pack: Path | None = None,
        **kwargs: Any,
    ) -> ScanReport:
        _ = repository_root, policy_pack, kwargs
        return ScanReport(
            complete=True,
            result_fingerprint="a" * 64,
            run=RunMetadata(
                tool_version="test",
                policy_pack_id="test-pack",
                policy_pack_version="1.0.0",
                timestamp=datetime.now(UTC),
            ),
            findings=[
                Finding(
                    policy_id="AIR-DET-001",
                    policy_version="1.0.0",
                    status=FindingStatus.FAIL,
                    severity=Severity.HIGH,
                    enforcement=EnforcementType.DETERMINISTIC,
                    location=FindingLocation(file=Path("dags/x.py"), start_line=3, end_line=7),
                    explanation="missing owner",
                    remediation="set an owner",
                    fix=RemediationPayload(
                        fix_kind="set-kwarg",
                        action=RemediationAction.SET_KWARG,
                        kwarg="owner",
                        target=RemediationTarget(line=3),
                        value="data-platform",
                    ),
                    fingerprint="c" * 64,
                )
            ],
        )

    monkeypatch.setattr("conformdag.application.scan.scan_repository", fake_scan_repository)
    with _platform_state(client)[0]() as session:
        session.add(ScanRow(id="scan-positions", repository_id=repository_id, status="running"))
        session.add(
            ScanRow(
                id="baseline-scan",
                repository_id=repository_id,
                status="succeeded",
                complete=True,
                result_fingerprint="b" * 64,
            )
        )
        session.add(
            FindingRow(
                scan_id="baseline-scan",
                repository_id=repository_id,
                policy_id="AIR-DET-001",
                policy_version="1.0.0",
                status="FAIL",
                severity="high",
                file_path="dags/old.py",
                start_line=1,
                fingerprint="b" * 64,
            )
        )
        repository = session.get(RepositoryRow, repository_id)
        assert repository is not None
        repository.baseline_scan_id = "baseline-scan"
        session.commit()

    assert execute_scan("scan-positions", platform_env) == 0

    finding = _get(client, "/api/v1/scans/scan-positions/findings").json()[0]

    assert finding["start_line"] == 3
    assert finding["end_line"] == 7
    assert finding["fix"] == {
        "fix_kind": "set-kwarg",
        "action": "set-kwarg",
        "kwarg": "owner",
        "target": {"line": 3, "column": 0, "enclosing": None, "node": "statement"},
        "value": "data-platform",
        "hint": None,
    }
    assert finding["baseline_status"] == "new"


def test_finding_payload_keeps_legacy_rows_readable_without_end_line(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(ScanRow(id="scan-legacy", repository_id=repository_id, status="succeeded"))
        session.add(
            FindingRow(
                scan_id="scan-legacy",
                repository_id=repository_id,
                policy_id="AIR-DET-001",
                policy_version="1.0.0",
                status="FAIL",
                severity="high",
                file_path="dags/legacy.py",
                start_line=9,
                fingerprint="d" * 64,
            )
        )
        session.commit()

    finding = _get(client, "/api/v1/scans/scan-legacy/findings").json()[0]

    assert finding["start_line"] == 9
    assert finding["end_line"] is None


@pytest.mark.parametrize("report_version", ["1", "2"], ids=("report-v1", "report-v2"))
def test_export_json_is_byte_compatible_with_stored_report(
    client: TestClient,
    tmp_path: Path,
    report_version: Literal["1", "2"],
) -> None:
    repository_id = _register(client, tmp_path)
    scan_id = _post(
        client,
        f"/api/v1/repos/{repository_id}/scans",
        headers={"Authorization": "Bearer secret-token"},
    ).json()["scan_id"]
    factory, _ = _platform_state(client)
    stored = ScanReport(
        report_version=report_version,
        complete=True,
        result_fingerprint="c" * 64,
        run=RunMetadata(
            tool_version="test",
            policy_pack_id="test-pack",
            policy_pack_version="1.0.0",
            timestamp=datetime.now(UTC),
        ),
    )
    with factory() as session:
        scan = session.get(ScanRow, scan_id)
        assert scan is not None
        scan.report_json = stored.model_dump(mode="json")
        scan.result_fingerprint = stored.result_fingerprint
        scan.complete = True
        scan.status = "succeeded"
        session.commit()

    exported = _get(client, f"/api/v1/scans/{scan_id}/export/json")
    assert exported.status_code == 200
    assert json.loads(exported.text)["result_fingerprint"] == "c" * 64
    assert exported.content == (stored.model_dump_json(indent=2) + "\n").encode()
    sarif = _get(client, f"/api/v1/scans/{scan_id}/export/sarif")
    assert sarif.status_code == 200
    assert json.loads(sarif.text)["version"] == "2.1.0"
    assert sarif.headers["content-type"].startswith("application/sarif+json")
    from conformdag.reporting import render_html, render_sarif

    assert sarif.content == (json.dumps(render_sarif(stored), indent=2, sort_keys=True) + "\n").encode()
    html = _get(client, f"/api/v1/scans/{scan_id}/export/html")
    assert html.status_code == 200
    assert html.headers["content-type"].startswith("text/html")
    assert html.content == render_html(stored, include_evidence=True).encode()

    with factory() as session:
        prune_scan_artifact(session, scan_id)
        session.commit()
    for url in (f"/api/v1/scans/{scan_id}/report", f"/api/v1/scans/{scan_id}/export/html"):
        unavailable = _get(client, url)
        assert unavailable.status_code == 404
        assert unavailable.json() == {"detail": "scan report not available"}
    missing = _get(client, "/api/v1/scans/missing/export/json")
    assert missing.status_code == 404
    assert missing.json() == {"detail": "scan report not available"}


def test_cancel_terminal_scan_conflicts(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    scan_id = _post(
        client,
        f"/api/v1/repos/{repository_id}/scans",
        headers={"Authorization": "Bearer secret-token"},
    ).json()["scan_id"]
    factory, _ = _platform_state(client)
    with factory() as session:
        scan = session.get(ScanRow, scan_id)
        assert scan is not None
        scan.status = "succeeded"
        session.commit()

    response = _post(
        client,
        f"/api/v1/scans/{scan_id}/cancel",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert response.status_code == 409


def test_scan_status_includes_gate_passed(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(
            ScanRow(
                id="scan-null-gate",
                repository_id=repository_id,
                status="succeeded",
                report_json={"report_version": "2", "complete": True, "gate_result": None},
            )
        )
        session.add(
            ScanRow(
                id="scan-passing-gate",
                repository_id=repository_id,
                status="succeeded",
                report_json={"report_version": "2", "complete": True, "gate_result": {"passed": True}},
            )
        )
        session.commit()

    assert _get(client, "/api/v1/scans/scan-null-gate").json()["gate_passed"] is None
    assert _get(client, "/api/v1/scans/scan-passing-gate").json()["gate_passed"] is True


def test_unknown_scan_findings_returns_404(client: TestClient) -> None:
    response = _get(client, "/api/v1/scans/missing/findings")

    assert response.status_code == 404
