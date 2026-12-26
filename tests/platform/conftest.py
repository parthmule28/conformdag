"""Shared fixtures for the platform tests."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conformdag.platform.app import PlatformSettings, create_app
from conformdag.platform.db import initialize_session_factory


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
    return TestClient(create_app(factory, settings), base_url="http://127.0.0.1")
