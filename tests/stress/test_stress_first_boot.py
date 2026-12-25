"""Parallel first boot: many processes migrate one empty database, and the schema reaches head exactly once.

The children start from a barrier and are then held until every one of them is waiting inside the server. An
uncommitted ``CREATE TABLE alembic_version`` stops whichever child starts migrating, so the others have to queue
behind it, or, without the migration lock, run the same DDL beside it and fail.
"""

from __future__ import annotations

import os
import selectors
import subprocess
import sys
import time
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from stress_support import OBSERVE_TIMEOUT_SECONDS, Iteration, Stress, postgres_harness

from conformdag.platform.persistence import migrations
from conformdag.platform.persistence.models import Base
from conformdag.security.redaction import redact_credentials

pytestmark = pytest.mark.stress

# The URL arrives on stdin so that it never appears in a process list. Alembic logs each step it runs.
_CHILD = """
import logging
import sys

logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(name)s %(message)s")

from conformdag.platform.persistence.migrations import initialize_session_factory

url = sys.stdin.readline().rstrip("\\n")
print("ready", flush=True)
sys.stdin.readline()
initialize_session_factory(url).kw["bind"].dispose()
"""
_APPLICATION = "c56-boot-"
_CHILD_SERVER_TIMEOUT_MS = 60_000
_CHILD_TIMEOUT_SECONDS = 60.0


def test_parallel_first_boots_reach_head_exactly_once(stress: Stress) -> None:
    for seed in stress.seeds:
        with stress.iteration(seed, migrate=False) as run:
            _boot_together(run)


def _boot_together(run: Iteration) -> None:
    url = run.database.url.render_as_string(hide_password=False)
    order = list(range(run.rng.randint(6, 10)))
    run.rng.shuffle(order)
    children: dict[int, subprocess.Popen[str]] = {}
    blocker = run.new_factory()()
    try:
        blocker.execute(text("CREATE TABLE alembic_version (version_num varchar(32))"))
        for number in sorted(order):
            children[number] = _spawn(url, number)
        _await_ready(children)
        for number in order:
            _send(children[number], "go")
        run.events.record("released", order=order)

        waits = _wait_until_all_wait(run, children)
        run.events.record("waiting", backends=waits)
        blocker.rollback()

        logs: dict[int, str] = {}
        failed: dict[int, str] = {}
        for number, child in children.items():
            _, errors = child.communicate(timeout=_CHILD_TIMEOUT_SECONDS)
            logs[number] = redact_credentials(errors)
            if child.returncode:
                failed[number] = logs[number][-1500:]
        run.events.record("exited", codes={number: child.returncode for number, child in children.items()})
        assert not failed, f"{len(failed)} of {len(children)} first boots failed: {failed}"
    finally:
        blocker.rollback()  # before stopping anything, so that no server process stays waiting on it
        blocker.close()
        for child in children.values():
            if child.poll() is None:
                child.kill()
                child.communicate()

    migrators = [number for number, log in logs.items() if "Running upgrade" in log]
    assert len(migrators) == 1, f"children {migrators} each ran migration steps"
    assert [row["version_num"] for row in run.query("SELECT version_num FROM alembic_version")] == [_head()]
    tables = {row["tablename"] for row in run.query("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}
    assert tables == {*Base.metadata.tables, "alembic_version"}


def _spawn(url: str, number: int) -> subprocess.Popen[str]:
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("PG") and name not in {postgres_harness.TEST_DSN_ENV, "CONFORMDAG_PLATFORM_DSN"}
    }
    environment["PGOPTIONS"] = (
        f"-c statement_timeout={_CHILD_SERVER_TIMEOUT_MS} -c lock_timeout={_CHILD_SERVER_TIMEOUT_MS}"
    )
    environment["PGCONNECT_TIMEOUT"] = "15"
    environment["PGAPPNAME"] = f"{_APPLICATION}{number}"
    child = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-c", _CHILD],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
    )
    _send(child, url)
    return child


def _send(child: subprocess.Popen[str], line: str) -> None:
    assert child.stdin is not None
    child.stdin.write(f"{line}\n")
    child.stdin.flush()


def _await_ready(children: dict[int, subprocess.Popen[str]]) -> None:
    deadline = time.monotonic() + _CHILD_TIMEOUT_SECONDS
    for number, child in children.items():
        assert child.stdout is not None
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            assert selector.select(max(0.0, deadline - time.monotonic())), f"child {number} never became ready"
        assert child.stdout.readline() == "ready\n", f"child {number} exited before it was ready"


def _wait_until_all_wait(run: Iteration, children: dict[int, subprocess.Popen[str]]) -> list[str]:
    """Return what each child waits for, once all of them are waiting on a lock at the same moment."""
    expected = {f"{_APPLICATION}{number}" for number in children}
    deadline = time.monotonic() + OBSERVE_TIMEOUT_SECONDS
    while True:
        rows = run.query(
            "SELECT application_name, wait_event FROM pg_stat_activity WHERE datname = current_database() "
            "AND application_name LIKE :prefix AND wait_event_type = 'Lock' ORDER BY application_name",
            prefix=f"{_APPLICATION}%",
        )
        if {row["application_name"] for row in rows} == expected:
            return [f"{row['application_name']} on {row['wait_event']}" for row in rows]
        exited = [number for number, child in children.items() if child.poll() is not None]
        assert not exited, f"children {exited} exited before all first boots overlapped"
        assert time.monotonic() < deadline, f"not every first boot reached a lock wait: {run.activity()}"
        time.sleep(0.02)  # only the polling interval; the server's lock waits are the evidence


def _head() -> str:
    config = Config()
    config.set_main_option("script_location", str(Path(migrations.__file__).resolve().parent.parent / "migrations"))
    head = ScriptDirectory.from_config(config).get_current_head()
    assert head is not None
    return head
