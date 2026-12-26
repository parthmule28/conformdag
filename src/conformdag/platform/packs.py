"""Policy-pack CRUD: read, validate, and write packs in the working tree."""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from conformdag.models import Policy, PolicyPack, QualityGate
from conformdag.policy import PolicyValidationError
from conformdag.policy import editing as policy_editing
from conformdag.policy.editing import GateMutation, PolicyEditingError, PolicyMemberNotFoundError, PolicyMutation
from conformdag.policy.loading import load_confined_policy_pack, require_pack_inside


class PackError(ValueError):
    """Raised when a pack cannot be read, written, or validated."""


class PackNotFoundError(PackError):
    """Raised when a registered pack or requested pack member does not exist."""


@dataclass(frozen=True)
class PackSummaryData:
    """Internal pack listing metadata, detached from the HTTP response model."""

    name: str
    path: str
    id: str | None
    version: str | None
    policy_count: int
    error: str | None


@dataclass(frozen=True)
class PackValidationResult:
    """Internal result of validating one registered policy pack."""

    valid: bool
    errors: list[str]


def _no_stored_repositories() -> Sequence[Path]:
    return ()


class PackService:
    """Discovers, reads, validates, and writes policy packs in the workspace.

    A pack that lies in a registered repository is read and edited only while it, and its source
    documents, stay inside that repository.
    """

    def __init__(
        self,
        pack_paths: dict[str, Path] | None = None,
        *,
        stored_repositories: Callable[[], Sequence[Path]] = _no_stored_repositories,
    ) -> None:
        self.pack_paths: dict[str, Path] = dict(pack_paths or {})
        self._written_paths: dict[str, Path] = {}
        self.workspace_repositories: set[Path] = set()
        # The repositories registered in the database, read on each use.
        self._stored_repositories = stored_repositories
        self._lock = threading.RLock()

    def register(self, name: str, path: Path, *, written: Path | None = None) -> None:
        """Add a pack. ``written`` is its path as configured, when links led from there to ``path``."""
        with self._lock:
            self.pack_paths[name] = path
            self._written_paths[name] = written or path

    def register_repository(self, root: Path) -> None:
        with self._lock:
            self.workspace_repositories.add(root)

    def repositories(self) -> list[Path]:
        """Every registered repository, from the workspace and from the database."""
        with self._lock:
            return sorted({*self.workspace_repositories, *self._stored_repositories()})

    def _load(
        self,
        pack_name: str,
        repositories: Sequence[Path] | None = None,
        new_documents: Sequence[tuple[str, Path]] = (),
    ) -> PolicyPack:
        pack_path = self._require_pack(pack_name)
        repositories = self.repositories() if repositories is None else repositories
        require_pack_inside(self._written_paths.get(pack_name, pack_path), repositories)
        return load_confined_policy_pack(
            pack_path, search_root=pack_path.parent, repositories=repositories, new_documents=new_documents
        )

    def _load_allowing_stale_hashes(
        self,
        pack_name: str,
        repositories: Sequence[Path] | None = None,
        new_documents: Sequence[tuple[str, Path]] = (),
    ) -> tuple[PolicyPack, list[str]]:
        """``_load`` for listing and editing: changed source documents alone do not close a pack."""
        return policy_editing.load_allowing_stale_hashes(lambda: self._load(pack_name, repositories, new_documents))

    def _require_editable(self, pack_name: str, upsert: tuple[str, PolicyMutation] | None = None) -> Path:
        """Return the pack to edit, after refusing one that a registered repository leads outside."""
        pack_path = self._require_pack(pack_name)
        repositories = self.repositories()
        if repositories:
            new_documents = [] if upsert is None else [(upsert[0], Path(upsert[1]["source_document"]))]
            _ = self._load_allowing_stale_hashes(pack_name, repositories, new_documents)
        return pack_path

    def list_packs(self) -> list[PackSummaryData]:
        with self._lock:
            packs: list[PackSummaryData] = []
            repositories = self.repositories()
            for name, path in sorted(self.pack_paths.items()):
                pack_id: str | None = None
                version: str | None = None
                policy_count = 0
                error: str | None = None
                try:
                    pack, stale = self._load_allowing_stale_hashes(name, repositories)
                    pack_id = pack.id
                    version = pack.version
                    policy_count = len(pack.policies)
                    error = "; ".join(stale) or None
                except PolicyValidationError as exc:
                    error = str(exc)
                packs.append(
                    PackSummaryData(
                        name=name,
                        path=str(path),
                        id=pack_id,
                        version=version,
                        policy_count=policy_count,
                        error=error,
                    )
                )
            return packs

    def list_policies(self, pack_name: str) -> list[Policy]:
        with self._lock:
            return list(self._load_allowing_stale_hashes(pack_name)[0].policies)

    def upsert_policy(self, pack_name: str, policy_id: str, mutation: PolicyMutation) -> None:
        with self._lock:
            pack_path = self._require_editable(pack_name, (policy_id, mutation))
            try:
                policy_editing.upsert_policy(pack_path, policy_id, mutation)
            except PolicyEditingError as exc:
                raise PackError(str(exc)) from exc

    def delete_policy(self, pack_name: str, policy_id: str) -> None:
        with self._lock:
            pack_path = self._require_editable(pack_name)
            try:
                policy_editing.delete_policy(pack_path, policy_id)
            except PolicyMemberNotFoundError as exc:
                raise PackNotFoundError(f"policy {policy_id} not found in {pack_name}") from exc
            except PolicyEditingError as exc:
                raise PackError(str(exc)) from exc

    def list_gates(self, pack_name: str) -> list[QualityGate]:
        with self._lock:
            return list(self._load_allowing_stale_hashes(pack_name)[0].quality_gates)

    def upsert_gate(self, pack_name: str, gate_id: str, mutation: GateMutation) -> None:
        with self._lock:
            pack_path = self._require_editable(pack_name)
            try:
                policy_editing.upsert_gate(pack_path, gate_id, mutation)
            except PolicyEditingError as exc:
                raise PackError(str(exc)) from exc

    def delete_gate(self, pack_name: str, gate_id: str) -> None:
        with self._lock:
            pack_path = self._require_editable(pack_name)
            try:
                policy_editing.delete_gate(pack_path, gate_id)
            except PolicyMemberNotFoundError as exc:
                raise PackNotFoundError(f"gate {gate_id} not found in {pack_name}") from exc
            except PolicyEditingError as exc:
                raise PackError(str(exc)) from exc

    def validate_pack(self, pack_name: str) -> PackValidationResult:
        with self._lock:
            try:
                _ = self._load(pack_name)
            except PolicyValidationError as exc:
                return PackValidationResult(valid=False, errors=list(exc.issues))
            return PackValidationResult(valid=True, errors=[])

    def _require_pack(self, pack_name: str) -> Path:
        path = self.pack_paths.get(pack_name)
        if path is None:
            raise PackNotFoundError(f"pack {pack_name!r} not registered")
        return path
