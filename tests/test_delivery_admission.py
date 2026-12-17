"""Regressions after the genuine local durable-child admission exercise."""
from contextlib import ExitStack
import hashlib
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sandbox.delivery import admission
from sandbox.delivery import context
from sandbox.services import git_path


class GitSourceProbeTests(unittest.TestCase):
    def test_deploy_picks_homebrew_git_on_macos_with_a_closed_environment(self):
        with patch.object(git_path.sys, "platform", "darwin"), \
                patch.object(context.subprocess, "run", return_value=SimpleNamespace(stdout="a" * 40)) as run:
            self.assertEqual(context.source_commit(Path("/tmp/project")), "a" * 40)
        environment = run.call_args.kwargs["env"]
        self.assertEqual(environment["PATH"].split(":")[:2], ["/opt/homebrew/bin", "/usr/local/bin"])
        self.assertEqual(set(environment), {"PATH", "LC_ALL", "GIT_OPTIONAL_LOCKS"})


class DurableAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path('/tmp/f054-synthetic-application').resolve()
        root_digest = 'sha256:' + hashlib.sha256(str(self.root).encode()).hexdigest()
        self.fields = dict(job_id='job-054', request_id='request-054',
            project_identity='project:fixture', project_root_digest=root_digest,
            source_identity=root_digest, source_commit='a' * 40, source_dirty_digest=None)
        environment = {'SANDBOX_DURABLE_' + key.upper(): value
                       for key, value in self.fields.items() if value is not None}
        self.fake_os = SimpleNamespace(environ=environment,
            getpgid=lambda _pid: 101, getpgrp=lambda: 101)
        job = {key: self.fields[key] for key in (
            'job_id', 'request_id', 'project_identity', 'source_identity', 'source_commit', 'source_dirty_digest')}
        job.update(project_root=str(self.root), lifecycle='running', finished_at=None,
                   started_at='2026-09-09T06:00:00Z', target_kind='local', remote_name=None)
        self.boot = '11111111-2222-3333-4444-555555555555'
        self.raw = {'job': job, 'submitted': dict(job, version=1), 'process': {
            'child_pid': 101, 'child_pgid': 101, 'child_start_identity': 'observed-start',
            'host_boot_id': self.boot}}
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(admission, 'os', self.fake_os))
        self.reader = self.stack.enter_context(patch.object(admission,
            'read_delivery_job_evidence', return_value=self.raw))
        self.capture = self.stack.enter_context(patch.object(admission,
            'capture_process_identity', return_value=SimpleNamespace(
                host_boot_id=self.boot, start_identity='observed-start')))
        self.git = self.stack.enter_context(patch.object(admission.subprocess, 'run',
            side_effect=[SimpleNamespace(stdout='a' * 40 + '\n'), SimpleNamespace(stdout='')]))

    def validate(self, *, wait_seconds=0):
        return admission.validate_durable_context(self.root, database_path='/tmp/fixture.sqlite',
            project_identity=self.fields['project_identity'], wait_seconds=wait_seconds)

    def refused(self, code, *, wait_seconds=0):
        with self.assertRaises(admission.AdmissionError) as caught:
            self.validate(wait_seconds=wait_seconds)
        self.assertEqual(caught.exception.code, code)

    def test_genuine_original_child_join_keeps_source_and_control_separate(self):
        self.assertEqual(self.validate(), self.fields)
        self.capture.assert_called_once_with(101)
        self.assertEqual(self.git.call_count, 2)
        for call in self.git.call_args_list:
            self.assertEqual(call.kwargs['env'],
                {'PATH': git_path.git_probe_path(), 'GIT_OPTIONAL_LOCKS': '0', 'LC_ALL': 'C'})

    def test_missing_context_never_reads_owner_or_source(self):
        self.fake_os.environ.pop('SANDBOX_DURABLE_JOB_ID')
        self.refused('recovery_context_required')
        self.reader.assert_not_called()
        self.git.assert_not_called()

    def test_changed_request_cannot_borrow_running_job(self):
        self.fake_os.environ['SANDBOX_DURABLE_REQUEST_ID'] = 'unrelated-request'
        self.refused('recovery_source_mismatch')
        self.capture.assert_not_called()
        self.git.assert_not_called()

    def test_remote_job_is_not_local_apply_authority(self):
        self.raw['job'].update(target_kind='remote', remote_name='fixture-remote')
        self.refused('recovery_context_invalid')
        self.capture.assert_not_called()

    def test_terminal_original_cannot_authorize_fresh_child(self):
        self.raw['job'].update(lifecycle='succeeded', finished_at='2026-09-09T06:01:00Z')
        self.refused('recovery_context_invalid')
        self.capture.assert_not_called()

    def test_unpublished_child_stays_refused_at_deadline(self):
        self.raw['process']['child_pid'] = None
        self.refused('recovery_context_invalid')
        self.capture.assert_not_called()

    def test_transient_owner_snapshot_unavailable_is_retried(self):
        unavailable = {'state': 'partial', 'reason': 'job_evidence_unavailable',
                       'job': None, 'submitted': None, 'process': None}
        self.reader.side_effect = [unavailable, self.raw]
        with patch.object(admission.time, 'sleep') as sleep:
            self.assertEqual(self.validate(wait_seconds=1), self.fields)
        self.assertEqual(self.reader.call_count, 2)
        sleep.assert_called_once_with(0.05)

    def test_persistent_owner_snapshot_unavailable_fails_closed_at_deadline(self):
        unavailable = {'state': 'partial', 'reason': 'job_evidence_unavailable',
                       'job': None, 'submitted': None, 'process': None}
        self.reader.return_value = unavailable
        with patch.object(admission.time, 'monotonic', side_effect=[0.0, 0.0, 1.01]):
            with patch.object(admission.time, 'sleep') as sleep:
                # Names the unreadable registry, not a wrong context to re-prepare.
                self.refused('recovery_job_evidence_unavailable', wait_seconds=1)
        self.assertEqual(self.reader.call_count, 1)
        sleep.assert_called_once_with(0.05)
        self.capture.assert_not_called()
        self.git.assert_not_called()

    def test_valid_owner_snapshot_completing_after_deadline_is_refused(self):
        unavailable = {'state': 'partial', 'reason': 'job_evidence_unavailable',
                       'job': None, 'submitted': None, 'process': None}
        self.reader.side_effect = [unavailable, self.raw]
        with patch.object(admission.time, 'monotonic', side_effect=[0.0, 0.0, 0.1, 1.01]):
            with patch.object(admission.time, 'sleep') as sleep:
                self.refused('recovery_context_invalid', wait_seconds=1)
        self.assertEqual(self.reader.call_count, 2)
        sleep.assert_called_once_with(0.05)
        self.capture.assert_not_called()
        self.git.assert_not_called()

    def test_hostname_derived_boot_identity_is_not_accepted(self):
        self.raw['process']['host_boot_id'] = 'hostname-derived-legacy'
        self.capture.return_value.host_boot_id = 'hostname-derived-legacy'
        self.refused('recovery_context_invalid')
        self.git.assert_not_called()

    def test_other_process_group_cannot_borrow_context(self):
        self.fake_os.getpgrp = lambda: 202
        self.refused('recovery_context_invalid')
        self.git.assert_not_called()

    def test_dirty_source_is_not_clean_admission(self):
        self.git.side_effect = [SimpleNamespace(stdout='a' * 40), SimpleNamespace(stdout=' M app.py\n')]
        self.refused('recovery_source_dirty')

    def test_declared_overlay_refuses_before_owner_lookup(self):
        self.fake_os.environ['SANDBOX_DURABLE_SOURCE_DIRTY_DIGEST'] = 'sha256:' + 'b' * 64
        self.refused('recovery_source_dirty')
        self.reader.assert_not_called()


if __name__ == '__main__':
    unittest.main()


class EvidenceUnavailableCliTests(unittest.TestCase):
    """`host apply` names the unreadable job record instead of a prepare command."""

    def _apply(self, *, json_output):
        import contextlib
        import io
        import sandbox.commands.hosting as hosting_cmd
        args = SimpleNamespace(remote='remote1', json=json_output, action='apply',
                               project_dir='/tmp/proj', environment='production', confirm=True)
        eligibility = {'eligible': False, 'code': 'recovery_job_evidence_unavailable',
                       'prepare_argv': ['./sb', 'host', 'prepare']}
        out = io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(patch.object(hosting_cmd.hosting, 'validate_manifest',
                return_value={'project_root': '/tmp/proj', 'project': 'proj',
                              'environment': 'production'}))
            stack.enter_context(patch.object(hosting_cmd, '_assert_login_service_applicable'))
            stack.enter_context(patch.object(hosting_cmd, '_submit_existing_owner_apply',
                                             return_value=False))
            stack.enter_context(patch.object(hosting_cmd, '_validate_apply_source',
                                             return_value='main'))
            stack.enter_context(patch.object(hosting_cmd, '_host_recovery_eligibility',
                                             return_value=eligibility))
            die = stack.enter_context(patch.object(hosting_cmd, 'die', side_effect=SystemExit(1)))
            stack.enter_context(contextlib.redirect_stdout(out))
            with self.assertRaises(SystemExit):
                hosting_cmd.cmd_host({}, args)
        return die, out.getvalue()

    def test_text_output_explains_the_unreadable_record_and_next_step(self):
        die, _ = self._apply(json_output=False)
        message = die.call_args[0][0]
        self.assertTrue(message.startswith('recovery_job_evidence_unavailable; '))
        self.assertIn('nothing was applied', message)
        self.assertIn('sb feedback', message)
        self.assertNotIn('prepare with', message)
        self.assertNotIn('./sb host prepare', message)

    def test_json_output_keeps_the_stable_code(self):
        import json
        die, output = self._apply(json_output=True)
        die.assert_not_called()
        payload = json.loads(output)
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['code'], 'recovery_job_evidence_unavailable')
