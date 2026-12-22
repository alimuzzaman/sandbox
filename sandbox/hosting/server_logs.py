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
# More is read than is shown, so secrets are redacted before the output is cut.
MAX_READ_BYTES = 1_048_576
# One byte more than is used tells a cut read from a complete one.
CAPPED = f"tail -c {MAX_READ_BYTES + 1}"
_SOURCE = re.compile(rb"([A-Za-z0-9][A-Za-z0-9._-]*) *\| ")
_KEY_MARKER = re.compile(rb"(?i)-----(BEGIN|END) [A-Z0-9 ]*PRIVATE KEY[A-Z ]*-----")
_CUT = "[older output not shown: ask for fewer --lines]\n"


def _without_cut_keys(data: bytes) -> bytes:
    """Drop the rest of a private key whose BEGIN line is not in ``data``.

    The redactor knows a key by its BEGIN line, and ``--lines`` or the read
    limit can cut that line off. Everything the same service printed before
    such an END line goes, back to its last complete key.
    """
    lines = data.split(b"\n")
    since: dict[bytes, list[int]] = {}  # per service, its lines after its last complete key
    opened: set[bytes] = set()
    dropped: set[int] = set()
    for index, line in enumerate(lines):
        prefix = _SOURCE.match(line)
        source = prefix[1] if prefix else b""
        for marker in _KEY_MARKER.finditer(line):
            if marker[1].upper() == b"BEGIN":
                opened.add(source)
                continue
            if source not in opened:
                dropped.update(since.get(source, ()))
                lines[index] = (prefix[0] if prefix else b"") + b"[REDACTED]" + line[marker.end():]
            opened.discard(source)
            since[source] = []
        since.setdefault(source, []).append(index)
    return b"\n".join(line for index, line in enumerate(lines) if index not in dropped)


def safe_output(text: str | None) -> str:
    """Log text to show: secrets redacted first, then the last ``MAX_OUTPUT_BYTES``.

    A cut can leave a value without the name that marks it as a secret, so the
    line that the read limit falls in is dropped.
    """
    from sandbox.services.redaction import StreamingRedactor
    data = (text or "").encode("utf-8", "replace")
    cut = len(data) > MAX_READ_BYTES
    if cut:
        data = data[-MAX_READ_BYTES:].partition(b"\n")[2]
    data = _without_cut_keys(data)
    redactor, shown = StreamingRedactor(), b""
    for start in range(0, len(data), 65_536):
        shown += redactor.feed(data[start:start + 65_536])
    shown += redactor.finish()
    if len(shown) > MAX_OUTPUT_BYTES:
        cut, shown = True, shown[-MAX_OUTPUT_BYTES:].partition(b"\n")[2]
    return (_CUT if cut else "") + shown.decode("utf-8", "replace")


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
