"""Workspace file model: registered repositories and packs for the platform."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from pydantic import ConfigDict, Field, PrivateAttr, field_validator

from conformdag.application import coerce_platform_airflow_profile
from conformdag.models import ConformModel
from conformdag.policy.loading import pack_leads_outside

PACK_LEADS_OUTSIDE = "leads outside the repository; register the path of a pack outside the repository to use it"


def _empty_repositories() -> list[WorkspaceRepository]:
    return []


def _empty_policy_packs() -> list[WorkspacePolicyPack]:
    return []


class _NamesAPack(ConformModel):
    """An entry that names a pack, remembered as written because loading follows its links."""

    _written_pack: Path | None = PrivateAttr(default=None)

    @property
    def written_pack(self) -> Path | None:
        """The pack path as the file names it, made absolute."""
        return self._written_pack

    @written_pack.setter
    def written_pack(self, path: Path) -> None:
        self._written_pack = path


class WorkspaceRepository(_NamesAPack):
    """One registered DAG repository on local disk."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]*$")
    path: Path
    policy_pack: Path | None = None
    airflow_profile: str | None = Field(default=None, max_length=32)

    @field_validator("airflow_profile")
    @classmethod
    def validate_airflow_profile(cls, value: str | None) -> str | None:
        coerce_platform_airflow_profile(value)
        return value


class WorkspacePolicyPack(_NamesAPack):
    """One local policy pack registered for organizational governance."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]*$")
    path: Path


class WorkspaceFile(ConformModel):
    """The operator-supplied workspace configuration.

    Relative paths resolve against the workspace file's location, never the
    process working directory. The platform never clones or syncs git: every
    registered path must already exist on local disk.
    """

    # Error messages reach API responses, so they must not repeat values from the file.
    model_config = ConfigDict(hide_input_in_errors=True)

    schema_version: str = "1"
    repositories: list[WorkspaceRepository] = Field(default_factory=_empty_repositories)
    policy_packs: list[WorkspacePolicyPack] = Field(default_factory=_empty_policy_packs)

    @field_validator("repositories")
    @classmethod
    def unique_repository_names(cls, repositories: list[WorkspaceRepository]) -> list[WorkspaceRepository]:
        names = [repository.name for repository in repositories]
        if len(names) != len(set(names)):
            raise ValueError("repository names must be unique within the workspace")
        return repositories

    @field_validator("policy_packs")
    @classmethod
    def unique_policy_pack_names(cls, packs: list[WorkspacePolicyPack]) -> list[WorkspacePolicyPack]:
        names = [pack.name for pack in packs]
        if len(names) != len(set(names)):
            raise ValueError("policy pack names must be unique within a workspace")
        return packs


class WorkspaceError(ValueError):
    """Raised when a workspace file is missing, malformed, or unresolvable."""


def default_workspace_path(root: Path) -> Path:
    """Return the documented default workspace location for a root directory."""
    return root / "conformdag-workspace.yaml"


def load_workspace(
    path: Path | None = None, *, registered_repositories: Sequence[Path] = ()
) -> tuple[WorkspaceFile, Path]:
    """Load a workspace file and resolve every registered path against its location.

    Args:
        path: Explicit operator-supplied workspace path; defaults to
            ``./conformdag-workspace.yaml`` in the current directory.
        registered_repositories: Repositories registered earlier. Like those in the
            file, they keep a pack that lies in them inside them.

    Returns:
        The validated workspace model and the resolved absolute file path.

    Raises:
        WorkspaceError: If the file is missing, unreadable, malformed,
            registers paths that do not exist, or registers a pack path that a
            repository leads out of that repository.
    """
    from ruamel.yaml import YAML

    try:
        resolved = path.resolve() if path else default_workspace_path(Path.cwd())
        found = resolved.is_file()
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorkspaceError(f"cannot read workspace file {path}: {exc}") from exc
    if not found:
        raise WorkspaceError(f"workspace file not found: {resolved}")
    yaml = YAML(typ="safe")
    try:
        raw = yaml.load(resolved.read_text(encoding="utf-8"))  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkspaceError(f"cannot read workspace file {resolved}: {exc}") from exc
    except Exception as exc:
        # The parser's message quotes the file, so report only the position.
        mark = getattr(exc, "problem_mark", None)
        position = "" if mark is None else f", line {mark.line + 1}, column {mark.column + 1}"
        raise WorkspaceError(f"invalid YAML in workspace file {resolved}{position}") from exc
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise WorkspaceError(f"workspace file {resolved} must contain a YAML mapping")
    try:
        workspace = WorkspaceFile.model_validate(raw)
    except ValueError as exc:
        raise WorkspaceError(str(exc)) from exc

    base = resolved.parent
    for repository in workspace.repositories:
        repository.path = _resolve_existing(base, repository.path, f"repository {repository.name}")
    repositories = [*registered_repositories, *(repository.path for repository in workspace.repositories)]
    for repository in workspace.repositories:
        if repository.policy_pack is not None:
            label = f"repository {repository.name} policy pack"
            repository.written_pack = base / repository.policy_pack
            repository.policy_pack = _resolve_pack(base, repository.policy_pack, label, repositories)
    for pack in workspace.policy_packs:
        pack.written_pack = base / pack.path
        pack.path = _resolve_pack(base, pack.path, f"policy pack {pack.name}", repositories)
    return workspace, resolved


def _resolve_pack(base: Path, candidate: Path, label: str, repositories: Sequence[Path]) -> Path:
    """Resolve a pack path, judged as written first: a resolved path no longer says which links led there."""
    if pack_leads_outside(base / candidate, repositories):
        raise WorkspaceError(f"{label} {PACK_LEADS_OUTSIDE}")
    return _resolve_existing(base, candidate, label)


def _resolve_existing(base: Path, candidate: Path, label: str) -> Path:
    resolved = candidate if candidate.is_absolute() else base / candidate
    try:
        resolved = resolved.resolve()
        found = resolved.exists()
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorkspaceError(f"{label}: cannot read registered path: {exc}") from exc
    if not found:
        raise WorkspaceError(f"{label}: registered path does not exist: {resolved}")
    return resolved
