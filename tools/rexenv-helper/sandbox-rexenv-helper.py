#!/usr/bin/env python3
"""Root helper for Sandbox's own RexEnv instance (docs/research/rexenv-runtime.md).

Installed as /usr/local/libexec/sandbox-rexenv-helper and run by the Sandbox
user through one sudoers line. Three fixed verbs:

  rex [--timeout SECONDS] -- <argv...>
      Run the instance's `rex --json <argv...>` as the instance user, inside
      the instance's network namespace. Commands that act on the whole
      instance (stop, restart, update, `--all`) are refused so a workspace
      does not stop or reconfigure the instance by mistake: every Sandbox
      workspace shares it. This is a guard against mistakes, not a security
      boundary: `run` executes any argv as the same instance user, and the
      controller user is in the instance group.

  run --unit NAME --timeout SECONDS --cwd DIR [--path DIR]... [--env K=V]... -- <argv...>
      Run argv as a transient systemd service: instance user, the instance's
      network namespace and slice, RuntimeMaxSec, output piped back. WordPress
      and PHP work always runs here, never on the host loopback, where
      127.0.0.1:13307 would be another RexEnv instance's database.

  stop-run NAME
      Stop one run unit (cancellation).

Settings come from /etc/sandbox-rexenv/helper.json, written by the installer;
the file must be root-owned and not group- or world-writable. Stdlib only.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

CONFIG = Path("/etc/sandbox-rexenv/helper.json")
UNIT_RE = re.compile(r"sandbox-rexenv-run-[a-z0-9][a-z0-9-]{0,62}")
ENV_KEY_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
# An allowed root goes into a BindPaths= property, which splits on whitespace and ':'.
BIND_PATH_RE = re.compile(r"/[A-Za-z0-9._/@+-]*")
# Host daemon state outside /run; /run itself is private (TemporaryFileSystem=/run).
# Keep in step with INACCESSIBLE in install-sandbox-rexenv.sh.
INACCESSIBLE = ("-/var/lib/tailscale",)
# Instance-wide rex commands the `rex` verb refuses. Advisory only: it stops a
# workspace from acting on the shared instance by mistake, but `run` can start
# the same rex binary as the same user, so it does not isolate anything.
REFUSED_REX = (
    ("stop",), ("restart",), ("start",), ("update",), ("mcp",), ("uninstall",),
    ("config", "set"), ("db", "versions"), ("php", "install"), ("php", "uninstall"),
    ("php", "default"), ("php", "settings"),
)
EXIT_USAGE = 64
EXIT_CONFIG = 78


class HelperError(Exception):
    def __init__(self, message: str, code: int = EXIT_USAGE) -> None:
        super().__init__(message)
        self.code = code


def load_config(path: Path = CONFIG) -> dict:
    try:
        info = path.lstat()
    except OSError as exc:
        raise HelperError(f"helper config missing: {path}", EXIT_CONFIG) from exc
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise HelperError("helper config must be a root-owned regular file "
                          "that only root can write", EXIT_CONFIG)
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise HelperError("helper config is unreadable", EXIT_CONFIG) from exc
    required = ("user", "group", "home", "rex", "netns", "slice", "resolv_conf",
                "controller_user", "allowed_roots")
    if not isinstance(value, dict) or any(key not in value for key in required):
        raise HelperError("helper config is incomplete", EXIT_CONFIG)
    roots = value["allowed_roots"]
    if not isinstance(roots, list) or not roots or not all(
            isinstance(item, str) and item.startswith("/") for item in roots):
        raise HelperError("helper config allowed_roots is invalid", EXIT_CONFIG)
    return value


def check_caller(config: dict, environ=os.environ) -> None:
    """sudoers already limits who runs this; refuse any other caller anyway."""
    if environ.get("SUDO_USER") != config["controller_user"]:
        raise HelperError("helper may only be run by the Sandbox controller user")


def _inside(path: str, roots) -> str:
    resolved = os.path.realpath(path)
    for root in roots:
        base = os.path.realpath(root)
        if resolved == base or resolved.startswith(base.rstrip("/") + "/"):
            return resolved
    raise HelperError(f"path is outside the allowed roots: {path}")


def rex_argv(config: dict, argv: list[str], timeout: int = 300) -> list[str]:
    if not argv or any(not isinstance(item, str) or "\x00" in item for item in argv):
        raise HelperError("rex needs arguments")
    # Mistake guard, not a boundary (see REFUSED_REX).
    words = tuple(item for item in argv if not item.startswith("-"))
    for refused in REFUSED_REX:
        if words[:len(refused)] == refused:
            raise HelperError(f"rex {' '.join(refused)} acts on the whole instance")
    if "--all" in argv:
        raise HelperError("rex --all acts on every site of the instance")
    home = config["home"]
    # In the namespace too: if rex itself opens 127.0.0.1:13306/13307, that
    # must be this instance's database, never another RexEnv's on the host.
    # Bounded inside sudo: the unprivileged caller cannot kill this root process.
    return [
        "/usr/bin/timeout", "-k", "5", str(timeout),
        "/usr/bin/nsenter", f"--net=/run/netns/{config['netns']}", "--",
        "/usr/sbin/runuser", "-u", config["user"], "--",
        "/usr/bin/env", "-i", f"HOME={home}", f"USER={config['user']}",
        f"LOGNAME={config['user']}", "PATH=/usr/bin:/bin",
        f"XDG_RUNTIME_DIR={config.get('runtime_dir', '/run/sandbox-rexenv')}",
        config["rex"], "--json", *argv,
    ]


def parse_run(args: list[str]) -> dict:
    parsed = {"unit": None, "timeout": None, "cwd": None, "path": [], "env": []}
    index = 0
    while index < len(args):
        flag = args[index]
        if flag == "--":
            parsed["argv"] = args[index + 1:]
            break
        if flag not in {"--unit", "--timeout", "--cwd", "--path", "--env"} or index + 1 >= len(args):
            raise HelperError(f"run: unknown or incomplete option {flag!r}")
        value = args[index + 1]
        key = flag[2:]
        if key in {"path", "env"}:
            parsed[key].append(value)
        else:
            parsed[key] = value
        index += 2
    argv = parsed.get("argv")
    if not argv or any("\x00" in item for item in argv):
        raise HelperError("run needs argv after --")
    if not parsed["unit"] or not UNIT_RE.fullmatch(parsed["unit"]):
        raise HelperError("run --unit must be sandbox-rexenv-run-<id>")
    try:
        timeout = int(parsed["timeout"])
    except (TypeError, ValueError) as exc:
        raise HelperError("run --timeout must be whole seconds") from exc
    if not 1 <= timeout <= 86400:
        raise HelperError("run --timeout must be 1..86400 seconds")
    parsed["timeout"] = timeout
    if not parsed["cwd"]:
        raise HelperError("run --cwd is required")
    for item in parsed["env"]:
        key, sep, _value = item.partition("=")
        if not sep or not ENV_KEY_RE.fullmatch(key) or key in {"PATH", "HOME", "USER"}:
            raise HelperError(f"run --env {key!r} is not allowed")
    return parsed


def bind_properties(config: dict) -> list[str]:
    """BindPaths= for each allowed root, so ProtectHome=tmpfs keeps them visible.

    A symlinked root is bound at its real path and at the path Sandbox records.
    """
    out = []
    for root in config["allowed_roots"]:
        given = root.rstrip("/") or "/"
        resolved = os.path.realpath(root)
        if not (BIND_PATH_RE.fullmatch(resolved) and BIND_PATH_RE.fullmatch(given)):
            raise HelperError(f"allowed root {root!r} cannot go into BindPaths=", EXIT_CONFIG)
        out.append(f"--property=BindPaths={resolved}")
        if resolved != given:
            out.append(f"--property=BindPaths={resolved}:{given}")
    # The network namespace does not cover Unix sockets in the filesystem: a
    # private /run hides every host daemon's, and lasts across their restarts.
    out.append("--property=TemporaryFileSystem=/run")
    out.append("--property=InaccessiblePaths=" + " ".join(INACCESSIBLE))
    return out


def literal_args(argv: list[str]) -> list[str]:
    """argv for systemd-run, whose service manager expands $VAR in arguments.

    An unset $VAR would vanish from PHP code and shell snippets, so each "$" is
    sent as "$$", which systemd turns back into one "$". The alternative,
    --expand-environment=no, needs systemd 254; Ubuntu 22.04 and Debian 12 are
    older. The program path is looked up as given, so it is never escaped.
    """
    return [argv[0], *(item.replace("$", "$$") for item in argv[1:])]


def run_argv(config: dict, parsed: dict) -> list[str]:
    roots = [config["home"], *config["allowed_roots"]]
    cwd = _inside(parsed["cwd"], roots)
    paths = [_inside(item, [config["home"], *config.get("tool_roots", [])])
             for item in parsed["path"]]
    search = ":".join([*paths, "/usr/local/bin", "/usr/bin", "/bin"])
    home = config["home"]
    argv = [
        "/usr/bin/systemd-run", "--quiet", "--pipe", "--wait", "--collect",
        "--service-type=exec", f"--unit={parsed['unit']}",
        f"--uid={config['user']}", f"--gid={config['group']}",
        f"--slice={config['slice']}",
        "--property=NetworkNamespacePath=/run/netns/" + config["netns"],
        f"--property=BindReadOnlyPaths={config['resolv_conf']}:/etc/resolv.conf",
        f"--property=RuntimeMaxSec={parsed['timeout']}",
        "--property=UMask=0002", "--property=PrivateTmp=yes",
        # Project PHP runs here: setuid binaries must not raise its privileges,
        # and it sees no home directory but the allowed roots (decision 0010).
        "--property=NoNewPrivileges=yes",
        "--property=ProtectSystem=full", "--property=ProtectHome=tmpfs",
        *bind_properties(config),
        "--property=KillMode=control-group",
        f"--working-directory={cwd}",
        f"--setenv=HOME={home}", f"--setenv=USER={config['user']}",
        f"--setenv=PATH={search}",
    ]
    argv.extend(f"--setenv={item}" for item in parsed["env"])
    argv.append("--")
    argv.extend(literal_args(parsed["argv"]))
    return argv


def stop_argv(name: str) -> list[str]:
    if not UNIT_RE.fullmatch(name or ""):
        raise HelperError("stop-run needs a sandbox-rexenv-run-<id> unit")
    return ["/usr/bin/systemctl", "stop", f"{name}.service"]


def build(argv: list[str], config: dict) -> list[str]:
    if not argv:
        raise HelperError("usage: sandbox-rexenv-helper rex|run|stop-run ...")
    verb, rest = argv[0], argv[1:]
    if verb == "rex":
        timeout = 300
        if rest[:1] == ["--timeout"]:
            if len(rest) < 2 or not rest[1].isdigit() or not 1 <= int(rest[1]) <= 3600:
                raise HelperError("rex --timeout must be 1..3600 seconds")
            timeout, rest = int(rest[1]), rest[2:]
        if rest[:1] == ["--"]:
            rest = rest[1:]
        return rex_argv(config, rest, timeout)
    if verb == "run":
        return run_argv(config, parse_run(rest))
    if verb == "stop-run":
        if len(rest) != 1:
            raise HelperError("stop-run takes one unit name")
        return stop_argv(rest[0])
    raise HelperError(f"unknown verb {verb!r}")


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if os.geteuid() != 0:
            raise HelperError("sandbox-rexenv-helper must run as root (through sudo)")
        config = load_config()
        check_caller(config)
        command = build(argv, config)
    except HelperError as exc:
        print(f"sandbox-rexenv-helper: {exc}", file=sys.stderr)
        return exc.code
    os.chdir("/")
    return subprocess.call(command, close_fds=True)


if __name__ == "__main__":
    sys.exit(main())
