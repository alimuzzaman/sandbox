# QA testing parity

2026-12-01, branch `feat/qa-testing-parity`.

The goal is to test xSpeed, xSpeed Pro and xSpeed Hub on the server stacks and
caches they support.

## Inventory

Checked against the source on `origin/latest` at `bd78651d` and `./sb guide`.

| Area | Before this branch | Where |
|---|---|---|
| PHP version | `phpVersion` (`X.Y`, free-form) picks the web and WP-CLI images per server: `wordpress:php<v>`, `wordpress:php<v>-fpm`, `litespeedtech/openlitespeed:1.8.2-lsphp<vv>`, `wordpress:cli-php<v>`; Herd uses `herd isolate`. No version allowlist. | `sandbox/core/_docker.py` `_web_image`, `_cli_image` |
| PHP extensions | Child images built from official sources: bcmath, gd, intl, opcache, pdo_mysql, zip; mbstring, mysqli, imagick, xdebug are checked, not built. `redis` is a known name but observation-only. `memcached`, `relay`, `igbinary`, `msgpack` are unknown names and refused. | `sandbox/php_extensions/compose_builder.py`, `catalog.py`, `sandbox/config/php_extensions.py` |
| Redis / Memcached service | None for WordPress stacks. | `sandbox/core/_docker.py` `render_compose` |
| Redis TLS, Sentinel, Cluster | None in the WordPress Compose stack. | `sandbox/core/_docker.py` |
| OpenLiteSpeed | Supported: `server: litespeed`, lsphp image per PHP pin, LiteSpeed Cache plugin deactivated at install, server-config fragments under `wordpress-cache-v1`. | `_web_litespeed`, `sandbox/server_config/adapters/openlitespeed.py` |
| Apache modules | Image defaults plus `rewrite` and `expires` (official image). `headers` was not loaded, so xSpeed refused its static device path (`no_mod_headers`). | `_web_apache` |
| nginx plugin rules | `wordpress-cache-v1` only: one cache-status header, literal rewrite targets, relative log path. xSpeed's exact block was refused. | `sandbox/server_config/policy.py` |
| Postgres | Hosted-site recovery and user-defined Compose services. No native Postgres lifecycle for test jobs. | `sandbox/recovery/postgres*.py` |

PHP image availability for 7.4, 8.3 and 8.5 is checked live by
`tests/live_qa_parity_acceptance.py php-images` (results below).

## Added on this branch

- `wordpress-plugin-rules-v1`: an nginx server-config authority, granted per
  machine, that admits a plugin's generated rules (variables, `if` tests on
  request values, variable rewrite targets in `wp-content/cache|uploads`,
  extension locations, literal headers, gzip, a hit log under uploads). The
  nginx service now mounts `wp-content/uploads` read-write. Feedback f6e0eb52.
- Apache loads `headers expires deflate brotli setenvif`. Feedback 35b7e93e.
- `objectCache: {"redis": true, "memcached": true}` adds bounded Redis and
  Memcached services to a WordPress stack's Compose project.
- `job-start --remote` with a project that has no Git commit returns
  `source_not_git_checkout` before uploading source or accepting a job.
  Feedback 438de00b.
- OpenLiteSpeed selects a published release for PHP 7.4 and 8.5, as well as
  8.0 and 8.4. PHP 8.3 continues to use OpenLiteSpeed 1.8.2.

## Remaining work

| Capability | Implementation and acceptance |
|---|---|
| PHP Memcached and phpredis | Approve a source for pinned PECL builds, including igbinary or msgpack if the plugin matrix needs them. Add reviewed recipes to the PHP extension catalog and probe both web and WP-CLI images. Plain Redis can already use xSpeed's built-in RESP client. |
| Relay | Review Relay's binary distribution and licence. Select the artifact by PHP version and architecture, pin its digest, and verify xSpeed selects Relay against the Redis service. |
| Redis TLS | Give the disposable Redis service a private CA and certificate lifecycle. Put the CA where both web PHP and WP-CLI can use it. Disable the plaintext listener and verify xSpeed connects with certificate validation enabled. |
| Redis Sentinel | Add an isolated primary, replica, and quorum. Wait for Sentinel discovery, stop the primary, and verify the plugin reconnects to the promoted replica. |
| Redis Cluster | Add isolated Redis nodes and a repeatable slot bootstrap. Verify cluster readiness, then run xSpeed's topology test against operations that reach different primaries. |
| Postgres for Hub | A generic Compose project can already declare a Postgres service. A native Hub job still needs a job-scoped DSN and cleanup. A container per job avoids host installation. To test against host Postgres, provision one database and role per job on an approved host, then verify that cancellation removes both. Run the Hub's `npm run test:db` against the selected service. |

## Verification on xspeed-dev

- Job `39ef27bb44ad9a42824e5ff1ca75477a` passed all 52 live checks. The CLI
  refused the saved Phase 5 xSpeed fragment before the machine grant, applied
  it after the grant, and reverted it. nginx served the cache copies, the WebP
  sibling and the cache headers. The hit log was written and its URL returned
  403. Bypass requests reached the unconfigured upstream and returned 502.
- The same job verified Apache's `.htaccess` headers, expiry, Brotli, deflate
  and SetEnvIf. Redis and Memcached answered over their private Compose
  network. Docker Hub listed Linux amd64 images for PHP 7.4, 8.3 and 8.5 on
  Apache, nginx, OpenLiteSpeed and WP-CLI. It also listed the selected
  OpenLiteSpeed images for PHP 8.0 and 8.4.
- Job `807aff5515a02a72d4a51e93c25779b7` passed 300 focused tests, including
  an invocation of the CLI with a non-Git source and a synthetic remote.
- Job `daa8d52c1e4ad715c4812c387bff69c9` reached the 30-minute `sb selftest`
  deadline. The partial run exposed a snapshot-size validation order
  regression. The branch now preserves that order.
- Job `365c846cd186db448ebc99a1708c9ea5` passed 333 deployment tests and
  finished the remaining 2,068 suite tests with 45 skips. An isolated rerun of
  11 other failures from the partial run reproduced the same hosted-inventory
  failure at base commit `bd78651d` and on the staged branch. The other ten passed
  on both. The live rerun passed nginx, Apache and PHP tag checks. Docker
  address pool exhaustion blocked the sidecar rerun in that job.
- Job `81b08bd5f02730f1828388ee867e4a36` passed all four sidecar checks on
  the final staged source, including removal of both containers and their
  temporary network.

The final staged runtime revision was `2ac620911f688c6259661aa1`. The tests
ran against staged source while xspeed-dev's installed service reported
runtime revision `7ebf94cdd767a2e74e16ed7f`, from source `bd78651d`.

After integrating the branch on `b4ab8306`, job
`da067b5f8314cb797603094e7dd57299` passed 38 live nginx, Apache, and
object-cache checks and 152 focused tests. The test of the nginx authority
used a disposable instance and exercised both refusal and the grant.
