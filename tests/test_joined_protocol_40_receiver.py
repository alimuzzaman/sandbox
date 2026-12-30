"""Joined host commands against a runtime that still speaks control protocol 40.

Decision 0030. The registration, the authenticated identity read and the
protocol verdict are the real code; the remote is a fake that answers as the
protocol 40 runtime and fails the test on anything else.
"""
import base64
import contextlib
import copy
import dataclasses
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from sandbox.application import command_selection, server_cli, server_cli_exec as execute, server_cli_grammar as grammar
from sandbox.commands import hosting as host_commands, remote as remote_commands
from sandbox.core import _remote
from sandbox.hosting import command_options, server_cli_dispatch as dispatch, server_cli_here
from sandbox.jobs.registry import JobRepository, RequestIdConflict
from sandbox.remote_runtime import join_revision, shapes
from sandbox.remote_runtime.verdict import required_protocol
from sandbox.resources import context
from sandbox.resources.host_memory.remote import RemoteProtocolError
from sandbox.transports.remote_jobs import RemoteJobTransport
from tests import test_server_cli_exec_result as result_fixture
from tests.subprocess_support import run_test_process
from tests.test_hosting import _public_acme_manifest
from tests.test_remote_join_identity import evidence
from tests.test_server_cli import OWNER
from tests.test_server_cli_target_observation import snapshot

ROOT = Path(__file__).resolve().parents[1]
DEPLOYED = 'aba3a1b11'  # A runtime commit installed at protocol 40.
JOB = 'a' * 32


class ProtocolFortyRemote(unittest.TestCase):
    """This controller at its own revision and protocol; the server one behind."""

    def setUp(self):
        self.record = {'joined': True, 'provisioned': True, 'control_access': 'tailnet',
            'control_transport': 'tailscale', '_remote_name': 'box', 'front_door': 'nginx',
            'ssh': 'deploy@203.0.113.20', 'tailscale_host': '100.64.1.2',
            'mcp_service': {'ownership_marker': OWNER.ownership_marker, 'runtime_revision': OWNER.runtime_revision},
            'control_identity': {'schema_version': 1, 'target_identity': OWNER.target_identity}}
        self.runtime('40:1')
        self.identity_reads = mock.Mock(return_value=evidence())
        self.writer = mock.Mock()
        self.deploy = mock.Mock(side_effect=AssertionError('no staging'))
        self.effects = []
        self.submitted = []
        def submit(_transport, submission, remote, capability, **options):
            self.submitted.append(submission)
            return {'ok': True, 'job_id': JOB, 'status': 'accepted'}
        for target, name, value in (
                (_remote, 'get_remote', mock.Mock(side_effect=lambda *a, **k: copy.deepcopy(self.record))),
                (_remote, '_remote_mcp_runtime_revision', mock.Mock(return_value='e' * 24)),
                (_remote, 'remote_host_memory_request', self.identity_reads),
                (_remote, '_remote_mcp_service_status_via_ssh',
                 mock.Mock(side_effect=lambda *a, **k: copy.deepcopy(self.status))),
                (_remote, 'put_remote', self.writer),
                (_remote, 'deploy_exact_working_tree', self.deploy),
                (_remote, 'ssh_run', self.ssh),
                (_remote, 'remote_sb_path', mock.Mock(return_value='/srv/sb', shell_word=None)),
                (_remote, 'remote_home_cache', lambda: contextlib.nullcontext()),
                (RemoteJobTransport, 'control', lambda transport, name, argv, **k: self.control(argv)),
                (RemoteJobTransport, 'submit_server_cli', submit)):
            self.enterContext(mock.patch.object(target, name, value))
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop('SANDBOX_STRICT_RUNTIME', None)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = folder / 'project'
        self.project.mkdir()
        (self.project / 'stack.yml').write_text('version: 1\n')
        for args in (['init', '-q', '-b', 'main'], ['add', '.'], ['commit', '-qm', 'source']):
            run_test_process(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'user.name=Fixture',
                              '-c', 'user.email=fixture@example.invalid', '-C', str(self.project), *args],
                             timeout=10, check=True, capture_output=True, text=True)

    def runtime(self, declared, installed='b' * 24):
        self.status = {'installed_runtime_revision': installed, 'local_runtime_revision': 'e' * 24,
            'runtime_revision_state': 'mismatch', 'probe_state': 'complete',
            **_remote._runtime_compatibility_fields('e' * 24, installed, declared, determinate=True)}

    def ssh(self, _remote_record, command, **_options):
        # The one allowed command lists the runtime pins (strict mode reads them).
        request = json.loads(base64.b64decode(shlex.split(command)[-1]))
        if request != {'action': 'list'}:
            self.effects.append(command)
            raise AssertionError('no remote effect')
        return SimpleNamespace(returncode=0, stderr='', stdout=json.dumps(
            {'ok': True, 'action': 'list', 'now': 1, 'pins': []}))

    def control(self, argv):
        if argv == ['job-capabilities']:
            return {'schema_version': 1, 'ok': True, 'target_identity': OWNER.target_identity,
                'ownership_marker': OWNER.ownership_marker, 'runtime_revision': OWNER.runtime_revision,
                'capabilities': [server_cli.CONTRACT, 'job.acceptance-receipt.v1',
                                 'job.source-content.v1', dispatch.STACK_REF_CONTRACT],
                'server_cli_apply_capabilities': [dispatch.SOURCE_BRANCH_CONTRACT, dispatch.NESTED_APPLY_CONTRACT],
                'server_exec_capabilities': [execute.CONTRACT],
                'server_exec_capture_capabilities': ['job.server-cli.capture-artifact.v1']}
        raise AssertionError(f'unexpected control command {argv[0]}')

    def assert_nothing_sent(self):
        self.assertEqual(self.submitted, [])
        self.deploy.assert_not_called()
        self.assertEqual(self.effects, [])
        self.writer.assert_not_called()

    def host(self, *argv, handled=False):
        """The real parser, then the real predispatch. ``(dispatched, output)``.

        With ``handled``, a command that is not sent goes on to the real ``cmd_host``.
        """
        words = ['host', *argv]
        args = host_parser().parse_args(words[1:])
        args.cmd, args._server_cli_argv = 'host', tuple(words)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                done = dispatch.dispatch_host_if_selected(args)
                if done is False and handled:
                    host_commands.cmd_host({}, args)
                return done, output.getvalue()
            except SystemExit as stopped:
                self.assertTrue(stopped.code)
                return None, output.getvalue()


_PARSER = []


def host_parser():
    if not _PARSER:
        _PARSER.append(grammar.installed_host_parser())
    return _PARSER[0]


def recorded_grammar():
    return shapes.read_manifest()['verbs']['server.cli']['grammar']


class JoinedHostActionTests(ProtocolFortyRemote):
    # At least one submitted command for each admitted action.
    def commands(self):
        here = ('--project-dir', str(self.project))
        target = ('--environment', 'dev', *here)
        return (
            ('plan', *target), ('status', *target), ('diagnose', '--name', 'fixture'), ('recover', *target, '--confirm'),
            ('retire-delivery', *target, '--original-request-id', 'r', '--confirm'),
            ('refresh-front-door', *target, '--confirm'),
            ('destroy', *target, '--target', 'fixture/dev', '--confirm'), ('apply', *target, '--confirm', '--allow-record-overwrite'),
            ('stack', 'up', '--template', str(self.project / 'stack.yml'), '--name', 'fixture', '--ttl=3d', '--plan'),
            ('stack', 'sweep', *here), ('stack', '--json', 'reap', *here, '--confirm'),
            ('follow', 'pause', '--name', 'fixture'), ('follow', 'kick', '--name', 'fixture', '--max-wait', '60'),
            ('tailnet-name', 'list', '--server-held', *here))

    def test_joined_host_actions_against_protocol_40_receiver(self):
        sent = []
        for argv in self.commands():
            with self.subTest(argv=argv[:2]):
                self.submitted.clear()
                # Reading the finished job afterwards is another command's contract.
                with mock.patch('sandbox.hosting.host_wait.finish'):
                    _done, output = self.host(*argv, '--remote', 'box')
                self.assertTrue(self.submitted, output)
                (submission,) = self.submitted
                sent.append(list(submission.argv))
                self.assertIsNone(grammar.uncovered(submission.argv))
        self.assertEqual({argv[1] for argv in sent}, server_cli._ADMITTED_HOST_ACTIONS)
        # The options the dispatcher adds itself are part of what is checked.
        for added in ('--server-cli-stack-ref=', '--server-cli-source-branch='):
            self.assertTrue(any(word.startswith(added) for argv in sent for word in argv), added)
        with self.subTest('deployed parser'):
            self.assert_deployed_parser_accepts(sent)

    def deployed_tree(self):
        """The code of the installed commit itself, when this clone has it."""
        found = run_test_process(['git', '-C', str(ROOT), 'cat-file', '-e', DEPLOYED + '^{commit}'],
                                 timeout=10, capture_output=True)
        if found.returncode:
            self.skipTest(f'{DEPLOYED} is not in this clone')
        tree = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        archive = tree / 'tree.tar'
        run_test_process(['git', '-C', str(ROOT), 'archive', '-o', str(archive), DEPLOYED,
                          'sandbox', 'mcp', 'sandbox.yml', 'sandbox_core.py'],
                         timeout=30, check=True, capture_output=True)
        run_test_process(['tar', '-xf', str(archive), '-C', str(tree)], timeout=30, check=True)
        return tree

    def assert_deployed_parser_accepts(self, commands):
        tree = self.deployed_tree()
        program = (
            'import importlib.util, json, sys\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'spec = importlib.util.spec_from_file_location("current_grammar", sys.argv[2])\n'
            'current = importlib.util.module_from_spec(spec); spec.loader.exec_module(current)\n'
            'from sandbox.application import command_selection as selection\n'
            'commands = json.load(sys.stdin)\n'
            'class Parser(BaseException): pass\n'
            'def bound(parser, normalize): raise Parser(parser)\n'
            'selection.bind_cli_command_parser = bound\n'
            'sys.argv = ["sb", "host", "status"]\n'
            'from sandbox import cli\n'
            'try: cli.main()\n'
            'except Parser as found: parser = found.args[0]\n'
            'for argv in commands: parser.parse_args(selection.host_positionals_first(parser, argv))\n'
            'host = selection._subparser(parser, "host")\n'
            'print(json.dumps(current.describe(host, 40)))\n')
        answer = run_test_process(
            [os.sys.executable, '-I', '-c', program, str(tree), str(ROOT / 'sandbox/application/server_cli_grammar.py')],
            timeout=60, capture_output=True, text=True, input=json.dumps(commands),
            env={'HOME': str(tree), 'SANDBOX_HOME': str(tree / 'home')})
        self.assertEqual(answer.returncode, 0, answer.stderr[-2000:])
        self.assertEqual(json.loads(answer.stdout), recorded_grammar())

    def test_inbox_is_refused_before_any_remote_call(self):
        for flag in ('--inbox', '--inb', '--inbo'):
            for action in (('apply', '--confirm'), ('stack', 'up', '--name', 'x'), ('status',), ('exec',)):
                with self.subTest(flag=flag, action=action):
                    done, output = self.host(*action, flag, '--remote', 'box')
                    self.assertIsNone(done)
                    self.assertIn('--inbox is only accepted by `host share`', output)
        self.identity_reads.assert_not_called()
        self.assert_nothing_sent()

    # Commands that ``cmd_host`` refuses from the arguments alone, here and at protocol 40.
    REFUSED = (
        (('apply', '--confirm', '--permanent'), '--permanent is only available with host login-url'),
        (('plan', '--reallocate-loopback-port', '8081'), '--reallocate-loopback-port requires host apply'),
        (('apply', '--confirm', '--prepare', 'true'), 'are only accepted by `host follow`'),
        (('status', '--path', '/x'), 'are only accepted by `host share`'),
        (('plan', '--local-images', 'sha256:' + 'a' * 64), '--local-images is only available with `host apply`'),
        (('apply', '--confirm', '--initializer', 'db'), '--initializer is only available with `host diagnose`'),
        (('apply', '--confirm', '--receipt', 'x'), '--receipt is only available with `host image push-local`'),
        (('apply', 'build-local', '--confirm', '--environment', 'dev'), 'build-local is only available with `host image`'),
        (('destroy', 'push-local', '--target', 'a/dev', '--confirm'), 'push-local is only available with `host image`'),
        (('plan', 'storage-admission', '--environment', 'dev'), 'storage-admission is only available with `host image`'),
        (('apply', 'up', '--confirm', '--environment', 'dev'), 'use `sb host stack up|list|down|ttl|sweep|reap|limits`'),
        (('stack', 'up', '--template', 'x.yml'), 'stack up needs exactly one of --plan or --confirm'),
        (('stack', 'up', '--plan'), 'stack up needs --template'),
        (('stack', 'down', '--name', 'x'), 'stack_confirmation_required: stack down is destructive; pass --confirm'),
        (('stack', 'down', '--name', 'x', '--json'), '"code": "stack_confirmation_required"'),
        (('stack', 'down', '--confirm'), 'stack down needs --name'),
        (('stack', 'reap', '--plan', '--confirm'), 'stack reap needs exactly one of --plan or --confirm'),
        (('follow', 'pause', '--name', 'x', '--missing-ok'), '--missing-ok is only accepted by `host follow remove`'),
        (('stack', 'verify'), 'use `sb host stack up|list|down|ttl|sweep|reap|limits`'),
        (('destroy', '--confirm'), '--target must be <project>/<environment>'),
        (('destroy', '--target', 'fixture', '--confirm', '--json'), '"code": "invalid_target"'),
        (('plan', '--all'), '--all is only valid with `host validate`'),
        (('apply', '--confirm', '--all'), '--all is only valid with `host validate`'),
        (('recover', '--confirm'), 'host recover requires explicit --project-dir and --environment'),
        (('recover', '--confirm', '--all'), 'host recover requires explicit --project-dir and --environment'),
        (('recover', '--confirm', '--json', '--project-dir', '.'), '"error":"host recover requires explicit --environment"'),
        (('retire-delivery', '--confirm'), 'host retire-delivery requires explicit --project-dir and --environment'))

    def test_a_command_the_server_refuses_from_its_arguments_is_never_sent(self):
        # The deployed handler refuses the added one too, after it has read the host.
        for argv, named in (*self.REFUSED,
                            (('stack', 'limits', '--total', '3'), 'changing stack limits needs --confirm')):
            with self.subTest(argv=argv):
                done, output = self.host(*argv, '--remote', 'box', handled=True)
                self.assertIsNone(done, output)
                self.assertIn(named, output)
        self.identity_reads.assert_not_called()
        self.assert_nothing_sent()

    def handler_answers(self, tree, commands, registry=''):
        """``[refused, output]`` of the real CLI in ``tree`` for each ``host`` command."""
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (home / 'home').mkdir()
        (home / 'home' / 'sandbox.local.yml').write_text(registry)
        program = (
            'import contextlib, io, json, sys\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'from sandbox import cli\n'
            'answers = []\n'
            'for argv in json.load(sys.stdin):\n'
            '    sys.argv = ["sb", "host", *argv, "--remote", "box"]\n'
            '    output = io.StringIO()\n'
            '    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):\n'
            '        try: code = cli.main()\n'
            '        except SystemExit as stopped: code = stopped.code\n'
            '    answers.append([bool(code), output.getvalue()])\n'
            'print(json.dumps(answers))\n')
        answer = run_test_process(
            [os.sys.executable, '-I', '-c', program, str(tree)], timeout=60, capture_output=True, text=True,
            cwd=str(self.project), input=json.dumps(commands), env={'HOME': str(home), 'SANDBOX_HOME': str(home / 'home')})
        self.assertEqual(answer.returncode, 0, answer.stderr[-2000:])
        return json.loads(answer.stdout)

    def test_the_installed_handler_refuses_the_same_commands(self):
        """Keeps the shared rules equal to those of the deployed protocol 40 handler."""
        answers = self.handler_answers(self.deployed_tree(), [argv for argv, _named in self.REFUSED])
        for (argv, named), (refused, output) in zip(self.REFUSED, answers, strict=True):
            with self.subTest(argv=argv):
                self.assertTrue(refused)
                self.assertIn(named, output)

    def test_the_installed_handler_reads_the_manifest_before_these_options(self):
        """A bad manifest comes first there and here; with a good one the option is named."""
        tree = self.deployed_tree()
        here = ('--project-dir', str(self.project), '--environment', 'production')
        commands = [('retire-delivery', '--confirm', *here), ('retire-delivery', '--original-request-id', 'r', *here),
                    ('apply', '--confirm', '--local-images', 'latest', *here)]
        manifest = self.project / 'sandbox.hosting.yml'
        (self.project / 'compose.yml').write_text('services:\n  web:\n    image: example.invalid/web:1\n')
        for content, named in (('version: [', None), (_public_acme_manifest(), 'options')):
            manifest.write_text(content)
            deployed, current = (
                self.handler_answers(root, commands, 'remotes: {box: {ssh: deploy@203.0.113.20}}\n') for root in (tree, ROOT))
            for argv, theirs, ours in zip(commands, deployed, current, strict=True):
                with self.subTest(argv=argv[:3], manifest=named):
                    self.assertTrue(theirs[0] and ours[0])
                    self.assertEqual(theirs[1], ours[1])
                    option = '--local-images' if argv[0] == 'apply' else '--confirm' if 'r' in argv else '--original-request-id'
                    (self.assertIn if named else self.assertNotIn)(option, ours[1])

    def test_a_number_that_is_no_disk_limit_keeps_its_own_refusal(self):
        """The action checks that number before it asks for ``--confirm``."""
        for number in ('-1', 'nan', 'inf', '-inf', '1e300'):
            with self.subTest(number=number), mock.patch('sandbox.hosting.host_wait.finish'):
                self.submitted.clear()
                _done, output = self.host('stack', 'limits', f'--min-free-gb={number}', '--json', '--remote', 'box')
                self.assertEqual(len(self.submitted), 1, output)
                self.assertIn(f'--min-free-gb={number}', self.submitted[0].argv)
            here = host_parser().parse_args(['stack', 'limits', f'--min-free-gb={number}', '--here'])
            self.assertIsNone(server_cli_here._refuse_from_arguments(here))
        cases = [{'min_free_gb': -1.0}, {'min_free_gb': -1.0, 'confirm': True}, {'min_free_gb': -1.0, 'total': 3},
                 {'min_free_gb': 0.0}, {'total': 3}, {'min_free_gb': 1e200},
                 *({'min_free_gb': float(word), **more} for word in ('nan', 'inf', '-inf', '1e300')
                   for more in ({}, {'total': 3}, {'confirm': True}))]
        program = (
            'import json, sys\n'
            'from types import SimpleNamespace\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'from sandbox.commands import host_stack\n'
            'host_stack._entry = lambda _name: {}\n'
            'def answer(case):\n'
            '    try: host_stack._limits(SimpleNamespace(remote="box", **case))\n'
            '    except host_stack.StackCommandError as refused: return [refused.code, str(refused)]\n'
            '    except (OverflowError, ValueError) as broken: return [None, type(broken).__name__]\n'
            'print(json.dumps([answer(case) for case in json.load(sys.stdin)]))\n')
        for deployed, tree in ((True, self.deployed_tree()), (False, ROOT)):
            answer = run_test_process(
                [os.sys.executable, '-I', '-c', program, str(tree)], timeout=60, capture_output=True, text=True,
                input=json.dumps(cases), env={'HOME': str(self.project), 'SANDBOX_HOME': str(self.project / 'home')})
            self.assertEqual(answer.returncode, 0, answer.stderr[-2000:])
            for case, (code, text) in zip(cases, json.loads(answer.stdout), strict=True):
                with self.subTest(case=case, deployed=deployed):
                    early = command_options.stack_requirement('limits', SimpleNamespace(**case))
                    refused = command_options.disk_limit_refusal(case.get('min_free_gb', 0))
                    self.assertEqual(early is None, refused is not None or bool(case.get('confirm')))
                    if early:
                        self.assertEqual([code, text], ['stack_confirmation_required', f'{code}: {early}'])
                    elif deployed and not case['min_free_gb'] < 0:
                        # Protocol 40 breaks on such a number, also before it asks for ``--confirm``.
                        self.assertEqual([code, text], [None, 'ValueError' if case['min_free_gb'] !=
                                                        case['min_free_gb'] else 'OverflowError'])
                    else:
                        self.assertEqual([code, text], ['stack_limits_invalid', f'{code}: {refused}'])

    def test_joined_retire_reports_invalid_manifest_before_missing_request_id(self):
        """The server reads the manifest before these options, so it answers for both."""
        here = ('--project-dir', str(self.project), '--environment', 'dev')
        for argv in (('retire-delivery', '--confirm', *here), ('retire-delivery', '--original-request-id', 'r', *here),
                     ('apply', '--confirm', '--local-images', 'latest', *here)):
            with self.subTest(argv=argv[:3]):
                self.submitted.clear()
                with mock.patch('sandbox.hosting.host_wait.finish'):
                    _done, output = self.host(*argv, '--remote', 'box')
                self.assertEqual(len(self.submitted), 1, output)
                self.assertEqual(self.submitted[0].argv[1], argv[0])
        # On one machine the same handler gives that order: the project has no valid manifest.
        self.record['joined'] = False
        done, output = self.host('retire-delivery', '--confirm', *here, '--remote', 'box', handled=True)
        self.assertIsNone(done)
        self.assertNotIn('--original-request-id', output)
        self.assertIn('sandbox.hosting.yml', output)

    def test_a_target_the_server_resolves_first_is_left_to_the_server(self):
        """It answers host_target_unknown before it looks at the other options."""
        with mock.patch('sandbox.hosting.host_wait.finish'):
            _done, output = self.host('retire-delivery', '--name', 'absent', '--confirm', '--json',
                                      '--project-dir', str(self.project), '--remote', 'box')
        (submission,) = self.submitted
        self.assertIn('retire-delivery', submission.argv, output)

    def test_nonjoined_retire_preserves_target_refusal_precedence(self):
        """This machine runs the handler then, so its own order and codes hold."""
        self.record['joined'] = False
        with mock.patch.object(host_commands.hosting, 'load_host_state', return_value={'schema': 1, 'hosts': {}}):
            done, output = self.host('retire-delivery', '--name', 'absent', '--confirm', '--json', '--remote', 'box',
                                     handled=True)
        self.assertIsNone(done)
        self.assertIn('"host_target_unknown"', output)
        self.assert_nothing_sent()

    def test_follow_and_tailnet_timeout_requests_replay_preupgrade_receipt(self):
        """The server accepted ``--timeout`` in these, so a repeated id needs the same command."""
        here = ('--project-dir', str(self.project))
        for action, sent in ((('follow', 'pause', '--name', 'fixture'), ()),
                             (('tailnet-name', 'list', '--server-held', '--json', *here), ('--project-dir', '.'))):
            for limit in (('--timeout', '120'), ('--timeout=120',), ('--timeo', '120')):
                with self.subTest(action=action[0], limit=limit):
                    self.submitted.clear()
                    with mock.patch('sandbox.hosting.host_wait.finish'):
                        _done, output = self.host(*action, *limit, '--remote', 'box')
                    self.assertTrue(self.submitted, output)
                    (submission,) = self.submitted
                    fixed = action[:len(action) - len(sent)]
                    self.assertEqual(submission.argv, ('host', *fixed, *sent, *limit, '--remote', 'box'))
                    self.assertEqual(submission.deadline_seconds, 120)

    def test_follow_and_tailnet_replay_retained_preupgrade_receipt(self):
        """Through the real job ledger, which compares the whole request."""
        here = ('--project-dir', str(self.project))
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        jobs = JobRepository(folder / 'registry.sqlite3')
        self.addCleanup(jobs.close)
        # The command as a controller before this change sent it.
        for request, action, before in (
                ('one', ('follow', 'pause', '--name', 'fixture', '--timeout', '120', '--request-id', 'one'),
                 ('host', 'follow', 'pause', '--name', 'fixture', '--timeout', '120', '--request-id', 'one',
                  '--remote', 'box')),
                ('two', ('tailnet-name', 'list', '--server-held', '--timeout=120', '--request-id', 'two', '--json', *here),
                 ('host', 'tailnet-name', 'list', '--server-held', '--timeout=120', '--request-id', 'two',
                  '--json', '--project-dir', '.', '--remote', 'box'))):
            with self.subTest(action=action[0]):
                self.submitted.clear()
                with mock.patch('sandbox.hosting.host_wait.finish'):
                    _done, output = self.host(*action, '--remote', 'box')
                self.assertTrue(self.submitted, output)
                (submission,) = self.submitted
                self.assertEqual(submission.request_id, request)
                first, replayed = jobs.accept(dataclasses.replace(submission, argv=before))
                self.assertFalse(replayed)
                again, replayed = jobs.accept(submission)
                self.assertEqual((again['job_id'], replayed), (first['job_id'], True))
                with self.assertRaises(RequestIdConflict):
                    jobs.accept(dataclasses.replace(submission, argv=before[:-2]))

    def test_the_job_limit_stays_out_of_the_command_the_server_runs(self):
        """``cmd_host`` accepts --timeout only for image work, so a copy would fail there."""
        here = ('--project-dir', str(self.project))
        for spelling in (('--timeout', '1200'), ('--timeout=1200',), ('--ti', '1200')):
            for action in (('apply', '--environment', 'dev', '--confirm'), ('status', '--environment', 'dev'),
                           ('stack', 'sweep')):
                with self.subTest(spelling=spelling, action=action):
                    self.submitted.clear()
                    with mock.patch('sandbox.hosting.host_wait.finish'):
                        _done, output = self.host(*action, *spelling, *here, '--remote', 'box')
                    self.assertTrue(self.submitted, output)
                    (submission,) = self.submitted
                    self.assertEqual(submission.deadline_seconds, 1200)
                    received = host_parser().parse_args(list(submission.argv)[1:])
                    self.assertIsNone(received.timeout)
                    self.assertEqual(received.project_dir, '.')
                    self.assertEqual(received.remote, 'box')

    def test_an_argument_newer_than_the_minimum_is_refused_before_staging(self):
        """Below the dispatcher too, so the next new flag needs no rule of its own."""
        # An earlier test may have run the CLI in this process, whose parser then
        # refuses some of these words first. Here none is installed.
        self.enterContext(mock.patch.object(command_selection, 'selected_invocation', return_value=None))
        for word, named in (('--inbox', '--inbox'), ('--inb', '--inb'), ('--inbox=1', '--inbox'),
                            ('--future-flag=private-value', '--future-flag')):
            with self.subTest(word=word), self.assertRaises(RemoteProtocolError) as refused:
                server_cli.dispatch_server_cli('box', ['host', 'apply', '--confirm', word],
                    project_dir=str(self.project), request_id='original', timeout_seconds=90)
            error = refused.exception
            self.assertEqual(error.code, 'remote_runtime_revision_mismatch')
            self.assertTrue(error.server_cli_not_submitted)
            self.assertIn(f'does not accept `{named}`', str(error))
            self.assertIn('the remote runtime is older than this controller', str(error))
            self.assertNotIn('private-value', str(error))
        self.assert_nothing_sent()

    def test_a_runtime_that_serves_the_global_rule_gets_the_newer_argument(self):
        self.runtime('41:1')
        server_cli.dispatch_server_cli('box', ['host', 'apply', '--confirm', '--inbox'],
            project_dir=str(self.project), request_id='original', timeout_seconds=90)
        self.assertEqual(self.submitted[0].argv[-1], '--inbox')


class RecordedGrammarTests(unittest.TestCase):
    def test_the_record_belongs_to_the_minimum_and_the_current_parser_still_accepts_it(self):
        """An abbreviation then means the same option here and there."""
        recorded = recorded_grammar()
        self.assertEqual(recorded['protocol'], required_protocol('server.cli'))
        current = grammar.describe(host_parser(), recorded['protocol'])
        self.assertEqual({name: current['options'].get(name) for name in recorded['options']}, recorded['options'])
        self.assertEqual([item['name'] for item in current['positionals']],
                         [item['name'] for item in recorded['positionals']])
        for now, then in zip(current['positionals'], recorded['positionals']):
            self.assertLessEqual(set(then.get('choices', ())), set(now.get('choices', ())))

    def test_every_word_of_the_command_is_checked(self):
        for words in (['--confirm'], ['--conf'], ['--timeout=5'], ['--port', 'web:80', '--port=db:81']):
            self.assertIsNone(grammar.uncovered(['host', 'apply', *words]), words)
        for words in (['--in', 'x'], ['--timeout', 'soon'], ['--lifetime=forever'], ['extra', 'words', 'here'],
                      ['--confirm=yes'], ['--ttl-seconds', '1', '--permanent'], ['--remote'], ['--', 'x']):
            self.assertIsNotNone(grammar.uncovered(['host', 'apply', *words]), words)

    def test_without_a_matching_record_nothing_is_covered(self):
        self.addCleanup(grammar._recorded.cache_clear)
        for minimum in (None, 41):
            grammar._recorded.cache_clear()
            with mock.patch('sandbox.remote_runtime.verdict.required_protocol', return_value=minimum):
                self.assertIn('unavailable', grammar.uncovered(['host', 'status']))

    def test_the_writer_keeps_the_record_until_the_minimum_moves(self):
        kept = {'server.cli': {'since': 40}}
        shapes._record_grammar(kept, {'server.cli': {'grammar': {'protocol': 40, 'own': True}}}, installed=True)
        self.assertEqual(kept['server.cli']['grammar'], {'protocol': 40, 'own': True})
        moved = {'server.cli': {'since': shapes.CONTROL_PROTOCOL_SPOKEN}}
        shapes._record_grammar(moved, {'server.cli': {'grammar': {'protocol': 40}}}, installed=True)
        self.assertEqual(moved['server.cli']['grammar']['protocol'], shapes.CONTROL_PROTOCOL_SPOKEN)
        self.assertIn('--inbox', moved['server.cli']['grammar']['options'])
        unknown = {'server.cli': {'since': 39}}
        shapes._record_grammar(unknown, None, installed=True)
        self.assertNotIn('grammar', unknown['server.cli'])


class JoinedExecTests(ProtocolFortyRemote):
    def setUp(self):
        super().setUp()
        self.reply, self.wire, self.stdin = 'receipt', [], []
        self.proof = None
        self.enterContext(mock.patch('sandbox.services.process.BoundedProcessRunner.run', self.run_ssh))

    def run_ssh(self, argv, **options):
        words = shlex.split(argv[-1])
        self.wire.append(words)
        self.stdin.append(os.read(options['stdin'], 4096))
        selector = json.loads(words[words.index('--server-cli-exec-selector') + 1])
        self.proof = {'server_cli.target_identity': OWNER.target_identity,
            'server_cli.ownership_marker': OWNER.ownership_marker, 'server_cli.runtime_revision': OWNER.runtime_revision,
            'server_cli.remote_name': 'box', 'server_cli.target_selector_digest': selector['selector_digest'],
            'server_cli.exec_service': selector['service'], 'server_cli.exec_target': selector['target'],
            'server_cli.output_contract': selector['output_contract'],
            'server_cli.stdin_sha256': selector['stdin_sha256'], 'server_cli.stdin_size': str(selector['stdin_size']),
            'server_cli.absolute_deadline_at': selector['deadline_at']}
        source = {'commit': snapshot()['source_commit'],
                  'identity': 'sha256:' + hashlib.sha256(snapshot()['source_dir'].encode()).hexdigest()}
        self.job = {'job_id': JOB, 'request_id': words[words.index('--request-id') + 1], 'kind': 'server-cli',
            'target_kind': 'local', 'lifecycle': 'succeeded', 'exit_code': 0,
            'source_commit': source['commit'], 'source_identity': source['identity'],
            'execution_policy_provenance_json': json.dumps(self.proof)}
        receipt = {'ok': True, 'job_id': JOB, 'request_id': self.job['request_id'],
            'selector_digest': selector['selector_digest'], 'source': source,
            'execution_policy': {'provenance': self.proof}}
        lost = self.reply == 'lost'
        return SimpleNamespace(returncode=255 if lost else 0, stdout='' if lost else json.dumps(receipt),
            stderr='', termination_reason=None, stdout_truncated=False, stderr_truncated=False)

    def control(self, argv):
        if '--inspect-host-target' in argv:
            return {'ok': True, **snapshot()}
        if argv[0] == 'job-list':
            return {'ok': True, 'jobs': [self.job]}
        if argv[0] == 'job-status':
            return {'ok': True, **self.job}
        if argv[0] == 'job-output':
            return result_fixture.page(json.dumps(result_fixture.outcome()).encode())
        return super().control(argv)

    def test_joined_exec_protocol_40_round_trip(self):
        from sandbox.application.server_cli_targets import observe_server_cli_target
        data = b'original synthetic stdin'
        decoded = {**result_fixture.outcome(), 'output_encoding': 'artifact-bytes',
                   'stdout_bytes': b'\xff', 'stderr_bytes': b''}
        for mode, contract in (('utf8', 'utf8.v1'), ('artifact', 'artifact.v1')):
            for reply in ('receipt', 'lost'):
                with self.subTest(mode=mode, reply=reply), tempfile.TemporaryFile('w+b') as stdin:
                    self.reply = reply
                    self.wire.clear()
                    self.stdin.clear()
                    stdin.write(data)
                    stdin.seek(0)
                    target = observe_server_cli_target('box', name='fixture')
                    self.assertEqual(target, snapshot())
                    submit = lambda: execute.submit_server_cli_exec('box', snapshot=target, service='wordpress',
                        argv=['cat'], stdin_fd=stdin.fileno(), request_id='original-exec', timeout_seconds=30,
                        output_mode=mode)
                    if reply == 'receipt':
                        receipt = submit()
                    else:
                        with self.assertRaises(execute.ServerCLIExecAcceptanceUnknown) as unknown:
                            submit()
                        receipt = execute.recover_server_cli_exec_acceptance('box', unknown.exception)
                    self.assertEqual(receipt['job_id'], JOB)
                    self.assertEqual(len(self.wire), 1, 'a lost receipt never submits again')
                    self.assertEqual(self.stdin, [data])
                    self.assertEqual(self.wire[0][1:4], ['job-start', '--local', '--server-cli'])
                    self.assertEqual(self.proof['server_cli.output_contract'], contract)
                    with mock.patch('sandbox.application.server_cli_capture.read_server_cli_capture',
                                    return_value=decoded) as capture:
                        read = execute.read_server_cli_exec_result('box', receipt)
                    self.assertEqual(capture.called, mode == 'artifact')
                    self.assertEqual(read['result'], decoded if capture.called else result_fixture.outcome())
        self.deploy.assert_not_called()
        self.assertEqual(self.effects, [])


class ExcludedEntrypointTests(ProtocolFortyRemote):
    def refused_identity(self, call):
        with self.assertRaises(RemoteProtocolError) as refused:
            call()
        self.assertEqual(refused.exception.code, 'remote_runtime_revision_mismatch')

    def printed(self, call):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), \
                self.assertRaises(SystemExit) as stopped:
            call()
        self.assertTrue(stopped.exception.code)
        return output.getvalue()

    def test_protocol_40_excluded_entrypoints_send_no_mutation(self):
        apply = ('apply', '--project-dir', str(self.project), '--environment', 'dev', '--confirm', '--remote', 'box')
        with self.subTest('strict'), mock.patch.dict(os.environ, SANDBOX_STRICT_RUNTIME='1'):
            done, output = self.host(*apply)
            self.assertIsNone(done)
            self.assertIn('strict runtime mode', output)
        self.assert_nothing_sent()

        with self.subTest('protocol 39'):
            self.runtime('39:1')
            done, output = self.host(*apply)
            self.assertIsNone(done)
            self.assertIn('remote_runtime_revision_mismatch', output)
            self.refused_identity(lambda: execute.submit_server_cli_exec('box', snapshot=snapshot(),
                service='wordpress', argv=['cat'], stdin_fd=0, request_id='original-exec', timeout_seconds=30))
            self.runtime('40:1')
        self.assert_nothing_sent()

        with self.subTest('host memory'):
            self.refused_identity(lambda: context.host_memory_plan('box'))

        with self.subTest('recovery'):
            self.refused_identity(lambda: host_commands._authenticated_machine_identity('box'))
            with self.assertRaises(Exception) as refused, \
                    mock.patch.object(_remote, 'registered_remote_lock', lambda *a, **k: contextlib.nullcontext()), \
                    mock.patch.object(_remote, 'resolve_sandbox_home', return_value='/srv/sandbox'), \
                    mock.patch.object(host_commands, '_registered_host_identity', return_value='host'):
                with host_commands._registered_recovery_authority({}, 'box',
                        {'evidence': {'host_identity': 'host', 'machine_identity': OWNER.target_identity}}, {}):
                    self.fail('recovery started')
            self.assertEqual(getattr(refused.exception, 'code', None), 'remote_runtime_revision_mismatch')

        with self.subTest('push-local'):
            args = SimpleNamespace(confirm=True, remote='box', receipt=str(self.project / 'receipt.json'),
                                   timeout=None, artifact_timeout=None, upload_streams=None, json=True)
            with mock.patch.object(_remote, 'registered_remote_lock', lambda *a, **k: contextlib.nullcontext()), \
                    mock.patch('sandbox.transports.remote_local_images._entry', return_value=self.record), \
                    mock.patch('sandbox.readiness.gate.require_ready'), \
                    mock.patch.object(_remote, 'resolve_sandbox_home', return_value='/srv/sandbox'), \
                    mock.patch('sandbox.transports.remote_local_images.push_receipt',
                               side_effect=AssertionError('no transfer')):
                output = self.printed(lambda: host_commands._cmd_host_image_push_local(args))
            self.assertIn('remote_runtime_revision_mismatch', output)

        with self.subTest('secrets'):
            from sandbox.secrets.remote_metadata import dispatch_remote_metadata
            args = SimpleNamespace(action='source-info', remote='box', request_id='original', timeout=60,
                target_project_dir=None, source='fixture', exact_size=False, project_dir=str(self.project), json=True)
            self.assertIn('remote_runtime_revision_mismatch', self.printed(lambda: dispatch_remote_metadata(args)))

        with self.subTest('preview'):
            from sandbox.commands.preview_server import dispatch_preview_if_selected
            args = SimpleNamespace(action='list', remote='box', request_id=None, confirm=False, name=None, json=True,
                project_dir=str(self.project), _server_cli_argv=('preview', 'list', '--remote', 'box'))
            self.assertIn('remote_runtime_revision_mismatch', self.printed(lambda: dispatch_preview_if_selected(args)))
        self.assert_nothing_sent()

        with self.subTest('not joined'):
            # The controller writes this host itself, under the global rule.
            self.record['joined'] = False
            self.record['control_access'] = 'https'
            self.assertEqual(self.host(*apply), (False, ''))
            self.refused_identity(lambda: host_commands._authenticated_machine_identity('box'))
        self.assert_nothing_sent()


class ServiceStatusTests(ProtocolFortyRemote):
    def service_status(self, as_json):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), mock.patch.object(remote_commands, '_pin_listing', return_value={}):
            remote_commands._cmd_service(SimpleNamespace(name='status', ssh_url='box', confirm=False), as_json)
        return output.getvalue()

    def test_service_status_mismatch_cli_and_writes(self):
        self.identity_reads.return_value = evidence(revision='d' * 24)
        for declared in ('40:1', '39:1'):
            with self.subTest(declared=declared):
                self.runtime(declared, installed='d' * 24)
                payload = json.loads(self.service_status(True))
                self.assertTrue(payload['ok'])
                self.assertEqual(payload['data']['compatibility']['state'], 'protocol_newer')
                self.assertEqual(payload['data']['installed_runtime_revision'], 'd' * 24)
                text = self.service_status(False)
                self.assertTrue(text.startswith('remote service box: observed\n'))
                self.assertIn('the remote runtime is older than this controller', text)
                self.assertIn('control protocol ' + declared[:2], text)
                self.assertIn('d' * 12, text)
        self.assert_nothing_sent()

    def test_text_status_of_a_served_runtime_stays_one_line(self):
        self.runtime('41:1')
        self.assertEqual(self.service_status(False), 'remote service box: observed\n')
        self.assert_nothing_sent()


if __name__ == '__main__':
    unittest.main()
