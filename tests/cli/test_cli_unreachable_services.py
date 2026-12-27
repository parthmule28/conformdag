"""A service that cannot be reached, is silent or fails is reported as one error with exit code 2."""

import functools
import socket
import subprocess
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from invalid_input_support import assert_one_error
from typer.testing import CliRunner, Result

from conformdag.agent import PrClient
from conformdag.cli import app

_KEY = "provider-key-value"
_TOKEN = "github-token-value"


@pytest.fixture(autouse=True)
def own_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep these runs from reading or writing the developer's own verdict cache."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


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

    _assert_one_line(result, f"verifier request to {_netloc(closed_url)} failed:")
    assert "Connection refused" in result.stderr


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
    ("base_url", "message"),
    [
        pytest.param(
            "http://127.0.0.1:port",
            "CONFORMDAG_AGENT_BASE_URL: base URL has an invalid port",
            id="bad-port",
        ),
        pytest.param(
            "http://user:url-password/x@127.0.0.1/v1",
            "CONFORMDAG_AGENT_BASE_URL: base URL has an invalid port",
            id="malformed-authority",
        ),
    ],
)
def test_agent_run_reports_an_unusable_verifier_url(
    build_repository: Callable[[Path], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
    message: str,
) -> None:
    result = _run_agent_with_verifier(build_repository(tmp_path / "repo"), monkeypatch, base_url)

    _assert_one_line(result, message)
    assert "url-password" not in result.stderr


def _with_remote(root: Path) -> Path:
    """Commit the repository and give it a local remote to push to."""
    remote = root.parent / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True, capture_output=True)
    for arguments in (
        ["init", "-q"],
        ["config", "user.email", "agent@example.com"],
        ["config", "user.name", "ConformDAG Agent"],
        ["add", "-A"],
        ["commit", "-q", "-m", "baseline"],
        ["remote", "add", "origin", str(remote)],
    ):
        subprocess.run(["git", *arguments], cwd=root, check=True, capture_output=True)
    return root


def _run_agent_opening_a_pr(
    root: Path, monkeypatch: pytest.MonkeyPatch, api_url: str, token: str = _TOKEN, repo: str = "acme/repo"
) -> Result:
    monkeypatch.setenv("CONFORMDAG_GITHUB_TOKEN", token)
    monkeypatch.setenv("CONFORMDAG_GITHUB_REPO", repo)
    monkeypatch.setattr("conformdag.agent.PrClient", functools.partial(PrClient, api_url=api_url))
    return CliRunner().invoke(app, ["agent", "run", "--path", str(_with_remote(root)), "--no-verifier", "--open-pr"])


def test_agent_run_reports_github_it_cannot_reach(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_url: str
) -> None:
    result = _run_agent_opening_a_pr(build_repository(tmp_path / "repo"), monkeypatch, closed_url)

    _assert_one_line(result, "PR creation failed after pushing conformdag/fix")
    assert "Connection refused" in result.stderr


def test_agent_run_reports_github_that_does_not_answer(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, silent_url: str
) -> None:
    monkeypatch.setattr("conformdag.agent.pr.REQUEST_TIMEOUT", 0.5)

    result = _run_agent_opening_a_pr(build_repository(tmp_path / "repo"), monkeypatch, silent_url)

    _assert_one_line(result, "PR creation failed after pushing conformdag/fix")
    assert result.stderr.endswith(": timed out\n"), result.stderr


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        pytest.param(500, "rejected {authorization}", "PR creation failed (500)", id="server-error"),
        pytest.param(500, f"rejected {_TOKEN}", "PR creation failed (500)", id="server-error-with-token"),
        pytest.param(201, "<html>{authorization}</html>", "without a pull request URL", id="not-json"),
        pytest.param(201, "{}", "without a pull request URL", id="no-url"),
        pytest.param(201, "[]", "without a pull request URL", id="not-an-object"),
        pytest.param(201, '{"html_url": null}', "without a pull request URL", id="null-url"),
    ],
)
def test_agent_run_reports_a_github_answer_it_cannot_use(
    build_repository: Callable[[Path], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answering: Callable[[int, str], str],
    status: int,
    body: str,
    expected: str,
) -> None:
    result = _run_agent_opening_a_pr(build_repository(tmp_path / "repo"), monkeypatch, answering(status, body))

    _assert_one_line(result, expected)
    assert _TOKEN not in result.stderr


def test_agent_run_does_not_repeat_a_token_that_cannot_be_sent(
    build_repository: Callable[[Path], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answering: Callable[[int, str], str],
) -> None:
    # The library's error quotes the header. The colon keeps the check independent of redaction.
    result = _run_agent_opening_a_pr(
        build_repository(tmp_path / "repo"), monkeypatch, answering(201, "{}"), token=f"tok:{_TOKEN}\n"
    )

    _assert_one_line(result, "check the GitHub token")
    assert _TOKEN not in result.stderr


def test_agent_run_reports_an_unusable_repository_name(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_url: str
) -> None:
    result = _run_agent_opening_a_pr(build_repository(tmp_path / "repo"), monkeypatch, closed_url, repo="acme/repo\n")

    _assert_one_line(result, "repository name or token is not usable")
