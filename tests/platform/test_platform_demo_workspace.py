"""Demo launchers and platform workspace registration tests."""

import importlib.util
import os
import signal
import socket
import tempfile
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from platform_api_support import get as _get
from platform_api_support import post as _post
from platform_api_support import write_unknown_check_pack as _write_unknown_check_pack
from platform_api_support import write_yaml as _write_yaml
from ruamel.yaml import YAML
from sqlalchemy import select

from conformdag.platform.app import PlatformSettings, create_app
from conformdag.platform.db import (
    FindingRow,
    RepositoryRow,
    ScanRow,
    SuppressionRow,
    create_session_factory,
    initialize_session_factory,
    new_id,
    utcnow,
)
from conformdag.platform.demo import DemoWorkspace, build_demo_workspace, seed_demo_scenario, start_demo_worker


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
    launcher_path = Path(__file__).resolve().parents[2] / "scripts" / "demo.py"
    spec = importlib.util.spec_from_file_location("conformdag_demo_launcher", launcher_path)
    loader = spec.loader if spec is not None else None
    if spec is None or loader is None:
        raise ImportError(f"demo launcher not found at {launcher_path}")
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _load_e2e_launcher_module() -> ModuleType:
    """Load scripts/e2e_platform.py by path so launcher helpers are exercised as shipped."""
    launcher_path = Path(__file__).resolve().parents[2] / "scripts" / "e2e_platform.py"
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
    client = TestClient(
        create_app(factory, settings, workspace_path=tmp_path / "workspace.yaml"), base_url="http://127.0.0.1"
    )

    response = _get(client, "/api/v1/packs")

    assert response.status_code == 200
    assert [pack["name"] for pack in response.json()] == ["ws"]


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
    client = TestClient(app, base_url="http://127.0.0.1")

    response = _get(client, "/api/v1/packs")

    assert response.status_code == 200
    entries = response.json()
    assert any(entry["name"] == "org" and entry["id"] == "org" for entry in entries)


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
