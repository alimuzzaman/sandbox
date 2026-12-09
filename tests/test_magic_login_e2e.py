"""End-to-end WordPress sign-in against real Docker stacks (decision 0009).

Opt-in: SANDBOX_MAGIC_LOGIN_E2E=1 on a Linux host whose Docker has the images
below. Each stack is a real Compose project named as a hosted stack
(``sandbox-host-<project>-<environment>``) with MariaDB and WordPress. Only the
stack record and rendered manifest are written by the test; Sandbox then
resolves the stack, finds the container, installs the plugin and registers
the hash for real, and a plain HTTP client signs in the way the opener page
does and loads /wp-admin/ with the admin bar.

Scenarios:
- two compose files (database in one, WordPress in the other);
- the mu-plugin removed, and replaced by different content, after a "re-lay";
- a running sandbox-login whose loader is older than this runtime, plus an
  older plugin file in place;
- the RexEnv shape: an installer ``wordpress`` container mounts the docroot at
  a RexEnv path while a separate web container serves it (no real RexEnv/Miu
  instance; that layout is what the hosted ``dev`` stack uses);
- a symbolic link planted at the plugin path or its directory: the install
  refuses and the link target is left untouched.

WordPress loads only in the second exec, which runs as the docroot owner.
"""
from __future__ import annotations

import hashlib
import http.client
import os
import pwd
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

from sandbox.hosting import autologin, magic_login, stack_registry
from tests.subprocess_support import run_test_process, synthetic_environment

ENABLED = os.environ.get("SANDBOX_MAGIC_LOGIN_E2E") == "1" and sys.platform.startswith("linux")
DB_IMAGE = "mariadb:11"
WEB_IMAGE = "wordpress:php8.3-apache"
CLI_IMAGE = "wordpress:cli-php8.3"
GATE_IMAGE = "python:3.13-alpine"
REMOTE = "e2e-remote"
ENVIRONMENT = "sandbox"
PLUGIN = "wp-content/mu-plugins/99-sandbox-host-autologin.php"
REX_ROOT = "/home/miu/rexenv/Sites/xs-e2e.rex"
# An older sandbox-login loader than this runtime renders: the gate compared
# exactly this command before decision 0009.
OLD_LOADER = ["python3", "-c", "import time; time.sleep(86400)", "old-login-runtime-source"]

DB = """services:
  db:
    image: {db}
    pull_policy: never
    environment:
      MARIADB_ROOT_PASSWORD: e2e-root
      MARIADB_DATABASE: wp
      MARIADB_USER: wp
      MARIADB_PASSWORD: e2e-wp
    healthcheck:
      test: ["CMD", "healthcheck.sh", "--connect", "--innodb_initialized"]
      interval: 2s
      retries: 90
    mem_limit: 512m
    cpus: 1
"""
DB_ENV = """      WORDPRESS_DB_HOST: db
      WORDPRESS_DB_USER: wp
      WORDPRESS_DB_PASSWORD: e2e-wp
      WORDPRESS_DB_NAME: wp
"""
WEB = """services:
  wordpress:
    image: {web}
    pull_policy: never
    depends_on:
      db:
        condition: service_healthy
    environment:
""" + DB_ENV + """    ports: ["127.0.0.1::80"]
    mem_limit: 512m
    cpus: 1
  sandbox-login:
    image: {gate}
    pull_policy: never
    command: {old_loader}
    mem_limit: 64m
"""
REX = """services:
  # RexEnv's nginx and PHP-FPM serve the docroot at the same absolute path the
  # installer mounts (xs-rexenv.yml); the plugin's hash pool is keyed by it.
  web:
    image: {web}
    pull_policy: never
    working_dir: {rex}
    command: ["sh", "-c", "sed -ri 's!/var/www/html!{rex}!g; s!<Directory /var/www/>!<Directory /home/miu/>!' /etc/apache2/sites-available/*.conf /etc/apache2/apache2.conf && exec docker-entrypoint.sh apache2-foreground"]
    depends_on:
      db:
        condition: service_healthy
    environment:
""" + DB_ENV + """    volumes: ["docroot:{rex}"]
    ports: ["127.0.0.1::80"]
    mem_limit: 512m
    cpus: 1
  wordpress:
    image: {cli}
    pull_policy: never
    command: ["sleep", "86400"]
    # The docroot's owner, as xs-rexenv.yml runs the real installer as miu.
    user: "33:33"
    environment:
      HOME: /tmp
""" + DB_ENV + """    volumes: ["docroot:{rex}"]
    mem_limit: 256m
volumes:
  docroot: {{}}
"""


def _docker_env():
    home = pwd.getpwuid(os.getuid()).pw_dir
    return synthetic_environment({"HOME": home, "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
                                  "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"})


def _run(argv, *, timeout=300, check=True):
    home = pwd.getpwuid(os.getuid()).pw_dir
    result = run_test_process(argv, env={"HOME": home, "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
                                         "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"},
                              timeout=timeout, capture_output=True, text=True)
    if check and result.returncode:
        raise AssertionError(f"{argv[:4]} exited {result.returncode}: {result.stderr[-800:]}")
    return result


class Stack:
    """One real Compose project laid out like a hosted stack."""

    def __init__(self, root: Path, slug: str, files: dict[str, str], *, service: str,
                 container_path: str, web_service: str, wp_path: str):
        self.root, self.slug = root, slug
        self.project = f"mle2e-{slug}"
        self.compose_project = f"sandbox-host-{self.project}-{ENVIRONMENT}"
        self.hostname = f"{slug}.e2e.test"
        self.service, self.container_path = service, container_path
        self.web_service, self.wp_path = web_service, wp_path
        self.source = root / "source" / slug
        self.source.mkdir(parents=True)
        self.files = []
        for name, text in files.items():
            (self.source / name).write_text(text)
            self.files.append(name)
        self.port = None

    def compose(self, *args, **options):
        argv = ["docker", "compose", "-p", self.compose_project]
        for name in self.files:
            argv += ["-f", str(self.source / name)]
        return _run([*argv, *args], **options)

    def container(self, service):
        result = _run(["docker", "ps", "-q", "--no-trunc",
                       "--filter", f"label=com.docker.compose.project={self.compose_project}",
                       "--filter", f"label=com.docker.compose.service={service}"])
        ids = result.stdout.split()
        assert len(ids) == 1, (service, ids)
        return ids[0]

    def up(self):
        self.compose("up", "-d", "--wait", "--wait-timeout", "240", timeout=400)
        web = self.container(self.web_service)
        mapped = _run(["docker", "port", web, "80/tcp"]).stdout.split()[0]
        self.port = int(mapped.rsplit(":", 1)[1])
        deadline = time.monotonic() + 180
        while _run(["docker", "exec", web, "test", "-f", f"{self.wp_path}/wp-config.php"],
                   check=False).returncode:
            if time.monotonic() > deadline:
                raise AssertionError("WordPress files never appeared")
            time.sleep(2)
        installer = self.container(self.service)
        password = secrets.token_urlsafe(18)
        if self.service == self.web_service:
            # The apache image has no WP-CLI: run it beside the container.
            args = ["docker", "run", "--rm", "--user", "33:33", "-e", "HOME=/tmp",
                    "--network", f"{self.compose_project}_default", "--volumes-from", installer,
                    "-e", "WORDPRESS_DB_HOST=db", "-e", "WORDPRESS_DB_USER=wp",
                    "-e", "WORDPRESS_DB_PASSWORD=e2e-wp", "-e", "WORDPRESS_DB_NAME=wp", CLI_IMAGE]
        else:
            args = ["docker", "exec", installer]
        _run([*args, "wp", f"--path={self.wp_path}", "core", "install",
              f"--url=http://{self.hostname}:{self.port}", "--title=E2E", "--admin_user=xsadmin",
              f"--admin_password={password}", "--admin_email=xsadmin@example.invalid", "--skip-email"],
             timeout=180)

    def down(self):
        self.compose("down", "-v", "--remove-orphans", "--timeout", "5", timeout=180, check=False)

    def record(self, stacks: Path) -> dict:
        directory = stacks / self.slug
        directory.mkdir(parents=True)
        (directory / "sandbox.hosting.yml").write_text(
            "# Generated by `sb host stack up`; do not edit.\n"
            f"version: 1\nproject: {self.project}\nenvironments:\n  {ENVIRONMENT}:\n"
            f"    compose:\n      files: [{', '.join(self.files)}]\n      service: {self.web_service}\n"
            "      container_port: 80\n"
            f"    autologin:\n      user: xsadmin\n      service: {self.service}\n"
            f"      request_path: /wp-login.php\n      container_path: {self.container_path}\n"
            f"      ttl_seconds: 900\n    host:\n      primary: {self.hostname}\n")
        return {"remote": REMOTE, "slug": self.slug, "project": self.project, "environment": ENVIRONMENT,
                "manifest": str(directory / "sandbox.hosting.yml")}

    def plugin(self) -> str:
        return _run(["docker", "exec", self.container(self.service), "cat", self.container_path]).stdout


class Browser:
    """The opener page's steps, over plain HTTP to the published port."""

    def __init__(self, stack: Stack):
        self.stack = stack
        self.origin = f"http://{stack.hostname}:{stack.port}"
        self.cookies = {}

    def request(self, method, path, *, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.stack.port, timeout=60)
        sent = {"Host": f"{self.stack.hostname}:{self.stack.port}", **(headers or {})}
        if self.cookies:
            sent["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        connection.request(method, path, body=body, headers=sent)
        response = connection.getresponse()
        text = response.read().decode("utf-8", "replace")
        for header, value in response.getheaders():
            if header.lower() == "set-cookie":
                name, _, rest = value.partition("=")
                self.cookies[name.strip()] = rest.split(";", 1)[0]
        connection.close()
        return response.status, dict((k.lower(), v) for k, v in response.getheaders()), text

    def sign_in(self, link: str):
        parts = urllib.parse.urlsplit(link)
        assert parts.scheme == "https" and parts.hostname == self.stack.hostname, "link host"
        path = f"{parts.path}?{parts.query}"
        status, _, page = self.request("GET", path)
        assert status == 200 and "Signing into WordPress" in page, ("opener", status)
        form = urllib.parse.urlencode({"sandbox_autologin": parts.fragment})
        return self.request("POST", path, body=form, headers={
            "Origin": self.origin, "Sec-Fetch-Site": "same-origin",
            "Content-Type": "application/x-www-form-urlencoded"})


@unittest.skipUnless(ENABLED, "set SANDBOX_MAGIC_LOGIN_E2E=1 on a Linux Docker host")
class MagicLoginEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for image in (DB_IMAGE, WEB_IMAGE, CLI_IMAGE, GATE_IMAGE):
            _run(["docker", "image", "inspect", image], timeout=30)
        cls.tmp = tempfile.TemporaryDirectory(prefix="magic-login-e2e-")
        root = Path(cls.tmp.name)
        tag = secrets.token_hex(3)
        old = ", ".join(f'"{part}"' for part in OLD_LOADER)
        cls.multi = Stack(root, f"multi-{tag}", {
            "compose.db.yml": DB.format(db=DB_IMAGE),
            "compose.wp.yml": WEB.format(web=WEB_IMAGE, gate=GATE_IMAGE, old_loader=f"[{old}]")},
            service="wordpress", web_service="wordpress", wp_path="/var/www/html",
            container_path=f"/var/www/html/{PLUGIN}")
        cls.rex = Stack(root, f"rex-{tag}", {
            "compose.db.yml": DB.format(db=DB_IMAGE),
            "compose.rexenv.yml": REX.format(web=WEB_IMAGE, cli=CLI_IMAGE, rex=REX_ROOT)},
            service="wordpress", web_service="web", wp_path=REX_ROOT,
            container_path=f"{REX_ROOT}/{PLUGIN}")
        cls.stacks = root / "stacks"
        cls.registry = {"version": 1, "stacks": {}}
        try:
            for stack in (cls.multi, cls.rex):
                stack.up()
                record = stack.record(cls.stacks)
                cls.registry["stacks"][stack_registry.record_key(REMOTE, stack.slug)] = record
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        for stack in (getattr(cls, "multi", None), getattr(cls, "rex", None)):
            if stack is not None:
                stack.down()
        cls.tmp.cleanup()

    def issue(self, stack: Stack, token_hash: str, *, calls=None):
        def run(argv, **options):
            if calls is not None:
                calls.append(list(argv))
            return subprocess.run(argv, **options)
        with patch.object(stack_registry, "stack_dir", lambda slug: self.stacks / slug):
            site = magic_login.resolve(REMOTE, name=stack.slug, registry=self.registry)
            self.assertEqual(site.compose_project, stack.compose_project)
            return magic_login.issue(site, token_hash, ttl_seconds=magic_login.PANEL_TTL_SECONDS,
                                     env=_docker_env(), run=run)

    def sign_in(self, stack: Stack, *, calls=None):
        """Resolve, mint and sign in as the panel does; returns the browser."""
        token = secrets.token_urlsafe(32)
        result = self.issue(stack, hashlib.sha256(token.encode()).hexdigest(), calls=calls)
        browser = Browser(stack)
        status, headers, _ = browser.sign_in(f"{result['login_base']}#{token}")
        self.assertEqual(status, 302, "the plugin signs in and redirects")
        self.assertEqual(headers.get("location"), f"{browser.origin}/wp-admin/")
        self.assertTrue(any(name.startswith("wordpress_logged_in_") for name in browser.cookies))
        status, _, page = browser.request("GET", "/wp-admin/")
        self.assertEqual(status, 200)
        self.assertIn('id="wpadminbar"', page, "the admin bar shows")
        # Single use: the same token is refused the second time.
        replay = Browser(stack)
        status, _, _ = replay.sign_in(f"{result['login_base']}#{token}")
        self.assertEqual(status, 403)
        return browser

    def test_a_stack_with_two_compose_files_signs_in(self):
        calls = []
        self.sign_in(self.multi, calls=calls)
        self.assertEqual(self.multi.plugin(), autologin.render_plugin())
        # WordPress (and its drop-ins) ran as www-data, the docroot owner, not as root.
        register = [argv for argv in calls if "--user" in argv]
        self.assertEqual(len(register), 1)
        self.assertEqual(register[0][register[0].index("--user") + 1], "33:33")

    def test_a_planted_symlink_is_refused_and_its_target_left_alone(self):
        container = self.multi.container("wordpress")
        path = self.multi.container_path
        folder = path.rsplit("/", 1)[0]
        victim = "/tmp/sb-e2e-victim"

        def root(script):
            _run(["docker", "exec", "--user", "0:0", container, "sh", "-c", script])
        root(f"printf victim > {victim} && chmod 600 {victim}")
        try:
            for plant in (f"rm -f {path} && ln -s {victim} {path}",
                          f"rm -f {path} && mv {folder} {folder}.real && ln -s {folder}.real {folder}"):
                with self.subTest(plant=plant):
                    root(plant)
                    try:
                        with self.assertRaises(magic_login.SignInError) as caught:
                            self.issue(self.multi, "a" * 64)
                        self.assertEqual(caught.exception.code, magic_login.WORDPRESS_FAILED)
                        self.assertIn("symbolic link", caught.exception.detail)
                        state = _run(["docker", "exec", "--user", "0:0", container, "sh", "-c",
                                      f"cat {victim}; echo; stat -c %a {victim}"]).stdout.split()
                        self.assertEqual(state, ["victim", "600"])
                    finally:
                        root(f"rm -f {path}; if [ -L {folder} ]; then rm {folder} && mv {folder}.real {folder}; fi")
        finally:
            root(f"rm -f {victim}")
        self.sign_in(self.multi)
        self.assertEqual(self.multi.plugin(), autologin.render_plugin())

    def test_a_relay_that_removed_or_changed_the_plugin_signs_in(self):
        container = self.multi.container("wordpress")
        _run(["docker", "exec", container, "rm", "-f", self.multi.container_path])
        self.sign_in(self.multi)
        _run(["docker", "exec", container, "sh", "-c",
              f"printf '<?php\\n// an older Sandbox sign-in plugin\\n' > {self.multi.container_path}"])
        self.sign_in(self.multi)
        self.assertEqual(self.multi.plugin(), autologin.render_plugin())

    def test_a_loader_older_than_the_runtime_does_not_matter(self):
        gate = self.multi.container("sandbox-login")
        command = _run(["docker", "inspect", "--format", "{{json .Config.Cmd}}", gate]).stdout
        self.assertIn("old-login-runtime-source", command)
        self.sign_in(self.multi)

    def test_the_rexenv_layout_signs_in_through_the_installer_container(self):
        self.sign_in(self.rex)
        self.assertEqual(self.rex.plugin(), autologin.render_plugin())

    def test_a_stopped_wordpress_names_the_code(self):
        self.rex.compose("stop", "wordpress", timeout=60)
        try:
            with self.assertRaises(magic_login.SignInError) as caught:
                self.issue(self.rex, "a" * 64)
            self.assertEqual(caught.exception.code, magic_login.NOT_RUNNING)
        finally:
            self.rex.compose("start", "wordpress", timeout=60)


if __name__ == "__main__":
    unittest.main()
