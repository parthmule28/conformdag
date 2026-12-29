# Beta release checklist

## 1.0.0b2 release checklist

1.0.0b2 replaces 1.0.0b1. The tag `v1.0.0-beta.2` on `main` publishes the Python package and the platform image. The
Airflow runtime image does not change.

- [x] Rehearse the release without publishing: [release rehearsal](consolidation/release-rehearsal.md).
- [x] Review the pinned Airflow 3.3.0 image for this release. It is the one of 1.0.0b1 and has known vulnerabilities, which
  the release notes name. It runs without network, read-only and without capabilities.
- [x] Allow the tag `v1.0.0-beta.2` in the `pypi` environment, with `type=tag`, before pushing it.
- [x] Push the tag, and check every job of the release run (run 52329497503).
- [x] Check the distributions before approving the upload: both install, and their attestations name the tag. SHA-256 of
  the wheel `9bafd3fadf772f0dcde647a19a99e10844b4919d771ab125a58a78142099d801`, of the sdist
  `2f2cf5d6722f9169f6d24e9d0a2560479d5edbd693d14d26c9ce1e00f5a7b604`. PyPI has the same files.
- [x] Install from PyPI: `uvx --from conformdag==1.0.0b2 conformdag version` returns `1.0.0b2`.
- [x] Check that `ghcr.io/parthmule28/conformdag:v1.0.0-beta.2` can be pulled without an account, and that `latest` did not
  move. Digest `sha256:152b0bca512044592fc43aabc26a695cc05b7f4eca035dcb3d5c3d2bcd212ca1`.
- [x] Publish the GitHub release as a pre-release.
- [x] Yank 1.0.0b1 on PyPI: its `fix --apply` can write DAG files that Airflow cannot load. Its GitHub release is a
  pre-release now and points to 1.0.0b2.

## 1.0.0b1 release checklist

The 1.0.0b1 soak release ships the v1 agentic platform (ADR 0003): fix engine,
self-hosted platform, agent harness, and distribution surfaces. It is released only
from a reviewed `v1.0.0-beta.1` tag on `main`; the release workflow re-runs every gate
and then publishes PyPI, the GHCR runtime image, and the new GHCR platform image.

- [x] Update the `pypi` environment deployment policy to allow the exact
  `v1.0.0-beta.1` tag before pushing it. (Note: the policy must be stored as
  **tag** type; a policy added before the tag exists is recorded as a branch
  policy and tag deployments do not match it. The API accepts an explicit
  `type=tag` on create.)
- [x] Remediate the runtime image security gate found on the first 1.0.0b1 train:
  GitPython 3.1.58, aiohttp 3.14.3, cryptography 50.0.0,
  snowflake-connector-python 4.7.1, snowflake-sqlalchemy 1.11.0, sqlparse 0.6.0,
  and tornado 6.5.8 installed above the Airflow constraints; the Ray-bundled
  httpcore5 jar (CVE-2026-54399, HIGH, no fixed build available to Airflow 3.3.0)
  is allowlisted in `.trivyignore` with justification; Ray's vendored
  `thirdparty_files` agent bundle (which carried a stale aiohttp 3.14.1) is purged
  from the image. Local re-scan of `conformdag-airflow-smoke:3.3.0` exits **0**
  with zero remaining CRITICAL/HIGH results (exit code captured without a pipe).
- [x] Review the release run's `Validate release candidate` job for all quality,
  benchmark, schema, dependency, secret, and privacy gates (run 33866577421).
- [x] Confirm the `Validate platform image` job: wheel contains the built dashboard
  static assets, `serve`/`worker` smoke, and the Trivy CRITICAL/HIGH gate passed.
- [x] Confirm the published platform image carries SBOM and provenance attestations
   and is tagged with the release ref and `latest`. The image tag is the full ref
   name (`v1.0.0-beta.1`, matching the runtime image convention); the package was
   flipped to Public visibility after first publish.
- [x] Record the maintained Airflow 3.3.0 runtime identity for the current release:
  the `v1.0.0-beta.1` OCI index is pinned to
  `sha256:7d61c78df9dda06265997793d8ee3a38e03245073c937d0e5fca1c2835ed350b` in
  `src/conformdag/runtime/profiles.py` and is checked against this evidence by the test suite.
- [x] Confirm the `Run the composite action against the sample repository` self-test
  passed on the release commit, covering the community pack path and the
  `pack pull` git path.
- [x] Boot the documented compose deploy against a real Postgres using the
  **published** platform image (2026-09-04): Alembic baseline applied, repository
  registered, worker-claimed scan succeeded, 7 failing findings with remediation
  payloads listed via the API, SARIF export (2.1.0, 7 results), suppression
  created and listed with audit fields.
- [x] Review final wheel/sdist contents and checksums, including the dashboard
  static assets, before approving the PyPI deployment. Published SHA-256: wheel
  `a02ed817a589edf9050c3aa03e1a366d50fa80ce7767e1776aa181c567518362`, sdist
  `9eaa20dc0f06a0983c0e4e917c2a933b43e245d06869d8cdf550b5a39a19c1bd`.
- [x] Confirm PyPI trusted publishing completed for `1.0.0b1`: wheel and sdist
  live, and `uvx --from conformdag==1.0.0b1 conformdag version` returns `1.0.0b1`.
- [x] Record provider smoke as not executed for this release; the offline
  deterministic and round-trip gates are the accuracy-neutral release floor.

## Standing release steps learned from this train

- After a train publishes a **new GHCR package name**, flip it to Public
  visibility in the package settings; tags on an existing package inherit its
  visibility.
- Image tags carry the full ref name (`v1.0.0-beta.1`); `github.ref_name` on a
  tag push includes the `v` prefix.
- A `pypi` environment tag policy must exist as `type: tag` before the tag
  push; a policy added before the tag exists is recorded as branch type and
  can be fixed via the API with an explicit `type=tag` on create.

### Frontend dependency audit gate

The existing pull-request `Release validation` and tag-release `Validate release
candidate` jobs run full and production-only npm audits after `npm ci`, before subsequent
build or publication jobs. The gate requires successful npm exit statuses and valid,
nonempty npm audit JSON with zero vulnerability records; registry errors, malformed or
unexpected responses, and findings all fail closed. No raw audit output is uploaded.

Run locally with network access to the configured npm registry/advisory feed:

```bash
cd frontend
npm audit --include=dev
npm audit --omit=dev
```

Advisory data is time-sensitive; an unavailable or invalid feed is a blocking validation
failure, not an accepted clean result. These checks cover only the locked npm dependency
graph; they do not assess Node.js bundled libraries or the Python and container dependency
surfaces.

### Python distribution audit gate

`mise run build` builds the dashboard, then the wheel and source distribution, and runs
`tests/test_distribution.py::test_built_distributions_include_importable_packages` with
the built dashboard required. The check verifies the wheel and sdist carry the dashboard
files referenced by `index.html`, the community pack and its standards document, Alembic
configuration and migrations, and the license, and nothing from outside the package. It
rebuilds a wheel from the sdist and compares its file list, then imports the installed
wheel, runs `init`, `scan` and `fix` with it, and initializes SQLite migrations.

### Container images

Each image is built once. Its workflow tests and scans that build, keeps it as a workflow artifact,
and `scripts/publish_image.sh` pushes the same archive with its SBOM and provenance. The script runs
a pinned `skopeo` image, because the version on GitHub's runner cannot copy every image unchanged.
The script fails when the digest in the registry differs from the digest of the archive.

- The platform image gets the release tag. A full release such as `v1.2.3` also moves `latest`.
  A pre-release does not.
- With each version change, update the default image tag in `deploy/docker-compose.yml`.
  A test compares it with the package version.
- The images are published as soon as their scan passes. Only the PyPI upload waits for an approval.
- The archives are kept for 5 days. To repeat a failed publication later than that, run all jobs again.

### Airflow runtime image

A release does not build the Airflow runtime image. `scan --runtime` uses the published image whose
digest is in `src/conformdag/runtime/profiles.py`, so an image built by a release could only serve a
later one. To update the image:

1. Change `runtime/airflow-3.4.1/` and merge.
2. Run the workflow `Airflow runtime image` on `main`. It builds, tests and scans the image, and
   publishes it with the tag `build-<run number>`. It stops when the scan finds a high or critical
   vulnerability that has a fix.
3. Put the published digest into `profiles.py`, with the release that will use it as `reviewed_release`.

The workflow does not build Airflow 3.3.0 any more: that image does not pass the scan. CI still builds it
to test it, and `profiles.py` names the last published one.

Before each release, set `reviewed_release` to the new tag, even when the image stays the same. The
first job of the release compares them. Look at what a scan of the pinned image finds now, and name
known vulnerabilities in the release notes.

### Platform migration 0004 deployment note

Deployments upgrading a pre-0004 platform database must allow migration 0004
to finish before workers claim scans. The migration keeps the oldest existing
suppression row for each `(policy_id, fingerprint)` identity, removes later
duplicates, and then creates the unique index. This cleanup is retry-safe for
databases that have not recorded 0004; databases already recorded at 0004 do
not rerun the migration and already enforce the unique identity constraint.

## Historical 0.1.0b1 release evidence

The following records the historical public beta, released from a reviewed
`v0.1.0-beta.1` tag on `main`. It is retained as provenance for that release and is
not the current release procedure. The current `1.0.0b1` checklist above is the
normative release source of truth. The historical workflow first re-ran quality,
benchmark, schema, dependency, secret, privacy, and image-vulnerability gates. Only
then did it publish the GHCR runtime image; PyPI trusted publishing ran last. Python
checksums were kept outside the distribution directory so they could not be uploaded
to PyPI as packages.

## Repository and identity

- [x] GitHub repository and PyPI project name are `parthmule28/conformdag` and
  `conformdag`.
- [x] PyPI pending trusted publisher is scoped to `.github/workflows/release.yml` and the
  `pypi` environment.
- [x] The `pypi` environment limits deployment to the exact beta tag and contains no
  publishing secret.
- [x] `main` is protected by pull requests, review/conversation resolution, current-branch
  checks, deletion protection, and force-push protection. Required approvals are
  temporarily zero while the repository has one maintainer because GitHub does not count
  self-approval; restore one required approval when a second trusted maintainer is added.
- [x] Preliminary trademark/confusability screening was recorded on 2026-08-01. No exact
  or materially similar `ConformDAG` result was found in GitHub, PyPI, general web, WIPO,
  USPTO, EUIPO, or IP India searches available at the time. This is not legal advice or
  a guarantee against unregistered rights.

## Required pull-request checks

- [x] `conformdag fix --path . --policy-pack policies/pack.yaml` dry-run writes nothing and
  exits `0` (user guide: Deterministic fixes).
- [x] Round-trip gate: the benchmark's autofix violation population — 80 of the 240-case
  synthetic corpus (inject violations, run the fix engine, assert a clean re-scan) — passes
  via `tests/test_roundtrip.py::test_roundtrip_gate_fixes_every_autofix_violation_case`;
  a regression fails the build.

- [x] Fast checks.
- [x] Offline benchmark gate.
- [x] Release validation.
- [x] macOS host CLI and source analysis.
- [x] Airflow runtime profile 3.3.0.

The opt-in `Semantic provider smoke` job is intentionally not a protected-branch
requirement because it uses an external paid provider. To enable it, set the repository
variable `CONFORMDAG_RUN_SEMANTIC_SMOKE=true`, variables
`CONFORMDAG_SEMANTIC_BASE_URL` and `CONFORMDAG_SEMANTIC_MODEL`, and the Actions secret
`CONFORMDAG_MODEL_API_KEY`. It performs a real provider-backed example scan, not an
accuracy baseline. Leave it disabled when those credentials and costs are not approved.

## Release evidence

- [x] Run the updated real Docker smoke job for the maintained 3.3.0 profile after this
  release-scope change. The tag workflow's `Validate Airflow 3.3.0 image` job
  (pre-publication image build, smoke, and Trivy scan) succeeded in release run
  [#5](https://github.com/parthmule28/conformdag/actions/runs/30715005648) on 2026-08-01.
- [x] Run a secret-injected OpenRouter scan with the configured exact model and retain
  only ignored normalized reports. On 2026-08-01, prompt v3 evaluated all four semantic
  policies over the one-DAG public sample with `deepseek/deepseek-v4-flash`; OpenRouter
  reported the exact requested/served model, 3,176 total tokens (2,523 prompt and 653
  completion), no transport retries, four prompt hashes, one context hash, and 90,846 ms
  aggregate client latency. A repeated identical run returned four of four cache hits.
- [x] Record semantic limitations: the beta benchmark has no redistributable labelled
  semantic corpus, so LLM-only, hybrid, deterministic-plus-generic-reviewer, and
  generic-reviewer accuracy baselines remain `not_executed`. Do not describe those
  baselines as measured accuracy.
- [x] Review the final local wheel/sdist contents, generated schemas, and checksums before
  creating the tag. The isolated wheel reported `0.1.0b1` and completed the public example
  scan. Local SHA-256 values were `a79335ef...ab9c381` for the wheel and
  `2d1b2fc...df06613` for the source distribution; the tag workflow independently
  regenerates and publishes its full checksums.
- [x] Merge the reviewed release-preparation pull request, then create and push
  `v0.1.0-beta.1` from that exact `main` commit. The reviewed remediation PRs #5-#9 were
  merged first, and the tag points at `f030065`, the exact resulting `main` commit.
- [x] Confirm the tag workflow's attestations, image SBOMs, and high/critical image scan
  results before approving the final PyPI deployment. All attestation and image jobs in
  release run [#5](https://github.com/parthmule28/conformdag/actions/runs/30715005648)
  succeeded, the published GHCR index carries an `attestation-manifest` entry, and the
  pre-publication Trivy gate passed with the documented allowlist. PyPI trusted publishing
  completed at 2026-08-01T20:38Z (wheel `0.1.0b1` SHA-256 `4967f7b7...746f821`, sdist
  SHA-256 `4ff90635...c2556b8ee08`). The Trivy gate ignores only findings
  with no upstream fixed version; fixed high/critical findings remain blocking except for
  the three documented Jackson CVEs in Ray's shaded `ray_dist.jar`, which are temporarily
  allowlisted because the required Airflow Google provider has no published Ray build with
  the patched Jackson dependency.
- [x] After publication, confirm the GHCR 3.3.0 runtime package is public and can be
  pulled anonymously; the supported `scan --runtime` profile depends on anonymous digest
  resolution. Confirmed 2026-08-29 by fetching an anonymous pull token and the
  `v0.1.0-beta.1` manifest from `ghcr.io/parthmule28/conformdag/airflow-3.3.0` with no
  credentials (HTTP 200); the OCI index digest is
  `sha256:b78c44154bc0112c2be67746ba70eef66a0f3c9b34b8ad43b398837f74f72481` for
  `linux/amd64`.

Airflow 2.11.2 was removed from the beta before publication. It was initially built and
tested as a legacy compatibility candidate, but its upstream end-of-life status means
the project cannot responsibly promise the security fixes and maintenance cadence that a
published supported profile requires. Its historical benchmark/source references remain
provenance only; they do not indicate an active supported runtime.

The workflow has no PyPI token or long-lived GHCR password. GitHub OIDC is used for PyPI
trusted publishing and the scoped `GITHUB_TOKEN` is used for GHCR.

The provider integration audit also confirmed the failure boundary: earlier prompt
versions produced schema-invalid output (including a non-string `evidence` value and
malformed JSON). ConformDAG rejected those responses, emitted a fatal structured
`SEMANTIC_PROVIDER_ERROR`, and did not reinterpret them as findings. Prompt v3 makes the
field contract explicit, but provider schema conformance is still not an accuracy claim.

Trademark search references:

- [WIPO Global Brand Database](https://www.wipo.int/en/web/global-brand-database)
- [USPTO trademark search](https://www.uspto.gov/trademarks/search)
- [EUIPO search](https://www.euipo.europa.eu/en/search)
- [IP India existing-trademark search](https://ipindia.gov.in/trade-marks-before-you-apply-search-existing-trademarks)
