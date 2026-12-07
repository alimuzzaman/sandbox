# Miu baselines and generic owner runtime

Status: source ported, execution disabled. Date: 2026-12-07.

## What this port contains

File-ported from `feat/miu-site-backend` commits `e46777bf0..5b95370d4` plus the
uncommitted owner-runtime work in that worktree (no merge of that history):

- `sandbox/hosting/baselines/` (feature 085 baseline engine, gate, worker,
  login state, release, storage, ingress and listener source).
- `sandbox/hosting/endpoints/` (owner-local and registered-remote endpoint
  selection, authority, transport, source publication).
- `sandbox/hosting/owner_{authority,targets,peers,job_admission,writer,plans,claims,apply}.py`
  and `sandbox/hosting/canonical_held_writer.py`.
- `sandbox/config/hosting_local.py`, `sandbox/services/host_identity.py`,
  `sandbox/jobs/owner_evidence.py`.
- Additive library changes: endpoint-keyed rows in `stack_registry`, a host
  `target_binding` incarnation and `peek_owned` in the lifetime store,
  `retire`/`check` in the target lease program, endpoint transports in the
  coordination and lifetime clients, owner-local front-door mode, and
  `validate_request_id` in job models.
- `site_baseline` manifest parsing in `sandbox/core/_hosting.py`, with
  `require_site_baseline_runtime` refusals on every legacy writer path
  (writer lock, effect lease, apply, the manifest-dispatched host actions,
  `host exec` and `host stack up`).

## Deliberately not ported

- CLI and MCP surface: `host snapshot|reset|baseline-status`, the
  `hosting_baselines` MCP group, `--here` owner-local lifecycle and the
  `host_local_unavailable` refusal (`sandbox/cli.py`,
  `sandbox/commands/{hosting,host_stack,host_baseline}.py`, `mcp/wp-server`).
  The matching tests are skipped with a pointer to this file.
- Owner-local delivery (`sandbox/delivery/*` schema 2 target, the recovery
  `delivery_target` check).
- Registration of `hosting.local` in `sandbox/config/manifest.py`.
- The `stack down` change that refuses when `destroy.execute` does not report
  `destroyed`. It changes existing teardown behaviour and needs its own review.
- `specs/085-*`: `specs/` is frozen; the contracts stay on the source branch.

## Deviations from the source branch

- The private deadline and argv-digest projection moved from
  `sandbox/jobs/registry.py` to `sandbox/jobs/owner_evidence.py`. The registry
  module is protocol-fingerprinted, and protocol 31 must not change. The new
  reader takes a second bounded snapshot bound to the first by `request_digest`.
- The lifetime store drops host-owned keys (`target_binding`,
  `baseline_binding`, `owner_operation`) from a client claim instead of
  refusing it. Existing restore and replacement flows echo records the store
  returned; a client value is still never adopted.

## Integration seams

- Stack 2 (`sandbox/hosting/shared_credentials`): `owner_plans.py` imports the
  resolver in a guarded block. Without the package, placeholder types cannot
  be constructed and every plan read refuses. `owner_claims.py` and the lazy
  imports in `owner_writer.py` need the package as written.
  `tests/test_host_owner_preparation.py` and
  `tests/test_host_credential_writer_joint.py` skip until it lands.
- Stack 1 (`sandbox/installation`): `owner_authority.py` and
  `baselines/factory.py` import `binding` and `extensions` lazily; without them
  composition refuses.

## Before public execution

Public execution stays off until each item below is proven on a real host:

1. Immutable worker release and its verifier capability
   (`hosted_owner_writer_v1`).
2. Supervisor-held AF_UNIX listeners with kernel peer authentication.
3. Ingress request drain before any reset.
4. Writer fences across every legacy writer, including deletion and heal.
5. Engine cessation evidence after exec start.
6. Then: wire the CLI/MCP adapters, register `hosting.local`, port the
   owner-local delivery target, and remove the skips listed above.
