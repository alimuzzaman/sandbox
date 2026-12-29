---
id: 0018
title: "`sb run` runs the current files in throwaway containers, outside the job registry"
status: proposed
updated: 2026-12-29
paths:
  - sandbox/quick_run/
  - sandbox/commands/run.py
  - tests/test_quick_run.py
---

# 0018: `sb run` runs the current files outside the job registry

## Scope & Non-Goals

Agents tested a change by hand: commit, copy over SSH, `nohup`, `docker run`,
`sleep`, read the log. `sb run` does it in one call that ends with the result.
It does not run a site, a database, or a command on the host.

## Hard Constraints

- Never more than two heavy runs on a host, counting those started by hand
  with `~/bin/testq`.
- A joined remote allows no shared SSH connection between processes
  ([0016](0016-one-tailnet-ssh-connection-per-process.md)), and connecting takes
  1.5 to 3 seconds.
- Runs of one folder at the same time never see each other's files.
- A lost connection never ends or repeats a run.
- Nobody's run is stopped from another folder.

## Decisions & Rejected Alternatives

- **Chosen: not a durable job.** A job needs a commit, a workspace, the installed
  service and its protocol version. A quick run is worth nothing after a few
  days. It keeps its state in one file per run.
- **Chosen: one SSH connection carries everything.** `runner.py` is sent with each
  call, so there is nothing to install or to keep compatible. The same connection
  carries the file list, the changed files, the events, the logs and the results.
- **Rejected: rsync.** It needs its own connection, and macOS ships a version
  without exact deletions for a file list. Comparing size, times, inode and mode of
  each file, as Git does, and sending the changed ones is little code.
- **Chosen: an overlay per step.** Hard links of the sent files are the read-only
  layer, the installed packages are another, and each step writes to its own. Docker
  mounts it, so the runner needs no root. A copy per step took longer and more disk;
  hard links alone would let a test change the shared copy.
- **Chosen: a supervisor process per run**, in its own session. It holds the queue
  slot, starts the containers and writes the state. Observers read the state and refresh the displayed slot holders from the queue log.
- **Chosen: a submission record per run ID.** A directory created exclusively
  reserves the ID through retention. The supervisor publishes acceptance before
  entering the queue. The client can reconnect by ID as soon as the final upload
  frame may have reached the runner. A closed or damaged upload cannot reach
  the queue. The runner verifies the gzip trailer and checks that each requested
  file was accounted for before handing off to the supervisor.
- **Chosen: per-step user identity from the image.** A Docker container that
  never starts supplies the image's passwd file. When the server UID is absent,
  the runner binds an amended copy read-only. The numeric UID, GID and capability
  restrictions remain in force for both steps and installers.
- **Chosen: refuse a command that looks like it holds a secret**, as `job-start`
  does. `.env*` files are never sent.

## Invariants / Traps

- A sent file is replaced, never written in place. Writing in place would change
  the files of a run that is using them.
- The supervisor takes the locks with `flock`, like `testq`, and closes nothing
  early: the slot is free only when Docker says that its containers are gone and
  the clean-up container has ended. A full disk changes nothing in that order.
- A run whose process was killed keeps its record until its containers are gone.
- Only the oldest live waiter looks for a slot every 10 seconds, as `testq` does.
  Racing for the polling lock let newer jobs overtake older ones. Polling faster would
  take the slot from people who wait with `testq`.
- A run holds a shared lock on the packages of its folders to its end. Clean-up
  removes packages only with the exclusive one.
- The exit code is 0 only when every step has a recorded 0.
- The runner checks `--get` and `--install` paths itself, and follows no link when
  it copies on the host. A step can leave links to any path of the server.
- A container's overlay folder may belong to root. It is removed with a container,
  not with `rm`.
- Clean-up touches only folders below `~/.sandbox-run` that hold its marker file.
- `--stop` needs the key of the folder that started the run. It guards against
  mistakes, not against someone with the same account on the server.

## Pointers

- Code: `sandbox/quick_run/runner.py` (server), `client.py`, `source.py`,
  `report.py`, `sandbox/commands/run.py`
- Tests: `tests/test_quick_run.py`
- Guide: [quick-run.md](../quick-run.md)

## Measured

xspeed-dev, 2026-12-23, load 8 to 12, 897 files, one file changed, a free slot:
4.1 to 4.6 seconds from Enter to the first line of the command. About 2 seconds of
that is the SSH handshake, which 0016 does not let runs share.

## Decision Log

- 2026-12-23: Proposed. Needs an independent review before merge.
- 2026-12-23: Reviewed. Fixed paths and links that left the sent folders, the order
  of clean-up, exit codes, the queue step and the limits of waiting.
- 2026-12-23: Logs stay on the server as printed, in a folder only their owner can
  open. Files Git tracks are sent whatever their name, except `.env*`.
- 2026-12-27: An explicit install checks for the lock file in the sent tree before running a step. Existing dependency folders remain usable.
- 2026-12-27: The oldest live waiter polls the shared slots. A run leaves the waiting order when it holds a slot. Observers refresh the queue log as holders change.
