"""Protected output of an apply over direct SSH; ``ssh`` is a local shell here."""
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

from sandbox.commands import hosting
from sandbox.core import _hosting as hosting_core
from sandbox.core import _remote as remote
from sandbox.hosting import apply_output, secret_resolution
from sandbox.hosting.secret_resolution import HostingSecretRefusal

REPOSITORY = Path(__file__).resolve().parents[1]
CANARY = 'opaqueSyntheticDirectCredentialCanary42'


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

    def test_the_owner_scope_reads_only_the_sandbox_homes_config(self):
        asked = []
        stack = {'stack': {'template': str(self.root / 'template' / 'compose.yml')}}
        with patch('sandbox.core._paths.BASE', self.home), \
                patch('sandbox.secrets.context.build_secret_service',
                      side_effect=lambda **options: asked.append(options['project_root'])), \
                patch('sandbox.secrets.service.load_secret_project_descriptor',
                      side_effect=lambda root: asked.append(root)):
            secret_resolution._service(self.validated('owner'))
            secret_resolution._service({**self.validated('owner'), **stack})
            self.assertEqual(asked, [self.home] * 4)
            asked.clear()
            secret_resolution._service(self.validated())
            self.assertEqual(asked, [self.root] * 2)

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


if __name__ == '__main__':
    unittest.main()
