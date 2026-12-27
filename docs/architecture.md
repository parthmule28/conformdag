# Architecture

ConformDAG checks Apache Airflow repositories against versioned policy packs. It reads Python
source with the standard-library AST and does not import it. The phases that run repository code
or call a model are adapters that the caller passes in.

Related: [security](security.md) for trust boundaries, [development](development.md) to change the
code, [policy authoring](policy-authoring.md) to write a pack.

## Layers

```mermaid
flowchart TD
    subgraph adapters["Adapters"]
        direction TB
        cli
        agent
        platform
    end
    subgraph workflows["Workflows"]
        direction TB
        application
        fixing
    end
    subgraph engine["Engine"]
        scan["scan.py"]
    end
    subgraph domain["Domain"]
        direction TB
        analysis
        checks
        policy
        semantic
        reporting
        runtime
        gates["gates.py, baselines.py"]
        ruff["ruff_adapter.py"]
    end
    subgraph foundation["Foundation"]
        direction TB
        models
        security
        config["config.py"]
    end
    adapters --> workflows
    workflows --> engine
    engine --> domain
    domain --> foundation
```

An arrow means "may import". A package imports from its own layer or from below, never from
above. Nothing below the adapter layer imports Typer, FastAPI, SQLAlchemy, `cli`, `agent` or
`platform`. Only the CLI imports `runtime/`: it passes the Docker executor into the workflow.
The CLI's benchmark command is the only production consumer of `benchmark/`; core, application,
agent and platform modules do not import it. `mise run architecture` checks these rules.

## Scan flow

The CLI and the platform worker differ only in how they build the input and what they do with the
result. Settings come from the command's options, then the platform's repository record, then
`conformdag.yaml`, then package defaults. The provider key comes only from the environment.
`conformdag.yaml` cannot start semantic review or runtime analysis, or name their endpoint or image,
and the files it names must be inside the repository
([ADR 0005](adr/0005-repository-settings-boundary.md)).

```mermaid
flowchart TD
    subgraph command["conformdag scan"]
        c1["cli/scan.py<br/>resolve configuration<br/>build provider and runtime executor if enabled"]
    end
    subgraph server["Platform"]
        p1["routes: insert a queued scan"] --> p2["worker: claim it, start a subprocess"]
        p2 --> p3["runner: resolve configuration<br/>load baseline and platform suppressions"]
    end
    c1 --> x["conformdag.application.execute_scan"]
    p3 --> x
    x --> s["conformdag.scan.scan_repository<br/>discover, parse, check, semantic review,<br/>file suppressions"]
    s --> y["rest of execute_scan<br/>runtime observations, platform suppressions,<br/>sort and fingerprint, quality gates if complete"]
    y --> o1["CLI: render the report, set the exit code"]
    y --> o2["runner: store report and findings, set the status"]
```

`conformdag fix` and `conformdag agent run` call `scan_repository` directly, through
`fixing.run_fix`. They run no semantic or runtime phase. The GitHub Action runs `conformdag scan`.

A failed phase, such as an unparsable file or an unavailable provider, becomes an issue in the
report. A fatal issue marks the report incomplete. `application.classify_report` turns a report
into success, policy failure or incomplete, and the CLI maps that to an
[exit code](user-guide.md#offline-scans-and-reports). Reports are sorted and fingerprinted by
`reporting.normalize_report`; see the [fingerprint contracts](architecture/fingerprints.md).

## Who owns what

Paths are under `src/conformdag/`.

| Package | Owns | Must not own |
| --- | --- | --- |
| `models/` | Pydantic models for configuration, policies, findings and reports | Workflow, I/O |
| `config.py` | Reading `conformdag.yaml` and the provider key | Precedence |
| `analysis/` | File discovery, AST parsing, parse cache, Airflow source records | Policy decisions |
| `checks/` | Check catalogue and deterministic evaluators | Platform, CLI, provider calls |
| `ruff_adapter.py` | Running Ruff's Airflow rules, isolated from repository settings | Policy decisions |
| `policy/` | Pack loading, provenance, validation, hashes, editing | Evaluation |
| `packpull.py` | Cloning, validating and caching a pack from Git | Evaluation |
| `scan.py` | One scan pass over one repository | Transport, persistence, gates |
| `application/` | Configuration precedence, the complete scan workflow, outcome | CLI, HTTP, SQL |
| `reporting/` | Sorting, fingerprinting, suppressions, SARIF, HTML | Exit codes, persistence |
| `benchmark/` | Benchmark models, deterministic and semantic runners, metrics, reports, round trips | Production workflow dependencies |
| `gates.py`, `baselines.py` | Quality-gate rules, baseline identity | Where a baseline is stored |
| `fixing/` | Codemods, patching, re-scan verification | Git, pull requests |
| `semantic/` | Model context, provider client, response cache, semantic findings | Deciding to call a provider |
| `runtime/` | Runtime manifest, image profiles, the Docker call | Deciding to run |
| `security/` | Credential redaction, keeping a path inside a directory | Policy behaviour |
| `platform/persistence/` | ORM models, migration runner, scan transitions, baseline and retention queries | HTTP |
| `platform/services/` | Platform operations on the caller's session | Ordinary commits, HTTP errors |
| `platform/routes/` | HTTP binding, error mapping, commits | Domain operations |
| `platform/runner.py` | Running one claimed scan and storing the result | Claiming, retries |
| `platform/worker.py` | Claiming, timeouts, cancellation, retries, retention | Evaluation |
| `platform/app.py` | App factory, settings, admin check, dashboard files | Queries |
| `platform/hosts.py` | `Host` header check, allowed host names | Settings |
| `agent/` | Triage, verifier, fix branch, pull request, policy review | A second evaluation path, merging |
| `cli/` | Options, phase adapters, output, exit codes | Evaluation rules |

The HTTP request and response models live in `platform/contracts.py`. Old import paths such as
`evaluator.py` and `platform/db.py`, and the helpers in `compat/`, are shims described in
[compatibility](compatibility.md). The former `benchmark_semantic.py` and `roundtrip.py` paths
likewise forward to their owners in `benchmark/`.

## State and transactions

The CLI keeps state only in files: the reports and scaffolds it writes, its scan caches and pulled
packs under `.conformdag/`, the verifier verdicts in the user's cache directory, and source files
patched by `fix --apply` or `agent run`.

Platform state lives in the database (`repos`, `scans`, `findings`, `suppressions`) and in the
policy pack files that the pack routes edit. The API process keeps the list of registered packs in
memory, filled from the workspace file at start and by `POST /api/v1/workspace/load`.

**Commits.** Services flush and never commit, so the route or command that opened the session
commits or rolls back. The exception is the atomic transitions in `platform/persistence/scans.py`
(finish, requeue, cancel, heartbeat), which commit or roll back themselves. Claiming a scan leaves
the commit to the worker.

**Scan status.**

| From | To | Written by |
| --- | --- | --- |
| (new) | `queued` | API route |
| `queued` | `running`, attempt + 1 | Worker claim |
| `running` | `succeeded` | Runner |
| `running` | `failed` | Runner, or the worker if the runner left it running |
| `running` | `queued` | Worker, after a launch failure, timeout or killed runner, with attempts left |
| `running`, heartbeat stale | `running`, attempt + 1, or `failed` with no attempts left | Next claim |
| `queued` or `running` | `cancelled` | API route |

**Attempt fencing.** A claim locks the row (`FOR UPDATE SKIP LOCKED`) and raises `attempts`. The
runner and the worker finish a scan with an update conditioned on `status = 'running'` and on the
attempt they claimed; cancellation is conditioned on `queued` or `running`. When no row matches,
the transaction rolls back, including findings the runner had added. So a cancelled or re-claimed
scan cannot be overwritten by a late result. SQLite ignores the row lock: run more than one worker
only on PostgreSQL.

**Schema.** Alembic migrations in `platform/migrations/` are the only way the schema is created or
changed; nothing calls `create_all`. `serve`, `worker` and `baseline set` run pending migrations
at start under a lock. The runner only connects.

## Policy model

A policy is a contract: ID, version, lifecycle status, severity, ownership, provenance, scope,
invariant, safe path, enforcement, exception rules and a typed configuration.
[Policy authoring](policy-authoring.md) says which fields change a scan.

`conformdag.checks.registry` owns the authoritative `CheckSpec` catalogue and derives the
evaluator, fixability, scaffold and legacy-alias views from it. Deterministic contracts/helpers
live in `checks/common.py`, Airflow evaluator families in `checks/airflow/`, and routing in
`checks/evaluate.py`. `evaluator.py` is a compatibility facade. Evaluator classes implement one
protocol and are registered by check kind in `CHECK_EVALUATORS`.
Legacy policy-ID aliases are separate views, `LEGACY_POLICY_EVALUATORS` among them, and are not
the registry key. Semantic instructions for individual policies sit beside the semantic evaluator.

Design decisions are recorded in the [ADRs](adr/README.md).
