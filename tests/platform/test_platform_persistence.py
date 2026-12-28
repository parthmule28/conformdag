"""Platform migration, retention, and persistence tests."""

import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from platform_api_support import factory
from pydantic import ValidationError
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from stored_reports import check_every_stored_report

from conformdag.models import (
    ScanReport,
)
from conformdag.platform.app import PlatformSettings
from conformdag.platform.db import (
    RepositoryRow,
    ScanRow,
    initialize_session_factory,
    prune_scan_artifact,
    retention_target_scan_ids,
)


def test_first_boot_migrations_are_serialized(tmp_path: Path) -> None:
    dsn = f"sqlite:///{tmp_path / 'first-boot.db'}"
    errors: list[BaseException] = []

    def initialize() -> None:
        try:
            initialize_session_factory(dsn)
        except BaseException as exc:  # pragma: no cover - assertion captures any migration race
            errors.append(exc)

    threads = [threading.Thread(target=initialize) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []


def test_sqlite_migration_lock_is_shared_with_the_database_volume(tmp_path: Path) -> None:
    from conformdag.platform.db import migration_lock_path

    database = tmp_path / "first-boot.db"

    assert migration_lock_path(f"sqlite:///{database}") == tmp_path / ".first-boot.db.conformdag-migrations.lock"


def test_postgres_migration_lock_uses_database_advisory_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy.pool import NullPool

    from conformdag.platform.persistence import migrations

    dsn = "postgresql+psycopg://platform@db/conformdag"
    statements: list[str] = []
    parameters: list[object] = []
    engine_options: list[object] = []
    commit_calls = 0
    dispose_calls = 0

    class FakeConnection:
        def __enter__(self) -> "FakeConnection":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, statement: object, params: object) -> None:
            statements.append(str(statement))
            parameters.append(params)

        def commit(self) -> None:
            nonlocal commit_calls
            commit_calls += 1
            return None

    class FakeEngine:
        def connect(self) -> FakeConnection:
            return FakeConnection()

        def dispose(self) -> None:
            nonlocal dispose_calls
            dispose_calls += 1
            return None

    def fake_create_engine(*_args: object, **_kwargs: object) -> FakeEngine:
        engine_options.append(_kwargs.get("poolclass"))
        return FakeEngine()

    def fake_upgrade(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(migrations, "create_engine", fake_create_engine)
    monkeypatch.setattr("alembic.command.upgrade", fake_upgrade)

    migrations.run_migrations(dsn)

    assert len(statements) == 2
    assert "pg_advisory_lock" in statements[0]
    assert "pg_advisory_unlock" in statements[1]
    assert parameters == [{"lock_key": dsn}, {"lock_key": dsn}]
    assert engine_options == [NullPool]
    assert commit_calls == 2
    assert dispose_calls == 1


def test_postgres_migration_failure_unlocks_and_disposes(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy.pool import NullPool

    from conformdag.platform.persistence import migrations

    dsn = "postgresql+psycopg://platform@db/conformdag"
    statements: list[str] = []
    parameters: list[object] = []
    engine_options: list[object] = []
    commit_calls = 0
    dispose_calls = 0

    class FakeConnection:
        def __enter__(self) -> "FakeConnection":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, statement: object, params: object) -> None:
            statements.append(str(statement))
            parameters.append(params)

        def commit(self) -> None:
            nonlocal commit_calls
            commit_calls += 1

    class FakeEngine:
        def connect(self) -> FakeConnection:
            return FakeConnection()

        def dispose(self) -> None:
            nonlocal dispose_calls
            dispose_calls += 1

    def fake_create_engine(*_args: object, **kwargs: object) -> FakeEngine:
        engine_options.append(kwargs.get("poolclass"))
        return FakeEngine()

    def fail_upgrade(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("migration failed")

    monkeypatch.setattr(migrations, "create_engine", fake_create_engine)
    monkeypatch.setattr("alembic.command.upgrade", fail_upgrade)

    with pytest.raises(RuntimeError, match="migration failed"):
        migrations.run_migrations(dsn)

    assert len(statements) == 2
    assert "pg_advisory_lock" in statements[0]
    assert "pg_advisory_unlock" in statements[1]
    assert parameters == [{"lock_key": dsn}, {"lock_key": dsn}]
    assert engine_options == [NullPool]
    assert commit_calls == 2
    assert dispose_calls == 1


def test_suppression_identity_migration_deduplicates_existing_rows(tmp_path: Path) -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text

    database = tmp_path / "duplicate-suppressions.db"
    dsn = f"sqlite:///{database}"
    config = Config(str(Path("src/conformdag/platform/alembic.ini").resolve()))
    config.set_main_option("script_location", str(Path("src/conformdag/platform/migrations").resolve()))
    config.set_main_option("sqlalchemy.url", dsn)
    command.upgrade(config, "0003")
    engine = create_engine(dsn)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO suppressions "
                "(id, policy_id, fingerprint, reason, owner, created_at, expires_at, source) "
                "VALUES (:id, :policy_id, :fingerprint, :reason, :owner, :created_at, :expires_at, :source)"
            ),
            [
                {
                    "id": "suppression-1",
                    "policy_id": "AIR-DET-001",
                    "fingerprint": "a" * 64,
                    "reason": "first",
                    "owner": "platform",
                    "created_at": "2026-01-01 00:00:00",
                    "expires_at": "2099-01-01 00:00:00",
                    "source": "platform",
                },
                {
                    "id": "suppression-2",
                    "policy_id": "AIR-DET-001",
                    "fingerprint": "a" * 64,
                    "reason": "duplicate",
                    "owner": "platform",
                    "created_at": "2026-01-02 00:00:00",
                    "expires_at": "2099-01-01 00:00:00",
                    "source": "platform",
                },
            ],
        )

    command.upgrade(config, "head")

    with engine.connect() as connection:
        count = connection.scalar(
            text("SELECT COUNT(*) FROM suppressions WHERE policy_id = 'AIR-DET-001' AND fingerprint = :fingerprint"),
            {"fingerprint": "a" * 64},
        )
    assert count == 1


def test_findings_migration_adds_nullable_end_line(platform_env: str) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        bind = session.get_bind()
        columns = {column["name"]: column for column in sa_inspect(bind).get_columns("findings")}

    assert "end_line" in columns
    assert columns["end_line"]["nullable"] is True


def test_retention_zero_is_rejected() -> None:
    with pytest.raises(ValidationError):
        PlatformSettings(dsn="sqlite:///x", retention_keep=0)


def test_retention_target_scan_ids_protect_newest_with_zero_keep(platform_env: str) -> None:
    with factory(platform_env)() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        for index in range(3):
            session.add(
                ScanRow(
                    id=f"scan{index}", repository_id="repo1", status="succeeded", report_json={"report_version": "2"}
                )
            )
        session.commit()

        targets = retention_target_scan_ids(session, "repo1", keep=0)

    assert targets == ["scan0", "scan1"]


def test_retention_clears_artifacts_and_keeps_findings(platform_env: str) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        for index in range(4):
            session.add(
                ScanRow(
                    id=f"scan{index}",
                    repository_id="repo1",
                    status="succeeded",
                    report_json={"report_version": "2"},
                )
            )
        session.commit()

        targets = retention_target_scan_ids(session, "repo1", keep=2)
        for scan_id in targets:
            prune_scan_artifact(session, scan_id)
        session.commit()

        scans = {scan.id: scan for scan in session.scalars(select(ScanRow)).all()}
        assert targets == ["scan0", "scan1"]
        assert scans["scan0"].report_json is None
        assert scans["scan1"].report_json is None
        assert scans["scan2"].report_json is not None
        assert scans["scan3"].report_json is not None
        assert len(scans) == 4


def test_retention_order_is_deterministic_for_equal_timestamps(platform_env: str) -> None:
    created = datetime(2026, 1, 1, tzinfo=UTC)
    with factory(platform_env)() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        for scan_id in ("scan-a", "scan-c", "scan-b"):
            session.add(
                ScanRow(
                    id=scan_id,
                    repository_id="repo1",
                    status="succeeded",
                    created_at=created,
                    report_json={"report_version": "2"},
                )
            )
        session.commit()

        targets = retention_target_scan_ids(session, "repo1", keep=1)

    assert targets == ["scan-a", "scan-b"]


def test_scan_claim_indexes_exist(platform_env: str) -> None:
    with factory(platform_env)() as session:
        indexes = sa_inspect(session.get_bind()).get_indexes("scans")

    index_columns = {tuple(index["column_names"]) for index in indexes}
    assert ("status", "created_at") in index_columns
    assert ("status", "claimed_at") in index_columns


def test_parse_cache_round_trip_is_faithful(
    build_repository: Callable[[Path], Path], platform_env: str, tmp_path: Path
) -> None:
    _ = platform_env
    from conformdag.analysis import ParseCache, SourceFile, analyze_source
    from conformdag.scan import scan_repository

    build_repository(tmp_path)
    cache_dir = tmp_path / "parse-cache"
    cache = ParseCache(cache_dir)
    source = SourceFile(
        path=tmp_path / "dags" / "sample.py",
        relative_path="dags/sample.py",
        content="from airflow import DAG\n\ndag = DAG(dag_id='x')\n",
        content_hash="a" * 64,
    )

    fresh, fresh_issue = analyze_source(source)
    cached, cached_issue = analyze_source(source, cache)
    hit, hit_issue = analyze_source(source, cache)
    assert fresh is not None and cached is not None and hit is not None
    assert fresh_issue is None and cached_issue is None and hit_issue is None
    assert hit == cached, "cache hit must equal the freshly parsed model"
    assert hit.dags == fresh.dags
    assert hit.source is source
    assert len(list(cache_dir.glob("*.pkl"))) == 1

    scanned_cached = scan_repository(_scan_repo(tmp_path), parse_cache=cache)
    scanned_plain = scan_repository(_scan_repo(tmp_path), parse_cache=None)
    assert scanned_cached.result_fingerprint == scanned_plain.result_fingerprint
    _ = ScanReport


def _scan_repo(tmp_path: Path) -> Path:
    from shutil import copyfile

    root = tmp_path / "scan-repo"
    if not (root / "policies").is_dir():
        (root / "policies").mkdir(parents=True)
        (root / "standards").mkdir(parents=True)
        (root / "dags").mkdir(parents=True)
        copyfile("policies/pack.yaml", root / "policies" / "pack.yaml")
        copyfile("standards/dag-authoring.md", root / "standards" / "dag-authoring.md")
        (root / "conformdag.yaml").write_text(
            'config_version: "1"\nscan:\n  policy_pack: policies/pack.yaml\n',
            encoding="utf-8",
        )
        (root / "dags" / "dag.py").write_text(
            "from datetime import timedelta\n"
            "from airflow import DAG\n"
            "from airflow.providers.standard.operators.empty import EmptyOperator\n"
            "dag = DAG(dag_id='clean', default_args={'owner': 'platform'}, tags=['domain:data', 'owner'])\n"
            "task = EmptyOperator(\n"
            "    task_id='t', retries=2,\n"
            "    execution_timeout=timedelta(seconds=300), retry_delay=timedelta(seconds=60)\n"
            ")\n",
            encoding="utf-8",
        )
    return root


def test_scan_lists_know_every_form_of_a_stored_report(tmp_path: Path) -> None:
    with factory(f"sqlite:///{tmp_path / 'platform.db'}")() as session:
        check_every_stored_report(session)
