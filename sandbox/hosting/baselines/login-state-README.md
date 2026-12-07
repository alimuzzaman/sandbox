# Private login preservation

`login_state.py` implements source support for spec 085 T018 and FR-006/008.
It has no public adapter and has not been runtime verified.

The service supplies a private `execute(argv: tuple, stdin: bytes | None) -> bytes`
bound to the recorded WordPress container and a held-authority callback. The
service must prove writer exclusion, ingress drain, tracked exec start, bounded
complete output and subsequent cessation. The callback is a check on existing
authority. Neither callback grants authority or clears a fence.

Under exclusion, call `capture_current(declaration, ...)`, then
`persist(state, bundle_fd, ...)` before destructive restore. The directory fd
must refer to an owner-private admitted bundle. Persistence creates only
`login.json`, refuses replacement, checks mode 0600 and one hard link, and
fsyncs both file and directory. `load` validates the same closed private schema.
Keep the payload, encoded file, option names and declaration out of status,
logs, exceptions and public job evidence. The state object's repr hides fields.

The fixed isolated Python helper opens `/var/www/html`, `wp-content` and
`mu-plugins` with no-follow directory fds. Only the recorded strict PHP basename
is variable. File bytes must match the complete Sandbox generated MU-plugin
for the declared user, SHA-256 hash and bounded integer expiry. Expired current
files remain valid preservation input. Absence means delete the baseline's
declared file during overlay, so a revoked file cannot return after reset.
The 088 static handler must match its full installed renderer bytes exactly.
Its token authority lives in a path-bound DB pool, so file matching alone does
not preserve sign-in safety. With that handler installed, private schema 2 saves
at most eight remaining hash/user/issued/expiry records, bound to the declared
user and the SHA256-derived option key for the exact container filename. Unknown
current pool paths, foreign users and malformed/oversized lifetimes refuse
before destructive restore. A missing current handler records an empty pool.

The fixed WP-CLI eval uses `--allow-root --path=/var/www/html --skip-plugins
--skip-themes`. It refuses multisite, queries the installed single-site options
table with a prepared prefix query and checks every matching row. At most 512
unique exact `sandbox_host_autologin_[0-9a-f]{40}` keys and nonnegative integer
timestamps are supported. Unexpected prefix rows, malformed values or overflow
refuse. The service must use the trusted declared image; WP-CLI still loads
WordPress and MU-plugins during bootstrap.

After database restore and isolated database availability, call
`overlay_current(declaration, state, ...)` while ingress and other writers remain
excluded. It restores the current file or absence first, then unions current
consumption into the restored database without deleting other markers. Current
timestamps take priority on a shared key. A fresh independent capture must
confirm exact current file bytes and inclusion of every preserved record.
Only the enclosing service can proceed to guard/readiness and release.

For the 088 pool protocol, restoration replaces all restored pool options with
the exact captured remaining pool under the same connection-scoped named lock
as the generated handler. It never unions snapshot hashes: a missing hash is
consumption or revocation evidence. Removed/absent handler authority clears the
pool; a fresh independent read must equal the preserved pool exactly. This
still depends on full caller-owned ingress and login-writer exclusion. Multiple
current handlers/users and multisite have no accepted baseline scope and refuse.
Legacy consumed-marker behavior remains separate. Private schema 1 preservation
files refuse rather than guessing a pool after upgrade. No deployed private
state migration or public capability is enabled by this source change.

Missing declarations refuse because the driver cannot identify the current
login-authority file. Missing private records, unknown layouts and all partial
or uncertain operations refuse with a static error. The caller retains its
fence and private preservation bundle on every failure. These functions do not
read owner environments, secret sources, arbitrary host paths or controller
payloads, and do not invoke a credential-admission loader.
