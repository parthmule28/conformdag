"""Canonical, dependency-free credential redaction primitives."""

from __future__ import annotations

import re

CREDENTIAL_NAME_MARKERS: tuple[str, ...] = (
    "password",
    "passwd",
    "token",
    "secret",
    "api_key",
    "apikey",
    "credential",
)

# None of these goes back over text it has read (``*+``, ``(?>...)``), so that the time to redact
# a long word or a long line grows with its length and not with the square of it.
_NAME = r"[A-Za-z_][A-Za-z0-9_.-]*+"
_SEPARATOR = r"\s*+[:=]\s*+"
_VALUE = (
    r"(?P<value>\[REDACTED\][^\s,'\";}\]\)]+|\[REDACTED\]|"
    r"\"(?:\\.|[^\"\\])*+\"|'(?:\\.|[^'\\])*+'|[^\s,'\";}\]\)]+)"
)

CREDENTIAL_PATTERNS: tuple[str, ...] = (
    rf"(?P<key_quote>['\"]?)(?P<name>{_NAME})(?P=key_quote){_SEPARATOR}{_VALUE}",
    r"(?i)(?P<prefix>\bBearer\s++)(?P<value>[A-Za-z0-9._~+/=-]++)",
    # The first part finds the first letter that can start a scheme, once for each run of such characters.
    r"(?i)(?P<prefix>(?<![a-z0-9+.-])(?>[a-z0-9+.-]*?\b[a-z])[a-z0-9+.-]*+://[^:/@\s]++:)"
    r"(?P<value>[^@/\s]++)(?P<suffix>@)",
)

_REDACTED = "[REDACTED]"
_NAME_PATTERN = re.compile(_NAME)
# What can stand between a name and its operator: the end of a quoted key, or of a subscript.
_KEY_END_PATTERN = re.compile(r"(?:\\*+['\"])?+(?:\s*+\])?+")
_OPERATOR_PATTERN = re.compile(r"\s*+(?P<operator>[:=!]=|[:=])\s*+")
# Between a command line option and its value. Another option is not a value.
_OPTION_GAP_PATTERN = re.compile(r"[ \t]++(?!-)")
_COMMA_PATTERN = re.compile(r"\s*+,\s*+")
_CALL_END_PATTERN = re.compile(r"\s*+\)")
_OPENING_PATTERN = re.compile(r"(?:\(\s*+)++")
# A value without quotes. One that ends in ``Bearer`` or ``Basic`` has the credential after it.
_PLAIN_VALUE_PATTERN = re.compile(
    r"(?:\[REDACTED\][^\s,'\";}\]\)]*+|[^\s,'\";}\]\)]++)"
    r"(?:(?i:(?<=bearer)|(?<=basic))\s++[^\s,'\";}\]\)]++)*+"
)
# A string literal of Python, or a string with escaped quotes inside another one. A string that is
# never closed goes to the end of its line.
_STRING_PATTERN = re.compile(
    r"(?:(?i:[bfrtu]|[bft]r|r[bft])?(?P<quote>(?>\"\"\"|'''|\"|'))"
    r"(?:(?P<body>(?:\\[\s\S]|(?!(?P=quote))[^\\])*+)(?P=quote)|(?P<unclosed>[^\n]*+))"
    r"|(?P<escaped>\\++['\"])"
    r"(?:(?P<escaped_body>(?:(?!(?<!\\)(?P=escaped))[\s\S])*+)(?P=escaped)|(?P<escaped_unclosed>[^\n]*+)))"
)
# Between the parts of one value: on a line, and inside parentheses. A diff line starts with ``+`` or ``-``.
_GAP_PATTERN = re.compile(r"(?:[ \t+]|\\\n-?)*+")
_INNER_GAP_PATTERN = re.compile(r"(?:[\s+\\-]|#[^\n]*+)*+")
# The end of a type annotation: ``] = `` or ``| None = ``.
_ANNOTATION_END_PATTERN = re.compile(r"(?:\]|[ \t]*+\|[ \t]*+[\w.\[\]]++)*+[ \t]*+=(?!=)[ \t]*+")
_BEARER_PATTERN = re.compile(CREDENTIAL_PATTERNS[1])
_URI_AUTHORITY_PATTERN = re.compile(CREDENTIAL_PATTERNS[2])
_SIMPLE_CREDENTIAL_MARKERS: frozenset[str] = frozenset(
    marker for marker in CREDENTIAL_NAME_MARKERS if marker != "api_key"
)
# Every credential name contains the first word of a marker. Most words do not, and need no closer look.
_MARKER_START_PATTERN = re.compile("|".join(marker.split("_")[0] for marker in CREDENTIAL_NAME_MARKERS), re.IGNORECASE)


def _identifier_components(name: str) -> list[str]:
    camel_boundaries = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
    acronym_boundaries = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", camel_boundaries)
    return [component.casefold() for component in re.split(r"[^A-Za-z0-9]+", acronym_boundaries) if component]


def credential_name_like(name: str) -> bool:
    """Return whether an identifier contains a credential-holder component."""
    if _MARKER_START_PATTERN.search(name) is None:
        return False
    components = _identifier_components(name)
    if any(component in _SIMPLE_CREDENTIAL_MARKERS for component in components):
        return True
    return any(
        f"{first}_{second}" in CREDENTIAL_NAME_MARKERS
        for first, second in zip(components, components[1:], strict=False)
    )


def _after(pattern: re.Pattern[str], text: str, position: int) -> int:
    match = pattern.match(text, position)
    return position if match is None else match.end()


def _contents(string: re.Match[str]) -> tuple[int, int]:
    # The last group that matched is the text behind the opening quote, closed or not.
    return string.span(string.lastindex or 0)


def _value_spans(text: str, position: int) -> tuple[list[tuple[int, int]], int]:
    """Return what to redact of the value that starts here, and where the value ends.

    That is a value without quotes, or the contents of each string that belongs to it.
    """
    spans: list[tuple[int, int]] = []
    end = position
    start = _after(_OPENING_PATTERN, text, position)
    gap = _GAP_PATTERN if start == position else _INNER_GAP_PATTERN
    string = _STRING_PATTERN.match(text, position if start == position else _after(gap, text, start))
    if string is None:
        plain = _PLAIN_VALUE_PATTERN.match(text, position)
        if plain is None:
            return spans, end
        spans.append(plain.span())
        end = plain.end()
        if text[end - 1] == "(":
            gap = _INNER_GAP_PATTERN
            string = _STRING_PATTERN.match(text, _after(gap, text, end))
        elif text[end - 1] in "=[{":
            string = _STRING_PATTERN.match(text, end)
    while string is not None:
        spans.append(_contents(string))
        end = string.end()
        string = _STRING_PATTERN.match(text, _after(gap, text, end))
    return spans, end


def _credential_spans(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """Return what to redact after a credential name."""
    key_end = _after(_KEY_END_PATTERN, text, end)
    operator = _OPERATOR_PATTERN.match(text, key_end)
    if operator is None:
        option = _OPTION_GAP_PATTERN.match(text, end) if text[max(start - 2, 0) : start] == "--" else None
        if option:
            return _value_spans(text, option.end())[0]
        # The last two arguments of a call, ``option("password", "...")``, but not a list of names.
        comma = _COMMA_PATTERN.match(text, key_end)
        string = _STRING_PATTERN.match(text, comma.end()) if comma and text[key_end - 1] in "'\"" else None
        return [_contents(string)] if string and _CALL_END_PATTERN.match(text, string.end()) else []
    spans, end = _value_spans(text, operator.end())
    annotation = _ANNOTATION_END_PATTERN.match(text, end) if operator["operator"] == ":" else None
    return spans + _value_spans(text, annotation.end())[0] if spans and annotation else spans


def _redact_assignments(text: str) -> str:
    result: list[str] = []
    cursor = 0
    copied = 0
    while (name := _NAME_PATTERN.search(text, cursor)) is not None:
        # The search goes on behind the name: what follows is the same for every shorter part of it.
        cursor = name.end()
        if not credential_name_like(name.group()):
            continue
        for start, end in _credential_spans(text, name.start(), cursor):
            result.extend((text[copied:start], _REDACTED))
            cursor = copied = end

    result.append(text[copied:])
    return "".join(result)


def _replace_value(match: re.Match[str]) -> str:
    value = match.group("value")
    if value == _REDACTED:
        return match.group(0)
    return f"{match.group('prefix')}{_REDACTED}{match.groupdict().get('suffix', '')}"


def redact_credentials(text: str) -> str:
    """Redact the values of credential names, bearer tokens and passwords in URLs.

    A value can be assigned, compared, annotated, a dictionary entry, a command line option, or the
    argument after its name.
    """
    redacted = _redact_assignments(text)
    redacted = _BEARER_PATTERN.sub(_replace_value, redacted)
    redacted = _URI_AUTHORITY_PATTERN.sub(_replace_value, redacted)
    return redacted


def redact_evidence(text: str, max_chars: int = 240) -> str:
    """Redact credential values before bounding evidence text."""
    return redact_credentials(text)[:max_chars]
