---
id: 0017
title: A job start builds its own workspace from its own pushed commit
status: proposed
updated: 2026-12-22
paths:
  - sandbox/workspaces/staged_source.py
  - sandbox/workspaces/publication.py
  - sandbox/transports/job_deploy.py
  - tests/test_staged_job_source.py
---

# 0017: A job start builds its own workspace from its own pushed commit

## Scope & Non-Goals

A remote job start pushed its commit and copied its uncommitted files into the
project's one shared checkout, `deploy-src/<project>`, then copied that checkout
to the job's workspace. A lock held during the first copy refused a second start
of the project, and between the two copies another start could replace the source.

This decision covers `submit`: `job-start`, `exec`, `test` and the other single
jobs on a joined remote. Matrices, `sync`, server CLI jobs (`sb host`) and
`sb deploy` still use the shared checkout and its lock.

## Hard Constraints

- A job never runs on the source of another start.
- A lost reply is not a refusal, and never leads to a second push or job.
- Compose may have the workspace or one of its top-level directories mounted, so
  these keep their inodes.
- An old client works with a new server, and a new client with an old server.
- The deploy repository must not grow without end.

## Decisions & Rejected Alternatives

- **Chosen: a ref per start.** The commit is pushed to
  `refs/sandbox/start/<time>-<random>`. The project's branch and working tree
  are not touched.
- **Chosen: one server command.** `python3 -m sandbox.workspaces.staged_source`
  gets the commit, the archive of the uncommitted files, the deleted names and
  their fingerprint. It builds a private directory, measures it and publishes it to
  the workspace. It holds the lock of that workspace only.
- **Chosen: the client checks what it sent, the server measures what it built.** The
  client cannot know the content digest before the tree exists. The server refuses an
  overlay whose fingerprint differs, and Git verifies the commit. The digest it measures
  goes back to the client and into the job, and acceptance measures the workspace again.
- **Chosen: commit and files are read once,** and `HEAD` must be the same before
  and after the files are read (three tries).
- **Chosen: a journal of inodes for the publication.** An existing workspace is
  replaced entry by entry. The journal names the new entries, so the next start can
  undo a killed publication from any point, also when that undo is killed.
- **Chosen: bounded refs.** A finished start turns its ref into
  `refs/sandbox/base/<time>-<commit>`, so that the next push only sends what
  changed. The newest 20 commits stay. A start ref older than two hours was left by a
  killed start and is removed by the next one. Git's own automatic gc deletes the
  objects two weeks after nothing points to them.
- **Chosen: its own capability key.** The server names `job.staged-source.v1` under
  `staged_source_capabilities`, because older clients refuse a server whose
  `capabilities` list has a name they do not know.
- **Chosen: a changed command needs a new contract name.** The protocol is 38,
  but `job.exec` still accepts 37: an old server never gets the command. The
  shape guard lists the module as a negotiated producer, and a test pins its
  shape to the contract name.
- **Rejected: waiting for the shared lock and starting again after it.** Both
  starts still publish to one checkout, so each reply has to be checked for whose
  source it describes. Two reviews found further ways to mix them up.
- **Rejected: `git worktree add` per job.** Worktrees share one administrative
  directory, which `git gc` and a killed start can leave inconsistent.
- **Rejected: renaming the whole workspace.** Mounted directories would point to the
  old inode.

## Invariants / Traps

- The start ref goes away only after the publication. A start refused with
  `workspace_busy` sends the command again and needs the ref.
- `_share_objects` reads packs last. A gc writes its pack before it removes the
  loose objects.
- `discard_staging` keeps a staging directory while its journal exists.
- Between a kill and the next start in the project's directory a workspace can hold
  old and new entries. No job starts on it, because acceptance measures the content.
  The next start repairs its own workspace and up to five others.
- Ignored files that somebody put in the shared checkout, for example with
  `sb deploy --include vendor/`, no longer reach job workspaces.
- Known limit: the host cleanup does not count a push as use of a deploy
  repository. A checkout that only gets pushes can be removed as idle; the next start
  then pushes the whole history again.

## Pointers

- Code: `sandbox/workspaces/staged_source.py`, `sandbox/workspaces/publication.py`,
  `sandbox/core/_remote.py:_deploy_exact_working_tree`
- Tests: `tests/test_staged_job_source.py`
- Docs: `docs/remote-job-runtime.md`

## Decision Log

- 2026-12-22: Proposed.
