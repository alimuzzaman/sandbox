"""Native hosting wired into destroy, heal, reaper, login service, autologin and blue-green.

Every native path here runs against a fake host shell that fails the test on any
``docker`` command; the Compose paths are checked to still take their own route.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sandbox.core._hosting as hosting
from sandbox.hosting import autologin, blue_green, destroy, heal
from sandbox.hosting import login_service as login
from sandbox.hosting.lifetime import hoststore as hs
from sandbox.hosting.lifetime import reaper
from sandbox.hosting.native.login_unit import LoginUnitController
from sandbox.runtimes.rexenv.client import RexError, RunResult
from tests.test_native_hosting import (
    GATE, INCARNATION, SITE_ID, FakeRex, SystemdHost, no_processes, record, rexenv_php, site, upstream,
)
from tests.test_target_lifetime import NOW, _write_record, stack_record

ENTRY = {"name": "r1", "host": "h", "user": "u", "front_door": "nginx"}
HOME = "/home/sb/sandbox"
WP_DIR = "/home/sb/sites/hub-dev/wp"
SUDO = destroy._SUDO_N + "$SUDO "
LOAD_STATE = hosting.load_host_state


def native_record(**overrides):
    values = {"services_": (site(wp_dir=WP_DIR), upstream(), GATE)}
    values.update(overrides)
    return record(**values)


class FakeHost:
    """One native host behind a shell: systemd, the RexEnv helper, nginx, rm and a probe."""

    def __init__(self, *, unit_state="active", sites=None, target_name="hub-dev", probe_status=200):
        self.commands = []
        self.systemd = SystemdHost(unit_state)
        if unit_state != "absent":
            self.systemd.files[f"/etc/systemd/system/sandbox-login@{target_name}.service"] = ("0644", "")
        self.rex = FakeRex(sites)
        self.wp_dirs = {WP_DIR}
        self.nginx = []
        self.runtime_removed = False
        self.probe_status = probe_status

    def __call__(self, command, timeout, input=None):
        self.commands.append(command)
        if "docker" in command:
            raise AssertionError(f"a native path ran docker: {command[:120]}")
        body = command[len(SUDO):] if command.startswith(SUDO) else command
        if body.startswith("set -u; ") and "wp_dir=" in body:
            hit = next((path for path in self.wp_dirs if shlex.quote(path) in body), None)
            if hit:
                self.wp_dirs.discard(hit)
            return subprocess.CompletedProcess([], 0, "wp_dir=removed\n" if hit else "wp_dir=absent\n", "")
        if body.endswith("echo runtime=absent"):
            self.runtime_removed = True
            return subprocess.CompletedProcess([], 0, "runtime=absent\n", "")
        if "sandbox-nginx" in body:
            self.nginx.append(body)
            return subprocess.CompletedProcess([], 0, "", "")
        argv = shlex.split(body)
        if argv[:3] == ["python3", "-I", "-c"]:
            return subprocess.CompletedProcess([], 0, f"{self.probe_status}\n", "")
        if argv[0].endswith("sandbox-rexenv-helper"):
            try:
                reply = self.rex.rex(*argv[argv.index("--") + 1:])
            except RexError as exc:
                return subprocess.CompletedProcess([], 1, "", str(exc))
            return subprocess.CompletedProcess([], 0, json.dumps(reply), "")
        done = self.systemd(argv, timeout=timeout, input=input)
        return subprocess.CompletedProcess([], done.returncode, done.stdout, done.stderr)


def no_docker(test, commands):
    test.assertFalse([command for command in commands if "docker" in command])


class Detection(unittest.TestCase):
    def test_compose_records_stay_compose(self):
        for value in (None, {}, {"compose_project": "sandbox-host-hub-dev"}, {"runtime_kind": "compose"}):
            self.assertFalse(destroy.is_native_record(value))
            self.assertIsNone(destroy.native_target(value, "hub", "dev"))

    def test_native_record_parses_and_fails_closed(self):
        block = native_record().to_json()
        self.assertEqual(destroy.native_target({"runtime_kind": "native", "native_target": block},
                                               "hub", "dev").incarnation_id, INCARNATION)
        # The block alone marks a record native.
        self.assertTrue(destroy.is_native_record({"native_target": block}))
        cases = [
            ({"runtime_kind": "native"}, "hub", "dev", "native_target_missing"),
            ({"runtime_kind": "compose", "native_target": block}, "hub", "dev", "native_target_invalid"),
            ({"native_target": {**block, "services": []}}, "hub", "dev", "native_target_invalid"),
            ({"native_target": block}, "hub", "prod", "state_mismatch"),
        ]
        for value, project, environment, code in cases:
            with self.assertRaises(destroy.DestroyError) as caught:
                destroy.native_target(value, project, environment)
            self.assertEqual(caught.exception.code, code)

    def test_sudo_prefix_becomes_root_aware(self):
        seen = []
        runner = destroy._argv_over_shell(lambda command, timeout, input: seen.append((command, timeout, input)))
        runner(["sudo", "-n", "systemctl", "stop", "unit x"], timeout=9.5, input="data")
        runner(["systemctl", "is-active", "u"], timeout=3)
        self.assertEqual(seen[0], (SUDO + "systemctl stop 'unit x'", 9, "data"))
        self.assertEqual(seen[1], ("systemctl is-active u", 3, None))

    def test_wp_dir_command_refuses_unsafe_paths_and_never_follows_links(self):
        command = destroy.native_wp_dir_command(WP_DIR)
        self.assertIn("readlink -f", command)
        self.assertIn("wp_dir=unsafe; exit 3", command)
        from sandbox.config import host_guards
        with mock.patch.object(host_guards, "_host_config", return_value={"hosting": {"native": {"forbidden_roots": ["/srv/tenant-data", "/etc/tenant-env"]}}}):
            for bad in ("/srv/tenant-data/x/y", "/a/../b/c", "relative/path/x", "/a/b"):
                with self.subTest(bad=bad), self.assertRaises(Exception):
                    destroy.native_wp_dir_command(bad)


class DestroyWiring(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="sb-native-destroy-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        from sandbox.hosting.recovery.repository import RecoveryRepository
        self.repository = RecoveryRepository(self.root / "hosts.json", self.root / "locks")
        self.host = FakeHost()
        self.removed_routes = []
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(
            destroy.remote, "ssh_run",
            lambda entry, command, timeout=30, input_data=None: self.host(command, timeout, input_data)))
        stack.enter_context(mock.patch.object(destroy.remote, "resolve_sandbox_home", lambda entry: HOME))
        stack.enter_context(mock.patch("sandbox.hosting.recovery.repository.RecoveryRepository",
                                       lambda: self.repository))
        stack.enter_context(mock.patch.object(destroy.hosting, "load_host_state",
                                              lambda: LOAD_STATE(self.root / "hosts.json")))
        stack.enter_context(mock.patch.object(destroy, "_target_lease", lambda *args: contextlib.nullcontext()))
        stack.enter_context(mock.patch(
            "sandbox.hosting.front_door.nginx.remove_route",
            lambda entry, name, **kwargs: self.removed_routes.append(name) or {"state": "removed"}))

    def write(self, record_value, **others):
        self.repository._write({"version": 1, "hosts": {"r1/hub/dev": record_value, **others}})

    def native_state(self, **extra):
        return {"compose_project": "sandbox-host-hub-dev", "front_door": "nginx", "runtime_kind": "native",
                "native_target": native_record().to_json(), "records": [], **extra}

    def test_plan_reads_the_record_only(self):
        self.write(self.native_state())
        planned = destroy.plan(LOAD_STATE(self.root / "hosts.json"), ENTRY, "r1", "hub", "dev")
        self.assertEqual(self.host.commands, [])
        self.assertEqual(planned["runtime_kind"], "native")
        self.assertEqual(planned["native"]["route"], "inst-" + INCARNATION)
        self.assertEqual(planned["native"]["upstream_preserved"], ["hub"])
        self.assertEqual(planned["native"]["login_unit"], "sandbox-login@hub-dev.service")
        text = destroy.render(planned, confirmed=False)
        self.assertIn("upstream hub is run by someone else; left untouched", text)
        self.assertIn("dry run", text)

    def test_execute_removes_owned_parts_keeps_upstream_and_never_runs_docker(self):
        self.write(self.native_state(), **{"r1/other/prod": {"compose_project": "sandbox-host-other-prod"}})
        with no_processes():
            result = destroy.execute(ENTRY, "r1", "hub", "dev")
        self.assertEqual(result["state"], "destroyed")
        teardown = result["native_teardown"]
        self.assertTrue(teardown["ok"])
        self.assertEqual(teardown["upstream_preserved"], ["hub"])
        self.assertEqual([step["step"] for step in teardown["steps"]], ["routes", "login-gate", "rexenv-site"])
        self.assertEqual(self.removed_routes, ["inst-" + INCARNATION])
        self.assertEqual(self.host.rex.sites, {})
        self.assertEqual(self.host.systemd.state, "absent")
        self.assertEqual(self.host.wp_dirs, set())
        self.assertTrue(self.host.runtime_removed)
        no_docker(self, self.host.commands)
        self.assertEqual(sorted(self.repository.load()["hosts"]), ["r1/other/prod"])
        self.assertIn("removed", destroy.render(result, confirmed=True))

    def test_a_site_with_another_id_is_kept_with_state_and_fence(self):
        self.host.rex.sites["sb-hub-dev.rex"]["id"] = "someone-else"
        self.write(self.native_state())
        with self.assertRaises(destroy.DestroyError) as caught:
            destroy.execute(ENTRY, "r1", "hub", "dev")
        self.assertEqual(caught.exception.code, "site_id_mismatch")
        self.assertIn("sb-hub-dev.rex", self.host.rex.sites)
        kept = self.repository.load()["hosts"]["r1/hub/dev"]
        self.assertEqual(kept["active_operation"]["action"], "destroy")
        self.assertEqual(kept["runtime_kind"], "native")
        no_docker(self, self.host.commands)
        # The re-run stays native and needs --clear-fenced.
        with self.assertRaises(destroy.DestroyError) as fenced:
            destroy.execute(ENTRY, "r1", "hub", "dev")
        self.assertEqual(fenced.exception.code, "target_fenced")

    def test_missing_block_refuses_before_any_effect(self):
        self.write({"compose_project": "sandbox-host-hub-dev", "runtime_kind": "native"})
        with self.assertRaises(destroy.DestroyError) as caught:
            destroy.execute(ENTRY, "r1", "hub", "dev")
        self.assertEqual(caught.exception.code, "native_target_missing")
        self.assertEqual(self.host.commands, [])
        self.assertNotIn("active_operation", self.repository.load()["hosts"]["r1/hub/dev"])

    def test_routes_need_the_nginx_front_door(self):
        self.write(self.native_state(front_door="caddy"))
        with self.assertRaises(destroy.DestroyError) as caught:
            destroy.plan(LOAD_STATE(self.root / "hosts.json"), ENTRY, "r1", "hub", "dev")
        self.assertEqual(caught.exception.code, "front_door_capability_unavailable")

    def test_compose_records_still_probe_with_docker(self):
        self.write({"compose_project": "sandbox-host-hub-dev", "front_door": "nginx", "records": []})
        self.host = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "\n".join(
            f"{key}=0" for key in destroy._PROBE_KEYS), ""))
        planned = destroy.plan(LOAD_STATE(self.root / "hosts.json"), ENTRY, "r1", "hub", "dev")
        self.assertNotIn("runtime_kind", planned)
        self.assertIn("docker ps -aq", self.host.call_args[0][0])

    def test_compose_teardown_command_is_unchanged_by_the_shared_helpers(self):
        paths = destroy._paths(HOME, "hub", "dev")
        command = destroy._remote_teardown_command("sandbox-host-hub-dev", paths, remove_source=True)
        self.assertTrue(command.startswith("set -u; docker info >/dev/null 2>&1 || exit 3; dir_identity() {"))
        self.assertIn(destroy._runtime_dir_removal_shell(paths) + "( if ! {", command)
        native = destroy.native_runtime_dir_command(paths)
        self.assertNotIn("docker", native)
        self.assertIn(destroy._runtime_dir_removal_shell(paths), native)


def above_floor(remote, owned_native=False):
    above_floor.calls.append(owned_native)
    return {"free_bytes": 50, "floor_bytes": 10, "above_floor": True}


class HealWiring(unittest.TestCase):
    def setUp(self):
        above_floor.calls = []
        patcher = mock.patch.object(heal, "_storage", above_floor)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.host = FakeHost(unit_state="inactive", probe_status=503,
                             sites={"sb-hub-dev.rex": {"id": SITE_ID, "status": "stopped"}})
        self.collaborators = destroy.native_collaborators(self.host)
        self.probe = heal.remote_http_probe(self.host)

    def heal(self, records, **kwargs):
        with no_processes(), mock.patch.object(heal, "ssh_run",
                                               side_effect=AssertionError("docker inventory on a native heal")):
            return heal.run(ENTRY, native_records=records, collaborators=self.collaborators,
                            http_probe=self.probe, **kwargs)

    def test_dry_run_lists_owned_services_and_starts_nothing(self):
        result = self.heal([native_record().to_json()])
        self.assertTrue(result["ok"])
        self.assertTrue(result["dry_run"])
        self.assertEqual([(row["service"], row["state"]) for row in result["candidates"]],
                         [("wordpress", "stopped"), ("gate", "inactive")])
        self.assertEqual(result["upstream_unhealthy"], [{"target": "hub/dev", "service": "hub", "state": "unhealthy"}])
        self.assertEqual(self.host.rex.sites["sb-hub-dev.rex"]["status"], "stopped")
        self.assertEqual(self.host.systemd.state, "inactive")
        self.assertIn("not restarted", heal.render(result))
        self.assertEqual(above_floor.calls, [True])
        no_docker(self, self.host.commands)

    def test_confirm_starts_site_and_gate_and_leaves_upstream(self):
        result = self.heal([native_record()], confirm=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual([(row["service"], row["state"]) for row in result["restarted"]],
                         [("wordpress", "running"), ("gate", "active")])
        self.assertEqual(self.host.systemd.state, "active")
        starts = [call for call in self.host.rex.calls if call[:2] == ("site", "start")]
        self.assertEqual(starts, [("site", "start", "sb-hub-dev.rex")])
        no_docker(self, self.host.commands)
        self.assertIn("started hub/dev gate: active", heal.render(result))

    def test_storage_floor_blocks_starts(self):
        with mock.patch.object(heal, "_storage", lambda remote, owned_native=False: {
                "free_bytes": 1, "floor_bytes": 10, "above_floor": False}):
            result = self.heal([native_record()], confirm=True)
        self.assertEqual(result["code"], "storage_floor_not_clear")
        self.assertEqual(self.host.systemd.state, "inactive")

    def test_filters_by_target_and_refuses_an_invalid_record(self):
        result = self.heal([native_record()], project="other", confirm=True)
        self.assertEqual((result["ok"], result["candidates"]), (True, []))
        bad = self.heal([{**native_record().to_json(), "services": "x"}])
        self.assertEqual((bad["ok"], bad["code"]), (False, "native_target_invalid"))

    def test_records_from_host_state(self):
        state = {"hosts": {
            "r1/hub/dev": {"runtime_kind": "native", "native_target": native_record().to_json()},
            "r1/hub/prod": {"runtime_kind": "native"},
            "r1/site/main": {"compose_project": "sandbox-host-site-main"},
            "r2/hub/dev": {"runtime_kind": "native", "native_target": native_record().to_json()}}}
        records, refused = heal.native_records_for(state, "r1")
        self.assertEqual([item.key for item in records], ["hub/dev"])
        self.assertEqual(refused, [{"target": "r1/hub/prod", "code": "native_target_missing"}])

    def test_compose_path_still_uses_the_docker_inventory(self):
        calls = []

        def ssh(remote, command, timeout=30):
            calls.append(command)
            return subprocess.CompletedProcess([], 0, "[]", "")
        with mock.patch.object(heal, "ssh_run", ssh):
            result = heal.run(ENTRY)
        self.assertTrue(result["ok"])
        self.assertNotIn("runtime_kind", result)
        self.assertIn("docker ps -aq", calls[0])
        self.assertEqual(above_floor.calls, [False])


class ReaperWiring(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="sb-native-reaper-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        patcher = mock.patch("sandbox.core._remote.get_remote", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, **extra):
        data = stack_record("x", project="hub", expires=hs.to_rfc3339(NOW - 60), **extra)
        data["updated_at"] = hs.to_rfc3339(NOW - 3 * 86400)
        _write_record(self.home, data)

    def native(self):
        return native_record(environment="sandbox", target_name="hub-sandbox")

    def reap(self, host):
        return reaper.reap(self.home, now=NOW, run_id="run1", confirm=True,
                           runner=lambda command, timeout: host(command, timeout))

    def manifest(self):
        path = self.home / "runtime" / "resources" / "deletions" / "hosted-run1.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()]

    def test_expired_native_target_is_reaped_without_docker(self):
        (self.home / "runtime" / "hosts" / "hub" / "sandbox").mkdir(parents=True)
        self.write(runtime_kind="native", native_target=self.native().to_json())
        host = FakeHost(target_name="hub-sandbox")
        result = self.reap(host)
        self.assertTrue(result["ok"], result)
        outcome = result["outcomes"][0]
        self.assertEqual(outcome["status"], "reaped")
        self.assertEqual(outcome["runtime_kind"], "native")
        self.assertEqual(outcome["upstream_preserved"], ["hub"])
        self.assertEqual(outcome["removed"], {"route": 1, "login_unit": 1, "rexenv_site": 1,
                                              "wp_dir": 1, "runtime": 1})
        no_docker(self, host.commands)
        self.assertEqual(len(host.nginx), 1)
        self.assertIn(f"sandbox-inst-{INCARNATION}.conf", host.nginx[0])
        self.assertEqual((host.rex.sites, host.systemd.state), ({}, "absent"))
        record_state = hs.Store(self.home).load()[0]["sandbox-host-hub-sandbox"]
        self.assertEqual(record_state.state, "reaped")
        lines = self.manifest()
        intents = [line for line in lines if line["phase"] == "intent"]
        self.assertEqual([line["kind"] for line in intents],
                         ["route", "login_unit", "rexenv_site", "wp_dir", "runtime"])
        outcome_line = next(line for line in lines if line["phase"] == "outcome")
        self.assertGreater(outcome_line["seq"], max(line["seq"] for line in intents))

    def test_invalid_native_block_fails_that_target_and_runs_nothing(self):
        self.write(runtime_kind="native")
        host = FakeHost(target_name="hub-sandbox")
        result = self.reap(host)
        self.assertFalse(result["ok"])
        self.assertEqual((result["outcomes"][0]["status"], result["outcomes"][0]["reason"]),
                         ("failed", "native_target_missing"))
        self.assertEqual(host.commands, [])
        self.assertEqual(hs.Store(self.home).load()[0]["sandbox-host-hub-sandbox"].state, "reaping")

    def test_a_failed_native_step_keeps_the_record_reaping(self):
        self.write(runtime_kind="native", native_target=self.native().to_json())
        host = FakeHost(target_name="hub-sandbox")
        host.rex.sites["sb-hub-dev.rex"]["id"] = "not-ours"
        result = self.reap(host)
        self.assertEqual(result["outcomes"][0]["reason"], "native teardown incomplete (site_id_mismatch)")
        self.assertIn("sb-hub-dev.rex", host.rex.sites)
        no_docker(self, host.commands)


SHARE = {"hostname": "share.example.test", "image": "python:3.13-alpine@sha256:" + "a" * 64,
         "allowed_host_suffixes": ["example.test"]}
ROUTES = [{"hostname": "app.example.test", "mode": "serve", "primary": True},
          {"hostname": "share.example.test", "mode": "serve", "primary": False}]
OLD_DOCKER = json.dumps({"compose_version": "2.17.0", "engine_version": "24.0.7"})


def declaration(runtime_kind, **share):
    until = (dt.date.today() + dt.timedelta(days=5)).isoformat()
    return login.parse_declaration(None, routes=ROUTES, compose={"service": "wordpress", "container_port": 8100},
                                   secrets={"generated": {"VOUCH": "x"}},
                                   share={**SHARE, "enabled_until": until, **share},
                                   runtime_kind=runtime_kind)


class LoginServiceWiring(unittest.TestCase):
    def test_docker_minimum_is_enforced_for_compose_only(self):
        with self.assertRaises(login.LoginServiceError) as caught:
            login.check_preflight(OLD_DOCKER)
        self.assertEqual(caught.exception.code, "login_service_docker_too_old")
        with self.assertRaises(login.LoginServiceError):
            login.check_preflight(OLD_DOCKER, runtime_kind="compose")
        self.assertIsNone(login.check_preflight(OLD_DOCKER, runtime_kind="native"))
        self.assertTrue(login.requires_engine_check())
        self.assertFalse(login.requires_engine_check("native"))
        with self.assertRaises(login.LoginServiceError) as bad:
            login.check_preflight(OLD_DOCKER, runtime_kind="podman")
        self.assertEqual(bad.exception.code, "login_service_runtime_invalid")

    def test_native_refuses_the_compose_probe_and_service_block(self):
        self.assertIn("docker", login.preflight_command("docker compose -p x", None))
        with self.assertRaises(login.LoginServiceError) as caught:
            login.preflight_command("docker compose -p x", None, runtime_kind="native")
        self.assertEqual(caught.exception.code, "login_service_runtime_mismatch")
        with self.assertRaises(login.LoginServiceError):
            login.render_service(declaration("native"), 11100, runtime_kind="native")
        self.assertIn("sandbox-login:", login.render_service(declaration("compose"), 11100))

    def test_native_share_gate_forwards_on_loopback(self):
        self.assertEqual(declaration("compose")["entries"]["share"]["upstream"], "http://wordpress:8100")
        self.assertEqual(declaration("native")["entries"]["share"]["upstream"], "http://127.0.0.1:8100")

    def test_native_refuses_entries_that_need_compose_services(self):
        until = (dt.date.today() + dt.timedelta(days=5)).isoformat()
        raw = {"login_service": {**{k: SHARE[k] for k in ("image", "allowed_host_suffixes")},
                                 "enabled_until": until, "session_ttl_seconds": 3600},
               "entries": {"web": {"mode": "site_gate", "hostname": "share.example.test",
                                   "path": "/", "upstream": "http://wordpress:8100"}}}
        with self.assertRaises(login.LoginServiceError) as caught:
            login.parse_declaration(raw, routes=ROUTES, compose={"service": "wordpress", "container_port": 8100},
                                    secrets={}, runtime_kind="native")
        self.assertIn("share block", caught.exception.message)

    def test_native_login_unit_installs_and_starts_without_docker(self):
        host = SystemdHost()
        controller = LoginUnitController(host, privileged=("sudo", "-n"))
        with no_processes():
            result = login.native_login_unit(declaration("native", vouch_secret="VOUCH"), target_name="hub-dev",
                                             target_port=8100, secrets={"SANDBOX_LOGIN_VOUCH_KEY": "k3y"},
                                             controller=controller)
        self.assertEqual((result["ok"], result["login_port"], result["unit"], result["state"]),
                         (True, 11100, "sandbox-login@hub-dev.service", "active"))
        unit = host.files["/etc/systemd/system/sandbox-login@hub-dev.service"][1]
        self.assertIn("SANDBOX_LOGIN_NATIVE_LISTEN=127.0.0.1:11100", unit)
        self.assertIn("SANDBOX_LOGIN_VOUCH_KEY='k3y'", host.files["/etc/sandbox-login/hub-dev.env"][1])
        self.assertFalse([argv for argv in host.calls if any("k3y" in part for part in argv)])
        self.assertFalse([argv for argv in host.calls if any("docker" in part for part in argv)])

    def test_native_login_unit_needs_the_vouch_key_it_declares(self):
        with self.assertRaises(login.LoginServiceError) as caught:
            login.native_login_unit(declaration("native", vouch_secret="VOUCH"), target_name="hub-dev",
                                    target_port=8100, controller=LoginUnitController(SystemdHost()))
        self.assertEqual(caught.exception.code, "login_service_secret_missing")


class AutologinWiring(unittest.TestCase):
    def test_native_install_writes_into_wp_dir_through_rex_run(self):
        rex = FakeRex()
        with no_processes():
            result = autologin.native_install(
                site(wp_dir=WP_DIR), rex_client=rex, key="job-1",
                registration={"token_hash": "f" * 64, "user": "admin", "issued_at": 1, "expires_at": 600})
        target = f"{WP_DIR}/wp-content/mu-plugins/sandbox-host-autologin.php"
        self.assertEqual((result["plugin"], result["steps"]), (target, ["install", "register"]))
        self.assertEqual([run[0] for run in rex.runs], ["job-1-autologin-install", "job-1-autologin-register"])
        for _key, argv, cwd, _timeout in rex.runs:
            self.assertEqual((argv[:3], argv[3], cwd), (["php", "-d", "memory_limit=1024M"], "-r", WP_DIR))
            self.assertFalse(any("docker" in part for part in argv))
        install = rex.runs[0][1][4]
        self.assertIn(target, install)
        self.assertIn("hash_file('sha256',$t)", install)
        self.assertIn("sandbox_host_autologin_register(", rex.runs[1][1][4])

    def test_native_install_runs_rexenv_php(self):
        # register loads wp-load.php, which needs the mysqli the host php may lack.
        rex = FakeRex()
        with rexenv_php("8.3") as php_dir, no_processes():
            autologin.native_install(
                site(wp_dir=WP_DIR), rex_client=rex, key="job-1",
                registration={"token_hash": "f" * 64, "user": "admin", "issued_at": 1, "expires_at": 600})
        self.assertEqual(rex.run_paths, [(php_dir,), (php_dir,)])

    def test_native_install_refuses_foreign_services_and_escaping_paths(self):
        rex = FakeRex()
        with self.assertRaises(autologin.AutologinError) as caught:
            autologin.native_install(upstream(), rex_client=rex, key="k")
        self.assertEqual(caught.exception.code, "autologin_unsupported_service")
        for relative in ("../x.php", "wp-content/../../x.php", "/abs.php", "x.txt"):
            with self.assertRaises(autologin.AutologinError):
                autologin.native_plugin_path(WP_DIR, relative)
        self.assertEqual(rex.runs, [])

    def test_a_failed_step_is_named(self):
        class Failing(FakeRex):
            def run(self, key, argv, *, cwd, timeout, env=None, paths=()):
                super().run(key, argv, cwd=cwd, timeout=timeout)
                return RunResult(75, "", "", "unit")
        with self.assertRaises(autologin.AutologinError) as caught:
            autologin.native_install(site(wp_dir=WP_DIR), rex_client=Failing(), key="k")
        self.assertEqual(caught.exception.code, "autologin_install_failed")

    def test_compose_registration_script_is_unchanged(self):
        script = autologin.register_script("/var/www/html/wp-content/mu-plugins/a'b.php", "0" * 64, "o'k", 1, 2)
        self.assertIn("dirname('/var/www/html/wp-content/mu-plugins/a\\'b.php')", script)
        self.assertIn("'o\\'k', 1, 2);", script)


class BlueGreenWiring(unittest.TestCase):
    COMPOSE = {"service": "web", "init_services": [], "background_services": []}

    def test_native_targets_are_ineligible_before_any_compose_key(self):
        for validated in ({"runtime_kind": "native"}, {"native_target": {"project": "hub"}}):
            with self.assertRaises(blue_green.Ineligible) as caught:
                blue_green.split({}, validated)
            self.assertEqual(str(caught.exception), blue_green.NATIVE_INELIGIBLE)
            with self.assertRaises(blue_green.Ineligible):
                blue_green.render_side({}, validated, base_project="p", colored=[], shared=[], port=1)

    def test_validate_applies_native_targets_in_place(self):
        self.assertEqual(blue_green.validate({}, None, runtime_kind="native"),
                         {"strategy": "in-place", "shared": [], "colored": []})
        for deploy in ({"strategy": "blue-green"}, {"blue_green": {"shared": ["db"]}}):
            with self.assertRaises(blue_green.Ineligible):
                blue_green.validate(deploy, None, runtime_kind="native")
        self.assertEqual(blue_green.validate({}, self.COMPOSE)["strategy"], "auto")
        with self.assertRaises(ValueError):
            blue_green.validate({}, self.COMPOSE, runtime_kind="podman")


if __name__ == "__main__":
    unittest.main()
