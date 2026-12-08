"""RexEnv slice 4: nginx instance routes and the Docker-less storage floor."""
from __future__ import annotations

import base64
import contextlib
import io
import json
import re
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sandbox.hosting import front_door
from sandbox.hosting.front_door import nginx
from sandbox.resources import storage_floor as sf
from tests.subprocess_support import run_test_process

INC_A = "inc_" + "a" * 32
INC_B = "inc_" + "b" * 32
INC_OLD = "inc_" + "c" * 32
GB = sf.GB


def _route(incarnation, name, hosts, **kwargs):
    options = {"cert_path": "/etc/letsencrypt/live/x/fullchain.pem",
               "key_path": "/etc/letsencrypt/live/x/privkey.pem"}
    options.update(kwargs)
    return nginx.render_instance_route(incarnation_id=incarnation, instance_name=name,
                                       hostnames=hosts, **options)


class FakeNginxHost:
    """The remote's conf.d as a dict; every remote primitive is patched onto it."""

    def __init__(self):
        self.files: dict[str, str] = {}
        self.removed: list[str] = []

    def read_route_strict(self, entry, name):
        return self.files.get(nginx.route_file(name))

    def apply_route(self, entry, name, content, *, operation="apply", log=None):
        path = nginx.route_file(name)
        self.files[path] = content
        return {"state": "changed", "digest": "d", "file": path}

    def remove_route_and_certificates(self, entry, name):
        path = nginx.route_file(name)
        self.files.pop(path, None)
        self.removed.append(path)
        return {"state": "removed", "file": path, "certificates_removed": True}

    def python_program(self, entry, program, payload, *, timeout=90):
        rows = [{"file": path, "readable": True, "content": text}
                for path, text in sorted(self.files.items())
                if nginx.incarnation_of_file(path)]
        return {"ok": True, "routes": rows}

    @contextlib.contextmanager
    def patched(self):
        with mock.patch.object(nginx, "read_route_strict", self.read_route_strict), \
                mock.patch.object(nginx, "apply_route", self.apply_route), \
                mock.patch.object(nginx, "remove_route_and_certificates",
                                  self.remove_route_and_certificates), \
                mock.patch.object(nginx, "_python_program", self.python_program), \
                mock.patch.object(nginx, "preflight", return_value={"version": [1, 26, 0]}), \
                mock.patch.object(nginx, "_record_proxied", return_value=False), \
                mock.patch.object(nginx, "public_certificate_present", return_value=True), \
                mock.patch.object(nginx, "ensure_public_certificate",
                                  side_effect=lambda e, n, h: (*nginx.public_paths(n), {})), \
                mock.patch("sandbox.hosting.endpoints.runtime.policy", return_value={}), \
                mock.patch.object(nginx, "_ssh", side_effect=AssertionError("no ssh")):
            yield self


class InstanceRouteRenderTests(unittest.TestCase):
    def test_route_proxies_to_the_shared_forward_with_the_exact_host(self):
        conf = _route(INC_A, "sb-acc-a", ["a.example.com"])
        self.assertIn("proxy_pass http://127.0.0.1:28088;", conf)
        self.assertIn("proxy_set_header Host a.example.com;", conf)
        self.assertIn("proxy_set_header X-Forwarded-Proto https;", conf)
        self.assertIn("proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;", conf)
        self.assertNotIn("default_server", conf)
        self.assertEqual(conf.count("return 444;"), 2)  # TLS and port-80 servers
        self.assertIsNotNone(nginx.route_marker(conf))
        self.assertEqual(nginx._probe_host(conf), "a.example.com")
        self.assertEqual(nginx.instance_route_file(INC_A),
                         "/etc/nginx/conf.d/sandbox-inst-" + INC_A + ".conf")
        self.assertTrue(nginx.is_sandbox_file(nginx.instance_route_file(INC_A)))

    def test_each_hostname_gets_its_own_host_header(self):
        conf = _route(INC_A, "sb-acc-a", ["a.example.com", "www.a.example.com"])
        self.assertIn("proxy_set_header Host a.example.com;", conf)
        self.assertIn("proxy_set_header Host www.a.example.com;", conf)
        self.assertIn("server_name a.example.com www.a.example.com;", conf)

    def test_header_round_trips_and_binds_the_file_name(self):
        conf = _route(INC_A, "sb-acc-a", ["a.example.com"])
        parsed = nginx.parse_instance_route(conf, file=nginx.instance_route_file(INC_A))
        self.assertEqual(parsed["incarnation_id"], INC_A)
        self.assertEqual(parsed["instance_name"], "sb-acc-a")
        self.assertEqual(parsed["hostnames"], ["a.example.com"])
        self.assertEqual(parsed["port"], 28088)
        self.assertIsNone(nginx.parse_instance_route(conf, file=nginx.instance_route_file(INC_B)))
        self.assertIsNone(nginx.parse_instance_route(conf.replace("Incarnation: " + INC_A, "Incarnation: inc_bad")))

    def test_bootstrap_renders_port_80_only(self):
        conf = _route(INC_A, "sb-acc-a", ["a.example.com"], cert_path=None, key_path=None)
        self.assertNotIn("listen 443", conf)
        self.assertIn("/.well-known/acme-challenge/", conf)
        with self.assertRaises(ValueError):
            _route(INC_A, "sb-acc-a", ["a.example.com"], key_path=None)

    def test_validation_refuses_unsafe_values(self):
        bad = [
            dict(incarnation_id="inc_ABC", instance_name="a", hostnames=["a.example.com"]),
            dict(incarnation_id="../" + INC_A, instance_name="a", hostnames=["a.example.com"]),
            dict(incarnation_id=INC_A, instance_name="A b", hostnames=["a.example.com"]),
            dict(incarnation_id=INC_A, instance_name="a", hostnames=[]),
            dict(incarnation_id=INC_A, instance_name="a", hostnames="a.example.com"),
            dict(incarnation_id=INC_A, instance_name="a", hostnames=["*.example.com"]),
            dict(incarnation_id=INC_A, instance_name="a", hostnames=["A.example.com"]),
            dict(incarnation_id=INC_A, instance_name="a", hostnames=["localhost"]),
            dict(incarnation_id=INC_A, instance_name="a", hostnames=["10.0.0.1"]),
            dict(incarnation_id=INC_A, instance_name="a", hostnames=["a.example.com;evil"]),
            dict(incarnation_id=INC_A, instance_name="a", hostnames=["a.example.com"] * 2),
            dict(incarnation_id=INC_A, instance_name="a", hostnames=["a.example.com"], port=80),
            dict(incarnation_id=INC_A, instance_name="a", hostnames=["a.example.com"], port=True),
            dict(incarnation_id=INC_A, instance_name="a", hostnames=["a.example.com"], port="28088"),
        ]
        for kwargs in bad:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                nginx.validate_instance_route(**kwargs)

    def test_hosted_stack_rendering_is_unchanged_by_the_new_surface(self):
        validated = {"routes": [{"hostname": "h.example.com", "mode": "serve", "primary": True}],
                     "robots": "deny", "basic_auth": None}
        conf = nginx.render_host_conf(validated, 18001, name="host-x", cert_path="/c", key_path="/k")
        self.assertIn("proxy_set_header Host $host;", conf)
        self.assertNotIn("Sandbox-Instance-", conf)
        self.assertIsNone(nginx.parse_instance_route(conf))
        self.assertIsNone(nginx.incarnation_of_file(nginx.route_file("host-x")))


class InstanceRouteLifecycleTests(unittest.TestCase):
    entry = {"front_door": "nginx", "ssh": "u@h"}

    def test_two_sites_on_one_port_prune_by_incarnation_only(self):
        host = FakeNginxHost()
        with host.patched():
            nginx.configure_instance_route(self.entry, incarnation_id=INC_A, instance_name="sb-acc-a",
                                           hostnames=["a.example.com"])
            result = nginx.configure_instance_route(self.entry, incarnation_id=INC_B,
                                                    instance_name="sb-acc-b",
                                                    hostnames=["b.example.com"])
            self.assertEqual(result["upstream"], "127.0.0.1:28088")
            listed = nginx.list_instance_routes(self.entry)
            self.assertEqual(listed["unparsed"], [])
            self.assertEqual({r["incarnation_id"] for r in listed["routes"]}, {INC_A, INC_B})
            self.assertEqual({r["port"] for r in listed["routes"]}, {28088})
            self.assertEqual(nginx.instance_route_hostnames(listed["routes"], INC_A), ["a.example.com"])

            removed = nginx.prune_instance_routes(self.entry, [INC_A])
            self.assertEqual([r["incarnation_id"] for r in removed], [INC_A])
            remaining = nginx.list_instance_routes(self.entry)["routes"]
            self.assertEqual([r["incarnation_id"] for r in remaining], [INC_B])
            self.assertIn("proxy_set_header Host b.example.com;",
                          host.files[nginx.instance_route_file(INC_B)])
            # Removing again is idempotent and still never touches site B.
            self.assertEqual(nginx.remove_instance_route(self.entry, INC_A)["state"], "absent")
            self.assertIn(nginx.instance_route_file(INC_B), host.files)

    def test_reexpose_rewrites_only_its_own_file(self):
        host = FakeNginxHost()
        with host.patched():
            for inc, name, hosts in ((INC_A, "sb-acc-a", ["a.example.com"]),
                                     (INC_B, "sb-acc-b", ["b.example.com"])):
                nginx.configure_instance_route(self.entry, incarnation_id=inc,
                                               instance_name=name, hostnames=hosts)
            before_b = host.files[nginx.instance_route_file(INC_B)]
            nginx.configure_instance_route(self.entry, incarnation_id=INC_A, instance_name="sb-acc-a",
                                           hostnames=["a2.example.com"])
            routes = nginx.list_instance_routes(self.entry)["routes"]
            self.assertEqual(nginx.instance_route_hostnames(routes, INC_A), ["a2.example.com"])
            self.assertEqual(host.files[nginx.instance_route_file(INC_B)], before_b)
            self.assertEqual(host.removed, [])

    def test_stale_incarnations_are_named_then_removed_exactly(self):
        host = FakeNginxHost()
        with host.patched():
            for inc, name, hosts in ((INC_OLD, "sb-acc-a", ["old.example.com"]),
                                     (INC_A, "sb-acc-a", ["a.example.com"]),
                                     (INC_B, "sb-acc-b", ["b.example.com"])):
                nginx.configure_instance_route(self.entry, incarnation_id=inc,
                                               instance_name=name, hostnames=hosts)
            routes = nginx.list_instance_routes(self.entry)["routes"]
            stale = nginx.stale_instance_incarnations(routes, instance_name="sb-acc-a",
                                                      current_incarnation=INC_A)
            self.assertEqual(stale, [INC_OLD])
            nginx.prune_instance_routes(self.entry, stale)
            self.assertEqual(host.removed, [nginx.instance_route_file(INC_OLD)])
            self.assertEqual(sorted(r["incarnation_id"] for r in
                                    nginx.list_instance_routes(self.entry)["routes"]),
                             sorted([INC_A, INC_B]))

    def test_foreign_or_tampered_file_is_never_replaced_or_removed(self):
        host = FakeNginxHost()
        path = nginx.instance_route_file(INC_A)
        host.files[path] = _route(INC_B, "sb-acc-b", ["b.example.com"])  # header names B
        with host.patched():
            for call in (lambda: nginx.remove_instance_route(self.entry, INC_A),
                         lambda: nginx.configure_instance_route(
                             self.entry, incarnation_id=INC_A, instance_name="sb-acc-a",
                             hostnames=["a.example.com"])):
                with self.assertRaises(front_door.FrontDoorError) as ctx:
                    call()
                self.assertEqual(ctx.exception.code, "front_door_route_not_owned")
            self.assertEqual(nginx.list_instance_routes(self.entry)["unparsed"], [path])
        self.assertEqual(host.removed, [])
        self.assertIn("b.example.com", host.files[path])

    def test_invalid_incarnation_refuses_before_any_remote_call(self):
        with mock.patch.object(nginx, "_ssh", side_effect=AssertionError("no ssh")):
            for value in ("inc_x", "", None, "inc_" + "a" * 31 + "/"):
                with self.assertRaises(ValueError):
                    nginx.remove_instance_route(self.entry, value)
                with self.assertRaises(ValueError):
                    nginx.prune_instance_routes(self.entry, [value])

    def test_listing_program_reads_only_instance_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp)
            (conf / f"sandbox-inst-{INC_A}.conf").write_text(_route(INC_A, "sb-acc-a", ["a.example.com"]))
            (conf / "sandbox-host-demo.conf").write_text("server {}\n")
            (conf / f"sandbox-inst-{INC_B}.conf").symlink_to(conf / "sandbox-host-demo.conf")
            program = nginx._INSTANCE_LIST_PROGRAM % {"conf_dir": str(conf),
                                                      "pattern": nginx._INSTANCE_FILE_RE.pattern}
            result = run_test_process([sys.executable, "-I", "-c", program],
                                      capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = json.loads(result.stdout)["routes"]
        self.assertEqual(len(rows), 2)
        readable = [row for row in rows if row["readable"]]
        self.assertEqual([Path(row["file"]).name for row in readable], [f"sandbox-inst-{INC_A}.conf"])
        self.assertFalse(any("server {}" in row.get("content", "") for row in rows))


class InstanceRouteDispatchTests(unittest.TestCase):
    def test_nginx_has_primitives_and_caddy_refuses(self):
        self.assertIs(front_door.instance_route_adapter({"front_door": "nginx"}), nginx)
        with self.assertRaises(front_door.FrontDoorError) as ctx:
            front_door.instance_route_adapter({})
        self.assertEqual(ctx.exception.code, "front_door_capability_unavailable")

    def test_manifest_still_refuses_instance_routes_on_nginx_until_wired(self):
        with self.assertRaises(front_door.FrontDoorError):
            front_door.require_capability({"front_door": "nginx"}, front_door.INSTANCE_ROUTES)


class DockerlessStorageFloorTests(unittest.TestCase):
    def run_program(self, root: Path, root_options=None):
        request = {"target": str(root / "deploy-src" / "proj"), "floor_bytes": None,
                   "default_estimate": 0, "window_seconds": sf.RESERVATION_WINDOW_SECONDS,
                   "reservations": None, "measure_only": True}
        scope = {"REQUEST": request}
        if root_options is not None:
            scope["ROOT_OPTIONS"] = root_options
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            exec(sf._PROGRAM, scope)
        return json.loads(buffer.getvalue().strip().splitlines()[-1])

    def test_storage_roots_measure_the_rexenv_root_without_docker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy = root / "deploy-src"
            deploy.mkdir()
            rexenv = root / "sandbox-rexenv"
            rexenv.mkdir()
            docker = root / "docker"  # absent
            self.assertEqual(sf.storage_roots(deploy, root, str(rexenv), False, str(docker)),
                             [str(deploy), str(rexenv)])
            docker.mkdir()
            # Docker present: unchanged, the RexEnv root is not added implicitly.
            self.assertEqual(sf.storage_roots(deploy, root, str(rexenv), False, str(docker)),
                             [str(deploy), str(docker)])
            self.assertEqual(sf.storage_roots(deploy, root, str(rexenv), True, str(docker)),
                             [str(deploy), str(docker), str(rexenv)])
            missing = str(root / "missing")
            self.assertEqual(sf.storage_roots(deploy, root, missing, False, str(root / "nodocker")),
                             [str(deploy)])
            self.assertEqual(sf.storage_roots(deploy, root, missing, True, str(root / "nodocker")),
                             [str(deploy), missing])

    def test_program_measures_a_temp_rexenv_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "deploy-src").mkdir()
            (root / "sandbox-rexenv").mkdir()
            payload = self.run_program(root, (str(root / "sandbox-rexenv"), True))
            self.assertEqual(payload["status"], "complete")
            self.assertIsInstance(payload["free_bytes"], int)
            # A required data root that is missing cannot be measured: refuse.
            payload = self.run_program(root, (str(root / "absent-rexenv"), True))
            self.assertEqual(payload, {"status": "unavailable", "reason": "statvfs_failed"})
            # Without ROOT_OPTIONS the program keeps its defaults.
            self.assertEqual(self.run_program(root)["status"], "complete")

    def test_default_probe_call_and_program_text_are_unchanged(self):
        captured = []

        def fake_ssh(remote, command, timeout):
            captured.append(command)
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {"status": "complete", "free_bytes": 100 * GB}))
        with mock.patch.object(sf, "ssh_run", side_effect=fake_ssh):
            self.assertEqual(sf.remote_free_space({})["status"], "complete")
            self.assertEqual(sf.remote_free_space({}, owned_native=True)["status"], "complete")
            self.assertEqual(sf.remote_free_space(
                {}, rexenv_data_root="/srv/rexenv")["status"], "complete")

        def program(command):
            inner = shlex.split(command)[2]
            encoded = re.search(r"b64decode\('([^']+)'\)", inner).group(1)
            return base64.b64decode(encoded).decode()
        self.assertEqual(program(captured[0]).split("\n", 1)[1], sf._PROGRAM)
        self.assertIn("ROOT_OPTIONS = ('/var/lib/sandbox-rexenv', True)", program(captured[1]))
        self.assertIn("ROOT_OPTIONS = ('/srv/rexenv', False)", program(captured[2]))
        with mock.patch.object(sf, "_run_probe", return_value=None) as probe:
            sf.remote_storage_floor_admission({"storage_floor_gb": 10}, "/h/deploy-src/x")
        self.assertNotIn("root_options", probe.call_args.kwargs)

    def test_unsafe_data_root_refuses_without_probe(self):
        for value in ("relative", "/var/lib/../etc", "/var/lib/sandbox-rexenv/", "/a b",
                      "/x;rm", "//double", 7):
            with self.subTest(value=value), \
                    mock.patch.object(sf, "_run_probe", side_effect=AssertionError("probe")):
                decision = sf.remote_storage_floor_admission(
                    {"storage_floor_gb": 10}, "/h/deploy-src/x", rexenv_data_root=value)
                self.assertFalse(decision["ok"])
                self.assertEqual(decision["reason"], "measurement_unavailable")
                self.assertEqual(sf.remote_free_space({}, rexenv_data_root=value)["status"],
                                 "unavailable")
                self.assertFalse(sf.remote_storage_floor_inspection(
                    {"storage_floor_gb": 10}, "/h/deploy-src/x", rexenv_data_root=value)["ok"])

    def test_owned_native_admission_passes_options_to_the_probe(self):
        complete = {"status": "complete", "free_bytes": 100 * GB, "reserved_bytes": 0,
                    "history_bytes": None, "estimate_bytes": 5 * GB,
                    "estimate_source": "default", "admitted": True}
        with mock.patch.object(sf, "_run_probe", return_value=complete) as probe:
            decision = sf.remote_storage_floor_admission(
                {"storage_floor_gb": 10}, "/h/deploy-src/x", owned_native=True)
        self.assertTrue(decision["ok"])
        self.assertEqual(probe.call_args.kwargs["root_options"], (sf.REXENV_DATA_ROOT, True))


if __name__ == "__main__":
    unittest.main()
