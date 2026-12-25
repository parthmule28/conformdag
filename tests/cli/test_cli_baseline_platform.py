"""CLI baseline and platform command tests."""

from pathlib import Path
from typing import NoReturn
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from conformdag.cli import app


def test_baseline_set_reports_platform_initialization_sqlalchemy_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.exc import SQLAlchemyError

    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", "sqlite:///platform.db")
    monkeypatch.setenv("CONFORMDAG_PLATFORM_TOKEN", "secret-token")

    def fail_initialize_session_factory(_dsn: str) -> NoReturn:
        raise SQLAlchemyError("migration failed")

    monkeypatch.setattr(
        "conformdag.platform.persistence.migrations.initialize_session_factory",
        fail_initialize_session_factory,
    )

    result = CliRunner().invoke(app, ["baseline", "set", "scan1"])

    assert result.exit_code == 2
    assert "migration failed" in result.stderr


def test_baseline_set_marks_scan_in_platform_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.db import RepositoryRow, ScanRow, initialize_session_factory

    dsn = f"sqlite:///{tmp_path / 'platform.db'}"
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", dsn)
    monkeypatch.setenv("CONFORMDAG_PLATFORM_TOKEN", "secret-token")
    factory = initialize_session_factory(dsn)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="core-dags", path=str(tmp_path)))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="succeeded", complete=True))
        session.commit()

    result = CliRunner().invoke(app, ["baseline", "set", "scan1"])

    assert result.exit_code == 0
    assert "baseline set" in result.stdout
    with factory() as session:
        repository = session.get(RepositoryRow, "repo1")
        assert repository is not None
        assert repository.baseline_scan_id == "scan1"


def test_baseline_eligibility_rejects_ineligible_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.db import RepositoryRow, ScanRow, initialize_session_factory

    dsn = f"sqlite:///{tmp_path / 'platform.db'}"
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", dsn)
    monkeypatch.setenv("CONFORMDAG_PLATFORM_TOKEN", "secret-token")
    factory = initialize_session_factory(dsn)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="core-dags", path=str(tmp_path)))
        for status in ("queued", "failed", "cancelled"):
            session.add(ScanRow(id=f"scan-{status}", repository_id="repo1", status=status))
        session.add(ScanRow(id="scan-incomplete", repository_id="repo1", status="succeeded", complete=False))
        session.commit()

    for scan_id in ("scan-queued", "scan-failed", "scan-cancelled", "scan-incomplete"):
        result = CliRunner().invoke(app, ["baseline", "set", scan_id])

        assert result.exit_code == 2
        assert "eligible" in result.stderr
        assert result.stderr.count("error:") == 1, "intentional exits must not be re-caught and re-failed"

    with factory() as session:
        repository = session.get(RepositoryRow, "repo1")
        assert repository is not None
        assert repository.baseline_scan_id is None


def test_baseline_set_missing_scan_reports_single_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.db import RepositoryRow, initialize_session_factory

    dsn = f"sqlite:///{tmp_path / 'platform.db'}"
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", dsn)
    monkeypatch.setenv("CONFORMDAG_PLATFORM_TOKEN", "secret-token")
    factory = initialize_session_factory(dsn)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="core-dags", path=str(tmp_path)))
        session.commit()

    result = CliRunner().invoke(app, ["baseline", "set", "missing-scan"])

    assert result.exit_code == 2
    assert result.stderr.count("error:") == 1
    assert "scan not found: missing-scan" in result.stderr


@pytest.mark.parametrize("command", ["serve", "worker"])
def test_platform_command_preserves_startup_and_error_channels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    database = tmp_path / "platform.db"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", f"sqlite:///{database}")
    with patch("uvicorn.run") as serve, patch("conformdag.platform.worker.run_worker") as worker:
        result = CliRunner().invoke(app, [command])
    assert result.exit_code == 0
    assert result.stdout == ""
    assert database.is_file()
    if command == "serve":
        assert result.stderr == ""
        assert serve.call_count == 1
        assert serve.call_args.kwargs == {"host": "127.0.0.1", "port": 8642, "log_level": "info"}
        worker.assert_not_called()
    else:
        assert result.stderr == "platform worker started\n"
        assert worker.call_count == 1
        assert worker.call_args.args[1] == f"sqlite:///{database}"
        serve.assert_not_called()

    startup_error = OSError("fixture startup failure")
    with patch(
        "conformdag.platform.persistence.migrations.initialize_session_factory",
        side_effect=startup_error,
    ):
        failure = CliRunner().invoke(app, [command])
    assert failure.exception is startup_error
    assert failure.stdout == failure.stderr == ""
