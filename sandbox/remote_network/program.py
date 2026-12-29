"""The fixed remote range program (spec 063 research R2, contract).

It is :mod:`sandbox.remote_network.ranges` verbatim (stdlib only) followed by a
driver, sent over the authenticated SSH transport like the 061 pin program.
One source of truth decides overlap on both sides. State lives under the
remote ``$SANDBOX_HOME/runtime/network-ranges`` (directory 0700, files 0600);
every write happens under an exclusive flock on ``state.lock``, and the
read-only operations never create the directory.
"""
from __future__ import annotations

import base64
import json
import shlex
from pathlib import Path

from sandbox.hosting.names import COMPOSE_PROJECT_RE

MAX_RANGES = 16
MAX_LISTED = 256
MAX_TABLE = 32
MAX_NETWORKS_PER_REQUEST = 16
MAX_OBSERVED = 4096
# The listing is bounded at 64 KiB (contract); allocations get most of it,
# ranges (at most 16 short rows) and the envelope the rest.
MAX_LIST_BYTES = 64 * 1024
MAX_LIST_ALLOCATION_BYTES = 56 * 1024

_DRIVER = r'''

# ---- driver -----------------------------------------------------------------
import base64 as _b64, fcntl as _fcntl, json as _json, os as _os, re as _re
import subprocess as _sp, sys as _sys, time as _time

_home = _sys.argv[1]
_request = _json.loads(_b64.b64decode(_sys.argv[2]).decode())
_root = _os.path.join(_home, "runtime", "network-ranges")
_state_path = _os.path.join(_root, "state.json")
_now = int(_time.time())
_op = _request.get("op")
_ID = _re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_NET = _re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_HOLDER = _re.compile(r"h-[0-9a-f]{16}")


def _emit(value):
    if _op == "hosted-release":
        if value.get("ok", True):
            raise SystemExit(0)
        print(value["code"] + ": " + value["message"], file=_sys.stderr)
        raise SystemExit(1)
    value.setdefault("ok", True)
    value["op"] = _op
    print(_json.dumps(value, sort_keys=True))
    raise SystemExit(0)


def _refuse(code, message, **data):
    _emit({"ok": False, "code": code, "message": message, "data": data})


def _run(argv):
    try:
        done = _sp.run(argv, capture_output=True, text=True, timeout=8)
    except (OSError, _sp.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _loads(text):
    try:
        return _json.loads(text) if text is not None else None
    except ValueError:
        return None


def _observe(details=False):
    status, nets, routes = "complete", set(), set()
    observed = []
    ids = _run(["docker", "network", "ls", "-q", "--no-trunc"])
    if ids is None:
        status = "partial"
    elif details and len(ids.split()) > MAX_OBSERVED:
        status = "partial"
    elif ids.split():
        data = _loads(_run(["docker", "network", "inspect", *ids.split()]))
        if not isinstance(data, list) or (details and len(data) != len(ids.split())):
            status = "partial"
        else:
            for item in data:
                ipam = (item or {}).get("IPAM") if isinstance(item, dict) else None
                cfgs = ipam.get("Config") if isinstance(ipam, dict) else None
                if details and (not isinstance(ipam, dict) or
                                not isinstance(item.get("Name"), str) or
                                not isinstance(item.get("Labels") or {}, dict) or
                                (cfgs is not None and not isinstance(cfgs, list))):
                    status = "partial"
                    continue
                subnets = set()
                for cfg in cfgs if isinstance(cfgs, list) else []:
                    if isinstance(cfg, dict) and isinstance(cfg.get("Subnet"), str):
                        subnet = cfg["Subnet"]
                        if details:
                            try:
                                ipaddress.ip_network(subnet, strict=False)
                            except ValueError:
                                status = "partial"
                        subnets.add(subnet)
                    elif details:
                        status = "partial"
                nets.update(subnets)
                if details:
                    observed.append((item["Name"], item.get("Labels") or {}, subnets))
    data = _loads(_run(["ip", "-j", "-4", "route", "show", "table", "all"]))
    if not isinstance(data, list):
        status = "partial"
    else:
        for item in data:
            dst = item.get("dst") if isinstance(item, dict) else None
            if isinstance(dst, str) and dst != "default":
                route = dst if "/" in dst else dst + "/32"
                if details:
                    try:
                        ipaddress.IPv4Network(route, strict=False)
                    except ValueError:
                        status = "partial"
                routes.add(route)
            elif details and dst != "default":
                status = "partial"
    if len(nets) > MAX_OBSERVED or len(routes) > MAX_OBSERVED:
        status = "partial"
    result = {"status": status, "networks": sorted(nets)[:MAX_OBSERVED],
              "routes": sorted(routes)[:MAX_OBSERVED]}
    if details:
        result["observed"] = observed
    return result


def _lock(exclusive):
    if exclusive:
        _os.makedirs(_root, mode=0o700, exist_ok=True)
        _os.chmod(_root, 0o700)
        fd = _os.open(_os.path.join(_root, "state.lock"), _os.O_CREAT | _os.O_RDWR, 0o600)
        _fcntl.flock(fd, _fcntl.LOCK_EX)
        return fd
    try:
        fd = _os.open(_os.path.join(_root, "state.lock"), _os.O_RDONLY)
    except FileNotFoundError:
        return None
    _fcntl.flock(fd, _fcntl.LOCK_SH)
    return fd


def _load():
    try:
        with open(_state_path) as handle:
            state = _json.load(handle)
    except FileNotFoundError:
        return {"schema": 1, "ranges": [], "allocations": [], "capacity_proof": None}
    except (OSError, ValueError):
        _refuse("range_state_invalid", "remote range state is unreadable; nothing was changed")
    if (not isinstance(state, dict) or state.get("schema") != 1
            or not isinstance(state.get("ranges"), list)
            or not isinstance(state.get("allocations"), list)):
        _refuse("range_state_invalid", "remote range state is invalid; nothing was changed")
    return state


def _save(state):
    temp = _state_path + ".tmp"
    fd = _os.open(temp, _os.O_CREAT | _os.O_WRONLY | _os.O_TRUNC, 0o600)
    with _os.fdopen(fd, "w") as handle:
        _json.dump(state, handle, sort_keys=True)
        handle.flush()
        _os.fsync(handle.fileno())
    _os.chmod(temp, 0o600)
    _os.replace(temp, _state_path)


def _ranges(state):
    return [parse_range(r["cidr"], r["subnet_prefix"]) for r in state["ranges"]]


def _range_stats(state):
    capacity = sum(r.capacity for r in _ranges(state))
    allocated = len(state["allocations"])
    return {"capacity": capacity, "allocated": allocated, "usable": max(0, capacity - allocated)}


def _table(allocations):
    rows = sorted(allocations, key=lambda a: (a["allocated_at"], a["allocation_id"]))
    return [{"allocation_id": a["allocation_id"], "owner_id": a["owner_id"],
             "owner_kind": a["owner_kind"], "workspace_id": a["workspace_id"],
             "age_seconds": max(0, _now - a["allocated_at"])} for a in rows[:MAX_TABLE]]


if _op == "inventory":
    _emit({"inventory": _observe()})

if _op == "list":
    if not _os.path.isdir(_root):
        _emit({"ranges": [], "allocations": [], "capacity_proof": None, "truncated": False})
    _fd = _lock(False)
    _state = _load()
    _allocs = sorted(_state["allocations"], key=lambda a: (a["allocated_at"], a["allocation_id"]))
    _shown, _size = [], 0
    for _row in _allocs[:MAX_LISTED]:
        _size += len(_json.dumps(_row, sort_keys=True)) + 2
        if _size > MAX_LIST_ALLOCATION_BYTES:
            break
        _shown.append(_row)
    _emit({"ranges": [dict(r, capacity=parse_range(r["cidr"], r["subnet_prefix"]).capacity)
                      for r in _state["ranges"]][:MAX_RANGES],
           "allocations": _shown,
           "capacity_proof": _state.get("capacity_proof"),
           "truncated": len(_shown) < len(_allocs)})

if _op == "stats":
    # Count-only admission evidence: never creates state, never shows a subnet.
    if not _os.path.isdir(_root):
        _emit({"range": {"capacity": 0, "allocated": 0, "usable": 0}, "table": []})
    _fd = _lock(False)
    _state = _load()
    _emit({"range": _range_stats(_state), "table": _table(_state["allocations"])})

if _op == "instance-owners":
    # Reap's sweep: instance owners after an optional cursor, each with every
    # network it holds, a page at a time so no owner's networks are cut off.
    _after = _request.get("after")
    if _after is not None and (not isinstance(_after, str) or not _ID.fullmatch(_after)):
        _refuse("range_request_invalid", "cursor must be an owner id")
    if not _os.path.isdir(_root):
        _emit({"owners": [], "truncated": False})
    _fd = _lock(False)
    _state = _load()
    _owners, _newest = {}, {}
    for _a in _state["allocations"]:
        if _a["owner_kind"] == "instance" and (_after is None or _a["owner_id"] > _after):
            _owners.setdefault(_a["owner_id"], set()).add(_a["network"])
            _newest[_a["owner_id"]] = max(_newest.get(_a["owner_id"], 0), _a["allocated_at"])
    _page = sorted(_owners)[:MAX_LISTED]
    _emit({"owners": [{"owner_id": _o, "networks": sorted(_owners[_o]),
                       "age_seconds": max(0, _now - _newest[_o])} for _o in _page],
           "truncated": len(_owners) > len(_page)})

if _op == "assign":
    try:
        _dev = parse_range(_request.get("cidr"), _request.get("subnet_prefix"))
    except RangeError as exc:
        _refuse(exc.code, str(exc), **exc.data)
    _holder = _request.get("holder")
    if not isinstance(_holder, str) or not _HOLDER.fullmatch(_holder):
        _refuse("range_invalid", "assigning holder is invalid")
    _fd = _lock(True)
    _state = _load()
    try:
        _noop = check_assignment(_dev, inventory_from_payload(_observe()), _ranges(_state))
    except RangeError as exc:
        _refuse(exc.code, str(exc), **exc.data)
    if not _noop:
        if len(_state["ranges"]) >= MAX_RANGES:
            _refuse("range_capacity_reached", "the remote already has the maximum number of ranges")
        _state["ranges"].append({"range_id": _dev.range_id, "cidr": str(_dev.cidr),
                                 "subnet_prefix": _dev.subnet_prefix,
                                 "assigned_at": _now, "assigned_by": _holder})
        _save(_state)
    _emit({"assigned": not _noop, "range_id": _dev.range_id, "capacity": _dev.capacity})

if _op == "allocate":
    _kind = _request.get("owner_kind")
    _owner, _ws = _request.get("owner_id"), _request.get("workspace_id")
    _names = _request.get("networks")
    _pool = _request.get("pool_capacity")
    if (_kind not in ("workspace", "job", "instance") or not isinstance(_owner, str)
            or not _ID.fullmatch(_owner) or not isinstance(_ws, str) or not _ID.fullmatch(_ws)
            or (_kind == "workspace" and _owner != _ws)
            or (_kind == "instance") != _owner.startswith("instance:")
            or not isinstance(_names, list) or not 0 < len(_names) <= MAX_NETWORKS_PER_REQUEST
            or not all(isinstance(n, str) and _NET.fullmatch(n) for n in _names)
            or len(set(_names)) != len(_names)
            or not (_pool is None or (type(_pool) is int and 0 <= _pool < 2**31))):
        _refuse("range_request_invalid", "allocation request is invalid")
    _fd = _lock(True)
    _state = _load()
    if any(a["network"] in _names and a["owner_kind"] == "hosted"
           for a in _state["allocations"]):
        _refuse("range_network_collision", "a hosted target already owns the network name")
    _have = {(a["workspace_id"], a["network"]): a for a in _state["allocations"]}
    _missing = [n for n in _names if (_ws, n) not in _have]
    _new = []
    if _missing and _state["ranges"]:
        _used = [a["subnet"] for a in _state["allocations"]]
        _observed = inventory_from_payload(_observe())
        if not _observed.complete:
            # An unseen network could already occupy a subnet we would grant.
            _refuse("range_inventory_unknown",
                    "the remote network inventory is partial; nothing was allocated")
        # Skip subnets a network Sandbox did not allocate already occupies.
        _foreign = [n for n in _observed.networks if str(n) not in set(_used)]
        for _dev, _subnet in free_subnets(_ranges(_state), _used):
            if any(_subnet.overlaps(f) for f in _foreign):
                continue
            _new.append((_dev, _subnet))
            if len(_new) == len(_missing):
                break
    _stats = _range_stats(_state)
    _proof = {"proven_at": _now, "pool_capacity": _pool, "range_capacity": _stats["capacity"],
              "allocated": _stats["allocated"], "usable": _stats["usable"]}
    if _missing and len(_new) < len(_missing):
        _state["capacity_proof"] = _proof
        _save(_state)
        _emit({"granted": [], "exhausted": bool(_state["ranges"]), "no_range": not _state["ranges"],
               "required": len(_missing), "range": _stats, "table": _table(_state["allocations"])})
    _granted = []
    for _name in _names:
        _existing = _have.get((_ws, _name))
        if _existing is None:
            _dev, _subnet = _new.pop(0)
            _seed = "\0".join((_ws, _name, str(_subnet), str(_now), _owner))
            _existing = {"allocation_id": "a-" + hashlib.sha256(_seed.encode()).hexdigest()[:16],
                         "range_id": _dev.range_id, "subnet": str(_subnet),
                         "owner_kind": _kind, "owner_id": _owner, "workspace_id": _ws,
                         "network": _name, "allocated_at": _now}
            _state["allocations"].append(_existing)
        _granted.append({"allocation_id": _existing["allocation_id"], "network": _name,
                         "subnet": _existing["subnet"]})
    _stats = _range_stats(_state)
    _proof.update(allocated=_stats["allocated"], usable=_stats["usable"])
    _state["capacity_proof"] = _proof
    _save(_state)
    _emit({"granted": _granted, "exhausted": False, "no_range": False, "range": _stats})

if _op == "release-owner":
    _owner, _ws = _request.get("owner_id"), _request.get("workspace_id")
    if (_owner is None) == (_ws is None) or not isinstance(_owner or _ws, str) \
            or not _ID.fullmatch(_owner or _ws):
        _refuse("range_request_invalid", "release needs exactly one of owner_id or workspace_id")
    if not _os.path.isdir(_root):
        _emit({"released": 0})
    _fd = _lock(True)
    _state = _load()
    _keep = [a for a in _state["allocations"] if a["owner_kind"] == "hosted"
             or not (a["owner_id"] == _owner if _owner else a["workspace_id"] == _ws)]
    _released = len(_state["allocations"]) - len(_keep)
    if _released:
        _state["allocations"] = _keep
        _save(_state)
    _emit({"released": _released})

'''


_HOSTED_OWNER = r'''
# The host target lease serializes apply and teardown of one hosted target.
if not _os.path.isfile(_state_path):
    _emit({"grants": {}})
_project, _side = _request.get("project"), _request.get("side_only", False)
if (not isinstance(_project, str) or
        not _project.startswith("sandbox-host-") or _project == "sandbox-host-" or
        not _re.fullmatch(_hosted_project_pattern, _project) or
        type(_side) is not bool):
    _refuse("range_request_invalid", "hosted network owner is invalid")
# Keep existing identifiers where they fit the range store's ID contract.
# Docker ownership checks use the full project name.
_hosted_workspace_id = _project
if not _ID.fullmatch("hosted-side:" + _project):
    _hosted_workspace_id = "sha256:" + hashlib.sha256(_project.encode()).hexdigest()
_owner = "hosted:" + _hosted_workspace_id
_side_owner = "hosted-side:" + _hosted_workspace_id
'''

_HOSTED_RELEASE = r'''
_fd = _lock(True)
_state = _load()
_owners = {_side_owner} if _side else {_owner, _side_owner}
if not any(a["owner_id"] in _owners for a in _state["allocations"]):
    _emit({})
_labels = ["sandbox.hostside=" + _project]
if not _side:
    _labels.append("com.docker.compose.project=" + _project)
for _label in _labels:
    _ids = _run(["docker", "network", "ls", "-q", "--filter", "label=" + _label])
    if _ids is None or _ids.strip():
        _refuse("range_release_unavailable", "cannot prove the hosted networks are gone")
_state["allocations"] = [a for a in _state["allocations"] if a["owner_id"] not in _owners]
_save(_state)
_emit({})
'''

_HOSTED_PREPARE = r'''
import tempfile as _tempfile


def _hosted_model(project):
    files = _request.get("files")
    if (not isinstance(files, list) or not files or
            any(not isinstance(path, str) or not path.startswith("/") for path in files)):
        _refuse("range_request_invalid", "hosted Compose inputs are invalid")
    inputs = _loads(_sys.stdin.read())
    if (not isinstance(inputs, dict) or not isinstance(inputs.get("environment"), str) or
            not isinstance(inputs.get("override"), str)):
        _refuse("range_request_invalid", "hosted Compose inputs are invalid")
    try:
        # Compose reads the candidate environment from disk. Keep it private and
        # remove it as soon as config exits, before the allocation can change state.
        with _tempfile.NamedTemporaryFile(prefix="sandbox-host-network-", suffix=".env") as env_file:
            env_file.write(inputs["environment"].encode())
            env_file.flush()
            argv = ["docker", "compose", "--env-file", env_file.name, "-p", project]
            for path in files:
                argv.extend(("-f", path))
            argv += ["-f", "-", "--profile", "*", "config", "--format", "json"]
            process = _sp.run(argv, input=inputs["override"], capture_output=True, text=True,
                              timeout=45, env=dict(_os.environ, SANDBOX_HOST_ENV_FILE=env_file.name))
    except (OSError, UnicodeError, _sp.SubprocessError):
        process = None
    model = _loads(process.stdout) if process is not None and process.returncode == 0 else None
    if not isinstance(model, dict) or model.get("name") != project:
        _refuse("range_compose_config_unavailable", "cannot resolve the hosted Compose networks")
    return model


def _hosted_owned(labels, project, key, side):
    if side:
        return labels.get("sandbox.hostside") == project
    return (labels.get("com.docker.compose.project") == project and
            labels.get("com.docker.compose.network") == key)


def _hosted_prepare(project, owner, names, pinned, side):
    observed = _observe(details=True)
    inventory = inventory_from_payload(observed)
    if not inventory.complete:
        _refuse("range_inventory_unknown", "cannot verify the hosted network inventory")
    occupied = {name: [] for name in names.values()}
    for name, labels, subnets in observed["observed"]:
        if name in occupied:
            occupied[name].append((labels, set(_networks(subnets))))
    allocations = _state["allocations"]
    by_name = {}
    for allocation in allocations:
        by_name.setdefault(allocation["network"], []).append(allocation)
    used = [a["subnet"] for a in allocations]
    blocked = (*inventory.networks, *inventory.routes, *pinned)
    available = ((dev, subnet) for dev, subnet in free_subnets(_ranges(_state), used)
                 if not any(subnet.overlaps(other) for other in blocked))
    grants = {}
    for key, name in names.items():
        live = occupied[name]
        matches = by_name.get(name, [])
        if (len(live) > 1 or
                (live and not _hosted_owned(live[0][0], project, key, side)) or
                len(matches) > 1 or (matches and matches[0]["owner_id"] != owner)):
            _refuse("range_network_collision", f"hosted network {name} has a conflicting owner")
        if matches:
            subnet = ipaddress.IPv4Network(matches[0]["subnet"])
            if live:
                foreign = (other for other_name, _, subnets in observed["observed"]
                           if other_name != name for other in _networks(subnets))
                collision = (live[0][1] != {subnet} or
                             any(subnet.overlaps(other) for other in foreign))
            else:
                collision = any(subnet.overlaps(other) for other in blocked)
            if collision:
                _refuse("range_network_collision",
                        f"hosted network {name} conflicts with its recorded subnet; "
                        "the allocation was kept")
        elif live:
            # Legacy networks retain their live addressing.
            continue
        else:
            candidate = next(available, None)
            if candidate is None:
                _refuse("docker_network_subnet_exhausted", "no free hosted subnet remains; "
                        "remove an unused stack or assign another range")
            dev, subnet = candidate
            seed = "\0".join((project, name, str(subnet), str(_now), owner))
            allocations.append({
                "allocation_id": "a-" + hashlib.sha256(seed.encode()).hexdigest()[:16],
                "range_id": dev.range_id, "subnet": str(subnet), "owner_kind": "hosted",
                "owner_id": owner, "workspace_id": _hosted_workspace_id, "network": name,
                "allocated_at": _now,
            })
        grants[key] = str(subnet)
    if len(allocations) != len(used):
        _save(_state)
    _emit({"grants": grants})


# Resolve Compose outside the store lock. On an assigned host, inspect and
# compare the resulting network names while holding the allocation lock.
if not _load()["ranges"]:
    _emit({"grants": {}})
_pinned = []
if _side:
    _names = {"default": "sandbox-hostside-" + _project.removeprefix("sandbox-host-") + "_net"}
else:
    _model = _hosted_model(_project)
    try:
        _created, _outside = _override["compose_networks"](_model)
        _names = _override["docker_names"](_model, _created, hosted=True)
    except _override["OverrideError"] as exc:
        _refuse(exc.code, str(exc))
    for _key in _outside:
        _spec = _model["networks"][_key]
        if not _spec.get("external"):
            _ipam = _spec.get("ipam") or {}
            _pinned.extend(_networks(row.get("subnet") for row in (_ipam.get("config") or [])
                                    if isinstance(row, dict)))
if not _names:
    _emit({"grants": {}})
if len(_names) > MAX_NETWORKS_PER_REQUEST:
    _refuse("range_request_invalid", "the hosted Compose model creates too many networks")
_fd = _lock(True)
_state = _load()
_hosted_prepare(_project, _side_owner if _side else _owner, _names, _pinned, _side)
'''


def program_text(*, hosted_operation: str | None = None) -> str:
    """The ranges module source followed by the driver and its bounds."""
    source = (Path(__file__).with_name("ranges.py")).read_text()
    bounds = (f"\nMAX_RANGES = {MAX_RANGES}\nMAX_LISTED = {MAX_LISTED}\n"
              f"MAX_TABLE = {MAX_TABLE}\nMAX_NETWORKS_PER_REQUEST = {MAX_NETWORKS_PER_REQUEST}\n"
              f"MAX_OBSERVED = {MAX_OBSERVED}\n"
              f"MAX_LIST_ALLOCATION_BYTES = {MAX_LIST_ALLOCATION_BYTES}\n")
    hosted_source = ""
    hosted_owner = f"\n_hosted_project_pattern = {COMPOSE_PROJECT_RE.pattern!r}\n" + _HOSTED_OWNER
    if hosted_operation == "hosted-release":
        hosted_source = hosted_owner + _HOSTED_RELEASE
    elif hosted_operation == "hosted-prepare":
        override = Path(__file__).with_name("override.py").read_text()
        hosted_source = (hosted_owner + f"\n_override = {{}}\nexec({override!r}, _override)\n"
                         + _HOSTED_PREPARE)
    return source + bounds + _DRIVER + hosted_source + '\n_refuse("range_request_invalid", "unknown operation")\n'


def remote_command(request: dict, *, home: str | None = None) -> str:
    payload = base64.b64encode(
        json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).decode()
    target = shlex.quote(home) if home is not None else '"${SANDBOX_HOME:-$HOME/sandbox}"'
    source = program_text(hosted_operation=request["op"])
    return f"python3 -c {shlex.quote(source)} {target} {shlex.quote(payload)}"
