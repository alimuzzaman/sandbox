# Offline worker image

This is the Sandbox-owned worker, separate from the Miu site and agent images.
No image has been built or installed by adding this recipe. The authorized
lifecycle builder supplies an explicitly approved `BASE_IMAGE` reference ending
in `@sha256:<64 lowercase hex>` and `SOURCE_DIGEST`. There is no default image,
package installation or runtime image pull. The base must already provide
Python 3.12 or later at `/usr/bin/python3` and GNU `/usr/bin/timeout`.

The trusted installed launcher validates the registered immutable image ID,
source digest, installation binding, target incarnation, owned named volumes,
operation admission, drained ingress and stopped writers before execution. It
retains its authority for the entire supervised container lifetime, with finite
timeout, confirmed container cessation and private result collection. An input
frame or this program alone cannot authorize storage access or restore. It must
use a read-only image root filesystem, root UID, no networking, no Docker socket,
no host secrets, no inherited client environment, no extra mounts and only the
capabilities required to preserve site numeric ownership. Root is necessary for
site metadata and for private archive files owned by the server owner UID.

The only four data mounts are `/scope/database`, `/scope/wordpress`,
`/scope/archive` and `/scope/scratch`. The first two are verified target-owned
named volumes. Capture mounts them read-only; restore mounts them writable.
Archive and scratch are separate private request bundles with mode 0700 and the
actual selected server `OwnerLocal.uid`. Archive has fixed filename
`site.archive`. Capture uses create-only mode 0600 and changes its ownership to
that server UID before writing. Inspection/restore require a regular mode 0600,
single-link file owned by the server UID. Failed or uncertain operations retain
all partial artifacts and their fence; this worker never deletes old bundles or
retries. Inspect can mount the archive read-only. Scratch requires Linux
`O_TMPFILE`; restore verifies a root-owned anonymous copy before deleting scope.

The entrypoint opens path components without following links and verifies the
root-owned mode 0444 `/opt/sandbox/worker-source.sha256` marker before opening
scope. This relies on the launcher checking the immutable image and read-only
root filesystem. The image recipe packages only the seven Python files in
`worker_entry.WORKER_SOURCE_FILES`, with inert package initializers and no CLI,
configuration or secret-facade startup import.

`source_bundle_digest` is SHA-256 initialized with
`b"SBBASELINE-WORKER-SOURCE\x00v1\x00"`. In lexicographically sorted path order,
append each UTF-8 relative path preceded by its unsigned 32-bit network-order
length, followed by the exact source bytes preceded by their unsigned 64-bit
network-order length. The exact file list is:

- `sandbox/__init__.py`
- `sandbox/hosting/__init__.py`
- `sandbox/hosting/baselines/__init__.py`
- `sandbox/hosting/baselines/models.py`
- `sandbox/hosting/baselines/worker.py`
- `sandbox/hosting/baselines/worker_entry.py`
- `sandbox/hosting/names.py`

The build checks actual copied bytes against `SOURCE_DIGEST`, then creates the
marker containing the lowercase digest plus one newline. The recipe and approved
base-image selection are separately controlled by lifecycle build policy. The
installed release registers the resulting immutable image ID and source digest.

The trusted launcher supplies exactly two positional arguments after the fixed
entrypoint: its 32-character lowercase-hex nonce and original finite monotonic
deadline. No other arguments are accepted. The worker arms `SIGALRM` to exit 124
at that deadline, emits `SB_READY_<nonce>\n`, waits for the exact
`SB_GO_<nonce>\n` bytes using one-byte reads, recomputes the remaining original
deadline, then emits `SB_ACK_<nonce>\n`. The launcher must observe that ACK before
accepting proof of start. Alarm enforcement includes handshake and stdin reads;
container cleanup and confirmed cessation remain the launcher's responsibility.

After GO, stdin contains exactly one JSON object, at most 16384 bytes, followed by EOF. Duplicate
and unknown fields, non-finite numbers and wrong types are refused. Exact fields:

```json
{"schema_version":1,"action":"capture","expected_source_digest":"64-lowercase-hex","request_nonce":"32-lowercase-hex","archive_owner_uid":1000,"archive_sha256":null,"archive_bytes":null}
```

`action` is `capture`, `inspect` or `restore`. Capture requires null archive
digest/size. Other actions require the selected lowercase SHA-256 and a positive
integer size within fixed archive limits. The launcher derives the owner UID;
public callers cannot choose it, paths, image, home, commands or hooks. Restore
fully inspects the selected archive before asking the descriptor worker to make
and independently verify its anonymous copy. No inventory is public output.
The private frame nonce must equal the launcher's handshake nonce.

After the two handshake lines, success exits 0 after archive and bundle directory fsync, with exactly
`schema_version`, `ok`, `action`, `request_nonce`, `archive_bytes` and
`archive_sha256`. Failure exits 1 with only `schema_version:1`, `ok:false` and an
`error` containing a bounded code and fixed message. No traceback, private member
names, configuration, site data or raw exception reaches stdout/stderr. The
launcher must treat missing, truncated, mismatched or nonzero results as failure
or uncertainty and retain its fence; a summary never establishes readiness.

`parse_frame`, `verify_source_marker` and `execute_frame` support unit fixtures.
The actual entrypoint always uses fixed image and mount paths. The existing
descriptor worker APIs retain their effective-UID defaults; optional trusted
archive/scratch owner arguments affect only private boundaries. Anonymous
restore copies remain owned by the effective worker UID.
