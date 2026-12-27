"""Platform API and SQLite worker runs over a hostile repository."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient

from conformdag.platform.app import PlatformSettings, create_app
from conformdag.platform.db import ScanRow, initialize_session_factory
from conformdag.platform.worker import WorkerSettings, run_worker_once

from .support import build_hostile_repository, isolate_user_state

_SOURCE_SECRET = "c55-source-password-value"
_OUTSIDE_SECRET = "c55-outside-source-value"
_ADMIN_TOKEN = "c55-local-platform-token"


def _client(client: TestClient) -> httpx.Client:
    return cast("httpx.Client", client)


def test_platform_api_and_sqlite_worker_keep_the_hostile_repository_incomplete_and_contained(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    build_repository: Callable[[Path], Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    isolate_user_state(tmp_path, monkeypatch)
    marker = tmp_path / "outside" / "source-imported"
    repository, outside = build_hostile_repository(tmp_path, marker, build_repository)
    outside_before = {path.relative_to(outside): path.read_bytes() for path in outside.rglob("*") if path.is_file()}
    dsn = f"sqlite:///{tmp_path / 'platform.db'}"
    factory = initialize_session_factory(dsn)
    app = create_app(factory, PlatformSettings(dsn=dsn, admin_token=_ADMIN_TOKEN))

    with TestClient(app, base_url="http://127.0.0.1") as client:
        http = _client(client)
        headers = {"Authorization": f"Bearer {_ADMIN_TOKEN}"}
        malformed = http.post(
            "/api/v1/repos",
            json={"name": [], "path": str(repository), "extra": "not accepted"},
            headers=headers,
        )
        assert malformed.status_code == 422
        assert "Traceback" not in malformed.text

        created = http.post(
            "/api/v1/repos",
            json={
                "name": "hostile-repository",
                "path": str(repository),
                "policy_pack": str(repository / "policies" / "pack.yaml"),
            },
            headers=headers,
        )
        assert created.status_code == 200, created.text
        repository_id = created.json()["id"]
        queued = http.post(f"/api/v1/repos/{repository_id}/scans", headers=headers)
        assert queued.status_code == 200, queued.text
        scan_id = queued.json()["scan_id"]

        assert (
            run_worker_once(
                factory,
                dsn,
                WorkerSettings(poll_seconds=0.05, idle_seconds=1, timeout_seconds=10, max_attempts=1),
            )
            == scan_id
        )

        status = http.get(f"/api/v1/scans/{scan_id}")
        report_response = http.get(f"/api/v1/scans/{scan_id}/report")

    assert status.status_code == 200
    assert status.json()["status"] == "failed"
    assert status.json()["complete"] is False
    assert report_response.status_code == 200
    report: dict[str, Any] = report_response.json()
    assert report["complete"] is False
    assert any(issue["fatal"] for issue in report["issues"])
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "Traceback" not in output
    assert _SOURCE_SECRET not in output + report_response.text
    assert _OUTSIDE_SECRET not in output + report_response.text
    assert not marker.exists()
    assert {
        path.relative_to(outside): path.read_bytes() for path in outside.rglob("*") if path.is_file()
    } == outside_before

    with factory() as session:
        rows = session.query(ScanRow).all()
        assert len(rows) == 1
        assert rows[0].id == scan_id
        assert rows[0].report_json is not None
