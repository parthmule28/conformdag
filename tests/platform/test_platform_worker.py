"""Platform worker processing, supervision, and settings tests."""

import importlib
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shutil import copyfile
from typing import Any, cast

import pytest
from platform_api_support import factory, load_scan, only_scan, seed_running_scan, seed_stale_running_scan
from platform_api_support import log_extra as _log_extra

from conformdag.platform.db import (
    RepositoryRow,
    ScanRow,
    initialize_session_factory,
    utcnow,
)
from conformdag.platform.worker import WorkerSettings, run_worker_once


def _json_log_payloads(text: str) -> list[dict[str, Any]]:
    """Decode JSON log lines from a captured stream, ignoring plain-text diagnostics."""
    payloads: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            payloads.append(cast("dict[str, Any]", payload))
    return payloads


def settings(**overrides: Any) -> WorkerSettings:
    """Return worker settings with test defaults and optional overrides."""
    values: dict[str, Any] = {"retention_keep": 50}
    values.update(overrides)
    return WorkerSettings(**values)


def _install_sleeper_runner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point the worker's runner argv at a stub child that sleeps past any timeout."""
    sleeper = tmp_path / "sleeper-runner"
    sleeper.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    sleeper.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(sleeper))


def test_worker_refreshes_claim_heartbeat(platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_sleeper_runner(monkeypatch, tmp_path)
    session_factory = factory(platform_env)
    with session_factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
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

    from conformdag.platform.worker import execute_claimed_scan

    execute_claimed_scan(
        session_factory, platform_env, "scan1", settings(timeout_seconds=1, poll_seconds=0.05), claim_attempt=1
    )

    claimed = only_scan(platform_env).claimed_at
    assert claimed is not None and claimed.replace(tzinfo=UTC) > datetime.now(UTC) - timedelta(minutes=1)


def test_worker_executes_queued_scan_end_to_end(
    platform_env: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "standards").mkdir()
    copyfile("standards/dag-authoring.md", tmp_path / "standards/dag-authoring.md")
    (tmp_path / "dags").mkdir()
    (tmp_path / "dags/dag.py").write_text("from airflow import DAG\ndag = DAG(dag_id='x')\n", encoding="utf-8")
    copyfile("policies/pack.yaml", tmp_path / "pack.yaml")
    (tmp_path / "conformdag.yaml").write_text(
        'config_version: "1"\nscan:\n  include: ["dags/**/*.py"]\n', encoding="utf-8"
    )

    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(tmp_path), policy_pack=str(tmp_path / "pack.yaml")))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="queued"))
        session.commit()

    settings = WorkerSettings(retention_keep=50)
    worker_logger = logging.getLogger("conformdag.worker")
    conformdag_logger = logging.getLogger("conformdag")
    direct_capture = caplog.handler not in conformdag_logger.handlers
    if direct_capture:
        worker_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger="conformdag.worker"):
            handled = run_worker_once(factory, platform_env, settings)
    finally:
        if direct_capture:
            worker_logger.removeHandler(caplog.handler)

    assert handled == "scan1"
    events = [record for record in caplog.records if record.name == "conformdag.worker"]
    assert [record.getMessage() for record in events] == ["scan_claimed", "scan_finished"]
    assert all(_log_extra(record, "scan_id") == "scan1" for record in events)
    runner_events = [
        payload
        for payload in _json_log_payloads(capsys.readouterr().err)
        if payload.get("logger") == "conformdag.runner"
    ]
    assert [payload["message"] for payload in runner_events] == ["scan_started", "scan_completed"]
    assert all(payload["scan_id"] == "scan1" for payload in runner_events)
    with factory() as session:
        scan = session.get(ScanRow, "scan1")
        assert scan is not None and scan.status == "succeeded"
        assert scan.report_json is not None
        assert scan.result_fingerprint is not None


def test_worker_skips_cancelled_scan(platform_env: str) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="cancelled"))
        session.commit()

    handled = run_worker_once(factory, platform_env, WorkerSettings(retention_keep=50))

    assert handled is None


def test_worker_settings_resolve_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONFORMDAG_WORKER_POLL_SECONDS", "0.5")
    monkeypatch.setenv("CONFORMDAG_WORKER_MAX_ATTEMPTS", "7")
    settings = WorkerSettings.from_environment()

    assert settings.poll_seconds == 0.5
    assert settings.max_attempts == 7


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("CONFORMDAG_WORKER_POLL_SECONDS", "0"),
        ("CONFORMDAG_WORKER_IDLE_SECONDS", "0"),
        ("CONFORMDAG_WORKER_TIMEOUT_SECONDS", "0"),
        ("CONFORMDAG_WORKER_MAX_ATTEMPTS", "0"),
    ],
)
def test_worker_settings_reject_nonpositive_timing(monkeypatch: pytest.MonkeyPatch, variable: str, value: str) -> None:
    monkeypatch.setenv(variable, value)

    with pytest.raises(ValueError, match="must be"):
        WorkerSettings.from_environment()


def test_worker_settings_reject_idle_window_without_heartbeat_margin() -> None:
    with pytest.raises(ValueError, match="CONFORMDAG_WORKER_IDLE_SECONDS must be at least twice poll_seconds"):
        WorkerSettings(poll_seconds=10.0, idle_seconds=2)


def test_worker_loop_sleeps_when_idle(platform_env: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform import worker as worker_module

    sleeps: list[float] = []
    previous_sigterm = signal.getsignal(signal.SIGTERM)
    previous_sigint = signal.getsignal(signal.SIGINT)

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        raise KeyboardInterrupt

    monkeypatch.setattr(worker_module.time, "sleep", fake_sleep)
    factory = initialize_session_factory(platform_env)

    try:
        worker_module.run_worker(factory, platform_env, WorkerSettings(poll_seconds=1.0))
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        signal.signal(signal.SIGINT, previous_sigint)

    assert sleeps == [1.0]


def test_worker_drains_inflight_scan_then_stops(platform_env: str, monkeypatch: pytest.MonkeyPatch) -> None:
    worker_module = importlib.import_module("conformdag.platform.worker")
    worker_module._shutdown_requested.clear()
    factory = initialize_session_factory(platform_env)
    started = threading.Event()
    calls: list[str] = []

    def fake_once(*args: object, **kwargs: object) -> str:
        _ = args, kwargs
        calls.append("scan1")
        started.set()
        time.sleep(0.3)
        return "scan1"

    monkeypatch.setattr(worker_module, "run_worker_once", fake_once)
    completed: list[str] = []

    def run() -> None:
        worker_module.run_worker(factory, platform_env, WorkerSettings(poll_seconds=0.05))
        completed.append("done")

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert started.wait(timeout=5)
        worker_module.request_shutdown()
        thread.join(timeout=5)

        assert not thread.is_alive()
        assert completed == ["done"]
        assert calls == ["scan1"]
    finally:
        worker_module.request_shutdown()
        thread.join(timeout=1)
        worker_module._shutdown_requested.clear()


def test_signal_handler_requests_shutdown() -> None:
    worker_module = importlib.import_module("conformdag.platform.worker")
    previous_sigterm = signal.getsignal(signal.SIGTERM)
    previous_sigint = signal.getsignal(signal.SIGINT)
    worker_module._shutdown_requested.clear()
    try:
        worker_module.install_signal_handlers()

        os.kill(os.getpid(), signal.SIGTERM)

        assert worker_module._shutdown_requested.is_set()
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        signal.signal(signal.SIGINT, previous_sigint)
        worker_module._shutdown_requested.clear()


def test_worker_does_not_put_dsn_in_runner_argv(
    platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import conformdag.platform.worker as worker_module
    from conformdag.platform.worker import execute_claimed_scan

    seed_running_scan(platform_env, tmp_path)
    captured: dict[str, Any] = {}

    class CompletedProcess:
        returncode = 0

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            _ = timeout
            return "", ""

        def poll(self) -> int:
            return 0

    def fake_popen(arguments: list[str], **kwargs: Any) -> CompletedProcess:
        captured["arguments"] = arguments
        captured.update(kwargs)
        return CompletedProcess()

    monkeypatch.setattr(worker_module.subprocess, "Popen", fake_popen)

    assert (
        execute_claimed_scan(factory(platform_env), platform_env, "scan1", settings(), claim_attempt=0)
        == worker_module.RunnerOutcome()
    )
    assert captured["arguments"] == [
        sys.executable,
        "-m",
        "conformdag.platform.runner",
        "--scan-id",
        "scan1",
        "--claim-attempt",
        "0",
    ]
    assert captured["stdout"] is subprocess.PIPE
    assert captured["stderr"] is subprocess.PIPE
    assert captured["text"] is True
    assert captured.get("shell", False) is False
    assert set(captured) == {"arguments", "stdout", "stderr", "text", "env"}
    assert "--dsn" not in captured["arguments"]
    assert platform_env not in captured["arguments"]
    assert captured["env"]["CONFORMDAG_PLATFORM_DSN"] == platform_env


def test_worker_redacts_stderr_before_relay_log_and_database_transition(
    platform_env: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import conformdag.platform.worker as worker_module

    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(tmp_path)))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="queued"))
        session.commit()

    credential = "c15-test-worker-stderr-credential"

    class FailedProcess:
        returncode = 1

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            _ = timeout
            return "", f"credential={credential}\n"

    def fake_popen(arguments: list[str], **kwargs: Any) -> FailedProcess:
        _ = arguments, kwargs
        return FailedProcess()

    monkeypatch.setattr(worker_module.subprocess, "Popen", fake_popen)
    worker_logger = logging.getLogger("conformdag.worker")
    conformdag_logger = logging.getLogger("conformdag")
    direct_capture = caplog.handler not in conformdag_logger.handlers
    if direct_capture:
        worker_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger="conformdag.worker"):
            handled = run_worker_once(factory, platform_env, settings())
    finally:
        if direct_capture:
            worker_logger.removeHandler(caplog.handler)

    stderr = capsys.readouterr().err
    assert handled == "scan1"
    assert credential not in stderr
    assert "[REDACTED]" in stderr
    finished = [
        record
        for record in caplog.records
        if record.name == "conformdag.worker" and record.getMessage() == "scan_finished"
    ]
    assert len(finished) == 1
    logged_error = _log_extra(finished[0], "error")
    assert isinstance(logged_error, str)
    assert credential not in logged_error
    assert "[REDACTED]" in logged_error
    scan = load_scan(platform_env, "scan1")
    assert scan.status == "failed"
    assert scan.error is not None
    assert credential not in scan.error
    assert "[REDACTED]" in scan.error


def test_worker_reports_runner_failure_outcome(platform_env: str, tmp_path: Path) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(tmp_path)))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="queued"))
        session.commit()

    handled = run_worker_once(factory, platform_env, WorkerSettings(retention_keep=50))

    assert handled == "scan1"
    with factory() as session:
        scan = session.get(ScanRow, "scan1")
        assert scan is not None and scan.status == "failed"
        assert scan.error is not None and "cannot read" in scan.error


def test_exhausted_abandoned_scan_is_committed_failed(platform_env: str) -> None:
    seed_stale_running_scan(platform_env, attempts=3)

    assert run_worker_once(factory(platform_env), platform_env, settings(max_attempts=3)) is None

    assert only_scan(platform_env).status == "failed"


def test_timeout_requeues_scan_with_attempts_left(
    platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_sleeper_runner(monkeypatch, tmp_path)
    with factory(platform_env)() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="queued"))
        session.commit()

    assert run_worker_once(factory(platform_env), platform_env, settings(timeout_seconds=1)) == "scan1"

    scan = load_scan(platform_env, "scan1")
    assert scan.status == "queued"
    assert scan.attempts == 1
    assert scan.error is not None and "timeout" in scan.error
    assert scan.finished_at is None


def test_timeout_at_attempt_budget_commits_failed(
    platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_sleeper_runner(monkeypatch, tmp_path)
    with factory(platform_env)() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="queued", attempts=2))
        session.commit()

    assert run_worker_once(factory(platform_env), platform_env, settings(timeout_seconds=1, max_attempts=3)) == "scan1"

    scan = load_scan(platform_env, "scan1")
    assert scan.status == "failed"
    assert scan.error is not None and "timeout" in scan.error
    assert scan.finished_at is not None


def test_cancellation_terminates_child_during_execution(
    platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_sleeper_runner(monkeypatch, tmp_path)
    session_factory = factory(platform_env)
    with session_factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="queued"))
        session.commit()

    def cancel_during_execution() -> None:
        time.sleep(0.3)
        with session_factory() as session:
            scan = session.get(ScanRow, "scan1")
            assert scan is not None
            scan.status = "cancelled"
            scan.finished_at = utcnow()
            session.commit()

    canceller = threading.Thread(target=cancel_during_execution)
    canceller.start()
    started = time.monotonic()
    handled = run_worker_once(session_factory, platform_env, settings(timeout_seconds=6, poll_seconds=0.05))
    elapsed = time.monotonic() - started
    canceller.join(timeout=5)

    assert handled == "scan1"
    assert elapsed < 3.0, f"worker blocked for {elapsed:.1f}s instead of terminating the cancelled child"
    scan = load_scan(platform_env, "scan1")
    assert scan.status == "cancelled"
    assert scan.finished_at is not None


def test_worker_requeues_scan_when_runner_cannot_launch(
    platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "executable", str(tmp_path / "missing-python"))
    with factory(platform_env)() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="queued"))
        session.commit()

    assert run_worker_once(factory(platform_env), platform_env, settings()) == "scan1"

    scan = load_scan(platform_env, "scan1")
    assert scan.status == "queued"
    assert scan.error is not None and "launch" in scan.error


def test_execute_claimed_scan_kills_child_that_ignores_termination(
    platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import conformdag.platform.worker as worker_module
    from conformdag.platform.worker import RunnerOutcome, execute_claimed_scan

    stubborn = tmp_path / "stubborn-runner"
    stubborn.write_text("#!/bin/sh\ntrap '' TERM\nexec sleep 300\n", encoding="utf-8")
    stubborn.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(stubborn))
    monkeypatch.setattr(worker_module, "_CANCEL_GRACE_SECONDS", 0.2)
    session_factory = factory(platform_env)
    with session_factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="cancelled"))
        session.commit()

    result: dict[str, RunnerOutcome] = {}

    def run() -> None:
        result["outcome"] = execute_claimed_scan(
            session_factory, platform_env, "scan1", settings(poll_seconds=0.05), claim_attempt=0
        )

    thread = threading.Thread(target=run, daemon=True)
    started = time.monotonic()
    thread.start()
    thread.join(timeout=30)
    elapsed = time.monotonic() - started

    assert not thread.is_alive(), "child that ignores SIGTERM was not killed after the grace period"
    assert elapsed < 25.0, f"killing the stubborn child took {elapsed:.1f}s"
    assert result["outcome"].cancelled is True
    assert result["outcome"].error == ""


def test_worker_settings_reject_zero_retention_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONFORMDAG_PLATFORM_RETENTION_KEEP", "0")

    with pytest.raises(ValueError, match="at least one"):
        WorkerSettings.from_environment()
