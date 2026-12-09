---
id: 0008
title: An nft table inside the sandbox-rexenv namespace limits what plugin code can reach, and its units get a filesystem sandbox
status: proposed
updated: 2026-12-09
paths:
  - tools/rexenv-helper/install-sandbox-rexenv.sh
  - tools/rexenv-helper/sandbox-rexenv-fw.py
  - tests/test_rexenv_fw.py
  - tests/test_rexenv_installer.py
  - tools/rexenv-helper/sandbox-rexenv-helper.py
  - tests/test_rexenv_helper.py
  - tests/live_rexenv_acceptance.py
  - docs/research/rexenv-runtime.md
---

# 0008: An nft table inside the sandbox-rexenv namespace limits what plugin code can reach, and its units get a filesystem sandbox

## Scope & Non-Goals

Sandbox's own RexEnv instance runs untrusted plugin PHP in network namespace
`sandbox-rexenv`. Its only way out is `pasta`. Before this change (feedback
`a265784198da982b7721c05630a445fc`):

- pasta ran `--runas 0 --config-net` with no `-a`, so the namespace took the
  host's address, and every outbound connection left the host as uid 0. Host
  rules that match by uid saw root.
- The namespace had no firewall table (research doc, grilling decision 2).
- `-T none -U none --no-map-gw` blocked only the host loopback. Plugin code
  could reach the Docker bridge gateway (instance ports are published there,
  `_port_lines(gateway=True)` in `sandbox/core/_docker.py`), tailnet addresses,
  link-local and cloud metadata, every RFC1918 range, and every port on the
  box's own addresses.

This record covers the egress boundary of that one namespace and the
filesystem view of the processes in it (the instance service and the helper's
`run` units). It does not change the helper's verbs, the sudoers line, the
forwards, the Docker runtime or Miu's RexEnv.

## Hard Constraints

- The table is the boundary: pasta opens outbound sockets as root, so host
  uid rules cannot tell the instance's traffic from root's.
- The table must exist before pasta can carry a packet out, and pasta must not
  start without it.
- DNS to the upstream resolver the installer writes into the namespace's
  `resolv.conf`, and public HTTPS (WordPress updates, licence checks), keep
  working.
- The two host-loopback forwards (`127.0.0.1:28088` to nginx 18088,
  `127.0.0.1:28025` to the Mailpit API 18025) keep working. Their replies leave
  on the namespace's `lo`.
- Every step stays safe to rerun.

## Decisions & Rejected Alternatives

- **Chosen:** `tools/rexenv-helper/sandbox-rexenv-fw.py`, installed root-owned
  as `/usr/local/libexec/sandbox-rexenv-fw` and named in no sudoers line. `load`
  replaces table `inet sandbox_rexenv` in the namespace in one nft transaction.
  Its output chain, in order:
  1. accept `lo` (the instance's own services and the forwards' replies);
  2. accept established and related;
  3. reject all IPv6;
  4. accept UDP and TCP 53 to the upstream resolver only;
  5. reset TCP to ports 2375-2376, 3306, 5432, 6379, 13306-13307, 18100-18199
     and 23000-23999 on any address;
  6. reject `0.0.0.0/8`, `10.0.0.0/8`, `100.64.0.0/10`, `127.0.0.0/8`,
     `169.254.0.0/16`, `172.16.0.0/12`, `192.0.0.0/24`, `192.0.2.0/24`,
     `192.168.0.0/16`, `198.18.0.0/15` and `224.0.0.0/3`;
  7. accept TCP 80 and 443 to the box's own global IPv4 addresses, and reject
     everything else to them.

  Everything else (public addresses) is accepted.
- **Chosen:** `sandbox-rexenv-netns.service` runs `load` after `lo` is up,
  with `Wants=` and `After=network-online.target` (it needs the host's
  addresses). `load` waits up to 60 s for a global IPv4 address, and the unit
  has `Restart=on-failure`, `RestartSec=5`, so a slow DHCP boot does not leave
  the instance down. `sandbox-rexenv-pasta.service` runs `check` as
  `ExecStartPre`, and `sandbox-rexenv.service` runs it as root
  (`ExecStartPre=+`), so neither starts without the table.
- **Chosen:** `check` passes only when the listing has every denied range and
  port, the 80/443 exception, the marker comment `sandbox-rexenv-egress 1` on
  the last rule (a table from an older ruleset fails), and `self_ips` equal to
  the host's global IPv4 addresses now. A changed address fails closed at the
  next start; restarting the netns unit reloads.
- **Chosen:** a filesystem sandbox on `sandbox-rexenv.service` and on the
  helper's `run` units: `NoNewPrivileges=yes`, `ProtectSystem=full`,
  `ProtectHome=tmpfs` and `BindPaths=` for each allowed root, so plugin code
  sees no home directory but the controller's `SANDBOX_HOME`, where the site
  trees live. An allowed root's real path may hold only letters, digits and
  `._/@+-`, because `BindPaths=` splits on whitespace; the installer and the
  helper refuse anything else. The `run` units already had `PrivateTmp=yes`.
- **Rejected:** `PrivateTmp=yes` on `sandbox-rexenv.service`. With
  `KillMode=process`, nginx, PHP-FPM and MariaDB outlive a restart of
  `rexenv --headless`, and systemd deletes the old private `/tmp` under them.
- **Rejected:** `RestrictSUIDSGID=yes`. Sandbox gives the site trees setgid
  directories; the setting's effect on files created there was not tested, and
  `NoNewPrivileges=yes` already stops a setuid file from raising this
  service's privileges.
- **Chosen:** keep both forwards. Sandbox uses `127.0.0.1:28088`
  (`sandbox/runtimes/rexenv/binding.py`, `HOST_HTTP_PORT`, the front door and
  canonical URLs) and `127.0.0.1:28025` (`sandbox/runtimes/rexenv/data.py`,
  `DEFAULT_MAILPIT_URL`, `sb mail`). Like the Docker runtime's loopback-only
  ports (`_port_lines`), any local user can connect to them; on a shared host
  the host firewall should limit them by uid (on xspeed-dev, the setup repo's
  `xs_hub` table).
- **Chosen:** pasta gets `-4 -a 10.89.1.2 -n 24 -g 10.89.1.1`. The box's public
  address is then a remote address inside the namespace, so rule 7 applies to
  it. `10.89.0.0/24` is the xSpeed setup repo's `xs-rex` namespace; a separate
  /24 keeps the two easy to tell apart in logs.
- **Chosen:** the installer's upstream resolver is the first IPv4, non-loopback
  nameserver; with `-4` an IPv6 one would not work.
- **Chosen:** on a rerun the installer runs `load` itself (the netns unit is
  already active, so it would not load the new table), then sends SIGTERM to
  every process of `sandbox-rexenv.service` (SIGKILL after 30 s) and stops it,
  restarts pasta, starts the service and runs Start all. With
  `KillMode=process`, RexEnv's nginx, PHP-FPM and MariaDB would otherwise
  outlive the restart with the old unit's filesystem view. The pasta restart
  applies the new flags and drops every flow pasta carried before the table.
  A rerun on a running instance is therefore a short outage of every
  sandbox-rex site.
- **Rejected:** host-side rules matching the instance's uid, because pasta's
  sockets belong to root.
- **Rejected:** pasta without `--runas 0`: the slice 0 pilot found it cannot
  enter the named namespace otherwise.
- **Rejected:** an allow-list of public hosts. WordPress, plugins and Composer
  reach many hosts; the risk is internal services, not the public internet.

## Known Limits

- The box's own addresses are read once at `load`. A public address added while
  the instance runs is open on every port except the ones in rule 5 until the
  netns unit restarts; `check` only catches the change at the next start.
- Other local users can reach the two loopback forwards (see above).
- A box behind 1:1 NAT has no public address on an interface. Its public
  address is then an ordinary public address: whatever the box serves there is
  open to the internet anyway.
- The resolver exception is port 53 only, even when the resolver sits in a
  private or link-local range.

## Verification

- `tests/test_rexenv_fw.py`: rule order, ranges, ports, the check (stale table,
  changed address), and the installer wiring and unit sandbox.
- `tests/test_rexenv_helper.py`: `run` units carry the sandbox and refuse a root
  that cannot be bound.
- `tests/test_rexenv_installer.py`: the dry run installs the program and loads
  the table before pasta restarts.
- `tests/live_rexenv_acceptance.py` `NamespaceEgressTest`
  (`SANDBOX_LIVE_REXENV=1`): from inside the namespace, every host address on a
  port the host listens on for all addresses, the rule 5 ports and cloud
  metadata are refused; DNS, public HTTPS, the box's public 443 and both
  forwards work; a `run` unit sees only the allowed roots under `/home`; no
  process in the service's cgroup is older than its main process.

This changes a security control: it needs human review before release.

## Decision Log

- 2026-12-09: proposed with the fix for feedback `a265784198da982b7721c05630a445fc`;
  owner approved the design, review pending.
- 2026-12-09: added the boot wait and retry, the address and marker checks, and
  the filesystem sandbox, from the independent review of the xSpeed setup
  repo's `xs-rex` (I1, I4); I3 (forwards) answered above.
