# Dependency and license inventory

This inventory is checked against the declared manifests, lockfiles, toolchain pins,
workflow actions, and maintained runtime constraints. Run `mise run inventory` to verify
package sets, declared ranges, install surfaces, classifications, lock coverage, and
supported Airflow profile versions.
The project prefers licenses compatible with Apache-2.0 distribution; any dependency
with a non-permissive or unclear license requires a documented release review.

## Python package declarations

The rows below cover the build backend, base package, optional platform extra, and
development group declared in `pyproject.toml`. The exact lock graph is recorded in
`uv.lock`.

| Package | Install surface | Classification | Owner | Reason | Declared specification | License policy | Evidence |
|---|---|---|---|---|---|---|---|
| `hatchling` | `build-system.requires` | development | Packaging | Builds the wheel and source distribution | `hatchling>=1.27,<2` | MIT | `pyproject.toml [build-system]`; `mise.toml [tasks.build]` |
| `httpx` | `project.dependencies` | runtime | Semantic provider and agent | Sends provider and GitHub API requests | `httpx>=0.28,<1` | BSD-3-Clause | `src/conformdag/semantic/provider.py`; `src/conformdag/agent/pr.py` |
| `jinja2` | `project.dependencies` | runtime | Reporting | Renders standalone HTML reports | `jinja2>=3.1,<4` | BSD-3-Clause | `src/conformdag/reporting/html.py` |
| `pydantic` | `project.dependencies` | runtime | Models | Validates configuration, policies, findings, and reports | `pydantic>=2.11,<3` | MIT | `src/conformdag/models/common.py`; `src/conformdag/platform/contracts.py` |
| `rich` | `project.dependencies` | runtime | CLI presentation | Renders terminal tables and formatted output | `rich>=14,<15` | MIT | `src/conformdag/cli/common.py`; `src/conformdag/cli/policy.py` |
| `ruamel.yaml` | `project.dependencies` | runtime | Policy and configuration | Reads and edits policy, config, and runtime YAML | `ruamel.yaml>=0.18,<1` | MIT | `src/conformdag/policy/loading.py`; `src/conformdag/config.py` |
| `typer` | `project.dependencies` | runtime | CLI | Declares commands, options, and help output | `typer>=0.16,<1` | MIT | `src/conformdag/cli/app.py`; `src/conformdag/cli/` |
| `alembic` | `project.optional-dependencies.platform` | runtime | Platform persistence | Applies and manages database migrations | `alembic>=1.16,<2` | MIT | `src/conformdag/platform/persistence/migrations.py`; `src/conformdag/platform/migrations/` |
| `fastapi` | `project.optional-dependencies.platform` | runtime | Platform HTTP API | Serves platform routes and request contracts | `fastapi>=0.128,<1` | MIT | `src/conformdag/platform/app.py`; `src/conformdag/platform/routes/` |
| `psycopg[binary]` | `project.optional-dependencies.platform` | runtime | Platform persistence | Supplies the PostgreSQL driver selected by SQLAlchemy DSNs | `psycopg[binary]>=3.2,<4` | LGPL-3.0-or-later / PostgreSQL | `src/conformdag/platform/persistence/migrations.py`; `tests/platform/postgres_harness.py` |
| `sqlalchemy` | `project.optional-dependencies.platform` | runtime | Platform persistence | Owns ORM models, sessions, queries, and transactions | `sqlalchemy>=2.0,<3` | MIT | `src/conformdag/platform/persistence/models.py`; `src/conformdag/platform/services/scans.py` |
| `uvicorn` | `project.optional-dependencies.platform` | runtime | Platform server | Runs the API and local platform demo | `uvicorn>=0.40,<1` | BSD-3-Clause | `src/conformdag/cli/platform.py`; `scripts/demo.py` |
| `coverage[toml]` | `dependency-groups.dev` | development | Test coverage | Reads coverage settings from TOML and reports measured coverage | `coverage[toml]>=7.9,<8` | Apache-2.0 | `pyproject.toml [tool.coverage]`; `mise.toml [tasks.test:coverage]` |
| `pip` | `dependency-groups.dev` | development | Distribution tests | Installs built wheels into isolated smoke-test targets | `pip>=26.2,<27` | MIT | `tests/test_distribution.py`; `tests/cli/test_cli_installations.py` |
| `pip-audit` | `dependency-groups.dev` | development | Dependency security | Audits the Python environment in the security task | `pip-audit>=2.9,<3` | Apache-2.0 | `mise.toml [tasks.security]`; `.github/workflows/ci.yml` |
| `pytest` | `dependency-groups.dev` | development | Test suite | Runs unit, integration, and contract tests | `pytest>=9.0.3,<10` | MIT | `tests/conftest.py`; `mise.toml [tasks.test]` |
| `pytest-cov` | `dependency-groups.dev` | development | Test coverage | Connects pytest runs to the coverage report and threshold | `pytest-cov>=6,<7` | MIT | `mise.toml [tasks.test:coverage]`; `pyproject.toml [tool.coverage]` |
| `ruff` | `dependency-groups.dev` | development | Lint and formatting | Runs lint, format, and formatting checks | `ruff>=0.12,<1` | MIT | `mise.toml [tasks.lint]`; `mise.toml [tasks.format-check]` |

## Frontend package declarations

The dashboard's direct dependencies are declared in `frontend/package.json` and fully
resolved in `frontend/package-lock.json` (lockfile version 3). The inventory names the
install surface, owner, purpose, and use evidence for runtime and development packages;
transitive packages remain in the npm lockfile.

| Package | Install surface | Classification | Owner | Reason | Declared range | License policy | Evidence |
|---|---|---|---|---|---|---|---|
| `@tanstack/react-query` | `frontend/package.json dependencies` | runtime | Dashboard data | Owns query caching and request lifecycle | `^5.90.0` | MIT | `frontend/src/hooks/usePlatformQueries.ts` |
| `react` | `frontend/package.json dependencies` | runtime | Dashboard UI | Renders components and manages UI state | `^19.2.0` | MIT | `frontend/src/main.tsx`; `frontend/src/App.tsx` |
| `react-dom` | `frontend/package.json dependencies` | runtime | Dashboard UI | Mounts the SPA and renders modal portals | `^19.2.0` | MIT | `frontend/src/main.tsx`; `frontend/src/components/ui/Modal.tsx` |
| `react-router-dom` | `frontend/package.json dependencies` | runtime | Dashboard navigation | Provides SPA routes and navigation state | `^7.18.5` | MIT | `frontend/src/routes.tsx`; `frontend/src/pages/` |
| `@playwright/test` | `frontend/package.json devDependencies` | development | Browser tests | Runs browser journeys and supplies browser fixtures | `^1.63.0` | Apache-2.0 | `frontend/playwright.config.ts`; `frontend/e2e/` |
| `@tailwindcss/vite` | `frontend/package.json devDependencies` | development | Dashboard build | Connects Tailwind CSS processing to Vite | `^4.1.0` | MIT | `frontend/vite.config.ts` |
| `@testing-library/jest-dom` | `frontend/package.json devDependencies` | development | Component tests | Adds DOM-specific assertions to Vitest | `^7.0.1` | MIT | `frontend/src/test/setup.ts` |
| `@testing-library/react` | `frontend/package.json devDependencies` | development | Component tests | Renders components in behavioral tests | `^16.3.3` | MIT | `frontend/src/routes.test.tsx` |
| `@types/node` | `frontend/package.json devDependencies` | development | Dashboard build | Types Node APIs used by tooling configuration | `^26.6.1` | MIT | `frontend/vite.config.ts`; `frontend/playwright.config.ts` |
| `@types/react` | `frontend/package.json devDependencies` | development | Dashboard build | Types React components and JSX | `^19.2.0` | MIT | `frontend/tsconfig.json`; `frontend/src/App.tsx` |
| `@types/react-dom` | `frontend/package.json devDependencies` | development | Dashboard build | Types React DOM entry points and portals | `^19.2.0` | MIT | `frontend/src/main.tsx`; `frontend/src/components/ui/Modal.tsx` |
| `@vitejs/plugin-react` | `frontend/package.json devDependencies` | development | Dashboard build | Configures React transforms and refresh in Vite | `^5.1.0` | MIT | `frontend/vite.config.ts` |
| `jsdom` | `frontend/package.json devDependencies` | development | Component tests | Supplies the browser DOM for Vitest | `^30.1.0` | MIT | `frontend/vitest.config.ts` |
| `openapi-typescript` | `frontend/package.json devDependencies` | development | API type generation | Generates checked-in TypeScript types from OpenAPI | `7.13.0` | MIT | `frontend/scripts/generate-api-types.mjs`; `scripts/api_types.py` |
| `tailwindcss` | `frontend/package.json devDependencies` | development | Dashboard styles | Compiles utility classes used by the dashboard | `^4.1.0` | MIT | `frontend/src/index.css`; `frontend/vite.config.ts` |
| `typescript` | `frontend/package.json devDependencies` | development | Dashboard build | Type-checks frontend and browser-test sources | `^5.9.0` | Apache-2.0 | `frontend/package.json` scripts; `frontend/tsconfig*.json` |
| `vite` | `frontend/package.json devDependencies` | development | Dashboard build | Serves and bundles the dashboard | `^7.3.8` | MIT | `frontend/vite.config.ts`; `frontend/package.json` scripts |
| `vitest` | `frontend/package.json devDependencies` | development | Component tests | Runs frontend unit and component tests | `^5.0.3` | MIT | `frontend/vitest.config.ts`; `frontend/package.json` scripts |

The existing `Release validation` job and the release workflow's `Validate release
candidate` job run both full and production-only npm audits after `npm ci`. The gate
rejects npm errors, nonzero command status, empty or malformed output, unexpected audit
JSON schema, and any vulnerability record. Local checks against the configured npm
registry are:

```bash
cd frontend
npm audit --include=dev
npm audit --omit=dev
```

These commands require network access to the configured registry's advisory feed; results
can change as that feed is updated. The npm checks cover the locked JavaScript dependency
graph only, not Node.js bundled libraries or the Python/runtime-image dependency surfaces.
A clean result is not a system-wide security claim.

## Mise toolchain

Every tool listed here is installed by `mise` from `[tools]` for local development and CI.
Node.js is used to build the dashboard; npm 11.21.3 ships with the pinned Node.js
distribution and is not a separate mise tool.

| Tool | Install surface | Classification | Owner | Reason | Version | Evidence |
|---|---|---|---|---|---|---|
| `python` | `mise.toml [tools]` | development | Python toolchain | Runs the CLI, scripts, tests, and package build | `3.12` | `mise.toml`; `pyproject.toml` |
| `uv` | `mise.toml [tools]` | development | Python toolchain | Resolves and installs Python environments and builds distributions | `0.12.0` | `mise.toml`; `mise.toml [tasks.setup]` |
| `node` | `mise.toml [tools]` | development | Frontend toolchain | Runs npm, TypeScript, Vite, and frontend tests | `26.15.0` | `mise.toml`; `frontend/package.json` |
| `npm:@fission-ai/openspec` | `mise.toml [tools]` | development | Change planning | Creates and validates tracked OpenSpec planning artifacts | `1.7.0` | `mise.toml`; `CONTRIBUTING.md` |
| `pipx:ruff` | `mise.toml [tools]` | development | Lint and formatting | Provides the managed Ruff executable outside the project venv | `0.12.10` | `mise.toml`; `src/conformdag/ruff_adapter.py` |
| `npm:pyright` | `mise.toml [tools]` | development | Type checking | Runs strict Python type checks | `1.1.403` | `mise.toml`; `mise.toml [tasks.typecheck]` |
| `pipx:pip-audit` | `mise.toml [tools]` | development | Dependency security | Provides the managed Python vulnerability audit command | `2.9.0` | `mise.toml`; `mise.toml [tasks.security]` |
| `aqua:gitleaks` | `mise.toml [tools]` | development | Secret scanning | Scans repository content during security checks | `8.28.0` | `mise.toml`; `mise.toml [tasks.security]` |

## GitHub Actions

External actions used by workflow files run on GitHub-hosted runners. Actions in the
composite `action.yml` are part of the published GitHub Action execution path.

| Action | Install surface | Classification | Owner | Reason | Evidence |
|---|---|---|---|---|---|
| `actions/checkout@v4` | `GitHub-hosted runner` | development | CI | Checks out source for CI, stress, and action self-tests | `.github/workflows/ci.yml`; `.github/workflows/stress.yml`; `.github/workflows/action-selftest.yml` |
| `jdx/mise-action@v2` | `GitHub-hosted runner` | development | CI | Installs the pinned project toolchain for CI and stress tests | `.github/workflows/ci.yml`; `.github/workflows/stress.yml` |
| `actions/checkout@11d5960a326750d5838078e36cf38b85af677262` | `GitHub-hosted runner` | development | Release automation | Checks out the source for release validation and publication | `.github/workflows/release.yml` |
| `jdx/mise-action@c37c93293d6b742fc901e1406b8f764f6fb19dac` | `GitHub-hosted runner` | development | Release automation | Installs the pinned toolchain for release validation and publication | `.github/workflows/release.yml` |
| `actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02` | `GitHub-hosted runner` | development | CI and release automation | Transfers build and test artifacts between jobs | `.github/workflows/release.yml`; `.github/workflows/stress.yml` |
| `actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093` | `GitHub-hosted runner` | development | Release automation | Retrieves artifacts for later release jobs | `.github/workflows/release.yml` |
| `actions/attest@1e69f48acb82d1966a394da916b4c1698aa569d6` | `GitHub-hosted runner` | development | Release automation | Attests published build artifacts | `.github/workflows/release.yml` |
| `aquasecurity/trivy-action@a9c7b0f06e461e9d4b4d1711f154ee024b8d7ab8` | `GitHub-hosted runner` | development | Release security | Scans container images in release validation | `.github/workflows/release.yml` |
| `docker/login-action@c94ce9fb468520275223c153574b00df6fe4bcc9` | `GitHub-hosted runner` | development | Release automation | Authenticates image build jobs to the registry | `.github/workflows/release.yml` |
| `docker/setup-buildx-action@8d2750c68a42422c14e847fe6c8ac0403b4cbd6f` | `GitHub-hosted runner` | development | Release automation | Configures the Docker builder for image publication | `.github/workflows/release.yml` |
| `docker/build-push-action@10e90e3645eae34f1e60eeb005ba3a3d33f178e8` | `GitHub-hosted runner` | development | Release automation | Builds and publishes the runtime image | `.github/workflows/release.yml` |
| `pypa/gh-action-pypi-publish@dc37677b2e1c63e2034f94d8a5b11f265b73ba33` | `GitHub-hosted runner` | development | Release automation | Publishes the Python distribution to PyPI | `.github/workflows/release.yml` |
| `astral-sh/setup-uv@v6` | `GitHub-hosted runner` | runtime | Composite GitHub Action | Installs uv for users invoking the published scan action | `action.yml` |
| `github/codeql-action/upload-sarif@v3` | `GitHub-hosted runner` | runtime | Composite GitHub Action | Uploads scan SARIF results to GitHub code scanning | `action.yml` |

## Runtime profile constraints

Airflow and provider dependencies are isolated in the maintained runtime image rather
than installed into the host CLI. `runtime/airflow-3.3.0/constraints.txt` is the
runtime profile's version source of truth and the image is recorded by immutable digest
in the release evidence.

| Package | Install surface | Classification | Owner | Reason | Constraint | License policy | Evidence |
|---|---|---|---|---|---|---|---|
| `apache-airflow` | `runtime/airflow-3.3.0 image` | runtime | Airflow runtime | Runs DAGs in the maintained runtime image | `==3.3.0` | Apache-2.0 | `runtime/airflow-3.3.0/constraints.txt`; `runtime/airflow-3.3.0/Dockerfile` |
| `apache-airflow-providers-standard` | `runtime/airflow-3.3.0 image` | runtime | Airflow runtime | Supplies maintained standard operators and sensors | `==1.15.0` | Apache-2.0 | `runtime/airflow-3.3.0/constraints.txt`; `runtime/airflow-3.3.0/Dockerfile` |
| `apache-airflow-providers-postgres` | `runtime/airflow-3.3.0 image` | runtime | Airflow runtime | Supplies PostgreSQL operators and hooks | `==6.8.0` | Apache-2.0 | `runtime/airflow-3.3.0/constraints.txt`; `runtime/airflow-3.3.0/Dockerfile` |
| `apache-airflow-providers-http` | `runtime/airflow-3.3.0 image` | runtime | Airflow runtime | Supplies HTTP operators and hooks | `==6.0.4` | Apache-2.0 | `runtime/airflow-3.3.0/constraints.txt`; `runtime/airflow-3.3.0/Dockerfile` |
| `apache-airflow-providers-google` | `runtime/airflow-3.3.0 image` | runtime | Airflow runtime | Supplies the maintained Google Cloud provider | `==22.2.2` | Apache-2.0 | `runtime/airflow-3.3.0/constraints.txt`; `runtime/airflow-3.3.0/Dockerfile` |
| `google-cloud-aiplatform` | `runtime/airflow-3.3.0 image` | runtime | Airflow runtime | Supports the configured runtime AI provider integration | `==1.155.0` | Apache-2.0 | `runtime/airflow-3.3.0/constraints.txt`; `runtime/airflow-3.3.0/Dockerfile` |
| `gitpython` | `runtime/airflow-3.3.0 image` | runtime | Airflow runtime | Supports repository access from the runtime profile | `==3.1.58` | BSD-3-Clause | `runtime/airflow-3.3.0/constraints.txt`; `runtime/airflow-3.3.0/Dockerfile` |
| `litellm` | `runtime/airflow-3.3.0 image` | runtime | Airflow runtime | Supplies runtime semantic-provider client support | `==1.84.1` | MIT | `runtime/airflow-3.3.0/constraints.txt`; `runtime/airflow-3.3.0/Dockerfile` |
| `pyasn1` | `runtime/airflow-3.3.0 image` | runtime | Airflow runtime | Keeps the runtime dependency graph on its selected compatibility release | `==0.6.4` | BSD-2-Clause | `runtime/airflow-3.3.0/constraints.txt`; `runtime/airflow-3.3.0/Dockerfile` |
| `aiohttp` | `runtime/airflow-3.3.0 image` | runtime | Airflow runtime | Supplies asynchronous HTTP support used by runtime integrations | `==3.14.3` | Apache-2.0 | `runtime/airflow-3.3.0/constraints.txt`; `runtime/airflow-3.3.0/Dockerfile` |
| `cryptography` | `runtime/airflow-3.3.0 image` | runtime | Airflow runtime | Supplies TLS and cryptographic support for runtime integrations | `==50.0.0` | Apache-2.0 / BSD-3-Clause | `runtime/airflow-3.3.0/constraints.txt`; `runtime/airflow-3.3.0/Dockerfile` |
| `snowflake-connector-python` | `runtime/airflow-3.3.0 image` | runtime | Airflow runtime | Supplies the Snowflake database connector | `==4.7.1` | Apache-2.0 | `runtime/airflow-3.3.0/constraints.txt`; `runtime/airflow-3.3.0/Dockerfile` |
| `snowflake-sqlalchemy` | `runtime/airflow-3.3.0 image` | runtime | Airflow runtime | Supplies the Snowflake SQLAlchemy dialect | `==1.11.0` | Apache-2.0 | `runtime/airflow-3.3.0/constraints.txt`; `runtime/airflow-3.3.0/Dockerfile` |
| `sqlparse` | `runtime/airflow-3.3.0 image` | runtime | Airflow runtime | Supplies SQL parsing for runtime database integrations | `==0.6.0` | BSD-3-Clause | `runtime/airflow-3.3.0/constraints.txt`; `runtime/airflow-3.3.0/Dockerfile` |
| `tornado` | `runtime/airflow-3.3.0 image` | runtime | Airflow runtime | Supplies web-server support used by Airflow | `==6.5.8` | Apache-2.0 | `runtime/airflow-3.3.0/constraints.txt`; `runtime/airflow-3.3.0/Dockerfile` |

The Docker CLI is an external system dependency for the explicit runtime boundary. The
runtime image also carries its own transitive operating-system and Python dependency
SBOM; release image scans and provenance attestations are recorded in `docs/release.md`.

## Lockfile coverage

- `uv.lock` currently records **62** resolved Python package records for the declared
  project, platform, and development environments.
- `hatchling` is installed by the build frontend from `[build-system]`; it is not part of
  the project environment or `uv.lock`.
- `frontend/package-lock.json` currently records **264** resolved npm package records
  beneath its root package (the root workspace entry is not counted).
- The inventory check fails when direct declarations, their install surfaces or
  classifications, lock metadata, frontend packages, mise tool pins, GitHub Action refs,
  or runtime constraints disagree with this inventory or their source manifests.

Generated reports, benchmark fixtures, and caches must not bundle third-party source
code without an explicit redistribution review.
