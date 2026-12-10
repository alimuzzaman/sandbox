---
id: 0010
title: An nft table inside the sandbox-rexenv namespace limits what plugin code can reach, and its units get a filesystem sandbox
status: accepted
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

# 0010: An nft table inside the sandbox-rexenv namespace limits what plugin code can reach, and its units get a filesystem sandbox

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
  7. accept TCP 80 and 443 to the box's own addresses (set `self_ips`), and
     reject everything else to them. `self_ips` is every entry of the host's
     local routing table (`ip -4 route show table local type local`:
     addresses of any scope and AnyIP prefixes) except those inside a rule 6
     range, one element per address or prefix in an interval set without
     auto-merge. Rule 6 refuses the left-out ones first, so leaving them out
     changes nothing, and it keeps Docker and Sandbox stack bridges
     (`10.201.N.1`, `172.x.0.1`; about 40 on xspeed-dev, changing daily) from
     making the set churn. A host with only such addresses gets an empty set.

  Everything else (public addresses) is accepted.
- **Chosen:** `sandbox-rexenv-netns.service` runs `load` after `lo` is up,
  with `Wants=` and `After=network-online.target` (it needs the host's
  addresses). `load` waits up to 60 s for any address other than loopback (the
  network being up, not a public address), and
  the unit has `Restart=on-failure`, `RestartSec=5`, so a slow DHCP boot does
  not leave the instance down. `ExecReload=` runs `load` again; a restart would
  delete the namespace under RexEnv's children (`KillMode=process`).
  `sandbox-rexenv-pasta.service` runs `refresh` (`load`, then `check`) as
  `ExecStartPre`, and `sandbox-rexenv.service` runs it as root
  (`ExecStartPre=+`), so neither starts without the current table, and an
  address that changed since boot is picked up at the next start instead of
  refusing it. Under systemd 255 (xspeed-dev) and 257, `ExecStartPre=+` drops `User=` but keeps the
  unit's `NetworkNamespacePath=` and its mount namespace (the private `/run`,
  so no `/run/netns`). The program therefore runs every `ip` and `nft` call
  through `nsenter --mount=/proc/1/ns/mnt --net=/proc/1/ns/net`, never in the
  namespaces it was started in.
- **Chosen:** `check` passes only when the listing's port set and both range
  sets equal the lists element by element, the deny rules come before the
  80/443 exception, the last rule carries the marker comment
  `sandbox-rexenv-egress 1` (a table from an older ruleset fails), and
  `self_ips` equals the host's addresses now (ranges nft prints, such as
  `a.b.c.7-a.b.c.9`, are read back). `systemctl reload
  sandbox-rexenv-netns.service` reloads by hand.
- **Chosen:** a filesystem sandbox on `sandbox-rexenv.service` and on the
  helper's `run` units: `NoNewPrivileges=yes`, `ProtectSystem=full`,
  `ProtectHome=tmpfs` and `BindPaths=` for each allowed root, so plugin code
  sees no home directory but the controller's `SANDBOX_HOME`, where the site
  trees live. An allowed root and its real path may hold only letters, digits
  and `._/@+-`, because `BindPaths=` splits on whitespace and `:`; the
  installer and the helper refuse anything else. A symlinked root is bound at
  its real path and at the given path, so paths Sandbox recorded either way
  keep working. Plugin sources outside the allowed roots are hidden: a plugin
  linked from `~/Sites/git/<plugin>` would vanish for nginx and PHP. The
  helper's `run` already refuses a working directory outside them;
  `link_plugins` (`sandbox/runtimes/rexenv/adapter.py`) does not check its
  sources yet, and gets that check in the adapter-wiring change.
- **Chosen:** a private `/run` (`TemporaryFileSystem=/run`) on the service and
  the `run` units; the service also gets `BindPaths=/run/sandbox-rexenv`, its
  runtime directory, which the `run` units do not need. The network namespace does not cover Unix
  sockets in the filesystem, and on xspeed-dev `/run` holds world-writable
  ones: `tailscaled.sock`, `mysqld.sock`, `.s.PGSQL.5432` (which bypass
  rule 5), systemd-resolved's varlink socket and dhcpcd's. Hiding single paths
  does not last: tailscaled's `RuntimeDirectory=` is deleted and created again
  on each restart, which detaches a mount on it in other namespaces. A
  tailscaled-style delete and recreate under systemd 257 stayed hidden. The
  namespace's `resolv.conf` bind still applies when the host's
  `/etc/resolv.conf` links into `/run`. `InaccessiblePaths=` keeps
  `/var/lib/tailscale`. Abstract sockets belong to the network namespace. The
  `run` units already had `PrivateTmp=yes`. Side effect: `/dev/log` links to
  `/run/systemd/journal/dev-log`, which is not there, so a `syslog()` call
  from plugin PHP, nginx or MariaDB is dropped without an error; stdout and
  stderr still reach the journal through descriptors systemd connects first.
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
- **Chosen:** pasta gets `--host-lo-to-ns-lo` when it accepts the option
  (`pasta --host-lo-to-ns-lo --version`; `--help` does not list it). passt
  `0.0~git20250503` (Debian 13) splices a forward from the host's loopback to
  the namespace's own address, where RexEnv's 127.0.0.1-only nginx and Mailpit
  refuse; with the option the forward reaches loopback (HTTP 200 in a
  container test). Older passt has no such option and already splices to
  loopback: xspeed-dev has `0.0~git20240220` (Ubuntu 24.04), where the probe
  fails and the option stays off. The installer prints which mode it used.
- **Chosen:** pasta gets `-4 -a 10.89.1.2 -n 24 -g 10.89.1.1`. The box's public
  address is then a remote address inside the namespace, so rule 7 applies to
  it. `10.89.0.0/24` is the xSpeed setup repo's `xs-rex` namespace; a separate
  /24 keeps the two easy to tell apart in logs.
- **Chosen:** the installer's upstream resolver is the first IPv4, non-loopback
  nameserver; with `-4` an IPv6 one would not work.
- **Chosen:** on a rerun the installer runs `load` itself (the netns unit is
  already active, so it would not load the new table), then sends SIGTERM to
  every process of `sandbox-rexenv.service` (SIGKILL after 30 s) and stops it,
  whenever the unit's cgroup still lists a process, whatever its ActiveState,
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

- The box's own addresses are read at `load`. A public address added while the
  instance runs is open on every port except the ones in rule 5 until the next
  `reload` of the netns unit or the next start of pasta or the service.
- Other local users can reach the two loopback forwards (see above).
- A box behind 1:1 NAT has no public address on an interface. Its public
  address is then an ordinary public address: whatever the box serves there is
  open to the internet anyway.
- The resolver exception is port 53 only, but on a host whose resolver is
  Tailscale's MagicDNS (100.100.100.100) or a cloud metadata resolver, that one
  tailnet or metadata address is open on 53. Port 53 to any public resolver is
  open like any public address.
- No timer re-runs `refresh` while the instance runs.
- Unix sockets outside `/run` stay visible, such as Xvfb's in the host's
  `/tmp` (Xauthority-protected) on the service, which has no `PrivateTmp`.
  Extend `INACCESSIBLE` (installer and helper) when one matters.
- A plugin source outside the allowed roots is hidden until `link_plugins`
  refuses it (see above).
- The helper's `rex` verb runs `rex` through `nsenter` and `runuser`, inside
  the network namespace but without the filesystem sandbox.

## Verification

- `tests/test_rexenv_fw.py`: rule order, ranges, ports, `self_ips` without
  denied addresses, the check (stale table, rules out of order, changed
  address, a stack bridge change, nft ranges, run from inside the
  namespace), `refresh`, and the installer wiring and unit sandbox.
- `tests/test_rexenv_helper.py`: `run` units carry the sandbox and refuse a root
  that cannot be bound.
- `tests/test_rexenv_installer.py`: the dry run installs the program and loads
  the table before pasta restarts.
- `tests/live_rexenv_acceptance.py` `NamespaceEgressTest`
  (`SANDBOX_LIVE_REXENV=1`): from inside the namespace, every host address on a
  port the host listens on for all addresses, the rule 5 ports and cloud
  metadata are refused; DNS, public HTTPS, the box's public 443 and both
  forwards answer real HTTP requests (a TCP connect alone passes even when pasta
  resets behind it); the service is active; a `run` unit sees only the allowed
  roots under `/home`; no process in the service's cgroup is older than its
  main process.
- Container test (Debian 13, passt `0.0~git20250503`): `load`, `check` from the
  host and from inside the namespace, a refused address change and its reload,
  the forward with `--host-lo-to-ns-lo` (HTTP 200), DNS and HTTPS from inside,
  and `systemd-analyze verify` on the generated units.
- systemd 257 container test (`docker run --privileged` with systemd as PID 1)
  of the installer's generated units, the installed program and a stand-in
  `rexenv`: all three units start; the forward answers 200; inside the service
  `/run` holds only its runtime directory and systemd's empty `systemd/` and
  `user/` directories, the tailscale and MySQL sockets stay
  hidden after a delete and recreate, `/home` shows only the allowed root's
  parent and the private resolver applies; a new stack bridge and then a
  restart start cleanly; added adjacent addresses heal on the next start; the
  installer's cgroup wait sees the processes and drains after SIGTERM; a `run`
  unit built by the helper sees the same private `/run` and gets HTTPS 200.

This changes a security control: it needs human review before release.

## Decision Log

- 2026-12-09: proposed with the fix for feedback `a265784198da982b7721c05630a445fc`;
  owner approved the design, review pending.
- 2026-12-09: added the boot wait and retry, the address and marker checks, and
  the filesystem sandbox, from the independent review of the xSpeed setup
  repo's `xs-rex` (I1, I4); I3 (forwards) answered above.
- 2026-12-09: fixes from the independent review of `083c8b719`: `check` reads
  the host's addresses through nsenter (it failed inside the service),
  `--host-lo-to-ns-lo`, reload instead of restart, the cgroup-based kill and
  wait, symlinked roots, hidden daemon sockets, exact set and order checks,
  and `self_ips` from the local routing table.
- 2026-12-09: fixes from the re-check of `1163c05e2`: `self_ips` leaves out
  denied ranges, pasta and the service `refresh` at start, ranges are read
  back, a private `/run` replaces per-path socket hides, `ip`/`nft` run in the
  host's mount namespace too (found in the systemd test), symlinked roots are
  bound at both paths, and the plugin-source claim is corrected.
- 2026-12-09: rollout on xspeed-dev (merge `e8ef8f157`) found two installer
  faults on a rerun. The kill wait read `ControlGroup`, which is empty once
  SIGTERM ends the main process, so it stopped the unit without waiting; it
  now reads the slice's fixed cgroup path. Start all checked that the CLI
  socket file existed, but that file outlives the old process; it now waits
  until `rex` answers. The old processes had exited before the new instance
  started, and Start all was run again by hand.
- 2026-12-09: accepted. The owner signed off ("Yes, merge + roll out") after the
  independent review and two re-checks, recorded outside the repository in
  `.scratch/sandbox/rexenv-egress/REVIEW.md`, `RECHECK.md` and `RECHECK-2.md`.
  Live on xspeed-dev, `NamespaceEgressTest` passes. The site-level live tests
  cannot create a RexEnv site yet, because the CLI never registers the rexenv
  backend; that is a separate bug.
- 2026-12-10: `sandbox-rexenv.service` also mounts an empty, read-only
  `$DATA_ROOT/.config/systemd`, so headless RexEnv no longer hands DNS to a
  user unit it cannot reach ("Failed to connect to bus" every few minutes).
  The installer creates the mount point as the service user, not root,
  because plugin code can plant symlinks in `$DATA_ROOT`. Each start now logs
  "dns: could not install the resolver agent: Read-only file system" and
  "running IN-PROCESS" once; both are expected. Reinstall to apply. A
  `rexenv-dns.service` already written stays on disk, hidden from the
  service; `--purge` removes it.
- 2026-12-10: the first release of that change quoted the bus error inside
  the double-quoted unit text, so bash ended the text early and the installer
  wrote a unit with no `ExecStart=`. The quotes are gone, `write_file` now
  refuses more than three arguments, and a test renders every unit through
  bash and checks it is whole.
