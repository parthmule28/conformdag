"""Platform application settings, auth, and logging tests."""

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from platform_api_support import as_httpx as _as_httpx
from platform_api_support import get as _get
from platform_api_support import log_extra as _log_extra
from platform_api_support import post as _post
from pydantic import ValidationError
from sqlalchemy.orm import Session, sessionmaker

from conformdag.platform.app import PlatformSettings, create_app
from conformdag.platform.db import (
    initialize_session_factory,
)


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


def test_api_and_worker_retention_defaults_stay_in_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.app import load_settings
    from conformdag.platform.worker import WorkerSettings

    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", "sqlite:///platform.db")
    for name in (
        "CONFORMDAG_PLATFORM_RETENTION_KEEP",
        "CONFORMDAG_PLATFORM_CORS_ORIGINS",
        "CONFORMDAG_PLATFORM_ALLOWED_HOSTS",
        "CONFORMDAG_PLATFORM_TOKEN",
        "CONFORMDAG_WORKSPACE",
        "CONFORMDAG_WORKER_POLL_SECONDS",
        "CONFORMDAG_WORKER_IDLE_SECONDS",
        "CONFORMDAG_WORKER_TIMEOUT_SECONDS",
        "CONFORMDAG_WORKER_MAX_ATTEMPTS",
    ):
        monkeypatch.delenv(name, raising=False)

    api_settings = load_settings()
    worker_settings = WorkerSettings.from_environment()

    assert (api_settings.retention_keep, worker_settings.retention_keep) == (50, 50)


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
    error_client = TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False)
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


def test_cors_exposes_total_count_header_for_configured_origins(client: TestClient) -> None:
    response = _as_httpx(client).get("/api/v1/health", headers={"Origin": "http://localhost:5173"})

    assert response.status_code == 200
    assert response.headers.get("access-control-expose-headers") == "X-Total-Count"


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


def test_load_settings_reads_token_and_retention(monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.app import load_settings

    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", "postgresql://db")
    monkeypatch.setenv("CONFORMDAG_PLATFORM_TOKEN", "t")
    monkeypatch.setenv("CONFORMDAG_PLATFORM_RETENTION_KEEP", "7")

    settings = load_settings()

    assert settings.admin_token == "t"
    assert settings.retention_keep == 7
