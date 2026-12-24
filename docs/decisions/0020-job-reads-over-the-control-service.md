---
id: 0020
title: Job reads on a joined remote go over the control service, not SSH
status: proposed
updated: 2026-12-24
paths:
  - sandbox/remote_runtime/job_read.py
  - sandbox/transports/remote_jobs.py
  - mcp/wp-server/server.py
  - tests/test_job_read_over_control.py
  - tests/test_tailnet_member_access.py
---

# 0020: Job reads on a joined remote go over the control service, not SSH

## Scope & Non-Goals

At a 200 ms ping `job-status`, `job-output` and `job-list` took 3.1 to 4.2 s:
about 0.5 s to start `sb` here, 1.6 s for the Tailscale SSH login, 0.7 s for `sb`
on the server and the rest on the network. This record covers the job read
commands on a joined remote. Every other command keeps using SSH.

## Hard Constraints

- A call never uses an answer from another machine or service than the one the
  registration recorded.
- A login from before a Tailnet switch is never used later (0016).
- Older servers and clients keep working, with the same control protocol number.

## Decisions & Rejected Alternatives

- **Chosen: `POST /job-read` on the existing control service.** It takes the
  arguments of one job read, runs the installed `sb` with them and returns the
  exit code and what it printed. That is one connection and one request in place
  of a login. The service already offers the same job data to the same callers
  through the `job_*` tools on `/mcp`, and the route is behind the same checks:
  the web page check, then the token or `tailscale whois`.
- **Chosen: the answer names account, service marker and machine.** The client
  uses it only when all three equal the recorded ones. In every other case it
  asks over SSH as before, and skips HTTP for that remote for 60 seconds in this
  process. That covers an older server, a refusal, a lost reply and a busy
  service.
- **Chosen: the reply is compressed.** A list of 50 jobs is 59 KB. Sent plain it
  needs several more round trips.
- **Chosen: load config and runtime modules only when a command needs them.** A
  job read uses neither, on this side or on the server.
- **Rejected: one SSH connection shared by several `sb` processes.** 0016 says
  why: a login could outlive a Tailnet switch.
- **Rejected: call the `job_*` tools on `/mcp`.** Opening an MCP session costs
  more round trips, and the result has another shape than the command prints.
- **Rejected: a new daemon or setting.** Neither is needed.

## Invariants / Traps

- Only commands in `JOB_READ_COMMANDS` may use the route. A lost reply is asked
  again over SSH, so a command that changes something could run twice.
- `OPTIONS` is a list of what is allowed. `--remote`, `--output-file`,
  `--project-dir` and `--wait` stay out: they reach another machine, write a
  file, read a caller-chosen path or hold a slot.
- The command gets a login's environment. The service's own environment holds
  the control token.
- The request, with the job ID in it, leaves before the answer proves who
  answered. It carries no secret on a joined remote, which has no token.
- A server without the route costs one refused request, about 0.4 s, for each
  `sb` process that reads a job.

## Pointers

- Code: `sandbox/remote_runtime/job_read.py`, `sandbox/transports/remote_jobs.py:_read`,
  `mcp/wp-server/server.py:read_job`
- Tests: `tests/test_job_read_over_control.py`, `tests/test_tailnet_member_access.py`
- Related: `docs/decisions/0016-one-tailnet-ssh-connection-per-process.md`

## Decision Log

- 2026-12-24: Proposed. Measured from a Mac at a 200 ms ping, three runs each:
  `job-status` 3.15 to 3.48 s, now 1.47 to 1.59 s; `job-output` 3.10 to 3.26 s,
  now 1.48 to 1.50 s; `job-list` 3.41 to 4.24 s, now 1.54 to 1.67 s.
