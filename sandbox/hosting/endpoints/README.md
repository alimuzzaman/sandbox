# Hosted execution endpoints

This package separates explicit owner-local selection from registered remote
selection. `Selection` carries no caller-supplied uid, home or machine identity.
The local provider derives those facts from the owner process and revalidates
them before effects. It preserves the existing local-engine preflight policy.
The machine identity uses the authenticated control service's machine-id-v1
projection. It does not use the telemetry provider's hostname fallback.

The package is being implemented for feature 085. Internal hosted paths are
partially connected; public local lifecycle support is not available. Its
operation manifest declares the planned command set; a declaration is not
installed capability or runtime acceptance. Source transfer, shared authority,
durable jobs and command wiring remain tracked in the feature task list.

This revision does not wire the package into the CLI or MCP. `host status
--here` keeps its existing `host_here_unsupported` refusal, `host stack reap
--here` keeps its supported path, and no `--here` lifecycle, baseline action or
MCP tool is registered. The planned `host_local_unavailable` CLI refusal and
the owner-local stack/delivery wiring are listed in
`docs/plans/miu-baselines-and-owner-runtime.md`.

On the source branch, stack routines carry endpoint records through lifecycle
metadata and finite durable child argv; that wiring is not ported here. It is
not an enabled public local lifecycle.
An unanswered or malformed child submission retains `acceptance_unknown` and
the original request identity. Later up/down refuses while that admission or
the recorded job is unknown. Read-only inspection must establish the original
outcome before recovery; no new identity or automatic redispatch is authorized.
The branch does not yet provide an assembled local admission recovery path.

The owner dispatch dependency proposal (feature 085, kept on the
`feat/miu-site-backend` branch; `specs/` is frozen here) lists the source
interfaces and missing admission/broker prerequisites for the shared-server
secret feature. No accepted dispatch API exists yet.
Owner context proof does not authorize credential consumption or dispatch.
The shared secret admission loader is unavailable and is not imported by this
package's lifecycle command wiring. A pure disabled credential-selection
proposal cannot satisfy required-key preflight, generate credentials or
authorize execution. Local secret requirements remain enforced on internal
paths. Baseline templates continue to refuse `site_baseline_unsupported`.

Remote endpoint names retain existing remote-name syntax. Local endpoints never
appear in the remote registration map. Runtime revision uses the canonical
24-hex source digest from `sandbox.services.runtime_revision`.

`hosting.local` is an explicit owner-machine policy
(`sandbox/config/hosting_local.py`). It requires a version, front-door mode and
origin address. Absence refuses local hosting rather than selecting a front
door through the legacy remote default. Project templates cannot grant this
machine policy. The parser is not yet registered in
`sandbox/config/manifest.py`, so machine configuration cannot enable it.
