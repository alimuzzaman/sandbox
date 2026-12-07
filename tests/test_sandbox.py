"""Unit tests for the per-project/modular sandbox tooling (specs 001 + 002).

Stdlib `unittest` only (no extra deps) — the .cli-venv already has PyYAML.
Run from the repo root:

    .cli-venv/bin/python -m unittest discover -s tests -v
    # or: ./sb selftest   (wraps this — see cmd_selftest)

These cover the pure/safe-to-test logic of the rewrite. Integration against a
live instance (doctor/wp/bridge over HTTP) is exercised separately.
"""
import os
import sys
import shutil
import subprocess
import tempfile
import unittest
import json
import importlib
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sandbox.cli  # noqa: E402  (registers command modules on import)
import sandbox.core as core  # noqa: E402
import sandbox.core._domains as domains_core  # noqa: E402
herd_core = importlib.import_module("sandbox.core._herd")  # noqa: E402
from sandbox.registry import COMMANDS  # noqa: E402
import sandbox_core  # noqa: E402


class TestPackageStructure(unittest.TestCase):
    def test_every_command_registered(self):
        # 39 commands + the `ui` alias (FR-007/FR-012: registry-driven dispatch).
        self.assertGreaterEqual(len(COMMANDS), 40)
        for name in ("up", "down", "status", "wp", "doctor", "snapshot",
                     "restore", "instances", "instance", "web", "open", "ui"):
            self.assertIn(name, COMMANDS, f"command {name!r} not registered")

    def test_no_default_instance_constant(self):
        # Spec 001: the legacy main/DEFAULT_INSTANCE model is gone.
        self.assertFalse(hasattr(core, "DEFAULT_INSTANCE"),
                         "DEFAULT_INSTANCE must not exist (per-project model)")

    def test_sb_is_thin_entry(self):
        # Constitution III: sb stays a small entry file; logic lives in sandbox/.
        n = len((ROOT / "sb").read_text().splitlines())
        self.assertLessEqual(n, 120, f"sb entry should be thin, got {n} lines")

    def test_entry_points_at_repo_root(self):
        self.assertEqual(core.ROOT, ROOT)
        self.assertEqual(core.ENTRY, ROOT / "sb")


class TestPureHelpers(unittest.TestCase):
    def test_deep_merge(self):
        a = {"x": 1, "n": {"a": 1, "b": 2}}
        b = {"y": 2, "n": {"b": 3, "c": 4}}
        out = core.deep_merge(a, b)
        self.assertEqual(out["x"], 1)
        self.assertEqual(out["y"], 2)
        self.assertEqual(out["n"], {"a": 1, "b": 3, "c": 4})  # nested merged, b wins

    def test_expand(self):
        self.assertEqual(core.expand("${home}/x", {"home": "/h"}), "/h/x")
        self.assertEqual(core.expand(["${a}", "z"], {"a": "1"}), ["1", "z"])
        self.assertEqual(core.expand({"k": "${a}"}, {"a": "v"}), {"k": "v"})

    def test_valid_server_passthrough(self):
        for s in ("apache", "nginx", "litespeed", "herd"):
            self.assertEqual(core._valid_server(s), s)

    def test_next_free_port_skips_used(self):
        # High ephemeral range, unlikely all bound; assert it honors `used`.
        used = {49210, 49211}
        p = core._next_free_port(49210, used)
        self.assertGreaterEqual(p, 49210)
        self.assertNotIn(p, used)


class TestToolsVenvPathAttestation(unittest.TestCase):
    def test_base_interpreter_lines_do_not_mark_a_valid_venv_as_relocated(self):
        with tempfile.TemporaryDirectory() as td:
            venv = Path(td) / "tools"
            (venv / "bin").mkdir(parents=True)
            (venv / "bin" / "python").write_text("", encoding="utf-8")
            (venv / "pyvenv.cfg").write_text(
                "home = /opt/homebrew/opt/python@3.14/bin\n"
                "executable = /opt/homebrew/Cellar/python@3.14/3.14.3/"
                "Frameworks/Python.framework/Versions/3.14/bin/python3.14\n",
                encoding="utf-8",
            )
            self.assertTrue(core._venv_paths_match(venv))

    def test_creation_command_detects_a_copied_venv(self):
        with tempfile.TemporaryDirectory() as td:
            venv = Path(td) / "new-tools"
            (venv / "bin").mkdir(parents=True)
            (venv / "bin" / "python").write_text("", encoding="utf-8")
            (venv / "pyvenv.cfg").write_text(
                "command = /usr/bin/python3 -m venv --without-pip "
                "/old/tools\n",
                encoding="utf-8",
            )
            self.assertFalse(core._venv_paths_match(venv))


class TestSnapshotNameValidation(unittest.TestCase):
    """Spec 002 FR-010: the bridge must reject path-traversal names."""

    def test_valid_names(self):
        for n in ("t1", "snap-2026", "my.snapshot_1", "A1"):
            self.assertTrue(core._valid_snapshot_name(n), n)

    def test_rejects_traversal_and_junk(self):
        for n in ("", "..", ".", "../x", "../../etc", "a/b", "/abs",
                  ".hidden", "-x", "_x", "a b", "a\nb", None):
            self.assertFalse(core._valid_snapshot_name(n), repr(n))


class TestRegistrySourcedResolution(unittest.TestCase):
    """Spec 001: resolve_instances is registry-sourced; no synthesized `main`."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="sb-test-rt-")
        self._old = os.environ.get("SANDBOX_RUNTIME")
        os.environ["SANDBOX_RUNTIME"] = self._tmp

    def tearDown(self):
        if self._old is None:
            os.environ.pop("SANDBOX_RUNTIME", None)
        else:
            os.environ["SANDBOX_RUNTIME"] = self._old
        import shutil
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_empty_registry_yields_no_instances(self):
        # No registry entries → no instances, and definitely no `main`.
        out = core.resolve_instances({})
        self.assertEqual(out, {})
        self.assertNotIn("main", out)

    def test_registry_crud_roundtrip(self):
        root = str(Path(self._tmp) / "proj")
        sandbox_core.registry_put(root, instance="proj-x", wordpress_port=8200)
        self.assertEqual(sandbox_core.registry_get(root)["instance"], "proj-x")
        self.assertEqual(
            sandbox_core.registry_find_instance("proj-x")["wordpress_port"], 8200)
        self.assertTrue(sandbox_core.registry_remove(root))

    def test_registry_preserves_additive_generic_instance_metadata(self):
        root = str(Path(self._tmp) / "generic.project")
        sandbox_core.registry_put(
            root,
            instance="generic-project",
            wordpress_port=8200,
            kind="compose",
            adapter="compose",
            display_name="generic.project",
            http_port=8080,
        )

        record = sandbox_core.registry_get(root)

        self.assertEqual(record["kind"], "compose")
        self.assertEqual(record["adapter"], "compose")
        self.assertEqual(record["display_name"], "generic.project")
        self.assertEqual(record["http_port"], 8080)
        self.assertEqual(record["wordpress_port"], 8200)

    def test_core_selftest_registry(self):
        # The shipped registry self-test (CRUD + lock + no lost updates).
        sandbox_core._selftest_registry()


class TestImageResolution(unittest.TestCase):
    """Pure version-pin → container-image mapping (server-aware)."""

    def test_web_image_defaults(self):
        self.assertEqual(core._web_image("apache"), "wordpress:latest")
        self.assertEqual(core._web_image("nginx"), "wordpress:php8.3-fpm")

    def test_web_image_php_pin(self):
        self.assertEqual(core._web_image("apache", "8.1"), "wordpress:php8.1")
        self.assertEqual(core._web_image("nginx", "8.2"), "wordpress:php8.2-fpm")
        self.assertEqual(core._web_image("litespeed", "8.1"),
                         "litespeedtech/openlitespeed:1.8.2-lsphp81")

    def test_litespeed_selects_releases_that_publish_the_php_pin(self):
        for php, release in (("7.4", "1.8.1"), ("8.3", "1.8.2"), ("8.5", "1.8.4")):
            with self.subTest(php=php):
                self.assertEqual(
                    core._web_image("litespeed", php),
                    f"litespeedtech/openlitespeed:{release}-lsphp{php.replace('.', '')}",
                )

    def test_web_image_explicit_wins_but_not_default_sentinel(self):
        self.assertEqual(core._web_image("apache", explicit="my/img:1"), "my/img:1")
        self.assertEqual(core._web_image("apache", explicit="wordpress:latest"),
                         "wordpress:latest")

    def test_cli_image_follows_php(self):
        self.assertEqual(core._cli_image(), "wordpress:cli")
        self.assertEqual(core._cli_image("8.1"), "wordpress:cli-php8.1")


class TestTldValidation(unittest.TestCase):
    def test_norm_tld_valid(self):
        self.assertEqual(core._norm_tld("tst"), "tst")
        self.assertEqual(core._norm_tld(".TST"), "tst")
        self.assertEqual(core._norm_tld("  test "), "test")
        self.assertEqual(core._norm_tld(""), "")

    def test_norm_tld_invalid_exits(self):
        import contextlib
        import io
        for bad in ("bad/tld", "a_b", "has space"):
            with self.assertRaises(SystemExit), \
                 contextlib.redirect_stderr(io.StringIO()):
                core._norm_tld(bad)


class TestSiteUrl(unittest.TestCase):
    """site_url's deterministic paths (no proxy/valet probe involved)."""

    def test_no_domain_prefers_http_port_and_keeps_wordpress_port_fallback(self):
        self.assertEqual(core.site_url({"http_port": 8080, "wordpress_port": 8195}),
                         "http://localhost:8080")
        self.assertEqual(core.site_url({"wordpress_port": 8195}),
                         "http://localhost:8195")
        self.assertEqual(core.site_url({"domain": None, "wordpress_port": 9001}),
                         "http://localhost:9001")

    def test_herd_with_domain_is_https(self):
        self.assertEqual(
            core.site_url({"server": "herd", "domain": "x.test",
                           "wordpress_port": 8080}),
            "https://x.test")

    def test_persisted_clean_url_is_not_trusted_when_proxy_is_not_serving(self):
        with mock.patch.object(domains_core, "_sandbox_proxy_active",
                               return_value=False):
            self.assertEqual(
                core.site_url({
                    "url": "https://demo.tst",
                    "domain": "demo.tst",
                    "tld": "tst",
                    "wordpress_port": 8214,
                }),
                "http://localhost:8214",
            )

    def test_exact_clean_url_probe_waits_through_caddy_retry_window(self):
        with mock.patch.object(domains_core, "_caddyfile_has_route",
                               return_value=True), \
             mock.patch.object(domains_core, "_proxy_container_running",
                               return_value=True), \
             mock.patch.object(domains_core, "_sandbox_proxy_route_serving",
                               return_value=True) as serving:
            self.assertEqual(
                core.site_url({
                    "url": "https://demo.tst",
                    "domain": "demo.tst",
                    "tld": "tst",
                    "wordpress_port": 8214,
                }),
                "https://demo.tst",
            )

        self.assertEqual(serving.call_args.kwargs["timeout"], 9)


class TestCanonicalReachability(unittest.TestCase):
    """Apply/rollback health probes use the canonical URL and no redirects."""

    class _Response:
        def __init__(self, status):
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def getcode(self):
            return self.status

    class _Opener:
        def __init__(self, outcomes):
            self.outcomes = list(outcomes)
            self.calls = []

        def open(self, url, timeout):
            self.calls.append((url, timeout))
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return TestCanonicalReachability._Response(outcome)

    @staticmethod
    def _http_error(url, code):
        return urllib.error.HTTPError(url, code, "fixture", {}, None)

    def _probe(self, outcomes, *, timeout=None):
        import sandbox.core._instances as instances

        opener = self._Opener(outcomes)
        cfg = {"domain": "fixture.tst", "wordpress_port": 8188}
        # ``time`` and ``urllib`` are imported inside _wait_reachable; patching
        # the standard modules still affects those imports.
        import time
        with mock.patch.object(instances, "site_url",
                               return_value="https://fixture.tst") as site, \
                mock.patch.object(urllib.request, "build_opener",
                                  return_value=opener) as build, \
                mock.patch.object(time, "sleep") as sleep, \
                mock.patch("ssl._create_unverified_context",
                           return_value="fixture-context"):
            result = instances._wait_reachable(
                cfg, timeout=timeout if timeout is not None else len(outcomes))
        return result, opener, site, build, sleep

    def test_https_canonical_url_uses_no_redirect_and_unverified_tls(self):
        result, opener, site, build, _sleep = self._probe([301], timeout=1)

        self.assertTrue(result)
        site.assert_called_once_with({"domain": "fixture.tst",
                                      "wordpress_port": 8188})
        self.assertEqual(opener.calls, [("https://fixture.tst", 2)])
        handlers = build.call_args.args
        proxy_handlers = [handler for handler in handlers
                          if isinstance(handler, urllib.request.ProxyHandler)]
        self.assertEqual(len(proxy_handlers), 1)
        self.assertEqual(proxy_handlers[0].proxies, {})
        redirect_handlers = [handler for handler in handlers
                             if isinstance(handler, type)
                             and issubclass(handler,
                                            urllib.request.HTTPRedirectHandler)]
        self.assertEqual(len(redirect_handlers), 1)
        self.assertIsNone(redirect_handlers[0]().redirect_request(
            None, None, 301, "moved", {}, "https://other.invalid"))
        https_handlers = [handler for handler in handlers
                          if isinstance(handler, urllib.request.HTTPSHandler)]
        self.assertEqual(len(https_handlers), 1)
        self.assertEqual(https_handlers[0]._context, "fixture-context")

    def test_redirect_and_not_found_are_reachable_without_following(self):
        for status in (301, 404):
            with self.subTest(status=status):
                result, opener, _site, _build, _sleep = self._probe(
                    [self._http_error("https://fixture.tst", status)], timeout=1)
                self.assertTrue(result)
                self.assertEqual(len(opener.calls), 1)

    def test_server_error_and_transport_failure_retry_then_fail(self):
        result, opener, _site, _build, sleep = self._probe([
            self._http_error("https://fixture.tst", 500),
            OSError("connection refused"),
        ], timeout=2)

        self.assertFalse(result)
        self.assertEqual(len(opener.calls), 2)
        sleep.assert_called_once_with(1)


class TestCaddyBlocks(unittest.TestCase):
    def test_wildcard_domain_uses_separate_site_blocks(self):
        with tempfile.TemporaryDirectory() as td:
            cert = Path(td) / "example.tst.pem"
            key = Path(td) / "example.tst-key.pem"
            cert.write_text("cert")
            key.write_text("key")
            with mock.patch.object(domains_core, "_cert_paths", return_value=(cert, key)):
                rendered = core._caddy_block("example.tst", 8123, wildcard=True,
                                             secure=True)

        self.assertIn("http://example.tst {", rendered)
        self.assertIn("http://*.example.tst {", rendered)
        self.assertIn("\nexample.tst {\n", rendered)
        self.assertIn("\n*.example.tst {\n", rendered)
        self.assertNotIn("example.tst *.example.tst", rendered)
        self.assertNotIn("http://example.tst *.example.tst", rendered)

    def test_stale_certificate_does_not_force_https_redirect(self):
        with tempfile.TemporaryDirectory() as td:
            cert = Path(td) / "example.tst.pem"
            key = Path(td) / "example.tst-key.pem"
            cert.write_text("stale cert")
            key.write_text("stale key")
            with mock.patch.object(domains_core, "_cert_paths", return_value=(cert, key)):
                rendered = core._caddy_block("example.tst", 8123)

        self.assertIn("http://example.tst {", rendered)
        self.assertIn("reverse_proxy host.docker.internal:8123", rendered)
        self.assertNotIn("redir https://{host}{uri} 308", rendered)
        self.assertNotIn("\ntls /certs/example.tst.pem", rendered)

    def test_proxy_and_forward_auth_blocks_have_bounded_retries(self):
        with tempfile.TemporaryDirectory() as td:
            cert = Path(td) / "secure.tst.pem"
            key = Path(td) / "secure.tst-key.pem"
            cert.write_text("cert")
            key.write_text("key")
            activation_route = mock.Mock(token="route-token", route_id="route-id")
            with mock.patch.object(domains_core, "_cert_paths",
                                   return_value=(cert, key)):
                rendered_routes = (
                    core._caddy_block("plain.tst", 8123),
                    core._caddy_block("secure.tst", 8123, secure=True),
                    core._caddy_block("activation.tst", 8766,
                                      activation_route=activation_route),
                )

        self.assertIn("reverse_proxy host.docker.internal:8123", rendered_routes[0])
        self.assertIn("forward_auth host.docker.internal:8766", rendered_routes[2])
        for rendered in rendered_routes:
            self.assertIn("lb_retries 2", rendered)
            self.assertIn("lb_try_duration 8s", rendered)
            self.assertIn("lb_try_interval 250ms", rendered)
            self.assertIn(
                "transport http {\n            dial_timeout 3s\n"
                "            max_conns_per_host 64\n        }",
                rendered,
            )

    def test_regen_uses_registry_url_instead_of_stale_certificate(self):
        with tempfile.TemporaryDirectory() as td:
            proxy_dir = Path(td) / "proxy"
            caddyfile = proxy_dir / "Caddyfile"
            cert = Path(td) / "demo.tst.pem"
            key = Path(td) / "demo.tst-key.pem"
            cert.write_text("stale cert")
            key.write_text("stale key")
            instances = {"demo": {
                "domain": "demo.tst", "tld": "tst", "wordpress_port": 8123,
            }}
            registry = {"demo": {
                "instance": "demo", "domain": "demo.tst",
                "url": "http://localhost:8123", "root": "/tmp/demo",
            }}
            with mock.patch.object(domains_core, "PROXY_DIR", proxy_dir), \
                 mock.patch.object(domains_core, "PROXY_CADDYFILE", caddyfile), \
                 mock.patch.object(domains_core, "resolve_instances",
                                   return_value=instances), \
                 mock.patch.object(domains_core, "registry_all",
                                   return_value=registry), \
                 mock.patch.object(domains_core, "_cert_paths",
                                   return_value=(cert, key)):
                domains_core.regen_caddyfile({})
            rendered = caddyfile.read_text()

        self.assertIn("http://demo.tst {", rendered)
        self.assertNotIn("redir https://{host}{uri} 308", rendered)

    def test_regen_caddyfile_includes_generic_compose_route(self):
        with tempfile.TemporaryDirectory() as td:
            proxy_dir = Path(td) / "proxy"
            caddyfile = proxy_dir / "Caddyfile"
            generic = {
                "root": "/tmp/generic", "label": "default",
                "instance": "generic-app", "kind": "compose",
                "http_port": 49152, "domain": "generic-app.tst",
            }
            with mock.patch.object(domains_core, "PROXY_DIR", proxy_dir), \
                 mock.patch.object(domains_core, "PROXY_CADDYFILE", caddyfile), \
                 mock.patch.object(sandbox_core, "registry_all", return_value={"g": generic}):
                domains_core.regen_caddyfile({})
            rendered = caddyfile.read_text()
        self.assertIn("http://generic-app.tst {", rendered)
        self.assertIn("reverse_proxy host.docker.internal:49152", rendered)


class TestProxyTransportHealth(unittest.TestCase):
    def test_proxy_probe_accepts_caddy_via_header_without_following_backend_redirect(self):
        class Response:
            headers = {"Server": "nginx/1.27", "Via": "1.1 Caddy"}

            def close(self):
                pass

        class Opener:
            def __init__(self):
                self.request = None

            def open(self, request, timeout):
                self.request = request
                return Response()

        opener = Opener()
        with mock.patch("urllib.request.build_opener", return_value=opener):
            self.assertTrue(domains_core._sandbox_proxy_route_serving(
                "demo.tst", secure=False))
        self.assertEqual(opener.request.full_url, "http://demo.tst/")

    def test_proxy_probe_rejects_orbstack_via_header(self):
        class Response:
            headers = {"Server": "BaseHTTP/0.6 Python/3.14",
                       "Via": "1.0 Caddy"}

            def close(self):
                pass

        opener = mock.Mock()
        opener.open.return_value = Response()
        with mock.patch("urllib.request.build_opener", return_value=opener):
            self.assertFalse(domains_core._sandbox_proxy_route_serving(
                "demo.tst", secure=True))

    def test_proxy_probe_retries_transient_oserror_until_success(self):
        class Response:
            headers = {"Server": "Caddy"}
            def close(self): pass

        attempts = 0
        def fake_open(req, timeout):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ConnectionRefusedError("Connection refused")
            return Response()

        opener = mock.Mock()
        opener.open = fake_open
        with mock.patch("urllib.request.build_opener", return_value=opener):
            self.assertTrue(domains_core._sandbox_proxy_route_serving(
                "demo.tst", secure=True, timeout=1.0, retry=True))
        self.assertEqual(attempts, 2)

    def test_proxy_probe_times_out_on_persistent_oserror(self):
        attempts = 0
        def fake_open(req, timeout):
            nonlocal attempts
            attempts += 1
            raise ConnectionRefusedError("Connection refused")

        opener = mock.Mock()
        opener.open = fake_open
        with mock.patch("urllib.request.build_opener", return_value=opener):
            self.assertFalse(domains_core._sandbox_proxy_route_serving(
                "demo.tst", secure=True, timeout=0.1, retry=True))
        self.assertGreater(attempts, 1)

    def test_site_url_passes_timeout_to_proxy_active(self):
        inst_cfg = {"domain": "demo.tst", "tld": "tst", "wordpress_port": 8080}
        with mock.patch.object(domains_core, "_domain_is_secure", return_value=True), \
             mock.patch.object(domains_core, "_sandbox_proxy_active", return_value=True) as active:
            url = domains_core.site_url(inst_cfg, timeout=4.2, retry=True)
            self.assertEqual(url, "https://demo.tst")
            active.assert_called_once_with("demo.tst", secure=True, timeout=4.2, retry=True)


    def test_foreign_wildcard_response_blocks_clean_url_claim(self):
        with mock.patch.object(domains_core, "resolve_instances", return_value={
                "demo": {"domain": "demo.tst", "tld": "tst"},
            }), mock.patch.object(domains_core, "_sandbox_proxy_route_serving",
                                  return_value=False):
            self.assertFalse(domains_core._proxy_transport_serving({}))

    def test_proxy_transport_failure_detail_preserves_listener_recovery_evidence(self):
        health = {
            "ok": False, "state": "degraded", "mutated": False,
            "reason": {"code": "sandbox_caddy_route_unreachable",
                       "message": "Sandbox Caddy route probe failed for demo.tst."},
            "container_running": True, "config_readable": True,
            "routes": ({"hostname": "demo.tst", "secure": False,
                        "configured": True, "serving": False},),
            "scope": "managed",
        }
        with mock.patch.object(domains_core, "sandbox_caddy_health",
                               side_effect=AssertionError("preobserved health must not re-probe")), \
             mock.patch.object(domains_core, "_published_listener_check", return_value={
                 "label": "proxy published on 127.0.0.77:80 but nginx owns 80",
                 "hint": "free the port or select an adopted ingress",
             }):
            detail = domains_core._proxy_transport_failure_detail({}, health=health)
        self.assertIn("demo.tst", detail)
        self.assertIn("nginx owns 80", detail)
        self.assertIn("select an adopted ingress", detail)

    def test_proxy_transport_failure_detail_uses_real_diagnostic_commands(self):
        with mock.patch.object(domains_core, "resolve_instances", return_value={
                "demo": {"domain": "demo.tst", "tld": "tst"},
            }), mock.patch.object(domains_core, "_generic_proxy_entries",
                                  return_value=[]), \
             mock.patch.object(domains_core, "_sandbox_proxy_route_serving",
                               return_value=False), \
             mock.patch.object(domains_core, "_published_listener_check",
                               return_value={"label": "", "hint": ""}):
            detail = domains_core._proxy_transport_failure_detail({})
        self.assertIn("./sb domains ingress status --json", detail)
        self.assertIn("./sb doctor --instance <name>", detail)
        self.assertNotIn("./sb domains doctor", detail)

    def test_no_declared_route_does_not_block_proxy_start(self):
        with mock.patch.object(domains_core, "resolve_instances", return_value={}), \
             mock.patch.object(domains_core, "_generic_proxy_entries",
                               return_value=[]), \
             mock.patch.object(domains_core, "_proxy_container_running", return_value=False):
            self.assertTrue(domains_core._proxy_transport_serving({}))

    def test_explicit_route_health_ignores_unrelated_stale_routes(self):
        with mock.patch.object(domains_core, "resolve_instances", return_value={
                "current": {"domain": "current.tst", "tld": "tst"},
                "stale": {"domain": "stale.tst", "tld": "tst"},
            }), mock.patch.object(domains_core, "_generic_proxy_entries", return_value=[]), \
             mock.patch.object(domains_core, "_proxy_container_running", return_value=True), \
             mock.patch.object(domains_core, "_caddyfile_readable_in_container", return_value=True), \
             mock.patch.object(domains_core, "_caddyfile_has_route", return_value=True), \
             mock.patch.object(domains_core, "_sandbox_proxy_route_serving",
                               side_effect=lambda domain, **_kw: domain == "current.tst"), \
             mock.patch.object(domains_core, "PROXY_CADDYFILE") as caddyfile:
            caddyfile.exists.return_value = True
            caddyfile.read_text.return_value = "routes"
            health = domains_core.sandbox_caddy_health(
                {}, domains=("current.tst",),
            )
        self.assertTrue(health["ok"])
        self.assertEqual([item["hostname"] for item in health["routes"]],
                         ["current.tst"])

    def test_exact_route_health_allows_one_bounded_activation_window(self):
        with mock.patch.object(domains_core, "resolve_instances", return_value={
                "current": {"domain": "current.tst", "tld": "tst"},
            }), mock.patch.object(domains_core, "_generic_proxy_entries", return_value=[]), \
             mock.patch.object(domains_core, "_proxy_container_running", return_value=True), \
             mock.patch.object(domains_core, "_caddyfile_readable_in_container", return_value=True), \
             mock.patch.object(domains_core, "_caddyfile_has_route", return_value=True), \
             mock.patch.object(domains_core, "_sandbox_proxy_route_serving",
                               return_value=True) as serving, \
             mock.patch.object(domains_core, "PROXY_CADDYFILE") as caddyfile:
            caddyfile.exists.return_value = True
            caddyfile.read_text.return_value = "route"
            health = domains_core.sandbox_caddy_health(
                {}, domains=("current.tst",),
            )

        self.assertTrue(health["ok"])
        self.assertEqual(serving.call_args.kwargs["timeout"], 9)

    def test_exact_route_health_reason_is_shared_with_human_detail(self):
        observed = {
            "ok": False, "state": "degraded", "routes": [], "mutated": False,
            "reason": {"code": "sandbox_caddy_route_unreachable",
                       "message": "Sandbox Caddy route probe failed for ensured.tst."},
        }
        with mock.patch.object(domains_core, "sandbox_caddy_health",
                               return_value=observed), \
             mock.patch.object(domains_core, "_published_listener_check",
                               return_value={"label": "listener overlap observed",
                                             "hint": "inspect ingress status"}):
            detail = domains_core._proxy_transport_failure_detail(
                {}, domains=("ensured.tst",),
            )
        self.assertIn(observed["reason"]["code"], detail)
        self.assertIn("ensured.tst", detail)

    def test_caddyfile_permission_error_is_sanitized(self):
        with mock.patch.object(domains_core, "resolve_instances", return_value={
                "demo": {"domain": "demo.tst", "tld": "tst"},
            }), mock.patch.object(domains_core, "_generic_proxy_entries", return_value=[]), \
             mock.patch.object(domains_core, "PROXY_CADDYFILE") as caddyfile:
            caddyfile.exists.return_value = True
            caddyfile.read_text.side_effect = PermissionError(
                "token=" + "x" * 5000,
            )
            health = domains_core.sandbox_caddy_health(
                {}, domains=("demo.tst",),
            )
        self.assertEqual(health["reason"]["code"],
                         "sandbox_caddy_health_unavailable")
        self.assertNotIn("token=", repr(health))
        self.assertLess(len(health["reason"]["message"]), 100)

    def test_stopped_caddy_is_classified_before_route_unreachable(self):
        with mock.patch.object(domains_core, "resolve_instances", return_value={
                "demo": {"domain": "demo.tst", "tld": "tst"},
            }), mock.patch.object(domains_core, "_generic_proxy_entries", return_value=[]), \
             mock.patch.object(domains_core, "_proxy_container_running", return_value=False), \
             mock.patch.object(domains_core, "_caddyfile_has_route", return_value=True), \
             mock.patch.object(domains_core, "PROXY_CADDYFILE") as caddyfile:
            caddyfile.exists.return_value = True
            caddyfile.read_text.return_value = "route"
            health = domains_core.sandbox_caddy_health(
                {}, domains=("demo.tst",),
            )
        self.assertEqual(health["reason"]["code"], "proxy_not_running")

    def test_unvalidated_route_hostnames_are_never_copied_to_health_output(self):
        oversized = "a" * 5002 + ".tst"
        with mock.patch.object(domains_core, "resolve_instances", return_value={
                "bad": {"domain": oversized, "tld": "tst"},
            }), mock.patch.object(domains_core, "_generic_proxy_entries", return_value=[
                {"domain": oversized, "tld": "tst", "url": "http://localhost:8123"},
            ]), mock.patch.object(domains_core, "_proxy_container_running", return_value=False), \
             mock.patch.object(domains_core, "PROXY_CADDYFILE") as caddyfile:
            caddyfile.exists.return_value = False
            managed = domains_core.sandbox_caddy_health({})
            explicit = domains_core.sandbox_caddy_health({}, domains=(oversized,))
        self.assertNotIn(oversized, repr(managed))
        self.assertEqual(managed["routes"], [])
        self.assertNotIn(oversized, repr(explicit))
        self.assertEqual(explicit["reason"]["code"],
                         "sandbox_caddy_route_invalid")
        self.assertLess(len(explicit["reason"]["message"]), 100)


class TestProxyMountAndReload(unittest.TestCase):
    """The Caddyfile must stay visible to the container across regeneration."""

    def test_compose_mounts_the_proxy_directory_not_the_file(self):
        rendered = core.render_proxy_compose()
        self.assertIn(f"{domains_core.PROXY_DIR}:/etc/caddy:ro", rendered)
        self.assertNotIn(f"{domains_core.PROXY_CADDYFILE}:/etc/caddy/Caddyfile",
                         rendered)

    def _apply_with(self, runner, compose_text):
        with tempfile.TemporaryDirectory() as td:
            compose = Path(td) / "proxy.yml"
            compose.write_text(compose_text)
            with mock.patch.object(domains_core, "PROXY_COMPOSE", compose), \
                 mock.patch.object(domains_core, "render_proxy_compose",
                                   return_value=compose_text), \
                 mock.patch.object(domains_core, "_proxy_container_running",
                                   return_value=True), \
                 mock.patch.object(domains_core, "_certs_changed_since_proxy_start",
                                   return_value=False), \
                 mock.patch.object(domains_core, "_dns_flush"), \
                 mock.patch.object(domains_core.subprocess, "run", runner):
                return domains_core.proxy_apply()

    def test_failed_hot_reload_falls_back_to_force_recreate(self):
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            failed = cmd[:2] == ["docker", "exec"]
            return subprocess.CompletedProcess(
                cmd, 1 if failed else 0,
                stdout="", stderr="no such file or directory" if failed else "")

        ok_, detail = self._apply_with(runner, "compose: unchanged\n")
        self.assertTrue(ok_)
        self.assertEqual(detail, "")
        self.assertEqual(calls[0][:2], ["docker", "exec"])
        self.assertIn("--force-recreate", calls[1])

    def test_reload_and_recreate_failure_reports_both(self):
        def runner(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 1, stdout="",
                                               stderr="boom")

        ok_, detail = self._apply_with(runner, "compose: unchanged\n")
        self.assertFalse(ok_)
        self.assertIn("caddy reload failed", detail)
        self.assertIn("recreate also failed", detail)



class TestProxyHealthChecks(unittest.TestCase):
    def _checks(self, cfg, caddyfile_text, readable=True, running=True):
        with tempfile.TemporaryDirectory() as td:
            caddyfile = Path(td) / "Caddyfile"
            caddyfile.write_text(caddyfile_text)
            with mock.patch.object(domains_core, "PROXY_CADDYFILE", caddyfile), \
                 mock.patch.object(domains_core, "_proxy_container_running",
                                   return_value=running), \
             mock.patch.object(domains_core, "_caddyfile_readable_in_container",
                               return_value=readable), \
             mock.patch.object(domains_core, "_published_listener_check",
                               return_value={"label": "published endpoints available",
                                             "ok": True}), \
             mock.patch.object(domains_core, "resolve_instances",
                               return_value=cfg):
                return domains_core.proxy_health_checks({})

    def test_missing_route_for_configured_domain_fails(self):
        checks = self._checks({"a": {"domain": "a.tst", "tld": "tst"}}, "")
        labels = {c["label"]: c["ok"] for c in checks}
        self.assertFalse(labels["a: domain a.tst configured but no route in the "
                                "Caddyfile"])
        self.assertFalse(labels["instance domains routed (0/1)"])

    def test_orphaned_route_without_domain_fails(self):
        checks = self._checks({"a": {"tld": "tst"}}, "http://a.tst {\n}\n")
        self.assertTrue(any("orphaned route" in c["label"] and not c["ok"]
                            for c in checks))

    def test_unreadable_caddyfile_in_container_fails(self):
        checks = self._checks({}, "", readable=False)
        self.assertFalse(checks[0]["ok"])
        self.assertIn("readable inside the container", checks[0]["label"])

    def test_all_in_sync_passes(self):
        checks = self._checks({"a": {"domain": "a.tst", "tld": "tst"}},
                              "http://a.tst {\n}\n")
        self.assertTrue(all(c["ok"] for c in checks))


class TestSecureAtCreateRollback(unittest.TestCase):
    def test_default_provider_failure_rolls_the_domain_back_to_localhost(self):
        """The default Docker/Caddy path runs, and a failure must undo the
        half-applied identity instead of leaving an orphaned route."""
        local = {"instances": {"a": {"domain": "a.tst", "tld": "tst"}}}

        with mock.patch.object(domains_core, "_adoption_selected", return_value=False), \
             mock.patch.object(domains_core, "resolve_instances",
                               return_value={"a": {"tld": "tst"}}), \
             mock.patch.object(domains_core.shutil, "which", return_value="/x/mkcert"), \
             mock.patch.object(domains_core, "_ca_trusted_macos", return_value=True), \
             mock.patch.object(domains_core, "_local_yaml", side_effect=lambda: local), \
             mock.patch.object(domains_core, "_write_local_yaml"), \
             mock.patch.object(domains_core, "load_config", return_value={}), \
             mock.patch.object(domains_core, "_ensure_url_proxy",
                               return_value=(False, {})) as proxy, \
             mock.patch.object(domains_core, "regen_caddyfile") as regen:
            self.assertFalse(domains_core._secure_at_create({}, "a"))

        proxy.assert_called_once()
        self.assertNotIn("domain", local["instances"]["a"])
        self.assertNotIn("tld", local["instances"]["a"])
        regen.assert_called_once()

    def test_selected_adoption_failure_never_enters_default_mutation_path(self):
        local = {"instances": {"a": {"domain": "a.tst", "tld": "tst"}}}
        written = {}

        with mock.patch.object(domains_core, "_adoption_selected", return_value=True), \
             mock.patch.object(domains_core, "resolve_instances",
                               return_value={"a": {"tld": "tst"}}), \
             mock.patch.object(domains_core, "clean_url_compatibility_handoff",
                               return_value={"ok": False, "state": "fallback"}), \
             mock.patch.object(domains_core.shutil, "which", return_value="/x/mkcert"), \
             mock.patch.object(domains_core, "_ca_trusted_macos", return_value=True), \
             mock.patch.object(domains_core, "_local_yaml", side_effect=lambda: local), \
             mock.patch.object(domains_core, "_write_local_yaml",
                               side_effect=lambda d: written.update(d)), \
             mock.patch.object(domains_core, "load_config", return_value={}), \
             mock.patch.object(domains_core, "_ensure_url_proxy",
                               return_value=(False, {})) as proxy, \
             mock.patch.object(domains_core, "regen_caddyfile") as regen:
            self.assertFalse(domains_core._secure_at_create({}, "a"))

        proxy.assert_not_called()
        self.assertEqual(written, {})
        regen.assert_not_called()


class TestDomainValidation(unittest.TestCase):
    def test_valid_domain_passthrough(self):
        self.assertEqual(core._valid_domain("myapp.tst"), "myapp.tst")
        self.assertEqual(core._valid_domain("MyApp.TST"), "myapp.tst")  # lowercased

    def test_invalid_domain_exits(self):
        import contextlib
        import io
        for bad in ("bad domain", "no_tld", "-leading.tst"):
            with self.assertRaises(SystemExit), \
                 contextlib.redirect_stderr(io.StringIO()):
                core._valid_domain(bad)


class TestNamingAndLiterals(unittest.TestCase):
    def test_derive_instance_name_basic(self):
        self.assertEqual(core._derive_instance_name("/a/templately", set()), "templately")

    def test_derive_instance_name_truncate_strip(self):
        # 24-char truncate must not leave a trailing hyphen.
        out = core._derive_instance_name("/a/templately-nav-menu-url-replace", set())
        self.assertEqual(out, "templately-nav-menu-url")
        self.assertFalse(out.endswith("-"))

    def test_derive_instance_name_dedup(self):
        self.assertEqual(core._derive_instance_name("/a/foo", {"foo"}), "foo-2")
        self.assertEqual(core._derive_instance_name("/a/foo", {"foo", "foo-2"}), "foo-3")

    def test_derive_instance_name_uses_git_branch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "myplugin"
            root.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "feature/nav-menu", str(root)],
                           check=True, capture_output=True)
            self.assertEqual(core._derive_instance_name(str(root), set()),
                             "myplugin-feature-nav")

    def test_derive_instance_name_ignores_t3_worktree_transport_identity(self):
        from sandbox.core import _instances

        root = "/tmp/t3code-360e3021"
        with mock.patch.object(_instances, "_git_repo_basename", return_value="templately"), \
             mock.patch.object(_instances, "_git_branch",
                               return_value="t3code/theme-builder-el-gb-parity-plan"):
            self.assertEqual(core._derive_instance_name(root, set()),
                             "templately-theme-builde")

    def test_derive_instance_name_non_git_falls_back(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "myplugin"
            root.mkdir()
            self.assertEqual(core._derive_instance_name(str(root), set()), "myplugin")

    def test_fit_stem_keeps_both_halves(self):
        # Long basename must still leave the branch readable, and no double dash
        # where the basename cut lands on a hyphen.
        out = core._fit_stem("templately-nav-menu-url-replace", "latest", 24)
        self.assertEqual(out, "templately-nav-me-latest")
        out = core._fit_stem("templately-nav-menu", "feature-really-long-branch", 24)
        self.assertEqual(out, "templately-feature-real")
        self.assertNotIn("--", out)
        # No branch, or a branch echoing the basename, stays a plain basename.
        self.assertEqual(core._fit_stem("myplugin", "", 24), "myplugin")
        self.assertEqual(core._fit_stem("myplugin", "myplugin", 24), "myplugin")

    def test_derive_instance_name_label_survives_branch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "templately-nav-menu-url-replace"
            root.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "latest", str(root)],
                           check=True, capture_output=True)
            out = core._derive_instance_name(str(root), set(), label="php81")
            self.assertTrue(out.endswith("-php81"), out)
            self.assertLessEqual(len(out), 24)

    def test_php_literal(self):
        self.assertEqual(core._php_literal(True), "true")
        self.assertEqual(core._php_literal(False), "false")
        self.assertEqual(core._php_literal(5), "5")
        self.assertEqual(core._php_literal(None), "null")
        self.assertEqual(core._php_literal("x"), "'x'")
        self.assertEqual(core._php_literal("a'b"), "'a\\'b'")  # single-quote escaped

    def test_pkg_slug_zip_url(self):
        self.assertEqual(
            core._pkg_slug("https://x.org/twentytwentyfour.1.5.zip"),
            "twentytwentyfour")

    def test_valid_server_invalid_exits(self):
        import contextlib
        import io
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            core._valid_server("bogusserver")


class TestWpConfigRendering(unittest.TestCase):
    def test_merged_wp_config_project_wins_and_drops_wp_debug(self):
        m = core._merged_wp_config({"wp_config": {"WP_DEBUG": True, "MY_CONST": "v"}})
        self.assertEqual(m.get("MY_CONST"), "v")
        # WP_DEBUG is set via the WORDPRESS_DEBUG env, never as a define() here.
        self.assertNotIn("WP_DEBUG", m)

    def test_merged_wp_config_base_has_no_wp_debug(self):
        base = core._merged_wp_config({})
        self.assertIsInstance(base, dict)
        self.assertNotIn("WP_DEBUG", base)
        self.assertIs(base["DISABLE_WP_CRON"], True)

    def test_project_can_explicitly_enable_wp_cron(self):
        self.assertIs(core._merged_wp_config({"wp_config": {
            "DISABLE_WP_CRON": False,
        }})["DISABLE_WP_CRON"], False)

    def test_wp_cron_policy_defaults_to_disabled_and_supports_first_class_opt_in(self):
        td = tempfile.mkdtemp(prefix="sb-wp-cron-", dir=str(Path.home()))
        self.addCleanup(shutil.rmtree, td, ignore_errors=True)
        root = Path(td) / "wp-cron-policy"
        root.mkdir()
        (root / "sandbox.config.json").write_text(
            json.dumps({"wpCron": {"enabled": True}}))
        old = os.environ.get("SANDBOX_USER_CONFIG")
        os.environ["SANDBOX_USER_CONFIG"] = str(root / "missing-user.json")
        self.addCleanup(lambda: (
            os.environ.pop("SANDBOX_USER_CONFIG", None) if old is None
            else os.environ.__setitem__("SANDBOX_USER_CONFIG", old)))
        config = sandbox_core.load_project_config(root)
        self.assertEqual(config["wpCron"], {"enabled": True})

    def test_wp_cron_legacy_alias_maps_to_scheduler_policy(self):
        td = tempfile.mkdtemp(prefix="sb-wp-cron-", dir=str(Path.home()))
        self.addCleanup(shutil.rmtree, td, ignore_errors=True)
        root = Path(td) / "wp-cron-alias"
        root.mkdir()
        (root / "sandbox.config.json").write_text(
            json.dumps({"config": {"DISABLE_WP_CRON": False}}))
        old = os.environ.get("SANDBOX_USER_CONFIG")
        os.environ["SANDBOX_USER_CONFIG"] = str(root / "missing-user.json")
        self.addCleanup(lambda: (
            os.environ.pop("SANDBOX_USER_CONFIG", None) if old is None
            else os.environ.__setitem__("SANDBOX_USER_CONFIG", old)))
        config = sandbox_core.load_project_config(root)
        self.assertEqual(config["wpCron"], {"enabled": True})

    def test_wp_cron_conflicting_declarations_fail_closed(self):
        td = tempfile.mkdtemp(prefix="sb-wp-cron-", dir=str(Path.home()))
        self.addCleanup(shutil.rmtree, td, ignore_errors=True)
        root = Path(td) / "wp-cron-conflict"
        root.mkdir()
        (root / "sandbox.config.json").write_text(json.dumps({
            "wpCron": {"enabled": True},
            "config": {"DISABLE_WP_CRON": True},
        }))
        old = os.environ.get("SANDBOX_USER_CONFIG")
        os.environ["SANDBOX_USER_CONFIG"] = str(root / "missing-user.json")
        self.addCleanup(lambda: (
            os.environ.pop("SANDBOX_USER_CONFIG", None) if old is None
            else os.environ.__setitem__("SANDBOX_USER_CONFIG", old)))
        with self.assertRaises(sandbox_core.ConfigError):
            sandbox_core.load_project_config(root)

    def test_wp_debug_env(self):
        self.assertEqual(core._wp_debug_env({}), "1")                       # default on
        self.assertEqual(core._wp_debug_env({"wp_config": {"WP_DEBUG": True}}), "1")
        self.assertEqual(core._wp_debug_env({"wp_config": {"WP_DEBUG": False}}), "")  # off

    def test_multisite_mode(self):
        self.assertIsNone(core._multisite_mode({}))
        self.assertIsNone(core._multisite_mode({"multisite": False}))
        self.assertEqual(core._multisite_mode({"multisite": True}), "subdirectory")
        self.assertEqual(core._multisite_mode({"multisite": "subdomain"}), "subdomain")
        self.assertEqual(core._multisite_mode({"multisite": "subdirectory"}),
                         "subdirectory")


class TestConfigExtraPhp(unittest.TestCase):
    def test_single_site_has_guarded_defines_no_multisite(self):
        php = core._config_extra_php({"wp_config": {"MY_CONST": "v"}})
        # every constant is defined()-guarded (never double-defines)
        self.assertIn("defined('MY_CONST') || define('MY_CONST', 'v');", php)
        self.assertNotIn("WP_ALLOW_MULTISITE", php)

    def test_subdirectory_multisite_block(self):
        php = core._config_extra_php({"multisite": True, "wordpress_port": 8195})
        self.assertIn("WP_ALLOW_MULTISITE", php)
        self.assertIn("define('MULTISITE', true)", php)
        self.assertIn("SUBDOMAIN_INSTALL", php)

    def test_subdomain_multisite_block(self):
        php = core._config_extra_php({"multisite": "subdomain", "wordpress_port": 8195})
        self.assertIn("WP_ALLOW_MULTISITE", php)
        self.assertIn("SUBDOMAIN_INSTALL", php)


class TestSiteHost(unittest.TestCase):
    def test_no_domain_includes_port(self):
        self.assertEqual(core._site_host({"wordpress_port": 8195}), "localhost:8195")

    def test_herd_domain_no_port(self):
        self.assertEqual(
            core._site_host({"server": "herd", "domain": "x.test",
                             "wordpress_port": 8080}),
            "x.test")


class TestSmallHelpers(unittest.TestCase):
    def test_server_runtime(self):
        self.assertEqual(core._server_runtime("apache")["docroot"], "/var/www/html")
        self.assertEqual(core._server_runtime("nginx")["docroot"], "/var/www/html")
        ls = core._server_runtime("litespeed")
        self.assertEqual(ls["docroot"], "/var/www/vhosts/localhost/html")
        self.assertEqual(ls["uid"], "1000:1000")

    def test_tld_default_and_override(self):
        self.assertEqual(core._tld({"tld": "foo"}), "foo")
        self.assertEqual(core._tld({}), core.PROXY_TLD)
        self.assertEqual(core._tld(None), core.PROXY_TLD)

    def test_herd_domain_and_db_name(self):
        self.assertEqual(core._herd_domain("myinst"), "myinst.test")
        self.assertEqual(core._herd_db_name("My-Inst"), "sandbox_my_inst")

    def test_herd_wp_cli_allows_core_archive_extraction(self):
        with mock.patch.object(herd_core, "_herd_php", return_value="/herd/php83"), \
             mock.patch.object(herd_core, "_host_wp", return_value="/usr/local/bin/wp"):
            self.assertEqual(
                herd_core._herd_wp_cmd("example"),
                ["/herd/php83", "-d", "memory_limit=512M", "/usr/local/bin/wp"],
            )

    def test_extra_vol_lines(self):
        self.assertEqual(core._extra_vol_lines({}), "")
        self.assertEqual(core._extra_vol_lines({"extra_mounts": []}), "")
        self.assertEqual(
            core._extra_vol_lines({"extra_mounts": ["/host/path"]}),
            "\n      - /host/path:/host/path:ro",
        )


class TestDownloadCache(unittest.TestCase):
    """The shared download cache helpers (`./sb cache` + cache_* MCP tools)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sb-dlcache-"))
        # The helpers read DL_CACHE_DIR from the _docker module namespace.
        self._orig = core._docker.DL_CACHE_DIR
        core._docker.DL_CACHE_DIR = self.tmp

    def tearDown(self):
        core._docker.DL_CACHE_DIR = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cache_command_registered(self):
        self.assertIn("cache", COMMANDS)

    def test_info_empty(self):
        nfo = core.dl_cache_info()
        self.assertEqual(nfo["total_files"], 0)
        self.assertEqual(nfo["total_bytes"], 0)
        self.assertEqual([l["name"] for l in nfo["layers"]], ["wp-cli", "wp-http"])

    def test_info_counts_then_clear(self):
        (self.tmp / "wp-cli" / "plugin").mkdir(parents=True)
        (self.tmp / "wp-cli" / "plugin" / "foo-1.0.zip").write_bytes(b"x" * 100)
        (self.tmp / "wp-http").mkdir(parents=True)
        (self.tmp / "wp-http" / "abc.zip").write_bytes(b"y" * 50)
        nfo = core.dl_cache_info()
        self.assertEqual(nfo["total_files"], 2)
        self.assertEqual(nfo["total_bytes"], 150)
        # Clearing one layer leaves the other intact and recreates the empty dir.
        res = core.dl_cache_clear("wp-http")
        self.assertEqual(res["freed_bytes"], 50)
        self.assertTrue((self.tmp / "wp-http").is_dir())
        self.assertEqual(core.dl_cache_info()["total_files"], 1)
        # Clearing all empties everything.
        core.dl_cache_clear()
        self.assertEqual(core.dl_cache_info()["total_files"], 0)

    def test_clear_rejects_unknown_layer(self):
        with self.assertRaises(ValueError):
            core.dl_cache_clear("nope")


class TestPluginConfigMap(unittest.TestCase):
    """Spec 010: canonical slug-keyed plugin map — normalize + field-merge."""

    def _resolve(self, *layer_docs, opted_layers=None):
        """Run the spec-010 pipeline on raw docs (low->high precedence). By
        default every layer counts as project-declared (opted-in); pass
        opted_layers=[bool,...] to mark which layers are project/override vs
        user-global catalog (matching load_project_config's opted_in logic)."""
        layers = []
        for d in layer_docs:
            m, _legacy, _self = sandbox_core._normalize_plugins(d or {})
            layers.append(m)
        if opted_layers is None:
            opted = set().union(*layers) if layers else set()
        else:
            opted = set()
            for m, is_opted in zip(layers, opted_layers):
                if is_opted:
                    opted |= set(m)
        merged = sandbox_core._merge_plugin_maps(*layers)
        return {s: sandbox_core._resolve_plugin_entry(e, s in opted)
                for s, e in merged.items()}

    def _load_project_doc(self, doc, dirname="plugin-worktree-123"):
        tmp = tempfile.mkdtemp(prefix="sb-slug-", dir=str(Path.home()))
        old_user_config = os.environ.get("SANDBOX_USER_CONFIG")
        os.environ["SANDBOX_USER_CONFIG"] = str(Path(tmp) / "missing-user-config.json")
        root = Path(tmp) / dirname
        root.mkdir()
        (root / "sandbox.config.json").write_text(json.dumps(doc))
        try:
            return sandbox_core.load_project_config(root)
        finally:
            if old_user_config is None:
                os.environ.pop("SANDBOX_USER_CONFIG", None)
            else:
                os.environ["SANDBOX_USER_CONFIG"] = old_user_config
            shutil.rmtree(tmp, ignore_errors=True)

    def test_shorthand_true_is_active_org(self):
        r = self._resolve({"plugins": {"woo": True}})["woo"]
        self.assertTrue(r["active"]); self.assertFalse(r["on_demand"])
        self.assertEqual(r["source"], {"kind": "org", "value": None})

    def test_default_scaffold_plugins_include_debug_and_mcp(self):
        m, _legacy, self_e = sandbox_core._normalize_plugins(
            {"plugins": sandbox_core.DEFAULTS["plugins"]})
        self.assertIsNone(self_e)
        self.assertIn("query-monitor", m)
        self.assertIn("plugin-check", m)
        self.assertIn("mcp-adapter", m)
        self.assertEqual(m["mcp-adapter"]["source"]["kind"], "zip")
        self.assertFalse(m["query-monitor"]["active"])
        self.assertTrue(m["plugin-check"]["active"])
        self.assertTrue(m["mcp-adapter"]["active"])

        query_monitor = self._resolve(
            {"plugins": sandbox_core.DEFAULTS["plugins"]}
        )["query-monitor"]
        self.assertEqual(query_monitor["source"], {"kind": "org", "value": None})
        self.assertFalse(query_monitor["active"])
        self.assertFalse(query_monitor["on_demand"])

    def test_shorthand_false_is_inactive_installed(self):
        r = self._resolve({"plugins": {"qm": False}})["qm"]
        self.assertFalse(r["active"]); self.assertFalse(r["on_demand"])

    def test_project_false_preserves_built_in_mcp_adapter_zip_source(self):
        resolved = self._load_project_doc({
            "plugins": {"mcp-adapter": False},
        })["plugins_resolved"]["mcp-adapter"]
        self.assertEqual(resolved["source"]["kind"], "zip")
        self.assertIn("github.com/WordPress/mcp-adapter", resolved["source"]["value"])
        self.assertFalse(resolved["active"])
        self.assertFalse(resolved["on_demand"])

    def test_project_path_defaults_active(self):
        # a bare path in the PROJECT (opted-in) -> source set, state defaults ACTIVE
        r = self._resolve({"plugins": {"my-addon": "."}})["my-addon"]
        self.assertEqual(r["source"]["kind"], "path")
        self.assertTrue(r["active"]); self.assertFalse(r["on_demand"])

    def test_catalog_path_defaults_on_demand(self):
        # the SAME bare path, but ONLY in the user-global catalog -> on-demand
        r = self._resolve({"plugins": {"t": "~/src/t"}},
                          opted_layers=[False])["t"]
        self.assertEqual(r["source"]["kind"], "path")
        self.assertTrue(r["on_demand"]); self.assertFalse(r["active"])

    def test_zip_string_is_zip_source(self):
        r = self._resolve({"plugins": {"t": "https://x/t.zip"}})["t"]
        self.assertEqual(r["source"]["kind"], "zip")

    def test_catalog_path_plus_project_active_keeps_both(self):
        # SC-007: user-global path (source only) + project true (state only)
        user = {"plugins": {"templately": "~/Sites/git/templately"}}
        proj = {"plugins": {"templately": True}}
        r = self._resolve(user, proj, opted_layers=[False, True])["templately"]
        self.assertTrue(r["active"])                       # from project
        self.assertEqual(r["source"]["kind"], "path")      # from catalog
        self.assertEqual(r["source"]["value"], "~/Sites/git/templately")
        self.assertFalse(r["on_demand"])                   # org fallback NOT applied

    def test_catalog_only_defaults_on_demand(self):
        # SC-008: a catalog path the project doesn't mention -> on-demand, not active
        user = {"plugins": {"elementor-pro": "~/pro/elementor-pro"}}
        proj = {"plugins": {"betterdocs": True}}
        r = self._resolve(user, proj, opted_layers=[False, True])
        self.assertTrue(r["elementor-pro"]["on_demand"])
        self.assertFalse(r["elementor-pro"]["active"])
        self.assertTrue(r["betterdocs"]["active"])         # project opted in

    def test_override_resources_one_slug_others_kept(self):
        # SC-002: override changes one source; the other plugin is NOT dropped
        proj = {"plugins": {"my-addon": ".", "woo": True}}
        override = {"plugins": {"woo": "~/src/woo"}}
        r = self._resolve(proj, override)
        self.assertIn("my-addon", r)                       # not dropped
        self.assertEqual(r["woo"]["source"]["value"], "~/src/woo")

    def test_explicit_project_source_beats_catalog(self):
        user = {"plugins": {"t": "~/local/t"}}
        proj = {"plugins": {"t": {"source": "org", "active": True}}}
        r = self._resolve(user, proj, opted_layers=[False, True])["t"]
        self.assertEqual(r["source"]["kind"], "org")       # explicit project wins

    def test_force_active_everywhere_from_user_global(self):
        # explicit active in the catalog -> active even though not project-declared
        user = {"plugins": {"qm": {"active": True}}}
        r = self._resolve(user, {"plugins": {"x": True}}, opted_layers=[False, True])
        self.assertTrue(r["qm"]["active"])

    def test_legacy_list_active_install(self):
        m, legacy, self_e = sandbox_core._normalize_plugins({"plugins": [".", "woo"]})
        self.assertTrue(legacy)
        self.assertIsNotNone(self_e)                       # "." -> self entry
        self.assertTrue(m["woo"]["active"])

    def test_top_level_slug_names_legacy_self_entry(self):
        cfg = self._load_project_doc({
            "slug": "real-plugin-slug",
            "plugins": ["."],
        })
        self.assertIn("real-plugin-slug", cfg["plugins_resolved"])
        self.assertNotIn("plugin-worktree-123", cfg["plugins_resolved"])
        self.assertEqual(
            cfg["plugins_resolved"]["real-plugin-slug"]["source"],
            {"kind": "path", "value": "."},
        )

    def test_legacy_self_entry_falls_back_to_directory_name(self):
        cfg = self._load_project_doc({"plugins": ["."]}, dirname="real-plugin-slug")
        self.assertIn("real-plugin-slug", cfg["plugins_resolved"])

    def test_legacy_self_entry_uses_plugin_header_for_generated_worktree_name(self):
        tmp = tempfile.mkdtemp(prefix="sb-slug-", dir=str(Path.home()))
        old_user_config = os.environ.get("SANDBOX_USER_CONFIG")
        os.environ["SANDBOX_USER_CONFIG"] = str(Path(tmp) / "missing-user-config.json")
        root = Path(tmp) / "fixture-review.20260823.1234"
        root.mkdir()
        (root / "fixture.php").write_text(
            "<?php\n/**\n * Plugin Name: Fixture\n * Text Domain: fixture-plugin\n */\n"
        )
        (root / "sandbox.config.json").write_text(json.dumps({"plugins": ["."]}))
        try:
            cfg = sandbox_core.load_project_config(root)
        finally:
            if old_user_config is None:
                os.environ.pop("SANDBOX_USER_CONFIG", None)
            else:
                os.environ["SANDBOX_USER_CONFIG"] = old_user_config
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertIn("fixture-plugin", cfg["plugins_resolved"])
        self.assertNotIn("fixture-review.20260823.1234", cfg["plugins_resolved"])

    def test_rejects_invalid_top_level_slug(self):
        with self.assertRaises(sandbox_core.ConfigError):
            self._load_project_doc({"slug": "../nope", "plugins": ["."]})

    def test_legacy_mappings_fold_in(self):
        m, legacy, _ = sandbox_core._normalize_plugins(
            {"mappings": {"wp-content/plugins/t": "/p"},
             "mappings_inactive": {"wp-content/plugins/pro": "/q"}})
        self.assertTrue(legacy)
        self.assertEqual(sandbox_core._resolve_plugin_entry(m["t"])["active"], True)
        self.assertEqual(sandbox_core._resolve_plugin_entry(m["pro"])["active"], False)

    def test_non_plugin_mapping_not_folded(self):
        m, _, _ = sandbox_core._normalize_plugins(
            {"mappings": {"wp-content/mu-plugins/x": "/p"}})
        self.assertEqual(m, {})                            # left for the old path

    def test_map_wins_over_legacy_same_slug(self):
        m, _, _ = sandbox_core._normalize_plugins(
            {"plugins": {"t": False}, "mappings": {"wp-content/plugins/t": "/p"}})
        # map entry (inactive, no source) wins; mapping's path is NOT applied
        self.assertIs(m["t"]["source"], sandbox_core._UNSET)

    def test_multiple_sources_rejected(self):
        with self.assertRaises(sandbox_core.ConfigError):
            sandbox_core._normalize_plugins(
                {"plugins": {"t": {"path": "/p", "zip": "https://x/t.zip"}}})

    def test_canonical_slug_rejects_path_traversal_before_provisioning(self):
        for slug in ("../outside", "a/b", ".", "UPPER", ""):
            with self.subTest(slug=slug), self.assertRaises(sandbox_core.ConfigError):
                sandbox_core._normalize_plugins({"plugins": {slug: True}})

    def test_object_schema_rejects_unknown_fields_and_coercions(self):
        invalid = (
            {"unknown": True},
            {"active": "yes"},
            {"onDemand": 1},
            {"path": 42},
            {"zip": "/tmp/not-a-url.zip"},
            {"source": "registry"},
            {"active": True, "onDemand": True},
        )
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(sandbox_core.ConfigError):
                sandbox_core._normalize_plugins({"plugins": {"safe-slug": value}})

    def test_sc001_legacy_equivalence(self):
        # SC-001: the canonical map expresses every legacy case identically.
        def norm(doc):
            m, _, _ = sandbox_core._normalize_plugins(doc)
            return {s: sandbox_core._resolve_plugin_entry(e, True) for s, e in m.items()}
        # active local: legacy mappings  ==  map {path}
        self.assertEqual(
            norm({"mappings": {"wp-content/plugins/x": "/p"}})["x"],
            norm({"plugins": {"x": "/p"}})["x"])
        # inactive local: legacy mappings_inactive == map {path, active:false}
        self.assertEqual(
            norm({"mappings_inactive": {"wp-content/plugins/x": "/p"}})["x"],
            norm({"plugins": {"x": {"path": "/p", "active": False}}})["x"])
        # active org: legacy list slug == map true
        self.assertEqual(
            norm({"plugins": ["x"]})["x"],
            norm({"plugins": {"x": True}})["x"])


class TestPerLabelConfig(unittest.TestCase):
    """Per-label sandbox.config.<label>.json override layer
    (docs/multi-instance-spec.md) — lets a project root's separate labelled
    instances diverge in plugin set/config, not just php/wp version."""

    def _mkproject(self, native=None, override=None, label_docs=None,
                   dirname="per-label-proj"):
        """Write sandbox.config.json (+ optional override + per-label docs)
        under a temp project dir and return its path. label_docs is
        {label: doc}."""
        tmp = tempfile.mkdtemp(prefix="sb-label-", dir=str(Path.home()))
        old_user_config = os.environ.get("SANDBOX_USER_CONFIG")
        os.environ["SANDBOX_USER_CONFIG"] = str(Path(tmp) / "missing-user-config.json")
        self.addCleanup(lambda: (
            os.environ.pop("SANDBOX_USER_CONFIG", None) if old_user_config is None
            else os.environ.__setitem__("SANDBOX_USER_CONFIG", old_user_config)))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        root = Path(tmp) / dirname
        root.mkdir()
        (root / "sandbox.config.json").write_text(json.dumps(native or {}))
        if override is not None:
            (root / "sandbox.config.override.json").write_text(json.dumps(override))
        for label, doc in (label_docs or {}).items():
            (root / f"sandbox.config.{label}.json").write_text(json.dumps(doc))
        return root

    def test_label_layer_overrides_scalar_over_override_json(self):
        root = self._mkproject(
            native={"phpVersion": "8.1", "server": "nginx"},
            override={"server": "apache"},
            label_docs={"qa": {"server": "litespeed"}})
        cfg = sandbox_core.load_project_config(root, label="qa")
        self.assertEqual(cfg["server"], "litespeed")
        self.assertIn("sandbox.config.qa.json", cfg["source"])

    def test_no_label_skips_the_layer_entirely(self):
        root = self._mkproject(
            native={"server": "nginx"},
            label_docs={"qa": {"server": "litespeed"}})
        cfg = sandbox_core.load_project_config(root)
        self.assertEqual(cfg["server"], "nginx")
        self.assertNotIn("qa", cfg["source"])

    def test_default_label_also_skips_the_layer(self):
        # "default" is the implicit label for a single/first instance — it
        # must never be treated as a per-label config key.
        root = self._mkproject(
            native={"server": "nginx"},
            label_docs={"default": {"server": "litespeed"}})
        cfg = sandbox_core.load_project_config(root, label="default")
        self.assertEqual(cfg["server"], "nginx")

    def test_missing_label_file_falls_back_silently(self):
        root = self._mkproject(native={"server": "nginx"})
        cfg = sandbox_core.load_project_config(root, label="php81")
        self.assertEqual(cfg["server"], "nginx")
        self.assertNotIn("php81", cfg["source"])

    def test_malformed_label_is_ignored_not_raised(self):
        root = self._mkproject(native={"server": "nginx"})
        # Path-traversal-shaped labels must never reach a filesystem path —
        # ignored silently, same as any other label with no matching file.
        for bad in ("../../etc", "a/b", "UPPER", "-leading-dash", ""):
            cfg = sandbox_core.load_project_config(root, label=bad)
            self.assertEqual(cfg["server"], "nginx", f"label={bad!r}")

    def test_label_layer_wins_plugin_map_precedence(self):
        root = self._mkproject(
            native={"plugins": {"woo": True}},
            override={"plugins": {"woo": {"active": False}}},
            label_docs={"qa": {"plugins": {"woo": True}}})
        cfg = sandbox_core.load_project_config(root, label="qa")
        self.assertTrue(cfg["plugins_resolved"]["woo"]["active"])

    def test_config_label_distinct_from_instance_label(self):
        # The CI runner passes a stable per-cell slug as config_label, distinct
        # from the randomized instance label — load_project_config's `label`
        # param IS that config key, so this just proves the substitution the
        # CI runner relies on: passing the slug directly resolves the same
        # layer a durable label of the same name would.
        root = self._mkproject(
            native={"phpVersion": "8.1"},
            label_docs={"wp68-php84": {"phpVersion": "8.4"}})
        cfg = sandbox_core.load_project_config(root, label="wp68-php84")
        self.assertEqual(cfg["phpVersion"], "8.4")


if __name__ == "__main__":
    unittest.main(verbosity=2)
