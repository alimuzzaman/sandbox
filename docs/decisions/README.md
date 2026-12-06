# Decision records

Spec Kit is retired. A significant architectural, protocol, lock or scheduler
change records its reasoning here, in one file per decision:
`docs/decisions/NNNN-<topic>.md`.

- `NNNN` is the next free four-digit number (`0001`, `0002`, ...). Numbers are
  never reused.
- `<topic>` is a short kebab-case name, for example `0001-per-target-delivery-state`.
- `paths:` lists the files and globs the decision governs. Before you change a
  file, check whether a record's `paths:` matches it, and read that record
  first.
- Update the record in the same change as the code it governs. Add a line to
  its Decision Log for each change; do not rewrite history.
- A new or changed record needs an independent read-only review before merge.

Routine fixes do not need a record: they ship with focused tests and the
repository gates. Multi-phase work plans live in `docs/plans/`. `specs/` is a
frozen historical and contract archive; do not edit it.

## Status values

| Status | Meaning |
|---|---|
| `proposed` | Under review; the code may not follow it yet. |
| `accepted` | In force. Code under `paths:` must keep its invariants. |
| `superseded` | Replaced; `superseded_by` names the newer record. |
| `retired` | No longer applies; the governed code is gone. |

## Template

Copy this into `docs/decisions/NNNN-<topic>.md`:

```markdown
---
id: NNNN
title: <one-line decision>
status: proposed
updated: YYYY-MM-DD
paths:
  - sandbox/<module>/**
  - tests/test_<module>.py
# superseded_by: NNNN   (only when status is superseded)
---

# NNNN: <one-line decision>

## Scope & Non-Goals

What this decision covers, and what it deliberately leaves out.

## Hard Constraints

Facts that bound the design: compatibility with old clients or remotes,
protocol versions, locks, data that must survive, security boundaries.

## Decisions & Rejected Alternatives

- **Chosen:** <approach>, because <reason>.
- **Rejected:** <alternative>, because <reason>.

## Invariants / Traps

Rules a later change must not break, and the tests that enforce them.
Name any trap that looks like a safe simplification but is not.

## Pointers

- Code: `path/to/file.py:function`
- Tests: `tests/test_x.py`
- Related: `docs/plans/...`, `specs/<n>/...` (read-only archive)

## Decision Log

- YYYY-MM-DD: Proposed. <one line>
```
