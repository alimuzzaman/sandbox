---
id: 0016
title: Recover host capacity separately from stopped-work proof
status: proposed
updated: 2026-12-17
paths:
  - sandbox/jobs/capacity_recovery.py
  - sandbox/jobs/registry.py
  - sandbox/jobs/slot_handover.py
  - sandbox/application/job_service.py
---

# 0016: Recover host capacity separately from stopped-work proof

On xspeed-dev a server exec's supervisor failed twice to list processes
because `ps` exceeded its deadline. The original handles disappeared, but
the stop-uncertainty event correctly prevented a terminal transition and
left an admission slot counted three days later.

Linux supervisors read process group state directly from procfs.
The reconciler can also retire the slot of an original server exec whose
supervisor was lost during cancellation. It requires the same Linux boot,
two complete cgroup v2 and process-table scans, no recorded supervisor,
child, or observed descendant PID, and no process in the original group,
session, or Sandbox job scope. An unavailable or incomplete observation
keeps the slot held.

The repository rechecks the retained cancellation, process identity,
stop-uncertainty event, and absence of registered child jobs in the same
transaction as slot retirement and the audit event. The scheduler honors
the event when adopting old leases. An older release may count the slot
again after rollback, giving less capacity until the fixed release returns.

The slot is process capacity. A container daemon or native service may
still have work outside a job scope. The job keeps its cancellation record,
workspace lease and any target lease. An elapsed deadline or expired lease
alone never authorizes release. The normal concurrency limit stays the same.

## Decision Log

- 2026-12-17 Proposed with the xspeed-dev queue repair.
