"""Shared machinery for the PostgreSQL stress scenarios.

A scenario forces the interleavings that matter by holding one actor's transaction open just before its commit,
and also releases actors from a barrier to race freely. Either way the verdict comes from the database: return
values, final rows, and an audit trigger that records every committed write to ``scans``.
"""

from __future__ import annotations

import hashlib
import json
import random
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import quote

import psycopg
import pytest
from sqlalchemy import Connection, Engine, event, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from conformdag.application import ExecutionOutcome, classify_report
from conformdag.platform import runner as runner_module
from conformdag.platform.persistence.models import FindingRow, ScanRow
from conformdag.security.redaction import redact_credentials

if TYPE_CHECKING:
    from tests.platform import postgres_harness
else:
    # The guarded harness lives with the C26 suite next door. Pyright resolves it as tests.platform.
    sys.path.append(str(Path(__file__).resolve().parents[1] / "platform"))
    import postgres_harness

SEED_ENV = "CONFORMDAG_STRESS_SEED"
ITERATIONS_ENV = "CONFORMDAG_STRESS_ITERATIONS"
ARTIFACT_DIR_ENV = "CONFORMDAG_STRESS_ARTIFACT_DIR"
DEFAULT_SEED = 1
DEFAULT_ITERATIONS = 3

# Every wait is bounded. Reaching a bound is a failure with a diagnosis, never a retry.
BARRIER_TIMEOUT_SECONDS = 30.0
OBSERVE_TIMEOUT_SECONDS = 60.0
ACTORS_TIMEOUT_SECONDS = 120.0
_SESSION_EXIT_TIMEOUT_SECONDS = 5.0
_LOCK_TIMEOUT_MS = 10_000
_STATEMENT_TIMEOUT_MS = 30_000


@dataclass(frozen=True)
class StressConfig:
    """Base seed and iteration count. Iteration ``n`` uses seed ``base + n``, so a printed seed reruns alone."""

    seed: int
    iterations: int

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> StressConfig:
        seed = int(environ.get(SEED_ENV) or DEFAULT_SEED)
        iterations = int(environ.get(ITERATIONS_ENV) or DEFAULT_ITERATIONS)
        if iterations < 1:
            raise ValueError(f"{ITERATIONS_ENV} must be at least one")
        return cls(seed, iterations)

    @property
    def seeds(self) -> range:
        return range(self.seed, self.seed + self.iterations)


class EventLog:
    """Thread-safe record of what each actor did, kept for the failure artifact."""

    def __init__(self) -> None:
        self._entries: list[tuple[str, dict[str, object]]] = []
        self._lock = threading.Lock()
        self._started = time.monotonic()

    def record(self, name: str, **details: object) -> None:
        entry: dict[str, object] = {"ms": round((time.monotonic() - self._started) * 1000, 1), "event": name, **details}
        with self._lock:
            self._entries.append((threading.current_thread().name, entry))

    def by_thread(self) -> dict[str, list[dict[str, object]]]:
        grouped: dict[str, list[dict[str, object]]] = {}
        with self._lock:
            for thread, entry in self._entries:
                grouped.setdefault(thread, []).append(entry)
        return grouped


def backend_pid(session: Session) -> int:
    """The server process running this session's transaction, without flushing pending ORM changes."""
    pid = session.connection().scalar(text("SELECT pg_backend_pid()"))
    assert isinstance(pid, int)
    return pid


class Actor:
    """One competing caller. It owns an engine, so its connections are its own."""

    def __init__(self, name: str, factory: sessionmaker[Session]) -> None:
        self.name = name
        self.factory = factory
        self._pause: Callable[[int], None] | None = None
        event.listen(factory, "before_commit", self._run_pause)

    def pause_next_commit(self, pause: Callable[[int], None]) -> None:
        """Call ``pause`` before the next commit, with this transaction's writes sent and its locks held."""
        self._pause = pause

    def _run_pause(self, session: Session) -> None:
        pause, self._pause = self._pause, None
        if pause is not None:
            session.flush()
            pause(backend_pid(session))


class WorkerDied(RuntimeError):
    """A worker killed after its claim committed: the scan stays running until another worker reclaims it."""


class Write(NamedTuple):
    """One committed UPDATE of a scan row, as the server saw it."""

    scan_id: str
    old_status: str
    new_status: str
    old_attempts: int
    new_attempts: int
    report_cleared: bool
    """The new row has no report."""
    only_report_touched: bool
    """Every other column kept its value."""


# A trigger sees every write that commits and none that roll back, whichever code path made it.
_HISTORY_SETUP = (
    """
    CREATE TABLE stress_audit (
        seq bigserial PRIMARY KEY,
        scan_id text NOT NULL,
        old_status text NOT NULL, new_status text NOT NULL,
        old_attempts integer NOT NULL, new_attempts integer NOT NULL,
        report_cleared boolean NOT NULL, only_report_touched boolean NOT NULL
    )
    """,
    """
    CREATE FUNCTION stress_record_write() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF current_setting('stress.seeding', true) IS DISTINCT FROM 'on' THEN
            INSERT INTO stress_audit (
                scan_id, old_status, new_status, old_attempts, new_attempts, report_cleared, only_report_touched
            ) VALUES (
                OLD.id, OLD.status, NEW.status, OLD.attempts, NEW.attempts,
                NEW.report_json IS NULL OR NEW.report_json = 'null'::jsonb,
                (to_jsonb(OLD) - 'report_json') = (to_jsonb(NEW) - 'report_json')
            );
        END IF;
        RETURN NEW;
    END
    $$
    """,
    "CREATE TRIGGER stress_record_write AFTER UPDATE ON scans FOR EACH ROW EXECUTE FUNCTION stress_record_write()",
)
_HISTORY_QUERY = f"SELECT {', '.join(Write._fields)} FROM stress_audit ORDER BY seq"  # noqa: S608 - fixed column names
_DUMPS = {
    "alembic_version": "SELECT * FROM alembic_version",
    "repos": "SELECT * FROM repos ORDER BY id",
    "scans": "SELECT * FROM scans ORDER BY created_at, id",
    "findings": "SELECT * FROM findings ORDER BY id",
    "suppressions": "SELECT * FROM suppressions ORDER BY id",
    "stress_audit": "SELECT * FROM stress_audit ORDER BY seq",
}


def _install_history(factory: sessionmaker[Session]) -> None:
    with factory() as session:
        for statement in _HISTORY_SETUP:
            session.execute(text(statement))
        session.commit()


def _outlast_forced_waits(dbapi_connection: Any, _connection_record: Any) -> None:
    """Allow a deliberately forced lock wait to be observed, while still bounding a real hang.

    The commit matters: it also ends the transaction the harness's own connect hook leaves open, without which
    an autocommit engine cannot use the connection.
    """
    with dbapi_connection.cursor() as cursor:
        cursor.execute(f"SET lock_timeout = '{_LOCK_TIMEOUT_MS}ms'")
        cursor.execute(f"SET statement_timeout = '{_STATEMENT_TIMEOUT_MS}ms'")
    dbapi_connection.commit()


class Iteration:
    """One seeded run of a scenario on its own disposable database."""

    def __init__(self, seed: int, index: int, database: postgres_harness.PostgresTestDatabase) -> None:
        self.seed = seed
        self.index = index
        self.database = database
        self.rng = random.Random(seed)  # noqa: S311 - reproducible test inputs, not secrets
        self.events = EventLog()
        monitor = self.new_factory().kw.get("bind")
        assert isinstance(monitor, Engine)
        # Autocommit, so every read of pg_stat_activity and of the rows is fresh.
        self._monitor = monitor.execution_options(isolation_level="AUTOCOMMIT")

    def new_factory(self) -> sessionmaker[Session]:
        factory = self.database.new_session_factory(initialize=False)
        bind = factory.kw.get("bind")
        assert isinstance(bind, Engine)
        event.listen(bind, "connect", _outlast_forced_waits)
        return factory

    def actor(self, name: str) -> Actor:
        return Actor(name, self.new_factory())

    def session(self) -> Session:
        """A session for seeding and checking, separate from every actor."""
        return self.database.factory()

    @contextmanager
    def seeding(self) -> Iterator[Session]:
        """A committed setup transaction that the write history ignores."""
        with self.session() as session:
            session.execute(text("SET LOCAL stress.seeding = 'on'"))
            yield session
            session.commit()

    def monitor(self) -> Connection:
        return self._monitor.connect()

    def query(self, statement: str, **parameters: object) -> list[dict[str, Any]]:
        with self.monitor() as connection:
            return [dict(row) for row in connection.execute(text(statement), parameters).mappings()]

    def activity(self) -> list[dict[str, Any]]:
        """What every other backend of this database is doing, for diagnoses."""
        return self.query(
            "SELECT pid, application_name, state, wait_event_type, wait_event, pg_blocking_pids(pid) AS blocked_by, "
            "left(query, 200) AS query FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid() ORDER BY pid"
        )

    def wait_until_blocked_or_done(self, holder_pid: int, done: threading.Event) -> bool:
        """Return True once some backend waits on ``holder_pid``, False if the competitor finishes first."""
        deadline = time.monotonic() + OBSERVE_TIMEOUT_SECONDS
        waiting = text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND wait_event_type = 'Lock' AND :holder = ANY(pg_blocking_pids(pid))"
        )
        with self.monitor() as connection:
            while not done.wait(0.01):  # only the observation interval; the server's lock wait is the evidence
                if connection.scalar(waiting, {"holder": holder_pid}):
                    return True
                if time.monotonic() >= deadline:
                    raise AssertionError(
                        f"the competitor neither finished nor waited on backend {holder_pid}: {self.activity()}"
                    )
        return False

    def locked_scans(self) -> int:
        """Count the scan rows that other transactions hold locked right now."""
        with self.monitor() as connection:
            total = connection.scalar(text("SELECT count(*) FROM scans"))
            free = connection.scalar(text("SELECT count(*) FROM (SELECT id FROM scans FOR UPDATE SKIP LOCKED) AS free"))
        assert isinstance(total, int) and isinstance(free, int)
        return total - free

    def scans(self) -> dict[str, ScanRow]:
        with self.session() as session:
            return {scan.id: scan for scan in session.scalars(select(ScanRow))}

    def findings(self) -> list[tuple[int, str, str]]:
        """``(row id, scan id, fingerprint)``; a row id changes when findings are deleted and written again."""
        with self.session() as session:
            rows = session.scalars(select(FindingRow).order_by(FindingRow.id))
            return [(row.id, row.scan_id, row.fingerprint) for row in rows]

    def history(self) -> list[Write]:
        return [Write(**row) for row in self.query(_HISTORY_QUERY)]

    def dump(self) -> dict[str, object]:
        """Every row of the database, for the failure artifact."""
        try:
            present = {row["tablename"] for row in self.query("SELECT tablename FROM pg_tables")}
            return {table: self.query(statement) for table, statement in _DUMPS.items() if table in present}
        except (SQLAlchemyError, psycopg.Error, OSError) as error:
            return {"unavailable": type(error).__name__}


def _named[T](name: str, work: Callable[[], T]) -> T:
    threading.current_thread().name = name
    return work()


def run_actors[T](
    actors: Mapping[str, Callable[[], T]], *, on_failure: Callable[[], None] = lambda: None
) -> dict[str, T]:
    """Run each callable on its own named thread and re-raise the first real failure.

    ``on_failure`` should abort any barrier, so that one failed actor cannot leave the others waiting.
    """
    with ThreadPoolExecutor(max_workers=len(actors)) as pool:
        futures = {name: pool.submit(_named, name, work) for name, work in actors.items()}
        _, pending = wait(futures.values(), timeout=ACTORS_TIMEOUT_SECONDS, return_when=FIRST_EXCEPTION)
        if pending:
            on_failure()
    failures = [(name, error) for name, future in futures.items() if (error := future.exception()) is not None]
    if failures:
        causes = [failure for failure in failures if not isinstance(failure[1], threading.BrokenBarrierError)]
        name, error = (causes or failures)[0]
        error.add_note(f"raised by actor {name}; {len(failures)} of {len(actors)} actors failed")
        raise error
    assert not pending, f"{len(pending)} of {len(actors)} actors were still running after {ACTORS_TIMEOUT_SECONDS}s"
    return {name: future.result() for name, future in futures.items()}


@dataclass(frozen=True)
class Overlap[T, U]:
    first: T
    second: U
    blocked: bool
    """The second actor was seen waiting on a lock the first one held."""


def overlap[T, U](
    run: Iteration,
    first: tuple[str, Callable[[Callable[[int], None]], T]],
    second: tuple[str, Callable[[], U]],
) -> Overlap[T, U]:
    """Run ``second`` while ``first`` holds its transaction open.

    ``first`` receives a pause function and must arrange for it to run while its transaction is open (a commit hook,
    or a call between a claim and its commit). The pause returns only when ``second`` has finished or is waiting on
    one of ``first``'s locks, so the two cannot silently run one after the other. A ``first`` that never paused
    fails here.
    """
    holding = threading.Event()
    finished = threading.Event()
    held: list[bool] = []

    def pause(holder_pid: int) -> None:
        holding.set()
        held.append(run.wait_until_blocked_or_done(holder_pid, finished))

    def lead() -> T:
        try:
            return first[1](pause)
        finally:
            holding.set()

    def follow() -> U:
        try:
            if not holding.wait(BARRIER_TIMEOUT_SECONDS):
                raise AssertionError(f"{first[0]} never reached its pause")
            return second[1]()
        finally:
            finished.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        leading = pool.submit(_named, first[0], lead)
        following = pool.submit(_named, second[0], follow)
        first_result = leading.result()
        second_result = following.result()
    assert held, f"{first[0]} never held its transaction open, so {second[0]} did not overlap it"
    run.events.record("overlap", first=first[0], second=second[0], blocked=held[0])
    return Overlap(first_result, second_result, held[0])


_TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
# Legal transitions, with how much each may add to the attempt count.
_EDGES: dict[tuple[str, str], frozenset[int]] = {
    ("queued", "running"): frozenset({1}),  # claim
    ("queued", "cancelled"): frozenset({0}),
    ("running", "running"): frozenset({0, 1}),  # heartbeat, reclaim
    ("running", "queued"): frozenset({0}),  # retry
    ("running", "succeeded"): frozenset({0}),
    ("running", "failed"): frozenset({0}),
    ("running", "cancelled"): frozenset({0}),
}


def history_violations(history: Iterable[Write], *, pruning: bool = False) -> list[str]:
    """Check every committed write. ``pruning`` allows retention to clear the report of a finished scan."""
    problems: list[str] = []
    for write in history:
        edge = (write.old_status, write.new_status)
        if write.old_status in _TERMINAL:
            # Two workers may prune the same row, so the second write can find the report already gone.
            if not (pruning and write.report_cleared and write.only_report_touched):
                problems.append(f"{write.scan_id}: a {write.old_status} scan was written again, to {write.new_status}")
        elif edge not in _EDGES:
            problems.append(f"{write.scan_id}: illegal transition {edge[0]} -> {edge[1]}")
        elif write.new_attempts - write.old_attempts not in _EDGES[edge]:
            problems.append(
                f"{write.scan_id}: {edge[0]} -> {edge[1]} changed attempts {write.old_attempts} -> {write.new_attempts}"
            )
    return problems


def row_violations(scans: Iterable[ScanRow]) -> list[str]:
    """Check that each scan's timestamps agree with its status."""
    problems: list[str] = []
    for scan in scans:
        claimed, finished = scan.claimed_at is not None, scan.finished_at is not None
        consistent = {
            "queued": not claimed and not finished,
            "running": claimed and not finished,
            "succeeded": finished and not claimed,
            "cancelled": finished and not claimed,
            "failed": finished,  # an exhausted claim keeps its claim time
        }.get(scan.status, False)
        if not consistent:
            problems.append(
                f"{scan.id}: {scan.status} with claimed_at={scan.claimed_at} finished_at={scan.finished_at}"
            )
    return problems


def assert_invariants(run: Iteration, *, pruning: bool = False) -> None:
    problems = history_violations(run.history(), pruning=pruning) + row_violations(run.scans().values())
    assert not problems, "database invariants broken:\n" + "\n".join(problems)


def secrets_of(password: str) -> list[str]:
    """Every form of the password that could reach an artifact, longest first."""
    return sorted({value for value in (password, quote(password, safe="")) if value}, key=len, reverse=True)


def write_artifact(path: Path, payload: Mapping[str, object], secrets: Sequence[str]) -> None:
    """Write a failure record with every known credential removed."""
    document = json.dumps(payload, indent=2, default=str)
    for secret in secrets:
        # Quotes, backslashes and non-ASCII characters are escaped in the document.
        for spelling in (secret, json.dumps(secret)[1:-1]):
            document = document.replace(spelling, "[REDACTED]")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(document, encoding="utf-8")


def _no_names() -> list[str]:
    return []


@dataclass
class StressServer:
    """The guarded maintenance connection, remembering every database this run created."""

    admin: postgres_harness.PostgresAdmin
    created: list[str] = field(default_factory=_no_names)

    @contextmanager
    def database(self) -> Iterator[postgres_harness.PostgresTestDatabase]:
        with self.admin.disposable_database() as database:
            self.created.append(database.name)
            passed = False
            try:
                yield database
                passed = True
            finally:
                # An open connection would make the drop fail and hide the scenario's own error.
                database.dispose_engines()
                leaked = self._end_sessions(database.name)
                if passed:
                    assert not leaked, f"the scenario left {leaked} connection(s) open on {database.name}"

    def _end_sessions(self, name: str) -> int:
        """Wait for one owned database's connections to close; terminate and count any that stay."""
        postgres_harness.validate_owned_database(name, self.admin.owned_database_names)
        sessions = text("SELECT pid FROM pg_stat_activity WHERE datname = :name AND backend_type = 'client backend'")
        deadline = time.monotonic() + _SESSION_EXIT_TIMEOUT_SECONDS
        with self.admin.engine.execution_options(isolation_level="AUTOCOMMIT").connect() as connection:
            while (pids := connection.scalars(sessions, {"name": name}).all()) and time.monotonic() < deadline:
                time.sleep(0.02)  # backends exit shortly after their client closes
            for pid in pids:
                connection.execute(text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid})
        return len(pids)

    def assert_no_leftovers(self) -> None:
        parameters = {"names": self.created}
        with self.admin.engine.connect() as connection:
            databases = connection.scalars(
                text("SELECT datname FROM pg_database WHERE datname = ANY(:names)"), parameters
            ).all()
            backends = connection.scalar(
                text("SELECT count(*) FROM pg_stat_activity WHERE datname = ANY(:names)"), parameters
            )
        assert not databases and backends == 0, f"the run left databases {databases} and {backends} backend(s)"


@dataclass(frozen=True)
class Stress:
    """What one stress test gets: its seeds and a database per iteration."""

    server: StressServer
    config: StressConfig
    artifacts: Path
    node_id: str

    @property
    def seeds(self) -> range:
        return self.config.seeds

    @contextmanager
    def iteration(self, seed: int, *, migrate: bool = True) -> Iterator[Iteration]:
        with self.server.database() as database:
            if migrate:
                _install_history(database.initialize())
            run = Iteration(seed, seed - self.config.seed, database)
            passed = False
            try:
                yield run
                passed = True
            finally:
                if not passed:
                    self._preserve(run, sys.exception())

    def _preserve(self, run: Iteration, error: BaseException | None) -> None:
        test = self.node_id.rsplit("::", maxsplit=1)[-1]
        digest = hashlib.sha256(self.node_id.encode()).hexdigest()[:8]
        path = self.artifacts / f"{test}-{digest}-seed{run.seed}.json"
        rerun = f"{SEED_ENV}={run.seed} {ITERATIONS_ENV}=1 mise run test:stress -- {self.node_id}"
        summary = f"stress iteration {run.index + 1}/{self.config.iterations}, seed {run.seed}"
        write_artifact(
            path,
            {
                "test": self.node_id,
                "seed": run.seed,
                "iteration": run.index + 1,
                "iterations": self.config.iterations,
                "rerun": rerun,
                "error": redact_credentials("".join(traceback.format_exception(error))) if error else None,
                "events": run.events.by_thread(),
                "rows": run.dump(),
            },
            secrets_of(str(run.database.url.password or "")),
        )
        if error is not None:
            error.add_note(f"{summary}\nrerun: {rerun}\nrows and events: {path}")


_STANDARD = "# Standards\n\n## Ownership\n\nEvery DAG declares an approved owner.\n"


def make_repository(root: Path, *, dags: int = 1, gate: bool = False, broken: bool = False) -> Path:
    """Build a repository the real runner scans in a fraction of a second.

    It has one owner policy and ``dags`` DAG files without an owner. ``gate`` adds a no-new-findings quality gate.
    ``broken`` adds a file that cannot parse, so the scan is incomplete and the runner records a failure.
    """
    (root / "dags").mkdir(parents=True)
    (root / "standards.md").write_text(_STANDARD, encoding="utf-8")
    gates = "quality_gates:\n  - id: no-regressions\n    rules:\n      - type: no-new-findings\n" if gate else ""
    (root / "pack.yaml").write_text(
        f"""schema_version: "1"
id: conformdag-stress
version: 1.0.0
policies:
  - id: AIR-DET-001
    title: Every DAG has an approved owner
    version: 1.0.0
    status: ACTIVE
    severity: high
    airflow_profiles: ["3.3.0"]
    ownership: {{owner: platform}}
    source:
      document: standards.md
      section: Ownership
      version: "1"
      content_hash: {hashlib.sha256(_STANDARD.encode()).hexdigest()}
    invariant: Every DAG declares an approved owner.
    safe_path: An owner is present and belongs to the configured allow-list.
    enforcement: {{type: deterministic, deterministic_checks: [effective-owner], blocking: true}}
    configuration: {{kind: required-owner, allowed_values: [platform]}}
{gates}""",
        encoding="utf-8",
    )
    for number in range(dags):
        (root / "dags" / f"unowned_{number}.py").write_text(
            f"from airflow.sdk import DAG\n\nwith DAG(dag_id='unowned_{number}', schedule=None):\n    pass\n",
            encoding="utf-8",
        )
    if broken:
        (root / "dags" / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    return root


class InProcessRunner:
    """The real runner, run in this process on an actor's connections, with an optional stop after its scan."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._factories: dict[str, sessionmaker[Session]] = {}
        self._after_scan: dict[str, Callable[[], None]] = {}
        self.gate_passed: dict[str, bool | None] = {}
        """Each thread's latest quality gate verdict; pruning later removes it from the scan row."""
        self.outcomes: dict[str, ExecutionOutcome] = {}
        """Each thread's latest scan outcome. A rejected transition leaves no trace of it in the database."""
        scan_repository = runner_module.execute_application_scan

        def scan_then_stop(*args: Any, **kwargs: Any) -> Any:
            result = scan_repository(*args, **kwargs)
            thread = threading.current_thread().name
            self.gate_passed[thread] = None if result.gate_result is None else result.gate_result.passed
            self.outcomes[thread] = classify_report(result.report)
            stop = self._after_scan.pop(thread, None)
            if stop is not None:
                stop()
            return result

        monkeypatch.setattr(runner_module, "execute_application_scan", scan_then_stop)
        # The runner only passes its DSN on to the factory, so the actor's name can stand in for one.
        monkeypatch.setattr(runner_module, "create_session_factory", self._factories.__getitem__)

    def stop_after_scan(self, actor: Actor, stop: Callable[[], None]) -> None:
        """Call ``stop`` when the actor's next run has scanned the repository and not yet persisted anything."""
        self._after_scan[actor.name] = stop

    def run(self, actor: Actor, scan_id: str, attempt: int) -> int:
        """Return the runner's exit code. Stops and gate verdicts work only on the thread named after the actor."""
        self._factories[actor.name] = actor.factory
        return runner_module.execute_scan(scan_id, actor.name, attempt)
