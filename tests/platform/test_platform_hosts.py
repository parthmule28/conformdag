"""The platform answers only requests addressed to a host it knows."""

import json
import logging
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from platform_api_support import as_httpx, log_extra
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from conformdag.platform import app as app_module
from conformdag.platform.app import PlatformSettings, create_app, load_settings
from conformdag.platform.db import initialize_session_factory
from conformdag.platform.hosts import is_allowed_host

_TOKEN = "secret-token"
_ORIGIN = "http://localhost:5173"
_LISTED = "dash.example.com"
_UNLISTED = "other.example.com"
_VARIABLE = "CONFORMDAG_PLATFORM_ALLOWED_HOSTS"

_ACCEPTED = [
    None,
    "localhost",
    "localhost:8642",
    "LocalHost",
    "localhost.",
    "localhost.:8642",
    "api.localhost",
    "A.b.LOCALHOST:80",
    "127.0.0.1",
    "127.0.0.1:8642",
    "127.0.0.1.",
    "10.1.2.3:443",
    "0.0.0.0:8642",
    "[::1]",
    "[::1]:8642",
    "[2001:DB8::1]",
    "[::ffff:127.0.0.1]",
    "[::ffff:127.0.0.1]:8642",
    _LISTED,
    "Dash.Example.COM:443",
    f"{_LISTED}.",
]

_REFUSED = [
    "",
    " ",
    " localhost",
    "localhost ",
    "localhost\n",
    "local host",
    "example.com",
    f"sub.{_LISTED}",
    f"x{_LISTED}",
    f"{_LISTED}.test",
    "localhost.example.com",
    "127.0.0.1.example.com",
    "evil-localhost",
    ".localhost",
    "localhost..",
    "localhost@example.com",
    "example.com@localhost",
    "localhost, localhost",
    "localhost/",
    "localhost:",
    "localhost:8642x",
    "localhost:\xb2",
    "localhost:1:2",
    "::1",
    "[::1",
    "::1]",
    "[::1]8642",
    "[::1].",
    "[]",
    "[localhost]",
    "[127.0.0.1]",
    "[:::::]",
    "[a:b]",
    "[fe80::1%25eth0]",
]


@pytest.mark.parametrize("header", _ACCEPTED, ids=repr)
def test_a_header_that_names_this_server_is_accepted(header: str | None) -> None:
    assert is_allowed_host(header, {_LISTED})


@pytest.mark.parametrize("header", _REFUSED, ids=repr)
def test_any_other_header_is_refused(header: str) -> None:
    assert not is_allowed_host(header, {_LISTED})


@dataclass(frozen=True)
class _Reply:
    status: int
    headers: dict[str, str]
    body: bytes


def _send(port: int, request_line: str, *headers: str, body: bytes = b"") -> _Reply:
    """Send one request with exactly the given headers, so the test owns ``Host``."""
    lines = [request_line, *headers, "Connection: close", f"Content-Length: {len(body)}"]
    with socket.create_connection(("127.0.0.1", port), timeout=10) as connection:
        connection.sendall("\r\n".join([*lines, "", ""]).encode("latin-1") + body)
        received = b"".join(iter(lambda: connection.recv(65536), b""))
    head, _, payload = received.partition(b"\r\n\r\n")
    status_line, *header_lines = head.decode("latin-1").split("\r\n")
    pairs = (line.split(":", 1) for line in header_lines)
    return _Reply(int(status_line.split()[1]), {name.lower(): value.strip() for name, value in pairs}, payload)


@contextmanager
def _serving(app: FastAPI) -> Iterator[int]:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "the server did not start"
            time.sleep(0.01)
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _app(root: Path, monkeypatch: pytest.MonkeyPatch, *allowed_hosts: str) -> FastAPI:
    """Build the app with a dashboard, so that static files are served whether or not the SPA is built."""
    static = root / "static"
    static.mkdir()
    (static / "index.html").write_text("dashboard page", encoding="utf-8")
    monkeypatch.setattr(app_module, "STATIC_DIR", static)
    (root / "repo").mkdir()
    dsn = f"sqlite:///{root / 'platform.db'}"
    settings = PlatformSettings(dsn=dsn, admin_token=_TOKEN, allowed_hosts=list(allowed_hosts))
    return create_app(initialize_session_factory(dsn), settings)


def test_dashboard_deep_links_fall_back_without_masking_missing_assets_or_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = as_httpx(TestClient(_app(tmp_path, monkeypatch, "testserver")))

    deep_link = client.get("/repos/repo-1")
    missing_asset = client.get("/assets/missing.js")
    unknown_api = client.get("/api/v1/not-a-route")

    assert deep_link.status_code == 200
    assert deep_link.text == "dashboard page"
    assert missing_asset.status_code == 404
    assert unknown_api.status_code == 404
    assert unknown_api.json()["detail"].startswith("unknown API path")


@pytest.fixture(name="port")
def port_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    with _serving(_app(tmp_path, monkeypatch, _LISTED)) as port:
        yield port


def _every_surface(port: int, host: str, repository: Path) -> dict[str, _Reply]:
    """Send one request to each part of the server."""
    named, origin = f"Host: {host}", f"Origin: {_ORIGIN}"
    return {
        "read": _send(port, "GET /api/v1/repos HTTP/1.1", named, origin),
        "dashboard": _send(port, "GET / HTTP/1.1", named),
        "openapi": _send(port, "GET /openapi.json HTTP/1.1", named),
        "preflight": _send(
            port, "OPTIONS /api/v1/repos HTTP/1.1", named, origin, "Access-Control-Request-Method: POST"
        ),
        "write": _send(
            port,
            "POST /api/v1/repos HTTP/1.1",
            named,
            f"Authorization: Bearer {_TOKEN}",
            "Content-Type: application/json",
            body=json.dumps({"name": "core", "path": str(repository)}).encode(),
        ),
    }


@pytest.mark.parametrize("host", ["127.0.0.1:{port}", "localhost:{port}", "[::1]:{port}", _LISTED])
def test_a_known_host_reaches_every_part_of_the_server(port: int, tmp_path: Path, host: str) -> None:
    replies = _every_surface(port, host.format(port=port), tmp_path / "repo")

    assert {name: reply.status for name, reply in replies.items()} == dict.fromkeys(replies, 200)
    assert replies["dashboard"].body == b"dashboard page"
    assert replies["preflight"].headers["access-control-allow-origin"] == _ORIGIN


def test_an_unknown_host_is_refused_before_any_part_of_the_server(port: int, tmp_path: Path) -> None:
    replies = _every_surface(port, f"{_UNLISTED}:{port}", tmp_path / "repo")

    for name, reply in replies.items():
        assert reply.status == 400, name
        assert reply.headers["content-type"] == "application/json", name
        detail = cast("dict[str, str]", json.loads(reply.body))["detail"]
        assert _VARIABLE in detail, name
        assert _UNLISTED not in detail, name
        assert not [header for header in reply.headers if header.startswith("access-control-")], name
    assert _send(port, "GET /api/v1/repos HTTP/1.1", "Host: localhost").body == b"[]", "the write was applied"


def test_with_no_host_listed_every_other_name_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert PlatformSettings(dsn="sqlite:///unused").allowed_hosts == []
    with _serving(_app(tmp_path, monkeypatch)) as port:
        assert _send(port, "GET /api/v1/health HTTP/1.1", f"Host: {_LISTED}").status == 400
        assert _send(port, "GET /api/v1/health HTTP/1.1", "Host: localhost").status == 200


def test_a_request_without_a_host_header_is_answered(port: int) -> None:
    assert _send(port, "GET /api/v1/health HTTP/1.0").status == 200


@pytest.mark.parametrize(
    ("host", "claimed", "status"),
    [(_UNLISTED, _LISTED, 400), (_UNLISTED, "localhost", 400), (_LISTED, _UNLISTED, 200)],
)
def test_forwarded_headers_do_not_change_the_answer(port: int, host: str, claimed: str, status: int) -> None:
    forwarded = (f"X-Forwarded-Host: {claimed}", f"Forwarded: host={claimed}")

    assert _send(port, "GET /api/v1/health HTTP/1.1", f"Host: {host}", *forwarded).status == status


@pytest.mark.parametrize("header", ["Host:", "Host: a:b:c", "Host: [::1", "Host: [a:b]", "Host: [:::::]"])
def test_a_malformed_host_header_is_refused(port: int, header: str) -> None:
    assert _send(port, "GET /api/v1/health HTTP/1.1", header).status == 400


def test_a_refused_request_has_one_request_record(port: int, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="conformdag.platform.request"):
        reply = _send(port, "GET /api/v1/repos HTTP/1.1", f"Host: {_UNLISTED}", "X-Request-ID: refused-1")

    records = [record for record in caplog.records if record.name == "conformdag.platform.request"]
    assert [
        {name: log_extra(record, name) for name in ("event", "request_id", "method", "path", "status")}
        for record in records
    ] == [{"event": "request", "request_id": "refused-1", "method": "GET", "path": "/api/v1/repos", "status": 400}]
    assert reply.headers["x-request-id"] == "refused-1"


def test_both_request_records_keep_an_encoded_question_mark_in_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app = _app(tmp_path, monkeypatch)
    client = as_httpx(TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False))

    with caplog.at_level(logging.INFO, logger="conformdag.platform.request"):
        assert client.get("/api/v1/scans/a%3Fb").status_code == 404
        monkeypatch.setattr(app.state, "session_factory", None)  # the same route now raises
        assert client.get("/api/v1/scans/a%3Fb").status_code == 500

    records = [record for record in caplog.records if record.name == "conformdag.platform.request"]
    assert [(log_extra(record, "event"), log_extra(record, "path")) for record in records] == [
        ("request", "/api/v1/scans/a?b"),
        ("unhandled_exception", "/api/v1/scans/a?b"),
    ]


def test_repeated_host_headers_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = as_httpx(TestClient(_app(tmp_path, monkeypatch), base_url="http://127.0.0.1"))

    response = client.get("/api/v1/health", headers=[("Host", "localhost"), ("Host", "localhost")])

    assert response.status_code == 400


def test_a_websocket_handshake_for_an_unknown_host_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(_app(tmp_path, monkeypatch))

    with pytest.raises(WebSocketDisconnect) as refusal, client.websocket_connect("/", headers={"host": _UNLISTED}):
        pass

    assert refusal.value.code == 1008


def test_allowed_hosts_reach_the_app_from_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", f"sqlite:///{tmp_path / 'platform.db'}")
    monkeypatch.delenv(_VARIABLE, raising=False)
    assert load_settings().allowed_hosts == []

    monkeypatch.setenv(_VARIABLE, " Dash.Example.com. , api_internal,")
    settings = load_settings()

    assert settings.allowed_hosts == ["dash.example.com", "api_internal"]
    client = as_httpx(TestClient(create_app(initialize_session_factory(settings.dsn), settings)))
    for host, status in (("api_internal:8642", 200), (_LISTED, 200), (_UNLISTED, 400)):
        assert client.get("/api/v1/health", headers={"Host": host}).status_code == status, host


@pytest.mark.parametrize(
    "entry",
    [
        "https://dash.example.com",
        "dash.example.com:8642",
        "dash.example.com/",
        "dash example.com",
        "user@dash.example.com",
        "*",
        "*.example.com",
        ".example.com",
        "dash..example.com",
        "[::1]",
        "bücher.example",
    ],
)
def test_an_allowed_host_must_be_a_plain_name(monkeypatch: pytest.MonkeyPatch, entry: str) -> None:
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", "sqlite:///unused")
    monkeypatch.setenv(_VARIABLE, f"{_LISTED},{entry}")

    with pytest.raises(ValidationError, match="invalid allowed host"):
        load_settings()


def test_an_empty_allowed_host_is_rejected() -> None:
    with pytest.raises(ValidationError, match="invalid allowed host"):
        PlatformSettings(dsn="sqlite:///unused", allowed_hosts=[""])
