# 0006 Stable finding fingerprints

- Status: Accepted
- Date: 2026-12-26

## Context

Finding fingerprints identify suppressions and baseline entries. Some deterministic anchors used
source lines, so adding an unrelated line could change a finding's identity. A shared DAG or task
name could also give separate findings the same fingerprint.

## Decision

Build deterministic source identities from a typed finding subject in `checks/common.py`. Keep
the existing SHA-256 construction and preserve legacy identities when a unique named DAG or task
uses an anchor without a line. For line-based identities, use the source subject: DAG and task
identifiers, source text of a call or unreadable ID expression, a dynamic DAG loop header, Ruff's
rule/message/physical line, or a credential name. Redact source text with the canonical
`redact_credentials` function before including it. A DAG or task without a name also keeps the value
the policy decided about, such as its owner or timeout, so that another value asks for a new decision.

For shared names, add the DAG identity and, for tasks, task-group path. Use enclosing function or
class names when these still tie, then number every remaining exact tie from one in evaluator
order. A unique named DAG or task with no line in its legacy anchor keeps its prior identity, even
when its ID changes.

Semantic citation locations remove a trailing line reference for identity only. The reported
location and unresolved state remain unchanged, and duplicate normalized citations are retained.

## Consequences

- Unrelated line insertions do not change deterministic source identity.
- A source change to the identified subject can change its fingerprint; a dynamic call around a
  DAG or operator call is included in this rule.
- Existing suppressions and baselines for changed fingerprints do not migrate. Users review new
  findings and renew only the accepted exceptions or baselines they need.
- Existing report and platform records remain historical and readable. No schema or migration is
  added.
- Reordering otherwise identical subjects can change which finding receives each ordinal.

## Evidence

`docs/architecture/fingerprints.md` records the complete identity and compatibility contract.
Tests cover generated source shifts, uniqueness, same-name disambiguation, suppression behavior,
`fix --apply`, credential redaction, and semantic citation normalization. Section 6 there holds the
comparison with the earlier fingerprints.
