"""One sb process keeps one private Tailnet connection and never sends a command twice."""
import os
from pathlib import Path
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from sandbox.core import _remote as remote
from sandbox.core import _ssh_connection as connection

RECORD = {'ssh': 'deploy@203.0.113.20', 'joined': True, 'control_transport': 'tailscale',
          'tailscale_host': '100.64.0.20'}
HARDENING = ('/dev/null', 'IdentityAgent=none', 'IdentitiesOnly=yes', 'PubkeyAuthentication=no',
             'PasswordAuthentication=no', 'KbdInteractiveAuthentication=no', 'PreferredAuthentications=none',
             'ProxyJump=none', 'BatchMode=yes', 'ServerAliveInterval=10')


def option(args, name):
    values = [arg.partition('=')[2] for arg in args if arg.startswith(name + '=')]
    assert len(values) == 1, (name, args)
    return values[0]


class PrivateConnectionTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='c', dir='/tmp')).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.masters, self.calls = {}, []
        connection._forget()
        self.addCleanup(connection._forget)
        self.addCleanup(lambda: [item.close() for item in self.masters.values()])
        for patch in (mock.patch.object(remote, '_ssh_control_dir', return_value=self.root),
                      mock.patch.object(subprocess, 'run', self.fake_run)):
            patch.start()
            self.addCleanup(patch.stop)
        self.during = lambda args: None
        self.returncode = 0
        self.stalled = False

    def fake_run(self, args, **kwargs):
        """OpenSSH as far as it matters here: an opener leaves a listening socket."""
        self.calls.append(args)
        if '-O' in args:
            path = option(args, 'ControlPath')
            if self.stalled:
                raise subprocess.TimeoutExpired(args, kwargs['timeout'])
            if args[args.index('-O') + 1] == 'check':
                return SimpleNamespace(returncode=0 if path in self.masters else 255)
            master = self.masters.pop(path, None)
            if master is not None:
                master.close()
            return SimpleNamespace(returncode=0)
        self.during(args)
        if 'ControlMaster=auto' in args and self.returncode != 255:
            self.masters[option(args, 'ControlPath')] = master = socket.socket(socket.AF_UNIX)
            master.bind(option(args, 'ControlPath'))
            master.listen(20)
        return SimpleNamespace(returncode=self.returncode, stdout='', stderr='')

    def run_one(self, command='true'):
        before = len(self.calls)
        remote.ssh_run(RECORD, command)
        return [args for args in self.calls[before:] if '-O' not in args][0]

    def assert_alone(self, args):
        self.assertIn('ProxyCommand=none', args)
        self.assertIn('ControlMaster=no', args)
        self.assertIn('ControlPath=none', args)

    def test_later_commands_use_the_first_ones_connection_and_may_not_connect(self):
        first, second = self.run_one(), self.run_one()
        remote.scp_run(RECORD, '/synthetic/file', '/synthetic/remote')
        scp = self.calls[-1]
        with remote._ssh_session(RECORD) as session:
            git = shlex.split(remote.git_ssh_command(RECORD, **session))
        path = option(first, 'ControlPath')
        self.assertIn('ControlMaster=auto', first)
        self.assertIn('ProxyCommand=none', first)
        self.assertEqual(option(first, 'ControlPersist'), str(connection.IDLE_SECONDS))
        for args in (second, scp, git):
            self.assertEqual(option(args, 'ControlPath'), path)
            self.assertIn('ControlMaster=no', args)
            self.assertIn('ProxyCommand=false', args)
        for args in (first, second, scp, git):
            for hardening in HARDENING:
                self.assertIn(hardening, args)
            self.assertNotIn('203.0.113.20', ' '.join(args))

    def test_socket_is_in_a_new_private_directory(self):
        path = Path(option(self.run_one(), 'ControlPath'))
        self.assertEqual(path.parent.parent, self.root)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        connection._forget()  # What another process knows: nothing.
        other = option(self.run_one(), 'ControlPath')
        self.assertNotEqual(other, str(path))

    def test_forked_child_does_not_use_the_parents_connection(self):
        self.run_one()
        child = os.fork()
        if child == 0:
            os._exit(0 if not connection._current and not connection._retired else 1)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), 0)
        self.assertTrue(connection._current)

    def test_policy_is_evaluated_again_after_the_age_limit(self):
        old = option(self.run_one(), 'ControlPath')
        for clock in ('monotonic', 'time'):
            with self.subTest(clock=clock):
                now = getattr(connection.time, clock)()
                with mock.patch.object(connection.time, clock, return_value=now + connection.MAX_AGE_SECONDS):
                    args = self.run_one()
                self.assertIn('ControlMaster=auto', args)
                self.assertNotEqual(option(args, 'ControlPath'), old)
                self.assertFalse(os.path.exists(os.path.dirname(old)))
                old = option(args, 'ControlPath')

    def test_connection_near_its_idle_end_is_not_used(self):
        self.assertLess(connection.REUSE_IDLE_SECONDS, connection.IDLE_SECONDS)
        self.run_one()
        now = connection.time.monotonic()
        with mock.patch.object(connection.time, 'monotonic', return_value=now + connection.REUSE_IDLE_SECONDS):
            self.assertIn('ControlMaster=auto', self.run_one())

    def test_lost_connection_is_replaced_before_the_command_is_sent(self):
        path = option(self.run_one(), 'ControlPath')
        self.masters.pop(path).close()
        args = self.run_one()
        self.assertIn('ControlMaster=auto', args)
        self.assertNotEqual(option(args, 'ControlPath'), path)

    def test_command_does_not_go_to_a_master_that_accepts_but_does_not_answer(self):
        path = option(self.run_one(), 'ControlPath')
        self.stalled = True  # Its socket still accepts connections.
        args = self.run_one('effect')
        self.assertNotEqual(option(args, 'ControlPath'), path)
        self.assertIn('ProxyCommand=none', args)
        self.assertEqual([call for call in self.calls if call[-1] == 'effect'], [args])
        self.stalled = False
        self.assertEqual(option(self.run_one(), 'ControlPath'), option(args, 'ControlPath'))
        connection.close()
        self.assertFalse(any('exit' in call and option(call, 'ControlPath') == path for call in self.calls))

    def test_failed_check_keeps_the_socket_until_the_last_lease_on_it_ends(self):
        path = option(self.run_one(), 'ControlPath')
        with remote._ssh_session(RECORD) as first:  # Has the path, has not connected yet.
            self.stalled = True
            self.assertNotEqual(option(self.run_one(), 'ControlPath'), path)
            self.stalled = False
            self.assertNotEqual(option(self.run_one(), 'ControlPath'), path)
            self.assertEqual(option(remote.ssh_command_args(RECORD, 'true', **first), 'ControlPath'), path)
            self.assertTrue(os.path.exists(path))
        self.assertFalse(os.path.exists(os.path.dirname(path)))
        connection.close()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_scp_uses_an_open_connection_but_never_reserves_one(self):
        remote.scp_run(RECORD, '/synthetic/file', '/synthetic/remote')
        self.assert_alone(self.calls[-1])
        self.assertEqual((connection._current, list(self.root.iterdir())), ({}, []))
        path = option(self.run_one(), 'ControlPath')
        remote.scp_run(RECORD, '/synthetic/file', '/synthetic/remote')
        self.assertEqual(option(self.calls[-1], 'ControlPath'), path)

    def test_failed_command_is_sent_once(self):
        self.returncode = 255
        self.run_one('effect')
        self.assertEqual(len(self.calls), 1)
        self.returncode = 0
        self.run_one()
        self.returncode = 255
        self.run_one('effect again')
        self.assertEqual([args[-1] for args in self.calls].count('effect again'), 1)

    def test_master_check_and_command_share_one_deadline(self):
        path = option(self.run_one(), 'ControlPath')
        for elapsed in (.75, 1):
            with self.subTest(check_seconds=elapsed):
                now = connection.time.monotonic()
                deadline = now + 1
                timeouts = []

                def run(args, **kwargs):
                    nonlocal now
                    timeouts.append(kwargs['timeout'])
                    if '-O' in args:
                        now += elapsed
                    return self.fake_run(args, **kwargs)

                with mock.patch.object(connection.time, 'monotonic', lambda: now), \
                        mock.patch.object(subprocess, 'run', run):
                    if elapsed == 1:
                        with self.assertRaises(subprocess.TimeoutExpired):
                            remote.ssh_run(RECORD, 'bounded', deadline=deadline)
                        self.assertEqual(timeouts, [1])
                    else:
                        remote.ssh_run(RECORD, 'bounded', deadline=deadline)
                        self.assertEqual(timeouts, [1, .25])
                        self.assertEqual(option(self.calls[-1], 'ControlPath'), path)

    def test_command_started_during_the_login_connects_alone(self):
        seen = []

        def during(args):
            if 'ControlMaster=auto' in args:
                thread = threading.Thread(target=lambda: seen.append(self.run_one()))
                thread.start()
                thread.join(5)
        self.during = during
        self.run_one()
        self.assertEqual(len(seen), 1)
        self.assert_alone(seen[0])

    def test_more_commands_than_sessions_connect_alone(self):
        self.run_one()
        leases = [connection.lease(self.root, 'deploy@100.64.0.20') for _ in range(connection.MAX_SESSIONS)]
        self.assertTrue(all(item.__enter__() is not None for item in leases))
        self.assert_alone(self.run_one())
        for item in leases:
            item.__exit__(None, None, None)
        self.assertIn('ProxyCommand=false', self.run_one())

    def test_unusable_directory_means_todays_single_connection(self):
        long = self.root / ('x' * 100)
        long.mkdir(mode=0o700)
        shared = self.root / 'shared'
        shared.mkdir()
        shared.chmod(0o755)
        spaced = self.root / 'a b'
        spaced.mkdir(mode=0o700)
        link = self.root / 'link'
        link.symlink_to(self.root)
        for root in (long, shared, spaced, link):
            with self.subTest(root=root.name), \
                    mock.patch.object(remote, '_ensure_ssh_control_dir'), \
                    mock.patch.object(remote, '_ssh_control_dir', return_value=root):
                self.assert_alone(self.run_one())
                self.assertEqual([item for item in root.iterdir() if item.name.startswith('p-')], [])

    def test_streams_and_explicitly_unshared_commands_keep_their_own_connection(self):
        self.run_one()
        self.assert_alone(remote.ssh_command_args(RECORD, 'true', multiplex=False))
        with mock.patch.object(subprocess, 'Popen', side_effect=OSError('stop here')) as popen:
            with self.assertRaises(OSError):
                remote.ssh_stream(RECORD, 'true', timeout=1)
        self.assert_alone(popen.call_args.args[0])

    def test_exit_closes_the_connection_and_removes_its_directory(self):
        path = option(self.run_one(), 'ControlPath')
        connection.close()
        self.assertEqual(self.calls[-1][-3:-1], ['-O', 'exit'])
        self.assertIn('/dev/null', self.calls[-1])
        self.assertEqual(option(self.calls[-1], 'ControlPath'), path)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_connection_in_use_is_not_closed_under_its_command(self):
        self.run_one()
        with connection.lease(self.root, 'deploy@100.64.0.20'):
            connection.close()
            self.assertFalse(any('exit' in args for args in self.calls))

    def test_leftover_directory_of_a_killed_process_is_removed_later(self):
        for name, age in (('p-old', 2 * connection._LEFTOVER_SECONDS), ('p-new', 0), ('cm-other', 10 ** 6)):
            (self.root / name).mkdir(mode=0o700)
            then = connection.time.time() - age
            os.utime(self.root / name, (then, then))
        self.run_one()
        names = {item.name for item in self.root.iterdir()}
        self.assertNotIn('p-old', names)
        self.assertLessEqual({'p-new', 'cm-other'}, names)


@unittest.skipUnless(shutil.which('ssh'), 'needs the OpenSSH client')
class RealClientTest(unittest.TestCase):
    def test_openssh_does_not_connect_when_the_shared_connection_is_gone(self):
        control = connection.Control('/tmp/no-such-directory/m', opens=False)
        args = remote.ssh_command_args(RECORD, 'true', control=control)
        # -v names every connection attempt; the proxy "false" is the only one.
        result = subprocess.run([args[0], '-v', *args[1:]], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=20, check=False)
        self.assertEqual(result.returncode, 255)
        self.assertIn('Executing proxy command: exec false', result.stderr)
        self.assertNotIn('Connecting to', result.stderr)


if __name__ == '__main__':
    unittest.main()
