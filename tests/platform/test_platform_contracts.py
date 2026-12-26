"""Platform wire contracts, routing, and dashboard serving tests."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from platform_api_support import as_httpx as _as_httpx
from platform_api_support import get as _get
from platform_api_support import patch as _patch
from platform_api_support import platform_state as _platform_state
from platform_api_support import post as _post
from platform_api_support import register_org_pack as _register_org_pack
from platform_api_support import seed_finding as _seed_finding
from starlette.routing import Mount

from conformdag.models import (
    FindingStatus,
    Severity,
)
from conformdag.platform.db import (
    FindingRow,
    ScanRow,
)
from conformdag.platform.domain import ScanStatus
from conformdag.policy import load_policy_pack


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
        ("/api/v1/packs/{pack_name:path}/policies", ("GET",), "_pack_policies"),
        ("/api/v1/packs/{pack_name:path}/policies/{policy_id}", ("PUT",), "_pack_upsert_policy"),
        ("/api/v1/packs/{pack_name:path}/policies/{policy_id}", ("DELETE",), "_pack_delete_policy"),
        ("/api/v1/packs/{pack_name:path}/validate", ("POST",), "_pack_validate"),
        ("/api/v1/packs/{pack_name:path}/gates", ("GET",), "_pack_gates"),
        ("/api/v1/packs/{pack_name:path}/gates/{gate_id}", ("PUT",), "_pack_upsert_gate"),
        ("/api/v1/packs/{pack_name:path}/gates/{gate_id}", ("DELETE",), "_pack_delete_gate"),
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
        ("/api/v1/packs/{pack_name:path}/policies", ("GET",), "_pack_policies"),
        (
            "/api/v1/packs/{pack_name:path}/policies/{policy_id}",
            ("PUT",),
            "_pack_upsert_policy",
        ),
        (
            "/api/v1/packs/{pack_name:path}/policies/{policy_id}",
            ("DELETE",),
            "_pack_delete_policy",
        ),
        ("/api/v1/packs/{pack_name:path}/validate", ("POST",), "_pack_validate"),
        ("/api/v1/packs/{pack_name:path}/gates", ("GET",), "_pack_gates"),
        ("/api/v1/packs/{pack_name:path}/gates/{gate_id}", ("PUT",), "_pack_upsert_gate"),
        ("/api/v1/packs/{pack_name:path}/gates/{gate_id}", ("DELETE",), "_pack_delete_gate"),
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


@pytest.mark.skipif(
    not (Path(__file__).resolve().parents[2] / "src/conformdag/platform/static/index.html").is_file(),
    reason="dashboard static assets are not built",
)
def test_dashboard_index_is_served(client: TestClient) -> None:
    response = _get(client, "/")
    assert response.status_code == 200
    assert "ConformDAG Platform" in response.text


@pytest.mark.skipif(
    not (Path(__file__).resolve().parents[2] / "src/conformdag/platform/static/index.html").is_file(),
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
