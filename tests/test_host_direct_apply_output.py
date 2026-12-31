"""Protected output of an apply over direct SSH; ``ssh`` is a local shell here."""
from argparse import Namespace
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from sandbox.commands import hosting
from sandbox.core import _config as cli_config
from sandbox.core import _hosting as hosting_core
from sandbox.core import _remote as remote
from sandbox.hosting import apply_output, ports, secret_resolution
from sandbox.hosting.secret_resolution import HostingSecretRefusal
from sandbox.secrets.credentials.base import CredentialStoreError
from sandbox.secrets.credentials.manifest import create_credential_store as KEY_STORE
from tests.subprocess_support import run_test_process

REPOSITORY = Path(__file__).resolve().parents[1]
CANARY = 'opaqueSyntheticDirectCredentialCanary42'


@contextmanager
def contacted_by_git(folder):
    """What real Git would contact for an address, as ``host/path``; nothing leaves the computer.

    One program stands in for SSH and for the connection of ``git://``, and a local proxy for HTTP.
    """
    seen, requests = folder / 'transport.seen', []
    transport = folder / 'transport'
    transport.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$0.seen"\n'
                         'case "$#$2" in 2*[!0-9]*) ;; 2*) dd bs=1024 count=1 2>/dev/null | tr "\\0" "\\n" >> "$0.seen";; esac\n'
                         'exit 1\n')
    transport.chmod(0o700)

    class Proxy(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_error(404)

        def log_message(self, *_args):
            pass

    def contacted(origin):
        seen.unlink(missing_ok=True)
        requests.clear()
        run_test_process(['git', 'ls-remote', origin], capture_output=True, timeout=30, cwd=folder, env={
            'HOME': str(folder), 'PATH': os.environ['PATH'], 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0',
            'GIT_SSH': str(transport), 'GIT_SSH_VARIANT': 'ssh', 'GIT_PROXY_COMMAND': str(transport),
            'http_proxy': f'http://127.0.0.1:{proxy.server_port}'})
        if requests:
            address = urlsplit(requests[0])
            host, path = address.hostname, address.path.removesuffix('/info/refs')
        elif seen.exists():
            arguments = seen.read_text().splitlines()
            if origin.startswith('git://'):
                host, path = arguments[0], arguments[2].partition(' ')[2]
            else:
                host, path = arguments[-2].rpartition('@')[2], shlex.split(arguments[-1])[1]
        else:
            return ''
        return f"{host}/{path.removeprefix('/').removesuffix('/').removesuffix('.git')}"

    proxy = HTTPServer(('127.0.0.1', 0), Proxy)
    thread = threading.Thread(target=proxy.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
    thread.start()
    try:
        yield contacted
    finally:
        proxy.shutdown()
        thread.join()
        proxy.server_close()


class DirectSsh(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        (self.home / 'sb-src').symlink_to(REPOSITORY)
        self.log = self.root / 'apply.log'
        self.entry = {'ssh': 'deploy@fixture.invalid'}
        self.commands = []

        def local(_entry, command, **_options):
            self.commands.append(command)
            return ['/usr/bin/env', 'SANDBOX_HOME=' + str(self.home), '/bin/sh', '-c', command]

        self.enterContext(patch.object(remote, 'ssh_command_args', side_effect=local))

    def install_old_runtime(self):
        """A server whose Sandbox has the module, but not the direct receiver."""
        (self.home / 'sb-src').unlink()
        package = self.home / 'sb-src' / 'sandbox' / 'hosting'
        package.mkdir(parents=True)
        (package.parent / '__init__.py').touch()
        (package / '__init__.py').touch()
        (package / 'apply_output.py').write_text('def main():\n    print("{}")\n')

    def script(self, *lines):
        path = self.root / 'phase.py'
        path.write_text('\n'.join(('import os,sys,time', *lines)) + '\n')
        return shlex.join([sys.executable, str(path)])


class DirectApplyOutputTests(DirectSsh):
    def run_phase(self, command, *, progress=None, timeout=20, values=(CANARY,), log=True):
        with apply_output.owner_apply_output_scope(self.entry, provider_bound=True):
            apply_output.bind_owner_apply_output(self.entry, values)
            return hosting._remote_checked(
                self.entry, command, timeout=timeout, progress=progress,
                log_path=str(self.log) if log else None, log_phase='compose_recreate')

    def test_log_progress_result_and_error_are_scrubbed_and_the_exit_code_stays(self):
        for code in (0, 7):
            with self.subTest(exit_code=code):
                self.log.unlink(missing_ok=True)
                self.commands.clear()
                lines = []
                command = self.script(f'print("out", {CANARY!r}, flush=True)',
                                      f'print("err", {CANARY!r}, file=sys.stderr, flush=True)',
                                      f'sys.exit({code})')
                if code:
                    with self.assertRaises(hosting.HostRemoteCommandFailed) as failure:
                        self.run_phase(command, progress=lines.append)
                    self.assertEqual(failure.exception.exit_code, code)
                    returned = str(failure.exception)
                else:
                    returned = self.run_phase(command, progress=lines.append)
                retained = self.log.read_text()
                for text in (retained, returned, '\n'.join(lines)):
                    self.assertNotIn(CANARY, text)
                    self.assertIn('out [REDACTED]', text)
                    self.assertIn('err [REDACTED]', text)
                self.assertIn('phase=compose_recreate event=started', retained)
                self.assertTrue(retained.rstrip().endswith(f'exit={code}'))
                self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)
                self.assertEqual(len(self.commands), 1, 'the phase must not be replayed')
                self.assertNotIn(CANARY, self.commands[0])
                self.assertNotIn('tee -a', self.commands[0])

    def test_output_arrives_while_the_command_runs(self):
        seen = self.root / 'seen'
        command = self.script('print("first line", flush=True)',
                              'end = time.monotonic() + 15',
                              f'while not os.path.exists({str(seen)!r}):',
                              '    if time.monotonic() > end: sys.exit(9)',
                              '    time.sleep(0.02)')

        def progress(line):
            if 'first line' in line:
                seen.touch()

        self.run_phase(command, progress=progress)

    def test_a_value_that_arrives_in_two_pieces_is_scrubbed(self):
        half = len(CANARY) // 2
        command = self.script(f'sys.stdout.write("before {CANARY[:half]}"); sys.stdout.flush()',
                              'time.sleep(0.3)',
                              f'sys.stdout.write("{CANARY[half:]} after\\n")')
        returned = self.run_phase(command)
        for text in (returned, self.log.read_text()):
            self.assertIn('before [REDACTED] after', text)
            self.assertNotIn(CANARY[:half], text)
            self.assertNotIn(CANARY[half:], text)

    def test_progress_without_a_log_is_scrubbed_too(self):
        lines = []
        self.run_phase(self.script(f'print("pull", {CANARY!r})'), progress=lines.append, log=False)
        self.assertEqual(lines, ['pull [REDACTED]'])

    def test_an_older_server_or_an_unsafe_log_never_runs_the_command(self):
        ran = self.root / 'ran'
        command = self.script(f'open({str(ran)!r}, "w").close()')
        target = self.root / 'elsewhere'
        target.write_text('kept')
        self.log.symlink_to(target)
        with self.assertRaises(hosting.HostRemoteCommandFailed) as refusal:
            self.run_phase(command)
        self.assertEqual(refusal.exception.exit_code, 125)
        self.assertIn('the command did not run', str(refusal.exception))
        self.assertEqual(target.read_text(), 'kept')
        self.install_old_runtime()
        self.log.unlink()
        with self.assertRaises(hosting.HostRemoteCommandFailed):
            self.run_phase(command)
        self.assertFalse(ran.exists())

    def test_a_rollback_before_the_target_has_a_folder_still_runs(self):
        self.log = self.root / 'hosts' / 'example-app' / 'apply.log'
        self.assertIn('restored', self.run_phase('echo restored'))
        self.assertIn('restored', self.log.read_text())
        self.assertEqual([path.stat().st_mode & 0o777 for path in (self.log.parent, self.log)], [0o700, 0o600])

    def test_two_first_applies_can_create_the_same_folder(self):
        self.log = self.root / 'hosts' / 'apply.log'
        real = os.mkdir

        def other_apply_first(name, mode, *, dir_fd):
            real(name, mode, dir_fd=dir_fd)
            real(name, mode, dir_fd=dir_fd)

        with patch.object(apply_output.os, 'mkdir', side_effect=other_apply_first):
            os.close(apply_output._open_log(str(self.log), tighten=True))
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)

    def test_a_folder_that_others_can_write_never_holds_the_log(self):
        shared = self.root / 'shared'
        shared.mkdir()
        for mode, name in ((0o777, 'apply.log'), (0o770, 'apply.log'), (0o1777, 'apply.log'), (0o777, 'new/apply.log')):
            with self.subTest(mode=oct(mode), name=name):
                shared.chmod(mode)
                self.log = shared / name
                with self.assertRaises(hosting.HostRemoteCommandFailed) as refused:
                    self.run_phase(f'touch {shlex.quote(str(self.root / "ran"))}')
                self.assertEqual(refused.exception.exit_code, 125)
                self.assertFalse(list(shared.iterdir()) or (self.root / 'ran').exists())

    def test_an_old_readable_log_is_kept_and_made_private_and_a_shared_one_is_refused(self):
        self.log.write_text('earlier apply\n')
        self.log.chmod(0o644)
        self.run_phase('echo again')
        self.assertTrue(self.log.read_text().startswith('earlier apply\n[Sandbox] apply phase='))
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)

        ran = self.root / 'ran'
        os.link(self.log, self.root / 'second-name')
        kept = self.log.read_text()
        for unsafe in ('hard link', 'folder', 'pipe'):
            with self.subTest(log=unsafe), self.assertRaises(hosting.HostRemoteCommandFailed) as refusal:
                self.run_phase(self.script(f'open({str(ran)!r}, "w").close()'))
            self.assertEqual(refusal.exception.exit_code, 125)
            if unsafe == 'hard link':
                self.assertEqual(self.log.read_text(), kept)
                self.log.unlink()
                self.log.mkdir()
            elif unsafe == 'folder':
                self.log.rmdir()
                os.mkfifo(self.log, 0o600)
                self.enterContext(open(os.open(self.log, os.O_RDWR | os.O_NONBLOCK), 'rb'))
        self.assertFalse(ran.exists())

    def test_a_server_whose_plain_python_is_too_old_uses_a_newer_one(self):
        tools = self.root / 'tools'
        tools.mkdir()
        # A runtime without the repository's own .cli-venv, which is the last choice.
        (self.home / 'sb-src').unlink()
        (self.home / 'sb-src').mkdir()
        (self.home / 'sb-src' / 'sandbox').symlink_to(REPOSITORY / 'sandbox')
        old = tools / 'python3'
        old.write_text('#!/bin/sh\nexit 1\n')
        new = tools / 'python3.12'
        new.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
        old.chmod(0o700)
        new.chmod(0o700)
        for name in ('python3.13', 'python3.14'):
            (tools / name).symlink_to(old)
        with patch.dict(os.environ, {'PATH': f'{tools}:/usr/bin:/bin'}):
            self.assertIn('done', self.run_phase('echo done'))
            new.unlink()
            with self.assertRaises(hosting.HostRemoteCommandFailed) as refusal:
                self.run_phase('echo done')
        self.assertEqual(refusal.exception.exit_code, 125)

    def test_a_timeout_keeps_the_scrubbed_output_and_names_the_deadline(self):
        with self.assertRaises(RuntimeError) as failure:
            self.run_phase(self.script(f'print("slow", {CANARY!r}, flush=True)', 'time.sleep(20)'), timeout=3)
        self.assertIn('timed out after 3 seconds', str(failure.exception))
        # The end of the output can still be a part of a value, so it is held back.
        self.assertIn('slow', str(failure.exception))
        self.assertNotIn(CANARY[:8], str(failure.exception) + self.log.read_text())

    def test_a_lost_session_stops_the_command_without_a_known_result(self):
        done = self.root / 'done'
        payload = json.dumps({'schema_version': 3, 'exact_values': [CANARY], 'phase': 'compose_recreate',
                              'command': f'while :; do echo {CANARY}; sleep 0.05; done; touch {done}',
                              'log_path': str(self.log)}).encode()
        command = apply_output.direct_command('direct_main')
        with subprocess.Popen(remote.ssh_command_args(self.entry, command), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as receiver:
            receiver.stdin.write(payload)
            receiver.stdin.close()
            self.assertIn(b'started', receiver.stdout.readline())
            receiver.stdout.close()
            self.assertEqual(receiver.wait(timeout=20), 255)
        self.assertFalse(done.exists())
        self.assertNotIn('event=finished', self.log.read_text())
        self.assertNotIn(CANARY, self.log.read_text())

    def test_a_killed_phase_is_classified_as_before(self):
        with patch.object(hosting, '_classify_remote_kill', return_value={
                'classification': 'container_oom', 'oom_containers': [], 'kernel_source': 'unavailable',
                'kernel_oom_lines': 0, 'memory_kb': {}}) as classify, \
                self.assertRaises(hosting.HostRemoteCommandFailed) as failure:
            self.run_phase('kill -9 $$')
        self.assertEqual(failure.exception.exit_code, 137)
        classify.assert_called_once()

    def test_a_log_that_fails_during_the_command_is_not_a_known_result(self):
        with self.assertRaises(RuntimeError) as failure, \
                patch.object(remote, 'ssh_stream', return_value=remote.subprocess.CompletedProcess(
                    [], 255, '[Sandbox] protected apply output failed; the command may have completed\n', '')):
            self.run_phase('true')
        self.assertNotIsInstance(failure.exception, hosting.HostRemoteCommandFailed)

        payload = {'schema_version': 3, 'exact_values': [CANARY], 'command': 'echo done',
                   'phase': 'compose_recreate', 'log_path': str(self.log)}
        with open(os.devnull, 'w') as nowhere, \
                patch.object(apply_output, '_receive', return_value=payload), \
                patch.object(apply_output.os, 'fsync', side_effect=OSError), \
                patch.object(apply_output.os, '_exit', side_effect=SystemExit) as leave, \
                patch.object(sys, 'stdout', nowhere), \
                self.assertRaises(SystemExit):
            apply_output.direct_main()
        leave.assert_called_once_with(255)

    def test_a_logged_phase_before_the_values_are_known_is_refused(self):
        with apply_output.owner_apply_output_scope(self.entry, provider_bound=True):
            with self.assertRaises(apply_output.OutputUnavailable):
                hosting._remote_checked(self.entry, 'true', log_path=str(self.log))
        self.assertEqual(self.commands, [])

    def test_only_an_apply_with_infisical_items_changes_its_transport(self):
        secrets = {'required': {'A': 'A_SOURCE'}, 'generated': {}, 'values': {}}
        for profiles, protected in (({}, False), ({'A_SOURCE': 'database'}, True)):
            seen = []
            validated = {'project': 'example-app', 'environment': 'production',
                         'secrets': {**secrets, **({'provider_profiles': profiles} if profiles else {})}}
            with self.subTest(protected=protected), \
                    patch.object(hosting.hosting, 'require_site_baseline_runtime'), \
                    patch.object(hosting, '_acquire_host_apply_lease', return_value=None), \
                    patch.object(hosting, '_release_host_apply_lease'), \
                    patch.object(hosting, '_apply_host_unleased', side_effect=lambda *_a, **_k: seen.append(
                        apply_output.protects_direct(self.entry))):
                hosting._apply_host(validated, self.entry, 'box', {})
            self.assertEqual(seen, [protected])
            self.assertFalse(apply_output.protects_direct(self.entry))

    def test_an_apply_without_items_still_logs_through_tee(self):
        with apply_output.owner_apply_output_scope(self.entry, provider_bound=False):
            returned = hosting._remote_checked(self.entry, 'echo plain', timeout=20,
                                               log_path=str(self.log), log_phase='compose_recreate')
        self.assertIn('plain', returned)
        self.assertIn('plain', self.log.read_text())
        self.assertIn('tee -a', self.commands[0])
        self.assertNotIn('direct_main', self.commands[0])


    def test_a_busy_publish_lock_is_still_named(self):
        for code, error in ((ports.LOCK_BUSY_EXIT, hosting.HostComposePublishBusy),
                            (9, hosting.HostRemoteCommandFailed)):
            with self.subTest(code=code), \
                    apply_output.owner_apply_output_scope(self.entry, provider_bound=True):
                apply_output.bind_owner_apply_output(self.entry, (CANARY,))
                with self.assertRaises(hosting.HostRemoteCommandFailed) as failed:
                    hosting._run_locked_compose_up(self.entry, f'exit {code}', timeout=20,
                                                   log_path=str(self.log), log_phase='compose_recreate')
                self.assertIs(type(failed.exception), error)

    def test_progress_hides_a_value_that_contains_another(self):
        self.assertEqual(hosting._without_values('a synthetic-long b', ('synthetic', '', 'synthetic-long')),
                         'a [REDACTED] b')

    def test_a_whole_compose_run_keeps_the_values_out_of_the_log_and_the_commands(self):
        tools = self.root / 'bin'
        tools.mkdir()
        docker = tools / 'docker'
        docker.write_text('\n'.join((
            f'#!{sys.executable}', 'import sys', 'args = sys.argv[1:]',
            'if "up" in args:',
            '    for line in open(args[args.index("--env-file") + 1]):',
            '        print("fixture input <" + line.rstrip().split("=", 1)[1] + ">")')) + '\n')
        docker.chmod(0o700)
        validated = {
            'project': 'fixture', 'environment': 'production', 'deploy': {},
            'secrets': {'values': {}, 'generated': {},
                        'required': {'APP_PASSWORD': 'PASSWORD_SRC', 'APP_TOKEN': 'TOKEN_SRC'}},
            'compose': {'files': ['compose.yml'], 'service': 'web', 'container_port': 8080, 'build': False},
        }
        resolved = {'PASSWORD_SRC': '1', 'TOKEN_SRC': CANARY}
        runtime = {'compose_project': hosting_core.compose_project_name(validated), 'loopback_port': 18000,
                   'port_engine_id': 'fixture', 'port_identity': {}, 'compose_override': 'services: {}\n',
                   'environment': hosting_core.render_env_file(validated, resolved)}

        def run(progress=None):
            with apply_output.owner_apply_output_scope(self.entry, provider_bound=True):
                apply_output.bind_owner_apply_output(self.entry, resolved.values())
                hosting._run_compose(self.entry, validated, str(self.root), str(self.root / 'runtime'), runtime,
                                     progress=progress, apply_log=str(self.log))

        progress = []
        with patch.dict(os.environ, {'PATH': f'{tools}:{os.environ["PATH"]}'}), \
                patch.object(hosting, '_record_built_images'), \
                patch.object(hosting, '_preflight_no_build_images'), \
                patch.object(hosting, '_locked_host_compose_up', side_effect=lambda command, **_kwargs: command):
            run(progress.append)
            logged = self.log.read_text()
            self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)
            for text in (logged, '\n'.join(progress), '\n'.join(self.commands)):
                self.assertNotIn(CANARY, text)
            for phase in ('compose_recreate', 'runtime_start'):
                part = logged.split(f'phase={phase} event=started')[1].split('event=finished')[0]
                self.assertEqual(part.count('fixture input <[REDACTED]>'), 2)
            self.assertIn(CANARY, (self.root / 'runtime' / 'environment.env').read_text())
            # A log path that became a link is refused, and its target is left alone.
            target = self.root / 'other-file'
            target.write_text('kept')
            target.chmod(0o644)
            self.log.unlink()
            self.log.symlink_to(target)
            with self.assertRaises(hosting.HostRemoteCommandFailed) as refused:
                run()
        self.assertEqual(refused.exception.exit_code, 125)
        self.assertEqual((target.read_text(), target.stat().st_mode & 0o777), ('kept', 0o644))


class StreamInputTests(DirectSsh):
    def test_a_large_input_and_early_output_do_not_block_each_other(self):
        size = 3 * 1024 * 1024
        lines = []
        result = remote.ssh_stream(
            self.entry, self.script('print("x" * 300000, flush=True)',
                                    'print(len(sys.stdin.buffer.read()))'),
            timeout=20, on_line=lines.append, input_data=b'v' * size)
        self.assertEqual((result.returncode, lines[-1]), (0, str(size)))

    def test_a_command_that_ends_without_reading_keeps_its_exit_code(self):
        result = remote.ssh_stream(self.entry, 'exit 3', timeout=20, input_data=b'v' * 3_000_000)
        self.assertEqual(result.returncode, 3)

    def test_a_command_that_closes_its_output_first_gets_the_end_of_its_input(self):
        result = remote.ssh_stream(
            self.entry, self.script('os.close(1); os.close(2)', 'sys.stdin.buffer.read(); os._exit(4)'),
            timeout=20, input_data=b'v' * 3_000_000)
        self.assertEqual(result.returncode, 4)

    def test_no_process_is_left_after_an_unexpected_error(self):
        started = []
        real = subprocess.Popen

        def start(*args, **kwargs):
            started.append(real(*args, **kwargs))
            return started[-1]

        for owner, name in ((remote.os, 'set_blocking'), (remote.selectors, 'DefaultSelector')):
            with self.subTest(fails=name), patch.object(remote.subprocess, 'Popen', side_effect=start), \
                    patch.object(owner, name, side_effect=OSError), self.assertRaises(OSError):
                remote.ssh_stream(self.entry, 'exec sleep 20', timeout=20, input_data=b'v')
            self.assertIsNotNone(started[-1].returncode)
            self.assertTrue(started[-1].stdout.closed)
        self.assertEqual(len(started), 2)

    def test_the_deadline_holds_while_the_input_is_not_read(self):
        with self.assertRaises(remote.subprocess.TimeoutExpired):
            remote.ssh_stream(self.entry, 'exec sleep 20', timeout=1, input_data=b'v' * 3_000_000)


class ProtectedApplyGateTests(DirectSsh):
    def validated(self, scope=None):
        return {'project': 'example-app', 'environment': 'production', 'manifest_root': str(self.root),
                'secrets': {'values': {}, 'generated': {}, 'required': {'APP_PASSWORD': 'SOURCE'},
                            'provider_profiles': {'SOURCE': 'database'},
                            **({'provider_scope': scope} if scope else {})}}

    def refusal(self, *args, **kwargs):
        with self.assertRaises(HostingSecretRefusal) as failure:
            secret_resolution.require_protected_apply(*args, **kwargs)
        return failure.exception

    def test_direct_ssh_needs_the_owner_scope_and_a_server_that_can_scrub(self):
        self.assertEqual(self.refusal(self.validated(), self.entry).code, 'hosting_secret_profile_denied')
        self.assertEqual(self.commands, [], 'the scope is checked before the server is asked')
        secret_resolution.require_protected_apply(self.validated('owner'), self.entry, local_images=True)
        self.install_old_runtime()
        refused = self.refusal(self.validated('owner'), self.entry)
        self.assertEqual(refused.code, 'hosting_secret_output_unavailable')
        self.assertIn('update it', refused.detail)

    def test_apply_asks_for_the_scope_before_it_reads_an_item_or_changes_the_server(self):
        self.enterContext(patch.object(hosting, 'host_target', return_value=self.entry))
        validated = {**self.validated(), 'project_root': str(self.root), 'compose': {}, 'deploy': {}}
        args = dict(action='apply', project_dir=str(self.root), environment='production', remote='box',
                    confirm=True, generate_secrets=True, json=True)
        for scope, images, code in ((None, None, 'hosting_secret_profile_denied'),
                                    (None, 'sha256:' + 'a' * 64, 'hosting_secret_profile_denied'),
                                    ('owner', 'sha256:' + 'a' * 64, 'hosting_secret_unavailable'),
                                    ('owner', None, 'hosting_secret_unavailable')):
            validated['secrets'] = self.validated(scope)['secrets']
            output = io.StringIO()
            with self.subTest(scope=scope, images=bool(images)), \
                    patch.object(hosting_core, 'validate_manifest', return_value=validated), \
                    patch('sandbox.hosting.secret_resolution.resolve_provider_values',
                          side_effect=HostingSecretRefusal('hosting_secret_unavailable', 'synthetic')) as read, \
                    patch.object(hosting, '_submit_existing_owner_apply') as submit, \
                    patch.object(hosting, '_generate_missing_secrets') as generate, \
                    redirect_stdout(output), redirect_stderr(output), self.assertRaises(SystemExit):
                hosting.cmd_host({}, Namespace(local_images=images, **args))
            self.assertEqual(json.loads(output.getvalue())['code'], code)
            self.assertEqual(read.called, scope == 'owner')
            submit.assert_not_called()
            generate.assert_not_called()

    def test_owner_items_stay_out_of_the_paths_that_cannot_hide_them(self):
        def parsed(**extra):
            environment = {'secrets': {'provider_scope': 'owner', 'required': {
                'APP_PASSWORD': {'source': 'SOURCE', 'provider_profile': 'database'}}}, **extra}
            return hosting_core._secrets(environment)

        self.assertEqual(parsed()['provider_scope'], 'owner')
        validated = {**self.validated('owner'), 'project_root': str(self.root)}
        output = io.StringIO()
        with patch.object(hosting_core, 'validate_manifest', return_value=validated), \
                patch.object(hosting, '_cmd_host_image_provision') as provision, \
                redirect_stdout(output), redirect_stderr(output), self.assertRaises(SystemExit):
            hosting.cmd_host({}, Namespace(action='image', image_action='provision', remote='box',
                                           project_dir=str(self.root), environment='production', json=True))
        self.assertIn('hosting_secret_profile_denied', output.getvalue())
        provision.assert_not_called()

    def test_an_unknown_remote_is_refused_before_the_server_is_asked(self):
        output = io.StringIO()
        with patch.object(hosting, 'host_target', return_value=None), \
                patch.object(hosting_core, 'validate_manifest', return_value=self.validated('owner')), \
                patch.object(hosting, '_assert_login_service_applicable'), \
                patch('sandbox.hosting.secret_resolution.resolve_provider_values') as read, \
                redirect_stdout(output), redirect_stderr(output), self.assertRaises(SystemExit):
            hosting.cmd_host({}, Namespace(action='apply', remote='typo', project_dir=str(self.root), json=False,
                                           environment='production', confirm=True, local_images=None))
        self.assertIn("no remote named 'typo'", output.getvalue())
        read.assert_not_called()
        self.assertEqual(self.commands, [])

    def test_local_images_with_owner_items_pass_the_gate_and_apply_with_protected_output(self):
        digest, seen = 'sha256:' + 'a' * 64, {}
        validated = {**self.validated('owner'), 'project_root': str(self.root)}
        secret_resolution.require_protected_apply(validated, self.entry, local_images=True)

        def effects(*_args, **options):
            seen.update(options, protected=apply_output.protects_direct(self.entry))
            apply_output.bind_owner_apply_output(self.entry, options['provider_values'].values())
            seen['shown'] = hosting._remote_checked(self.entry, f'echo {CANARY}', timeout=20,
                                                    log_path=str(self.log), log_phase='compose_recreate')

        with patch.object(hosting.hosting, 'require_site_baseline_runtime'), \
                patch.object(hosting, '_acquire_host_apply_lease', return_value=None), \
                patch.object(hosting, '_release_host_apply_lease'), \
                patch.object(hosting, '_apply_host_unleased', side_effect=effects):
            hosting._apply_host(validated, self.entry, 'box', {}, local_images_digest=digest,
                                provider_values={'SOURCE': CANARY})
        self.assertTrue(seen['protected'])
        self.assertEqual(seen['local_images_digest'], digest)
        for text in (seen['shown'], self.log.read_text()):
            self.assertIn('[REDACTED]', text)
            self.assertNotIn(CANARY, text)

    def test_a_server_owner_logs_through_its_own_runner_with_either_scope(self):
        class Owner:
            def require_current(self):
                return 'context'

        done = subprocess.CompletedProcess([], 0, stdout='done', stderr='')
        with patch('sandbox.hosting.server_cli_target.is_owner_target', return_value=True), \
                patch.object(hosting, 'is_owner_target', return_value=True), \
                patch.object(apply_output, 'run_owner_logged', return_value=done) as owned, \
                patch.object(apply_output, 'run_direct_logged') as direct, \
                apply_output.owner_apply_output_scope(Owner(), provider_bound=True):
            self.assertFalse(apply_output.protects_direct(Owner()))
            hosting._remote_checked(Owner(), 'true', log_path=str(self.log), log_phase='compose_recreate')
        owned.assert_called_once()
        direct.assert_not_called()

    def test_a_server_that_does_not_answer_is_refused(self):
        for error in (OSError('synthetic'), subprocess.TimeoutExpired('ssh', 30), RuntimeError('synthetic'),
                      ValueError('synthetic')):
            with self.subTest(error=type(error).__name__), patch.object(remote, 'ssh_run', side_effect=error):
                refused = self.refusal(self.validated('owner'), self.entry)
                self.assertEqual(refused.code, 'hosting_secret_output_unavailable')
                self.assertNotIn('synthetic', refused.detail)

    def test_a_home_behind_a_symbolic_link_is_refused_before_any_effect(self):
        link = self.root / 'link'
        link.symlink_to(self.home)
        self.home = link
        self.assertIn('symbolic link', self.refusal(self.validated('owner'), self.entry).detail)

    def test_a_server_owner_needs_the_owner_scope_only_for_local_images(self):
        with patch('sandbox.hosting.server_cli_target.is_owner_target', return_value=True):
            secret_resolution.require_protected_apply(self.validated(), object())
            secret_resolution.require_protected_apply(self.validated('owner'), object(), local_images=True)
            self.assertEqual(self.refusal(self.validated(), object(), local_images=True).code,
                             'hosting_secret_profile_denied')
        self.assertEqual(self.commands, [])

    def test_the_manifest_states_the_scope_and_a_change_of_it_changes_the_intent(self):
        binding = {'source': 'SOURCE', 'provider_profile': 'database'}

        def parsed(**extra):
            return hosting_core._secrets({'secrets': {'required': {'APP_PASSWORD': binding}, **extra}})

        self.assertNotIn('provider_scope', parsed())
        self.assertEqual(parsed(provider_scope='project'), parsed())
        self.assertEqual(parsed(provider_scope='owner')['provider_scope'], 'owner')
        self.assertNotEqual(hosting._nonsecret_host_intent({'secrets': parsed()}),
                            hosting._nonsecret_host_intent({'secrets': parsed(provider_scope='owner')}))
        for secrets in ({'required': {'APP_PASSWORD': binding}, 'provider_scope': 'anyone'},
                        {'required': {'APP_PASSWORD': binding}, 'provider_scope': None},
                        {'required': {'APP_PASSWORD': 'SOURCE'}, 'provider_scope': 'owner'}):
            with self.subTest(secrets=secrets), self.assertRaises(hosting_core.HostingRefusal) as refusal:
                hosting_core._secrets({'secrets': secrets})
            self.assertEqual(refusal.exception.code, 'hosting_secret_profile_invalid')


class OwnerItemsTests(unittest.TestCase):
    """Real configs, checkouts and origins; only the login store and Infisical are replaced."""
    ORIGIN = 'git@git.example.test:Team/App.git'
    REPOSITORY = 'git.example.test/team/app'
    MANIFEST = """\
version: 1
project: example-app
environments:
  production:
    compose: {files: [compose.yml], service: web, container_port: 80, build: false}
    healthcheck: {path: /, statuses: [200]}
    host: {primary: app.example.test}
    deploy: {allowed_branches: [main], require_clean: true}
    cloudflare: {proxied: true, tls: origin-ca, ssl_mode: strict}
    secrets:
      provider_scope: owner
      required:
        APP_PASSWORD: {source: SOURCE, provider_profile: database}
"""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.checkout = self.make_checkout('checkout', self.ORIGIN)
        self.enterContext(patch('sandbox.core._paths.BASE', self.home))
        self.enterContext(patch('sandbox.core._paths.RUNTIME_DIR', self.home / 'runtime'))
        self.enterContext(patch.dict(os.environ, {'SANDBOX_PROJECT_ROOTS': str(self.checkout)}))
        self.store = self.enterContext(patch('sandbox.secrets.credentials.manifest.create_credential_store'))
        self.store.return_value.get.return_value = object()
        self.read = self.enterContext(patch('sandbox.secrets.service.SecretService._provider_read',
                                            return_value=CANARY))

    def git(self, folder, *arguments):
        run_test_process(['git', '-C', str(folder), *arguments], check=True, capture_output=True, timeout=30,
                         env={'HOME': str(self.root), 'PATH': os.environ['PATH'], 'GIT_CONFIG_NOSYSTEM': '1'})

    def make_checkout(self, name, origin):
        folder = self.root / name
        folder.mkdir()
        self.git(folder, 'init', '--quiet')
        (folder / 'sandbox.hosting.yml').write_text(self.MANIFEST)
        (folder / 'compose.yml').write_text('services: {web: {image: "nginx:alpine"}}\n')
        self.git(folder, 'add', 'sandbox.hosting.yml', 'compose.yml')
        if origin:
            self.git(folder, 'remote', 'add', 'origin', origin)
        return folder

    def configure(self, folder, *, name='sandbox.config.json', **profile):
        item = {'type': 'infisical', 'endpoint': 'https://vault.example.test', 'projectId': 'test',
                'environment': 'prod', 'path': '/app', 'key': 'DATABASE_PASSWORD', 'clientId': 'synthetic-client'}
        use = {'consumer': 'hosting', 'project': 'example-app', 'environment': 'production',
               'destination': 'APP_PASSWORD', 'source': 'item', 'key': 'DATABASE_PASSWORD',
               'repository': self.REPOSITORY, **profile}
        use = {key: value for key, value in use.items() if value is not None}
        (folder / name).write_text(json.dumps(
            {'secrets': {'sources': {'item': item}, 'useProfiles': {'database': use}}}))

    def resolve(self, scope='owner', folder=None, **changes):
        return secret_resolution.resolve_provider_values({
            'project': 'example-app', 'environment': 'production',
            'manifest_root': str(folder or self.checkout),
            'secrets': {'values': {}, 'generated': {}, 'required': {'APP_PASSWORD': 'SOURCE'},
                        'provider_profiles': {'SOURCE': 'database'},
                        **({'provider_scope': scope} if scope == 'owner' else {})}, **changes})

    def assert_denied(self, *args, **kwargs):
        with self.assertRaises(HostingSecretRefusal) as refusal:
            self.resolve(*args, **kwargs)
        self.assertEqual(refusal.exception.code, 'hosting_secret_profile_denied')
        self.read.assert_not_called()
        return refusal.exception.detail

    def test_each_scope_reads_only_its_own_config(self):
        self.configure(self.checkout, repository=None)
        self.assertEqual(self.resolve('project'), {'SOURCE': CANARY})
        self.read.reset_mock()
        self.assertIn('Sandbox home', self.assert_denied('owner'))
        # A parent folder's config is not the home's, although a project would find it.
        self.configure(self.root)
        self.assert_denied('owner')
        (self.checkout / 'sandbox.config.json').unlink()
        self.configure(self.home)
        self.assertEqual(self.resolve('owner'), {'SOURCE': CANARY})
        self.read.reset_mock()
        self.assert_denied('project')

    def test_the_home_needs_no_allowed_root_and_keeps_its_override_layer(self):
        (self.home / 'sandbox.config.json').write_text('{}')
        self.configure(self.home, name='sandbox.config.override.json')
        self.assertFalse(self.home.is_relative_to(Path.home()))
        self.assertEqual(self.resolve(), {'SOURCE': CANARY})
        (self.home / 'sandbox.config.json').write_text(f'{{"secrets": {CANARY}')
        self.read.reset_mock()
        self.assertNotIn(CANARY, self.assert_denied())

    def test_the_login_saved_for_the_home_is_the_one_an_apply_looks_up(self):
        from sandbox.secrets.context import build_secret_service
        from sandbox.secrets.service import load_secret_project_descriptor

        self.configure(self.home)
        with patch.dict(os.environ, {'SANDBOX_PROJECT_ROOTS': str(self.home)}):
            saved = build_secret_service(
                project_root=self.home, config=load_secret_project_descriptor(self.home),
                personal_path=self.root / 'unused', runtime_root=self.home / 'runtime')
        used = secret_resolution._service({'manifest_root': str(self.checkout),
                                           'secrets': {'provider_scope': 'owner'}})
        self.assertEqual(saved.registry.policy('item'), used.registry.policy('item'))

    def test_another_repository_cannot_claim_the_project(self):
        self.configure(self.home)
        for name, origin in (('other', 'https://git.example.test/team/other.git'),
                             ('mirror', str(self.checkout)), ('none', None),
                             ('host', 'https://git.example.test.evil.example/team/app')):
            with self.subTest(origin=name):
                self.assertIn('Git origin', self.assert_denied(folder=self.make_checkout(name, origin)))
        # A tracked file that the local Git config includes is still the branch's own word.
        included = self.make_checkout('included', None)
        (included / 'gitconfig').write_text(f'[remote "origin"]\n\turl = {self.ORIGIN}\n')
        self.git(included, 'config', 'include.path', '../gitconfig')
        self.assert_denied(folder=included)
        with patch.dict(os.environ, {'GIT_DIR': str(self.checkout / '.git')}):
            self.assert_denied(folder=included)
        for changes in ({'project': 'other-app'}, {'environment': 'development'}):
            self.assert_denied(**changes)

    def test_every_form_of_the_same_origin_is_accepted_and_no_credential_is_shown(self):
        self.configure(self.home)
        for index, origin in enumerate((
                'https://git.example.test/team/app', 'https://user:synthetic@git.example.test/Team/App.git',
                'ssh://git@git.example.test:2222/team/app.git')):
            with self.subTest(origin=index):
                self.assertEqual(self.resolve(folder=self.make_checkout(f'c{index}', origin)), {'SOURCE': CANARY})
        self.read.reset_mock()
        other = self.make_checkout('secret', 'https://user:synthetic@git.example.test/team/other.git')
        shown = self.assert_denied(folder=other)
        self.assertIn('git.example.test/team/other', shown)
        self.assertNotIn('synthetic', shown)

    def test_a_linked_worktree_has_the_origin_of_its_repository(self):
        self.configure(self.home)
        other = self.make_checkout('other', 'https://git.example.test/team/other.git')
        for source, accepted in ((self.checkout, True), (other, False)):
            linked = self.root / f'{source.name}-linked'
            self.git(source, '-c', 'user.name=t', '-c', 'user.email=t@example.test', 'commit', '--quiet', '-m', 'one')
            self.git(source, 'worktree', 'add', '--quiet', str(linked))
            with self.subTest(source=source.name):
                self.read.reset_mock()
                if accepted:
                    self.assertEqual(self.resolve(folder=linked), {'SOURCE': CANARY})
                else:
                    self.assert_denied(folder=linked)

    def test_an_origin_must_name_one_server_repository(self):
        self.configure(self.home)
        for name, origins, accepted in (
                ('same', ('https://git.example.test/team/app', self.ORIGIN), True),
                ('capital', ('https://git.example.test/Team/App.GIT',), True),
                ('fetch', ('https://git.example.test/team/other', self.ORIGIN), False),
                ('push', (self.ORIGIN, 'https://git.example.test/team/other'), False),
                ('folder-and-server', (str(self.checkout), self.ORIGIN), False),
                ('file', ('file://git.example.test/team/app.git',), False),
                ('helper', ('ext::sh -c git.example.test:team/app',), False),
                ('bytes', (b'https://git.example.test/team/app\xff',), False),
                # Git contacts other.example for each of these.
                ('path', ('https://user@other.example/x/@git.example.test/team/app.git',), False),
                ('ssh-path', ('ssh://git@other.example/u/@git.example.test/team/app',), False),
                ('fragment', ('https://other.example#@git.example.test/team/app',), False),
                ('query', ('https://other.example?@git.example.test/team/app',), False),
                ('backslash', ('https://other.example\\@git.example.test/team/app',), False),
                ('scp-path', ('git@other.example:x@git.example.test:team/app',), False),
                ('space', (' https://git.example.test/team/app',), False),
                ('space-after', ('git@git.example.test:team/app ',), False),
                ('no-path', ('https://git.example.test/',), False)):
            folder = self.make_checkout(name, origins[0])
            for origin in origins[1:]:
                self.git(folder, 'config', '--add', 'remote.origin.url', origin)
            with self.subTest(origins=name):
                self.read.reset_mock()
                if accepted:
                    self.assertEqual(self.resolve(folder=folder), {'SOURCE': CANARY})
                else:
                    self.assert_denied(folder=folder)

    def test_an_origin_with_a_letter_that_lowercases_to_ascii_is_refused(self):
        origin = secret_resolution._origin_repository
        self.assertEqual(origin('https://git.example.test/team/WORK'), 'git.example.test/team/work')
        self.assertEqual(origin('https://git.example.test/team/wor\u212a'), '')  # KELVIN SIGN

    def test_git_contacts_the_repository_that_the_origin_names(self):
        cases = {
            'git.example.test/team/app': (
                'git@git.example.test:team/app.git', 'git.example.test:team/app/', 'git@git.example.test:/team/app',
                'ssh://git@git.example.test/team/app', 'ssh://git.example.test:22/team/app.git/',
                'git+ssh://git@git.example.test/team/app', 'ssh+git://git@git.example.test/team/app',
                'git://git.example.test/team/app', 'git://git.example.test:80/team/app.git',
                'http://git.example.test/team/app.git', 'http://git.example.test:80/team/app',
                "http://us%40er:to;k!$&'()*+,=en~@git.example.test/team/app"),
            'git.example.test/~team/app': (
                'git@git.example.test:~team/app', 'ssh://git@git.example.test/~team/app'),
            '': ('ssh://[other.example]@git.example.test/team/app', '[other.example]@git.example.test:team/app',
                 'git://[other.example]@git.example.test/team/app', 'git://user@git.example.test/team/app',
                 'ssh://git@[other.example]@git.example.test/team/app', 'http://a@other.example@git.example.test/team/app',
                 'http://[other.example]@git.example.test/team/app', 'http://other.example#@git.example.test/team/app',
                 'ssh://-oHostName=other.example@git.example.test/team/app', 'ssh://-git.example.test/team/app',
                 'ssh://.git@git.example.test/team/app', 'ssh://@git.example.test/team/app',
                 'ssh://git:x@git.example.test/team/app', 'other.example:x@git.example.test:team/app',
                 'http://.git.example.test/team/app', 'git@git.example.test:team/app ',
                 'ssh://git@git.example.test//~team/app', 'http://git.example.test//team/app',
                 'http://git.example.test/team/app//', 'http://git.example.test/team//app',
                 'http://git.example.test/team/app/../../other/app', 'http://git.example.test/team/./app',
                 'git@git.example.test:x~team/app', 'git@git.example.test:-team/app', 'http://git.example.test/team/app/.git'),
        }
        with contacted_by_git(self.root) as contacted:
            for expected, origins in cases.items():
                for origin in origins:
                    with self.subTest(origin=origin):
                        self.assertEqual(secret_resolution._origin_repository(origin), expected)
                        if expected:
                            self.assertEqual(contacted(origin), expected)
            # The check above would mean little if this could not see another server.
            self.assertEqual(contacted('ssh://[other.example]@git.example.test/team/app'), 'other.example/team/app')

    def test_a_manifest_that_git_does_not_track_has_no_origin(self):
        self.configure(self.home)
        (self.checkout / '.gitignore').write_text('tmp/\n')
        ignored = self.checkout / 'tmp' / 'other'
        ignored.mkdir(parents=True)
        (ignored / 'sandbox.hosting.yml').write_text(self.MANIFEST)
        self.assertIn('does not track', self.assert_denied(folder=ignored))
        tracked = self.checkout / 'deploy'
        tracked.mkdir()
        (tracked / 'sandbox.hosting.yml').write_text(self.MANIFEST)
        self.assert_denied(folder=tracked)
        self.git(self.checkout, 'add', 'deploy')
        self.assertEqual(self.resolve(folder=tracked), {'SOURCE': CANARY})

    def test_the_caller_names_the_environment_for_every_command_that_reads_owner_items(self):
        self.configure(self.home)
        self.git(self.checkout, '-c', 'user.name=t', '-c', 'user.email=t@example.test',
                 'commit', '--quiet', '-m', 'one')
        named = hosting_core.validate_manifest(self.checkout, 'production')
        self.assertNotIn('environment_unnamed', named)
        self.assertEqual(secret_resolution.resolve_provider_values(named), {'SOURCE': CANARY})
        self.read.reset_mock()
        # Checking the declaration reads nothing, so it still works without a name.
        unnamed = hosting_core.validate_manifest(self.checkout)
        self.assertEqual({**named, 'environment_unnamed': True}, unnamed)
        with self.assertRaises(HostingSecretRefusal):
            secret_resolution.require_protected_apply(unnamed, {'ssh': 'deploy@fixture.invalid'})
        common = dict(project_dir=str(self.checkout), environment=None, remote='box', json=True)
        for action, options in (('secrets', {}), ('plan', {}), ('apply', {'confirm': True}),
                                ('image', {'image_action': 'build-local', 'revision': None, 'timeout': 60})):
            output = io.StringIO()
            with self.subTest(action=action), patch.object(hosting, 'host_target', return_value={'ssh': 'x'}), \
                    patch.object(remote, 'ssh_run') as contacted, \
                    patch('sandbox.hosting.local_images.build_local_images') as built, \
                    redirect_stdout(output), redirect_stderr(output), self.assertRaises(SystemExit):
                hosting.cmd_host({}, Namespace(action=action, **common, **options))
            self.assertIn('--environment is required', output.getvalue())
            self.read.assert_not_called()
            contacted.assert_not_called()
            built.assert_not_called()

    def ready_venv(self):
        """A finished CLI venv; the caller decides whether the current process is ``sb``."""
        venv = self.root / 'venv'
        (venv / 'bin').mkdir(parents=True)
        (venv / 'bin' / 'python').write_text('')
        (venv / '.requirements-cli.sha256').write_text(cli_config._requirements_digest())
        self.enterContext(patch.object(cli_config, 'CLI_VENV', venv))
        return venv

    def test_a_python_without_the_key_store_library_starts_the_command_again_in_the_cli_venv(self):
        class Restarted(BaseException):
            pass

        self.configure(self.home)
        self.git(self.checkout, '-c', 'user.name=t', '-c', 'user.email=t@example.test',
                 'commit', '--quiet', '-m', 'one')
        python = str(self.ready_venv() / 'bin' / 'python')
        common = dict(project_dir=str(self.checkout), environment='production', remote='box', json=True)
        self.addCleanup(os.environ.pop, cli_config._RESTARTED, None)
        # The real store, on a Python that has none of its libraries.
        with patch('sandbox.secrets.credentials.manifest.create_credential_store', KEY_STORE), \
                patch.dict(sys.modules, {'secretstorage': None, 'keyring.backends.macOS': None}), \
                patch.object(cli_config, '_is_cli_process', return_value=True):
            for action, options in (('secrets', {}), ('plan', {}), ('apply', {'confirm': True}),
                                    ('image', {'image_action': 'build-local', 'revision': None, 'timeout': 60})):
                output, errors = io.StringIO(), io.StringIO()
                temporary = self.root / f'temporary-{action}'
                temporary.mkdir()
                os.environ.pop(cli_config._RESTARTED, None)
                with self.subTest(action=action), patch.object(tempfile, 'tempdir', str(temporary)), \
                        patch.object(cli_config.os, 'execv', side_effect=Restarted) as execv, \
                        patch.object(hosting, 'host_target', return_value={'ssh': 'x'}), \
                        patch.object(remote, 'ssh_run') as contacted, \
                        patch.object(hosting.personal_secrets, 'write_secret') as written, \
                        patch.object(sys, 'argv', ['sb', 'host', action]), \
                        redirect_stdout(output), redirect_stderr(errors):
                    with self.assertRaises(Restarted):
                        hosting.cmd_host({}, Namespace(action=action, **common, **options))
                    execv.assert_called_once_with(python, [python, str(cli_config.ENTRY), 'host', action])
                    contacted.assert_not_called()
                    written.assert_not_called()
                    self.assertEqual(list(temporary.iterdir()), [])
                self.assertEqual(output.getvalue(), '')
            # Without --confirm an apply is refused, so there is nothing to prepare for.
            os.environ.pop(cli_config._RESTARTED, None)
            errors = io.StringIO()
            with patch.object(cli_config.os, 'execv', side_effect=Restarted), redirect_stderr(errors), \
                    self.assertRaises(SystemExit):
                hosting.cmd_host({}, Namespace(action='apply', confirm=False, **common))
            self.assertIn('--confirm', errors.getvalue())
        self.read.assert_not_called()

    def test_the_command_stays_in_its_python_when_a_restart_cannot_help(self):
        venv = self.ready_venv()
        named = {'secrets': {'provider_profiles': {'SOURCE': 'database'}}}
        missing = CredentialStoreError('credential_backend_unavailable')
        for name, declared, is_cli, prefix, problem, restarts in (
                ('library missing', named, True, sys.prefix, missing, True),
                ('library present', named, True, sys.prefix, None, False),
                ('no such items', {'secrets': {}}, True, sys.prefix, missing, False),
                ('refused without --environment', {**named, 'environment_unnamed': True}, True, sys.prefix,
                 missing, False),
                ('already in the venv', named, True, str(venv), missing, False),
                ('not the sb program', named, False, sys.prefix, missing, False)):
            self.store.return_value.prepare.side_effect = problem
            with self.subTest(case=name), patch.object(sys, 'prefix', prefix), \
                    patch.object(cli_config, '_is_cli_process', return_value=is_cli):
                if restarts:
                    with self.assertRaises(secret_resolution.KeyStorePythonRequired):
                        secret_resolution.require_key_store_python(declared)
                else:
                    secret_resolution.require_key_store_python(declared)
        self.store.side_effect = RuntimeError('no key store on this platform')
        with patch.object(cli_config, '_is_cli_process', return_value=True):
            secret_resolution.require_key_store_python(named)

    def test_a_damaged_venv_is_entered_only_once(self):
        self.ready_venv()
        self.addCleanup(os.environ.pop, cli_config._RESTARTED, None)
        with patch.object(cli_config, '_is_cli_process', return_value=True), \
                patch.object(cli_config.os, 'execv') as execv:
            self.assertTrue(cli_config.can_restart_in_cli_venv())
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli_config.restart_in_cli_venv()
            execv.assert_called_once()
            # exec keeps the process number and the environment, and this Python is still another one.
            self.assertFalse(cli_config.can_restart_in_cli_venv())
            # The mark of a parent process means nothing in its child.
            with patch.object(cli_config.os, 'getpid', return_value=os.getpid() + 1):
                self.assertTrue(cli_config.can_restart_in_cli_venv())

    def test_the_set_up_of_the_venv_does_not_reach_a_caller_that_reads_json(self):
        # Real programs and a real pipe: each step of the set-up writes to its own stdout.
        python = self.root / 'python'
        python.write_text('#!/bin/sh\ncase "$*" in\n'
                          '"-m venv "*) echo "noise venv"; mkdir -p "$3/bin"; cp "$0" "$3/bin/python";;\n'
                          '"-m pip --version") exit 1;;\n'
                          '"-m "*) echo "noise $2";;\n'
                          '*) echo "{\\"arguments\\": \\"$2\\"}";;\nesac\n')
        python.chmod(0o700)
        (self.root / 'requirements-cli.txt').write_text('')
        done = run_test_process(
            [sys.executable, '-c', 'import sys\nfrom pathlib import Path\n'
             'from sandbox.core import _config as config\n'
             'config.ROOT, config.CLI_VENV = Path(sys.argv[1]), Path(sys.argv[1], ".cli-venv")\n'
             'config._is_cli_process = lambda: True\n'
             'sys.executable, sys.argv = str(config.ROOT / "python"), ["sb", "host"]\n'
             'config.restart_in_cli_venv()\n', str(self.root)],
            capture_output=True, text=True, timeout=30, cwd=REPOSITORY)
        self.assertEqual((done.returncode, json.loads(done.stdout)), (0, {'arguments': 'host'}), done.stderr)
        for step in ('venv', 'ensurepip', 'pip'):
            self.assertIn(f'noise {step}\n', done.stderr)

    def test_the_owner_scope_keeps_the_refusals_for_uses_outside_compose(self):
        import yaml

        def validate(**extra):
            manifest = yaml.safe_load(self.MANIFEST)
            manifest['environments']['production'].update(extra)
            return hosting_core.validate_loaded(self.checkout, manifest, 'production')

        validate()
        fingerprint = {'provider': 'hmac_sha256_v1', 'inputs': {'APP_PASSWORD': 'value'}}
        login = {'capture': {'credential_secret': 'APP_PASSWORD'}}
        for name, extra, declared in (
                ('basic auth', {'basic_auth': {'username': 'demo', 'password_secret': 'SOURCE'}}, None),
                ('fingerprint', {'deploy': {'allowed_branches': ['main'], 'require_clean': True,
                                            'derived_environment': {'INPUT_HASH': fingerprint}}}, None),
                ('login capture', {}, login)):
            with self.subTest(use=name), \
                    patch('sandbox.hosting.login_service.parse_declaration', return_value=declared), \
                    self.assertRaises(hosting_core.HostingRefusal) as refusal:
                validate(**extra)
            self.assertEqual(refusal.exception.code, 'hosting_secret_profile_invalid')

    def test_a_copy_of_the_commit_and_a_stack_use_the_origin_of_their_checkout(self):
        self.configure(self.home)
        copy = self.make_checkout('copy', str(self.checkout))
        self.assert_denied(folder=copy)
        self.assertEqual(self.resolve(folder=copy, checkout_root=str(self.checkout)), {'SOURCE': CANARY})
        rendered = self.home / 'rendered'
        rendered.mkdir()
        template = {'stack': {'template': str(self.checkout / 'sandbox.hosting.yml')}}
        self.assertEqual(self.resolve(folder=rendered, **template), {'SOURCE': CANARY})
        self.read.reset_mock()
        # The template's folder may hold its own config; an owner stack does not use it.
        (self.home / 'sandbox.config.json').unlink()
        self.configure(self.checkout)
        self.assertIn('Sandbox home', self.assert_denied(folder=rendered, **template))
        self.configure(self.home)
        self.assert_denied(folder=rendered, stack={'template': 'sandbox.hosting.yml'})

    def test_the_repository_is_checked_in_the_config_and_is_part_of_the_login(self):
        from sandbox.config.secrets import normalize_secret_config
        from sandbox.secrets.authority import bind_provider_authorities

        def bound(**profile):
            self.configure(self.home, **profile)
            config = normalize_secret_config(json.loads((self.home / 'sandbox.config.json').read_text()))
            return bind_provider_authorities(config['sources'], config['useProfiles'],
                                             project_root=self.home)['item']['authorityDigest']

        digests = {bound(), bound(repository=None), bound(repository='git.example.test/team/other')}
        self.assertEqual(len(digests), 3)
        for wrong in ('', 'app', 'https://git.example.test/team/app', 'git.example.test/team/app.git',
                      'Git.example.test/team/app', 'git.example.test/team/../app', 'git.example.test//app', 7):
            with self.subTest(repository=wrong), self.assertRaises(ValueError):
                bound(repository=wrong)

    def test_an_owner_profile_must_name_a_repository_and_a_project_profile_may(self):
        self.configure(self.home, repository=None)
        self.assert_denied('owner')
        self.configure(self.checkout, repository='git.example.test/team/other')
        self.assert_denied('project')
        self.configure(self.checkout)
        self.assertEqual(self.resolve('project'), {'SOURCE': CANARY})


if __name__ == '__main__':
    unittest.main()
