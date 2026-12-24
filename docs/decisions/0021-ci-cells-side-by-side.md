---
id: 0021
title: CI cells that share nothing run side by side, two at most
status: proposed
updated: 2026-12-24
paths:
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
  workflow in which each job name ends in a random token, with `--network=bridge`.
- **Chosen: every doubt says no.** `shares_nothing` refuses a job with services,
  container options or volumes, a reusable workflow, an action that is not on the
  list, a network of the caller's choice, more than 3 GB of memory, or text that
  reaches the host's Docker or the cell's WordPress site. It reads the job, the jobs
  it needs, the scripts and files they name and the package scripts they run.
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

- A test file that only a test runner finds is not read. If it starts containers
  through the Docker socket, it does so beside the other lane's cell.
- A cell with more than 3 GB takes both lanes.

## Pointers

- Code: `sandbox/ci/lanes.py`, `sandbox/commands/ci.py:_run_cell_with_act`
- Tests: `tests/test_ci_lanes.py`

## Decision Log

- 2026-12-24: Proposed. Measured on xspeed-dev, one run each: two real jobs
  (the Hub's `app` and `admin`) in two checkouts took 543 s one after another and
  351 s side by side; both passed both times.
