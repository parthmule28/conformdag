"""Platform repository registration and lookup tests."""

from pathlib import Path

from fastapi.testclient import TestClient
from platform_api_support import get as _get
from platform_api_support import platform_state as _platform_state
from platform_api_support import post as _post
from platform_api_support import register as _register

from conformdag.platform.db import (
    RepositoryRow,
)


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


def test_register_repository_rejects_duplicate_names(client: TestClient, tmp_path: Path) -> None:
    _register(client, tmp_path)
    duplicate = _post(
        client,
        "/api/v1/repos",
        json={"name": "core-dags", "path": str(tmp_path / "repo")},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert duplicate.status_code == 409
