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
import json
import os
import re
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
# Actions known to start no container and to keep to the job's own folders and tool cache.
# They go on without act's cache server; steps that only save or restore may not.
_ACTIONS = re.compile(
    r"(?:actions/(?:checkout|setup-node|setup-python|setup-go|setup-java|cache|github-script)|"
    r"shivammathur/setup-php|pnpm/action-setup|ramsey/composer-install)@[A-Za-z0-9_.-]+")
# A command, a quoted program name or a library that reaches the host's Docker, and what
# reaches the cell's WordPress site: its port is open on the host's own address only.
_HOST = re.compile(
    r"\b(?:docker|podman|nerdctl|buildah|docker-compose)(?:\.exe)?\s+(?:[-$\"'{]|(?:compose|run|build|buildx|exec|ps|"
    r"start|stop|restart|pull|push|create|rm|rmi|kill|logs|load|save|tag|cp|info|version|inspect|images?|"
    r"login|container|network|volume|system|context|up|down|stack|swarm|service)\b)"
    r"|[\"'=/](?:docker|podman|nerdctl|docker-compose)(?:[\"'\s;)]|$)|(?:which|type|hash|command -v)\s+(?:docker|podman)"
    r"|docker\.sock|DOCKER_HOST|testcontainers|dockerode|host\.docker\.internal|\bwp-env\b"
    r"|WP_BASE_URL|SANDBOX_INSTANCE|\b(?:playwright|cypress)\s+(?:test|run|open)\b", re.I | re.M)
_COMMENT = re.compile(r"^[ \t]*(?:#(?!!)|//|/?\*).*$", re.M)
_WORD = re.compile(r"[A-Za-z0-9_./-]+")
_SCRIPT_NAME = re.compile(r"[A-Za-z0-9_.:-]+")
# `npm test` has short forms, and package managers run their hooks unasked.
_RUNS_BY_ITSELF = re.compile(r"pre|post|install$|test$|command$")
_MAX_FILES, _MAX_BYTES = 200, 1024 * 1024


def _memory(limits) -> int:
    given = dict(str(item).split("=", 1) for item in limits if "=" in str(item)).get("memory", "3g")
    return int(given[:-1]) * 1024 ** {"k": 1, "m": 2, "g": 3}[given[-1]]


def _package_scripts(folder: Path) -> list[tuple[str, Path, str]]:
    """The npm and Composer scripts of one folder as (name, folder, text)."""
    found = []
    for name in ("package.json", "composer.json"):
        if (folder / name).is_file():
            scripts = json.loads((folder / name).read_text(errors="replace")).get("scripts") or {}
            found += [(key, folder, value if isinstance(value, str) else json.dumps(value))
                      for key, value in scripts.items()]
    return found


def _reaches_host(root: Path, text: str) -> bool:
    """Whether the job's text, or a file it names, uses a container engine or the cell's site.

    Shell scripts are followed to the scripts they name, and so is each package
    script the text names or a package manager runs by itself. Too many files to
    read counts as yes. A test file that only a test runner finds is not seen.
    """
    root = root.resolve()
    seen, pending = set(), [(root, text)]
    folders = {root, *(path.parent for path in root.glob("*/package.json")),
               *(path.parent for path in root.glob("*/composer.json"))}
    waiting = [script for folder in folders for script in _package_scripts(folder)]
    pending += [(folder, body) for name, folder, body in waiting if _RUNS_BY_ITSELF.match(name)]
    while pending:
        folder, text = pending.pop()
        text = _COMMENT.sub("", text)
        if _HOST.search(text):
            return True
        for word in set(_WORD.findall(text)):
            for base in {folder, root}:
                path = (base / word).resolve()
                if path in seen or not path.is_relative_to(root):
                    continue
                if path.is_dir() and path not in folders:
                    folders.add(path)
                    more = _package_scripts(path)
                    waiting += more
                    pending += [(where, body) for name, where, body in more if _RUNS_BY_ITSELF.match(name)]
                if not path.is_file():
                    continue
                seen.add(path)
                if len(seen) > _MAX_FILES or path.stat().st_size > _MAX_BYTES:
                    return True
                content = path.read_text(errors="replace")
                if path.suffix in {".sh", ".bash"} or content.startswith("#!"):
                    pending.append((path.parent, content))
                elif _HOST.search(_COMMENT.sub("", content)):
                    return True
        named = set(_SCRIPT_NAME.findall(text))
        pending += [(where, body) for name, where, body in waiting if name in named]
        waiting = [script for script in waiting if script[0] not in named]
    return False


def shares_nothing(data: object, job_id: str, root: Path, *, limits=(), act_args=()) -> bool:
    """Whether this job, and each job it needs, can run beside another act run. Every doubt says no."""
    import yaml
    try:
        if _memory(limits) > SHARED_MEMORY or any(item.startswith("--network") for item in act_args):
            return False
        jobs, wanted, chosen = data["jobs"], [job_id], {}
        while wanted:
            name = wanted.pop()
            if name in chosen:
                continue
            job = chosen[name] = jobs[name]
            needs = job.get("needs") or []
            wanted += [needs] if isinstance(needs, str) else needs
            # act lets a job reach its services only through the host's ports.
            container = job.get("container")
            if ("uses" in job or job.get("services")
                    or isinstance(container, dict) and set(container) - {"image", "env"}):
                return False
            if not all(_ACTIONS.fullmatch(step["uses"]) for step in job.get("steps") or () if "uses" in step):
                return False
        text = yaml.safe_dump({"env": data.get("env"), "defaults": data.get("defaults"), "jobs": chosen})
        return not _reaches_host(Path(root), text)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return False


def with_own_names(data: dict, token: str) -> dict:
    """A copy whose job names, and so act's container, volume and network names, are this run's alone."""
    data = copy.deepcopy(data)
    for job_id, job in data["jobs"].items():
        job["name"] = f"{job.get('name') or job_id} {token}"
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
