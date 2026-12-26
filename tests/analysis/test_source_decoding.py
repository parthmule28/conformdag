"""Sources are decoded as Python decodes them; the interpreter is the reference."""

import hashlib
from pathlib import Path

import pytest

from conformdag.analysis import ParseIssueCode, discover_python_files

BOM = b"\xef\xbb\xbf"

READABLE = {
    "utf-8": b"X = 'caf\xc3\xa9'\n",
    "byte order mark": BOM + b"X = 'caf\xc3\xa9'\n",
    "byte order mark and cookie": BOM + b"# coding: utf-8\nX = 'caf\xc3\xa9'\n",
    "cookie on the first line": b"# -*- coding: latin-1 -*-\nX = 'caf\xe9'\n",
    "cookie after a shebang": b"#!/usr/bin/env python\n# coding: cp1252\nX = '\x80'\n",
    "cookie with Windows line ends": b"# coding: latin-1\r\nX = 'caf\xe9'\r\n",
    "cookie with lone carriage returns": b"#!/x\r# coding: latin-1\rX = 'caf\xe9'\r",
    "non-UTF-8 comment above the cookie": b"# \xe9\n# coding: latin-1\nX = 'caf\xe9'\n",
    "latin-1 cookie over UTF-8 bytes": b"# coding: latin-1\nX = 'caf\xc3\xa9'\n",
    "cookie on the third line is only a comment": b"#\n#\n# coding: latin-1\nX = 'caf\xc3\xa9'\n",
    "separators that do not end a line": b"# a\x0bb\n\x0c\nX = 'a\x0cb\xe2\x80\xa8c'\n",
}

UNREADABLE = {
    "no cookie": b"X = 'caf\xe9'\n",
    "cookie on the third line": b"#\n#\n# coding: latin-1\nX = 'caf\xe9'\n",
    "unknown codec": b"# coding: nope\nX = 1\n",
    "codec that is not for text": b"# coding: base64\nX = 1\n",
    "ascii cookie over a high byte": b"# coding: ascii\nX = 'caf\xc3\xa9'\n",
    "byte order mark with another cookie": BOM + b"# coding: latin-1\nX = 1\n",
    "codec that yields a lone surrogate": b"# coding: raw_unicode_escape\nX = '\\ud800'\n",
    "byte the codec does not define": b"# coding: cp1252\nX = '\x81'\n",
}


def _value_of_x(source: bytes | str) -> object:
    namespace: dict[str, object] = {}
    exec(compile(source, "source.py", "exec"), namespace)  # noqa: S102 - fixed test sources
    return namespace["X"]


@pytest.mark.parametrize("data", READABLE.values(), ids=READABLE.keys())
def test_a_source_python_runs_is_read_as_python_reads_it(tmp_path: Path, data: bytes) -> None:
    (tmp_path / "source.py").write_bytes(data)

    files, issues = discover_python_files(tmp_path, ["*.py"])

    assert issues == []
    assert _value_of_x(files[0].content) == _value_of_x(data)
    assert "\r" not in files[0].content and not files[0].content.startswith("\ufeff")


@pytest.mark.parametrize("data", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_a_source_python_cannot_decode_is_an_issue_for_that_file_alone(tmp_path: Path, data: bytes) -> None:
    with pytest.raises((SyntaxError, ValueError)):
        compile(data, "bad.py", "exec")
    (tmp_path / "bad.py").write_bytes(data)
    (tmp_path / "good.py").write_text("X = 1\n", encoding="utf-8")

    files, issues = discover_python_files(tmp_path, ["*.py"])

    assert [source.relative_path for source in files] == ["good.py"]
    assert [(issue.path, issue.code) for issue in issues] == [("bad.py", ParseIssueCode.INVALID_SOURCE)]


def test_content_and_hash_follow_the_text_not_how_it_is_stored(tmp_path: Path) -> None:
    text = "X = 'café'\nY = 2\n"
    variants = {
        "plain.py": text.encode("utf-8"),
        "bom.py": BOM + text.encode("utf-8"),
        "crlf.py": text.replace("\n", "\r\n").encode("utf-8"),
        "latin.py": f"# coding: latin-1\n{text}".encode("latin-1"),
    }
    for name, data in variants.items():
        (tmp_path / name).write_bytes(data)

    files, _ = discover_python_files(tmp_path, ["*.py"])
    by_name = {source.relative_path: source for source in files}

    assert by_name["plain.py"].content == by_name["bom.py"].content == by_name["crlf.py"].content == text
    assert by_name["plain.py"].content_hash == hashlib.sha256(variants["plain.py"]).hexdigest()
    assert by_name["bom.py"].content_hash == by_name["crlf.py"].content_hash == by_name["plain.py"].content_hash
    assert by_name["latin.py"].content_hash == hashlib.sha256(f"# coding: latin-1\n{text}".encode()).hexdigest()
