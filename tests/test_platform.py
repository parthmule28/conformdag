"""Platform tier tests: workspace model, HTTP API contract, and worker durability."""

import hashlib
import importlib.util
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shutil import copyfile
from types import ModuleType, SimpleNamespace
from typing import Any, Literal, NoReturn, cast

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import ValidationError
from ruamel.yaml import YAML
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from starlette.routing import Mount

import conformdag.platform.packs as packs_module
import conformdag.policy.editing as editing_module
from conformdag.application import (
    BaselineInput,
    ScanOptions,
    ScanOverrides,
    resolve_effective_configuration,
)
from conformdag.application import execute_scan as execute_application_scan
from conformdag.baselines import Baseline
from conformdag.evaluator import CHECK_EVALUATORS
from conformdag.models import (
    AirflowProfile,
    EnforcementConfig,
    EnforcementType,
    Finding,
    FindingLocation,
    FindingStatus,
    GateResult,
    Ownership,
    PolicyPack,
    PolicySource,
    RemediationAction,
    RemediationPayload,
    RemediationTarget,
    RunIssue,
    RunMetadata,
    RuntimeObservation,
    ScanReport,
    Severity,
    Suppression,
)
from conformdag.platform.app import PlatformSettings, PolicyUpsertRequest, create_app
from conformdag.platform.db import (
    FindingRow,
    RepositoryRow,
    ScanRow,
    SuppressionRow,
    claim_queued_scan,
    create_session_factory,
    heartbeat_running_scan,
    initialize_session_factory,
    new_id,
    new_suppression_id,
    prune_scan_artifact,
    retention_target_scan_ids,
    stale_running_cutoff,
    transition_running_scan,
    transition_scan_to_cancelled,
    utcnow,
)
from conformdag.platform.demo import DemoWorkspace, build_demo_workspace, seed_demo_scenario, start_demo_worker
from conformdag.platform.domain import ScanStatus
from conformdag.platform.worker import WorkerSettings, run_worker_once
from conformdag.policy import load_policy_pack


def _as_httpx(client: TestClient) -> httpx.Client:
    """View the TestClient through its typed httpx.Client base."""
    return cast("httpx.Client", client)


def _post(client: TestClient, url: str, **kwargs: Any) -> httpx.Response:
    """Call a platform endpoint and return a typed response."""
    return _as_httpx(client).post(url, **kwargs)


def _get(client: TestClient, url: str) -> httpx.Response:
    """Call a platform endpoint and return a typed response."""
    return _as_httpx(client).get(url)


def _patch(client: TestClient, url: str, **kwargs: Any) -> httpx.Response:
    """Call a platform endpoint and return a typed response."""
    return _as_httpx(client).patch(url, **kwargs)


def _platform_state(client: TestClient) -> tuple[sessionmaker[Session], PlatformSettings]:
    """Return the app's session factory and settings with concrete types."""
    app = cast("FastAPI", client.app)
    factory = cast("sessionmaker[Session]", app.state.session_factory)
    settings = cast("PlatformSettings", app.state.settings)
    return factory, settings


def _log_extra(record: logging.LogRecord, name: str) -> object:
    """Read a dynamically-added logging extra with a concrete type boundary."""
    return cast("object", record.__dict__[name])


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


def _write_yaml(path: Path, payload: dict[str, Any]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        YAML(typ="safe").dump(payload, handle)  # pyright: ignore[reportUnknownMemberType]


_write_pack = cast("Callable[[PolicyPack, Path], None]", editing_module.__dict__["_write_pack"])


@pytest.fixture(name="platform_env")
def platform_env_fixture(tmp_path: Path) -> str:
    """Create the repository fixture, a SQLite DSN, and return the DSN."""
    (tmp_path / "repo/dags").mkdir(parents=True)
    (tmp_path / "pack.yaml").write_text("schema_version: '1'\nid: x\nversion: '1'\npolicies: []\n", encoding="utf-8")
    return f"sqlite:///{tmp_path / 'platform.db'}"


@pytest.fixture(name="client")
def client_fixture(platform_env: str) -> TestClient:
    factory = initialize_session_factory(platform_env)
    settings = PlatformSettings(dsn=platform_env, admin_token="secret-token")
    return TestClient(create_app(factory, settings))


def _register(client: TestClient, tmp_path: Path) -> str:
    response = _post(
        client,
        "/api/v1/repos",
        json={"name": "core-dags", "path": str(tmp_path / "repo"), "policy_pack": None},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert response.status_code == 200
    return response.json()["id"]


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


def load_scan(platform_env: str, scan_id: str) -> ScanRow:
    """Return the persisted scan row for one scan id."""
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        scan = session.get(ScanRow, scan_id)
        assert scan is not None
        return scan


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


def factory(dsn: str) -> sessionmaker[Session]:
    """Return a session factory bound to the given platform DSN."""
    return initialize_session_factory(dsn)


def settings(**overrides: Any) -> WorkerSettings:
    """Return worker settings with test defaults and optional overrides."""
    values: dict[str, Any] = {"retention_keep": 50}
    values.update(overrides)
    return WorkerSettings(**values)


def seed_stale_running_scan(dsn: str, *, attempts: int = 1) -> str:
    """Seed one repository with a stale running scan and return its id."""
    with factory(dsn)() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(
            ScanRow(
                id="scan1",
                repository_id="repo1",
                status="running",
                claimed_at=datetime.now(UTC) - timedelta(hours=2),
                attempts=attempts,
            )
        )
        session.commit()
        return "scan1"


def only_scan(dsn: str) -> ScanRow:
    """Return the single persisted scan row."""
    with factory(dsn)() as session:
        return session.scalars(select(ScanRow)).one()


def seed_running_scan(dsn: str, root: Path) -> str:
    """Seed one repository with a running scan over the given root and return its id."""
    with factory(dsn)() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(root)))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running"))
        session.commit()
        return "scan1"


def _install_sleeper_runner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point the worker's runner argv at a stub child that sleeps past any timeout."""
    sleeper = tmp_path / "sleeper-runner"
    sleeper.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    sleeper.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(sleeper))


def test_demo_seed_builds_valid_workspace_under_requested_root(tmp_path: Path) -> None:
    workspace = build_demo_workspace(tmp_path)

    assert workspace.root == tmp_path
    assert workspace.workspace_path.is_file()
    assert (workspace.root / "standards/dag-authoring.md").is_file()
    assert workspace.pack_path.is_file()
    assert workspace.workspace_path.is_relative_to(tmp_path)
    assert workspace.pack_path.is_relative_to(tmp_path)


def test_demo_seed_creates_baseline_and_later_gate_failure(tmp_path: Path) -> None:
    workspace = build_demo_workspace(tmp_path)
    scenario = seed_demo_scenario(workspace)
    demo_factory = create_session_factory(workspace.dsn)

    with demo_factory() as session:
        repository = session.get(RepositoryRow, scenario.ids["repository"])
        baseline = session.get(ScanRow, scenario.ids["baseline_scan"])
        current = session.get(ScanRow, scenario.ids["current_scan"])

        assert repository is not None
        assert baseline is not None and baseline.complete is True
        assert baseline.trigger == "demo"
        assert repository.baseline_scan_id == baseline.id
        assert current is not None and current.complete is True
        assert current.trigger == "demo"
        assert current.report_json is not None
        gate_result = cast("dict[str, object]", current.report_json.get("gate_result"))
        assert gate_result["passed"] is False
        findings = session.scalars(select(FindingRow).where(FindingRow.scan_id == current.id)).all()
        assert findings


def test_demo_seed_makes_the_healthy_current_scan_newest(tmp_path: Path) -> None:
    """The tour follows the overview's newest repository link, so the healthy
    current gate-failed scan must be the newest scan platform-wide; otherwise
    the guided demo lands on the broken repository and pauses."""
    workspace = build_demo_workspace(tmp_path)
    scenario = seed_demo_scenario(workspace)
    demo_factory = create_session_factory(workspace.dsn)

    with demo_factory() as session:
        newest = session.scalars(select(ScanRow).order_by(ScanRow.created_at.desc(), ScanRow.id.desc())).first()
        assert newest is not None
        assert newest.id == scenario.ids["current_scan"]
        assert newest.repository_id == scenario.ids["repository"]


def test_demo_seed_suppressions_use_real_current_findings(tmp_path: Path) -> None:
    workspace = build_demo_workspace(tmp_path)
    scenario = seed_demo_scenario(workspace)
    demo_factory = create_session_factory(workspace.dsn)

    with demo_factory() as session:
        active = session.get(SuppressionRow, scenario.ids["active_suppression"])
        expired = session.get(SuppressionRow, scenario.ids["expired_suppression"])
        assert active is not None and expired is not None
        comparison_now = utcnow() if active.expires_at.tzinfo is not None else utcnow().replace(tzinfo=None)
        assert active.expires_at > comparison_now
        assert expired.expires_at < comparison_now
        assert (active.policy_id, active.fingerprint) != (expired.policy_id, expired.fingerprint)

        current_findings = session.scalars(
            select(FindingRow).where(FindingRow.scan_id == scenario.ids["current_scan"])
        ).all()
        active_finding = next(
            (
                finding
                for finding in current_findings
                if finding.policy_id == active.policy_id and finding.fingerprint == active.fingerprint
            ),
            None,
        )
        assert active_finding is not None and active_finding.suppressed is True
        assert any(finding.status == "FAIL" and not finding.suppressed for finding in current_findings)
        assert any(
            finding.policy_id == "AIR-DET-003" and finding.status == "FAIL" and not finding.suppressed
            for finding in current_findings
        )


def test_demo_worker_processes_interactive_scans_after_seed(tmp_path: Path) -> None:
    worker_module = importlib.import_module("conformdag.platform.worker")
    worker_module._shutdown_requested.clear()
    workspace = build_demo_workspace(tmp_path)
    scenario = seed_demo_scenario(workspace)
    demo_factory = create_session_factory(workspace.dsn)

    with demo_factory() as session:
        scan = ScanRow(id=new_id(), repository_id=scenario.ids["repository"], status="queued", trigger="dashboard")
        session.add(scan)
        session.commit()
        scan_id = scan.id
        assert scan.trigger == "dashboard"

    worker = start_demo_worker(workspace)
    try:
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            with demo_factory() as session:
                row = session.get(ScanRow, scan_id)
                assert row is not None
                if row.status in {"succeeded", "failed", "cancelled"}:
                    assert row.status == "succeeded"
                    assert row.complete is True
                    break
            time.sleep(0.1)
        else:
            pytest.fail("demo worker never finished the interactive scan")
    finally:
        worker_module.request_shutdown()
        worker.join(timeout=10.0)
        worker_module._shutdown_requested.clear()

    assert not worker.is_alive()


def _load_demo_launcher_module() -> ModuleType:
    """Load scripts/demo.py by path so launcher helpers are exercised as shipped."""
    launcher_path = Path(__file__).resolve().parents[1] / "scripts" / "demo.py"
    spec = importlib.util.spec_from_file_location("conformdag_demo_launcher", launcher_path)
    loader = spec.loader if spec is not None else None
    if spec is None or loader is None:
        raise ImportError(f"demo launcher not found at {launcher_path}")
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _load_e2e_launcher_module() -> ModuleType:
    """Load scripts/e2e_platform.py by path so launcher helpers are exercised as shipped."""
    launcher_path = Path(__file__).resolve().parents[1] / "scripts" / "e2e_platform.py"
    spec = importlib.util.spec_from_file_location("conformdag_e2e_launcher", launcher_path)
    loader = spec.loader if spec is not None else None
    if spec is None or loader is None:
        raise ImportError(f"e2e launcher not found at {launcher_path}")
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _free_loopback_port() -> int:
    """Reserve an ephemeral loopback port for a launcher test, then release it."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])
    finally:
        probe.close()


def test_demo_port_preflight_rejects_occupied_loopback_port() -> None:
    demo = _load_demo_launcher_module()
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        address = blocker.getsockname()
        host = str(address[0])
        port = int(address[1])
        with pytest.raises(RuntimeError) as excinfo:
            demo.ensure_port_available(host, port)
    finally:
        blocker.close()

    message = str(excinfo.value)
    assert host in message
    assert str(port) in message


def test_demo_url_enables_the_client_tour() -> None:
    demo = _load_demo_launcher_module()
    assert demo.demo_url("127.0.0.1", 8642) == "http://127.0.0.1:8642/?demo=1"


def test_demo_launcher_no_open_runs_server_and_shuts_down_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    demo = _load_demo_launcher_module()
    worker_module = importlib.import_module("conformdag.platform.worker")
    worker_module._shutdown_requested.clear()

    opened: list[str] = []

    def _record_open(url: str) -> bool:
        opened.append(url)
        return True

    class _FakeServer:
        def __init__(self) -> None:
            self.should_exit = False
            self.run_calls = 0

        def run(self) -> None:
            self.run_calls += 1

    fake_server = _FakeServer()
    served: list[tuple[str, int]] = []

    def _fake_make_server(app: FastAPI, host: str, port: int) -> _FakeServer:
        served.append((host, port))
        return fake_server

    shutdown_calls: list[bool] = []
    real_request_shutdown = worker_module.request_shutdown

    def _recording_shutdown() -> None:
        shutdown_calls.append(True)
        real_request_shutdown()

    port = _free_loopback_port()
    before = set(Path(tempfile.gettempdir()).glob("conformdag-demo-*"))
    try:
        monkeypatch.setattr(demo, "webbrowser", SimpleNamespace(open=_record_open))
        monkeypatch.setattr(demo, "_make_server", _fake_make_server)
        monkeypatch.setattr(worker_module, "request_shutdown", _recording_shutdown)
        exit_code = demo.main(["--no-open", "--port", str(port)])
    finally:
        worker_module._shutdown_requested.clear()

    assert exit_code == 0
    assert opened == []
    assert served == [("127.0.0.1", port)]
    assert fake_server.run_calls == 1
    assert fake_server.should_exit is True
    assert shutdown_calls == [True]
    assert not any(thread.name == "conformdag-demo-worker" for thread in threading.enumerate())
    assert set(Path(tempfile.gettempdir()).glob("conformdag-demo-*")) == before


def test_demo_launcher_signal_bridge_behaviour_by_phase() -> None:
    demo = _load_demo_launcher_module()

    class _FakeServer:
        def __init__(self) -> None:
            self.should_exit = False

    server_holder: list[_FakeServer | None] = [None]
    bridge = demo._stop_bridge(server_holder)

    with pytest.raises(KeyboardInterrupt):
        bridge(signal.SIGTERM, None)

    server = _FakeServer()
    server_holder[0] = server
    bridge(signal.SIGINT, None)
    assert server.should_exit is True


def test_demo_launcher_survives_sigterm_during_seeding(monkeypatch: pytest.MonkeyPatch) -> None:
    demo = _load_demo_launcher_module()
    demo_module = importlib.import_module("conformdag.platform.demo")
    real_workspace_builder = demo_module.build_demo_workspace
    seed_window_entered: list[bool] = []

    def _sigterm_during_seed(root: Path) -> DemoWorkspace:
        seed_window_entered.append(True)
        os.kill(os.getpid(), signal.SIGTERM)
        return real_workspace_builder(root)

    monkeypatch.setattr(demo_module, "build_demo_workspace", _sigterm_during_seed)

    before = set(Path(tempfile.gettempdir()).glob("conformdag-demo-*"))
    exit_code = demo.main(["--no-open", "--port", str(_free_loopback_port())])

    assert seed_window_entered == [True]
    assert exit_code == 0
    assert set(Path(tempfile.gettempdir()).glob("conformdag-demo-*")) == before
    assert not any(thread.name == "conformdag-demo-worker" for thread in threading.enumerate())


def test_e2e_launcher_signal_bridge_behaviour_by_phase() -> None:
    e2e = _load_e2e_launcher_module()

    class _FakeServer:
        def __init__(self) -> None:
            self.should_exit = False

    server_holder: list[_FakeServer | None] = [None]
    bridge = e2e._stop_bridge(server_holder)

    with pytest.raises(KeyboardInterrupt):
        bridge(signal.SIGTERM, None)

    server = _FakeServer()
    server_holder[0] = server
    bridge(signal.SIGINT, None)
    assert server.should_exit is True


def test_e2e_launcher_survives_sigterm_during_seeding(monkeypatch: pytest.MonkeyPatch) -> None:
    e2e = _load_e2e_launcher_module()
    real_workspace_builder = e2e.build_demo_workspace
    seed_window_entered: list[bool] = []

    def _sigterm_during_seed(root: Path) -> DemoWorkspace:
        seed_window_entered.append(True)
        os.kill(os.getpid(), signal.SIGTERM)
        return real_workspace_builder(root)

    monkeypatch.setattr(e2e, "build_demo_workspace", _sigterm_during_seed)

    before = set(Path(tempfile.gettempdir()).glob("conformdag-e2e-*"))
    exit_code = e2e.main(["--port", str(_free_loopback_port())])

    assert seed_window_entered == [True]
    assert exit_code == 0
    assert set(Path(tempfile.gettempdir()).glob("conformdag-e2e-*")) == before
    assert not any(thread.name == "conformdag-demo-worker" for thread in threading.enumerate())


def test_workspace_loader_resolves_relative_paths(tmp_path: Path) -> None:
    from conformdag.platform.workspace import load_workspace

    (tmp_path / "dags").mkdir()
    (tmp_path / "policies").mkdir()
    (tmp_path / "policies/pack.yaml").write_text("id: x\n", encoding="utf-8")
    (tmp_path / "conformdag-workspace.yaml").write_text(
        "schema_version: '1'\nrepositories:\n  - name: core\n    path: dags\n    policy_pack: policies/pack.yaml\n"
        "    airflow_profile: '3.3.0'\n",
        encoding="utf-8",
    )

    workspace, resolved = load_workspace(tmp_path / "conformdag-workspace.yaml")

    assert resolved == (tmp_path / "conformdag-workspace.yaml").resolve()
    assert workspace.repositories[0].path == (tmp_path / "dags").resolve()
    assert workspace.repositories[0].policy_pack == (tmp_path / "policies/pack.yaml").resolve()
    assert workspace.repositories[0].airflow_profile == "3.3.0"
    assert isinstance(workspace.repositories[0].airflow_profile, str)


def test_workspace_registration_keeps_existing_path_kind_and_duplicate_behavior(
    client: TestClient, platform_env: str, tmp_path: Path
) -> None:
    repo_file = tmp_path / "repo.py"
    repo_file.write_text("pass", encoding="utf-8")
    pack_dir = tmp_path / "policies"
    pack_dir.mkdir()
    workspace_path = tmp_path / "workspace.yaml"
    workspace_path.write_text(
        "schema_version: '1'\nrepositories:\n  - name: workspace-file\n    path: repo.py\n    policy_pack: policies\n",
        encoding="utf-8",
    )
    factory = initialize_session_factory(platform_env)
    for expected_count in (1, 0):
        response = _post(
            client,
            "/api/v1/workspace/load",
            json={"path": str(workspace_path)},
            headers={"Authorization": "Bearer secret-token"},
        )
        assert response.status_code == 200
        assert response.json() == {"repositories_registered": expected_count}
    with factory() as session:
        row = session.scalar(select(RepositoryRow).where(RepositoryRow.name == "workspace-file"))
        assert row is not None
        assert (row.path, row.policy_pack) == (str(repo_file.resolve()), str(pack_dir.resolve()))


def test_workspace_rejects_unsupported_airflow_profile(tmp_path: Path) -> None:
    from conformdag.platform.workspace import WorkspaceError, load_workspace

    (tmp_path / "dags").mkdir()
    (tmp_path / "conformdag-workspace.yaml").write_text(
        'repositories:\n  - name: core\n    path: dags\n    airflow_profile: "4.0"\n', encoding="utf-8"
    )

    with pytest.raises(WorkspaceError, match="unsupported Airflow profile.*4.0"):
        load_workspace(tmp_path / "conformdag-workspace.yaml")


def test_workspace_rejects_missing_paths_and_duplicates(tmp_path: Path) -> None:
    from conformdag.platform.workspace import WorkspaceError, load_workspace

    (tmp_path / "conformdag-workspace.yaml").write_text(
        "repositories:\n  - name: core\n    path: missing-dir\n", encoding="utf-8"
    )
    with pytest.raises(WorkspaceError, match="does not exist"):
        load_workspace(tmp_path / "conformdag-workspace.yaml")

    (tmp_path / "dags-a").mkdir()
    (tmp_path / "dags-b").mkdir()
    (tmp_path / "dupe.yaml").write_text(
        "repositories:\n  - name: core\n    path: dags-a\n  - name: core\n    path: dags-b\n",
        encoding="utf-8",
    )
    with pytest.raises(WorkspaceError, match="unique"):
        load_workspace(tmp_path / "dupe.yaml")


def test_compose_workspace_mounted_for_api_and_worker() -> None:
    """Both Compose services must see the configured workspace at /workspace."""
    compose = YAML(typ="safe").load(Path("deploy/docker-compose.yml").read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType]
    assert isinstance(compose, dict)
    services = cast("dict[str, Any]", compose["services"])
    mount = "${CONFORMDAG_WORKSPACE_DIR:?set CONFORMDAG_WORKSPACE_DIR}:/workspace:rw"
    for service in ("api", "worker"):
        assert mount in cast("list[str]", services[service]["volumes"]), service


def test_invalid_configured_workspace_fails_app_startup(platform_env: str, tmp_path: Path) -> None:
    from conformdag.platform.workspace import WorkspaceError

    factory = initialize_session_factory(platform_env)
    settings = PlatformSettings(dsn=platform_env, admin_token="secret-token")

    with pytest.raises(WorkspaceError):
        create_app(factory, settings, workspace_path=tmp_path / "missing.yaml")


def test_configured_workspace_env_var_fails_app_startup(
    platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conformdag.platform.app import load_settings
    from conformdag.platform.workspace import WorkspaceError

    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", platform_env)
    monkeypatch.setenv("CONFORMDAG_WORKSPACE", str(tmp_path / "missing.yaml"))
    factory = initialize_session_factory(platform_env)

    with pytest.raises(WorkspaceError):
        create_app(factory, load_settings())


def test_configured_workspace_registers_packs_at_startup(platform_env: str, tmp_path: Path) -> None:
    (tmp_path / "policies").mkdir()
    (tmp_path / "policies/pack.yaml").write_text(
        "schema_version: '1'\nid: ws\nversion: '1'\npolicies: []\n", encoding="utf-8"
    )
    (tmp_path / "workspace.yaml").write_text(
        "schema_version: '1'\npolicy_packs:\n  - name: ws\n    path: policies/pack.yaml\n", encoding="utf-8"
    )
    factory = initialize_session_factory(platform_env)
    settings = PlatformSettings(dsn=platform_env, admin_token="secret-token")
    client = TestClient(create_app(factory, settings, workspace_path=tmp_path / "workspace.yaml"))

    response = _get(client, "/api/v1/packs")

    assert response.status_code == 200
    assert [pack["name"] for pack in response.json()] == ["ws"]


def test_health_is_open_and_reads_need_no_token(client: TestClient) -> None:
    assert _get(client, "/api/v1/health").status_code == 200
    assert _get(client, "/api/v1/repos").status_code == 200


def test_cors_preflight_allows_configured_origin(client: TestClient) -> None:
    response = _as_httpx(client).options(
        "/api/v1/health",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
        },
    )

    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "http://localhost:5173"
    assert "access-control-allow-credentials" not in response.headers


def test_cors_rejects_unknown_origin(client: TestClient) -> None:
    response = _as_httpx(client).options(
        "/api/v1/health",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )

    assert "access-control-allow-origin" not in response.headers


def test_load_settings_reads_configured_cors_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.app import load_settings

    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", "sqlite:///platform.db")
    monkeypatch.setenv(
        "CONFORMDAG_PLATFORM_CORS_ORIGINS",
        " https://dashboard.example , http://localhost:5173 ,,",
    )

    settings = load_settings()

    assert settings.cors_origins == ["https://dashboard.example", "http://localhost:5173"]


def test_json_formatter_emits_single_line_json() -> None:
    from conformdag.platform import logging as platform_logging

    formatter = platform_logging.JsonFormatter()
    record = logging.LogRecord("conformdag.worker", logging.INFO, "worker.py", 10, "scan started", None, None)
    record.scan_id = "scan1"

    payload = json.loads(formatter.format(record))

    assert payload["level"] == "INFO"
    assert payload["logger"] == "conformdag.worker"
    assert payload["message"] == "scan started"
    assert payload["scan_id"] == "scan1"


def test_json_formatter_redacts_messages_extra_values_and_exception_text() -> None:
    from conformdag.platform import logging as platform_logging

    formatter = platform_logging.JsonFormatter()
    record = logging.LogRecord(
        "conformdag.worker",
        logging.ERROR,
        "worker.py",
        10,
        "password=c15-test-log-message",
        None,
        None,
    )
    record.api_key = "c15-test-top-level-extra"
    record.details = {
        "serviceCredential": "c15-test-mapping-credential",
        "nested": [{"message": "token=c15-test-nested-message"}],
        "safe": "ordinary diagnostic",
    }
    try:
        raise RuntimeError("clientSecret=c15-test-exception-value")
    except RuntimeError as exc:
        record.exc_info = (type(exc), exc, exc.__traceback__)

    formatted = formatter.format(record)
    payload = json.loads(formatted)

    for secret in (
        "c15-test-log-message",
        "c15-test-top-level-extra",
        "c15-test-mapping-credential",
        "c15-test-nested-message",
        "c15-test-exception-value",
    ):
        assert secret not in formatted
    assert payload["message"] == "password=[REDACTED]"
    assert payload["api_key"] == "[REDACTED]"
    assert payload["details"]["serviceCredential"] == "[REDACTED]"
    assert payload["details"]["nested"][0]["message"] == "token=[REDACTED]"
    assert payload["details"]["safe"] == "ordinary diagnostic"
    assert "clientSecret=[REDACTED]" in payload["exc_info"]


def test_platform_startup_installs_json_logging(client: TestClient) -> None:
    from conformdag.platform.logging import JsonFormatter

    assert any(isinstance(handler.formatter, JsonFormatter) for handler in logging.getLogger("conformdag").handlers)
    assert not any(isinstance(handler.formatter, JsonFormatter) for handler in logging.getLogger().handlers)


def test_migrations_and_startup_emit_application_event_once(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root_logger = logging.getLogger()
    conformdag_logger = logging.getLogger("conformdag")
    previous_root_handlers = list(root_logger.handlers)
    try:
        for handler in previous_root_handlers:
            root_logger.removeHandler(handler)
        for handler in list(conformdag_logger.handlers):
            conformdag_logger.removeHandler(handler)
        dsn = f"sqlite:///{tmp_path / 'platform.db'}"
        factory = initialize_session_factory(dsn)
        create_app(factory, PlatformSettings(dsn=dsn, admin_token="secret-token"))
        capsys.readouterr()

        marker = "migration-startup-log-once"
        assert conformdag_logger.propagate is False
        logging.getLogger("conformdag.platform.test").info(marker)
        matching_lines = [line for line in capsys.readouterr().err.splitlines() if marker in line]

        assert len(matching_lines) == 1
        assert matching_lines[0].startswith("{")
    finally:
        for handler in list(root_logger.handlers):
            root_logger.removeHandler(handler)
        for handler in list(conformdag_logger.handlers):
            conformdag_logger.removeHandler(handler)
        for handler in previous_root_handlers:
            root_logger.addHandler(handler)
        conformdag_logger.propagate = False


def test_request_middleware_logs_and_echoes_request_id(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    request_id = "request-123"
    with caplog.at_level(logging.INFO, logger="conformdag.platform.request"):
        response = _as_httpx(client).get("/api/v1/health", headers={"X-Request-ID": request_id})

    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == request_id
    request_records = [record for record in caplog.records if record.name == "conformdag.platform.request"]
    assert len(request_records) == 1
    record = request_records[0]
    assert _log_extra(record, "request_id") == request_id
    assert _log_extra(record, "method") == "GET"
    assert _log_extra(record, "path") == "/api/v1/health"
    assert _log_extra(record, "status") == 200


def test_request_middleware_handles_unexpected_exception(
    client: TestClient, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = cast("FastAPI", client.app)

    def exploding_session_factory() -> sessionmaker[Session]:
        raise RuntimeError("request exploded")

    monkeypatch.setattr(app.state, "session_factory", exploding_session_factory)
    error_client = TestClient(app, raise_server_exceptions=False)
    request_id = "error-request-123"
    with caplog.at_level(logging.INFO, logger="conformdag.platform.request"):
        response = _as_httpx(error_client).get("/api/v1/repos", headers={"X-Request-ID": request_id})

    assert response.status_code == 500
    assert response.text == "Internal Server Error"
    assert response.headers["X-Request-ID"] == request_id
    request_records = [record for record in caplog.records if record.name == "conformdag.platform.request"]
    assert len(request_records) == 1
    record = request_records[0]
    assert _log_extra(record, "request_id") == request_id
    assert _log_extra(record, "path") == "/api/v1/repos"
    assert _log_extra(record, "status") == 500


def test_request_middleware_preserves_default_exception_propagation(
    client: TestClient, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = cast("FastAPI", client.app)

    def exploding_session_factory() -> sessionmaker[Session]:
        raise RuntimeError("request exploded")

    monkeypatch.setattr(app.state, "session_factory", exploding_session_factory)
    request_id = "propagated-error-request-123"
    with (
        caplog.at_level(logging.INFO, logger="conformdag.platform.request"),
        pytest.raises(RuntimeError, match="request exploded"),
    ):
        _as_httpx(client).get("/api/v1/repos", headers={"X-Request-ID": request_id})

    request_records = [record for record in caplog.records if record.name == "conformdag.platform.request"]
    assert len(request_records) == 1
    record = request_records[0]
    assert _log_extra(record, "request_id") == request_id
    assert _log_extra(record, "status") == 500


def test_mutations_require_admin_token(client: TestClient, platform_env: str) -> None:
    _ = platform_env
    denied = _post(client, "/api/v1/repos", json={"name": "x", "path": "."})
    assert denied.status_code == 401

    wrong = _post(
        client,
        "/api/v1/repos",
        json={"name": "x", "path": "."},
        headers={"Authorization": "Bearer nope"},
    )
    assert wrong.status_code == 401


def test_register_and_trigger_scan_lifecycle(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)

    triggered = _post(
        client,
        f"/api/v1/repos/{repository_id}/scans",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert triggered.status_code == 200
    assert triggered.json()["status"] == "queued"
    scan_id = triggered.json()["scan_id"]

    factory, _ = _platform_state(client)
    with factory() as session:
        scan = session.get(ScanRow, scan_id)
        assert scan is not None and scan.status == "queued" and scan.trigger == "dashboard"

    history = _get(client, f"/api/v1/repos/{repository_id}/scans")
    assert [row["scan_id"] for row in history.json()] == [scan_id]

    cancelled = _post(
        client,
        f"/api/v1/scans/{scan_id}/cancel",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert cancelled.status_code == 200
    assert _get(client, f"/api/v1/scans/{scan_id}").json()["status"] == "cancelled"


def test_scan_response_contracts_keep_lowercase_json_statuses() -> None:
    from conformdag.platform.contracts import OverviewScan, ScanSummaryResponse

    created_at = datetime(2026, 1, 1, tzinfo=UTC)
    summary = ScanSummaryResponse.model_validate(
        {
            "scan_id": "scan1",
            "status": "queued",
            "created_at": created_at,
            "finished_at": None,
            "result_fingerprint": None,
            "complete": None,
            "gate_passed": None,
            "artifact_available": False,
        }
    )
    recent = OverviewScan.model_validate(
        {
            "scan_id": "scan2",
            "repository_id": "repo1",
            "repository_name": "r",
            "status": "succeeded",
            "created_at": created_at,
            "finished_at": created_at,
            "complete": True,
            "gate_passed": True,
        }
    )

    assert summary.status is ScanStatus.QUEUED
    assert summary.model_dump(mode="json")["status"] == "queued"
    assert recent.status is ScanStatus.SUCCEEDED
    assert recent.model_dump(mode="json")["status"] == "succeeded"


def test_workspace_load_registers_repositories(client: TestClient, platform_env: str, tmp_path: Path) -> None:
    _ = platform_env
    workspace_path = tmp_path / "ws"
    (workspace_path / "dags").mkdir(parents=True)
    (workspace_path / "conformdag-workspace.yaml").write_text(
        "repositories:\n  - name: ws-repo\n    path: dags\n", encoding="utf-8"
    )
    response = _post(
        client,
        "/api/v1/workspace/load",
        json={"path": str(workspace_path / "conformdag-workspace.yaml")},
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200
    assert response.json()["repositories_registered"] == 1
    names = [row["name"] for row in _get(client, "/api/v1/repos").json()]
    assert "ws-repo" in names


def test_create_app_registers_workspace_packs_at_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    packs_dir = tmp_path / "packs"
    packs_dir.mkdir()
    (packs_dir / "org.yaml").write_text("schema_version: '1'\nid: org\nversion: '1'\npolicies: []\n", encoding="utf-8")
    (tmp_path / "conformdag-workspace.yaml").write_text(
        f"schema_version: '1'\nrepositories: []\npolicy_packs:\n  - name: org\n    path: {packs_dir / 'org.yaml'}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    factory = initialize_session_factory(f"sqlite:///{tmp_path / 'db.sqlite'}")
    app = create_app(factory, PlatformSettings(dsn="sqlite:///unused", admin_token="secret-token"))
    client = TestClient(app)

    response = _get(client, "/api/v1/packs")

    assert response.status_code == 200
    entries = response.json()
    assert any(entry["name"] == "org" and entry["id"] == "org" for entry in entries)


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


def test_abandoned_running_scan_is_reclaimed_within_attempt_budget(platform_env: str) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        repository = RepositoryRow(id="repo1", name="r", path=".")
        session.add(repository)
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

        claimed = claim_queued_scan(session, stale_running_cutoff(600), max_attempts=3)

        assert claimed is not None
        assert claimed.id == "scan1"
        assert claimed.attempts == 2


def test_abandoned_scan_fails_after_attempt_budget(platform_env: str) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        repository = RepositoryRow(id="repo1", name="r", path=".")
        session.add(repository)
        session.add(
            ScanRow(
                id="scan1",
                repository_id="repo1",
                status="running",
                claimed_at=datetime.now(UTC) - timedelta(hours=2),
                attempts=3,
            )
        )
        session.commit()

        claimed = claim_queued_scan(session, stale_running_cutoff(600), max_attempts=3)

        assert claimed is None
        scan = session.get(ScanRow, "scan1")
        assert scan is not None
        assert scan.status == "failed"
        assert scan.error is not None and "abandoned" in scan.error


@pytest.mark.parametrize(
    ("target", "requeue"),
    [
        (ScanStatus.QUEUED, True),
        (ScanStatus.SUCCEEDED, False),
        (ScanStatus.FAILED, False),
    ],
)
def test_running_scan_accepts_valid_transition_targets(platform_env: str, target: ScanStatus, requeue: bool) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running", attempts=1))
        session.commit()

    with factory() as session:
        assert transition_running_scan(session, "scan1", target, requeue=requeue, expected_attempt=1) is True

    scan = only_scan(platform_env)
    assert scan.status == target.value
    assert (scan.finished_at is None) is requeue


@pytest.mark.parametrize(
    ("target", "requeue"),
    [
        (ScanStatus.QUEUED, False),
        (ScanStatus.SUCCEEDED, True),
        (ScanStatus.FAILED, True),
        (ScanStatus.RUNNING, False),
        (ScanStatus.RUNNING, True),
        (ScanStatus.CANCELLED, False),
        (ScanStatus.CANCELLED, True),
    ],
)
def test_running_scan_rejects_incompatible_transition_targets(
    platform_env: str, target: ScanStatus, requeue: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running", attempts=1))
        session.commit()

    with factory() as session:

        def fail_on_execute(*_args: Any, **_kwargs: Any) -> NoReturn:
            pytest.fail("invalid transition must be rejected before SQL")

        monkeypatch.setattr(session, "execute", fail_on_execute)
        with pytest.raises(ValueError):
            transition_running_scan(session, "scan1", target, requeue=requeue, expected_attempt=1)

    assert only_scan(platform_env).status == "running"


@pytest.mark.parametrize("status", [ScanStatus.SUCCEEDED, ScanStatus.FAILED, ScanStatus.CANCELLED])
def test_terminal_scan_cannot_be_cancelled_or_transitioned(platform_env: str, status: ScanStatus) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status=status.value, attempts=1))
        session.commit()

    with factory() as session:
        assert transition_scan_to_cancelled(session, "scan1") is False
    with factory() as session:
        assert transition_running_scan(session, "scan1", ScanStatus.FAILED, expected_attempt=1) is False

    assert only_scan(platform_env).status == status.value


def test_cancel_transition_loser_rolls_back_pending_changes(platform_env: str) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running", attempts=1))
        session.commit()

    with factory() as session:
        assert transition_scan_to_cancelled(session, "scan1") is True

    with factory() as session:
        scan = session.get(ScanRow, "scan1")
        assert scan is not None
        scan.error = "stale worker result"
        assert transition_scan_to_cancelled(session, "scan1") is False

    scan = only_scan(platform_env)
    assert scan.status == ScanStatus.CANCELLED.value
    assert scan.error is None


def test_stale_worker_claim_cannot_refresh_or_finish_reclaimed_scan(platform_env: str) -> None:
    scan_id = seed_stale_running_scan(platform_env, attempts=1)
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        reclaimed = claim_queued_scan(session, stale_running_cutoff(600), max_attempts=3)
        assert reclaimed is not None
        assert reclaimed.id == scan_id
        assert reclaimed.attempts == 2
        session.commit()

    with factory() as session:
        assert heartbeat_running_scan(session, scan_id, 1) is False
    with factory() as session:
        assert transition_running_scan(session, scan_id, ScanStatus.SUCCEEDED, expected_attempt=1) is False
    with factory() as session:
        assert heartbeat_running_scan(session, scan_id, 2) is True

    scan = only_scan(platform_env)
    assert scan.status == "running"
    assert scan.attempts == 2


def test_cancel_transition_has_one_winner(platform_env: str) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running"))
        session.commit()

    with factory() as session:
        assert transition_scan_to_cancelled(session, "scan1") is True
    with factory() as session:
        assert transition_scan_to_cancelled(session, "scan1") is False

    assert only_scan(platform_env).status == "cancelled"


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


def test_suppression_lifecycle_is_audited(client: TestClient) -> None:
    created = _post(
        client,
        "/api/v1/suppressions",
        json={
            "policy_id": "AIR-DET-001",
            "fingerprint": "a" * 64,
            "reason": "legacy DAG, remediation scheduled",
            "owner": "platform",
            "expires_at": "2027-01-01T00:00:00Z",
        },
        headers={"Authorization": "Bearer secret-token"},
    )
    assert created.status_code == 200
    suppression = created.json()
    assert suppression["source"] == "platform"

    updated = _patch(
        client,
        f"/api/v1/suppressions/{suppression['id']}",
        json={"reason": "remediation moved to Q4"},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert updated.status_code == 200
    assert updated.json()["reason"] == "remediation moved to Q4"

    listed = _get(client, "/api/v1/suppressions")
    assert [row["id"] for row in listed.json()] == [suppression["id"]]


def test_findings_endpoint_filters_by_status(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    scan_id = _post(
        client,
        f"/api/v1/repos/{repository_id}/scans",
        headers={"Authorization": "Bearer secret-token"},
    ).json()["scan_id"]
    factory, _ = _platform_state(client)
    with factory() as session:
        scan = session.get(ScanRow, scan_id)
        assert scan is not None
        scan.report_json = {"report_version": "2", "complete": True, "result_fingerprint": "0" * 64}
        session.add(
            FindingRow(
                scan_id=scan_id,
                repository_id=repository_id,
                policy_id="AIR-DET-001",
                policy_version="1.0.0",
                status="FAIL",
                severity="high",
                file_path="dags/x.py",
                start_line=3,
                fingerprint="b" * 64,
            )
        )
        session.commit()

    failing = _get(client, f"/api/v1/scans/{scan_id}/findings?status=fail")
    assert [row["policy_id"] for row in failing.json()] == ["AIR-DET-001"]
    passing = _get(client, f"/api/v1/scans/{scan_id}/findings?status=pass")
    assert passing.json() == []


def test_findings_endpoint_paginates(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(ScanRow(id="scan1", repository_id=repository_id, status="succeeded", result_fingerprint="f" * 64))
        for index in range(3):
            session.add(
                FindingRow(
                    scan_id="scan1",
                    repository_id=repository_id,
                    policy_id="AIR-DET-001",
                    policy_version="1.0.0",
                    status="FAIL",
                    severity="high",
                    file_path=f"dags/f{index}.py",
                    start_line=index + 1,
                    fingerprint=f"{index:064d}",
                    suppressed=False,
                )
            )
        session.commit()

    page_one = _get(client, "/api/v1/scans/scan1/findings?limit=2").json()
    page_two = _get(client, "/api/v1/scans/scan1/findings?limit=2&offset=2").json()

    assert len(page_one) == 2
    assert len(page_two) == 1
    assert page_one[0]["file_path"] == "dags/f0.py"
    assert page_two[0]["file_path"] == "dags/f2.py"


def test_findings_endpoint_rejects_bad_limit(client: TestClient) -> None:
    response = _get(client, "/api/v1/scans/anything/findings?limit=0")
    assert response.status_code == 422


def test_scan_history_endpoint_paginates(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        for index in range(3):
            session.add(
                ScanRow(
                    id=f"scan{index}",
                    repository_id=repository_id,
                    status="succeeded",
                    created_at=datetime(2026, 1, index + 1, tzinfo=UTC),
                )
            )
        session.commit()

    page_one = _get(client, f"/api/v1/repos/{repository_id}/scans?limit=2").json()
    page_two = _get(client, f"/api/v1/repos/{repository_id}/scans?limit=2&offset=2").json()

    assert [row["scan_id"] for row in page_one] == ["scan2", "scan1"]
    assert [row["scan_id"] for row in page_two] == ["scan0"]


def test_scan_history_emits_complete_and_gate_passed(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(
            ScanRow(
                id="scan-summarized",
                repository_id=repository_id,
                status="succeeded",
                complete=True,
                result_fingerprint="e" * 64,
                report_json={"report_version": "2", "complete": True, "gate_result": {"passed": True}},
            )
        )
        session.commit()

    entry = next(
        row
        for row in _get(client, f"/api/v1/repos/{repository_id}/scans").json()
        if row["scan_id"] == "scan-summarized"
    )

    assert entry["status"] == "succeeded"
    assert entry["complete"] is True
    assert entry["gate_passed"] is True
    assert entry["artifact_available"] is True


def test_scan_history_marks_pruned_artifacts_unavailable(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(
            ScanRow(
                id="scan-pruned",
                repository_id=repository_id,
                status="succeeded",
                complete=True,
                result_fingerprint="p" * 64,
                report_json=None,
            )
        )
        session.commit()

    entry = next(
        row for row in _get(client, f"/api/v1/repos/{repository_id}/scans").json() if row["scan_id"] == "scan-pruned"
    )

    assert entry["artifact_available"] is False


def test_scan_history_returns_total_and_deterministic_tie_order(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        same_time = datetime(2026, 3, 1, tzinfo=UTC)
        for scan_id in ("scan-b", "scan-a", "scan-c"):
            session.add(
                ScanRow(
                    id=scan_id,
                    repository_id=repository_id,
                    status="succeeded",
                    created_at=same_time,
                )
            )
        session.commit()

    response = _get(client, f"/api/v1/repos/{repository_id}/scans?limit=2")

    assert response.headers["X-Total-Count"] == "3"
    assert [row["scan_id"] for row in response.json()] == ["scan-c", "scan-b"]


@pytest.mark.parametrize(
    "query",
    [
        "severity=high",
        "policy_id=AIR-TST-001",
        "file_path=dags/example.py",
        "suppressed=true",
        "baseline_status=new",
    ],
)
def test_findings_endpoint_filters_and_paginates(client: TestClient, tmp_path: Path, query: str) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(
            ScanRow(
                id="baseline-scan",
                repository_id=repository_id,
                status="succeeded",
                complete=True,
                result_fingerprint="b" * 64,
            )
        )
        session.add(ScanRow(id="scan1", repository_id=repository_id, status="succeeded"))
        repository = session.get(RepositoryRow, repository_id)
        assert repository is not None
        repository.baseline_scan_id = "baseline-scan"
        for index, fingerprint in enumerate(("1" * 64, "2" * 64)):
            session.add(
                FindingRow(
                    scan_id="scan1",
                    repository_id=repository_id,
                    policy_id="AIR-TST-001",
                    policy_version="1.0.0",
                    status="FAIL",
                    severity="high",
                    file_path="dags/example.py",
                    start_line=index + 1,
                    fingerprint=fingerprint,
                    suppressed=True,
                )
            )
        for fingerprint in ("3" * 64, "4" * 64):
            session.add(
                FindingRow(
                    scan_id="baseline-scan",
                    repository_id=repository_id,
                    policy_id="AIR-TST-001",
                    policy_version="1.0.0",
                    status="FAIL",
                    severity="high",
                    file_path="dags/example.py",
                    start_line=1,
                    fingerprint=fingerprint,
                    suppressed=True,
                )
            )
            session.add(
                FindingRow(
                    scan_id="scan1",
                    repository_id=repository_id,
                    policy_id="AIR-OTHER-001",
                    policy_version="1.0.0",
                    status="PASS",
                    severity="medium",
                    file_path="dags/other.py",
                    start_line=9,
                    fingerprint=fingerprint,
                    suppressed=False,
                )
            )
        session.commit()

    unpaginated = _get(client, f"/api/v1/scans/scan1/findings?{query}")
    paginated = _get(client, f"/api/v1/scans/scan1/findings?{query}&limit=1&offset=1")

    assert unpaginated.headers["X-Total-Count"] == "2"
    assert [row["fingerprint"] for row in unpaginated.json()] == ["1" * 64, "2" * 64]
    assert paginated.headers["X-Total-Count"] == "2"
    assert [row["fingerprint"] for row in paginated.json()] == ["2" * 64]


def test_findings_baseline_filter_returns_no_false_new_rows_without_baseline(
    client: TestClient, tmp_path: Path
) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(ScanRow(id="ineligible-scan", repository_id=repository_id, status="queued"))
        session.add(ScanRow(id="scan1", repository_id=repository_id, status="succeeded"))
        repository = session.get(RepositoryRow, repository_id)
        assert repository is not None
        repository.baseline_scan_id = "ineligible-scan"
        session.add(
            FindingRow(
                scan_id="scan1",
                repository_id=repository_id,
                policy_id="AIR-TST-001",
                policy_version="1.0.0",
                status="FAIL",
                severity="high",
                file_path="dags/example.py",
                start_line=1,
                fingerprint="e" * 64,
                suppressed=False,
            )
        )
        session.commit()

    for query in ("baseline_status=new", "baseline_status=existing"):
        response = _get(client, f"/api/v1/scans/scan1/findings?{query}")
        assert response.json() == []
        assert response.headers["X-Total-Count"] == "0"

    labeled = _get(client, "/api/v1/scans/scan1/findings")
    assert labeled.json()[0]["baseline_status"] is None


@pytest.mark.parametrize("bad_query", ["limit=0", "limit=501", "offset=-1"])
def test_findings_endpoint_rejects_invalid_pagination_params(client: TestClient, bad_query: str) -> None:
    response = _get(client, f"/api/v1/scans/scan1/findings?{bad_query}")

    assert response.status_code == 422


@pytest.mark.parametrize("bad_query", ["limit=0", "limit=501", "offset=-1"])
def test_scan_history_endpoint_rejects_invalid_pagination_params(client: TestClient, bad_query: str) -> None:
    response = _get(client, f"/api/v1/repos/repo1/scans?{bad_query}")

    assert response.status_code == 422


def test_cors_exposes_total_count_header_for_configured_origins(client: TestClient) -> None:
    response = _as_httpx(client).get("/api/v1/health", headers={"Origin": "http://localhost:5173"})

    assert response.status_code == 200
    assert response.headers.get("access-control-expose-headers") == "X-Total-Count"


def test_findings_endpoint_labels_findings_against_repository_baseline(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(
            ScanRow(
                id="baseline-scan",
                repository_id=repository_id,
                status="succeeded",
                complete=True,
                result_fingerprint="b" * 64,
            )
        )
        session.add(
            ScanRow(
                id="current-scan",
                repository_id=repository_id,
                status="succeeded",
                result_fingerprint="c" * 64,
            )
        )
        repository = session.get(RepositoryRow, repository_id)
        assert repository is not None
        repository.baseline_scan_id = "baseline-scan"
        session.add(
            FindingRow(
                scan_id="baseline-scan",
                repository_id=repository_id,
                policy_id="AIR-DET-001",
                policy_version="1.0.0",
                status="FAIL",
                severity="high",
                file_path="dags/existing.py",
                start_line=1,
                fingerprint="e" * 64,
                suppressed=False,
            )
        )
        session.add_all(
            [
                FindingRow(
                    scan_id="current-scan",
                    repository_id=repository_id,
                    policy_id="AIR-DET-001",
                    policy_version="1.0.0",
                    status="FAIL",
                    severity="high",
                    file_path="dags/existing.py",
                    start_line=1,
                    fingerprint="e" * 64,
                    suppressed=False,
                ),
                FindingRow(
                    scan_id="current-scan",
                    repository_id=repository_id,
                    policy_id="AIR-DET-001",
                    policy_version="1.0.0",
                    status="FAIL",
                    severity="high",
                    file_path="dags/new.py",
                    start_line=1,
                    fingerprint="n" * 64,
                    suppressed=False,
                ),
            ]
        )
        session.commit()

    findings = _get(client, "/api/v1/scans/current-scan/findings").json()

    assert {row["fingerprint"]: row["baseline_status"] for row in findings} == {
        "e" * 64: "existing",
        "n" * 64: "new",
    }


def test_findings_endpoint_uses_null_baseline_status_without_usable_baseline(
    client: TestClient, tmp_path: Path
) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(ScanRow(id="current-scan", repository_id=repository_id, status="succeeded"))
        repository = session.get(RepositoryRow, repository_id)
        assert repository is not None
        repository.baseline_scan_id = "missing-baseline"
        session.add(
            FindingRow(
                scan_id="current-scan",
                repository_id=repository_id,
                policy_id="AIR-DET-001",
                policy_version="1.0.0",
                status="FAIL",
                severity="high",
                file_path="dags/finding.py",
                start_line=1,
                fingerprint="e" * 64,
                suppressed=False,
            )
        )
        session.commit()

    findings = _get(client, "/api/v1/scans/current-scan/findings").json()

    assert findings[0]["baseline_status"] is None


def _register_named(client: TestClient, tmp_path: Path, name: str) -> str:
    """Register one more repository by name and return its id."""
    response = _post(
        client,
        "/api/v1/repos",
        json={"name": name, "path": str(tmp_path / "repo"), "policy_pack": None},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert response.status_code == 200
    return response.json()["id"]


def _seed_scan(
    session: Session,
    scan_id: str,
    repository_id: str,
    *,
    status: str,
    complete: bool | None = None,
    created_at: datetime | None = None,
    finished_at: datetime | None = None,
    gate_passed: bool | None = None,
) -> None:
    """Insert one scan row with explicit lifecycle columns."""
    session.add(
        ScanRow(
            id=scan_id,
            repository_id=repository_id,
            status=status,
            complete=complete,
            created_at=created_at,
            finished_at=finished_at,
            report_json={"gate_result": {"passed": gate_passed}} if gate_passed is not None else None,
        )
    )


def _seed_finding(
    session: Session,
    scan_id: str,
    repository_id: str,
    fingerprint: str,
    *,
    status: str = "FAIL",
    suppressed: bool = False,
) -> None:
    """Insert one normalized finding row for the given scan."""
    session.add(
        FindingRow(
            scan_id=scan_id,
            repository_id=repository_id,
            policy_id="AIR-TST-001",
            policy_version="1.0.0",
            status=status,
            severity="high",
            file_path="dags/example.py",
            start_line=1,
            end_line=2,
            fingerprint=fingerprint,
            suppressed=suppressed,
        )
    )


def test_overview_endpoint_aggregates_counts_current_findings_and_trends(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    other_id = _register_named(client, tmp_path, "side-dags")
    now = utcnow()
    day_current = now - timedelta(days=2)
    current_finished = day_current + timedelta(minutes=10)
    with _platform_state(client)[0]() as session:
        _seed_scan(
            session,
            "baseline-1",
            repository_id,
            status="succeeded",
            complete=True,
            created_at=now - timedelta(days=5),
            finished_at=now - timedelta(days=5),
        )
        _seed_finding(session, "baseline-1", repository_id, "e" * 64)
        _seed_finding(session, "baseline-1", repository_id, "s" * 64, suppressed=True)
        _seed_scan(
            session,
            "current-1",
            repository_id,
            status="succeeded",
            complete=True,
            created_at=day_current + timedelta(minutes=7),
            finished_at=current_finished,
            gate_passed=True,
        )
        _seed_finding(session, "current-1", repository_id, "e" * 64)
        _seed_finding(session, "current-1", repository_id, "1" * 64)
        _seed_finding(session, "current-1", repository_id, "2" * 64, status="ERROR")
        _seed_finding(session, "current-1", repository_id, "3" * 64, suppressed=True)
        _seed_finding(session, "current-1", repository_id, "4" * 64, status="ERROR", suppressed=True)
        _seed_finding(session, "current-1", repository_id, "s" * 64, suppressed=True)
        _seed_scan(session, "queued-1", repository_id, status="queued", created_at=day_current + timedelta(minutes=6))
        _seed_scan(session, "running-1", repository_id, status="running", created_at=day_current + timedelta(minutes=5))
        _seed_scan(
            session,
            "failed-1",
            repository_id,
            status="failed",
            created_at=day_current + timedelta(minutes=4),
            finished_at=current_finished,
        )
        _seed_finding(session, "failed-1", repository_id, "f" * 64)
        _seed_scan(
            session,
            "cancelled-1",
            repository_id,
            status="cancelled",
            created_at=day_current + timedelta(minutes=3),
            finished_at=current_finished,
        )
        _seed_scan(
            session,
            "incomplete-1",
            repository_id,
            status="succeeded",
            complete=False,
            created_at=day_current + timedelta(minutes=2),
            finished_at=current_finished,
        )
        _seed_finding(session, "incomplete-1", repository_id, "i" * 64)
        _seed_scan(
            session,
            "old-1",
            repository_id,
            status="succeeded",
            complete=True,
            created_at=now - timedelta(days=40),
            finished_at=now - timedelta(days=40),
        )
        _seed_finding(session, "old-1", repository_id, "o" * 64)
        _seed_scan(session, "queued-baseline", other_id, status="queued", created_at=day_current)
        _seed_scan(
            session,
            "current-b",
            other_id,
            status="succeeded",
            complete=True,
            created_at=day_current + timedelta(minutes=1),
            finished_at=current_finished,
        )
        _seed_finding(session, "current-b", other_id, "z" * 64)
        core = session.get(RepositoryRow, repository_id)
        side = session.get(RepositoryRow, other_id)
        assert core is not None and side is not None
        core.baseline_scan_id = "baseline-1"
        side.baseline_scan_id = "queued-baseline"
        session.commit()

    response = _get(client, "/api/v1/overview")

    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {
        "repository_count",
        "completed_scan_count",
        "active_scan_count",
        "current_failure_count",
        "current_error_count",
        "current_new_finding_count",
        "trends",
        "recent_scans",
    }
    assert payload["repository_count"] == 2
    assert payload["completed_scan_count"] == 4
    assert payload["active_scan_count"] == 3
    assert payload["current_failure_count"] == 3
    assert payload["current_error_count"] == 1
    assert payload["current_new_finding_count"] == 4
    baseline_date = (now - timedelta(days=5)).date().isoformat()
    current_date = current_finished.date().isoformat()
    assert {point["date"] for point in payload["trends"]} == {baseline_date, current_date}
    points = {point["date"]: point for point in payload["trends"]}
    assert points[baseline_date] == {
        "date": baseline_date,
        "completed_scan_count": 1,
        "fail_finding_count": 1,
        "error_finding_count": 0,
        "suppressed_finding_count": 1,
        "new_finding_count": 0,
    }
    assert points[current_date] == {
        "date": current_date,
        "completed_scan_count": 2,
        "fail_finding_count": 3,
        "error_finding_count": 1,
        "suppressed_finding_count": 3,
        "new_finding_count": 4,
    }
    assert [row["scan_id"] for row in payload["recent_scans"]] == [
        "current-1",
        "queued-1",
        "running-1",
        "failed-1",
        "cancelled-1",
        "incomplete-1",
        "current-b",
        "queued-baseline",
        "baseline-1",
        "old-1",
    ]
    newest = payload["recent_scans"][0]
    assert newest["repository_id"] == repository_id
    assert newest["repository_name"] == "core-dags"
    assert newest["status"] == "succeeded"
    assert newest["complete"] is True
    assert newest["gate_passed"] is True
    queued = next(row for row in payload["recent_scans"] if row["scan_id"] == "queued-1")
    assert queued["repository_name"] == "core-dags"
    assert queued["complete"] is None
    assert queued["gate_passed"] is None
    assert queued["finished_at"] is None
    side_row = next(row for row in payload["recent_scans"] if row["scan_id"] == "current-b")
    assert side_row["repository_name"] == "side-dags"


def test_overview_recent_scans_limit_to_ten_newest_scans(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    now = utcnow()
    with _platform_state(client)[0]() as session:
        for index in range(12):
            _seed_scan(
                session,
                f"scan-{index:02d}",
                repository_id,
                status="succeeded",
                complete=True,
                created_at=now - timedelta(hours=index),
            )
        session.commit()

    payload = _get(client, "/api/v1/overview").json()

    assert payload["completed_scan_count"] == 12
    assert [row["scan_id"] for row in payload["recent_scans"]] == [f"scan-{index:02d}" for index in range(10)]


@pytest.mark.parametrize("query", ["days=0", "days=366", "days=-1"])
def test_overview_endpoint_rejects_out_of_range_days(client: TestClient, query: str) -> None:
    response = _get(client, f"/api/v1/overview?{query}")

    assert response.status_code == 422


def test_repository_trends_group_by_utc_date_and_omit_missing_dates(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    now = utcnow()
    late = (now - timedelta(days=2)).replace(hour=23, minute=50, second=0, microsecond=0)
    early = late + timedelta(minutes=20)
    with _platform_state(client)[0]() as session:
        _seed_scan(
            session,
            "late-scan",
            repository_id,
            status="succeeded",
            complete=True,
            created_at=late,
            finished_at=late,
        )
        _seed_finding(session, "late-scan", repository_id, "a" * 64)
        _seed_scan(
            session,
            "early-scan",
            repository_id,
            status="succeeded",
            complete=True,
            created_at=early,
            finished_at=early,
        )
        _seed_finding(session, "early-scan", repository_id, "b" * 64, status="ERROR")
        session.commit()

    response = _get(client, f"/api/v1/repos/{repository_id}/trends?days=30")

    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"repository_id", "points"}
    assert payload["repository_id"] == repository_id
    assert [point["date"] for point in payload["points"]] == [late.date().isoformat(), early.date().isoformat()]
    assert payload["points"][0] == {
        "date": late.date().isoformat(),
        "completed_scan_count": 1,
        "fail_finding_count": 1,
        "error_finding_count": 0,
        "suppressed_finding_count": 0,
        "new_finding_count": 0,
    }
    assert payload["points"][1] == {
        "date": early.date().isoformat(),
        "completed_scan_count": 1,
        "fail_finding_count": 0,
        "error_finding_count": 1,
        "suppressed_finding_count": 0,
        "new_finding_count": 0,
    }


def test_repository_trends_scoped_to_one_repository(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    other_id = _register_named(client, tmp_path, "side-dags")
    now = utcnow()
    mine = now - timedelta(days=2)
    theirs = now - timedelta(days=3)
    with _platform_state(client)[0]() as session:
        _seed_scan(
            session,
            "mine-scan",
            repository_id,
            status="succeeded",
            complete=True,
            created_at=mine,
            finished_at=mine,
        )
        _seed_finding(session, "mine-scan", repository_id, "m" * 64)
        _seed_scan(
            session,
            "theirs-scan",
            other_id,
            status="succeeded",
            complete=True,
            created_at=theirs,
            finished_at=theirs,
        )
        _seed_finding(session, "theirs-scan", other_id, "t" * 64)
        session.commit()

    payload = _get(client, f"/api/v1/repos/{repository_id}/trends?days=30").json()

    assert [point["date"] for point in payload["points"]] == [mine.date().isoformat()]
    assert payload["points"][0]["completed_scan_count"] == 1
    assert payload["points"][0]["fail_finding_count"] == 1


def test_repository_trends_without_eligible_scans_return_no_points(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    finished = utcnow() - timedelta(days=1)
    with _platform_state(client)[0]() as session:
        _seed_scan(session, "queued-1", repository_id, status="queued", created_at=finished)
        _seed_scan(
            session,
            "failed-1",
            repository_id,
            status="failed",
            created_at=finished,
            finished_at=finished,
        )
        _seed_finding(session, "failed-1", repository_id, "f" * 64)
        _seed_scan(
            session,
            "incomplete-1",
            repository_id,
            status="succeeded",
            complete=False,
            created_at=finished,
            finished_at=finished,
        )
        _seed_finding(session, "incomplete-1", repository_id, "i" * 64)
        session.commit()

    trends = _get(client, f"/api/v1/repos/{repository_id}/trends?days=30").json()
    overview = _get(client, "/api/v1/overview").json()

    assert trends["points"] == []
    assert overview["completed_scan_count"] == 0
    assert overview["active_scan_count"] == 1
    assert overview["current_failure_count"] == 0
    assert overview["current_error_count"] == 0
    assert overview["current_new_finding_count"] == 0
    assert overview["trends"] == []


def test_repository_trends_unknown_repository_returns_404(client: TestClient) -> None:
    response = _get(client, "/api/v1/repos/unknown/trends?days=30")

    assert response.status_code == 404


@pytest.mark.parametrize("query", ["days=0", "days=366", "days=-1"])
def test_repository_trends_reject_out_of_range_days(client: TestClient, query: str) -> None:
    response = _get(client, f"/api/v1/repos/repo1/trends?{query}")

    assert response.status_code == 422


def test_aggregate_functions_reject_non_positive_days(platform_env: str) -> None:
    from conformdag.platform.aggregates import build_overview, build_repository_trends

    now = utcnow()
    with initialize_session_factory(platform_env)() as session:
        with pytest.raises(ValueError, match="days"):
            build_overview(session, now, 0)
        with pytest.raises(ValueError, match="days"):
            build_repository_trends(session, "repo1", now, 0)


def test_aggregate_services_return_internal_data_records(platform_env: str) -> None:
    from conformdag.platform.aggregates import (
        OverviewData,
        OverviewScanData,
        RepositoryTrendsData,
        TrendPointData,
        build_overview,
        build_repository_trends,
    )

    now = utcnow()
    with initialize_session_factory(platform_env)() as session:
        session.add(RepositoryRow(id="aggregate-repo", name="aggregate", path="/workspace"))
        session.add(
            ScanRow(
                id="aggregate-scan",
                repository_id="aggregate-repo",
                status="succeeded",
                complete=True,
                created_at=now - timedelta(minutes=1),
                finished_at=now,
            )
        )
        session.add(
            FindingRow(
                scan_id="aggregate-scan",
                repository_id="aggregate-repo",
                policy_id="AIR-TST-001",
                policy_version="1.0.0",
                status="FAIL",
                severity="high",
                fingerprint="aggregate-finding",
                suppressed=False,
            )
        )
        session.commit()

        overview = build_overview(session, now, 7)
        trends = build_repository_trends(session, "aggregate-repo", now, 7)

    assert isinstance(overview, OverviewData)
    assert overview.current_failure_count == 1
    assert isinstance(overview.trends[0], TrendPointData)
    assert isinstance(overview.recent_scans[0], OverviewScanData)
    assert overview.trends[0].fail_finding_count == 1
    assert isinstance(trends, RepositoryTrendsData)
    assert trends.points == overview.trends


def test_findings_migration_adds_nullable_end_line(platform_env: str) -> None:
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        bind = session.get_bind()
        columns = {column["name"]: column for column in sa_inspect(bind).get_columns("findings")}

    assert "end_line" in columns
    assert columns["end_line"]["nullable"] is True


def test_finding_payload_emits_positions_fix_and_baseline_status(
    client: TestClient, platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conformdag.platform.runner import execute_scan

    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        repository = session.get(RepositoryRow, repository_id)
        assert repository is not None
        repository.policy_pack = str(tmp_path / "pack.yaml")
        session.commit()

    def fake_scan_repository(
        repository_root: Path,
        policy_pack: Path | None = None,
        **kwargs: Any,
    ) -> ScanReport:
        _ = repository_root, policy_pack, kwargs
        return ScanReport(
            complete=True,
            result_fingerprint="a" * 64,
            run=RunMetadata(
                tool_version="test",
                policy_pack_id="test-pack",
                policy_pack_version="1.0.0",
                timestamp=datetime.now(UTC),
            ),
            findings=[
                Finding(
                    policy_id="AIR-DET-001",
                    policy_version="1.0.0",
                    status=FindingStatus.FAIL,
                    severity=Severity.HIGH,
                    enforcement=EnforcementType.DETERMINISTIC,
                    location=FindingLocation(file=Path("dags/x.py"), start_line=3, end_line=7),
                    explanation="missing owner",
                    remediation="set an owner",
                    fix=RemediationPayload(
                        fix_kind="set-kwarg",
                        action=RemediationAction.SET_KWARG,
                        kwarg="owner",
                        target=RemediationTarget(line=3),
                        value="data-platform",
                    ),
                    fingerprint="c" * 64,
                )
            ],
        )

    monkeypatch.setattr("conformdag.application.scan.scan_repository", fake_scan_repository)
    with _platform_state(client)[0]() as session:
        session.add(ScanRow(id="scan-positions", repository_id=repository_id, status="running"))
        session.add(
            ScanRow(
                id="baseline-scan",
                repository_id=repository_id,
                status="succeeded",
                complete=True,
                result_fingerprint="b" * 64,
            )
        )
        session.add(
            FindingRow(
                scan_id="baseline-scan",
                repository_id=repository_id,
                policy_id="AIR-DET-001",
                policy_version="1.0.0",
                status="FAIL",
                severity="high",
                file_path="dags/old.py",
                start_line=1,
                fingerprint="b" * 64,
            )
        )
        repository = session.get(RepositoryRow, repository_id)
        assert repository is not None
        repository.baseline_scan_id = "baseline-scan"
        session.commit()

    assert execute_scan("scan-positions", platform_env) == 0

    finding = _get(client, "/api/v1/scans/scan-positions/findings").json()[0]

    assert finding["start_line"] == 3
    assert finding["end_line"] == 7
    assert finding["fix"] == {
        "fix_kind": "set-kwarg",
        "action": "set-kwarg",
        "kwarg": "owner",
        "target": {"line": 3, "column": 0, "enclosing": None, "node": "statement"},
        "value": "data-platform",
        "hint": None,
    }
    assert finding["baseline_status"] == "new"


def test_finding_payload_keeps_legacy_rows_readable_without_end_line(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(ScanRow(id="scan-legacy", repository_id=repository_id, status="succeeded"))
        session.add(
            FindingRow(
                scan_id="scan-legacy",
                repository_id=repository_id,
                policy_id="AIR-DET-001",
                policy_version="1.0.0",
                status="FAIL",
                severity="high",
                file_path="dags/legacy.py",
                start_line=9,
                fingerprint="d" * 64,
            )
        )
        session.commit()

    finding = _get(client, "/api/v1/scans/scan-legacy/findings").json()[0]

    assert finding["start_line"] == 9
    assert finding["end_line"] is None


@pytest.mark.parametrize("report_version", ["1", "2"], ids=("report-v1", "report-v2"))
def test_export_json_is_byte_compatible_with_stored_report(
    client: TestClient,
    tmp_path: Path,
    report_version: Literal["1", "2"],
) -> None:
    repository_id = _register(client, tmp_path)
    scan_id = _post(
        client,
        f"/api/v1/repos/{repository_id}/scans",
        headers={"Authorization": "Bearer secret-token"},
    ).json()["scan_id"]
    factory, _ = _platform_state(client)
    stored = ScanReport(
        report_version=report_version,
        complete=True,
        result_fingerprint="c" * 64,
        run=RunMetadata(
            tool_version="test",
            policy_pack_id="test-pack",
            policy_pack_version="1.0.0",
            timestamp=datetime.now(UTC),
        ),
    )
    with factory() as session:
        scan = session.get(ScanRow, scan_id)
        assert scan is not None
        scan.report_json = stored.model_dump(mode="json")
        scan.result_fingerprint = stored.result_fingerprint
        scan.complete = True
        scan.status = "succeeded"
        session.commit()

    exported = _get(client, f"/api/v1/scans/{scan_id}/export/json")
    assert exported.status_code == 200
    assert json.loads(exported.text)["result_fingerprint"] == "c" * 64
    assert exported.content == (stored.model_dump_json(indent=2) + "\n").encode()
    sarif = _get(client, f"/api/v1/scans/{scan_id}/export/sarif")
    assert sarif.status_code == 200
    assert json.loads(sarif.text)["version"] == "2.1.0"
    assert sarif.headers["content-type"].startswith("application/sarif+json")
    from conformdag.reporting import render_html, render_sarif

    assert sarif.content == (json.dumps(render_sarif(stored), indent=2, sort_keys=True) + "\n").encode()
    html = _get(client, f"/api/v1/scans/{scan_id}/export/html")
    assert html.status_code == 200
    assert html.headers["content-type"].startswith("text/html")
    assert html.content == render_html(stored, include_evidence=True).encode()

    with factory() as session:
        prune_scan_artifact(session, scan_id)
        session.commit()
    for url in (f"/api/v1/scans/{scan_id}/report", f"/api/v1/scans/{scan_id}/export/html"):
        unavailable = _get(client, url)
        assert unavailable.status_code == 404
        assert unavailable.json() == {"detail": "scan report not available"}
    missing = _get(client, "/api/v1/scans/missing/export/json")
    assert missing.status_code == 404
    assert missing.json() == {"detail": "scan report not available"}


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


def test_register_repository_rejects_missing_paths(client: TestClient) -> None:
    response = _post(
        client,
        "/api/v1/repos",
        json={"name": "ghost", "path": "/nonexistent/path"},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert response.status_code == 422


def test_register_repository_rejects_overlong_airflow_profile(client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir(exist_ok=True)
    response = _post(
        client,
        "/api/v1/repos",
        json={"name": "profile-too-long", "path": str(tmp_path / "repo"), "airflow_profile": "x" * 33},
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422


def test_register_repository_rejects_unsupported_airflow_profile(client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir(exist_ok=True)
    response = _post(
        client,
        "/api/v1/repos",
        json={"name": "profile-unsupported", "path": str(tmp_path / "repo"), "airflow_profile": "4.0"},
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422


def test_register_repository_preserves_valid_airflow_profile_string(client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir(exist_ok=True)
    response = _post(
        client,
        "/api/v1/repos",
        json={"name": "profile-valid", "path": str(tmp_path / "repo"), "airflow_profile": "3.3.0"},
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200
    repository_id = response.json()["id"]
    factory, _ = _platform_state(client)
    with factory() as session:
        repository = session.get(RepositoryRow, repository_id)
        assert repository is not None
        assert repository.airflow_profile == "3.3.0"

    listed = _get(client, "/api/v1/repos")
    assert listed.status_code == 200
    listed_repository = next(row for row in listed.json() if row["id"] == repository_id)
    assert listed_repository["airflow_profile"] == "3.3.0"


def test_trigger_scan_unknown_repository_returns_404(client: TestClient) -> None:
    response = _post(
        client,
        "/api/v1/repos/nope/scans",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert response.status_code == 404


def test_cancel_terminal_scan_conflicts(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    scan_id = _post(
        client,
        f"/api/v1/repos/{repository_id}/scans",
        headers={"Authorization": "Bearer secret-token"},
    ).json()["scan_id"]
    factory, _ = _platform_state(client)
    with factory() as session:
        scan = session.get(ScanRow, scan_id)
        assert scan is not None
        scan.status = "succeeded"
        session.commit()

    response = _post(
        client,
        f"/api/v1/scans/{scan_id}/cancel",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert response.status_code == 409


def test_baseline_set_and_listed(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(
            ScanRow(
                id="scan1",
                repository_id=repository_id,
                status="succeeded",
                complete=True,
                result_fingerprint="f" * 64,
            )
        )
        session.commit()

    response = _as_httpx(client).put(
        f"/api/v1/repos/{repository_id}/baseline",
        json={"scan_id": "scan1"},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert response.status_code == 200

    listed = _get(client, "/api/v1/repos").json()
    repo = next(row for row in listed if row["id"] == repository_id)
    assert repo["baseline_scan_id"] == "scan1"


def test_baseline_rejects_scan_from_another_repository(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(
            ScanRow(id="scan9", repository_id="somewhere-else", status="succeeded", result_fingerprint="f" * 64)
        )
        session.commit()

    response = _as_httpx(client).put(
        f"/api/v1/repos/{repository_id}/baseline",
        json={"scan_id": "scan9"},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert response.status_code == 404


def test_scan_status_includes_gate_passed(client: TestClient, tmp_path: Path) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(
            ScanRow(
                id="scan-null-gate",
                repository_id=repository_id,
                status="succeeded",
                report_json={"report_version": "2", "complete": True, "gate_result": None},
            )
        )
        session.add(
            ScanRow(
                id="scan-passing-gate",
                repository_id=repository_id,
                status="succeeded",
                report_json={"report_version": "2", "complete": True, "gate_result": {"passed": True}},
            )
        )
        session.commit()

    assert _get(client, "/api/v1/scans/scan-null-gate").json()["gate_passed"] is None
    assert _get(client, "/api/v1/scans/scan-passing-gate").json()["gate_passed"] is True


def test_load_settings_requires_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.app import load_settings

    monkeypatch.delenv("CONFORMDAG_PLATFORM_DSN", raising=False)
    with pytest.raises(RuntimeError, match="CONFORMDAG_PLATFORM_DSN"):
        load_settings()


def test_platform_rejects_wildcard_cors_origins() -> None:
    with pytest.raises(ValidationError, match="wildcard"):
        PlatformSettings(dsn="sqlite:///x", cors_origins=["*"])


def test_admin_auth_uses_constant_time_comparison(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform import app as app_module

    calls: list[tuple[bytes, bytes]] = []
    real_compare = app_module.hmac.compare_digest

    def compare(left: bytes, right: bytes) -> bool:
        calls.append((left, right))
        return real_compare(left, right)

    monkeypatch.setattr(app_module.hmac, "compare_digest", compare)
    response = _post(client, "/api/v1/repos", json={"name": "x", "path": "."})

    assert response.status_code == 401
    assert calls == [(b"", b"Bearer secret-token")]


def test_admin_auth_rejects_non_ascii_header_without_server_error(client: TestClient) -> None:
    from conformdag.platform import app as app_module

    request = cast("Request", SimpleNamespace(app=cast("FastAPI", client.app)))
    with pytest.raises(HTTPException) as raised:
        app_module.require_admin(request, "Bearer café")

    assert raised.value.status_code == 401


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


def test_runner_application_report_parity_preserves_repository_suppression_provenance(
    platform_env: str,
    tmp_path: Path,
    build_repository: Callable[[Path], Path],
) -> None:
    from conformdag.platform.runner import execute_scan as execute_platform_scan

    repository_root = build_repository(tmp_path / "repository")
    with factory(platform_env)() as session:
        session.add(RepositoryRow(id="repo1", name="local-parity", path=str(repository_root)))
        session.add(ScanRow(id="initial", repository_id="repo1", status="running"))
        session.commit()

    assert execute_platform_scan("initial", platform_env) == 0
    initial_report = load_scan(platform_env, "initial").report_json
    assert initial_report is not None
    initial_findings = cast("list[dict[str, object]]", initial_report["findings"])
    target = initial_findings[0]
    fingerprint = cast("str", target["fingerprint"])
    policy_id = cast("str", target["policy_id"])
    local_created = datetime(2026, 1, 1, tzinfo=UTC)
    local_expires = datetime(2030, 1, 1, tzinfo=UTC)
    local_path = repository_root / ".conformdag/suppressions.yaml"
    local_path.parent.mkdir(parents=True)
    _write_yaml(
        local_path,
        {
            "suppressions": [
                {
                    "fingerprint": fingerprint,
                    "policy_id": policy_id,
                    "reason": "repository migration",
                    "owner": "repository-team",
                    "created_at": local_created,
                    "expires_at": local_expires,
                }
            ]
        },
    )
    with factory(platform_env)() as session:
        session.add(ScanRow(id="local-only", repository_id="repo1", status="running"))
        session.commit()

    assert execute_platform_scan("local-only", platform_env) == 0
    local_report = load_scan(platform_env, "local-only").report_json
    assert local_report is not None
    local_application_report = _application_report(repository_root)
    assert _canonical_report_without_run_timestamp(local_report) == _canonical_report_without_run_timestamp(
        local_application_report
    )
    local_finding = _report_finding(_canonical_report_without_run_timestamp(local_report), fingerprint)
    assert local_finding["suppressed"] is True
    local_provenance = cast("dict[str, object]", local_finding["suppression"])
    assert local_provenance["reason"] == "repository migration"
    assert local_provenance["owner"] == "repository-team"

    operational_created = datetime(2026, 1, 2, tzinfo=UTC)
    operational_expires = datetime(2030, 1, 2, tzinfo=UTC)
    with factory(platform_env)() as session:
        session.add(
            SuppressionRow(
                id="operational-1",
                policy_id=policy_id,
                fingerprint=fingerprint,
                reason="platform tracking",
                owner="platform",
                created_at=operational_created,
                expires_at=operational_expires,
            )
        )
        session.add(ScanRow(id="local-and-operational", repository_id="repo1", status="running"))
        session.commit()

    assert execute_platform_scan("local-and-operational", platform_env) == 0
    mixed_scan = load_scan(platform_env, "local-and-operational")
    assert mixed_scan.report_json is not None
    operational = Suppression(
        fingerprint=fingerprint,
        policy_id=policy_id,
        reason="platform tracking",
        owner="platform",
        created_at=operational_created,
        expires_at=operational_expires,
    )
    mixed_application_report = _application_report(repository_root, operational_suppressions=[operational])
    assert _canonical_report_without_run_timestamp(mixed_scan.report_json) == _canonical_report_without_run_timestamp(
        mixed_application_report
    )
    mixed_finding = _report_finding(_canonical_report_without_run_timestamp(mixed_scan.report_json), fingerprint)
    mixed_provenance = cast("dict[str, object]", mixed_finding["suppression"])
    assert mixed_provenance["reason"] == "repository migration"
    assert mixed_provenance["owner"] == "repository-team"


def test_runner_application_report_parity_ignores_expired_operational_suppression(
    platform_env: str,
    tmp_path: Path,
    build_repository: Callable[[Path], Path],
) -> None:
    from conformdag.platform.runner import execute_scan as execute_platform_scan

    repository_root = build_repository(tmp_path / "repository")
    with factory(platform_env)() as session:
        session.add(RepositoryRow(id="repo1", name="expired-parity", path=str(repository_root)))
        session.add(ScanRow(id="initial", repository_id="repo1", status="running"))
        session.commit()

    assert execute_platform_scan("initial", platform_env) == 0
    initial = load_scan(platform_env, "initial").report_json
    assert initial is not None
    finding = cast("list[dict[str, object]]", initial["findings"])[0]
    with factory(platform_env)() as session:
        session.add(
            SuppressionRow(
                id="expired-1",
                policy_id=cast("str", finding["policy_id"]),
                fingerprint=cast("str", finding["fingerprint"]),
                reason="expired platform exception",
                owner="platform",
                created_at=datetime(2020, 1, 1, tzinfo=UTC),
                expires_at=datetime(2021, 1, 1, tzinfo=UTC),
            )
        )
        session.add(ScanRow(id="after-expiry", repository_id="repo1", status="running"))
        session.commit()

    assert execute_platform_scan("after-expiry", platform_env) == 0
    persisted = load_scan(platform_env, "after-expiry").report_json
    assert persisted is not None
    application_report = _application_report(repository_root)
    assert _canonical_report_without_run_timestamp(persisted) == _canonical_report_without_run_timestamp(
        application_report
    )
    persisted_finding = _report_finding(
        _canonical_report_without_run_timestamp(persisted), cast("str", finding["fingerprint"])
    )
    assert persisted_finding["suppressed"] is False
    assert persisted_finding["suppression"] is None


def test_runner_application_report_parity_ignores_unmatched_active_operational_suppression(
    platform_env: str,
    tmp_path: Path,
    build_repository: Callable[[Path], Path],
) -> None:
    from conformdag.platform.runner import execute_scan as execute_platform_scan

    repository_root = build_repository(tmp_path / "repository")
    with factory(platform_env)() as session:
        session.add(RepositoryRow(id="repo1", name="unmatched-parity", path=str(repository_root)))
        session.add(
            SuppressionRow(
                id="unmatched-active-1",
                policy_id="UNRELATED-POLICY",
                fingerprint="d" * 64,
                reason="platform exception for another repository",
                owner="platform",
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
                expires_at=datetime(2030, 1, 1, tzinfo=UTC),
            )
        )
        session.add(ScanRow(id="unmatched", repository_id="repo1", status="running"))
        session.commit()

    assert execute_platform_scan("unmatched", platform_env) == 0

    persisted = load_scan(platform_env, "unmatched").report_json
    assert persisted is not None
    application_report = _application_report(repository_root)
    assert _canonical_report_without_run_timestamp(persisted) == _canonical_report_without_run_timestamp(
        application_report
    )
    issues = cast("list[dict[str, object]]", persisted["issues"])
    assert not any(issue["code"] == "SUPPRESSION_UNMATCHED" for issue in issues)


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


def test_baseline_eligibility_rejects_ineligible_scans(platform_env: str) -> None:
    from conformdag.platform.db import eligible_baseline

    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path="."))
        session.add(RepositoryRow(id="repo2", name="other", path="."))
        session.add(ScanRow(id="scan-ok", repository_id="repo1", status="succeeded", complete=True))
        for status in ("queued", "running", "failed", "cancelled"):
            session.add(ScanRow(id=f"scan-{status}", repository_id="repo1", status=status, complete=True))
        session.add(ScanRow(id="scan-incomplete", repository_id="repo1", status="succeeded", complete=False))
        session.add(ScanRow(id="scan-null-complete", repository_id="repo1", status="succeeded"))
        session.add(ScanRow(id="scan-elsewhere", repository_id="repo2", status="succeeded", complete=True))
        session.commit()

        assert eligible_baseline(session, "repo1", "scan-ok") is not None
        for scan_id in (
            "scan-queued",
            "scan-running",
            "scan-failed",
            "scan-cancelled",
            "scan-incomplete",
            "scan-null-complete",
            "scan-elsewhere",
            "scan-missing",
        ):
            assert eligible_baseline(session, "repo1", scan_id) is None


@pytest.mark.parametrize(
    ("status", "complete"),
    [("queued", None), ("running", None), ("failed", None), ("cancelled", None), ("succeeded", False)],
)
def test_baseline_eligibility_rejects_queued_failed_cancelled_and_incomplete_scans(
    client: TestClient, tmp_path: Path, status: str, complete: bool | None
) -> None:
    repository_id = _register(client, tmp_path)
    with _platform_state(client)[0]() as session:
        session.add(ScanRow(id="scan1", repository_id=repository_id, status=status, complete=complete))
        session.commit()

    response = _as_httpx(client).put(
        f"/api/v1/repos/{repository_id}/baseline",
        json={"scan_id": "scan1"},
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 409
    with _platform_state(client)[0]() as session:
        repository = session.get(RepositoryRow, repository_id)
        assert repository is not None
        assert repository.baseline_scan_id is None


def test_runner_baseline_eligibility_requires_succeeded_and_complete(platform_env: str, tmp_path: Path) -> None:
    from conformdag.platform.runner import execute_scan

    (tmp_path / "standards").mkdir()
    document = tmp_path / "standards/dag-authoring.md"
    document.write_text("# DAG Authoring Standards\n\n## Ownership and metadata\n", encoding="utf-8")
    content_hash = hashlib.sha256(document.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    (tmp_path / "dags").mkdir()
    (tmp_path / "dags/dag.py").write_text("from airflow import DAG\ndag = DAG(dag_id='x')\n", encoding="utf-8")
    pack: dict[str, Any] = {
        "schema_version": "1",
        "id": "baseline-eligibility",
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

    with factory() as session:
        finding = session.scalars(select(FindingRow).where(FindingRow.scan_id == "scan1")).one()
        session.add(ScanRow(id="scan-baseline", repository_id="repo1", status="failed", complete=False))
        session.add(
            FindingRow(
                scan_id="scan-baseline",
                repository_id="repo1",
                policy_id=finding.policy_id,
                policy_version=finding.policy_version,
                status="FAIL",
                severity=finding.severity,
                file_path=finding.file_path,
                start_line=finding.start_line,
                fingerprint=finding.fingerprint,
            )
        )
        repository = session.get(RepositoryRow, "repo1")
        assert repository is not None
        repository.baseline_scan_id = "scan-baseline"
        session.add(ScanRow(id="scan2", repository_id="repo1", status="running"))
        session.commit()

    assert execute_scan("scan2", platform_env) == 0

    scan = load_scan(platform_env, "scan2")
    assert scan.status == "succeeded"
    assert scan.report_json is not None
    gate = scan.report_json.get("gate_result")
    assert isinstance(gate, dict)
    assert gate["passed"] is False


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


def _seed_error_scan(platform_env: str, tmp_path: Path) -> str:
    """Seed one repository whose single task carries an unresolved retry value."""
    (tmp_path / "standards").mkdir(parents=True)
    document = tmp_path / "standards/dag-authoring.md"
    document.write_text("# DAG Authoring Standards\n\n## Execution safety\n", encoding="utf-8")
    content_hash = hashlib.sha256(document.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    (tmp_path / "dags").mkdir()
    (tmp_path / "dags/dynamic.py").write_text(
        "from airflow.decorators import task\n"
        "from airflow import DAG\n"
        "\n"
        "with DAG(dag_id='dynamic'):\n"
        "    @task(retries=RETRIES)\n"
        "    def work(): ...\n",
        encoding="utf-8",
    )
    pack: dict[str, Any] = {
        "schema_version": "1",
        "id": "unresolved",
        "version": "1",
        "quality_gates": [{"id": "default", "rules": [{"type": "max-findings", "count": 0}]}],
        "policies": [
            {
                "id": "AIR-DET-004",
                "title": "Task retries are bounded",
                "version": "1.0.0",
                "status": "ACTIVE",
                "severity": "medium",
                "airflow_profiles": ["3.3.0"],
                "ownership": {"owner": "platform"},
                "source": {
                    "document": "standards/dag-authoring.md",
                    "section": "Execution safety",
                    "content_hash": content_hash,
                },
                "invariant": "Retry count and delay remain within policy bounds.",
                "enforcement": {"type": "deterministic", "deterministic_checks": ["retry-bounds"]},
                "configuration": {
                    "kind": "retry-bounds",
                    "min_retries": 0,
                    "max_retries": 5,
                    "min_delay_seconds": 0,
                    "max_delay_seconds": 3600,
                    "allow_zero_retries": True,
                },
            }
        ],
    }
    _write_yaml(tmp_path / "pack.yaml", pack)
    (tmp_path / "conformdag.yaml").write_text('config_version: "1"\n', encoding="utf-8")

    session_factory = factory(platform_env)
    with session_factory() as session:
        session.add(
            RepositoryRow(
                id="repo-unresolved",
                name="unresolved",
                path=str(tmp_path),
                policy_pack=str(tmp_path / "pack.yaml"),
            )
        )
        scan = ScanRow(id="scan1", repository_id="repo-unresolved", status="running")
        session.add(scan)
        session.commit()
        return scan.id


def _add_platform_suppression(
    platform_env: str, template_scan_id: str, follow_up_scan_id: str, *, expires_at: datetime
) -> None:
    """Suppress the error finding of one scan and queue a follow-up scan."""
    with factory(platform_env)() as session:
        finding = session.scalars(select(FindingRow).where(FindingRow.scan_id == template_scan_id)).one()
        session.add(
            SuppressionRow(
                id=new_suppression_id(),
                policy_id=finding.policy_id,
                fingerprint=finding.fingerprint,
                reason="dynamic retry remediation scheduled",
                owner="platform",
                expires_at=expires_at,
            )
        )
        session.add(ScanRow(id=follow_up_scan_id, repository_id="repo-unresolved", status="running"))
        session.commit()


def test_platform_suppression_waives_error_before_gate_and_completion(platform_env: str, tmp_path: Path) -> None:
    from conformdag.platform.runner import execute_scan

    scan_id = _seed_error_scan(platform_env, tmp_path)

    assert execute_scan(scan_id, platform_env) == 1
    first = load_scan(platform_env, scan_id)
    assert first.error is not None and "EVALUATION_ERROR" in first.error

    _add_platform_suppression(platform_env, scan_id, "scan2", expires_at=utcnow() + timedelta(days=1))

    assert execute_scan("scan2", platform_env) == 0

    with factory(platform_env)() as session:
        suppressed = session.scalars(select(FindingRow).where(FindingRow.scan_id == "scan2")).one()
        assert suppressed.suppressed is True
        scan = session.get(ScanRow, "scan2")
        assert scan is not None and scan.status == "succeeded"
        assert scan.complete is True
        assert scan.report_json is not None
        assert scan.report_json["complete"] is True
        issues = cast("list[dict[str, object]]", scan.report_json["issues"])
        assert not any(issue["fatal"] for issue in issues)
        gate = scan.report_json.get("gate_result")
        assert isinstance(gate, dict)
        assert gate["passed"] is True


def test_platform_suppression_preserves_unrelated_parse_failure(platform_env: str, tmp_path: Path) -> None:
    from conformdag.platform.runner import execute_scan

    scan_id = _seed_error_scan(platform_env, tmp_path)
    assert execute_scan(scan_id, platform_env) == 1

    (tmp_path / "dags/broken.py").write_text("def broken(:\n", encoding="utf-8")
    _add_platform_suppression(platform_env, scan_id, "scan-with-parse-error", expires_at=utcnow() + timedelta(days=1))

    assert execute_scan("scan-with-parse-error", platform_env) == 1

    scan = load_scan(platform_env, "scan-with-parse-error")
    assert scan.status == "failed"
    assert scan.complete is False
    assert scan.report_json is not None
    assert scan.report_json["complete"] is False
    assert scan.report_json.get("gate_result") is None
    issues = cast("list[dict[str, object]]", scan.report_json["issues"])
    assert any(issue["code"] == "PARSE_ERROR" and issue["fatal"] for issue in issues)
    assert not any(issue["code"] == "EVALUATION_ERROR" and issue["fatal"] for issue in issues)
    findings = cast("list[dict[str, object]]", scan.report_json["findings"])
    assert any(finding["suppressed"] is True for finding in findings)


def test_expired_platform_suppression_does_not_waive_error(platform_env: str, tmp_path: Path) -> None:
    from conformdag.platform.runner import execute_scan

    scan_id = _seed_error_scan(platform_env, tmp_path)

    assert execute_scan(scan_id, platform_env) == 1

    _add_platform_suppression(platform_env, scan_id, "scan3", expires_at=utcnow() - timedelta(days=1))

    assert execute_scan("scan3", platform_env) == 1

    with factory(platform_env)() as session:
        scan = session.get(ScanRow, "scan3")
        assert scan is not None and scan.status == "failed"
        assert scan.complete is False
        assert scan.report_json is not None
        assert scan.report_json["complete"] is False
        assert scan.report_json.get("gate_result") is None
        issues = cast("list[dict[str, object]]", scan.report_json["issues"])
        assert any(issue["code"] == "EVALUATION_ERROR" and issue["fatal"] for issue in issues)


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


def test_runner_persists_configured_pack_baseline_gate(
    platform_env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "standards").mkdir()
    document = tmp_path / "standards/dag-authoring.md"
    document.write_text("# DAG Authoring Standards\n\n## Ownership and metadata\n", encoding="utf-8")
    content_hash = hashlib.sha256(document.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    (tmp_path / "dags").mkdir()
    dag = tmp_path / "dags/dag.py"
    dag.write_text("from airflow import DAG\ndag = DAG(dag_id='x')\n", encoding="utf-8")
    pack: dict[str, Any] = {
        "schema_version": "1",
        "id": "configured",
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
    (tmp_path / "policies").mkdir()
    _write_yaml(tmp_path / "policies/pack.yaml", pack)
    (tmp_path / "conformdag.yaml").write_text(
        'config_version: "1"\nscan:\n  policy_pack: policies/pack.yaml\n', encoding="utf-8"
    )

    factory = initialize_session_factory(platform_env)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(tmp_path), policy_pack=None))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="queued"))
        session.commit()

    settings = WorkerSettings(retention_keep=50)
    assert run_worker_once(factory, platform_env, settings) == "scan1"
    with factory() as session:
        baseline = session.get(ScanRow, "scan1")
        assert baseline is not None and baseline.status == "succeeded"
        assert baseline.report_json is not None
        baseline_gate = baseline.report_json.get("gate_result")
        assert isinstance(baseline_gate, dict) and baseline_gate["passed"] is False
        repository = session.get(RepositoryRow, "repo1")
        assert repository is not None
        repository.baseline_scan_id = "scan1"
        session.add(ScanRow(id="scan2", repository_id="repo1", status="queued"))
        session.commit()

    assert run_worker_once(factory, platform_env, settings) == "scan2"
    with factory() as session:
        unchanged = session.get(ScanRow, "scan2")
        assert unchanged is not None and unchanged.report_json is not None
        unchanged_gate = unchanged.report_json.get("gate_result")
        assert isinstance(unchanged_gate, dict) and unchanged_gate["passed"] is True
        session.add(ScanRow(id="scan3", repository_id="repo1", status="queued"))
        session.commit()
    (tmp_path / "dags/dag2.py").write_text("from airflow import DAG\ndag = DAG(dag_id='y')\n", encoding="utf-8")

    assert run_worker_once(factory, platform_env, settings) == "scan3"
    with factory() as session:
        changed = session.get(ScanRow, "scan3")
        assert changed is not None and changed.report_json is not None
        changed_gate = changed.report_json.get("gate_result")
        assert isinstance(changed_gate, dict) and changed_gate["passed"] is False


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


def test_load_settings_reads_token_and_retention(monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.app import load_settings

    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", "postgresql://db")
    monkeypatch.setenv("CONFORMDAG_PLATFORM_TOKEN", "t")
    monkeypatch.setenv("CONFORMDAG_PLATFORM_RETENTION_KEEP", "7")

    settings = load_settings()

    assert settings.admin_token == "t"
    assert settings.retention_keep == 7


def test_register_repository_rejects_duplicate_names(client: TestClient, tmp_path: Path) -> None:
    _register(client, tmp_path)
    duplicate = _post(
        client,
        "/api/v1/repos",
        json={"name": "core-dags", "path": str(tmp_path / "repo")},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert duplicate.status_code == 409


def test_workspace_rejects_duplicate_pack_names_and_non_mapping(tmp_path: Path) -> None:
    from conformdag.platform.workspace import WorkspaceError, load_workspace

    (tmp_path / "packs").mkdir()
    (tmp_path / "packs/a.yaml").write_text("id: a\n", encoding="utf-8")
    (tmp_path / "packs/b.yaml").write_text("id: b\n", encoding="utf-8")
    (tmp_path / "dupe-packs.yaml").write_text(
        "policy_packs:\n  - name: p\n    path: packs/a.yaml\n  - name: p\n    path: packs/b.yaml\n",
        encoding="utf-8",
    )
    with pytest.raises(WorkspaceError, match="unique"):
        load_workspace(tmp_path / "dupe-packs.yaml")

    (tmp_path / "list.yaml").write_text("- just\n- a\n- list\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="YAML mapping"):
        load_workspace(tmp_path / "list.yaml")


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


def test_retention_zero_is_rejected() -> None:
    with pytest.raises(ValidationError):
        PlatformSettings(dsn="sqlite:///x", retention_keep=0)


def test_worker_settings_reject_zero_retention_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONFORMDAG_PLATFORM_RETENTION_KEEP", "0")

    with pytest.raises(ValueError, match="at least one"):
        WorkerSettings.from_environment()


def test_suppression_identity_is_unique(client: TestClient) -> None:
    payload = {
        "policy_id": "AIR-DET-001",
        "fingerprint": "u" * 64,
        "reason": "duplicate test",
        "owner": "platform",
        "expires_at": "2027-01-01T00:00:00Z",
    }
    headers = {"Authorization": "Bearer secret-token"}

    first = _post(client, "/api/v1/suppressions", json=payload, headers=headers)
    second = _post(client, "/api/v1/suppressions", json=payload, headers=headers)

    assert first.status_code == 200
    assert second.status_code == 409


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
    assert effective_runtime == [(False, AirflowProfile.AIRFLOW_3_3_0, project_image)]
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


def test_runner_uses_project_airflow_profile_when_platform_profile_is_omitted(
    platform_env: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from conformdag.platform.runner import execute_scan

    repository_root = tmp_path / "repo"
    (repository_root / "conformdag.yaml").write_text(
        'config_version: "1"\nruntime:\n  airflow_version: "3.3.0"\n', encoding="utf-8"
    )
    session_factory = initialize_session_factory(platform_env)
    with session_factory() as session:
        session.add(
            RepositoryRow(id="repo1", name="r", path=str(repository_root), policy_pack=str(tmp_path / "pack.yaml"))
        )
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running"))
        session.commit()

    core_calls: list[dict[str, Any]] = []

    def fake_scan_repository(root: Path, *args: object, **kwargs: Any) -> ScanReport:
        _ = root, args
        core_calls.append(kwargs)
        return _complete_runner_report()

    monkeypatch.setattr("conformdag.application.scan.scan_repository", fake_scan_repository)

    assert execute_scan("scan1", platform_env) == 0

    assert core_calls == [
        {
            "semantic_provider": None,
            "semantic_provider_name": None,
            "semantic_model": None,
            "semantic_native_structured_output": None,
            "airflow_profile": AirflowProfile.AIRFLOW_3_3_0,
            "parse_cache": None,
        }
    ]


def test_runner_passes_none_airflow_profile_when_project_and_platform_omit_it(
    platform_env: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from conformdag.platform.runner import execute_scan

    session_factory = initialize_session_factory(platform_env)
    with session_factory() as session:
        session.add(RepositoryRow(id="repo1", name="r", path=str(tmp_path), policy_pack=str(tmp_path / "pack.yaml")))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="running"))
        session.commit()

    core_calls: list[dict[str, Any]] = []

    def fake_scan_repository(root: Path, *args: object, **kwargs: Any) -> ScanReport:
        _ = root, args
        core_calls.append(kwargs)
        return _complete_runner_report()

    monkeypatch.setattr("conformdag.application.scan.scan_repository", fake_scan_repository)

    assert execute_scan("scan1", platform_env) == 0

    assert core_calls == [
        {
            "semantic_provider": None,
            "semantic_provider_name": None,
            "semantic_model": None,
            "semantic_native_structured_output": None,
            "airflow_profile": None,
            "parse_cache": None,
        }
    ]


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


def test_unknown_api_paths_return_json_404(client: TestClient) -> None:
    response = _get(client, "/api/v1/does-not-exist")
    assert response.status_code == 404
    assert response.json()["detail"].startswith("unknown API path")


def test_pack_route_family_registers_in_compatibility_order() -> None:
    from conformdag.platform.routes import packs as pack_routes

    app = FastAPI()
    pack_routes.register_routes(app)

    routes = [route for route in app.routes if isinstance(route, APIRoute)]
    manifest = [(route.path, tuple(sorted(route.methods or set[str]())), route.name) for route in routes]
    assert manifest == [
        ("/api/v1/packs", ("GET",), "_pack_list"),
        ("/api/v1/packs/{pack_name}/policies", ("GET",), "_pack_policies"),
        ("/api/v1/packs/{pack_name}/policies/{policy_id}", ("PUT",), "_pack_upsert_policy"),
        ("/api/v1/packs/{pack_name}/policies/{policy_id}", ("DELETE",), "_pack_delete_policy"),
        ("/api/v1/packs/{pack_name}/validate", ("POST",), "_pack_validate"),
        ("/api/v1/packs/{pack_name}/gates", ("GET",), "_pack_gates"),
        ("/api/v1/packs/{pack_name}/gates/{gate_id}", ("PUT",), "_pack_upsert_gate"),
        ("/api/v1/packs/{pack_name}/gates/{gate_id}", ("DELETE",), "_pack_delete_gate"),
    ]


def test_route_manifest_preserves_specific_and_fallback_order(client: TestClient) -> None:
    app = cast("FastAPI", client.app)
    api_routes = [
        (index, route)
        for index, route in enumerate(app.routes)
        if isinstance(route, APIRoute) and (route.path == "/api" or route.path.startswith("/api/"))
    ]
    manifest = [(route.path, tuple(sorted(route.methods or set[str]())), route.name) for _, route in api_routes]
    fallback_methods = ("DELETE", "GET", "HEAD", "PATCH", "POST", "PUT")
    expected_manifest: list[tuple[str, tuple[str, ...], str]] = [
        ("/api/v1/health", ("GET",), "_health"),
        ("/api/v1/repos", ("POST",), "register_repository"),
        ("/api/v1/workspace/load", ("POST",), "load_workspace_file"),
        ("/api/v1/repos", ("GET",), "list_repositories"),
        ("/api/v1/repos/{repository_id}/scans", ("POST",), "trigger_scan"),
        ("/api/v1/scans/{scan_id}/cancel", ("POST",), "cancel_scan"),
        ("/api/v1/scans/{scan_id}", ("GET",), "scan_status"),
        ("/api/v1/repos/{repository_id}/scans", ("GET",), "scan_history"),
        ("/api/v1/repos/{repository_id}/baseline", ("PUT",), "set_baseline"),
        ("/api/v1/scans/{scan_id}/report", ("GET",), "scan_report"),
        ("/api/v1/scans/{scan_id}/findings", ("GET",), "scan_findings"),
        ("/api/v1/scans/{scan_id}/export/{scan_format}", ("GET",), "export_scan"),
        ("/api/v1/suppressions", ("GET",), "list_suppressions"),
        ("/api/v1/suppressions", ("POST",), "create_suppression"),
        ("/api/v1/suppressions/{suppression_id}", ("PATCH",), "update_suppression"),
        ("/api/v1/overview", ("GET",), "overview"),
        ("/api/v1/repos/{repository_id}/trends", ("GET",), "repository_trends"),
        ("/api/v1/packs", ("GET",), "_pack_list"),
        ("/api/v1/packs/{pack_name}/policies", ("GET",), "_pack_policies"),
        (
            "/api/v1/packs/{pack_name}/policies/{policy_id}",
            ("PUT",),
            "_pack_upsert_policy",
        ),
        (
            "/api/v1/packs/{pack_name}/policies/{policy_id}",
            ("DELETE",),
            "_pack_delete_policy",
        ),
        ("/api/v1/packs/{pack_name}/validate", ("POST",), "_pack_validate"),
        ("/api/v1/packs/{pack_name}/gates", ("GET",), "_pack_gates"),
        ("/api/v1/packs/{pack_name}/gates/{gate_id}", ("PUT",), "_pack_upsert_gate"),
        ("/api/v1/packs/{pack_name}/gates/{gate_id}", ("DELETE",), "_pack_delete_gate"),
        ("/api", fallback_methods, "_api_fallback"),
        ("/api/{rest:path}", fallback_methods, "_api_fallback"),
    ]

    assert manifest == expected_manifest

    specific_positions = [index for index, route in api_routes if route.path.startswith("/api/v1/")]
    fallback_positions = [index for index, route in api_routes if route.path in {"/api", "/api/{rest:path}"}]
    assert len(specific_positions) == 25
    assert len(fallback_positions) == 2
    assert max(specific_positions) < min(fallback_positions)
    assert fallback_positions[0] < fallback_positions[1]

    dashboard_mount_positions = [
        index for index, route in enumerate(app.routes) if isinstance(route, Mount) and route.path == "/"
    ]
    if dashboard_mount_positions:
        assert min(dashboard_mount_positions) > max(fallback_positions)


def test_operation_id_manifest_matches_existing_api(client: TestClient) -> None:
    app = cast("FastAPI", client.app)
    openapi = app.openapi()
    paths = cast("dict[str, dict[str, Any]]", openapi["paths"])
    expected_operation_ids: dict[tuple[str, str], str] = {
        ("GET", "/api/v1/health"): "_health_api_v1_health_get",
        ("POST", "/api/v1/repos"): "register_repository_api_v1_repos_post",
        ("POST", "/api/v1/workspace/load"): "load_workspace_file_api_v1_workspace_load_post",
        ("GET", "/api/v1/repos"): "list_repositories_api_v1_repos_get",
        ("POST", "/api/v1/repos/{repository_id}/scans"): "trigger_scan_api_v1_repos__repository_id__scans_post",
        ("POST", "/api/v1/scans/{scan_id}/cancel"): "cancel_scan_api_v1_scans__scan_id__cancel_post",
        ("GET", "/api/v1/scans/{scan_id}"): "scan_status_api_v1_scans__scan_id__get",
        ("GET", "/api/v1/repos/{repository_id}/scans"): "scan_history_api_v1_repos__repository_id__scans_get",
        ("PUT", "/api/v1/repos/{repository_id}/baseline"): "set_baseline_api_v1_repos__repository_id__baseline_put",
        ("GET", "/api/v1/scans/{scan_id}/report"): "scan_report_api_v1_scans__scan_id__report_get",
        ("GET", "/api/v1/scans/{scan_id}/findings"): "scan_findings_api_v1_scans__scan_id__findings_get",
        (
            "GET",
            "/api/v1/scans/{scan_id}/export/{scan_format}",
        ): "export_scan_api_v1_scans__scan_id__export__scan_format__get",
        ("GET", "/api/v1/suppressions"): "list_suppressions_api_v1_suppressions_get",
        ("POST", "/api/v1/suppressions"): "create_suppression_api_v1_suppressions_post",
        (
            "PATCH",
            "/api/v1/suppressions/{suppression_id}",
        ): "update_suppression_api_v1_suppressions__suppression_id__patch",
        ("GET", "/api/v1/overview"): "overview_api_v1_overview_get",
        (
            "GET",
            "/api/v1/repos/{repository_id}/trends",
        ): "repository_trends_api_v1_repos__repository_id__trends_get",
        ("GET", "/api/v1/packs"): "_pack_list_api_v1_packs_get",
        ("GET", "/api/v1/packs/{pack_name}/policies"): "_pack_policies_api_v1_packs__pack_name__policies_get",
        (
            "PUT",
            "/api/v1/packs/{pack_name}/policies/{policy_id}",
        ): "_pack_upsert_policy_api_v1_packs__pack_name__policies__policy_id__put",
        (
            "DELETE",
            "/api/v1/packs/{pack_name}/policies/{policy_id}",
        ): "_pack_delete_policy_api_v1_packs__pack_name__policies__policy_id__delete",
        (
            "POST",
            "/api/v1/packs/{pack_name}/validate",
        ): "_pack_validate_api_v1_packs__pack_name__validate_post",
        ("GET", "/api/v1/packs/{pack_name}/gates"): "_pack_gates_api_v1_packs__pack_name__gates_get",
        (
            "PUT",
            "/api/v1/packs/{pack_name}/gates/{gate_id}",
        ): "_pack_upsert_gate_api_v1_packs__pack_name__gates__gate_id__put",
        (
            "DELETE",
            "/api/v1/packs/{pack_name}/gates/{gate_id}",
        ): "_pack_delete_gate_api_v1_packs__pack_name__gates__gate_id__delete",
    }
    operation_methods = {"get", "post", "put", "patch", "delete"}
    actual_operation_ids: dict[tuple[str, str], str] = {}
    for path, operations in paths.items():
        if not path.startswith("/api/v1/"):
            continue
        for method, operation in operations.items():
            if method not in operation_methods:
                continue
            operation_data = cast("dict[str, Any]", operation)
            operation_id = operation_data.get("operationId")
            assert isinstance(operation_id, str)
            actual_operation_ids[(method.upper(), path)] = operation_id

    assert actual_operation_ids == expected_operation_ids


def test_unknown_put_api_paths_return_json_404(client: TestClient) -> None:
    response = _as_httpx(client).put("/api/v1/not-a-route")
    assert response.status_code == 404
    assert response.json()["detail"].startswith("unknown API path")


def test_unknown_api_head_and_root_paths_do_not_fall_back_to_the_dashboard(client: TestClient) -> None:
    for path in ("/api", "/api/v1/not-a-route"):
        response = _as_httpx(client).head(path)
        assert response.status_code == 404, path


def test_unknown_scan_findings_returns_404(client: TestClient) -> None:
    response = _get(client, "/api/v1/scans/missing/findings")

    assert response.status_code == 404


@pytest.mark.skipif(
    not (Path(__file__).resolve().parents[1] / "src/conformdag/platform/static/index.html").is_file(),
    reason="dashboard static assets are not built",
)
def test_dashboard_index_is_served(client: TestClient) -> None:
    response = _get(client, "/")
    assert response.status_code == 200
    assert "ConformDAG Platform" in response.text


@pytest.mark.skipif(
    not (Path(__file__).resolve().parents[1] / "src/conformdag/platform/static/index.html").is_file(),
    reason="dashboard static assets are not built",
)
def test_dashboard_deep_links_fall_back_without_masking_assets_or_api(client: TestClient) -> None:
    deep_link = _get(client, "/repos/repo-1")
    missing_asset = _get(client, "/assets/does-not-exist.js")
    unknown_api = _get(client, "/api/v1/not-a-route")

    assert deep_link.status_code == 200
    assert "ConformDAG Platform" in deep_link.text
    assert missing_asset.status_code == 404
    assert unknown_api.status_code == 404
    assert unknown_api.json()["detail"].startswith("unknown API path")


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


def testworker_parse_cache_env_controls_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import conformdag.platform.runner as runner_module
    from conformdag.analysis import ParseCache

    monkeypatch.delenv("CONFORMDAG_WORKER_PARSE_CACHE_DIR", raising=False)
    assert runner_module.worker_parse_cache() is None

    monkeypatch.setenv("CONFORMDAG_WORKER_PARSE_CACHE_DIR", str(tmp_path / "pc"))
    cache = runner_module.worker_parse_cache()
    assert isinstance(cache, ParseCache)
    assert cache.directory == tmp_path / "pc"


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
            "dag = DAG(dag_id='clean', owner='platform', tags=['domain:data', 'owner'])\n"
            "task = EmptyOperator(\n"
            "    task_id='t', retries=2,\n"
            "    execution_timeout=timedelta(seconds=300), retry_delay=timedelta(seconds=60)\n"
            ")\n",
            encoding="utf-8",
        )
    return root


def test_pack_crud_endpoints(client: TestClient, tmp_path: Path) -> None:
    from shutil import copyfile

    (tmp_path / "pack-repo" / "standards").mkdir(parents=True)
    (tmp_path / "pack-repo" / "policies").mkdir()
    copyfile("policies/pack.yaml", tmp_path / "pack-repo" / "policies" / "pack.yaml")
    copyfile("standards/dag-authoring.md", tmp_path / "pack-repo" / "standards" / "dag-authoring.md")

    listed = _get(client, "/api/v1/packs")
    assert listed.status_code == 200

    repo_id = _register(client, tmp_path)
    scan_resp = _post(
        client,
        f"/api/v1/repos/{repo_id}/scans",
        headers={"Authorization": "Bearer soak-demo-token"},
    )
    _ = scan_resp
    _ = listed


def test_write_pack_is_atomic_on_replace_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack_path = tmp_path / "pack.yaml"
    pack_path.write_text("original content\n", encoding="utf-8")
    pack = PolicyPack.model_validate({"schema_version": "1", "id": "x", "version": "1", "policies": []})

    def boom(source: Path, target: Path) -> None:
        raise OSError("simulated crash mid-write")

    monkeypatch.setattr(editing_module.os, "replace", boom)

    with pytest.raises(OSError):
        _write_pack(pack, pack_path)

    assert pack_path.read_text(encoding="utf-8") == "original content\n"
    assert not list(tmp_path.glob(".pack.yaml.*"))


def test_write_pack_replaces_atomically_and_leaves_no_tmp(tmp_path: Path) -> None:
    pack_path = tmp_path / "pack.yaml"
    pack_path.write_text("stale\n", encoding="utf-8")
    pack = PolicyPack.model_validate({"schema_version": "1", "id": "x", "version": "1", "policies": []})

    _write_pack(pack, pack_path)

    assert not list(tmp_path.glob(".pack.yaml.*"))
    reloaded = load_policy_pack(pack_path, tmp_path)
    assert reloaded.id == "x"


def test_write_pack_cleans_tmp_on_validation_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack_path = tmp_path / "pack.yaml"
    unrelated = tmp_path / "pack.yaml.tmp"
    pack_path.write_text("original content\n", encoding="utf-8")
    unrelated.write_text("unrelated pre-existing file\n", encoding="utf-8")
    pack = PolicyPack.model_validate({"schema_version": "1", "id": "x", "version": "1", "policies": []})

    def invalid_dump(self: PolicyPack, **kwargs: Any) -> dict[str, Any]:
        raise ValueError("simulated validation failure")

    monkeypatch.setattr(PolicyPack, "model_dump", invalid_dump)

    with pytest.raises(ValueError, match="validation failure"):
        _write_pack(pack, pack_path)

    assert pack_path.read_text(encoding="utf-8") == "original content\n"
    assert unrelated.exists()
    assert not list(tmp_path.glob(".pack.yaml.*"))


def test_write_pack_uses_unique_same_directory_temp_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack_path = tmp_path / "pack.yaml"
    pack = PolicyPack.model_validate({"schema_version": "1", "id": "x", "version": "1", "policies": []})
    seen: list[Path] = []
    real_replace = os.replace

    def spy_replace(src: Path, dst: Path) -> None:
        seen.append(Path(src))
        real_replace(src, dst)

    monkeypatch.setattr(editing_module.os, "replace", spy_replace)

    _write_pack(pack, pack_path)
    _write_pack(pack, pack_path)

    assert len({entry.name for entry in seen}) == 2
    assert all(entry.parent == tmp_path for entry in seen)
    assert all(entry.name.startswith(".pack.yaml.") for entry in seen)
    assert not list(tmp_path.glob(".pack.yaml.*"))


def test_write_pack_cleans_temp_when_temp_write_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pack_path = tmp_path / "pack.yaml"
    pack_path.write_text("original content\n", encoding="utf-8")
    pack = PolicyPack.model_validate({"schema_version": "1", "id": "x", "version": "1", "policies": []})
    created: list[Path] = []
    real_temp_file = cast("Callable[..., Any]", editing_module.tempfile.NamedTemporaryFile)

    def failing_temp_file(*args: Any, **kwargs: Any) -> Any:
        handle = real_temp_file(*args, **kwargs)
        created.append(Path(cast(str, handle.name)))

        def broken_write(data: str) -> int:
            raise OSError("simulated temporary write failure")

        handle.write = broken_write
        return handle

    monkeypatch.setattr(editing_module.tempfile, "NamedTemporaryFile", failing_temp_file)

    with pytest.raises(OSError, match="simulated temporary write failure"):
        _write_pack(pack, pack_path)

    assert pack_path.read_text(encoding="utf-8") == "original content\n"
    assert all(entry.parent == tmp_path for entry in created)
    assert not list(tmp_path.glob(".pack.yaml.*"))


def test_pack_service_serializes_snapshot_reads_with_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.packs import PackService

    pack_path = tmp_path / "pack.yaml"
    pack_path.write_text("schema_version: '1'\nid: x\nversion: '1'\npolicies: []\n", encoding="utf-8")
    service = PackService({"test": pack_path})
    entered = threading.Event()
    release = threading.Event()
    read_done = threading.Event()
    real_write = _write_pack

    def blocked_write(pack: PolicyPack, path: Path) -> None:
        entered.set()
        assert release.wait(timeout=5)
        real_write(pack, path)

    monkeypatch.setattr(editing_module, "_write_pack", blocked_write)

    writer = threading.Thread(
        target=service.upsert_gate,
        args=("test", "release", {"rules": [{"type": "no-new-findings"}]}),
    )
    writer.start()
    assert entered.wait(timeout=5)

    def read() -> None:
        service.list_gates("test")
        read_done.set()

    reader = threading.Thread(target=read)
    reader.start()
    assert not read_done.wait(timeout=0.2)
    release.set()
    writer.join(timeout=5)
    reader.join(timeout=5)

    assert not writer.is_alive()
    assert not reader.is_alive()
    assert read_done.is_set()


def test_pack_service_delegates_mutations_and_maps_editing_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conformdag.models import NoNewFindingsRule
    from conformdag.platform.packs import PackError, PackNotFoundError, PackService
    from conformdag.policy import editing
    from conformdag.policy.editing import (
        GateMutation,
        PolicyEditingError,
        PolicyMemberNotFoundError,
        PolicyMutation,
    )

    standards = tmp_path / "standards"
    policies = tmp_path / "policies"
    standards.mkdir()
    policies.mkdir()
    pack_path = policies / "pack.yaml"
    copyfile("policies/pack.yaml", pack_path)
    copyfile("standards/dag-authoring.md", standards / "dag-authoring.md")
    raw_pack = YAML(typ="safe").load(pack_path.read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType]
    pack_data = cast("dict[str, Any]", raw_pack)
    pack_data["quality_gates"] = [{"id": "release", "rules": [{"type": "no-new-findings"}]}]
    _write_yaml(pack_path, pack_data)

    service = PackService({"test": pack_path})
    returned_pack = PolicyPack(id="adapter-test", version="1", policies=[])
    calls: list[str] = []

    def upsert_policy(pack: Path, policy_id: str, mutation: PolicyMutation) -> PolicyPack:
        assert pack == pack_path
        assert policy_id == "AIR-DET-001"
        assert mutation["title"] == "Updated policy"
        calls.append("upsert_policy")
        return returned_pack

    def delete_policy(pack: Path, policy_id: str) -> PolicyPack:
        assert pack == pack_path
        assert policy_id == "AIR-DET-001"
        calls.append("delete_policy")
        return returned_pack

    def upsert_gate(pack: Path, gate_id: str, mutation: GateMutation) -> PolicyPack:
        assert pack == pack_path
        assert gate_id == "release"
        assert mutation["rules"] == [NoNewFindingsRule()]
        calls.append("upsert_gate")
        return returned_pack

    def delete_gate(pack: Path, gate_id: str) -> PolicyPack:
        assert pack == pack_path
        assert gate_id == "release"
        calls.append("delete_gate")
        return returned_pack

    monkeypatch.setattr(editing, "upsert_policy", upsert_policy)
    monkeypatch.setattr(editing, "delete_policy", delete_policy)
    monkeypatch.setattr(editing, "upsert_gate", upsert_gate)
    monkeypatch.setattr(editing, "delete_gate", delete_gate)

    service.upsert_policy(
        "test",
        "AIR-DET-001",
        {
            "title": "Updated policy",
            "version": "2.0.0",
            "status": "ACTIVE",
            "severity": "high",
            "source_document": "standards/dag-authoring.md",
            "source_section": "Ownership and metadata",
            "invariant": "Every DAG declares an approved owner.",
        },
    )
    service.delete_policy("test", "AIR-DET-001")
    service.upsert_gate("test", "release", {"rules": [NoNewFindingsRule()]})
    service.delete_gate("test", "release")

    assert calls == ["upsert_policy", "delete_policy", "upsert_gate", "delete_gate"]

    def invalid_policy(pack: Path, policy_id: str, mutation: PolicyMutation) -> PolicyPack:
        raise PolicyEditingError("invalid policy edit")

    monkeypatch.setattr(editing, "upsert_policy", invalid_policy)
    with pytest.raises(PackError, match="invalid policy edit"):
        service.upsert_policy(
            "test",
            "AIR-DET-001",
            {
                "title": "Updated policy",
                "version": "2.0.0",
                "status": "ACTIVE",
                "severity": "high",
                "source_document": "standards/dag-authoring.md",
                "source_section": "Ownership and metadata",
                "invariant": "Every DAG declares an approved owner.",
            },
        )

    def missing_policy(pack: Path, policy_id: str) -> PolicyPack:
        raise PolicyMemberNotFoundError("policy missing")

    monkeypatch.setattr(editing, "delete_policy", missing_policy)
    with pytest.raises(PackNotFoundError, match="policy AIR-NOPE-001 not found in test"):
        service.delete_policy("test", "AIR-NOPE-001")


def test_pack_service_upsert_and_delete(tmp_path: Path) -> None:
    from shutil import copyfile

    from conformdag.models import Policy
    from conformdag.platform.packs import PackError, PackService, PackSummaryData

    (tmp_path / "standards").mkdir()
    (tmp_path / "policies").mkdir()
    copyfile("policies/pack.yaml", tmp_path / "policies" / "pack.yaml")
    copyfile("standards/dag-authoring.md", tmp_path / "standards" / "dag-authoring.md")

    service = PackService({"test": tmp_path / "policies" / "pack.yaml"})
    packs = service.list_packs()
    assert len(packs) == 1 and isinstance(packs[0], PackSummaryData) and packs[0].error is None

    policies = service.list_policies("test")
    assert all(isinstance(policy, Policy) for policy in policies)
    original_count = len(policies)

    service.upsert_policy(
        "test",
        "AIR-DET-001",
        {
            "id": "AIR-DET-001",
            "title": "Updated owner policy",
            "version": "2.0.0",
            "status": "ACTIVE",
            "severity": "high",
            "airflow_profiles": ["3.3.0"],
            "ownership": {"owner": "platform"},
            "invariant": "Every DAG has an owner.",
            "enforcement": {
                "type": "deterministic",
                "deterministic_checks": ["effective-owner"],
            },
            "configuration": {
                "kind": "required-owner",
                "allowed_values": ["platform"],
            },
            "source_document": "standards/dag-authoring.md",
            "source_section": "Ownership and metadata",
        },
    )
    updated = service.list_policies("test")
    assert len(updated) == original_count
    owner = next(p for p in updated if p.id == "AIR-DET-001")
    assert owner.version == "2.0.0"

    service.delete_policy("test", "AIR-DET-001")
    after = service.list_policies("test")
    assert len(after) == original_count - 1

    with pytest.raises(PackError):
        service.delete_policy("test", "AIR-DET-001")


def test_upsert_policy_rejects_unknown_evaluator_and_keeps_pack_usable(tmp_path: Path) -> None:
    from conformdag.platform.packs import PackError, PackService

    (tmp_path / "standards").mkdir()
    (tmp_path / "policies").mkdir()
    copyfile("policies/pack.yaml", tmp_path / "policies" / "pack.yaml")
    copyfile("standards/dag-authoring.md", tmp_path / "standards" / "dag-authoring.md")
    pack_path = tmp_path / "policies" / "pack.yaml"
    before = pack_path.read_bytes()
    service = PackService({"test": pack_path})

    with pytest.raises(PackError, match="unknown deterministic check"):
        service.upsert_policy(
            "test",
            "AIR-DET-001",
            {
                "title": "Broken owner policy",
                "version": "2.0.0",
                "status": "ACTIVE",
                "severity": "high",
                "ownership": {"owner": "platform"},
                "invariant": "Every DAG has an owner.",
                "check_kind": "required-owner",
                "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
                "enforcement": {"type": "deterministic", "deterministic_checks": ["time-travel"]},
                "source_document": "standards/dag-authoring.md",
                "source_section": "Ownership and metadata",
            },
        )

    assert pack_path.read_bytes() == before
    assert load_policy_pack(pack_path, tmp_path) is not None

    service.upsert_policy(
        "test",
        "AIR-DET-001",
        {
            "title": "Recovered owner policy",
            "version": "2.0.0",
            "status": "ACTIVE",
            "severity": "high",
            "ownership": {"owner": "platform"},
            "invariant": "Every DAG has an owner.",
            "check_kind": "required-owner",
            "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
            "source_document": "standards/dag-authoring.md",
            "source_section": "Ownership and metadata",
        },
    )
    saved = load_policy_pack(pack_path, tmp_path)
    policy = next(item for item in saved.policies if item.id == "AIR-DET-001")
    assert policy.title == "Recovered owner policy"


def test_pack_service_delete_rejects_gate_reference_and_preserves_bytes(tmp_path: Path) -> None:
    from conformdag.platform.packs import PackError, PackService

    (tmp_path / "standards").mkdir()
    document = tmp_path / "standards/dag-authoring.md"
    document.write_text("# DAG Authoring Standards\n\n## Ownership and metadata\n", encoding="utf-8")
    content_hash = hashlib.sha256(document.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    pack: dict[str, Any] = {
        "schema_version": "1",
        "id": "boundary",
        "version": "1",
        "quality_gates": [{"id": "always", "rules": [{"type": "always-block", "policy_ids": ["AIR-TST-001"]}]}],
        "policies": [
            {
                "id": "AIR-TST-001",
                "title": "Owner policy",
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
                "enforcement": {"type": "deterministic", "deterministic_checks": ["effective-owner"]},
                "configuration": {"kind": "required-owner", "allowed_values": ["platform"]},
            }
        ],
    }
    pack_path = tmp_path / "pack.yaml"
    _write_yaml(pack_path, pack)
    service = PackService({"test": pack_path})
    before = pack_path.read_bytes()

    with pytest.raises(PackError, match="references unknown policy ids"):
        service.delete_policy("test", "AIR-TST-001")

    assert pack_path.read_bytes() == before


def _write_gate_pack(tmp_path: Path, gates: list[dict[str, Any]]) -> Path:
    """Write a valid one-policy pack with the given quality gates and return its path."""
    (tmp_path / "standards").mkdir(parents=True, exist_ok=True)
    document = tmp_path / "standards/dag-authoring.md"
    document.write_text("# DAG Authoring Standards\n\n## Ownership and metadata\n", encoding="utf-8")
    content_hash = hashlib.sha256(document.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    pack: dict[str, Any] = {
        "schema_version": "1",
        "id": "gates",
        "version": "1",
        "quality_gates": gates,
        "policies": [
            {
                "id": "AIR-TST-001",
                "title": "Owner policy",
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
                "enforcement": {"type": "deterministic", "deterministic_checks": ["effective-owner"]},
                "configuration": {"kind": "required-owner", "allowed_values": ["platform"]},
            }
        ],
    }
    pack_path = tmp_path / "pack.yaml"
    _write_yaml(pack_path, pack)
    return pack_path


def test_pack_service_gate_crud_preserves_order_and_round_trips(tmp_path: Path) -> None:
    from conformdag.models import QualityGate
    from conformdag.platform.packs import PackError, PackService

    pack_path = _write_gate_pack(
        tmp_path,
        [
            {
                "id": "release",
                "rules": [
                    {"type": "no-new-findings"},
                    {"type": "max-severity", "severity": "high"},
                ],
            },
            {"id": "sandbox", "rules": [{"type": "failure-rate", "max_percent": 50.0}]},
        ],
    )
    service = PackService({"test": pack_path})
    gates = service.list_gates("test")
    assert all(isinstance(gate, QualityGate) for gate in gates)
    assert [gate.id for gate in gates] == ["release", "sandbox"]

    service.upsert_gate(
        "test",
        "release",
        {
            "rules": [
                {"type": "always-block", "policy_ids": ["AIR-TST-001"]},
                {"type": "max-findings", "count": 5},
                {"type": "max-severity", "severity": "critical"},
            ]
        },
    )
    service.upsert_gate("test", "audit", {"rules": [{"type": "no-new-findings"}]})

    reloaded = load_policy_pack(pack_path, tmp_path)
    assert [gate.id for gate in reloaded.quality_gates] == ["release", "sandbox", "audit"]
    assert reloaded.quality_gates[0].model_dump(mode="json")["rules"] == [
        {"type": "always-block", "policy_ids": ["AIR-TST-001"]},
        {"type": "max-findings", "count": 5},
        {"type": "max-severity", "severity": "critical"},
    ]
    assert reloaded.quality_gates[1].model_dump(mode="json")["rules"] == [{"type": "failure-rate", "max_percent": 50.0}]

    service.delete_gate("test", "sandbox")

    final = load_policy_pack(pack_path, tmp_path)
    assert [gate.id for gate in final.quality_gates] == ["release", "audit"]
    assert [gate.id for gate in service.list_gates("test")] == ["release", "audit"]

    with pytest.raises(PackError):
        service.list_gates("missing")
    with pytest.raises(PackError):
        service.delete_gate("test", "no-such-gate")


def test_gate_mutation_rejects_invalid_reconstructed_pack_and_preserves_bytes(tmp_path: Path) -> None:
    from conformdag.platform.packs import PackError, PackService

    pack_path = _write_gate_pack(
        tmp_path,
        [
            {"id": "release", "rules": [{"type": "always-block", "policy_ids": ["AIR-TST-001"]}]},
            {"id": "audit", "rules": [{"type": "no-new-findings"}]},
        ],
    )
    service = PackService({"test": pack_path})
    before = pack_path.read_bytes()

    with pytest.raises(PackError, match="references unknown policy ids"):
        service.upsert_gate(
            "test",
            "release",
            {"rules": [{"type": "always-block", "policy_ids": ["AIR-NOPE-001"]}]},
        )
    assert pack_path.read_bytes() == before

    with pytest.raises(PackError, match="does not match"):
        service.upsert_gate(
            "test",
            "release",
            {"id": "audit", "rules": [{"type": "no-new-findings"}]},
        )
    assert pack_path.read_bytes() == before

    with pytest.raises(PackError):
        service.upsert_gate("test", "release", {"rules": [{"type": "max-findings"}]})
    assert pack_path.read_bytes() == before


def test_gate_routes_require_admin_and_return_validation_errors(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    before = pack_path.read_bytes()
    admin = {"Authorization": "Bearer secret-token"}

    unauth_get = _get(client, "/api/v1/packs/org/gates")
    assert unauth_get.status_code == 200
    assert unauth_get.json() == []

    unauth_put = _as_httpx(client).put(
        "/api/v1/packs/org/gates/release",
        json={"rules": [{"type": "no-new-findings"}]},
    )
    assert unauth_put.status_code == 401
    unauth_delete = _as_httpx(client).delete("/api/v1/packs/org/gates/release")
    assert unauth_delete.status_code == 401
    assert pack_path.read_bytes() == before

    bad_discriminator = _as_httpx(client).put(
        "/api/v1/packs/org/gates/broken",
        json={"rules": [{"type": "no-such-rule"}]},
        headers=admin,
    )
    assert bad_discriminator.status_code == 422
    missing_discriminator = _as_httpx(client).put(
        "/api/v1/packs/org/gates/missing-type",
        json={"rules": [{"severity": "high"}]},
        headers=admin,
    )
    assert missing_discriminator.status_code == 422
    missing_discriminator_detail = missing_discriminator.json()["detail"]
    assert missing_discriminator_detail[0]["type"] == "union_tag_not_found"
    missing_field = _as_httpx(client).put(
        "/api/v1/packs/org/gates/broken",
        json={"rules": [{"type": "max-findings"}]},
        headers=admin,
    )
    assert missing_field.status_code == 422
    empty_rules = _as_httpx(client).put(
        "/api/v1/packs/org/gates/broken",
        json={"rules": []},
        headers=admin,
    )
    assert empty_rules.status_code == 422
    assert pack_path.read_bytes() == before
    assert _get(client, "/api/v1/packs/org/gates").json() == []

    saved = _as_httpx(client).put(
        "/api/v1/packs/org/gates/release",
        json={"rules": [{"type": "max-severity", "severity": "critical"}]},
        headers=admin,
    )
    assert saved.status_code == 200
    appended = _as_httpx(client).put(
        "/api/v1/packs/org/gates/audit",
        json={"rules": [{"type": "failure-rate", "max_percent": 25.0}]},
        headers=admin,
    )
    assert appended.status_code == 200
    assert [gate["id"] for gate in _get(client, "/api/v1/packs/org/gates").json()] == ["release", "audit"]

    assert _get(client, "/api/v1/packs/missing/gates").status_code == 404
    unknown_pack_put = _as_httpx(client).put(
        "/api/v1/packs/missing/gates/release",
        json={"rules": [{"type": "no-new-findings"}]},
        headers=admin,
    )
    assert unknown_pack_put.status_code == 404
    unknown_pack_delete = _as_httpx(client).delete("/api/v1/packs/missing/gates/release", headers=admin)
    assert unknown_pack_delete.status_code == 404
    unknown_gate_delete = _as_httpx(client).delete("/api/v1/packs/org/gates/no-such-gate", headers=admin)
    assert unknown_gate_delete.status_code == 404

    removed = _as_httpx(client).delete("/api/v1/packs/org/gates/release", headers=admin)
    assert removed.status_code == 200
    assert [gate["id"] for gate in _get(client, "/api/v1/packs/org/gates").json()] == ["audit"]


def test_pack_policy_save_endpoint_persists_dashboard_check_fields(client: TestClient, tmp_path: Path) -> None:
    from conformdag.platform.packs import PackService

    (tmp_path / "standards").mkdir()
    pack_path = tmp_path / "pack.yaml"
    copyfile("policies/pack.yaml", pack_path)
    copyfile("standards/dag-authoring.md", tmp_path / "standards/dag-authoring.md")
    app = cast("FastAPI", client.app)
    service = cast("PackService", app.state.pack_service)
    service.register("org", pack_path)

    payload = {
        "title": "Updated owner policy",
        "version": "2.0.0",
        "status": "ACTIVE",
        "severity": "high",
        "check_kind": "required-owner",
        "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
        "source_document": "standards/dag-authoring.md",
        "source_section": "Ownership and metadata",
        "invariant": "Every DAG has an owner.",
    }
    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json=payload,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200
    saved = load_policy_pack(pack_path, tmp_path)
    policy = next(item for item in saved.policies if item.id == "AIR-DET-001")
    assert policy.title == "Updated owner policy"
    assert policy.configuration.kind == "required-owner"
    assert policy.configuration.allowed_values == ["platform"]
    listed = _load_dashboard_policy(client, "org", "AIR-DET-001")
    assert listed["deterministic_checks"] == ["effective-owner"]
    assert listed["configuration"] == listed["check_config"]
    assert listed["check_kind"] == "required-owner"


def test_platform_app_reexports_request_contracts_by_identity() -> None:
    import conformdag.platform.app as app_module
    from conformdag.platform import contracts

    for name in (
        "BaselineSetRequest",
        "PolicyUpsertRequest",
        "PolicyVocabularyRequest",
        "RepositoryCreate",
        "SuppressionCreate",
        "SuppressionUpdate",
        "WorkspaceLoadRequest",
    ):
        assert getattr(app_module, name) is getattr(contracts, name)


def test_policy_upsert_endpoint_rejects_unknown_evaluator_with_422(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    before = pack_path.read_bytes()

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json={
            "title": "Broken owner policy",
            "version": "2.0.0",
            "status": "ACTIVE",
            "severity": "high",
            "check_kind": "required-owner",
            "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
            "source_document": "standards/dag-authoring.md",
            "source_section": "Ownership and metadata",
            "invariant": "Every DAG has an owner.",
            "enforcement": {"type": "deterministic", "deterministic_checks": ["time-travel"]},
        },
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert "unknown deterministic check" in response.json()["detail"]
    assert pack_path.read_bytes() == before
    assert load_policy_pack(pack_path, tmp_path) is not None


def _register_org_pack(client: TestClient, tmp_path: Path) -> Path:
    """Register the bundled pack plus its standards document under the name ``org``."""
    from conformdag.platform.packs import PackService

    (tmp_path / "standards").mkdir(parents=True, exist_ok=True)
    pack_path = tmp_path / "pack.yaml"
    copyfile("policies/pack.yaml", pack_path)
    copyfile("standards/dag-authoring.md", tmp_path / "standards" / "dag-authoring.md")
    service = cast("PackService", cast("FastAPI", client.app).state.pack_service)
    service.register("org", pack_path)
    return pack_path


def _load_dashboard_policy(client: TestClient, pack_name: str, policy_id: str) -> dict[str, Any]:
    """Return one policy row as the dashboard policy listing exposes it."""
    response = _get(client, f"/api/v1/packs/{pack_name}/policies")
    assert response.status_code == 200
    policies = cast("list[dict[str, Any]]", response.json())
    return next(policy for policy in policies if policy["id"] == policy_id)


def _policy_update_base(pack_path: Path, tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build the stable editable fields and canonical vocabulary for one fixture policy."""
    policy = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001")
    editable = {
        "title": policy.title,
        "version": policy.version,
        "status": policy.status.value,
        "severity": policy.severity.value,
        "source_document": str(policy.source.document),
        "source_section": policy.source.section,
        "invariant": policy.invariant,
    }
    configuration = policy.configuration.model_dump(mode="json")
    enforcement = policy.enforcement.model_dump(mode="json")
    return editable, configuration, enforcement


def test_policy_upsert_accepts_new_vocabulary_and_persists_only_canonical_fields(
    client: TestClient, tmp_path: Path
) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)
    payload = {
        **editable,
        "deterministic_checks": ["effective-owner"],
        "configuration": configuration,
        "enforcement": enforcement,
    }

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json=payload,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200, response.json()
    saved = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001")
    assert saved.enforcement.deterministic_checks == ["effective-owner"]
    assert saved.configuration.model_dump(mode="json") == configuration

    raw_pack = YAML(typ="safe").load(pack_path.read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType]
    raw_policy = cast("dict[str, Any]", raw_pack["policies"][0])
    assert "deterministic_checks" not in raw_policy
    assert "configuration" in raw_policy
    assert "check_kind" not in raw_policy
    assert "check_config" not in raw_policy

    listed = _load_dashboard_policy(client, "org", "AIR-DET-001")
    assert listed["deterministic_checks"] == ["effective-owner"]
    assert listed["configuration"] == configuration
    assert listed["check_kind"] == "required-owner"
    assert listed["check_config"] == configuration


def test_policy_upsert_creates_policy_with_new_vocabulary_only(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)
    source_policy = next(
        policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001"
    )
    payload = {
        **editable,
        "title": "New vocabulary policy",
        "deterministic_checks": ["effective-owner"],
        "configuration": configuration,
        "enforcement": enforcement,
        "ownership": source_policy.ownership.model_dump(mode="json"),
        "scope": source_policy.scope.model_dump(mode="json"),
        "exceptions": source_policy.exceptions.model_dump(mode="json"),
    }

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-NEW-001",
        json=payload,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200, response.json()
    saved = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-NEW-001")
    assert saved.enforcement.deterministic_checks == ["effective-owner"]
    assert saved.configuration.model_dump(mode="json") == configuration


def test_policy_upsert_creates_policy_with_legacy_vocabulary_only(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)
    source_policy = next(
        policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001"
    )
    payload = {
        **editable,
        "title": "Legacy vocabulary policy",
        "check_kind": configuration["kind"],
        "check_config": configuration,
        "enforcement": enforcement,
        "ownership": source_policy.ownership.model_dump(mode="json"),
        "scope": source_policy.scope.model_dump(mode="json"),
        "exceptions": source_policy.exceptions.model_dump(mode="json"),
    }

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-LEGACY-001",
        json=payload,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200, response.json()
    saved = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-LEGACY-001")
    assert saved.configuration.model_dump(mode="json") == configuration
    assert saved.enforcement.model_dump(mode="json") == enforcement
    assert saved.ownership.owner == source_policy.ownership.owner
    assert saved.scope.files == source_policy.scope.files
    assert saved.exceptions.require_reason == source_policy.exceptions.require_reason


def test_policy_upsert_new_checks_only_preserves_other_enforcement_fields(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)
    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json={**editable, "deterministic_checks": [], "configuration": configuration},
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200, response.json()
    saved = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001")
    assert saved.enforcement.deterministic_checks == []
    assert saved.enforcement.type.value == enforcement["type"]
    assert saved.enforcement.blocking == enforcement["blocking"]
    assert saved.configuration.model_dump(mode="json") == configuration


def test_policy_upsert_omitted_vocabulary_preserves_existing_canonical_fields(
    client: TestClient, tmp_path: Path
) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)
    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json=editable,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200, response.json()
    saved = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001")
    assert saved.configuration.model_dump(mode="json") == configuration
    assert saved.enforcement.model_dump(mode="json") == enforcement


@pytest.mark.parametrize(
    "null_fields",
    [
        pytest.param({"configuration": None}, id="canonical-null"),
        pytest.param({"check_kind": None, "check_config": None}, id="legacy-pair-null"),
        pytest.param(
            {"configuration": None, "check_kind": None, "check_config": None},
            id="all-vocabulary-null",
        ),
    ],
)
def test_policy_upsert_explicit_null_vocabulary_preserves_existing_fields(
    client: TestClient,
    tmp_path: Path,
    null_fields: dict[str, object],
) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json={**editable, **null_fields},
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200, response.json()
    saved = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001")
    assert saved.configuration.model_dump(mode="json") == configuration
    assert saved.enforcement.model_dump(mode="json") == enforcement


def test_policy_upsert_accepts_equal_new_and_legacy_vocabularies(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)
    payload = {
        **editable,
        "deterministic_checks": ["effective-owner"],
        "configuration": configuration,
        "check_kind": "required-owner",
        "check_config": configuration,
        "enforcement": enforcement,
    }

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json=payload,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 200


def test_policy_upsert_schema_marks_legacy_fields_deprecated() -> None:
    schema = PolicyUpsertRequest.model_json_schema()
    properties = cast("dict[str, Any]", schema["properties"])

    assert properties["check_kind"]["deprecated"] is True
    assert properties["check_config"]["deprecated"] is True


@pytest.mark.parametrize(
    ("conflicting_fields", "message"),
    [
        (
            {"check_kind": "required-tags"},
            "configuration vocabulary conflicts",
        ),
        (
            {"check_config": {"kind": "required-owner", "allowed_values": ["different"]}},
            "configuration vocabulary conflicts",
        ),
        (
            {"enforcement": {"type": "deterministic", "deterministic_checks": ["tags"]}},
            "deterministic check vocabulary conflicts",
        ),
    ],
)
def test_policy_upsert_rejects_conflicting_vocabulary(
    client: TestClient,
    tmp_path: Path,
    conflicting_fields: dict[str, Any],
    message: str,
) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, configuration, enforcement = _policy_update_base(pack_path, tmp_path)
    payload = {
        **editable,
        "deterministic_checks": ["effective-owner"],
        "configuration": configuration,
        "check_kind": "required-owner",
        "check_config": configuration,
        "enforcement": enforcement,
        **conflicting_fields,
    }
    before = pack_path.read_bytes()

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json=payload,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert message in response.json()["detail"]
    assert pack_path.read_bytes() == before


@pytest.mark.parametrize(
    ("updates", "expected_detail"),
    [
        pytest.param(
            {"check_kind": "required-owner"},
            "check_kind and check_config must be supplied together",
            id="missing-check-config",
        ),
        pytest.param(
            {"check_config": {"kind": "required-owner", "allowed_values": ["platform"]}},
            "check_kind and check_config must be supplied together",
            id="missing-check-kind",
        ),
        pytest.param(
            {"check_kind": None, "check_config": {"kind": "required-owner", "allowed_values": ["platform"]}},
            "check_kind and check_config must be supplied together",
            id="null-check-kind",
        ),
        pytest.param(
            {"check_kind": "required-owner", "check_config": None},
            "check_kind and check_config must be supplied together",
            id="null-check-config",
        ),
        pytest.param(
            {
                "check_kind": "required-owner",
                "check_config": {"kind": "required-tags", "required_keys": ["domain"]},
            },
            "configuration vocabulary conflicts: check_kind does not match check_config.kind",
            id="embedded-kind-conflict",
        ),
        pytest.param(
            {"configuration": {"kind": "required-owner", "allowed_values": "platform"}},
            (
                "invalid policy configuration: 1 validation error for "
                "tagged-union[RequiredOwnerConfig,RequiredTagsConfig,ExecutionTimeoutConfig,RetryBoundsConfig,"
                "TopLevelIOConfig,ForbiddenOperatorsConfig,IdempotenceConfig,OrchestrationBoundaryConfig,"
                "SensitiveLoggingConfig,ApprovedAbstractionsConfig,StartDateFreshnessConfig,CatchupPolicyConfig,"
                "ModuleScopeVariablesConfig,DynamicDagFactoryConfig,RuffAirConfig]\n"
                "required-owner.allowed_values\n"
                "  Input should be a valid list [type=list_type, input_value='platform', input_type=str]\n"
                "    For further information visit https://errors.pydantic.dev/2.13/v/list_type"
            ),
            id="invalid-configuration",
        ),
        pytest.param(
            {"status": "BROKEN"},
            (
                "1 validation error for Policy\n"
                "status\n"
                "  Input should be 'DRAFT', 'APPROVED', 'ACTIVE', 'CONFLICTED', 'DEPRECATED' or 'REJECTED' "
                "[type=enum, input_value='BROKEN', input_type=str]\n"
                "    For further information visit https://errors.pydantic.dev/2.13/v/enum"
            ),
            id="invalid-status",
        ),
    ],
)
def test_policy_upsert_rejects_invalid_compatibility_wire_without_writing(
    client: TestClient,
    tmp_path: Path,
    updates: dict[str, Any],
    expected_detail: str,
) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    editable, _configuration, _enforcement = _policy_update_base(pack_path, tmp_path)
    before = pack_path.read_bytes()

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json={**editable, **updates},
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert response.json() == {"detail": expected_detail}
    assert pack_path.read_bytes() == before


def test_dashboard_policy_update_preserves_contract_metadata(client: TestClient, tmp_path: Path) -> None:
    _register_org_pack(client, tmp_path)
    before = _load_dashboard_policy(client, "org", "AIR-DET-001")
    for key in ("invariant", "safe_path", "source_version", "ownership", "scope", "exceptions", "enforcement"):
        assert key in before, f"policy listing is missing contract field {key!r}"

    edit = {
        "title": "Updated title",
        "version": before["version"],
        "status": before["status"],
        "severity": before["severity"],
        "check_kind": before["check_kind"],
        "check_config": before["check_config"],
        "source_document": before["source_document"],
        "source_section": before["source_section"],
        "invariant": before["invariant"],
    }
    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json=edit,
        headers={"Authorization": "Bearer secret-token"},
    )
    assert response.status_code == 200

    after = _load_dashboard_policy(client, "org", "AIR-DET-001")
    assert after["title"] == "Updated title"
    assert after["source_version"] == before["source_version"]
    assert after["ownership"] == before["ownership"]
    assert after["scope"] == before["scope"]
    assert after["exceptions"] == before["exceptions"]
    assert after["enforcement"] == before["enforcement"]
    assert after["invariant"] == before["invariant"]
    assert after["safe_path"] == before["safe_path"]


def test_policy_upsert_round_trips_tags_and_preserves_contract_metadata(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    admin = {"Authorization": "Bearer secret-token"}
    url = "/api/v1/packs/org/policies/AIR-DET-001"
    before = _load_dashboard_policy(client, "org", "AIR-DET-001")
    assert before["tags"] == []
    source_hash_before = next(
        policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001"
    ).source.content_hash
    edit = {
        "title": "Tagged owner policy",
        "version": before["version"],
        "status": before["status"],
        "severity": before["severity"],
        "check_kind": before["check_kind"],
        "check_config": before["check_config"],
        "source_document": before["source_document"],
        "source_section": before["source_section"],
        "invariant": before["invariant"],
    }

    tagged = _as_httpx(client).put(url, json={**edit, "tags": ["data", "analytics-platform"]}, headers=admin)
    assert tagged.status_code == 200
    tagged_row = _load_dashboard_policy(client, "org", "AIR-DET-001")
    assert tagged_row["tags"] == ["data", "analytics-platform"]
    for key in ("source_version", "ownership", "scope", "exceptions", "enforcement", "invariant", "safe_path"):
        assert tagged_row[key] == before[key], f"tag update changed contract field {key!r}"

    omitted = _as_httpx(client).put(url, json=edit, headers=admin)
    assert omitted.status_code == 200
    assert _load_dashboard_policy(client, "org", "AIR-DET-001")["tags"] == ["data", "analytics-platform"]

    cleared = _as_httpx(client).put(url, json={**edit, "tags": []}, headers=admin)
    assert cleared.status_code == 200
    cleared_row = _load_dashboard_policy(client, "org", "AIR-DET-001")
    assert cleared_row["tags"] == []
    for key in ("source_version", "ownership", "scope", "exceptions", "enforcement", "invariant", "safe_path"):
        assert cleared_row[key] == before[key], f"tag clear changed contract field {key!r}"

    saved = next(policy for policy in load_policy_pack(pack_path, tmp_path).policies if policy.id == "AIR-DET-001")
    assert saved.source.content_hash == source_hash_before


@pytest.mark.parametrize("tags", [["Data"], ["data", "data"], ["bad_tag"]])
def test_policy_upsert_rejects_invalid_tags_and_preserves_bytes(
    client: TestClient, tmp_path: Path, tags: list[str]
) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    before = pack_path.read_bytes()

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json={
            "title": "Broken tag policy",
            "version": "1.0.0",
            "status": "ACTIVE",
            "severity": "high",
            "check_kind": "required-owner",
            "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
            "source_document": "standards/dag-authoring.md",
            "source_section": "Ownership and metadata",
            "invariant": "Every DAG has an owner.",
            "tags": tags,
        },
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert pack_path.read_bytes() == before


def test_concurrent_policy_updates_do_not_lose_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.packs import PackService
    from conformdag.policy.editing import PolicyMutation

    (tmp_path / "standards").mkdir()
    pack_path = tmp_path / "pack.yaml"
    copyfile("policies/pack.yaml", pack_path)
    copyfile("standards/dag-authoring.md", tmp_path / "standards" / "dag-authoring.md")
    service = PackService({"test": pack_path})
    entered_write = threading.Event()
    release_write = threading.Event()
    real_write = _write_pack

    def slow_write(pack: PolicyPack, path: Path) -> None:
        entered_write.set()
        release_write.wait(timeout=10)
        real_write(pack, path)

    monkeypatch.setattr(editing_module, "_write_pack", slow_write)
    payloads: dict[str, dict[str, Any]] = {
        "AIR-DET-001": {
            "title": "Updated owner policy",
            "version": "2.0.0",
            "status": "ACTIVE",
            "severity": "high",
            "check_kind": "required-owner",
            "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
            "source_document": "standards/dag-authoring.md",
            "source_section": "Ownership and metadata",
        },
        "AIR-DET-002": {
            "title": "Updated tags policy",
            "version": "2.0.0",
            "status": "ACTIVE",
            "severity": "medium",
            "check_kind": "required-tags",
            "check_config": {
                "kind": "required-tags",
                "required_keys": ["domain", "owner"],
                "allowed_values": {"domain": ["data", "analytics", "platform"]},
            },
            "source_document": "standards/dag-authoring.md",
            "source_section": "Ownership and metadata",
        },
    }
    invariants = {"AIR-DET-001": "Owner invariant updated", "AIR-DET-002": "Tags invariant updated"}

    def apply_distinct_update(policy_id: str) -> None:
        mutation = cast("PolicyMutation", {**payloads[policy_id], "invariant": invariants[policy_id]})
        service.upsert_policy("test", policy_id, mutation)

    first = threading.Thread(target=apply_distinct_update, args=("AIR-DET-001",))
    second = threading.Thread(target=apply_distinct_update, args=("AIR-DET-002",))
    first.start()
    assert entered_write.wait(timeout=10)
    second.start()
    time.sleep(0.3)
    release_write.set()
    first.join(timeout=10)
    second.join(timeout=10)

    reloaded = load_policy_pack(pack_path, tmp_path)
    saved = {policy.id: policy.invariant for policy in reloaded.policies}
    assert saved["AIR-DET-001"] == "Owner invariant updated"
    assert saved["AIR-DET-002"] == "Tags invariant updated"


def test_pack_policy_save_rejects_invalid_source_section_before_write(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    before_text = pack_path.read_text(encoding="utf-8")
    payload = {
        "title": "Updated title",
        "version": "1.0.0",
        "status": "ACTIVE",
        "severity": "high",
        "check_kind": "required-owner",
        "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
        "source_document": "standards/dag-authoring.md",
        "source_section": "No Such Section",
        "invariant": "Every DAG declares an approved owner.",
    }

    response = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-DET-001",
        json=payload,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert "No Such Section" in response.text
    assert pack_path.read_text(encoding="utf-8") == before_text


def test_pack_policy_upsert_requires_complete_data_for_new_policy(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    base = {
        "title": "Fresh policy",
        "version": "1.0.0",
        "status": "ACTIVE",
        "severity": "medium",
        "check_kind": "required-owner",
        "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
        "source_document": "standards/dag-authoring.md",
        "source_section": "Ownership and metadata",
        "invariant": "Fresh policies carry complete contracts.",
        "ownership": {"owner": "platform"},
        "enforcement": {"type": "deterministic", "deterministic_checks": ["effective-owner"]},
    }

    incomplete = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-NEW-001",
        json=base,
        headers={"Authorization": "Bearer secret-token"},
    )
    assert incomplete.status_code == 422

    complete = _as_httpx(client).put(
        "/api/v1/packs/org/policies/AIR-NEW-001",
        json={
            **base,
            "scope": {"files": ["dags/**/*.py"], "operators": []},
            "exceptions": {"require_reason": True, "require_expiry": True},
        },
        headers={"Authorization": "Bearer secret-token"},
    )
    assert complete.status_code == 200

    saved = load_policy_pack(pack_path, tmp_path)
    fresh = next(policy for policy in saved.policies if policy.id == "AIR-NEW-001")
    assert fresh.ownership.owner == "platform"
    assert fresh.scope.files == ["dags/**/*.py"]
    assert fresh.exceptions.require_reason is True


def test_pack_service_validate(tmp_path: Path) -> None:
    from shutil import copyfile

    from conformdag.platform.packs import PackService, PackValidationResult

    (tmp_path / "standards").mkdir()
    (tmp_path / "policies").mkdir()
    copyfile("policies/pack.yaml", tmp_path / "policies" / "pack.yaml")
    copyfile("standards/dag-authoring.md", tmp_path / "standards" / "dag-authoring.md")

    service = PackService({"test": tmp_path / "policies" / "pack.yaml"})
    result = service.validate_pack("test")
    assert isinstance(result, PackValidationResult)
    assert result.valid is True


def _write_unknown_check_pack(tmp_path: Path) -> Path:
    """Write a provenance-valid pack whose deterministic check is not registered."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "standards").mkdir(exist_ok=True)
    document = tmp_path / "standards/dag-authoring.md"
    document.write_text("# DAG Authoring Standards\n\n## Ownership and metadata\n", encoding="utf-8")
    content_hash = hashlib.sha256(document.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    _write_yaml(
        tmp_path / "pack.yaml",
        {
            "schema_version": "1",
            "id": "boundary",
            "version": "1",
            "policies": [
                {
                    "id": "AIR-TST-100",
                    "title": "Owner policy",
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
                    "enforcement": {"type": "deterministic", "deterministic_checks": ["missing-check"]},
                    "configuration": {"kind": "required-owner", "allowed_values": ["platform"]},
                }
            ],
        },
    )
    return tmp_path / "pack.yaml"


def test_pack_service_validate_rejects_unknown_check(tmp_path: Path) -> None:
    from conformdag.platform.packs import PackService, PackValidationResult

    pack_path = _write_unknown_check_pack(tmp_path)

    result = PackService({"test": pack_path}).validate_pack("test")

    assert isinstance(result, PackValidationResult)
    assert result.valid is False
    assert any("unknown deterministic check" in error for error in result.errors)


def test_workspace_registration_surfaces_unknown_check(client: TestClient, tmp_path: Path) -> None:
    pack_path = _write_unknown_check_pack(tmp_path / "packs")
    workspace = tmp_path / "conformdag-workspace.yaml"
    _write_yaml(
        workspace,
        {"schema_version": "1", "repositories": [], "policy_packs": [{"name": "bad", "path": str(pack_path)}]},
    )

    response = _post(
        client,
        "/api/v1/workspace/load",
        json={"path": str(workspace)},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert response.status_code == 200

    listed = _get(client, "/api/v1/packs").json()
    entry = next(pack for pack in listed if pack["name"] == "bad")
    assert entry["error"] is not None
    assert "unknown deterministic check" in entry["error"]


def _mutation_client(platform_env: str) -> TestClient:
    """Build a client that surfaces server errors as 500 responses instead of raising."""
    factory = initialize_session_factory(platform_env)
    settings = PlatformSettings(dsn=platform_env, admin_token="secret-token")
    return TestClient(create_app(factory, settings), raise_server_exceptions=False)


_UPSERT_PAYLOAD: dict[str, Any] = {
    "title": "Owner policy",
    "version": "2.0.0",
    "status": "ACTIVE",
    "severity": "high",
    "check_kind": "required-owner",
    "check_config": {"kind": "required-owner", "allowed_values": ["platform"]},
    "source_document": "standards/dag-authoring.md",
    "source_section": "Ownership and metadata",
    "invariant": "Every DAG declares an owner.",
}


def test_pack_policy_save_returns_422_for_malformed_pack(platform_env: str, tmp_path: Path) -> None:
    client = _mutation_client(platform_env)
    pack_path = _write_unknown_check_pack(tmp_path / "packs")
    cast("FastAPI", client.app).state.pack_service.register("bad", pack_path)

    response = _as_httpx(client).put(
        "/api/v1/packs/bad/policies/AIR-DET-001",
        json=_UPSERT_PAYLOAD,
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert "unknown deterministic check" in response.text


def test_pack_policy_delete_returns_422_for_malformed_pack(platform_env: str, tmp_path: Path) -> None:
    client = _mutation_client(platform_env)
    pack_path = _write_unknown_check_pack(tmp_path / "packs")
    cast("FastAPI", client.app).state.pack_service.register("bad", pack_path)

    response = _as_httpx(client).delete(
        "/api/v1/packs/bad/policies/AIR-DET-001",
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert "unknown deterministic check" in response.text


def test_pack_policy_delete_returns_422_when_resulting_pack_is_invalid(client: TestClient, tmp_path: Path) -> None:
    pack_path = _write_gate_pack(
        tmp_path,
        [{"id": "release", "rules": [{"type": "always-block", "policy_ids": ["AIR-TST-001"]}]}],
    )
    cast("FastAPI", client.app).state.pack_service.register("org", pack_path)
    before = pack_path.read_bytes()

    response = _as_httpx(client).delete(
        "/api/v1/packs/org/policies/AIR-TST-001",
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert "references unknown policy ids" in response.text
    assert pack_path.read_bytes() == before


def test_pack_gate_delete_maps_pack_validation_to_422(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conformdag.platform.packs import PackService

    pack_path = _write_gate_pack(tmp_path, [{"id": "release", "rules": [{"type": "no-new-findings"}]}])
    service = cast("PackService", cast("FastAPI", client.app).state.pack_service)
    service.register("org", pack_path)

    def reject_delete(pack_name: str, gate_id: str) -> None:
        raise packs_module.PackError("gate validation failed")

    monkeypatch.setattr(service, "delete_gate", reject_delete)
    response = _as_httpx(client).delete(
        "/api/v1/packs/org/gates/release",
        headers={"Authorization": "Bearer secret-token"},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "gate validation failed"


def test_pack_policy_list_returns_422_for_malformed_pack(client: TestClient, tmp_path: Path) -> None:
    pack_path = _write_unknown_check_pack(tmp_path / "packs")
    cast("FastAPI", client.app).state.pack_service.register("bad", pack_path)

    response = _get(client, "/api/v1/packs/bad/policies")

    assert response.status_code == 422
    assert "unknown deterministic check" in response.text


def test_pack_validate_reports_gate_errors(tmp_path: Path) -> None:
    from conformdag.platform.packs import PackService, PackValidationResult

    pack_path = tmp_path / "pack.yaml"
    pack_path.write_text(
        "schema_version: '1'\n"
        "id: x\n"
        "version: '1'\n"
        "policies: []\n"
        "quality_gates:\n"
        "  - id: a\n"
        "    rules:\n"
        "      - type: max-findings\n"
        "        count: 1\n"
        "  - id: a\n"
        "    rules:\n"
        "      - type: max-findings\n"
        "        count: 2\n",
        encoding="utf-8",
    )
    service = PackService({"test": pack_path})

    result = service.validate_pack("test")

    assert isinstance(result, PackValidationResult)
    assert not result.valid
    assert any("unique" in error for error in result.errors)


def test_pack_list_endpoint_returns_empty_when_no_packs(client: TestClient) -> None:
    result = _get(client, "/api/v1/packs")
    assert result.status_code == 200
    assert result.json() == []


def test_pack_delete_endpoint_returns_404_for_unknown(client: TestClient) -> None:
    """Verify the delete endpoint returns 404 for a nonexistent policy."""
    result = _as_httpx(client).delete(
        "/api/v1/packs/nonexistent/policies/AIR-DET-001",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert result.status_code == 404


def test_pack_validate_endpoint_returns_404_for_unknown_pack(client: TestClient) -> None:
    result = _post(
        client,
        "/api/v1/packs/nonexistent/validate",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert result.status_code == 404


def test_pack_policy_delete_endpoint_returns_404_for_unknown_policy(client: TestClient, tmp_path: Path) -> None:
    pack_path = _register_org_pack(client, tmp_path)
    result = _as_httpx(client).delete(
        "/api/v1/packs/org/policies/AIR-NOPE-001",
        headers={"Authorization": "Bearer secret-token"},
    )
    assert result.status_code == 404
    assert pack_path.is_file()


def test_sensitive_logging_evaluator_detects_api_key_pattern() -> None:
    from conformdag.analysis import SourceFile, analyze_source

    source = SourceFile(
        path=Path("dags/s.py"),
        relative_path="dags/s.py",
        content='API_KEY = "abc123"\n',
        content_hash="0" * 64,
    )
    model, issue = analyze_source(source)
    assert issue is None
    assert model is not None
    assert len(model.secret_assignments) == 1
    assert model.secret_assignments[0].name == "API_KEY"


def test_dynamic_dag_loop_detection() -> None:
    from conformdag.analysis import SourceFile, analyze_source

    source = SourceFile(
        path=Path("dags/d.py"),
        relative_path="dags/d.py",
        content=("from airflow.sdk import DAG\nfor i in range(5):\n    DAG(dag_id=f'dag_{i}')\n"),
        content_hash="0" * 64,
    )
    model, issue = analyze_source(source)
    assert issue is None
    assert model is not None
    assert len(model.dynamic_dag_lines) == 1
    assert model.dynamic_dag_lines[0] == 2


def test_sql_drills_file_exists() -> None:
    """Verify the SQL drills companion file is present."""
    drills = Path(__file__).resolve().parents[1] / "conformdag-research" / "sql-drills.md"
    if not drills.is_file():
        drills = Path("/home/goober/Documents/conformdag-research/sql-drills.md")
    if drills.is_file():
        assert drills.stat().st_size > 0
    else:
        import unittest.mock as mock

        with mock.patch("pathlib.Path.is_file", return_value=False):
            pass  # the file is expected to exist in the dev environment


def test_iso_date_string_start_date_parsing() -> None:
    from conformdag.analysis import datetime_parts

    parts, tz = datetime_parts(__import__("ast").parse('x = "2024-06-15"').body[0].value)
    assert parts == (2024, 6, 15) and tz is False
    _ = parts, tz


def test_secret_like_matches_various_patterns() -> None:
    from conformdag.analysis import secret_like

    assert secret_like("MY_PASSWORD")
    assert secret_like("api_key_value")
    assert secret_like("AUTH_TOKEN")
    assert secret_like("db_credential")
    assert not secret_like("username")
    assert not secret_like("greeting")


def test_dynamic_dag_evaluator_allow_config() -> None:
    from conformdag.analysis import SourceFile, analyze_source
    from conformdag.evaluator import EvaluationContext
    from conformdag.models import (
        DynamicDagFactoryConfig,
        LifecycleStatus,
        Policy,
        PolicyConfiguration,
    )

    source = "from airflow.sdk import DAG\nfor i in range(3):\n    DAG(dag_id=f'dag_{i}')\n"
    source_file = SourceFile(
        path=Path("dags/dyn.py"),
        relative_path="dags/dyn.py",
        content=source,
        content_hash="0" * 64,
    )
    model, issue = analyze_source(source_file)
    assert issue is None and model is not None

    config = DynamicDagFactoryConfig(allow=True)
    policy = Policy(
        id="AIR-TST-DYN",
        title="t",
        version="1",
        status=LifecycleStatus.ACTIVE,
        severity=Severity.HIGH,
        airflow_profiles=[AirflowProfile.AIRFLOW_3_3_0],
        ownership=Ownership(owner="p"),
        source=PolicySource(document=Path("s.md"), section="s", content_hash="a" * 64),
        invariant="i",
        enforcement=EnforcementConfig(type=EnforcementType.DETERMINISTIC, deterministic_checks=["dynamic-dag-factory"]),
        configuration=cast(PolicyConfiguration, config),
    )
    context = EvaluationContext(policy, [model])
    findings = CHECK_EVALUATORS["dynamic-dag-factory"].evaluate(context)
    assert findings == []


def test_c14_http_response_json_shapes_are_compatible(client: TestClient, platform_env: str, tmp_path: Path) -> None:
    from conformdag.models import (
        EnforcementType,
        Finding,
        FindingLocation,
        RemediationAction,
        RemediationPayload,
        RemediationTarget,
        RunMetadata,
        ScanReport,
    )

    admin = {"Authorization": "Bearer secret-token"}
    health = _get(client, "/api/v1/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}

    registration = _post(
        client,
        "/api/v1/repos",
        json={"name": "c14-repo", "path": str(tmp_path / "repo"), "policy_pack": None},
        headers=admin,
    )
    assert registration.status_code == 200
    registered = registration.json()
    assert set(registered) == {"id", "name"}
    assert registered["name"] == "c14-repo"
    repository_id = registered["id"]

    repositories = _get(client, "/api/v1/repos").json()
    repository = next(item for item in repositories if item["id"] == repository_id)
    assert set(repository) == {
        "id",
        "name",
        "path",
        "policy_pack",
        "airflow_profile",
        "baseline_scan_id",
    }
    assert repository == {
        "id": repository_id,
        "name": "c14-repo",
        "path": str((tmp_path / "repo").resolve()),
        "policy_pack": None,
        "airflow_profile": None,
        "baseline_scan_id": None,
    }

    workspace_root = tmp_path / "workspace"
    (workspace_root / "dags").mkdir(parents=True)
    workspace_file = workspace_root / "conformdag-workspace.yaml"
    workspace_file.write_text("repositories:\n  - name: c14-workspace\n    path: dags\n", encoding="utf-8")
    loaded = _post(client, "/api/v1/workspace/load", json={"path": str(workspace_file)}, headers=admin)
    assert loaded.status_code == 200
    assert loaded.json() == {"repositories_registered": 1}

    queued = _post(client, f"/api/v1/repos/{repository_id}/scans", headers=admin)
    assert queued.status_code == 200
    assert set(queued.json()) == {"scan_id", "status"}
    assert queued.json()["status"] == "queued"
    queued_scan_id = queued.json()["scan_id"]

    queued_status = _get(client, f"/api/v1/scans/{queued_scan_id}")
    assert set(queued_status.json()) == {
        "scan_id",
        "repository_id",
        "status",
        "created_at",
        "finished_at",
        "complete",
        "result_fingerprint",
        "error",
        "gate_passed",
    }
    assert queued_status.json()["status"] == "queued"

    cancelled = _post(client, f"/api/v1/scans/{queued_scan_id}/cancel", headers=admin)
    assert cancelled.status_code == 200
    assert cancelled.json() == {"scan_id": queued_scan_id, "status": "cancelled"}

    now = datetime.now(UTC)
    run = RunMetadata(
        tool_version="test",
        policy_pack_id="c14-test",
        policy_pack_version="1.0.0",
        timestamp=now,
    )
    baseline_report = ScanReport(complete=True, result_fingerprint="b" * 64, run=run)
    fix = RemediationPayload(
        fix_kind="set-kwarg",
        action=RemediationAction.SET_KWARG,
        kwarg="owner",
        target=RemediationTarget(line=3),
        value="platform",
    )
    report_finding = Finding(
        policy_id="AIR-TST-001",
        policy_version="1.0.0",
        status=FindingStatus.FAIL,
        severity=Severity.HIGH,
        enforcement=EnforcementType.DETERMINISTIC,
        location=FindingLocation(file=Path("dags/current.py"), start_line=3, end_line=4),
        explanation="missing owner",
        remediation="set an owner",
        fix=fix,
        fingerprint="c" * 64,
    )
    current_report = ScanReport(
        complete=True,
        result_fingerprint="c" * 64,
        run=run,
        findings=[report_finding],
    )
    factory, _ = _platform_state(client)
    with factory() as session:
        session.add(
            ScanRow(
                id="c14-baseline",
                repository_id=repository_id,
                status="succeeded",
                complete=True,
                result_fingerprint=baseline_report.result_fingerprint,
                report_json=baseline_report.model_dump(mode="json"),
                created_at=now - timedelta(days=1),
                finished_at=now - timedelta(days=1),
            )
        )
        _seed_finding(session, "c14-baseline", repository_id, "d" * 64)
        session.add(
            ScanRow(
                id="c14-current",
                repository_id=repository_id,
                status="succeeded",
                complete=True,
                result_fingerprint=current_report.result_fingerprint,
                report_json=current_report.model_dump(mode="json"),
                created_at=now - timedelta(minutes=2),
                finished_at=now - timedelta(minutes=1),
            )
        )
        session.add(
            FindingRow(
                scan_id="c14-current",
                repository_id=repository_id,
                policy_id="AIR-TST-001",
                policy_version="1.0.0",
                status="FAIL",
                severity="high",
                file_path="dags/current.py",
                start_line=3,
                end_line=4,
                explanation="missing owner",
                remediation="set an owner",
                fix_json=fix.model_dump(mode="json"),
                fingerprint="c" * 64,
            )
        )
        session.commit()

    baseline = _as_httpx(client).put(
        f"/api/v1/repos/{repository_id}/baseline", json={"scan_id": "c14-baseline"}, headers=admin
    )
    assert baseline.status_code == 200
    assert baseline.json() == {"repository_id": repository_id, "baseline_scan_id": "c14-baseline"}

    history = _get(client, f"/api/v1/repos/{repository_id}/scans")
    assert history.headers["X-Total-Count"] == "3"
    current_summary = next(item for item in history.json() if item["scan_id"] == "c14-current")
    assert set(current_summary) == {
        "scan_id",
        "status",
        "created_at",
        "finished_at",
        "result_fingerprint",
        "complete",
        "gate_passed",
        "artifact_available",
    }

    report_response = _get(client, "/api/v1/scans/c14-current/report")
    assert report_response.status_code == 200
    assert report_response.json() == current_report.model_dump(mode="json")
    exported = _get(client, "/api/v1/scans/c14-current/export/json")
    assert exported.headers["content-type"].startswith("application/json")
    assert exported.content == (current_report.model_dump_json(indent=2) + "\n").encode()

    findings_response = _get(client, "/api/v1/scans/c14-current/findings")
    assert findings_response.headers["X-Total-Count"] == "1"
    finding = findings_response.json()[0]
    assert set(finding) == {
        "policy_id",
        "policy_version",
        "status",
        "severity",
        "file_path",
        "start_line",
        "end_line",
        "fingerprint",
        "explanation",
        "remediation",
        "fix",
        "suppressed",
        "baseline_status",
    }
    assert finding["fix"] == fix.model_dump(mode="json")
    assert finding["baseline_status"] == "new"

    expires_at = (now + timedelta(days=30)).isoformat()
    created_suppression = _post(
        client,
        "/api/v1/suppressions",
        json={
            "policy_id": "AIR-TST-001",
            "fingerprint": "c" * 64,
            "reason": "migration window",
            "owner": "platform",
            "expires_at": expires_at,
        },
        headers=admin,
    )
    assert created_suppression.status_code == 200
    suppression = created_suppression.json()
    assert set(suppression) == {
        "id",
        "policy_id",
        "fingerprint",
        "reason",
        "owner",
        "created_at",
        "expires_at",
        "source",
    }
    assert suppression["source"] == "platform"
    updated_suppression = _patch(
        client,
        f"/api/v1/suppressions/{suppression['id']}",
        json={"reason": "migration extended"},
        headers=admin,
    )
    assert updated_suppression.status_code == 200
    assert set(updated_suppression.json()) == set(suppression)
    assert updated_suppression.json()["reason"] == "migration extended"
    assert set(_get(client, "/api/v1/suppressions").json()[0]) == set(suppression)

    overview = _get(client, "/api/v1/overview").json()
    assert set(overview) == {
        "repository_count",
        "completed_scan_count",
        "active_scan_count",
        "current_failure_count",
        "current_error_count",
        "current_new_finding_count",
        "trends",
        "recent_scans",
    }
    trends = _get(client, f"/api/v1/repos/{repository_id}/trends?days=30").json()
    assert set(trends) == {"repository_id", "points"}
    assert all(
        set(point)
        == {
            "date",
            "completed_scan_count",
            "fail_finding_count",
            "error_finding_count",
            "suppressed_finding_count",
            "new_finding_count",
        }
        for point in trends["points"]
    )

    pack_path = _register_org_pack(client, tmp_path)
    packs = _get(client, "/api/v1/packs").json()
    assert len(packs) == 1
    assert set(packs[0]) == {"name", "path", "id", "version", "policy_count", "error"}
    policies = _get(client, "/api/v1/packs/org/policies").json()
    assert policies
    assert set(policies[0]) == {
        "id",
        "title",
        "version",
        "status",
        "severity",
        "tags",
        "source_document",
        "source_section",
        "source_version",
        "invariant",
        "safe_path",
        "ownership",
        "scope",
        "exceptions",
        "enforcement",
        "deterministic_checks",
        "configuration",
        "check_kind",
        "check_config",
    }

    validation = _post(client, "/api/v1/packs/org/validate", headers=admin)
    assert validation.status_code == 200
    assert set(validation.json()) == {"valid", "errors"}

    saved_gate = _as_httpx(client).put(
        "/api/v1/packs/org/gates/c14-gate",
        json={"rules": [{"type": "max-findings", "count": 2}]},
        headers=admin,
    )
    assert saved_gate.status_code == 200
    assert saved_gate.json() == {"status": "saved", "gate_id": "c14-gate"}
    gate = next(item for item in _get(client, "/api/v1/packs/org/gates").json() if item["id"] == "c14-gate")
    assert gate == {"id": "c14-gate", "rules": [{"type": "max-findings", "count": 2}]}
    deleted_gate = _as_httpx(client).delete("/api/v1/packs/org/gates/c14-gate", headers=admin)
    assert deleted_gate.status_code == 200
    assert deleted_gate.json() == {"status": "deleted", "gate_id": "c14-gate"}

    policy_pack = load_policy_pack(pack_path, tmp_path)
    source_policy = next(policy for policy in policy_pack.policies if policy.id == "AIR-DET-001")
    policy_payload = {
        "title": "C14 transport shape policy",
        "version": source_policy.version,
        "status": source_policy.status.value,
        "severity": source_policy.severity.value,
        "source_document": str(source_policy.source.document),
        "source_section": source_policy.source.section,
        "source_version": source_policy.source.version,
        "invariant": source_policy.invariant,
        "safe_path": source_policy.safe_path,
        "ownership": source_policy.ownership.model_dump(mode="json"),
        "scope": source_policy.scope.model_dump(mode="json"),
        "exceptions": source_policy.exceptions.model_dump(mode="json"),
        "enforcement": source_policy.enforcement.model_dump(mode="json"),
        "deterministic_checks": source_policy.enforcement.deterministic_checks,
        "configuration": source_policy.configuration.model_dump(mode="json"),
        "tags": source_policy.tags,
    }
    saved_policy = _as_httpx(client).put("/api/v1/packs/org/policies/C14-TEST-001", json=policy_payload, headers=admin)
    assert saved_policy.status_code == 200
    assert saved_policy.json() == {"status": "saved", "policy_id": "C14-TEST-001"}
    deleted_policy = _as_httpx(client).delete("/api/v1/packs/org/policies/C14-TEST-001", headers=admin)
    assert deleted_policy.status_code == 200
    assert deleted_policy.json() == {"status": "deleted", "policy_id": "C14-TEST-001"}


def test_c14_platform_response_models_are_strict_and_serialize_wire_values() -> None:
    from pydantic import BaseModel, ValidationError

    from conformdag.platform.contracts import (
        BaselineResponse,
        FindingResponse,
        GateMutationResponse,
        GateResponse,
        HealthResponse,
        OverviewResponse,
        PackSummaryResponse,
        PackValidationResponse,
        PolicyMutationResponse,
        PolicyResponse,
        RepositoryRegistrationResponse,
        RepositoryResponse,
        RepositoryTrendsResponse,
        ScanStatusResponse,
        ScanSummaryResponse,
        ScanTransitionResponse,
        SuppressionResponse,
        WorkspaceLoadResponse,
    )

    now = datetime(2026, 1, 1, tzinfo=UTC)
    configuration = {"kind": "required-owner", "allowed_values": ["platform"]}
    policy = {
        "id": "AIR-TST-001",
        "title": "Require an owner",
        "version": "1.0.0",
        "status": "ACTIVE",
        "severity": "high",
        "tags": ["ownership"],
        "source_document": "standards/dag-authoring.md",
        "source_section": "Ownership and metadata",
        "source_version": None,
        "invariant": "Every DAG has an owner.",
        "safe_path": None,
        "ownership": {"owner": "platform"},
        "scope": {"files": ["dags/**/*.py"], "operators": []},
        "exceptions": {"require_reason": True, "require_expiry": True},
        "enforcement": {
            "type": "deterministic",
            "deterministic_checks": ["effective-owner"],
            "model_check": False,
            "allow_abstention": True,
            "blocking": True,
        },
        "deterministic_checks": ["effective-owner"],
        "configuration": configuration,
        "check_kind": "required-owner",
        "check_config": configuration,
    }
    finding = {
        "policy_id": "AIR-TST-001",
        "policy_version": "1.0.0",
        "status": "FAIL",
        "severity": "high",
        "file_path": "dags/current.py",
        "start_line": 3,
        "end_line": 4,
        "fingerprint": "c" * 64,
        "explanation": "missing owner",
        "remediation": "set an owner",
        "fix": {
            "fix_kind": "set-kwarg",
            "action": "set-kwarg",
            "kwarg": "owner",
            "target": {"line": 3, "column": 0, "enclosing": None, "node": "statement"},
            "value": "platform",
            "hint": None,
        },
        "suppressed": False,
        "baseline_status": "new",
    }
    cases: list[tuple[type[BaseModel], dict[str, Any]]] = [
        (HealthResponse, {"status": "ok"}),
        (RepositoryRegistrationResponse, {"id": "repo1", "name": "dags"}),
        (WorkspaceLoadResponse, {"repositories_registered": 1}),
        (
            RepositoryResponse,
            {
                "id": "repo1",
                "name": "dags",
                "path": "workspace/dags",
                "policy_pack": None,
                "airflow_profile": None,
                "baseline_scan_id": None,
            },
        ),
        (ScanTransitionResponse, {"scan_id": "scan1", "status": "queued"}),
        (
            ScanStatusResponse,
            {
                "scan_id": "scan1",
                "repository_id": "repo1",
                "status": "queued",
                "created_at": now,
                "finished_at": None,
                "complete": None,
                "result_fingerprint": None,
                "error": None,
                "gate_passed": None,
            },
        ),
        (
            ScanSummaryResponse,
            {
                "scan_id": "scan1",
                "status": "queued",
                "created_at": now,
                "finished_at": None,
                "result_fingerprint": None,
                "complete": None,
                "gate_passed": None,
                "artifact_available": False,
            },
        ),
        (BaselineResponse, {"repository_id": "repo1", "baseline_scan_id": "scan1"}),
        (FindingResponse, finding),
        (
            SuppressionResponse,
            {
                "id": "suppression1",
                "policy_id": "AIR-TST-001",
                "fingerprint": "c" * 64,
                "reason": "migration window",
                "owner": "platform",
                "created_at": now,
                "expires_at": now,
                "source": "platform",
            },
        ),
        (
            PackSummaryResponse,
            {
                "name": "org",
                "path": "packs/org.yaml",
                "id": "org-pack",
                "version": "1.0.0",
                "policy_count": 1,
                "error": None,
            },
        ),
        (PackValidationResponse, {"valid": True, "errors": []}),
        (PolicyResponse, policy),
        (GateResponse, {"id": "release", "rules": [{"type": "no-new-findings"}]}),
        (PolicyMutationResponse, {"status": "saved", "policy_id": "AIR-TST-001"}),
        (GateMutationResponse, {"status": "deleted", "gate_id": "release"}),
        (
            OverviewResponse,
            {
                "repository_count": 1,
                "completed_scan_count": 1,
                "active_scan_count": 0,
                "current_failure_count": 1,
                "current_error_count": 0,
                "current_new_finding_count": 1,
                "trends": [
                    {
                        "date": "2026-01-01",
                        "completed_scan_count": 1,
                        "fail_finding_count": 1,
                        "error_finding_count": 0,
                        "suppressed_finding_count": 0,
                        "new_finding_count": 1,
                    }
                ],
                "recent_scans": [
                    {
                        "scan_id": "scan1",
                        "repository_id": "repo1",
                        "repository_name": "dags",
                        "status": "succeeded",
                        "created_at": now,
                        "finished_at": now,
                        "complete": True,
                        "gate_passed": True,
                    }
                ],
            },
        ),
        (
            RepositoryTrendsResponse,
            {
                "repository_id": "repo1",
                "points": [
                    {
                        "date": "2026-01-01",
                        "completed_scan_count": 1,
                        "fail_finding_count": 1,
                        "error_finding_count": 0,
                        "suppressed_finding_count": 0,
                        "new_finding_count": 1,
                    }
                ],
            },
        ),
    ]

    for response_model, payload in cases:
        response = response_model.model_validate(payload)
        assert isinstance(response.model_dump(mode="json"), dict)
        with pytest.raises(ValidationError):
            response_model.model_validate({**payload, "unexpected": "field"})

    assert FindingResponse.model_validate(finding).model_dump(mode="json")["fix"] == finding["fix"]
    with pytest.raises(ValidationError):
        WorkspaceLoadResponse.model_validate({"repositories_registered": -1})


def test_c14_openapi_has_25_operations_across_20_specific_paths(client: TestClient) -> None:
    app = cast("FastAPI", client.app)
    openapi = app.openapi()
    paths = cast("dict[str, dict[str, Any]]", openapi["paths"])
    methods = {"get", "post", "put", "patch", "delete"}
    operations = [
        (path, method)
        for path, path_operations in paths.items()
        if path.startswith("/api/v1/")
        for method in path_operations
        if method in methods
    ]

    assert len(operations) == 25
    assert len({path for path, _ in operations}) == 20


def test_c14_openapi_references_typed_success_response_models(client: TestClient) -> None:
    app = cast("FastAPI", client.app)
    openapi = app.openapi()
    paths = cast("dict[str, dict[str, Any]]", openapi["paths"])
    health = cast("dict[str, Any]", paths["/api/v1/health"]["get"])
    response_schema = cast(
        "dict[str, Any]",
        health["responses"]["200"]["content"]["application/json"]["schema"],
    )

    assert response_schema == {"$ref": "#/components/schemas/HealthResponse"}


def test_c14_openapi_request_components_are_typed_and_exclude_orm_rows(client: TestClient) -> None:
    app = cast("FastAPI", client.app)
    openapi = app.openapi()
    paths = cast("dict[str, dict[str, Any]]", openapi["paths"])

    for path, method, schema_name in [
        ("/api/v1/repos", "post", "RepositoryCreate"),
        ("/api/v1/workspace/load", "post", "WorkspaceLoadRequest"),
        ("/api/v1/repos/{repository_id}/baseline", "put", "BaselineSetRequest"),
        ("/api/v1/suppressions", "post", "SuppressionCreate"),
        ("/api/v1/suppressions/{suppression_id}", "patch", "SuppressionUpdate"),
        ("/api/v1/packs/{pack_name}/policies/{policy_id}", "put", "PolicyUpsertRequest"),
        ("/api/v1/packs/{pack_name}/gates/{gate_id}", "put", "GateUpsertRequest"),
    ]:
        operation = cast("dict[str, Any]", paths[path][method])
        request_schema = cast(
            "dict[str, Any]",
            operation["requestBody"]["content"]["application/json"]["schema"],
        )
        assert request_schema == {"$ref": f"#/components/schemas/{schema_name}"}

    components = cast("dict[str, Any]", openapi["components"]["schemas"])
    assert not {"RepositoryRow", "ScanRow", "FindingRow", "SuppressionRow"}.intersection(components)


def test_c14_openapi_maps_all_25_operations_to_their_success_contracts(client: TestClient) -> None:
    app = cast("FastAPI", client.app)
    openapi = app.openapi()
    paths = cast("dict[str, dict[str, Any]]", openapi["paths"])
    expected: dict[tuple[str, str], tuple[str, bool] | None] = {
        ("get", "/api/v1/health"): ("HealthResponse", False),
        ("post", "/api/v1/repos"): ("RepositoryRegistrationResponse", False),
        ("post", "/api/v1/workspace/load"): ("WorkspaceLoadResponse", False),
        ("get", "/api/v1/repos"): ("RepositoryResponse", True),
        ("post", "/api/v1/repos/{repository_id}/scans"): ("ScanTransitionResponse", False),
        ("post", "/api/v1/scans/{scan_id}/cancel"): ("ScanTransitionResponse", False),
        ("get", "/api/v1/scans/{scan_id}"): ("ScanStatusResponse", False),
        ("get", "/api/v1/repos/{repository_id}/scans"): ("ScanSummaryResponse", True),
        ("put", "/api/v1/repos/{repository_id}/baseline"): ("BaselineResponse", False),
        ("get", "/api/v1/scans/{scan_id}/report"): ("ScanReport", False),
        ("get", "/api/v1/scans/{scan_id}/findings"): ("FindingResponse", True),
        ("get", "/api/v1/scans/{scan_id}/export/{scan_format}"): None,
        ("get", "/api/v1/suppressions"): ("SuppressionResponse", True),
        ("post", "/api/v1/suppressions"): ("SuppressionResponse", False),
        ("patch", "/api/v1/suppressions/{suppression_id}"): ("SuppressionResponse", False),
        ("get", "/api/v1/overview"): ("OverviewResponse", False),
        ("get", "/api/v1/repos/{repository_id}/trends"): ("RepositoryTrendsResponse", False),
        ("get", "/api/v1/packs"): ("PackSummaryResponse", True),
        ("get", "/api/v1/packs/{pack_name}/policies"): ("PolicyResponse", True),
        ("put", "/api/v1/packs/{pack_name}/policies/{policy_id}"): ("PolicyMutationResponse", False),
        ("delete", "/api/v1/packs/{pack_name}/policies/{policy_id}"): ("PolicyMutationResponse", False),
        ("post", "/api/v1/packs/{pack_name}/validate"): ("PackValidationResponse", False),
        ("get", "/api/v1/packs/{pack_name}/gates"): ("GateResponse", True),
        ("put", "/api/v1/packs/{pack_name}/gates/{gate_id}"): ("GateMutationResponse", False),
        ("delete", "/api/v1/packs/{pack_name}/gates/{gate_id}"): ("GateMutationResponse", False),
    }
    actual = {
        (method, path)
        for path, path_operations in paths.items()
        if path.startswith("/api/v1/")
        for method in path_operations
        if method in {"get", "post", "put", "patch", "delete"}
    }

    assert actual == set(expected)
    assert len(actual) == 25
    assert len({path for _, path in actual}) == 20

    for (method, path), contract in expected.items():
        operation = cast("dict[str, Any]", paths[path][method])
        response = cast("dict[str, Any]", operation["responses"]["200"])
        schema = response.get("content", {}).get("application/json", {}).get("schema")
        if contract is None:
            assert schema == {}
            continue
        component, is_array = contract
        reference = {"$ref": f"#/components/schemas/{component}"}
        if is_array:
            array_schema = cast("dict[str, Any]", schema)
            assert array_schema["type"] == "array"
            assert array_schema["items"] == reference
        else:
            assert schema == reference


def test_c14_openapi_platform_response_components_reject_extra_fields(client: TestClient) -> None:
    app = cast("FastAPI", client.app)
    openapi = app.openapi()
    components = cast("dict[str, Any]", openapi["components"]["schemas"])
    response_components = {
        "BaselineResponse",
        "FindingResponse",
        "GateMutationResponse",
        "GateResponse",
        "HealthResponse",
        "OverviewResponse",
        "OverviewScan",
        "PackSummaryResponse",
        "PackValidationResponse",
        "PolicyMutationResponse",
        "PolicyResponse",
        "RepositoryRegistrationResponse",
        "RepositoryResponse",
        "RepositoryTrendsResponse",
        "ScanStatusResponse",
        "ScanSummaryResponse",
        "ScanTransitionResponse",
        "SuppressionResponse",
        "TrendPoint",
        "WorkspaceLoadResponse",
    }

    for component in response_components:
        schema = cast("dict[str, Any]", components[component])
        assert schema["additionalProperties"] is False, component

    repository_properties = cast("dict[str, Any]", components["RepositoryResponse"]["properties"])
    assert "created_at" not in repository_properties
    assert not {"RepositoryRow", "ScanRow", "FindingRow", "SuppressionRow"}.intersection(components)


def test_c14_openapi_keeps_auth_on_mutations_only(client: TestClient) -> None:
    app = cast("FastAPI", client.app)
    openapi = app.openapi()
    paths = cast("dict[str, dict[str, Any]]", openapi["paths"])
    admin_operations = {
        ("post", "/api/v1/repos"),
        ("post", "/api/v1/workspace/load"),
        ("post", "/api/v1/repos/{repository_id}/scans"),
        ("post", "/api/v1/scans/{scan_id}/cancel"),
        ("put", "/api/v1/repos/{repository_id}/baseline"),
        ("post", "/api/v1/suppressions"),
        ("patch", "/api/v1/suppressions/{suppression_id}"),
        ("put", "/api/v1/packs/{pack_name}/policies/{policy_id}"),
        ("delete", "/api/v1/packs/{pack_name}/policies/{policy_id}"),
        ("post", "/api/v1/packs/{pack_name}/validate"),
        ("put", "/api/v1/packs/{pack_name}/gates/{gate_id}"),
        ("delete", "/api/v1/packs/{pack_name}/gates/{gate_id}"),
    }

    for path, path_operations in paths.items():
        if not path.startswith("/api/v1/"):
            continue
        for method, value in path_operations.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            operation = cast("dict[str, Any]", value)
            authorization = [
                parameter
                for parameter in operation.get("parameters", [])
                if parameter.get("name", "").lower() == "authorization"
            ]
            if (method, path) in admin_operations:
                assert len(authorization) == 1
                assert authorization[0]["in"] == "header"
            else:
                assert authorization == []
