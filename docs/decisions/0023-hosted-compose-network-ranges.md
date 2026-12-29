---
id: 0023
title: Bind hosted Compose networks to host-assigned development ranges
status: proposed
updated: 2026-12-29
paths:
  - sandbox/commands/hosting.py
  - sandbox/hosting/blue_green.py
  - sandbox/hosting/blue_green_render.py
  - sandbox/hosting/destroy.py
  - sandbox/hosting/network_ranges.py
  - sandbox/remote_network/override.py
  - sandbox/remote_network/program.py
  - sandbox/remote_network/runtime.py
  - sandbox/resources/network_capacity.py
  - tests/test_blue_green.py
  - tests/test_hosting_network_ranges.py
---

# 0023 Bind hosted Compose networks to host-assigned development ranges

Hosted Compose uses the existing host-local development range store. The
allocator keys grants by the hosted Compose owner and Docker network name.
The separate blue-green owner lets the side network release its grant after
side cleanup.

The target lease serializes a target's apply and teardown. The range store
lock protects allocation across targets. Apply resolves the effective Compose
model with the candidate override on stdin and an owner-only temporary
environment file. It removes the temporary file before taking the store lock
and inspecting Docker ownership and IPAM. Receipt-bound local image
verification uses its own owner-only temporary environment and override files
and removes them when the probe exits, including on an edge-only apply. Apply
publishes the runtime environment and override only after every requested
allocation is proven. Blue-green eligibility uses candidate files in an
owner-only temporary directory. A new side obtains its subnet before either
runtime file is replaced. An eligible side already serving after a failed apply
keeps its network and remains the rollback target.

The host resolves and renders the side Compose file locally. Only eligibility
and service names cross the process output channel. Before start, the host
resolves the published inputs again so any retained file references use the
stable runtime paths. It checks the admitted service split and publishes the
side model at mode `0600`. An unverified publication receipt stops the apply
and retains the original owner completion fence when using the local runner.

An existing correctly owned network without a grant
keeps its current addressing. External networks and project-declared IPAM
keep their configuration.

Reapply uses the same grant. A different owner, drifted subnet, incomplete
inventory, or Docker creation collision stops apply. Existing allocations
remain recorded on refusal, including when the reserved network does not exist
yet. This makes the same retry identity safe after a lost completion reply.
Legacy and unmanaged networks count as occupied addresses when choosing a
subnet. Docker operators who create networks outside Sandbox can still race
the preflight. Docker's overlap refusal stops the apply when that happens.

Hosted destroy, stack down, and expiry reap share the guarded teardown command.
It releases grants after a fresh successful Docker inventory proves the owned
networks are gone. Workspace and instance releases leave hosted grants to this
teardown path. Allocation identifiers for long Compose project names use a
stable digest, with existing identifiers preserved. Teardown uses the full
Compose project name for Docker ownership checks. The range program remains
sent with the calling command and uses the existing range-state schema.

## Decision Log

- 2026-12-29 Next-revision hosted applies use the existing development range
  allocator, with a separate hosted ownership and teardown lifecycle.
