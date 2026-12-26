"""Which ``scan.include`` patterns discovery accepts."""

from pathlib import Path

import pytest

from conformdag.analysis import discover_python_files


def test_an_absolute_include_pattern_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="scan.include pattern must be relative"):
        discover_python_files(tmp_path, ["dags/*.py", str(tmp_path / "*.py")])


def test_a_pattern_that_leaves_the_repository_is_ignored(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "inside.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "outside.py").write_text("x = 1\n", encoding="utf-8")

    files, issues = discover_python_files(root, ["../*.py", "*.py"])

    assert [item.relative_path for item in files] == ["inside.py"]
    assert issues == []
