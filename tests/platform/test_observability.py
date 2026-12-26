"""Platform log events: one documented name and field set per lifecycle step, and no secrets."""

from __future__ import annotations

import json
import logging
import signal
import subprocess
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn, cast

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from platform_api_support import as_httpx
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner

from conformdag.application import EffectiveScanConfiguration, ScanExecutionResult, ScanOptions
from conformdag.cli import app as cli_app
from conformdag.config import load_project_config
from conformdag.models import ScanReport
from conformdag.platform import logging as platform_logging
from conformdag.platform import runner as runner_module
from conformdag.platform import worker as worker_module
from conformdag.platform.app import PlatformSettings, create_app
from conformdag.platform.db import (
    RepositoryRow,
    ScanRow,
    initialize_session_factory,
    transition_running_scan,
    transition_scan_to_cancelled,
)
from conformdag.platform.domain import ScanStatus
from conformdag.platform.logging import JsonFormatter
from conformdag.platform.persistence import migrations
from conformdag.platform.worker import RunnerOutcome, WorkerSettings

_STALE = datetime(2020, 1, 1, tzinfo=UTC)

_DSN_PASSWORD = "c44-dsn-password"
_BEARER = "c44-admin-bearer"
_ERROR_CREDENTIAL = "c44-error-credential"
# Not credential-shaped, so only keeping source out of logs can hide it.
_SOURCE_LITERAL = "c44-dag-source-literal"
_SECRET_DSN = f"postgresql://platform:{_DSN_PASSWORD}@db.internal:5432/conformdag"
_ECHOED_ERROR = f"cannot reach {_SECRET_DSN} (Authorization: Bearer {_BEARER}) password={_ERROR_CREDENTIAL}"


# A heartbeat that runs after the runner has recorded its outcome but before it has exited makes the worker
# stop it. Tests with a real runner child poll too rarely to hit that.
_NO_HEARTBEAT = WorkerSettings(poll_seconds=60, idle_seconds=120)


class _Records(logging.Handler):
    """Every platform record, exactly as the production formatter writes it."""

    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(JsonFormatter())
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))

    def payloads(self) -> list[dict[str, object]]:
        return [cast("dict[str, object]", json.loads(line)) for line in self.lines]

    def events(self) -> list[object]:
        return [payload.get("event") for payload in self.payloads()]

    def only(self, event: str) -> dict[str, object]:
        matching = [payload for payload in self.payloads() if payload.get("event") == event]
        assert len(matching) == 1, f"expected one {event!r} record, got {self.events()}"
        return matching[0]


@pytest.fixture(name="records", autouse=True)
def records_fixture() -> Iterator[_Records]:
    logger = logging.getLogger("conformdag")
    handler = _Records()
    handlers, level, propagate = logger.handlers[:], logger.level, logger.propagate
    # An earlier test can leave the stream handler bound to its closed capture stream. Emitting to it
    # makes logging print the exception being handled, unredacted, into this test's stderr.
    logger.handlers[:] = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        yield handler
    finally:
        logger.handlers[:] = handlers
        logger.setLevel(level)
        logger.propagate = propagate


@dataclass(frozen=True)
class _Platform:
    """One migrated database with a scannable repository, plus the other writers that can race a scan."""

    factory: sessionmaker[Session]
    dsn: str
    root: Path

    def add_scan(
        self, status: ScanStatus, *, attempts: int = 0, claimed_at: datetime | None = None, error: str | None = None
    ) -> None:
        with self.factory() as session:
            session.add(
                ScanRow(
                    id="scan",
                    repository_id="repo",
                    status=status.value,
                    attempts=attempts,
                    claimed_at=claimed_at,
                    error=error,
                )
            )
            session.commit()

    def scan_status(self) -> str:
        with self.factory() as session:
            scan = session.get(ScanRow, "scan")
            assert scan is not None
            return scan.status

    def succeed(self) -> None:
        with self.factory() as session:
            assert transition_running_scan(session, "scan", ScanStatus.SUCCEEDED, expected_attempt=1)

    def fail(self) -> None:
        with self.factory() as session:
            assert transition_running_scan(
                session, "scan", ScanStatus.FAILED, "the runner's reason", expected_attempt=1
            )

    def cancel(self) -> None:
        with self.factory() as session:
            assert transition_scan_to_cancelled(session, "scan")

    def reclaim(self) -> None:
        with self.factory() as session:
            scan = session.get(ScanRow, "scan")
            assert scan is not None
            scan.attempts += 1
            session.commit()

    def remove_scan(self) -> None:
        with self.factory() as session:
            scan = session.get(ScanRow, "scan")
            assert scan is not None
            session.delete(scan)
            session.commit()

    def remove_repository(self) -> None:
        with self.factory() as session:
            repository = session.get(RepositoryRow, "repo")
            assert repository is not None
            session.delete(repository)
            session.commit()

    def add_to_dag(self, text: str) -> None:
        dag = self.root / "dags/violations.py"
        dag.write_text(dag.read_text(encoding="utf-8") + text, encoding="utf-8")


@pytest.fixture(name="platform")
def platform_fixture(tmp_path: Path, build_repository: Callable[[Path], Path]) -> _Platform:
    root = build_repository(tmp_path / "repository")
    dsn = f"sqlite:///{tmp_path / 'observability.sqlite'}"
    factory = initialize_session_factory(dsn)
    with factory() as session:
        session.add(
            RepositoryRow(id="repo", name="observability", path=str(root), policy_pack=str(root / "policies/pack.yaml"))
        )
        session.commit()
    return _Platform(factory, dsn, root)


class _ExitedProcess:
    """A runner child that has already exited."""

    def __init__(self, returncode: int = 0, stderr: str = "") -> None:
        self.returncode = returncode
        self._stderr = stderr

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        _ = timeout
        return "", self._stderr

    def poll(self) -> int:
        return self.returncode


class _RunningProcess:
    """A runner child that is still running when the worker checks on it, and stops when told to."""

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        if timeout is not None:
            raise subprocess.TimeoutExpired("runner", timeout)
        return "", ""

    def poll(self) -> None:
        return None

    def terminate(self) -> None:
        pass

    def wait(self, timeout: float | None = None) -> int:
        _ = timeout
        return 0


def _spawn(monkeypatch: pytest.MonkeyPatch, process: _ExitedProcess | _RunningProcess) -> None:
    def popen(*_args: object, **_kwargs: object) -> _ExitedProcess | _RunningProcess:
        return process

    monkeypatch.setattr(worker_module.subprocess, "Popen", popen)


def _child(monkeypatch: pytest.MonkeyPatch, outcome: RunnerOutcome, act: Callable[[], None] = lambda: None) -> None:
    """Replace the runner subprocess: run ``act`` while the child "runs", then report ``outcome``."""

    def execute(*_args: object) -> RunnerOutcome:
        act()
        return outcome

    monkeypatch.setattr(worker_module, "execute_claimed_scan", execute)


def _lose_the_runner(monkeypatch: pytest.MonkeyPatch, other_writer: Callable[[], None]) -> None:
    """Run the real supervision loop, with ``other_writer`` reaching the scan just before the heartbeat."""
    _spawn(monkeypatch, _RunningProcess())
    real = worker_module.heartbeat_running_scan

    def heartbeat(session: Session, scan_id: str, attempt: int) -> bool:
        other_writer()
        return real(session, scan_id, attempt)

    monkeypatch.setattr(worker_module, "heartbeat_running_scan", heartbeat)


def _work(platform: _Platform, settings: WorkerSettings | None = None) -> None:
    worker_module.run_worker_once(platform.factory, platform.dsn, settings or WorkerSettings())


def _run(platform: _Platform) -> int:
    return runner_module.execute_scan("scan", platform.dsn, claim_attempt=1)


def _during_application(monkeypatch: pytest.MonkeyPatch, act: Callable[[], None]) -> None:
    real = runner_module.execute_application_scan

    def execute(options: ScanOptions, configuration: EffectiveScanConfiguration, **kwargs: Any) -> ScanExecutionResult:
        act()
        return real(options, configuration, **kwargs)

    monkeypatch.setattr(runner_module, "execute_application_scan", execute)


def _during_ingest(monkeypatch: pytest.MonkeyPatch, act: Callable[[], None]) -> None:
    real = cast("Callable[[Session, ScanRow, ScanReport], None]", runner_module.__dict__["_ingest"])

    def ingest(session: Session, scan: ScanRow, report: ScanReport) -> None:
        act()
        real(session, scan, report)

    monkeypatch.setattr(runner_module, "_ingest", ingest)


def _raise(message: str) -> NoReturn:
    raise RuntimeError(message)


def _client(platform: _Platform) -> TestClient:
    return TestClient(
        create_app(platform.factory, PlatformSettings(dsn=platform.dsn, admin_token="secret-token")),
        base_url="http://127.0.0.1",
        raise_server_exceptions=False,
    )


def _health_request(platform: _Platform, _monkeypatch: pytest.MonkeyPatch) -> None:
    as_httpx(_client(platform)).get("/api/v1/health", headers={"X-Request-ID": "req-1"})


def _crashing_request(platform: _Platform, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(platform)
    monkeypatch.setattr(cast("Any", client.app).state, "session_factory", lambda: _raise("first line\nsecond line"))
    as_httpx(client).get("/api/v1/repos", headers={"X-Request-ID": "req-2"})


def _idle(platform: _Platform, _monkeypatch: pytest.MonkeyPatch) -> None:
    _work(platform)


def _claim(platform: _Platform, monkeypatch: pytest.MonkeyPatch) -> None:
    platform.add_scan(ScanStatus.QUEUED)
    _child(monkeypatch, RunnerOutcome(), platform.succeed)
    _work(platform)


def _retry_claim(platform: _Platform, monkeypatch: pytest.MonkeyPatch) -> None:
    """A requeued scan has a higher attempt but is not a reclaim."""
    platform.add_scan(ScanStatus.QUEUED, attempts=1)
    _child(monkeypatch, RunnerOutcome())
    _work(platform)


def _reclaim(platform: _Platform, monkeypatch: pytest.MonkeyPatch) -> None:
    platform.add_scan(ScanStatus.RUNNING, attempts=1, claimed_at=_STALE)
    _child(monkeypatch, RunnerOutcome())
    _work(platform)


def _abandon(platform: _Platform, _monkeypatch: pytest.MonkeyPatch) -> None:
    platform.add_scan(ScanStatus.RUNNING, attempts=3, claimed_at=_STALE)
    _work(platform, WorkerSettings(max_attempts=3))


def _time_out(platform: _Platform, monkeypatch: pytest.MonkeyPatch) -> None:
    """Drive the real deadline branch: the second clock read is already past it."""
    platform.add_scan(ScanStatus.QUEUED)
    _spawn(monkeypatch, _ExitedProcess())
    monkeypatch.setattr(worker_module, "time", SimpleNamespace(monotonic=iter((0.0, 31.0)).__next__))
    _work(platform, WorkerSettings(timeout_seconds=30, max_attempts=1))


def _stop(platform: _Platform, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_module, "_shutdown_requested", threading.Event())
    previous = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
    worker_module.request_shutdown()
    try:
        worker_module.run_worker(platform.factory, platform.dsn, WorkerSettings())
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _runner(platform: _Platform, _monkeypatch: pytest.MonkeyPatch) -> None:
    platform.add_scan(ScanStatus.RUNNING, attempts=1)
    assert _run(platform) == 0


@dataclass(frozen=True)
class _Event:
    """How to produce one event, and everything its record must hold."""

    drive: Callable[[_Platform, pytest.MonkeyPatch], None]
    logger: str
    level: str
    values: Mapping[str, object] = field(default_factory=dict[str, object])
    measured: Mapping[str, type] = field(default_factory=dict[str, type])
    message: str | None = None


def _identity(attempt: int) -> dict[str, object]:
    return {"scan_id": "scan", "repository_id": "repo", "attempt": attempt}


_EVENTS: dict[str, _Event] = {
    "request": _Event(
        _health_request,
        "conformdag.platform.request",
        "INFO",
        {"request_id": "req-1", "method": "GET", "path": "/api/v1/health", "status": 200},
        {"duration_ms": float},
        message="request",
    ),
    "unhandled_exception": _Event(
        _crashing_request,
        "conformdag.platform.request",
        "ERROR",
        {
            "request_id": "req-2",
            "method": "GET",
            "path": "/api/v1/repos",
            "status": 500,
            "error": "first line\nsecond line",
        },
        {"duration_ms": float, "exc_info": str},
        message="request",
    ),
    "scan_claimed": _Event(_claim, "conformdag.worker", "INFO", _identity(1)),
    "scan_reclaimed": _Event(_reclaim, "conformdag.worker", "WARNING", _identity(2)),
    "scan_abandoned": _Event(
        _abandon,
        "conformdag.worker",
        "WARNING",
        {**_identity(3), "status": "failed", "error": "abandoned by a previous worker; attempt budget exhausted"},
    ),
    "scan_timed_out": _Event(_time_out, "conformdag.worker", "WARNING", _identity(1)),
    "scan_finished": _Event(
        _claim, "conformdag.worker", "INFO", {**_identity(1), "status": "succeeded"}, {"duration_ms": float}
    ),
    "worker_stopped": _Event(
        _stop, "conformdag.worker", "INFO", message="worker drained the in-flight scan and shut down"
    ),
    "scan_started": _Event(_runner, "conformdag.runner", "INFO", _identity(1)),
    "scan_completed": _Event(
        _runner, "conformdag.runner", "INFO", {**_identity(1), "status": "succeeded"}, {"duration_ms": float}
    ),
}


@pytest.mark.parametrize("event", list(_EVENTS))
def test_event_record_has_exactly_its_documented_fields(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, records: _Records, event: str
) -> None:
    case = _EVENTS[event]

    case.drive(platform, monkeypatch)

    assert all("\n" not in line for line in records.lines)
    assert set(records.events()) <= set(_EVENTS)
    payload = records.only(event)
    assert set(payload) == {"ts", "level", "logger", "message", "event", *case.values, *case.measured}
    assert (payload["logger"], payload["level"]) == (case.logger, case.level)
    assert payload["message"] == (case.message or event)
    for name, value in case.values.items():
        assert (type(payload[name]), payload[name]) == (type(value), value), name
    for name, kind in case.measured.items():
        assert type(payload[name]) is kind, name


@pytest.mark.parametrize(
    ("drive", "events"),
    [
        (_idle, []),
        (_claim, ["scan_claimed", "scan_finished"]),
        (_retry_claim, ["scan_claimed", "scan_finished"]),
        (_reclaim, ["scan_claimed", "scan_reclaimed", "scan_finished"]),
        (_abandon, ["scan_abandoned"]),
        (_time_out, ["scan_claimed", "scan_timed_out", "scan_finished"]),
    ],
    ids=["idle", "queued-claim", "retry-claim", "reclaim", "abandon", "timeout"],
)
def test_worker_names_each_lifecycle_step_once(
    platform: _Platform,
    monkeypatch: pytest.MonkeyPatch,
    records: _Records,
    drive: Callable[[_Platform, pytest.MonkeyPatch], None],
    events: list[str],
) -> None:
    drive(platform, monkeypatch)

    assert records.events() == events


def test_worker_reports_no_abandonment_it_could_not_commit(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, records: _Records
) -> None:
    platform.add_scan(ScanStatus.RUNNING, attempts=3, claimed_at=_STALE)

    def commit(_session: Session) -> None:
        raise OperationalError("COMMIT", {}, Exception("server closed the connection"))

    monkeypatch.setattr(Session, "commit", commit)

    with pytest.raises(OperationalError):
        _work(platform, WorkerSettings(max_attempts=3))

    assert records.events() == []
    assert platform.scan_status() == "running"


@dataclass(frozen=True)
class _Completion:
    """One way a runner can end, and what its single completion record must say."""

    status: str
    exit_code: int
    error: str | None = None
    broken_dag: bool = False
    during_application: Callable[[_Platform], None] | None = None
    during_ingest: Callable[[_Platform], None] | None = None


def _fail(_platform: _Platform) -> None:
    _raise("controlled failure")


def _cancel_then_fail(platform: _Platform) -> None:
    platform.cancel()
    _raise("controlled failure")


_COMPLETIONS: dict[str, _Completion] = {
    "succeeded": _Completion("succeeded", 0),
    "failed-on-exception": _Completion("failed", 1, "controlled failure", during_application=_fail),
    "incomplete-report": _Completion("failed", 1, "PARSE_ERROR", broken_dag=True),
    "cancelled-before-recording": _Completion("cancelled", 0, during_application=_Platform.cancel),
    "cancelled-while-recording": _Completion("cancelled", 0, during_ingest=_Platform.cancel),
    "incomplete-cancelled-before-recording": _Completion(
        "cancelled", 0, broken_dag=True, during_application=_Platform.cancel
    ),
    "incomplete-cancelled-while-recording": _Completion(
        "cancelled", 0, "PARSE_ERROR", broken_dag=True, during_ingest=_Platform.cancel
    ),
    "exception-after-cancel": _Completion("cancelled", 0, "controlled failure", during_application=_cancel_then_fail),
    "reclaimed-by-newer-attempt": _Completion("running", 0, during_application=_Platform.reclaim),
    "repository-disappeared": _Completion("failed", 2, "repository row disappeared"),
}


def _arrange(platform: _Platform, monkeypatch: pytest.MonkeyPatch, path: str) -> _Completion:
    case = _COMPLETIONS[path]
    platform.add_scan(ScanStatus.RUNNING, attempts=1)
    if case.broken_dag:
        platform.add_to_dag("def broken(:\n")
    if path == "repository-disappeared":
        platform.remove_repository()
    if (act := case.during_application) is not None:
        _during_application(monkeypatch, lambda: act(platform))
    if (record := case.during_ingest) is not None:
        _during_ingest(monkeypatch, lambda: record(platform))
    return case


@pytest.mark.parametrize("path", list(_COMPLETIONS))
def test_runner_logs_one_completion_with_the_persisted_status(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, records: _Records, path: str
) -> None:
    case = _arrange(platform, monkeypatch, path)

    assert _run(platform) == case.exit_code

    completed = records.only("scan_completed")
    assert completed["status"] == platform.scan_status() == case.status
    assert {name: completed[name] for name in _identity(1)} == _identity(1)
    assert cast("float", completed["duration_ms"]) >= 0
    if case.error is None:
        assert "error" not in completed
    else:
        assert case.error in cast("str", completed["error"])


def _fail_status_reads_after_a_refused_transition(monkeypatch: pytest.MonkeyPatch, module: Any) -> None:
    """The database goes away just before the read that only feeds the log record."""
    real_transition = module.transition_running_scan
    real_scalar = Session.scalar

    def scalar(session: Session, statement: Any, *args: Any, **kwargs: Any) -> Any:
        if str(statement).startswith("SELECT scans.status"):
            raise OperationalError("SELECT scans.status", {}, Exception("server closed the connection"))
        return real_scalar(session, statement, *args, **kwargs)

    def transition(*args: Any, **kwargs: Any) -> bool:
        applied = cast("bool", real_transition(*args, **kwargs))
        if not applied:
            monkeypatch.setattr(Session, "scalar", scalar)
        return applied

    monkeypatch.setattr(module, "transition_running_scan", transition)


@pytest.mark.parametrize(
    "path", ["cancelled-while-recording", "exception-after-cancel", "incomplete-cancelled-while-recording"]
)
def test_runner_ends_the_same_when_the_status_read_for_its_log_fails(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, records: _Records, path: str
) -> None:
    case = _arrange(platform, monkeypatch, path)
    _fail_status_reads_after_a_refused_transition(monkeypatch, runner_module)

    assert _run(platform) == case.exit_code

    assert "status" not in records.only("scan_completed")
    assert platform.scan_status() == case.status


def test_runner_reports_no_completion_when_it_could_not_record_one(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, records: _Records
) -> None:
    platform.add_scan(ScanStatus.RUNNING, attempts=1)

    def crash() -> None:
        raise LookupError("database went away")

    _during_ingest(monkeypatch, crash)

    with pytest.raises(LookupError, match="database went away"):
        _run(platform)

    assert records.events() == ["scan_started"]


def test_runner_reports_no_status_for_a_scan_deleted_with_its_repository(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, records: _Records
) -> None:
    """PostgreSQL deletes a repository's scans with it. SQLite here does not, so the test does."""
    platform.add_scan(ScanStatus.RUNNING, attempts=1)
    platform.remove_repository()
    real = runner_module.transition_running_scan

    def delete_scan_then_write(*args: Any, **kwargs: Any) -> bool:
        platform.remove_scan()
        return real(*args, **kwargs)

    monkeypatch.setattr(runner_module, "transition_running_scan", delete_scan_then_write)

    assert _run(platform) == 2

    assert "status" not in records.only("scan_completed")


def _cancel_before_the_worker_writes(platform: _Platform, monkeypatch: pytest.MonkeyPatch) -> None:
    real = worker_module.transition_running_scan

    def cancel_first(*args: Any, **kwargs: Any) -> bool:
        platform.cancel()
        return real(*args, **kwargs)

    monkeypatch.setattr(worker_module, "transition_running_scan", cancel_first)


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("succeeded", "succeeded"),
        ("failed", "failed"),
        ("requeued", "queued"),
        ("cancelled", "cancelled"),
        ("reclaimed-by-newer-attempt", "running"),
        ("cancel-beats-failure", "cancelled"),
        ("cancel-beats-requeue", "cancelled"),
    ],
)
def test_worker_finish_reports_the_persisted_status(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, records: _Records, path: str, status: str
) -> None:
    failed = RunnerOutcome(error="runner exited with code 1: boom")
    retryable = RunnerOutcome(error="runner exited with code -9: ", retryable=True)
    platform.add_scan(ScanStatus.QUEUED)
    if path == "succeeded":
        _child(monkeypatch, RunnerOutcome(), platform.succeed)
    elif path == "cancelled":
        _child(monkeypatch, RunnerOutcome(cancelled=True), platform.cancel)
    elif path == "reclaimed-by-newer-attempt":
        _child(monkeypatch, failed, platform.reclaim)
    else:
        _child(monkeypatch, retryable if path in {"requeued", "cancel-beats-requeue"} else failed)
    if path.startswith("cancel-beats"):
        _cancel_before_the_worker_writes(platform, monkeypatch)

    _work(platform)

    finished = records.only("scan_finished")
    assert finished["status"] == platform.scan_status() == status
    assert finished.get("cancelled") is (True if path == "cancelled" else None)


@pytest.mark.parametrize("retryable", [False, True], ids=["failure", "requeue"])
def test_worker_carries_on_when_the_status_read_for_its_log_fails(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, records: _Records, retryable: bool
) -> None:
    platform.add_scan(ScanStatus.QUEUED)
    _child(monkeypatch, RunnerOutcome(error="runner exited", retryable=retryable))
    _cancel_before_the_worker_writes(platform, monkeypatch)
    _fail_status_reads_after_a_refused_transition(monkeypatch, worker_module)

    handled = worker_module.run_worker_once(platform.factory, platform.dsn, WorkerSettings())

    assert handled == "scan"
    assert "status" not in records.only("scan_finished")
    assert platform.scan_status() == "cancelled"


def test_worker_finish_omits_the_status_of_a_scan_that_no_longer_exists(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, records: _Records
) -> None:
    platform.add_scan(ScanStatus.QUEUED)
    _child(monkeypatch, RunnerOutcome(), platform.remove_scan)

    _work(platform)

    assert "status" not in records.only("scan_finished")


@pytest.mark.parametrize(
    ("other_writer", "status", "error"),
    [
        (_Platform.succeed, "succeeded", None),
        (_Platform.fail, "failed", "the runner's reason"),
        (_Platform.cancel, "cancelled", None),
        (_Platform.reclaim, "running", "worker lost the runner before completion"),
    ],
    ids=["succeeded", "failed", "cancelled", "reclaimed-by-newer-attempt"],
)
def test_worker_finish_after_a_lost_runner_describes_the_stored_result(
    platform: _Platform,
    monkeypatch: pytest.MonkeyPatch,
    records: _Records,
    other_writer: Callable[[_Platform], None],
    status: str,
    error: str | None,
) -> None:
    # A requeue stores its reason on the scan, and neither the next claim nor a cancel clears it.
    platform.add_scan(ScanStatus.QUEUED, error="an earlier attempt's reason")
    _lose_the_runner(monkeypatch, lambda: other_writer(platform))

    _work(platform)

    finished = records.only("scan_finished")
    assert platform.scan_status() == status
    common = {"ts", "level", "logger", "message", "event"}
    fields = {name: value for name, value in finished.items() if name not in common}
    assert isinstance(fields.pop("duration_ms"), float)
    assert fields == {**_identity(1), "status": status, **({"error": error} if error else {})}


def test_worker_finish_keeps_the_exit_error_of_a_runner_that_recorded_its_failure(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, records: _Records
) -> None:
    platform.add_scan(ScanStatus.QUEUED)
    _child(monkeypatch, RunnerOutcome(error="runner exited with code 1: boom"), platform.fail)

    _work(platform)

    finished = records.only("scan_finished")
    assert (finished["status"], finished["error"]) == ("failed", "runner exited with code 1: boom")


def test_worker_carries_on_when_the_stored_error_cannot_be_read(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, records: _Records
) -> None:
    platform.add_scan(ScanStatus.QUEUED)
    _lose_the_runner(monkeypatch, platform.fail)
    real_scalar = Session.scalar

    def scalar(session: Session, statement: Any, *args: Any, **kwargs: Any) -> Any:
        if str(statement).startswith("SELECT scans.error"):
            raise OperationalError("SELECT scans.error", {}, Exception("server closed the connection"))
        return real_scalar(session, statement, *args, **kwargs)

    monkeypatch.setattr(Session, "scalar", scalar)

    assert worker_module.run_worker_once(platform.factory, platform.dsn, WorkerSettings()) == "scan"

    finished = records.only("scan_finished")
    assert finished["status"] == "failed"
    assert "error" not in finished


@pytest.mark.parametrize(
    ("drive", "event"), [(_claim, "scan_finished"), (_runner, "scan_completed")], ids=["worker", "runner"]
)
def test_completion_duration_comes_from_the_monotonic_clock(
    platform: _Platform,
    monkeypatch: pytest.MonkeyPatch,
    records: _Records,
    drive: Callable[[_Platform, pytest.MonkeyPatch], None],
    event: str,
) -> None:
    monkeypatch.setattr(platform_logging, "time", SimpleNamespace(monotonic=iter((100.0, 100.25)).__next__))

    drive(platform, monkeypatch)

    assert records.only(event)["duration_ms"] == 250.0


def _assert_no_secret(records: _Records, stderr: str = "") -> None:
    assert records.lines, "the path under test logged nothing"
    logged = "\n".join(records.lines)
    for secret in (_DSN_PASSWORD, _BEARER, _ERROR_CREDENTIAL, _SOURCE_LITERAL):
        assert secret not in logged, secret
        assert secret not in stderr, secret


def test_http_records_hide_the_token_dsn_and_error_secrets(platform: _Platform, records: _Records) -> None:
    app = create_app(platform.factory, PlatformSettings(dsn=_SECRET_DSN, admin_token=_BEARER))
    client = as_httpx(TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False))
    headers = {"Authorization": f"Bearer {_BEARER}"}
    assert client.post("/api/v1/scans/missing/cancel", headers=headers).status_code == 404

    app.state.session_factory = lambda: _raise(_ECHOED_ERROR)
    assert client.get("/api/v1/repos", headers=headers).status_code == 500

    assert "[REDACTED]" in cast("str", records.only("unhandled_exception")["error"])
    _assert_no_secret(records)


@pytest.mark.parametrize(
    ("path", "status"), [("succeeded", "succeeded"), ("incomplete", "failed"), ("failed", "failed")]
)
def test_runner_records_hide_source_dsn_and_error_secrets(
    platform: _Platform,
    monkeypatch: pytest.MonkeyPatch,
    records: _Records,
    capsys: pytest.CaptureFixture[str],
    path: str,
    status: str,
) -> None:
    platform.add_to_dag(f'\nWAREHOUSE = "{_SOURCE_LITERAL}"\n' + ("def broken(:\n" if path == "incomplete" else ""))
    platform.add_scan(ScanStatus.RUNNING, attempts=1)

    def bind(_dsn: str) -> sessionmaker[Session]:
        return platform.factory

    monkeypatch.setattr(runner_module, "create_session_factory", bind)
    if path == "failed":
        _during_application(monkeypatch, lambda: _raise(_ECHOED_ERROR))

    runner_module.execute_scan("scan", _SECRET_DSN, claim_attempt=1)

    assert records.only("scan_completed")["status"] == status
    _assert_no_secret(records, capsys.readouterr().err)


def test_worker_records_and_stderr_relay_hide_secrets_the_child_printed(
    platform: _Platform,
    monkeypatch: pytest.MonkeyPatch,
    records: _Records,
    capsys: pytest.CaptureFixture[str],
) -> None:
    platform.add_scan(ScanStatus.QUEUED)
    _spawn(monkeypatch, _ExitedProcess(returncode=1, stderr=_ECHOED_ERROR))

    worker_module.run_worker_once(platform.factory, _SECRET_DSN, WorkerSettings())

    assert "[REDACTED]" in cast("str", records.only("scan_finished")["error"])
    stderr = capsys.readouterr().err
    assert "[REDACTED]" in stderr
    _assert_no_secret(records, stderr)


@pytest.fixture(name="server_logging")
def server_logging_fixture() -> Iterator[None]:
    """Uvicorn configures its loggers for the whole process, so put them back."""
    loggers = [logging.getLogger(name) for name in ("uvicorn", "uvicorn.error", "uvicorn.access")]
    saved = [(logger, list(logger.handlers), logger.level, logger.propagate) for logger in loggers]
    yield
    for logger, handlers, level, propagate in saved:
        logger.handlers[:] = handlers
        logger.setLevel(level)
        logger.propagate = propagate


@pytest.mark.usefixtures("server_logging")
def test_server_traceback_of_a_crashed_request_is_redacted(
    platform: _Platform, capsys: pytest.CaptureFixture[str]
) -> None:
    """The server re-logs an unhandled exception itself, outside the platform's JSON formatter."""
    app = create_app(platform.factory, PlatformSettings(dsn=_SECRET_DSN, admin_token=_BEARER))
    app.state.session_factory = lambda: _raise(_ECHOED_ERROR)
    # Configured after the app, as `platform serve` does, with uvicorn's default log config.
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        response = httpx.get(f"http://127.0.0.1:{port}/api/v1/repos", trust_env=False)
        assert response.status_code == 500
    finally:
        server.should_exit = True
        thread.join(timeout=10)

    stderr = capsys.readouterr().err
    assert "Exception in ASGI application" in stderr
    assert "Traceback (most recent call last)" in stderr
    assert "[REDACTED]" in stderr
    for secret in (_DSN_PASSWORD, _BEARER, _ERROR_CREDENTIAL):
        assert secret not in stderr, secret


def test_real_runner_subprocess_logs_its_outcome_without_dag_source(
    platform: _Platform, records: _Records, capsys: pytest.CaptureFixture[str]
) -> None:
    platform.add_to_dag(f'\nWAREHOUSE = "{_SOURCE_LITERAL}"\ndef broken(:\n')
    platform.add_scan(ScanStatus.QUEUED)

    _work(platform, _NO_HEARTBEAT)

    stderr = capsys.readouterr().err
    child = [json.loads(line) for line in stderr.splitlines() if line.startswith("{")]
    assert [(line["event"], line["repository_id"]) for line in child] == [
        ("scan_started", "repo"),
        ("scan_completed", "repo"),
    ]
    assert child[1]["status"] == platform.scan_status() == "failed"
    _assert_no_secret(records, stderr)


def test_runner_does_not_quote_dag_source_in_a_parser_warning(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, records: _Records, capsys: pytest.CaptureFixture[str]
) -> None:
    """Python warns about an invalid escape and quotes the line if the path resolves from the working directory."""
    platform.add_to_dag(f'\nWAREHOUSE = "{_SOURCE_LITERAL} \\d"\n')
    platform.add_scan(ScanStatus.QUEUED)
    # Under coverage, the runner child looks for settings in its working directory; without them the combine fails.
    monkeypatch.setenv("COVERAGE_RCFILE", str(Path(__file__).resolve().parents[2] / "pyproject.toml"))
    monkeypatch.chdir(platform.root)

    _work(platform, _NO_HEARTBEAT)

    stderr = capsys.readouterr().err
    assert '"event": "scan_completed"' in stderr
    _assert_no_secret(records, stderr)


# A key written into conformdag.yaml by mistake. It is not credential-shaped, so redaction cannot hide it.
_CONFIG_KEY = "c44-config-key"
_CONFIG_MISTAKES = {
    "unknown-top-level-key": (f'api_key: "{_CONFIG_KEY}"\n', "api_key", "Extra inputs are not permitted"),
    "wrong-nested-value": (
        f'semantic:\n  max_input_tokens: "{_CONFIG_KEY}"\n',
        "semantic.max_input_tokens",
        "Input should be a valid integer",
    ),
    "duplicated-key": (
        f'semantic:\n  api_key: "{_CONFIG_KEY}"\n  api_key: "other"\n',
        "conformdag.yaml",
        "line 4, column 3",
    ),
}


def _write_config_mistake(platform: _Platform, mistake: str) -> None:
    body = _CONFIG_MISTAKES[mistake][0]
    (platform.root / "conformdag.yaml").write_text(f'config_version: "1"\n{body}', encoding="utf-8")


@pytest.mark.parametrize("mistake", list(_CONFIG_MISTAKES))
def test_a_key_written_into_the_project_config_is_named_but_not_repeated(
    platform: _Platform, records: _Records, capsys: pytest.CaptureFixture[str], mistake: str
) -> None:
    _, name, complaint = _CONFIG_MISTAKES[mistake]
    _write_config_mistake(platform, mistake)
    platform.add_scan(ScanStatus.QUEUED)

    _work(platform, _NO_HEARTBEAT)

    relayed = capsys.readouterr().err
    with platform.factory() as session:
        scan = session.get(ScanRow, "scan")
        assert scan is not None
        assert (scan.status, scan.attempts) == ("failed", 1)  # not requeued
        stored = str(scan.error)
    response = as_httpx(_client(platform)).get("/api/v1/scans/scan")
    assert response.status_code == 200
    cli = CliRunner().invoke(cli_app, ["scan", "--path", str(platform.root)])

    outputs = {
        "runner records": relayed,
        "worker records": "\n".join(records.lines),
        "stored scan error": stored,
        "scan status response": response.text,
        "cli stderr": cli.stderr,
    }
    for where, output in outputs.items():
        assert _CONFIG_KEY not in output, where
    assert cli.exit_code == 2
    child = [cast("dict[str, object]", json.loads(line)) for line in relayed.splitlines() if line.startswith("{")]
    completed = next(record for record in child if record["event"] == "scan_completed")
    errors = {
        "runner record": completed["error"],
        "worker record": records.only("scan_finished")["error"],
        "stored scan error": stored,
        "scan status response": response.json()["error"],
        "cli stderr": cli.stderr,
    }
    for where, error in errors.items():
        assert name in cast("str", error), where
        assert complaint in cast("str", error), where


def test_a_failing_statement_does_not_repeat_its_parameters(platform: _Platform) -> None:
    factory = migrations.create_session_factory(platform.dsn)
    statement = text("INSERT INTO findings (explanation) VALUES (:explanation)")

    with factory() as session, pytest.raises(SQLAlchemyError) as failed:
        session.execute(statement, {"explanation": _SOURCE_LITERAL})

    printed = "".join(traceback.format_exception(failed.value))
    assert "INSERT INTO findings" in printed
    assert _SOURCE_LITERAL not in printed


def test_a_failing_migration_lock_does_not_repeat_the_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lock key is the DSN itself. SQLite has no ``pg_advisory_lock``, so the real statement fails."""

    def sqlite_engine(_url: str, **options: Any) -> Engine:
        return create_engine("sqlite://", **options)

    monkeypatch.setattr(migrations, "create_engine", sqlite_engine)

    with pytest.raises(OperationalError) as failed, migrations.migration_lock(_SECRET_DSN):
        pytest.fail("the lock statement should have failed")

    printed = "".join(traceback.format_exception(failed.value))
    assert "pg_advisory_lock" in printed
    assert _DSN_PASSWORD not in printed


# Each file holds the planted value where ruamel's own message would quote it, when it quotes at all.
_MALFORMED_CONFIGS = {
    "duplicate-key": (f'semantic:\n  api_key: "{_CONFIG_KEY}"\n  api_key: "other"\n', ", line 3, column 3"),
    "unknown-tag": (f"semantic: !{_CONFIG_KEY} {{}}\n", ", line 1, column 11"),
    "undefined-alias": (f"semantic: *{_CONFIG_KEY}\n", ", line 1, column 11"),
    "unclosed-bracket": (f"semantic: [{_CONFIG_KEY}\n", ", line 2, column 1"),
    "control-character": (f"semantic: {_CONFIG_KEY}\x07\n", ""),
    "int-tag": (f"semantic: !!int {_CONFIG_KEY}\n", ""),
    "float-tag": (f"semantic: !!float {_CONFIG_KEY}\n", ""),
    "bool-tag": (f"semantic: !!bool {_CONFIG_KEY}\n", ""),
}


@pytest.mark.parametrize("mistake", list(_MALFORMED_CONFIGS))
def test_a_malformed_project_config_is_located_but_never_quoted(tmp_path: Path, mistake: str) -> None:
    body, position = _MALFORMED_CONFIGS[mistake]
    config = tmp_path / "conformdag.yaml"
    config.write_text(body, encoding="utf-8")

    with pytest.raises(ValueError, match="^invalid YAML in ") as rejected:
        load_project_config(config)

    assert str(rejected.value) == f"invalid YAML in conformdag.yaml{position}"
    assert _CONFIG_KEY not in "".join(traceback.format_exception(rejected.value))


@pytest.mark.parametrize("command", ["scan", "fix"])
def test_a_malformed_project_config_is_a_command_line_input_error(platform: _Platform, command: str) -> None:
    _write_config_mistake(platform, "duplicated-key")

    result = CliRunner().invoke(cli_app, [command, "--path", str(platform.root)])

    assert result.exit_code == 2
    assert result.stderr == "error: invalid YAML in conformdag.yaml, line 4, column 3\n"


def test_doctor_reports_a_malformed_project_config_as_a_failed_check(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config_mistake(platform, "duplicated-key")
    monkeypatch.chdir(platform.root)
    monkeypatch.delenv("CONFORMDAG_PLATFORM_DSN", raising=False)

    result = CliRunner().invoke(cli_app, ["doctor"])

    assert result.exit_code == 1
    printed = " ".join(result.output.split())
    assert "FAIL config: invalid YAML in conformdag.yaml, line 4, column 3" in printed
    assert _CONFIG_KEY not in printed
