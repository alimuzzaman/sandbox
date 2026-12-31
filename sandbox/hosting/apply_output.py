"""Scrub owner apply diagnostics before retention or public process output.

The exact set is already resolved by hosting. It travels only on anonymous
stdin, of the genuine owner process or of one SSH session, never argv,
environment or a staging file. This scope supplies a negative output filter and
grants no execution authority.

A server-owner apply runs each logged command through ``main``. An apply over
direct SSH does so only when its manifest binds Infisical items: ``direct_main``
in the server's own Sandbox runs the command, so the server's log and the SSH
session both get scrubbed bytes only.
"""
from __future__ import annotations

from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
import datetime
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys

from sandbox.services.redaction import StreamingRedactor, redact_text

MAX_FILTER_VALUES = 256
MAX_FILTER_VALUE_BYTES = 64 * 1024
MAX_FILTER_BYTES = 1024 * 1024
# JSON escaping grows a byte up to six times, so every accepted filter fits.
MAX_INPUT = 6 * MAX_FILTER_BYTES + 2 * 1024 * 1024
TAIL_BYTES = 128 * 1024
_ENV_KEYS = frozenset({'HOME', 'SANDBOX_HOME', 'USER', 'LOGNAME', 'PATH', 'LANG',
    'PYTHONNOUSERSITE', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS'})
# The context of a direct SSH apply, which has no owner to compare with.
_DIRECT = object()
_DIRECT_RUNTIME = '"${SANDBOX_HOME:-$HOME/sandbox}/sb-src"'
_REFUSED_EXIT = 125
_UNKNOWN_EXIT = 255  # read as a lost SSH session: the command may have completed


class OutputUnavailable(RuntimeError):
    code = 'host_apply_output_unavailable'


@dataclass(frozen=True)
class _Scope:
    context: object = field(repr=False)
    values: tuple[str, ...] | None = field(default=None, repr=False)


_CURRENT = ContextVar('hosting_owner_apply_output', default=None)


@contextmanager
def owner_apply_output_scope(entry, *, provider_bound=False):
    """Protect one apply: always for a server owner, over SSH when ``provider_bound``."""
    from sandbox.hosting.server_cli_target import is_owner_target
    owner = is_owner_target(entry)
    if not owner and not provider_bound:
        yield
        return
    token = _CURRENT.set(_Scope(entry.require_current() if owner else _DIRECT))
    try:
        yield
    finally:
        _CURRENT.reset(token)


def bind_owner_apply_output(entry, values):
    from sandbox.hosting.server_cli_target import is_owner_target
    scope = _CURRENT.get()
    if not is_owner_target(entry) and scope is None:
        return
    context = entry.require_current() if is_owner_target(entry) else _DIRECT
    if scope is None or scope.context != context or scope.values is not None:
        raise OutputUnavailable('current owner apply output scope is unavailable')
    selected = tuple(value for value in values if value)
    _validate_values(selected)
    normalized = tuple(sorted(set(selected), key=lambda value: (-len(value), value)))
    _CURRENT.set(replace(scope, values=normalized))


def redact_owner_diagnostic(text: str) -> str:
    scope = _CURRENT.get()
    if scope is None or scope.values is None:
        return text
    return redact_text(text, exact_values=scope.values)


def protects_direct(entry) -> bool:
    """Whether this apply over direct SSH must keep its output scrubbed."""
    from sandbox.hosting.server_cli_target import is_owner_target
    scope = _CURRENT.get()
    return scope is not None and scope.context is _DIRECT and not is_owner_target(entry)


def filter_accepts(values) -> bool:
    """Whether one apply can redact all of these resolved values."""
    return not (not isinstance(values, (list, tuple)) or len(values) > MAX_FILTER_VALUES
                or any(not isinstance(value, str) or not value
                       or len(value.encode()) > MAX_FILTER_VALUE_BYTES for value in values)
                or sum(len(value.encode()) for value in values) > MAX_FILTER_BYTES)


def _validate_values(values):
    if not filter_accepts(values):
        raise OutputUnavailable('resolved output filter exceeds its bounded contract')


def run_owner_logged(entry, command, log_path, phase, *, timeout, progress=None):
    from sandbox.application.server_cli import owner_environment, ServerCLIEffectUnknown
    from sandbox.hosting.server_cli_target import withhold_owner_completion
    context = entry.require_current()
    scope = _CURRENT.get()
    if scope is None or scope.context != context or scope.values is None:
        raise OutputUnavailable('resolved owner apply output filter is required before logged effects')
    if not isinstance(command, str) or not command or '\0' in command or re.fullmatch(r'[a-z][a-z0-9_]{0,63}', phase) is None:
        raise OutputUnavailable('logged owner command is invalid')
    # Command builders supply only execution metadata and private file paths.
    # Resolved values are used here only for output filtering over private input.
    # Matching them against command text confuses fixed syntax with credentials.
    bootstrap = 'import sys;sys.path.insert(0,sys.argv.pop(1));from sandbox.hosting.apply_output import main;main()'
    argv = [sys.executable, '-I', '-S', '-c', bootstrap,
            str(Path(context.owner.executable).resolve().parent), command]
    payload = json.dumps({'schema_version': 2, 'exact_values': scope.values,
                          'log_path': str(log_path), 'phase': phase,
                          'environment': owner_environment(context.owner)}, separators=(',', ':'))
    if len(payload.encode()) > MAX_INPUT:
        raise OutputUnavailable('resolved output filter exceeds its private input bound')
    # Structural JSON redaction is required on the receiver stdout receipt:
    # plain-text redaction rewrites secret-shaped assignments inside JSON
    # strings (for example `FOO_SECRET=\"...\"`), stripping the escaping
    # backslash and leaving an unescaped quote that breaks json.loads().
    result = entry.process(shlex.join(argv), timeout=timeout, input_data=payload, json_output=True)
    reason = 'unexpected_error'
    try:
        if result.returncode != 0:
            reason = 'helper_exit'
            raise ValueError()
        if result.stderr:
            reason = 'unexpected_stderr'
            raise ValueError()
        reason = 'invalid_receipt_json'
        receipt = json.loads(result.stdout)
        reason = 'invalid_receipt_schema'
        if (not isinstance(receipt, dict) or type(receipt.get('schema_version')) is not int
                or receipt['schema_version'] != 1):
            raise ValueError()
        if receipt == {'schema_version': 1, 'status': 'refused'}:
            raise OutputUnavailable('public output preparation refused before command dispatch')
        if (set(receipt) != {'schema_version', 'status', 'exit_code', 'output'}
                or receipt['status'] != 'exited' or type(receipt['exit_code']) is not int
                or not 0 <= receipt['exit_code'] <= 255 or not isinstance(receipt['output'], str)
                or len(receipt['output'].encode()) > TAIL_BYTES + 4):
            raise ValueError()
        reason = 'owner_context_changed'
        entry.require_current()
        if progress is not None:
            for line in receipt['output'].splitlines():
                entry.require_current()
                try:
                    progress(line)
                except Exception:
                    pass  # Preserve the existing observer-only progress contract.
        entry.require_current()
        return subprocess.CompletedProcess(argv, receipt['exit_code'], receipt['output'], '')
    except OutputUnavailable:
        raise
    except Exception:
        withhold_owner_completion(entry)
        raise ServerCLIEffectUnknown(
            f'public output completion is unknown ({reason}); retain the original apply fence'
        ) from None


def direct_command(entrypoint) -> str:
    """The SSH command that starts one entry point of the server's own Sandbox.

    An older Sandbox has no such entry point, so Python exits before any effect.
    A plain ``python3`` can be older than the package needs, so this looks for one
    in the same order as the ``sb`` launcher.
    """
    program = ('import sys;sys.path.insert(0,sys.argv[1]);'
               f'from sandbox.hosting.apply_output import {entrypoint};{entrypoint}()')
    return (f'r={_DIRECT_RUNTIME}; '
            'for p in python3.14 python3.13 python3.12 python3 "$r/.cli-venv/bin/python"; do '
            '"$p" -I -S -c "import sys; sys.exit(sys.version_info < (3, 12))" </dev/null >/dev/null 2>&1 '
            f'&& exec "$p" -I -S -c {shlex.quote(program)} "$r"; done; exit {_REFUSED_EXIT}')


def run_direct_logged(entry, command, log_path, phase, *, timeout, progress=None):
    """Run one logged phase over SSH; the server scrubs it before the log and the session."""
    from sandbox.core import _remote as remote
    scope = _CURRENT.get()
    if not protects_direct(entry) or scope.values is None:
        raise OutputUnavailable('resolved apply output filter is required before logged effects')
    payload = json.dumps({'schema_version': 3, 'exact_values': scope.values, 'command': command,
                          'log_path': str(log_path), 'phase': phase}, separators=(',', ':')).encode()
    if len(payload) > MAX_INPUT:
        raise OutputUnavailable('resolved output filter exceeds its private input bound')
    return remote.ssh_stream(entry, direct_command('direct_main'), timeout=timeout,
                             on_line=progress, input_data=payload)


def _require_safe_directory(info):
    """The rule of ``runtime_file_writer.py``, which writes to the same folder later."""
    shared = stat.S_IMODE(info.st_mode) & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX)
    if info.st_uid not in (0, os.geteuid()) or shared:
        raise OutputUnavailable('apply log folder is not private')


def _open_log(path, *, tighten=False):
    selected = Path(path)
    if not selected.is_absolute() or selected.resolve() != selected:
        raise OutputUnavailable('apply log path is unsafe')
    # A traversable ancestor need not be listable (for example /home 0711).
    # Linux O_PATH and POSIX O_SEARCH retain descriptor-relative traversal
    # without requesting directory read access. O_NOFOLLOW|O_DIRECTORY still
    # reject a symlink component, and the final file checks remain unchanged.
    directory_flags = (getattr(os, 'O_PATH', getattr(os, 'O_SEARCH', os.O_RDONLY))
                       | os.O_DIRECTORY | os.O_NOFOLLOW)
    parent = os.open(selected.anchor, directory_flags)
    try:
        for component in selected.parts[1:-1]:
            try:
                following = os.open(component, directory_flags, dir_fd=parent)
            except FileNotFoundError:
                if not tighten:
                    raise
                # The first apply of a target can roll back before its folder exists.
                with suppress(FileExistsError):
                    os.mkdir(component, 0o700, dir_fd=parent)
                following = os.open(component, directory_flags, dir_fd=parent)
            os.close(parent)
            parent = following
            if tighten:
                _require_safe_directory(os.fstat(parent))
        descriptor = os.open(selected.name,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            raise OutputUnavailable('apply log is not private')
        if stat.S_IMODE(info.st_mode) != 0o600:
            if not tighten:
                raise OutputUnavailable('apply log is not private')
            os.fchmod(descriptor, 0o600)
        return descriptor
    except Exception:
        os.close(descriptor)
        raise


def _write(descriptor, content):
    view = memoryview(content)
    while view:
        count = os.write(descriptor, view)
        if count <= 0:
            raise OSError('public apply log write was incomplete')
        view = view[count:]


def _run(command, phase, log_path, values, environment, *, live=None):
    """One child in the original process group; only scrubbed bytes leave it.

    ``live`` is a descriptor that gets the scrubbed bytes too, as they come.
    """
    # Over SSH an earlier Sandbox may have left the log readable for others.
    descriptor = _open_log(log_path, tighten=live is not None)
    tail = bytearray()
    child = None
    receipt = {'schema_version': 1, 'status': 'unknown'}
    def emit(content):
        _write(descriptor, content)
        if live is not None:
            _write(live, content)
        tail.extend(content)
        if len(tail) > TAIL_BYTES:
            del tail[:-TAIL_BYTES]
    def marker(event, exit_code=None):
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        suffix = '' if exit_code is None else ' exit=' + str(exit_code)
        emit(f'[Sandbox] apply phase={phase} event={event} at={stamp}{suffix}\n'.encode())
    try:
        scrubber = StreamingRedactor(values)
        marker('started')
        child = subprocess.Popen(['/bin/sh', '-c', command], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=environment, start_new_session=False)
        read = child.stdout.read if live is None else child.stdout.read1
        while True:
            chunk = read(65536)
            if not chunk:
                break
            emit(scrubber.feed(chunk))
        emit(scrubber.finish())
        code = child.wait()
        code = 128 - code if code < 0 else code
        marker('finished', code)
        os.fsync(descriptor)
        receipt = {'schema_version': 1, 'status': 'exited', 'exit_code': code,
                   'output': bytes(tail).decode('utf-8', errors='ignore')}
    except BaseException:
        # Parent/supervisor own cancellation of the original group. A missing
        # completion receipt must never permit effect replay or fence retirement.
        try:
            if child is not None and child.poll() is None:
                child.terminate()
        except Exception:
            pass
    finally:
        try:
            if child is not None and child.stdout is not None:
                child.stdout.close()
        except Exception:
            receipt = {'schema_version': 1, 'status': 'unknown'}
        try:
            os.close(descriptor)
        except OSError:
            receipt = {'schema_version': 1, 'status': 'unknown'}
    return receipt


def _receive(version, *fields):
    """The bounded private input of one receiver, with its common fields checked."""
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT:
        raise ValueError()
    payload = json.loads(raw)
    if (not isinstance(payload, dict)
            or set(payload) != {'schema_version', 'exact_values', 'phase', 'log_path', *fields}
            or type(payload['schema_version']) is not int or payload['schema_version'] != version):
        raise ValueError()
    phase, log_path = payload['phase'], payload['log_path']
    if (not isinstance(log_path, str) or not isinstance(phase, str)
            or re.fullmatch(r'[a-z][a-z0-9_]{0,63}', phase) is None):
        raise ValueError()
    _validate_values(payload['exact_values'])
    return payload


def _require_command(command):
    if not isinstance(command, str) or not command or '\0' in command:
        raise ValueError()


def main():
    """Fixed internal receiver; no CLI registration, paths or grants from wire."""
    try:
        command, = sys.argv[1:]
        _require_command(command)
        payload = _receive(2, 'environment')
        environment = payload['environment']
        if (not isinstance(environment, dict) or set(environment) != _ENV_KEYS
                or any(not isinstance(value, str) or '\0' in value or len(value) > 8192 for value in environment.values())):
            raise ValueError()
        receipt = _run(command, payload['phase'], payload['log_path'], payload['exact_values'], environment)
    except Exception:
        receipt = {'schema_version': 1, 'status': 'refused'}
    print(json.dumps(receipt, sort_keys=True))


def direct_main():
    """Receiver of one phase over direct SSH: scrubbed output, then the command's exit code.

    The command inherits the SSH session's environment, as it did without this receiver.
    """
    try:
        payload = _receive(3, 'command')
        _require_command(payload['command'])
        receipt = _run(payload['command'], payload['phase'], payload['log_path'],
                       payload['exact_values'], None, live=sys.stdout.fileno())
    except Exception:
        print('[Sandbox] protected apply output was refused; the command did not run', flush=True)
        os._exit(_REFUSED_EXIT)
    if receipt['status'] == 'exited':
        os._exit(receipt['exit_code'])
    try:
        print('[Sandbox] protected apply output failed; the command may have completed', flush=True)
    except OSError:
        pass
    os._exit(_UNKNOWN_EXIT)


def direct_ready():
    """Tell the controller that ``direct_main`` exists here and can open its log."""
    home = Path(sys.argv[1]).parent
    print('ready' if home.is_absolute() and home.resolve() == home else 'unsafe_home')
