"""Controller sharing proof and physical-lease contracts; all transport is synthetic."""
import contextlib
import datetime
import json
import shlex
import subprocess
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.hosting import login_service as login, target_lease
from sandbox.hosting.owner_share_record import digest, target_digest
from sandbox.hosting.share import ShareRefusal, attempts as ledger, controller, fanout
from sandbox.hosting.share import attempts as ledger


class ControllerShareTests(unittest.TestCase):
    def setUp(self):
        self.target = ledger.Target("fixture", "site", "dev")
        self.entry = {"provisioned": True}
        self.cleanup = ledger.CleanupDescriptor("share.example.test",
            ledger.RuntimeIdentity("runtime_fingerprint", "a" * 64),
            ledger.ComposeCleanup("sandbox-host-site-dev", ("/srv/fixture/deploy-src/hosts/site/compose.yml",),
                "/srv/fixture/runtime/hosts/site/dev/compose.override.yml",
                "/srv/fixture/runtime/hosts/site/dev/environment.env"))
        self.services = controller.Services(self.cleanup.identity, "b" * 64, None)
        self.physical = controller.Ownership([(self.target, self.entry, {})])
        self.declaration = {"enabled_until": (datetime.date.today() + datetime.timedelta(days=2)).isoformat(),
            "session_ttl_seconds": 600, "capture": None, "allowed_host_suffixes": ["example.test"],
            "entries": {"share": {"mode": "site_gate", "hostname": "share.example.test"}},
            "share": {"agent_mint": True, "hostname": "share.example.test"}}
        self.found = SimpleNamespace(validated={"project": "site", "environment": "dev",
            "routes": [{"hostname": "site.example.test", "mode": "serve", "primary": True}],
            "compose": {"service": "web"}, "login_service": self.declaration})
        self.scope = contextlib.ExitStack()
        self.addCleanup(self.scope.close)
        self.scope.enter_context(patch("sandbox.core._remote.resolve_sandbox_home", return_value="/srv/fixture"))
        self.inspect = self.scope.enter_context(patch.object(fanout, "inspect_services", return_value=self.services))
        self.execute = self.scope.enter_context(patch("sandbox.commands.hosting._remote_checked"))
        self.bound = controller.bind(self.target, self.entry, self.cleanup, self.physical)

    def config(self, enabled=True):
        declaration = {**self.declaration, "share": {**self.declaration["share"], "agent_mint": enabled}}
        return login.runtime_config(declaration, target_digest=target_digest(self.found.validated))

    def capability(self, config):
        return json.dumps({"ok": True, "capabilities": sorted(fanout.CAPABILITIES | {"owner-panel-gate-v1"}),
            "config_digest": digest(config), "panel_access_digest": config["panel_access_digest"],
            "panel_target_digest": config["panel_target_digest"],
            "panel_agent_mint": config["panel_share"]["agent_mint"]})

    def ps(self, *rows):
        return "".join(f"{ident} {state}\n" for ident, state in rows)

    def test_locate_finds_the_running_gate_by_labels_in_one_ps(self):
        wp = controller.WordPressService("web", "/var/www/html/wp-content/mu-plugins/auto.php")
        source = "b3RoZXIgcnVudGltZQ=="
        self.execute.side_effect = [self.ps(("e" * 64, "running")),
                                    json.dumps(["python3", "-c", login._LOADER, source]),
                                    self.ps(("f" * 64, "running"))]
        located = controller.locate(self.target, self.entry, wp)
        self.assertEqual((located.gate, located.gate_stopped, located.wordpress), ("e" * 64, False, "f" * 64))
        command = shlex.split(self.execute.call_args_list[0].args[1])
        self.assertEqual(command[:3], ["docker", "ps", "-a"])
        self.assertIn("label=com.docker.compose.project=sandbox-host-site-dev", command)
        self.assertIn("label=com.docker.compose.service=sandbox-login", command)
        self.assertNotIn("compose", command[:3])
        self.assertEqual(shlex.split(self.execute.call_args_list[1].args[1])[:3], ["docker", "inspect", "--type"])
        # List and revoke run the gate's own runtime: after a migrate without a reapply,
        # this checkout's code could read a live link as absent and report it revoked.
        self.execute.side_effect = None
        self.execute.return_value = '{"ok":true,"revoked_links":1,"revoked_sessions":0}'
        located.manage("revoke", "share", "l-" + "c" * 12)
        argv = shlex.split(self.execute.call_args.args[1])
        self.assertEqual(argv[:8], ["docker", "exec", "-i", "e" * 64, "python3", "-c", login._LOADER, source])
        self.assertEqual(argv[8:], ["site", "revoke", "share", "l-" + "c" * 12])

    def test_a_gate_started_with_an_unknown_command_runs_nothing(self):
        for command in (["python3", "-c", "old-loader", "b2xk"], ["python3", "-c", login._LOADER, "not base64!"],
                        "unreadable"):
            with self.subTest(command=command):
                self.execute.reset_mock()
                self.execute.side_effect = [self.ps(("e" * 64, "running")),
                                            command if isinstance(command, str) else json.dumps(command)]
                located = controller.locate(self.target, self.entry)
                self.execute.side_effect = None
                with self.assertRaises(ShareRefusal) as raised:
                    located.manage("revoke", "share", "l-" + "c" * 12)
                self.assertEqual(raised.exception.code, "share_protocol_unsupported")
                self.assertEqual(self.execute.call_count, 2)

    def test_only_stopped_gate_containers_prove_the_tmpfs_gone(self):
        cases = {"exited": ([("e" * 64, "exited")], True), "none": ([], False),
                 "restarting": ([("e" * 64, "restarting")], False),
                 "paused": ([("e" * 64, "paused")], False)}
        for name, (rows, stopped) in cases.items():
            with self.subTest(case=name):
                self.execute.side_effect = [self.ps(*rows)]
                located = controller.locate(self.target, self.entry)
                self.assertEqual((located.gate, located.gate_stopped), (None, stopped))

    def test_a_stopped_gate_lists_nothing_and_knows_no_link(self):
        located = controller.LocatedRuntime(self.target, self.entry, None, True, None)
        self.assertEqual(located.manage("list", "share"), {"ok": True, "links": [], "sessions": []})
        with self.assertRaises(login.LoginServiceError) as raised:
            located.manage("revoke", "share", "l-" + "c" * 12)
        self.assertEqual(raised.exception.code, "site_link_unknown")
        with self.assertRaises(ShareRefusal):
            controller.LocatedRuntime(self.target, self.entry, None, False, None).manage("list", "share")
        self.execute.assert_not_called()

    def test_locate_refuses_an_unreadable_or_ambiguous_listing(self):
        for name, output in {"two_gates": self.ps(("e" * 64, "running"), ("f" * 64, "running")),
                             "garbage": "Cannot connect to the Docker daemon\n",
                             "short_id": self.ps(("e" * 12, "running"))}.items():
            with self.subTest(case=name):
                self.execute.side_effect = [output]
                with self.assertRaises(ShareRefusal):
                    controller.locate(self.target, self.entry)

    def test_wordpress_keys_are_removed_by_exact_name_or_all(self):
        wp = controller.WordPressService("web", "/var/www/html/wp-content/mu-plugins/auto.php")
        located = controller.LocatedRuntime(self.target, self.entry, None, True, "f" * 64, wp)
        self.execute.return_value = "2\n"
        self.assertEqual(located.remove_legacy_wordpress("l-" + "c" * 12), 2)
        script = shlex.split(self.execute.call_args.args[1])[-1]
        self.assertIn(f"mu-plugins/sandbox-share-*-{'c' * 12}.php;", script)
        self.assertIn('rm -f -- "$f"; test ! -e "$f"', script)
        self.assertEqual(located.remove_legacy_wordpress("all"), 2)
        self.assertIn("mu-plugins/sandbox-share-*-*.php;", shlex.split(self.execute.call_args.args[1])[-1])
        self.assertEqual(located.remove_legacy_wordpress("s-" + "c" * 12), 0)
        for output in ("", "x\n", "1234567\n"):
            with self.subTest(output=output), self.assertRaises(ShareRefusal):
                self.execute.return_value = output
                located.remove_legacy_wordpress("l-" + "c" * 12)
        with self.assertRaises(ShareRefusal):
            located.remove_legacy_wordpress("l-bad")
        self.execute.return_value = "sandbox-key-absent\n"
        located.remove_wordpress(ledger.WordPressCleanup(wp.service, wp.container_path, "c" * 12, 4_000_000_000))
        self.assertIn(f"sandbox-share-4000000000-{'c' * 12}.php", self.execute.call_args.args[1])
        stopped = controller.LocatedRuntime(self.target, self.entry, None, True, None, wp)
        with self.assertRaises(ShareRefusal):
            stopped.remove_legacy_wordpress("all")

    def test_a_located_gate_runs_only_list_and_revoke(self):
        located = controller.LocatedRuntime(self.target, self.entry, "e" * 64, False, None, None, "b2xk")
        with self.assertRaises(ShareRefusal):
            located.manage("mint", "share")
        self.execute.return_value = '{"ok":true,"revoked_links":1,"revoked_sessions":0}'
        located.manage("revoke", "share", "l-" + "c" * 12)
        self.assertTrue(self.execute.call_args.args[1].startswith("docker exec -i " + "e" * 64 + " python3"))

    def test_unapplied_enable_and_stale_enable_both_refuse_before_effects(self):
        for case in ("unapplied_enable", "disabled_by_other_controller"):
            with self.subTest(case=case):
                self.execute.side_effect = [json.dumps(["python3", "-c", login._LOADER, login._runtime_source()]),
                                            self.capability(self.config(False))]
                with patch.object(self.physical, "effect") as effect:
                    with self.assertRaises(ShareRefusal) as error:
                        self.bound.require_applied(self.found, "share")
                self.assertEqual(error.exception.code, "share_applied_policy_changed")
                effect.assert_not_called()

    def test_running_source_and_all_digests_are_required(self):
        self.execute.side_effect = [json.dumps(["python3", "-c", login._LOADER, login._runtime_source()]),
                                    self.capability(self.config())]
        self.bound.require_applied(self.found, "share")
        self.execute.side_effect = [json.dumps(["python3", "-c", "old-loader", "old-source"])]
        with self.assertRaises(ShareRefusal):
            self.bound.require_applied(self.found, "share")

    def test_effect_uses_immutable_container_and_never_composes_a_replacement(self):
        self.execute.return_value = '{"ok":true,"revoked_links":1,"revoked_sessions":0}'
        self.bound.manage("revoke", "share", "l-" + "c" * 12)
        argv = shlex.split(self.execute.call_args.args[1])
        self.assertEqual(argv[:4], ["docker", "exec", "-i", self.services.gate])
        self.assertNotIn("compose", argv)
        self.inspect.return_value = replace(self.services, gate="d" * 64)
        self.execute.reset_mock()
        with self.assertRaises(ShareRefusal):
            self.bound.manage("revoke", "share", "l-" + "c" * 12)
        self.execute.assert_not_called()

    def test_unknown_original_blocks_another_effect_and_retains_ownership(self):
        self.execute.side_effect = TimeoutError("original transport unknown")
        with self.assertRaises(TimeoutError):
            self.bound.manage("revoke", "share", "l-" + "c" * 12)
        self.assertIn(self.target, self.physical.uncertain)
        with self.assertRaises(ShareRefusal):
            self.bound.manage("revoke", "share", "l-" + "c" * 12)
        self.assertEqual(self.execute.call_count, 1)

    def test_registered_remote_or_cleanup_path_change_cannot_borrow_a_lease(self):
        with self.assertRaises(ShareRefusal):
            controller.bind(self.target, {"provisioned": True, "ssh": "different"}, self.cleanup, self.physical)
        changed = replace(self.cleanup, compose=replace(self.cleanup.compose, env_path="/other/environment.env"))
        with self.assertRaises(ShareRefusal):
            controller.bind(self.target, self.entry, changed, self.physical)

    def test_physical_protocol_excludes_other_controllers_and_retains_unknown(self):
        # The emulator implements only target_lease's public fixed wire. Both
        # controller sharing and ordinary apply call that actual client API.
        physical = {}
        def run(entry, command, **kwargs):
            path, token, owner, action = shlex.split(command)[-4:]
            old = physical.get(path)
            if action == "acquire":
                if old and old[1] != owner:
                    return subprocess.CompletedProcess([], target_lease.HELD_EXIT, stdout="123", stderr="")
                physical[path] = (token, owner)
            elif old and old[0] == token:
                del physical[path]
            return subprocess.CompletedProcess([], 0, stdout="", stderr="")
        path = target_lease.lease_path("/srv/fixture", "site", "dev")
        with patch("sandbox.core._remote.get_remote", return_value=self.entry), \
                patch("sandbox.core._remote.ssh_run", side_effect=run), \
                patch("sandbox.commands.hosting._controller_lease_owner", return_value="c" * 32):
            with controller.hold([self.target, self.target]) as held:
                with self.assertRaises(target_lease.LeaseHeld):
                    target_lease.acquire(lambda command: run(self.entry, command), path, "e" * 32)
                self.assertEqual(len(held.leases), 1)
                held.uncertain.add(self.target)
            self.assertIn(path, physical)
            with self.assertRaises(target_lease.LeaseHeld):
                target_lease.acquire(lambda command: run(self.entry, command), path, "e" * 32)
            # Fable review 5: the retained lease is this controller's, so its next
            # share (or apply) takes it over instead of the target staying blocked.
            with controller.hold([self.target]):
                self.assertEqual(physical[path][1], "c" * 32)
            self.assertNotIn(path, physical)

    def test_a_failed_remote_command_settles_and_releases_the_lease(self):
        from sandbox.commands.hosting import HostRemoteCommandFailed
        physical = {}
        def run(entry, command, **kwargs):
            path, token, owner, action = shlex.split(command)[-4:]
            if action == "acquire":
                physical[path] = (token, owner)
            elif physical.get(path, ("",))[0] == token:
                del physical[path]
            return subprocess.CompletedProcess([], 0, stdout="", stderr="")
        self.execute.side_effect = HostRemoteCommandFailed("exec failed", phase="share", exit_code=1)
        with patch("sandbox.core._remote.get_remote", return_value=self.entry), \
                patch("sandbox.core._remote.ssh_run", side_effect=run), \
                patch("sandbox.commands.hosting._controller_lease_owner", return_value="c" * 32):
            with controller.hold([self.target]) as held:
                with self.assertRaises(HostRemoteCommandFailed):
                    held.effect(self.target, self.entry, "true")
                self.assertNotIn(self.target, held.uncertain)
        self.assertEqual(physical, {}, "a completed non-zero command must not strand the lease")


if __name__ == "__main__":
    unittest.main()
