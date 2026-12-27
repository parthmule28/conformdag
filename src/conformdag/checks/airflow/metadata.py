"""Airflow metadata deterministic evaluators."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import cast

from conformdag.analysis import DagRecord, SourceModel, ValueState
from conformdag.checks.common import (
    EvaluationContext,
    EvaluationPhaseError,
    dag_subject,
    finding,
    finding_anchor,
    fix_target,
    redact_evidence,
    structural_fingerprint,
)
from conformdag.models import (
    EnforcementType,
    Finding,
    FindingEvidence,
    FindingLocation,
    FindingStatus,
    Policy,
    RemediationAction,
    RemediationPayload,
    RequiredOwnerConfig,
    RequiredTagsConfig,
)
from conformdag.security.redaction import redact_credentials


def _approved(configuration: RequiredOwnerConfig, owner: str | None) -> bool:
    if not owner or (configuration.allowed_values and owner not in configuration.allowed_values):
        return False
    return not configuration.allowed_pattern or bool(re.fullmatch(configuration.allowed_pattern, owner))


def _replacement_owner(configuration: RequiredOwnerConfig, dag: DagRecord) -> str | None:
    """Prefer an approved owner the source already names, then the first allowed value."""
    for named in (dag.owner_argument.value, dag.owner):
        # The payload is part of the report, so a value that looks like a credential is not copied into it.
        if isinstance(named, str) and redact_credentials(named) == named and _approved(configuration, named):
            return named
    return sorted(configuration.allowed_values)[0] if configuration.allowed_values else None


class OwnerEvaluator:
    policy_id = "AIR-DET-001"

    def evaluate(self, context: EvaluationContext) -> list[Finding]:
        if not isinstance(context.policy.configuration, RequiredOwnerConfig):
            raise EvaluationPhaseError("AIR-DET-001 requires a required-owner configuration")
        findings = [self._finding(context.policy, model, dag) for model in context.models for dag in model.dags]
        return sorted(
            findings,
            key=lambda finding: (
                str(finding.location.file),
                finding.location.start_line or 0,
                finding.policy_id,
                finding.status.value,
            ),
        )

    @staticmethod
    def _finding(policy: Policy, model: SourceModel, dag: DagRecord) -> Finding:
        configuration = cast(RequiredOwnerConfig, policy.configuration)
        on_call = dag.owner_argument.state is not ValueState.ABSENT
        status = FindingStatus.PASS if not on_call and _approved(configuration, dag.owner) else FindingStatus.FAIL
        owner_text = f"effective owner={dag.owner!r} source={dag.owner_source or 'unresolved'}"
        if status is FindingStatus.PASS:
            explanation = f"{owner_text} is approved"
        elif on_call:
            explanation = f"{owner_text}; Airflow does not accept owner as a DAG() argument, set it in default_args"
        else:
            explanation = f"{owner_text} is absent or not approved by policy"
        kind = "owner-argument" if on_call else "owner"
        subject = dag_subject(model, dag, f"{kind}:{dag.owner or 'missing'}")
        payload: RemediationPayload | None = None
        if status is FindingStatus.FAIL:
            target = fix_target(dag.line, dag.variable_name or f"dag@{dag.line}", "dag-call")
            value = _replacement_owner(configuration, dag)
            if dag.doubtful("owner") or dag.owner_hidden or dag.doubtful("default_args"):
                payload = RemediationPayload(
                    fix_kind="required-owner",
                    action=RemediationAction.MANUAL,
                    target=target,
                    hint="default_args may differ when Airflow runs; check the owner and set it by hand",
                )
            elif value is not None:
                removal = " and removes DAG(owner=...)" if on_call else ""
                payload = RemediationPayload(
                    fix_kind="required-owner",
                    action=RemediationAction.SET_KWARG if dag.owner or on_call else RemediationAction.ADD_OWNER,
                    kwarg="default_args",
                    target=target,
                    value=value,
                    hint=f'sets "owner": "{value}" in the default_args of this DAG{removal}',
                )
            else:
                if on_call:
                    hint = "Airflow does not accept DAG(owner=...); move a compliant owner into default_args"
                elif configuration.allowed_pattern:
                    hint = "policy constrains owner by pattern; choose a compliant owner value"
                else:
                    hint = "policy declares no allowed values; configure allowed_values or allowed_pattern"
                payload = RemediationPayload(
                    fix_kind="required-owner",
                    action=RemediationAction.MANUAL,
                    target=target,
                    hint=hint,
                )
        return Finding(
            policy_id=policy.id,
            policy_version=policy.version,
            status=status,
            severity=policy.severity,
            enforcement=EnforcementType.DETERMINISTIC,
            location=FindingLocation(
                file=Path(model.source.relative_path),
                start_line=dag.line,
                end_line=dag.line,
            ),
            evidence=FindingEvidence(
                text=redact_evidence(owner_text),
                start_line=dag.line,
                end_line=dag.line,
            ),
            explanation=redact_credentials(explanation),
            remediation=policy.safe_path,
            fix=payload,
            fingerprint=structural_fingerprint(policy, model.source.relative_path, finding_anchor(subject), status),
        )


class TagEvaluator:
    policy_id = "AIR-DET-002"

    def evaluate(self, context: EvaluationContext) -> list[Finding]:
        configuration = cast(RequiredTagsConfig, context.policy.configuration)
        findings: list[Finding] = []
        for model in context.models:
            for dag in model.dags:
                tags = {
                    key: value for tag in dag.tags for key, value in [tag.split(":", 1) if ":" in tag else (tag, None)]
                }
                missing = [key for key in configuration.required_keys if key not in tags]
                invalid = [
                    f"{key}={tags[key]!r}"
                    for key, allowed in configuration.allowed_values.items()
                    if key in tags and allowed and tags[key] not in allowed
                ]
                status = FindingStatus.PASS if not missing and not invalid else FindingStatus.FAIL
                detail = (
                    "DAG tags satisfy policy"
                    if status is FindingStatus.PASS
                    else f"missing tags={missing!r}; invalid tags={invalid!r}"
                )
                if status is FindingStatus.FAIL and "tags" in dag.unknown:
                    detail += "; some tags cannot be read"
                payload: RemediationPayload | None = None
                if status is FindingStatus.FAIL:
                    enclosing = dag.variable_name or f"dag@{dag.line}"
                    if invalid:
                        payload = RemediationPayload(
                            fix_kind="required-tags",
                            action=RemediationAction.MANUAL,
                            target=fix_target(dag.line, enclosing, "dag-call"),
                            hint="tags carry disallowed values; choose compliant values from policy",
                        )
                    elif missing and (dag.doubtful("tags") or "tags" in (*dag.unwritable, *dag.unknown)):
                        payload = RemediationPayload(
                            fix_kind="required-tags",
                            action=RemediationAction.MANUAL,
                            target=fix_target(dag.line, enclosing, "dag-call"),
                            hint="not all tags of this DAG are certain; check them and add the missing ones by hand",
                        )
                    elif missing:
                        additions = [
                            f"{key}:{sorted(configuration.allowed_values[key])[0]}"
                            if configuration.allowed_values.get(key)
                            else key
                            for key in missing
                        ]
                        payload = RemediationPayload(
                            fix_kind="required-tags",
                            action=RemediationAction.ADD_TAGS,
                            kwarg="tags",
                            target=fix_target(dag.line, enclosing, "dag-call"),
                            value=json.dumps(additions),
                            hint=f"adds compliant tags {additions!r} to the DAG tags list",
                        )
                findings.append(
                    finding(
                        context.policy,
                        model,
                        dag.line,
                        status,
                        detail,
                        dag_subject(
                            model,
                            dag,
                            f"tags:{','.join(sorted(dag.anchor_tags))}",
                        ),
                        fix_payload=payload,
                    )
                )
        return findings
