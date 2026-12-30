"""render_compose tests — the per-instance docker-compose generator.

Builds a real merged instance config via resolve_instances against an isolated
SANDBOX_RUNTIME registry (so merged() fills every default), then asserts the
rendered YAML carries the right image/ports/volumes and the host-gateway
extra_hosts (the spec-002 container→host reachability fix).
"""
import os
import shutil
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import yaml
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sandbox.core as core  # noqa: E402
import sandbox.core._docker as docker  # noqa: E402
import sandbox_core  # noqa: E402


class TestRenderCompose(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sb-compose-")
        self.old = os.environ.get("SANDBOX_RUNTIME")
        os.environ["SANDBOX_RUNTIME"] = self.tmp

    def tearDown(self):
        if self.old is None:
            os.environ.pop("SANDBOX_RUNTIME", None)
        else:
            os.environ["SANDBOX_RUNTIME"] = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cfg(self, server):
        root = str(Path(self.tmp) / f"proj-{server}")
        sandbox_core.registry_put(root, instance="ti", wordpress_port=8300,
                                  db_port=3500, mailpit_port=8300, server=server)
        return core.resolve_instances({})["ti"]

    def _render(self, server, extra_mount=None):
        cfg = self._cfg(server)
        if extra_mount:
            cfg["extra_mounts"] = [extra_mount]
        return core.render_compose("ti", cfg, Path("/tmp/plugins-host"))

    def _document_with_source(self, server):
        source = f"/tmp/local-source-{server}"
        return yaml.safe_load(self._render(server, source)), source

    def test_apache_compose(self):
        out = self._render("apache")
        self.assertIn("8300:80", out)                       # published WP port
        self.assertIn("wordpress:", out)                    # WP image
        self.assertIn("runtime/wp-ti", out)                 # per-instance WP dir
        self.assertIn("host.docker.internal:host-gateway", out)  # spec-002 reachability
        self.assertIn("mariadb", out.lower() + "")          # db service image family
        self.assertIn("wp-content/plugins", out)             # wp.org installs need a writable destination
        self.assertIn("chown www-data:www-data /var/www/html/wp-content", out)
        self.assertIn("chmod 0777 /var/www/html/wp-content", out)
        for svc in ("wp:", "db:", "mailpit:"):
            self.assertIn(svc, out, f"missing service {svc}")

    def test_nginx_compose_has_fpm_and_nginx(self):
        out = self._render("nginx")
        self.assertIn("nginx:", out)                        # nginx sidecar service
        self.assertIn("-fpm", out)                          # php-fpm image flavor
        self.assertIn("host.docker.internal:host-gateway", out)
        self.assertIn("wp-content/plugins", out)             # wp.org installs need a writable destination
        self.assertIn("chown www-data:www-data /var/www/html/wp-content", out)
        self.assertIn("chmod 0777 /var/www/html/wp-content", out)
        self.assertIn("docker-entrypoint.sh php-fpm", out)  # FPM must repair permissions before serving
        self.assertIn("fpm-sandbox.conf:/usr/local/etc/php-fpm.d/zz-sandbox.conf:ro", out)

    def test_apache_loads_the_modules_htaccess_rules_need(self):
        command = yaml.safe_load(self._render("apache"))["services"]["wp"]["command"]
        self.assertIn("a2enmod -q headers expires deflate brotli setenvif", command)
        self.assertLess(command.index("a2enmod"), command.index("docker-entrypoint.sh apache2-foreground"))

    def test_nginx_mounts_only_uploads_writable(self):
        volumes = yaml.safe_load(self._render("nginx"))["services"]["nginx"]["volumes"]
        docroot = [v for v in volumes if v.endswith(":/var/www/html:ro")]
        uploads = [v for v in volumes if v.endswith(":/var/www/html/wp-content/uploads")]
        self.assertEqual(len(docroot), 1)
        self.assertEqual(len(uploads), 1)
        self.assertTrue(uploads[0].startswith(docroot[0].split(":")[0] + "/wp-content/uploads:"))
        self.assertEqual([v for v in volumes if ":/var/www/html" in v and not v.endswith(":ro")], uploads)

    def test_object_cache_sidecars_are_internal_and_bounded(self):
        for server in ("apache", "nginx", "litespeed"):
            with self.subTest(server=server):
                cfg = self._cfg(server)
                self.assertNotIn("redis", yaml.safe_load(
                    core.render_compose("ti", cfg, Path("/tmp/plugins-host")))["services"])
                cfg["object_cache"] = ["redis", "memcached"]
                self.assertEqual(core._web_services(server, cfg["object_cache"])[-2:],
                                 ["redis", "memcached"])
                services = yaml.safe_load(
                    core.render_compose("ti", cfg, Path("/tmp/plugins-host")))["services"]
                for name, image in (("redis", "redis:7.4-alpine"), ("memcached", "memcached:1.6-alpine")):
                    self.assertEqual(services[name]["image"], image)
                    self.assertNotIn("ports", services[name])
                    self.assertIn("mem_limit", services[name])
                    self.assertIn("cpus", services[name])

    def test_object_cache_config_is_closed(self):
        from sandbox.config.object_cache import ObjectCacheConfigError, normalize_object_cache

        self.assertEqual(normalize_object_cache(None), ())
        self.assertEqual(normalize_object_cache({"memcached": True, "redis": True}), ("redis", "memcached"))
        self.assertEqual(normalize_object_cache({"redis": False}), ())
        for bad in ([], {"relay": True}, {"redis": "yes"}):
            with self.subTest(bad=bad):
                with self.assertRaises(ObjectCacheConfigError):
                    normalize_object_cache(bad)

    def test_litespeed_compose(self):
        out = self._render("litespeed")
        self.assertIn("openlitespeed", out)
        self.assertIn("host.docker.internal:host-gateway", out)

    def test_local_source_mounts_are_read_only_for_all_wordpress_services(self):
        """Every generated local source bind is RO in each execution plane."""
        plugins_host = "/tmp/plugins-host"
        for server in ("apache", "nginx", "litespeed"):
            document, extra_source = self._document_with_source(server)
            services = document["services"]
            applicable = ["wp", "wpcli"]
            if server == "nginx":
                applicable.append("nginx")
            for service in applicable:
                volumes = services[service]["volumes"]
                for source in (plugins_host, extra_source):
                    self.assertIn(f"{source}:{source}:ro", volumes,
                                  f"{server}/{service} missing RO source")
                    self.assertNotIn(f"{source}:{source}", volumes,
                                     f"{server}/{service} has RW source")

    def test_runtime_state_and_cache_mount_modes_are_unchanged(self):
        """Source hardening does not make WordPress state or caches RO."""
        runtime = str(core.RUNTIME_DIR)
        for server in ("apache", "nginx", "litespeed"):
            document, _ = self._document_with_source(server)
            services = document["services"]
            wp = services["wp"]["volumes"]
            wpcli = services["wpcli"]["volumes"]
            docroot = core._server_runtime(server)["docroot"]
            self.assertIn(f"{runtime}/wp-ti:{docroot}", wp)
            self.assertNotIn(f"{runtime}/wp-ti:{docroot}:ro", wp)
            self.assertIn(f"{runtime}/seeds:/seeds", wp)
            self.assertIn(f"{runtime}/dl-cache/wp-http:/sandbox-dl-cache", wp)
            self.assertIn(f"{runtime}/wp-ti:{docroot}", wpcli)
            self.assertNotIn(f"{runtime}/wp-ti:{docroot}:ro", wpcli)
            self.assertIn(f"{runtime}/seeds:/seeds", wpcli)
            self.assertIn(f"{runtime}/dl-cache/wp-cli:/tmp/.wp-cli/cache", wpcli)
            self.assertEqual(services["db"]["volumes"], ["db_data:/var/lib/mysql"])
            if server == "nginx":
                self.assertIn(f"{runtime}/wp-ti:/var/www/html:ro",
                              services["nginx"]["volumes"])


class TestWriteComposeFilesConcurrency(unittest.TestCase):
    def test_parallel_orphan_cleanup_tolerates_an_already_removed_file(self):
        class SynchronizedComposeDir:
            def __init__(self, path, barrier):
                self.path = Path(path)
                self.barrier = barrier

            def mkdir(self, *, parents, exist_ok):
                self.path.mkdir(parents=parents, exist_ok=exist_ok)

            def glob(self, pattern):
                entries = list(self.path.glob(pattern))
                self.barrier.wait(timeout=5)
                return iter(entries)

        with tempfile.TemporaryDirectory(prefix="sb-compose-race-") as root:
            compose_root = Path(root) / "compose"
            compose_root.mkdir()
            orphan = compose_root / "removed-instance.yml"
            orphan.write_text("orphan\n", encoding="utf-8")
            compose_dir = SynchronizedComposeDir(compose_root, threading.Barrier(2))
            with (patch.object(docker, "COMPOSE_DIR", compose_dir),
                  patch.object(docker, "_ensure_wp_cli_phar"),
                  patch.object(docker, "_sync_shipped_seeds"),
                  patch.object(docker, "DL_CACHE_DIR", Path(root) / "cache"),
                  patch.object(docker, "_DL_CACHE_LAYERS", ()),
                  patch.object(docker, "_plugins_home", return_value=Path(root)),
                  patch.object(docker, "load_config", return_value={}),
                  patch.object(docker, "resolve_instances", return_value={})):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(docker.write_compose_files, {}) for _ in range(2)]
                    for future in futures:
                        future.result(timeout=5)
            self.assertFalse(orphan.exists())

    def test_sweep_keeps_the_file_of_an_instance_created_after_the_config_was_read(self):
        """A stale `sb` process must not delete a parallel ensure's Compose file."""
        stale, fresh = {"view": "stale"}, {"view": "fresh"}
        with tempfile.TemporaryDirectory(prefix="sb-compose-stale-") as root:
            compose_root = Path(root) / "compose"
            compose_root.mkdir()
            new, orphan = compose_root / "new.yml", compose_root / "gone.yml"
            new.write_text("new\n")
            orphan.write_text("orphan\n")
            with (patch.object(docker, "COMPOSE_DIR", compose_root),
                  patch.object(docker, "_ensure_wp_cli_phar"),
                  patch.object(docker, "_sync_shipped_seeds"),
                  patch.object(docker, "_DL_CACHE_LAYERS", ()),
                  patch.object(docker, "_plugins_home", return_value=Path(root)),
                  patch.object(docker, "load_config", return_value=fresh),
                  patch.object(docker, "resolve_instances",
                               side_effect=lambda cfg: {"new": {"server": "nginx"}}
                               if cfg is fresh else {})):
                docker.write_compose_files(stale)
                self.assertEqual(new.read_text(), "new\n")
                self.assertFalse(orphan.exists())
                with patch.object(docker, "load_config", side_effect=ValueError("unreadable")):
                    docker.write_compose_files(stale)
            self.assertTrue(new.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
