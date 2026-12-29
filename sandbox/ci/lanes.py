"""Which ``act`` runs may go side by side, and the two lanes they go in.

act names its containers, volumes and networks after the workflow and the job,
and gives a job the host's network. Two runs can therefore take each other's
containers or ports, so each waits for one lock. A job that someone named as
safe gets names and a network of its own and takes whichever lane is free. No
code of the project is read to guess whether a job is safe.
See docs/decisions/0021-ci-cells-side-by-side.md.
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from sandbox.project_registry.lifecycle import project_lock_path

# The first name is the lock every act run took before there were lanes.
LANES = (".ci-act", ".ci-act-2")
WAIT_MESSAGE = "waiting for another CI run on this host"
# A cell gets 3 GB unless the caller says otherwise; the server's CI slice holds two of those.
SHARED_MEMORY = 3 * 1024 ** 3
# act cuts a container's name here, and the lane's mark has to be in what is left.
_LONGEST_WORKFLOW_NAME = 40
_MAX_CONFIG_BYTES = 1024 * 1024
# How a remote names the copy of a checkout that one job runs in (core/_remote.py).
_WORKSPACE_SUFFIX = re.compile(r"-workspace-[0-9a-f]{14}$")
_SETUP_ACTION = re.compile(r"[\w.-]+/(?:action-)?setup(?:-|@|$)", re.I)


def exceeds_shared_memory(limits) -> bool:
    given = dict(str(item).split("=", 1) for item in limits if "=" in str(item)).get("memory", "3g")
    return int(given[:-1]) * 1024 ** {"k": 1, "m": 2, "g": 3}[given[-1]] > SHARED_MEMORY


def _names(config: dict, key: str, file: str) -> list[str]:
    """The list ``ci.<key>`` of a parsed config; ValueError when it is something else."""
    block = config.get("ci")
    names = block.get(key) if isinstance(block, dict) else block
    if names is None:
        return []
    if names is block or not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise ValueError(f"ci.{key} in {file} is not a list of names")
    return names


def _project_names(root: Path) -> list[str]:
    """``"ci": {"sideBySide": [...]}`` in the checkout's own sandbox.config.*: job ids."""
    from sandbox.config import descriptors
    root = root.resolve()
    for home in (root, root.joinpath(*descriptors.CONFIG_SUBDIRECTORY)):
        if config := descriptors._first_config(home):
            real = config.resolve()
            if not (real.is_relative_to(root) and real.is_file() and real.stat().st_size <= _MAX_CONFIG_BYTES):
                raise ValueError(f"{config.name} is not a plain file of the checkout")
            try:
                data = descriptors._load_mapping(real)
            except Exception:  # noqa: BLE001 -- every parser has errors of its own
                raise ValueError(f"{config.name} cannot be read") from None
            return _names(data, "sideBySide", config.name)
    return []


def _host_names() -> list[str]:
    """``ci.side_by_side`` in this host's sandbox.local.yml: ``project/workflow file/job id``."""
    from sandbox.config.local_file import read_local_config
    return _names(read_local_config() or {}, "side_by_side", "sandbox.local.yml")


def checkout_lock(runtime_dir: Path, root: Path) -> Path:
    """The lock two runs of one checkout share. Its name comes from the host's own
    folder and the checkout's path, never from a file the checkout holds."""
    digest = hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:16]
    return Path(runtime_dir) / f".ci-act-checkout-{digest}"


def is_named(root: Path, workflow_name: str, job_id: str) -> bool:
    """Whether the host or the project names this job as safe beside another run.

    ValueError when a list cannot be read. A project is the name of its checkout
    folder, without what a remote adds for one job; only there ``*`` stands for any text.
    """
    project = _WORKSPACE_SUFFIX.sub("", Path(root).resolve().name)
    for name in _host_names():
        wanted, _, job = name.partition("/")
        if (job == f"{workflow_name}/{job_id}"
                and re.fullmatch(".*".join(map(re.escape, wanted.split("*"))), project)):
            return True
    return job_id in _project_names(Path(root))


def _host_sets_network() -> bool:
    """Whether act's own settings on this host choose a network, which a lane must not replace."""
    home = Path.home()
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    return any("--network" in path.read_text(errors="replace")
               for path in (home / ".actrc", config / "act" / "actrc") if path.is_file())


def refusal(data: dict, job_id: str, *, runtime: str, cells: int = 1, limits=(), act_args=()) -> str | None:
    """Why a named job keeps the lock all the same; None when it gets a lane.

    Only what the parsed workflow and this run say. act runs the jobs it needs too, so they count.
    """
    if runtime != "none":
        return "its run has a site or instance of its own"
    if cells > 1:
        return "its run has more cells in the same checkout"
    try:
        if exceeds_shared_memory(limits):
            return "it may use more than 3 GB"
        if any(item.startswith("--network") for item in act_args) or _host_sets_network():
            return "its network is already chosen"
        if len(str(data.get("name") or "")) > _LONGEST_WORKFLOW_NAME:
            return f"the workflow's name is longer than {_LONGEST_WORKFLOW_NAME} characters"
        jobs = data["jobs"]
        if broken := [name for name, job in jobs.items() if not isinstance(job, dict)]:
            return f"job '{broken[0]}' is not a mapping"
        wanted, seen = [job_id], set()
        while wanted:
            name = wanted.pop()
            if name in seen:
                continue
            seen.add(name)
            job = jobs[name]
            for key, what in (("services", "has services"), ("container", "has a container of its own"),
                              ("uses", "is a reusable workflow")):
                if key in job:
                    return f"job '{name}' {what}"
            actions = [str(step.get("uses") or "") for step in job["steps"]]
            php = next((at for at, uses in enumerate(actions) if uses.lower().startswith("shivammathur/setup-php")),
                       len(actions))
            if any(_SETUP_ACTION.match(uses) for uses in actions[php + 1:]):
                # setup-php points the steps after it at the tool cache both lanes share.
                return f"job '{name}' has a setup action after setup-php"
            needs = job.get("needs") or []
            wanted += [needs] if isinstance(needs, str) else needs
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return "its workflow or act's settings cannot be read"
    return None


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
    """What act gets for a cell in a lane.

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


@contextmanager
def execution_slot(runtime_dir: Path, project_lock, *, parallel: bool, exclusive: bool):
    if parallel:
        with free_lane(runtime_dir) as lane:
            yield lane
        return

    with project_lock(runtime_dir / LANES[0]):
        if exclusive:
            # While the first lock is held no legacy or named run can start there.
            with project_lock(runtime_dir / LANES[1]):
                yield None
        else:
            yield None
