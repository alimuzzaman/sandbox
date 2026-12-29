# E2E browser preflight

`sb e2e --local` performs a bounded, read-only browser check before provisioning any
WordPress worker. It resolves the project's `playwright` or `@playwright/test`
package with Node, reads the configured Chromium executable path, and verifies
that the file exists.

If the package, Node.js, or Chromium binary is missing, the command returns a
typed error and points to the project-specific install command. It never runs a
browser install or creates a worker as part of the preflight.

Each `sb e2e --remote` shard performs the check on the server inside its
durable job. A shard can use the server's existing Playwright toolchain. If
Node, npm tooling, the project dependency, or Chromium is missing, Sandbox
uses its versioned Playwright container image. The container installs project
dependencies from `package-lock.json`, `npm-shrinkwrap.json`, or `pnpm-lock.yaml`
at the checkout root, then installs the Chromium release required by that
project. Setup needs access to the image, package, and browser registries and
must complete within the shard's deadline, before WordPress provisioning.

The container mounts the shard's isolated checkout, where it keeps
dependencies and temporary browser state. Test execution uses the Docker
host's network to reach the shard's canonical WordPress URL, including
loopback ports. The durable job owns container cleanup.

For a canonical HTTPS URL served by Sandbox Caddy, the managed shard uses
mkcert's public `rootCA.pem` as an extra Node root and imports it into a
temporary Chromium NSS database. This uses the server's NSS `certutil`
(`libnss3-tools` on Debian and Ubuntu). The shard has its own trust directory
and TLS certificate and hostname verification stay active.
