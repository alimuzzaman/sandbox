"""WordPress and PHP work for a RexEnv site, always inside the instance.

Every command goes through ``RexClient.run``: a transient unit in the
instance's network namespace and slice, as the instance user, with an explicit
key, working directory and timeout (docs/research/rexenv-runtime.md section 1).
On the host, 127.0.0.1:13307 can be another RexEnv's database, so nothing here
runs PHP or wp-cli on the host. If the caller is interrupted while a unit
runs, the unit is stopped before the interruption propagates.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
import re

from .binding import RexEnvBinding
from .client import RexError, RunResult, php_paths, run_unit_name

WP_CLI = "wp"
COMPOSER = "composer"
PHPUNIT = ("phpunit",)
_DB_NAME_RE = re.compile(r"[A-Za-z0-9_]{1,64}")
_RESERVED_SCHEMAS = frozenset({"mysql", "information_schema", "performance_schema", "sys"})


class ExecutionRefused(ValueError):
    """A request was refused before any unit started; ``code`` is stable."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _argv(argv: Sequence[str], label: str) -> tuple[str, ...]:
    if isinstance(argv, (str, bytes)) or not argv:
        raise ExecutionRefused("invalid_argv", f"{label} needs a non-empty argv list")
    values = tuple(argv)
    if any(not isinstance(item, str) or not item or "\x00" in item for item in values):
        raise ExecutionRefused("invalid_argv", f"{label} argv items must be non-empty text")
    return values


def _directory(path: object, label: str) -> str:
    if not isinstance(path, (str, os.PathLike)):
        raise ExecutionRefused("invalid_path", f"{label} must be an absolute path")
    text = os.fspath(path)
    if not os.path.isabs(text) or "\x00" in text:
        raise ExecutionRefused("invalid_path", f"{label} must be an absolute path")
    return text


def _timeout(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 86400:
        raise ExecutionRefused("invalid_timeout", "timeout must be 1..86400 seconds")
    return value


def _key(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ExecutionRefused("invalid_key", "a run needs a non-empty key")
    return value


def run_bound(client, binding: RexEnvBinding, argv: Sequence[str], *, key: str, cwd: str,
              timeout: int, env: Mapping[str, str] | None = None,
              paths: Sequence[str] = ()) -> RunResult:
    """Run argv in the instance for a bound site; stop the unit on interruption."""
    binding.require_bound()
    key = _key(key)
    command = _argv(argv, "run")
    cwd = _directory(cwd, "cwd")
    timeout = _timeout(timeout)
    # The site's own RexEnv PHP first: the host's php may lack mysqli.
    paths = (*php_paths(binding.php_version), *paths)
    try:
        return client.run(key, list(command), cwd=cwd, timeout=timeout,
                          env=dict(env or {}), paths=tuple(paths))
    except RexError:
        # The client already stopped the unit when its own call failed.
        raise
    except BaseException:
        client.stop(run_unit_name(key))
        raise


def wp_cli(client, binding: RexEnvBinding, wp_dir: str, argv: Sequence[str], *, key: str,
           timeout: int = 120, env: Mapping[str, str] | None = None,
           paths: Sequence[str] = ()) -> RunResult:
    wp_dir = _directory(wp_dir, "wp_dir")
    command = (WP_CLI, f"--path={wp_dir}", *_argv(argv, "wp-cli"))
    return run_bound(client, binding, command, key=key, cwd=wp_dir, timeout=timeout,
                     env=env, paths=paths)


def eval_php(client, binding: RexEnvBinding, wp_dir: str, code: str, *, key: str,
             timeout: int = 120, paths: Sequence[str] = ()) -> RunResult:
    if not isinstance(code, str) or not code.strip() or "\x00" in code:
        raise ExecutionRefused("invalid_argv", "eval needs PHP code")
    return wp_cli(client, binding, wp_dir, ("eval", code), key=key, timeout=timeout,
                  paths=paths)


def exec_cmd(client, binding: RexEnvBinding, cwd: str, argv: Sequence[str], *, key: str,
             timeout: int = 300, env: Mapping[str, str] | None = None,
             paths: Sequence[str] = ()) -> RunResult:
    return run_bound(client, binding, argv, key=key, cwd=cwd, timeout=timeout,
                     env=env, paths=paths)


def composer(client, binding: RexEnvBinding, project_dir: str, argv: Sequence[str], *,
             key: str, timeout: int = 600, paths: Sequence[str] = ()) -> RunResult:
    command = (COMPOSER, *_argv(argv, "composer"))
    return run_bound(client, binding, command, key=key,
                     cwd=_directory(project_dir, "project_dir"), timeout=timeout,
                     paths=paths)


def _test_db_name(value: object) -> str:
    if not isinstance(value, str) or not _DB_NAME_RE.fullmatch(value) \
            or value.lower() in _RESERVED_SCHEMAS:
        raise ExecutionRefused("invalid_test_db", "test database name must be 1-64 "
                               "letters, digits or underscores, not a system schema")
    return value


def ensure_test_database(client, binding: RexEnvBinding, wp_dir: str, test_db_name: str, *,
                         key: str, timeout: int = 120,
                         paths: Sequence[str] = ()) -> None:
    """Create the WordPress test schema in the instance's own MariaDB.

    The PHPUnit installer drops every test table on each run, so the schema
    must never be the site's own database.
    """
    name = _test_db_name(test_db_name)
    current = wp_cli(client, binding, wp_dir, ("config", "get", "DB_NAME"),
                     key=f"{key}-dbname", timeout=timeout, paths=paths)
    if current.returncode != 0:
        raise RexError("rexenv_failed", "could not read the site's DB_NAME",
                       returncode=current.returncode)
    if current.stdout.strip().lower() == name.lower():
        raise ExecutionRefused("test_db_is_site_db",
                               "the test database must differ from the site database")
    created = wp_cli(client, binding, wp_dir,
                     ("db", "query", f"CREATE DATABASE IF NOT EXISTS `{name}`"),
                     key=f"{key}-testdb", timeout=timeout, paths=paths)
    if created.returncode != 0:
        raise RexError("rexenv_failed", "could not create the test database",
                       returncode=created.returncode)


def run_tests(client, binding: RexEnvBinding, project_dir: str, wp_dir: str, *,
              test_db_name: str, argv: Sequence[str] | None = None, key: str,
              timeout: int = 900, env: Mapping[str, str] | None = None,
              paths: Sequence[str] = ()) -> RunResult:
    """Ensure the test schema, then run PHPUnit in the project directory."""
    project_dir = _directory(project_dir, "project_dir")
    wp_dir = _directory(wp_dir, "wp_dir")
    key = _key(key)
    ensure_test_database(client, binding, wp_dir, test_db_name, key=key, paths=paths)
    command = _argv(argv, "phpunit") if argv is not None else PHPUNIT
    test_env = {**dict(env or {}), "WP_TESTS_DB_NAME": test_db_name, "WP_CORE_DIR": wp_dir}
    return run_bound(client, binding, command, key=key, cwd=project_dir, timeout=timeout,
                     env=test_env, paths=paths)
