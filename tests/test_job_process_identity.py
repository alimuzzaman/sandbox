import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class ProcessIdentityTests(unittest.TestCase):
    def test_linux_identity_uses_boot_id_pid_start_ticks_and_nonce_hash(self):
        from sandbox.jobs.process import capture_process_identity

        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            (proc / "sys/kernel/random").mkdir(parents=True)
            (proc / "sys/kernel/random/boot_id").write_text("boot-1\n")
            (proc / "42").mkdir()
            # Field 22 is process start time; comm may contain spaces/parentheses.
            (proc / "42/stat").write_text("42 (test worker) S " + " ".join(["0"] * 18) + " 987 0\n")
            identity = capture_process_identity(42, nonce="launch-secret", proc_root=proc)
        self.assertEqual(identity.host_boot_id, "boot-1")
        self.assertEqual(identity.start_identity, "987")
        self.assertNotEqual(identity.nonce_hash, "launch-secret")

    def test_pid_reuse_and_boot_change_do_not_verify(self):
        from sandbox.jobs.process import ProcessIdentity, verify_process_identity

        expected = ProcessIdentity("boot-a", 42, "100", "hash")
        self.assertTrue(verify_process_identity(expected, expected))
        self.assertFalse(verify_process_identity(expected, ProcessIdentity("boot-a", 42, "101", "hash")))
        self.assertFalse(verify_process_identity(expected, ProcessIdentity("boot-b", 42, "100", "hash")))
        self.assertFalse(verify_process_identity(expected, None))

    def test_process_group_signal_requires_verified_identity(self):
        from sandbox.jobs.process import ProcessIdentity, signal_owned_process_group

        expected = ProcessIdentity("boot", 42, "100", "hash", process_group_id=42)
        with mock.patch("sandbox.jobs.process.capture_process_identity", return_value=None), \
             mock.patch("sandbox.jobs.process.os.killpg") as killpg:
            self.assertFalse(signal_owned_process_group(expected, 15))
            killpg.assert_not_called()
        with mock.patch("sandbox.jobs.process.capture_process_identity", return_value=expected), \
             mock.patch("sandbox.jobs.process.os.killpg") as killpg:
            self.assertTrue(signal_owned_process_group(expected, 15))
            killpg.assert_called_once_with(42, 15)

    def test_a_refused_group_signal_is_an_exit_race_only_when_no_member_is_alive(self):
        from sandbox.jobs import process

        with mock.patch.object(process.platform, "system", return_value="Darwin") as system, \
             mock.patch.object(process, "GROUP_END_PROOF_SECONDS", 0), \
             mock.patch.object(process.os, "killpg", side_effect=PermissionError) as killpg, \
             mock.patch.object(process, "group_members") as members:
            for ended in ([(42, "Z+")], [(42, "Z"), (43, "Zs")], []):
                members.return_value = ended
                self.assertFalse(process.signal_process_group(42, 15))
            members.return_value = [(42, "Z"), (43, "S")]
            with self.assertRaises(PermissionError):
                process.signal_process_group(42, 15)
            members.side_effect = subprocess.TimeoutExpired(["ps"], 2)
            with self.assertRaises(PermissionError):
                process.signal_process_group(42, 15)
            self.assertEqual(killpg.call_count, 5)
            members.side_effect, members.return_value = None, []
            system.return_value = "Linux"
            with self.assertRaises(PermissionError):
                process.signal_process_group(42, 15)

    def test_signalling_a_group_whose_unreaped_leader_exited_is_not_an_error(self):
        from sandbox.jobs import process

        child = subprocess.Popen([sys.executable, "-c", ""], start_new_session=True)
        try:
            os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
            process.signal_process_group(child.pid, 15)
        finally:
            child.wait()
        self.assertFalse(process.signal_process_group(child.pid, 15))

    def test_recorded_work_is_gone_only_with_complete_evidence(self):
        from sandbox.jobs.process import recorded_work_ceased

        boot, other = ("11111111-2222-3333-4444-555555555555", "22222222-3333-4444-5555-666666666666")
        recorded = {"host_boot_id": boot, "supervisor_pid": 41, "child_pid": 42, "child_pgid": 42}

        def proof(process=recorded, descendants=(43,), *, now=boot, group=ProcessLookupError, alive=()):
            with mock.patch("sandbox.jobs.process._boot_id", return_value=now), \
                 mock.patch("sandbox.jobs.process.os.killpg", side_effect=group), \
                 mock.patch("sandbox.jobs.process.process_absence_proven",
                            side_effect=lambda pid: pid not in alive):
                return recorded_work_ceased(process, list(descendants))

        self.assertEqual(proof()["recorded_pids"], [41, 42, 43])
        self.assertEqual(proof(now=other, alive=(41, 42, 43), descendants=(None,)),
                         {"boot_id": other, "boot_changed": True})
        for name, unproven in (
                ("live supervisor", proof(alive=(41,))), ("live descendant", proof(alive=(43,))),
                ("live group", proof(group=None)), ("denied group", proof(group=PermissionError)),
                ("unknown descendant", proof(descendants=(None,))), ("unreadable boot", proof(now=None)),
                ("legacy boot", proof({**recorded, "host_boot_id": "host-name"})),
                ("no group", proof({**recorded, "child_pgid": None})),
                ("no child", proof({**recorded, "child_pid": None})), ("no record", proof({}))):
            with self.subTest(name):
                self.assertIsNone(unproven)


if __name__ == "__main__":
    unittest.main()
