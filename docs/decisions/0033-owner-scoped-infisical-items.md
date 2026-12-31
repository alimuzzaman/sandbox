---
id: 0033
title: Deployments from a new checkout read Infisical items through the machine owner's profiles
status: accepted
updated: 2026-12-31
paths:
  - sandbox/commands/hosting.py
  - sandbox/commands/host_stack.py
  - sandbox/core/_hosting.py
  - sandbox/core/_remote.py
  - sandbox/hosting/apply_output.py
  - sandbox/hosting/secret_resolution.py
  - sandbox/config/secrets.py
  - sandbox/secrets/authority.py
  - sandbox/secrets/service.py
  - tests/test_host_direct_apply_output.py
  - tests/test_hosting_local_images.py
---

# 0033: Deployments from a new checkout read Infisical items through the machine owner's profiles

## Scope & Non-Goals

Extends decision 0024 to deployments that build images on one machine and apply them
to a server over direct SSH, from a checkout folder that is new for each deployment.
Before, `host image build-local`, `host apply --local-images` and every apply over
direct SSH refused a manifest with Infisical items.

Not covered: `host image provision`, basic auth passwords, login capture, value-mode
fingerprints, and `host recover` after an interrupted apply. They keep their refusals.

## Hard Constraints

- A stored credential is bound to the canonical folder of the config that names its
  source. A new checkout folder makes it unreachable, and `build-local` validates a
  copy of the commit in a temporary folder.
- A project's branch can be written by an agent. It must not be able to point a
  source at another item or to define its own profile.
- Over direct SSH the apply log was written by `tee` on the server, from raw output.
- A server may run an older Sandbox. It must refuse, never run a command unprotected.
- Values never go into argv, an environment variable of the transport, or a staging file.

## Decisions & Rejected Alternatives

- **Chosen:** the manifest says `secrets.provider_scope: owner`. Then sources and
  profiles come only from the config of `$SANDBOX_HOME`, as the grants for
  `secrets copy --from-remote` do. The profile must still match project, environment and
  destination. There is no fallback between the scopes.
- **Chosen:** an owner profile must also name its `repository`, compared with the
  `origin` of the checkout. Project and environment come from the manifest, so any
  checkout on the machine could claim them. `origin` is in `.git/config`, which a commit
  cannot change; includes and `GIT_DIR` are ignored when it is read. Several `origin`
  addresses must agree, because Git fetches from the first and pushes to all. A stack uses
  the checkout of its template, and `build-local` the checkout it copied the commit from.
  Any other command reads the manifest from the disk, so Git must track that file.
- **Rejected:** `normalize_repo` for this comparison. It labels stacks for people and
  accepts any text. Git contacts `one` for `https://one#@two/app`, but it reads that as
  `two/app`. `_origin_repository` accepts only a plain address.
- **Chosen:** every command that reads owner items needs `--environment`, because a branch
  can rename its only environment.
- **Rejected:** binding the credential itself to the Git remote instead of a folder. The
  folder of the owner's config is what the person approved. `repository` narrows a
  profile, and is part of the credential's digest only when it is set.
- **Rejected:** placing the credentials again for each checkout. It needs a person for
  each deployment.
- **Chosen:** over direct SSH, the server's own Sandbox runs each logged command
  (`direct_main`). It gets the command and the exact values on standard input, and
  writes scrubbed bytes to the log and to the SSH session as they come. The exit code is
  the command's own. So live progress, timeouts and "exit 255 means unknown" stay.
- **Chosen:** `direct_main` tightens an apply log of the same owner to 0600, because an
  earlier apply could have left it readable. It refuses a link or anything else that is
  not a regular file with one name.
- **Chosen:** the server's command looks for Python 3.12 or newer under several names. A
  non-login SSH session often finds an older `python3` first.
- **Rejected:** redacting on the controller. The server's log would keep raw output.
- **Rejected:** sending the redaction code with each command. It is large, and the
  installed revision is the reviewed one.
- **Chosen:** `direct_ready` runs once before any effect. An older Sandbox does not have
  it, so Python exits with an error and the apply refuses with
  `hosting_secret_output_unavailable`. This is not part of the control protocol: no job
  payload or receipt changes, and the check is exact where a version number is not.
- **Chosen:** only an apply whose manifest binds Infisical items changes its transport.
- **Chosen:** local images get the real values, not placeholders. Builds use some of
  them, for example a token that uploads source maps.

## Invariants / Traps

- `_service` must resolve the owner scope from `BASE` only, for stacks too.
- `validate_loaded` marks an environment that the caller did not name
  (`environment_unnamed`), and `resolve_provider_values` refuses it. A new command that
  picks the environment itself must not pass its pick on as the caller's.
- `direct_main` must not become a mode of `main`: the older `main` answers an unknown
  payload with exit code 0, which would read as a finished command. For the same reason
  a change of its input needs a new entry point name that `direct_ready` proves.
- `direct_main` itself exits 125 when it refuses before the command starts, and 255 when
  it fails after that. A command can exit with these codes too, so a caller must not read
  125 as proof that nothing ran. 255 keeps its meaning: the result is unknown.
- `repository` stops another branch or checkout, not a person or agent with the user's own
  shell. That shell can change `origin`, the owner config and the server's name. The
  person who runs the command also chooses the server that gets the values.
- `read1` is needed for live output; `read` waits for 64 KiB.
- A new way to run a remote command during apply must go through `_remote_checked`, or
  its log and progress are not scrubbed. The scope is a context variable, so a new
  thread does not have it.

## Pointers

- Code: `sandbox/hosting/secret_resolution.py:require_protected_apply`,
  `sandbox/hosting/apply_output.py:direct_main`
- Tests: `tests/test_host_direct_apply_output.py`, `tests/test_hosting_local_images.py`
- Related: decisions 0024 and 0006

## Decision Log

- 2026-12-31: Proposed. Lenzora deploys this way and has 19 required keys.
- 2026-12-31: The independent review showed that any checkout on the machine could claim a
  project. Added `repository`, `--environment` for stacks, the tightened log and the search
  for a newer Python.
- 2026-12-31: The second review found the same gap in the commands for plain manifests.
  They need `--environment` too, `origin` must be one server address, and Git must track
  the manifest.
- 2026-12-31: The third review found an address that reads as another repository. The
  comparison has its own strict parser now.
- 2026-12-31: The fourth review found one more: Git contacts `one` for `ssh://[one]@two/app`.
  The parser lists what each part may contain, and a test compares it with real Git.
- 2026-12-31: The fifth review found no address that leads to another server. The path now
  follows the form of `repository`. A comparison of 8,000 random addresses with Git 2.47
  found one more path that Git reads differently, `host:x~team/app`, which is refused.
- 2026-12-31: Accepted after five review rounds. A read-only test on the deploying machine
  resolved all 27 Infisical items of Lenzora's production environment.
- 2026-12-31: The read-only test had named a Python that has the key store library. The
  machine's own Python has PyYAML and not that library, so every `sb host` command stayed
  in it and refused with `credential_backend_unavailable`. The commands now start again in
  `.cli-venv`, once, at a point where they have changed nothing yet. A follow has recorded
  its attempt by then, so it keeps the refusal.
