# PostgreSQL stress scenarios

Repeated concurrency runs of the worker, runner and database on a real PostgreSQL 17. They are marked `stress` and
run only through `mise run test:stress` and the weekly `.github/workflows/stress.yml`. `mise run test`,
`test:coverage` and `check` deselect them.

## Run

The suite connects through the guards of `tests/platform/postgres_harness.py`: the DSN must name a loopback server
and a role whose name contains `c26` and `test`, with a password and `CREATEDB`. Each iteration creates one
database and drops it, whether it passes or fails.

```sh
podman run -d --rm --name stress-pg -e POSTGRES_PASSWORD=throwaway -p 127.0.0.1:55456:5432 \
  docker.io/library/postgres:17-alpine
until podman exec stress-pg pg_isready -q -h 127.0.0.1; do sleep 1; done
podman exec stress-pg psql -qU postgres -c "create role c26_test login createdb password 'throwaway'"
export CONFORMDAG_TEST_POSTGRES_DSN=postgresql+psycopg://c26_test:throwaway@127.0.0.1:55456/postgres
mise run test:stress
```

| Variable | Default | Meaning |
| --- | --- | --- |
| `CONFORMDAG_STRESS_SEED` | `1` | Base seed. Iteration `n` (from 0) uses base + `n`. |
| `CONFORMDAG_STRESS_ITERATIONS` | `3` | Iterations per scenario. |
| `CONFORMDAG_STRESS_ARTIFACT_DIR` | pytest's temp dir | Where failed iterations are recorded. |

## When it fails

The failure names the seed, a command that reruns that one iteration, and a JSON file. The file holds the final
rows, every committed write to `scans`, and what each thread did, with the database password removed.

A seed fixes the inputs: how many scans, which of them fail, retry budgets, retention depth, claim times, and the
order in which cases and actors start. It does not fix how the operating system and PostgreSQL schedule them. A
failure in a forced interleaving should reproduce on every rerun. One that only a free race found may take several reruns.

## Scenarios

"Forced" means one actor's transaction is held open until the other has finished or is seen waiting on it in
`pg_stat_activity`. "Free" means the actors are released from a barrier and may land in either order.

| File (`test_stress_*.py`) | What competes | Overlap that is asserted |
| --- | --- | --- |
| `claim` | Ten `run_worker_once` loops over a longer queue, with retries and dead workers | Ten rows locked while all ten claim transactions are open, fresh and reclaimed |
| `cancellation` | The real runner and `cancel_scan` | Forced both ways: the loser waits on the winner's write. Also free. |
| `reclaim` | `claim_queued_scan`, heartbeats, a stale worker, and a stale runner ending complete, incomplete or in error | Forced both ways, at cutoffs one microsecond around the claim time. Also free. |
| `first_boot` | Six to ten processes migrating an empty database | All processes in a lock wait at the same moment |
| `retention` | Workers completing scans and pruning, and a reader of the baseline | A second worker's pruning waits on the first's |
| `attempt_budget` | Reclaimers of a scan whose workers keep dying, budgets 1 to 4 | Exactly one row locked while every claim transaction is open |

Every committed update of `scans` is recorded by a trigger, so a late write cannot hide behind a later correct one.
`artifacts` covers the failure record and cleanup.

## Limits

- Free races are not required to show both outcomes. The forced cases are what guarantee overlap.
- The runner runs inside the test process and the worker's child process is replaced, so runner launch, timeouts
  and signals are not exercised. Only `first_boot` uses real processes.
- Retention prunes a baseline's report like any other old report. The `retention` scenario checks that the baseline
  still resolves from its finding rows, not that its report survives.
- This is a correctness suite. It says nothing about throughput.
