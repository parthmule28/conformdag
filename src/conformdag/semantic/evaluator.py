"""Policy-facing semantic request construction and advisory finding normalization."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from conformdag.models import (
    EnforcementType,
    Finding,
    FindingEvidence,
    FindingLocation,
    FindingStatus,
    Policy,
    SemanticAuditEvidence,
    SemanticRequest,
    SemanticResponse,
)
from conformdag.policy import policy_contract_hash, policy_enforcement_hash
from conformdag.security.redaction import redact_credentials, redact_evidence
from conformdag.semantic.context import SemanticContext, redact_text
from conformdag.semantic.prompts import DEFAULT_PROMPT_TEMPLATE
from conformdag.semantic.provider import SemanticProviderError

POLICY_INSTRUCTIONS = {
    "AIR-SEM-001": (
        "Review external writes, retry behavior, and deduplication evidence for idempotence. "
        "Conclude PASS or FAIL only when the supplied evidence establishes the write behavior "
        "and retry/deduplication controls; otherwise return NEEDS_REVIEW and name the missing "
        "evidence."
    ),
    "AIR-SEM-002": ("Review structural signals and evidence for business logic embedded in orchestration."),
    "AIR-SEM-003": (
        "Review configured logging calls for sensitive values. Evidence has already been "
        "redacted locally; never reconstruct or repeat a masked value."
    ),
    "AIR-SEM-004": (
        "Review usage cues and documentation against the policy-declared abstraction registry. "
        "Do not infer approval from frequency or naming; return NEEDS_REVIEW when equivalence "
        "to a registered abstraction cannot be established from the evidence."
    ),
}


def _policy_instruction(policy: Policy, context_text: str) -> str:
    instruction = POLICY_INSTRUCTIONS.get(policy.id, policy.invariant)
    configuration = json.dumps(policy.configuration.model_dump(mode="json"), sort_keys=True)
    details = f"{instruction}\nPolicy configuration:\n{configuration}"
    if policy.id == "AIR-SEM-002":
        raw_configuration = policy.configuration.model_dump(mode="json")
        patterns = [str(item) for item in raw_configuration.get("signal_patterns", [])]
        source_lines = sum(1 for line in context_text.splitlines() if not line.startswith("[SOURCE "))
        signal_counts = {
            pattern: (
                len(re.findall(r"\bfor\s+", context_text))
                if pattern == "for-loop"
                else context_text.lower().count(pattern.lower())
            )
            for pattern in patterns
        }
        details += "\nDeterministic structural signals are hints, not conclusions:\n" + json.dumps(
            {"source_line_count": source_lines, "signal_counts": signal_counts},
            sort_keys=True,
        )
    return details


class SemanticProvider(Protocol):
    def evaluate_many(
        self,
        requests: Sequence[SemanticRequest],
        max_concurrency: int = 4,
    ) -> list[SemanticResponse]:
        """Evaluate requests in deterministic input order."""
        ...


@dataclass(frozen=True)
class SemanticEvaluationResult:
    """Canonical semantic execution result, including provider provenance inputs."""

    policies: tuple[Policy, ...]
    requests: tuple[SemanticRequest, ...]
    responses: tuple[SemanticResponse, ...]
    findings: tuple[Finding, ...]


def select_semantic_policies(policies: Sequence[Policy]) -> list[Policy]:
    """Select active semantic and hybrid policies in deterministic order."""
    return [
        policy
        for policy in sorted(policies, key=lambda item: item.id)
        if policy.status.value == "ACTIVE"
        and policy.enforcement.type in (EnforcementType.SEMANTIC, EnforcementType.HYBRID)
    ]


def build_semantic_request(policy: Policy, context: SemanticContext) -> SemanticRequest:
    """Build a strict request with source content delimited as untrusted evidence."""
    redacted_evidence = redact_text(context.text)
    system_prompt = DEFAULT_PROMPT_TEMPLATE.render(
        f"{policy.invariant}\n{_policy_instruction(policy, redacted_evidence)}"
    )
    return SemanticRequest(
        policy_id=policy.id,
        policy_version=policy.version,
        policy_contract_hash=policy_contract_hash(policy),
        enforcement_hash=policy_enforcement_hash(policy),
        prompt_version=DEFAULT_PROMPT_TEMPLATE.version,
        context_hash=context.context_hash,
        system_prompt=system_prompt,
        evidence=redacted_evidence,
    )


def semantic_finding(
    policy: Policy,
    response: SemanticResponse,
    context: SemanticContext,
    source_path: Path | None = None,
) -> Finding:
    """Normalize a provider decision as advisory evidence with a stable identity."""
    status = FindingStatus(response.status)
    explanation = redact_credentials(response.explanation)
    if policy.id == "AIR-SEM-001" and not response.evidence.strip():
        status = FindingStatus.NEEDS_REVIEW
        explanation = f"{explanation} Idempotence cannot be decided without bounded evidence."
    audit_evidence = _normalize_audit_evidence(response, context)
    identity_evidence = [
        {
            "criterion": item.criterion,
            "source_type": item.source_type,
            "location": _identity_location(item.location),
            "unresolved": item.unresolved,
        }
        for item in audit_evidence
    ]
    evidence = redact_evidence(
        "\n".join(f"[{item.criterion}] {item.excerpt}" for item in audit_evidence) or response.evidence
    )
    fingerprint_payload = {
        "policy_id": policy.id,
        "policy_version": policy.version,
        "finding_kind": "semantic",
        "status": status.value,
        "source_path": source_path.as_posix() if source_path is not None else None,
        "citations": sorted(
            identity_evidence,
            key=lambda item: (
                str(item["criterion"]),
                str(item["source_type"]),
                str(item["location"]),
                bool(item["unresolved"]),
            ),
        ),
    }
    fingerprint_value = json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":"))
    fingerprint = hashlib.sha256(fingerprint_value.encode("utf-8")).hexdigest()
    return Finding(
        policy_id=policy.id,
        policy_version=policy.version,
        status=status,
        severity=policy.severity,
        enforcement=EnforcementType.SEMANTIC,
        location=FindingLocation(file=source_path),
        evidence=FindingEvidence(text=evidence),
        explanation=explanation,
        remediation=redact_credentials(response.remediation) if response.remediation is not None else policy.safe_path,
        confidence=response.confidence,
        audit_evidence=audit_evidence,
        fingerprint=fingerprint,
        blocking=policy.enforcement.blocking,
    )


_CITATION_LINE_SUFFIX = re.compile(r"(?:#L\d+(?:-L?\d+)?|:\d+(?::\d+)?(?:-\d+)?)$")


def _identity_location(location: str | None) -> str | None:
    """Remove a trailing source-line reference from the location used for identity only."""
    return _CITATION_LINE_SUFFIX.sub("", location) if location is not None else None


def _normalize_audit_evidence(response: SemanticResponse, context: SemanticContext) -> list[SemanticAuditEvidence]:
    supplied = response.audit_evidence or [
        SemanticAuditEvidence(
            criterion="provider-summary",
            source_type="provider",
            excerpt=redact_evidence(response.evidence),
        )
    ]
    included = set(context.included_files)
    normalized: list[SemanticAuditEvidence] = []
    for item in supplied:
        location = item.location
        unresolved = item.unresolved or (location is not None and location not in included)
        normalized.append(
            item.model_copy(
                update={
                    "excerpt": redact_evidence(item.excerpt),
                    "unresolved": unresolved,
                }
            )
        )
    return normalized


def run_semantic_evaluation(
    policies: Sequence[Policy],
    context: SemanticContext,
    provider: SemanticProvider,
    source_path: Path | None = None,
    max_concurrency: int = 4,
    temperature: float = 0.0,
    max_output_tokens: int = 4000,
) -> SemanticEvaluationResult:
    """Run the one canonical semantic policy pipeline and retain its metadata."""
    selected = tuple(select_semantic_policies(policies))
    requests = tuple(
        build_semantic_request(policy, context).model_copy(
            update={"temperature": temperature, "max_output_tokens": max_output_tokens}
        )
        for policy in selected
    )
    responses = tuple(provider.evaluate_many(requests, max_concurrency=max_concurrency))
    if len(responses) != len(requests):
        raise SemanticProviderError("provider returned an unexpected response count")
    findings = tuple(
        semantic_finding(policy, response, context, source_path)
        for policy, response in zip(selected, responses, strict=True)
    )
    return SemanticEvaluationResult(selected, requests, responses, findings)


def evaluate_semantic_policies(
    policies: Sequence[Policy],
    context: SemanticContext,
    provider: SemanticProvider,
    source_path: Path | None = None,
    max_concurrency: int = 4,
) -> list[Finding]:
    """Compatibility wrapper returning only normalized semantic findings."""
    return list(run_semantic_evaluation(policies, context, provider, source_path, max_concurrency).findings)
