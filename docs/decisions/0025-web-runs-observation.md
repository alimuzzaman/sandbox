---
id: 0025
title: Read-only run history in the web dashboard
status: proposed
updated: 2026-12-29
paths:
  - sandbox/jobs/_trace_snapshot.py
  - sandbox/jobs/panel_runs.py
  - sandbox/remote_runtime/job_read.py
  - tests/test_web_runs.py
---

# 0025 Read-only run history in the web dashboard

The Runs view observes the durable job ledger of one host at a time. It uses
the same peer, Host and Origin checks as the other dashboard views. Every
Runs GET response carries `Cache-Control: no-store`.

| GET endpoint | Parameters | Successful response |
| --- | --- | --- |
| `/api/runs` | Optional `remote` and `limit` | `{ok, host, jobs}` with the newest accepted runs first |
| `/api/runs/<job_id>` | Optional `remote` | `{ok, host, job, output}` |

Omit `remote` for `host: "local"`. Pass a registered alias to read that
remote. A provisioned server's `this-server` dashboard alias selects its local
ledger. `limit` defaults to 30 and accepts 1 through 100. A run ID uses the
full 16- or 32-character lowercase hex identifier from the list.

Each run includes `job_id`, `host`, `kind`, `operation`, `lifecycle_state`,
`health`, `queue_reason`, `queue_position`, `exit_code`, the accepted, queued,
started and finished timestamps, and `timing`. Lifecycle and health are the
recorded values. Queue fields are present for queued runs when recorded.
Missing timings, durations and other optional values are `null`.

Detail includes `output` with `available`, `truncated` and `text`. The text
contains at most 8,192 UTF-8 bytes of recent retained stdout and stderr in event
order. The reader drops an initial partial line when it clips the tail and
applies Sandbox's output redaction again. Render text as plain text. The API
projects only the listed metadata fields and the diagnostic text. It exposes
no stored argv, environment, paths, receipts or nested results as fields.

SQLite may leave a zero-length WAL and a populated shared-memory index
after a checkpoint. The reader accepts this state only with an existing
WAL, a matching base size and a stable backfill count equal to the last
published frame. Missing or changing checkpoint evidence fails closed.

Errors from the reader use `{ok: false, code, error}`. Invalid IDs and queries
return 400. Unknown remotes and jobs confirmed absent from a stable snapshot
return 404. A missing ledger yields an empty list or a 404 for a detail request.
An unstable snapshot, including a WAL sidecar disappearing during capture,
returns 503 with `runs_unavailable`. Unsupported remote releases have a separate
503 code. Removed or unreadable diagnostic output leaves the run visible with
`output.available: false`.

## Read path

Read the existing ledger through the bounded job snapshot reader. Follow the
accepted-time index for the newest runs and the job ID index for detail. Query
the selected rows in private memory. This avoids creating SQLite WAL sidecars
or updating shared-memory read marks. Open retained log files with the digest
reader's no-follow owner checks and bound both the diagnostic index and output
reads. The dashboard shows recorded state without reconciling it.

Use the non-adopting registered remote lookup. On a joined remote, send the
fixed `job-panel-runs` request through the authenticated `/job-read` route.
Accept the response only from the recorded account, service and machine.
The service validates the schema, job ID or list selector, and limit before
running the installed `sandbox.jobs.panel_runs` reader with a deadline.

Other remotes and joined remotes with unavailable, unsupported or invalid
control replies use the same reader through the bounded SSH runner. If SSH
also finds an unsupported reader, return `remote_runs_unsupported`. Both
transports use private Runs wire schema 1 and bound the response. Update
remotes through the supported Sandbox lifecycle to install the reader.

The usual job CLI builds services that reconcile on startup. A `job-status`
read can also launch queued work. A Runs request must never go through that
path, including as a fallback on older controllers.

## Decision log

- 2026-12-29. Added the dashboard projection and fixed remote reader.
- 2026-12-29. Routed joined remotes through the authenticated job reader with an SSH fallback and moved ledger observation to read-only snapshots of selected rows.
- 2026-12-29. Classified WAL cleanup during snapshot capture as temporary unavailability.
