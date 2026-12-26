"""Edit spans and diffs use the parser's positions and git's lines."""

from conformdag.fixing.specs import EditSpan, apply_spans, render_unified_diff


def test_only_the_parser_line_ends_count_as_lines() -> None:
    source = "# a\x0bb\x1cc\x85d\u2028e\n\x0c\nx = 1\n"

    updated = apply_spans(source, [EditSpan(3, 4, 3, 5, "2")])

    assert updated == "# a\x0bb\x1cc\x85d\u2028e\n\x0c\nx = 2\n"


def test_columns_are_utf_8_bytes_as_the_parser_reports_them() -> None:
    # `True` is bytes 12 to 16 of this line, but characters 11 to 15.
    source = "x = f('é', True )\n"

    updated = apply_spans(source, [EditSpan(1, 12, 1, 16, "False")])

    assert updated == "x = f('é', False )\n"


def test_inserted_lines_take_the_line_end_above_them() -> None:
    source = "a = 1\r\nb = 2\nc = 3\rd = 4\n"
    added = "x = 0\n"

    updated = apply_spans(source, [EditSpan(line, 0, line, 0, added) for line in (1, 2, 3, 4)])

    assert updated == "x = 0\r\na = 1\r\nx = 0\r\nb = 2\nx = 0\nc = 3\rx = 0\rd = 4\n"


def test_a_byte_order_mark_stays_first_and_takes_no_column() -> None:
    source = "\ufeffa = 1\n"

    assert apply_spans(source, [EditSpan(1, 0, 1, 0, "x = 0\n")]) == "\ufeffx = 0\na = 1\n"
    assert apply_spans(source, [EditSpan(1, 4, 1, 5, "2")]) == "\ufeffa = 2\n"


def test_a_missing_final_newline_is_marked_in_the_diff() -> None:
    diff = render_unified_diff("f.py", "a\nb", "a\nc")

    assert diff.split("\n")[2:] == [
        "@@ -1,2 +1,2 @@",
        " a",
        "-b",
        "\\ No newline at end of file",
        "+c",
        "\\ No newline at end of file",
        "",
    ]


def test_a_diff_line_ends_at_a_newline_only() -> None:
    diff = render_unified_diff("f.py", "a\x0cb\rc\r\n", "a\x0cb\rd\r\n")

    assert diff == "--- a/f.py\n+++ b/f.py\n@@ -1 +1 @@\n-a\x0cb\rc\r\n+a\x0cb\rd\r\n"
