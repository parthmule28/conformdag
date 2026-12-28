# Development

Read [architecture](architecture.md) first. [CONTRIBUTING.md](../CONTRIBUTING.md) covers pull
requests.

## Setup

[mise.toml](../mise.toml) pins Python, uv and Node.

```bash
mise install
mise run setup
mise run ui-install     # only for the dashboard or API types
```

Run `mise run setup` rather than relying on `uv run`: a plain `uv run` does not install the
`platform` extra, and the platform tests then fail to import.

## Everyday commands

| Command | What it does |
| --- | --- |
| `mise run check` | The local gate: format check, lint, types, tests, pack validation, dependency inventory, schema drift, import layers |
| `mise run test` | Tests, without the `runtime`, `postgres` and `stress` markers |
| `mise run test:coverage` | The same tests with the 90% coverage gate |
| `mise run test:postgres` | PostgreSQL suite |
| `mise run test:stress` | Repeated races on PostgreSQL |
| `mise run test:runtime` | Tests of the Docker runtime boundary; they fake Docker |
| `mise run test:runtime-smoke` | With Docker: load the shipped DAGs and the `fix --apply` output in the Airflow image, then check the recorded setting values; needs `CONFORMDAG_RUNTIME_PROFILE=3.3.0` or `3.4.1` |
| `mise run architecture` | Check which layer imports which; part of `check` |
| `mise run schema:update` | Regenerate `schemas/`; `mise run schema`, part of `check`, only checks them |
| `mise run api-types` | Regenerate the OpenAPI snapshot and TypeScript types; `--check` only checks them |
| `mise run ui-install` | Install the locked frontend development dependencies |
| `mise run ui-test` | Run dashboard component tests |
| `mise run ui-e2e-install` | Install Chromium and system dependencies for browser journeys |
| `mise run ui-e2e-typecheck` | Type-check browser journey sources |
| `mise run ui-e2e` | Run browser journeys |
| `mise run ui-check` | Type-check and build the dashboard |
| `mise run ui-build` | Install frontend dependencies, then build the dashboard into the Python package |
| `mise run build` | Build the wheel and sdist, dashboard included |
| `mise run demo` | Local dashboard with seeded data |

Format with `mise exec -- uv run ruff format src tests scripts devtools`. `mise run format` formats the
whole tree, Markdown code blocks included.

CI runs `check`, and also coverage, API type drift, the frontend tests and browser
journeys, the benchmark, the runtime and PostgreSQL suites, dependency and secret audits, and a
macOS run. A separate weekly workflow repeats the stress scenarios.

## Tests

Run one test:

```bash
mise exec -- uv run pytest tests/test_gates.py::test_no_new_findings_rule_compares_fingerprints_against_baseline -x --tb=short
```

A path or `-k` on its own also selects the `postgres` and `stress` tests, which fail without a
database:

```bash
mise exec -- uv run pytest tests/platform -k suppression -m "not postgres and not stress"
```

Three markers exist. `runtime` tests fake Docker and run without it. `postgres` and `stress` need a
throwaway PostgreSQL 17 on loopback, with a role whose name contains `c26` and `test`; the harness
refuses anything else.

```bash
docker run -d --rm --name conformdag-test-pg -e POSTGRES_USER=c26_test_admin \
  -e POSTGRES_PASSWORD=throwaway -p 127.0.0.1:55432:5432 postgres:17-alpine
# wait until it accepts connections
CONFORMDAG_TEST_POSTGRES_DSN=postgresql+psycopg://c26_test_admin:throwaway@127.0.0.1:55432/postgres \
  mise run test:postgres
docker rm -f conformdag-test-pg
```

`tests/fixtures/airflow_values` holds small DAG files and what Airflow sees in them. After
adding or changing one, run `mise exec -- uv run python scripts/airflow_values.py` to record it
again; `--check` compares without writing. Both need Docker.

[tests/README.md](../tests/README.md) says which directory owns which behavior. The
[stress scenarios](../tests/stress/README.md) use the same database and take about a minute.

## Add a deterministic check

`CatchupPolicyEvaluator` is a small one to copy. The steps use `max-active-runs` as the new kind.

1. `src/conformdag/models/policy.py`: add `MaxActiveRunsConfig(ConformModel)` with
   `kind: Literal["max-active-runs"] = "max-active-runs"` and its settings. Append it to the
   `PolicyConfiguration` union.
2. `src/conformdag/models/__init__.py`: import it and add it to `__all__`.
3. `src/conformdag/checks/airflow/scheduling.py`, or the family module that fits: add an evaluator
   with a `policy_id` and `evaluate(context: EvaluationContext) -> list[Finding]` that returns
   `finding(...)` values. Export it from `checks/airflow/__init__.py`. The last argument of
   `finding` identifies the finding; follow `dag:<variable or line>:<check>`, and see the
   [fingerprint contracts](architecture/fingerprints.md). A DAG argument that is not a literal
   reads as `None`.
4. `src/conformdag/checks/registry.py`: add a scaffold function and a `CheckSpec` in
   `_build_check_specs`, above `idempotence`. Use `Fixability.MANUAL` and empty
   `legacy_policy_ids`.
5. Add a test in `tests/checks/`, using `evaluate` from `analysis.check_pack_support`.
6. Run `mise run schema:update` and `mise run api-types`.
7. `frontend/src/api.contract.ts`: add the kind to the list of check kinds it asserts.
8. Update the tests that pin the public surface; each fails until you do.
   - `tests/checks/test_registry.py`: fix kind, fixability, scaffold and executable-kind count
   - `tests/test_fixing.py`: fixability matrix
   - `tests/models/test_import_contract.py`, `tests/models/test_legacy_contract.py`,
     `tests/models/test_owners.py` and `tests/test_distribution.py`: exported names and counts
   - `tests/models/test_legacy_contract.py` and `tests/runtime/test_runtime_contract.py`: the hash
     of `schemas/policy-pack.json` (`sha256sum` prints it)
   - `tests/test_api_types.py`: OpenAPI component count
   - `tests/platform/test_platform_packs_gates.py`: the union listed in an error message
9. Run `mise run check` and `mise run ui-check`. `check` does not compile the dashboard.

Then [put it in a policy pack](policy-authoring.md).

To make the check fix its findings, set `Fixability.AUTOFIX`, have the evaluator attach a
`RemediationPayload`, register a codemod under the `fix_kind` in `FIXERS`
(`src/conformdag/fixing/codemods.py`), and list it in the [user guide](user-guide.md).

## Add an analysis family

`SourceModel`, `DagRecord` and `TaskRecord` describe Airflow Python. Give another family its own
records instead of adding fields to them. Ruff is the existing second source of facts; copy how it
is wired.

1. `src/conformdag/analysis/`: a new module with frozen dataclasses for what you extract and a
   function that finds and parses the files. It never executes them.
2. `scan_repository` in `src/conformdag/scan.py`: run it only when an active policy needs it, as
   for Ruff. Report a failure as a fatal `RunIssue`, so a skipped check never looks like a pass.
3. Pass the result to `evaluate_deterministic` (`checks/evaluate.py`) as a new keyword argument,
   and add a field with a default to `EvaluationContext` (`checks/common.py`).
4. Add its checks as [above](#add-a-deterministic-check). `RuffAirEvaluator` reads the extra
   field.
5. If it reads files other than the discovered Python sources, add them to `files_scanned` and
   `input_hashes` in `scan_repository`, so that the report fingerprint covers them. Also copy them
   in `_scan_patched_copy` (`fixing/engine.py`): fixes are verified in a copy that holds only the
   Python sources.

## Add a transport adapter

An adapter is a new way to start a scan and return its result. `cli/scan.py` and
`platform/runner.py` are the two examples. It calls the application layer and evaluates nothing
itself.

1. Put it in its own package under `src/conformdag/`. Nothing below the adapter layer may import
   it. Give it a layer and a rule in `scripts/verify_architecture.py`, which rejects a package it
   does not know.
2. Build the configuration with `resolve_effective_configuration(root,
   invocation_overrides=ScanOverrides(...))`.
3. Call `execute_scan(ScanOptions(repository_root=root), configuration)`. Pass
   `semantic_provider` or `runtime_executor` only when your caller asks for them. Without them a
   scan calls no provider and no Docker, whatever the repository's `conformdag.yaml` says.
4. Turn the report into an answer with `classify_report`. Catch `ValueError`, which covers bad
   input and invalid packs, and pass messages through `redact_credentials`.
5. For anything beyond a scan, call `policy.editing`, `fixing.run_fix` or
   `platform.services` (on a session that you commit). Do not repeat their logic.
6. Add the package to the [ownership table](architecture.md#who-owns-what).

## Change the database schema

1. Edit the ORM classes in `src/conformdag/platform/persistence/models.py`. Give a new column a
   default or make it nullable, so existing rows stay valid.
2. Generate a revision from a scratch database at the current head. `NNNN` is one more than the
   newest file in `src/conformdag/platform/migrations/versions/`.

   ```bash
   export CONFORMDAG_PLATFORM_DSN=sqlite:////tmp/conformdag-revision.db
   mise exec -- uv run alembic -c src/conformdag/platform/alembic.ini upgrade head
   mise exec -- uv run alembic -c src/conformdag/platform/alembic.ini revision --autogenerate --rev-id NNNN -m "short name"
   ```

3. Read the generated file and format it. Autogenerate sees a rename as a drop and an add, and
   writes no data migration. Keep `downgrade` working.
4. Update the tests that pin the schema.
   - `tests/platform/fixtures/persistence_metadata.json`: add each column by hand: name, type,
     SQLite DDL, PostgreSQL DDL, nullable, primary key, autoincrement, default
   - `tests/test_distribution.py`: the revision name, in both lists
   - `tests/platform/test_postgres.py`: the head revision
   - tests that read or write an older schema through ORM classes fail with "no such column":
     select or insert only the old columns, in `tests/platform/test_migration_replay.py` and
     `tests/platform/test_postgres.py`
5. Run `mise run check` and `mise run test:postgres`, then delete the scratch database.

## Add or change an API contract

1. `src/conformdag/platform/contracts.py`: change the request or response model. Response models
   reject extra fields. A timestamp that a client sends uses `UtcInstant`.
2. Return the data from `platform/services/`, and map it to the contract in `platform/routes/`. A
   route that changes anything takes `require_admin`. A new route module is registered in
   `create_app`, before the `/api` fallback.
3. Run `mise run api-types`. It rewrites `frontend/src/generated/`.
4. `frontend/src/api.ts` derives its types from the generated ones, so a new field needs no edit.
   A new route needs an alias and a client function there, and an assertion in
   `frontend/src/api.contract.ts`.
5. Update the pinned expectations: the exact keys and models in
   `tests/platform/test_platform_contracts.py`, typed fixtures in `frontend/src/**/*.test.tsx`
   and, for a new model, the component count in `tests/test_api_types.py`.
6. Run `mise run check`, `mise run ui-check` and `cd frontend && npm run test`.
