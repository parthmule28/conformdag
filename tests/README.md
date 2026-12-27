# Tests

Prove a behavior once, at the lowest layer that owns it. A test higher up checks only what its own layer adds.

## Behavior owners

| Behavior | Where |
| --- | --- |
| Source discovery, parsing and the parse cache | `analysis/` |
| Deterministic checks and the check catalogue | `checks/` |
| Policy and gate editing: request vocabulary and pack validation | `policy/` |
| Configuration precedence and the scan workflow: suppressions, baselines, gates, runtime phase | `application/` |
| Report normalization, suppression diagnostics, HTML and SARIF | `reporting/` |
| Finding and report fingerprints | `fingerprints/` |
| Model and wire compatibility | `models/` |
| Semantic provider, cache, context and prompts | `semantic/` |
| Docker runtime boundary | `runtime/` |
| Credential redaction | `security/` |
| Gate rules, baseline values, policy loading, fix engine, agent, platform services | the matching `test_*.py` in this directory |
| Persistence, migrations, transactions and PostgreSQL | `platform/` |
| Repeated worker, runner and migration races on PostgreSQL | [`stress/`](stress/README.md) |
| Which layer may import which, and what importing a module may do or load | `architecture/` |

## Adapters

| Adapter | Where | What its tests own |
| --- | --- | --- |
| CLI | `cli/` | Arguments, what reaches the workflow, rendering, exit codes |
| HTTP | `platform/`, through `TestClient` | Request binding, auth, status mapping, response fields |
| Pack service | `platform/test_platform_packs_gates.py` | Delegation to policy editing, error mapping, locking |
| Scan runner | `platform/test_platform_runner.py`, `platform/test_runner_*.py` | Stored rows to workflow inputs, persisted report, final status |
| Worker | `platform/test_worker_*.py`, `platform/test_platform_worker.py` | Claim, subprocess lifecycle, timeout, cancellation, retry |

In an adapter, one case that shows a rule's result or error crossing the boundary is enough. Put the variations with the owner.

## Hostile whole paths

[`adversarial/`](adversarial/README.md) runs repository, pack-pull, local-provider and SQLite platform scenarios through the real command/API boundaries. Its cases map to the corresponding controls in [the threat model](../docs/threat-model.md); generated files, user state and Git settings stay under each test's `tmp_path`, and provider traffic is loopback-only.

`runtime` tests fake Docker and need no daemon. `postgres` and `stress` tests need a disposable PostgreSQL service. `mise run test` leaves all three out.
