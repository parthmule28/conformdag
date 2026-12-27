"""Shared contracts and finding helpers for deterministic checks."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from conformdag.analysis import CallRecord, DagRecord, DynamicDagLoop, SourceModel, TaskRecord
from conformdag.models import (
    AirflowProfile,
    EnforcementType,
    Finding,
    FindingEvidence,
    FindingLocation,
    FindingStatus,
    Policy,
    RemediationPayload,
    RemediationTarget,
)
from conformdag.security.redaction import redact_credentials, redact_evidence


class EvaluationPhaseError(RuntimeError):
    """Raised when a deterministic evaluator cannot complete its phase."""


def fix_target(
    line: int,
    enclosing: str | None,
    node: Literal["dag-call", "task-call", "statement"],
) -> RemediationTarget:
    return RemediationTarget(line=line, enclosing=enclosing, node=node)


@dataclass(frozen=True)
class EvaluationContext:
    policy: Policy
    models: Sequence[SourceModel]
    airflow_profile: AirflowProfile | None = None
    repository_root: Path | None = None
    ruff_violations: list[dict[str, Any]] | None = None


@dataclass(frozen=True)
class FindingSubject:
    """What a finding is about: the anchor it always had, or identity parts, or both for a shared name."""

    anchor: str = ""
    identity: tuple[IdentityPart, ...] = ()


type IdentityPart = str | tuple["IdentityPart", ...]


class DeterministicEvaluator(Protocol):
    """Common contract implemented by every deterministic policy evaluator."""

    policy_id: str

    def evaluate(self, context: EvaluationContext) -> list[Finding]:
        """Evaluate one policy over already-parsed source models."""
        ...


def policy_applies(policy: Policy, airflow_profile: AirflowProfile | None) -> bool:
    """Return whether a policy applies to the selected or source-only profile."""
    return airflow_profile is None or not policy.airflow_profiles or airflow_profile in policy.airflow_profiles


def _dag_identity(dag: DagRecord) -> tuple[str, ...]:
    if dag.dag_id is not None:
        return ("id", dag.dag_id)
    if dag.dag_id_expression is not None:
        return ("expression", dag.dag_id_expression)
    return ("unknown",)


def _dag_subject_identity(dag: DagRecord) -> tuple[str, ...]:
    identity = _dag_identity(dag)
    if dag.decorated:
        identity = (*identity, "factory", dag.factory_function or "")
    return identity


def dag_subject(model: SourceModel, dag: DagRecord, detail: str) -> FindingSubject:
    """Identify ``dag`` and the ``detail`` that was decided about it, such as its owner."""
    identity = _dag_subject_identity(dag)
    same_name = [other for other in model.dags if other.variable_name == dag.variable_name]
    if sum(_dag_subject_identity(other) == identity for other in same_name) > 1:
        identity = (*identity, "enclosing", *dag.enclosing_names)
    if dag.variable_name is None:
        return FindingSubject(identity=("dag", *identity, detail))
    anchor = f"dag:{dag.variable_name}:{detail}"
    return FindingSubject(anchor, identity if len(same_name) > 1 else ())


def _task_dag_identity(model: SourceModel, task: TaskRecord) -> tuple[str, ...]:
    if task.dag_line is not None:
        dag = next((each for each in model.dags if each.line == task.dag_line), None)
        if dag is not None:
            return _dag_subject_identity(dag)
    return ("binding", task.dag_name) if task.dag_name is not None else ("unbound",)


def _task_identity(model: SourceModel, task: TaskRecord) -> tuple[IdentityPart, ...]:
    dag, expression = _task_dag_identity(model, task), task.task_id_expression or ""
    # A decorated task whose ID cannot be read goes by the name of its function.
    return (dag, task.task_groups, expression) if task.task_id else (task.qualified_name, expression, dag)


def task_subject(model: SourceModel, task: TaskRecord, detail: str) -> FindingSubject:
    """Identify ``task`` and the ``detail`` that was decided about it, such as its timeout."""
    identity = _task_identity(model, task)
    same_name = [other for other in model.tasks if (other.task_id or None) == (task.task_id or None)]
    if sum(_task_identity(model, other) == identity for other in same_name) > 1:
        identity = (*identity, "enclosing", *task.enclosing_names)
    if not task.task_id:
        return FindingSubject(identity=("task", *identity, detail))
    return FindingSubject(f"task:{task.task_id}:{detail}", identity if len(same_name) > 1 else ())


def call_subject(call: CallRecord) -> FindingSubject:
    return FindingSubject(identity=("call", call.qualified_name, call.source_text or ""))


def loop_subject(loop: DynamicDagLoop) -> FindingSubject:
    return FindingSubject(identity=("dag-loop", loop.header))


def credential_subject(name: str) -> FindingSubject:
    return FindingSubject(identity=("credential", name))


_LINE_NUMBER_TEXT = re.compile(
    r"(?i)(?:\b(?:line|lines)\s+\d+(?:\s*(?:-|–|to)\s*\d+)?|"
    r"(?::\d+(?::\d+)?(?:-\d+)?|#L\d+(?:-L?\d+)?))"
)


def ruff_subject(code: str, message: str, physical_line: str) -> FindingSubject:
    stable_message = " ".join(_LINE_NUMBER_TEXT.sub("", message).split())
    return FindingSubject(identity=("ruff", code, stable_message, physical_line))


def finding_anchor(subject: FindingSubject) -> str:
    """Turn a source subject into the anchor of its fingerprint. An anchor alone stays as it is."""
    if not subject.identity:
        return subject.anchor
    prefix = f"{subject.anchor}:shared:" if subject.anchor else "subject:"
    return prefix + _identity_json(subject.identity)


def _identity_json(parts: tuple[IdentityPart, ...]) -> str:
    def redact(part: IdentityPart) -> str | list[object]:
        if isinstance(part, str):
            return redact_credentials(part)
        return [redact(child) for child in part]

    return json.dumps([redact(part) for part in parts], ensure_ascii=False, separators=(",", ":"))


def structural_fingerprint(policy: Policy, path: str, anchor: str, status: FindingStatus) -> str:
    """Build a stable finding identity from structural evidence, not line numbers."""
    value = f"{policy.id}:{policy.version}:{path}:{anchor}:{status.value}"
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _finding(
    policy: Policy,
    model: SourceModel,
    line: int,
    status: FindingStatus,
    evidence: str,
    subject: FindingSubject,
    remediation: str | None = None,
    fix_payload: RemediationPayload | None = None,
) -> Finding:
    return Finding(
        policy_id=policy.id,
        policy_version=policy.version,
        status=status,
        severity=policy.severity,
        enforcement=EnforcementType.DETERMINISTIC,
        location=FindingLocation(file=Path(model.source.relative_path), start_line=line, end_line=line),
        evidence=FindingEvidence(text=redact_evidence(evidence), start_line=line, end_line=line),
        explanation=redact_credentials(evidence),
        remediation=remediation or policy.safe_path,
        fix=fix_payload,
        fingerprint=structural_fingerprint(policy, model.source.relative_path, finding_anchor(subject), status),
    )


# Retain the approved private contract while family modules use the descriptive alias.
finding = _finding


def disambiguate_finding_fingerprints(findings: Sequence[Finding]) -> list[Finding]:
    """Number every member of an exact identity tie in evaluator order."""
    positions: dict[tuple[str, str | None, str, str], list[int]] = {}
    for index, finding in enumerate(findings):
        path = finding.location.file.as_posix() if finding.location.file is not None else None
        key = (finding.policy_id, path, finding.status.value, finding.fingerprint)
        positions.setdefault(key, []).append(index)
    numbered = list(findings)
    for (policy_id, path, status, base), indexes in positions.items():
        if len(indexes) == 1:
            continue
        for order, index in enumerate(indexes, start=1):
            finding = numbered[index]
            value = f"{policy_id}:{finding.policy_version}:{path}:{base}:order:{order}:{status}"
            numbered[index] = finding.model_copy(
                update={"fingerprint": hashlib.sha256(value.encode("utf-8")).hexdigest()}
            )
    return numbered
