"""Platform runner outcomes and application scan parity tests."""

import hashlib
import json
import logging
import os
import threading
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shutil import copyfile
from typing import Any, NoReturn, cast

import pytest
from platform_api_support import factory, load_scan, seed_running_scan
from platform_api_support import log_extra as _log_extra
from platform_api_support import write_yaml as _write_yaml
from ruamel.yaml import YAML
from sqlalchemy import select
from sqlalchemy.orm import Session

from conformdag.application import (
    BaselineInput,
    ScanOptions,
    ScanOverrides,
    resolve_effective_configuration,
)
from conformdag.application import execute_scan as execute_application_scan
from conformdag.baselines import Baseline
from conformdag.models import (
    AirflowProfile,
    FindingStatus,
    GateResult,
    RunIssue,
    RunMetadata,
    RuntimeObservation,
    ScanReport,
    Suppression,
)
from conformdag.platform.db import (
    FindingRow,
    RepositoryRow,
    ScanRow,
    SuppressionRow,
    initialize_session_factory,
    new_suppression_id,
    prune_scan_artifact,
    utcnow,
)
from conformdag.platform.domain import ScanStatus
from conformdag.platform.worker import WorkerSettings, run_worker_once


def queue_repository_with_syntax_error(platform_env: str, tmp_path: Path) -> str:
    """Register one repository whose DAG cannot parse and return a running scan id."""
    root = tmp_path / "broken-repo"
    (root / "dags").mkdir(parents=True)
    (root / "dags/broken.py").write_text("def broken(:\n", encoding="utf-8")
    (root / "pack.yaml").write_text("schema_version: '1'\nid: x\nversion: '1'\npolicies: []\n", encoding="utf-8")
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(
            RepositoryRow(
                id="repo-broken",
                name="broken",
                path=str(root),
                policy_pack=str(root / "pack.yaml"),
            )
        )
        scan = ScanRow(id="scan-broken", repository_id="repo-broken", status="running")
        session.add(scan)
        session.commit()
        return scan.id


def queue_repository_with_unresolved_retry(platform_env: str, tmp_path: Path) -> str:
    """Register one repository whose retry values cannot be resolved statically."""
    root = tmp_path / "dynamic-repo"
    (root / "policies").mkdir(parents=True)
    (root / "standards").mkdir()
    (root / "dags").mkdir()
    copyfile("policies/pack.yaml", root / "policies/pack.yaml")
    copyfile("standards/dag-authoring.md", root / "standards/dag-authoring.md")
    (root / "dags/dynamic.py").write_text(
        "from airflow.decorators import task\n"
        "from airflow import DAG\n"
        "\n"
        "with DAG(dag_id='dynamic'):\n"
        "    @task(retries=RETRIES)\n"
        "    def work(): ...\n",
        encoding="utf-8",
    )
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(
            RepositoryRow(
                id="repo-dynamic",
                name="dynamic",
                path=str(root),
                policy_pack=str(root / "policies/pack.yaml"),
            )
        )
        scan = ScanRow(id="scan-dynamic", repository_id="repo-dynamic", status="running")
        session.add(scan)
        session.commit()
        return scan.id


def _canonical_report_without_run_timestamp(report: ScanReport | dict[str, object]) -> dict[str, object]:
    """Serialize a report canonically while excluding only its volatile run timestamp."""
    payload = report.model_dump(mode="json") if isinstance(report, ScanReport) else report
    canonical = cast("dict[str, object]", json.loads(json.dumps(payload, sort_keys=True)))
    run = canonical.get("run")
    assert isinstance(run, dict)
    assert "timestamp" in run
    del run["timestamp"]
    return canonical


def _application_report(
    repository_root: Path,
    *,
    policy_pack: Path | None = None,
    baseline: Baseline | BaselineInput | None = None,
    operational_suppressions: Sequence[Suppression] = (),
) -> ScanReport:
    """Execute the application workflow with the platform runner's effective inputs."""
    configuration = resolve_effective_configuration(
        repository_root,
        platform_overrides=ScanOverrides(policy_pack=policy_pack),
    )
    return execute_application_scan(
        ScanOptions(repository_root),
        configuration,
        baseline=baseline,
        operational_suppressions=operational_suppressions,
    ).report


def _set_quality_gates(repository_root: Path, gates: list[dict[str, Any]]) -> None:
    """Set explicit quality gates in a fixture pack for platform parity cases."""
    pack_path = repository_root / "policies/pack.yaml"
    raw_pack = YAML(typ="safe").load(pack_path.read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType]
    pack = cast("dict[str, Any]", raw_pack)
    pack["quality_gates"] = gates
    _write_yaml(pack_path, pack)


def _report_finding(report: dict[str, object], fingerprint: str) -> dict[str, object]:
    """Return the unique serialized finding with one known canonical fingerprint."""
    findings = cast("list[dict[str, object]]", report["findings"])
    matches = [finding for finding in findings if finding["fingerprint"] == fingerprint]
    assert len(matches) == 1
    return matches[0]


def test_runner_persists_scan_failure(
    platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from conformdag.platform.runner import execute_scan

    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(tmp_path)))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running"))
        session.commit()

    monkeypatch.chdir(tmp_path)
    runner_logger = logging.getLogger("conformdag.runner")
    conformdag_logger = logging.getLogger("conformdag")
    direct_capture = caplog.handler not in conformdag_logger.handlers
    if direct_capture:
        runner_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger="conformdag.runner"):
            code = execute_scan("scan1", platform_env)
    finally:
        if direct_capture:
            runner_logger.removeHandler(caplog.handler)

    assert code == 1
    from conformdag.platform.logging import JsonFormatter

    assert any(isinstance(handler.formatter, JsonFormatter) for handler in logging.getLogger("conformdag").handlers)
    events = [record for record in caplog.records if record.name == "conformdag.runner"]
    assert [record.getMessage() for record in events] == ["scan_started", "scan_completed"]
    assert all(_log_extra(record, "scan_id") == "scan1" for record in events)
    with factory() as session:
        scan = session.get(ScanRow, "scan1")
        assert scan is not None and scan.status == "failed"
        assert scan.error is not None and "cannot read" in scan.error


def test_runner_persists_invalid_utf8_discovery_issue(
    platform_env: str, tmp_path: Path, build_repository: Callable[[Path], Path]
) -> None:
    from conformdag.platform.runner import execute_scan

    root = build_repository(tmp_path / "repository")
    invalid = root / "dags" / os.fsdecode(b"caf\xe9.py")
    try:
        invalid.write_bytes(b"value = 1\n")
    except OSError as exc:
        pytest.skip(f"file system does not support invalid UTF-8 path names: {exc}")

    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(
            RepositoryRow(
                id="repo1",
                name="r",
                path=str(root),
                policy_pack=str(root / "policies/pack.yaml"),
            )
        )
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running"))
        session.commit()

    assert execute_scan("scan1", platform_env) == 1

    scan = load_scan(platform_env, "scan1")
    report = ScanReport.model_validate(scan.report_json)
    assert scan.status == "failed"
    assert report.complete is False
    assert [(issue.code, issue.path) for issue in report.issues] == [
        ("INVALID_PATH_ENCODING", Path(r"dags/caf\xe9.py"))
    ]
    assert scan.error == (
        r"scan incomplete: INVALID_PATH_ENCODING: the name of dags/caf\xe9.py is not valid UTF-8; rename the file or its folder"
    )


def test_runner_redacts_exception_before_log_and_database_transition(
    platform_env: str,
    tmp_path: Path,
    build_repository: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import conformdag.platform.runner as runner_module

    root = build_repository(tmp_path / "repository")
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(
            RepositoryRow(
                id="repo1",
                name="r",
                path=str(root),
                policy_pack=str(root / "policies/pack.yaml"),
            )
        )
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running"))
        session.commit()

    credential = "c15-test-runner-exception-credential"

    def fail_scan(*_args: object, **_kwargs: object) -> NoReturn:
        raise RuntimeError(f"credential={credential}")

    monkeypatch.setattr(runner_module, "execute_application_scan", fail_scan)
    runner_logger = logging.getLogger("conformdag.runner")
    conformdag_logger = logging.getLogger("conformdag")
    direct_capture = caplog.handler not in conformdag_logger.handlers
    if direct_capture:
        runner_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger="conformdag.runner"):
            exit_code = runner_module.execute_scan("scan1", platform_env)
    finally:
        if direct_capture:
            runner_logger.removeHandler(caplog.handler)

    assert exit_code == 1
    event = next(
        record
        for record in caplog.records
        if record.name == "conformdag.runner" and record.getMessage() == "scan_completed"
    )
    logged_error = _log_extra(event, "error")
    assert isinstance(logged_error, str)
    assert credential not in logged_error
    assert "[REDACTED]" in logged_error
    scan = load_scan(platform_env, "scan1")
    assert scan.status == "failed"
    assert scan.error is not None
    assert credential not in scan.error
    assert "[REDACTED]" in scan.error


def test_runner_rejects_non_running_scan(platform_env: str) -> None:
    from conformdag.platform.runner import execute_scan

    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="queued"))
        session.commit()

    assert execute_scan("scan1", platform_env) == 2
    assert execute_scan("missing", platform_env) == 2


def test_runner_does_not_run_migrations(platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform import db
    from conformdag.platform.persistence import migrations
    from conformdag.platform.runner import execute_scan

    migration_calls: list[str] = []
    initialization_calls: list[str] = []

    def fail_if_migrated(url: str) -> NoReturn:
        migration_calls.append(url)
        raise AssertionError("the runner subprocess must never run migrations")

    def fail_if_initialized(url: str) -> NoReturn:
        initialization_calls.append(url)
        raise AssertionError("the runner subprocess must never initialize the persistence schema")

    seed_running_scan(platform_env, tmp_path)
    monkeypatch.setattr(migrations, "run_migrations", fail_if_migrated)
    monkeypatch.setattr(migrations, "initialize_session_factory", fail_if_initialized)
    monkeypatch.setattr(db, "initialize_session_factory", fail_if_initialized)
    with pytest.raises(AssertionError, match="must never initialize"):
        migrations.initialize_session_factory(platform_env)
    assert initialization_calls == [platform_env]
    initialization_calls.clear()

    with pytest.raises(AssertionError, match="must never run migrations"):
        migrations.run_migrations(platform_env)
    assert migration_calls == [platform_env]
    migration_calls.clear()

    assert execute_scan("scan1", platform_env) == 1
    assert migration_calls == []
    assert initialization_calls == []


def test_runner_application_report_parity(
    platform_env: str,
    tmp_path: Path,
    build_repository: Callable[[Path], Path],
) -> None:
    from conformdag.platform.runner import execute_scan as execute_platform_scan

    repository_root = build_repository(tmp_path / "repository")
    with factory(platform_env)() as session:
        session.add(RepositoryRow(id="repo1", name="parity", path=str(repository_root)))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running"))
        session.commit()

    assert execute_platform_scan("scan1", platform_env) == 0

    persisted = load_scan(platform_env, "scan1")
    assert persisted.report_json is not None
    application_report = _application_report(repository_root)
    assert _canonical_report_without_run_timestamp(persisted.report_json) == _canonical_report_without_run_timestamp(
        application_report
    )


@pytest.mark.parametrize("prune_artifact", [False, True], ids=["report-baseline", "retained-fingerprints"])
def test_runner_application_report_parity_with_baseline(
    platform_env: str,
    tmp_path: Path,
    build_repository: Callable[[Path], Path],
    prune_artifact: bool,
) -> None:
    from conformdag.platform.runner import execute_scan as execute_platform_scan

    repository_root = build_repository(tmp_path / "repository")
    _set_quality_gates(
        repository_root,
        [{"id": "baseline", "rules": [{"type": "no-new-findings"}]}],
    )
    with factory(platform_env)() as session:
        session.add(RepositoryRow(id="repo1", name="baseline-parity", path=str(repository_root)))
        session.add(ScanRow(id="baseline", repository_id="repo1", status="running"))
        session.commit()

    assert execute_platform_scan("baseline", platform_env) == 0
    baseline_scan = load_scan(platform_env, "baseline")
    assert baseline_scan.report_json is not None
    original_report = ScanReport.model_validate(baseline_scan.report_json)
    original_gate = original_report.gate_result
    assert original_gate is not None and original_gate.passed is False

    if prune_artifact:
        with factory(platform_env)() as session:
            prune_scan_artifact(session, "baseline")
            session.commit()
            baseline_fingerprints = frozenset(
                session.scalars(select(FindingRow.fingerprint).where(FindingRow.scan_id == "baseline")).all()
            )
        assert baseline_fingerprints
        baseline = BaselineInput(fingerprints=baseline_fingerprints)
        assert load_scan(platform_env, "baseline").report_json is None
    else:
        baseline = Baseline(fingerprints=frozenset(finding.fingerprint for finding in original_report.findings))

    with factory(platform_env)() as session:
        repository = session.get(RepositoryRow, "repo1")
        assert repository is not None
        repository.baseline_scan_id = "baseline"
        session.add(ScanRow(id="current", repository_id="repo1", status="running"))
        session.commit()

    assert execute_platform_scan("current", platform_env) == 0
    persisted = load_scan(platform_env, "current")
    assert persisted.report_json is not None
    application_report = _application_report(repository_root, baseline=baseline)
    assert _canonical_report_without_run_timestamp(persisted.report_json) == _canonical_report_without_run_timestamp(
        application_report
    )
    assert persisted.report_json["gate_result"] == application_report.model_dump(mode="json")["gate_result"]
    assert cast("dict[str, object]", persisted.report_json["gate_result"])["passed"] is True


def test_runner_application_report_parity_uses_canonical_operational_suppression_provenance(
    platform_env: str,
    tmp_path: Path,
    build_repository: Callable[[Path], Path],
) -> None:
    from conformdag.platform.runner import execute_scan as execute_platform_scan

    repository_root = build_repository(tmp_path / "repository")
    _set_quality_gates(
        repository_root,
        [{"id": "under-limit", "rules": [{"type": "max-findings", "count": 100}]}],
    )
    with factory(platform_env)() as session:
        session.add(RepositoryRow(id="repo1", name="operational-parity", path=str(repository_root)))
        session.add(ScanRow(id="initial", repository_id="repo1", status="running"))
        session.commit()

    assert execute_platform_scan("initial", platform_env) == 0
    initial_report = load_scan(platform_env, "initial").report_json
    assert initial_report is not None
    initial_gate = cast("dict[str, object]", initial_report["gate_result"])
    assert initial_gate["passed"] is True
    initial_findings = cast("list[dict[str, object]]", initial_report["findings"])
    target_identity = initial_findings[0]
    target_fingerprint = cast("str", target_identity["fingerprint"])
    target_policy_id = cast("str", target_identity["policy_id"])
    created_at = datetime(2026, 1, 1, tzinfo=UTC)
    expires_at = datetime(2030, 1, 1, tzinfo=UTC)

    with factory(platform_env)() as session:
        session.add(
            SuppressionRow(
                id="operational-1",
                policy_id=target_policy_id,
                fingerprint=target_fingerprint,
                reason="remediation scheduled",
                owner="platform",
                created_at=created_at,
                expires_at=expires_at,
            )
        )
        session.add(ScanRow(id="suppressed", repository_id="repo1", status="running"))
        session.commit()

    assert execute_platform_scan("suppressed", platform_env) == 0
    persisted = load_scan(platform_env, "suppressed")
    assert persisted.report_json is not None
    with factory(platform_env)() as session:
        row = session.get(SuppressionRow, "operational-1")
        assert row is not None
        suppression = Suppression(
            fingerprint=row.fingerprint,
            policy_id=row.policy_id,
            reason=row.reason,
            owner=row.owner,
            created_at=created_at,
            expires_at=expires_at,
        )
    application_report = _application_report(repository_root, operational_suppressions=[suppression])

    platform_canonical = _canonical_report_without_run_timestamp(persisted.report_json)
    application_canonical = _canonical_report_without_run_timestamp(application_report)
    assert platform_canonical == application_canonical
    platform_finding = _report_finding(platform_canonical, target_fingerprint)
    application_finding = _report_finding(application_canonical, target_fingerprint)
    assert platform_finding["fingerprint"] == application_finding["fingerprint"] == target_fingerprint
    assert platform_finding["suppressed"] is application_finding["suppressed"] is True
    provenance = cast("dict[str, object]", application_finding["suppression"])
    assert provenance["policy_id"] == target_policy_id
    assert provenance["fingerprint"] == target_fingerprint
    assert provenance["reason"] == "remediation scheduled"
    assert provenance["owner"] == "platform"
    assert platform_canonical["result_fingerprint"] != initial_report["result_fingerprint"]

    persisted_gate = cast("dict[str, object]", persisted.report_json["gate_result"])
    assert persisted_gate["passed"] is True
    assert application_report.gate_result is not None and application_report.gate_result.passed is True


def test_runner_application_report_parity_for_incomplete_report(platform_env: str, tmp_path: Path) -> None:
    from conformdag.platform.runner import execute_scan as execute_platform_scan

    scan_id = queue_repository_with_syntax_error(platform_env, tmp_path)
    assert execute_platform_scan(scan_id, platform_env) == 1
    persisted = load_scan(platform_env, scan_id)
    assert persisted.report_json is not None
    with factory(platform_env)() as session:
        repository_root = Path(
            cast("str", session.scalar(select(RepositoryRow.path).where(RepositoryRow.id == "repo-broken")))
        )
    application_report = _application_report(repository_root, policy_pack=repository_root / "pack.yaml")
    assert persisted.complete is False
    assert _canonical_report_without_run_timestamp(persisted.report_json) == _canonical_report_without_run_timestamp(
        application_report
    )
    assert application_report.complete is False
    assert application_report.gate_result is None


@pytest.mark.parametrize("baseline_mode", ["report", "fingerprints", "ineligible", "missing"])
def test_runner_passes_application_inputs(
    platform_env: str,
    tmp_path: Path,
    build_repository: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
    baseline_mode: str,
) -> None:
    import conformdag.platform.runner as runner_module
    from conformdag.application import EffectiveScanConfiguration
    from conformdag.platform.runner import execute_scan as execute_platform_scan

    repository_root = build_repository(tmp_path / "repository")
    with factory(platform_env)() as session:
        session.add(RepositoryRow(id="repo1", name="application-inputs", path=str(repository_root)))
        session.add(ScanRow(id="baseline", repository_id="repo1", status="running"))
        session.commit()

    assert execute_platform_scan("baseline", platform_env) == 0
    baseline_scan = load_scan(platform_env, "baseline")
    assert baseline_scan.report_json is not None
    baseline_report = ScanReport.model_validate(baseline_scan.report_json)
    with factory(platform_env)() as session:
        baseline_findings = session.scalars(
            select(FindingRow).where(FindingRow.scan_id == "baseline").order_by(FindingRow.fingerprint)
        ).all()
        assert baseline_findings
        active_finding = baseline_findings[0]
        active_fingerprint = active_finding.fingerprint
        active_policy_id = active_finding.policy_id
        session.add(
            SuppressionRow(
                id="active-1",
                policy_id=active_finding.policy_id,
                fingerprint=active_finding.fingerprint,
                reason="active adapter input",
                owner="platform",
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
                expires_at=datetime(2030, 1, 1, tzinfo=UTC),
            )
        )
        session.add(
            SuppressionRow(
                id="expired-1",
                policy_id="EXPIRED-UNMATCHED",
                fingerprint="f" * 64,
                reason="expired adapter input",
                owner="platform",
                created_at=datetime(2020, 1, 1, tzinfo=UTC),
                expires_at=datetime(2021, 1, 1, tzinfo=UTC),
            )
        )
        repository = session.get(RepositoryRow, "repo1")
        assert repository is not None
        if baseline_mode in {"report", "fingerprints", "ineligible"}:
            repository.baseline_scan_id = "baseline"
        elif baseline_mode == "missing":
            repository.baseline_scan_id = "missing-baseline"
        else:
            pytest.fail(f"unexpected baseline mode: {baseline_mode}")
        if baseline_mode == "fingerprints":
            prune_scan_artifact(session, "baseline")
        elif baseline_mode == "ineligible":
            baseline_row = session.get(ScanRow, "baseline")
            assert baseline_row is not None
            baseline_row.status = ScanStatus.FAILED.value
        session.add(ScanRow(id="current", repository_id="repo1", status="running"))
        session.commit()

    if baseline_mode == "report":
        expected_baseline = Baseline(
            fingerprints=frozenset(finding.fingerprint for finding in baseline_report.findings)
        )
    elif baseline_mode == "fingerprints":
        with factory(platform_env)() as session:
            fingerprints = frozenset(
                session.scalars(select(FindingRow.fingerprint).where(FindingRow.scan_id == "baseline")).all()
            )
        expected_baseline = Baseline(fingerprints=fingerprints)
        assert fingerprints
    else:
        expected_baseline = None

    created_at = datetime(2026, 1, 1, tzinfo=UTC)
    expires_at = datetime(2030, 1, 1, tzinfo=UTC)
    expected_suppression = Suppression(
        fingerprint=active_fingerprint,
        policy_id=active_policy_id,
        reason="active adapter input",
        owner="platform",
        created_at=created_at,
        expires_at=expires_at,
    )
    captured: list[tuple[ScanOptions, EffectiveScanConfiguration, Baseline | None, tuple[Suppression, ...]]] = []

    def spy_application_execution(
        options: ScanOptions,
        configuration: EffectiveScanConfiguration,
        **kwargs: Any,
    ) -> Any:
        captured.append(
            (
                options,
                configuration,
                kwargs.get("baseline"),
                tuple(kwargs.get("operational_suppressions", ())),
            )
        )
        return execute_application_scan(options, configuration, **kwargs)

    monkeypatch.setattr(runner_module, "execute_application_scan", spy_application_execution, raising=False)
    assert execute_platform_scan("current", platform_env) == 0

    assert len(captured) == 1
    options, configuration, actual_baseline, actual_suppressions = captured[0]
    assert isinstance(options, ScanOptions)
    assert options.repository_root == repository_root
    assert configuration.resolved_policy_pack == (repository_root / "policies/pack.yaml").resolve()
    # Nothing sets a profile here, and a defaulted one would skip version-bounded operator rules.
    assert configuration.runtime.airflow_version is None
    assert actual_baseline == expected_baseline
    assert actual_suppressions == (expected_suppression,)


def test_runner_keeps_empty_eligible_pruned_baseline_distinct_from_absence(
    platform_env: str,
    tmp_path: Path,
    build_repository: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conformdag.platform.runner as runner_module
    from conformdag.platform.runner import execute_scan as execute_platform_scan

    repository_root = build_repository(tmp_path / "repository")
    _set_quality_gates(repository_root, [{"id": "baseline", "rules": [{"type": "no-new-findings"}]}])
    empty_report = ScanReport(
        complete=True,
        result_fingerprint="0" * 64,
        run=RunMetadata(
            tool_version="test",
            policy_pack_id="test-pack",
            policy_pack_version="1",
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        ),
    )
    with factory(platform_env)() as session:
        session.add(RepositoryRow(id="repo1", name="empty-baseline", path=str(repository_root)))
        session.add(
            ScanRow(
                id="empty-baseline",
                repository_id="repo1",
                status=ScanStatus.SUCCEEDED.value,
                complete=True,
                report_json=None,
            )
        )
        session.add(ScanRow(id="current", repository_id="repo1", status=ScanStatus.RUNNING.value))
        repository = session.get(RepositoryRow, "repo1")
        assert repository is not None
        repository.baseline_scan_id = "empty-baseline"
        assert session.scalars(select(FindingRow).where(FindingRow.scan_id == "empty-baseline")).all() == []
        session.commit()

    captured_baselines: list[Baseline | None] = []
    execute_application = runner_module.execute_application_scan

    def spy_application_execution(
        options: ScanOptions,
        configuration: Any,
        **kwargs: Any,
    ) -> Any:
        captured_baselines.append(kwargs.get("baseline"))
        return execute_application(options, configuration, **kwargs)

    monkeypatch.setattr(runner_module, "execute_application_scan", spy_application_execution, raising=False)
    assert execute_platform_scan("current", platform_env) == 0

    assert captured_baselines == [Baseline(fingerprints=frozenset())]
    persisted = load_scan(platform_env, "current")
    assert persisted.report_json is not None
    persisted_gate = persisted.report_json.get("gate_result")
    application_report = _application_report(repository_root, baseline=BaselineInput(report=empty_report))
    assert application_report.gate_result is not None
    assert persisted_gate == application_report.gate_result.model_dump(mode="json")


@pytest.mark.parametrize(
    ("changes", "expected_status", "expected_exit"),
    [
        (
            {"complete": True, "issues": [RunIssue(code="FATAL", message="broken", phase="discovery", fatal=True)]},
            "failed",
            1,
        ),
        ({"complete": False}, "failed", 1),
        ({"gate_result": GateResult(gate_id="g", passed=False, rules=[])}, "succeeded", 0),
        ({"runtime_observations": [RuntimeObservation(status=FindingStatus.FAIL, policy_id="P")]}, "succeeded", 0),
    ],
)
def test_runner_maps_report_outcome_to_platform_status(
    platform_env: str,
    tmp_path: Path,
    build_repository: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, object],
    expected_status: str,
    expected_exit: int,
) -> None:
    import conformdag.platform.runner as runner_module
    from conformdag.application import ScanExecutionResult

    root = build_repository(tmp_path / "repository")
    with factory(platform_env)() as session:
        session.add(RepositoryRow(id="repo1", name="outcomes", path=str(root)))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running", attempts=1))
        session.commit()

    report = ScanReport(
        complete=True,
        result_fingerprint="f" * 64,
        run=RunMetadata(
            tool_version="0", policy_pack_id="x", policy_pack_version="1", timestamp=datetime(2026, 1, 1, tzinfo=UTC)
        ),
    ).model_copy(update=changes)

    def execute_service(*_args: object, **_kwargs: object) -> ScanExecutionResult:
        return ScanExecutionResult(report=report, gate_result=report.gate_result)

    monkeypatch.setattr(runner_module, "execute_application_scan", execute_service)
    assert runner_module.execute_scan("scan1", platform_env, claim_attempt=1) == expected_exit
    scan = load_scan(platform_env, "scan1")
    assert scan.status == expected_status
    assert scan.complete is report.complete
    assert scan.report_json == report.model_dump(mode="json")
    assert (scan.error is not None) is (expected_status == "failed")


def test_runner_marks_incomplete_report_failed(platform_env: str, tmp_path: Path) -> None:
    from conformdag.platform.runner import execute_scan

    scan_id = queue_repository_with_syntax_error(platform_env, tmp_path)

    assert execute_scan(scan_id, platform_env) == 1

    scan = load_scan(platform_env, scan_id)
    assert scan.status == "failed"
    assert scan.complete is False
    assert scan.error is not None and "PARSE_ERROR" in scan.error
    assert scan.report_json is not None


def test_runner_marks_unresolved_evaluation_failed(platform_env: str, tmp_path: Path) -> None:
    from conformdag.platform.runner import execute_scan

    scan_id = queue_repository_with_unresolved_retry(platform_env, tmp_path)

    assert execute_scan(scan_id, platform_env) == 1

    scan = load_scan(platform_env, scan_id)
    assert scan.status == "failed"
    assert scan.complete is False
    assert scan.error is not None and "EVALUATION_ERROR" in scan.error
    assert scan.report_json is not None


def test_runner_applies_platform_suppression_before_gate_evaluation(platform_env: str, tmp_path: Path) -> None:
    from conformdag.platform.runner import execute_scan

    (tmp_path / "standards").mkdir()
    document = tmp_path / "standards/dag-authoring.md"
    document.write_text("# DAG Authoring Standards\n\n## Ownership and metadata\n", encoding="utf-8")
    content_hash = hashlib.sha256(document.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    (tmp_path / "dags").mkdir()
    (tmp_path / "dags/dag.py").write_text("from airflow import DAG\ndag = DAG(dag_id='x')\n", encoding="utf-8")
    pack: dict[str, Any] = {
        "schema_version": "1",
        "id": "suppressed",
        "version": "1",
        "quality_gates": [{"id": "default", "rules": [{"type": "max-findings", "count": 0}]}],
        "policies": [
            {
                "id": "AIR-TST-001",
                "title": "owner",
                "version": "1.0.0",
                "status": "ACTIVE",
                "severity": "high",
                "airflow_profiles": ["3.3.0"],
                "ownership": {"owner": "platform"},
                "source": {
                    "document": "standards/dag-authoring.md",
                    "section": "Ownership and metadata",
                    "content_hash": content_hash,
                },
                "invariant": "Every DAG declares an owner.",
                "safe_path": "An owner is present.",
                "enforcement": {"type": "deterministic", "deterministic_checks": ["effective-owner"], "blocking": True},
                "configuration": {"kind": "required-owner", "allowed_values": ["platform"]},
            }
        ],
    }
    _write_yaml(tmp_path / "pack.yaml", pack)
    (tmp_path / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")

    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(tmp_path), policy_pack=str(tmp_path / "pack.yaml")))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running"))
        session.commit()

    assert execute_scan("scan1", platform_env) == 0

    prescan = load_scan(platform_env, "scan1")
    assert prescan.status == "succeeded"
    assert prescan.report_json is not None
    pregate = prescan.report_json.get("gate_result")
    assert isinstance(pregate, dict) and pregate["passed"] is False

    with factory() as session:
        finding = session.scalars(select(FindingRow).where(FindingRow.scan_id == "scan1")).one()
        session.add(
            SuppressionRow(
                id=new_suppression_id(),
                policy_id=finding.policy_id,
                fingerprint=finding.fingerprint,
                reason="legacy DAG, remediation scheduled",
                owner="platform",
                expires_at=datetime.now(UTC) + timedelta(days=1),
            )
        )
        session.add(ScanRow(id="scan2", repository_id="repo1", status="running"))
        session.commit()

    assert execute_scan("scan2", platform_env) == 0

    with factory() as session:
        suppressed = session.scalars(select(FindingRow).where(FindingRow.scan_id == "scan2")).one()
        assert suppressed.suppressed is True
        scan = session.get(ScanRow, "scan2")
        assert scan is not None and scan.status == "succeeded"
        assert scan.report_json is not None
        gate = scan.report_json.get("gate_result")
        assert isinstance(gate, dict)
        assert gate["passed"] is True


def test_runner_persists_gate_result(platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "standards").mkdir()
    (tmp_path / "standards/dag-authoring.md").write_text(
        "# DAG Authoring Standards\n\n## Ownership and metadata\n", encoding="utf-8"
    )
    document = tmp_path / "standards/dag-authoring.md"
    content_hash = hashlib.sha256(document.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    (tmp_path / "dags").mkdir()
    (tmp_path / "dags/dag.py").write_text("from airflow import DAG\ndag = DAG(dag_id='x')\n", encoding="utf-8")
    pack: dict[str, Any] = {
        "schema_version": "1",
        "id": "x",
        "version": "1",
        "quality_gates": [{"id": "default", "rules": [{"type": "max-findings", "count": 1}]}],
        "policies": [
            {
                "id": "AIR-TST-001",
                "title": "owner",
                "version": "1.0.0",
                "status": "ACTIVE",
                "severity": "high",
                "airflow_profiles": ["3.3.0"],
                "ownership": {"owner": "platform"},
                "source": {
                    "document": "standards/dag-authoring.md",
                    "section": "Ownership and metadata",
                    "version": "1",
                    "content_hash": content_hash,
                },
                "invariant": "Every DAG declares an owner.",
                "safe_path": "An owner is present.",
                "enforcement": {"type": "deterministic", "deterministic_checks": ["effective-owner"], "blocking": True},
                "configuration": {"kind": "required-owner", "allowed_values": ["platform"]},
            }
        ],
    }
    _write_yaml(tmp_path / "pack.yaml", pack)
    (tmp_path / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")

    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(tmp_path), policy_pack=str(tmp_path / "pack.yaml")))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="queued"))
        session.commit()

    handled = run_worker_once(factory, platform_env, WorkerSettings(retention_keep=50))

    assert handled == "scan1"
    with factory() as session:
        scan = session.get(ScanRow, "scan1")
        assert scan is not None and scan.status == "succeeded"
        assert scan.complete is True
        assert scan.report_json is not None
        assert scan.report_json["complete"] is True
        gate = scan.report_json.get("gate_result")
        assert isinstance(gate, dict)
        assert gate["gate_id"] == "default"
        assert gate["passed"] is False


def test_runner_uses_retained_baseline_findings_after_artifact_pruning(platform_env: str, tmp_path: Path) -> None:
    (tmp_path / "standards").mkdir()
    document = tmp_path / "standards/dag-authoring.md"
    document.write_text("# DAG Authoring Standards\n\n## Ownership and metadata\n", encoding="utf-8")
    content_hash = hashlib.sha256(document.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    (tmp_path / "dags").mkdir()
    (tmp_path / "dags/dag.py").write_text("from airflow import DAG\ndag = DAG(dag_id='x')\n", encoding="utf-8")
    pack: dict[str, Any] = {
        "schema_version": "1",
        "id": "retained-baseline",
        "version": "1",
        "quality_gates": [{"id": "baseline", "rules": [{"type": "no-new-findings"}]}],
        "policies": [
            {
                "id": "AIR-TST-001",
                "title": "owner",
                "version": "1.0.0",
                "status": "ACTIVE",
                "severity": "high",
                "airflow_profiles": ["3.3.0"],
                "ownership": {"owner": "platform"},
                "source": {
                    "document": "standards/dag-authoring.md",
                    "section": "Ownership and metadata",
                    "version": "1",
                    "content_hash": content_hash,
                },
                "invariant": "Every DAG declares an owner.",
                "safe_path": "An owner is present.",
                "enforcement": {"type": "deterministic", "deterministic_checks": ["effective-owner"], "blocking": True},
                "configuration": {"kind": "required-owner", "allowed_values": ["platform"]},
            }
        ],
    }
    pack_path = tmp_path / "pack.yaml"
    _write_yaml(pack_path, pack)
    (tmp_path / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")

    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(tmp_path), policy_pack=str(pack_path)))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="queued"))
        session.commit()

    settings = WorkerSettings(retention_keep=1)
    assert run_worker_once(factory, platform_env, settings) == "scan1"
    with factory() as session:
        baseline = session.get(ScanRow, "scan1")
        assert baseline is not None and baseline.report_json is not None
        repository = session.get(RepositoryRow, "repo1")
        assert repository is not None
        repository.baseline_scan_id = "scan1"
        session.add(ScanRow(id="scan2", repository_id="repo1", status="queued"))
        session.commit()

    assert run_worker_once(factory, platform_env, settings) == "scan2"
    with factory() as session:
        baseline = session.get(ScanRow, "scan1")
        assert baseline is not None and baseline.report_json is None
        retained = session.scalars(select(FindingRow).where(FindingRow.scan_id == "scan1")).all()
        assert retained
        session.add(ScanRow(id="scan3", repository_id="repo1", status="queued"))
        session.commit()

    assert run_worker_once(factory, platform_env, settings) == "scan3"
    with factory() as session:
        current = session.get(ScanRow, "scan3")
        assert current is not None and current.report_json is not None
        gate = current.report_json.get("gate_result")
        assert isinstance(gate, dict) and gate["passed"] is True


def test_runner_persistent_failure_after_cancel_keeps_cancelled_status(
    platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conformdag.platform.runner import execute_scan

    session_factory = factory(platform_env)
    with session_factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(tmp_path), policy_pack=str(tmp_path / "pack.yaml")))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running"))
        session.commit()

    def cancel_then_fail(root: Path, pack: Path | None, **kwargs: Any) -> ScanReport:
        with session_factory() as session:
            scan = session.get(ScanRow, "scan1")
            assert scan is not None
            scan.status = "cancelled"
            scan.finished_at = utcnow()
            session.commit()
        raise OSError("cannot read repository after cancellation")

    monkeypatch.setattr("conformdag.application.scan.scan_repository", cancel_then_fail)

    assert execute_scan("scan1", platform_env) == 0

    scan = load_scan(platform_env, "scan1")
    assert scan.status == "cancelled"


def _complete_runner_report() -> ScanReport:
    return ScanReport(
        complete=True,
        result_fingerprint="a" * 64,
        run=RunMetadata(
            tool_version="test",
            policy_pack_id="runner-test",
            policy_pack_version="1",
            timestamp=datetime.now(UTC),
        ),
    )


def test_runner_uses_resolved_pack_and_passes_stored_profile(
    platform_env: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conformdag.platform.runner as runner_module
    from conformdag.application import EffectiveScanConfiguration, ScanOverrides, resolve_effective_configuration
    from conformdag.platform.runner import execute_scan

    repository_root = tmp_path / "repo"
    project_image = "ghcr.io/example/project@sha256:" + "1" * 64
    platform_pack = repository_root / "registered-pack.yaml"
    _write_yaml(platform_pack, {"schema_version": "1", "id": "platform", "version": "1", "policies": []})
    (repository_root / "conformdag.yaml").write_text(
        'config_version: "1"\nscan:\n  policy_pack: project-packs/not-selected.yaml\n'
        'semantic:\n  enabled: true\n  base_url: "https://model.example/v1"\n  model: "project-model"\n'
        f'runtime:\n  enabled: false\n  image: "{project_image}"\n',
        encoding="utf-8",
    )
    session_factory = initialize_session_factory(platform_env)
    with session_factory() as session:
        session.add(
            RepositoryRow(
                id="repo1",
                name="r",
                path=str(repository_root),
                policy_pack=str(platform_pack),
                airflow_profile="3.3.0",
            )
        )
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running", attempts=2))
        session.commit()

    actual_resolver = resolve_effective_configuration
    resolver_inputs: list[tuple[Path, ScanOverrides]] = []
    effective_runtime: list[tuple[bool, AirflowProfile | None, str | None]] = []

    def resolver_spy(
        root: Path,
        *,
        platform_overrides: ScanOverrides,
    ) -> EffectiveScanConfiguration:
        resolver_inputs.append((root, platform_overrides))
        effective = actual_resolver(root, platform_overrides=platform_overrides)
        effective_runtime.append(
            (effective.runtime.enabled, effective.runtime.airflow_version, effective.runtime.image)
        )
        return effective

    core_calls: list[tuple[Path, tuple[object, ...], dict[str, Any]]] = []

    def fake_scan_repository(root: Path, *args: object, **kwargs: Any) -> ScanReport:
        core_calls.append((root, args, kwargs))
        return _complete_runner_report()

    monkeypatch.setattr(runner_module, "resolve_effective_configuration", resolver_spy, raising=False)
    monkeypatch.setattr("conformdag.application.scan.scan_repository", fake_scan_repository)

    assert execute_scan("scan1", platform_env, claim_attempt=2) == 0

    assert resolver_inputs == [
        (
            repository_root,
            ScanOverrides(policy_pack=platform_pack, airflow_profile=AirflowProfile.AIRFLOW_3_3_0),
        ),
    ]
    assert effective_runtime == [(False, AirflowProfile.AIRFLOW_3_3_0, None)]
    assert core_calls == [
        (
            repository_root,
            (platform_pack.resolve(),),
            {
                "semantic_provider": None,
                "semantic_provider_name": None,
                "semantic_model": None,
                "semantic_native_structured_output": None,
                "airflow_profile": AirflowProfile.AIRFLOW_3_3_0,
                "parse_cache": None,
            },
        )
    ]
    with session_factory() as session:
        scan = session.get(ScanRow, "scan1")
        assert scan is not None and scan.status == "succeeded"


def test_runner_invalid_persisted_airflow_profile_fails_before_core_scan(
    platform_env: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from conformdag.platform.runner import execute_scan

    session_factory = initialize_session_factory(platform_env)
    with session_factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(tmp_path), airflow_profile="4.0"))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running"))
        session.commit()

    def unexpected_scan(*args: object, **kwargs: Any) -> ScanReport:
        _ = args, kwargs
        raise AssertionError("core scan must not run with an invalid persisted Airflow profile")

    monkeypatch.setattr("conformdag.application.scan.scan_repository", unexpected_scan)

    assert execute_scan("scan1", platform_env) == 1
    with session_factory() as session:
        scan = session.get(ScanRow, "scan1")
        assert scan is not None and scan.status == "failed"
        assert scan.error is not None and "unsupported Airflow profile '4.0'" in scan.error


def test_runner_invalid_profile_after_cancel_keeps_cancelled_status(
    platform_env: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conformdag.platform.runner as runner_module
    from conformdag.application import coerce_platform_airflow_profile
    from conformdag.platform.runner import execute_scan

    session_factory = initialize_session_factory(platform_env)
    with session_factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(tmp_path), airflow_profile="4.0"))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running"))
        session.commit()

    def cancel_then_coerce(value: str | None) -> AirflowProfile | None:
        with session_factory() as session:
            scan = session.get(ScanRow, "scan1")
            assert scan is not None
            scan.status = "cancelled"
            scan.finished_at = utcnow()
            session.commit()
        return coerce_platform_airflow_profile(value)

    def unexpected_scan(*args: object, **kwargs: Any) -> ScanReport:
        _ = args, kwargs
        raise AssertionError("core scan must not run after invalid profile validation")

    monkeypatch.setattr(runner_module, "coerce_platform_airflow_profile", cancel_then_coerce, raising=False)
    monkeypatch.setattr("conformdag.application.scan.scan_repository", unexpected_scan)

    assert execute_scan("scan1", platform_env) == 0
    with session_factory() as session:
        scan = session.get(ScanRow, "scan1")
        assert scan is not None and scan.status == "cancelled"


def test_runner_configuration_resolution_failure_marks_scan_failed(
    platform_env: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conformdag.platform.runner as runner_module
    from conformdag.application import EffectiveScanConfiguration, ScanOverrides
    from conformdag.platform.runner import execute_scan

    session_factory = initialize_session_factory(platform_env)
    with session_factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(tmp_path)))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running", attempts=2))
        session.commit()

    def fail_resolution(
        root: Path,
        *,
        platform_overrides: ScanOverrides,
    ) -> EffectiveScanConfiguration:
        _ = root, platform_overrides
        raise ValueError("configuration is invalid")

    def unexpected_scan(*args: object, **kwargs: Any) -> ScanReport:
        raise AssertionError("scan must not run after configuration resolution fails")

    monkeypatch.setattr(runner_module, "resolve_effective_configuration", fail_resolution, raising=False)
    monkeypatch.setattr("conformdag.application.scan.scan_repository", unexpected_scan)

    assert execute_scan("scan1", platform_env, claim_attempt=2) == 1
    with session_factory() as session:
        scan = session.get(ScanRow, "scan1")
        assert scan is not None and scan.status == "failed"
        assert scan.error == "configuration is invalid"


def test_runner_configuration_resolution_failure_after_cancel_keeps_cancelled_status(
    platform_env: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conformdag.platform.runner as runner_module
    from conformdag.application import EffectiveScanConfiguration, ScanOverrides
    from conformdag.platform.runner import execute_scan

    session_factory = initialize_session_factory(platform_env)
    with session_factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(tmp_path)))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running", attempts=2))
        session.commit()

    def cancel_then_fail_resolution(
        root: Path,
        *,
        platform_overrides: ScanOverrides,
    ) -> EffectiveScanConfiguration:
        _ = root, platform_overrides
        with session_factory() as session:
            scan = session.get(ScanRow, "scan1")
            assert scan is not None
            scan.status = "cancelled"
            scan.finished_at = utcnow()
            session.commit()
        raise OSError("configuration file disappeared after cancellation")

    def unexpected_scan(*args: object, **kwargs: Any) -> ScanReport:
        raise AssertionError("scan must not run after configuration resolution fails")

    monkeypatch.setattr(
        runner_module,
        "resolve_effective_configuration",
        cancel_then_fail_resolution,
        raising=False,
    )
    monkeypatch.setattr("conformdag.application.scan.scan_repository", unexpected_scan)

    assert execute_scan("scan1", platform_env, claim_attempt=2) == 0
    with session_factory() as session:
        scan = session.get(ScanRow, "scan1")
        assert scan is not None and scan.status == "cancelled"


def test_runner_completion_after_cancel_keeps_cancelled_status(
    platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import conformdag.platform.runner as runner_module
    from conformdag.platform.runner import execute_scan

    (tmp_path / "standards").mkdir()
    copyfile("standards/dag-authoring.md", tmp_path / "standards/dag-authoring.md")
    (tmp_path / "dags").mkdir()
    (tmp_path / "dags/dag.py").write_text("from airflow import DAG\ndag = DAG(dag_id='x')\n", encoding="utf-8")
    copyfile("policies/pack.yaml", tmp_path / "pack.yaml")
    (tmp_path / "conformdag.yaml").write_text(
        'config_version: "1"\nscan:\n  include: ["dags/**/*.py"]\n', encoding="utf-8"
    )

    session_factory = factory(platform_env)
    with session_factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(tmp_path), policy_pack=str(tmp_path / "pack.yaml")))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running"))
        session.commit()

    real_ingest = cast("Callable[[Session, ScanRow, ScanReport], None]", runner_module.__dict__["_ingest"])

    def cancel_during_ingest(session: Session, scan: ScanRow, report: ScanReport) -> None:
        with session_factory() as other:
            row = other.get(ScanRow, scan.id)
            assert row is not None
            row.status = "cancelled"
            row.finished_at = utcnow()
            other.commit()
        real_ingest(session, scan, report)

    monkeypatch.setattr(runner_module, "_ingest", cancel_during_ingest)

    assert execute_scan("scan1", platform_env) == 0

    scan = load_scan(platform_env, "scan1")
    assert scan.status == "cancelled"


def test_runner_rejects_stale_attempt_after_application_execution(
    platform_env: str,
    tmp_path: Path,
    build_repository: Callable[[Path], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conformdag.platform.runner as runner_module
    from conformdag.application import EffectiveScanConfiguration, ScanExecutionResult
    from conformdag.platform.runner import execute_scan

    repository_root = build_repository(tmp_path / "repository")
    with factory(platform_env)() as session:
        session.add(RepositoryRow(id="repo1", name="stale-attempt", path=str(repository_root)))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running", attempts=1))
        session.commit()

    application_started = threading.Event()
    resume_application = threading.Event()
    real_application_execution = runner_module.execute_application_scan

    def paused_application_execution(
        options: ScanOptions,
        configuration: EffectiveScanConfiguration,
        **kwargs: Any,
    ) -> ScanExecutionResult:
        application_started.set()
        if not resume_application.wait(timeout=5):
            raise TimeoutError("test did not resume application execution")
        return real_application_execution(options, configuration, **kwargs)

    monkeypatch.setattr(runner_module, "execute_application_scan", paused_application_execution)
    outcomes: list[int] = []
    errors: list[Exception] = []

    def run_claimed_attempt() -> None:
        try:
            outcomes.append(execute_scan("scan1", platform_env, claim_attempt=1))
        except Exception as exc:
            errors.append(exc)

    runner_thread = threading.Thread(target=run_claimed_attempt)
    runner_thread.start()
    try:
        assert application_started.wait(timeout=5)
        with factory(platform_env)() as session:
            scan = session.get(ScanRow, "scan1")
            assert scan is not None and scan.status == "running"
            scan.attempts = 2
            session.commit()
    finally:
        resume_application.set()
    runner_thread.join(timeout=10)

    assert not runner_thread.is_alive()
    assert errors == []
    assert outcomes == [0]
    scan = load_scan(platform_env, "scan1")
    assert scan.status == "running"
    assert scan.attempts == 2
    assert scan.report_json is None
    assert scan.result_fingerprint is None
    with factory(platform_env)() as session:
        assert session.scalars(select(FindingRow).where(FindingRow.scan_id == "scan1")).all() == []


def testworker_parse_cache_env_controls_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import conformdag.platform.runner as runner_module
    from conformdag.analysis import ParseCache

    monkeypatch.delenv("CONFORMDAG_WORKER_PARSE_CACHE_DIR", raising=False)
    assert runner_module.worker_parse_cache() is None

    monkeypatch.setenv("CONFORMDAG_WORKER_PARSE_CACHE_DIR", str(tmp_path / "pc"))
    cache = runner_module.worker_parse_cache()
    assert isinstance(cache, ParseCache)
    assert cache.directory == tmp_path / "pc"
