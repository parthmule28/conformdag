"""Ruff AIR adapter: compose Ruff violations into ConformDAG findings.

Ruff is invoked once per scan as a subprocess with JSON output. Violations
map into the same finding and suppression machinery as every other
deterministic check; Ruff never writes to source files.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

from conformdag.security.filesystem import resolve_inside
from conformdag.security.redaction import redact_evidence

RUNNER_TIMEOUT_SECONDS = 120.0
_RUFF_SELECTOR_PATTERN = re.compile(r"^[A-Z]+(?:[0-9]{1,3})?$")
_RUFF_CODE_PATTERN = re.compile(r"^([A-Z]+)([0-9]{3})$")
# Ruff's code for a file it could not read, for example one that is not UTF-8.
_UNREAD_FILE_CODE = "E902"


class RuffError(RuntimeError):
    """Ruff did not check every file. The message says why and may go into a report."""


def _invocation_failed(reason: str, stderr: str | bytes | None = None, root: Path | None = None) -> RuffError:
    """Build the error for a failed run, adding what Ruff printed: one line, redacted and shortened."""
    text = stderr.decode(errors="replace") if isinstance(stderr, bytes) else stderr or ""
    if root is not None:
        text = text.replace(f"{root}{os.sep}", "")
    said = redact_evidence(" ".join(text.split()))
    return RuffError(f"ruff invocation failed ({reason}{f': {said}' if said else ''})")


def ruff_binary() -> str | None:
    """Return the resolved Ruff binary path, or None when unavailable."""
    return shutil.which("ruff")


def validate_ruff_selector(selector: str) -> str:
    """Normalize one exact, family, or bounded-prefix Ruff selector."""
    normalized = selector.strip().upper()
    if not _RUFF_SELECTOR_PATTERN.fullmatch(normalized):
        raise ValueError(f"invalid Ruff selector {selector!r}")
    return normalized


def validate_ruff_selectors(selectors: list[str]) -> list[str]:
    """Normalize a non-empty list of Ruff selectors."""
    if not selectors:
        raise ValueError("at least one Ruff selector is required")
    return [validate_ruff_selector(selector) for selector in selectors]


def ruff_rule_matches(code: str, selector: str) -> bool:
    """Return whether a Ruff code matches an exact, family, or numeric prefix.

    A selector containing three digits is exact (``AIR002``). An alphabetic
    selector selects one rule family (``AIR``), while one or two digits after
    the family select a bounded numeric prefix (``AIR0`` or ``AIR00``).
    """
    normalized_selector = validate_ruff_selector(selector)
    normalized_code = code.strip().upper()
    code_parts = _RUFF_CODE_PATTERN.fullmatch(normalized_code)
    if code_parts is None:
        return normalized_code == normalized_selector
    if normalized_selector.isalpha():
        return code_parts.group(1) == normalized_selector
    selector_parts = re.fullmatch(r"([A-Z]+)([0-9]{1,3})", normalized_selector)
    if selector_parts is None:
        return False
    family, digits = selector_parts.groups()
    if code_parts.group(1) != family:
        return False
    return len(digits) < 3 and code_parts.group(2).startswith(digits) or normalized_code == normalized_selector


def _validated_source_paths(repository_root: Path, source_files: Sequence[Path]) -> tuple[list[str], dict[str, str]]:
    """Return validated Ruff inputs and the scan identity behind each one.

    Ruff receives fully resolved absolute paths so symlinked inputs cannot
    escape the repository root, and deduplication keys on the resolved path.
    The returned mapping records, for each resolved path, the scan-relative
    identity discovery selected for that file (for example ``dags/link.py``
    for a link to ``real/target.py``), so violations can be reported under
    the identity every other check uses.

    Raises:
        RuffError: A source is not a file inside the repository.
    """
    root = repository_root.resolve()
    validated: list[str] = []
    identities: dict[str, str] = {}
    for source_file in source_files:
        absolute = Path(os.path.abspath(source_file))
        try:
            resolved = resolve_inside(root, source_file.absolute())
        except (OSError, RuntimeError, ValueError):
            resolved = None
        if resolved is None or not resolved.is_file():
            name = Path(os.path.relpath(os.path.abspath(source_file), root)).as_posix()
            raise _invocation_failed(f"{name} is not a file inside the repository")
        try:
            identity = absolute.relative_to(root).as_posix()
        except ValueError:
            identity = resolved.relative_to(root).as_posix()
        key = str(resolved)
        if key in identities:
            continue
        identities[key] = identity
        validated.append(key)
    return validated, identities


def _with_scan_identity(violation: dict[str, Any], identities: dict[str, str]) -> dict[str, Any]:
    """Rewrite one violation's filename onto its scan-relative identity."""
    filename = violation.get("filename")
    if not isinstance(filename, str):
        return violation
    identity = identities.get(filename) or identities.get(str(Path(filename)))
    if identity is None:
        return violation
    return {**violation, "filename": identity}


def collect_ruff_violations(
    repository_root: Path, rules: list[str], source_files: Sequence[Path]
) -> list[dict[str, Any]]:
    """Run Ruff without source fixes and return its JSON violations.

    Rules that select ``E902`` get the files Ruff could not read as violations.

    Raises:
        RuffError: Ruff is missing, failed, timed out, printed something else,
            or could not read a file that no rule asks about.
    """
    binary = ruff_binary()
    if binary is None:
        raise RuffError("ruff binary not found")
    normalized_rules = validate_ruff_selectors(rules)
    validated_paths, identities = _validated_source_paths(repository_root, source_files)
    if not validated_paths:
        return []
    root = repository_root.resolve()
    try:
        process = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [
                binary,
                "check",
                "--isolated",
                "--no-respect-gitignore",
                "--no-cache",
                "--select",
                ",".join(dict.fromkeys([*normalized_rules, _UNREAD_FILE_CODE])),
                "--output-format",
                "json",
                "--no-fix",
                *validated_paths,
            ],
            capture_output=True,
            text=True,
            timeout=RUNNER_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise _invocation_failed(f"no result after {RUNNER_TIMEOUT_SECONDS:g} seconds", exc.stderr, root) from None
    except OSError as exc:
        raise _invocation_failed(f"could not start: {exc.strerror or type(exc).__name__}") from None
    code = process.returncode
    if code not in (0, 1):
        ending = f"killed by signal {-code}" if code < 0 else f"exit status {code}"
        raise _invocation_failed(ending, process.stderr, root)
    try:
        parsed: object = json.loads(process.stdout)
    except json.JSONDecodeError:
        parsed = None
    items = cast(list[object], parsed) if isinstance(parsed, list) else None
    if items is None or not all(isinstance(item, dict) for item in items):
        raise _invocation_failed("output is not a list of violations", process.stderr, root)
    violations = [_with_scan_identity(cast(dict[str, Any], item), identities) for item in items]
    if not any(ruff_rule_matches(_UNREAD_FILE_CODE, rule) for rule in normalized_rules):
        unread: dict[str, list[str]] = {}
        for item in violations:
            if item.get("code") == _UNREAD_FILE_CODE:
                reason = redact_evidence(str(item.get("message")))
                unread.setdefault(reason, []).append(str(item.get("filename")))
        if unread:
            named = "; ".join(f"{', '.join(sorted(files))} ({reason})" for reason, files in sorted(unread.items()))
            raise RuffError(f"ruff cannot read {named}")
    return violations


def run_ruff(repository_root: Path, rules: list[str], source_files: Sequence[Path]) -> list[dict[str, Any]] | None:
    """Like ``collect_ruff_violations``, but ``None`` when Ruff did not check every file."""
    try:
        return collect_ruff_violations(repository_root, rules, source_files)
    except RuffError:
        return None
