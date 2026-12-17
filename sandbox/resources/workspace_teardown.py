"""Workspace job evidence, stack teardown and safe tree removal for reclaim (spec 066).

The functions are injected verbatim into the remote resource program (see
``remote._program``), so they import only the standard library, inside the
function body, and take every side effect as an argument (Python 3.8).
:func:`privileged_remover_source` alone runs on the controller: it builds
the ``sudo -n python3 -I`` program from :func:`read_mount_points` and
:func:`remove_tree_nofollow`.
"""
from __future__ import annotations

DEFAULT_FINISHED_JOB_IDLE_SECONDS = 6 * 3600
# Spec 080: a workspace with more bound strays than this is left for review.
MAX_STRAYS_PER_CHECKOUT = 10


def owns_compose_project(workspace, project):
    """Whether compose ``project`` belongs to workspace checkout ``workspace``.

    ``sandbox-<workspace>``, a ``sandbox-<workspace>-<label>`` instance of it,
    or a truncation of that name that still carries the full ``-workspace-``
    marker plus 8 hash characters; never a hosted ``sandbox-host-*`` project.
    """
    marker = "-workspace-"
    if (not isinstance(workspace, str) or marker not in workspace
            or not isinstance(project, str) or not project.startswith("sandbox-")
            or project.startswith("sandbox-host-")):
        return False
    segment = project[len("sandbox-"):]
    if segment == workspace or segment.startswith(workspace + "-"):
        return True
    minimum = workspace.index(marker) + len(marker) + 8
    return len(segment) >= minimum and workspace.startswith(segment)


def assess_stray_container(container, checkout):
    """Decide whether one unlabeled container is a stray owned by ``checkout``.

    ``container`` is one ``docker inspect`` object (or the same keys from a
    format template). Returns ``{"owned", "reason", "evidence", "fingerprint"}``:
    ``owned`` is true only when the container has no Compose, stack, swarm or
    Sandbox label and no ``sandbox-`` name, every mount is a bind whose source
    (as written and resolved) is ``checkout`` or below it, it uses only the
    default bridge network, and its restart policy is none. ``reason`` names
    the first rule that protects it. ``fingerprint`` hashes the evidence the
    cleanup compares before acting (spec 080 research R4); it leaves out the
    running state so a stop that a crash interrupted still matches.
    """
    import hashlib
    import json
    import os

    def verdict(reason, evidence=None, fingerprint=None):
        return {"owned": reason is None, "reason": reason,
                "evidence": evidence or {}, "fingerprint": fingerprint}

    def section(name):
        value = container.get(name)
        return value if isinstance(value, dict) else None

    def inside(path, root):
        return path == root or path.startswith(root.rstrip("/") + "/")

    if not isinstance(container, dict) or not isinstance(checkout, str):
        return verdict("invalid_record")
    identity = container.get("Id")
    name = container.get("Name")
    config, host, state = section("Config"), section("HostConfig"), section("State")
    settings = section("NetworkSettings")
    mounts = container.get("Mounts")
    if (not isinstance(identity, str) or not identity or not isinstance(name, str)
            or config is None or host is None or state is None or settings is None
            or not isinstance(mounts, list) or not os.path.isabs(checkout)
            or os.path.normpath(checkout) != checkout.rstrip("/")):
        return verdict("invalid_record")
    labels = config.get("Labels") or {}
    networks = settings.get("Networks") or {}
    restart = host.get("RestartPolicy") or {}
    if (not isinstance(labels, dict) or not isinstance(networks, dict)
            or not isinstance(restart, dict)):
        return verdict("invalid_record")
    display = name.lstrip("/")
    mount_rows = []
    for mount in mounts:
        if not isinstance(mount, dict):
            return verdict("invalid_record")
        mount_rows.append({
            "type": mount.get("Type"), "source": mount.get("Source"),
            "destination": mount.get("Destination"), "name": mount.get("Name"),
            "rw": mount.get("RW"),
        })
    evidence = {
        "id": identity, "name": display, "image": config.get("Image"),
        "created": container.get("Created"), "started_at": state.get("StartedAt"),
        "restart_count": container.get("RestartCount"),
        "running": state.get("Running") is True,
        "network_mode": host.get("NetworkMode"), "networks": sorted(networks),
        "mounts": [{"type": row["type"], "source": row["source"],
                    "destination": row["destination"]} for row in mount_rows],
    }
    fingerprint = hashlib.sha256(json.dumps({
        "id": identity, "name": name, "created": container.get("Created"),
        "config_image": config.get("Image"), "image": container.get("Image"),
        "labels": labels,
        "mounts": sorted(mount_rows, key=lambda row: json.dumps(row, sort_keys=True)),
        "network_mode": host.get("NetworkMode"), "networks": sorted(networks),
        "restart_policy": restart.get("Name"), "started_at": state.get("StartedAt"),
        "restart_count": container.get("RestartCount"),
    }, sort_keys=True, default=str).encode()).hexdigest()
    for key in labels:
        lowered = str(key).lower()
        if lowered.startswith(("com.docker.compose.", "com.docker.stack.",
                               "com.docker.swarm.")):
            return verdict("compose_project", evidence, fingerprint)
    if (any("sandbox" in str(key).lower() for key in labels)
            or display.startswith("sandbox-")):
        return verdict("sandbox_identity", evidence, fingerprint)
    if not mount_rows:
        return verdict("no_mounts", evidence, fingerprint)
    root = checkout.rstrip("/")
    resolved_root = os.path.realpath(root)
    for row in mount_rows:
        if row["type"] == "volume":
            return verdict("named_volume", evidence, fingerprint)
        if row["type"] != "bind":
            return verdict("unsupported_mount", evidence, fingerprint)
        source = row["source"]
        if (not isinstance(source, str) or not os.path.isabs(source)
                or os.path.normpath(source) != source.rstrip("/")
                or not inside(source.rstrip("/"), root)
                or not inside(os.path.realpath(source), resolved_root)):
            return verdict("bind_outside_checkout", evidence, fingerprint)
    if (host.get("NetworkMode") not in ("default", "bridge")
            or any(net != "bridge" for net in networks)):
        return verdict("non_default_network", evidence, fingerprint)
    if restart.get("Name") not in (None, "", "no"):
        return verdict("restart_policy", evidence, fingerprint)
    return verdict(None, evidence, fingerprint)


def job_workspace_references(jobs, *, now, idle_seconds):
    """Map each job's canonical project root to its reclaim references.

    ``retained_job`` protects the workspace: any non-terminal job (queued,
    running, cancelling, unknown), and any retained terminal job that finished
    within ``idle_seconds`` or whose finish time is unknown. A retained terminal
    job that finished longer ago adds ``finished_job_idle`` instead. Any
    ``retained_job`` on a path wins over ``finished_job_idle``.
    """
    from datetime import datetime
    from pathlib import Path

    terminal = {"succeeded", "failed", "timed_out", "cancelled", "interrupted"}

    def finished_epoch(value):
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str) and value:
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None
        return None

    references = {}
    for job in jobs or ():
        if not isinstance(job, dict):
            continue
        root = job.get("project_root")
        if not isinstance(root, str) or not root:
            continue
        lifecycle = job.get("lifecycle")
        retained = (
            job.get("cleanup_state") == "retained"
            or (job.get("cleanup_policy") == "retain"
                and job.get("cleanup_state") != "completed")
        )
        if lifecycle in terminal and not retained:
            continue
        reference = "retained_job"
        if lifecycle in terminal:
            finished = finished_epoch(job.get("finished_at"))
            if finished is not None and now - finished >= idle_seconds:
                reference = "finished_job_idle"
        canonical = str(Path(root).resolve(strict=False))
        references.setdefault(canonical, set()).add(reference)
    return {
        path: (("retained_job",) if "retained_job" in refs else ("finished_job_idle",))
        for path, refs in references.items()
    }


def teardown_workspace_stack(run, workspace, container_ids, *, record=None,
                             strays=None, checkout=None, pause=None, scope=None,
                             require_scope=False):
    """Remove the compose project(s) exclusively owned by one workspace.

    Spec 090: ``scope`` (``{"containers": [...], "volumes": [...],
    "networks": [...]}``, full container and network IDs) is the exact set a
    reviewer approved or the routine revalidated. Before anything is
    touched, every member of every project found is listed again; one that is
    not in ``scope`` refuses the whole workspace
    (``unapproved_stack_member:<kind>:<id>``), so nothing outside the set is
    ever removed. Without ``scope`` the teardown removes what it finds, as
    before, unless ``require_scope`` is set (a keep-set request): then a
    missing or malformed scope refuses the workspace before any engine call.
    Every check, the scope's included, runs before the first stop or remove,
    so a refusal leaves planned strays and project members untouched.

    Spec 080: ``strays`` (a list, possibly empty, of the plan's
    ``remove_containers``) and ``checkout`` (the planned path) switch on the
    reviewed-plan mode. Every container bound to the checkout is listed fresh;
    an unplanned or changed unlabeled one, or a foreign project, refuses the
    whole workspace before anything is touched. Each planned stray is then
    recorded, stopped and removed, and only then is the project torn down.
    With ``strays`` None (an older plan) any unlabeled bound container still
    refuses, as before.

    ``run(argv, timeout) -> (code, stdout, stderr)``. Only a workspace
    checkout (``<repo>-workspace-<hash>``) owns a stack. Its projects are every
    container or volume project named ``sandbox-<workspace>``, a
    ``sandbox-<workspace>-<label>`` instance of it, or a truncation of that
    name that still carries the full ``-workspace-`` marker plus 8 hash
    characters; never a hosted ``sandbox-host-*`` project. A base checkout owns
    no stack; given ``checkout``, any container bound to it, to a path inside it
    or to a parent of it refuses it. Projects
    are found from the engine's containers, volumes and networks, not only from
    containers bound to the checkout, because a job database never binds it. Volumes still used by a container outside the
    project, and networks with outside endpoints, are kept and reported.
    """
    import json
    import os

    result = {"ok": True, "projects": [], "containers_removed": 0,
              "volumes_removed": [], "volumes_kept_shared": [],
              "networks_removed": [], "networks_kept": [], "failures": []}

    record = record or (lambda kind, locator, **extra: None)
    allowed = None
    if scope is not None or require_scope:
        # Spec 090: validate the approved set before any engine call.
        allowed = {}
        for kind in ("containers", "volumes", "networks"):
            values = scope.get(kind) if isinstance(scope, dict) else None
            if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
                result["ok"] = False
                result["failures"].append("invalid_teardown_scope")
                return result
            allowed[kind] = set(values)
    base = not isinstance(workspace, str) or "-workspace-" not in workspace
    if base:
        if not isinstance(checkout, str):
            return result
        # A base checkout owns no stack and no strays, but a container that
        # binds it still keeps it: list them below, plan none, stop there.
        strays = []

    def owned(project):
        return owns_compose_project(workspace, project)

    def lines(code, out):
        return [line.strip() for line in str(out or "").splitlines() if line.strip()] \
            if code == 0 else None

    ids = [item for item in container_ids or () if isinstance(item, str) and item]
    projects = []
    if strays is not None:
        # Spec 080: judge every container bound to the checkout now, before
        # any mutation, against the reviewed plan.
        def refuse(reason):
            result["ok"] = False
            result["failures"].append(reason)
            return result

        result["strays_removed"] = []
        if pause is None:
            import time
            pause = time.sleep
        planned = {}
        # 10 is MAX_STRAYS_PER_CHECKOUT; this body is shipped without globals.
        if (not isinstance(strays, list) or len(strays) > 10
                or not isinstance(checkout, str) or not checkout.startswith("/")):
            return refuse("invalid_planned_strays")
        for item in strays:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or not item["id"] or not isinstance(item.get("fingerprint"), str)
                    or not item["fingerprint"] or item["id"] in planned):
                return refuse("invalid_planned_strays")
            planned[item["id"]] = item["fingerprint"]
        code, out, _err = run(["docker", "ps", "-aq", "--no-trunc"], 30)
        present = lines(code, out)
        if present is None:
            return refuse("bound_list_failed")

        def missing(err):
            # IDs a "No such object" error names; None for any other error.
            # A container removed between two engine calls is not evidence
            # of anything, but only once that exact ID is reported gone.
            named = set()
            for line in str(err or "").splitlines():
                line = line.strip()
                if not line:
                    continue
                lowered = line.lower()
                if "no such object" not in lowered and "no such container" not in lowered:
                    return None
                named.add(line.rsplit(" ", 1)[-1].strip())
            return named

        def reconciled(code, err, requested, seen):
            gone = missing(err) if code != 0 else set()
            if gone is None or (code != 0 and not gone):
                return None
            if any(item not in seen and item not in gone for item in requested):
                return None
            return gone

        bound = []
        alive = set()
        root = checkout.rstrip("/")
        real_root = os.path.realpath(root) + "/"
        # `.workspace-` checkouts own no stack by name, but are workspaces.
        parents_keep = base and ".workspace-" not in str(workspace)
        for offset in range(0, len(present), 100):
            batch = present[offset:offset + 100]
            code, out, err = run(["docker", "inspect", "--format",
                                  "{{json .Id}} {{json .Mounts}}"] + batch, 60)
            seen = set()
            for line in str(out or "").splitlines():
                if not line.strip():
                    continue
                text = line.strip()
                try:
                    identity, end = json.JSONDecoder().raw_decode(text)
                    mounts = json.loads(text[end:])
                except (ValueError, TypeError):
                    return refuse("bound_list_failed")
                if not isinstance(identity, str) or not isinstance(mounts, list):
                    return refuse("bound_list_failed")
                seen.add(identity)
                for mount in mounts:
                    source = str((mount or {}).get("Source") or "") if isinstance(mount, dict) else ""
                    real = os.path.realpath(source).rstrip("/") + "/" if source else ""
                    if source and (
                            source.rstrip("/") == root or source.startswith(root + "/")
                            or real.startswith(real_root)
                            # A base checkout is also kept by a bind of a parent of it.
                            or parents_keep and real_root.startswith(real)):
                        bound.append(identity)
                        break
            if reconciled(code, err, batch, seen) is None:
                return refuse("bound_list_failed")
            alive.update(seen)
        inspected = []
        if bound:
            code, out, err = run(["docker", "inspect"] + bound, 60)
            try:
                inspected = json.loads(out or "[]")
            except ValueError:
                return refuse("bound_inspect_failed")
            if not isinstance(inspected, list) or not all(isinstance(r, dict) for r in inspected):
                return refuse("bound_inspect_failed")
            gone = reconciled(code, err, bound, {r.get("Id") for r in inspected})
            if gone is None:
                return refuse("bound_inspect_failed")
            alive.difference_update(gone)
        matched = []
        for found in inspected:
            identity = found.get("Id")
            labels = (found.get("Config") or {}).get("Labels") or {}
            project = labels.get("com.docker.compose.project") if isinstance(labels, dict) else None
            if project:
                if not owned(project):
                    return refuse("bound_container_not_exclusive")
                if project not in projects:
                    projects.append(project)
                continue
            if identity not in planned:
                return refuse("unplanned_bound_container:" + str(identity))
            verdict = assess_stray_container(found, checkout)
            if not verdict["owned"] or verdict["fingerprint"] != planned[identity]:
                return refuse("container_evidence_changed:" + identity)
            matched.append(identity)
        for identity in planned:
            if identity in alive and identity not in matched:
                # Still on the host but no longer bound (or no longer judged
                # as the same container): not what the operator reviewed.
                return refuse("container_evidence_changed:" + identity)

        def current(identity, stopped=False):
            # Docker has no compare-and-remove, so each mutation is preceded
            # by a fresh inspect of that one container; what is left is the
            # gap between this inspect and the engine call that follows.
            code, out, err = run(["docker", "inspect", identity], 30)
            if code != 0:
                gone = missing(err)
                return "absent" if gone is not None and identity in gone else None
            try:
                rows = json.loads(out or "[]")
            except ValueError:
                return None
            if (not isinstance(rows, list) or len(rows) != 1
                    or not isinstance(rows[0], dict) or rows[0].get("Id") != identity):
                return None
            verdict = assess_stray_container(rows[0], checkout)
            if not verdict["owned"] or verdict["fingerprint"] != planned[identity]:
                return "changed"
            if stopped and (rows[0].get("State") or {}).get("Running") is not False:
                return "running"
            return "match"

        stray_plan = (planned, matched, current)
        ids = []
        if base:
            return result

    def remove_strays():
        # Runs only after every check below passed: nothing is stopped or
        # removed while a later check could still refuse the workspace.
        if strays is None:
            return None
        planned, matched, current = stray_plan
        for identity in planned:
            if identity not in matched:
                result["strays_removed"].append(identity)
                continue
            for step in ("stop", "rm"):
                state = current(identity, stopped=step == "rm")
                if state == "absent":
                    break
                if state is None:
                    return refuse("stray_inspect_failed:" + identity)
                if state == "running":
                    return refuse("stray_still_running:" + identity)
                if state != "match":
                    return refuse("container_evidence_changed:" + identity)
                if step == "stop":
                    record("stray_container", identity, fingerprint=planned[identity])
                    argv = ["docker", "stop", "-t", "5", identity]
                else:
                    argv = ["docker", "rm", identity]
                code, _out, err = run(argv, 30)
                if code == 0:
                    continue
                message = str(err).lower()
                if step == "stop":
                    if "no such container" not in message:
                        return refuse("stray_stop_failed:" + identity)
                    continue
                # A container started with --rm removes itself once stopped,
                # so this remove can race the daemon's own: accept exactly
                # those two answers, and only once an inspect shows it gone.
                if "no such container" not in message and not (
                        "removal of container" in message
                        and "already in progress" in message):
                    return refuse("stray_rm_failed:" + identity)
                for _attempt in range(10):
                    if current(identity, stopped=True) == "absent":
                        break
                    pause(1)
                else:
                    return refuse("stray_rm_failed:" + identity)
            result["strays_removed"].append(identity)
        return None

    if ids:
        code, out, _err = run(["docker", "inspect", "--format",
                               '{{json .Config.Labels}}'] + ids, 60)
        if code != 0:
            result["ok"] = False
            result["failures"].append("inspect_failed")
            return result
        for line in str(out or "").splitlines():
            try:
                labels = json.loads(line) or {}
            except ValueError:
                result["ok"] = False
                result["failures"].append("inspect_invalid")
                return result
            project = labels.get("com.docker.compose.project") if isinstance(labels, dict) else None
            if not owned(project):
                result["ok"] = False
                result["failures"].append("bound_container_not_exclusive")
                return result
            if project not in projects:
                projects.append(project)
    label_format = '{{.Label "com.docker.compose.project"}}'
    for argv in (["docker", "ps", "-a", "--format", label_format],
                 ["docker", "volume", "ls", "--format", label_format],
                 ["docker", "network", "ls", "--format", label_format]):
        names = lines(*run(argv, 60)[:2])
        if names is None:
            result["ok"] = False
            result["failures"].append("list_projects_failed")
            return result
        for project in names:
            if owned(project) and project not in projects:
                projects.append(project)
    result["projects"] = projects
    if allowed is not None:
        # Spec 090: list every member with full identities and refuse before
        # any mutation when one was not in the reviewed set.
        for project in projects:
            label = "label=com.docker.compose.project=" + project
            for kind, argv in (
                    ("containers", ["docker", "ps", "-aq", "--no-trunc", "--filter", label]),
                    ("volumes", ["docker", "volume", "ls", "-q", "--filter", label]),
                    ("networks", ["docker", "network", "ls", "-q", "--no-trunc", "--filter", label])):
                found = lines(*run(argv, 30)[:2])
                if found is None:
                    result["ok"] = False
                    result["failures"].append("list_" + kind + "_failed:" + project)
                    return result
                for member in found:
                    if member not in allowed[kind]:
                        result["ok"] = False
                        result["failures"].append(
                            "unapproved_stack_member:" + kind[:-1] + ":" + member)
                        return result
        if strays is not None:
            # A planned stray is removed only when the approved set names it.
            for identity in stray_plan[0]:
                if identity not in allowed["containers"]:
                    result["ok"] = False
                    result["failures"].append("unapproved_stack_member:container:" + identity)
                    return result
    if remove_strays() is not None:
        return result
    for project in projects:
        label = "label=com.docker.compose.project=" + project
        members = lines(*run(["docker", "ps", "-aq"] + (["--no-trunc"] if allowed is not None else [])
                             + ["--filter", label], 30)[:2])
        if members is None:
            result["ok"] = False
            result["failures"].append("list_containers_failed:" + project)
            return result
        for container in members:
            if allowed is not None and container not in allowed["containers"]:
                # Appeared after the check above: never removed unreviewed.
                result["ok"] = False
                result["failures"].append("unapproved_stack_member:container:" + container)
                continue
            record("container", container)
            run(["docker", "stop", "-t", "5", container], 30)
            code, _out, err = run(["docker", "rm", "-f", "-v", container], 30)
            if code == 0 or "no such container" in str(err).lower():
                result["containers_removed"] += 1
            else:
                result["ok"] = False
                result["failures"].append("container_rm_failed")
        volumes = lines(*run(["docker", "volume", "ls", "-q", "--filter", label], 30)[:2])
        if volumes is None:
            result["ok"] = False
            result["failures"].append("list_volumes_failed:" + project)
            return result
        for volume in volumes:
            if allowed is not None and volume not in allowed["volumes"]:
                result["ok"] = False
                result["failures"].append("unapproved_stack_member:volume:" + volume)
                continue
            users = lines(*run(["docker", "ps", "-aq", "--filter", "volume=" + volume], 30)[:2])
            if users is None:
                result["ok"] = False
                result["failures"].append("volume_users_unknown")
                return result
            if users:
                result["volumes_kept_shared"].append(volume)
                continue
            record("volume", volume)
            code, _out, err = run(["docker", "volume", "rm", volume], 60)
            if code == 0 or "no such volume" in str(err).lower():
                result["volumes_removed"].append(volume)
            else:
                result["ok"] = False
                result["failures"].append("volume_rm_failed")
        networks = lines(*run(["docker", "network", "ls", "-q"]
                              + (["--no-trunc"] if allowed is not None else [])
                              + ["--filter", label], 30)[:2])
        if networks is None:
            result["ok"] = False
            result["failures"].append("list_networks_failed:" + project)
            return result
        for network in networks:
            if allowed is not None and network not in allowed["networks"]:
                result["ok"] = False
                result["failures"].append("unapproved_stack_member:network:" + network)
                continue
            record("network", network)
            code, _out, err = run(["docker", "network", "rm", network], 30)
            if code == 0 or "no such network" in str(err).lower():
                result["networks_removed"].append(network)
            elif "active endpoints" in str(err).lower():
                result["networks_kept"].append(network)
            else:
                result["ok"] = False
                result["failures"].append("network_rm_failed")
    return result


def read_mount_points():
    """Every mount point in ``/proc/self/mountinfo``, or None when it cannot be read.

    Stdlib only, imports inside: injected into the remote resource program
    and into the privileged remover (:func:`privileged_remover_source`).
    """
    import os

    points = []
    try:
        with open("/proc/self/mountinfo", "r", encoding="utf-8", errors="surrogateescape") as table:
            for line in table:
                fields = line.split(" ")
                if len(fields) < 5:
                    return None
                point, index, decoded = fields[4], 0, ""
                while index < len(point):
                    chunk = point[index:index + 4]
                    if len(chunk) == 4 and chunk[0] == "\\" and chunk[1:].isdigit():
                        decoded += chr(int(chunk[1:], 8))
                        index += 4
                    else:
                        decoded += point[index]
                        index += 1
                points.append(os.path.normpath(decoded))
    except OSError:
        return None
    return points or None


def remove_tree_nofollow(root, components, expected, mounts, mount_id=None, *, empty_only=False):
    """Remove ``root/<components>`` by descriptor, never following a link or entering a mount.

    ``root`` is a trusted directory and is opened as given. Every name in
    ``components`` is opened from its parent's descriptor with
    ``O_NOFOLLOW``, so a component swapped for a symlink fails the open
    instead of being followed; nothing is resolved again by path. Every
    directory opened below the root (each intermediate component, the leaf
    and every directory the removal enters) must be on its parent's mount:
    the same device, a ``(st_dev, st_ino)`` that is no mount point's (a
    same-filesystem bind mount), a path that is not a mount point and, where
    ``/proc/self/fdinfo`` reports ``mnt_id``, its parent's mount id. The
    last component is the leaf: its ``(st_dev, st_ino)`` must equal
    ``expected`` (when given) and it is removed from the validated parent
    descriptor. A directory leaf is emptied through its own descriptor unless
    ``empty_only`` requires it to be empty already.

    ``mounts`` lists the host's mount points; None reads them with
    :func:`read_mount_points`. ``mount_id(fd)`` returns a descriptor's mount
    id or None; None reads ``/proc/self/fdinfo`` (no ``mnt_id`` there, as on
    macOS, falls back to the device and mount point checks). Returns None
    once removed, ``"absent"`` when the leaf is gone, ``"changed"`` when the
    leaf is not the expected one, ``"mount"`` on a mount at, above (below
    the root) or below the leaf (nothing more is removed) and
    ``"mount_table"`` when the table cannot be read; raises OSError
    otherwise. Stdlib only, imports inside, Python 3.8.
    """
    import os
    import stat
    import sys

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    names = [str(part) for part in components]
    base = os.path.normpath(str(root))
    if (not base.startswith("/") or not names
            or any(not name or name in (".", "..") or "/" in name or "\0" in name for name in names)):
        raise OSError("refusing an unsafe path")
    if mounts is None:
        mounts = read_mount_points()
        if mounts is None:
            return "mount_table"
    # The mount table names canonical paths: only the trusted root is
    # resolved, never a component below it.
    trusted = os.path.realpath(base)
    target = os.path.join(trusted, *names)
    points = {os.path.normpath(str(mount)) for mount in mounts}
    prefix = target.rstrip("/") + "/"
    if any(point == target or point.startswith(prefix) for point in points):
        return "mount"
    identities = set()
    for point in points:
        if point in ("/proc", "/sys") or point.startswith(("/proc/", "/sys/")):
            continue
        try:
            info = os.stat(point)
        except OSError:
            continue
        identities.add((info.st_dev, info.st_ino))
    wanted = None if expected is None else (int(expected[0]), int(expected[1]))

    def fdinfo_mount_id(descriptor):
        try:
            with open("/proc/self/fdinfo/%d" % descriptor, "r") as info_file:
                for line in info_file:
                    if line.startswith("mnt_id:"):
                        return int(line.split(":", 1)[1].strip())
        except (OSError, ValueError):
            return None
        return None

    read_id = fdinfo_mount_id if mount_id is None else mount_id
    require_id = sys.platform.startswith("linux")

    def crosses(info, where, parent_info, parent_id, opened):
        # Whether the directory ``opened`` (stat ``info``, path ``where``) is
        # on another mount than its parent; ``opened`` may be None before it
        # is opened. Returns (crossing, its mount id).
        if (where in points or info.st_dev != parent_info.st_dev
                or (info.st_dev, info.st_ino) in identities):
            return "mount", None
        if opened is None:
            return None, None
        child_id = read_id(opened)
        if child_id is None and (require_id or parent_id is not None):
            return "mount_table", None
        if child_id != parent_id:
            return "mount", child_id
        return None, child_id

    def enter(directory, name, where, parent_info, parent_id, info=None):
        # Open ``name`` below ``directory`` with every mount check; returns
        # (descriptor, stat, mount id) or a verdict string.
        if info is None:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            raise OSError("not a directory: " + where)
        if crosses(info, where, parent_info, parent_id, None)[0]:
            return "mount"
        child = os.open(name, flags, dir_fd=directory)
        try:
            opened = os.fstat(child)
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise OSError("directory replaced during removal: " + where)
            crossing, child_id = crosses(opened, where, parent_info, parent_id, child)
        except BaseException:
            os.close(child)
            raise
        if crossing:
            os.close(child)
            return crossing
        return child, opened, child_id

    def remove_directory(parent, name, opened):
        try:
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return "absent"
        if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
            return "changed"
        os.rmdir(name, dir_fd=parent)
        return None

    def empty(directory, where, directory_info, directory_id):
        with os.scandir(directory) as entries:
            children = [entry.name for entry in entries]
        for name in children:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                os.unlink(name, dir_fd=directory)
                continue
            entered = enter(directory, name, where + "/" + name, directory_info, directory_id, info)
            if isinstance(entered, str):
                return entered
            child, child_info, child_id = entered
            try:
                crossing = empty(child, where + "/" + name, child_info, child_id)
                if not crossing:
                    crossing = remove_directory(directory, name, child_info)
            finally:
                os.close(child)
            if crossing:
                return "changed" if crossing == "absent" else crossing
        return None

    parent = os.open(base, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
    try:
        holder = os.fstat(parent)
        holder_id = read_id(parent)
        if holder_id is None and require_id:
            return "mount_table"
        where = trusted
        for name in names[:-1]:
            where = where.rstrip("/") + "/" + name
            entered = enter(parent, name, where, holder, holder_id)
            if isinstance(entered, str):
                return entered
            os.close(parent)
            parent, holder, holder_id = entered
        leaf_name = names[-1]
        try:
            info = os.stat(leaf_name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return "absent"
        identity = (info.st_dev, info.st_ino)
        if wanted is not None and identity != wanted:
            return "changed"
        if identity in identities or info.st_dev != holder.st_dev:
            return "mount"
        if not stat.S_ISDIR(info.st_mode):
            if empty_only:
                return "changed"
            os.unlink(leaf_name, dir_fd=parent)
            return None
        leaf = os.open(leaf_name, flags, dir_fd=parent)
        try:
            opened = os.fstat(leaf)
            if (opened.st_dev, opened.st_ino) != identity:
                return "changed"
            mounted, leaf_id = crosses(opened, target, holder, holder_id, leaf)
            crossing = mounted
            if not crossing and not empty_only:
                crossing = empty(leaf, target, opened, leaf_id)
            if not crossing:
                crossing = remove_directory(parent, leaf_name, opened)
        finally:
            os.close(leaf)
        if crossing:
            return crossing
    finally:
        os.close(parent)
    return None


PRIVILEGED_REMOVER_EXIT = {None: 0, "mount": 3, "mount_table": 4, "changed": 5, "absent": 6}


def privileged_remover_source():
    """The ``sudo -n python3 -I -c`` program that runs :func:`remove_tree_nofollow`.

    Its one argument is JSON ``{"root", "components", "expected"}``: the
    same trusted root, un-resolved components and expected leaf identity
    the unprivileged walk used, so the retry repeats that walk exactly.
    Exit codes are :data:`PRIVILEGED_REMOVER_EXIT`; 1 is any other failure.
    """
    import inspect

    return (inspect.getsource(read_mount_points) + "\n\n"
            + inspect.getsource(remove_tree_nofollow) + "\n\n"
            "import json\n"
            "import sys\n"
            "try:\n"
            "    spec = json.loads(sys.argv[1])\n"
            "    expected = spec.get('expected')\n"
            "    verdict = remove_tree_nofollow(\n"
            "        spec['root'], list(spec['components']),\n"
            "        None if expected is None else (int(expected[0]), int(expected[1])), None,\n"
            "        empty_only=spec.get('empty_only') is True)\n"
            "except PermissionError:\n"
            "    sys.exit(7)\n"
            "except (OSError, ValueError, KeyError, TypeError, IndexError):\n"
            "    sys.exit(1)\n"
            "sys.exit(" + repr(PRIVILEGED_REMOVER_EXIT) + ".get(verdict, 1))\n")
