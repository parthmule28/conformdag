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
_SEPARATOR_PATTERN = re.compile(_SEPARATOR)
_VALUE_PATTERN = re.compile(_VALUE)
_BEARER_PATTERN = re.compile(CREDENTIAL_PATTERNS[1])
_URI_AUTHORITY_PATTERN = re.compile(CREDENTIAL_PATTERNS[2])
_SIMPLE_CREDENTIAL_MARKERS: frozenset[str] = frozenset(
    marker for marker in CREDENTIAL_NAME_MARKERS if marker != "api_key"
)


def _identifier_components(name: str) -> list[str]:
    camel_boundaries = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
    acronym_boundaries = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", camel_boundaries)
    return [component.casefold() for component in re.split(r"[^A-Za-z0-9]+", acronym_boundaries) if component]


def credential_name_like(name: str) -> bool:
    """Return whether an identifier contains a credential-holder component."""
    components = _identifier_components(name)
    if any(component in _SIMPLE_CREDENTIAL_MARKERS for component in components):
        return True
    return any(
        f"{first}_{second}" in CREDENTIAL_NAME_MARKERS
        for first, second in zip(components, components[1:], strict=False)
    )


def _redact_assignments(text: str) -> str:
    result: list[str] = []
    cursor = 0
    copied = 0
    while (name := _NAME_PATTERN.search(text, cursor)) is not None:
        start, end = name.span()
        quoted = start > cursor and text[start - 1] in "'\"" and text[start - 1] == text[end : end + 1]
        separator = _SEPARATOR_PATTERN.match(text, end + quoted)
        if separator is None:
            # No shorter part of this name has a separator after it either.
            cursor = end
            continue
        cursor = separator.end()
        if not credential_name_like(name.group()):
            continue
        found = _VALUE_PATTERN.match(text, cursor)
        if found is None:
            continue
        value = found.group("value")
        quote = value[0] if len(value) >= 2 and value[0] in {"'", '"'} and value[-1] == value[0] else ""
        result.extend((text[copied:cursor], f"{quote}{_REDACTED}{quote}"))
        cursor = copied = found.end()

    result.append(text[copied:])
    return "".join(result)


def _replace_value(match: re.Match[str]) -> str:
    value = match.group("value")
    if value == _REDACTED:
        return match.group(0)
    return f"{match.group('prefix')}{_REDACTED}{match.groupdict().get('suffix', '')}"


def redact_credentials(text: str) -> str:
    """Redact credential values in assignment, bearer, and URI text forms."""
    redacted = _redact_assignments(text)
    redacted = _BEARER_PATTERN.sub(_replace_value, redacted)
    redacted = _URI_AUTHORITY_PATTERN.sub(_replace_value, redacted)
    return redacted


def redact_evidence(text: str, max_chars: int = 240) -> str:
    """Redact credential values before bounding evidence text."""
    return redact_credentials(text)[:max_chars]
