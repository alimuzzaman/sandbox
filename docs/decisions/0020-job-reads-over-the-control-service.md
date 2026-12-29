---
id: 0020
title: Job reads on a joined remote go over the control service, not SSH
status: proposed
updated: 2026-12-29
paths:
  - sandbox/remote_runtime/job_read.py
  - sandbox/transports/artifact_transfer.py
  - sandbox/transports/remote_jobs.py
  - mcp/wp-server/server.py
  - mcp/wp-server/tailnet_access.py
  - tests/test_job_read_over_control.py
  - tests/test_job_artifact_transfer.py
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
- Job reads still fall back to SSH on older servers. Protocol 40 raises the
  minimum for `job.exec` to 40. An empty sample list from a protocol 39 host
  cannot distinguish an active job from missing data, so clients allow a retry.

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
  process. That covers an older server, a refusal, a lost or damaged reply and a
  busy service.
- **Chosen: the client gives up 3 seconds after the wait it asked for, the server
  ends the command after 10.** The answer normally comes within a second. The
  limits bound what a slow or blocked service costs (see Traps).
- **Chosen: the access log names the command**, as it names the tool for `/mcp`.
  It never has the job ID or an option.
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

- The route accepts commands in `JOB_READ_COMMANDS` and the fixed private
  `job-panel-runs` request described in [0025](0025-web-runs-observation.md).
  A lost reply is asked again over SSH, so a command that changes something
  could run twice.
- `OPTIONS` is a list of what is allowed. `--remote`, `--output-file`,
  `--project-dir` and `--wait` stay out: they reach another machine, write a
  file, read a caller-chosen path or hold a slot.
- An artifact file download requests the same read-only pages and writes the
  file on the client. It validates each bounded page against the requested
  job, artifact and retained metadata before decoding it. The client publishes
  the file only after it verifies the complete size and SHA-256. Inline reads
  and diagnostics continue through the existing redaction paths.
- The command gets a login's environment. The service's own environment holds
  the control token.
- The request, with the job ID in it, leaves before the answer proves who
  answered. It carries no secret on a joined remote, which has no token.
- The three names catch a wrong or replaced machine. They do not authenticate
  the answer: they are not secret, and whoever knows them can send them. What
  ties the answer to the server is the Tailnet: within one tailnet the address
  belongs to one node, and WireGuard encrypts the way to it. A registration used
  while signed in to another tailnet has only the names.
- Going to SSH after a failed try has a price, for every new `sb` process:
  - A server without the route refuses at once: about 0.4 s.
  - A port that is blocked without a reply: 3 s. For a `job-output` that waits,
    it is the wait plus 3 s, at most 23 s.
  - A service that is too slow: the same seconds, and the server does the read
    twice, because its `sb` runs for up to 7 s after the client went to SSH.
  The 60 second pause holds in one process only, so a loop of single `sb` calls
  pays each time.

## Pointers

- Code: `sandbox/remote_runtime/job_read.py`, `sandbox/transports/remote_jobs.py:_read`,
  `mcp/wp-server/server.py:read_job`
- Tests: `tests/test_job_read_over_control.py`, `tests/test_tailnet_member_access.py`,
  `tests/test_tailscale_access_log.py`
- Related: `docs/decisions/0016-one-tailnet-ssh-connection-per-process.md`

## Decision Log

- 2026-12-24: Proposed. Measured from a Mac at a 200 ms ping, three runs each:
  `job-status` 3.15 to 3.48 s, now 1.47 to 1.59 s; `job-output` 3.10 to 3.26 s,
  now 1.48 to 1.50 s; `job-list` 3.41 to 4.24 s, now 1.54 to 1.67 s.
- 2026-12-24: After review. A damaged HTTP reply goes to SSH too. The client limit
  is 3 s and the server limit 10 s, both plus the wait (they were 10 s and a fixed
  45 s). The access log names the command. Added what the three names do not
  prove, and what a failed try costs.
- 2026-12-27: Protocol 40 preserves typed job metrics errors, including a retryable pending result before the first sample. Job list and one-shot status expose durations and fixed operation names without command arguments.
- 2026-12-29: File downloads consume artifact pages directly through the existing
  read transport and cap each request at 512 KiB. The wire command and response
  fields are unchanged.
- 2026-12-29. The dashboard Runs projection uses the authenticated route with
  its own fixed request and fallback. It does not start the job CLI.
