# Security model

ConformDAG reads repository code without running it. When asked, it also runs that code or sends it
to a model. This page says what each part can reach and where the protection ends. To report a
vulnerability, follow [SECURITY.md](../SECURITY.md); do not open a public issue.

## The scanned repository's settings are trusted

`scan` follows the `conformdag.yaml` of the repository it scans. That file selects the suppression
file and, unless `--policy-pack` or the platform sets one, the policy pack. It can also turn on
semantic review and runtime analysis; `--no-semantic` turns semantic review off. The platform never
calls a provider or starts a container, whatever the file says.

Scan only repositories you trust, and review changes to these files as you review code.

Checks read source text, so code written to avoid them can pass. A passing scan is not proof
that a change is safe. [Policy authoring](policy-authoring.md#checks) lists known gaps.

## Trust boundaries

A default scan parses source and needs no network. Everything else in this table is opt-in.

| Part | Runs when | What it gets | Protection |
| --- | --- | --- | --- |
| Parser | Every scan | The included Python files | `ast` only, never imported; links that leave the repository are skipped |
| Ruff | The pack has a `ruff-air` check | The same files | `--isolated --no-fix`: the repository's Ruff settings are ignored |
| Docker runtime | `--runtime`, `--runtime-image` or `runtime.enabled` | The repository, imported in a container | No network, read-only file system and mounts, non-root, no capabilities, 1 CPU, 512 MB, 128 processes |
| Semantic provider | `--semantic` or `semantic.enabled` | Policy text and redacted source | HTTPS except loopback, no tools, schema-checked answers |
| Agent and GitHub | `agent run` | The working tree, your Git credentials, one GitHub repository | No merge or approve code |
| Pack pull | `pack pull`, or a Git URL given to the Action | A Git remote, with your Git credentials | Validated before it replaces the cached copy |
| Database | Platform | Paths, findings, evidence, reports, suppressions | Whoever can write to it controls what is scanned and reported |

### Runtime analysis

Runtime analysis runs repository code. The container limits reduce what hostile code can do; they
are not a guarantee. `runtime.network_enabled` does not open the network. Fetching the image does
use it. When the time limit passes, ConformDAG ends the `docker` client but does not stop the
container, so a hung import keeps running until you remove it.

### Semantic review

The provider receives the source of every included file that fits the token budget.
`conformdag scan --preview-model-context` prints that text and sends nothing. Redaction removes
credentials, not the rest of your code. The cache under `.conformdag/` keeps redacted, validated
answers, not prompts or raw responses.

### Agent

`agent run` writes its fixes into the working tree even without `--open-pr`, and they stay there
when the verifier rejects them. With `--open-pr` it switches to a `conformdag/fix…` branch, commits
only the verified content, pushes with your Git credentials and opens the pull request with
`CONFORMDAG_GITHUB_TOKEN`. It does not publish a file that had uncommitted changes. The verifier
receives the redacted diff at `CONFORMDAG_AGENT_BASE_URL`, which is not required to use HTTPS.

## Secrets and redaction

- Provider keys come from environment variables. `conformdag.yaml` only names the variable.
- The platform token is `CONFORMDAG_PLATFORM_TOKEN`. The database password comes in
  `CONFORMDAG_PLATFORM_DSN` or in libpq variables.
- `pack pull` stores the source URL, with any password in it, in plain text under
  `.conformdag/packs/`. Use a Git credential helper instead.
- One redactor, `conformdag.security.redaction`, covers finding evidence and explanations, CLI
  errors, [platform logs](observability.md), stored scan errors and everything sent to a model. It
  masks values assigned to names such as `password`, `token`, `secret` or `api_key`, bearer tokens
  and passwords in URLs. It matches patterns: a secret in another shape passes through.
- Evidence is cut to 240 characters.

## Platform

`serve` listens on `127.0.0.1:8642` unless you pass `--host`. The Compose file publishes it on
loopback only.

- Every change (`POST`, `PUT`, `PATCH`, `DELETE`) needs `Authorization: Bearer <token>`. With no
  token configured, changes return 503.
- **Reads are not authenticated.** Anyone who reaches the port can read repository paths, findings
  with their evidence, reports, suppressions, policy packs and the API schema (`/openapi.json`,
  `/docs`, `/redoc`).
- A request whose `Host` header is not `localhost` or a name under it, an IP address or a name in
  `CONFORMDAG_PLATFORM_ALLOWED_HOSTS` gets 400. A request without the header is answered. This
  check does not restrict who can connect. See [host names](platform-deploy.md#host-names).
- The token is one shared secret with full control. Its holder can register any directory the
  server can read, load any workspace file and edit registered packs.
- The server speaks plain HTTP and has no rate limit. Put TLS and authentication in front of it
  before you expose it.
- The dashboard keeps the token in the browser's `sessionStorage`.
- `scripts/demo.py` uses a fixed token. Keep it on loopback.
- `CONFORMDAG_WORKER_PARSE_CACHE_DIR` turns on a parse cache that unpickles files. Whoever can
  write to that directory can run code in the worker. It is off unless you set it.
