---
name: secret-inspection
description: Safely inspect, validate, mask, use, or update one registered Sandbox secret without reading the whole source. Use when an agent needs a secret name, shape, fixed identifier, or bounded credential-consuming command; reveal remains a human-only last resort.
---

# Secret inspection

Use the lowest-disclosure operation that can finish the task. Never open or
search a secret source directly, request that a secret be pasted into chat, put a
secret in an argument, or export a secret into the parent shell.

## Decision order

Stop as soon as the task is satisfied:

1. Check the registered source's existence/type/content state without reading it.
2. List eligible key names from a registered source alias.
3. Inspect metadata for exactly one key.
4. Validate that key against a reviewed shape profile.
5. Request the fixed mask only when identification still requires it.
6. Let one trusted, bounded child process use the key without displaying it.
7. Save or update one key through hidden or protected input without reading the file.
   A new secret goes to a secret store when this machine has one (section 6c).
8. If none of those works, ask the human to reveal one key outside every
   agent-captured terminal, transcript, recording, or tool call.

All examples below use placeholders. Replace identifiers such as `SOURCE_ALIAS`,
`SECRET_KEY`, and `PROFILE_NAME`; never substitute a secret value into a command.

## Ownership profiles

For `secrets ownership` or `run --ownership-profile`, read the ownership section
of [the secret guide](../../docs/secret-inspection.md). Plain `ownership classify`
and unconfirmed migration plans are metadata-only. Use only registered aliases;
the reserved `personal` alias still resolves through the registry. Initial
ownership source reads support file/dotenv only.

A human creates migration or cleanup approval in their own foreground terminal.
Agents may execute approved actions only inside that unexpired, exactly bound
approval. Never create, extend, renew, or simulate approval, including by
allocating a pseudo-terminal. Cleanup is a separate human operation, never an
automatic migration step. A mismatch or expiry requires the operator's decision.

Scoped runs require `--ownership-profile PROFILE` and explicit repeated
`--ownership-key NAME` selections. NAME is the mapped destination name; consumer
variables and origins come from the map. Mixed source/destination origins within
one profile are allowed. Do not combine these selectors with source/key/secret,
destination, or session options. Never read source files or native credentials.

Resume uses the existing journal and exact names, never blind create retries or
journal copying. Keep unknown/unresolved state. Storage is `operator_attested`;
revocation uncertainty is `cleanup_unknown`, exit 6 after otherwise successful
work. Bootstrap/native-store and Cloudflare cleanup remain operator-managed.
Real provider proofs, Linux/macOS acceptance, and human security review remain
required before real migration. No ownership approval or action is exposed by MCP.

## 0. Check the source without reading it

```bash
./sb secrets source-info --source SOURCE_ALIAS --project-dir PROJECT_DIR
```

Use this first when you only need to know whether a registered file exists or
has contents. It returns file type, `empty`/`nonempty` content state, a size
bucket, configured format, and broker safety/readability. It returns neither the
path nor bytes and does not parse the document. Treat `missing`, `unsafe`,
`inaccessible`, or `changed` as a security result; never bypass it with a raw
file read. Request `--exact-size` only through the local CLI when an exact byte
count is necessary and its fingerprinting risk is acceptable. MCP has no exact
size option and requires the source to grant `source_info` explicitly.

## 1. Discover names only

```bash
./sb secrets inspect --source SOURCE_ALIAS --project-dir PROJECT_DIR
```

This is the default `keys` mode. Do not pass an arbitrary file path. If the
source is not registered, ask the operator to register its project-relative
path and explicit format rather than reading it directly. Supported formats are
`dotenv`, `json`, `ini`, `properties`, `toml`, `yaml`, `xml`, `pem`, `opaque`,
and `binary`. Never request automatic detection or a directory scan.

Structured key results are selectors, not values. JSON/YAML/TOML use JSON
Pointer-style paths, INI uses `/section/key`, XML may include `@attribute` or
`#text`, PEM lists block labels, and binary containers expose only `/file`.

For an Infisical source, placing the controller-local credential is also the
operator's approval of the canonical project root and endpoint, exact selector,
MCP grants, and fixed consuming profiles. Any change must return
`credential_missing` until an operator reviews the configuration and uses
`credential-set` again. Never copy or migrate an older keyring item, and never
replace the supported broker with raw keyring, D-Bus, HTTP, provider, or
Tailscale commands. The approved path keeps provider OS-store reads/status, DNS, and HTTPS work under
one killable total deadline.
After re-approval, ask the operator to rotate the provider client secret and
remove obsolete items through the native credential-store UI. Do not list,
export, or delete keyring entries yourself.

For a registered Infisical item used by hosted Compose, follow the
[hosting profile contract](../../docs/remote-hosting.md#infisical-backed-compose-inputs).
`sb host secrets --json` checks the binding with names and status. A provider
refusal ends the check before generated or personal values can replace it.
With `secrets.provider_scope: owner` in the manifest, the profiles are in the config
of `$SANDBOX_HOME`, and each names the `repository` that may use it. Only the machine's
owner adds or changes a profile there. Do not change a checkout's `origin` to match one.

## 2. Inspect one key without characters

```bash
./sb secrets inspect --source SOURCE_ALIAS --key SECRET_KEY \
  --mode metadata --project-dir PROJECT_DIR
```

Metadata reports a safe state and a length bucket. Exact length is additional
disclosure; request `--exact-length` only for one eligible dotenv or opaque key
when a documented format requires it. Structured, PEM, and binary sources deny
exact length.

## 3. Validate shape, not live validity

```bash
./sb secrets validate --source SOURCE_ALIAS --key SECRET_KEY \
  --profile PROFILE_NAME --project-dir PROJECT_DIR
```

Use only reviewed profile names. A result reports `pass`, `fail`, or
`not_applicable` checks and `live_checked=false`. It does not prove that a
provider accepts the credential.

## 4. Request the fixed mask only when needed

```bash
./sb secrets inspect --source SOURCE_ALIAS --key SECRET_KEY \
  --mode masked --project-dir PROJECT_DIR
```

Masking is fixed and non-expandable:

- A recognized eligible opaque token exposes only its reviewed public
  provider/type prefix, the constant `<redacted>` marker, and its final four
  characters.
- An eligible unrecognized opaque token exposes only `<redacted>` and its final
  four characters.
- Passwords, short or low-variety values, credential-bearing URLs, connection
  strings, JWTs, structured or multiline values, PEM/private keys,
  certificates, and binary material expose no characters.
- JSON, INI, properties, TOML, YAML, XML, PEM, and binary source entries never
  expose a mask, even if a leaf happens to resemble an opaque token.

Never attempt repeated masks, caller-selected prefix/suffix lengths, offsets,
templates, regular expressions, or guesses. The interface intentionally offers
none of those controls.

## 5. Use one secret without seeing it

Prefer this when the task needs provider behavior rather than secret text:

```bash
./sb secrets run --source SOURCE_ALIAS --key SECRET_KEY \
  --destination DESTINATION_NAME --timeout-seconds 30 \
  --project-dir PROJECT_DIR -- trusted-program status
```

Before launch:

1. Confirm `trusted-program` is the intended secret recipient.
2. Use direct arguments after `--`; do not invoke a shell or interpolate the
   value into arguments.
3. Choose only the destination name the program documents. Loader,
   interpreter, shell, prompt, and credential-helper control variables are
   denied.
4. Disable shell tracing, debug dumps, verbose HTTP diagnostics, crash
reporters, environment serialization, and command logging.
5. Do not run `env`, `printenv`, `set`, or an unreviewed upload command.

The child receives a minimal environment plus the selected secret. It is an
intentional recipient and can still print, transform, persist, pass to a child,
or exfiltrate the value. Exact-match redaction is defense in depth: transformed
or encoded output might not be redacted. Verify only non-secret evidence such as
exit status, a bounded status response, or a resource identifier already known
to be public. An unsuccessful child exit is propagated as a nonzero Sandbox
exit after the bounded, redacted result is printed; output alone is not success.

For a provider that requires a credential pair, bind both keys in the same
direct child instead of nesting `secrets run` commands:

```bash
./sb secrets run --source SOURCE_ALIAS \
  --secret ACCESS_KEY=AWS_ACCESS_KEY_ID \
  --secret ACCESS_SECRET=AWS_SECRET_ACCESS_KEY \
  --project-dir PROJECT_DIR -- trusted-program status
```

Each `--secret KEY=DEST` is resolved through the same broker and injected into
the same minimal child environment. Destinations must be unique and safe; the
key names and destination names are recorded, never the values.

A direct, supported-wrapper, symlinked, or set-id escalation command—including
`sudo`, `sudo-rs`, `sudoedit`, `doas`, `su`, `pkexec`, `run0`, `systemd-run`,
or `machinectl`—is refused
with `escalation_unsupported` before any read. Shell/script contents are opaque;
never hide escalation there. Every outcome ends the whole child process group,
so fixed profiles and bounded runs must not intentionally detach daemons.

MCP may inspect or validate only explicitly authorized source modes. MCP use is
limited to a registered reviewed use profile; it never accepts arbitrary
commands or a candidate secret. There is no MCP reveal tool.

## 5b. Operator-only session

`secrets run --session` keeps one child, such as a dev server, running with its
secrets for up to 12 hours (default 8) in the operator's own terminal. It is
operator-run only. Agents must not run `--session`, including through a
pseudo-terminal a harness allocates; Sandbox refuses it without a foreground
terminal (`tty_required`), but the guidance, not that check, is the boundary.

When a task needs a long-lived child with a secret, stop and ask the human to
start it themselves in an uncaptured terminal, for example:

```bash
./sb secrets run --session --source SOURCE_ALIAS --key SECRET_KEY \
  --project-dir PROJECT_DIR -- trusted-dev-server
```

The session ends on the first of: lifetime expiry (`lifetime_expired`), Ctrl-C
or another termination request (`interrupted`), the terminal closing
(`hangup`), or the child's own exit (`child_exited`). A broker killed with
`SIGKILL` cannot end its child, so the child can outlive it, and a child that
escalates privileges (`sudo` and friends) cannot be force-ended either: the
direct/wrapper/symlink/set-id forms are refused (`escalation_unsupported`), anything deeper is reported
as a warning with `group_ended=false`. Keep using the bounded `secrets run`
above for every agent-run check.

## 6. Update one key without reading the source

Prefer the hidden controlling-TTY prompt:

```bash
./sb secrets set --source SOURCE_ALIAS SECRET_KEY --replace-only \
  --profile PROFILE_NAME --project-dir PROJECT_DIR
```

For a new key, use `--create-only`. Use `--if-revision OPAQUE_REVISION` when
working from a prior non-secret inspection result. Other approved channels are:

```bash
approved-secret-producer | ./sb secrets set --source SOURCE_ALIAS SECRET_KEY \
  --stdin --replace-only --project-dir PROJECT_DIR

./sb secrets set --source SOURCE_ALIAS SECRET_KEY \
  --from-ref OTHER_SOURCE_ALIAS:OTHER_SECRET_KEY \
  --replace-only --project-dir PROJECT_DIR

./sb secrets set --source SOURCE_ALIAS SECRET_KEY \
  --generate PROFILE_NAME --create-only --project-dir PROJECT_DIR
```

The reviewed V1 generator is `random-base64url-32-v1`; do not invent profile
names or generate candidate material in the agent transcript.

Targeted update remains dotenv-only. A refusal for another format is not
permission to rewrite or open that file manually.

The producer used with `--stdin` must be trusted and must not log its output.
Never use a plaintext flag, `KEY=value`, an ordinary environment variable, an
arbitrary input file, or a shell command string. Confirm only non-secret status,
validation state, and the opaque revision. Do not inspect the file afterward.

`--skip-unchanged` makes `set` report `already_current` and write nothing when
the key already holds the identical value.

## 6a. Remove one key or copy one key to a remote

```bash
./sb secrets unset --source SOURCE_ALIAS SECRET_KEY --project-dir PROJECT_DIR

./sb secrets copy --source SOURCE_ALIAS --key SECRET_KEY \
  --remote REMOTE_NAME --target-source REMOTE_SOURCE_ALIAS [--as REMOTE_KEY] \
  [--create-only | --replace-only] --project-dir PROJECT_DIR
```

`unset` removes one dotenv assignment and nothing else. A missing key refuses
with `key_missing`, so a rerun is safe and changes nothing; it is never success.
Use `--if-revision` when working from a prior inspection.

`copy` sends the value only on the stdin of the remote's own
`sb secrets set --stdin --skip-unchanged`, over SSH to a registered, provisioned
remote. A rerun reports `already_current`. `remote_unsupported` means the remote
runtime needs `sb remote service migrate REMOTE_NAME --confirm`; ask the operator,
do not work around it. `remote_timeout` means the outcome is unknown; rerun the
same copy rather than inspecting either file. Both commands are local CLI only and
print names, actions and opaque revisions, never values. Agents run them only when
the operator asked for that exact source, key and remote.

Reverse direction, from a remote host into a local source:

```bash
./sb secrets copy --from-remote REMOTE_NAME --source REMOTE_SOURCE_ALIAS --key SECRET_KEY \
  --to LOCAL_SOURCE_ALIAS [--as LOCAL_KEY] [--source-project-dir /remote/project] \
  --project-dir PROJECT_DIR
```

It works only for keys the host's Sandbox home registration (`$SANDBOX_HOME`'s own config, never a
project's) lists in `egressKeys` (`egress_not_granted` otherwise). The owner grants that, never an agent on its own. The value
travels on the SSH channel inside one JSON answer and is checked against a nonce-keyed fingerprint
before and after the local create-only write. The result shows `fingerprint_match` and length
buckets only. `secrets egress` is that command's remote half: never run it yourself. See
`docs/secret-inspection.md` section 6d.

## 6c. Save a new secret in the shared store

Run `./sb secrets store list` first. If it shows a store that may create, every new secret
goes there, so the owner's other devices have it too:

```bash
approved-secret-producer | ./sb secrets set --store STORE_NAME --folder /FOLDER SECRET_KEY --stdin
./sb secrets set --store STORE_NAME --folder /FOLDER SECRET_KEY --from-ref SOURCE_ALIAS:SECRET_KEY
./sb secrets inspect --store STORE_NAME --folder /FOLDER --key SECRET_KEY
./sb secrets run --store STORE_NAME --folder /FOLDER --key SECRET_KEY -- trusted-program status
```

- Choose the store by the owner of the secret: `personal` or `office`. If you cannot tell,
  or no folder fits, ask. Never put an office secret in a personal store or the reverse.
- `set` never overwrites. Use `--replace-only` only when the task is to change that key.
- A store does not list its keys. Ask for the exact name.
- `endpoint_unreachable` and `operation_timeout` mean that nothing was saved: report it and
  try later. Do not save the key in a file instead. After `store_unconfirmed`, inspect the
  key before you save it again.
- `store_preferred` means that you tried to add a new key to the personal file. Use the
  store it names. Use `--local-only` only when the user wants the key on this machine alone.
- `store login`, a typed approval, and `$SANDBOX_HOME/secret-stores.json` belong to the
  owner. On `credential_missing` or `approval_human_only`, stop and give the owner the exact
  command. Never answer the question yourself, also not through a pseudo-terminal.

## 6b. Group a dotenv source without reading it

```bash
./sb secrets organize --source SOURCE_ALIAS --project-dir PROJECT_DIR
./sb secrets organize --source SOURCE_ALIAS --apply --project-dir PROJECT_DIR
```

`--source` defaults to `personal`; without `--apply` nothing is written. The
command reorders raw assignment records into documented sections and reports
group titles, key names, and counts only. It never decodes a value, and refuses
the rewrite unless every assignment line round-trips unchanged. Keys with no
registered group are reported under `Ungrouped` — add a group under
`secret_organizer.groups` in `$SANDBOX_HOME/sandbox.local.yml` instead of
renaming the key. Do not verify the
result by opening the file; rerun `organize` or `inspect`.

## 7. Human-only reveal exception

Do not run `secrets reveal` as an agent. Tell the human:

1. Open a local terminal that is not captured by the agent, a transcript,
   screen sharing, recording, accessibility capture, or durable job output.
2. Run the following themselves:

   ```bash
   ./sb secrets reveal --source SOURCE_ALIAS --key SECRET_KEY \
     --project-dir PROJECT_DIR
   ```

3. Read the prominent warning, verify the source alias and key, and retype the
   exact key name for this one request.
4. Use the displayed value only in the intended secure destination. Do not paste
   it into chat, tool arguments, issues, logs, comments, screenshots, or files.
5. Close or clear the terminal exposure when finished and rotate the credential
   if any unintended capture may have occurred.

Reveal has no JSON, pipe, redirection, wildcard, batch, `--yes`, cached
confirmation, or MCP form. The value goes directly to the controlling TTY while
stdout remains empty.

## Refusals and incidents

Treat a refusal as a security result. Do not bypass an unknown/unsafe source,
unsupported syntax, duplicate key, failed audit, dangerous destination, stale
revision, failed profile, missing TTY, or failed confirmation by reading the
source manually.

Broker failures return only a stable code and bounded public message. Never ask
for a traceback, dependency stderr, parser context, source excerpt, or debug
dump; those may retain the complete secret-bearing input. Report identifiers,
the correlation ID when present, and the stable code only.

If plaintext appears anywhere unintended:

1. Stop using the credential and stop any command still handling it.
2. Do not quote, copy, summarize, or conceal the exposed value.
3. Report the exposure privately, identifying the source alias and key only.
4. Rotate or revoke through the supported provider/operator workflow.
5. Remove or restrict captured artifacts through an authorized process, while
   preserving required incident evidence without the value.
6. Verify the replacement using metadata, validation, or bounded use—never by
   revealing it again.

See `docs/secret-inspection.md` for source configuration, MCP authorization,
operator warnings, and the complete threat boundary.
