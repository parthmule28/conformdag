"""With no admin token configured, the API reads and refuses every change."""

import re
from pathlib import Path

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from platform_api_support import as_httpx

from conformdag.platform.app import PlatformSettings, create_app
from conformdag.platform.db import initialize_session_factory


def test_every_route_that_changes_state_refuses_without_an_admin_token(tmp_path: Path) -> None:
    dsn = f"sqlite:///{tmp_path / 'platform.db'}"
    app = create_app(initialize_session_factory(dsn), PlatformSettings(dsn=dsn))
    client = as_httpx(TestClient(app, base_url="http://localhost"))
    changes = [
        (method, re.sub(r"\{[^}]+\}", "x", route.path))
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith("/api/v1/")
        for method in sorted(route.methods or ())
        if method not in {"GET", "HEAD", "OPTIONS"}
    ]

    statuses = {
        change: client.request(*change, headers={"Authorization": "Bearer anything"}).status_code for change in changes
    }

    assert ("POST", "/api/v1/repos") in statuses
    assert statuses == dict.fromkeys(changes, 503)
    assert client.get("/api/v1/repos").status_code == 200
