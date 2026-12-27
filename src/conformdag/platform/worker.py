"""Durable platform worker: claims scans, executes runners, and prunes artifacts."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from math import isfinite

from sqlalchemy import inspect, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from conformdag.platform.domain import TERMINAL_SCAN_STATUSES, ScanStatus
from conformdag.platform.logging import install_json_logging, log_event, stopwatch
from conformdag.platform.persistence.models import ScanRow
from conformdag.platform.persistence.retention import prune_scan_artifact, retention_target_scan_ids
from conformdag.platform.persistence.scans import (
    claim_queued_scan,
    heartbeat_running_scan,
    stale_running_cutoff,
    transition_running_scan,
)
from conformdag.security.redaction import redact_credentials

DEFAULT_POLL_SECONDS = 2.0
DEFAULT_IDLE_SECONDS = 600
DEFAULT_TIMEOUT_SECONDS = 1800
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETENTION_KEEP = 50

_CANCEL_GRACE_SECONDS = 5.0
_LOST_RUNNER_ERROR = "worker lost the runner before completion"

_shutdown_requested = threading.Event()


def install_signal_handlers() -> None:
    """Request a graceful shutdown on SIGTERM/SIGINT (main thread only)."""
    signal.signal(signal.SIGTERM, lambda signum, frame: _shutdown_requested.set())
    signal.signal(signal.SIGINT, lambda signum, frame: _shutdown_requested.set())


def request_shutdown() -> None:
    """Ask the worker loop to stop after the in-flight scan completes."""
    _shutdown_requested.set()


@dataclass(frozen=True)
class RunnerOutcome:
    """Terminal result of one runner subprocess execution."""

    error: str = ""
    retryable: bool = False
    cancelled: bool = False
    timed_out: bool = False  # only names the log event


@dataclass(frozen=True)
class WorkerSettings:
    """Operator-tunable worker loop parameters."""

    poll_seconds: float = DEFAULT_POLL_SECONDS
    idle_seconds: int = DEFAULT_IDLE_SECONDS
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    retention_keep: int = DEFAULT_RETENTION_KEEP

    def __post_init__(self) -> None:
        if not isfinite(self.poll_seconds):
            raise ValueError("CONFORMDAG_WORKER_POLL_SECONDS must be finite")
        if self.poll_seconds <= 0:
            raise ValueError("CONFORMDAG_WORKER_POLL_SECONDS must be greater than zero")
        if self.idle_seconds <= 0:
            raise ValueError("CONFORMDAG_WORKER_IDLE_SECONDS must be greater than zero")
        # Heartbeats refresh after each bounded poll timeout, so the reclaim
        # window must span at least two poll cycles for a healthy runner to
        # refresh ownership before another worker reclaims the scan.
        if self.idle_seconds < 2 * self.poll_seconds:
            raise ValueError(
                "CONFORMDAG_WORKER_IDLE_SECONDS must be at least twice poll_seconds "
                "so heartbeat refreshes outrun stale-scan reclaiming"
            )
        if self.timeout_seconds <= 0:
            raise ValueError("CONFORMDAG_WORKER_TIMEOUT_SECONDS must be greater than zero")
        if self.max_attempts < 1:
            raise ValueError("CONFORMDAG_WORKER_MAX_ATTEMPTS must be at least one")
        if self.retention_keep < 1:
            raise ValueError("CONFORMDAG_PLATFORM_RETENTION_KEEP must keep at least one scan artifact")

    @classmethod
    def from_environment(cls) -> WorkerSettings:
        """Resolve worker settings from environment variables with defaults."""
        settings = cls(
            poll_seconds=float(os.environ.get("CONFORMDAG_WORKER_POLL_SECONDS", str(DEFAULT_POLL_SECONDS))),
            idle_seconds=int(os.environ.get("CONFORMDAG_WORKER_IDLE_SECONDS", str(DEFAULT_IDLE_SECONDS))),
            timeout_seconds=int(os.environ.get("CONFORMDAG_WORKER_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS))),
            max_attempts=int(os.environ.get("CONFORMDAG_WORKER_MAX_ATTEMPTS", str(DEFAULT_MAX_ATTEMPTS))),
            retention_keep=int(os.environ.get("CONFORMDAG_PLATFORM_RETENTION_KEEP", str(DEFAULT_RETENTION_KEEP))),
        )
        return settings


def _scan_cancelled(session_factory: sessionmaker[Session], scan_id: str) -> bool:
    """Return whether the scan was cancelled, read from a fresh session."""
    with session_factory() as session:
        status = session.scalar(select(ScanRow.status).where(ScanRow.id == scan_id))
        return status is not None and ScanStatus(status) is ScanStatus.CANCELLED


def _refresh_heartbeat(session_factory: sessionmaker[Session], scan_id: str, claim_attempt: int) -> bool:
    """Refresh ownership in a short transaction while the runner remains healthy."""
    with session_factory() as session:
        return heartbeat_running_scan(session, scan_id, claim_attempt)


def _terminate_child(process: subprocess.Popen[str]) -> None:
    """Terminate the runner child, escalating to kill after a short grace period."""
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=_CANCEL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
    process.wait()


def _relay_stderr(stderr: str) -> None:
    """Relay captured runner stderr to the worker's stderr."""
    if stderr:
        sys.stderr.write(redact_credentials(stderr))
        sys.stderr.flush()


def execute_claimed_scan(
    session_factory: sessionmaker[Session],
    dsn: str,
    scan_id: str,
    settings: WorkerSettings,
    claim_attempt: int,
) -> RunnerOutcome:
    """Execute one claimed scan in an isolated subprocess and return its outcome.

    The configured worker timeout remains the hard upper bound. Between bounded
    waits the scan status is queried with a fresh session; a cancelled scan
    terminates the child (killing it after a grace period) so a later runner
    result can never overwrite the cancellation.
    """
    try:
        runner_arguments = [
            sys.executable,
            "-m",
            "conformdag.platform.runner",
            "--scan-id",
            scan_id,
            "--claim-attempt",
            str(claim_attempt),
        ]
        process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            runner_arguments,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "CONFORMDAG_PLATFORM_DSN": dsn},
        )
    except OSError as exc:
        return RunnerOutcome(error=redact_credentials(f"worker failed to launch the runner: {exc}"), retryable=True)
    deadline = time.monotonic() + settings.timeout_seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _terminate_child(process)
            stderr = process.communicate()[1]
            _relay_stderr(stderr)
            return RunnerOutcome(
                error=f"scan exceeded the {settings.timeout_seconds}s worker timeout", retryable=True, timed_out=True
            )
        try:
            stderr = process.communicate(timeout=min(settings.poll_seconds, remaining))[1]
        except subprocess.TimeoutExpired:
            if _scan_cancelled(session_factory, scan_id):
                _terminate_child(process)
                stderr = process.communicate()[1]
                _relay_stderr(stderr)
                return RunnerOutcome(cancelled=True)
            if not _refresh_heartbeat(session_factory, scan_id, claim_attempt):
                _terminate_child(process)
                stderr = process.communicate()[1]
                _relay_stderr(stderr)
                return RunnerOutcome(error=_LOST_RUNNER_ERROR)
            continue
        break
    stderr = redact_credentials(stderr)
    _relay_stderr(stderr)
    if process.returncode != 0:
        return RunnerOutcome(
            error=f"runner exited with code {process.returncode}: {stderr.strip()}",
            retryable=process.returncode < 0,
        )
    return RunnerOutcome()


def run_worker_once(session_factory: sessionmaker[Session], dsn: str, settings: WorkerSettings) -> str | None:
    """Claim and execute at most one scan; return the handled scan id or None."""
    logging.getLogger("conformdag").propagate = False
    logger = logging.getLogger("conformdag.worker")
    with session_factory() as session:
        scan = claim_queued_scan(session, stale_running_cutoff(settings.idle_seconds), settings.max_attempts)
        if scan is None:
            # An exhausted abandoned run returns no scan: its pending change is the only trace of it.
            abandoned = [
                {
                    "scan_id": row.id,
                    "repository_id": row.repository_id,
                    "attempt": row.attempts,
                    "status": row.status,
                    "error": row.error,
                }
                for row in session.dirty
                if isinstance(row, ScanRow)
            ]
            session.commit()
            for fields in abandoned:
                log_event(logger, "scan_abandoned", logging.WARNING, **fields)
            return None
        scan_id = scan.id
        claim_attempt = scan.attempts
        identity: dict[str, object] = {
            "scan_id": scan_id,
            "repository_id": scan.repository_id,
            "attempt": claim_attempt,
        }
        # A queued claim changes the status; reclaiming an abandoned run does not.
        reclaimed = not inspect(scan).attrs.status.history.has_changes()
        session.commit()
    elapsed_ms = stopwatch()
    log_event(logger, "scan_claimed", **identity)
    if reclaimed:
        log_event(logger, "scan_reclaimed", logging.WARNING, **identity)

    outcome = execute_claimed_scan(session_factory, dsn, scan_id, settings, claim_attempt)
    if outcome.timed_out:
        log_event(logger, "scan_timed_out", logging.WARNING, **identity)
    error = redact_credentials(outcome.error) if outcome.error else None

    status: str | None = None
    with session_factory() as session:
        final = session.get(ScanRow, scan_id)
        if final is not None:
            if ScanStatus(final.status) is ScanStatus.RUNNING and not outcome.cancelled:
                if outcome.retryable and final.attempts < settings.max_attempts:
                    target = ScanStatus.QUEUED
                    applied = transition_running_scan(
                        session,
                        scan_id,
                        ScanStatus.QUEUED,
                        error,
                        requeue=True,
                        expected_attempt=claim_attempt,
                    )
                else:
                    target = ScanStatus.FAILED
                    applied = transition_running_scan(
                        session,
                        scan_id,
                        ScanStatus.FAILED,
                        error or _LOST_RUNNER_ERROR,
                        expected_attempt=claim_attempt,
                    )
                    _apply_retention(session, final.repository_id, settings)
                # A refused transition means another writer got there first, so report theirs.
                if applied:
                    status = target.value
                else:
                    # The read only feeds the log, so its failure must not stop the worker loop.
                    with suppress(SQLAlchemyError):
                        status = session.scalar(select(ScanRow.status).where(ScanRow.id == scan_id))
            else:
                status = final.status
                _apply_retention(session, final.repository_id, settings)
        # The heartbeat is also refused once another writer has ended the scan, so report their result. Only a
        # failed scan stores a reason of its own: a cancelled one can still hold an earlier attempt's.
        if outcome.error == _LOST_RUNNER_ERROR and status in TERMINAL_SCAN_STATUSES:
            error = None
            if status == ScanStatus.FAILED:
                with suppress(SQLAlchemyError):
                    error = session.scalar(select(ScanRow.error).where(ScanRow.id == scan_id))
    log_event(
        logger,
        "scan_finished",
        **identity,
        status=status,
        duration_ms=elapsed_ms(),
        error=error,
        cancelled=outcome.cancelled or None,
    )
    return scan_id


def _apply_retention(session: Session, repository_id: str, settings: WorkerSettings) -> None:
    for scan_id in retention_target_scan_ids(session, repository_id, settings.retention_keep):
        prune_scan_artifact(session, scan_id)
    session.commit()


def run_worker(session_factory: sessionmaker[Session], dsn: str, settings: WorkerSettings) -> None:
    """Run the durable worker loop until interrupted or shut down gracefully."""
    install_json_logging()
    logger = logging.getLogger("conformdag.worker")
    with suppress(ValueError):
        install_signal_handlers()
    while not _shutdown_requested.is_set():
        try:
            handled = run_worker_once(session_factory, dsn, settings)
            if handled is None and not _shutdown_requested.is_set():
                time.sleep(settings.poll_seconds)
        except KeyboardInterrupt:
            return
    logger.info("worker drained the in-flight scan and shut down", extra={"event": "worker_stopped"})
