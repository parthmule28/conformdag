# ConformDAG Fingerprint Contracts

**Contract established:** C19\
**Algorithms:** Unversioned SHA-256 contracts; deterministic source anchors are specified below\
**Reference baseline:** `main@df6d2dde7165366fe24fd66599284aa84a40f3d2`

## Purpose

This document specifies the identity algorithms for findings and canonical scan reports.

Fingerprints are compatibility-sensitive because they are used for suppression matching, baseline comparison, gate evaluation, report exports, and platform records.

A finding fingerprint identifies an evaluation outcome under its current inputs. A report fingerprint identifies a broader canonicalized report payload.

These are different kinds of identity and must not be interchanged.

## 1. Deterministic finding identity

**Owners:** `conformdag.checks.common.structural_fingerprint`,
`FindingSubject`, and `finding_anchor`

### Construction

```python
value = f"{policy.id}:{policy.version}:{path}:{anchor}:{status.value}"
fingerprint = hashlib.sha256(value.encode("utf-8")).hexdigest()
```

No explicit version prefix, escaping of colon separators, or additional path normalization occurs inside this helper.

### Included inputs

| Input | Source |
|---|---|
| Policy ID | `policy.id` |
| Policy version | `policy.version` |
| Path | Caller-supplied string |
| Anchor | Caller-supplied string |
| Status | `status.value` |

The anchor is built from the finding's source subject. The current source location is reported
separately and is not an input to the digest.

`Finding.location` still reports the current source location. The line is not an identity input.
The contract does not guarantee stable identities after arbitrary source edits, renames, policy
upgrades, or status transitions.

### Deterministic source anchors

Evaluators describe a source subject with a typed `FindingSubject`; the common `finding_anchor`
function constructs its anchor. No finding fingerprint includes a line, column, byte offset, or
source length. Existing anchors that did not contain a line remain byte-for-byte unchanged when
their source name is unique.

For identities that formerly depended on a line, the subject is:

| Finding subject | Identity input |
| --- | --- |
| DAG without a variable name | Its `dag_id`; a `@dag` also uses its factory function name. If the ID is unresolved, its ID expression is used when present |
| Task with no readable `task_id` | The operator/task name, source text of the ID expression when present, and its DAG identity |
| Module-scope call | The call name and source text of that call, not the containing statement |
| Loop that creates DAGs | The loop header, not its body |
| Ruff finding | Rule, message without source-line references, and the physical source line |
| Hardcoded credential | Its credential name only |

For a DAG or task without a name, the identity also holds what the policy decided about it, for example
the owner or the timeout, as the anchor of a named one always has. Another value asks for a new decision.

Source-text components of these new identities pass through `redact_credentials` before
serialization. Existing line-free legacy anchors remain byte-for-byte unchanged for unique named
subjects. `conformdag fix` can edit a line that a Ruff finding points at. That finding then has a new
fingerprint and needs a new suppression.

When a DAG variable name occurs more than once in a file, its `dag_id` distinguishes the findings.
When a task ID occurs more than once, its DAG identity and task-group path distinguish them. An
unreadable DAG ID uses only its source expression. If these inputs still tie, enclosing function or
class names are used. If those still tie, every member is numbered in evaluator order, starting at
one. The same order rule applies to any remaining exact identity tie. After disambiguation, no
finding fingerprints for one policy and file are shared.

This preserves the legacy fingerprint for a unique named DAG or task whose anchor had no line.
Consequently, changing the ID of a uniquely named `with DAG("old") as dag:` can keep its old
fingerprint. A changed ID or source expression that forms a line-based identity, or distinguishes
one of several same-named DAGs or tasks, produces a new fingerprint. Order is the final fallback:
reordering otherwise identical source subjects can change which finding receives each ordinal.

For a dynamic call that wraps a DAG or operator call, editing the wrapped call can change the
identity because the source call text is an input.

## 2. Semantic finding identity

**Owner:** `conformdag.semantic.evaluator.semantic_finding`

The payload is:

```python
{
    "policy_id": policy.id,
    "policy_version": policy.version,
    "finding_kind": "semantic",
    "status": status.value,
    "source_path": source_path.as_posix() if source_path is not None else None,
    "citations": sorted(
        [
            {
                "criterion": item.criterion,
                "source_type": item.source_type,
                "location": _identity_location(item.location),
                "unresolved": item.unresolved,
            }
            for item in audit_evidence
        ],
        key=lambda item: (
            str(item["criterion"]),
            str(item["source_type"]),
            str(item["location"]),
            bool(item["unresolved"]),
        ),
    ),
}
```

Serialization and hashing:

```python
payload_bytes = json.dumps(
    payload, sort_keys=True, separators=(",", ":")
).encode("utf-8")

fingerprint = hashlib.sha256(payload_bytes).hexdigest()
```

The actual implementation remains authoritative if the above descriptive transcription is later found to differ.

For identity only, a trailing source-line reference is removed from citation locations, such as
`:12`, `:12:4`, `:12-20`, `#L12`, or `#L12-L20`. This normalization does not change the citation
location or `unresolved` value in the report. Two citations that normalize to the same value both
remain in the payload.

### Included

Normalized status, source path, policy identity/version, and normalized citation descriptors.

### Excluded

Provider explanation text, remediation prose, confidence, citation excerpt text, latency, token usage, and semantic context hash as direct inputs.

### Qualifications

The normalized citation list is not necessarily identical to raw provider-supplied citations. Unknown citation locations can become unresolved.

A provider decision can be normalized to a different status, including the existing `AIR-SEM-001` empty-evidence rule.

Changing the included citation descriptor fields, normalization rules, or status may change the fingerprint.

Excluding provider prose from *semantic finding identity* does not imply that the complete report fingerprint excludes it.

## 3. Canonical report identity

**Owner:** `conformdag.reporting.normalize.normalize_report`

### Ordering

Before calculating the hash:

| Collection | Sort key |
|---|---|
| Findings | `policy_id`, `str(location.file)`, `start_line or 0`, `fingerprint` |
| Issues | `phase`, `code`, `str(path)` |
| Files | `str(path)` |
| Runtime observations | `policy_id`, `status.value`, `message or ""` |
| Evaluated/skipped policies in hash payload | Lexicographic ordering |
| Input/prompt hash mappings | Sorted keys |

The returned report retains the existing order of `policies_evaluated` and `policies_skipped`; their sorted copies are used for hashing.

### Included payload fields

- `complete`
- `files_scanned`
- `policies_evaluated`
- `policies_skipped`
- `findings`, as complete `model_dump(mode="json")` values
- `runtime_observations`, as complete serialized values
- `issues`, as complete serialized values
- `input_hashes`
- `policy_pack_id`
- `policy_pack_version`
- `runtime_profile`
- `runtime_image_digest`
- `semantic_provider`
- `semantic_model`
- `prompt_hashes`

The payload is JSON-serialized with `sort_keys=True` and compact separators `(",", ":")`, encoded as UTF-8, then hashed using SHA-256.

### Excluded top-level fields

- Previous `result_fingerprint`
- Run timestamp
- Gate result
- Report version
- Tool version
- Repository revision
- Run environment
- Resolved configuration
- Semantic-run diagnostic metadata

These exclusions refer only to the fields omitted from the report hash payload. Complete included subobjects can themselves contain text, timestamps, and other variable fields.

### Important consequences

A changed report fingerprint does not necessarily indicate a newly introduced policy violation.

For example, report fingerprints may change because source-content hashes, explanatory text, evidence, suppression details, issues, runtime observations, or semantic provider/model metadata change.

Conversely, the excluded run timestamp alone does not change the result fingerprint.

## 4. Existing consumer contracts

**Suppressions:** Match `(policy_id, finding.fingerprint)`. They do not use the report fingerprint as the finding identifier.

**No-new-findings gate:** Compares finding fingerprints from the current report with those in its baseline.

**Platform:** Stores and exposes fingerprint values. This change adds no version field, schema, or migration.

**Report exports:** JSON remains canonical. SARIF consumes the report fingerprint in `automationDetails.id` and finding fingerprints in result properties. HTML displays the report fingerprint.

**Fix verification:** Continues using the established scan/rescan workflow. Because fixing may add
an import or edit settings, source-based identities remain stable for unaffected findings while
findings whose subject changes are verified against the rescan.

## 5. Security and portability limitations

- The deterministic helper hashes the caller-provided path and anchor without independently sanitizing or canonicalizing them.
- A source-relative path is not interchangeable with an absolute path.
- Source-based anchors redact source strings before hashing. Ruff identity includes the physical
  source line, so changing that line can change the finding identity.
- Hashing a value does not constitute redaction. Existing credential-redaction boundaries remain mandatory.
- The report hash includes serialized findings. Included content must continue to respect privacy and redaction requirements.
- Fingerprint stability is defined by the implemented input contract, not by a general promise that logically similar scans always hash identically.

## 6. Compatibility change policy

The SHA-256 strings are **unversioned in their stored representation**. The deterministic anchor
rules intentionally change which inputs are hashed without changing the digest format.

This change has no data migration. Reports and platform finding rows already written keep their
original fingerprints and remain readable. A fresh scan uses the new source identity rules; it
does not rewrite a historical report or row.

Stored suppressions for changed findings no longer match and appear as `SUPPRESSION_UNMATCHED`.
An old local or platform baseline also retains the old fingerprint, so an affected finding can
appear as new to `no-new-findings`. Review the current scan, fix or explicitly accept its findings,
then capture a new baseline and recreate only suppressions that still represent an accepted
exception. Do not copy a stale fingerprint forward.

Platform retention does not migrate fingerprints: pruning a report artifact clears the report JSON
but keeps the historical scan row and finding rows. Old scan history therefore remains historical;
new scans store new identities. Report consumers should treat finding fingerprints as opaque keys
and must not infer source-line identity from them.

The compatibility review compared every finding of three code bases before and after the change:

| Code base | Findings | Held a line | Shared a DAG or task name | Unchanged |
| --- | --- | --- | --- | --- |
| Airflow's example DAGs | 983 | 153 | 54 | 776 |
| Synthetic benchmark | 1,000 | 40 | 0 | 960 |
| `examples/` | 4 | 0 | 0 | 4 |

No two findings of one policy and file share a fingerprint any more. A comment added as the first
line of every example DAG file changes none of the 983 fingerprints.

Any later change to identity inputs requires an explicit compatibility review of prior reports,
stored suppressions, historical baselines, platform retention, and report consumers. Do not
silently recompute legacy identities.

## 7. Required regression coverage

Maintain frozen reference values for deterministic, semantic, and report fingerprints, along with
properties demonstrating stable line shifts, changed source subjects, redaction, uniqueness, and
suppression behavior.

For the report contract, retain the C18 fixed-fixture digest:

`8050ab09ad677b729bc5287e99347713afc10bf0d87957066b1494442f034e26`

This value must remain unchanged throughout C19.

The current implementation is the executable source of truth; test fixtures and this document guard against unreviewed future changes.
