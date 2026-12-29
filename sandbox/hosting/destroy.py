"""Tear down one hosted target: `sb host destroy`.

A hosted stack is not a Sandbox instance, so `sb instance delete` never sees it.
This removes everything `host apply` created for one remote/project/environment:
the Compose stack with its volumes and built images, the edge route and its
certificates, the remote runtime directory (which holds generated passwords),
the Cloudflare DNS records Sandbox created, the Origin CA certificate, and the
local state entry. It works from recorded state alone, so a target whose
project checkout or manifest is gone can still be removed.

Without ``confirm`` it only reports what it would remove.
"""

from __future__ import annotations

import contextlib
import json
import re
import shlex
import sys
import time

import sandbox.core._cloudflare as cloudflare
import sandbox.core._hosting as hosting
import sandbox.core._remote as remote
from sandbox.hosting.state_partition.layout import target_unreadable

from sandbox.hosting.names import TARGET_PART_RE as _PART_RE
_PROBE_KEYS = ("containers", "volumes", "networks", "images", "retained_images", "retained_untagged",
               "runtime_kb", "source_kb", "route", "certs")


def _already_gone(exc: Exception) -> bool:
    text = str(exc)
    return "HTTP 404" in text or "already revoked" in text.lower()


class DestroyError(hosting.HostingError):
    def __init__(self, message: str, code: str = "host_destroy_failed"):
        super().__init__(message)
        self.code = code


def parse_target(value: str) -> tuple[str, str]:
    """``project/environment`` with the same characters apply accepts."""
    parts = (value or "").strip().split("/")
    if len(parts) != 2 or not all(_PART_RE.fullmatch(part) for part in parts):
        raise DestroyError("--target must be <project>/<environment>", "invalid_target")
    return parts[0], parts[1]


def compose_name(project: str, environment: str) -> str:
    return f"sandbox-host-{project}-{environment}"


def _paths(home: str, project: str, environment: str) -> dict:
    from sandbox.hosting.target_lease import source_lock_path

    return {"home": home, "runtime": f"{home}/runtime/hosts/{project}/{environment}",
            "project_runtime": f"{home}/runtime/hosts/{project}",
            "source": f"{home}/deploy-src/hosts/{project}",
            "source_lock": source_lock_path(home, project)}


def _cert_dirs(name: str, front_door: str) -> list[str]:
    if front_door == "nginx":
        from sandbox.hosting.front_door import nginx as nginx_edge
        return [f"{nginx_edge.CERT_ROOT}/{name.removeprefix('sandbox-')}"]
    return [f"/etc/caddy/certs/{name}"]


def _route_file(name: str, front_door: str) -> str:
    if front_door == "nginx":
        from sandbox.hosting.front_door import nginx as nginx_edge
        return nginx_edge.route_file(name.removeprefix("sandbox-"))
    return f"/etc/caddy/conf.d/{name}.caddy"


def _image_tag_filter(name: str) -> tuple[str, str]:
    """(list every tag with this project's label, regex for the tags this target owns)."""
    label = shlex.quote(f"label=com.docker.compose.project={name}")
    tags = f"docker images --format '{{{{.Repository}}}}:{{{{.Tag}}}}' --filter {label}"
    return tags, shlex.quote(f"^{re.escape(name)}-[^:]*:")


# Only references made of these characters are acted on and reported.
_SAFE_REF = shlex.quote("^[A-Za-z0-9._/:@-]+$")


BUILT_IMAGES_FILE = "built-images"
BUILT_IMAGES_LOCK = ".built-images.lock"
_IMAGE_ID = shlex.quote("^sha256:[0-9a-f]{64}$")
# A recorded tag must not start with "-", so it is never read as a docker option.
_RECORD_REF = shlex.quote("^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")


def _record_row_shell() -> str:
    """Skip a malformed record row; otherwise mark its tag as judged here."""
    return (
        f"printf '%s\\n' \"$ref\" | grep -Eq {_RECORD_REF} || continue; "
        f"printf '%s\\n' \"$id\" | grep -Eq {_IMAGE_ID} || continue; "
        "handled=\"$handled $ref \"; "
    )


def _recorded_images_shell(paths: dict) -> str:
    """Remove the image tags this target's own builds recorded, only when proven.

    Apply writes ``<tag> <image id>`` per explicitly named image its ``compose
    build`` produced, and ``<tag> pending`` claims before a build or for images a
    ``compose.build: false`` target uses (``hosting._built_images_record_command``,
    decision 0009). Under the host-wide ``.built-images.lock`` that those writes
    take, a recorded tag is removed (``docker rmi`` of the tag, never forced) only
    when it still resolves to the recorded id, no container (running or stopped)
    uses that id, and no other target's record names the tag or the id. Otherwise
    it is kept with a reason: ``moved``, ``claimed``, ``shared``, ``refused``, or
    ``unlisted`` when the lock, the container listing or any other target's record
    could not be read. A tag that no longer exists needs nothing. Runs after this
    target's containers are gone; sets ``handled`` to the tags it judged so the
    unproven report skips them.
    """
    record = shlex.quote(f"{paths['runtime']}/{BUILT_IMAGES_FILE}")
    hosts = shlex.quote(f"{paths['home']}/runtime/hosts")
    lock = shlex.quote(f"{paths['home']}/runtime/hosts/{BUILT_IMAGES_LOCK}")
    others = f"find {hosts} -mindepth 3 -maxdepth 3 -name {BUILT_IMAGES_FILE} ! -path {record}"
    judge = (
        "used=''; listed=0; for try in 1 2 3; do ids=$(docker ps -aq) || { sleep 1; continue; }; "
        "if [ -n \"$ids\" ]; then used=$(docker inspect --type container --format '{{.Image}}' $ids) "
        "|| { sleep 1; continue; }; fi; listed=1; break; done; "
        # Any other record that cannot be read, or is not a regular file, is an unknown claim.
        f"others_ok=1; others=$({others} -type f -exec awk 1 {{}} +) || others_ok=0; "
        f"odd=$({others} ! -type f) || others_ok=0; [ -z \"$odd\" ] || others_ok=0; "
        "while read -r ref id rest; do "
        + _record_row_shell() +
        "cur=$(docker image inspect --format '{{.Id}}' \"$ref\" 2>/dev/null </dev/null) || continue; "
        "if [ \"$cur\" != \"$id\" ]; then echo \"image_kept=moved:$ref\"; continue; fi; "
        "if [ \"$locked$listed$others_ok\" != 111 ]; then echo \"image_kept=unlisted:$ref\"; continue; fi; "
        "if printf '%s\\n' \"$others\" | awk -v r=\"$ref\" -v i=\"$id\" "
        "'$1 == r || $2 == i { f = 1 } END { exit !f }'; then echo \"image_kept=claimed:$ref\"; continue; fi; "
        "if printf '%s\\n' \"$used\" | grep -Fxq -- \"$id\"; then echo \"image_kept=shared:$ref\"; continue; fi; "
        "if docker rmi \"$ref\" >/dev/null 2>&1 </dev/null; then echo \"image_removed=$ref\"; "
        "else echo \"image_kept=refused:$ref\"; fi; "
        f"done < {record}; "
    )
    return (
        "handled=''; "
        f"if [ -f {record} ] && [ ! -L {record} ]; then ran=0; locked=0; "
        # The brace group runs in this shell, so handled survives; fd 9 holds the lock.
        f"{{ if flock -w 60 9; then locked=1; fi; {judge}ran=1; }} 2>/dev/null 9>>{lock}; "
        f"if [ \"$ran\" != 1 ]; then while read -r ref id rest; do {_record_row_shell()}"
        f"echo \"image_kept=unlisted:$ref\"; done < {record}; fi; "
        "fi; "
    )


def _named_images_shell(own: str) -> str:
    """Report tags whose ownership cannot be established (not in this target's record)."""
    return (
        f"printf '%s\\n' \"$t\" | sort -u | grep -Ev {own} | grep -Fxv '<none>:<none>' "
        f"| grep -E {_SAFE_REF} | while read -r ref; do case \"$handled\" in "
        "*\" $ref \"*) ;; *) echo \"image_kept=unverified:$ref\" ;; esac; done; "
    )


def parse_named_images(lines) -> dict:
    """``{"removed": [...], "kept": [{"ref", "reason"}]}`` from teardown output."""
    removed, kept = [], []
    for line in lines or ():
        line = line.strip()
        if line.startswith("image_removed="):
            removed.append(line.removeprefix("image_removed="))
        elif line.startswith("image_kept="):
            reason, _sep, ref = line.removeprefix("image_kept=").partition(":")
            if ref:
                kept.append({"ref": ref, "reason": reason})
    return {"removed": removed[:50], "kept": kept[:50]}


def _probe_command(name: str, paths: dict, route: str, certs: list[str]) -> str:
    tags, own = _image_tag_filter(name)
    label = shlex.quote(f"label=com.docker.compose.project={name}")
    cert_test = " -o ".join(f"-d {shlex.quote(path)}" for path in certs)
    # A failed Docker listing must fail the probe, never read as zero.
    return (
        "set -u; if [ \"$(id -u)\" = 0 ]; then SUDO=; else SUDO=sudo; fi; "
        f"c=$(docker ps -aq --filter {label}) || exit 3; "
        f"v=$(docker volume ls -q --filter {label}) || exit 3; "
        f"n=$(docker network ls -q --filter {label}) || exit 3; "
        f"t=$({tags}) || exit 3; "
        "echo networks=$(printf '%s' \"$n\" | grep -c .); "
        "echo containers=$(printf '%s' \"$c\" | grep -c .); "
        "echo volumes=$(printf '%s' \"$v\" | grep -c .); "
        f"echo images=$(printf '%s\\n' \"$t\" | sort -u | grep -E {own} | grep -c .); "
        f"echo retained_images=$(printf '%s\\n' \"$t\" | sort -u | grep -Ev {own} | grep -Fxv '<none>:<none>' | grep -c .); "
        "echo retained_untagged=$(printf '%s\\n' \"$t\" | grep -Fxc '<none>:<none>'); "
        f"printf '%s\\n' \"$t\" | sort -u | grep -Ev {own} | grep -Fxv '<none>:<none>' "
        "| grep -E '^[A-Za-z0-9._/:@-]+$' | head -20 | sed 's/^/retained_image=/'; "
        f"{_recorded_probe_shell(paths, own)}"
        f"echo runtime_kb=$(du -sk {shlex.quote(paths['runtime'])} 2>/dev/null | cut -f1); "
        f"echo source_kb=$(du -sk {shlex.quote(paths['source'])} 2>/dev/null | cut -f1); "
        f"if $SUDO test -f {shlex.quote(route)}; then echo route=1; else echo route=0; fi; "
        f"if $SUDO test {cert_test}; then echo certs=1; else echo certs=0; fi"
    )


def _recorded_probe_shell(paths: dict, own: str) -> str:
    """Dry run: name the recorded tags that still resolve to their recorded id.

    Tags matching ``own`` (the target's default names) are skipped: the owned
    step already lists and removes them. ``recorded_labelled`` marks the ones
    also in the labelled list ``$t``, so the plan does not count them again as
    unproven.
    """
    record = shlex.quote(f"{paths['runtime']}/{BUILT_IMAGES_FILE}")
    return (
        f"if [ -f {record} ] && [ ! -L {record} ]; then while read -r ref id rest; do "
        f"printf '%s\\n' \"$ref\" | grep -Eq {_RECORD_REF} || continue; "
        f"! printf '%s\\n' \"$ref\" | grep -Eq {own} || continue; "
        f"printf '%s\\n' \"$id\" | grep -Eq {_IMAGE_ID} || continue; "
        "cur=$(docker image inspect --format '{{.Id}}' \"$ref\" 2>/dev/null </dev/null) || continue; "
        "[ \"$cur\" = \"$id\" ] || continue; echo \"recorded_image=$ref\"; "
        "if printf '%s\\n' \"$t\" | grep -Fxq -- \"$ref\"; then echo \"recorded_labelled=$ref\"; fi; "
        f"done < {record}; fi; "
    )


def parse_probe(text: str) -> dict:
    found = {}
    refs = []
    recorded = []
    labelled = 0
    for line in (text or "").splitlines():
        key, _, value = line.strip().partition("=")
        if key == "retained_image":
            refs.append(value.strip())
        elif key == "recorded_image":
            recorded.append(value.strip())
        elif key == "recorded_labelled":
            labelled += 1
        elif key in _PROBE_KEYS:
            value = value.strip()
            found[key] = int(value) if value.isdigit() else 0
    missing = [key for key in _PROBE_KEYS if key not in found]
    if missing:
        raise DestroyError("remote probe was incomplete: missing " + ", ".join(missing),
                           "remote_probe_failed")
    found["retained_refs"] = refs[:20]
    found["recorded_refs"] = recorded[:20]
    found["recorded_images"] = len(recorded)
    found["recorded_labelled"] = labelled
    return found


def _other_environments(state: dict, remote_name: str, project: str, environment: str) -> list[str]:
    prefix = f"{remote_name}/{project}/"
    return sorted(key for key in state.get("hosts", {})
                  if key.startswith(prefix) and key != f"{prefix}{environment}")


def _record_identities(item) -> set:
    """The (zone, record id) pairs a saved DNS row can act on."""
    if not isinstance(item, dict) or not item.get("zone_id"):
        return set()
    previous = item.get("previous")
    ids = {item.get("created_id"), previous.get("id") if isinstance(previous, dict) else None}
    return {(item["zone_id"], record_id) for record_id in ids if record_id}


def _snapshot_untrusted(item: dict) -> bool:
    """A saved snapshot destroy cannot act on: incomplete, or not about this record."""
    applied = item.get("applied")
    if not isinstance(applied, dict):
        return False
    previous = item.get("previous")
    # Restoring acts on previous.id, so it must be the record verified before acting.
    return (not item.get("created_id")
            or (isinstance(previous, dict) and previous.get("id") != item.get("created_id"))
            or not all(applied.get(key) for key in ("name", "type", "content")))


def _records_held_elsewhere(state: dict, key: str) -> set:
    """Pairs another hosted target saved. Destroy must leave those alone."""
    held = set()
    for other_key, other in (state.get("hosts") or {}).items():
        if other_key == key or not isinstance(other, dict):
            continue
        for item in other.get("records") or []:
            held |= _record_identities(item)
    return held


def _names_reserved_elsewhere(state: dict, key: str) -> set:
    """Hostnames another target's unfinished apply has reserved (decision 0001).

    That apply writes its DNS rows without the shared state lock, so a row it
    is adopting may not be saved yet; destroy leaves rows with these names.
    An unresolved predecessor reservation a retry superseded counts too.
    """
    from sandbox.hosting.recovery.repository import reserved_hostnames
    return set(reserved_hostnames(state, key))


def _reserved_row(item, names: set) -> bool:
    applied = item.get("applied") if isinstance(item, dict) else None
    name = applied.get("name") if isinstance(applied, dict) else None
    return isinstance(name, str) and name.strip().rstrip(".").lower() in names


DNS_CLEANUP_FIELD = "dns_cleanup_pending"


def _dns_cleanup_rows(state: dict, key: str) -> list[dict]:
    """Rows an earlier destroy of ``key`` kept only for another target's pending apply."""
    rows = (state.get(DNS_CLEANUP_FIELD) or {}).get(key)
    return [item for item in rows if isinstance(item, dict)] if isinstance(rows, list) else []


def _set_dns_cleanup(state: dict, key: str, rows: list[dict]) -> None:
    """Save (or clear) ``key``'s retained cleanup rows as a top-level marker."""
    markers = state.get(DNS_CLEANUP_FIELD)
    if rows:
        if not isinstance(markers, dict):
            markers = state[DNS_CLEANUP_FIELD] = {}
        markers[key] = json.loads(json.dumps(rows))
    elif isinstance(markers, dict) and key in markers:
        markers.pop(key)
        if not markers:
            state.pop(DNS_CLEANUP_FIELD)


def _destroy_candidates(record, state: dict, key: str) -> list[dict]:
    """Every DNS row this destroy may act on: the record's, plus retained cleanup rows.

    Nothing is filtered here. Whether another target holds a row is decided
    only under the final state lock: a row another destroy is removing right
    now must still be a candidate, or the last owner never cleans it up.
    """
    rows, seen = [], set()
    for item in [*_target_dns_records(record), *_dns_cleanup_rows(state, key)]:
        marker = json.dumps(item, sort_keys=True)
        if marker not in seen:
            seen.add(marker)
            rows.append(item)
    return rows


def _decide_rows(state: dict, key: str, rows: list[dict]) -> tuple[list, list, list]:
    """Split ``rows`` under the state lock: (remove, kept report, retain as cleanup evidence).

    A row another target saved stays with that target. A row only another
    target's pending reservation names is kept too, and retained here: if that
    apply is refused and drops its reservation, nothing else records the row.
    """
    from sandbox.hosting.recovery.repository import reserved_hostnames
    held = _records_held_elsewhere(state, key)
    reserved = reserved_hostnames(state, key)
    shared = [item for item in rows
              if _record_identities(item) & held or _reserved_row(item, reserved)]
    report = [_kept_row_evidence(item, held, reserved) for item in shared]
    retain = [item for item in shared if not (_record_identities(item) & held)]
    remove = [item for item in rows if not any(item is kept for kept in shared)]
    return remove, report, retain


def _retry_dns_cleanup(repository, key: str, client_factory, lock_wait: float) -> list[dict]:
    """Settle retained cleanup rows of an already destroyed target (state lock held briefly)."""
    with repository.state_lock(timeout_seconds=lock_wait):
        state = hosting.load_host_state()
        rows = _dns_cleanup_rows(state, key)
        if not rows:
            return []
        remove, cloud, retain = _decide_rows(state, key, rows)
        if remove:
            client = (client_factory or cloudflare.Client)()
            cloud += _remove_cloudflare({"_records": remove}, client)
        _set_dns_cleanup(state, key, retain)
        repository._write(state)
    return cloud


def _fence_only(record) -> bool:
    """A placeholder an interrupted destroy left on a colliding name."""
    return isinstance(record, dict) and set(record) <= {"compose_project", "active_operation"} \
        and (record.get("active_operation") or {}).get("action") == "destroy"


def _collisions(state: dict, remote_name: str, key: str, name: str) -> list[str]:
    """Other recorded targets on this remote whose Compose project is the same name.

    ``site-blue/sandbox`` and ``site/blue-sandbox`` share one name; destroying one
    must never remove the other's stack under the wrong lock and fences.
    """
    prefix = f"{remote_name}/"
    found = []
    for other, record in state.get("hosts", {}).items():
        if other == key or not other.startswith(prefix) or _fence_only(record):
            continue
        parts = other.split("/")
        recorded = record.get("compose_project") if isinstance(record, dict) else None
        if recorded == name or (len(parts) == 3 and compose_name(parts[1], parts[2]) == name):
            found.append(other)
    return sorted(found)


def namesakes(remote_name: str, project: str, environment: str) -> list[str]:
    """Every target key whose Compose project name equals this target's.

    Destroy holds all of them, so a first apply of a colliding target cannot
    start while its stack would be removed.
    """
    joined = f"{project}-{environment}"
    keys = set()
    for index, char in enumerate(joined):
        if char == "-":
            left, right = joined[:index], joined[index + 1:]
            if _PART_RE.fullmatch(left) and _PART_RE.fullmatch(right):
                keys.add(f"{remote_name}/{left}/{right}")
    keys.add(f"{remote_name}/{project}/{environment}")
    return sorted(keys)


def _coverage_claims(record: dict | None) -> list[dict]:
    from sandbox.hosting.zone_coverage.claims import shared_claims
    return shared_claims(record)


def _dns_external(record: dict | None) -> list[str]:
    """Names the target declared as externally managed DNS (``cloudflare.external_dns``)."""
    value = (record or {}).get("dns_external")
    if not isinstance(value, list):
        return []
    return sorted({item.strip().rstrip(".").lower() for item in value
                   if isinstance(item, str) and item.strip()})


def _target_dns_records(record: dict | None) -> list[dict]:
    zones = {claim["zone"] for claim in _coverage_claims(record)}
    external = set(_dns_external(record))
    records = []
    for item in (record or {}).get("records") or []:
        if not isinstance(item, dict) or not item.get("zone_id"):
            continue
        names = [row.get("name") for row in (item.get("applied"), item.get("previous")) if isinstance(row, dict)]
        if any(name == "*." + zone for name in names for zone in zones):
            continue
        # Destroy never deletes, edits or restores a record at an external name,
        # including one an earlier apply wrote before the name became external.
        if any(isinstance(name, str) and name.rstrip(".").lower() in external for name in names):
            continue
        records.append(item)
    return records


def _dns_plan_rows(state: dict, key: str, record: dict | None, project: str,
                   environment: str) -> tuple[list[dict], list[dict] | None]:
    """(DNS rows destroy would act on, shared coverage rows it keeps or None)."""
    held = _records_held_elsewhere(state, key)
    dns = []
    shared_coverage_retained = None
    claims = _coverage_claims(record)
    if claims:
        shared_coverage_retained = [
            {"hostname": claim.get("hostname") or f"{project}-{environment}.{claim['zone']}", "zone": claim["zone"]}
            for claim in claims
        ]
    for item in _target_dns_records(record):
        if item.get("created_id") or item.get("previous"):
            shared = bool(_record_identities(item) & held)
            action = ("keep_shared" if shared else
                      "keep_unverifiable" if _snapshot_untrusted(item) else
                      "restore_previous" if item.get("previous") else "delete")
            dns.append({"zone_id": item["zone_id"], "action": action,
                        "record_id": (item.get("previous") or {}).get("id") or item.get("created_id"),
                        "verifiable": isinstance(item.get("applied"), dict) and not _snapshot_untrusted(item)})
    return dns, shared_coverage_retained


def _record_fences(record: dict | None) -> list[str]:
    fences = [field for field in ("active_operation", "recovery_uncertainty")
              if record is not None and record.get(field) is not None]
    activation = (record or {}).get("image_activation")
    if isinstance(activation, dict) and activation.get("active") is not None:
        fences.append("image_activation")
    return fences


# -- native targets (docs/research/rexenv-runtime.md section 7) ----------------------
#
# A native target runs RexEnv sites, external loopback upstreams and the login
# gate as ``sandbox-login@<target>.service``; it has no Compose project. Its host
# state record says so with ``runtime_kind: "native"`` and a ``native_target``
# block (``sandbox.hosting.native.models.NativeTargetRecord``). A record without
# either stays on the Compose path, unchanged. The native path never runs
# ``docker``: it removes the incarnation-bound front-door route, the login unit
# and the Sandbox-owned sites (on a ``site_id`` match), and leaves every
# ``upstream`` service alone.

NATIVE_RUNTIME_KIND = "native"
# ``sudo -n`` unless the remote shell already runs as root.
_SUDO_N = 'if [ "$(id -u)" = 0 ]; then SUDO=; else SUDO="sudo -n"; fi; '


def is_native_record(record) -> bool:
    """Whether a target record declares the native runtime (never true for a Compose record)."""
    return isinstance(record, dict) and (
        record.get("runtime_kind") == NATIVE_RUNTIME_KIND or isinstance(record.get("native_target"), dict))


def native_target(record, project: str, environment: str):
    """The validated ``NativeTargetRecord`` of a native record; None for a Compose one.

    Fails closed: a native record with no block, a block that does not parse,
    a conflicting ``runtime_kind`` or a block naming another target refuses
    before anything is removed.
    """
    if not is_native_record(record):
        return None
    kind = record.get("runtime_kind")
    if kind not in (None, NATIVE_RUNTIME_KIND):
        raise DestroyError(f"the target record declares runtime_kind {kind!r} next to a native_target block",
                           "native_target_invalid")
    block = record.get("native_target")
    if not isinstance(block, dict):
        raise DestroyError("the target record is native but has no native_target block; nothing removed",
                           "native_target_missing")
    from sandbox.hosting.native.models import NativeHostingError, NativeTargetRecord
    try:
        parsed = NativeTargetRecord.from_json(block)
    except NativeHostingError as exc:
        raise DestroyError(f"native_target is invalid: {exc.message}", exc.code) from None
    if (parsed.project, parsed.environment) != (project, environment):
        raise DestroyError("native_target names another target", "state_mismatch")
    return parsed


def _argv_over_shell(run):
    """An argv runner (``LoginUnitController``/``RexClient`` shape) over ``run(command, timeout, input)``.

    A leading ``sudo -n`` becomes ``$SUDO``, empty when the shell is already root.
    """
    def runner(argv, *args, timeout, input=None, **_ignored):
        argv = [str(item) for item in argv]
        prefix = ""
        if argv[:2] == ["sudo", "-n"]:
            argv, prefix = argv[2:], _SUDO_N + "$SUDO "
        return run(prefix + shlex.join(argv), max(1, int(timeout)), input)
    return runner


def native_wp_dir_command(path: str) -> str:
    """Shell that removes one Sandbox-owned ``wp_dir``; a symlink or moved path is refused (exit 3)."""
    from sandbox.hosting.native.models import validate_wp_dir
    target = shlex.quote(validate_wp_dir(path))
    return (
        "set -u; " + _SUDO_N +
        f"if [ ! -e {target} ] && [ ! -L {target} ]; then echo wp_dir=absent; exit 0; fi; "
        f'if [ -L {target} ] || [ ! -d {target} ] || [ "$(readlink -f -- {target})" != {target} ]; then '
        "echo wp_dir=unsafe; exit 3; fi; "
        f"$SUDO rm -rf -- {target} || exit 1; "
        f"if [ -e {target} ] || [ -L {target} ]; then exit 4; fi; echo wp_dir=removed"
    )


def native_collaborators(run):
    """``(rex_client, login_controller, wp_dir_remover)`` that act through ``run``.

    ``run(command, timeout, input)`` runs one shell command where the target
    lives (SSH from a controller, ``sh -c`` on the host) and returns a
    ``CompletedProcess``. Nothing here starts a container engine.
    """
    from sandbox.hosting.native.login_unit import LoginUnitController
    from sandbox.hosting.native.models import NativeHostingError
    from sandbox.runtimes.rexenv.client import RexClient
    argv_runner = _argv_over_shell(run)

    def remove_wp_dir(path: str) -> dict:
        result = run(native_wp_dir_command(path), 300, None)
        words = (getattr(result, "stdout", "") or "").split()
        if result.returncode == 3:
            raise NativeHostingError("wp_dir_unsafe", f"{path} is not a plain directory; left in place")
        if result.returncode != 0 or not {"wp_dir=removed", "wp_dir=absent"} & set(words):
            raise NativeHostingError("wp_dir_still_present", f"{path} was not removed (exit {result.returncode})")
        removed = "wp_dir=removed" in words
        return {"path": path, "removed": removed, "state": "absent"}

    return (RexClient(runner=argv_runner),
            LoginUnitController(argv_runner, privileged=("sudo", "-n")),
            remove_wp_dir)


def native_route_name(native) -> str:
    """The incarnation-bound nginx route owner name (``sandbox-inst-<incarnation>.conf``)."""
    from sandbox.hosting.front_door import nginx as nginx_edge
    return nginx_edge.instance_route_name(native.incarnation_id)


def ssh_shell(entry: dict):
    def run(command: str, timeout: int, input=None):
        return remote.ssh_run(entry, command, timeout=timeout, input_data=input)
    return run


def _native_plan(state: dict, entry: dict, remote_name: str, key: str, name: str, record: dict,
                 native, front_door: str) -> dict:
    """``plan`` for a native target: read from the record alone, no remote probe."""
    from sandbox.hosting.native.models import KIND_REXENV_SITE, KIND_UPSTREAM
    if native.routes and front_door != "nginx":
        raise DestroyError("native targets route through the nginx front door; this target records "
                           f"{front_door}", "front_door_capability_unavailable")
    dns, shared_coverage_retained = _dns_plan_rows(state, key, record, native.project, native.environment)
    certificate = record.get("certificate")
    paths = _paths(remote.resolve_sandbox_home(entry), native.project, native.environment)
    res = {
        "target": key, "compose_project": name, "runtime_kind": NATIVE_RUNTIME_KIND,
        "front_door": front_door, "state_entry": True, "fences": _record_fences(record),
        "native": {
            "target_name": native.target_name, "incarnation_id": native.incarnation_id,
            "route": native_route_name(native) if native.routes else None,
            "routes": [route.name for route in native.routes],
            "login_unit": native.login_unit,
            "sites": [{"name": service.name, "native_name": service.native_name,
                       "site_id": service.site_id, "wp_dir": service.wp_dir}
                      for service in native.services_of(KIND_REXENV_SITE)],
            "upstream_preserved": [service.name for service in native.services_of(KIND_UPSTREAM)],
            "runtime_dir": paths["runtime"],
        },
        "remote": {},
        "other_environments": _other_environments(state, remote_name, native.project, native.environment),
        "dns_records": dns,
        "origin_certificate": certificate.get("id") if isinstance(certificate, dict) else None,
        "found": True,
    }
    if shared_coverage_retained is not None:
        res["shared_coverage_retained"] = shared_coverage_retained
    if _finished_destroy(record):
        res["finished_destroy"] = dict(record["active_operation"])
    external = _dns_external(record)
    if external:
        res["dns_external"] = external
    return res


def native_runtime_dir_command(paths: dict) -> str:
    """Remove the target's ``runtime/hosts/<project>/<environment>`` without any engine."""
    runtime = shlex.quote(paths["runtime"])
    proj_rt = shlex.quote(paths["project_runtime"])
    return ("set -u; " + _dir_removal_functions(paths["home"])
            + f"runtime_id=$(dir_identity {runtime}) || exit 6; "
            + f"project_id=$(dir_identity {proj_rt}) || exit 6; "
            + _runtime_dir_removal_shell(paths) + "echo runtime=absent")


def execute_native_destroy(native, *, run, front_door: str, paths: dict | None,
                           route_remover=None, collaborators=None) -> dict:
    """Tear down one native target through ``run``; raises ``DestroyError`` with state kept.

    Order: front-door route, login unit, owned sites (``destroy_native_target``),
    then the runtime directory. ``upstream`` services are reported, never touched.
    """
    from sandbox.hosting.native.services import destroy_native_target
    if native.routes and front_door != "nginx":
        raise DestroyError("native targets route through the nginx front door; this target records "
                           f"{front_door}", "front_door_capability_unavailable")
    rex_client, login_controller, wp_dir_remover = collaborators or native_collaborators(run)
    outcome = destroy_native_target(native, rex_client=rex_client, login_controller=login_controller,
                                    route_remover=route_remover if native.routes else None,
                                    wp_dir_remover=wp_dir_remover)
    if not outcome.get("ok"):
        code = outcome.get("code") or "native_teardown_incomplete"
        raise DestroyError(f"native teardown incomplete: {outcome.get('error') or code}; state kept", code)
    if paths is not None:
        result = run(native_runtime_dir_command(paths), 120, None)
        if result.returncode != 0 or "runtime=absent" not in (result.stdout or "").split():
            raise DestroyError(f"runtime directory removal failed (exit {result.returncode}); state kept",
                               "remote_teardown_incomplete")
        outcome["runtime_dir"] = "absent"
    return outcome


def _native_teardown(entry: dict, native, found: dict) -> dict:
    from sandbox.hosting.front_door import nginx as nginx_edge
    route = native_route_name(native) if native.routes else None

    def remove_route(record):
        return nginx_edge.remove_route(entry, route)

    paths = _paths(remote.resolve_sandbox_home(entry), native.project, native.environment)
    return execute_native_destroy(native, run=ssh_shell(entry), front_door=found["front_door"],
                                  paths=paths, route_remover=remove_route)


def plan(state: dict, entry: dict, remote_name: str, project: str, environment: str, *,
         probe=None) -> dict:
    """What destroy would remove. Reads only; ``probe`` is injectable for tests."""
    key = f"{remote_name}/{project}/{environment}"
    record = state.get("hosts", {}).get(key)
    record = record if isinstance(record, dict) else None
    name = (record or {}).get("compose_project") or compose_name(project, environment)
    if name != compose_name(project, environment):
        raise DestroyError(f"recorded compose project {name!r} does not match the target",
                           "state_mismatch")
    collisions = _collisions(state, remote_name, key, name)
    if collisions:
        raise DestroyError(f"{name} also belongs to " + ", ".join(collisions) +
                           "; destroy that target instead", "target_ambiguous")
    unreadable = [owned for owned in namesakes(remote_name, project, environment)
                  if target_unreadable(state, owned)]
    if unreadable:
        # A corrupt record may own this stack or hold its fences and DNS ids.
        raise DestroyError("state for " + ", ".join(unreadable) +
                           " cannot be read; repair it before destroying", "state_unreadable")
    from sandbox.hosting.front_door import front_door_mode
    front_door = (record or {}).get("front_door") or front_door_mode(entry)
    if front_door not in ("nginx", "caddy"):
        raise DestroyError(f"host destroy supports the nginx and caddy front doors; this target uses "
                           f"{front_door}", "front_door_capability_unavailable")
    native = native_target(record, project, environment)
    if native is not None:
        return _native_plan(state, entry, remote_name, key, name, record, native, front_door)
    home = remote.resolve_sandbox_home(entry)
    paths = _paths(home, project, environment)
    route = _route_file(name, front_door)
    certs = _cert_dirs(name, front_door)
    if probe is None:
        result = remote.ssh_run(entry, _probe_command(name, paths, route, certs), timeout=120)
        if result.returncode != 0:
            raise DestroyError("remote probe failed: " + (result.stderr or "")[-400:],
                               "remote_probe_failed")
        probe = parse_probe(result.stdout)
    others = _other_environments(state, remote_name, project, environment)
    dns, shared_coverage_retained = _dns_plan_rows(state, key, record, project, environment)
    certificate = (record or {}).get("certificate")
    origin_cert = certificate.get("id") if isinstance(certificate, dict) else None
    fences = [fence for fence in _record_fences(record)
              if not (fence == "active_operation" and _finished_destroy(record))]
    remote_present = any(probe[k] for k in ("containers", "volumes", "networks", "images", "route", "certs")) \
        or bool(probe["runtime_kb"])
    res = {
        "target": key, "compose_project": name, "front_door": front_door,
        "state_entry": record is not None, "fences": fences,
        "remote": {**probe, "route_file": route, "cert_dirs": certs,
                   "runtime_dir": paths["runtime"]},
        "other_environments": others,
        "dns_records": dns,
        "origin_certificate": origin_cert,
        "found": record is not None or remote_present,
    }
    if shared_coverage_retained is not None:
        res["shared_coverage_retained"] = shared_coverage_retained
    if _finished_destroy(record):
        res["finished_destroy"] = dict(record["active_operation"])
    external = _dns_external(record)
    if external:
        res["dns_external"] = external
    return res


def _dir_removal_functions(home: str) -> str:
    """Shell functions ``dir_identity`` and ``remove_dir`` (the guarded walker under ``home``)."""
    from sandbox.resources.workspace_teardown import privileged_remover_source

    q_home = shlex.quote(json.dumps(home))
    snapshot = shlex.quote(
        "import json, os, stat, sys\n"
        "try:\n"
        "    info = os.lstat(sys.argv[1])\n"
        "except FileNotFoundError:\n"
        "    sys.exit(0)\n"
        "if not stat.S_ISDIR(info.st_mode):\n"
        "    sys.exit(1)\n"
        "print(json.dumps((info.st_dev, info.st_ino)))\n"
    )
    walker = shlex.quote(privileged_remover_source())
    return (
        f'dir_identity() {{ if [ -e "$1" ] || [ -L "$1" ]; then python3 -I -c {snapshot} "$1"; fi; }}; '
        'remove_dir() { '
        f'spec=$(printf \'{{"root":%s,"components":%s,"expected":%s,"empty_only":%s}}\' '
        f'{q_home} "$1" "$2" "${{3:-false}}"); '
        f'python3 -I -c {walker} "$spec"; rc=$?; '
        f'if [ "$rc" = 7 ]; then sudo -n python3 -I -c {walker} "$spec"; else return "$rc"; fi; }}; '
    )


def _runtime_dir_removal_shell(paths: dict) -> str:
    """Remove ``runtime/hosts/<project>/<environment>`` (and an empty project dir).

    Needs ``_dir_removal_functions`` and the ``runtime_id``/``project_id``
    identities taken before; fails (exit 6) unless the runtime dir is gone.
    """
    home = paths["home"]
    runtime = shlex.quote(paths["runtime"])
    runtime_parts = shlex.quote(json.dumps(paths["runtime"][len(home.rstrip("/")) + 1:].split("/")))
    project_parts = shlex.quote(json.dumps(paths["project_runtime"][len(home.rstrip("/")) + 1:].split("/")))
    return (
        'if [ -n "$runtime_id" ]; then '
        f'remove_dir {runtime_parts} "$runtime_id"; rc=$?; [ "$rc" = 0 ] || [ "$rc" = 6 ] || exit 6; fi; '
        f'if [ -n "$project_id" ]; then remove_dir {project_parts} "$project_id" true || true; fi; '
        f"[ ! -e {runtime} ] && [ ! -L {runtime} ] || exit 6; "
    )


# Docker can report "active endpoints" for a moment after the last container is
# gone, so removal gets five tries. Only a successful listing without the network
# proves that it is gone; a failed command proves nothing. A container of another
# project still attached to it is never disconnected: the step fails and
# Docker's own message, which names the network, is kept.
_NETWORK_REMOVAL_SHELL = (
    "remove_networks() { for try in 1 2 3 4 5 6; do "
    'networks=$(docker network ls -q --filter "$1") || return 1; '
    '[ -n "$networks" ] || return 0; [ "$try" != 6 ] || break; '
    "said=$(docker network rm $networks 2>&1) || sleep 1; done; "
    "printf '%s\\n' \"$said\" | tail -n 1 >&2; return 1; }; ")


def _remote_teardown_command(name: str, paths: dict, *, remove_source: bool = False) -> str:
    """Remove the stack and directories; exit non-zero unless all of it is gone.

    Images are removed by this project's own tags (``<project>-<service>``) and
    never forced: another tag keeps a shared image, and an image a remaining
    container still uses makes the command fail with state kept. Labelled images
    with other names (an explicit ``image:`` next to ``build:``) go only when this
    target's own build recorded their exact id (:func:`_recorded_images_shell`);
    the rest stay, because the shared image label cannot establish ownership of
    each tag. Containers go
    with ``-v``, so their anonymous volumes go too. Everything is
    selected by the project label, never through ``docker compose down``, which
    would read whatever Compose file sits in the login directory and could
    remove an explicitly named volume belonging to something else.

    When ``remove_source`` is true (no other environment of the project is
    recorded), ``deploy-src/hosts/<project>`` is also removed only after
    verifying on the remote host that ``runtime/hosts/<project>`` is empty/gone
    and no remaining container has a Compose working dir inside that source dir.
    """
    label = shlex.quote(f"label=com.docker.compose.project={name}")
    tags, own = _image_tag_filter(name)
    runtime = shlex.quote(paths["runtime"])
    home = paths["home"]
    from sandbox.hosting.network_ranges import release_command
    release_networks = release_command(home, name)
    proj_rt = shlex.quote(paths["project_runtime"])
    # A blue-green side project a failed apply left serving (sandbox/hosting/blue_green.py):
    # its containers and its Sandbox-labelled network; it owns no volumes.
    side = shlex.quote("label=com.docker.compose.project=sandbox-hostside-"
                       + name.removeprefix("sandbox-host-"))
    side_net = shlex.quote(f"label=sandbox.hostside={name}")
    source_cleanup = "echo source=kept:shared_or_unverified; "
    if remove_source and paths.get("source_lock"):
        from sandbox.hosting.target_lease import open_source_lock

        source = paths["source"]
        src = shlex.quote(source)
        source_parts = shlex.quote(json.dumps(source[len(home.rstrip("/")) + 1:].split("/")))
        guard_root = paths["source_lock"].rsplit("/", 1)[0]
        project = source.rsplit("/", 1)[1]
        environment = paths["runtime"].rsplit("/", 1)[1]
        lease_prefix = shlex.quote(f"{guard_root}/host-apply-{project}-")
        own_lease = shlex.quote(f"{guard_root}/host-apply-{project}-{environment}.lease")
        mount_template = shlex.quote('{{range .Mounts}}{{if eq .Type "bind"}}{{println .Source}}{{end}}{{end}}')
        source_cleanup = (
            f"( if ! {{ {open_source_lock(paths['source_lock'])}; }} || ! flock -x -w 5 8; then "
            "echo source=kept:lock_unavailable; exit 0; fi; "
            f"if [ -e {proj_rt} ] || [ -L {proj_rt} ]; then echo source=kept:other_runtime; exit 0; fi; "
            f"if [ ! -e {src} ] && [ ! -L {src} ]; then echo source=absent; exit 0; fi; "
            f'if [ ! -d {src} ] || [ -L {src} ] || [ "$(readlink -f -- {src})" != {src} ]; then '
            "echo source=kept:unsafe_path; exit 0; fi; "
            f'source_id=$(dir_identity {src}) || exit 6; '
            '[ -n "$source_id" ] || { echo source=absent; exit 0; }; '
            f"for claim in {lease_prefix}*.lease {lease_prefix}*.rollback.reserve; do "
            f'if [ "$claim" != {own_lease} ] && {{ [ -e "$claim" ] || [ -L "$claim" ]; }}; then '
            "echo source=kept:active_apply; exit 0; fi; done; "
            # A container another job removes between the listing and the inspect
            # fails the inspect; list again (three tries) before giving up.
            "listed=0; for try in 1 2 3; do "
            "w=$(docker ps -a --format '{{.Label \"com.docker.compose.project.working_dir\"}}') || exit 3; "
            "ids=$(docker ps -aq) || exit 3; mounts=''; "
            f'if [ -n "$ids" ]; then mounts=$(docker inspect --type container --format {mount_template} $ids) '
            '|| { sleep 1; continue; }; fi; listed=1; break; done; [ "$listed" = 1 ] || exit 3; '
            f"in_use=$(printf '%s\\n' \"$w\" | awk -v s={src} "
            "'$0 == s || index($0, s \"/\") == 1') || exit 3; "
            f"bound=$(printf '%s\\n' \"$mounts\" | awk -v s={src} "
            "'$0 != \"\" && ($0 == s || $0 == \"/\" || index($0, s \"/\") == 1 "
            "|| index(s, $0 \"/\") == 1)') || exit 3; "
            'if [ -n "$in_use$bound" ]; then echo source=kept:container; exit 0; fi; '
            f'remove_dir {source_parts} "$source_id"; verdict=$?; '
            'case "$verdict" in 0) ;; 3) echo source=kept:mount; exit 0 ;; '
            '5) echo source=kept:unsafe_path; exit 0 ;; 6) ;; *) exit 6 ;; esac; '
            f"[ ! -e {src} ] && [ ! -L {src} ] || exit 6; echo source=removed ) || exit $?; "
        )
    return (
        "set -u; docker info >/dev/null 2>&1 || exit 3; "
        f"{_dir_removal_functions(home)}"
        f"{_NETWORK_REMOVAL_SHELL}"
        f'runtime_id=$(dir_identity {runtime}) || exit 6; '
        f'project_id=$(dir_identity {proj_rt}) || exit 6; '
        f"docker ps -aq --filter {side} | xargs -r docker rm -f -v >/dev/null || exit 4; "
        f"docker ps -aq --filter {label} | xargs -r docker rm -f -v >/dev/null || exit 4; "
        f"remove_networks {side_net} || exit 4; "
        f"docker volume ls -q --filter {label} | xargs -r docker volume rm >/dev/null || exit 4; "
        f"remove_networks {label} || exit 4; "
        f"t=$({tags}) || exit 3; "
        f"printf '%s\\n' \"$t\" | grep -E {own} | xargs -r docker rmi >/dev/null || exit 5; "
        f"{_recorded_images_shell(paths)}"
        f"{_named_images_shell(own)}"
        f"c=$(docker ps -aq --filter {label}; docker ps -aq --filter {side}) || exit 3; "
        f"v=$(docker volume ls -q --filter {label}) || exit 3; "
        f"n=$(docker network ls -q --filter {label} && docker network ls -q --filter {side_net}) || exit 3; "
        f"t=$({tags}) || exit 3; "
        f"i=$(printf '%s\\n' \"$t\" | grep -E {own} || true); "
        "[ -z \"$c$v$n$i\" ] || exit 7; "
        f"{{ {release_networks}; }} || exit 7; "
        f"{_runtime_dir_removal_shell(paths)}"
        f"{source_cleanup}echo removed"
    )


def _other_lifetime_source_owner(entry, project: str, name: str) -> bool:
    from sandbox.hosting.lifetime.client import LifetimeRefusal, StoreClient, ssh_runner

    try:
        listing = StoreClient(ssh_runner(entry), None).list()
    except LifetimeRefusal:
        return True
    records = listing.get("records")
    invalid = listing.get("invalid")
    if listing.get("truncated") or not isinstance(records, list) or not isinstance(invalid, list):
        return True
    prefix = f"sandbox-host-{project}-"
    return any(
        not isinstance(row, dict)
        or (row.get("project") == project and row.get("compose_project") != name
            and row.get("state") != "reaped")
        for row in records
    ) or any(
        not isinstance(row, dict) or str(row.get("compose_project") or "").startswith(prefix)
        for row in invalid
    )


def _remove_edge(entry: dict, name: str, front_door: str, route_present: bool) -> None:
    """Remove the route if present, then always the certificates (retries included).

    A Caddy route is always cleaned, under the Caddy transaction lock: the
    reload also covers a file an earlier, interrupted run already removed.
    """
    if front_door == "caddy":
        result = remote.ssh_run(entry, caddy_route_cleanup_command(name),
                                timeout=CADDY_LOCK_WAIT_SECONDS + 4 * CADDY_PHASE_TIMEOUT_SECONDS + 30)
        if result.returncode != 0 or "route=absent" not in (result.stdout or "").split():
            raise DestroyError(f"Caddy route removal failed (exit {result.returncode}); state kept",
                               "edge_cleanup_failed")
    elif route_present:
        from sandbox.hosting.front_door import nginx as nginx_edge
        nginx_edge.remove_route(entry, nginx_edge_name(name))
    result = remote.ssh_run(entry, edge_cleanup_command(name, front_door), timeout=120)
    if result.returncode != 0:
        raise DestroyError("certificate removal failed; state kept", "edge_cleanup_failed")


def edge_cleanup_command(name: str, front_door: str) -> str:
    """Shell that removes the target's certificates and reloads the edge (spec 077 reuses it)."""
    certs =" ".join(shlex.quote(path) for path in _cert_dirs(name, front_door))
    command = "set -u; if [ \"$(id -u)\" = 0 ]; then SUDO=; else SUDO=sudo; fi; " \
              f"$SUDO rm -rf {certs} || exit 1; "
    if front_door == "nginx":
        lineage = shlex.quote("sandbox-" + nginx_edge_name(name))
        command += (f"if $SUDO test -e /etc/letsencrypt/renewal/{lineage}.conf -o "
                    f"-d /etc/letsencrypt/live/{lineage}; then "
                    f"$SUDO certbot delete --non-interactive --cert-name {lineage} >/dev/null || exit 1; fi; ")
    command += f"for path in {certs}; do ! $SUDO test -e \"$path\" || exit 1; done"
    if front_door == "nginx":
        # A retry after an interrupted route removal finds the file gone while
        # nginx may still serve it; reload so the loaded config matches disk.
        # Under the edge lock, like every other Sandbox reload, so it never
        # loads another transaction's untested candidate block.
        command += ("; $SUDO flock -w 60 /run/lock/sandbox-edge-nginx.lock "
                    "sh -c 'nginx -t >/dev/null 2>&1 && systemctl reload nginx' || exit 1")
    return command


# The host-global lock every Caddy fragment transaction holds
# (``sandbox.commands.hosting._CADDY_LOCK_PATH``; listed in
# ``sandbox.resources.host_guard.APPLY_TRANSACTION_LOCKS``).
CADDY_LOCK_PATH = "/run/lock/sandbox-hosting-caddy.lock"
CADDY_LOCK_WAIT_SECONDS = 30
CADDY_PHASE_TIMEOUT_SECONDS = 30
_CADDY_ROUTE_SCRIPT = """set -u
route=$1
rm -f "$route" || exit 1
if [ -e "$route" ]; then exit 1; fi
if ! command -v systemctl >/dev/null 2>&1; then echo caddy=observe_failed; exit 72; fi
timeout {timeout} systemctl is-active --quiet caddy
state=$?
if [ "$state" = 0 ]; then
  command -v caddy >/dev/null 2>&1 || {{ echo caddy=observe_failed; exit 72; }}
  timeout {timeout} caddy validate --config /etc/caddy/Caddyfile >/dev/null 2>&1 || exit 70
  timeout {timeout} systemctl reload caddy || exit 71
  echo caddy=reloaded
elif [ "$state" = 3 ]; then
  echo caddy=inactive
elif [ "$state" = 4 ] && unit=$(timeout {timeout} systemctl show --property=LoadState --property=ActiveState --value caddy) \\
    && [ "$(printf '%s' "$unit" | tr '\\n' ':')" = "not-found:inactive" ]; then
  echo caddy=not_installed
else
  echo caddy=observe_failed
  exit 72
fi
echo route=absent
"""


def caddy_route_cleanup_command(name: str) -> str:
    """Shell that removes a Caddy target's route file and reloads a running Caddy.

    It runs under the same host-global lock as every Caddy fragment apply
    (:data:`CADDY_LOCK_PATH`), so a teardown can never remove a file or
    reload between another transaction's validation and its reload. The
    reload runs whenever Caddy is active, also when the file is already gone,
    so a retry after an interrupted removal still makes the loaded config
    match disk. ``systemctl is-active`` exit 3 counts as inactive (nothing
    serves the route). Exit 4 is what systemd 255 returns for a unit that is
    not installed; it counts as absent only when a separate ``systemctl show``
    succeeds and reports exactly ``LoadState=not-found`` with
    ``ActiveState=inactive``. Any other failure, a timeout or a missing
    ``systemctl`` means the state is unknown and the command fails (72).
    """
    route = shlex.quote(_route_file(name, "caddy"))
    script = _CADDY_ROUTE_SCRIPT.format(timeout=CADDY_PHASE_TIMEOUT_SECONDS)
    return ("set -u; if [ \"$(id -u)\" = 0 ]; then SUDO=; else SUDO=sudo; fi; "
            "$SUDO install -d -m 0755 /run/lock || exit 1; "
            f"$SUDO flock -w {CADDY_LOCK_WAIT_SECONDS} {shlex.quote(CADDY_LOCK_PATH)} "
            f"sh -c {shlex.quote(script)} sandbox-caddy-route {route}")


def nginx_edge_name(name: str) -> str:
    return name.removeprefix("sandbox-")


_COMPARED_FIELDS = ("name", "type", "content", "proxied", "ttl", "comment")


def _remove_cloudflare(found: dict, client) -> list[dict]:
    results = []
    for item in found.get("_records") or []:
        zone_id = item["zone_id"]
        applied = item.get("applied")
        record_id = item.get("created_id")
        if isinstance(applied, dict):
            if _snapshot_untrusted(item):
                results.append({"zone_id": zone_id, "state": "kept_unverifiable", "record_id": record_id})
                continue
            current = client.record(zone_id, record_id)
            if current is None:
                results.append({"zone_id": zone_id, "state": "already_absent", "record_id": record_id})
                continue
            if any(current.get(key) != applied.get(key) for key in _COMPARED_FIELDS):
                results.append({"zone_id": zone_id, "state": "kept_changed", "record_id": record_id})
                continue
        try:
            client.restore_record(zone_id, item.get("previous"), item.get("created_id"))
            results.append({"zone_id": zone_id, "state": "removed"})
        except cloudflare.CloudflareError as exc:
            if not _already_gone(exc):
                raise
            results.append({"zone_id": zone_id, "state": "already_absent"})
    certificate = found.get("origin_certificate")
    if certificate:
        try:
            client.revoke_origin_certificate(certificate)
            results.append({"origin_certificate": "revoked"})
        except cloudflare.CloudflareError as exc:
            if not _already_gone(exc):
                raise
            results.append({"origin_certificate": "already_absent"})
    return results


_RETAINED_KEYS = ("retained_images", "retained_untagged", "retained_refs", "recorded_refs",
                  "recorded_images", "recorded_labelled")


def _retained(remote: dict) -> dict:
    return {key: remote[key] for key in _RETAINED_KEYS if key in remote}


def _kept_shared_row(item: dict) -> dict:
    previous = item.get("previous")
    record_id = item.get("created_id") or (previous.get("id") if isinstance(previous, dict) else None)
    return {"zone_id": item.get("zone_id"), "state": "kept_shared", "record_id": record_id}


def _kept_row_evidence(item: dict, held: set, reserved: dict) -> dict:
    """A kept row's report; one kept for another target's pending apply names it."""
    row = _kept_shared_row(item)
    if not (_record_identities(item) & held):
        applied = item.get("applied") if isinstance(item, dict) else None
        name = applied.get("name") if isinstance(applied, dict) else None
        owner = reserved.get(name.strip().rstrip(".").lower()) if isinstance(name, str) else None
        if owner:
            row["reserved_by"] = owner
    return row


@contextlib.contextmanager
def _target_lease(entry: dict, project: str, environment: str):
    from sandbox.core._paths import RUNTIME_DIR
    from sandbox.hosting import target_lease
    from sandbox.hosting.server_cli_target import is_owner_target
    if not entry or not (is_owner_target(entry) or entry.get("ssh") or remote.control_ready(entry)):
        yield None
        return
    run = lambda command: remote.ssh_run(entry, command, timeout=60)  # noqa: E731
    path = target_lease.lease_path(remote.resolve_sandbox_home(entry), project, environment)
    owner_target = is_owner_target(entry)
    try:
        if owner_target:
            from sandbox.application.server_cli_apply_lease import acquire_owner_lease
            lease = acquire_owner_lease(entry, path, project, environment, run)
        else:
            lease = target_lease.acquire(run, path, target_lease.controller_owner(RUNTIME_DIR))
    except target_lease.LeaseHeld as exc:
        raise DestroyError(f"{exc}; see docs/remote-hosting.md", "host_apply_lease_held") from None
    except target_lease.LeaseUnavailable as exc:
        raise DestroyError(str(exc), "host_apply_lease_unavailable") from None
    try:
        yield lease
    finally:
        from sandbox.hosting.server_cli_target import owner_effect_unknown
        if not owner_effect_unknown(entry):
            if owner_target:
                from sandbox.application.server_cli_apply_lease import release_owner_lease
                release_owner_lease(lease, run)
            else:
                target_lease.release(run, lease)


_FIRST_TRY_SECONDS = 0.05
STATE_LOCK_LABEL = "the host state lock (another target's short state write holds it)"


@contextlib.contextmanager
def _bounded_lock(factory, label: str, deadline: float, *, after_effects: bool = False,
                  command: str = "host destroy"):
    """Enter ``factory(timeout)`` within the one wait budget a destroy has before teardown.

    Destroy takes the target lock, then the host state lock that every apply
    holds for its whole run. Waiting the full lock wait at each in turn outlived
    the stack-down job's deadline with no output (feedback 66252fd8), so all
    waits share ``deadline``, a busy lock is named on stderr, and running out
    fails with ``host_lock_busy`` before anything is removed. After the
    teardown (``after_effects``) a wait still names its lock, and running out
    raises ``TimeoutError`` for the caller's own refusal.
    """
    started = time.monotonic()
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(factory(_FIRST_TRY_SECONDS))
        except TimeoutError:
            left = deadline - time.monotonic()
            if left > 0:
                print(f"{command}: waiting up to {int(left) + 1}s for {label}", file=sys.stderr, flush=True)
                try:
                    stack.enter_context(factory(left))
                    left = None
                except TimeoutError:
                    pass
            if left is not None and after_effects:
                # The caller names what the teardown already did and what is kept.
                raise TimeoutError("operation_busy")
            if left is not None:
                raise DestroyError(f"waited {int(time.monotonic() - started)}s for {label}; "
                                   "nothing was removed, retry when it is free", "host_lock_busy") from None
        yield


def _teardown(entry: dict, record, found: dict, name: str, project: str, environment: str) -> None:
    """Remove the target's route, certificates and stack (or native units) on the remote.

    A ``DestroyError`` with ``remote_returned`` set means the teardown script
    exited on its own, so nothing of this run is still going.
    """
    native = native_target(record, project, environment)
    if native is not None:
        # No Compose project: route, login unit, owned sites, runtime dir; never docker.
        found["native_teardown"] = _native_teardown(entry, native, found)
    else:
        paths = _paths(remote.resolve_sandbox_home(entry), project, environment)
        _remove_edge(entry, name, found["front_door"], bool(found["remote"]["route"]))
        remove_source = not found["other_environments"] and not _other_lifetime_source_owner(
            entry, project, name,
        )
        result = remote.ssh_run(
            entry, _remote_teardown_command(name, paths, remove_source=remove_source), timeout=600,
        )
        output = (result.stdout or "").split()
        if result.returncode != 0 or "removed" not in output:
            detail = " | ".join((result.stderr or "").strip().splitlines()[-3:])[-400:]
            error = DestroyError(f"remote teardown incomplete (exit {result.returncode}"
                                 + (f": {detail}" if detail else "") + "); state kept",
                                 "remote_teardown_incomplete")
            # 255 is SSH's own failure and a negative code a signal that killed the local
            # client; the script may still run after either.
            error.remote_returned = 0 <= result.returncode < 255
            raise error
        found["named_images"] = parse_named_images((result.stdout or "").splitlines())
        found["deploy_source_cleanup"] = next(
            (line.removeprefix("source=") for line in output if line in {
                "source=removed", "source=absent", "source=kept:shared_or_unverified",
                "source=kept:lock_unavailable", "source=kept:other_runtime", "source=kept:unsafe_path",
                "source=kept:active_apply", "source=kept:container", "source=kept:mount",
            }),
            "unknown",
        )


def _finished_destroy(record) -> bool:
    """A fence left by a destroy whose teardown script exited (``_mark_destroy_finished``)."""
    operation = (record or {}).get("active_operation")
    return isinstance(operation, dict) and operation.get("action") == "destroy" \
        and isinstance(operation.get("finished_at"), int)


def _mark_destroy_finished(repository, keys, fence: dict, code, lock_wait: float) -> None:
    """Record on this run's fence that its teardown script exited; best effort.

    Only a fence still equal to this run's is changed, so a later run's fence
    is never touched. Apply and recovery keep refusing the target; a destroy
    retry may proceed (``execute``).
    """
    try:
        with repository.state_lock(timeout_seconds=min(lock_wait, 30)):
            state = hosting.load_host_state()
            changed = False
            for owned_key in keys:
                record = state.get("hosts", {}).get(owned_key)
                if isinstance(record, dict) and record.get("active_operation") == fence:
                    record["active_operation"] = {**fence, "finished_at": int(time.time()),
                                                  "code": str(code or "host_destroy_failed")}
                    changed = True
            if changed:
                repository._write(state)
    except (TimeoutError, OSError, hosting.HostingError):
        pass  # the fence stays as it was: a retry then needs --clear-fenced, as before


def execute(entry: dict, remote_name: str, project: str, environment: str, *,
            clear_fenced: bool = False, client_factory=None,
            lock_wait: float = 600, after_removal=None) -> dict:
    """Remove the target under its mutation transaction; state goes last.

    The shared state lock is never held across an SSH call, so a slow remote does not
    stall other targets. It is held across the Cloudflare calls and the state removal,
    which are bounded per request, so another target's apply cannot land between them.

    ``after_removal(result)`` runs once the target is destroyed (or found
    absent) while the target lease and locks are still held, so releasing its
    lifetime record cannot race a new apply's claim; its return value is
    reported as ``forgotten``.
    """
    from sandbox.hosting.recovery.repository import RecoveryRepository
    key = f"{remote_name}/{project}/{environment}"
    repository = RecoveryRepository()
    # One wait budget for every lock taken before the teardown starts.
    deadline = time.monotonic() + lock_wait
    state_lock = lambda: _bounded_lock(  # noqa: E731
        lambda timeout: repository.state_lock(timeout_seconds=timeout), STATE_LOCK_LABEL, deadline)
    with contextlib.ExitStack() as owned:
        for owned_key in namesakes(remote_name, project, environment):
            owned.enter_context(_bounded_lock(
                lambda timeout, owned_key=owned_key: repository.target_mutation_port(
                    "destroy", timeout_seconds=timeout).target_mutation_transaction(owned_key),
                f"the target lock of {owned_key} (an apply, recovery or retire of this target holds it)",
                deadline))
        # Spec 081 rollout: the same remote target lease every apply holds, so another
        # controller cannot destroy a target in the middle of its private apply.
        owned.enter_context(_target_lease(entry, project, environment))
        with state_lock():
            state = hosting.load_host_state()
        found = plan(state, entry, remote_name, project, environment)
        record = state.get("hosts", {}).get(key)
        claims = _coverage_claims(record)
        legacy_pending = state.get("coverage_release_pending", {}).get(key, [])
        legacy_pending = legacy_pending if isinstance(legacy_pending, list) else [legacy_pending]
        for item in legacy_pending:
            zone = item if isinstance(item, str) else item.get("zone") if isinstance(item, dict) else None
            if isinstance(zone, str) and zone and not any(claim["zone"] == zone for claim in claims):
                claims.append({"mode": "shared", "zone": zone})
        # Every row stays a candidate here, held elsewhere or reserved: the
        # holder may be destroyed or refused before the final locked read
        # below, which alone decides whether each row is removed or kept.
        found["_records"] = _destroy_candidates(record, state, key)
        if not found["found"]:
            cleanup = None
            if _dns_cleanup_rows(state, key):
                cleanup = _retry_dns_cleanup(repository, key, client_factory, lock_wait)
            cleanup_fields = {} if cleanup is None else {"cloudflare": cleanup}
            # Older releases persisted failed releases outside the host record,
            # so this is the only path that can retry them after state removal.
            pending = state.get("coverage_release_pending", {}).get(key, [])
            pending = pending if isinstance(pending, list) else [pending]
            zones = [item if isinstance(item, str) else item.get("zone")
                     for item in pending if isinstance(item, (str, dict))]
            if zones:
                from sandbox.hosting.zone_coverage.client import ZoneCoverageClient
                from sandbox.hosting.zone_coverage import targets
                remaining = list(dict.fromkeys(zone for zone in zones if isinstance(zone, str) and zone))
                client = ZoneCoverageClient(entry)
                for zone in list(remaining):
                    try:
                        targets.release(client, zone, key)
                        remaining.remove(zone)
                    except Exception:
                        pass
                with repository.state_lock(timeout_seconds=lock_wait):
                    latest = hosting.load_host_state()
                    markers = latest.setdefault("coverage_release_pending", {})
                    if remaining:
                        markers[key] = remaining
                    else:
                        markers.pop(key, None)
                    repository._write(latest)
                return _after(after_removal, {
                    "state": "absent", "target": key, "remote": _retained(found["remote"]),
                    "coverage_release": "unknown" if remaining else "released", **cleanup_fields})
            return _after(after_removal, {"state": "absent", "target": key,
                                          "remote": _retained(found["remote"]), **cleanup_fields})
        if found["fences"] and not clear_fenced:
            raise DestroyError(
                "target is fenced by " + ", ".join(found["fences"]) +
                "; check no apply or recovery is still running, then pass --clear-fenced",
                "target_fenced")
        name = found["compose_project"]
        with state_lock():
            # A durable fence: if this run is interrupted while the remote shell
            # keeps going, apply, recovery and a second destroy still refuse.
            # Every key that maps to this Compose name is fenced, so a first apply
            # of a colliding name cannot start under a still-running teardown.
            state = hosting.load_host_state()
            if claims:
                state.setdefault("coverage_release_pending", {})[key] = [claim["zone"] for claim in claims]
            fence = {"action": "destroy", "started_at": int(time.time())}
            for owned_key in namesakes(remote_name, project, environment):
                fenced = state.setdefault("hosts", {}).setdefault(owned_key, {"compose_project": name})
                fenced["active_operation"] = dict(fence)
            repository._write(state)
        try:
            _teardown(entry, record, found, name, project, environment)
        except DestroyError as exc:
            if getattr(exc, "remote_returned", False):
                # Nothing of this run is still going: a later destroy may retry
                # over this fence (apply and recovery still refuse).
                _mark_destroy_finished(repository, namesakes(remote_name, project, environment),
                                       fence, exc.code, lock_wait)
            raise
        client, client_error = None, None
        if found["_records"] or found["origin_certificate"]:
            try:
                client = (client_factory or cloudflare.Client)()
            except cloudflare.CloudflareError as exc:
                # Raised below only when a row is still this target's to remove.
                client_error = exc
        kept = "state and fence kept, re-run with --clear-fenced"
        # A write that timed out may have saved part of the state, so promise nothing there.
        local_step = ("reading or saving local state timed out",
                      "check it with a dry run, then re-run with --clear-fenced", "state_timeout")
        step = ("another operation held the state lock", kept, "state_lock_timeout")
        try:
            with _bounded_lock(lambda timeout: repository.state_lock(timeout_seconds=timeout),
                               STATE_LOCK_LABEL, time.monotonic() + lock_wait, after_effects=True):
                step = local_step
                # Read again: another target can apply onto one of these records during the
                # teardown. Apply reserves its hostnames under this lock before its provider
                # writes (decision 0001), so under it that target has either saved its row,
                # holds its name in a pending reservation, or has not started.
                state = hosting.load_host_state()
                # The full candidate list is checked here: a row another target
                # saved is kept with it, a reservation released since the first
                # read no longer protects its rows, and a row a still-pending
                # reservation names is kept with who holds it and retained.
                found["_records"], cloud, retain = _decide_rows(state, key, found["_records"])
                if client is None and client_error is not None and (
                        found["_records"] or found["origin_certificate"]):
                    raise client_error
                if client is not None:
                    step = ("a Cloudflare request timed out", kept, "provider_timeout")
                    cloud += _remove_cloudflare(found, client)
                    step = local_step
                for owned_key in namesakes(remote_name, project, environment):
                    state.get("hosts", {}).pop(owned_key, None)
                _set_dns_cleanup(state, key, retain)
                repository._write(state)
        except TimeoutError:
            cause, advice, code = step
            raise DestroyError(f"remote teardown finished, but {cause}; {advice}", code) from None
        release_status = None
        if claims:
            remaining = list(claims)
            try:
                from sandbox.hosting.zone_coverage.client import ZoneCoverageClient
                from sandbox.hosting.zone_coverage import targets
                cov_client = ZoneCoverageClient(entry)
                for claim in claims:
                    try:
                        targets.release(cov_client, claim["zone"], key)
                        after = [item for item in remaining if item["zone"] != claim["zone"]]
                        with repository.state_lock(timeout_seconds=lock_wait):
                            latest = hosting.load_host_state()
                            markers = latest.setdefault("coverage_release_pending", {})
                            if after:
                                markers[key] = [item["zone"] for item in after]
                            else:
                                markers.pop(key, None)
                            repository._write(latest)
                        remaining = after
                    except Exception:
                        # Keep this claim while still attempting independent zones.
                        pass
                release_status = "unknown" if remaining else "released"
            except Exception:
                release_status = "unknown"
        found.pop("_records", None)
        result = {"state": "destroyed", **found, "cloudflare": cloud}
        if claims:
            result["shared_coverage_rows"] = found.get("shared_coverage_retained", [])
            result["shared_coverage_retained"] = True
            result["coverage_release"] = release_status
        return _after(after_removal, result)


class ForgetError(hosting.HostingError):
    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


def _forget_row(item: dict, held: set) -> dict:
    """One saved DNS row as ``forget`` reports it."""
    applied = item.get("applied") if isinstance(item.get("applied"), dict) else {}
    previous = item.get("previous") if isinstance(item.get("previous"), dict) else {}
    return {
        "zone_id": item.get("zone_id"),
        "record_id": item.get("created_id") or previous.get("id") or applied.get("id"),
        # Rows saved before snapshots existed keep only ``previous``.
        "name": applied.get("name") or previous.get("name"),
        "type": applied.get("type") or previous.get("type"),
        "content": applied.get("content"),
        "previous_content": previous.get("content"),
        "created_by_sandbox": bool(item.get("created_id")),
        "had_previous": bool(previous),
        "shared_with_other_target": bool(_record_identities(item) & held),
    }


def forget(remote_name: str, project: str, environment: str, *, confirm: bool = False,
           lock_wait: float = 60, stacks=None) -> dict:
    """Drop a hosted target's local state entry without contacting anything.

    For a target whose server is gone. It takes the locks in the order apply
    does (every namesake's target lock, then the remote's registration lock,
    then the state lock) and refuses while ``remote_name`` is still
    registered: a live server's target goes through ``destroy``, which tears
    it down first. Only this target's entry goes, with any colliding-name
    placeholder an interrupted destroy left (it holds nothing else); a real
    target with a colliding name is kept. The result lists every DNS row the
    entry and its cleanup markers held, because after this nothing else
    records them; Cloudflare itself is never called. ``stacks(confirm)`` runs
    after the state lock is released, under the target and registration locks,
    and reports (and with ``confirm`` forgets) this machine's stack records
    for the target; ``complete`` is False when one of them was kept. Without
    ``confirm`` nothing changes. A busy lock raises ``ForgetError``
    ``operation_busy``.
    """
    from sandbox.hosting.recovery.repository import RecoveryRepository
    key = f"{remote_name}/{project}/{environment}"
    repository = RecoveryRepository()
    deadline = time.monotonic() + lock_wait
    try:
        with contextlib.ExitStack() as owned:
            for owned_key in namesakes(remote_name, project, environment):
                owned.enter_context(_bounded_lock(
                    lambda timeout, owned_key=owned_key: repository.target_mutation_port(
                        "destroy", timeout_seconds=timeout).target_mutation_transaction(owned_key),
                    f"the target lock of {owned_key} (an apply, recovery or retire of this target holds it)",
                    deadline, command="host forget"))
            owned.enter_context(remote.registered_remote_lock(
                remote.registration_lock_name(remote_name),
                timeout_seconds=max(deadline - time.monotonic(), _FIRST_TRY_SECONDS)))
            if remote.get_remote(remote_name, adopt_joined=False):
                raise ForgetError(
                    f"{remote_name} is still a registered remote; use `sb host destroy` for its targets, "
                    "or `sb remote remove` it first if the server is gone", "remote_still_registered")
            with _bounded_lock(lambda timeout: repository.state_lock(timeout_seconds=timeout),
                               STATE_LOCK_LABEL, deadline, command="host forget"):
                result = _forget_state(repository, key, remote_name, project, environment, confirm)
            result["stacks"] = stacks(confirm) if stacks is not None else []
    except DestroyError as exc:
        if exc.code != "host_lock_busy":
            raise
        raise ForgetError(f"{exc}", "operation_busy") from None
    except TimeoutError as exc:
        raise ForgetError(f"another host operation holds the registration lock of {remote_name} "
                          f"({exc}); nothing was changed, retry when it is free", "operation_busy") from None
    result["complete"] = not any(row.get("status") == "kept" for row in result["stacks"])
    if confirm:
        result["state"] = {"found": "forgotten", "markers_only": "markers_cleared"}.get(
            result["state"], result["state"])
    return result


def _forget_state(repository, key: str, remote_name: str, project: str, environment: str,
                  confirm: bool) -> dict:
    """``forget``'s report, and with ``confirm`` its state write; the state lock is held."""
    state = hosting.load_host_state()
    hosts = state.get("hosts", {})
    drop = [owned for owned in namesakes(remote_name, project, environment)
            if owned == key and owned in hosts
            or owned != key and _fence_only(hosts.get(owned))]
    held = _records_held_elsewhere(state, key)
    coverage = state.get("coverage_release_pending", {}).get(key) or []
    result = {
        "target": key, "keys": drop,
        "dns_records": [_forget_row(item, held) for item in _target_dns_records(hosts.get(key))],
        "dns_cleanup_pending": [_forget_row(item, held) for item in _dns_cleanup_rows(state, key)],
        "coverage_release_pending": coverage if isinstance(coverage, list) else [coverage],
    }
    markers = bool(result["dns_cleanup_pending"] or result["coverage_release_pending"])
    result["state"] = "found" if drop else "markers_only" if markers else "absent"
    if not confirm or result["state"] == "absent":
        return result
    for owned in drop:
        hosts.pop(owned, None)
    _set_dns_cleanup(state, key, [])
    pending = state.get("coverage_release_pending")
    if isinstance(pending, dict):
        pending.pop(key, None)
        if not pending:
            state.pop("coverage_release_pending")
    repository._write(state)
    return result


def _dns_line(row: dict, label: str) -> str:
    target = row.get("content") or (f"unrecorded, last saved {row['previous_content']}"
                                     if row.get("previous_content") else "?")
    return (f"  {label} {row.get('type') or '?'} {row.get('name') or '?'} -> {target} "
            f"(zone {row.get('zone_id')}, record {row.get('record_id')}"
            + (", shared with another target" if row.get("shared_with_other_target") else "") + ")")


def render_forget(result: dict, *, confirmed: bool) -> str:
    done = result["state"] in {"forgotten", "markers_cleared"}
    verb = "forgot" if done else "would forget"
    lines = []
    if result["keys"]:
        lines.append(f"{result['target']}: {verb} {', '.join(result['keys'])} (local state only)")
    elif result["state"] in {"markers_only", "markers_cleared"}:
        lines.append(f"{result['target']}: no state entry; {verb} its cleanup markers")
    elif result.get("stacks"):
        lines.append(f"{result['target']}: no state entry; only stack records")
    else:
        lines.append(f"{result['target']}: nothing to forget")
    lines += [_dns_line(row, "dns") for row in result["dns_records"]]
    lines += [_dns_line(row, "dns cleanup pending") for row in result["dns_cleanup_pending"]]
    lines += [f"  shared coverage release pending in zone {zone}" for zone in result["coverage_release_pending"]]
    for stack in result.get("stacks") or []:
        lines.append(f"  stack record {stack.get('slug')}: {stack.get('status')}"
                     + (f" ({stack['reason']})" if stack.get("reason") else ""))
    if result["dns_records"] or result["dns_cleanup_pending"]:
        lines.append("  Cloudflare was not changed; these records remain until removed there.")
    if not confirmed and (result["state"] != "absent" or result.get("stacks")):
        lines.append("  re-run with --confirm to drop them")
    elif confirmed and not result.get("complete", True):
        lines.append("  a stack record was kept; re-run the same command to finish")
    return "\n".join(lines)


def _after(after_removal, result: dict) -> dict:
    """Run ``execute``'s ``after_removal`` (locks still held) and report it."""
    if after_removal is not None:
        result["forgotten"] = after_removal(result)
    return result


def _kept_text(remote: dict) -> str:
    """What destroy leaves on the engine: images it cannot show are this target's."""
    named = int(remote.get("retained_images") or 0)
    untagged = int(remote.get("retained_untagged") or 0)
    if not named and not untagged:
        return ""
    refs = list(remote.get("retained_refs") or [])
    text = f"kept {named} labelled images not proven ours"
    if refs:
        text += ": " + ", ".join(refs)
    if named > len(refs):
        text += f" (+{named - len(refs)} more)"
    return text + f", {untagged} untagged"


def _refs_text(refs: list, total: int) -> str:
    text = ": " + ", ".join(refs) if refs else ""
    return text + (f" (+{total - len(refs)} more)" if total > len(refs) else "")


def _named_plan_text(remote: dict) -> str:
    """Dry run of a found target: recorded builds go unless shared; the rest stay."""
    untagged = int(remote.get("retained_untagged") or 0)
    recorded = list(remote.get("recorded_refs") or [])
    total = max(int(remote.get("recorded_images") or 0), len(recorded))
    unproven = [ref for ref in remote.get("retained_refs") or [] if ref not in recorded]
    named = max(0, int(remote.get("retained_images") or 0) - int(remote.get("recorded_labelled") or 0))
    lines = []
    if total:
        lines.append(f"{total} image tags this target built, removed unless a container uses them "
                     "or another target recorded them" + _refs_text(recorded, total))
    if named:
        lines.append(f"kept {named} labelled images with other names (not proven ours)"
                     + _refs_text(unproven, named))
    if untagged:
        lines.append(f"kept {untagged} untagged labelled images")
    return "; ".join(lines)


def _named_result_lines(result: dict) -> list[str]:
    images = result.get("named_images") or {}
    lines = []
    removed = list(images.get("removed") or [])
    if removed:
        lines.append(f"removed {len(removed)} image tags this target built: " + ", ".join(removed))
    for reason in ("moved", "claimed", "shared", "refused", "unlisted", "unverified"):
        refs = [row["ref"] for row in images.get("kept") or () if row.get("reason") == reason]
        if refs:
            why = {"moved": "their tag now names another image",
                   "claimed": "another target recorded them",
                   "shared": "another container uses them", "refused": "docker refused to remove them",
                   "unlisted": "their users could not be checked",
                   "unverified": "not proven ours"}[reason]
            lines.append(f"kept {len(refs)} image tags ({why}): " + ", ".join(refs))
    untagged = int((result.get("remote") or {}).get("retained_untagged") or 0)
    if untagged:
        lines.append(f"kept {untagged} untagged labelled images")
    return lines


def _forgotten_lines(result: dict) -> list[str]:
    forgotten = result.get("forgotten")
    if not isinstance(forgotten, dict):
        return []
    lines = []
    if forgotten.get("lifetime_record") not in (None, "absent"):
        lines.append(f"lifetime record {forgotten['lifetime_record']}")
    for row in forgotten.get("stacks") or ():
        lines.append(f"stack record {row.get('slug') or '?'} {row.get('status')}"
                     + (f" ({row['reason']})" if row.get("reason") else ""))
    return lines


def render(result: dict, *, confirmed: bool) -> str:
    if result.get("state") == "absent" or not result.get("found", True):
        kept = _kept_text(result.get("remote") or {})
        text = f"{result['target']}: nothing to remove" + (f"; {kept}" if kept else "")
        return "\n".join([text, *(f"  {line}" for line in _forgotten_lines(result))])
    if result.get("runtime_kind") == NATIVE_RUNTIME_KIND:
        return _render_native(result, confirmed=confirmed)
    r = result["remote"]
    lines = [f"{result['target']} ({result['compose_project']}, {result['front_door']} front door)"]
    lines.append(f"  containers {r['containers']}, volumes {r['volumes']}, images {r['images']}")
    lines.append(f"  edge route {'present' if r['route'] else 'absent'}, "
                 f"certificates {'present' if r['certs'] else 'absent'}")
    lines.append(f"  runtime dir {r['runtime_kb']} KB (generated secrets live here)")
    if r.get("source_kb"):
        if result["other_environments"]:
            lines.append(f"  deploy source {r['source_kb']} KB kept (shared with "
                         + ", ".join(result["other_environments"]) + ")")
        else:
            lines.append(f"  deploy source {r['source_kb']} KB (removed if no other stack uses it)")
    retained_rows = result.get("shared_coverage_retained")
    if not isinstance(retained_rows, list):
        retained_rows = result.get("shared_coverage_rows") or []
    for row in retained_rows:
        lines.append(f"  shared zone coverage retained for {row['hostname']} in {row['zone']}")
    for row in result["dns_records"]:
        note = "" if row.get("verifiable") else " (applied before verification; check it by hand)"
        lines.append(f"  DNS {row['action']} {row['record_id']}{note}")
    for hostname in result.get("dns_external") or []:
        lines.append(f"  DNS for {hostname} is managed outside Sandbox; left untouched")
    lines.append(f"  origin certificate {'yes' if result['origin_certificate'] else 'none recorded'}")
    lines.append(f"  local state entry {'yes' if result['state_entry'] else 'no'}")
    if result["other_environments"]:
        lines.append("  keeps deploy source for " + ", ".join(result["other_environments"]))
    if result["fences"]:
        lines.append("  fenced by " + ", ".join(result["fences"]) + " (needs --clear-fenced)")
    if result.get("finished_destroy"):
        lines.append(f"  an earlier destroy ended with {result['finished_destroy'].get('code')}; "
                     "this run continues it")
    for row in result.get("cloudflare") or []:
        if row.get("state") == "kept_changed":
            lines.append(f"  DNS record {row['record_id']} in zone {row['zone_id']} changed since the last apply; left in place")
        elif row.get("state") == "kept_unverifiable":
            lines.append(f"  DNS record {row['record_id']} in zone {row['zone_id']} could not be verified; left in place")
        elif row.get("state") == "already_absent" and row.get("record_id"):
            lines.append(f"  DNS record {row['record_id']} in zone {row['zone_id']} was already gone")
        elif row.get("state") == "kept_shared":
            lines.append(f"  DNS record {row['record_id']} in zone {row['zone_id']} is now held by another target; left in place")
    if not confirmed:
        kept = _named_plan_text(r)
        if kept:
            lines.append(f"  {kept}")
        lines.append("dry run; re-run with --confirm to remove")
    else:
        lines.append("removed")
        lines.extend(f"  {line}" for line in _named_result_lines(result))
        lines.extend(f"  {line}" for line in _forgotten_lines(result))
    return "\n".join(lines)


def _render_native(result: dict, *, confirmed: bool) -> str:
    native = result.get("native") or {}
    lines = [f"{result['target']} (native, {native.get('incarnation_id')}, {result['front_door']} front door)"]
    lines.append(f"  front-door route {native.get('route') or 'none'}")
    lines.append(f"  login gate {native.get('login_unit') or 'none'}")
    for site in native.get("sites") or ():
        lines.append(f"  RexEnv site {site['native_name']} (site_id {site.get('site_id') or 'unrecorded'}), "
                     f"wp_dir {site['wp_dir']}")
    for name in native.get("upstream_preserved") or ():
        lines.append(f"  upstream {name} is run by someone else; left untouched")
    lines.append(f"  runtime dir {native.get('runtime_dir')}")
    for row in result.get("dns_records") or ():
        note = "" if row.get("verifiable") else " (applied before verification; check it by hand)"
        lines.append(f"  DNS {row['action']} {row['record_id']}{note}")
    for hostname in result.get("dns_external") or []:
        lines.append(f"  DNS for {hostname} is managed outside Sandbox; left untouched")
    lines.append(f"  origin certificate {'yes' if result.get('origin_certificate') else 'none recorded'}")
    if result.get("fences"):
        lines.append("  fenced by " + ", ".join(result["fences"]) + " (needs --clear-fenced)")
    if not confirmed:
        lines.append("dry run; re-run with --confirm to remove")
    else:
        lines.append("removed")
        lines.extend(f"  {line}" for line in _forgotten_lines(result))
    return "\n".join(lines)


def dumps(result: dict) -> str:
    return json.dumps(result, sort_keys=True)
