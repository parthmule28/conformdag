"""A service that cannot be reached, is silent or fails is reported as one error with exit code 2."""

import socket
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from invalid_input_support import assert_one_error
from typer.testing import CliRunner, Result

from conformdag.cli import app

_KEY = "provider-key-value"


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture(name="closed_url")
def closed_url_fixture() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


@pytest.fixture(name="silent_url")
def silent_url_fixture() -> Iterator[str]:
    """A port that accepts connections and never answers."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"


@pytest.fixture(name="answering")
def answering_fixture() -> Iterator[Callable[[int, str], str]]:
    """Start a server giving one answer; ``{authorization}`` in the body echoes the request header."""
    servers: list[ThreadingHTTPServer] = []

    def start(status: int, body: str) -> str:
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body.replace("{authorization}", self.headers.get("Authorization", "")).encode())

            def log_message(self, format: str, *args: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _run_agent_with_verifier(root: Path, monkeypatch: pytest.MonkeyPatch, base_url: str, key: str = _KEY) -> Result:
    monkeypatch.setenv("CONFORMDAG_AGENT_BASE_URL", base_url)
    monkeypatch.setenv("CONFORMDAG_AGENT_MODEL", "m")
    monkeypatch.setenv("CONFORMDAG_MODEL_API_KEY", key)
    monkeypatch.delenv("CONFORMDAG_AGENT_API_KEY_ENV", raising=False)
    return CliRunner().invoke(app, ["agent", "run", "--path", str(root)])


def _netloc(url: str) -> str:
    return url.removeprefix("http://")


def _assert_one_line(result: Result, expected: str) -> None:
    assert_one_error(result, expected)
    assert result.stderr.count("\n") == 1, result.stderr


def test_agent_run_reports_an_unreachable_verifier(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_url: str
) -> None:
    result = _run_agent_with_verifier(build_repository(tmp_path / "repo"), monkeypatch, closed_url)

    _assert_one_line(result, f"verifier request to {_netloc(closed_url)} failed: [Errno 111] Connection refused")


def test_agent_run_reports_a_verifier_that_does_not_answer(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, silent_url: str
) -> None:
    monkeypatch.setattr("conformdag.agent.verifier.REQUEST_TIMEOUT", 0.5)

    result = _run_agent_with_verifier(build_repository(tmp_path / "repo"), monkeypatch, silent_url)

    _assert_one_line(result, f"verifier request to {_netloc(silent_url)} failed: timed out")


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        pytest.param(500, "rejected {authorization}", "failed: HTTP 500", id="server-error"),
        pytest.param(401, "bad key {authorization}", "failed: HTTP 401", id="unauthorized"),
        pytest.param(200, "<html>{authorization}</html>", "verifier response is not JSON", id="not-json"),
    ],
)
def test_agent_run_reports_a_verifier_answer_it_cannot_use(
    build_repository: Callable[[Path], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answering: Callable[[int, str], str],
    status: int,
    body: str,
    expected: str,
) -> None:
    result = _run_agent_with_verifier(build_repository(tmp_path / "repo"), monkeypatch, answering(status, body))

    _assert_one_line(result, expected)
    assert _KEY not in result.stderr


def test_agent_run_does_not_repeat_an_api_key_that_cannot_be_sent(
    build_repository: Callable[[Path], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answering: Callable[[int, str], str],
) -> None:
    # The library's error quotes the header. The colon keeps the check independent of redaction.
    result = _run_agent_with_verifier(
        build_repository(tmp_path / "repo"), monkeypatch, answering(200, "{}"), key=f"sk:{_KEY}\n"
    )

    _assert_one_line(result, "check the API key")
    assert _KEY not in result.stderr


@pytest.mark.parametrize(
    "base_url",
    [
        pytest.param("http://127.0.0.1:port", id="bad-port"),
        # The library's error would quote the start of the password.
        pytest.param("http://user:url-password/x@127.0.0.1/v1", id="slash-in-password"),
    ],
)
def test_agent_run_reports_an_unusable_verifier_url(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base_url: str
) -> None:
    result = _run_agent_with_verifier(build_repository(tmp_path / "repo"), monkeypatch, base_url)

    _assert_one_line(result, "verifier base URL or API key is not usable")
    assert "url-password" not in result.stderr
