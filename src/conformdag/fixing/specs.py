"""Structured edit specs, span application, and unified diff rendering."""

from __future__ import annotations

import io
from dataclasses import dataclass
from difflib import diff_bytes, unified_diff

_BYTE_ORDER_MARK = "\ufeff"


@dataclass(frozen=True, order=True)
class EditSpan:
    """A zero-width insertion or range replacement at exact source coordinates.

    Attributes:
        start_line: 1-based start line of the edited range.
        start_col: 0-based start column in UTF-8 bytes, as ``ast`` reports it.
        end_line: 1-based end line of the edited range (exclusive when zero-width).
        end_col: 0-based end column in UTF-8 bytes.
        replacement: Source text inserted over the range. Its ``\\n`` become the line end in use there.
    """

    start_line: int
    start_col: int
    end_line: int
    end_col: int
    replacement: str


def source_lines(text: str) -> list[str]:
    """Split source into lines where Python's parser ends them, keeping each line's end.

    ``str.splitlines`` also splits at form feeds and other characters the parser does not.
    """
    return io.StringIO(text, newline="").readlines()


def character_column(line: str, byte_column: int) -> int:
    """Convert a column in UTF-8 bytes, as ``ast`` and ``EditSpan`` count it, to one in characters."""
    encoded = line.encode("utf-8")
    return len(encoded[:byte_column].decode("utf-8", "ignore")) + max(byte_column - len(encoded), 0)


def _offset(lines: list[str], line: int, col: int) -> int:
    if line < 1 or line > len(lines):
        raise ValueError(f"edit span line {line} outside source")
    return sum(len(text) for text in lines[: line - 1]) + character_column(lines[line - 1], col)


def _line_end(lines: list[str], line: int) -> str:
    """Return the end of the line above ``line``, or of the first line at the top, for text inserted there."""
    above = lines[max(line - 2, 0)]
    return above[len(above.rstrip("\r\n")) :] or "\n"


def apply_spans(source: str, spans: list[EditSpan]) -> str:
    """Apply non-overlapping edit spans to source, highest position first.

    Args:
        source: The complete original file content, with or without a byte order mark
            and with any line ends. Everything outside the spans is kept as it is.
        spans: Structured edit specs computed against ``source`` coordinates.
            Identical duplicate spans are applied once.

    Returns:
        The new file content with every span applied.

    Raises:
        ValueError: If any span references a line outside the source, or if
            two distinct spans share coordinates or have overlapping ranges.
    """
    ordered = sorted(spans)
    unique = [span for index, span in enumerate(ordered) if index == 0 or span != ordered[index - 1]]
    for left, right in zip(unique, unique[1:], strict=False):
        left_bounds = (left.start_line, left.start_col, left.end_line, left.end_col)
        right_bounds = (right.start_line, right.start_col, right.end_line, right.end_col)
        if left_bounds == right_bounds:
            raise ValueError(
                "conflicting edit spans: distinct edits share coordinates "
                f"{left.start_line}:{left.start_col}-{left.end_line}:{left.end_col}"
            )
        if (right.start_line, right.start_col) < (left.end_line, left.end_col):
            raise ValueError(
                "conflicting edit spans: overlapping edit spans "
                f"{left.start_line}:{left.start_col}-{left.end_line}:{left.end_col} and "
                f"{right.start_line}:{right.start_col}-{right.end_line}:{right.end_col}"
            )
    body = source.removeprefix(_BYTE_ORDER_MARK)
    lines = source_lines(body)
    result = body
    for span in reversed(unique):
        start = _offset(lines, span.start_line, span.start_col)
        end = _offset(lines, span.end_line, span.end_col)
        replacement = span.replacement.replace("\n", _line_end(lines, span.start_line))
        result = result[:start] + replacement + result[end:]
    return source[: len(source) - len(body)] + result


def render_diff_bytes(path: str, original: bytes, updated: bytes) -> bytes:
    """Render the unified diff of one file's bytes in the form ``git apply`` reads.

    A diff's lines end at ``\\n`` only. That is git's rule, not the parser's, so a lone
    carriage return stays inside its line and a missing final newline is marked.
    """
    name = path.encode("utf-8", "surrogateescape")
    diff = diff_bytes(
        unified_diff,
        io.BytesIO(original).readlines(),
        io.BytesIO(updated).readlines(),
        fromfile=b"a/" + name,
        tofile=b"b/" + name,
    )
    return b"".join(line if line.endswith(b"\n") else line + b"\n\\ No newline at end of file\n" for line in diff)


def render_unified_diff(path: str, original: str, updated: str) -> str:
    """Render a deterministic unified diff for one file.

    Args:
        path: Repository-relative path used in the diff headers.
        original: The file content before the edit.
        updated: The file content after the edit.

    Returns:
        A unified diff with ``a/<path>`` and ``b/<path>`` headers.
    """
    diff = render_diff_bytes(path, original.encode("utf-8"), updated.encode("utf-8"))
    return diff.decode("utf-8", "surrogateescape")
