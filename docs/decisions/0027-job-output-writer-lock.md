---
id: 0027
title: One locked writer per job output directory
status: proposed
updated: 2026-12-29
paths:
  - sandbox/jobs/output.py
  - tests/test_job_output_linear.py
  - tests/test_job_output.py
---

# 0027: One locked writer per job output directory

## Scope & Non-Goals

Covers how the durable job output writer keeps its counts, offsets and hashes
between appends, and the lock that makes that safe. It does not change the
files on disk, the cursor format or the control protocol, and it does not
cover readers, which take no lock.

## Hard Constraints

- Job directories written before this change must read identically. Old and
  new code were compared on 24 generated logs, including the single-file
  layout: files, registry rows and 44,982 query results matched.
- Only the supervisor appends output. The registry's atomic transition to
  `running` admits one supervisor per job.
- Storing output must cost the same per chunk however many chunks came
  before. Re-reading the index on every append made a 4 MiB log in 4,096
  chunks parse 16.8 million index entries.

## Decisions & Rejected Alternatives

- **Chosen:** the writer holds its sequence, segment sizes and running hashes
  in memory, and append, finish and seal each take an exclusive `flock` on the
  output directory itself. Under the lock the writer compares inode, size and
  mtime of the index and the last segment, and checks whether a next segment
  exists; any difference reloads the state from disk. A failed file append
  drops the in-memory state, so the next operation reloads it; a failed
  registry write does not. `complete()` always recomputes counts and hashes
  from the files.
- **Rejected:** trusting the single-supervisor rule alone. A second writer
  object in the same or another process would reuse a sequence number and a
  paging reader could skip an event.
- **Rejected:** a separate lock file. It would add a file to every job
  directory and survive a crashed writer; a lock on the directory adds nothing
  and the kernel drops it when the holder dies.
- **Rejected:** a stat of every segment on each append to notice a truncated
  earlier segment. It brings back the quadratic cost. Earlier segments are
  treated as immutable.

## Invariants / Traps

- The lock covers the file writes and the registry write of one append
  together. Do not move the registry write outside it.
- Earlier segments are immutable while a writer runs. A manual `truncate`, an
  in-place restore or log rotation under a live writer is corruption from
  outside. Nothing rewrites the event index, so a reader can get different
  bytes at an already published offset; reopening or sealing reloads the
  writer's counts but does not repair those offsets.
- Readers never take the lock. Do not add one: `job-output` must not change
  the retained output files and must not block a writer. It may still create
  an absent `output/` directory.
- A page lists a stream's segment files once. Paging through a whole log
  still costs pages times segments; this is known and not yet addressed.
- The scaling test counts parsed index entries and segment operations, never
  wall-clock time: `test_segment_visits_scale_with_retained_output`. The
  writer test,
  `test_interleaved_writers_and_rollover_failure_preserve_cursor_bytes`, still
  uses a half-second wait to show the competing writer has not committed.

## Pointers

- Code: `sandbox/jobs/output.py:_writer_lock`, `sandbox/jobs/output.py:_load_state`
- Admission: `sandbox/jobs/supervisor.py` (writer created after the move to `running`)
- Tests: `tests/test_job_output_linear.py`, `tests/test_job_output.py`, `tests/test_job_output_cursor.py`

## Decision Log

- 2026-12-29: Proposed. In-memory writer state under a directory lock, after
  an independent review found sequence and stale-cache races in the first
  version.
