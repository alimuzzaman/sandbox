#!/usr/bin/env python3
"""Live checks for the QA parity work, run on a Docker host (xspeed-dev).

    python3 tests/live_qa_parity_acceptance.py nginx-plugin-rules
    python3 tests/live_qa_parity_acceptance.py apache-modules
    python3 tests/live_qa_parity_acceptance.py php-images object-cache

nginx-plugin-rules: applies and reverts the xSpeed-shaped fixture with
`sb server config` against disposable nginx. Checks the machine grant, cache
hits, device copies, bypasses, headers, gzip and the hit log.

apache-modules: starts the Apache web service with the exact command the
Compose renderer writes, behind an .htaccess that uses Header, ExpiresActive,
DEFLATE, BROTLI_COMPRESS and SetEnvIf, and checks each one takes effect.

php-images: checks Docker Hub tags for the images PHP 7.4, 8.3 and 8.5
select on each server stack.

object-cache: starts the rendered Redis and Memcached services and checks
their protocols across the instance's private Compose network.

Containers fit within 2 CPUs and 3 GB each and are removed on exit. Prints
one JSON line per check and exits non-zero on any failure.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path
import platform
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from uuid import uuid4

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from tests.subprocess_support import run_test_process

LIMITS = ("--cpus", "2", "--memory", "3g")
RESULTS: list[dict] = []


def check(name: str, ok: bool, **detail) -> None:
    RESULTS.append({"check": name, "ok": bool(ok), **detail})
    print(json.dumps(RESULTS[-1], sort_keys=True), flush=True)


def docker(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return run_test_process(["docker", *args], capture_output=True, text=True, timeout=timeout)


def fetch(url: str, headers: dict | None = None) -> tuple[int, dict, bytes]:
    # A fixed Host keeps xSpeed's cache host free of the published port.
    request = urllib.request.Request(url, headers={"Host": "qa.test", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
    except urllib.error.HTTPError as error:
        return error.code, {k.lower(): v for k, v in error.headers.items()}, error.read()


def wait_http(url: str, seconds: int = 60) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            fetch(url)
            return
        except OSError:
            time.sleep(1)
    raise RuntimeError("server did not answer in time")


def published_port(container: str) -> str:
    out = docker("port", container, "80/tcp").stdout.strip().splitlines()
    return out[0].rsplit(":", 1)[1]


# ---------------------------------------------------------------------------


def nginx_plugin_rules() -> None:
    from tests.test_server_config_plugin_rules import PLUGIN_RULES_AUTHORITY, XSPEED_UNIFIED

    with tempfile.TemporaryDirectory(prefix="qa-nginx-") as tmp:
        tmp_path = Path(tmp)
        instance = f"qa-parity-{uuid4().hex[:12]}"
        incarnation = f"inc_{uuid4().hex}"
        state = tmp_path / "state"
        runtime = state / "runtime"
        project = tmp_path / "project"
        project.mkdir()
        (project / "sandbox.config.json").write_text('{"server":"nginx"}\n')
        fixture_env = {
            "SANDBOX_HOME": str(state), "SANDBOX_RUNTIME": str(runtime),
            "SANDBOX_PROJECT_ROOTS": str(project),
        }
        registered = run_test_process(
            [sys.executable, "-c", (
                "import sys; from pathlib import Path; "
                "from sandbox.project_registry.json import JsonRegistryRepository; "
                "from sandbox.server_config.context import project_mount; "
                "mount = project_mount(Path(sys.argv[4]), sys.argv[3]); "
                "registry = JsonRegistryRepository(Path(sys.argv[4]).parent / 'registry.json'); "
                "registry.put(sys.argv[1], instance=sys.argv[2], "
                "instance_incarnation_id=sys.argv[3], server='nginx', status='ready', "
                "server_config_mount_id=mount.mount_id, "
                "wordpress_port=8300, db_port=3500, mailpit_port=8301)"
            ), str(project), instance, incarnation, str(runtime / "server-config")],
            env=fixture_env, cwd=REPOSITORY_ROOT, capture_output=True, text=True,
        )
        registered.check_returncode()
        fragment_file = tmp_path / "xspeed.conf"
        fragment_file.write_text(XSPEED_UNIFIED)

        def server_config(action, *args):
            result = run_test_process(
                [str(REPOSITORY_ROOT / "sb"), "server", "config", action, *args,
                 "--instance", instance, "--json"],
                env=fixture_env, cwd=REPOSITORY_ROOT, capture_output=True, text=True,
            )
            try:
                return json.loads(result.stdout)
            except ValueError:
                return {"ok": False, "exit_code": result.returncode, "stderr": result.stderr[-400:]}

        apply_args = ("--name", "xspeed", "--file", str(fragment_file),
                      "--authority", PLUGIN_RULES_AUTHORITY)

        docroot = tmp_path / "html"
        cache = docroot / "wp-content/cache/xspeed-static/qa.test/sample-page"
        cache.mkdir(parents=True)
        (cache / "index-d.html").write_text("DESKTOP COPY\n")
        (cache / "index-m.html").write_text("MOBILE COPY\n")
        cart = docroot / "wp-content/cache/xspeed-static/qa.test/cart"
        cart.mkdir(parents=True)
        (cart / "index-d.html").write_text("CART COPY\n")
        (docroot / "index.php").write_text("<?php // never executed here\n")
        (docroot / "style.css").write_text("body{color:#123}\n" * 200)
        uploads = docroot / "wp-content/uploads"
        (uploads / "xspeed").mkdir(parents=True)
        (uploads / "photo.jpg").write_bytes(b"JPEG fixture")
        (uploads / "photo.jpg.webp").write_bytes(b"WebP fixture")
        fragments_dir = runtime / "server-config" / incarnation
        fragments_dir.mkdir(mode=0o700, parents=True)
        for path in (docroot, *docroot.rglob("*")):
            path.chmod(0o777 if path.is_dir() else 0o666)

        name = f"sandbox-{instance}-nginx-1"
        run = docker(
            "run", "-d", "--name", name, *LIMITS, "-p", "127.0.0.1::80",
            "--add-host", "wp:127.0.0.1",
            "-v", f"{docroot}:/var/www/html:ro",
            "-v", f"{uploads}:/var/www/html/wp-content/uploads",
            "-v", f"{REPOSITORY_ROOT / 'config/nginx-sandbox.conf'}:/etc/nginx/conf.d/default.conf:ro",
            "-v", f"{fragments_dir}:/etc/nginx/sandbox-fragments:ro",
            "nginx:1.27-alpine",
        )
        check("nginx_started", run.returncode == 0, stderr=run.stderr.strip()[-400:])
        if run.returncode != 0:
            docker("rm", "-f", name)
            return
        try:
            base = f"http://127.0.0.1:{published_port(name)}"
            wait_http(base + "/style.css")
            desktop_ua = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/130"}
            phone_ua = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile/15E148"}

            _, headers, _ = fetch(base + "/sample-page", desktop_ua)
            check("cache_inactive_before_apply", "x-xspeed-cache" not in headers)
            denied = server_config("apply", *apply_args)
            check("cli_refuses_without_machine_grant", denied.get("code") == "authority_not_enabled",
                  result=denied)
            (state / "sandbox.local.yml").write_text(
                f"server_config:\n  authorities: [{PLUGIN_RULES_AUTHORITY}]\n"
            )
            applied = server_config("apply", *apply_args)
            check("cli_validates_and_applies_fragment", applied.get("outcome") == "active",
                  result=applied)
            if applied.get("outcome") != "active":
                return
            status, headers, body = fetch(base + "/sample-page", desktop_ua)
            check("desktop_hit_serves_desktop_copy",
                  status == 200 and body == b"DESKTOP COPY\n"
                  and headers.get("x-xspeed-cache") == "HIT (nginx)"
                  and headers.get("x-xspeed-rules") == "e72eb910"
                  and headers.get("cdn-cache-control") == "no-store",
                  status=status, cache=headers.get("x-xspeed-cache"))
            status, headers, body = fetch(base + "/sample-page", phone_ua)
            check("phone_hit_serves_mobile_copy", status == 200 and body == b"MOBILE COPY\n",
                  status=status)
            status, headers, body = fetch(base + "/sample-page", {**phone_ua, "Sec-CH-UA-Mobile": "?0"})
            check("client_hint_overrides_phone_ua", body == b"DESKTOP COPY\n", status=status)
            for label, extra, path in (
                ("query_string_bypasses", {}, "/sample-page?x=1"),
                ("logged_in_cookie_bypasses", {"Cookie": "wordpress_logged_in_abc=1"}, "/sample-page"),
                ("edge_device_header_bypasses", {"CF-Device-Type": "mobile"}, "/sample-page"),
                ("excluded_url_bypasses", {}, "/cart/"),
            ):
                status, headers, body = fetch(base + path, {**desktop_ua, **extra})
                check(label, headers.get("x-xspeed-cache") is None and b"COPY" not in body, status=status)
            status, headers, _ = fetch(base + "/wp-content/cache/xspeed-static/qa.test/sample-page/index-d.html")
            check("cache_tree_is_internal", status == 404, status=status)
            status, headers, body = fetch(base + "/style.css", {"Accept-Encoding": "gzip"})
            check("browser_cache_header_and_gzip",
                  headers.get("cache-control") == "public, max-age=31536000, immutable"
                  and headers.get("content-encoding") == "gzip"
                  and gzip.decompress(body).startswith(b"body{color:#123}"),
                  cache_control=headers.get("cache-control"), encoding=headers.get("content-encoding"))
            status, _, body = fetch(base + "/wp-content/uploads/photo.jpg", {"Accept": "image/webp"})
            check("image_negotiation_serves_webp_sibling", status == 200 and body == b"WebP fixture",
                  status=status)
            time.sleep(7)  # access_log flush=5s
            log = uploads / "xspeed/hits.log"
            lines = log.read_text().splitlines() if log.exists() else []
            check("hits_logged_under_uploads", len(lines) >= 3, lines=len(lines))
            status, _, _ = fetch(base + "/wp-content/uploads/xspeed/hits.log")
            check("hit_log_is_private", status == 403, status=status)
            reverted = server_config("revert", "--name", "xspeed")
            check("cli_reverts_fragment", reverted.get("ok") is True, result=reverted)
            for _ in range(20):
                _, headers, _ = fetch(base + "/sample-page", desktop_ua)
                if "x-xspeed-cache" not in headers:
                    break
                time.sleep(0.1)
            check("cache_inactive_after_revert", "x-xspeed-cache" not in headers)
        finally:
            logs = docker("logs", "--tail", "20", name).stderr.strip()
            removed = docker("rm", "-f", name)
            check("nginx_removed", removed.returncode == 0)
            check("nginx_error_log_clean", "[emerg]" not in logs and "[crit]" not in logs,
                  tail=logs[-400:])


# ---------------------------------------------------------------------------

HTACCESS = """Header set X-QA-Headers "on"
ExpiresActive On
ExpiresByType text/css "access plus 1 year"
AddOutputFilterByType BROTLI_COMPRESS text/css
AddOutputFilterByType DEFLATE text/plain
SetEnvIf Request_URI "\\.txt$" QA_TXT=1
Header set X-QA-SetEnvIf "matched" env=QA_TXT
"""


def apache_command() -> tuple[str, list[str]]:
    import yaml
    with tempfile.TemporaryDirectory(prefix="qa-apache-reg-") as tmp:
        document = yaml.safe_load(render_compose_fixture(tmp, "apache"))
    wp = document["services"]["wp"]
    return wp["image"], shlex.split(wp["command"])


def apache_modules() -> None:
    image, command = apache_command()
    check("apache_command_enables_modules",
          "a2enmod -q headers expires deflate brotli setenvif" in command[-1], image=image)
    with tempfile.TemporaryDirectory(prefix="qa-apache-") as tmp:
        docroot = Path(tmp) / "html"
        docroot.mkdir()
        (docroot / "index.php").write_text("<?php echo 'ok';\n")
        (docroot / ".htaccess").write_text(HTACCESS)
        (docroot / "big.css").write_text("body{color:#123}\n" * 400)
        (docroot / "big.txt").write_text("plain text line\n" * 400)
        for path in (docroot, *docroot.iterdir()):
            path.chmod(0o777 if path.is_dir() else 0o666)
        name = f"qa-parity-apache-{uuid4().hex[:12]}"
        run = docker("run", "-d", "--name", name, *LIMITS, "-p", "127.0.0.1::80",
                     "-v", f"{docroot}:/var/www/html", image, *command, timeout=600)
        check("apache_started", run.returncode == 0, stderr=run.stderr.strip()[-400:])
        if run.returncode != 0:
            docker("rm", "-f", name)
            return
        try:
            base = f"http://127.0.0.1:{published_port(name)}"
            wait_http(base + "/big.txt", 90)
            modules = docker("exec", name, "apache2ctl", "-M").stdout
            for module in ("headers_module", "expires_module", "deflate_module",
                           "brotli_module", "setenvif_module", "rewrite_module"):
                check(f"loaded_{module}", module in modules)
            status, headers, body = fetch(base + "/big.css", {"Accept-Encoding": "br"})
            check("htaccess_header_set", headers.get("x-qa-headers") == "on", status=status)
            check("htaccess_expires", "max-age=31536000" in headers.get("cache-control", "")
                  and "expires" in headers, cache_control=headers.get("cache-control"))
            check("htaccess_brotli", headers.get("content-encoding") == "br",
                  encoding=headers.get("content-encoding"))
            status, headers, body = fetch(base + "/big.txt", {"Accept-Encoding": "gzip"})
            check("htaccess_deflate", headers.get("content-encoding") == "gzip"
                  and gzip.decompress(body).startswith(b"plain text line"),
                  encoding=headers.get("content-encoding"))
            check("htaccess_setenvif", headers.get("x-qa-setenvif") == "matched", status=status)
        finally:
            removed = docker("rm", "-f", name)
            check("apache_removed", removed.returncode == 0)


# ---------------------------------------------------------------------------


def php_images() -> None:
    from sandbox.core._docker import _cli_image, _web_image

    architecture = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
    for php in ("7.4", "8.0", "8.3", "8.4", "8.5"):
        images = {
            "apache": _web_image("apache", php),
            "nginx": _web_image("nginx", php),
            "litespeed": _web_image("litespeed", php),
            "wpcli": _cli_image(php),
        }
        for stack, image in images.items():
            if php in {"8.0", "8.4"} and stack != "litespeed":
                continue
            repository, tag = image.split(":")
            namespace, name = repository.split("/") if "/" in repository else ("library", repository)
            url = f"https://hub.docker.com/v2/namespaces/{namespace}/repositories/{name}/tags/{tag}"
            try:
                with urllib.request.urlopen(url, timeout=15) as response:
                    metadata = json.load(response)
                published = any(
                    item.get("os") == "linux" and item.get("architecture") == architecture
                    for item in metadata["images"]
                )
                check(f"php{php}_{stack}_image_published", published, image=image,
                      architecture=architecture)
            except (OSError, ValueError, KeyError) as error:
                check(f"php{php}_{stack}_image_published", False, image=image, error=str(error))


def render_compose_fixture(directory: str, server: str, object_cache=()) -> str:
    result = run_test_process(
        [sys.executable, "-c", (
            "import sys; from pathlib import Path; "
            "from sandbox.project_registry.json import JsonRegistryRepository; "
            "from sandbox.core import resolve_instances, render_compose; "
            "root = Path(sys.argv[1]); "
            "registry = JsonRegistryRepository(root / 'runtime/registry.json'); "
            "registry.put(str(root / 'project'), instance='qa', wordpress_port=8300, "
            "db_port=3500, mailpit_port=8301, server=sys.argv[2]); "
            "cfg = resolve_instances({})['qa']; cfg['object_cache'] = sys.argv[3:]; "
            "print(render_compose('qa', cfg, root / 'plugins'))"
        ), directory, server, *object_cache],
        env={"SANDBOX_HOME": directory, "SANDBOX_RUNTIME": str(Path(directory) / "runtime")},
        cwd=REPOSITORY_ROOT, text=True, capture_output=True, check=True,
    )
    return result.stdout


def object_cache() -> None:
    with tempfile.TemporaryDirectory(prefix="qa-object-cache-") as tmp:
        file = Path(tmp) / "compose.yml"
        file.write_text(render_compose_fixture(tmp, "apache", ("redis", "memcached")))
        name = f"qa-parity-cache-{uuid4().hex[:12]}"
        base = ("compose", "-f", str(file), "-p", name)
        try:
            started = docker(*base, "up", "-d", "redis", "memcached", timeout=300)
            check("object_cache_services_started", started.returncode == 0,
                  stderr=started.stderr[-400:])
            if started.returncode:
                return
            for _ in range(15):
                redis = docker(*base, "exec", "-T", "redis", "redis-cli", "-h", "redis", "ping")
                memcached = docker(*base, "exec", "-T", "redis", "sh", "-c",
                                   "printf 'version\\r\\n' | nc -w 2 memcached 11211")
                if redis.stdout.strip() == "PONG" and memcached.stdout.startswith("VERSION "):
                    break
                time.sleep(1)
            check("redis_answers_on_private_network", redis.stdout.strip() == "PONG")
            check("memcached_answers_on_private_network", memcached.stdout.startswith("VERSION "))
        finally:
            down = docker(*base, "down", "--remove-orphans")
            check("object_cache_services_stopped", down.returncode == 0, stderr=down.stderr[-400:])


def main() -> int:
    actions = {"nginx-plugin-rules": nginx_plugin_rules, "apache-modules": apache_modules,
               "php-images": php_images, "object-cache": object_cache}
    selected = sys.argv[1:] or list(actions)
    for name in selected:
        try:
            actions[name]()
        except Exception as error:  # report and continue to the next group
            check(f"{name}_crashed", False, error=f"{type(error).__name__}: {error}"[:400])
    failed = [item["check"] for item in RESULTS if not item["ok"]]
    print(json.dumps({"summary": True, "checks": len(RESULTS), "failed": failed}), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
