"""An unusable workspace file is invalid input, and the answer does not repeat the file."""

from pathlib import Path
from typing import cast

import httpx
import pytest
from fastapi.testclient import TestClient
from platform_api_support import as_httpx

# Stand-ins that no redaction pattern recognises on their own.
_SECRETS = ["database-password-value", "provider-key-value", "github-token-value"]


def _load(client: TestClient, path: str) -> httpx.Response:
    return as_httpx(client).post(
        "/api/v1/workspace/load", json={"path": path}, headers={"Authorization": "Bearer secret-token"}
    )


def _detail(response: httpx.Response) -> str:
    assert response.status_code == 422, response.text
    return cast("str", response.json()["detail"])


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param(None, "workspace file not found: ", id="missing"),
        pytest.param(b"\xff\xfe\x00", "cannot read workspace file ", id="not-utf8"),
        pytest.param(b"repositories: [\n", "ws.yaml, line 2, column 1", id="bad-syntax"),
        pytest.param(b"- a\n", "must contain a YAML mapping", id="not-a-mapping"),
        pytest.param(b"repositories: 3\n", "Input should be a valid list", id="wrong-type"),
        pytest.param(
            b"repositories:\n  - {name: a, path: gone}\n",
            "repository a: registered path does not exist: ",
            id="entry-missing",
        ),
        pytest.param(
            b"repositories:\n  - {name: a, path: loop}\n",
            "repository a: cannot read registered path: ",
            id="entry-symlink-loop",
        ),
        pytest.param(
            b"policy_packs:\n  - {name: p, path: " + b"a" * 300 + b"}\n",
            "policy pack p: cannot read registered path: ",
            id="entry-name-too-long",
        ),
    ],
)
def test_an_unusable_workspace_file_is_422(
    client: TestClient, tmp_path: Path, content: bytes | None, expected: str
) -> None:
    (tmp_path / "loop").symlink_to("loop")
    path = tmp_path / "ws.yaml"
    if content is not None:
        path.write_bytes(content)

    assert expected in _detail(_load(client, str(path)))


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        pytest.param(".", "workspace file not found: ", id="folder"),
        pytest.param("loop", "cannot read workspace file ", id="symlink-loop"),
        pytest.param("a" * 300, "cannot read workspace file ", id="name-too-long"),
        pytest.param("a\x00b", "cannot read workspace file ", id="nul-byte"),
    ],
)
def test_a_workspace_path_that_cannot_be_read_is_422(
    client: TestClient, tmp_path: Path, name: str, expected: str
) -> None:
    (tmp_path / "loop").symlink_to("loop")

    assert expected in _detail(_load(client, f"{tmp_path}/{name}"))


@pytest.mark.parametrize("secret", _SECRETS)
@pytest.mark.parametrize(
    "content",
    [
        pytest.param("key: {}: : x\n", id="syntax-error-on-the-line"),
        pytest.param("key: *{}\n", id="undefined-alias"),
        pytest.param("key: !{} x\n", id="unknown-tag"),
        pytest.param("key: !!int {}\n", id="tag-that-fails-to-construct"),
        pytest.param("key: {}\n", id="unknown-setting"),
        pytest.param("repositories: {}\n", id="wrong-type"),
    ],
)
def test_the_answer_does_not_repeat_the_file(client: TestClient, tmp_path: Path, content: str, secret: str) -> None:
    path = tmp_path / "ws.yaml"
    path.write_text(content.format(secret), encoding="utf-8")

    detail = _detail(_load(client, str(path)))

    # An `!!int` error drops the separators from the value.
    assert secret not in detail
    assert secret.replace("-", "") not in detail


def test_credentials_in_a_reported_path_are_redacted(client: TestClient, tmp_path: Path) -> None:
    detail = _detail(_load(client, f"{tmp_path}/password=database-password-value.yaml"))

    assert "[REDACTED]" in detail
    assert "database-password-value" not in detail
