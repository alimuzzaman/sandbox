---
id: 0017
title: A job start builds its own workspace from its own pushed commit
status: proposed
updated: 2026-12-22
paths:
  - sandbox/workspaces/staged_source.py
  - sandbox/workspaces/checkout.py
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
  the workspace. It holds the lock of that workspace only. It works out both paths
  from the project and workspace names, and refuses a ref that does not name the
  commit.
- **Chosen: the archive holds regular files only,** which is all the client sends.
  Every name and size is checked before anything is written, and nothing is written
  or deleted below a symbolic link.
- **Chosen: the client checks what it sent, the server measures what it built.** The
  client cannot know the content digest before the tree exists. The server refuses an
  overlay whose fingerprint differs, and Git verifies the commit. The digest it measures
  goes back to the client and into the job, and acceptance measures the workspace again.
- **Chosen: commit and files are read once,** and `HEAD` must be the same before
  and after the files are read (three tries).
- **Chosen: the backup directory marks an unfinished publication.** An existing
  workspace is replaced entry by entry; `.NAME.backup-*` holds its old entries from
  before the first move until after the last. While it exists, `verify_content`
  refuses the workspace, so no job is accepted there. The next start in that
  workspace replaces every entry and then drops the backup. Nothing is ever rolled
  back after a kill, and no start writes in another workspace.
- **Chosen: only exit status 1 with a payload is a refusal.** Any other status, or a
  timeout, is an unknown outcome. The command is not sent again.
- **Chosen: a repository with a start in progress is not cleaned up.** `git_state`
  reports it as `unverifiable` while a start ref is younger than two hours. A repository
  that only ever got pushes has no commit checked out and stays `unverifiable`, so it
  is never removed.
- **Chosen: a failed publication undoes the moves it recorded,** in reverse, and deletes
  nothing. Everything that has to be read is read before the first move.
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
- **Rejected: swapping the whole directory** (`renameat2`, `RENAME_EXCHANGE`).
  Containers of a kept instance have the workspace or its top-level directories mounted
  by inode. After a swap they would show the old directory, which is then deleted.
- **Rejected: a journal of inodes to undo a killed publication.** Undoing it later
  could replace the source of a job accepted in between, and it lost the backup when the
  staging directory was gone.

## Invariants / Traps

- The start ref goes away only after the publication. A start refused with
  `workspace_busy` sends the command again and needs the ref.
- `_share_objects` reads packs last. A gc writes its pack before it removes the
  loose objects.
- `.NAME.staging-*` can always be deleted under the workspace's lock,
  `.NAME.backup-*` only when the workspace is whole or gone. A start deletes the waste
  of its own workspace and looks at up to five others.
- Known limit: a push does not take the reclaim guard, so the cleanup can remove an idle
  repository between its last look and the push. That start is refused before a job is
  accepted, and the next one pushes everything again.
- Known limit: what a container writes into a file of the new source while a failing
  publication is undone is lost with that source. A start replaces the workspace's
  source anyway, so such a write never outlived the next start.
- After a kill a workspace can hold old and new entries until its next start. Its old
  entries are in the backup directory.
- Ignored files that somebody put in the shared checkout, for example with
  `sb deploy --include vendor/`, no longer reach job workspaces.

## Pointers

- Code: `sandbox/workspaces/staged_source.py`, `sandbox/workspaces/checkout.py:_publish`,
  `sandbox/core/_remote.py:_deploy_exact_working_tree`
- Tests: `tests/test_staged_job_source.py`
- Docs: `docs/remote-job-runtime.md`

## Decision Log

- 2026-12-22: Proposed.
- 2026-12-22: After review, the journal and its undo are gone; the backup directory marks
  an unfinished publication. The archive, the ref and the paths are checked on the server,
  only exit status 1 is a refusal, and the cleanup knows about starts.
- 2026-12-22: After the second review, a failed publication undoes recorded moves only,
  and a directory can be replaced by a file. The cleanup changes for repositories that
  only get pushes were taken out again.
