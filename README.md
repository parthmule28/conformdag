# ConformDAG

**Enforce your organization's Airflow engineering standards** — as versioned
policy packs, with deterministic verification, verified fixes, and a
self-hosted governance server.

A scan runs no repository code and needs no network unless you ask for semantic
or runtime analysis with a command-line option
([security](docs/security.md)). One scan engine produces one versioned JSON
report; terminal, SARIF, and self-contained HTML are projections of it.

## Run the demo

See the entire enforcement loop with no Docker and no credentials. The demo seeds
a realistic Airflow repository landscape into a disposable local workspace and
opens the real dashboard in your browser. Installing and building need the
network; the demo does not:

```bash
mise run setup
mise run ui-build
mise run demo
```

A guided tour walks through the overview, the quality gate blocking a change,
one finding and its verified remediation payload, the policy behind it, a
time-bounded suppression, and report export. Press Ctrl-C to stop the server;
every seeded row lives in a temporary directory and is removed on exit. To
print the URL instead of opening a browser, run `mise run demo -- --no-open`.

The demo listens on loopback by default and is disposable — it is not a
production deployment path. The durable team server runs under Docker Compose; see
[the governance platform](#the-governance-platform).

## How it works

```mermaid
flowchart LR
    A[Org standards] --> B[Policy pack in git]
    B --> C{Scan}
    C -->|CLI| D[Canonical report]
    C -->|GitHub Action| D
    C -->|Dashboard| D
    D --> E[conformdag fix<br/>deterministic patches]
    E --> F[Re-scan verification]
    F --> G[LLM semantic check]
    G --> H[Pull request<br/>human merges]
    D --> I[Dashboard<br/>history · trends · suppressions]
```

## The four surfaces

| Surface | Command | What it does |
|---|---|---|
| **Scan** | `conformdag scan` | Evaluates policy packs; emits the canonical report with machine-readable remediation payloads |
| **Fix** | `conformdag fix` | Proposes deterministic patches, verifies by re-scan, writes only verified patches |
| **Agent** | `conformdag agent run` | Triages findings, fixes, verifies semantically, opens a PR — never merges |
| **Platform** | `conformdag serve` + `conformdag worker` | Self-hosted governance: findings history, trends, suppression management, durable scans |

Plus a **GitHub Action** for blocking CI scans with SARIF.

## Quick start

Requires Python 3.12 (with [mise](https://mise.jdx.dev/) managing Python and uv):

```bash
mise use python@3.12 uv@0.12.0
uvx --from conformdag==1.0.0b1 conformdag version
```

Scan any Airflow repository with the bundled **community** pack — no setup:

```bash
uvx --from conformdag==1.0.0b1 conformdag scan \
  --path /path/to/airflow \
  --policy-pack community \
  --format terminal
```

`--path` is the folder that holds `dags/`, not `dags/` itself.

The command above uses `1.0.0b1`, which prints the scan summary but not individual findings.
After `1.0.0b1`, terminal output lists up to 50 unsuppressed `ERROR`, `FAIL` and
`NEEDS_REVIEW` findings by file, prioritizes blocking findings when limited, and ends with
counts by status. Suppressed findings are counted but not listed. For a copy of
`examples/sample-repository` with its task timeout set to two days, the output is:

```text
ConformDAG scan complete
Files: 1
Findings: 2
Result fingerprint: baf5785b59513c8835331283fe6075b6f7ecb32befa72bcf47ec15e29f547ee2
Findings needing action: 1
  dags/valid_example.py
    line 18 | FAIL | high | COM-DET-001 [BLOCKING] | task start effective timeout=172800.0 seconds
Status counts (all findings, including suppressed): ERROR=0 FAIL=1 NEEDS_REVIEW=0 PASS=1 NOT_APPLICABLE=0 SKIPPED=0; suppressed=0
```

Fix findings — a dry run prints the diff and changes nothing:

```bash
uvx --from conformdag==1.0.0b1 conformdag fix --path /path/to/airflow --policy-pack community
```

> **Do not use `fix --apply` in `1.0.0b1`.** It can write DAG files that Airflow
> cannot load, for example with the owner as an argument of `DAG()`, and it can
> set a wrong timeout. `agent run` puts the same fixes into its pull requests.
> The next beta will have the correction, which is on `main` already. If you ran
> it, check that your DAGs load, and look at each changed `owner` and
> `execution_timeout`.

### Agentic pull requests

Configure an OpenAI-compatible endpoint and a GitHub App installation token,
then let the agent open human-merged PRs:

```bash
export CONFORMDAG_AGENT_BASE_URL="https://your-endpoint.example/v1"
export CONFORMDAG_AGENT_MODEL="your-model"
export CONFORMDAG_MODEL_API_KEY="..."
export CONFORMDAG_GITHUB_TOKEN="..."
export CONFORMDAG_GITHUB_REPO="owner/repo"
uvx --from conformdag==1.0.0b1 conformdag agent run --path . --open-pr
```

Safety model: deterministic triage and generation, strict verifier verdicts
(reject/escalate block the PR), credential redaction before any model call.
Details in the [user guide](docs/user-guide.md#agentic-fix-loop).

### CI enforcement

```yaml
- uses: parthmule28/conformdag@v1.0.0-beta.1
  with:
    policy-pack: community   # a path, or a git URL pulled with pack pull
```

### The governance platform

```bash
export CONFORMDAG_PLATFORM_TOKEN="$(openssl rand -hex 32)"
export CONFORMDAG_WORKSPACE_DIR="$HOME/conformdag-platform"
docker compose -f deploy/docker-compose.yml up -d
```

Dashboard, findings history, trends, suppression management. Full instructions
in the [platform deploy guide](docs/platform-deploy.md).

## Organization packs are the product

The `community` pack is a try-now path. Production governance runs on **your**
pack in git: stable policy IDs with provenance, versioned contracts, expiring
exceptions, and a central policy repo consumed by DAG repositories.

```bash
uvx --from conformdag==1.0.0b1 conformdag init
uvx --from conformdag==1.0.0b1 conformdag validate-policies --path policies/pack.yaml
uvx --from conformdag==1.0.0b1 conformdag pack pull <your-pack-git-url>
```

## Honest limitations

- Semantic and agent evaluation are integration-verified, not
  accuracy-baselined: the public benchmark has no redistributable labelled
  corpus. The deterministic and round-trip gates are the accuracy-neutral floor.
- The dashboard has no multi-user RBAC; single-admin auth only.
- No maintained Airflow 2.x runtime image; supply your own digest-pinned image
  via `--runtime-image`.
- dbt support, OCI policy bundles, SSO pack download, and RBAC are post-1.0.
  MCP for IDE agents is the first v1.x follow-up.

## Development

```bash
mise install
mise run setup
mise run check
```

See the [user guide](docs/user-guide.md) for operational usage, the
[policy authoring guide](docs/policy-authoring.md) to write a pack, the
[platform deploy guide](docs/platform-deploy.md) for the team server, and the
[documentation index](docs/README.md) for architecture, security and
development.

## License

Apache-2.0. See [LICENSE](LICENSE).
