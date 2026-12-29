---
id: 0021
title: CI jobs named as safe run side by side, two at most
status: proposed
updated: 2026-12-29
paths:
  - sandbox/ci/lanes.py
  - sandbox/commands/ci.py
  - sandbox/project_registry/lifecycle.py
  - tests/test_ci_lanes.py
---

# 0021: CI jobs named as safe run side by side, two at most

## Scope & Non-Goals

Every `act` run on a host waited for one lock, `.ci-act`, whatever its project.
On a busy server a cell waited up to 30 minutes, and kept its WordPress instance
running meanwhile. This record covers the `act` run of one cell. Starting the
WordPress instances still goes one after another (`.instance-ports`).

## Hard Constraints

- No run may remove, rename or answer for another run's container, volume,
  network or port.
- No more load than the server's CI slice holds: 3 CPUs and 6 GB for all cells.
- A job that nobody named as safe keeps the legacy host lock and its `act` command.

## Decisions & Rejected Alternatives

- **Why the lock was there.** `act` names its containers, volumes and networks
  after the workflow and the job, and gives a job the host's network. Two runs of
  one job, even from two projects, take each other's containers and ports.
- **Chosen: a person names the jobs that are safe.** Two lists count, and either is
  enough. Without them every job keeps the lock:
  - the project's `sandbox.config.*`: `"ci": { "sideBySide": ["app", "admin"] }`, by
    job id;
  - the host's `$SANDBOX_HOME/sandbox.local.yml`: `ci.side_by_side`, by
    `project/workflow file/job id`, for projects that cannot carry the setting. The
    project is the name of the checkout's folder, without the `-workspace-<hash>` a
    remote adds. `*` works in the project part only.
- **What the name promises.** The job and the jobs it needs start no container, use no
  port of the host, call nothing on the host, and do not need `act`'s cache server.
  Sandbox does not check this.
- **Rejected: work it out from the workflow.** Two versions were built and reviewed. A
  list of forbidden words missed Docker behind `make`. A list of known commands, with
  scripts and test files followed, still missed a script name in a variable, test files
  a runner finds itself and settings files elsewhere. It also opened files of the
  checkout without a limit, for every job.
- **Chosen: two lanes.** A named cell takes the lane that is free. Every other cell
  takes the first lane, the lock that was there before, so an older Sandbox on the same
  host still waits for it and is waited for.
- **Chosen: some named jobs keep the lock**, and one line on stderr says why. Only the
  parsed workflow and the run itself are looked at:
  - it, or a job it needs, has `services` or `container`, or is a reusable workflow;
  - a setup action follows `setup-php`, which points later steps at the tool cache both
    lanes share;
  - a job entry in the workflow is not a mapping, or the workflow's name is over 40
    characters;
  - the run has a WordPress or Compose instance (any runtime but `none`), more than
    3 GB, or more cells in the same checkout;
  - the caller or `act`'s own settings on the host (`~/.actrc`,
    `$XDG_CONFIG_HOME/act/actrc`) choose a network. A lane would replace a network that
    may be there to confine the job.
- **Chosen: names and a network of its own.** Such a cell runs a copy of the
  workflow in which each job name starts with the lane's mark, with
  `--network=bridge`. The mark is `lane<number>-<hash of Sandbox's runtime folder>`.
- **Chosen: the mark is the same in every run.** `act` removes only leftovers with
  the name it is about to use, so a random token would keep what a killed run left
  forever. A cell that takes a lane also removes every `act-*` container and volume
  with that lane's mark: only the holder of the lane makes them, so their owner is
  gone. The mark stands before `act`'s 63-character cut, so a workflow name over 40
  characters keeps the lock.
- **Chosen: no `act` cache server for these cells.** It listens on the host, and a
  host firewall can drop calls from a container network. On xspeed-dev that left
  `actions/cache` and `setup-node` hanging until the cell timed out. Without the
  server they say so and go on; packages are downloaded again. A job that needs the
  cache must not be named.
- **Chosen: the second lane has its own action and tool cache.** `act` and the setup
  actions write there without a lock another process sees.
- **Chosen: every cell acquires a checkout lock before it takes a lane.** All
  cells bind the checkout into `act`. An unnamed cell can write the same files
  as a named cell in lane 2.
- **Chosen: a cell over 3 GB takes both lane locks.** It takes lane 1 before
  lane 2 so a larger cell cannot overlap a lane 2 job that could exceed the
  6 GB slice budget.
- **Rejected: more lanes.** Two cells of 3 GB fill the slice.
- **Rejected: services in a lane.** `act` lets a job reach them through host ports.

## Limits

- A wrong name brings back what the lock prevents: a job's containers or ports taken by
  another run.
- Older Sandbox versions do not take the checkout lock for unnamed cells, or
  both lane locks for larger cells. Deploy the same version to all callers of
  one controller to get these guarantees.
- A CI worker that unpacks each run into a folder with a random name cannot be named by
  the host's list.

## Pointers

- Code: `sandbox/ci/lanes.py`, `sandbox/commands/ci.py:_run_cell_with_act`
- Tests: `tests/test_ci_lanes.py`

## Decision Log

- 2026-12-24: Proposed. Measured on xspeed-dev, one run each: two real jobs
  (the Hub's `app` and `admin`) in two checkouts took 543 s one after another and
  351 s side by side; both passed both times.
- 2026-12-24: After the first review. The list of forbidden words became a list of known
  commands, and the random token became the lane's mark with a sweep.
- 2026-12-24: After the second review. The check was removed; jobs are named instead.
- 2026-12-29: All cells take the checkout lock, and larger cells take both lanes.
