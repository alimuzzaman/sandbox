---
id: 0031
title: A remote job without a source is a controller option, not a new contract
status: accepted
updated: 2026-12-30
paths:
  - sandbox/commands/jobs_runtime.py
  - sandbox/transports/remote_jobs.py
  - sandbox/transports/lost_job_answer.py
  - sandbox/application/server_cli.py
  - sandbox/application/workspace_service.py
  - sandbox/remote_runtime/shapes.py
  - tests/test_remote_job_transport.py
  - tests/test_job_cli.py
  - tests/test_host_request_workspace_cleanup.py
---

# 0031: A remote job without a source is a controller option, not a new contract

## Scope & Non-Goals

Covers `sb job-start --remote R --no-source -- COMMAND`: a job whose command needs
only the server. Before, every `job-start` uploaded `--project-dir`, so a status
check needed a Git checkout with a commit, and callers made throwaway repositories.

It does not cover `sb exec`, `sb test`, `sb ci`, a job matrix or the MCP tools. It
gives a job no right that it did not have: `job-start` already ran any command as
the server's user.

## Hard Constraints

- Servers run older code. A new argument would need a protocol bump and would
  refuse every server that is not updated yet.
- Jobs that share a project identity and a workspace label run one at a time, and
  the first of them decides the checkout that the server records for the label.
- `sb job-list --project-dir` and the lookup of a lost answer find a job by its
  project identity.
- Nothing may delete files that a command left on a server without a record.

## Decisions & Rejected Alternatives

- **Chosen:** the controller submits the job the way `sb host ... --here` commands
  without a source are submitted: `job-start --local --exact-project-dir` in a
  folder that the same command creates. Runtimes take these arguments since
  protocol 22, so nothing on the wire changes. The parser flag is left out of the
  verb digests; a `--no-source` in any module that builds remote arguments still
  counts.
- **Chosen:** the project's own identity, with a label made from the request id,
  `no-source-<24 hex>`. The job is listed with the project, jobs do not wait for
  each other, a repeated request has the same label, and a label of a real
  workspace is never bound to this folder. That is why `--workspace` is refused.
- **Chosen:** one folder per project,
  `runtime/hosting/no-source/<24 hex of the identity>`. It stays.
- **Chosen:** the workspace record of such a job is dropped with the job, as for
  server CLI commands (`forget_request_workspace`). It must match kind, label and
  the project's folder.
- **Chosen:** the storage floor holds for the free space of now. Such a job takes no
  lock and reserves nothing: an upload reserves 5 GB for 45 minutes by default, so a
  few status checks would keep real jobs out. The reservations of other jobs do not
  count, because those jobs may have used the space already.
- **Rejected:** the shared `runtime/hosting/here` folder. The fixed host commands
  write nothing there; any other command may, and projects would see each other's
  files.
- **Rejected:** a new folder for every job. Somebody would have to delete it, with
  files that the command may have been asked to make.
- **Rejected:** a new `--no-source` argument for the server, for the first
  constraint.
- **Rejected:** taking a directory without Git as a job without a source. A typing
  error in `--project-dir` would run a test without its files.

## Invariants / Traps

- The readiness gate, the argument checks and the request id apply as for any job.
- The storage floor is checked in `_submit_deployed`, because the upload, where other
  jobs are checked, does not run. A server CLI command is not checked: it is needed to
  clean up a full server.
- `deployed is None` in `_submit_deployed` means "no source" for both kinds. Only a
  server CLI command runs in `here`.
- `sb` as the command is replaced by the server's `sb`, and no `ensure` runs.
- An older runtime keeps the workspace record of each job until it is updated.

## Pointers

- Code: `sandbox/commands/jobs_runtime.py:cmd_job_start`,
  `sandbox/transports/remote_jobs.py:_submit_deployed`,
  `sandbox/application/server_cli.py:no_source_job_dir`
- Docs: `docs/remote-job-runtime.md`, "Commands that need no project files"
- Tests: `tests/test_remote_job_transport.py`, `tests/test_job_cli.py`

## Decision Log

- 2026-12-30: proposed, for reports cb9654a8 and 42667924.
- 2026-12-30: Accepted after two review rounds. A no-source job also respects the
  storage floor of its server, except a server CLI command.
