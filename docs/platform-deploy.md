# ConformDAG Platform deploy guide

The platform is the self-hosted team server: the FastAPI dashboard API, a durable
scan worker, and Postgres, all behind Docker Compose. Registered repositories and
packs stay on local disk; the platform never clones or syncs git.

## Prerequisites

- Docker with the Compose plugin
- A workspace directory containing `conformdag-workspace.yaml` that registers the
  DAG repositories and policy packs the platform may access (see below)

## Configure

```bash
export CONFORMDAG_PLATFORM_TOKEN="$(openssl rand -hex 32)"
export CONFORMDAG_POSTGRES_USER="conformdag"
export CONFORMDAG_POSTGRES_PASSWORD="$(openssl rand -hex 32)"
export CONFORMDAG_POSTGRES_DB="conformdag"
export CONFORMDAG_WORKSPACE_DIR="$HOME/conformdag-platform"
```

The workspace directory must contain `conformdag-workspace.yaml`; relative paths
inside it resolve against the workspace file's own location:

```yaml
schema_version: "1"
repositories:
  - name: core-dags
    path: dags/core
    policy_pack: policies/pack.yaml
```

## Run

```bash
docker compose -f deploy/docker-compose.yml up -d
```

The dashboard API is served on `http://127.0.0.1:8642/api/v1`. Bind it to a team
interface only when the exposure model is understood: reads are open and mutations
require the single-admin bearer token; there is no multi-user RBAC.

## Host names

The server answers a request only when its `Host` header names `localhost` or a name under it,
an IP address, or a name in `CONFORMDAG_PLATFORM_ALLOWED_HOSTS`. A request without the header is
answered too. Any other name gets status 400.

To reach the server by another name, list it before you start the API:

```bash
export CONFORMDAG_PLATFORM_ALLOWED_HOSTS="conformdag.example.com"
```

Separate names with commas. Give plain host names, without scheme, port, path or wildcard.
A container on the Compose network that calls `http://api:8642` needs `api` in the list.

Behind a reverse proxy, the server checks the `Host` header that the proxy sends:

- If the proxy forwards the public name, list the public name.
- If the proxy sends its upstream name, list that name unless it is `localhost` or an IP address.
  The server then never sees the public name, so the proxy itself must reject other names.

## Startup contract

- Database schema migrations run once when the API (`serve`) or worker (`worker`)
  starts. Runner subprocesses only bind to the migrated database; they never run
  migrations, so they cannot race startup.
- Both Compose services mount `$CONFORMDAG_WORKSPACE_DIR` at `/workspace`. When
  the API service has `CONFORMDAG_WORKSPACE` set, it loads that workspace file at
  startup and registers every repository and pack it declares. A missing,
  unreadable, or malformed configured workspace aborts API startup visibly
  instead of silently starting with no packs.
- Without `CONFORMDAG_WORKSPACE`, workspace loading is opportunistic: a missing
  default workspace is not an error, and `POST /api/v1/workspace/load` can
  register or reload a workspace at any time.

## Register and scan

```bash
curl -X POST http://127.0.0.1:8642/api/v1/workspace/load \
  -H "Authorization: Bearer $CONFORMDAG_PLATFORM_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"path": "/workspace/conformdag-workspace.yaml"}'

REPO_ID=$(curl -s http://127.0.0.1:8642/api/v1/repos | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["id"])')
curl -X POST http://127.0.0.1:8642/api/v1/repos/$REPO_ID/scans \
  -H "Authorization: Bearer $CONFORMDAG_PLATFORM_TOKEN"
```

The worker claims the queued scan, runs it in a subprocess with the same single
scan engine as the CLI, and ingests the canonical report. Abandoned runs are
reclaimed within an attempt budget; repeated scans of unchanged trees reuse the
parse cache, whose entries are keyed by file content and analysis version.

Platform scans do not run runtime analysis and start no container, so cancelling a scan or
reaching the worker timeout leaves none behind.

## Policy packs

The dashboard shows the packs that the workspace file names, and saves edits to their files. A
repository's own `policy_pack` is listed as `repo/<repository name>`. The routes under
`/api/v1/packs/` take that name as it is, or with the slash encoded as `%2F`.

A save writes the whole pack file again, with every default spelled out and without the comments
that were in it. Edit the file by hand if you want to keep them.

Each policy records a hash of its [standards document](policy-authoring.md#provenance). When the
document changes, the pack is not valid until each policy that cites it has the new hash: scans
that use it fail, and `POST /api/v1/packs/{pack_name}/validate` names each stale policy. While
stale hashes are the only problem, the pack stays open for editing:

- Its policies and gates are listed, and the pack's error names the stale policies.
- Saving a policy records the new hash for that policy only. Check the policy against the changed
  document before you save it.
- Deleting a policy and editing gates work, and keep the other hashes as they are.

Any other problem keeps the pack closed until you fix the files on disk. An example is a section
that the document no longer has.

## Review

- `GET /api/v1/repos/{id}/scans` — scan history
- `GET /api/v1/scans/{id}/findings?status=FAIL` — findings with file/line
- `GET /api/v1/scans/{id}/export/sarif|html|json` — exports are projections of the
  stored canonical report and remain byte-compatible with CLI exports
- `POST/PATCH /api/v1/suppressions` — platform-owner suppressions with audit fields;
  suppressed findings remain visible with their suppression state. `expires_at` is
  stored as a UTC instant; a timestamp without an offset is read as UTC

The OpenAPI document at `GET /openapi.json` is the API contract; it is stable within
a major platform version. `/docs` and `/redoc` show it in a browser.

## Environment variables

| Variable | Used by | Meaning |
|---|---|---|
| `CONFORMDAG_PLATFORM_DSN` | api, worker | Required database URL (Postgres in production) |
| `CONFORMDAG_PLATFORM_TOKEN` | api | Single-admin bearer token; unset disables mutations |
| `CONFORMDAG_PLATFORM_ALLOWED_HOSTS` | api | Host names answered besides `localhost` and IP addresses (default none) |
| `CONFORMDAG_POSTGRES_USER` | Compose | Required Postgres username |
| `CONFORMDAG_POSTGRES_PASSWORD` | Compose | Required Postgres password; no Compose default is provided |
| `CONFORMDAG_POSTGRES_DB` | Compose | Required Postgres database name |
| `CONFORMDAG_PLATFORM_RETENTION_KEEP` | api, worker | Full report artifacts kept per repo (default 50) |
| `CONFORMDAG_WORKSPACE` | api | Workspace file loaded at startup; load errors abort startup |
| `CONFORMDAG_WORKER_POLL_SECONDS` | worker | Idle poll interval (default 2.0) |
| `CONFORMDAG_WORKER_IDLE_SECONDS` | worker | Reclaim a running scan after this idle time (default 600) |
| `CONFORMDAG_WORKER_TIMEOUT_SECONDS` | worker | Hard subprocess timeout per scan (default 1800) |
| `CONFORMDAG_WORKER_MAX_ATTEMPTS` | worker | Reclaim budget before a scan is failed (default 3) |
