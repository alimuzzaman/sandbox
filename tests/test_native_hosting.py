"""Native hosting foundation: record, login unit, probe/exec/heal/destroy without a container engine."""
from __future__ import annotations

import base64
import contextlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from sandbox.hosting.native import login_unit, models, services
from sandbox.hosting.native.login_unit import LoginUnitController
from sandbox.hosting.native.models import (
    NativeHostingError, NativeRouteSpec, NativeServiceSpec, NativeTargetRecord,
)
from sandbox.runtimes.rexenv.client import RexError, RunResult
from tests.subprocess_support import synthetic_environment

ROOT = Path(__file__).resolve().parent.parent
INCARNATION = "inc_" + "a1" * 16
SITE_ID = "site-41"


def site(**overrides):
    values = {"name": "wordpress", "kind": "rexenv-site", "native_name": "sb-hub-dev.rex",
              "site_id": SITE_ID, "wp_dir": "/home/sb/sandbox/runtime/hosts/hub/dev/wp",
              "php_version": "8.3"}
    values.update(overrides)
    return NativeServiceSpec(**values)


def upstream(**overrides):
    values = {"name": "hub", "kind": "upstream", "upstream_url": "http://127.0.0.1:18300",
              "health_path": "/api/healthz"}
    values.update(overrides)
    return NativeServiceSpec(**values)


GATE = NativeServiceSpec(name="gate", kind="login-gate")


def record(*, services_=None, routes=None, target_port=8100, login_port=11100, **overrides):
    values = {
        "project": "hub", "environment": "dev", "target_name": "hub-dev",
        "incarnation_id": INCARNATION, "target_port": target_port, "login_port": login_port,
        "services": tuple(services_ if services_ is not None else (site(), upstream(), GATE)),
        "routes": tuple(routes if routes is not None else (
            NativeRouteSpec(name="site", hostname="hub-dev.example.test", service="wordpress"),
            NativeRouteSpec(name="api", hostname="api.hub-dev.example.test", service="hub"),
            NativeRouteSpec(name="share", hostname="share.hub-dev.example.test", service="gate"),
        )),
    }
    values.update(overrides)
    return NativeTargetRecord(**values)


class Completed:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class SystemdHost:
    """A fake host for the login unit: tracks files and one unit's state."""

    def __init__(self, state="absent"):
        self.calls = []
        self.files = {}
        self.state = state  # absent | inactive | active | failed
        self.fail_start = False

    def __call__(self, argv, *, timeout, input=None):
        argv = list(argv)
        self.calls.append(argv)
        assert not any("docker" in part for part in argv), argv
        assert timeout > 0
        while argv and argv[0] in ("sudo", "-n"):
            argv = argv[1:]
        if argv[0] == "install":
            self.files[argv[-1]] = (argv[argv.index("-m") + 1], input)
            return Completed()
        if argv[0] == "rm":
            for path in argv[3:]:
                for name in [name for name in self.files if name == path or name.startswith(path + "/")]:
                    del self.files[name]
            return Completed()
        if argv[0] != "systemctl":
            return Completed(127, stderr=f"{argv[0]}: not found")
        verb, unit = argv[1], argv[-1]
        installed = any(name.endswith(".service") for name in self.files) if verb == "daemon-reload" else any(name.endswith(unit) for name in self.files)
        if verb == "daemon-reload":
            if not installed and self.state != "absent":
                self.state = "absent"
            elif installed and self.state == "absent":
                self.state = "inactive"
            return Completed()
        if verb == "is-active":
            if self.state == "absent":
                return Completed(4, stdout="inactive")
            return Completed(0 if self.state == "active" else 3, stdout=self.state)
        if verb == "show":
            load = "not-found" if self.state == "absent" else "loaded"
            active = "inactive" if self.state == "absent" else self.state
            return Completed(0, stdout=f"LoadState={load}\nActiveState={active}\nSubState=dead\n")
        if verb == "enable":
            if self.fail_start:
                self.state = "failed"
                return Completed(1, stderr="Job failed")
            self.state = "active"
            return Completed()
        if verb in ("stop", "disable"):
            if self.state != "absent":
                self.state = "inactive"
            return Completed()
        if verb == "reset-failed":
            return Completed(0 if self.state != "absent" else 1)
        return Completed(1, stderr="unexpected verb")


class FakeRex:
    def __init__(self, sites=None):
        self.sites = dict(sites if sites is not None else {"sb-hub-dev.rex": {"id": SITE_ID, "status": "running"}})
        self.calls = []
        self.runs = []
        self.run_paths = []

    def rex(self, *argv, timeout=120):
        self.calls.append(argv)
        verb, name = argv[1], argv[2]
        if argv[0] != "site":
            raise AssertionError(argv)
        if name not in self.sites:
            raise RexError("rexenv_failed", "rex: site not found", returncode=1)
        if verb == "info":
            return dict(self.sites[name])
        if verb == "delete":
            if "--yes" not in argv:
                raise RexError("rexenv_failed", "rex: aborted (nothing deleted)", returncode=1)
            del self.sites[name]
            return {"deleted": name}
        if verb == "start":
            self.sites[name]["status"] = "running"
            return {"started": name}
        raise AssertionError(argv)

    def run(self, key, argv, *, cwd, timeout, env=None, paths=()):
        self.runs.append((key, list(argv), cwd, timeout))
        self.run_paths.append(tuple(paths))
        return RunResult(0, "ok\n", "", "sandbox-rexenv-run-test")


@contextlib.contextmanager
def rexenv_php(version):
    """An installed RexEnv whose home holds one PHP ``version`` build; yields its dir."""
    from sandbox.runtimes.rexenv import client
    with tempfile.TemporaryDirectory() as home:
        php_dir = os.path.join(home, client.PHP_BIN_SUBDIR, f"php-{version}.9")
        os.makedirs(php_dir)
        Path(php_dir, "php").write_text("")
        with mock.patch.object(client, "_installed_config", return_value={"home": home}):
            yield php_dir


def no_processes():
    """Patch every process entry point, so a hidden spawn fails the test."""
    def refuse(*args, **kwargs):
        raise AssertionError(f"unexpected process spawn: {args[:1]}")
    return mock.patch.multiple(subprocess, Popen=mock.DEFAULT, run=mock.DEFAULT,
                               check_output=mock.DEFAULT, call=mock.DEFAULT,
                               **{}) if False else _PatchAll(refuse)


class _PatchAll:
    def __init__(self, refuse):
        self.patches = [mock.patch.object(subprocess, name, side_effect=refuse)
                        for name in ("Popen", "run", "call", "check_call", "check_output")]
        self.patches.append(mock.patch("os.system", side_effect=refuse))

    def __enter__(self):
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *exc):
        for patch in reversed(self.patches):
            patch.stop()
        return False


class RecordTests(unittest.TestCase):
    def test_round_trip_is_exact(self):
        original = record()
        data = original.to_json()
        self.assertEqual(data["schema"], models.RECORD_SCHEMA)
        self.assertEqual(data["runtime_kind"], "native")
        self.assertEqual(data["login_port"], 8100 + 3000)
        self.assertEqual(NativeTargetRecord.from_json(json.loads(json.dumps(data))), original)
        self.assertEqual(NativeTargetRecord.loads(original.dumps()), original)
        self.assertEqual(original.login_unit, "sandbox-login@hub-dev.service")
        self.assertEqual(original.key, "hub/dev")
        kinds = {item["name"]: set(item) for item in data["services"]}
        self.assertEqual(kinds["wordpress"], {"name", "kind", "native_name", "site_id", "wp_dir", "php_version"})
        self.assertEqual(kinds["hub"], {"name", "kind", "upstream_url", "health_path"})
        self.assertEqual(kinds["gate"], {"name", "kind"})

    def test_pending_site_without_site_id_round_trips(self):
        pending = record(services_=(site(site_id=None),), routes=(), login_port=None)
        self.assertIsNone(NativeTargetRecord.loads(pending.dumps()).services[0].site_id)

    def assertInvalid(self, build):
        with self.assertRaises(NativeHostingError) as caught:
            build()
        self.assertEqual(caught.exception.code, "native_target_invalid")

    def test_upstream_must_be_loopback_http_with_a_port(self):
        for url in ("http://0.0.0.0:18300", "http://10.0.0.5:18300", "http://localhost:18300",
                    "https://127.0.0.1:18300", "http://127.0.0.1", "http://127.0.0.1:18300/api",
                    "http://user@127.0.0.1:18300", "http://127.0.0.1:18300?x=1", "http://127.0.0.1:0",
                    "http://127.0.0.1:99999", "http://[::1]:18300", "http://127.0.0.1:18300;id"):
            with self.subTest(url=url):
                self.assertInvalid(lambda: upstream(upstream_url=url))

    def test_paths_and_names_refuse_traversal_and_shell_characters(self):
        for health in ("api/healthz", "/api/../x", "/a//b", "/x;id", "/x$(id)", "/x y"):
            with self.subTest(health=health):
                self.assertInvalid(lambda: upstream(health_path=health))
        from sandbox.config import host_guards
        with mock.patch.object(host_guards, "_host_config", return_value={"hosting": {"native": {"forbidden_roots": ["/srv/tenant-data", "/etc/tenant-env"]}}}):
            for wp_dir in ("relative/wp", "/srv/wp", "/home/sb/../etc/wp", "/home/sb/wp/",
                           "/srv/tenant-data/sites/x", "/etc/tenant-env/disposable/x", "/home/sb/w p",
                           "/home/sb/wp;rm"):
                with self.subTest(wp_dir=wp_dir):
                    self.assertInvalid(lambda: site(wp_dir=wp_dir))
        for native in ("hub.rex", "sb-hub", "sb-Hub.rex", "sb-hub.rex;x", "miu-hub.rex"):
            with self.subTest(native=native):
                self.assertInvalid(lambda: site(native_name=native))
        for name in ("Hub", "1hub", "hub_x", "hub;x", ""):
            with self.subTest(name=name):
                self.assertInvalid(lambda: site(name=name))
        self.assertInvalid(lambda: site(site_id="../x"))
        self.assertInvalid(lambda: site(php_version="5.6"))
        self.assertInvalid(lambda: NativeRouteSpec(name="r", hostname="Bad_Host", service="wordpress"))
        self.assertInvalid(lambda: NativeRouteSpec(name="r", hostname="a.test", service="wordpress",
                                                   path_prefix="/../x"))

    def test_kind_fields_are_exclusive(self):
        self.assertInvalid(lambda: NativeServiceSpec(name="gate", kind="login-gate", site_id="x"))
        self.assertInvalid(lambda: upstream(wp_dir="/home/sb/x/wp"))
        self.assertInvalid(lambda: site(upstream_url="http://127.0.0.1:1"))
        self.assertInvalid(lambda: NativeServiceSpec(name="x", kind="compose"))

    def test_record_level_checks(self):
        self.assertInvalid(lambda: record(target_name="other-dev"))
        self.assertInvalid(lambda: record(project="Hub", target_name="Hub-dev"))
        self.assertInvalid(lambda: record(incarnation_id="i-1234"))
        self.assertInvalid(lambda: record(login_port=11101))
        self.assertInvalid(lambda: record(services_=(site(),), routes=(), login_port=11100))
        self.assertInvalid(lambda: record(target_port=80, login_port=3080))
        self.assertInvalid(lambda: record(target_port=63000, login_port=66000))
        self.assertInvalid(lambda: record(services_=(site(), site(native_name="sb-other.rex")), routes=()))
        self.assertInvalid(lambda: record(services_=(site(), GATE, NativeServiceSpec(name="gate2", kind="login-gate")),
                                          routes=()))
        self.assertInvalid(lambda: record(routes=(NativeRouteSpec(name="r", hostname="a.test", service="missing"),)))
        self.assertInvalid(lambda: record(routes=(
            NativeRouteSpec(name="r", hostname="a.test", service="wordpress"),
            NativeRouteSpec(name="r", hostname="b.test", service="wordpress"))))
        self.assertInvalid(lambda: record(routes=(
            NativeRouteSpec(name="r1", hostname="a.test", service="wordpress"),
            NativeRouteSpec(name="r2", hostname="a.test", service="hub"))))
        self.assertInvalid(lambda: record(services_=(site(), upstream(upstream_url="http://127.0.0.1:11100"), GATE)))
        self.assertInvalid(lambda: record(services_=()))
        self.assertInvalid(lambda: record(runtime_kind="compose"))

    def test_parse_refuses_unknown_missing_or_mistyped_keys(self):
        good = record().to_json()
        variants = []
        variants.append({**good, "extra": 1})
        variants.append({key: value for key, value in good.items() if key != "routes"})
        variants.append({**good, "schema": "sandbox.native-target.v0"})
        variants.append({**good, "target_port": "8100"})
        variants.append({**good, "target_port": True})
        variants.append({**good, "services": {"wordpress": {}}})
        broken = json.loads(json.dumps(good))
        broken["services"][0]["compose_service"] = "wp"
        variants.append(broken)
        broken = json.loads(json.dumps(good))
        del broken["services"][0]["site_id"]
        variants.append(broken)
        broken = json.loads(json.dumps(good))
        broken["routes"][0]["weight"] = 1
        variants.append(broken)
        for index, data in enumerate(variants):
            with self.subTest(index=index):
                self.assertInvalid(lambda: NativeTargetRecord.from_json(data))
        self.assertInvalid(lambda: NativeTargetRecord.loads("not json"))
        self.assertInvalid(lambda: NativeTargetRecord.from_json([]))


class LoginUnitTests(unittest.TestCase):
    def test_unit_is_hardened_loopback_and_engine_free(self):
        text = login_unit.render_unit("hub-dev", 11100)
        for directive in ("DynamicUser=yes", "NoNewPrivileges=yes", "PrivateTmp=yes", "ProtectSystem=strict",
                          "ProtectHome=yes", "StateDirectory=sandbox-login/hub-dev",
                          "RuntimeDirectory=sandbox-login-hub-dev", "MemoryMax=128M",
                          "Environment=SANDBOX_LOGIN_NATIVE_LISTEN=127.0.0.1:11100",
                          "EnvironmentFile=/etc/sandbox-login/hub-dev.env", "CapabilityBoundingSet=",
                          "ExecStart=/usr/bin/python3 -I -B /usr/local/lib/sandbox-login/hub-dev/native_main.py"):
            self.assertIn(directive + "\n", text)
        self.assertNotIn("0.0.0.0", text)
        self.assertNotIn("docker", text.lower())
        self.assertNotIn("SANDBOX_LOGIN_CONFIG", text)
        self.assertEqual(login_unit.unit_path("hub-dev"), "/etc/systemd/system/sandbox-login@hub-dev.service")

    def test_unit_refuses_bad_names_ports_and_python(self):
        for args in (("hub dev", 11100), ("../x", 11100), ("hub-dev", 80), ("hub-dev", 70000),
                     ("hub-dev", "11100")):
            with self.subTest(args=args), self.assertRaises(NativeHostingError):
                login_unit.render_unit(*args)
        with self.assertRaises(NativeHostingError):
            login_unit.render_unit("hub-dev", 11100, python="python3")
        with self.assertRaises(NativeHostingError):
            login_unit.render_unit("hub-dev", 11100, python="/usr/bin/python3 %h")

    def test_environment_file_carries_config_and_refuses_unsafe_secrets(self):
        text = login_unit.render_environment({"entries": {}}, {"SANDBOX_LOGIN_VOUCH_KEY": "k" * 40})
        first, second = text.splitlines()
        self.assertEqual(json.loads(base64.b64decode(first.split("=", 1)[1])), {"entries": {}})
        self.assertEqual(second, "SANDBOX_LOGIN_VOUCH_KEY='" + "k" * 40 + "'")
        for key, value in (("SANDBOX_LOGIN_VOUCH_KEY", "a'b"), ("SANDBOX_LOGIN_VOUCH_KEY", "a\nb"),
                           ("SANDBOX_LOGIN_VOUCH_KEY", "a\\b"), ("SANDBOX_LOGIN_VOUCH_KEY", ""),
                           ("OTHER", "x")):
            with self.subTest(key=key), self.assertRaises(NativeHostingError) as caught:
                login_unit.render_environment({}, {key: value})
            self.assertEqual(caught.exception.code, "login_secret_unsupported")
            if value:
                self.assertNotIn(value, caught.exception.message)

    def test_install_start_status_remove_lifecycle(self):
        host = SystemdHost()
        controller = LoginUnitController(host, privileged=("sudo", "-n"))
        self.assertEqual(controller.status("hub-dev")["state"], "absent")
        installed = controller.install_or_update("hub-dev", 11100, {"entries": {}},
                                                 {"SANDBOX_LOGIN_VOUCH_KEY": "s" * 40})
        self.assertTrue(installed["ok"])
        self.assertEqual(host.files["/etc/sandbox-login/hub-dev.env"][0], "0600")
        self.assertEqual(host.files["/etc/systemd/system/sandbox-login@hub-dev.service"][0], "0644")
        self.assertEqual(host.files["/usr/local/lib/sandbox-login/hub-dev/runtime.py"][1],
                         (ROOT / "sandbox/hosting/login_service/runtime.py").read_text())
        self.assertIn("127.0.0.1:11100", host.files["/etc/systemd/system/sandbox-login@hub-dev.service"][1])
        # The secret travels on stdin only, never in argv.
        self.assertFalse(any("s" * 40 in part for call in host.calls for part in call))
        self.assertEqual(controller.status("hub-dev")["state"], "inactive")
        self.assertEqual(controller.start("hub-dev")["state"], "active")
        self.assertIn(["sudo", "-n", "systemctl", "enable", "--now", "sandbox-login@hub-dev.service"], host.calls)
        self.assertEqual(controller.stop("hub-dev")["state"], "inactive")
        removed = controller.remove("hub-dev")
        self.assertEqual((removed["state"], removed["was"]), ("absent", "inactive"))
        self.assertEqual(host.files, {})
        # Idempotent: removing an absent unit succeeds without a disable.
        host.calls.clear()
        self.assertEqual(controller.remove("hub-dev")["was"], "absent")
        self.assertFalse(any("disable" in call for call in host.calls))
        self.assertEqual(controller.stop("hub-dev")["state"], "absent")
        # Status reads never use the privileged prefix.
        self.assertTrue(all(call[0] == "systemctl" for call in host.calls if "is-active" in call or "show" in call))

    def test_status_reads_not_found_and_exit_four_as_absent(self):
        controller = LoginUnitController(lambda argv, **kw: Completed(3) if "is-active" in argv else
                                         Completed(0, "LoadState=not-found\nActiveState=inactive\n"),
                                         privileged=())
        self.assertEqual(controller.status("hub-dev")["state"], "absent")
        controller = LoginUnitController(lambda argv, **kw: Completed(4, "inactive"), privileged=())
        self.assertEqual(controller.status("hub-dev")["state"], "absent")
        controller = LoginUnitController(lambda argv, **kw: Completed(3) if "is-active" in argv else
                                         Completed(0, "LoadState=loaded\nActiveState=failed\n"), privileged=())
        self.assertEqual(controller.status("hub-dev")["state"], "failed")

    def test_unreadable_status_is_unknown_and_blocks_remove(self):
        def broken(argv, **kw):
            raise subprocess.TimeoutExpired(argv, 1)
        controller = LoginUnitController(broken, privileged=())
        self.assertEqual(controller.status("hub-dev")["state"], "unknown")
        with self.assertRaises(NativeHostingError) as caught:
            controller.remove("hub-dev")
        self.assertEqual(caught.exception.code, "login_unit_status_unknown")

    def test_refused_render_writes_nothing(self):
        host = SystemdHost()
        with self.assertRaises(NativeHostingError):
            LoginUnitController(host, privileged=()).install_or_update(
                "hub-dev", 11100, {}, {"SANDBOX_LOGIN_VOUCH_KEY": "bad'quote"})
        self.assertEqual(host.calls, [])

    def test_loader_serves_the_real_runtime_on_loopback_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "lib").mkdir()
            (root / "run").mkdir()
            (root / "lib" / "runtime.py").write_text(login_unit.runtime_source())
            (root / "lib" / "native_main.py").write_text(login_unit.NATIVE_LOADER)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            config = {"enabled_until_epoch": int(time.time()) + 3600, "session_ttl_seconds": 3600,
                      "capture": None, "entries": {}, "allowed_host_suffixes": [], "panel_share": {},
                      "vouch": False}
            encoded = login_unit.render_environment(config).split("=", 1)[1].strip()
            env = synthetic_environment({"SANDBOX_LOGIN_NATIVE_LISTEN": f"127.0.0.1:{port}",
                                         "RUNTIME_DIRECTORY": str(root / "run"),
                                         "SANDBOX_LOGIN_CONFIG": encoded})
            child = subprocess.Popen([sys.executable, "-I", "-B", str(root / "lib" / "native_main.py")],
                                     env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                status = None
                for _attempt in range(100):
                    try:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1)
                    except urllib.error.HTTPError as exc:
                        status = exc.code
                        break
                    except OSError:
                        time.sleep(0.05)
                self.assertEqual(status, 404)
                with self.assertRaises(OSError):
                    socket.create_connection(("127.0.0.1", 8080), timeout=0.2).close() \
                        if False else _refused_if_free(8080)
            finally:
                child.terminate()
                _out, err = child.communicate(timeout=10)
            self.assertIn("started", err)
            self.assertEqual(sorted(path.name for path in (root / "run").iterdir()), ["used"])

    def test_loader_refuses_a_non_loopback_listen(self):
        with tempfile.TemporaryDirectory() as directory:
            loader = Path(directory) / "native_main.py"
            loader.write_text(login_unit.NATIVE_LOADER)
            result = subprocess.run([sys.executable, "-I", "-B", str(loader)], capture_output=True, text=True,
                                    timeout=30, env=synthetic_environment({
                                        "SANDBOX_LOGIN_NATIVE_LISTEN": "0.0.0.0:18080",
                                        "RUNTIME_DIRECTORY": directory}))
        self.assertEqual(result.returncode, 1)
        self.assertIn("refused code=native_listen_invalid", result.stderr)


def _refused_if_free(port):
    """Raise OSError unless something else already listens on the container default port."""
    with socket.socket() as sock:
        sock.settimeout(0.2)
        if sock.connect_ex(("127.0.0.1", port)) != 0:
            raise OSError("nothing on the container default port")
    raise unittest.SkipTest(f"port {port} is in use on this machine; cannot check the default is unused")


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.rex = FakeRex()
        self.host = SystemdHost(state="active")
        self.host.files["/etc/systemd/system/sandbox-login@hub-dev.service"] = ("0644", "unit")
        self.controller = LoginUnitController(self.host, privileged=())
        self.probed = []

    def http(self, status=200):
        def probe(url, *, timeout):
            self.probed.append(url)
            return status
        return probe

    def test_probe_reads_every_kind_without_spawning(self):
        with no_processes():
            result = services.probe_native_target(record(), rex_client=self.rex, http_probe=self.http(),
                                                  unit_status=self.controller.status)
        self.assertTrue(result["ok"], result)
        rows = {row["name"]: row for row in result["services"]}
        self.assertEqual(rows["wordpress"]["state"], "running")
        self.assertTrue(rows["wordpress"]["site_id_match"])
        self.assertEqual(rows["hub"]["http_status"], 200)
        self.assertEqual(rows["gate"]["state"], "active")
        self.assertEqual(self.probed, ["http://127.0.0.1:18300/api/healthz"])
        self.assertEqual(self.rex.calls, [("site", "info", "sb-hub-dev.rex")])

    def test_probe_reports_unhealthy_states(self):
        self.rex.sites["sb-hub-dev.rex"]["id"] = "other"
        self.host.state = "failed"
        result = services.probe_native_target(record(), rex_client=self.rex, http_probe=self.http(503),
                                              unit_status=self.controller.status)
        self.assertFalse(result["ok"])
        rows = {row["name"]: row for row in result["services"]}
        self.assertFalse(rows["wordpress"]["site_id_match"])
        self.assertEqual(rows["hub"]["state"], "unhealthy")
        self.assertEqual(rows["gate"]["state"], "failed")

        def unreachable(url, *, timeout):
            raise ConnectionRefusedError()
        result = services.probe_native_target(record(services_=(upstream(),), routes=(), login_port=None),
                                              http_probe=unreachable)
        self.assertEqual(result["services"][0]["state"], "unreachable")

    def test_exec_runs_through_rex_on_owned_sites_only(self):
        with no_processes():
            result = services.exec_native_service(record(), "wordpress", ["wp", "option", "get", "home"],
                                                  rex_client=self.rex, key="job-1", timeout=120)
        self.assertEqual(result.stdout, "ok\n")
        self.assertEqual(self.rex.runs, [("job-1", ["wp", "option", "get", "home"],
                                          "/home/sb/sandbox/runtime/hosts/hub/dev/wp", 120)])
        for name, code in (("hub", "unsupported_native_exec"), ("gate", "unsupported_native_exec"),
                           ("nope", "unknown_native_service")):
            with self.subTest(name=name), self.assertRaises(NativeHostingError) as caught:
                services.exec_native_service(record(), name, ["true"], rex_client=self.rex, key="k")
            self.assertEqual(caught.exception.code, code)
        for argv, timeout, key in (([], 10, "k"), (["a\x00"], 10, "k"), (["wp"], 0, "k"),
                                   (["wp"], 99999, "k"), (["wp"], 10, " "), ("wp", 10, "k")):
            with self.subTest(argv=argv, timeout=timeout), self.assertRaises(NativeHostingError) as caught:
                services.exec_native_service(record(), "wordpress", argv, rex_client=self.rex, key=key,
                                             timeout=timeout)
            self.assertEqual(caught.exception.code, "native_exec_invalid")
        self.assertEqual(len(self.rex.runs), 1)

    def test_exec_puts_rexenv_php_first_on_path(self):
        # The host php may lack mysqli; wp is a phar run by the first php on PATH.
        with rexenv_php("8.3") as php_dir, no_processes():
            services.exec_native_service(record(), "wordpress", ["wp", "option", "get", "home"],
                                         rex_client=self.rex, key="job-1")
        self.assertEqual(self.rex.run_paths, [(php_dir,)])

    def test_a_missing_php_build_is_a_native_hosting_error(self):
        with rexenv_php("8.2"), no_processes(), self.assertRaises(NativeHostingError) as caught:
            services.exec_native_service(record(), "wordpress", ["wp"], rex_client=self.rex, key="k")
        self.assertEqual(caught.exception.code, "rexenv_php_unavailable")
        self.assertEqual(self.rex.runs, [])

    def test_destroy_removes_owned_parts_and_preserves_upstream(self):
        removed_routes, removed_dirs = [], []
        with no_processes():
            result = services.destroy_native_target(
                record(), rex_client=self.rex, login_controller=self.controller,
                route_remover=lambda rec: removed_routes.append(rec.incarnation_id) or {"removed": 3},
                wp_dir_remover=lambda path: removed_dirs.append(path) or {"removed": True})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["upstream_preserved"], ["hub"])
        self.assertEqual([step["step"] for step in result["steps"]], ["routes", "login-gate", "rexenv-site"])
        self.assertEqual(removed_routes, [INCARNATION])
        self.assertEqual(removed_dirs, ["/home/sb/sandbox/runtime/hosts/hub/dev/wp"])
        self.assertEqual(self.rex.sites, {})
        self.assertIn(("site", "delete", "sb-hub-dev.rex", "--yes"), self.rex.calls)
        self.assertEqual(self.host.state, "absent")
        self.assertEqual(self.host.files, {})
        self.assertEqual(self.probed, [])
        # Nothing ever names the upstream service to rex or systemd.
        everything = [part for call in self.host.calls for part in call] + \
                     [part for call in self.rex.calls for part in call]
        self.assertFalse(any("hub:" in part or "18300" in part for part in everything))

        # A re-run after success is a clean no-op.
        again = services.destroy_native_target(
            record(), rex_client=self.rex, login_controller=self.controller,
            route_remover=lambda rec: {"removed": 0}, wp_dir_remover=lambda path: {"removed": False})
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["steps"][-1]["site"], "absent")

    def test_destroy_refuses_before_any_effect(self):
        calls = []
        result = services.destroy_native_target(
            record(services_=(site(site_id=None), upstream()), routes=(), login_port=None),
            rex_client=self.rex, wp_dir_remover=calls.append)
        self.assertEqual((result["ok"], result["code"]), (False, "site_id_missing"))
        result = services.destroy_native_target(record(), rex_client=self.rex, login_controller=self.controller,
                                                wp_dir_remover=calls.append)
        self.assertEqual((result["ok"], result["code"]), (False, "route_remover_required"))
        self.assertEqual((calls, self.rex.calls, self.host.calls), ([], [], []))

    def test_destroy_keeps_a_site_whose_id_differs(self):
        self.rex.sites["sb-hub-dev.rex"]["id"] = "someone-else"
        removed = []
        result = services.destroy_native_target(
            record(), rex_client=self.rex, login_controller=self.controller,
            route_remover=lambda rec: {}, wp_dir_remover=removed.append)
        self.assertEqual((result["ok"], result["code"]), (False, "site_id_mismatch"))
        self.assertIn("sb-hub-dev.rex", self.rex.sites)
        self.assertNotIn(("site", "delete", "sb-hub-dev.rex", "--yes"), self.rex.calls)
        self.assertEqual(removed, [])

    def test_destroy_stops_when_a_step_fails(self):
        def failing(rec):
            raise NativeHostingError("route_removal_failed", "edge refused")
        result = services.destroy_native_target(record(), rex_client=self.rex, login_controller=self.controller,
                                                route_remover=failing, wp_dir_remover=lambda p: None)
        self.assertEqual(result["code"], "route_removal_failed")
        self.assertEqual(self.host.state, "active")
        self.assertEqual(self.rex.calls, [])

        class StuckRex(FakeRex):
            def rex(self, *argv, timeout=120):
                if argv[1] == "delete":
                    self.calls.append(argv)
                    return {}
                return super().rex(*argv, timeout=timeout)
        stuck = StuckRex()
        kept = []
        result = services.destroy_native_target(record(), rex_client=stuck, login_controller=self.controller,
                                                route_remover=lambda rec: {}, wp_dir_remover=kept.append)
        self.assertEqual(result["code"], "site_delete_unconfirmed")
        self.assertEqual(kept, [])

        class DownRex(FakeRex):
            def rex(self, *argv, timeout=120):
                raise RexError("rexenv_not_running", "rex: RexEnv is not running", returncode=2)
        result = services.destroy_native_target(record(), rex_client=DownRex(), login_controller=self.controller,
                                                route_remover=lambda rec: {}, wp_dir_remover=kept.append)
        self.assertEqual(result["code"], "rexenv_not_running")
        self.assertEqual(kept, [])

    def test_heal_starts_owned_services_and_only_reports_upstream(self):
        self.rex.sites["sb-hub-dev.rex"]["status"] = "stopped"
        self.host.state = "failed"
        with no_processes():
            result = services.heal_native_target(record(), rex_client=self.rex, login_controller=self.controller,
                                                 http_probe=self.http(502))
        rows = {row["name"]: row for row in result["services"]}
        self.assertEqual(rows["wordpress"]["action"], "started")
        self.assertTrue(rows["wordpress"]["healthy"])
        self.assertEqual(rows["gate"]["action"], "started")
        self.assertEqual(rows["gate"]["state"], "active")
        self.assertEqual(rows["hub"]["action"], "none")
        self.assertIn("externally managed", rows["hub"]["note"])
        self.assertFalse(result["ok"])
        self.assertEqual(sorted(result["restarted"]), ["gate", "wordpress"])
        self.assertIn(("site", "start", "sb-hub-dev.rex"), self.rex.calls)

    def test_heal_never_starts_a_mismatched_or_absent_site_or_missing_unit(self):
        self.rex.sites["sb-hub-dev.rex"] = {"id": "other", "status": "stopped"}
        self.host.state = "absent"
        self.host.files.clear()
        result = services.heal_native_target(record(), rex_client=self.rex, login_controller=self.controller,
                                             http_probe=self.http())
        rows = {row["name"]: row for row in result["services"]}
        self.assertEqual((rows["wordpress"]["action"], rows["wordpress"]["code"]), ("none", "site_id_mismatch"))
        self.assertEqual((rows["gate"]["action"], rows["gate"]["state"]), ("none", "absent"))
        self.assertNotIn(("site", "start", "sb-hub-dev.rex"), self.rex.calls)
        self.assertFalse(any("enable" in call for call in self.host.calls))
        self.rex.sites.clear()
        result = services.heal_native_target(record(services_=(site(),), routes=(), login_port=None),
                                             rex_client=self.rex)
        self.assertEqual(result["services"][0]["state"], "absent")
        self.assertEqual(result["restarted"], [])

    def test_default_wp_dir_remover_refuses_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            real = base / "x" / "real" / "wp"
            real.mkdir(parents=True)
            (real / "index.php").write_text("<?php")
            link = base / "x" / "link"
            link.symlink_to(real.parent)
            with self.assertRaises(NativeHostingError) as caught:
                services.remove_owned_wp_dir(str(link / "wp"))
            self.assertEqual(caught.exception.code, "wp_dir_unsafe")
            self.assertTrue(real.exists())
            self.assertEqual(services.remove_owned_wp_dir(str(real))["removed"], True)
            self.assertFalse(real.exists())
            self.assertEqual(services.remove_owned_wp_dir(str(real))["state"], "absent")

    def test_loopback_probe_refuses_other_hosts(self):
        for url in ("http://10.0.0.1:80/x", "http://127.0.0.1:80/../x", "http://127.0.0.1:80/x?y=1"):
            with self.subTest(url=url), self.assertRaises(NativeHostingError):
                services.loopback_http_probe(url)


class PackageBoundaryTests(unittest.TestCase):
    def test_package_never_names_a_container_engine(self):
        for path in sorted((ROOT / "sandbox/hosting/native").glob("*.py")):
            with self.subTest(path=path.name):
                self.assertNotIn("docker", path.read_text().lower())


if __name__ == "__main__":
    unittest.main()
