"""Unprivileged client for Sandbox's RexEnv instance.

Every call goes through the fixed root helper
(tools/rexenv-helper/sandbox-rexenv-helper.py) with ``sudo -n``: ``rex`` for
the instance's JSON CLI and ``run`` for PHP and WP-CLI work inside the
instance's network namespace. Nothing here prompts for a password.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import re
import subprocess
from typing import Callable, Mapping, Sequence

DEFAULT_HELPER = "/usr/local/libexec/sandbox-rexenv-helper"
HELPER_CONFIG = "/etc/sandbox-rexenv/helper.json"
DEFAULT_HOME = "/var/lib/sandbox-rexenv"
DEFAULT_GROUP = "sandbox-rex"
# RexEnv's own PHP builds under the instance home, one folder per version
# (php-8.3.36/php). The host's /usr/bin/php may lack mysqli, so WP-CLI must run
# on one of these.
PHP_BIN_SUBDIR = ".local/share/rexenv/bin"
_UNIT_TOKEN = re.compile(r"[^a-z0-9-]+")
_PHP_DIR = re.compile(r"php-(\d+)\.(\d+)\.(\d+)")


class RexError(RuntimeError):
    """The helper or rex refused or failed; ``code`` is stable for callers."""

    def __init__(self, code: str, message: str, *, returncode: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.returncode = returncode


def _installed_config() -> dict | None:
    """The helper config, {} when unreadable, or None when RexEnv is not installed."""
    try:
        with open(HELPER_CONFIG, encoding="utf-8") as handle:
            config = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return config if isinstance(config, dict) else {}


def _installed_home() -> str | None:
    """The instance home from the helper config, or None when not installed."""
    config = _installed_config()
    if config is None:
        return None
    home = config.get("home")
    return home if isinstance(home, str) and os.path.isabs(home) else DEFAULT_HOME


def allowed_roots() -> tuple[str, ...] | None:
    """Host folders the run units can see, or None when RexEnv is not installed."""
    config = _installed_config()
    if config is None:
        return None
    roots = config.get("allowed_roots")
    return tuple(root for root in roots if isinstance(root, str) and os.path.isabs(root)) \
        if isinstance(roots, list) else ()


def instance_gid() -> int | None:
    """The instance user's group id, or None when RexEnv is not installed here."""
    config = _installed_config()
    if config is None:
        return None
    import grp
    group = config.get("group") if isinstance(config.get("group"), str) else DEFAULT_GROUP
    try:
        return grp.getgrnam(group).gr_gid
    except KeyError as exc:
        raise RexError("rexenv_not_installed", f"group {group} does not exist") from exc


def php_paths(version: str, *, root: str | None = None) -> tuple[str, ...]:
    """The run-unit PATH entry holding RexEnv's newest PHP ``version`` build.

    Without ``root`` it is found under the installed instance's home; on a
    machine with no RexEnv installed (developer machines, tests) there is
    nothing to add. Refuses when RexEnv is there but has no such build.
    """
    if root is None:
        home = _installed_home()
        if home is None:
            return ()
        root = os.path.join(home, PHP_BIN_SUBDIR)
    try:
        names = os.listdir(root)
    except FileNotFoundError:
        raise RexError("rexenv_php_unavailable", f"RexEnv's PHP builds are missing: {root}")
    except OSError as exc:
        raise RexError("rexenv_php_unavailable", f"cannot list {root}: "
                       f"{exc.strerror or exc}") from exc
    builds = []
    for name in names:
        match = _PHP_DIR.fullmatch(name)
        if match and f"{match[1]}.{match[2]}" == version \
                and os.path.isfile(os.path.join(root, name, "php")):
            builds.append((int(match[3]), name))
    if not builds:
        raise RexError("rexenv_php_unavailable", f"RexEnv has no PHP {version} build "
                       f"under {root}")
    return (os.path.join(root, max(builds)[1]),)


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str
    stderr: str
    unit: str


def run_unit_name(key: str) -> str:
    """A stable transient-unit name for one job or request key."""
    token = _UNIT_TOKEN.sub("-", key.lower()).strip("-")[:40] or "run"
    digest = hashlib.sha256(key.encode()).hexdigest()[:12]
    return f"sandbox-rexenv-run-{token}-{digest}"


class RexClient:
    def __init__(self, helper: str = DEFAULT_HELPER,
                 runner: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> None:
        self.helper = helper
        self.runner = runner

    def _call(self, argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess:
        command = ["sudo", "-n", self.helper, *argv]
        try:
            # Own session, so a timeout can kill sudo's whole group; the helper
            # also bounds its root work, which this process cannot kill.
            return self.runner(command, capture_output=True, text=True,
                               timeout=timeout, check=False, start_new_session=True)
        except FileNotFoundError as exc:
            raise RexError("rexenv_unavailable", "sudo is not installed") from exc
        except subprocess.TimeoutExpired as exc:
            raise RexError("rexenv_timeout", f"helper did not answer in {timeout}s") from exc

    def rex(self, *argv: str, timeout: float = 120) -> object:
        """Run ``rex --json <argv>`` in the instance and return the parsed reply.

        rex prints only the reply's ``data`` on success; on failure stdout is
        empty, stderr says ``rex: <message>`` and it exits 1 (2 when the
        RexEnv app is not running).
        """
        bound = max(1, min(3600, int(timeout)))
        result = self._call(["rex", "--timeout", str(bound), "--", *argv], bound + 15)
        if result.returncode != 0:
            raise RexError(_failure_code(result), _message(result), returncode=result.returncode)
        try:
            return json.loads(result.stdout or "null")
        except ValueError as exc:
            raise RexError("rexenv_bad_reply", "rex did not return JSON") from exc

    def run(self, key: str, argv: Sequence[str], *, cwd: str, timeout: int,
            env: Mapping[str, str] | None = None, paths: Sequence[str] = ()) -> RunResult:
        """Run argv as a transient unit in the instance's namespace and slice."""
        unit = run_unit_name(key)
        command = ["run", "--unit", unit, "--timeout", str(int(timeout)), "--cwd", cwd]
        for path in paths:
            command += ["--path", path]
        for name, value in (env or {}).items():
            command += ["--env", f"{name}={value}"]
        command += ["--", *argv]
        try:
            result = self._call(command, timeout + 30)
        except RexError:
            self.stop(unit)
            raise
        if _helper_refused(result):
            raise RexError(_failure_code(result), _message(result), returncode=result.returncode)
        return RunResult(result.returncode, result.stdout or "", result.stderr or "", unit)

    def stop(self, unit: str) -> bool:
        try:
            result = self._call(["stop-run", unit], 60)
        except RexError:
            return False
        return result.returncode == 0


def _message(result: subprocess.CompletedProcess) -> str:
    text = (result.stderr or result.stdout or "").strip().splitlines()
    return text[-1][:500] if text else f"helper exited {result.returncode}"


def _helper_refused(result: subprocess.CompletedProcess) -> bool:
    """The helper itself refused (not the command it ran)."""
    stderr = result.stderr or ""
    if result.returncode == 1 and stderr.startswith("sudo:"):
        return True
    return result.returncode in (64, 78) and stderr.startswith("sandbox-rexenv-helper:")


def _failure_code(result: subprocess.CompletedProcess) -> str:
    stderr = result.stderr or ""
    if "a password is required" in stderr or "a terminal is required" in stderr:
        return "rexenv_not_installed"
    if result.returncode == 2 and stderr.startswith("rex"):
        return "rexenv_not_running"
    if result.returncode == 78:
        return "rexenv_misconfigured"
    if result.returncode == 64:
        return "rexenv_refused"
    return "rexenv_failed"
