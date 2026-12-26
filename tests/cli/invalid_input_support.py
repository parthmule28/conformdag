"""Shared assertion for commands that must report a problem instead of failing."""

from typer.testing import Result


def assert_one_error(result: Result, *expected: str) -> None:
    """The command exits 2 with one ``error:`` on stderr, nothing on stdout and no traceback."""
    # An unhandled exception shows here as itself; a deliberate exit shows as SystemExit.
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == 2, result.stderr
    assert result.stdout == ""
    assert result.stderr.startswith("error: "), result.stderr
    assert result.stderr.count("error: ") == 1, result.stderr
    assert "Traceback" not in result.stderr
    for text in expected:
        assert text in result.stderr
