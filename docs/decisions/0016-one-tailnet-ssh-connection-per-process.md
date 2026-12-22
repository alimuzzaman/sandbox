---
id: 0016
title: One private Tailnet SSH connection per sb process
status: proposed
updated: 2026-12-22
paths:
  - sandbox/core/_ssh_connection.py
  - sandbox/core/_remote.py
  - tests/test_ssh_private_connection.py
  - tests/test_ssh_control_path_budget.py
---

# 0016: One private Tailnet SSH connection per sb process

## Scope & Non-Goals

A joined remote is reached through Tailscale SSH, which decides who may log in
when a connection opens. Since `ba72f2549` every command opened its own
connection, so a login from before a Tailnet switch was never used again. At a
200 ms ping a connection costs about 1.6 s. One `sb job-start --remote --wait`
made 12 of them and took 35 s.

This decision moves the promise from one command to one `sb` process: a login is
never used by another process, and never for new commands after two minutes.

It does not change ordinary (not joined) remotes, which share a `cm-%C` master,
or the upload-owned masters of `sandbox/transports/chunk_connections.py`.

## Hard Constraints

- Every hardening option of a joined remote stays on every command.
- A command that may have started is never sent again.
- A connection that cannot be set up must leave the command as it was before:
  one connection of its own.

## Decisions & Rejected Alternatives

- **Chosen: the first command opens the master** (`ControlMaster=auto`,
  `ControlPersist=40`). It costs no extra connection, and login errors, policy
  prompts and timeouts reach the caller as before.
- **Chosen: the socket is in a new 0700 directory with a random name** under
  `RUNTIME_DIR/s`. The name is only in the memory of the process. A forked child
  forgets it.
- **Chosen: ask before sending.** `ssh -O check` must get a reply from the master within
  2 seconds (it takes 5 to 10 ms). An accepted socket is not enough: the kernel accepts
  for a master that hangs. Without a reply the command opens a new connection and the
  old one gets no more commands. Its socket stays until the last command that was given
  it has ended. With a reply, the command is sent with `ProxyCommand=false`, so `ssh`
  cannot open a second connection by itself when the master fails while it takes the
  command. That command then fails with 255, like any lost connection.
- **Chosen: 120 s age limit**, on the monotonic and the wall clock, because the
  monotonic clock of macOS stops during sleep. Commands that run on an old
  connection finish there.
- **Chosen: at most 8 commands at once**, below the 10 sessions sshd allows by
  default. Further ones connect alone.
- **Chosen: SCP uses an open connection but never opens the shared one.** `scp`
  puts `ControlMaster=no` before its options, so it cannot.
- **Rejected: a shared `cm-%C` master with a short `ControlPersist`.** Another
  invocation would find it, also after a Tailnet switch.
- **Rejected: `ssh -O stop` for a master that is too old.** It is closed when
  idle, or ends by itself.

## Invariants / Traps

- `ssh_command_args`, `scp_command_args` and `git_ssh_command` stay pure and
  default to a connection of their own. Only `_ssh_session` passes `control`.
- Long streams (`ssh_stream`) and `multiplex=False` callers do not use it.
- `REUSE_IDLE_SECONDS` must stay below `IDLE_SECONDS`, or a connection can end
  between the check and the command.
- After `kill -9` the master ends when idle for `IDLE_SECONDS`. Its empty
  directory is removed by a later process after an hour.
- `ControlPersist` puts the master in its own process group, so a runner that
  kills the group of a timed-out command does not end the others.

- Known limit: the age is checked just before the command is sent. If the process
  is suspended between the two, for example by sleep, that one command still goes
  to the old connection. The next one connects again.

## Pointers

- Code: `sandbox/core/_ssh_connection.py`, `sandbox/core/_remote.py:_ssh_session`
- Tests: `tests/test_ssh_private_connection.py`
- Docs: `docs/remote-transport-status.md`

## Decision Log

- 2026-12-22: Proposed.
- 2026-12-22: After review, the master itself must reply (`ssh -O check`), SCP only uses
  an open connection, and the suspend limit is written down.
- 2026-12-22: After the second review, a master that did not reply keeps its socket
  until the commands that already have it end.
