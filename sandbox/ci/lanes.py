"""Which ``act`` runs may go side by side, and the two lanes they go in.

act names its containers, volumes and networks after the workflow and the job,
and gives a job the host's network. Two runs can therefore take each other's
containers or ports, so all of them used to wait for one lock. A cell that
provably shares nothing gets names and a network of its own and takes whichever
lane is free. Every other cell runs as before, one at a time, in the first lane.
See docs/decisions/0021-ci-cells-side-by-side.md.
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from sandbox.ci import lane_rules
from sandbox.project_registry.lifecycle import project_lock_path

# The first name is the lock every act run took before there were lanes.
LANES = (".ci-act", ".ci-act-2")
WAIT_MESSAGE = "waiting for another CI run on this host"
# A cell gets 3 GB unless the caller says otherwise; the server's CI slice holds two of those.
SHARED_MEMORY = 3 * 1024 ** 3
# act cuts a container's name here, and the lane's mark has to be in what is left.
_LONGEST_WORKFLOW_NAME = 40


def _memory(limits) -> int:
    given = dict(str(item).split("=", 1) for item in limits if "=" in str(item)).get("memory", "3g")
    return int(given[:-1]) * 1024 ** {"k": 1, "m": 2, "g": 3}[given[-1]]


def _opted_out(root: Path) -> bool:
    """Whether the project's sandbox.config.* says ``"ci": {"sideBySide": false}``."""
    from sandbox.config import descriptors
    for home in (root, root.joinpath(*descriptors.CONFIG_SUBDIRECTORY)):
        if config := descriptors._first_config(home):
            return (descriptors._load_mapping(config).get("ci") or {}).get("sideBySide", True) is not True
    return False


def shares_nothing(data: object, job_id: str, root: Path, *, limits=(), act_args=()) -> bool:
    """Whether this job, and each job it needs, can run beside another act run. Every doubt says no."""
    try:
        if (_memory(limits) > SHARED_MEMORY or any(item.startswith("--network") for item in act_args)
                or len(str(data.get("name") or "")) > _LONGEST_WORKFLOW_NAME or _opted_out(Path(root))
                or not all(isinstance(job, dict) for job in data["jobs"].values())):
            return False
        wanted, seen = [job_id], set()
        while wanted:
            name = wanted.pop()
            if name not in seen:
                seen.add(name)
                job = data["jobs"][name]
                lane_rules.check_job(data, job, root)
                needs = job.get("needs") or []
                wanted += [needs] if isinstance(needs, str) else needs
        return True
    except (lane_rules.Doubt, AttributeError, IndexError, KeyError, OSError, RecursionError, TypeError, ValueError):
        return False


def lane_mark(runtime_dir: Path, lane: int) -> str:
    """What the names of this lane's containers carry: the same in every run, another in another Sandbox."""
    return f"lane{lane + 1}-{hashlib.sha256(str(Path(runtime_dir).resolve()).encode()).hexdigest()[:8]}"


def sweep(mark: str, *, run=subprocess.run) -> None:
    """Remove the containers and volumes a killed run left in this lane.

    Only the holder of the lane may call this: whoever made them held it before,
    and is gone. A failure is no reason to stop; act replaces those of the same job.
    """
    from sandbox.core._docker import docker_daemon_preflight
    try:
        if docker_daemon_preflight().get("ok") is not True:
            return
        for listing, removal in ((("ps", "-a", "--format", "{{.Names}}"), ("rm", "-f", "-v")),
                                 (("volume", "ls", "--format", "{{.Name}}"), ("volume", "rm"))):
            found = run(["docker", *listing, "--filter", f"name=-{mark}-"],
                        capture_output=True, text=True, check=False, timeout=30).stdout.split()
            if names := [name for name in found if name.startswith("act-") and f"-{mark}-" in name]:
                run(["docker", *removal, *names], capture_output=True, text=True, check=False, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pass


def with_own_names(data: dict, mark: str) -> dict:
    """A copy whose job names, and so act's container and volume names, are this lane's alone."""
    data = copy.deepcopy(data)
    data.setdefault("name", "workflow")  # act would take the copy's own, random file name.
    for job_id, job in data["jobs"].items():
        job["name"] = f"{mark} {job.get('name') or job_id}"
    return data


def act_options(lane: int, *, as_runner: bool = False) -> list[str]:
    """What act gets for a cell that shares nothing, in its lane.

    act's cache server is on the host, where a firewall may drop calls from this
    network: without it the cache steps go on, with it they hang. The second lane
    has action and tool caches of its own, because act and the setup actions
    write to theirs without a lock that another process sees; a cell that runs as
    ``runner`` keeps its tools in its own container.
    """
    options = ["--network=bridge", "--no-cache-server"]
    if lane:
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / f"act-lane-{lane + 1}"
        options += ["--action-cache-path", str(cache)]
        if not as_runner:
            tools = f"/opt/hostedtoolcache/lane-{lane + 1}"
            options += ["--env", f"RUNNER_TOOL_CACHE={tools}", "--env", f"AGENT_TOOLSDIRECTORY={tools}"]
    return options


@contextmanager
def free_lane(runtime_dir: Path, *, sleep=time.sleep):
    """Hold the first lane that is free; yields its number."""
    directory = Path(runtime_dir) / "locks"
    directory.mkdir(parents=True, exist_ok=True)
    handles = [project_lock_path(Path(runtime_dir) / name, directory).open("w") for name in LANES]
    try:
        announced = False
        while True:
            for number, handle in enumerate(handles):
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                yield number
                return
            if not announced:
                print(WAIT_MESSAGE, file=sys.stderr, flush=True)
                announced = True
            sleep(1)
    finally:
        for handle in handles:
            handle.close()  # Closing gives the lane back.
