---
id: 0024
title: Hosted Compose reads Infisical items through exact use profiles
status: proposed
updated: 2026-12-30
paths:
  - sandbox/commands/host_stack.py
  - sandbox/commands/hosting.py
  - sandbox/config/secrets.py
  - sandbox/core/_hosting.py
  - sandbox/core/_secrets.py
  - sandbox/hosting/apply_output.py
  - sandbox/hosting/secret_resolution.py
  - sandbox/secrets/authority.py
  - sandbox/secrets/context.py
  - sandbox/secrets/models.py
  - sandbox/secrets/service.py
  - skills/secret-inspection/SKILL.md
  - tests/test_host_apply_output.py
  - tests/test_hosting_provider_secrets.py
---

# 0024 Hosted Compose reads Infisical items through exact use profiles

Hosted Compose can select a registered exact Infisical item for an individual
required input. The manifest selects a named profile. The profile is bound to
the canonical configuration root, project, environment, destination, and
provider key. A provider-backed required input uses a mapping so older
controllers reject the input instead of falling back to a personal source.
The controller's existing OS-store credential approval covers
the profile configuration. Existing registrations keep their previous
authority identifiers until an operator adds a hosting use profile.

The resolver checks every binding before any item read. Each read uses the
existing bounded provider broker and metadata-only audit. Missing or denied
items stop the workflow before source publication, target reservation, Compose,
DNS, or local secret generation. An environment has no limit on the number of
bindings: up to six reads run at the same time, each with its own timeout, and
the first failure stops the ones that have not started. The output filter of the apply still holds at most 256
values and 1 MiB, so apply and stack up refuse a larger set before any
reservation, counting personal values and secrets still to be generated.
Server-owner execution supplies the protected
logging path and the existing private Compose input writer. Ordinary command
and MCP use profiles cannot consume a hosting profile.

We considered selecting provider sources by matching environment names.
That would make resolution depend on ambient credentials and would allow an
unregistered destination to pick up the same item. Explicit bindings keep
the fallback behavior for existing personal-file sources while making each
provider denial final for its declared binding.

The provider does not provide the stat epoch used by recovery. A provider
marker in version 2 private binding metadata makes recovery refuse before remote
observation. In-flight apply can continue to validate any personal bindings.
The marker carries no provider value or value fingerprint. The existing
public control wire contract and revision-based release discovery apply.

## Decision Log

- 2026-12-29. Proposed exact Infisical use profiles for server-owner Compose
  hosting. Acceptance uses synthetic data, with an independent review
  required before merge.
- The owner logging helper receives log metadata and its output filter on
  private stdin. The Compose publish lock receives the command, its input file
  path, and the public Compose and port metadata. Resolved values reach Compose
  through the protected environment file and are redacted from child output
  before retention. An incidental match in command text cannot block apply.
- 2026-12-30. Removed the limit of eight bindings per environment. It had no
  recorded reason, and a real environment already needs 19. The rule that a
  provider-backed source supplies exactly one required key stays. The limit had
  kept provider values under the 1 MiB output filter of the apply, so apply
  and stack up now check that bound first (`hosting_secret_values_too_large`).
- 2026-12-31. Reads run six at a time instead of one after another. One read is a
  child process with its own login, about 2 seconds on a slow link, so 29 items
  took a minute, twice per deployment. The audit writes each event with one append.
- 2026-12-31. Decision 0033 adds an owner scope for the profiles, and with it
  apply over direct SSH and local images.
