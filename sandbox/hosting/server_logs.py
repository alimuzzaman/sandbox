"""``host logs`` for a stack or target that only the server has on record.

A joined remote runs ``host stack up`` itself, so this controller holds no
manifest for the result. The remote's lifetime store names the target, and
Docker's own labels name its containers. Everything here is read-only.
"""

from __future__ import annotations

import re
import shlex
from typing import Callable

from sandbox.core._hosting import HostingError

# Added by Sandbox, not by the project. Read it only when it is asked for.
_SANDBOX_SERVICES = frozenset({"sandbox-login"})
_CONTAINER_ID = re.compile(r"[0-9a-f]{12,64}")
_SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
MAX_CONTAINERS = 40
MAX_OUTPUT_BYTES = 262_144
# One byte more than is shown tells a cut read from a complete one.
CAPPED = f"tail -c {MAX_OUTPUT_BYTES + 1}"
_CUT = "[older output not shown: ask for fewer --lines]\n"


def safe_output(text: str | None) -> str:
    """Log text to show: at most ``MAX_OUTPUT_BYTES`` read, and secrets redacted.

    A cut can leave a value without the name that marks it as a secret, so the
    line it falls in is dropped.
    """
    from sandbox.services.redaction import redact_text
    data = (text or "").encode("utf-8", "replace")
    if len(data) <= MAX_OUTPUT_BYTES:
        return redact_text(text or "")
    kept = data[-MAX_OUTPUT_BYTES:].partition(b"\n")[2].decode("utf-8", "replace")
    return _CUT + redact_text(kept)


def check_lines(lines: object) -> int:
    if isinstance(lines, bool) or not isinstance(lines, int) or not 1 <= lines <= 1000:
        raise HostingError("--lines must be between 1 and 1000")
    return lines


def pick_service(service: str | None, available) -> str | None:
    """``--service`` when the target has it; a refusal that lists the services otherwise."""
    if service is None or service in available:
        return service
    raise HostingError(f"no service {service!r} in this target; it has: "
                       + (", ".join(sorted(available)) or "none"))


def recorded(records: list, *, name: str | None, target: str | None,
             environment: str | None = None) -> tuple[str, str] | None:
    """The (project, environment) the server recorded for a stack name or a target."""
    from sandbox.hosting.destroy import compose_name
    for item in records:
        if not isinstance(item, dict):
            continue
        project, env = item.get("project"), item.get("environment")
        if not (isinstance(project, str) and isinstance(env, str)
                and _NAME.fullmatch(project) and _NAME.fullmatch(env)):
            continue
        wanted = (item.get("kind") == "stack" and item.get("slug") == name if name
                  else f"{project}/{env}" == target)
        if (wanted and item.get("compose_project") == compose_name(project, env)
                and environment in (None, env)):
            return project, env
    return None


def read_containers(run: Callable[[str], str], project: str, environment: str, *,
                    lines: int, service: str | None) -> str:
    """Recent log lines of the target's containers, each with its service name."""
    from sandbox.hosting.destroy import compose_name
    lines = check_lines(lines)
    listing = run(
        "docker ps -a --filter " + shlex.quote(
            f"label=com.docker.compose.project={compose_name(project, environment)}")
        + " --filter label=com.docker.compose.oneoff=False --format "
        + shlex.quote('{{.ID}} {{.Label "com.docker.compose.service"}}'))
    containers = []
    for line in (listing or "").splitlines():
        container, _, name = line.strip().partition(" ")
        if _CONTAINER_ID.fullmatch(container) and _SERVICE.fullmatch(name):
            containers.append((name, container))
    pick_service(service, {name for name, _ in containers})
    chosen = sorted((name, container) for name, container in containers
                    if (name == service if service else name not in _SANDBOX_SERVICES))
    if not chosen:
        return "[no containers found for this target]\n"
    # Both parts match the patterns above, so neither needs shell or sed quoting.
    reads = [f"docker logs --tail {lines} {container} 2>&1 | sed 's/^/{name}  | /'"
             for name, container in chosen[:MAX_CONTAINERS]]
    output = safe_output(run("{ " + "; ".join(reads) + "; } | " + CAPPED))
    if len(chosen) > MAX_CONTAINERS:
        output += (f"[{len(chosen) - MAX_CONTAINERS} more containers not read; "
                   "name one with --service]\n")
    return output
