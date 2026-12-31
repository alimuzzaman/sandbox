---
id: 0034
title: New secrets are saved in Infisical through owner-registered secret stores
status: accepted
updated: 2026-12-31
paths:
  - sandbox/secrets/stores/**
  - sandbox/secrets/ownership/worker.py
  - sandbox/secrets/ownership/broker.py
  - sandbox/secrets/credentials/base.py
  - sandbox/secrets/service.py
  - sandbox/commands/secrets.py
  - tests/test_secret_stores.py
  - tests/test_secret_store_service.py
  - tests/test_secret_store_cli.py
---

# 0034: New secrets are saved in Infisical through owner-registered secret stores

## Scope & Non-Goals

`sb secrets` could read one exact Infisical item per registered source, and could copy a
fixed map of old keys into Infisical once. A new key could only be saved in a local file,
so each device had its own set. A **secret store** is one Infisical place that a device
may save to and read from by exact key name: `set`, `inspect`, `validate` and `run` take
`--store NAME --folder /PATH`.

Not covered: MCP, `--session`, `sb host` manifests (they keep decisions 0024 and 0033),
copying from a store into a file, deleting, and listing the names that a store holds.

## Hard Constraints

- Free self-hosted Infisical has fixed roles. A login that can save has the Member role:
  in Infisical itself it can read, change and delete everything in its project. The
  server does not enforce folders or "create only".
- An older Sandbox refuses a config with a key it does not know, and one machine can run
  several revisions on the same `$SANDBOX_HOME`. Lenzora deploys with a pinned one.
- A login of decision 0024 or spec 069 is bound to a complete list of names. A list of
  secrets that grows would need a new approval for every new name.
- Values never go into argv, output, logs, the audit file or an environment variable of
  Sandbox itself.
- Infisical 0.166.5 has no compare-and-swap for an update.

## Decisions & Rejected Alternatives

- **Chosen:** the owner registers stores in `$SANDBOX_HOME/secret-stores.json`: the exact
  server, project, environment, folders, the two login IDs and the allowed operations.
  The file holds no secret. It must be a regular file of the owner with mode 600.
- **Rejected:** a block in `sandbox.config.json`. It would stop every older Sandbox on the
  same machine.
- **Rejected:** registration in a project's config. A branch can be written by an agent.
- **Chosen:** each device has two logins per store, a reading one (Viewer) and a saving
  one (Member), in its own key store. They are bound to everything in the registration
  except key names. A change of place, folders or rules makes them unreachable. A change
  of the rules for saving does not affect the reading login.
- **Chosen:** `store login` needs the owner once per store and device, at a terminal, who
  types the store's name after reading what the login allows. After that, the store's
  `confirmWrites` decides whether each save asks too. It is `true` when it is not set, and
  `operations` is `["create"]` when it is not set.
- **Chosen:** office and personal stores must be in different Infisical projects, and a
  login has one project and one role. This is the only isolation the server enforces.
- **Chosen:** a second worker class on the reviewed ownership worker: same transport,
  sign-in, frames, deadline and sign-out. It adds an exact create (`POST`) and an exact
  update (`PATCH`), each sent once, and reads the item back before it reports success.
- **Rejected:** wider ownership grants. That code promises create-only and a complete map;
  its promise stays.
- **Chosen:** a write without an answer is read back. If the item then does not hold the
  value, the result is `store_unconfirmed` and not "not saved": the request can arrive
  later.
- **Chosen:** creating is the default. Replacing needs `--replace-only` and must be
  allowed by the registration.
- **Chosen:** when a store takes new keys, `sb secrets` refuses a NEW key in the
  machine-wide personal file (`store_preferred`). `--local-only` allows it on purpose.
  Keys that are there already can be used and replaced.
- **Rejected:** saving in the file when the server cannot be reached. Two devices would
  disagree without anybody noticing. The command fails and says that nothing was saved.
- **Rejected:** choosing the folder or store for the caller. With more than one folder the
  command stops and shows the choice.
- **Rejected:** a list of the names in a store. It keeps the rule of spec 067, and a caller
  that knows the name can ask whether it exists.

## Invariants / Traps

- `StoreWorker` must not get a list, search, delete or export call, and must reuse
  `_Worker._request` and `_Worker.revoke` unchanged (`tests/test_secret_stores.py:Boundary`).
- "Create only" and the folder limits are kept by Sandbox, not by Infisical. A person or
  agent with the user's own shell can go around Sandbox and use the login directly. The
  same is true for the typed approval: a process of the same user can fake a terminal.
  What the server does guarantee: the login cannot leave its project.
- A store for production should have no saving login. Without `writeClientId`
  the device cannot save there at all.
- `--if-revision` is checked again right before the update, but another writer can still
  come in between. Our update then replaces that value and reports `updated`. Only a writer
  that comes after our update, before the read-back, shows up, as `store_unconfirmed`.
- A store belongs to the machine: only `--from-ref` may load the project's config.
- A revision is made with the device's own key. It means nothing on another device.
- `build_store_service` must run before a value is read from stdin. It can start the
  command again in `.cli-venv`, and a pipe can be read only once.
- The guard for the personal file refuses new keys when the registration file is broken.
  Reads and replacements must keep working then.
- A new field in `SecretStore` must go into `as_registered` and into `digest`.

## Pointers

- Code: `sandbox/secrets/stores/`, `sandbox/commands/secrets.py:_store_command`
- Tests: `tests/test_secret_stores.py`, `tests/test_secret_store_service.py` (a real worker
  process with a fake server), `tests/test_secret_store_cli.py`
- Guide: `docs/secret-inspection.md`, section 6e
- Related: decisions 0024 and 0033, `specs/067-*`, `specs/069-*`

## Decision Log

- 2026-12-31: Proposed. The owner wants every new secret of both devices in one place.
- 2026-12-31: Accepted. The owner read the security summary and approved the design and the
  merge, with saves that do not ask each time for the office and personal stores, and no
  saving login for a production project.
