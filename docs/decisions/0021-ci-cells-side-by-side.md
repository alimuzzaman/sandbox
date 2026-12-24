---
id: 0021
title: CI cells that share nothing run side by side, two at most
status: proposed
updated: 2026-12-24
paths:
  - sandbox/ci/lane_rules.py
  - sandbox/ci/lanes.py
  - sandbox/commands/ci.py
  - sandbox/project_registry/lifecycle.py
  - tests/test_ci_lanes.py
---

# 0021: CI cells that share nothing run side by side, two at most

## Scope & Non-Goals

Every `act` run on a host waited for one lock, `.ci-act`, whatever its project.
On a busy server a cell waited up to 30 minutes, and kept its WordPress instance
running meanwhile. This record covers the `act` run of one cell. Starting the
WordPress instances still goes one after another (`.instance-ports`).

## Hard Constraints

- No run may remove, rename or answer for another run's container, volume,
  network or port.
- No more load than the server's CI slice holds: 3 CPUs and 6 GB for all cells.
- A cell that is not proven safe runs exactly as before.

## Decisions & Rejected Alternatives

- **Why the lock was there.** `act` names its containers, volumes and networks
  after the workflow and the job, and gives a job the host's network. Two runs of
  one job, even from two projects, take each other's containers and ports.
- **Chosen: two lanes.** A cell that shares nothing takes the lane that is free.
  Every other cell takes the first lane, the lock that was there before, so an
  older Sandbox on the same host still waits for it and is waited for.
- **Chosen: names and a network of its own.** Such a cell runs a copy of the
  workflow in which each job name starts with the lane's mark, with
  `--network=bridge`. The mark is `lane<number>-<hash of Sandbox's runtime folder>`.
- **Chosen: the mark is the same in every run.** `act` removes only leftovers with
  the name it is about to use, so a random token would keep what a killed run left
  forever. A cell that takes a lane also removes every `act-*` container and volume
  with that lane's mark: only the holder of the lane makes them, so their owner is
  gone. The mark stands before `act`'s 63-character cut, so a workflow name over 40
  characters keeps the lock.
- **Chosen: an allow-list, not a list of forbidden words.** `lane_rules.py` reads the
  job and the jobs it needs. Each action and each command of each `run` step must be
  one it knows. It follows npm, pnpm and yarn scripts with their `pre` and `post`
  scripts, shell scripts, and Node files with their imports. Anything else keeps the
  lock: `make`, `just`, `task`, `sail`, `ddev`, `kind`, `sudo`, a local address,
  workspace runs, Playwright tests, services, container options, `${{ }}` outside double
  quotes, shell syntax it does not read, and a file it cannot find.
- **Chosen: test runners are known, and their files are searched.** A runner's
  settings, the files these name and the test files must not name the container
  engine or the WordPress site (`WP_BASE_URL`, `docker.sock` and the like).
- **Chosen: a setup action after `setup-php` keeps the lock.** `setup-php` points the
  steps after it at the tool cache that both lanes share.
- **Chosen: a project can opt out.** `"ci": { "sideBySide": false }` in its
  `sandbox.config.*` gives all its cells the lock. There is no switch the other way:
  a project cannot declare a refused job safe.
- **Chosen: no `act` cache server for these cells.** It listens on the host, and a
  host firewall can drop calls from a container network. On xspeed-dev that left
  `actions/cache` and `setup-node` hanging until the cell timed out. Without the
  server they say so and go on; packages are downloaded again. An
  `actions/cache/restore` or `/save` step may need the server, so its job is refused.
- **Chosen: the second lane has its own action and tool cache.** `act` and the setup
  actions write there without a lock another process sees.
- **Chosen: cells of one checkout never run together.** They write the same files.
- **Rejected: more lanes.** Two cells of 3 GB fill the slice.
- **Rejected: services in a lane.** `act` lets a job reach them through host ports.

## Limits

- The check guards against accidents. It is not a security boundary: a job that wants
  to hide what it does can.
- It does not see what installed packages do: their install scripts, Composer plugins,
  and tools a test runner, bundler or linter loads.
- It does not see test code that reaches the host without naming it, for example
  through a helper outside the test folders or a name put together at run time. A
  project with such tests opts out.
- Many real jobs keep the lock. Of 12 in three projects, 4 get a lane (the Hub's `app`
  and `admin`, xSpeed's `php` and `js`).
- A cell with more than 3 GB takes both lanes.

## Pointers

- Code: `sandbox/ci/lane_rules.py`, `sandbox/ci/lanes.py`,
  `sandbox/commands/ci.py:_run_cell_with_act`
- Tests: `tests/test_ci_lanes.py`

## Decision Log

- 2026-12-24: Proposed. Measured on xspeed-dev, one run each: two real jobs
  (the Hub's `app` and `admin`) in two checkouts took 543 s one after another and
  351 s side by side; both passed both times.
- 2026-12-24: After review. The list of forbidden words became an allow-list, the
  random token became the lane's mark with a sweep, and the opt-out was added.
