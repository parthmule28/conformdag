"""Commands leave existing files and stored state alone when they should not proceed."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from conformdag.cli import app


@pytest.mark.parametrize(
    ("name", "written"), [("conformdag.yaml", "config_version"), (".conformdag/.gitignore", "semantic-cache.json")]
)
def test_init_keeps_an_existing_file_unless_forced(tmp_path: Path, name: str, written: str) -> None:
    target = tmp_path / name
    target.parent.mkdir(exist_ok=True)
    target.write_text("# mine\n", encoding="utf-8")

    kept = CliRunner().invoke(app, ["init", "--path", str(tmp_path)])

    assert kept.exit_code == 0
    assert f"skipped {target.resolve()}" in kept.stdout.splitlines()
    assert target.read_text(encoding="utf-8") == "# mine\n"

    forced = CliRunner().invoke(app, ["init", "--path", str(tmp_path), "--force"])

    assert forced.exit_code == 0
    assert written in target.read_text(encoding="utf-8")


def test_baseline_set_without_an_admin_token_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conformdag.platform.db import RepositoryRow, ScanRow, initialize_session_factory

    dsn = f"sqlite:///{tmp_path / 'platform.db'}"
    monkeypatch.setenv("CONFORMDAG_PLATFORM_DSN", dsn)
    monkeypatch.delenv("CONFORMDAG_PLATFORM_TOKEN", raising=False)
    factory = initialize_session_factory(dsn)
    with factory() as session:
        session.add(RepositoryRow(id="repo1", name="core-dags", path=str(tmp_path)))
        session.add(ScanRow(id="scan1", repository_id="repo1", status="succeeded", complete=True))
        session.commit()

    result = CliRunner().invoke(app, ["baseline", "set", "scan1"])

    assert result.exit_code == 2
    assert result.stderr == "error: platform admin token is not configured; mutations are disabled\n"
    with factory() as session:
        repository = session.get(RepositoryRow, "repo1")
        assert repository is not None and repository.baseline_scan_id is None


def test_doctor_fails_without_a_project_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CONFORMDAG_PLATFORM_DSN", raising=False)

    result = CliRunner().invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert "FAIL config: config file not found" in " ".join(result.stdout.split())
