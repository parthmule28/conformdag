# AGENTS.md — ConformDAG

Policy checks for Apache Airflow: scanner, fix engine, pull-request agent and self-hosted dashboard. Python 3.12; [mise.toml](mise.toml) pins the tools. A path that does not exist at the repository root is under `src/conformdag/`.

## Commands

```bash
mise run setup          # first, and after pyproject.toml changes
mise run check          # before every commit: format-check → lint → typecheck → test → validate:packs → inventory → schema → architecture (in parallel)
mise run schema:update  # after changing a model that is in schemas/; tests pin the file hashes
(cd frontend && npm ci) # once, for the dashboard and API types
mise run api-types      # after changing anything the API accepts or returns
mise exec -- uv run pytest <file>::<test> -x --tb=short  # one test
```

## Rules that must not be broken

- **One scan path:** `conformdag.application.execute_scan` over `conformdag.scan.scan_repository` (the fix engine calls the latter directly). Never add a second one, or evaluation logic in `cli/`, `platform/routes/`, `platform/worker.py` or `agent/`.
- **A new check is a `CheckSpec`** in `checks/registry.py`: follow [Add a deterministic check](docs/development.md#add-a-deterministic-check).
- **Fixes are verified by re-scan.** Only patches that pass are listed as patches or applied, and `fix` applies them only with `--apply`. Proposed-only moves are printed unverified, never applied. `agent run` edits the working tree even without `--open-pr`.
- **The agent cannot merge.** Add no merge, approve or force-push to `agent/`.
- **Platform writes:** change scan status only through `platform/persistence/scans.py`. Worker and runner calls to `transition_running_scan` must pass `expected_attempt`, so a stale run cannot win. Cancelling (`transition_scan_to_cancelled`) takes no attempt. Elsewhere only insert `queued` scans. Services never commit themselves; the finish, requeue, cancel and heartbeat functions in `scans.py` commit on their own.
- **Schema changes only through Alembic** ([recipe](docs/development.md#change-the-database-schema)); never `Base.metadata.create_all()`. Migrate with `initialize_session_factory()`; `create_session_factory()` only binds.
- **Report JSON, fingerprints, CLI, `schemas/` and OpenAPI are public:** review changes against [docs/compatibility.md](docs/compatibility.md), regenerate artifacts, state what users will notice. Never hand-edit `schemas/` or `frontend/src/generated/`; change a value a test pins only when you mean to change the contract.
- **Layer rules** are enforced by `mise run architecture`, and by the tests. A new module or package directly under `src/conformdag/` or `platform/` needs a `LAYERS` row in `scripts/verify_architecture.py`.
- **A default scan only parses source:** no import of repository code, network, Docker or model call without opt-in.
- **Redact** with `security/redaction.py`; never log credentials, DSNs, DAG source, prompts or provider payloads.

## Traps

- A bare `uv run` in a fresh environment skips the `platform` extra, and platform tests fail with `ModuleNotFoundError`. Use `mise run setup`.
- `platform/static/` is gitignored: keep the `artifacts` line in both build targets of `pyproject.toml`, or the build silently ships no dashboard. Build with `mise run build` (it runs `ui-build`), not `uv build`.
- In `platform/app.py`, register API routes before the `/api` fallbacks and the `/` static mount, or those swallow them.
- Pyright is strict on `src/`, `tests/`, and `devtools/`: zero errors. CI needs 90% coverage.
- `mise run format` also rewrites Markdown code blocks. Format Python with `mise exec -- uv run ruff format src tests scripts devtools`.

## Where things live

- [Architecture](docs/architecture.md), [recipes](docs/development.md), [security](docs/security.md), [policy packs](docs/policy-authoring.md), [logs](docs/observability.md). Read the [architecture rules](docs/consolidation/architecture-rules.md) before structural work. Decisions: `docs/adr/`; specs: `openspec/changes/`.
- `evaluator.py`, `semantic_evaluator.py` and `platform/db.py` are old import paths: import the owning module.

## Conventions

- `ruamel.yaml` `.load()`/`.dump()` need `# pyright: ignore[reportUnknownMemberType]`. Add no other Pyright ignore, and never `# type: ignore`: use `typing.cast` at untyped boundaries.
- Give dataclass lists and dicts a named factory (`_empty_patches`): bare `field(default_factory=list)` fails strict Pyright.
- Catch named exceptions, as in `PERSISTENT_FAILURES` (`platform/runner.py`); add no `except Exception`.

## Testing

- [tests/README.md](tests/README.md) says where a test belongs.
- `mise run test` skips the `runtime`, `postgres` and `stress` markers; plain `pytest` does not. When you run it on a directory or with `-k`, add `-m "not postgres and not stress"`, or those tests error without a database. SQLite ignores row locks, so prove concurrency on PostgreSQL.
- Direct `TestClient` calls fail strict Pyright: use the helpers in `tests/platform/platform_api_support.py`.
- The `build_repository` fixture (`tests/conftest.py`), typed `Callable[[Path], Path]`, writes a repository with a violating DAG into the directory you pass.
- The full synthetic benchmark corpus is 240 cases; `tests/test_roundtrip.py` runs the fix engine over its autofix violation population — 80 cases.
- Give parallel test runs separate, existing `TMPDIR`s: demo tests watch the temp directory.

| Not in `mise run check` | Run after changing |
| --- | --- |
| `mise run test:coverage` | `src/` or `tests/` |
| `mise run test:postgres` | persistence, migrations, transactions, claiming ([database setup](docs/development.md#tests)) |
| `mise run test:stress` | claim, cancel, retry, retention or migration-lock races (same database) |
| `mise run test:runtime`; with Docker, also `mise run test:runtime-smoke` | `src/conformdag/runtime/` or `runtime/` |
| `mise run ui-check`; in `frontend/`: `npm run test`, `npm run e2e` | `frontend/` or API contracts (e2e first needs `npx playwright install chromium`) |
| `mise run api-types --check` | models or API |
| `mise run benchmark` | what a check reports |

## Git and release

- `main` is protected: branch, open a PR, never force-push. Do not merge or approve your own PR.
- Use Conventional Commits. Never commit credentials, private DAGs or provider responses. Which changes need a version bump: [CONTRIBUTING.md](CONTRIBUTING.md).
- Pushing a `v*` tag publishes to PyPI and GHCR: only when asked. Checklist: [docs/release.md](docs/release.md).
- Before tagging: set `reviewed_release` in `src/conformdag/runtime/profiles.py` to the tag (the release only checks this; [how to update the Airflow image](docs/release.md#airflow-runtime-image)), and add the tag to the `pypi` environment's deployment policy with `type: tag`. A GitHub deployment policy added before the tag exists is otherwise stored as a branch policy and blocks publishing.
- Image tags are the full ref name (`v1.0.0-beta.1`, not `1.0.0`). A new GHCR package starts private: make it public after its first publish.
