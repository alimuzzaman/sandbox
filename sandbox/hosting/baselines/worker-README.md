# Offline baseline archive worker

`worker.py` is a descriptor-only storage component for T017. Offline source
checks have run; Linux restore and runtime acceptance remain unverified. It has no shell or container
entrypoint, and it does not establish canonical authority or writer exclusion.

The trusted integration supplies already-open target-owned directory descriptors
for the MariaDB volume root and WordPress volume root. It must validate volume
ownership, mount topology, target incarnation and immutable image identity,
hold canonical gate authority, drain ingress and stop every writer for the full
operation. This includes sidecars and background descendants. The worker cannot
prove these conditions by inspecting a filesystem. It must run with the rights
needed to read, restore and preserve captured numeric owners and permissions.

The only scopes are the complete database directory, WordPress `wp-content`
directory and `wp-config.php` regular file. Core, image contents and all other
WordPress-root entries are never enumerated or restored. No public path is
accepted. Nested traversal uses relative directory descriptors and no-follow
opens; filesystem changes, cross-device traversal, links and special files
refuse. Names with control characters, backslashes or invalid UTF-8 refuse.
Ordinary permission bits, numeric owners, modification times, empty directories
and file bytes are retained. Special permission bits refuse. ACLs, extended
attributes, sparse-file allocation and access times are outside this format.
Stacks requiring those metadata features are not supported by this worker.

The versioned binary format contains a bounded canonical JSON manifest followed
by the exact regular-file payloads. It is intentionally not a tar extractor.
Inventory order, membership, fixed roots, parents, types, byte counts, depth and
SHA-256 hashes are all checked. Defaults permit 100,000 members, depth 64,
8 GiB per file, 32 GiB for the complete archive and a 16 MiB manifest. Reads and
writes stream in chunks of at most 1 MiB. Limits are immutable and configurable
only by trusted in-process integration. No compressed payload is accepted.

`capture(database_fd, wordpress_fd, archive_fd, limits=...)` requires a fresh
empty private regular file descriptor opened for reading and writing. The file
must have one link, effective-uid ownership and mode `0600`. Capture verifies
the written archive and rescans source state before returning. Failed output
must not be published. The repository owns immutable publication and fsync of
its directory; worker success alone does not select a baseline.

`inspect_archive(archive_fd, limits=...)` performs complete read-only structure
and payload validation. It returns an immutable `ArchiveManifest` with members,
`archive_bytes` and `archive_sha256`. `manifest.as_mapping()` and
`ArchiveManifest.parse(value, limits=...)` round-trip private storage metadata.
All member names and metadata are private, including the serialized mapping.
Public evidence may include byte length and archive digest, never the inventory
or payload. Inspection requires the same private-file conditions as capture.

`restore(database_fd, wordpress_fd, archive_fd, scratch_fd=..., expected=...,
limits=...)` requires an expected manifest bound to the selected immutable
baseline by the caller. It copies the complete input into an internal anonymous
file under the supplied owner-private `0700` scratch directory. This needs
Linux `O_TMPFILE` support and space for a second archive copy. The integration
must keep scratch outside the target scopes. The temporary descriptor and inode
are never returned or linked into a directory.

The worker fully verifies that anonymous copy against the expected manifest,
then checks existing scope content for hazards before the first deletion.
It removes post-capture additions only inside the fixed scopes, recreates
missing content/configuration roots, restores bytes and metadata, and compares
the resulting scope with the verified inventory. It retains the database volume
root. Current symlinks, hardlinks, special files or unsupported metadata refuse
before deletion. Every error after deletion begins requires the caller's durable
fence to remain in place. Process interruption and storage failure are not
automatically repaired.

All exported operations report bounded `BaselineError` codes and fixed text;
they never include filenames, payloads or operating-system error messages.
Successful filesystem restoration is not readiness, guard proof, login safety,
target release or QA authorization. The cold driver must overlay current
consumption/revocation authority and verify guard/readiness before release.
