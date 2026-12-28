# ConformDAG user guide

This guide describes `1.0.0b2`. "After `1.0.0b1`" marks what is different from that release; [compatibility](compatibility.md) says
what to do when you upgrade.

## Installation and setup

Run the pinned public beta without installing it globally:

```bash
mise use python@3.12 uv@0.12.0
mise exec -- uvx --from conformdag==1.0.0b2 conformdag version
```

Contributors working from a checkout use the locked development environment:

```bash
mise install
mise run setup
mise exec -- uv run conformdag version
```

Initialize ConformDAG metadata in an Airflow repository:

```bash
mise exec -- uvx --from conformdag==1.0.0b2 conformdag init
```

This creates `conformdag.yaml`, an empty policy pack in `policies/pack.yaml`, a standards document,
an empty suppression file, and `conformdag-workspace.yaml`, which only the
[platform](platform-deploy.md#configure) reads. Until you add policies to the pack, scan with the
[community pack](#community-quickstart-pack): `scan` and `fix` use the empty pack unless you pass
`--policy-pack`.

After `1.0.0b1`, `init` also writes `.conformdag/.gitignore`. It keeps what ConformDAG generates in
that folder out of Git; commit the suppression file. If your repository's `.gitignore` ignores the
whole `.conformdag/` folder, remove that entry, or Git skips the suppression file too.

## Local product demo

From a source checkout, run the entire product with realistic seeded data. It
needs no Docker or credentials. Installing the dependencies needs network
access; running the demo does not:

```bash
mise run setup
mise run ui-build
mise run demo
```

The launcher builds a temporary SQLite database and workspace directory,
seeds realistic repositories, scans, findings, suppressions, and policies
through the real platform worker, and serves the production dashboard. The
server listens on `http://127.0.0.1:8642` by default.

Demo controls:

```bash
mise run demo -- --no-open --port 8765
```

- `--port` overrides the bind port (default `8642`); `--host` overrides the
  bind address. The demo token is fixed, so keep the demo on loopback.
- `--open`/`--no-open` controls whether the browser opens automatically; the
  demo URL and single-admin demo token are always printed to the terminal.
- Press Ctrl-C to stop the server. The temporary SQLite database and every
  seeded workspace file are removed automatically on exit — nothing is left
  behind to clean up, and each run starts from a fresh seed.

The demo is not a production deployment path. The durable team server is
deployed with Docker Compose and persistent storage; see the
[governance platform](#governance-platform) section and the
[platform deploy guide](platform-deploy.md).

## Policy-pack review

```bash
mise exec -- uvx --from conformdag==1.0.0b2 conformdag validate-policies --path policies/pack.yaml
mise exec -- uvx --from conformdag==1.0.0b2 conformdag list-policies --path policies/pack.yaml
mise exec -- uvx --from conformdag==1.0.0b2 conformdag policy show AIR-DET-001 --path policies/pack.yaml
mise exec -- uvx --from conformdag==1.0.0b2 conformdag policy review AIR-DET-001 --path policies/pack.yaml
mise exec -- uvx --from conformdag==1.0.0b2 conformdag policy explain AIR-DET-001 --path policies/pack.yaml
mise exec -- uvx --from conformdag==1.0.0b2 conformdag policy reference all
```

`show` is a concise human summary. `review` adds provenance, configuration,
exceptions, and enforcement details. `explain` emits the complete machine-readable JSON
contract. `reference` documents outcomes, reports, runtime terms, and exit codes.

### Community quickstart pack

For a first scan of a public or unfamiliar repository, use the built-in community pack.
It checks DAG safety (timeouts, retries, and module-scope I/O) without
organization-specific owner or tag rules:

```bash
mise exec -- uvx --from conformdag==1.0.0b2 conformdag validate-policies --path community
mise exec -- uvx --from conformdag==1.0.0b2 conformdag list-policies --path community
mise exec -- uvx --from conformdag==1.0.0b2 conformdag scan \
  --path /path/to/airflow-repo \
  --policy-pack community \
  --format terminal
```

The alias `community` (also accepted as `builtin:community`) resolves to the policy pack
shipped inside the ConformDAG package. Use `policies/pack.yaml` when authoring an
organizational contract in your own repository.

### Pull a pack from Git

```bash
conformdag pack pull git@github.com:acme/airflow-policies.git
```

The copy goes to `.conformdag/packs/<name>/`, with the commit it came from, and the command prints
the path to give to `scan --policy-pack`. Pull again to update it.

In releases after `1.0.0b1`, the stored source has no user name, password or query from the URL. An
SSH address keeps its user name, as in `ssh://git@host/org/repo`. If you pull again from the stored
source, Git asks for credentials in its usual way.

A URL with a password or token works, but the password is then on the command line. These are better
ways to log in:

- a [Git credential helper](https://git-scm.com/docs/gitcredentials), for HTTPS;
- an SSH key, with a `git@host:org/repo` or `ssh://git@host/org/repo` address.

## Configuration precedence

Configuration resolves in this order:

1. command-line options;
2. `conformdag.yaml`;
3. package defaults.

Provider keys and the GitHub token are read only from the environment.
See the [configuration reference](configuration.md) for application, Compose, and maintainer
settings, their defaults, and when each is required.

`conformdag.yaml` belongs to the scanned repository, so it cannot start semantic review or runtime
analysis, or say where they connect or what they run. Those come from command-line options only.
The files it names must be inside the repository; see
[security](security.md#what-the-scanned-repository-can-decide).

## Offline scans and reports

A scan imports repository Python only in runtime analysis, and contacts a provider
only in semantic review. Both are off unless the command asks for them:

```bash
mise exec -- uvx --from conformdag==1.0.0b2 conformdag scan \
  --path . --policy-pack policies/pack.yaml
```

JSON is the canonical machine-readable output. Other projections are:

```bash
mise exec -- uvx --from conformdag==1.0.0b2 conformdag scan --path . --format terminal
mise exec -- uvx --from conformdag==1.0.0b2 conformdag scan --path . --format sarif --output report.sarif
mise exec -- uvx --from conformdag==1.0.0b2 conformdag scan --path . --format html --output report.html
```

After `1.0.0b1`, terminal output lists up to 50 unsuppressed `ERROR`, `FAIL` and `NEEDS_REVIEW`
findings, grouped by file. `[BLOCKING]` marks findings that would block a scan
without a quality gate, and those findings take priority when the list is limited. A configured
gate can change the overall scan outcome. If any findings are omitted, use `--format json` to
see all of them. The final status counts include suppressed findings, whose details are not listed.
This output excerpt comes from a copy of `examples/sample-repository` with its task timeout
set to two days:

```text
Findings needing action: 1
  dags/valid_example.py
    line 18 | FAIL | high | COM-DET-001 [BLOCKING] | task start effective timeout=172800.0 seconds
Status counts (all findings, including suppressed): ERROR=0 FAIL=1 NEEDS_REVIEW=0 PASS=1 NOT_APPLICABLE=0 SKIPPED=0; suppressed=0
```

Use `--no-evidence` when a rendered artifact must exclude source excerpts. Generated
reports should be treated as potentially sensitive even though credential-like values
are redacted.

Source files are decoded as Python decodes them: a byte order mark, a coding cookie, or
UTF-8. A file that is not valid in that encoding is reported like a syntax error, even where
Python's `import` would accept a stray byte in a comment, and the other files are still
scanned. A file's content hash covers its text without the byte order mark,
with `\n` line ends, encoded as UTF-8.

Ruff reads only UTF-8. When a `ruff-air` policy meets a file in another encoding, the scan
reports `RUFF_UNAVAILABLE`, has no Ruff findings for any file and is incomplete (exit 3).
The message names each file Ruff could not read, relative to the repository, and why; convert
those in another encoding to UTF-8. Any other Ruff failure, such as a rule it does not know, a
crash or a timeout, reports the same code with what Ruff said, shortened and with credentials
redacted. If the rules of a `ruff-air` policy select `E902` (`E902`, `E9` or `E`), there is no
`RUFF_UNAVAILABLE` for a file Ruff cannot read: that policy gets an `E902` finding for it, and
no Ruff rule of any policy checks it.

Exit codes are `0` for a complete successful run, `1` for a complete blocking policy
failure, a rejected or escalated agent verdict, or a residual from `fix --apply`, `2` for invalid
input/configuration, and `3` for an incomplete scan. `fix` and `agent run` use `3` for an incomplete
first scan even when a residual or rejected verdict would otherwise give exit code `1`.

### What a scan could not check

A report lists under `issues` what the scan could not check, and suppressions that did not apply.
Each issue has a code, a message and, when it is about one file, a path. A fatal issue, such as
`PARSE_ERROR`, leaves the scan incomplete (exit 3), so do not read its findings as a pass. A
non-fatal issue, such as `SETTINGS_NOT_CHECKED`, does not change the exit code.
`EVALUATION_ERROR` only counts the findings it is about. The `ERROR` findings in the JSON, SARIF
or HTML report name the files. `INVALID_PATH_ENCODING` means discovery skipped a Python file whose
name or a parent folder name is not valid UTF-8; rename it before scanning it.
`NO_SOURCE_FILES` is fatal: no file matched `scan.include`, which is `dags/**/*.py` below the
scanned path unless `conformdag.yaml` says otherwise. Scan the repository, not its `dags/` folder.
`NO_POLICIES_CHECKED` is not fatal: the pack is empty, as after `conformdag init`, or none of its
policies was checked, for example because all of them need `--semantic`. Its 0 findings are no pass.

After `1.0.0b1`, every format shows the issues, and the message of a `PARSE_ERROR` ends with the
line when the parser gives one. With `--format terminal`, the report names the fatal issues. The
other formats also print them on stderr before the summary line, as
`fatal: <path> [<code>] <message>`, so a log shows them when the report goes to a file.

- Terminal: under `Why the scan is incomplete` and `Other issues`. Every fatal issue is listed. Of
  each non-fatal code, the first 20 are listed and the rest are counted.
- HTML: tables above the findings.
- SARIF: `executionSuccessful` and `toolExecutionNotifications` in the run's `invocations`. A fatal
  issue has level `error`, a non-fatal one `warning`. GitHub code scanning does not show them.

GitHub code scanning does not process the SARIF file of an incomplete scan, which has
`executionSuccessful: false`. The upload ends in the processing error "unsuccessful execution", so
the findings of that scan do not appear there, and `github/codeql-action/upload-sarif` fails its
step. To upload results, clear the fatal issues, for example by fixing the file that cannot be
checked or excluding it with `scan.exclude` in `conformdag.yaml`. The ConformDAG GitHub Action
stops after exit 3 and does not upload.

## Suppressions

A suppression is a time-bounded, owned exception for one exact finding fingerprint and
policy ID. It requires a reason and expiry. Expired suppressions reopen findings;
duplicate or unmatched records are reported so stale exceptions remain auditable. A
suppression does not change the policy contract or hide unrelated future findings.

To add one, copy `policy_id` and `fingerprint` from `scan --format json` into
`.conformdag/suppressions.yaml`. The [policy guide](policy-authoring.md#suppressions) has an example.

## Baselines

A baseline is an earlier report. With it, a pack can block only what is new:

```bash
conformdag scan --path . --format json --output baseline.json
conformdag scan --path . --baseline baseline.json --format terminal
```

It has an effect only when the pack has a [quality gate](policy-authoring.md#quality-gates) with the
rule `no-new-findings`. The community pack has no gates.

## Deterministic fixes

`conformdag fix` proposes source patches for deterministic findings, verifies them by
re-scanning an isolated patched copy, and writes nothing unless `--apply` is passed:

```bash
mise exec -- uvx --from conformdag==1.0.0b2 conformdag fix --path .
```

Pass the `--policy-pack` that you scan with, for example `--policy-pack community`.

**Do not use `--apply` with `1.0.0b1`.** It can write DAG files that Airflow cannot load. The
[README](../README.md#quick-start) says what to check if you ran it.

Dry run prints a unified diff identical to what `--apply` would write, in each file's own
encoding, so `git apply` of the verified diffs writes the same bytes. Proposed-only diffs
are part of the same output, so remove them before applying it. Generation is
deterministic: identical inputs produce byte-identical diffs. Every finding carries a
machine-readable remediation payload (action, target anchor, concrete configured value),
so agents and other tools can act on the report JSON without re-reading the repository.

The fixability matrix is explicit per fix kind:

- `required-owner`, `required-tags`, `execution-timeout`, `retry-bounds` and
  `catchup-policy` are mechanical autofix; a patch is applied only after a re-scan of
  the patched copy verifies its file. `catchup-policy` is not fixed by `1.0.0b1`.
- `top-level-io` produces a proposed-only structural move diff that is never applied,
  including under `--apply`.
- `forbidden-operators` and other judgment-call kinds are reported as not fixable
  with remediation guidance.

A fix edits the call on the reported line. For a DAG or task made by a decorator, that is the `@dag`
or task decorator, and a bare one gains parentheses. For a copy made by `.override()`, it is that
call. The call is left as written, with a residual, when the line holds several calls that no name
tells apart, when the call unpacks a mapping that may already set the keyword, or when the value to
replace holds a comment.

A timeout or retry finding is reported as not fixable, with what to do, when the value may differ
when Airflow runs, when `@setup` or `@teardown` has no `@task` below it (neither takes settings), and
when the new value would also replace what an `.override()` copy takes from `default_args`.

A new `timedelta` value needs `datetime.timedelta`. Unless a module-level import already stands above
every use, the fix adds one that does, usually after the first run of imports. If the file also binds or
deletes the name `timedelta`, or star-imports after it is imported, the value is left for you.

The `required-tags` fix appends to a list literal, or adds `tags=[...]`. A missing `owner` key is
written as `owner:<name>`, with the owner that `default_args` writes as a string. If the DAG has a
finding from the owner policy, suppressed or not, the name is written only when the same patch fixes
that finding; otherwise the tags finding is a residual. Other tags values, and a DAG with no such
owner, are left for you.

The `required-owner` fix writes `default_args["owner"]`, the place Airflow reads the owner from. It
edits a `default_args` dict literal, or the dict a name stands for when only DAG calls use that name.
Anything else is left unchanged and reported as a residual. `1.0.0b1` writes `DAG(owner=...)`
instead, which Airflow does not load; see [compatibility](compatibility.md#the-owner-argument-of-dag).

`--apply` writes only verified patches, and each file is verified on its own:

- The patch changes only the settings being fixed, plus at most one `from datetime import timedelta`.
  All other code, comments included, stays as written.
- The findings being fixed are gone, and the re-scan shows no `FAIL` or `ERROR` finding and no
  fatal issue on the file that the first scan did not show.

A finding that gets no edit is a residual and counts as a problem that was there before, so the other
findings of its file are still fixed. Some fixes take a second pass, such as `retry_delay` after
`retries` on one task. If that pass refuses a fix, or a finding is still reported after its edit, the
file is left untouched and each finding being fixed in it is a residual. Problems in other files do
not block a file. If the re-scan itself fails, no further file is verified. A residual gives the file
and line, and says why and what to do by hand. With `--apply`, a residual gives exit code 1 after a
complete first scan, also when other fixes were applied.

What the first scan could not check is not fixed either. `fix` prints a `not checked` line for each
fatal issue of that scan, with the issue code and the path if there is one, such as a file that does
not parse. `conformdag scan` says what is wrong. `fix` then exits 3, with or without `--apply`.

A patch keeps the file's encoding, byte order mark and line ends; an added line takes the
end of the line above it. A fix that the file's encoding cannot hold is a residual. So is
a file that no longer holds the scanned bytes just before it is written. That check does
not lock the file, so do not edit sources while `--apply` runs.

## Semantic review

Semantic evaluation is BYOK, opt-in, and networked. It runs only with `--semantic`, sends to the
URL in `--semantic-base-url`, and reads the key from `CONFORMDAG_MODEL_API_KEY`.

The base URL must have an HTTP or HTTPS scheme and a usable host and port. HTTP is limited to
`localhost`, `127.0.0.1`, and `[::1]`; invalid addresses are reported as input errors without
echoing URL credentials.

Other settings can live in `conformdag.yaml`:

```yaml
semantic:
  model: deepseek/deepseek-v4-flash
  temperature: 0.0
  max_input_tokens: 32000
  max_output_tokens: 4000
  max_concurrency: 4
  native_structured_output: true
  cache_path: .conformdag/semantic-cache.json
```

The cache path must be inside the repository. A file there that is not a cache is left unchanged,
and the review runs without saving its answers.

A cached answer is reused only for the same server, model, policy, context and settings. The server
is the scheme, host, port and path of the base URL; its user, password and query are not part of it.

Inject the key into only the child process. With Infisical, for example:

```bash
infisical run --env=dev --path=/ -- \
  mise exec -- uvx --from conformdag==1.0.0b2 conformdag scan \
  --path . \
  --semantic \
  --semantic-base-url https://openrouter.ai/api/v1 \
  --semantic-model deepseek/deepseek-v4-flash \
  --semantic-structured-output
```

Before each request, ConformDAG bounds and redacts context locally. Repository text is
delimited as untrusted evidence, model tools are disabled, and responses must satisfy a
strict schema. The normalized cache stores validated decisions and audit metadata—not
API keys or raw provider payloads. Use `--preview-model-context` to inspect exactly what
would be sent without calling a provider.

Provider-backed accuracy measurements are not part of the current public corpus. The
deterministic benchmark therefore reports semantic baselines as `not_executed`. Recorded
provider smoke measurements cover integration, provenance, schema rejection, and cache
behavior—not model accuracy; see the [release checklist](release.md).

## Runtime inspection

Runtime mode starts only with `--runtime` or `--runtime-image`. It imports DAGs inside a
constrained Docker container after validating a host manifest. Supported profiles use no network, a read-only repository and root filesystem,
a non-root user, dropped capabilities, `no-new-privileges`, and bounded resources:

```bash
mise exec -- uvx --from conformdag==1.0.0b2 conformdag scan --path . --runtime 3.3.0
```

The profile image is pulled and resolved to an immutable digest before execution. Airflow
3.3.0 is the maintained beta profile. Airflow 2.11.2 was initially evaluated as a
compatibility profile but excluded before publication because it reached upstream end of
life and would weaken the beta's security/update maintenance boundary. Docker and the
selected image are trusted dependencies, so this boundary is not a perfect sandbox. A
custom runtime image is unsupported and must be pinned by digest in `--runtime-image`.

The container may run for `runtime.timeout_seconds` from `conformdag.yaml`, 300 seconds by
default. At that limit, or when you press Ctrl-C, ConformDAG stops and removes the container that
it started, and no other one. After a timeout the scan is incomplete (exit 3), and the
`RUNTIME_EXECUTION_ERROR` issue in the JSON report gives the number of seconds. If the container
may still exist, standard error names it and gives the command that removes it; after a timeout
the issue does too. Ending ConformDAG in another way, for example with `kill`, can leave the
container running.

## Benchmarks and local gates

```bash
mise run check
mise run benchmark
mise run test:coverage
mise run schema
mise run security
mise run privacy
```

Save deterministic benchmark evidence with:

```bash
mise exec -- uvx --from conformdag==1.0.0b2 conformdag benchmark benchmarks/synthetic \
  --policy-pack policies/pack.yaml \
  --output .conformdag/benchmark-report.json \
  --technical-report .conformdag/benchmark-report.md
```

The checked-in benchmark verifies fixture hashes, provenance, and labels before running
240 offline cases across 6 policy populations. Each population contains 40 cases:
20 violations and 20 valid or safe-counterexample cases. It reports per-policy and
aggregate quality metrics plus explicit `null`/provenance values for measurements
unavailable without a semantic corpus or provider telemetry.

## Agentic fix loop

`conformdag agent run` turns findings into human-merged pull requests. The agent
is a tool user of the deterministic engine, never a second evaluation path:
triage and patch generation are pure rules, the deterministic re-scan proves
policy compliance, and an LLM performs only one bounded role — a semantic
sanity review of the diff against a strict verdict schema (`approve`, `reject`,
or `escalate`; reject and escalate block the pull request).

Configure the verifier and pull-request environment variables as described in the
[configuration reference](configuration.md#application-settings).

`agent run` prints a `fixed` line for each finding whose fix is in a verified patch, and the pull
request lists the same findings. A finding that could be fixed but was refused or held back is
printed with the `manual` lines, with the reason.

`agent run: nothing to fix` is printed only after a complete scan. When the first scan could not
check everything, for example because a file does not parse, the last line says that the scan is
incomplete and names the files. `agent run` exits 3; an incomplete scan takes precedence over a
rejected or escalated verifier verdict, which otherwise exits 1.

The pull request targets `main`. `--open-pr` pushes the branch with your own Git
credentials and opens the pull request with the token, which is meant to be a
GitHub App installation token with `pull_requests: write`. There is no merge,
approve, or force-push capability in the harness by construction.

The commit holds what `git add` would store for each fixed file, so line end settings,
`.gitattributes` and filters apply. A fixed file with uncommitted edits is refused.

```bash
mise exec -- uvx --from conformdag==1.0.0b2 conformdag agent run --path .
mise exec -- uvx --from conformdag==1.0.0b2 conformdag agent run --path . --open-pr
```

Safety properties: every mechanical patch comes from the deterministic codemod
registry; a PR holds only patches that the re-scan verified and, unless you pass
`--no-verifier`, needs the verifier's approval.

The verifier is sent the result of the re-scan, the fixed findings and the patch,
credential-redacted and delimited as untrusted evidence. At most 20 findings are listed, one
line each, with a count of the rest. File names, explanations and patch lines cannot contain
the delimiters or pass for a line of the evidence itself. A patch that is too long to show in
full is marked as cut off.

Verdicts are cached in `$XDG_CACHE_HOME/conformdag/agent-verdicts.json`, by default
`~/.cache/conformdag/agent-verdicts.json`, never in the scanned repository. A relative
`XDG_CACHE_HOME` is ignored. A cached verdict is used only for the same patch, evidence, model
and endpoint (scheme, host, port and path). The file holds verdicts and their redacted reasons,
and only you can read it; delete it to ask the model again. Without a home directory, or when
the file cannot be written, the run works without a cache.

`conformdag agent policy-review` aggregates scan reports on disk into a
governance proposal (fail rates, suppression rates, stale suppressions) for the
next pack version — committing and tagging the pack remains a human git
operation.

## Governance platform

The self-hosted team server (dashboard API, durable scan worker, Postgres) is
deployed with Docker Compose. See the [platform deploy
guide](platform-deploy.md) for the documented deploy, workspace registration,
the stable `/api/v1` contract, and the single-admin authentication posture.

## Current limitations

- The scanner reads a bounded subset of Python and Airflow syntax. It reads DAGs from
  `DAG(...)` calls and `@dag` functions. It reads tasks from operator and sensor calls and
  their `.partial()`, from `@task`, `@task.<kind>`, `@setup` and `@teardown` functions, and
  from `.override()` of such a function in the same file.
- An `*Operator(...)` call, `DAG(...)` and `@task` count wherever they are imported from.
  The other forms count when the file's imports show that they come from Airflow. Timeout and
  retry checks therefore skip a sensor class of your own, `.partial()` of your own operator, and
  `@my_dag.task.bash`. A task group is known by the names `TaskGroup` and `task_group`, not by an
  alias.
- `@asset` and `@asset.multi` functions are not read as DAGs, so the owner, tag, start-date
  and catchup checks report nothing for them.
- Settings are read without running the file: constants, names, dicts, lists, durations,
  dates and simple expressions built from them, `**` arguments, and the `default_args` of
  task groups. Nothing is imported from other files.
- A name is certain only in simple code. A number, string or date is certain when it is
  bound in straight-line code. A dict or list is certain when it is bound once and every use
  of it only reads it, or is `NAME[key] = value` or `NAME.update(...)` in straight-line code.
  Passing it to a function, giving it a second name, or `pop`, `append` or `+=` makes it
  uncertain.
- Where a setting depends on a name that is not certain, it is taken to be the value last
  assigned to the name. A finding on it is left for you to fix.
- The report has a `SETTINGS_NOT_CHECKED` issue for a DAG or task with such a setting, with a
  part of `default_args` or `**` that cannot be read, or with a `catchup` that cannot. The
  issue does not change the exit code. See [what a scan could not check](#what-a-scan-could-not-check).
- An unresolved retry or timeout setting is reported as an error and leaves the scan
  incomplete.
- Changes to `dag.default_args` or `dag.tags` after the DAG is made are not followed.
- A task function, or a function that makes an operator, does not get the `default_args` of
  a task group around the place that calls it, or of `.override()` on a task group. A
  function that several DAGs use is read as part of one of them. A finding on a setting that
  these may give is left for you to fix.
- Runtime mode requires Docker and does not replace review of untrusted code.
- Semantic findings depend on the configured provider and remain advisory unless their
  policy contract declares blocking behavior or an `always-block` gate lists the policy.
- The dashboard SPA covers repo status, scan triggering, history, findings,
  suppression management, and exports; multi-user RBAC, MCP for IDE agents, SSO
  pack download, and signed policy distribution are follow-up capabilities.
