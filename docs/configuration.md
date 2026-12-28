# Configuration reference

This reference separates application settings, Docker Compose inputs, and maintainer automation.
Defaults and requirements describe the current readers; a variable being set does not by itself
enable an optional scan phase. Provider API keys, platform admin tokens, and database DSN credentials
are not stored in effective scan settings or report metadata.

## Application settings

| Name | Where read or used | Default | Required when | Secret? |
| --- | --- | --- | --- | --- |
| `CONFORMDAG_PLATFORM_DSN` | `platform.app.load_settings`, the runner, `conformdag platform` reachability checks, and Alembic when `sqlalchemy.url` is unset | Unset outside Compose; Compose sets the driver prefix and supplies connection fields through libpq | API and worker startup; a runner can instead receive `--dsn`; configured Alembic URL takes precedence | Yes; a DSN can contain credentials |
| `CONFORMDAG_PLATFORM_TOKEN` | API mutation authentication; Compose forwards it to the API | Unset outside Compose | Needed for mutations; Compose also requires it at deployment | Yes |
| `CONFORMDAG_PLATFORM_RETENTION_KEEP` | API and worker: number of full report artifacts kept per repository | `50` in both readers | Optional; must be at least `1` | No |
| `CONFORMDAG_PLATFORM_CORS_ORIGINS` | API CORS settings | `http://localhost:5173` | Optional; comma-separated explicit origins, with `*` rejected | No |
| `CONFORMDAG_PLATFORM_ALLOWED_HOSTS` | `platform.app.load_settings`, through the name in `platform.hosts.ALLOWED_HOSTS_VARIABLE` | Empty list | Optional; add comma-separated host names that the API should answer | No |
| `CONFORMDAG_WORKSPACE` | API startup workspace loader | Unset; Compose sets `/workspace/conformdag-workspace.yaml` | Optional outside Compose; when set, the file must exist and load successfully | No |
| `CONFORMDAG_WORKER_POLL_SECONDS` | Worker: interval between queue polls, in seconds | `2.0` | Optional; must be finite and greater than `0` | No |
| `CONFORMDAG_WORKER_IDLE_SECONDS` | Worker: seconds without a heartbeat before reclaiming a scan | `600` | Optional; must be positive and at least twice the poll interval | No |
| `CONFORMDAG_WORKER_TIMEOUT_SECONDS` | Worker: scan subprocess timeout, in seconds | `1800` | Optional; must be greater than `0` | No |
| `CONFORMDAG_WORKER_MAX_ATTEMPTS` | Worker: maximum attempts before marking a scan failed | `3` | Optional; must be at least `1` | No |
| `CONFORMDAG_WORKER_PARSE_CACHE_DIR` | `platform.runner.worker_parse_cache` | Unset; parse cache disabled | Optional; set only to a directory trusted by the worker because cached entries are unpickled | No |
| `CONFORMDAG_MODEL_API_KEY` | Fixed key read by semantic `scan`; also the default key name used by the agent verifier | Unset | `conformdag scan --semantic`, or verifier-enabled `conformdag agent run` when `CONFORMDAG_AGENT_API_KEY_ENV` is unset or names this variable | Yes |
| `CONFORMDAG_AGENT_API_KEY_ENV` | `conformdag agent run` uses this value as the name of the environment variable containing the verifier key | `CONFORMDAG_MODEL_API_KEY` | Optional; the selected key is required when the verifier is enabled | No; this is a variable name |
| `CONFORMDAG_AGENT_BASE_URL` | Agent verifier HTTP endpoint | Unset | Required when the verifier is enabled; not needed with `--no-verifier` | Can contain credentials |
| `CONFORMDAG_AGENT_MODEL` | Agent verifier model ID | Unset | Required when the verifier is enabled; not needed with `--no-verifier` | No |
| `CONFORMDAG_GITHUB_TOKEN` | Agent pull-request creation | Unset | Required with `conformdag agent run --open-pr`; not needed for a local run | Yes |
| `CONFORMDAG_GITHUB_REPO` | Agent pull-request destination (`owner/name`) | Unset | Required with `conformdag agent run --open-pr`; not needed for a local run | No |
| `XDG_CACHE_HOME` | Agent verifier verdict cache, under `conformdag/agent-verdicts.json` | `~/.cache`; an unset or relative value uses the default | Optional; set an absolute path to use another directory | No |

The agent key name is the one dynamic application setting: `CONFORMDAG_AGENT_API_KEY_ENV` can select
another environment variable for the verifier key. The selected value remains a secret; the
default selected name is `CONFORMDAG_MODEL_API_KEY`.

When the verifier is enabled, `CONFORMDAG_AGENT_BASE_URL` is checked before the agent scans. It must
use HTTP or HTTPS and have a usable host and port. This check does not contact the address; plain
HTTP is allowed. `--no-verifier` does not require or check the setting.

## Scan input precedence

The CLI and platform use the same scan workflow. The command or platform registration can override
project settings, but a project file cannot turn on a provider call or runtime execution.

For the policy pack, precedence is:

1. CLI `--policy-pack`;
2. platform repository registration;
3. `conformdag.yaml` `scan.policy_pack`;
4. the package default, `policies/pack.yaml`.

For example, if `conformdag.yaml` names `policies/team.yaml` and the platform registration names a
workspace pack, a platform scan uses the registered pack. A CLI scan with `--policy-pack community`
uses the bundled community pack instead.

Project files supply scan inputs and non-secret phase parameters: included and excluded files,
repository-relative suppressions and pack paths, semantic model limits and cache path, and runtime
timeout. Invocation flags take precedence over platform registration and project values where that
setting is supported. For example, `--semantic-model review-model` overrides a project semantic
model. A project value such as `semantic.enabled: true` does not start semantic review:
`conformdag scan --semantic` does. The CLI endpoint comes from `--semantic-base-url`; the current
platform registration does not provide a semantic endpoint or enable a provider. The provider key
comes from the environment. Likewise, a project runtime profile or
`runtime.enabled: true` does not start runtime analysis; the CLI invocation must use `--runtime` or
`--runtime-image`.

After `1.0.0b1`, `semantic.enabled`, `semantic.base_url`, `semantic.api_key_env`,
`runtime.enabled`, and `runtime.image` remain loadable project fields but are not phase controls;
use the CLI options above. See the [compatibility notes](compatibility.md#settings-read-from-the-scanned-repository).

Platform repository registration currently supplies a policy pack and an Airflow profile. The
runner also loads the platform baseline and suppressions. It invokes the shared deterministic scan
workflow without a semantic provider or runtime executor, so platform scans do not run the CLI's
semantic-review or runtime-analysis phases. The registered profile is static scan metadata, not a
request to start runtime analysis.

## Compose inputs

These values are host-side interpolation inputs for `deploy/docker-compose.yml`; they are not
additional application settings. Compose maps the database values into Postgres initialization
variables and into `PG*` connection variables for the API and worker.

| Name | Where read or used | Default | Required when | Secret? |
| --- | --- | --- | --- | --- |
| `CONFORMDAG_POSTGRES_USER` | Compose sets Postgres `POSTGRES_USER` and application `PGUSER` | No Compose default | Required by `docker compose up` | No |
| `CONFORMDAG_POSTGRES_PASSWORD` | Compose sets Postgres `POSTGRES_PASSWORD` and application `PGPASSWORD` | No Compose default | Required by `docker compose up` | Yes |
| `CONFORMDAG_POSTGRES_DB` | Compose sets Postgres `POSTGRES_DB` and application `PGDATABASE` | No Compose default | Required by `docker compose up` | No |
| `CONFORMDAG_WORKSPACE_DIR` | Compose host bind mount at `/workspace` for API and worker | No Compose default | Required by `docker compose up`; point it at the workspace directory | No |
| `CONFORMDAG_IMAGE_TAG` | Compose image tag for the API and worker | The release that the Compose file belongs to | Optional | No |

Compose also forwards the application settings `CONFORMDAG_PLATFORM_TOKEN` and
`CONFORMDAG_PLATFORM_ALLOWED_HOSTS`, sets the platform DSN driver prefix, and points the API at
`/workspace/conformdag-workspace.yaml`. See the [platform deploy guide](platform-deploy.md) for the
deployment steps.

## Maintainer automation

These inputs are for local maintenance commands, tests, or CI. They are not scan-CLI environment
settings unless a row says that a task passes the value to a CLI flag.

| Name | Where read or used | Default | Required when | Secret? |
| --- | --- | --- | --- | --- |
| `CONFORMDAG_IMAGE` | `mise run image-scan` passes it to Docker Scout | Unset | Required when running `mise run image-scan` | No |
| `CONFORMDAG_RELEASE_REF` | Release workflow passes it to `scripts/verify_runtime_release.py` | Set by CI from the release ref | Required in the release verification job | No |
| `CONFORMDAG_RUNTIME_PROFILE` | `scripts/runtime_smoke.py`; CI also sets it for runtime jobs | Unset | Required by `mise run test:runtime-smoke`; currently the supported value is `3.3.0` | No |
| `CONFORMDAG_RUN_SEMANTIC_SMOKE` | GitHub Actions condition for the opt-in semantic smoke job | Unset, which leaves the job disabled | Set to `true` to run that job | No |
| `CONFORMDAG_SEMANTIC_BASE_URL` | `mise run scan:semantic-example` passes it as `--semantic-base-url`; CI supplies it to the same task | Unset | Required when running that task | Can contain credentials |
| `CONFORMDAG_SEMANTIC_MODEL` | `mise run scan:semantic-example` passes it as `--semantic-model`; CI supplies it to the same task | Unset | Required when running that task | No |
| `CONFORMDAG_STRESS_ARTIFACT_DIR` | Stress-test failure artifacts | Pytest temporary directory | Optional; CI sets a job-specific directory | No |
| `CONFORMDAG_STRESS_ITERATIONS` | Stress-test iteration count | `3` locally; CI uses the workflow input or `30` | Optional; if set, must be at least `1` | No |
| `CONFORMDAG_STRESS_SEED` | Stress-test base seed | `1` locally; CI uses the workflow input or run ID | Optional | No |
| `CONFORMDAG_TEST_POSTGRES_DSN` | PostgreSQL and stress test harness; CI creates it for the test job | Unset | Required to run the PostgreSQL or stress suite | Yes; it can contain credentials |
| `POSTGRES_SUPERUSER_PASSWORD` | CI-only PostgreSQL test setup and cleanup steps | Supplied only within those workflow steps | Required for those CI test steps | Yes; test database credential |

`CONFORMDAG_SEMANTIC_BASE_URL` and `CONFORMDAG_SEMANTIC_MODEL` are task inputs, not variables read
by the scan CLI. The task chooses their CLI option names. The workflow-runner variable `GITHUB_ENV`
and GitHub's built-in `GITHUB_TOKEN` are GitHub interfaces, not ConformDAG settings.

Some process environment behavior belongs to libraries, not ConformDAG configuration: terminal
libraries may honor `NO_COLOR`; psycopg/libpq may read `PGHOST`, `PGPORT`, `PGUSER`, `PGPASSWORD`,
and `PGDATABASE`; and HTTPX clients may use `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, and `NO_PROXY`.
The API-types exporter also passes a fixed operating-system environment allowlist to its child
process. These names are not application settings or Compose inputs.
