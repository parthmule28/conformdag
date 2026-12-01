"""Export the live platform app's complete OpenAPI document for code generation."""

from __future__ import annotations

import json
import sys
from typing import NoReturn


def _deny_external_io(event: str, _arguments: tuple[object, ...]) -> None:
    """Fail if schema construction attempts a database or network operation."""
    if event in {
        "socket.bind",
        "socket.connect",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "sqlite3.connect",
    }:
        raise RuntimeError(f"OpenAPI export attempted prohibited external I/O: {event}")


def _worker() -> None:
    """Build the app with inert settings and serialize its actual OpenAPI schema."""
    sys.addaudithook(_deny_external_io)

    from sqlalchemy.orm import Session, sessionmaker

    from conformdag.platform.app import PlatformSettings, create_app

    settings = PlatformSettings(
        dsn="sqlite+pysqlite:///:memory:",
        admin_token=None,
        workspace=None,
    )
    app = create_app(sessionmaker[Session](bind=None), settings, workspace_path=None)
    document = app.openapi()
    raw = json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    sys.stdout.buffer.write(raw.encode("utf-8"))


def _usage_error() -> NoReturn:
    raise SystemExit("usage: export_openapi.py --worker")


def main() -> None:
    """Run only as the isolated child process managed by api_types.py."""
    if sys.argv[1:] != ["--worker"]:
        _usage_error()
    _worker()


if __name__ == "__main__":
    main()
