"""A platform command that cannot start reports one error and exits 2."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from invalid_input_support import assert_one_error
from typer.testing import CliRunner, Result

from conformdag.cli import app

_PASSWORD = "database-password-value"
_SERVE = ("serve",)
_WORKER = ("worker",)
_BASELINE = ("baseline", "set", "scan1")


@pytest.fixture(autouse=True)
def platform_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        if name.startswith(("CONFORMDAG_PLATFORM_", "CONFORMDAG_WORKER_")) or name == "CONFORMDAG_WORKSPACE":
            monkeypatch.delenv(name)
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", f"sqlite:///{tmp_path / 'platform.db'}")
    monkeypatch.chdir(tmp_path)


def _start(command: tuple[str, ...]) -> Result:
    """Run a command that must stop before the server or the worker loop."""
    with patch("uvicorn.run") as server, patch("conformdag.platform.worker.run_worker") as worker:
        result = CliRunner().invoke(app, list(command))
    server.assert_not_called()
    worker.assert_not_called()
    return result


def _tables_and_revisions(database: Path) -> tuple[list[str], list[str]]:
    """Return the table names and the stored Alembic revisions of a SQLite database."""
    with closing(sqlite3.connect(database)) as connection:
        tables = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name").fetchall()
        revisions = connection.execute("SELECT version_num FROM alembic_version").fetchall()
    return [str(row[0]) for row in tables], [str(row[0]) for row in revisions]


@pytest.mark.parametrize("command", [_SERVE, _WORKER])
def test_the_database_url_is_required(monkeypatch: pytest.MonkeyPatch, command: tuple[str, ...]) -> None:
    monkeypatch.delenv("CONFORMDAG_PLATFORM_DSN")

    assert_one_error(_start(command), "platform requires CONFORMDAG_PLATFORM_DSN")


@pytest.mark.parametrize(
    ("command", "name", "value", "expected"),
    [
        (_SERVE, "CONFORMDAG_PLATFORM_RETENTION_KEEP", "many", "invalid literal for int()"),
        (_WORKER, "CONFORMDAG_PLATFORM_RETENTION_KEEP", "0", "retention_keep"),
        (_SERVE, "CONFORMDAG_PLATFORM_CORS_ORIGINS", "*", "wildcard CORS origins are not supported"),
        (_SERVE, "CONFORMDAG_WORKSPACE", "gone.yaml", "workspace file not found: "),
        (_WORKER, "CONFORMDAG_WORKER_POLL_SECONDS", "soon", "could not convert string to float"),
        (_WORKER, "CONFORMDAG_WORKER_POLL_SECONDS", "nan", "CONFORMDAG_WORKER_POLL_SECONDS must be finite"),
        (_WORKER, "CONFORMDAG_WORKER_MAX_ATTEMPTS", "0", "CONFORMDAG_WORKER_MAX_ATTEMPTS must be at least one"),
    ],
)
def test_a_platform_variable_that_does_not_parse(
    monkeypatch: pytest.MonkeyPatch, command: tuple[str, ...], name: str, value: str, expected: str
) -> None:
    monkeypatch.setenv(name, value)

    assert_one_error(_start(command), expected)


@pytest.mark.parametrize("command", [_SERVE, _WORKER, _BASELINE])
@pytest.mark.parametrize(
    ("dsn", "expected"),
    [
        pytest.param("not-a-url", "Could not parse SQLAlchemy URL", id="not-a-url"),
        pytest.param("nodb://host/db", "Can't load plugin", id="unknown-dialect"),
        pytest.param("postgresql://u@127.0.0.1:1/db", "No module named 'psycopg2'", id="driver-missing"),
        pytest.param("postgresql+psycopg://u@127.0.0.1:port/db", "invalid literal for int()", id="bad-port"),
        pytest.param("postgresql+psycopg://u:pw@127.0.0.1:1/db", "Connection refused", id="unreachable"),
        pytest.param("sqlite:///missing/platform.db", "No such file or directory", id="folder-missing"),
        pytest.param("sqlite:///file/platform.db", "Not a directory", id="folder-is-a-file"),
        pytest.param("sqlite:///file", "file is not a database", id="not-a-database"),
    ],
)
def test_a_database_that_cannot_be_used_at_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: tuple[str, ...], dsn: str, expected: str
) -> None:
    (tmp_path / "file").write_text("not a database, only text\n" * 40, encoding="utf-8")
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", dsn)

    assert_one_error(_start(command), expected)


@pytest.mark.parametrize("command", [_SERVE, _WORKER, _BASELINE])
def test_a_database_at_an_unknown_revision_is_reported_and_left_unchanged(
    tmp_path: Path, command: tuple[str, ...]
) -> None:
    database = tmp_path / "platform.db"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE alembic_version (version_num TEXT NOT NULL)")
        connection.execute("INSERT INTO alembic_version VALUES ('retired_test_revision')")
        connection.commit()
    before = _tables_and_revisions(database)
    assert before == (["alembic_version"], ["retired_test_revision"])

    result = _start(command)

    assert_one_error(result, "the platform database could not be migrated", "retired_test_revision")
    assert _tables_and_revisions(database) == before


@pytest.mark.parametrize("command", [_SERVE, _WORKER, _BASELINE])
@pytest.mark.parametrize(
    "dsn",
    [
        pytest.param("u:{}@127.0.0.1:1/db", id="unreachable"),
        # The part after the first "@" becomes the host or the port, which the libraries quote.
        pytest.param("u:x@{}@nowhere.invalid/db", id="at-sign"),
        pytest.param("u:x@y:{}@127.0.0.1:1/db", id="at-sign-and-colon"),
        # The migration tool quotes the whole URL when it contains "%".
        pytest.param("u:x/%40{}@127.0.0.1:1/db", id="percent"),
        pytest.param("u:x\\/%40{}@127.0.0.1:1/db", id="percent-and-backslash"),
    ],
)
def test_the_database_password_is_not_shown(
    monkeypatch: pytest.MonkeyPatch, command: tuple[str, ...], dsn: str
) -> None:
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", "postgresql+psycopg://" + dsn.format(_PASSWORD))

    result = _start(command)

    assert_one_error(result)
    assert _PASSWORD not in result.stderr
