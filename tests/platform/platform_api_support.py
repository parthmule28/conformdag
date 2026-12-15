"""Shared helpers for the platform tests."""

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shutil import copyfile
from typing import Any, cast

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from ruamel.yaml import YAML
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from conformdag.platform.app import PlatformSettings
from conformdag.platform.db import (
    FindingRow,
    RepositoryRow,
    ScanRow,
    initialize_session_factory,
)


def as_httpx(client: TestClient) -> httpx.Client:
    """View the TestClient through its typed httpx.Client base."""
    return cast("httpx.Client", client)


_as_httpx = as_httpx


def post(client: TestClient, url: str, **kwargs: Any) -> httpx.Response:
    """Call a platform endpoint and return a typed response."""
    return _as_httpx(client).post(url, **kwargs)


_post = post


def get(client: TestClient, url: str) -> httpx.Response:
    """Call a platform endpoint and return a typed response."""
    return _as_httpx(client).get(url)


def patch(client: TestClient, url: str, **kwargs: Any) -> httpx.Response:
    """Call a platform endpoint and return a typed response."""
    return _as_httpx(client).patch(url, **kwargs)


def platform_state(client: TestClient) -> tuple[sessionmaker[Session], PlatformSettings]:
    """Return the app's session factory and settings with concrete types."""
    app = cast("FastAPI", client.app)
    factory = cast("sessionmaker[Session]", app.state.session_factory)
    settings = cast("PlatformSettings", app.state.settings)
    return factory, settings


def log_extra(record: logging.LogRecord, name: str) -> object:
    """Read a dynamically-added logging extra with a concrete type boundary."""
    return cast("object", record.__dict__[name])


def write_yaml(path: Path, payload: dict[str, Any]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        YAML(typ="safe").dump(payload, handle)  # pyright: ignore[reportUnknownMemberType]


_write_yaml = write_yaml


def register(client: TestClient, tmp_path: Path) -> str:
    response = _post(
        client,
        "/api/v1/repos",
        json={"name": "core-dags", "path": str(tmp_path / "repo"), "policy_pack": None},
        headers={"Authorization": "Bearer secret-token"},
    )
    assert response.status_code == 200
    return response.json()["id"]


def load_scan(platform_env: str, scan_id: str) -> ScanRow:
    """Return the persisted scan row for one scan id."""
    factory = initialize_session_factory(platform_env)
    with factory() as session:
        scan = session.get(ScanRow, scan_id)
        assert scan is not None
        return scan


def factory(dsn: str) -> sessionmaker[Session]:
    """Return a session factory bound to the given platform DSN."""
    return initialize_session_factory(dsn)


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


def seed_finding(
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


def register_org_pack(client: TestClient, tmp_path: Path) -> Path:
    """Register the bundled pack plus its standards document under the name ``org``."""
    from conformdag.platform.packs import PackService

    (tmp_path / "standards").mkdir(parents=True, exist_ok=True)
    pack_path = tmp_path / "pack.yaml"
    copyfile("policies/pack.yaml", pack_path)
    copyfile("standards/dag-authoring.md", tmp_path / "standards" / "dag-authoring.md")
    service = cast("PackService", cast("FastAPI", client.app).state.pack_service)
    service.register("org", pack_path)
    return pack_path


def write_unknown_check_pack(tmp_path: Path) -> Path:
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
