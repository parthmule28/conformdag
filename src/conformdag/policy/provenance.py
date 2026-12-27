"""Policy source-document resolution and provenance validation."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from pathlib import Path

from conformdag.models import PolicyPack
from conformdag.security.filesystem import PathOutsideRootError, passes_through, resolve_inside


class StaleSourceHash(str):
    """The issue of a policy whose source document changed after the policy recorded its hash."""


def _search_bases(pack_path: Path, repository_root: Path) -> tuple[Path, Path, Path]:
    """Return the directories a relative source document is looked for in, in order."""
    return (pack_path.parent, pack_path.parent.parent, repository_root)


def resolve_source_document(
    document: Path,
    *,
    pack_path: Path,
    repository_root: Path,
) -> Path:
    """Locate a policy source document relative to the pack or scanned repository."""
    if document.is_absolute():
        return document.resolve()
    pack_path = pack_path.resolve()
    repository_root = repository_root.resolve()
    for base in _search_bases(pack_path, repository_root):
        candidate = base / document
        if candidate.is_file():
            return candidate.resolve()
    return (repository_root / document).resolve()


def locate_confined_document(
    document: Path,
    *,
    pack_path: Path,
    search_root: Path,
    inside: Sequence[Path],
    guarded: Sequence[Path],
) -> Path | None:
    """Locate a document as ``resolve_source_document`` does, or return ``None`` when it leads outside.

    ``inside`` are the repositories the pack lies in: the document must be inside each of them, and no
    directory outside them is searched. A document reached through any ``guarded`` repository must stay
    inside that one. ``pack_path`` and ``search_root`` are real paths.
    """
    for base in _search_bases(pack_path, search_root):
        if base != search_root and not all(base.is_relative_to(root.resolve()) for root in inside):
            continue
        candidate = base / document
        try:
            for root in (*inside, *(root for root in guarded if passes_through(root, candidate))):
                resolve_inside(root, candidate)
        except PathOutsideRootError:
            return None
        if candidate.is_file():
            return candidate.resolve()
    return (search_root / document).resolve()


def provenance_issues(pack: PolicyPack, locate: Callable[[Path], Path]) -> list[str]:
    """Check every policy's source reference, reading the file ``locate`` returns for its document."""
    issues: list[str] = []
    for policy in pack.policies:
        source_path = locate(policy.source.document)
        if not source_path.is_file():
            issues.append(f"{policy.id}: source document does not exist: {source_path}")
            continue

        try:
            source_text = source_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            issues.append(f"{policy.id}: cannot read source document {source_path}: {exc}")
            continue
        if policy.source.section not in source_text:
            issues.append(f"{policy.id}: source section {policy.source.section!r} was not found in {source_path}")

        actual_hash = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
        if actual_hash.lower() != policy.source.content_hash.lower():
            issues.append(
                StaleSourceHash(
                    f"{policy.id}: source hash mismatch for {source_path} "
                    f"(expected {policy.source.content_hash}, got {actual_hash})"
                )
            )
    return issues


def validate_policy_provenance(
    pack: PolicyPack,
    *,
    pack_path: Path,
    repository_root: Path,
) -> list[str]:
    """Return all missing, malformed, or changed local source references."""
    return provenance_issues(
        pack,
        lambda document: resolve_source_document(document, pack_path=pack_path, repository_root=repository_root),
    )
