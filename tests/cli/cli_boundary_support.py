"""Shared helpers for the CLI tests of what a scanned repository may decide."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from typer.testing import CliRunner, Result

from conformdag.cli import app

KEY_NAME = "CONFORMDAG_MODEL_API_KEY"
CALLER_KEY = "caller-key-value"
_ANSWER = {"status": "PASS", "evidence": "evidence", "explanation": "explanation", "confidence": "high"}
_PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
ISOLATED_NAMES = (KEY_NAME, *_PROXY_NAMES)


@dataclass
class ProviderStub:
    """A loopback model provider that answers every request and records its ``Authorization`` header."""

    url: str
    authorizations: list[str | None] = field(default_factory=list[str | None])


def _handler(authorizations: list[str | None]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("content-length", 0)))
            authorizations.append(self.headers.get("Authorization"))
            body = json.dumps({"choices": [{"message": {"content": json.dumps(_ANSWER)}}]}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return Handler


def serve_provider() -> Iterator[ProviderStub]:
    """Run one provider stub for the duration of a fixture."""
    authorizations: list[str | None] = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(authorizations))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield ProviderStub(f"http://127.0.0.1:{server.server_address[1]}/v1", authorizations)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def invoke(*arguments: str, width: str = "300") -> Result:
    return CliRunner().invoke(app, list(arguments), env={"COLUMNS": width})


def assert_scanned(result: Result) -> None:
    """The scan ran to the end. Exit 1 reports the repository's own violations."""
    assert result.exit_code in (0, 1), result.stderr
    assert json.loads(result.stdout)["complete"] is True


def notes(result: Result) -> str:
    """Stderr without the closing scan summary."""
    lines = result.stderr.splitlines(keepends=True)
    assert lines and lines[-1].startswith("scan "), result.stderr
    return "".join(lines[:-1])
