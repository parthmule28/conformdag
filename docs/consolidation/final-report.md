# Consolidation: final report

The consolidation went from commit `c20b9a1` (2026-09-20, the [baseline](baseline.md)) to the pull request that adds this
page (2026-12-28). It had 64 slices, C01 to C64. The [ledger](progress.md) has the outcome of each.

- 33 slices are accepted, C01 to C33.
- 27 slices, C34 to C64 without the next four, are merged after a review and with every required check green. They have no
  separate acceptance record.
- 4 slices needed no change: C50, C51, C58 and C59.

## Before and after

| Measurement | Baseline | Now |
| --- | ---: | ---: |
| Tests in the default run | 501 passed, 2 skipped | 3,411 passed |
| Tests that need PostgreSQL or run apart | 19 | 56 |
| Coverage | 90.64%, six modules excluded | 97.81%, none excluded |
| Python files in `src/` | 47 | 137 |
| Python lines in `src/` | 11,647 | 19,516 |
| `platform/app.py` | 827 lines | 284 |
| `platform/db.py` | 387 lines | 111, only for old imports |
| `evaluator.py` | 1,071 lines | 105, only for old imports |
| `cli.py` | 1,016 lines | a package; its largest file has 247 |
| Scan of 240 files with the community pack | 1.0 s with `1.0.0b1` | 2.1 s |
| Largest file in `src/` | `evaluator.py`, 1,071 lines | `analysis/airflow.py`, 1,281 |
| Check kinds | 12 | 12 |

The code grew by two thirds with the same number of checks. Most of that is stricter reading of DAG files, safer fixes, and
the split into packages. The stricter reading is also why a scan takes about twice as long as with `1.0.0b1`, for the same
number of findings. [Performance](performance.md) has more measurements.

## What the program set out to reach

| Goal | Reached? | Where |
| --- | --- | --- |
| One application scan workflow | Yes, with two known callers below it | `application.execute_scan`, used by the CLI and the platform. The fix engine and the agent call `scan.scan_repository`, the same engine without runtime, semantic review and gates |
| One check catalogue | Yes | `checks/registry.py` |
| Thin adapters and reusable services | Yes | `platform/routes/` and `cli/` call `platform/services/` and `application/`; `mise run architecture` enforces the layers |
| Typed platform contracts | Yes | `platform/contracts.py`; the TypeScript types are generated and CI checks them |
| Shared redaction | Yes | `security/redaction.py` |
| Safe use of files, Docker and Git | Yes, within the limits in the [threat model](../threat-model.md) | `security/`, `runtime/docker.py`, `policy/`; a [test suite with hostile input](../../tests/adversarial) |
| Real PostgreSQL tests | Yes | `mise run test:postgres` in CI, `mise run test:stress` every week |
| True production coverage | Yes | No production module is excluded |
| Audited packages and images | Yes for the packages and the platform image, **no for the Airflow image** | [Release rehearsal](release-rehearsal.md) |
| Current documentation | Yes | [Documentation index](../README.md) |

## What users have to know

[Compatibility](../compatibility.md) lists every change after `1.0.0b1` that a user can notice.

## Known limits

- The Airflow 3.3.0 image that `scan --runtime` uses has known vulnerabilities. It runs isolated. The fix is an image with a
  newer Airflow, for which ConformDAG first has to support that version.
- With `--runtime`, `conformdag.yaml` is read twice. An edit during the scan can give the two phases different files.
- A scan that finds no file, or has no policy to check, still exits with 0. Only the first case reports an issue.
- The checks for forbidden operators do not see `@task.<kind>` and `.partial()`, or a `TaskGroup` imported under another name.
- The trend and overview pages load every finding of the scans in their period ([performance](performance.md)).
- macOS is tested when GitHub has a machine for it, and is not a required check.

## Ready for what comes next?

None of these features exists. The table says what each could build on today.

| Feature | Exists already | Missing |
| --- | --- | --- |
| dbt checks | The policy pack format, the report, gates, baselines and fingerprints do not depend on Airflow | Finding and reading dbt files; today only Python files are found and `analysis/` knows only DAGs. This is the largest step |
| MCP server | `application.execute_scan` and `fixing.run_fix` return typed results and print nothing | The server, and a decision about which folders it may read |
| Report diff | Report version 2 and fingerprints that stay the same when lines move | A comparison of two reports; baselines already answer which findings are new |
| Scheduled scans | `platform/services/scans.py` queues a scan, and the worker takes it | A schedule per repository in the database, and a trigger next to `dashboard` and `demo` |
| Webhooks | The worker logs the end of each scan with its result | A place to store targets, delivery with retries, and rules against calls into the private network |
