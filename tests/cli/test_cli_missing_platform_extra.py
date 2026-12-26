"""Commands that need the platform extra say so when it is not installed."""

import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conformdag.cli import app


@pytest.mark.parametrize(
    ("module", "command", "exit_code", "stream"),
    [
        pytest.param("uvicorn", ["serve"], 2, "stderr", id="serve"),
        pytest.param("conformdag.platform.worker", ["worker"], 2, "stderr", id="worker"),
        pytest.param("sqlalchemy.exc", ["baseline", "set", "scan1"], 2, "stderr", id="baseline_set"),
        pytest.param("sqlalchemy", ["doctor"], 1, "stdout", id="doctor_with_a_database_configured"),
    ],
)
def test_the_command_names_the_missing_extra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str, command: list[str], exit_code: int, stream: str
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", f"sqlite:///{tmp_path / 'platform.db'}")
    monkeypatch.setitem(sys.modules, module, None)

    result = CliRunner().invoke(app, command)

    assert result.exit_code == exit_code
    output = result.stdout if stream == "stdout" else result.stderr
    assert "platform extra is not installed" in " ".join(output.split())
