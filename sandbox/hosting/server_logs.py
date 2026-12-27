"""``host logs`` for a stack or target that only the server has on record.

A joined remote runs ``host stack up`` itself, so this controller holds no
manifest for the result. The remote's lifetime store names the target, and
Docker's own labels name its containers. Everything here is read-only.
"""

from __future__ import annotations

import re
import shlex
from collections import Counter, defaultdict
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
MAX_READ_BYTES = 1_048_576 - 1  # Leave the sentinel inside the owner process output limit.
# One byte more than is used tells a cut read from a complete one.
CAPPED = f"tail -c {MAX_READ_BYTES + 1}"
_SOURCE = re.compile(rb"([A-Za-z0-9][A-Za-z0-9._-]*)[ \t]*\|[ \t]*")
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


def _source(line: bytes) -> tuple[bytes, int]:
    prefix = _SOURCE.match(line)
    return (prefix[1], prefix.end()) if prefix else (b"", 0)


def _bounded_lines(data: bytes, lines: int | None, *, by_service: bool,
                   capped: bool, incomplete: set[bytes]) -> bytes:
    """Trim the tail and discard possible orphan replies from incomplete sources."""
    if lines is None and not capped and not incomplete:
        return data
    records = data.split(b"\n")
    positions: dict[bytes, list[int]] = defaultdict(list)
    protected = set()
    for index, line in enumerate(records):
        if index == len(records) - 1 and not line:
            continue
        source, body = _source(line)
        if (capped or source in incomplete) and source not in protected and line[body:].strip():
            protected.add(source)
            continue
        positions[source if by_service else b""].append(index)
    kept = set()
    for indexes in positions.values():
        kept.update(indexes if lines is None else indexes[-lines:])
    return b"".join(line + (b"\n" if index < len(records) - 1 else b"")
                    for index, line in enumerate(records) if index in kept)


def safe_output(text: str | None, *, lines: int | None = None, by_service: bool = False) -> str:
    """Log text to show: secrets redacted first, then the last ``MAX_OUTPUT_BYTES``.

    The container readers include one extra line of context. If the tail fills
    that limit, or the byte cap cuts the beginning, the first nonblank record
    from an incomplete source could be the reply to a missing prompt.
    """
    from sandbox.services.redaction import StreamingRedactor
    data = (text or "").encode("utf-8", "replace")
    cut = len(data) > MAX_READ_BYTES
    if cut:
        data = data[-MAX_READ_BYTES:].partition(b"\n")[2]
        if not by_service:
            # A bare reply in an apply log can look like any service's
            # output. Only a nonblank bare line ends that ambiguity.
            boundary = next((m.end() for m in re.finditer(rb"[^\n]+", data)
                             if m[0].strip() and not _SOURCE.match(m[0])), len(data))
            data = data[boundary:].partition(b"\n")[2]
    incomplete = set()
    if by_service and lines is not None and not cut:
        counts = Counter(_source(line)[0] for line in data.removesuffix(b"\n").split(b"\n"))
        incomplete = {source for source, count in counts.items() if count > lines}
    data = _without_cut_keys(data)
    redactor, shown = StreamingRedactor(), b""
    for start in range(0, len(data), 65_536):
        shown += redactor.feed(data[start:start + 65_536])
    shown += redactor.finish()
    shown = _bounded_lines(shown, lines, by_service=by_service, capped=cut, incomplete=incomplete)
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
    count = Counter(name for name, _ in chosen)
    reads = []
    for name, container in chosen[:MAX_CONTAINERS]:
        # Keep each replica's prompt context and line count independent.
        source = f"{name}.{container}" if count[name] > 1 else name
        reads.append(f"docker logs --tail {lines + 1} {container} 2>&1 | sed 's/^/{source}  | /'")
    # A failing read must fail the group even when later readers and tail succeed.
    command = "{ " + " && ".join(reads) + "; } | " + CAPPED
    output = safe_output(run("bash -o pipefail -c " + shlex.quote(command) + " 2>/dev/null"),
                         lines=lines, by_service=True)
    if len(chosen) > MAX_CONTAINERS:
        output += (f"[{len(chosen) - MAX_CONTAINERS} more containers not read; "
                   "name one with --service]\n")
    return output
