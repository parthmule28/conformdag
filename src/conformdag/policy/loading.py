"""Policy-pack and suppression loading."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

from ruamel.yaml import YAML

from conformdag.bundled import is_bundled_pack_reference, resolve_bundled_pack_path
from conformdag.models import PolicyPack, Suppression
from conformdag.policy.provenance import (
    StaleSourceHash,
    locate_confined_document,
    provenance_issues,
    resolve_source_document,
    validate_policy_provenance,
)
from conformdag.policy.validation import validate_policy_pack
from conformdag.security.filesystem import PathOutsideRootError, passes_through, resolve_inside

_LINKED_PACK = (
    "a policy pack in the repository leads outside the repository; "
    "pass --policy-pack with the path of a pack outside the repository to use it"
)
_CONFIGURED_PACK = "scan.policy_pack leads outside the repository; pass --policy-pack to use that pack"
_LINKED_DOCUMENT = "the source document leads outside the repository"
_LINKED_DOCUMENT_HINT = "; pass --policy-pack with a pack outside the repository to use documents from elsewhere"


class PolicyValidationError(ValueError):
    """Raised when a policy pack or its provenance is invalid."""

    def __init__(self, issues: list[str]) -> None:
        self.issues = issues
        super().__init__("; ".join(issues))


class StaleSourcesError(PolicyValidationError):
    """Raised when stale source hashes are all that is wrong with a pack."""

    def __init__(self, issues: list[str], pack: PolicyPack) -> None:
        super().__init__(issues)
        self.pack = pack


def _yaml() -> YAML:
    yaml = YAML(typ="safe")
    yaml.default_flow_style = False
    return yaml


def _read_yaml(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as stream:
            return _yaml().load(stream)  # pyright: ignore[reportUnknownMemberType]
    except OSError as exc:
        raise PolicyValidationError([f"cannot read {path}: {exc}"]) from exc
    except Exception as exc:
        raise PolicyValidationError([f"invalid YAML in {path}: {exc}"]) from exc


def _as_named(path: Path) -> Path:
    """Return the real path, or the path as written when a link is on the way, for the loader to judge."""
    written = Path.cwd() / path
    real = Path(os.path.realpath(written))
    return real if Path(os.path.normpath(written)) == real else written


def resolve_policy_pack_path(path: Path, *, working_directory: Path | None = None) -> Path:
    """Resolve a policy pack path from the invoker's working directory or built-in aliases."""
    if is_bundled_pack_reference(path):
        return resolve_bundled_pack_path(path)
    if path.is_absolute():
        return _as_named(path)
    base = (working_directory or Path.cwd()).resolve()
    return _as_named(base / path)


def resolve_configured_policy_pack(
    configured: Path,
    *,
    scan_root: Path,
    from_cli: bool,
    working_directory: Path | None = None,
) -> Path:
    """Resolve a policy pack from CLI options or project configuration."""
    if is_bundled_pack_reference(configured):
        return resolve_bundled_pack_path(configured)
    if configured.is_absolute():
        return _as_named(configured)
    if from_cli:
        return resolve_policy_pack_path(configured, working_directory=working_directory)
    return _as_named(scan_root / configured)


def resolve_project_policy_pack(configured: Path, *, scan_root: Path) -> Path:
    """Resolve the pack the scanned repository's own configuration names, which must stay inside it."""
    if is_bundled_pack_reference(configured):
        return resolve_bundled_pack_path(configured)
    try:
        resolve_inside(scan_root, configured)
    except PathOutsideRootError:
        raise PolicyValidationError([_CONFIGURED_PACK]) from None
    return _as_named(scan_root / configured)


def _parse_pack(path: Path) -> PolicyPack:
    raw: Any = _read_yaml(path)
    if not isinstance(raw, dict):
        raise PolicyValidationError([f"policy pack {path} must contain a YAML mapping"])

    try:
        return PolicyPack.model_validate(raw)
    except ValueError as exc:
        raise PolicyValidationError([str(exc)]) from exc


def _require_valid(pack: PolicyPack, provenance: list[str]) -> PolicyPack:
    issues = [*provenance, *validate_policy_pack(pack)]
    if issues:
        if all(isinstance(issue, StaleSourceHash) for issue in issues):
            raise StaleSourcesError(issues, pack)
        raise PolicyValidationError(issues)
    return pack


def load_policy_pack(path: Path, repository_root: Path | None = None) -> PolicyPack:
    """Load and validate one policy pack, including local source provenance."""
    pack = _parse_pack(path)
    pack_path = path.resolve()
    root = (repository_root or pack_path.parent).resolve()
    return _require_valid(pack, validate_policy_provenance(pack, pack_path=pack_path, repository_root=root))


def pack_leads_outside(path: Path, repositories: Sequence[Path]) -> bool:
    """Say whether what one of the ``repositories`` holds leads this pack path out of that repository."""
    written = Path.cwd() / path
    for root in repositories:
        if passes_through(root, written):
            try:
                resolve_inside(root, written)
            except PathOutsideRootError:
                return True
    return False


def require_pack_inside(path: Path, repositories: Sequence[Path]) -> None:
    """Refuse a pack path that what a repository holds leads out of that repository."""
    if pack_leads_outside(path, repositories):
        raise PolicyValidationError([_LINKED_PACK])


def _confine(
    path: Path, *, search_root: Path, repositories: Sequence[Path], new_documents: Sequence[tuple[str, Path]] = ()
) -> tuple[PolicyPack, dict[Path, Path]]:
    """Return the pack and the file behind each source document, refusing one that leads outside.

    A pack that lies in one of the ``repositories`` must stay inside it, and so must its documents.
    ``new_documents`` are policy IDs with documents an edit is about to name. Every document is located
    before any is read.
    """
    path = Path.cwd() / path
    require_pack_inside(path, repositories)
    lying_in = [root for root in repositories if passes_through(root, path)]
    pack = _parse_pack(path)
    pack_path = path.resolve()
    search_root = search_root.resolve()
    declared = [(policy.id, policy.source.document, False) for policy in pack.policies]
    declared += [(policy_id, document, True) for policy_id, document in new_documents]
    documents: dict[Path, Path] = {}
    for policy_id, document, new in declared:
        found = locate_confined_document(
            document, pack_path=pack_path, search_root=search_root, inside=lying_in, guarded=repositories
        )
        # The editor resolves a new document itself, so it must not find a file the confined search leaves out.
        if found is not None and new and not found.is_file():
            edited = resolve_source_document(document, pack_path=pack_path, repository_root=search_root)
            found = None if edited.is_file() else found
        if found is None:
            hint = _LINKED_DOCUMENT_HINT if lying_in else ""
            raise PolicyValidationError([f"{policy_id}: {_LINKED_DOCUMENT}{hint}"])
        documents[document] = found
    return pack, documents


def require_confined_pack(path: Path, *, search_root: Path, repositories: Sequence[Path]) -> None:
    """Refuse a pack or source document that leads outside a repository, without reading a document."""
    _confine(path, search_root=search_root, repositories=repositories)


def load_confined_policy_pack(
    path: Path, *, search_root: Path, repositories: Sequence[Path], new_documents: Sequence[tuple[str, Path]] = ()
) -> PolicyPack:
    """``load_policy_pack``, with what a repository holds kept inside it."""
    pack, documents = _confine(path, search_root=search_root, repositories=repositories, new_documents=new_documents)
    return _require_valid(pack, provenance_issues(pack, documents.__getitem__))


def _only_pack(repository_root: Path) -> Path:
    """Return the one pack under ``policies/``, or reject implicit composition of multiple packs."""
    candidates = sorted(
        candidate for pattern in ("*.yaml", "*.yml") for candidate in (repository_root / "policies").glob(pattern)
    )
    if len(candidates) != 1:
        raise PolicyValidationError(
            [
                "exactly one policy pack must be selected; "
                f"found {len(candidates)} candidates under {repository_root / 'policies'}"
            ]
        )
    return candidates[0]


def select_policy_pack(path: Path | None, repository_root: Path) -> PolicyPack:
    """Load one explicit pack, or reject implicit composition of multiple packs."""
    if path is not None:
        return load_policy_pack(path.resolve(), repository_root)
    return load_policy_pack(_only_pack(repository_root), repository_root)


def select_scan_policy_pack(path: Path | None, repository_root: Path) -> PolicyPack:
    """``select_policy_pack`` for a scan: what the scanned repository holds stays inside it."""
    if path is None:
        try:
            resolve_inside(repository_root, Path("policies"))
        except PathOutsideRootError:
            raise PolicyValidationError([_LINKED_PACK]) from None
        path = _only_pack(repository_root)
    return load_confined_policy_pack(path, search_root=repository_root, repositories=[repository_root])


def load_suppressions(path: Path) -> list[Suppression]:
    """Load a suppression list from a YAML sequence or ``suppressions`` mapping."""
    if not path.exists():
        return []
    raw: Any = _read_yaml(path)
    if raw is None:
        return []
    if isinstance(raw, dict):
        raw = cast(dict[str, Any], raw).get("suppressions", [])
    if not isinstance(raw, list):
        raise PolicyValidationError([f"suppression file {path} must contain a YAML sequence"])
    items = cast(list[Any], raw)
    try:
        return [Suppression.model_validate(item) for item in items]
    except ValueError as exc:
        raise PolicyValidationError([str(exc)]) from exc
