"""Typed source records produced by non-executing analysis."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from conformdag.security.redaction import credential_name_like


class ParseIssueCode(StrEnum):
    """Stable categories for source-discovery and parsing failures."""

    SYMLINK_EXCLUDED = "SYMLINK_EXCLUDED"
    EXTERNAL_SYMLINK_EXCLUDED = "EXTERNAL_SYMLINK_EXCLUDED"
    BROKEN_SYMLINK_EXCLUDED = "BROKEN_SYMLINK_EXCLUDED"
    SYMLINK_RESOLUTION_ERROR = "SYMLINK_RESOLUTION_ERROR"
    READ_ERROR = "READ_ERROR"
    INVALID_SOURCE = "INVALID_SOURCE"
    INVALID_PATH_ENCODING = "INVALID_PATH_ENCODING"


class ValueState(StrEnum):
    """Resolution states for configuration values found in source."""

    ABSENT = "ABSENT"
    RESOLVED = "RESOLVED"
    UNRESOLVED = "UNRESOLVED"


@dataclass(frozen=True)
class SourceFile:
    """A selected source file and its immutable input digest."""

    path: Path
    relative_path: str
    content: str
    content_hash: str


@dataclass(frozen=True)
class ParseIssue:
    path: str
    message: str
    line: int | None = None
    code: ParseIssueCode = ParseIssueCode.INVALID_SOURCE


@dataclass(frozen=True)
class StaticValue:
    """A statically resolved value, an explicit null, or an unresolved expression."""

    state: ValueState
    value: object | None = None


@dataclass(frozen=True)
class ImportRecord:
    module: str
    alias: str | None
    line: int


@dataclass(frozen=True)
class CallRecord:
    qualified_name: str
    line: int
    column: int
    module_scope: bool
    uncertain: bool = False
    source_text: str | None = None


def _empty_defaults() -> dict[str, object]:
    return {}


@dataclass
class DagRecord:
    line: int
    owner: str | None
    owner_source: str | None
    tags: tuple[str, ...]
    variable_name: str | None = None
    defaults: dict[str, object] = field(default_factory=_empty_defaults)
    unresolved_defaults: tuple[str, ...] = ()
    start_date: tuple[int, int, int] | None = None
    start_date_tz: bool | None = None
    catchup: bool | None = None
    schedule: str | None = None
    max_active_runs: int | None = None
    factory_function: str | None = None
    # ``owner=`` written on the DAG call. Airflow does not accept it, so it never sets ``owner``.
    owner_argument: StaticValue = StaticValue(ValueState.ABSENT)
    # (setting, name, line) for each value that depends on a name that is not certain.
    doubts: tuple[tuple[str, str, int], ...] = ()
    # Lines of parts of default_args or of ** arguments that cannot be read.
    unread: tuple[int, ...] = ()
    # Settings a fix must not write into the call, because a ** argument gives them or may.
    unwritable: tuple[str, ...] = ()
    # A part of the default_args literal that cannot be read may set the owner.
    owner_hidden: bool = False
    # Of tags, catchup and start_date, those that are given but cannot be read in full.
    unknown: tuple[str, ...] = ()
    # Where catchup is given as something that cannot be read.
    catchup_line: int | None = None
    # default_args as read by following every name to its last assignment, and the keys that
    # reading could not resolve. A task with a part of its own that cannot be read gets these.
    earlier_defaults: dict[str, object] = field(default_factory=dict[str, object])
    earlier_unresolved: tuple[str, ...] = ()
    # What finding fingerprints are made of. Both stay as they were before more could be read.
    anchor_tags: tuple[str, ...] = ()
    start_date_written: bool = False
    # Made by the dag decorator. Its tasks are those made where its function runs.
    decorated: bool = False
    dag_id: str | None = None
    dag_id_expression: str | None = None
    enclosing_names: tuple[str, ...] = ()

    def doubtful(self, setting: str) -> bool:
        return any(setting == name for name, _, _ in self.doubts)


@dataclass
class TaskRecord:
    line: int
    qualified_name: str
    task_id: str | None
    dag_name: str | None
    values: dict[str, object]
    taskflow: bool = False
    dag_line: int | None = None
    unresolved_kwargs: tuple[str, ...] = ()
    # As on DagRecord.
    doubts: tuple[tuple[str, str, int], ...] = ()
    unread: tuple[int, ...] = ()
    unwritable: tuple[str, ...] = ()
    # What the task groups around the task and its own default_args certainly give it. These come
    # before the DAG's. The second lists the keys they give without a readable value.
    defaults: dict[str, object] | None = None
    unresolved_defaults: tuple[str, ...] = ()
    # Settings that where the task is made may give, beyond what is read for it.
    uncertain: frozenset[str] = frozenset()
    # Why a fix cannot write a setting into this record's call or decorator.
    manual_hint: str | None = None
    # On a copy made by override(): the position of the record it copies, what the override calls
    # give, and what a fix cannot change on the last of them because it comes from before.
    override_of: int | None = None
    overridden: frozenset[str] = frozenset()
    inherited: frozenset[str] = frozenset()
    # A function used only through override(), so that Airflow makes no task of it as written.
    definition_only: bool = False
    task_id_expression: str | None = None
    task_groups: tuple[tuple[str, ...], ...] = ()
    enclosing_names: tuple[str, ...] = ()

    def doubtful(self, setting: str) -> bool:
        return any(setting == name for name, _, _ in self.doubts)


def _empty_secrets() -> list[SecretAssignment]:
    return []


def _empty_constants() -> list[ConstantAssignment]:
    return []


def _empty_dynamic_loops() -> list[DynamicDagLoop]:
    return []


@dataclass(frozen=True)
class ConstantAssignment:
    """A module-scope constant assignment: name, value, and line."""

    line: int
    name: str
    value: object


@dataclass(frozen=True)
class SecretAssignment:
    """A module-scope assignment whose name looks like a credential holder."""

    line: int
    name: str


@dataclass(frozen=True)
class DynamicDagLoop:
    """A module-scope loop that makes DAGs, with its header text."""

    line: int
    header: str


def secret_like(name: str) -> bool:
    """Preserve the analysis import while delegating to the canonical security owner."""
    # C15 compatibility seam: canonical owner is conformdag.security.redaction; remove at C30.
    return credential_name_like(name)


def _empty_imports() -> list[ImportRecord]:
    return []


def _empty_calls() -> list[CallRecord]:
    return []


def _empty_dags() -> list[DagRecord]:
    return []


def _empty_tasks() -> list[TaskRecord]:
    return []


def _empty_assignments() -> dict[str, object]:
    return {}


def _empty_unresolved_assignments() -> dict[str, tuple[str, ...]]:
    return {}


@dataclass
class SourceModel:
    source: SourceFile
    imports: list[ImportRecord] = field(default_factory=_empty_imports)
    calls: list[CallRecord] = field(default_factory=_empty_calls)
    dags: list[DagRecord] = field(default_factory=_empty_dags)
    tasks: list[TaskRecord] = field(default_factory=_empty_tasks)
    assignments: dict[str, object] = field(default_factory=_empty_assignments)
    unresolved_assignments: dict[str, tuple[str, ...]] = field(default_factory=_empty_unresolved_assignments)
    constants: list[ConstantAssignment] = field(default_factory=_empty_constants)
    secret_assignments: list[SecretAssignment] = field(default_factory=_empty_secrets)
    dynamic_dag_loops: list[DynamicDagLoop] = field(default_factory=_empty_dynamic_loops)

    @property
    def dynamic_dag_lines(self) -> list[int]:
        """Return loop lines for callers that used the former line-only record."""
        return [loop.line for loop in self.dynamic_dag_loops]


def _preserve_legacy_pickle_modules() -> None:
    """Preserve parse-cache pickle compatibility.

    Introduced in 1.0.0b1 / C04 because pre-C04 cache entries reference
    ``conformdag.analysis.*`` globals. Remove only after compatibility with
    those cache entries and downgrade-compatible writes is intentionally
    dropped, preferably behind explicit cache versioning or invalidation.
    """
    for cache_model in (
        ParseIssueCode,
        ValueState,
        SourceFile,
        ParseIssue,
        StaticValue,
        ImportRecord,
        CallRecord,
        DagRecord,
        TaskRecord,
        ConstantAssignment,
        SecretAssignment,
        DynamicDagLoop,
        SourceModel,
    ):
        cache_model.__module__ = "conformdag.analysis"


_preserve_legacy_pickle_modules()
