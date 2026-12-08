# RexEnv Slice 0 Live Pilot Evidence (`xspeed-dev`)

- **Date:** 2026-12-08
- **Host:** `xspeed-dev` (Ubuntu 24.04 headless, co-resident with `miu.service` and `rexenv-headless.service`)
- **Installer revision:** `83632684d` (`tools/rexenv-helper/install-sandbox-rexenv.sh`)
- **RexEnv package:** `/home/alim/rexenv-runtimes-out/httpd-linux-xs1/deploy-fc55cca6/rexenv_0.9.7_amd64.deb`
  - `.deb` SHA-256: `9ad0b9c30d428ebf21301c64c2c830436ada0e2c8fa1a261fdf2a685f736de51`
  - Extracted `/opt/sandbox-rexenv/9ad0b9c30d428ebf/usr/bin/rex` and `rexenv` matched host `/usr/bin/rex` and `/usr/bin/rexenv` byte-for-byte.
- **Installed units (active and enabled):**
  - `sandbox-rexenv.slice` (`MemoryHigh=3G` / `3221225472`, `MemoryMax=4G` / `4294967296`, `TasksMax=4096`)
  - `sandbox-rexenv-netns.service` (netns `sandbox-rexenv`)
  - `sandbox-rexenv-pasta.service` (`pasta --runas 0`, `-D 1.1.1.1`, `-T none -U none -u none`, forwards `127.0.0.1:28088 -> 18088`, `127.0.0.1:28025 -> 18025`)
  - `sandbox-rexenv.service` (`User=sandbox-rex`, `edge_http_port=28180`, `edge_https_port=28543`, `app_update_auto_check=false`)
  - Helper: `/usr/local/libexec/sandbox-rexenv-helper` + `/etc/sandbox-rexenv/helper.json` + `/etc/sudoers.d/sandbox-rexenv`

## Real Host Findings Fixed During Slice 0

1. **`/usr/local/libexec` missing on Ubuntu 24.04 (`feebc2f0e`):** Changed `install` to `install -D` for `$HELPER_DEST`.
2. **`pasta` privilege drop & netns attachment (`feebc2f0e`):** `pasta` drops to `nobody` by default when started as root, failing to enter `/run/netns/sandbox-rexenv` with `EPERM`. Added `--runas 0`.
3. **DNS inside `sandbox-rexenv` netns (`511da49c6`):** Host `/etc/resolv.conf` uses `systemd-resolved` stub `127.0.0.53`, and `pasta --dns-forward 169.254.1.1` timed out inside the netns. Auto-detecting non-loopback host upstream DNS (`/run/systemd/resolve/resolv.conf` -> `1.1.1.1`) and writing it to `/etc/sandbox-rexenv/resolv.conf` + `/etc/netns/sandbox-rexenv/resolv.conf` gave immediate outbound DNS + HTTPS (`https://wordpress.org/` -> `HTTP/2 200`).
4. **Preventing `rex site create` from touching host resolver (`ad25fde2e`, `d77e72a13`, `83632684d`):**
   - RexEnv's `LinuxDns::verdict` checks `/etc/rexenv/dns.d/rex` for `nameserver 127.0.0.1\nport 15353\n`, then runs `which("resolvectl")` (which checks `Path::is_file()`, so `InaccessiblePaths` mode `0000` still matched).
   - Binding `/dev/null` (a character device, `is_file() == false`) over `/usr/bin/resolvectl` plus our private `/etc/sandbox-rexenv/etc-rexenv/dns.d/rex` and `/etc/sandbox-rexenv/usr-local-lib-rexenv/dns-route.sh` made `LinuxDns` report `resolverInstalled: true` without touching Miu, `rexenv0`, or host `systemd-resolved`.

## Pilot Verification Results

| Check | Result |
|---|---|
| Clean boot beside Miu (`miu.service`, `rexenv-headless.service`, `rexenv-dns-route.service`) | All `active`; `miu.slice/memory.events`: `high 0`, `oom 0`, `oom_kill 0` |
| Helper refuses instance-wide commands (`rex stop`) | Refused (`sandbox-rexenv-helper: rex stop acts on the whole instance`) |
| Transient `run` unit identity & isolation | `uid=993 (sandbox-rex)`; host Miu MariaDB `127.0.0.1:13307` refused (`ECONNREFUSED`) before `sandbox-rexenv` MariaDB started |
| Unknown `Host` on `127.0.0.1:28088` | HTTP `421` |
| Mailpit API forward `127.0.0.1:28025/api/v1/messages` | HTTP `200` |
| `rex site create sb-slice0-pilot.rex --type wordpress --php 8.3 --db mariadb --server nginx --path ...` | Succeeded in `<1s` (`id: fea437ce-c976-439e-98b6-de4fc0007908`) |
| `rex site domains --add-alias slice0-pilot.localhost` + `wp core download/config/db create/install` | `wp core install` completed in `1s` (using RexEnv's bundled PHP `8.3.36` + MySQL client via `--path`) |
| Live WordPress HTTP (`http://slice0-pilot.localhost:28088/`) | `HTTP/1.1 200 OK`, `<title>Sandbox RexEnv Pilot</title>`, `Server: nginx/1.30.4`, `X-Powered-By: PHP/8.3.36` |
| Live WordPress REST API (`?rest_route=/`) | `HTTP 200` in `0.071s` |
| `wp core version` inside `sandbox-rexenv-helper run` | `7.1.5` |
| Cleanup (`rex site delete --yes` + remove `wp_dir`) | `{"deleted": true}`, `sites: []`, directory removed |

## Follow-Up Findings for Slice 6 (`SANDBOX_LIVE_REXENV=1`)

1. **`rex site create --path <dir>` adopts the directory as-is (`docrootManaged: false`, `status: stopped`, `dbCreated: null`):** It does not download WordPress into an empty `--path` folder or auto-start the site/MariaDB. `RexEnvBackend.create()` should ensure MariaDB is started, run `wp core download` + `wp config create` + `wp db create` + `wp core install` when `wp-load.php` is absent, and call `rex site start`.
2. **Bundled PHP/DB `PATH` in `sandbox-rexenv-helper run`:** Ubuntu's system `/usr/bin/php` lacks `mysqli`. Passing `--path /var/lib/sandbox-rexenv/.local/share/rexenv/bin/php-<ver>` and `.../mysql-*/bin` (or auto-prepending them in `execution.py` / helper) lets `wp` run against RexEnv's exact bundled PHP 8.3.36 and MySQL/MariaDB clients.
3. **Default runtime:** `defaults.wordpressRuntime` in `xspeed-dev`'s `sandbox.local.yml` was intentionally NOT flipped yet during Slice 0; existing Docker workloads remain unchanged until the follow-up above and `SANDBOX_LIVE_REXENV=1` pass.
