"""Invalid input is reported as one error with exit code 2."""

from pathlib import Path

from invalid_input_support import assert_one_error
from typer.testing import CliRunner

from conformdag.cli import app


def test_policy_hash_reports_a_document_that_is_not_utf8(tmp_path: Path) -> None:
    document = tmp_path / "standard.md"
    document.write_bytes(b"\xff\xfe\x00")

    result = CliRunner().invoke(app, ["policy", "hash", str(document)])

    assert_one_error(result, f"cannot read document {document}", "utf-8")
