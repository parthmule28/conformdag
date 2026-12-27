# Security model

ConformDAG reads repository code without running it. When asked, it also runs that code or sends it
to a model. This page says what each part can reach and where the protection ends. To report a
vulnerability, follow [SECURITY.md](../SECURITY.md); do not open a public issue.
See the [threat model](threat-model.md) for the control-to-test map.

## What the scanned repository can decide

`conformdag.yaml` and every other file in a scanned repository describe what to scan. Only whoever
starts the scan can make it use the network, a container, a secret or a file outside the
repository.

The repository decides:

- which of its files are scanned;
- the policy pack, unless `--policy-pack` or the platform sets one: a bundled pack or a file inside
  the repository;
- the suppression file and the semantic cache, both inside the repository;
- the settings of a phase you started: the semantic model, token and concurrency limits, structured
  output, and the runtime time limit. These affect what a review costs and how long it runs.

It cannot:

- start semantic review or runtime analysis. Pass `--semantic`, `--runtime` or `--runtime-image`;
- say where source is sent, which environment variable holds the key, or which image runs;
- name a file outside itself. This covers `conformdag.yaml` itself, the pack it names, the
  suppression file, the cache, and a pack that lies in the repository with its source documents.
  Links are followed before the check.

A pack outside the repository that you choose with `--policy-pack`, or register on the platform,
may use documents wherever it names them. The platform never calls a provider or starts a
container.

The repository still chooses its own rules and suppressions. Scan with a pack of your own, and
review changes to these files as you review code. A committed semantic cache can answer in place of
the model, so keep it out of Git and delete any cache the repository ships before a review you rely on.

Checks read source text, so code written to avoid them can pass. A passing scan is not proof
that a change is safe. [Policy authoring](policy-authoring.md#checks) lists known gaps.

## Trust boundaries

A default scan parses source and needs no network. Everything else in this table is opt-in.

| Part | Runs when | What it gets | Protection |
| --- | --- | --- | --- |
| Parser | Every scan | The included Python files | `ast` only, never imported; links that leave the repository are skipped |
| Ruff | The pack has a `ruff-air` check | The same files | `--isolated --no-fix`: the repository's Ruff settings are ignored |
| Docker runtime | `--runtime` or `--runtime-image` | The repository, imported in a container | No network, read-only file system and mounts, non-root, no capabilities, 1 CPU, 512 MB, 128 processes |
| Semantic provider | `--semantic` | Policy text and redacted source | HTTPS except loopback, no tools, schema-checked answers |
| Agent and GitHub | `agent run` | The working tree, your Git credentials, one GitHub repository | No merge or approve code |
| Pack pull | `pack pull`, or a Git URL given to the Action | A Git remote, with your Git credentials | Validated before it replaces the cached copy |
| Database | Platform | Paths, findings, evidence, reports, suppressions | Whoever can write to it controls what is scanned and reported |

### Runtime analysis

Runtime analysis runs repository code. The container limits reduce what hostile code can do; they
are not a guarantee. `runtime.network_enabled` does not open the network. Fetching the image does
use it. When the time limit passes or you press Ctrl-C, ConformDAG stops and removes the container.
Ending ConformDAG in another way can leave the container running.

### Semantic review

The provider receives the source of every included file that fits the token budget.
`conformdag scan --preview-model-context` prints that text and sends nothing. Redaction removes
credentials, not the rest of your code. The cache under `.conformdag/` keeps redacted, validated
answers, not prompts or raw responses. A file that is not a cache is never replaced.

An answer larger than 4 MB is refused, here and from the agent's verifier. The scan is then
incomplete, or the agent stops before it opens a pull request.

### Agent

`agent run` writes its fixes into the working tree even without `--open-pr`, and they stay there
when the verifier rejects them. With `--open-pr` it switches to a `conformdag/fix…` branch, commits
only the verified content, pushes with your Git credentials and opens the pull request with
`CONFORMDAG_GITHUB_TOKEN`. It does not publish a file that had uncommitted changes.

The verifier at `CONFORMDAG_AGENT_BASE_URL`, which is not required to use HTTPS, receives the
redacted diff, a redacted line for each of up to 20 fixed findings and the result of the re-scan,
delimited as untrusted data. Repository text cannot contain the delimiters. Its verdicts are cached
in your [user cache directory](user-guide.md#agentic-fix-loop), not in the scanned repository, in a
file that only you can read.

## Secrets and redaction

- Provider keys come from environment variables. The semantic key is always read from
  `CONFORMDAG_MODEL_API_KEY`.
- The platform token is `CONFORMDAG_PLATFORM_TOKEN`. The database password comes in
  `CONFORMDAG_PLATFORM_DSN` or in libpq variables.
- `pack pull` stores the source under `.conformdag/packs/` without the user name, password or query
  of its URL. An SSH address keeps its user name. Git may still pass a password from the URL to your
  credential helper, which can save it.
- One redactor, `conformdag.security.redaction`, covers finding evidence and explanations, CLI
  errors, [platform logs](observability.md), stored scan errors and everything sent to a model. It
  masks bearer tokens, passwords in URLs, and the value that comes with a name such as `password`,
  `token`, `secret` or `api_key`: assigned to it, compared with it, in a dictionary, after a type
  annotation, as a command line option, or as the next argument of a call. It matches patterns: a
  secret in another shape passes through, for example the later items of a list of tokens or a value
  under a name such as `pwd`.
- Evidence is cut to 240 characters.

## Platform

`serve` listens on `127.0.0.1:8642` unless you pass `--host`. The Compose file publishes it on
loopback only.

- In the supplied Compose file, the API and worker run without root rights or Linux capabilities, on
  a read-only file system. They can write to `/workspace`, which is your workspace folder, and to a
  64 MB `/tmp` in memory.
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
