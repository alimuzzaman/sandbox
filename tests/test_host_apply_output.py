"""Synthetic initialized application output; no secret source or host is used."""
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from types import MappingProxyType
import unittest
from unittest.mock import Mock, patch

from sandbox.application import server_cli as sdk
from sandbox.commands import hosting
from sandbox.core import _hosting as hosting_core
from sandbox.hosting import apply_output, ports, server_cli_target as targets
from tests.subprocess_support import run_test_process


class ApplyOutputTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.canary = 'opaqueSyntheticApplicationCredentialCanary42'
        self.owner = sdk.ServerCliOwner(os.geteuid(), str(self.root), str(self.root),
            str(Path(__file__).resolve().parents[1] / 'sb'), 'a' * 24, 'b' * 24, 'c' * 24)
        self.context = sdk.ServerCLIContext(1, hashlib.sha256(self.id().encode()).hexdigest()[:32],
            'original-apply', str(self.root), 'project', 'source', 'e' * 40, None,
            'a' * 24, 'c' * 24, (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat(),
            ('host', 'apply'), 'box', MappingProxyType({'front_door': 'nginx'}), self.owner)
        self.current = self.enterContext(patch.object(sdk, 'validate_owner_current', return_value=self.context))
        self.selected = self.enterContext(patch.object(sdk, 'server_cli_context_if_selected', return_value=self.context))
        self.entry = targets.selected_owner_target('box')
        self.environment = {'HOME': str(self.root), 'SANDBOX_HOME': str(self.root),
            'USER': 'fixture', 'LOGNAME': 'fixture', 'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8',
            'PYTHONNOUSERSITE': '1', 'XDG_RUNTIME_DIR': str(self.root),
            'DBUS_SESSION_BUS_ADDRESS': 'unix:path=' + str(self.root / 'bus')}
        self.enterContext(patch.object(sdk, 'owner_environment', return_value=self.environment))
        self.calls = []
        def local(owner, command, *, timeout, input_data=None, json_output=False):
            self.calls.append((command, timeout))
            self.assertTrue(json_output)
            self.assertIsInstance(input_data, str)
            self.assertIn(self.canary, json.loads(input_data)['exact_values'])
            self.assertNotIn(self.canary, command)
            self.assertNotIn(base64.b64encode(self.canary.encode()).decode(), command)
            return run_test_process(['/bin/sh', '-c', command], input=input_data,
                env=self.environment, capture_output=True, text=True, timeout=min(10, timeout))
        self._real_owner_process = sdk.owner_process
        self.process = self.enterContext(patch.object(sdk, 'owner_process', side_effect=local))

    def initializer(self, code, *, split=False):
        # This is synthetic executable fixture source, not a credential file.
        # The actual runner never writes its resolved values to fixture/source.
        path = self.root / ('initializer-' + str(code) + '.py')
        path.write_text('import os,sys\n'
            + ('sys.stdout.write("safe " * 13106);sys.stdout.flush()\n' if split else '')
            + 'sys.stdout.write("public stdout " + ' + repr(self.canary) + ' + "\\n");sys.stdout.flush()\n'
            + 'sys.stderr.write("public stderr " + ' + repr(self.canary) + ' + "\\n");sys.stderr.flush()\n'
            + 'print("original_group=" + str(os.getpgrp()))\n'
            + 'sys.exit(' + str(code) + ')\n')
        return shlex.join([sys.executable, str(path)])

    def test_bare_stdout_stderr_are_scrubbed_before_log_progress_result_error_and_later_read(self):
        for code in (0, 7, 255):
            with self.subTest(exit_code=code):
                self.calls.clear()
                log = self.root / ('apply-' + str(code) + '.log')
                progress = []
                with apply_output.owner_apply_output_scope(self.entry):
                    apply_output.bind_owner_apply_output(self.entry, [self.canary])
                    if code:
                        with self.assertRaises(hosting.HostRemoteCommandFailed) as failure:
                            hosting._remote_checked(self.entry, self.initializer(code), timeout=9,
                                progress=progress.append, log_path=str(log), log_phase='initializer_run')
                        self.assertEqual(failure.exception.exit_code, code)
                        returned = str(failure.exception)
                    else:
                        returned = hosting._remote_checked(self.entry, self.initializer(code), timeout=9,
                            progress=progress.append, log_path=str(log), log_phase='initializer_run')
                retained = log.read_text()
                later = run_test_process(['/bin/sh', '-c', hosting._host_apply_log_read_command(str(log), 100)],
                    env=self.environment, text=True, capture_output=True, timeout=5)
                self.assertEqual(later.returncode, 0)
                for text in (retained, returned, '\n'.join(progress), later.stdout, later.stderr,
                             '\n'.join(command for command, _timeout in self.calls)):
                    self.assertNotIn(self.canary, text)
                    self.assertNotIn(base64.b64encode(self.canary.encode()).decode(), text)
                self.assertIn('public stdout [REDACTED]', retained)
                self.assertIn('public stderr [REDACTED]', retained)
                self.assertIn('public stdout [REDACTED]', '\n'.join(progress))
                self.assertIn('public stderr [REDACTED]', '\n'.join(progress))
                self.assertIn('public stdout [REDACTED]', returned)
                self.assertIn('public stderr [REDACTED]', returned)
                self.assertIn('original_group=' + str(os.getpgrp()), retained)
                self.assertIn('event=started', retained)
                self.assertIn('event=finished', retained)
                self.assertTrue(retained.rstrip().endswith('exit=' + str(code)))
                self.assertEqual(len(self.calls), 1, 'initializer must not be replayed')
                self.assertEqual(self.calls[0][1], 9)
                self.assertNotIn('tee -a', self.calls[0][0])
                self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    def test_largest_accepted_filter_fits_the_private_input_after_json_escaping(self):
        size = 60 * 1024
        for name, character in (('multibyte', '\u00e9'), ('quote', '"'), ('control', '\x01')):
            width = len(character.encode())
            values = [self.canary] + [f'{index:04d}' + character * ((size - 4) // width) for index in range(17)]
            self.assertTrue(apply_output.filter_accepts(values))
            log = self.root / (name + '.log')
            with self.subTest(name=name), apply_output.owner_apply_output_scope(self.entry):
                apply_output.bind_owner_apply_output(self.entry, values)
                returned = hosting._remote_checked(self.entry, self.initializer(0), timeout=9,
                    log_path=str(log), log_phase='initializer_run')
                self.assertIn('public stdout [REDACTED]', returned)
                self.assertNotIn(self.canary, log.read_text())

    def test_exact_filter_withholds_a_value_split_across_pipe_chunks(self):
        log = self.root / 'split.log'
        with apply_output.owner_apply_output_scope(self.entry):
            apply_output.bind_owner_apply_output(self.entry, [self.canary])
            result = hosting._remote_checked(self.entry, self.initializer(0, split=True), timeout=9,
                log_path=str(log), log_phase='initializer_run')
        self.assertNotIn(self.canary, log.read_text())
        self.assertNotIn(self.canary, result)
        self.assertIn('public stdout [REDACTED]', result)
        self.assertIn('public stderr [REDACTED]', result)

    def test_missing_resolved_scope_refuses_before_command_dispatch(self):
        for scope in (False, True):
            with self.subTest(scope=scope):
                manager = apply_output.owner_apply_output_scope(self.entry)
                if scope:
                    manager.__enter__()
                try:
                    with self.assertRaises(apply_output.OutputUnavailable):
                        hosting._remote_checked(self.entry, 'true', log_path=str(self.root / 'missing.log'))
                finally:
                    if scope:
                        manager.__exit__(None, None, None)
        self.process.assert_not_called()

    def test_whitespace_value_at_eof_and_pipe_boundary_is_scrubbed_before_retention(self):
        self.canary = 'alpha beta'
        for prefix, suffix in (('', ''), ('', 'Z'), ('p ' * 32764, '')):
            with self.subTest(prefix_bytes=len(prefix), suffix=suffix):
                initializer = self.root / 'whitespace.py'
                initializer.write_text('import sys\nsys.stdout.write(' + repr(prefix + self.canary + suffix) + ')\n')
                log = self.root / ('whitespace-' + str(len(prefix)) + suffix + '.log')
                progress = []
                with apply_output.owner_apply_output_scope(self.entry):
                    apply_output.bind_owner_apply_output(self.entry, [self.canary])
                    result = hosting._remote_checked(self.entry,
                        shlex.join([sys.executable, str(initializer)]), timeout=9,
                        progress=progress.append, log_path=str(log), log_phase='initializer_run')
                for text in (log.read_text(), result, '\n'.join(progress)):
                    self.assertNotIn(self.canary, text)
                    self.assertIn('[REDACTED]', text)
                self.assertIn('event=finished', log.read_text())

    def test_locked_compose_uses_private_values_and_redacts_short_child_output(self):
        docker = self.root / 'docker'
        docker.write_text(f'#!{sys.executable}\n'
            'from pathlib import Path\n'
            'import sys\n'
            'args = sys.argv[1:]\n'
            'assert args[0] == "compose" and "up" in args\n'
            'env_file = Path(args[args.index("--env-file") + 1])\n'
            'for line in env_file.read_text().splitlines():\n'
            '    print("fixture input <" + line.split("=", 1)[1] + ">")\n')
        docker.chmod(0o700)
        (self.root / 'python3').symlink_to(sys.executable)
        self.environment['PATH'] = f'{self.root}:/usr/bin:/bin'
        validated = {
            'project': 'fixture', 'environment': 'production', 'deploy': {},
            'secrets': {'values': {}, 'generated': {},
                        'required': {'APP_PASSWORD': 'PASSWORD_SRC', 'APP_TOKEN': 'TOKEN_SRC'}},
            'compose': {'files': ['compose.yml'], 'service': 'web', 'container_port': 8080,
                        'build': False},
        }
        resolved = {'PASSWORD_SRC': '1', 'TOKEN_SRC': self.canary}
        runtime = {
            'compose_project': hosting_core.compose_project_name(validated),
            'loopback_port': 18000, 'port_engine_id': 'fixture',
            'port_identity': {'target': 'fixture', 'uid': os.geteuid(), 'home': str(self.root)},
            'compose_override': 'services: {}\n',
            'environment': hosting_core.render_env_file(validated, resolved),
        }
        runtime_dir = self.root / 'runtime'
        env_file = runtime_dir / 'environment.env'
        log = runtime_dir / 'apply-1.log'
        progress = []
        locked_calls = []
        private_writes = []

        def dispatch(owner, command, *, timeout, input_data, json_output=False):
            self.assertNotIn(self.canary, command)
            self.assertNotIn(base64.b64encode(self.canary.encode()).decode(), command)
            argv = shlex.split(command)
            if isinstance(input_data, bytes) and argv[-2] == str(env_file):
                self.assertEqual(argv[-1], '0600')
                self.assertEqual(int.from_bytes(input_data[:8], 'big'), len(input_data[8:]))
                private_writes.append(input_data[8:])
            if json_output:
                self.assertNotIn(str(log), argv)
                payload = json.loads(input_data)
                self.assertCountEqual(payload['exact_values'], resolved.values())
                self.assertTrue({'APP_PASSWORD', 'APP_TOKEN'}.isdisjoint(payload['environment']))
                if payload['phase'] == 'compose_recreate':
                    self.assertIn('sys.argv[1]', argv[-1])
                    lock_args = json.loads(shlex.split(argv[-1])[5])
                    self.assertEqual(lock_args[:6], ['flock', '-w', '300', '-E',
                        str(ports.LOCK_BUSY_EXIT), hosting._COMPOSE_PUBLISH_LOCK_PATH])
                    probe, compose = lock_args[-2].rsplit(' && ', 1)
                    self.assertIn('check_pair', probe)
                    self.assertTrue({'1', 'APP_PASSWORD=1', 'MQ=='}.isdisjoint(shlex.split(compose)))
                    locked_calls.append(compose)
                    # Run the receiver and fixture Compose locally, omitting the
                    # privileged lock and real host-port probe at dispatch.
                    argv[-1] = compose
                    command = shlex.join(argv)
            return run_test_process(['/bin/sh', '-c', command], input=input_data,
                env=self.environment, capture_output=True, text=isinstance(input_data, str),
                timeout=min(10, timeout))

        self.process.side_effect = dispatch
        with (
            patch.object(hosting, '_record_built_images'),
            patch.object(hosting, '_preflight_no_build_images'),
            apply_output.owner_apply_output_scope(self.entry),
        ):
            apply_output.bind_owner_apply_output(self.entry, resolved.values())
            hosting._run_compose(self.entry, validated, str(self.root), str(runtime_dir), runtime,
                                 progress=progress.append, apply_log=str(log))

        self.assertEqual(len(locked_calls), 1)
        self.assertEqual(private_writes, [runtime['environment'].encode()])
        self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)
        for output in (log.read_text(), '\n'.join(progress)):
            self.assertEqual(output.count('fixture input <[REDACTED]>'), 4)
            self.assertNotIn('fixture input <1>', output)
            self.assertNotIn(self.canary, output)

    def test_unknown_receipt_keeps_original_fence_and_withholds_apply_lease_retirement(self):
        self.process.side_effect = None
        self.process.return_value = subprocess.CompletedProcess([], 0, stdout='malformed ' + self.canary, stderr='')
        def unleased(*args, **kwargs):
            apply_output.bind_owner_apply_output(self.entry, [self.canary])
            return hosting._remote_checked(self.entry, 'true', log_path=str(self.root / 'unknown.log'))
        with patch.object(hosting, 'guard_server_execution', create=True), \
                patch.object(hosting, '_acquire_host_apply_lease', return_value={'fixture': True}), \
                patch.object(hosting, '_apply_host_unleased', side_effect=unleased), \
                patch.object(hosting, '_release_host_apply_lease') as release, \
                self.assertRaises(sdk.ServerCLIEffectUnknown) as failure:
            hosting._apply_host({}, self.entry, 'box', {})
        self.assertNotIn(self.canary, str(failure.exception))
        self.assertTrue(targets.owner_effect_unknown(self.entry))
        self.process.assert_called_once()
        release.assert_not_called()

    def test_log_symlink_refuses_before_initializer_and_never_modifies_target(self):
        destination = self.root / 'unrelated-public.txt'
        destination.write_text('keep this')
        log = self.root / 'unsafe.log'
        log.symlink_to(destination)
        with apply_output.owner_apply_output_scope(self.entry):
            apply_output.bind_owner_apply_output(self.entry, [self.canary])
            with self.assertRaises(apply_output.OutputUnavailable):
                hosting._remote_checked(self.entry, self.initializer(0),
                    log_path=str(log), log_phase='initializer_run')
        self.assertEqual(destination.read_text(), 'keep this')
        self.assertFalse(targets.owner_effect_unknown(self.entry))

    @unittest.skipUnless(hasattr(os, 'O_PATH') or hasattr(os, 'O_SEARCH'),
                         'traversal-only directory descriptors are unavailable')
    @unittest.skipIf(os.geteuid() == 0, 'root bypasses ancestor read permissions')
    def test_search_only_ancestor_allows_private_scrubbed_log_without_permission_changes(self):
        ancestor = self.root / 'search-only'
        destination = ancestor / 'owned'
        destination.mkdir(parents=True, mode=0o700)
        log = destination / 'apply.log'
        ancestor.chmod(0o111)
        try:
            self.assertFalse(os.access(ancestor, os.R_OK))
            receipt = apply_output._run(self.initializer(0), 'initializer_run',
                str(log), [self.canary], self.environment)
            self.assertEqual(receipt['status'], 'exited')
            self.assertEqual(receipt['exit_code'], 0)
            self.assertIn('public stdout [REDACTED]', receipt['output'])
            self.assertNotIn(self.canary, log.read_text())
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)
            self.assertEqual(ancestor.stat().st_mode & 0o777, 0o111)
        finally:
            ancestor.chmod(0o700)

    def test_invalid_completion_receipts_retain_each_original_apply_fence(self):
        receipts = (
            (0, '', '', 'invalid_receipt_json'),
            (0, '{}', '', 'invalid_receipt_schema'),
            (0, json.dumps({'schema_version': 2, 'status': 'exited', 'exit_code': 0, 'output': ''}), '', 'invalid_receipt_schema'),
            (0, json.dumps({'schema_version': 1, 'status': 'unknown'}), '', 'invalid_receipt_schema'),
            (0, json.dumps({'schema_version': 1, 'status': 'exited', 'exit_code': True, 'output': ''}), '', 'invalid_receipt_schema'),
            (0, json.dumps({'schema_version': 1, 'status': 'exited', 'exit_code': 0, 'output': []}), '', 'invalid_receipt_schema'),
            (7, '', '', 'helper_exit'),
            (0, '', self.canary, 'unexpected_stderr'),
        )
        for index, (code, output, error, expected_reason) in enumerate(receipts):
            with self.subTest(receipt=index):
                context = replace(self.context, job_id=hashlib.sha256(str(index).encode()).hexdigest()[:32],
                                  request_id='invalid-output-' + str(index))
                self.current.return_value = self.selected.return_value = context
                entry = targets.selected_owner_target('box')
                self.process.reset_mock()
                self.process.side_effect = None
                self.process.return_value = subprocess.CompletedProcess([], code, output, error)
                def unleased(*args, **kwargs):
                    apply_output.bind_owner_apply_output(entry, [self.canary])
                    return hosting._remote_checked(entry, 'true', log_path=str(self.root / 'invalid.log'))
                with patch.object(hosting, 'guard_server_execution', create=True), \
                        patch.object(hosting, '_acquire_host_apply_lease', return_value={'fixture': True}), \
                        patch.object(hosting, '_apply_host_unleased', side_effect=unleased), \
                        patch.object(hosting, '_release_host_apply_lease') as release, \
                        self.assertRaises(sdk.ServerCLIEffectUnknown) as failure:
                    hosting._apply_host({}, entry, 'box', {})
                self.assertIn(f'({expected_reason})', str(failure.exception))
                self.assertNotIn(self.canary, str(failure.exception))
                self.assertTrue(targets.owner_effect_unknown(entry))
                self.process.assert_called_once()
                release.assert_not_called()

    def test_quoted_secret_assignment_in_output_survives_real_owner_process_redaction(self):
        """Real BoundedProcessRunner redaction must not corrupt JSON receipts.

        BuildKit compose_build output includes quoted secret-named assignments
        such as ``FOO_SECRET_FINGERPRINT=\"...\"``. Plain-text redaction on the
        JSON receipt strips the escaping backslash and leaves an unescaped quote,
        breaking json.loads() in run_owner_logged().
        """
        script = self.root / 'buildkit-output.py'
        script.write_text(
            'import sys\n'
            'sys.stdout.write(\'#2 WARN: SecretsUsedInArgOrEnv: Do not use ARG or ENV (ARG "APP_BUILD_SECRET_FINGERPRINT")\\n\')\n'
            'sys.stdout.write(\'RUN APP_BUILD_SECRET_FINGERPRINT="${APP_BUILD_SECRET_FINGERPRINT}" npm run build\\n\')\n'
            'sys.stdout.write("secret_canary=" + ' + repr(self.canary) + ' + "\\n")\n'
        )
        log = self.root / 'compose-build.log'
        progress = []
        with patch.object(sdk, 'owner_process', self._real_owner_process), \
                apply_output.owner_apply_output_scope(self.entry):
            apply_output.bind_owner_apply_output(self.entry, [self.canary])
            returned = hosting._remote_checked(
                self.entry, shlex.join([sys.executable, str(script)]), timeout=15,
                progress=progress.append, log_path=str(log), log_phase='compose_build',
            )
        retained = log.read_text()
        self.assertFalse(targets.owner_effect_unknown(self.entry))
        for text in (retained, returned, '\n'.join(progress)):
            self.assertNotIn(self.canary, text)
            self.assertIn('APP_BUILD_SECRET_FINGERPRINT="[REDACTED]"', text)
            self.assertIn('event=finished', text)
            self.assertIn('exit=0', text)

    def test_hardlinked_wrong_mode_and_nonregular_logs_refuse_before_initializer(self):
        marker = self.root / 'initializer-started'
        initializer = self.root / 'marked.py'
        initializer.write_text('from pathlib import Path\nPath(' + repr(str(marker)) + ').touch()\n')
        command = shlex.join([sys.executable, str(initializer)])
        destination = self.root / 'original-private.log'
        destination.write_text('keep this')
        destination.chmod(0o600)
        linked = self.root / 'hardlinked.log'
        os.link(destination, linked)
        wrong_mode = self.root / 'wrong-mode.log'
        wrong_mode.write_text('keep this')
        wrong_mode.chmod(0o644)
        nonregular = self.root / 'directory.log'
        nonregular.mkdir()
        for log in (linked, wrong_mode, nonregular):
            with self.subTest(path=log.name), apply_output.owner_apply_output_scope(self.entry):
                apply_output.bind_owner_apply_output(self.entry, [self.canary])
                with self.assertRaises(apply_output.OutputUnavailable):
                    hosting._remote_checked(self.entry, command, log_path=str(log), log_phase='initializer_run')
                self.assertFalse(marker.exists())
                self.assertFalse(targets.owner_effect_unknown(self.entry))
        self.assertEqual(destination.read_text(), 'keep this')
        self.assertEqual(wrong_mode.read_text(), 'keep this')

    def test_post_child_log_sync_failure_is_unknown_not_pre_effect_refusal(self):
        process = Mock(stdout=io.BytesIO(('public ' + self.canary + '\n').encode()))
        process.wait.return_value = 0
        with patch.object(apply_output.subprocess, 'Popen', return_value=process), \
                patch.object(apply_output.os, 'fsync', side_effect=OSError('synthetic sync failure')):
            result = apply_output._run('synthetic', 'initializer_run', str(self.root / 'sync.log'),
                                       [self.canary], self.environment)
        self.assertEqual(result, {'schema_version': 1, 'status': 'unknown'})
        self.assertNotIn(self.canary, (self.root / 'sync.log').read_text())

    def test_scope_reset_does_not_reuse_another_original_jobs_exact_set(self):
        with apply_output.owner_apply_output_scope(self.entry):
            apply_output.bind_owner_apply_output(self.entry, [self.canary])
            outer = apply_output._CURRENT.get()
            other = replace(self.context, job_id='f' * 32, request_id='other')
            self.current.return_value = self.selected.return_value = other
            other_entry = targets.selected_owner_target('box')
            with apply_output.owner_apply_output_scope(other_entry):
                apply_output.bind_owner_apply_output(other_entry, ['OtherSyntheticValue'])
                self.assertEqual(apply_output._CURRENT.get().values, ('OtherSyntheticValue',))
            self.current.return_value = self.selected.return_value = self.context
            self.assertIs(apply_output._CURRENT.get(), outer)
        self.assertIsNone(apply_output._CURRENT.get())
