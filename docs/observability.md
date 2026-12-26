# Platform logs

The API server, the worker and the scan runner write one JSON object per line to stderr. The runner is a subprocess of the worker, so its records appear in the worker's output once it exits.

Every record has `ts` (UTC), `level`, `logger`, `message` and `event`. Filter on `event`. `message` is the event name except where the table says otherwise.

## Events

| `event` | Logger | Level | When | Other fields |
| --- | --- | --- | --- | --- |
| `request` | `conformdag.platform.request` | INFO | The API answered a request. A request that ends in `unhandled_exception` has no `request` record. | `request_id`, `method`, `path`, `status`, `duration_ms` |
| `unhandled_exception` | `conformdag.platform.request` | ERROR | A request raised an exception nothing handled. `message` is `request`. | `request_id`, `method`, `path`, `status` (500), `duration_ms`, `error`, `exc_info` |
| `scan_claimed` | `conformdag.worker` | INFO | The worker claimed a scan. | `scan_id`, `repository_id`, `attempt` |
| `scan_reclaimed` | `conformdag.worker` | WARNING | That claim took over a run that had stopped sending heartbeats. Follows `scan_claimed`. | `scan_id`, `repository_id`, `attempt` |
| `scan_abandoned` | `conformdag.worker` | WARNING | A run that stopped sending heartbeats had no attempts left and was marked failed. | `scan_id`, `repository_id`, `attempt`, `status`, `error` |
| `scan_timed_out` | `conformdag.worker` | WARNING | The runner passed the worker timeout and was stopped. | `scan_id`, `repository_id`, `attempt` |
| `scan_finished` | `conformdag.worker` | INFO | The worker is done with an attempt. | `scan_id`, `repository_id`, `attempt`, `status`, `duration_ms`, and `error` or `cancelled` when they apply |
| `worker_stopped` | `conformdag.worker` | INFO | The worker finished its current scan and shut down. `message` is a sentence. | none |
| `scan_started` | `conformdag.runner` | INFO | The runner began a scan. | `scan_id`, `repository_id`, `attempt` |
| `scan_completed` | `conformdag.runner` | INFO | The runner recorded the outcome, or found that another writer already had. | `scan_id`, `repository_id`, `attempt`, `status`, `duration_ms`, and `error` when there is one |

## Fields

- `attempt`: starts at 1. A retried or reclaimed scan keeps its `scan_id` and gets a higher `attempt`.
- `status`: on API records, the HTTP status code (a number). On scan records, the status stored for the scan (text): `succeeded`, `failed`, `cancelled`, `queued` or `running`. On `scan_finished`, `queued` means the scan will be retried. `running` means a newer attempt has taken it over. It is left out if the scan no longer exists or its status cannot be read.
- `duration_ms`: measured on a monotonic clock. For a request, the time to answer it. For `scan_finished`, the time since the claim. For `scan_completed`, the time since the runner loaded the scan, without process start-up.
- `cancelled`: `true` when the worker stopped the runner because the scan was cancelled. A cancellation noticed later shows only as `status: cancelled`.
- `request_id`: the request's `X-Request-ID` header, or an id the API generates. The response carries it in the same header.
- `path`: the URL path, without the query string.
- `error`: the error text, redacted. When the runner exits with a failure code, `scan_finished` includes everything the runner wrote to stderr.
- `exc_info`: does not hold the traceback today. It reads `NoneType: None`. The server's error output has the traceback.

## Correlating records

- API: use `request_id`.
- Worker and runner: use `scan_id` with `attempt`.
- No field links a request to the scan it queued.

`scan_finished` is the worker's record of how an attempt ended. The runner's `scan_completed` is missing if the worker stopped the runner first (timeout, cancellation or lost claim) or the runner crashed.

The worker stops a runner whose scan is no longer its own, for example when the runner has recorded the outcome and not yet exited. If the scan has ended by then, `scan_finished` describes the stored result: `error` is the stored error of a `failed` scan, and a `succeeded` or `cancelled` scan has none.

## What is not logged

No record is built from any of these:

- the admin token, the `Authorization` header, or any header other than `X-Request-ID`;
- request bodies, response bodies or query strings;
- the database DSN;
- DAG source, scan reports or findings;
- prompts or provider payloads. The platform does not call a semantic provider.

The platform processes also ignore Python's `SyntaxWarning`, which would print the DAG line it is about. A validation error for `conformdag.yaml` names the field and the problem but not the value, and a YAML error in it gives at most the line and column. Errors from the platform's database sessions and migration lock do not list statement parameters.

Text from outside can still reach a record through `error`, `path` and `request_id`. Every value in a record goes through ConformDAG's credential redaction, and so do the traceback the server prints for a crashed request and the runner output the worker relays. Redaction masks values of credential-like names (`password=...`, `api_key: ...`), bearer tokens and URL passwords (`scheme://user:password@host`). A URL password that has no user name before it, or that contains `@`, is not fully masked.

Redaction only masks credential-like patterns. Some errors repeat the data they failed on, for example a policy pack's YAML error or PostgreSQL's `DETAIL` line, and such text can reach the logs and the stored scan error.

## Other process output

Not every line of process output is a JSON record:

- uvicorn's access log, on stdout. It records the query string and is not redacted. The API takes no credential there.
- The server's start-up and shutdown messages.
- Notices from the runner and the worker command, such as `platform worker started`.
- A Python traceback when the API or worker process itself crashes. It is not redacted.
