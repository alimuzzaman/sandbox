"""One $SANDBOX_HOME lookup per remote command: a re-entrant
``remote_home_cache()`` around deploy, host, host stack and job commands."""
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import sandbox.core._remote as remote
import sandbox.commands.deploy as deploy_cmd
import sandbox.commands.host_stack as host_stack
import sandbox.commands.hosting as hosting_cmd
import sandbox.commands.jobs_runtime as jobs_runtime
import sandbox.resources.storage_floor as storage_floor

HOME = "/home/deploy/sandbox"
REMOTE_A = {"ssh": "deploy@203.0.113.10"}
REMOTE_B = {"ssh": "deploy@203.0.113.11"}
HOME_COMMAND = "echo ${SANDBOX_HOME:-$HOME/sandbox}"


class _Ssh:
    """Fake ssh_run: answers the home lookup, succeeds for everything else."""

    def __init__(self):
        self.commands = []

    def __call__(self, _remote, command, **_kwargs):
        self.commands.append(command)
        if command == HOME_COMMAND:
            return subprocess.CompletedProcess(["ssh"], 0, HOME + "\n", "")
        return subprocess.CompletedProcess(["ssh"], 0, "", "")

    @property
    def lookups(self) -> int:
        return self.commands.count(HOME_COMMAND)


def _helpers(remote_entry, project_root):
    """Every helper that needs the remote home, each called once."""
    return [remote.remote_sb_path(remote_entry),
            remote.deploy_target_path(remote_entry, project_root),
            remote.resolve_sandbox_home(remote_entry)]


class TestReentrantHomeCache(unittest.TestCase):
    def test_nested_blocks_share_one_cache(self):
        ssh = _Ssh()
        with patch.object(remote, "ssh_run", side_effect=ssh):
            with remote.remote_home_cache():
                outer = remote._HOME_CACHE.get()
                remote.resolve_sandbox_home(REMOTE_A)
                with remote.remote_home_cache():
                    self.assertIs(remote._HOME_CACHE.get(), outer)
                    remote.resolve_sandbox_home(REMOTE_A)
                    remote.resolve_sandbox_home(REMOTE_B)
                self.assertIs(remote._HOME_CACHE.get(), outer)
                self.assertEqual(len(outer), 2)
                remote.resolve_sandbox_home(REMOTE_A)
                remote.resolve_sandbox_home(REMOTE_B)
        self.assertEqual(ssh.lookups, 2)

    def test_leaving_the_outer_block_clears_the_cache(self):
        ssh = _Ssh()
        with patch.object(remote, "ssh_run", side_effect=ssh):
            with remote.remote_home_cache():
                with remote.remote_home_cache():
                    remote.resolve_sandbox_home(REMOTE_A)
            self.assertIsNone(remote._HOME_CACHE.get())
            remote.resolve_sandbox_home(REMOTE_A)
            with remote.remote_home_cache():
                remote.resolve_sandbox_home(REMOTE_A)
        self.assertEqual(ssh.lookups, 3)

    def test_an_exception_inside_a_nested_block_keeps_the_outer_cache(self):
        ssh = _Ssh()
        with patch.object(remote, "ssh_run", side_effect=ssh):
            with remote.remote_home_cache():
                remote.resolve_sandbox_home(REMOTE_A)
                with self.assertRaises(KeyError):
                    with remote.remote_home_cache():
                        raise KeyError("boom")
                remote.resolve_sandbox_home(REMOTE_A)
            self.assertIsNone(remote._HOME_CACHE.get())
        self.assertEqual(ssh.lookups, 1)


class TestDeployExactWorkingTree(unittest.TestCase):
    def run_deploy(self, ssh):
        seen = {}

        def floor(remote_entry, target, **_kwargs):
            seen["floor_target"] = target
            seen["floor_sb"] = remote.remote_sb_path(remote_entry)
            return {"ok": True}

        def update(remote_entry, target, sha, *, content_receipt, **_kwargs):
            seen["update_helpers"] = _helpers(remote_entry, root)
            content_receipt["content_digest"] = "sha256:content"
            return 0

        with tempfile.TemporaryDirectory() as root, \
                patch.object(remote, "ssh_run", side_effect=ssh), \
                patch.object(remote, "capture_uncommitted", return_value=("", [])), \
                patch.object(remote, "snapshot_dirty_overlay", return_value={"digest": "d"}), \
                patch.object(remote, "current_branch", return_value="main"), \
                patch.object(remote, "remote_network_capacity_admission",
                             return_value={"ok": True}), \
                patch.object(storage_floor, "remote_storage_floor_admission",
                             side_effect=floor), \
                patch.object(remote, "push_commits", return_value="a" * 40), \
                patch.object(remote, "update_target_to", side_effect=update):
            result = remote.deploy_exact_working_tree(
                {**REMOTE_A, "storage_floor_gb": 5}, root)
        return result, seen

    def test_one_home_lookup_for_floor_repo_and_update(self):
        ssh = _Ssh()
        result, seen = self.run_deploy(ssh)
        self.assertEqual(ssh.lookups, 1)
        self.assertTrue(result["target_path"].startswith(HOME + "/deploy-src/"))
        self.assertEqual(seen["floor_target"], result["target_path"])
        self.assertEqual(seen["floor_sb"], HOME + "/sb-src/sb")
        self.assertEqual(seen["update_helpers"][1], result["target_path"])
        # ensure_deploy_repo still prepares the repo in its own session.
        self.assertEqual(sum("git init" in c for c in ssh.commands), 1)

    def test_each_deploy_asks_again(self):
        ssh = _Ssh()
        self.run_deploy(ssh)
        self.run_deploy(ssh)
        self.assertEqual(ssh.lookups, 2)

    def test_a_caller_cache_is_reused(self):
        ssh = _Ssh()
        with patch.object(remote, "ssh_run", side_effect=ssh), remote.remote_home_cache():
            remote.resolve_sandbox_home(REMOTE_A)
            self.run_deploy(ssh)
            remote.remote_sb_path(REMOTE_A)
        self.assertEqual(ssh.lookups, 1)


class TestCommandEntryPoints(unittest.TestCase):
    def helper_command(self, ssh, sink):
        def command(*_args, **_kwargs):
            sink.extend(_helpers(REMOTE_A, "/tmp/project"))
            sink.extend(_helpers(REMOTE_A, "/tmp/project"))
            return {"mode": "list"}
        return command

    def assert_one_lookup_per_invocation(self, invoke, target_module, target_name):
        ssh = _Ssh()
        sink = []
        with patch.object(remote, "ssh_run", side_effect=ssh), \
                patch.object(target_module, target_name,
                             side_effect=self.helper_command(ssh, sink)):
            invoke()
            self.assertEqual(ssh.lookups, 1)
            invoke()
            self.assertEqual(ssh.lookups, 2)
        self.assertIn(HOME + "/sb-src/sb", sink)
        self.assertIsNone(remote._HOME_CACHE.get())

    def test_deploy(self):
        args = SimpleNamespace(ensure=False, expose=False, remote="r1")
        self.assert_one_lookup_per_invocation(
            lambda: deploy_cmd.cmd_deploy({}, args), deploy_cmd, "_cmd_deploy")

    def test_host(self):
        self.assert_one_lookup_per_invocation(
            lambda: hosting_cmd.cmd_host({}, SimpleNamespace()), hosting_cmd, "_cmd_host")

    def test_host_stack(self):
        args = SimpleNamespace(stack_action="list", json=True)
        with patch.object(host_stack, "_emit"), \
                patch.object(host_stack, "_render_text", return_value=""):
            self.assert_one_lookup_per_invocation(
                lambda: host_stack.cmd_host_stack(args), host_stack, "_list")

    def test_job_commands_are_wrapped(self):
        names = ("cmd_job_start", "cmd_job_status", "cmd_job_output", "cmd_job_list",
                 "cmd_job_cancel", "cmd_job_retry", "cmd_job_cleanup", "cmd_job_metrics",
                 "cmd_job_artifacts", "cmd_job_artifact_get", "cmd_job_reconcile",
                 "cmd_declared_test_plan", "cmd_job_matrix")
        for name in names:
            with self.subTest(name=name):
                self.assertTrue(hasattr(getattr(jobs_runtime, name), "__wrapped__"))
                self.assertEqual(getattr(jobs_runtime, name).__name__, name)

    def test_job_command(self):
        ssh = _Ssh()
        sink = []

        def command(_cfg, _args):
            sink.extend(_helpers(REMOTE_A, "/tmp/project"))
            sink.extend(_helpers(REMOTE_B, "/tmp/project"))
            sink.extend(_helpers(REMOTE_A, "/tmp/project"))
            return "done"

        wrapped = jobs_runtime._remote_home_cached(command)
        with patch.object(remote, "ssh_run", side_effect=ssh):
            self.assertEqual(wrapped({}, SimpleNamespace()), "done")
            self.assertEqual(ssh.lookups, 2)
            wrapped({}, SimpleNamespace())
            self.assertEqual(ssh.lookups, 4)
        self.assertIsNone(remote._HOME_CACHE.get())


if __name__ == "__main__":
    unittest.main()
