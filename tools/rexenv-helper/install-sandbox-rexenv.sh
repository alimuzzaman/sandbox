#!/usr/bin/env bash
# Install Sandbox's own RexEnv instance (docs/research/rexenv-runtime.md, section 5).
#
#   sudo tools/rexenv-helper/install-sandbox-rexenv.sh \
#     --deb /path/rexenv_<version>_amd64.deb --deb-sha256 <hex> \
#     --controller-user <sandbox user> --allowed-root <SANDBOX_HOME> [--set-default] [--apply]
#
# Without --apply it prints what it would do and changes nothing. Every step is
# safe to rerun. It never touches another RexEnv instance: no host-wide
# rexenv-headless/rexenv-edge units, no /etc/sudoers.d/rexenv-headless, no
# other user's data.
# The namespace's egress table (sandbox-rexenv-fw) loads before pasta starts
# (docs/decisions/0010-rexenv-namespace-egress.md).
#
# Rollback: --uninstall --apply removes the units, helper, sudoers line and
# /opt and /etc trees. It keeps the data root, the sandbox-rex user and group,
# the controller's membership in that group and the group's traversal ACLs on
# the allowed roots, so a reinstall finds its sites. Add --purge to remove
# those too (pass --allowed-root again if /etc/sandbox-rexenv/helper.json is gone).
set -euo pipefail

USER_NAME=sandbox-rex
DATA_ROOT=/var/lib/sandbox-rexenv
OPT_ROOT=/opt/sandbox-rexenv
ETC_ROOT=/etc/sandbox-rexenv
NETNS=sandbox-rexenv
SLICE=sandbox-rexenv.slice
HELPER_DEST=/usr/local/libexec/sandbox-rexenv-helper
FW_DEST=/usr/local/libexec/sandbox-rexenv-fw
SUDOERS=/etc/sudoers.d/sandbox-rexenv
UNIT_DIR=/etc/systemd/system
HTTP_FORWARD=28088   # host 127.0.0.1 -> namespace nginx 18088
MAIL_FORWARD=28025   # host 127.0.0.1 -> namespace Mailpit API 18025
EDGE_HTTP=28180
EDGE_HTTPS=28543
MEMORY_HIGH=3G
MEMORY_MAX=4G
TASKS_MAX=4096
NS_DNS=169.254.1.1   # pasta answers DNS here with the host's resolver
NS_ADDR=10.89.1.2    # the namespace's own private address (pasta -a), so the
NS_GW=10.89.1.1      # box's public address is a remote one inside it

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
DEB= DEB_SHA= CONTROLLER= SET_DEFAULT=0 APPLY=0 UNINSTALL=0 PURGE=0
ALLOWED_ROOTS=()

die() { echo "install-sandbox-rexenv: $*" >&2; exit 1; }
say() { echo "-- $*"; }
run() {
  if [[ $APPLY == 1 ]]; then "$@"; else printf 'would run:'; printf ' %q' "$@"; echo; fi
}
write_file() {  # write_file PATH MODE CONTENT
  # More than three arguments means a stray double quote ended CONTENT early;
  # refuse rather than install a truncated unit (2026-12-10).
  [[ $# -eq 3 ]] || die "write_file ${1:-}: expected 3 arguments, got $#; check the quoting"
  local path=$1 mode=$2 content=$3
  if [[ $APPLY != 1 ]]; then echo "would write $path ($mode)"; return; fi
  local tmp; tmp=$(mktemp "$path.XXXXXX")
  printf '%s\n' "$content" >"$tmp"
  chmod "$mode" "$tmp"
  mv -f "$tmp" "$path"
}

while [[ $# -gt 0 ]]; do
  case $1 in
    --deb) DEB=$2; shift 2 ;;
    --deb-sha256) DEB_SHA=$2; shift 2 ;;
    --controller-user) CONTROLLER=$2; shift 2 ;;
    --allowed-root) ALLOWED_ROOTS+=("$2"); shift 2 ;;
    --set-default) SET_DEFAULT=1; shift ;;
    --apply) APPLY=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    --purge) PURGE=1; shift ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    *) die "unknown option $1" ;;
  esac
done

[[ $(uname -s) == Linux ]] || die "Linux only"
[[ $APPLY != 1 || $EUID == 0 ]] || die "--apply must run as root"
command -v systemctl >/dev/null || die "systemd is required"
command -v python3 >/dev/null || die "python3 is required"

# Allowed roots recorded in helper.json, NUL-separated (for --purge).
recorded_roots() {
  [[ -f $ETC_ROOT/helper.json ]] || return 0
  python3 -I -c 'import json, sys
for root in json.load(open(sys.argv[1]))["allowed_roots"]:
    if isinstance(root, str) and root.startswith("/") and "\0" not in root:
        sys.stdout.write(root + "\0")' "$ETC_ROOT/helper.json" || true
}

uninstall() {
  local roots=(${ALLOWED_ROOTS[@]+"${ALLOWED_ROOTS[@]}"}) root path
  if [[ $PURGE == 1 ]]; then
    while IFS= read -r -d '' root; do roots+=("$root"); done < <(recorded_roots)
  fi
  for root in ${roots[@]+"${roots[@]}"}; do
    [[ $root == /* ]] || die "allowed root $root must be an absolute path"
  done
  for unit in sandbox-rexenv.service sandbox-rexenv-pasta.service sandbox-rexenv-netns.service; do
    run systemctl disable --now "$unit" || true
  done
  run rm -f "$UNIT_DIR/sandbox-rexenv.service" "$UNIT_DIR/sandbox-rexenv-pasta.service" \
    "$UNIT_DIR/sandbox-rexenv-netns.service" "$UNIT_DIR/$SLICE" "$SUDOERS" "$HELPER_DEST" "$FW_DEST"
  run systemctl daemon-reload
  run rm -rf "$OPT_ROOT" "$ETC_ROOT"
  if [[ $PURGE == 1 ]]; then
    # Drop the traversal entries the installer added, while the group name
    # still resolves; a stale numeric entry would pass to a reused gid.
    for root in ${roots[@]+"${roots[@]}"}; do
      path=$root
      while [[ $path != / ]]; do run setfacl -x "g:$USER_NAME" "$path" || true; path=$(dirname "$path"); done
    done
    [[ ${#roots[@]} -gt 0 ]] || say "no allowed roots known: pass --allowed-root to remove their ACL entries"
    run rm -rf "$DATA_ROOT"
    # Deleting the group also ends the controller's membership in it.
    if id "$USER_NAME" >/dev/null 2>&1; then run userdel "$USER_NAME"; fi
    if getent group "$USER_NAME" >/dev/null 2>&1; then run groupdel "$USER_NAME"; fi
  else
    say "kept $DATA_ROOT, user and group $USER_NAME, the controller's membership in it and its traversal ACLs (add --purge to remove them)"
  fi
  say "the defaults.wordpressRuntime line in the controller's sandbox.local.yml is left for its owner"
}

if [[ $UNINSTALL == 1 ]]; then uninstall; exit 0; fi

[[ -n $DEB && -f $DEB ]] || die "--deb must name the RexEnv .deb"
[[ $DEB_SHA =~ ^[0-9a-f]{64}$ ]] || die "--deb-sha256 must be the package's SHA-256"
[[ -n $CONTROLLER ]] && id "$CONTROLLER" >/dev/null 2>&1 || die "--controller-user must be an existing user"
[[ ${#ALLOWED_ROOTS[@]} -gt 0 ]] || die "--allowed-root is required (the controller's SANDBOX_HOME)"
BIND_ROOTS=
for root in "${ALLOWED_ROOTS[@]}"; do
  [[ $root == /* && -d $root ]] || die "allowed root $root must be an existing absolute directory"
  # It goes into BindPaths=, which splits on whitespace and on ':'. A
  # symlinked root is bound at its real path and at the path Sandbox records.
  resolved=$(realpath -e "$root")
  for path in "$root" "$resolved"; do
    [[ $path =~ ^/[A-Za-z0-9._/@+-]*$ ]] || die "allowed root $path may hold only letters, digits and ._/@+-"
  done
  bind=$resolved
  [[ $resolved == "${root%/}" ]] || bind="$resolved $resolved:${root%/}"
  BIND_ROOTS+="${BIND_ROOTS:+ }$bind"
done
actual=$(sha256sum "$DEB" | cut -d' ' -f1)
[[ $actual == "$DEB_SHA" ]] || die "package hash $actual does not match --deb-sha256"
# pasta (passt package) for the namespace; Xvfb and xauth for `rexenv --headless`.
for tool in pasta:passt nft:nftables Xvfb:xvfb xauth:xauth nsenter:util-linux; do
  if ! command -v "${tool%%:*}" >/dev/null; then
    [[ $APPLY != 1 ]] || die "${tool%%:*} is required (package ${tool#*:})"
    say "${tool%%:*} is missing: install package ${tool#*:} before --apply"
  fi
done
[[ $APPLY != 1 ]] || command -v setfacl >/dev/null || die "setfacl (acl package) is required"
for port in "$HTTP_FORWARD" "$MAIL_FORWARD"; do
  if ss -Hltn "sport = :$port" 2>/dev/null | grep -q .; then
    systemctl is-active --quiet sandbox-rexenv-pasta.service || die "port $port is already in use"
  fi
done

BUILD=${DEB_SHA:0:16}
# Host daemon state outside /run that plugin code must not reach ('-': skip a
# missing one); /run itself is private (TemporaryFileSystem=/run below).
# Keep in step with INACCESSIBLE in sandbox-rexenv-helper.py.
INACCESSIBLE="-/var/lib/tailscale"
INSTALL_DIR=$OPT_ROOT/$BUILD
REX=$OPT_ROOT/current/usr/bin/rex
REXENV=$OPT_ROOT/current/usr/bin/rexenv
CLI_SOCKET=$DATA_ROOT/.local/share/rexenv/config/rexenv-cli.sock
PASTA=$(command -v pasta || echo /usr/bin/pasta)
# Newer passt splices a forward from the host's loopback to the namespace's
# own address unless told otherwise; RexEnv's nginx and Mailpit listen on
# 127.0.0.1 only. Older passt has no such option and splices to loopback.
# --help does not list it, so ask pasta whether it accepts it.
PASTA_LO=
if "$PASTA" --host-lo-to-ns-lo --version >/dev/null 2>&1; then PASTA_LO=--host-lo-to-ns-lo; fi
if [[ -n $PASTA_LO ]]; then
  say "pasta accepts --host-lo-to-ns-lo: the forwards use it"
else
  say "pasta has no --host-lo-to-ns-lo: older passt already forwards to the namespace's loopback"
fi
CONTROLLER_HOME=$(getent passwd "$CONTROLLER" | cut -d: -f6)
# The first IPv4, non-loopback nameserver in the first file that has one. No
# pipe into head: under pipefail a second writer's SIGPIPE would end the
# installer with 141 and no message.
first_upstream_dns() {
  local f found
  for f in "$@"; do
    [[ -r $f ]] || continue
    found=$(awk '/^nameserver[[:space:]]+/ { if ($2 ~ /^[0-9.]+$/ && $2 !~ /^127\./) { print $2; exit } }' "$f")
    if [[ -n $found ]]; then echo "$found"; return 0; fi
  done
  return 0
}
UPSTREAM_DNS=$(first_upstream_dns /run/systemd/resolve/resolv.conf /etc/resolv.conf)
UPSTREAM_DNS=${UPSTREAM_DNS:-1.1.1.1}

say "user and group $USER_NAME"
if ! id "$USER_NAME" >/dev/null 2>&1; then
  run useradd --system --user-group --home-dir "$DATA_ROOT" --shell /usr/sbin/nologin "$USER_NAME"
fi
run usermod -aG "$USER_NAME" "$CONTROLLER"

say "data root $DATA_ROOT"
run install -d -o "$USER_NAME" -g "$USER_NAME" -m 2770 "$DATA_ROOT"
# Mount point for the unit's empty, read-only ~/.config/systemd. Created as
# the service user, never root: plugin code can write $DATA_ROOT, so a planted
# symlink there must not lead a root mkdir or chown anywhere.
run runuser -u "$USER_NAME" -- mkdir -p -m 0700 "$DATA_ROOT/.config/systemd"
run install -d -o root -g root -m 0755 "$ETC_ROOT" "$OPT_ROOT"

say "RexEnv build $BUILD into $INSTALL_DIR"
if [[ ! -x $INSTALL_DIR/usr/bin/rex ]]; then
  run install -d -o root -g root -m 0755 "$INSTALL_DIR"
  # Extract only: the package's postinst (host-wide units, /usr/local/bin/rex) never runs.
  run dpkg-deb -x "$DEB" "$INSTALL_DIR"
fi
if [[ $APPLY == 1 ]]; then
  for binary in rexenv rex; do
    [[ -x $INSTALL_DIR/usr/bin/$binary ]] || die "package has no usr/bin/$binary"
  done
fi
run ln -sfn "$BUILD" "$OPT_ROOT/current"

# Sandbox itself gives each site's wp_dir and deploy trees group $USER_NAME,
# setgid and a default ACL when it creates the site (the controller owns them
# and is in the group, so no root is needed). Here only traversal is granted.
say "traversal (x) for $USER_NAME on the allowed roots and their parents"
for root in "${ALLOWED_ROOTS[@]}"; do
  path=$root
  while [[ $path != / ]]; do run setfacl -m "g:$USER_NAME:x" "$path"; path=$(dirname "$path"); done
done

say "slice $SLICE"
write_file "$UNIT_DIR/$SLICE" 0644 "[Unit]
Description=Sandbox RexEnv instance
[Slice]
MemoryAccounting=yes
MemoryHigh=$MEMORY_HIGH
MemoryMax=$MEMORY_MAX
TasksMax=$TASKS_MAX"

say "network namespace $NETNS, its egress table and pasta forwards"
# The egress table (sandbox-rexenv-fw, decision 0010) loads here, before pasta
# can carry a packet out. It needs the host's global addresses, hence
# network-online, and load waits up to 60s for one; a DHCP box that is slower
# still gets another try through Restart=.
write_file "$UNIT_DIR/sandbox-rexenv-netns.service" 0644 "[Unit]
Description=Sandbox RexEnv network namespace and egress table
Wants=network-online.target
After=network-online.target
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=-/usr/sbin/ip netns add $NETNS
ExecStart=/usr/sbin/ip -n $NETNS link set lo up
ExecStart=$FW_DEST load
# Reload replaces the table only. A restart would delete the namespace under
# RexEnv's nginx, PHP-FPM and MariaDB, which outlive their unit (KillMode=process).
ExecReload=$FW_DEST load
ExecStop=/usr/sbin/ip netns delete $NETNS
Restart=on-failure
RestartSec=5
[Install]
WantedBy=multi-user.target"
# -T/-U none: nothing in the namespace reaches the host's loopback, where
# 127.0.0.1:13306/13307 belong to other RexEnv instances. --no-map-gw keeps the
# gateway address from mapping to the host either. -a/-n/-g: a private
# address of its own, so the box's public address is a remote one inside the
# namespace. pasta runs as root, so host rules that match by uid see root:
# the namespace's table is the boundary, and pasta refuses to start without it.
write_file "$UNIT_DIR/sandbox-rexenv-pasta.service" 0644 "[Unit]
Description=Sandbox RexEnv namespace networking (pasta)
Requires=sandbox-rexenv-netns.service
After=sandbox-rexenv-netns.service network-online.target
[Service]
Type=simple
# refresh = load, then check: an address that changed since boot is picked up.
ExecStartPre=$FW_DEST refresh
ExecStart=$PASTA --runas 0 --foreground --config-net --quiet -4 --no-map-gw -a $NS_ADDR -n 24 -g $NS_GW -D $UPSTREAM_DNS -T none -U none -u none${PASTA_LO:+ $PASTA_LO} -t 127.0.0.1/$HTTP_FORWARD:18088 -t 127.0.0.1/$MAIL_FORWARD:18025 --netns /run/netns/$NETNS
Restart=on-failure
[Install]
WantedBy=multi-user.target"
# The service sees this directory as /etc/rexenv, not the host's. RexEnv
# installs a host-wide resolver (/etc/rexenv/dns.d/<tld>, rexenv-dns-route)
# when that file is absent, which needs root and fails headless; Sandbox
# reaches its sites through the forwards, not .rex names. Slice 0 checks this
# is enough; if not, the fork gets a "caller owns ingress" switch.
run install -d -o root -g root -m 0755 "$ETC_ROOT/etc-rexenv/dns.d" "$ETC_ROOT/usr-local-lib-rexenv"
write_file "$ETC_ROOT/etc-rexenv/dns.d/rex" 0644 "nameserver 127.0.0.1
port 15353"
write_file "$ETC_ROOT/usr-local-lib-rexenv/dns-route.sh" 0755 '#!/bin/sh
# Managed by rexenv - routes the TLDs under /etc/rexenv/dns.d to its local resolver through the
# dummy link rexenv0 (link-scoped routing domains, no default route). Do not edit.
set -e
/sbin/ip link show rexenv0 >/dev/null 2>&1 || /sbin/ip link add rexenv0 type dummy
/sbin/ip link set rexenv0 up
/sbin/ip addr replace 192.0.2.53/32 dev rexenv0
/bin/udevadm settle --timeout=5 2>/dev/null || true
i=0; until /usr/bin/resolvectl status rexenv0 >/dev/null 2>&1 || [ $i -ge 50 ]; do i=$((i+1)); sleep 0.1; done
D=""
for f in /etc/rexenv/dns.d/*; do
  [ -f "$f" ] || continue
  n=$(/usr/bin/basename "$f")
  case "$n" in *[!a-z]*) continue;; esac
  D="$D ~$n"
done
t=0
while [ $t -lt 3 ]; do
  t=$((t+1))
  /usr/bin/resolvectl dns rexenv0 127.0.0.1:15353
  /usr/bin/resolvectl domain rexenv0 $D
  /usr/bin/resolvectl default-route rexenv0 no
  sleep 0.3
  if /usr/bin/resolvectl dns rexenv0 2>/dev/null | /bin/grep -q 127.0.0.1:15353; then break; fi
  echo "rexenv: rexenv0 lost its DNS server right after it was set (try $t) - setting it again" >&2
done
/usr/bin/resolvectl flush-caches'
write_file "$ETC_ROOT/resolv.conf" 0644 "# Host upstream resolver reached via pasta outbound NAT
nameserver $UPSTREAM_DNS"
run install -d -o root -g root -m 0755 "/etc/netns/$NETNS"
write_file "/etc/netns/$NETNS/resolv.conf" 0644 "# Host upstream resolver reached via pasta outbound NAT
nameserver $UPSTREAM_DNS"

say "service sandbox-rexenv.service (edge ports $EDGE_HTTP/$EDGE_HTTPS)"
write_file "$UNIT_DIR/sandbox-rexenv.service" 0644 "[Unit]
Description=Sandbox RexEnv instance
Requires=sandbox-rexenv-pasta.service
After=sandbox-rexenv-pasta.service
[Service]
User=$USER_NAME
Group=$USER_NAME
Slice=$SLICE
NetworkNamespacePath=/run/netns/$NETNS
# Bind /dev/null (S_IFCHR, not is_file()) over /usr/bin/resolvectl so LinuxDns's
# which("resolvectl") returns None and trusts our private dns.d/rex + dns-route.sh
# without touching the host's systemd-resolved or rexenv0 link.
BindReadOnlyPaths=$ETC_ROOT/resolv.conf:/etc/resolv.conf $ETC_ROOT/etc-rexenv:/etc/rexenv $ETC_ROOT/usr-local-lib-rexenv:/usr/local/lib/rexenv /dev/null:/usr/bin/resolvectl
# Hides the host-wide rexenv-edge.service, which RexEnv would treat as its own edge.
TemporaryFileSystem=/etc/systemd/system:ro
# Hides the user units too: headless RexEnv that finds
# ~/.config/systemd/user/rexenv-dns.service hands DNS to that unit, which has
# no user bus here, and logs a bus connection failure every few minutes.
# With the directory empty and read-only it keeps DNS in process.
TemporaryFileSystem=$DATA_ROOT/.config/systemd:ro
RuntimeDirectory=sandbox-rexenv
RuntimeDirectoryMode=0750
Environment=HOME=$DATA_ROOT XDG_RUNTIME_DIR=/run/sandbox-rexenv
UMask=0002
KillMode=process
# Filesystem sandbox (decision 0010): no privilege gain through setuid, /usr
# and /etc read-only, and no home directory but the allowed roots, where the
# site trees live. No PrivateTmp: with KillMode=process, nginx, PHP-FPM and
# MariaDB outlive a restart, and systemd would delete their /tmp under them.
NoNewPrivileges=yes
ProtectSystem=full
ProtectHome=tmpfs
BindPaths=$BIND_ROOTS
# The network namespace does not cover Unix sockets in the filesystem. A
# private /run hides every host daemon's (tailscaled, MariaDB, PostgreSQL,
# Docker, systemd-resolved): hiding single paths does not last, because a
# daemon's RuntimeDirectory is deleted and created again on each restart.
TemporaryFileSystem=/run
BindPaths=/run/sandbox-rexenv
InaccessiblePaths=$INACCESSIBLE
# As root, before RexEnv: the namespace's egress table is loaded and current.
ExecStartPre=+$FW_DEST refresh
ExecStart=$REXENV --headless
Restart=on-failure
[Install]
WantedBy=multi-user.target"

say "helper $HELPER_DEST, egress table $FW_DEST and sudoers $SUDOERS"
run install -D -o root -g root -m 0755 "$HERE/sandbox-rexenv-helper.py" "$HELPER_DEST"
# Root only: no sudoers line names it.
run install -D -o root -g root -m 0755 "$HERE/sandbox-rexenv-fw.py" "$FW_DEST"
# Values go in as argv and come out through json.dumps, so a quote, backslash
# or newline in a user name or path cannot change the JSON.
helper_json=$(python3 -I - "$USER_NAME" "$DATA_ROOT" "$REX" "$NETNS" "$SLICE" \
  "$ETC_ROOT/resolv.conf" "$CONTROLLER" "$OPT_ROOT" "$BUILD" \
  "$EDGE_HTTP" "$EDGE_HTTPS" "$HTTP_FORWARD" "$MAIL_FORWARD" "${ALLOWED_ROOTS[@]}" <<'HELPER_JSON'
import json
import sys

(user, home, rex, netns, slice_, resolv_conf, controller, opt_root, build,
 edge_http, edge_https, http_forward, mail_forward) = sys.argv[1:14]
print(json.dumps({
    "user": user, "group": user, "home": home, "rex": rex, "netns": netns,
    "slice": slice_, "resolv_conf": resolv_conf, "runtime_dir": "/run/sandbox-rexenv",
    "controller_user": controller, "allowed_roots": sys.argv[14:],
    "tool_roots": [opt_root], "build": build,
    "edge_ports": {"http": int(edge_http), "https": int(edge_https)},
    "forwards": {"http": int(http_forward), "mail_api": int(mail_forward)},
}, indent=1))
HELPER_JSON
)
write_file "$ETC_ROOT/helper.json" 0644 "$helper_json"
line="$CONTROLLER ALL=(root) NOPASSWD: $HELPER_DEST"
if [[ $APPLY == 1 ]]; then
  tmp=$(mktemp)
  echo "$line" >"$tmp"
  visudo -cf "$tmp" >/dev/null || { rm -f "$tmp"; die "sudoers line failed visudo"; }
  install -o root -g root -m 0440 "$tmp" "$SUDOERS"
  rm -f "$tmp"
else
  echo "would write $SUDOERS: $line"
fi

run systemctl daemon-reload
run systemctl enable --now sandbox-rexenv-netns.service
# On a rerun the netns unit is already active and does not run again: load the
# table here too (one nft transaction, safe to repeat).
run "$FW_DEST" load
# A rerun also stops every process of the running instance. With
# KillMode=process, RexEnv's nginx, PHP-FPM and MariaDB outlive a restart and
# would keep the old unit's filesystem view; Start all below brings the sites
# back under the current one.
# The unit's cgroup decides, not ActiveState: a failed or restarting unit can
# still hold them. The path is fixed by the slice name: ControlGroup reads
# empty once the unit is inactive, which happens as soon as SIGTERM ends the
# main process while its children still run. cgroupfs files report size 0,
# so read their content.
INSTANCE_CGROUP=/sys/fs/cgroup/sandbox.slice/sandbox-rexenv.slice/sandbox-rexenv.service
instance_has_processes() {
  grep -q . "$INSTANCE_CGROUP/cgroup.procs" 2>/dev/null
}
if [[ $APPLY != 1 ]] || instance_has_processes; then
  say "stopping every process of the instance"
  run systemctl kill --signal=SIGTERM sandbox-rexenv.service
  if [[ $APPLY == 1 ]]; then
    for _ in $(seq 1 30); do instance_has_processes || break; sleep 1; done
    if instance_has_processes; then
      say "still running after 30s: SIGKILL"
      systemctl kill --signal=SIGKILL sandbox-rexenv.service || true
    fi
    systemctl stop sandbox-rexenv.service || true
  fi
fi
# Restart pasta so it takes the current flags and drops every flow it carried
# before the table.
run systemctl enable sandbox-rexenv-pasta.service
run systemctl restart sandbox-rexenv-pasta.service
run systemctl enable --now sandbox-rexenv.service

as_rex() {  # rex as the instance user, in the namespace (never through the helper:
            # it accepts only the controller user, and refuses config set and start)
  run nsenter "--net=/run/netns/$NETNS" -- runuser -u "$USER_NAME" -- \
    env -i "HOME=$DATA_ROOT" "USER=$USER_NAME" PATH=/usr/bin:/bin \
    XDG_RUNTIME_DIR=/run/sandbox-rexenv "$REX" --json "$@"
}
# Wait for an answer, not for the socket file: it lives in the data root and
# outlives the previous process, so on a rerun it exists before anything listens.
rex_answers() {
  nsenter "--net=/run/netns/$NETNS" -- runuser -u "$USER_NAME" -- \
    env -i "HOME=$DATA_ROOT" "USER=$USER_NAME" PATH=/usr/bin:/bin \
    XDG_RUNTIME_DIR=/run/sandbox-rexenv "$REX" --json config get app_update_auto_check \
    >/dev/null 2>&1
}
if [[ $APPLY == 1 ]]; then
  for _ in $(seq 1 60); do rex_answers && break; sleep 1; done
  rex_answers || die "RexEnv did not answer on $CLI_SOCKET in 60s (journalctl -u sandbox-rexenv)"
fi
# Edge ports are read at Start all and can change only while no site exists;
# the first headless launch skips the edge because the default 443 needs root.
say "edge ports $EDGE_HTTP/$EDGE_HTTPS, update check off, then Start all"
as_rex config set edge_http_port "$EDGE_HTTP" || say "edge_http_port unchanged (sites exist?)"
as_rex config set edge_https_port "$EDGE_HTTPS" || say "edge_https_port unchanged (sites exist?)"
as_rex config set app_update_auto_check false
as_rex start

if [[ $SET_DEFAULT == 1 ]]; then
  say "machine default for $CONTROLLER"
  local_yml="${SANDBOX_HOME_OVERRIDE:-$CONTROLLER_HOME/sandbox}/sandbox.local.yml"
  if [[ -f $local_yml ]] && grep -q 'wordpressRuntime' "$local_yml"; then
    say "$local_yml already sets wordpressRuntime; left as is"
  else
    say "add to $local_yml under defaults: wordpressRuntime: {mode: owned-native, adapter: rexenv}"
    echo "   (edit it by hand or with ./sb; the installer does not rewrite YAML it does not own)"
  fi
fi

say "done$([[ $APPLY == 1 ]] || echo ' (dry run: nothing changed)')"
