"""Which paths a pattern selects, and what happens to files that discovery cannot use."""

from collections.abc import Callable
from io import IOBase
from pathlib import Path
from typing import Any, cast

import pytest

from conformdag.analysis.discovery import discover_python_files, matches_exclude
from conformdag.analysis.models import ParseIssueCode
from conformdag.scan import scan_repository


def _write(root: Path, relative: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("value = 1\n", encoding="utf-8")
    return path


def _write_invalid_utf8_path(root: Path, relative: bytes, content: bytes = b"value = 1\n") -> Path:
    path = root / relative.decode("utf-8", "surrogateescape")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    except OSError as exc:
        pytest.skip(f"file system does not support invalid UTF-8 path names: {exc}")
    return path


def _refuse_to_open(monkeypatch: pytest.MonkeyPatch, locked: Path) -> None:
    original = cast(Callable[..., IOBase], Path.open)

    def open_unless_locked(path: Path, *args: Any, **kwargs: Any) -> IOBase:
        if path == locked:
            raise PermissionError(13, "Permission denied")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_unless_locked)


@pytest.mark.parametrize(
    ("pattern", "path", "excluded"),
    [
        ("dags/*.py", "dags/a.py", True),
        ("dags/*.py", "dags/nested/a.py", False),
        ("dags/?.py", "dags/a.py", True),
        ("dags/?.py", "dags/ab.py", False),
        ("dags?a.py", "dags/a.py", False),
        ("dags/a.py", "dags/abpy", False),
        ("dags/**", "dags/nested/deep/a.py", True),
        ("**skip.py", "a/b/myskip.py", True),
        ("**/skip.py", "skip.py", True),
        ("**/skip.py", "a/b/skip.py", True),
        ("**/skip.py", "a/b/myskip.py", False),
        ("./dags/a.py", "dags/a.py", True),
    ],
)
def test_an_exclude_pattern_matches_within_or_across_directories(pattern: str, path: str, excluded: bool) -> None:
    assert matches_exclude(path, [pattern]) is excluded


def test_links_that_point_at_each_other_are_reported_and_other_files_are_read(tmp_path: Path) -> None:
    _write(tmp_path, "dags/good.py")
    (tmp_path / "dags/a.py").symlink_to("b.py")
    (tmp_path / "dags/b.py").symlink_to("a.py")

    files, issues = discover_python_files(tmp_path, ["dags/*.py"])

    assert [item.relative_path for item in files] == ["dags/good.py"]
    assert sorted((issue.path, issue.code) for issue in issues) == [
        ("dags/a.py", ParseIssueCode.SYMLINK_RESOLUTION_ERROR),
        ("dags/b.py", ParseIssueCode.SYMLINK_RESOLUTION_ERROR),
    ]


def test_a_path_matched_by_two_include_patterns_is_reported_once(tmp_path: Path) -> None:
    target = _write(tmp_path, "dags/target.py")
    (tmp_path / "dags/link.py").symlink_to(target)

    files, issues = discover_python_files(tmp_path, ["dags/*.py", "**/*.py"])

    assert [item.relative_path for item in files] == ["dags/target.py"]
    assert [(issue.path, issue.code) for issue in issues] == [("dags/link.py", ParseIssueCode.SYMLINK_EXCLUDED)]


def test_a_directory_named_like_a_module_is_not_read(tmp_path: Path) -> None:
    (tmp_path / "dags/package.py").mkdir(parents=True)

    assert discover_python_files(tmp_path, ["dags/*.py"]) == ([], [])


def test_invalid_utf8_file_and_folder_names_are_reported_and_skipped(tmp_path: Path) -> None:
    good = _write(tmp_path, "dags/good.py")
    _write_invalid_utf8_path(tmp_path, b"dags/caf\xe9.py")
    _write_invalid_utf8_path(tmp_path, b"dags/folder-\xff/child.py")

    files, issues = discover_python_files(tmp_path, ["dags/**/*.py"])

    assert [item.path for item in files] == [good]
    assert [(issue.path, issue.code, issue.message) for issue in issues] == [
        (
            r"dags/caf\xe9.py",
            "INVALID_PATH_ENCODING",
            r"the name of dags/caf\xe9.py is not valid UTF-8; rename the file or its folder",
        ),
        (
            r"dags/folder-\xff/child.py",
            "INVALID_PATH_ENCODING",
            r"the name of dags/folder-\xff/child.py is not valid UTF-8; rename the file or its folder",
        ),
    ]


def test_excluded_folder_with_an_invalid_utf8_name_does_not_create_an_issue(tmp_path: Path) -> None:
    _write_invalid_utf8_path(tmp_path, b"dags/ignored-\xff/child.py")

    files, issues = discover_python_files(tmp_path, ["dags/**/*.py"], ["dags/ignored-*/**"])

    assert files == []
    assert issues == []


def test_an_include_pattern_reads_nothing_outside_the_repository(tmp_path: Path) -> None:
    _write(tmp_path, "sibling/outside.py")
    repository = tmp_path / "repository"
    repository.mkdir()

    files, _ = discover_python_files(repository, ["../sibling/*.py"])

    assert files == []


def test_a_scan_with_an_unreadable_file_is_incomplete_and_reads_the_rest(
    tmp_path: Path, build_repository: Callable[[Path], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = build_repository(tmp_path / "repo").resolve()
    _refuse_to_open(monkeypatch, _write(repository, "dags/locked.py"))

    report = scan_repository(repository)

    assert report.complete is False
    assert report.files_scanned == [Path("dags/violations.py")]
    assert [(issue.code, issue.path, issue.fatal) for issue in report.issues] == [
        ("READ_ERROR", Path("dags/locked.py"), True)
    ]
