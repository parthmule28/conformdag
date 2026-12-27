# Writing a policy pack

A policy pack is one YAML file: a list of policies and optional quality gates. Each policy cites
a section of a standards document and pins the hash of that document, so a changed standard
stops the scan until someone reviews the policy.

## Commands

`policy new` and `policy hash` are not in `1.0.0b1`. Run ConformDAG from a source checkout, in
the root of the repository that holds your pack:

```bash
conformdag() { uv run --project /path/to/conformdag conformdag "$@"; }
conformdag init
```

`init` creates `conformdag.yaml`, `conformdag-workspace.yaml`, `policies/pack.yaml`,
`standards/dag-authoring.md`, `.conformdag/suppressions.yaml` and `.conformdag/.gitignore`. It
skips files that already exist.

## Example

The standards document, `standards/dag-authoring.md`:

```markdown
# DAG authoring standard

## Ownership

Every DAG names an owning team.

## Retries

A task retries at most three times.
```

Print a starting block for a check, and the hash of the document:

```bash
conformdag policy new ORG-DET-001 --kind effective-owner
conformdag policy hash standards/dag-authoring.md
```

Paste the block under `policies:` as a list item. Replace each `TBD`, and set `source.section`
yourself: `policy new` picks the last `##` heading. The finished `policies/pack.yaml`:

```yaml
schema_version: "1"
id: data-platform
version: 1.0.0
policies:
  - id: ORG-DET-001
    title: Every DAG has an owning team
    version: 1.0.0
    status: ACTIVE
    severity: high
    ownership: {owner: data-platform}
    source:
      document: standards/dag-authoring.md
      section: Ownership
      content_hash: 9e1d9c1c8bdfef1c5374c931064bfb64b01f9ce92393c9a79cfed9d61e981713
    invariant: Every DAG resolves to an approved owning team.
    safe_path: Set default_args["owner"] to data-platform or analytics.
    enforcement: {type: deterministic, deterministic_checks: [effective-owner]}
    configuration: {kind: required-owner, allowed_values: [data-platform, analytics]}
  - id: ORG-DET-002
    title: Task retries are bounded
    version: 1.0.0
    status: ACTIVE
    severity: medium
    ownership: {owner: data-platform}
    source:
      document: standards/dag-authoring.md
      section: Retries
      content_hash: 9e1d9c1c8bdfef1c5374c931064bfb64b01f9ce92393c9a79cfed9d61e981713
    invariant: A task retries at most three times.
    safe_path: Set retries to 3 or less.
    enforcement: {type: deterministic, deterministic_checks: [retry-bounds]}
    configuration: {kind: retry-bounds, max_retries: 3}
quality_gates:
  - id: merge
    rules:
      - {type: max-severity, severity: high}
```

Validate it:

```bash
conformdag validate-policies --path policies/pack.yaml
```

```text
valid policy pack: data-platform 1.0.0 (2 policies)
```

Now save this DAG as `dags/example.py` and scan:

```python
from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG

with DAG("example", schedule=None, default_args={"owner": "nobody", "retries": 10}):
    BashOperator(task_id="run", bash_command="true")
```

```bash
conformdag scan --path . --format terminal
```

The scan exits `1`, because the gate fails on the `high` owner finding. Change the owner to
`analytics` and it exits `0`, although the `medium` retry finding is still reported. After
`1.0.0b1`, the terminal output lists both findings. `[BLOCKING]` shows which findings would
block by default, before the quality gate is applied:

```text
Findings needing action: 2
  dags/example.py
    line 4 | FAIL | high | ORG-DET-001 [BLOCKING] | effective owner='nobody' source=DAG.default_args.owner is absent or not approved by policy
    line 5 | FAIL | medium | ORG-DET-002 [BLOCKING] | task run effective retries=10 retry_delay=300 seconds
Status counts (all findings, including suppressed): ERROR=0 FAIL=2 NEEDS_REVIEW=0 PASS=0 NOT_APPLICABLE=0 SKIPPED=0; suppressed=0
```

## Provenance

`source.document` is looked up next to the pack, then one directory up, then in the scanned
repository. When the pack lies in the scanned repository, the pack and its documents must resolve
inside that repository. `source.section` must appear in the document. `source.content_hash` must be the
SHA-256 of the whole document, which `policy hash` prints. Otherwise validation and scans exit
`2`, so every edit to a standard needs a new hash in each policy that cites it.

## Checks

List one check per policy. A name that is not in this table, or a check with another
`configuration.kind`, stops the pack from loading, and the message says what to write
(see [packs written for `1.0.0b1`](compatibility.md#policy-packs-written-for-100b1)).

| Check | `configuration.kind` | Reports |
| --- | --- | --- |
| `effective-owner` | `required-owner` | A DAG owner that is missing or not allowed |
| `tags` | `required-tags` | A DAG with no tag for a key in `required_keys`, or a `key:value` tag whose value is not allowed |
| `effective-timeout` | `execution-timeout` | A task whose `execution_timeout` is missing or outside the bounds |
| `retry-bounds` | `retry-bounds` | A task whose `retries` or `retry_delay` is outside the bounds |
| `module-scope-io` | `top-level-io` | A module-level call named in `forbidden_calls` |
| `module-scope-variables` | `module-scope-variables` | A module-level call named in `patterns` |
| `operator-allow-list` | `forbidden-operators` | A use of an operator listed in `operators` |
| `start-date-freshness` | `start-date-freshness` | A `start_date` that is missing, too old or has no timezone |
| `catchup-policy` | `catchup-policy` | `catchup=True` |
| `sensitive-logging` | `sensitive-logging` | A module-level constant with a credential-like name |
| `dynamic-dag-factory` | `dynamic-dag-factory` | A module-level loop that creates DAGs |
| `ruff-air` | `ruff-air` | Violations of the listed Ruff `AIR` rules |

Before you rely on a check:

- `retry-bounds` uses what Airflow gives a task that sets nothing: no retries, and a
  `retry_delay` of 300 seconds. A task with no retries and no `retry_delay` is not held to the
  delay bounds.
- `approved_default_seconds` is assumed for a task that gets no `execution_timeout` from itself
  or `default_args`, so that task passes when the default is within the bounds. Leave the
  setting out to require an explicit timeout.
- `forbidden_calls` and `patterns` match a call as written. `requests.get` does not match
  `from requests import get`, so list each spelling.
- `sensitive-logging` does not inspect logging calls, and `logging_calls` has no effect.
- `effective-owner` reads `default_args["owner"]`. It fails a `DAG(owner=...)` argument, which
  Airflow does not accept.
- Owner, tag, start-date and catchup checks read `DAG(...)` calls and `@dag` decorators. They
  report nothing for an `@asset` function.
- The body of a `@dag` function counts as module level, because Airflow runs it each time it
  parses the file. The bodies of the functions in it do not.
- A deterministic policy with no `deterministic_checks` is skipped, unless its ID has a
  [legacy alias](compatibility.md).

Write semantic policies by hand, with `enforcement.type: semantic`. They run only with semantic
review, and their findings block only with `enforcement.blocking: true` or an `always-block`
gate.

## Fields that do not change a scan

Only `ACTIVE` policies are evaluated. These fields are stored and shown, but change no result:

- `scope`. Choose files with `scan.include` and `scan.exclude` in `conformdag.yaml`.
- `exceptions`. Every suppression needs a reason and an expiry.
- `ownership.approvers`, `approved_at`, `review_before` and `expires_at`. An expired policy
  still runs.
- `enforcement.blocking` on a deterministic policy. Its findings always block.
- `enforcement.model_check`, `enforcement.allow_abstention` and `tags`.

## Quality gates

A blocking finding is an unsuppressed `FAIL` or `ERROR` from a deterministic policy, or from a
semantic policy with `blocking`. Without gates, any blocking finding fails a scan. With gates,
the gates decide instead, and every gate must pass. Gates run only on a complete report.

| Rule `type` | Passes when |
| --- | --- |
| `max-severity` | No blocking finding is at or above `severity` |
| `max-findings` | There are no blocking findings, or fewer than `count` |
| `no-new-findings` | Every blocking finding is in the `--baseline` report. Without one, all are new |
| `failure-rate` | Blocking findings are under `max_percent` percent of all findings, passes included. `0` never passes |
| `always-block` | No policy in `policy_ids` has an unsuppressed `FAIL` finding, blocking or not |

`--baseline` takes the JSON report of an earlier scan. The
[user guide](user-guide.md#offline-scans-and-reports) lists the exit codes.

## Suppressions

A suppression exempts one finding until a date. Add it to `.conformdag/suppressions.yaml`
(`scan.suppressions` changes the path), with `policy_id` and `fingerprint` copied from the JSON
report:

```yaml
suppressions:
  - policy_id: ORG-DET-002
    fingerprint: a0f22ac286b6b50dbad6b0d3932150249347e8cbfffc0b43d96ce378700b6d91
    reason: The source system drops connections at month end.
    owner: data-platform
    created_at: "2026-12-25T00:00:00Z"
    expires_at: "2027-01-31T00:00:00Z"
```

All six fields are required. Write both times with an offset, such as `Z` or `+02:00`. A time
without one is read as UTC, here and in the platform API.

The fingerprint covers the policy version, the file path and what was found, so a change to any
of them can end the match. The report's `issues` list expired, unmatched and duplicate entries.
A suppression made in the platform is not tied to a repository: it applies wherever the same
fingerprint occurs.
