"""Subprocess scan runner: executes one claimed scan and persists its report."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from contextlib import suppress
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from conformdag.analysis import ParseCache
from conformdag.application import (
    ExecutionOutcome,
    ScanOptions,
    ScanOverrides,
    classify_report,
    coerce_platform_airflow_profile,
    resolve_effective_configuration,
)
from conformdag.application import execute_scan as execute_application_scan
from conformdag.baselines import Baseline, baseline_from_fingerprints, baseline_from_report
from conformdag.models import ScanReport, Suppression
from conformdag.platform.domain import ScanStatus, as_utc
from conformdag.platform.logging import install_json_logging, log_event, stopwatch
from conformdag.platform.persistence.baselines import eligible_baseline
from conformdag.platform.persistence.migrations import create_session_factory
from conformdag.platform.persistence.models import (
    FindingRow,
    RepositoryRow,
    ScanRow,
    SuppressionRow,
    utcnow,
)
from conformdag.platform.persistence.scans import transition_running_scan
from conformdag.platform.services.repositories import repository_paths
from conformdag.policy.loading import require_confined_pack
from conformdag.security.redaction import redact_credentials

PERSISTENT_FAILURES = (ValueError, OSError, RuntimeError)


def worker_parse_cache() -> ParseCache | None:
    """Resolve the worker-side parse cache directory, when enabled or defaulted."""
    configured = os.environ.get("CONFORMDAG_WORKER_PARSE_CACHE_DIR")
    if configured is None:
        return None
    return ParseCache(Path(configured))


def _ingest(session: Session, scan: ScanRow, report: ScanReport) -> None:
    """Persist the canonical report artifact and normalized finding rows.

    Re-claimed scans may carry partial findings from an abandoned attempt, so
    ingestion is idempotent: existing rows for the scan are removed first.
    """
    session.execute(delete(FindingRow).where(FindingRow.scan_id == scan.id))
    scan.report_json = report.model_dump(mode="json")
    scan.result_fingerprint = report.result_fingerprint
    scan.complete = report.complete
    for finding in report.findings:
        session.add(
            FindingRow(
                scan_id=scan.id,
                repository_id=scan.repository_id,
                policy_id=finding.policy_id,
                policy_version=finding.policy_version,
                status=finding.status.value,
                severity=finding.severity.value,
                file_path=finding.location.file.as_posix() if finding.location.file else None,
                start_line=finding.location.start_line,
                end_line=finding.location.end_line,
                fingerprint=finding.fingerprint,
                explanation=finding.explanation,
                remediation=finding.remediation,
                fix_json=finding.fix.model_dump(mode="json") if finding.fix else None,
                suppressed=finding.suppressed,
            )
        )


def _baseline(
    session: Session,
    repository_id: str,
    baseline_scan_id: str | None,
) -> Baseline | None:
    """Resolve an eligible platform baseline into the canonical identity value."""
    if baseline_scan_id is None:
        return None
    baseline_scan = eligible_baseline(session, repository_id, baseline_scan_id)
    if baseline_scan is None:
        return None
    if baseline_scan.report_json is not None:
        return baseline_from_report(ScanReport.model_validate(baseline_scan.report_json))
    fingerprints = frozenset(
        session.scalars(select(FindingRow.fingerprint).where(FindingRow.scan_id == baseline_scan.id)).all()
    )
    return baseline_from_fingerprints(fingerprints)


def _operational_suppressions(session: Session) -> list[Suppression]:
    """Convert only active platform suppression rows into canonical application values."""
    active = session.scalars(select(SuppressionRow).where(SuppressionRow.expires_at > utcnow())).all()
    return [
        Suppression(
            fingerprint=row.fingerprint,
            policy_id=row.policy_id,
            reason=row.reason,
            owner=row.owner,
            created_at=as_utc(row.created_at),
            expires_at=as_utc(row.expires_at),
        )
        for row in active
    ]


def _incomplete_error(report: ScanReport) -> str:
    """Return a concise parse/discovery error for an incomplete report."""
    for issue in report.issues:
        if issue.fatal:
            return f"scan incomplete: {issue.code}: {issue.message}"
    return "scan incomplete: discovery did not finish"  # pragma: no cover - scan marks fatal issues


def _persisted_status(session: Session, scan_id: str) -> str | None:
    """Read the scan status with a fresh query."""
    return session.scalar(select(ScanRow.status).where(ScanRow.id == scan_id))


def _was_cancelled(session: Session, scan_id: str) -> bool:
    """Re-read the scan status with a fresh query so cancellation wins over any runner outcome."""
    status = _persisted_status(session, scan_id)
    return status is not None and ScanStatus(status) is ScanStatus.CANCELLED


def execute_scan(scan_id: str, dsn: str, claim_attempt: int | None = None) -> int:
    """Run one claimed scan inside this subprocess and persist the outcome."""
    logger = logging.getLogger("conformdag.runner")
    factory = create_session_factory(dsn)
    install_json_logging()
    with factory() as session:
        scan = session.get(ScanRow, scan_id)
        if (
            scan is None
            or ScanStatus(scan.status) is not ScanStatus.RUNNING
            or (claim_attempt is not None and scan.attempts != claim_attempt)
        ):
            print(f"scan {scan_id} is not claimable for execution", file=sys.stderr)
            return 2
        attempt = scan.attempts
        repository_id = scan.repository_id
        elapsed_ms = stopwatch()

        def log_completed(status: ScanStatus | None, error: str | None = None) -> None:
            """Log the one completion record. ``None`` means another writer won, so read its status."""
            recorded = status.value if status else None
            if recorded is None:
                # The read only feeds the log, so its failure must not change how the runner ends.
                with suppress(SQLAlchemyError):
                    recorded = _persisted_status(session, scan_id)
            log_event(
                logger,
                "scan_completed",
                scan_id=scan_id,
                repository_id=repository_id,
                attempt=attempt,
                status=recorded,
                duration_ms=elapsed_ms(),
                error=error,
            )

        repository = session.get(RepositoryRow, repository_id)
        if repository is None:
            error = "repository row disappeared"
            applied = transition_running_scan(
                session,
                scan_id,
                ScanStatus.FAILED,
                error,
                expected_attempt=claim_attempt,
            )
            log_completed(ScanStatus.FAILED if applied else None, error)
            return 2
        repository_root = Path(repository.path)
        try:
            log_event(logger, "scan_started", scan_id=scan_id, repository_id=repository_id, attempt=attempt)
            airflow_profile = coerce_platform_airflow_profile(repository.airflow_profile)
            effective = resolve_effective_configuration(
                repository_root,
                platform_overrides=ScanOverrides(
                    policy_pack=Path(repository.policy_pack) if repository.policy_pack is not None else None,
                    airflow_profile=airflow_profile,
                ),
            )
            if repository.policy_pack is not None:
                # The scan holds a pack inside the scanned repository; it may lie in another registered one.
                require_confined_pack(
                    Path(repository.policy_pack), search_root=repository_root, repositories=repository_paths(session)
                )
            baseline = _baseline(session, scan.repository_id, repository.baseline_scan_id)
            operational_suppressions = _operational_suppressions(session)
            result = execute_application_scan(
                ScanOptions(repository_root),
                effective,
                baseline=baseline,
                operational_suppressions=operational_suppressions,
                parse_cache=worker_parse_cache(),
            )
        except PERSISTENT_FAILURES as exc:
            error = redact_credentials(str(exc))
            if not transition_running_scan(session, scan_id, ScanStatus.FAILED, error, expected_attempt=claim_attempt):
                log_completed(None, error)
                print(f"scan {scan_id} was cancelled during execution", file=sys.stderr)
                return 0
            log_completed(ScanStatus.FAILED, error)
            return 1
        report = result.report
        if classify_report(report) is ExecutionOutcome.INCOMPLETE:
            if _was_cancelled(session, scan_id):
                log_completed(ScanStatus.CANCELLED)
                print(f"scan {scan_id} was cancelled during execution", file=sys.stderr)
                return 0
            _ingest(session, scan, report)
            error = redact_credentials(_incomplete_error(report))
            if not transition_running_scan(
                session,
                scan_id,
                ScanStatus.FAILED,
                error,
                expected_attempt=claim_attempt,
            ):
                log_completed(None, error)
                print(f"scan {scan_id} was cancelled during execution", file=sys.stderr)
                return 0
            log_completed(ScanStatus.FAILED, error)
            return 1
        if _was_cancelled(session, scan_id):
            log_completed(ScanStatus.CANCELLED)
            print(f"scan {scan_id} was cancelled during execution", file=sys.stderr)
            return 0
        _ingest(session, scan, report)
        if not transition_running_scan(session, scan_id, ScanStatus.SUCCEEDED, expected_attempt=claim_attempt):
            log_completed(None)
            print(f"scan {scan_id} was cancelled during execution", file=sys.stderr)
            return 0
        log_completed(ScanStatus.SUCCEEDED)
        return 0


def main() -> None:
    """Entry point for the subprocess scan runner."""
    parser = argparse.ArgumentParser(description="Execute one platform scan.")
    parser.add_argument("--scan-id", required=True)
    parser.add_argument("--claim-attempt", type=int, required=True)
    parser.add_argument("--dsn")
    args = parser.parse_args()
    dsn = args.dsn or os.environ.get("CONFORMDAG_PLATFORM_DSN")
    if not dsn:
        parser.error("--dsn or CONFORMDAG_PLATFORM_DSN is required")
    raise SystemExit(execute_scan(args.scan_id, dsn, args.claim_attempt))


if __name__ == "__main__":
    main()
