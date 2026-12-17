"""Observe whether a lost server exec still occupies its host job slot."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
import sys
import time

from .process import _boot_id, is_boot_session_identity, linux_process_table, process_absence_proven

CAPACITY_RETIRED = "orphaned_host_capacity_retired"


@dataclass(frozen=True)
class LostExecCapacity:
    job_id: str
    result: str
    process: dict


def observe_lost_exec_capacity(snapshot: dict) -> LostExecCapacity | None:
    if not lost_exec_capacity_absent(snapshot):
        return None
    return LostExecCapacity(snapshot["job_id"], snapshot["result_json"], snapshot["process"])


def lost_exec_capacity_absent(snapshot: dict, *, proc_root: Path = Path("/proc")) -> bool:
    """Check the original Linux execution scope without signalling work.

    A container runtime may continue work outside the supervisor's process
    scope. This evidence is only for capacity. It cannot retire a workspace
    or host-exec target lease, or establish a terminal result.
    """
    if not sys.platform.startswith("linux"):
        return False
    if (snapshot.get("kind") != "server-cli" or snapshot.get("workspace_label") != "server-exec"
            or snapshot.get("lifecycle") != "cancelling" or snapshot.get("parent_job_id") is not None):
        return False
    try:
        provenance = json.loads(snapshot.get("execution_policy_provenance_json") or "{}")
        result = json.loads(snapshot.get("result_json") or "{}")
        if (not isinstance(provenance.get("server_cli.exec_target"), str)
                or not isinstance(provenance.get("server_cli.exec_service"), str)
                or result.get("owned_work_stopped") is not False):
            return False
        recorded = result.get("owned_descendants")
        process = snapshot["process"]
        boot = process["host_boot_id"]
        child = process["child_pid"]
        if (not isinstance(recorded, list) or len(recorded) > 1024
                or not is_boot_session_identity(boot) or _boot_id(proc_root) != boot
                or process["child_pgid"] != child
                or not str(process["child_start_identity"]).isdecimal()
                or not str(process["supervisor_start_identity"]).isdecimal()):
            return False
        pids = (*recorded, child, process["supervisor_pid"])
        if any(type(pid) is not int or pid <= 1 for pid in pids):
            return False
        if not all(process_absence_proven(pid) for pid in pids):
            return False

        # The job's user scope follows this prefix even when the child and
        # supervisor shared a cgroup and the row has no child override.
        scope_prefix = f"sandbox-job-{snapshot['job_id'][:16]}-"
        child_scope = process.get("child_cgroup_path")
        deadline = time.monotonic() + 2
        for _ in range(2):
            saw_process = False
            for pid, pgid, session_id, _state in linux_process_table(proc_root):
                saw_process = True
                if time.monotonic() >= deadline or pgid == child or session_id == child:
                    return False
                try:
                    cgroup = (proc_root / str(pid) / "cgroup").read_text(encoding="ascii")
                except (FileNotFoundError, ProcessLookupError):
                    continue
                if not cgroup.startswith("0::/") or len(cgroup.splitlines()) != 1:
                    return False
                path = cgroup.strip()[3:]
                if (child_scope and (path == child_scope or path.startswith(child_scope + "/"))
                        or any(part.startswith(scope_prefix) and part.endswith(".scope")
                               for part in path.split("/"))):
                    return False
            if not saw_process:
                return False
        return all(process_absence_proven(pid) for pid in pids)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False
