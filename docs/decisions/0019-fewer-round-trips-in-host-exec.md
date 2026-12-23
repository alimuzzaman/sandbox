---
id: 0019
title: Which repeated reads sb host exec leaves out on a joined remote
status: proposed
updated: 2026-12-23
paths:
  - sandbox/application/server_cli_exec.py
  - sandbox/application/server_cli_registration.py
  - sandbox/application/server_cli_result_wait.py
  - sandbox/application/server_cli_capture.py
  - sandbox/application/server_cli_targets.py
  - sandbox/hosting/server_cli_exec_client.py
  - sandbox/hosting/server_target_selection.py
  - tests/test_host_server_cli_exec_client.py
  - tests/test_server_cli_exec_result.py
  - tests/test_server_cli_no_source_exec.py
  - tests/test_server_cli_target_observation.py
---

# 0019: Which repeated reads sb host exec leaves out on a joined remote

## Scope & Non-Goals

`sb host exec -- true` took about 25 s at a 200 ms ping for a command that runs
0.2 s. The time went into reads that were repeated or waited for each other.
This record says which ones are gone and what still protects the command. It
adds no authority, daemon, cache or setting, and does not change locks or leases.

## Hard Constraints

- A command never runs in the wrong container, beside an apply, or twice.
- Older servers and clients keep working, so no command, flag or reply key is
  new and the control protocol stays the same.

## Decisions & Rejected Alternatives

- **Chosen: authenticate the identity once per command**, before the target is
  accepted. The server compares identity, marker and revision with its own before
  it accepts, and a result needs a job row with the receipt's whole provenance.
- **Chosen: that identity counts for one registration only.** The command keeps
  the remote's record it started with. If the alias names another endpoint, pin
  or marker later, the observation and the submission refuse before any stdin
  leaves, and a result read authenticates again. The server's own check comes
  too late for this: by then the bytes have been sent.
- **Chosen: start the capability read and the target inspection beside the
  identity read.** Both change nothing. Their answers are used only after the
  identity is proven, and must name it. A remote that is not joined over the
  Tailnet is sent nothing.
- **Chosen: let the server hold `job-output` until the result is printed.** The
  job prints it last. `job-status` is read after it and still decides. The held
  read, and the manifest read beside the status, may each use at most half of
  the time left, so the status and an ordinary read always follow.
- **Chosen: read the container evidence over the owner's Docker socket**, as the
  inspection already did. Without a usable socket the Docker CLI is used.
- **Chosen: `docker exec` gets the whole container ID.** Docker takes a container
  whose name equals a short ID before the container with that ID. The snapshot
  and the selector keep short IDs, because an older side computes them so.
- **Rejected: one new server command that does it all.** It needs a protocol
  bump, which shuts out servers that are not migrated.
- **Rejected: fewer evidence reads in the job.** Each one guards a moment at
  which an apply could have changed the target. They are cheaper now, not fewer.

## Invariants / Traps

- A complete printed result is not proof that the job ended. Never return it
  without the status.
- The manifest read beside the status may come too early. That failure means
  "ask again", never "no result".
- One read can run longer than its timeout: after a lost connection it looks the
  path up and tries once more. Limit the wait, not only the timeout.
- `job-output` may be sent again after a lost connection; `job-start` may not.

## Pointers

- Code: `sandbox/application/server_cli_result_wait.py`
- Tests: the files in `paths:`
- Docs: `docs/remote-server-cli.md`

## Decision Log

- 2026-12-23: Proposed.
- 2026-12-23: After review: one registration per command, a limit on the held
  read, and whole container IDs for `docker exec`.
