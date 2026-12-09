"""Sign-in reads the stack record and its WordPress container only (decision 0011)."""
from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.hosting import magic_login, stack_registry

MANIFEST = """version: 1
project: demo-app
environments:
  sandbox:
    compose: {files: [a.yml, b.yml, c.yml], service: edge, container_port: 80}
    host: {primary: wp-demo.example.test}
%s"""
AUTOLOGIN = """    autologin:
      user: xsadmin
      service: wordpress
      request_path: /wp-login.php
      container_path: /srv/site/wp-content/mu-plugins/99-sandbox-host-autologin.php
      ttl_seconds: 900
"""
SHARE = "    share: {agent_mint: true}\n"
CONTAINER = "d" * 64
DONE = b"...sandbox-sign-in-registered"
OWNER = b"sandbox-sign-in-owner 33:33"


class Docker:
    """`docker ps`, then the install exec (`-i`), then the register exec (`--user`)."""

    def __init__(self, *, ps="", ps_code=0, install=None, register=None):
        self.calls = []
        self.ps, self.ps_code = ps, ps_code
        self.install = install or subprocess.CompletedProcess([], 0, OWNER, b"")
        self.register = register or subprocess.CompletedProcess([], 0, DONE, b"")

    def __call__(self, argv, **options):
        self.calls.append((list(argv), options))
        if argv[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(argv, self.ps_code, self.ps, "permission denied")
        return self.install if argv[2] == "-i" else self.register


class MagicLoginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.stacks = Path(self.tmp.name)
        patcher = patch.object(stack_registry, "stack_dir", lambda slug: self.stacks / slug)
        patcher.start()
        self.addCleanup(patcher.stop)

    def registry(self, *, block=AUTOLOGIN, extra=SHARE, slug="demo", manifest=None):
        directory = self.stacks / slug
        directory.mkdir(exist_ok=True)
        (directory / "sandbox.hosting.yml").write_text(MANIFEST % (block + extra))
        record = {"remote": "srv", "slug": slug, "project": "demo-app", "environment": "sandbox",
                  "manifest": manifest or str(directory / "sandbox.hosting.yml")}
        return {"stacks": {stack_registry.record_key("srv", slug): record}}

    def test_resolve_reads_the_record_and_manifest_only(self):
        # No git, compose-file, lifetime, share or runtime-version read exists to patch.
        with patch("subprocess.run", side_effect=AssertionError("resolve runs no process")):
            site = magic_login.resolve("srv", name="demo", registry=self.registry())
        self.assertEqual((site.slug, site.service, site.user, site.hostname, site.compose_project),
                         ("demo", "wordpress", "xsadmin", "wp-demo.example.test",
                          "sandbox-host-demo-app-sandbox"))
        self.assertEqual(site.login_base, "https://wp-demo.example.test/wp-login.php?sandbox_autologin=1")
        self.assertFalse(site.private)
        self.assertTrue(site.agent_mint)

    def test_resolve_by_target_and_refusals_name_their_code(self):
        registry = self.registry()
        self.assertEqual(magic_login.resolve("srv", target="demo-app/sandbox", registry=registry).slug, "demo")
        for kwargs, code in (({"name": "other"}, magic_login.STACK_UNKNOWN),
                             ({"name": "demo", "remote": "elsewhere"}, magic_login.STACK_UNKNOWN),
                             ({"name": "demo", "environment": "prod"}, magic_login.STACK_UNKNOWN)):
            remote = kwargs.pop("remote", "srv")
            with self.subTest(kwargs=kwargs), self.assertRaises(magic_login.SignInError) as caught:
                magic_login.resolve(remote, registry=registry, **kwargs)
            self.assertEqual(caught.exception.code, code)
        with self.assertRaises(magic_login.SignInError) as caught:
            magic_login.resolve("srv", name="demo", registry=self.registry(block=""))
        self.assertEqual(caught.exception.code, magic_login.NOT_DECLARED)
        with self.assertRaises(magic_login.SignInError) as caught:
            magic_login.resolve("srv", name="demo", registry=self.registry(manifest="/tmp/elsewhere.yml"))
        self.assertEqual(caught.exception.code, magic_login.MANIFEST_UNAVAILABLE)
        registry = self.registry()
        (self.stacks / "demo" / "sandbox.hosting.yml").write_text("project: [")
        with self.assertRaises(magic_login.SignInError) as caught:
            magic_login.resolve("srv", name="demo", registry=registry)
        self.assertEqual(caught.exception.code, magic_login.MANIFEST_UNAVAILABLE)

    def test_private_share_is_recorded(self):
        site = magic_login.resolve("srv", name="demo", registry=self.registry(
            extra="    share: {hostname: share-demo.example.test, private: true}\n"))
        self.assertTrue(site.private)

    def test_issue_refreshes_the_plugin_and_registers_only_the_hash(self):
        from sandbox.hosting.autologin import render_plugin
        site = magic_login.resolve("srv", name="demo", registry=self.registry())
        token = "t" * 43
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        docker = Docker(ps=CONTAINER + "\n")
        result = magic_login.issue(site, token_hash, ttl_seconds=120, env={"PATH": "/usr/bin"}, run=docker)
        self.assertEqual(result["login_base"], site.login_base)
        self.assertEqual((result["one_time"], result["user"]), (True, "xsadmin"))
        (ps, ps_options), (install, install_options), (register, register_options) = docker.calls
        self.assertIn("label=com.docker.compose.oneoff=False", ps)
        # The install exec loads no WordPress code and gets the plugin on stdin.
        self.assertEqual(install[:7], ["docker", "exec", "-i", CONTAINER, "php", "-n", "-r"])
        self.assertNotIn("wp-load.php';", install[-1])
        self.assertNotIn(token_hash, install[-1])
        self.assertEqual(install_options["input"], render_plugin().encode())
        # The register exec runs as the owner the install exec reported.
        self.assertEqual(register[:9], ["docker", "exec", "--user", "33:33", CONTAINER, "php", "-d",
                                        "memory_limit=1024M", "-r"])
        self.assertIn(token_hash, register[-1])
        self.assertIn("SHORTINIT", register[-1])
        self.assertEqual(register_options["input"], b"")
        for call, call_options in docker.calls:
            self.assertNotIn(token, " ".join(call))
            self.assertEqual(call_options["env"], {"PATH": "/usr/bin"})

    def test_issue_refusals_name_their_code(self):
        site = magic_login.resolve("srv", name="demo", registry=self.registry())
        cases = (
            (Docker(ps=""), magic_login.NOT_RUNNING),
            (Docker(ps_code=1), magic_login.DOCKER_UNAVAILABLE),
            (Docker(ps=CONTAINER, install=subprocess.CompletedProcess([], 75, b"", b"")),
             magic_login.WORDPRESS_FAILED),
            # An install exec that names no owner never leads to a register exec.
            (Docker(ps=CONTAINER, install=subprocess.CompletedProcess([], 0, b"owner? root", b"")),
             magic_login.WORDPRESS_FAILED),
            # A root-owned docroot never leads to WordPress running as root.
            (Docker(ps=CONTAINER, install=subprocess.CompletedProcess([], 0, b"sandbox-sign-in-owner 0:33", b"")),
             magic_login.OWNER_ROOT),
            # wp_die can exit 0 without registering; the marker is missing then.
            (Docker(ps=CONTAINER, register=subprocess.CompletedProcess([], 0, b"Error establishing", b"")),
             magic_login.WORDPRESS_FAILED),
        )
        for docker, code in cases:
            with self.subTest(code=code), self.assertRaises(magic_login.SignInError) as caught:
                magic_login.issue(site, "a" * 64, ttl_seconds=120, env={}, run=docker)
            self.assertEqual(caught.exception.code, code)
            if code == magic_login.OWNER_ROOT:
                self.assertEqual(len(docker.calls), 2, "no register exec for a root owner")
        for exit_code, reason in ((75, "could not be written"), (77, "symbolic link")):
            docker = Docker(ps=CONTAINER, install=subprocess.CompletedProcess([], exit_code, b"", b""))
            with self.subTest(exit_code=exit_code), self.assertRaises(magic_login.SignInError) as caught:
                magic_login.issue(site, "a" * 64, ttl_seconds=120, env={}, run=docker)
            self.assertIn(reason, caught.exception.detail)
            self.assertEqual(len(docker.calls), 2, "no register exec after a failed install")
        for bad in ("A" * 64, "a" * 63):
            with self.assertRaises(magic_login.SignInError):
                magic_login.issue(site, bad, ttl_seconds=120, env={}, run=Docker(ps=CONTAINER))

    def test_install_refuses_links_and_writes_through_an_exclusive_random_file(self):
        program = magic_login.install_program(
            magic_login.resolve("srv", name="demo", registry=self.registry()))
        self.assertIn("if (is_link($d) || is_link($t)) exit(77);", program)
        self.assertIn("bin2hex(random_bytes(12))", program)
        self.assertIn("@fopen($tmp,'x')", program)
        self.assertNotIn("getmypid", program)
        self.assertNotIn("chmod", program, "umask sets the mode; chmod would follow a swapped link")
        self.assertLess(program.index("exit(77)"), program.index("fopen"))

    def test_panel_sign_in_returns_the_link_once_with_a_120_second_token(self):
        registry = self.registry()
        docker = Docker(ps=CONTAINER)
        with patch.object(stack_registry, "read", return_value=registry), \
                patch("sandbox.core._remote.get_remote", return_value=None), \
                patch.object(magic_login, "owner_env", return_value={}), \
                patch("sandbox.application.server_cli.read_current_server_owner",
                      return_value=SimpleNamespace(uid=os.geteuid())), \
                patch("subprocess.run", docker):
            result = magic_login.panel_sign_in("srv", "demo")
        base, token = result["url"].split("#", 1)
        self.assertEqual(base, "https://wp-demo.example.test/wp-login.php?sandbox_autologin=1")
        self.assertEqual(len(token), 43)
        argv = docker.calls[2][0]
        self.assertIn(hashlib.sha256(token.encode()).hexdigest(), argv[-1])
        self.assertNotIn(token, " ".join(argv))
        issued = int(argv[-1].split("sandbox_host_autologin_register(")[1].split(",")[2])
        self.assertEqual(result["expires_at"] - issued, magic_login.PANEL_TTL_SECONDS)

    def test_panel_refuses_without_agent_mint_or_behind_a_private_gate_before_any_docker_call(self):
        # Any Tailnet device reaches the panel; share.agent_mint is the stack's opt-in.
        cases = (
            ("", magic_login.NOT_ENABLED),
            ("    share: {agent_mint: false}\n", magic_login.NOT_ENABLED),
            ("    share: {agent_mint: 'true'}\n", magic_login.NOT_ENABLED),
            ("    share: {agent_mint: true, hostname: share-demo.example.test, private: true}\n",
             magic_login.PRIVATE),
        )
        for extra, code in cases:
            registry = self.registry(extra=extra)
            with self.subTest(extra=extra), patch.object(stack_registry, "read", return_value=registry), \
                    patch("sandbox.core._remote.get_remote", return_value=None), \
                    patch("subprocess.run", side_effect=AssertionError("no docker call")), \
                    self.assertRaises(magic_login.SignInError) as caught:
                magic_login.panel_sign_in("srv", "demo")
            self.assertEqual(caught.exception.code, code)

    def test_panel_refuses_when_it_does_not_run_as_the_owner(self):
        registry = self.registry()
        with patch.object(stack_registry, "read", return_value=registry), \
                patch("sandbox.core._remote.get_remote", return_value=None), \
                patch("sandbox.application.server_cli.read_current_server_owner",
                      return_value=SimpleNamespace(uid=os.geteuid() + 1)), \
                patch("subprocess.run", side_effect=AssertionError("no docker call")), \
                self.assertRaises(magic_login.SignInError) as caught:
            magic_login.panel_sign_in("srv", "demo")
        self.assertEqual(caught.exception.code, magic_login.OWNER_MISMATCH)


if __name__ == "__main__":
    unittest.main()
