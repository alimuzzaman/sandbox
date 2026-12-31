"""Spec 071: `sb host stack` templates, ports, hostname ownership and commands."""
from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import sandbox.core._hosting as hosting
from sandbox.commands import host_stack
from sandbox.commands import hosting as hosting_cmd
from sandbox.hosting import hostname_ownership, stack_registry, stack_template
from sandbox.hosting.stack_template import StackRef, StackTemplateError
from sandbox.hosting.lifetime import client as lifetime_client, hoststore
from tests.subprocess_support import run_test_process

OWNER_A = {"label": "alice", "controller": "a" * 32}
OWNER_B = {"label": "bob", "controller": "b" * 32}

COMMIT = "a" * 40

TEMPLATE = """\
version: 1
project: xspeed-hub-{slug}
stack:
  slug: '^[a-z0-9][a-z0-9-]{1,30}$'
  ports: [mailpit]
environments:
  sandbox:
    compose:
      files: [compose.yml]
      service: web
      container_port: 80
      background_services: [mailpit]
    healthcheck: {path: /, statuses: [200]}
    host:
      primary: hub-{slug}.example.test
      aliases:
        - hostname: admin-{slug}.example.test
          mode: serve
        - hostname: renderer-{slug}.example.test
          mode: serve
    deploy:
      allowed_branches: ['{ref_branch}']
      require_clean: true
    cloudflare: {proxied: true, tls: origin-ca, ssl_mode: strict}
    secrets:
      values:
        BRANCH_SLUG: '{slug}'
        HUB_HOST: 'hub-{slug}.example.test'
        MAILPIT_PORT: '{port:mailpit}'
      generated:
        PG_PASSWORD: 'XSPEED_HUB_SBX_{SLUG}_PG_PASSWORD'
"""
COMPOSE = """\
services:
  web:
    image: nginx:alpine
  mailpit:
    image: axllent/mailpit
    ports:
      - "127.0.0.1:${MAILPIT_PORT:-8025}:8025"
"""


def _yaml(text: str) -> dict:
    import yaml
    return yaml.safe_load(text)


def _git(cwd: Path, *arguments: str) -> str:
    result = run_test_process(
        ("git", "-C", str(cwd), *arguments),
        env={"HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
             "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test"},
        capture_output=True, text=True, check=True, timeout=30)
    return result.stdout.strip()


class _Runtime:
    """A temporary SANDBOX runtime dir patched into every reader."""

    def __init__(self, test: unittest.TestCase):
        self.base = Path(tempfile.mkdtemp())
        test.addCleanup(shutil.rmtree, self.base, True)
        self.runtime = self.base / "runtime"
        self.runtime.mkdir()
        patcher = patch("sandbox.core._paths.RUNTIME_DIR", self.runtime)
        patcher.start()
        test.addCleanup(patcher.stop)

    def checkout(self, template: str = TEMPLATE, *, name: str = "hub", subdir: str = ".",
                 compose: str = COMPOSE) -> Path:
        """A committed checkout with the template and its compose file in ``subdir``."""
        root = self.base / name
        root.mkdir()
        _git(root, "init", "--quiet", "--initial-branch=main")
        folder = root / subdir
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "sandbox.hosting.yml").write_text(template)
        (folder / "compose.yml").write_text(compose)
        _git(root, "add", "-A")
        _git(root, "commit", "--quiet", "-m", "init")
        _git(root, "branch", "stack/demo")
        return root


class TemplateSchemaTests(unittest.TestCase):
    def test_gate_placeholders_render_distinct_names_and_literal_regex_values(self):
        import copy
        import re
        import yaml
        document = yaml.safe_load(TEMPLATE)
        env = document['environments']['sandbox']
        env['share'] = {'hostname': 'share-{slug}.example.test'}
        env['autologin'] = {'entries': {'app': {
            'hostname': 'login-{slug}.example.test',
            'magic_link': {'request_origin': 'https://app-{slug}.example.test',
                           'link_origin': 'https://app-{slug}.example.test',
                           'link_pattern': r'^/login/{ref_branch}/[a-z]{4,8}$',
                           'required_params': {'return': 'https://app-{slug}.example.test'}}}}}
        template = stack_template.parse_template(document)
        for slug in ('first', 'second'):
            rendered = stack_template.render(template, slug=slug,
                ref=StackRef('feature.v2', COMMIT, 'feature.v2'), ports={'mailpit': 18142},
                source_root='/fixture', template_path='/template.yml')
            result = rendered['environments']['sandbox']
            self.assertEqual(result['share']['hostname'], f'share-{slug}.example.test')
            self.assertEqual(result['autologin']['entries']['app']['hostname'], f'login-{slug}.example.test')
            pattern = result['autologin']['entries']['app']['magic_link']['link_pattern']
            self.assertIsNotNone(re.fullmatch(pattern, '/login/feature.v2/abcd'))
            self.assertIsNone(re.fullmatch(pattern, '/login/featureXv2/abcd'))
        for path in ('user', 'container_path', 'request_path'):
            invalid = copy.deepcopy(document)
            invalid['environments']['sandbox']['autologin'][path] = '{slug}'
            with self.subTest(path=path), self.assertRaises(StackTemplateError):
                stack_template.parse_template(invalid)

    def test_plain_commands_refuse_a_template(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "sandbox.hosting.yml").write_text(TEMPLATE)
            Path(directory, "compose.yml").write_text(COMPOSE)
            with self.assertRaises(hosting.HostingRefusal) as caught:
                hosting.validate_manifest(directory)
        self.assertEqual(caught.exception.code, "stack_template_requires_stack_up")

    def test_placeholder_without_stack_block_is_still_a_template(self):
        self.assertEqual(stack_template.manifest_kind({"project": "hub-{slug}"}), "template")
        self.assertEqual(stack_template.manifest_kind({"project": "hub"}), "plain")
        # Basic-auth route parameters are not stack placeholders.
        self.assertEqual(stack_template.manifest_kind({"x": "/api/{id}"}), "plain")

    def test_placeholder_outside_allowed_fields_is_refused(self):
        data = _yaml(TEMPLATE)
        data["environments"]["sandbox"]["healthcheck"]["path"] = "/{slug}"
        with self.assertRaisesRegex(StackTemplateError, "healthcheck.path") as caught:
            stack_template.parse_template(data)
        self.assertEqual(caught.exception.code, "stack_template_invalid")

    def test_unknown_placeholder_undeclared_port_and_stray_brace(self):
        for field, value, message in (
                ("BRANCH_SLUG", "{branch}", "unknown placeholder"),
                ("BRANCH_SLUG", "{port:smtp}", "does not declare"),
                ("BRANCH_SLUG", "{slug", "unbalanced"),
        ):
            data = _yaml(TEMPLATE)
            data["environments"]["sandbox"]["secrets"]["values"][field] = value
            with self.subTest(value=value), self.assertRaisesRegex(StackTemplateError, message):
                stack_template.parse_template(data)

    def test_basic_auth_subtree_keeps_its_own_brace_syntax(self):
        data = _yaml(TEMPLATE)
        data["environments"]["sandbox"]["basic_auth"] = {
            "bypass_routes": [{"path_template": "/api/{id}", "methods": ["GET"]}]}
        stack_template.parse_template(data)
        data["environments"]["sandbox"]["basic_auth"]["username"] = "{slug}"
        with self.assertRaisesRegex(StackTemplateError, "basic_auth.username"):
            stack_template.parse_template(data)

    def test_slug_must_match_template_pattern(self):
        template = stack_template.parse_template(_yaml(TEMPLATE))
        self.assertEqual(stack_template.validate_slug(template, "demo-1"), "demo-1")
        for slug in ("d", "Demo", "-demo", "a" * 40, "de_mo"):
            with self.subTest(slug=slug), self.assertRaises(StackTemplateError) as caught:
                stack_template.validate_slug(template, slug)
            self.assertEqual(caught.exception.code, "stack_slug_invalid")

    def test_render_substitutes_only_allowed_fields(self):
        template = stack_template.parse_template(_yaml(TEMPLATE))
        ref = StackRef(ref="stack/demo", commit=COMMIT, ref_branch="stack/demo")
        rendered = stack_template.render(template, slug="pr-12", ref=ref, ports={"mailpit": 18142},
                                         source_root="/abs/src", template_path="/abs/hub/sandbox.hosting.yml")
        env = rendered["environments"]["sandbox"]
        self.assertEqual(rendered["project"], "xspeed-hub-pr-12")
        self.assertEqual(env["host"]["primary"], "hub-pr-12.example.test")
        self.assertEqual(env["host"]["aliases"][1]["hostname"], "renderer-pr-12.example.test")
        self.assertEqual(env["deploy"]["allowed_branches"], ["stack/demo"])
        self.assertEqual(env["secrets"]["values"]["MAILPIT_PORT"], "18142")
        self.assertEqual(env["secrets"]["generated"]["PG_PASSWORD"], "XSPEED_HUB_SBX_PR_12_PG_PASSWORD")
        self.assertNotIn("stack", rendered)
        self.assertEqual(rendered["source_root"], "/abs/src")
        self.assertEqual(rendered["stack_instance"]["ports"], {"mailpit": 18142})
        self.assertEqual(rendered["stack_instance"]["commit"], COMMIT)

    def test_detached_commit_cannot_fill_ref_branch(self):
        template = stack_template.parse_template(_yaml(TEMPLATE))
        ref = StackRef(ref=COMMIT, commit=COMMIT, ref_branch="")
        with self.assertRaises(StackTemplateError) as caught:
            stack_template.render(template, slug="demo", ref=ref, ports={"mailpit": 18142},
                                  source_root="/abs", template_path="/abs/t.yml")
        self.assertEqual(caught.exception.code, "stack_branch_unavailable")

    def test_source_root_follows_template_location(self):
        data = _yaml(TEMPLATE)
        data["source_root"] = ".."
        template = stack_template.parse_template(data)
        self.assertEqual(str(stack_template.template_source_root(template, "config/sandbox.hosting.yml")), ".")
        with self.assertRaises(StackTemplateError):
            stack_template.template_source_root(template, "sandbox.hosting.yml")


class StackUsesSchemaTests(unittest.TestCase):
    def template(self, uses):
        data = _yaml(TEMPLATE)
        data["stack"]["uses"] = uses
        return stack_template.parse_template(data)

    def test_uses_is_optional_and_direct(self):
        self.assertEqual(stack_template.parse_template(_yaml(TEMPLATE)).uses, ())
        self.assertEqual(self.template(["dev", "shared-2"]).uses, ("dev", "shared-2"))

    def test_invalid_relationships_have_distinct_refusals(self):
        for value, code in (("dev", "stack_uses_invalid"), ([None], "stack_uses_invalid"),
                            (["DEV"], "stack_uses_invalid"), (["../dev"], "stack_uses_invalid"),
                            (["{slug}"], "stack_uses_invalid"),
                            (["dev", "dev"], "stack_uses_duplicate"),
                            (["a", "b", "c", "d", "e"], "stack_uses_limit")):
            with self.subTest(value=value), self.assertRaises(StackTemplateError) as caught:
                self.template(value)
            self.assertEqual(caught.exception.code, code)


class StackFactsSchemaTests(unittest.TestCase):
    def test_template_validates_declarations(self):
        declaration = {"label": "API", "kind": "url", "key": "SERVICE_URL", "env_file": "config/site.env"}
        data = _yaml(TEMPLATE)
        self.assertEqual(stack_template.parse_template(data).facts, ())
        data["stack"]["facts"] = [declaration]
        self.assertEqual(stack_template.parse_template(data).facts[0].key, "SERVICE_URL")
        for key in ("AUTH_SERVICE_URL", "OAUTH_ISSUER_URL"):
            data["stack"]["facts"] = [{**declaration, "key": key}]
            self.assertEqual(stack_template.parse_template(data).facts[0].key, key)
        cases = [
            ([{**declaration, "env_file": "../site.env"}], "stack_facts_invalid"),
            ([{**declaration, "kind": "shell"}], "stack_facts_invalid"),
            ([declaration, declaration], "stack_facts_invalid"),
            ([declaration] * 9, "stack_facts_limit"),
            *[([{**declaration, "key": key}], "stack_fact_secret_key")
              for key in ("db_password", "SERVICE_TOKEN", "CLIENT_SECRET", "API_KEY",
                          "DB_PASS", "ADMIN_PWD", "TLS_PASSPHRASE", "NONCE_SALT", "DB_DSN",
                          "AUTH_COOKIE", "SESSION_ID")],
        ]
        for value, code in cases:
            with self.subTest(value=value), self.assertRaises(StackTemplateError) as raised:
                data["stack"]["facts"] = value
                stack_template.parse_template(data)
            self.assertEqual(raised.exception.code, code)


class BranchPolicyTests(unittest.TestCase):
    def test_globs_exact_names_and_star(self):
        allowed = stack_template.branch_allowed
        self.assertTrue(allowed("feat/x", ["feat/*"]))
        self.assertFalse(allowed("main", ["feat/*"]))
        self.assertTrue(allowed("main", ["main"]))
        self.assertTrue(allowed("anything", ["*"]))
        self.assertTrue(allowed("", ["*"]))
        self.assertFalse(allowed("", ["feat/*", "main"]))
        self.assertFalse(allowed("Feat/x", ["feat/*"]))

    def _validated(self, stack, allowed):
        return {"project_root": "/src", "environment": "sandbox", "stack": stack,
                "deploy": {"allowed_branches": allowed, "require_clean": False}}

    def test_apply_source_uses_stack_ref_branch_on_detached_worktree(self):
        stack = {"commit": COMMIT, "ref_branch": "stack/demo"}
        with patch.object(hosting_cmd.remote, "current_branch") as current, \
                patch.object(hosting_cmd, "_resolve_host_source_commit", return_value=COMMIT):
            branch = hosting_cmd._validate_apply_source(self._validated(stack, ["stack/*"]))
        self.assertEqual(branch, "stack/demo")
        current.assert_not_called()

    def test_apply_source_refuses_detached_head_at_another_commit(self):
        stack = {"commit": COMMIT, "ref_branch": "stack/demo"}
        with patch.object(hosting_cmd.remote, "current_branch", return_value=None), \
                patch.object(hosting_cmd, "_resolve_host_source_commit", return_value="b" * 40):
            with self.assertRaises(hosting.HostingRefusal) as caught:
                hosting_cmd._validate_apply_source(self._validated(stack, ["*"]))
        self.assertEqual(caught.exception.code, "stack_source_mismatch")

    def test_detached_stack_commit_needs_star(self):
        stack = {"commit": COMMIT, "ref_branch": ""}
        with patch.object(hosting_cmd.remote, "current_branch", return_value=None), \
                patch.object(hosting_cmd, "_resolve_host_source_commit", return_value=COMMIT):
            self.assertEqual(hosting_cmd._validate_apply_source(self._validated(stack, ["*"])), "")
            with self.assertRaisesRegex(hosting.HostingError, "detached commit"):
                hosting_cmd._validate_apply_source(self._validated(stack, ["feat/*"]))

    def test_plain_manifest_branch_glob(self):
        with patch.object(hosting_cmd.remote, "current_branch", return_value="feat/one"):
            self.assertEqual(hosting_cmd._validate_apply_source(self._validated(None, ["feat/*"])),
                             "feat/one")


class DeliveredCommitTests(unittest.TestCase):
    def test_a_succeeded_last_apply_is_delivered(self):
        record = {"commit": "a" * 40, "last_apply": {"commit": "b" * 40}}
        for status, expected in (("succeeded", "b" * 40), ("failed", "a" * 40), ("running", "a" * 40),
                                 ("submitted", "a" * 40), (None, "a" * 40)):
            with self.subTest(status=status):
                self.assertEqual(stack_registry.delivered_commit(record, status), expected)
        self.assertIsNone(stack_registry.delivered_commit({"last_apply": {"commit": "b" * 40}}, "failed"))
        # A record written before last_apply.commit existed keeps its commit.
        self.assertEqual(stack_registry.delivered_commit({"commit": "c" * 40, "last_apply": {}}, "succeeded"),
                         "c" * 40)


class RecordDeliveryTests(unittest.TestCase):
    def test_only_the_awaited_apply_moves_the_commit(self):
        path = Path(tempfile.mkdtemp()) / "registry.json"
        self.addCleanup(shutil.rmtree, path.parent, True)
        old = {"label": "API", "kind": "url", "value": "https://old.example.test"}
        new = {**old, "value": "https://new.example.test"}
        with stack_registry.locked(path) as registry:
            registry.put({"remote": "r", "slug": "demo", "commit": "a" * 40, "facts": [old],
                          "last_apply": {"request_id": "req-2", "commit": "b" * 40, "facts": [new]}})

        def deliver(**values):
            return stack_registry.record_delivery("r", "demo", path=path, now=7, **values)

        for values in ({"request_id": "req-1", "commit": "b" * 40},   # an older apply
                       {"request_id": "req-2", "commit": "c" * 40},   # another commit
                       {"request_id": None, "commit": "b" * 40}):     # no durable request
            with self.subTest(values=values):
                self.assertFalse(deliver(**values))
                record = stack_registry.read(path)["stacks"]["r/demo"]
                self.assertEqual(record["commit"], "a" * 40)
                self.assertEqual(record["facts"], [old])
        self.assertFalse(stack_registry.record_delivery("r", "other", request_id="req-2",
                                                        commit="b" * 40, path=path))
        self.assertTrue(deliver(request_id="req-2", commit="b" * 40))
        record = stack_registry.read(path)["stacks"]["r/demo"]
        self.assertEqual((record["commit"], record["updated_at"]), ("b" * 40, 7))
        self.assertEqual(record["facts"], [new])
        self.assertFalse(deliver(request_id="req-2", commit="b" * 40))


class PortAllocationTests(unittest.TestCase):
    def allocate(self, **overrides):
        options = dict(remote_name="r", slug="demo", names=("mailpit",), existing={}, pins={},
                       other_stacks={}, reserved=set(), bound={},
                       own_compose_project="sandbox-host-xspeed-hub-demo-sandbox")
        options.update(overrides)
        return stack_registry.allocate_ports(**options)

    def test_allocates_deterministically_in_range(self):
        first = self.allocate()["mailpit"]
        self.assertIn(first, stack_registry.STACK_PORT_RANGE)
        self.assertEqual(self.allocate()["mailpit"], first)

    def test_skips_other_stacks_reserved_and_foreign_bound_ports(self):
        first = self.allocate()["mailpit"]
        taken = {first: "other"}
        second = self.allocate(other_stacks=taken)["mailpit"]
        self.assertNotEqual(second, first)
        self.assertNotEqual(self.allocate(reserved={first})["mailpit"], first)
        self.assertNotEqual(self.allocate(bound={first: set()})["mailpit"], first)

    def test_own_binding_and_recorded_port_are_kept(self):
        own = {18150: {"sandbox-host-xspeed-hub-demo-sandbox"}}
        self.assertEqual(self.allocate(existing={"mailpit": 18150}, bound=own)["mailpit"], 18150)

    def test_stale_tailnet_route_reserves_unbound_port_for_new_assignments(self):
        port = self.allocate()["mailpit"]
        routes = frozenset({port})
        self.assertNotEqual(self.allocate(tailnet_ports=routes)["mailpit"], port)
        with self.assertRaisesRegex(stack_registry.StackRegistryError, "managed Tailnet route"):
            self.allocate(tailnet_ports=routes, pins={"mailpit": port})
        self.assertEqual(self.allocate(tailnet_ports=routes, existing={"mailpit": port})["mailpit"], port)

    def test_pins(self):
        self.assertEqual(self.allocate(pins={"mailpit": 8025})["mailpit"], 8025)
        for overrides in ({"other_stacks": {8025: "pr-1"}},
                          {"bound": {8025: {"another-project"}}},
                          {"bound": {8025: set()}}):
            with self.subTest(overrides=overrides), self.assertRaises(stack_registry.StackRegistryError) as caught:
                self.allocate(pins={"mailpit": 8025}, **overrides)
            self.assertEqual(caught.exception.code, "stack_port_unavailable")

    def test_recorded_port_taken_by_foreign_process_is_refused(self):
        with self.assertRaises(stack_registry.StackRegistryError):
            self.allocate(existing={"mailpit": 18150}, bound={18150: set()})

    def test_exhausted_range(self):
        everything = {port: "x" for port in stack_registry.STACK_PORT_RANGE}
        with self.assertRaisesRegex(stack_registry.StackRegistryError, "no free stack port"):
            self.allocate(other_stacks=everything)

    def test_parse_pins(self):
        self.assertEqual(stack_registry.parse_pins(["mailpit=8025"], ("mailpit",)), {"mailpit": 8025})
        for values in (["mailpit"], ["smtp=1025"], ["mailpit=80"], ["mailpit=1", "mailpit=2"]):
            with self.subTest(values=values), self.assertRaises(stack_registry.StackRegistryError):
                stack_registry.parse_pins(values, ("mailpit",))

    def test_web_loopback_allocation_skips_stack_range(self):
        key = next(f"r/p{index}/e" for index in range(10_000)
                   if 100 <= int(hashlib.sha256(f"r/p{index}/e".encode()).hexdigest()[:8], 16) % 1000 < 200)
        port = hosting.allocate_loopback_port({"version": 1, "hosts": {}}, key)
        self.assertNotIn(port, range(hosting.STACK_PORT_START, hosting.STACK_PORT_END))
        recorded = {"version": 1, "hosts": {key: {"loopback_port": 18150}}}
        self.assertEqual(hosting.allocate_loopback_port(recorded, key), 18150)

    def test_parse_port_probe(self):
        output = ("--listen--\n127.0.0.1:18150\n[::]:22\n*:443\n--docker--\n"
                  "sandbox-host-a-b|127.0.0.1:18150->8025/tcp\n|0.0.0.0:9000->9000/tcp\n")
        bound = host_stack.parse_port_probe(output)
        self.assertEqual(bound[18150], {"sandbox-host-a-b"})
        self.assertEqual(bound[22], set())
        self.assertEqual(bound[9000], {"a non-Compose container"})


class HostnameOwnershipTests(unittest.TestCase):
    STATE = {"version": 1, "hosts": {
        "r/alpha/production": {"hostnames": ["hub-a.example.test"]},
        "r/beta/production": {"records": [{"applied": {"name": "beta.example.test"}}],
                              "dns_coverage": {"hostname": "cov.example.test"}},
        "other/gamma/production": {"hostnames": ["hub-g.example.test"]},
    }}

    def test_other_project_on_same_remote_is_refused(self):
        for hostname, owner in (("hub-a.example.test", "alpha"), ("beta.example.test", "beta"),
                                ("COV.example.test.", "beta")):
            with self.subTest(hostname=hostname), self.assertRaises(hostname_ownership.HostnameOwnedError) as caught:
                hostname_ownership.assert_available(self.STATE, "r", "new", [hostname])
            self.assertEqual(caught.exception.code, "hostname_owned_by_other_project")
            self.assertIn(owner, str(caught.exception))

    def test_same_project_and_other_remote_pass(self):
        hostname_ownership.assert_available(self.STATE, "r", "alpha", ["hub-a.example.test"])
        hostname_ownership.assert_available(self.STATE, "r", "new", ["hub-g.example.test"])

    def test_stack_records_count_as_holdings(self):
        stacks = [{"remote": "r", "project": "xspeed-hub-pr-1", "hostnames": ["hub-pr-1.example.test"]}]
        with self.assertRaises(hostname_ownership.HostnameOwnedError):
            hostname_ownership.assert_available({"hosts": {}}, "r", "new", ["hub-pr-1.example.test"], stacks)


class RenderedManifestTests(unittest.TestCase):
    def setUp(self):
        self.runtime = _Runtime(self)
        self.hub = self.runtime.checkout()
        self.template = stack_template.parse_template(_yaml(TEMPLATE))
        self.ref = StackRef(ref="stack/demo", commit=_git(self.hub, "rev-parse", "HEAD"), ref_branch="stack/demo")

    def _render(self, source_root: Path) -> dict:
        return stack_template.render(self.template, slug="demo", ref=self.ref, ports={"mailpit": 18142},
                                     source_root=source_root, template_path=self.hub / "sandbox.hosting.yml")

    def _worktree(self) -> Path:
        path = self.runtime.runtime / "stacks" / "demo" / "source" / "wt"
        path.parent.mkdir(parents=True)
        _git(self.hub, "worktree", "add", "--detach", "--quiet", str(path), self.ref.commit)
        return path

    def _write(self, rendered: dict, path: Path) -> Path:
        import yaml
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(rendered, sort_keys=False))
        return path

    def test_rendered_manifest_is_valid_only_at_its_runtime_path(self):
        worktree = self._worktree()
        rendered = self._render(worktree)
        target = self._write(rendered, self.runtime.runtime / "stacks" / "demo" / "sandbox.hosting.yml")
        validated = hosting.validate_manifest(target)
        self.assertEqual(validated["project"], "xspeed-hub-demo")
        self.assertEqual(validated["source_root"], str(worktree.resolve()))
        self.assertEqual(validated["stack"]["ref_branch"], "stack/demo")
        self.assertEqual(validated["secrets"]["values"]["MAILPIT_PORT"], "18142")
        copy = self._write(rendered, self.runtime.base / "copy" / "sandbox.hosting.yml")
        with self.assertRaisesRegex(hosting.HostingRefusal, "runtime path"):
            hosting.validate_manifest(copy)

    def test_rendered_source_root_must_be_a_stack_worktree_checkout(self):
        loose = self.runtime.runtime / "stacks" / "demo" / "source" / "loose"
        loose.mkdir(parents=True)
        (loose / "compose.yml").write_text(COMPOSE)
        target = self._write(self._render(loose), self.runtime.runtime / "stacks" / "demo" / "sandbox.hosting.yml")
        with self.assertRaisesRegex(hosting.HostingError, "Git checkout"):
            hosting.validate_manifest(target)
        # Any other checkout, even a clean one, is not the stack's source.
        self._write(self._render(self.hub), target)
        with self.assertRaisesRegex(hosting.HostingError, "worktree"):
            hosting.validate_manifest(target)

    def test_env_file_reaches_compose_ports(self):
        target = self._write(self._render(self._worktree()), self.runtime.runtime / "stacks" / "demo" / "sandbox.hosting.yml")
        validated = hosting.validate_manifest(target)
        env_text = hosting.render_env_file(
            validated, {"XSPEED_HUB_SBX_DEMO_PG_PASSWORD": "synthetic-value"})
        self.assertIn("MAILPIT_PORT=18142\n", env_text)
        env_path = self.runtime.base / "environment.env"
        env_path.write_text(env_text)
        docker = shutil.which("docker")
        if not docker:
            self.skipTest("docker is not installed; env-file content asserted above")
        result = run_test_process(
            (docker, "compose", "-p", "stackcheck", "--env-file", str(env_path),
             "-f", str(self.hub / "compose.yml"), "config", "--format", "json"),
            env={"HOME": str(self.runtime.base), "PATH": os.path.dirname(docker)},
            capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            self.skipTest("docker compose config is unavailable here")
        import json
        ports = json.loads(result.stdout)["services"]["mailpit"]["ports"]
        self.assertEqual(str(ports[0]["published"]), "18142")
        self.assertEqual(ports[0]["host_ip"], "127.0.0.1")


def _gated_template(*, gated: bool = True) -> str:
    """TEMPLATE plus a declared pushed-revision key, with or without the share gate."""
    import datetime
    import yaml
    document = _yaml(TEMPLATE)
    env = document["environments"]["sandbox"]
    env["deploy"]["derived_environment"] = {"APP_SOURCE_REVISION": "pushed_commit_sha"}
    if gated:
        env["host"]["aliases"].append({"hostname": "share-{slug}.example.test", "mode": "serve"})
        env["share"] = {"hostname": "share-{slug}.example.test", "private": False,
                        "image": "python:3.13-alpine@sha256:" + "b" * 64,
                        "enabled_until": (datetime.date.today()
                                          + datetime.timedelta(days=5)).isoformat(),
                        "session_ttl_seconds": 3600,
                        "allowed_host_suffixes": ["example.test"]}
    return yaml.safe_dump(document, sort_keys=False)


def _revision_compose(*, web_revision: bool = True) -> str:
    """The application forwards the declared key on each of its own services."""
    web = "    environment:\n      APP_SOURCE_REVISION: ${APP_SOURCE_REVISION:?}\n" if web_revision else ""
    return ("services:\n  web:\n    image: nginx:alpine\n" + web +
            "  mailpit:\n    image: axllent/mailpit\n"
            "    environment:\n      APP_SOURCE_REVISION: ${APP_SOURCE_REVISION:?}\n")


class GatedStackSourceRevisionTests(unittest.TestCase):
    """The managed gate must pass the same pushed-revision proof as every service."""

    def setUp(self):
        self.runtime = _Runtime(self)

    def _validated(self, *, gated: bool = True, web_revision: bool = True,
                   template: str | None = None) -> dict:
        import yaml
        template = template or _gated_template(gated=gated)
        hub = self.runtime.checkout(template, compose=_revision_compose(web_revision=web_revision))
        ref = StackRef(ref="stack/demo", commit=_git(hub, "rev-parse", "HEAD"), ref_branch="stack/demo")
        worktree = self.runtime.runtime / "stacks" / "demo" / "source" / "wt"
        worktree.parent.mkdir(parents=True)
        _git(hub, "worktree", "add", "--detach", "--quiet", str(worktree), ref.commit)
        rendered = stack_template.render(stack_template.parse_template(_yaml(template)), slug="demo",
                                         ref=ref, ports={"mailpit": 18142}, source_root=worktree,
                                         template_path=hub / "sandbox.hosting.yml")
        target = self.runtime.runtime / "stacks" / "demo" / "sandbox.hosting.yml"
        target.write_text(yaml.safe_dump(rendered, sort_keys=False))
        self.worktree = worktree
        return hosting.validate_manifest(target)

    def _observe(self, validated: dict, revision: str) -> dict:
        """What the observer reads: each running container's environment after Compose."""
        import re
        import yaml
        environment = hosting.resolve_environment(
            validated, {"XSPEED_HUB_SBX_DEMO_PG_PASSWORD": "synthetic-value"}, revision)
        services = {}
        for document in (yaml.safe_load((self.worktree / "compose.yml").read_text()),
                         yaml.safe_load(hosting.compose_override(validated, 18000))):
            for name, config in (document.get("services") or {}).items():
                services.setdefault(name, {}).update((config or {}).get("environment") or {})
        variable = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?[-?][^}]*)?\}")
        names = [validated["compose"]["service"], *validated["compose"]["background_services"]]
        checks = []
        for name in names:
            for key in sorted(k for k, p in validated["deploy"]["derived_environment"].items()
                              if p == "pushed_commit_sha"):
                raw = services.get(name, {}).get(key)
                value = variable.sub(lambda m: environment.get(m.group(1), ""), raw) if raw else None
                checks.append({"service": name, "key": key,
                               "observed": value if value and re.fullmatch(r"[0-9a-f]{40}", value) else None})
        return {"complete": True, "configured_services": names,
                "rows": [{"Service": name, "State": "running", "Health": "healthy"} for name in names],
                "revision_checks": checks, "phases": []}

    def _classify(self, validated: dict, revision: str = COMMIT) -> dict:
        classified = hosting_cmd._classify_host_observation(
            validated, self._observe(validated, revision), revision)
        classified["exact_ready"] = hosting_cmd._host_observation_is_exact_ready(
            validated, classified, revision)
        return classified

    def test_gated_stack_gate_carries_the_revision_and_classifies_ready(self):
        import yaml
        validated = self._validated()
        self.assertIn("sandbox-login", validated["compose"]["background_services"])
        gate = yaml.safe_load(hosting.compose_override(validated, 18000))["services"]["sandbox-login"]
        self.assertEqual(gate["environment"]["APP_SOURCE_REVISION"], "${APP_SOURCE_REVISION}")
        classified = self._classify(validated)
        self.assertEqual(classified["source_revision"]["state"], "ready")
        self.assertIn({"service": "sandbox-login", "key": "APP_SOURCE_REVISION",
                       "provider": "pushed_commit_sha", "expected": COMMIT, "state": "match"},
                      classified["source_revision"]["checks"])
        self.assertTrue(classified["exact_ready"])

    def test_gate_is_not_ready_on_a_stale_revision(self):
        validated = self._validated()
        observation = self._observe(validated, "c" * 40)
        classified = hosting_cmd._classify_host_observation(validated, observation, COMMIT)
        self.assertEqual(classified["source_revision"]["state"], "degraded")
        self.assertFalse(hosting_cmd._host_observation_is_exact_ready(validated, classified, COMMIT))

    def test_only_the_gate_stale_still_blocks_ready(self):
        # Every application service is current; only the gate holds an old
        # commit (an earlier container still running). That alone fails.
        validated = self._validated()
        observation = self._observe(validated, COMMIT)
        gate_checks = [c for c in observation["revision_checks"] if c["service"] == "sandbox-login"]
        self.assertTrue(gate_checks)
        for check in gate_checks:
            check["observed"] = "c" * 40
        classified = hosting_cmd._classify_host_observation(validated, observation, COMMIT)
        states = {(item["service"], item["state"]) for item in classified["source_revision"]["checks"]}
        self.assertIn(("web", "match"), states)
        self.assertNotIn(("sandbox-login", "match"), states)
        self.assertEqual(classified["source_revision"]["state"], "degraded")
        self.assertFalse(hosting_cmd._host_observation_is_exact_ready(validated, classified, COMMIT))

    def test_user_service_missing_the_revision_still_fails_readiness(self):
        classified = self._classify(self._validated(web_revision=False))
        states = {(item["service"], item["state"]) for item in classified["source_revision"]["checks"]}
        self.assertIn(("web", "missing"), states)
        self.assertIn(("sandbox-login", "match"), states)
        self.assertEqual(classified["source_revision"]["state"], "degraded")
        self.assertFalse(classified["exact_ready"])

    def test_non_gated_stack_render_is_unchanged(self):
        validated = self._validated(gated=False)
        self.assertEqual(validated["compose"]["background_services"], ["mailpit"])
        self.assertEqual(hosting.compose_override(validated, 18000),
                         'services:\n  web:\n    ports:\n      - "127.0.0.1:18000:80"\n')
        classified = self._classify(validated)
        self.assertEqual({item["service"] for item in classified["source_revision"]["checks"]},
                         {"web", "mailpit"})
        self.assertTrue(classified["exact_ready"])

    def test_revision_key_cannot_replace_the_gate_settings(self):
        import yaml
        document = _yaml(_gated_template())
        document["environments"]["sandbox"]["deploy"]["derived_environment"] = {
            "SANDBOX_LOGIN_CONFIG": "pushed_commit_sha"}
        with self.assertRaisesRegex(hosting.HostingError, "reserved for sandbox-login"):
            self._validated(template=yaml.safe_dump(document, sort_keys=False))

    def test_rendered_gate_interpolates_the_revision_from_the_env_file(self):
        validated = self._validated()
        env_path = self.runtime.base / "environment.env"
        env_path.write_text(hosting.render_env_file(
            validated, {"XSPEED_HUB_SBX_DEMO_PG_PASSWORD": "synthetic-value"}, COMMIT))
        override = self.runtime.base / "compose.override.yml"
        override.write_text(hosting.compose_override(validated, 18000))
        docker = shutil.which("docker")
        if not docker:
            self.skipTest("docker is not installed; rendered environment asserted elsewhere")
        result = run_test_process(
            (docker, "compose", "-p", "stackcheck", "--env-file", str(env_path),
             "-f", str(self.worktree / "compose.yml"), "-f", str(override),
             "config", "--format", "json"),
            env={"HOME": str(self.runtime.base), "PATH": os.path.dirname(docker)},
            capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            self.skipTest("docker compose config is unavailable here")
        services = json.loads(result.stdout)["services"]
        for name in ("web", "mailpit", "sandbox-login"):
            self.assertEqual(services[name]["environment"]["APP_SOURCE_REVISION"], COMMIT)


class StackCommandTests(unittest.TestCase):
    def setUp(self):
        self.runtime = _Runtime(self)
        self.hub = self.runtime.checkout()
        self.head = _git(self.hub, "rev-parse", "HEAD")
        self.entry = {"name": "r", "front_door": "nginx"}
        for target, value in ((host_stack.remote, "get_remote"),):
            patcher = patch.object(target, value, return_value=self.entry)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.probe = patch.object(host_stack, "probe_ports", return_value={})
        self.probe.start()
        self.addCleanup(self.probe.stop)
        self.tailnet_probe = patch.object(host_stack, "probe_tailnet_ports", return_value=frozenset())
        self.tailnet_ports = self.tailnet_probe.start()
        self.addCleanup(self.tailnet_probe.stop)
        state = patch.object(host_stack.hosting, "load_host_state",
                             return_value={"version": 1, "hosts": {}})
        state.start()
        self.addCleanup(state.stop)
        secrets_status = patch.object(hosting_cmd, "_secret_status",
                                      return_value=({"XSPEED_HUB_SBX_DEMO_PG_PASSWORD": "x"}, []))
        secrets_status.start()
        self.addCleanup(secrets_status.stop)
        # Spec 077: the remote lifetime store runs in-process against a temp home.
        self.remote_home = self.runtime.base / "remote-home"
        self.owner = dict(OWNER_A)
        store = patch.object(host_stack, "_store",
                             side_effect=lambda entry, caller: lifetime_client.StoreClient(
                                 self._store_runner, caller))
        store.start()
        self.addCleanup(store.stop)
        owner = patch.object(host_stack, "_caller", side_effect=lambda checkout, args: dict(self.owner))
        owner.start()
        self.addCleanup(owner.stop)

    def _store_runner(self, command, payload):
        response = hoststore.handle(json.loads(payload), str(self.remote_home), free_paths=())
        return SimpleNamespace(returncode=0, stdout=json.dumps(response) + "\n", stderr="")

    def remote_records(self):
        records, _invalid = hoststore.Store(self.remote_home).load()
        return records

    def second_controller(self):
        """A fresh controller runtime against the same remote."""
        runtime = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, runtime, True)
        patcher = patch("sandbox.core._paths.RUNTIME_DIR", runtime)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.owner = dict(OWNER_B)
        return runtime

    def args(self, action, **values):
        base = dict(stack_action=action, template=str(self.hub / "sandbox.hosting.yml"), name="demo",
                    ref="stack/demo", port=None, remote="r", plan=False, confirm=False, json=True,
                    environment=None, request_id=None, generate_secrets=False, lock_wait=600,
                    lifetime=None, ttl=None, owner=None, copy=None, force_owner=False)
        base.update(values)
        return SimpleNamespace(**base)

    def commit_fact(self, env: str) -> str:
        import yaml

        data = _yaml(TEMPLATE)
        data["stack"]["facts"] = [{"label": "API", "kind": "url", "key": "SERVICE_URL", "env_file": "site.env"}]
        (self.hub / "sandbox.hosting.yml").write_text(yaml.safe_dump(data))
        (self.hub / "site.env").write_text(env)
        _git(self.hub, "add", "sandbox.hosting.yml", "site.env")
        _git(self.hub, "commit", "-m", "declare public service URL")
        _git(self.hub, "branch", "-f", "stack/demo")
        return _git(self.hub, "rev-parse", "HEAD")

    def test_tailnet_route_is_rechecked_before_confirming_a_stack(self):
        plan = host_stack._up(self.args("up", plan=True))
        port = plan["ports"]["mailpit"]
        self.tailnet_ports.return_value = frozenset({port})
        with patch.object(host_stack, "_submit", return_value="job-mail") as submit:
            with self.assertRaisesRegex(stack_registry.StackRegistryError, "managed Tailnet route"):
                host_stack._up(self.args("up", confirm=True, port=[f"mailpit={port}"]))
            self.assertEqual(self.remote_records(), {})
            submit.assert_not_called()
            result = host_stack._up(self.args("up", confirm=True))
        self.assertNotEqual(result["ports"]["mailpit"], port)

    def test_infisical_items_over_direct_ssh_need_the_owner_scope_and_a_named_environment(self):
        import yaml

        from sandbox.hosting.secret_resolution import HostingSecretRefusal

        def write(**secrets):
            data = _yaml(TEMPLATE)
            environment = next(iter(data["environments"].values()))
            environment["secrets"] = {**environment.get("secrets", {}), **secrets, "required": {
                "APP_PASSWORD": {"source": "SOURCE", "provider_profile": "database"}}}
            (self.hub / "sandbox.hosting.yml").write_text(yaml.safe_dump(data))
            _git(self.hub, "commit", "--quiet", "-am", "bind an item")
            _git(self.hub, "branch", "-f", "stack/demo")
            return next(iter(data["environments"]))

        ready = SimpleNamespace(returncode=0, stdout="ready\n", stderr="")
        with patch.object(host_stack, "_submit", return_value="job-1") as submit, \
                patch("sandbox.core._remote.ssh_run", return_value=ready) as probe:
            write()
            with self.assertRaises(HostingSecretRefusal) as refused:
                host_stack._up(self.args("up", confirm=True))
            self.assertEqual(refused.exception.code, "hosting_secret_profile_denied")
            probe.assert_not_called()
            name = write(provider_scope="owner")
            for mode in ({"confirm": True}, {"plan": True}):
                with self.subTest(**mode), self.assertRaises(stack_template.StackTemplateError) as unnamed:
                    host_stack._up(self.args("up", **mode))
                self.assertIn("--environment is required", str(unnamed.exception))
            probe.return_value = SimpleNamespace(returncode=125, stdout="", stderr="")
            with self.assertRaises(HostingSecretRefusal) as older:
                host_stack._up(self.args("up", confirm=True, environment=name))
            self.assertEqual(older.exception.code, "hosting_secret_output_unavailable")
            self.assertEqual(self.remote_records(), {})
            submit.assert_not_called()
            probe.return_value = ready
            host_stack._up(self.args("up", confirm=True, environment=name))
            submit.assert_called_once()

    def test_only_the_stack_command_itself_may_start_again_for_the_key_store(self):
        import yaml

        from sandbox.hosting import secret_resolution

        data = _yaml(TEMPLATE)
        name, environment = next(iter(data["environments"].items()))
        plain = {**environment.get("secrets", {}), "required": {"APP_PASSWORD": "SOURCE"}}
        bound = {"provider_scope": "owner", **plain, "required": {
            "APP_PASSWORD": {"source": "SOURCE", "provider_profile": "database"}}}
        for secrets, restarts in ((bound, True), (plain, False)):
            environment["secrets"] = secrets
            (self.hub / "sandbox.hosting.yml").write_text(yaml.safe_dump(data))
            _git(self.hub, "commit", "--quiet", "--allow-empty", "-am", "change the item")
            _git(self.hub, "branch", "-f", "stack/demo")
            for mode in ({"plan": True}, {"confirm": True}):
                with self.subTest(restarts=restarts, **mode), \
                        patch("sandbox.core._config.can_restart_in_cli_venv", return_value=True), \
                        patch.dict("sys.modules", {"secretstorage": None, "keyring.backends.macOS": None}), \
                        patch.object(host_stack, "_submit", return_value="job-1") as submit, \
                        patch.object(host_stack, "_store", side_effect=AssertionError("remote call")) as store, \
                        patch.object(host_stack, "_refuse", side_effect=AssertionError) as refused:
                    # A follow calls ``_up``; it has recorded its attempt by then.
                    with self.assertRaisesRegex(AssertionError, "remote call"):
                        host_stack._up(self.args("up", environment=name, **mode))
                    store.assert_called_once()
                    store.reset_mock()
                    ended = secret_resolution.KeyStorePythonRequired if restarts else AssertionError
                    with self.assertRaises(ended):
                        host_stack.cmd_host_stack(self.args("up", environment=name, **mode))
                    self.assertEqual(store.called, not restarts)
                    refused.assert_not_called()
                    submit.assert_not_called()
        self.assertEqual(self.remote_records(), {})
        self.assertEqual(stack_registry.read()["stacks"], {})

    def test_a_stack_up_that_is_refused_anyway_does_not_start_again(self):
        import yaml

        from sandbox.hosting import secret_resolution

        data = _yaml(TEMPLATE)
        name, environment = next(iter(data["environments"].items()))
        items = {"APP_PASSWORD": {"source": "SOURCE", "provider_profile": "database"}}
        environment["secrets"] = {**environment.get("secrets", {}), "required": items}

        def with_secrets(value):
            return {name: {**environment, "secrets": value}}

        cases = (
            ("starts again", {name: environment}, None, True),
            ("no name for the owner's items",
             with_secrets({**environment["secrets"], "provider_scope": "owner"}), None, False),
            ("several environments", {name: environment, "another": environment}, None, False),
            ("unknown environment", {name: environment}, "absent", False),
            ("no mapping of environments", [name], None, False),
            ("no environment", {}, None, False),
            ("name is a number", {1: environment}, None, False),
            ("secrets is a list", with_secrets(["text"]), None, False),
            ("required is a list", with_secrets({"required": ["text"]}), None, False),
        )
        for case, environments, requested, restarts in cases:
            data["environments"] = environments
            (self.hub / "sandbox.hosting.yml").write_text(yaml.safe_dump(data))
            _git(self.hub, "commit", "--quiet", "-am", case)
            _git(self.hub, "branch", "-f", "stack/demo")
            with self.subTest(case), \
                    patch("sandbox.core._config.can_restart_in_cli_venv", return_value=True), \
                    patch.dict("sys.modules", {"secretstorage": None, "keyring.backends.macOS": None}), \
                    patch.object(host_stack, "_submit") as submit, \
                    patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
                ended = secret_resolution.KeyStorePythonRequired if restarts else SystemExit
                with self.assertRaises(ended):
                    host_stack.cmd_host_stack(self.args("up", environment=requested, plan=True))
                submit.assert_not_called()
        with patch.object(secret_resolution, "require_key_store_python") as asked:
            host_stack._require_key_store_python(
                self.args("up", may_restart=True),
                SimpleNamespace(raw={"environments": {name: "text"}}, environment_names=lambda: (name,)))
        asked.assert_not_called()

    def test_the_host_command_starts_a_stack_up_again_in_the_cli_venv(self):
        from sandbox.hosting.secret_resolution import KeyStorePythonRequired

        args = self.args("up", image_action="up", confirm=True)
        args.action = "stack"
        with patch.object(host_stack, "_up", side_effect=KeyStorePythonRequired) as up, \
                patch("sandbox.core._config.restart_in_cli_venv", side_effect=SystemExit(0)) as restart, \
                self.assertRaises(SystemExit):
            hosting_cmd.cmd_host({}, args)
        self.assertTrue(up.call_args.args[0].may_restart)
        restart.assert_called_once_with()

    def test_tailnet_probe_timeout_refuses_before_record_or_submission(self):
        self.tailnet_probe.stop()
        with patch("sandbox.hosting.tailnet_names.remote_program.call",
                   side_effect=subprocess.TimeoutExpired("ssh", 20)), \
                patch.object(host_stack, "_submit") as submit:
            with self.assertRaises(host_stack.StackCommandError) as raised:
                host_stack._up(self.args("up", confirm=True))
            self.assertEqual(raised.exception.code, host_stack.PROBE_UNAVAILABLE)
            self.assertEqual(self.remote_records(), {})
            self.assertEqual(stack_registry.read()["stacks"], {})
            submit.assert_not_called()

    def test_reapply_with_the_same_port_does_not_probe_tailnet_routes(self):
        with patch.object(host_stack, "_submit", return_value="job-mail"), \
                patch.object(host_stack, "job_view", return_value={"lifecycle": "succeeded"}):
            result = host_stack._up(self.args("up", confirm=True))
            port = result["ports"]["mailpit"]
            self.tailnet_ports.reset_mock()
            plan = host_stack._up(self.args("up", plan=True, port=[f"mailpit={port}"]))
            self.assertEqual(plan["ports"]["mailpit"], port)
            self.tailnet_ports.assert_not_called()
            plan = host_stack._up(self.args("up", plan=True, port=[f"mailpit={port + 1}"]))
            self.assertEqual(plan["ports"]["mailpit"], port + 1)
            self.tailnet_ports.assert_called_once_with(self.entry)

    def test_only_the_committed_declared_fact_reaches_the_record(self):
        expected = [{"label": "API", "kind": "url", "value": "https://service.example.test"}]
        commit = self.commit_fact(
            "SERVICE_URL = 'https://service.example.test' # public endpoint\n"
            "UNRELATED_PASSWORD='private\nSERVICE_URL=https://hidden.example.test\n'\n"
        )
        (self.hub / "site.env").write_text("SERVICE_URL=https://uncommitted.example.test\n")
        with patch.object(host_stack, "_submit", return_value="job-facts"):
            result = host_stack._up(self.args("up", confirm=True, request_id="req-facts"))
        record = stack_registry.read()["stacks"]["r/demo"]
        self.assertEqual(result["facts"], expected)
        self.assertEqual(record["last_apply"]["facts"], expected)
        self.assertNotIn("facts", record)
        for excluded in ("UNRELATED_PASSWORD", "SERVICE_URL", "site.env", "hidden.example", "uncommitted.example"):
            self.assertNotIn(excluded, json.dumps(record))
        self.assertTrue(stack_registry.record_delivery("r", "demo", request_id="req-facts", commit=commit))
        self.assertEqual(stack_registry.read()["stacks"]["r/demo"]["facts"], expected)

    def test_invalid_fact_refuses_before_apply_submission(self):
        for value in ("http://service.example.test", "https://user:private@service.example.test",
                      "https://service.example.test/$PATH", "https://a/" + "a" * 512):
            self.commit_fact(f"SERVICE_URL={value}\n")
            with self.subTest(value=value), patch.object(host_stack, "_submit") as submit:
                with self.assertRaises(StackTemplateError) as raised:
                    host_stack._up(self.args("up", confirm=True))
                self.assertEqual(raised.exception.code, "stack_fact_value_invalid")
                self.assertNotIn(value, str(raised.exception))
                self.assertEqual(stack_registry.read()["stacks"], {})
                submit.assert_not_called()

    def test_refused_apply_and_retry_keep_the_last_delivered_fact(self):
        old = {"label": "API", "kind": "url", "value": "https://old.example.test"}
        new = {**old, "value": "https://new.example.test"}
        commit = self.commit_fact(f"SERVICE_URL={old['value']}\n")
        with patch.object(host_stack, "_submit", return_value="job-old"):
            host_stack._up(self.args("up", confirm=True, request_id="req-old"))
        self.assertTrue(stack_registry.record_delivery("r", "demo", request_id="req-old", commit=commit))
        self.commit_fact(f"SERVICE_URL={new['value']}\n")
        refusal = host_stack.StackCommandError(host_stack.SUBMISSION_FAILED, "test refusal")
        with patch.object(host_stack, "job_view", return_value={"lifecycle": "succeeded"}), \
                patch.object(host_stack, "_submit", side_effect=refusal), self.assertRaises(host_stack.StackCommandError):
            host_stack._up(self.args("up", confirm=True))
        refused = stack_registry.read()["stacks"]["r/demo"]
        self.assertEqual(refused["facts"], [old])
        self.assertEqual(refused["last_apply"]["facts"], [new])
        self.assertEqual(refused["last_apply"]["status"], "refused")
        with patch.object(host_stack, "_submit", return_value="job-retry"):
            host_stack._up(self.args("up", confirm=True))
        retried = stack_registry.read()["stacks"]["r/demo"]
        self.assertEqual(retried["facts"], [old])
        self.assertEqual(retried["last_apply"]["facts"], [new])

    def test_wordpress_stack_up_names_the_site_and_the_login_command_never_a_link(self):
        """Feedback 3234ad2b: the operator learns how to get the autologin link."""
        data = _yaml(TEMPLATE)
        data["environments"]["sandbox"]["autologin"] = {
            "user": "xsadmin", "service": "web", "ttl_seconds": 900,
            "container_path": "/var/www/html/wp-content/mu-plugins/99-sandbox-host-autologin.php"}
        with patch.object(host_stack, "load_template", return_value=stack_template.parse_template(data)), \
                patch.object(host_stack, "_submit", return_value="job-wp"):
            result = host_stack._up(self.args("up", confirm=True))
        text = host_stack._render_text(result)
        self.assertEqual(result["site_url"], "https://hub-demo.example.test/")
        self.assertEqual(result["login_url_command"], "sb host login-url --remote r --name demo --confirm")
        self.assertIn("  site: https://hub-demo.example.test/", text)
        self.assertIn("once job job-wp succeeds, run `sb host login-url --remote r --name demo --confirm`", text)
        for shown in (text, json.dumps(result)):
            self.assertNotIn("sandbox_autologin", shown)

    def test_stack_up_without_autologin_names_the_site_only(self):
        with patch.object(host_stack, "_submit", return_value="job-plain"):
            result = host_stack._up(self.args("up", confirm=True))
        self.assertEqual(result["site_url"], "https://hub-demo.example.test/")
        self.assertNotIn("login_url_command", result)
        self.assertNotIn("admin login", host_stack._render_text(result))

    def test_joined_stack_up_hint_reads_the_committed_template(self):
        data = _yaml(TEMPLATE)
        data["environments"]["sandbox"]["autologin"] = {
            "user": "xsadmin", "container_path": "/var/www/html/wp-content/mu-plugins/a.php"}
        import yaml
        hub = self.runtime.checkout(yaml.safe_dump(data), name="wp")
        args = self.args("up", template=str(hub / "sandbox.hosting.yml"), remote="xspeed-dev")
        hint = host_stack.dispatched_login_hint(args, _git(hub, "rev-parse", "HEAD"))
        self.assertIn("`sb host login-url --remote xspeed-dev --name demo --confirm`", hint)
        unnamed = host_stack.dispatched_login_hint(
            self.args("up", template=str(hub / "sandbox.hosting.yml"), remote="xspeed-dev", name=None),
            _git(hub, "rev-parse", "HEAD"))
        self.assertIn("sb host stack list --remote xspeed-dev", unnamed)
        self.assertIsNone(host_stack.dispatched_login_hint(self.args("up"), self.head))

    def test_uses_missing_or_self_refuses_before_effects_in_plan_and_confirm(self):
        for name, code in (("missing", "stack_uses_missing"), ("demo", "stack_uses_self")):
            data = _yaml(TEMPLATE)
            data["stack"]["uses"] = [name]
            template = stack_template.parse_template(data)
            for mode in ("plan", "confirm"):
                with self.subTest(name=name, mode=mode), \
                        patch.object(host_stack, "load_template", return_value=template), \
                        patch.object(host_stack, "_secrets_gate") as secrets_gate, \
                        patch.object(host_stack, "_add_worktree") as worktree, \
                        self.assertRaises(StackTemplateError) as caught:
                    host_stack._up(self.args("up", **{mode: True}))
                self.assertEqual(caught.exception.code, code)
                secrets_gate.assert_not_called()
                worktree.assert_not_called()
                self.assertEqual(self.remote_records(), {})

    def test_direct_uses_persist_and_are_shown_without_expanding_cycles(self):
        data = _yaml(TEMPLATE)
        data["stack"]["uses"] = ["dev"]
        template = stack_template.parse_template(data)
        with stack_registry.locked() as registry:
            registry.put({"remote": "r", "slug": "dev", "project": "shared",
                          "environment": "sandbox", "uses": ["demo"], "ports": {}})
        with patch.object(host_stack, "load_template", return_value=template), \
                patch.object(host_stack, "_submit", return_value="job-uses"):
            result = host_stack._up(self.args("up", confirm=True))
        self.assertEqual(result["uses"], ["dev"])
        record = stack_registry.read()["stacks"]["r/demo"]
        self.assertEqual(record["uses"], ["dev"])
        self.assertEqual(host_stack._list_row(record, None, "missing")["uses"], ["dev"])
        self.assertIn("uses: dev", host_stack._render_text(result))

    def test_uses_on_another_remote_does_not_satisfy_reference(self):
        data = _yaml(TEMPLATE)
        data["stack"]["uses"] = ["dev"]
        with stack_registry.locked() as registry:
            registry.put({"remote": "other", "slug": "dev", "ports": {}})
        with patch.object(host_stack, "load_template", return_value=stack_template.parse_template(data)), \
                self.assertRaises(StackTemplateError) as caught:
            host_stack._up(self.args("up", plan=True))
        self.assertEqual(caught.exception.code, "stack_uses_missing")

    def test_down_reports_dependents_and_preserves_their_reference(self):
        from sandbox.jobs.models import JobSubmission, SourceIdentity
        from sandbox.jobs.registry import JobRepository

        def submit_terminal_job(argv):
            # Persist the original job through its repository API. A fabricated
            # id has no cessation evidence and must not pass down's admission guard.
            repository = JobRepository(self.runtime.runtime / "jobs" / "registry.sqlite3")
            try:
                row, _ = repository.accept(JobSubmission(
                    kind="test", project_root=argv[argv.index("--project-dir") + 1],
                    project_identity="dependent-down-fixture", target_kind="local",
                    workspace_label="default", argv=("true",), deadline_seconds=60,
                    request_id=argv[argv.index("--request-id") + 1],
                    source=SourceIdentity("sha256:" + "a" * 64)))
                job_id = row["job_id"]
                repository.transition(job_id, "running")
                repository.transition(job_id, "succeeded", exit_code=0)
                return job_id
            finally:
                repository.close()

        with patch.object(host_stack, "_submit", side_effect=submit_terminal_job):
            host_stack._up(self.args("up", confirm=True))
        original = stack_registry.read()["stacks"]["r/demo"]["last_apply"]["job_id"]
        self.assertEqual(host_stack.job_view(original)["lifecycle"], "succeeded")
        with stack_registry.locked() as registry:
            registry.put({"remote": "r", "slug": "consumer", "project": "consumer",
                          "environment": "sandbox", "uses": ["demo"], "ports": {}})
        from sandbox.hosting import destroy
        with patch.object(destroy, "execute", return_value={"state": "destroyed"}):
            result = host_stack._down(self.args("down", confirm=True))
        self.assertEqual(result["used_by"], ["consumer"])
        self.assertEqual(stack_registry.read()["stacks"]["r/consumer"]["uses"], ["demo"])
        self.assertIn("used by: consumer", host_stack._render_text(result))

    def test_resolve_ref_kinds(self):
        self.assertEqual(host_stack.resolve_ref(self.hub, "stack/demo").ref_branch, "stack/demo")
        self.assertEqual(host_stack.resolve_ref(self.hub, None).ref_branch, "main")
        detached = host_stack.resolve_ref(self.hub, self.head[:10])
        self.assertEqual((detached.commit, detached.ref_branch), (self.head, ""))
        _git(self.hub, "update-ref", "refs/remotes/origin/feat/x", self.head)
        self.assertEqual(host_stack.resolve_ref(self.hub, "origin/feat/x").ref_branch, "feat/x")
        for ref in ("nosuch", "-x"):
            with self.subTest(ref=ref), self.assertRaises(host_stack.StackCommandError) as caught:
                host_stack.resolve_ref(self.hub, ref)
            self.assertEqual(caught.exception.code, "stack_ref_unresolved")

    def test_plan_changes_nothing(self):
        before = _git(self.hub, "worktree", "list", "--porcelain")
        result = host_stack._up(self.args("up", plan=True))
        self.assertEqual(result["mode"], "plan")
        self.assertEqual(result["project"], "xspeed-hub-demo")
        self.assertIn(result["ports"]["mailpit"], stack_registry.STACK_PORT_RANGE)
        self.assertEqual(result["commit"], self.head)
        self.assertIn("job-start", result["submission"])
        self.assertFalse((self.runtime.runtime / "stacks").exists())
        self.assertEqual(_git(self.hub, "worktree", "list", "--porcelain"), before)

    def test_up_without_mode_and_with_both_modes_is_refused(self):
        for values in ({}, {"plan": True, "confirm": True}):
            with self.subTest(values=values), self.assertRaises(host_stack.StackCommandError) as caught:
                host_stack._up(self.args("up", **values))
            self.assertEqual(caught.exception.code, "stack_confirmation_required")

    def test_confirm_writes_manifest_worktree_record_and_submits_once(self):
        with patch.object(host_stack, "_submit", return_value="job-1") as submit:
            result = host_stack._up(self.args("up", confirm=True))
        submit.assert_called_once()
        argv = submit.call_args.args[0]
        self.assertEqual(argv[1:3], ["job-start", "--local"])
        self.assertEqual(argv[argv.index("--source-commit") + 1], self.head)
        self.assertEqual(argv[argv.index("--") + 2:argv.index("--") + 4], ["host", "apply"])
        manifest = self.runtime.runtime / "stacks" / "demo" / "sandbox.hosting.yml"
        self.assertTrue(manifest.is_file())
        worktree = Path(result["source_root"])
        # A template at the checkout root: the job binds the worktree root itself.
        self.assertEqual(argv[argv.index("--project-dir") + 1], str(worktree))
        self.assertEqual(Path(_git(worktree, "rev-parse", "--show-toplevel")).resolve(), worktree)
        self.assertEqual(_git(worktree, "rev-parse", "HEAD"), self.head)
        self.assertEqual(_git(worktree, "status", "--porcelain"), "")
        record = stack_registry.read()["stacks"]["r/demo"]
        self.assertEqual(record["ports"], result["ports"])
        self.assertEqual(record["last_apply"]["job_id"], "job-1")
        # A second up reuses the port and replaces the earlier worktree.
        with patch.object(host_stack, "job_view", return_value={"lifecycle": "failed"}), \
                patch.object(host_stack, "_submit", return_value="job-2"):
            again = host_stack._up(self.args("up", confirm=True))
        self.assertEqual(again["ports"], result["ports"])
        self.assertFalse(worktree.exists())
        self.assertEqual(stack_registry.read()["stacks"]["r/demo"]["worktrees"], [again["source_root"]])

    def test_subfolder_template_job_binds_the_source_root_its_apply_admits(self):
        """Feedback 20153592: a template in a checkout subfolder (`stacks/wp-site/`)."""
        hub = self.runtime.checkout(name="setup", subdir="stacks/wp-site")
        template = str(hub / "stacks" / "wp-site" / "sandbox.hosting.yml")
        plan = host_stack._up(self.args("up", plan=True, template=template))["submission"]
        planned = plan[:plan.index("--")]
        self.assertTrue(planned[planned.index("--project-dir") + 1].endswith("<token>/stacks/wp-site"))
        self.assertIn("--exact-project-dir", planned)
        with patch.object(host_stack, "_submit", return_value="job-1") as submit:
            result = host_stack._up(self.args("up", confirm=True, template=template))
        argv = submit.call_args.args[0]
        job, child = argv[:argv.index("--")], argv[argv.index("--") + 1:]
        source_root = Path(result["source_root"])
        worktree = Path(_git(source_root, "rev-parse", "--show-toplevel")).resolve()
        self.assertEqual(source_root, worktree / "stacks" / "wp-site")
        # host apply admits the job against the rendered manifest's source root,
        # so job-start must record exactly that folder, not the worktree root.
        manifest_root = self.runtime.runtime / "stacks" / "demo"
        validated = hosting.validate_manifest(str(manifest_root), "sandbox")
        self.assertEqual(validated["project_root"], str(source_root))
        self.assertEqual(job[job.index("--project-dir") + 1], validated["project_root"])
        self.assertIn("--exact-project-dir", job)
        self.assertEqual(Path(child[child.index("--project-dir") + 1]).resolve(), manifest_root.resolve())
        self.assertEqual(stack_registry.read()["stacks"]["r/demo"]["template"],
                         str(Path(template).resolve()))

    def test_record_commit_moves_only_when_its_apply_proves_delivery(self):
        """Feedback 20153592: `stack list` must not run ahead of the server."""
        manifest_root = self.runtime.runtime / "stacks" / "demo"

        def apply_finished(succeeded, request_id=None):
            """What `sb host apply` does for the rendered manifest once it finishes."""
            validated = hosting.validate_manifest(str(manifest_root), "sandbox")
            last = stack_registry.read()["stacks"]["r/demo"]["last_apply"]
            hosting_cmd._record_stack_delivery(validated, "r", {
                "delivery_succeeded": succeeded, "delivery_state": "succeeded" if succeeded else "failed",
                "request_id": request_id or last["request_id"]})

        def listed():
            payload = host_stack._list(self.args("list"))
            return payload["stacks"][0], host_stack._render_text(payload)

        with patch.object(host_stack, "job_view", return_value=None):
            with patch.object(host_stack, "_submit", return_value="job-1"):
                host_stack._up(self.args("up", confirm=True))
            record = stack_registry.read()["stacks"]["r/demo"]
            self.assertIsNone(record["commit"])
            self.assertEqual(record["last_apply"]["commit"], self.head)
            # The remote lifetime record holds the claimed commit; the row does not.
            self.assertEqual(self.remote_records()["sandbox-host-xspeed-hub-demo-sandbox"].stack.commit,
                             self.head)
            apply_finished(False)
            row, text = listed()
            self.assertIsNone(row["commit"])
            self.assertEqual(row["last_apply"]["commit"], self.head)
            self.assertIn("@not delivered", text)
            apply_finished(True, request_id="another-request")
            self.assertIsNone(listed()[0]["commit"])
            apply_finished(True)
            self.assertEqual(listed()[0]["commit"], self.head)
            # A newer commit on the branch whose apply fails.
            tree = _git(self.hub, "rev-parse", "HEAD^{tree}")
            newer = _git(self.hub, "commit-tree", tree, "-p", self.head, "-m", "next")
            _git(self.hub, "update-ref", "refs/heads/stack/demo", newer)
            with patch.object(host_stack, "_submit", return_value="job-2"), \
                    patch.object(host_stack, "job_view", return_value={"lifecycle": "succeeded"}):
                again = host_stack._up(self.args("up", confirm=True))
            self.assertEqual(again["commit"], newer)
            record = stack_registry.read()["stacks"]["r/demo"]
            self.assertEqual((record["commit"], record["last_apply"]["commit"]), (self.head, newer))
            apply_finished(False)
            row, text = listed()
            self.assertEqual((row["commit"], row["last_apply"]["commit"]), (self.head, newer))
            self.assertIn(f"@{self.head[:12]}", text)
            self.assertIn(f"commit {newer[:12]}", text)
            apply_finished(True)
            self.assertEqual(listed()[0]["commit"], newer)

    def test_live_sequence_failed_then_completed_apply_moves_the_commit(self):
        """Feedback 94bf4610: a pre-fix record held the commit of an apply that failed;
        the next apply completed with an `incomplete` delivery summary (exit 0,
        required_evidence_missing) and `commit` stayed at the undelivered commit."""
        manifest_root = self.runtime.runtime / "stacks" / "demo"
        jobs: dict[str, str] = {}

        def view(job_id):
            return {"lifecycle": jobs[job_id], "finished_at": None} if job_id in jobs else None

        def row():
            return host_stack._list(self.args("list"))["stacks"][0]

        with patch.object(host_stack, "job_view", side_effect=view):
            with patch.object(host_stack, "_submit", return_value="job-1"):
                host_stack._up(self.args("up", confirm=True))
            # Rewrite it the way the pre-fix `up` did: commit = requested, no last_apply.commit.
            with stack_registry.locked() as registry:
                legacy = registry.get("r", "demo")
                legacy["commit"] = self.head
                legacy["last_apply"].pop("commit")
                registry.put(legacy)
            jobs["job-1"] = "failed"
            tree = _git(self.hub, "rev-parse", "HEAD^{tree}")
            newer = _git(self.hub, "commit-tree", tree, "-p", self.head, "-m", "next")
            _git(self.hub, "update-ref", "refs/heads/stack/demo", newer)
            with patch.object(host_stack, "_submit", return_value="job-2"):
                host_stack._up(self.args("up", confirm=True))
            jobs["job-2"] = "running"
            self.assertEqual(row()["commit"], self.head)  # a pre-fix value cannot be told apart
            validated = hosting.validate_manifest(str(manifest_root), "sandbox")
            request_id = stack_registry.read()["stacks"]["r/demo"]["last_apply"]["request_id"]
            hosting_cmd._record_stack_delivery(validated, "r", {
                "request_id": request_id, "delivery_state": "incomplete", "delivery_succeeded": False})
            jobs["job-2"] = "succeeded"
            self.assertEqual(stack_registry.read()["stacks"]["r/demo"]["commit"], newer)
            self.assertEqual(row()["commit"], newer)

    def test_a_succeeded_apply_counts_even_when_its_record_write_was_missed(self):
        jobs = {"job-1": "running"}
        with patch.object(host_stack, "job_view",
                          side_effect=lambda job_id: {"lifecycle": jobs[job_id]} if job_id in jobs else None):
            with patch.object(host_stack, "_submit", return_value="job-1"):
                host_stack._up(self.args("up", confirm=True))
            self.assertIsNone(host_stack._list(self.args("list"))["stacks"][0]["commit"])
            jobs["job-1"] = "succeeded"  # the apply finished; record_delivery never ran
            self.assertIsNone(stack_registry.read()["stacks"]["r/demo"]["commit"])
            self.assertEqual(host_stack._list(self.args("list"))["stacks"][0]["commit"], self.head)
            # The next `up` carries the delivered commit, not the stale stored one.
            with patch.object(host_stack, "_submit", return_value="job-2"):
                host_stack._up(self.args("up", confirm=True))
            self.assertEqual(stack_registry.read()["stacks"]["r/demo"]["commit"], self.head)

    def test_a_failed_delivery_never_moves_the_commit(self):
        manifest_root = self.runtime.runtime / "stacks" / "demo"
        with patch.object(host_stack, "job_view", return_value=None):
            with patch.object(host_stack, "_submit", return_value="job-1"):
                host_stack._up(self.args("up", confirm=True))
            validated = hosting.validate_manifest(str(manifest_root), "sandbox")
            request_id = stack_registry.read()["stacks"]["r/demo"]["last_apply"]["request_id"]
            for state in ("failed", "unknown", None):
                with self.subTest(state=state):
                    hosting_cmd._record_stack_delivery(validated, "r", {
                        "request_id": request_id, "delivery_state": state, "delivery_succeeded": False})
                    self.assertIsNone(stack_registry.read()["stacks"]["r/demo"]["commit"])
            hosting_cmd._record_stack_delivery(validated, "r", None)
            self.assertIsNone(stack_registry.read()["stacks"]["r/demo"]["commit"])

    def test_failed_submission_keeps_the_delivered_commit(self):
        with patch.object(host_stack, "job_view", return_value={"lifecycle": "succeeded"}):
            with patch.object(host_stack, "_submit", return_value="job-1"):
                host_stack._up(self.args("up", confirm=True))
            last = stack_registry.read()["stacks"]["r/demo"]["last_apply"]
            self.assertTrue(stack_registry.record_delivery(
                "r", "demo", request_id=last["request_id"], commit=self.head))
            failure = host_stack.StackCommandError("stack_submission_failed", "refused")
            with patch.object(host_stack, "_submit", side_effect=failure), \
                    self.assertRaises(host_stack.StackCommandError):
                host_stack._up(self.args("up", confirm=True))
        record = stack_registry.read()["stacks"]["r/demo"]
        self.assertEqual(record["commit"], self.head)
        self.assertEqual(record["last_apply"]["status"], "refused")

    def test_up_refused_while_previous_job_is_active(self):
        with patch.object(host_stack, "_submit", return_value="job-1"):
            host_stack._up(self.args("up", confirm=True))
        with patch.object(host_stack, "job_view", return_value={"lifecycle": "running"}), \
                self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._up(self.args("up", confirm=True))
        self.assertEqual(caught.exception.code, "stack_apply_in_progress")

    def test_failed_submission_keeps_ports(self):
        # Task 4.3 / Spec 054: a pre-effect admission refusal on a fresh stack
        # releases its new record and ports so an immediate retry can reuse them;
        # an ambiguous submission (SUBMISSION_UNKNOWN) still keeps its ports locked.
        failure = host_stack.StackCommandError("stack_submission_failed", "refused")
        with patch.object(host_stack, "_submit", side_effect=failure), \
                self.assertRaises(host_stack.StackCommandError):
            host_stack._up(self.args("up", confirm=True))
        self.assertNotIn("r/demo", stack_registry.read()["stacks"])

        unknown = host_stack.StackCommandError(host_stack.SUBMISSION_UNKNOWN, "lost reply")
        with patch.object(host_stack, "_submit", side_effect=unknown), \
                self.assertRaises(host_stack.StackCommandError):
            host_stack._up(self.args("up", confirm=True))
        record = stack_registry.read()["stacks"]["r/demo"]
        self.assertEqual(record["last_apply"]["status"], "acceptance_unknown")
        self.assertIn("mailpit", record["ports"])

    def _accept_job(self, argv, lifecycle):
        from sandbox.jobs.models import JobSubmission, SourceIdentity
        from sandbox.jobs.registry import JobRepository
        repository = JobRepository(self.runtime.runtime / "jobs" / "registry.sqlite3")
        try:
            row, _ = repository.accept(JobSubmission(
                kind="test", project_root=argv[argv.index("--project-dir") + 1],
                project_identity="stuck-unknown-fixture", target_kind="local",
                workspace_label="default", argv=("true",), deadline_seconds=60,
                request_id=argv[argv.index("--request-id") + 1],
                source=SourceIdentity("sha256:" + "a" * 64)))
            if lifecycle != "accepted":
                repository.transition(row["job_id"], "running")
            if lifecycle == "failed":
                repository.transition(row["job_id"], "failed", exit_code=1)
            return row["job_id"]
        finally:
            repository.close()

    def test_job_start_json_refusal_is_a_failed_submission_not_unknown(self):
        # Fable 1118 [1]: job-start never prints acceptance "not_accepted".
        refusal = json.dumps({"ok": False, "code": "workspace_owner_mismatch", "error": "x",
                              "operation": "job-start", "status": "refused"})
        for stdout, code in ((refusal, "stack_submission_failed"),
                             ("", "stack_submission_unknown"),
                             (json.dumps({"status": "refused", "acceptance": "not_started_by_this_attempt"}),
                              "stack_submission_unknown")):
            with self.subTest(stdout=stdout[:40]):
                reply = subprocess.CompletedProcess([], 1, stdout=stdout + "\n", stderr="")
                with patch.object(host_stack.subprocess, "run", return_value=reply), \
                        self.assertRaises(host_stack.StackCommandError) as caught:
                    host_stack._submit(["sb", "job-start"])
                self.assertEqual(caught.exception.code, code)

    def test_an_unknown_submission_with_no_admitted_job_is_settled_by_its_request_id(self):
        # Fable 1118 [1]: acceptance_unknown (and main's submission_failed)
        # with no job id used to refuse `up` and `down` for good.
        for status in ("acceptance_unknown", "submission_failed", "submitting"):
            with self.subTest(status=status):
                unknown = host_stack.StackCommandError("stack_submission_unknown", "lost")
                with patch.object(host_stack, "_submit", side_effect=unknown), \
                        self.assertRaises(host_stack.StackCommandError):
                    host_stack._up(self.args("up", confirm=True))
                with stack_registry.locked() as registry:
                    record = registry.get("r", "demo")
                    record["last_apply"]["status"] = status
                    record["last_apply"]["submitted_at"] -= 301  # past the submitting grace
                    record["last_apply"].pop("job_request_id", None)  # a record from before the fix
                    registry.put(record)
                with patch.object(host_stack, "_submit", return_value="a" * 32):
                    host_stack._up(self.args("up", confirm=True))
                self.assertEqual(stack_registry.read()["stacks"]["r/demo"]["last_apply"]["job_id"], "a" * 32)
                with stack_registry.locked() as registry:
                    record = registry.get("r", "demo")
                    record["last_apply"].update(job_id=None, status="acceptance_unknown")
                    registry.put(record)

    def test_an_unknown_submission_whose_request_was_admitted_is_judged_by_that_job(self):
        submitted = {}

        def lose_receipt(argv):
            submitted["job"] = self._accept_job(argv, "running")
            raise host_stack.StackCommandError("stack_submission_unknown", "receipt lost")

        with patch.object(host_stack, "_submit", side_effect=lose_receipt), \
                self.assertRaises(host_stack.StackCommandError):
            host_stack._up(self.args("up", confirm=True))
        self.assertIsNone(stack_registry.read()["stacks"]["r/demo"]["last_apply"]["job_id"])
        with self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._up(self.args("up", confirm=True))
        self.assertEqual(caught.exception.code, "stack_apply_in_progress")
        self.assertIn(submitted["job"], str(caught.exception))

    def test_a_nested_submission_is_settled_by_the_request_id_job_start_was_given(self):
        # The server-cli path admits the apply under a derived nested-... id,
        # from a project directory the worktree check would not see.
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside, True)
        nested = ["sb", "job-start", "--local", "--project-dir", outside,
                  "--request-id", "nested-" + "1" * 32, "--", "sb", "host", "apply"]

        def lose_receipt(argv):
            self._accept_job(argv, "running")
            raise host_stack.StackCommandError("stack_submission_unknown", "receipt lost")

        with patch.object(hosting_cmd, "_host_delivery_guidance", return_value=nested), \
                patch.object(host_stack, "_submit", side_effect=lose_receipt), \
                self.assertRaises(host_stack.StackCommandError):
            host_stack._up(self.args("up", confirm=True))
        last = stack_registry.read()["stacks"]["r/demo"]["last_apply"]
        self.assertEqual(last["job_request_id"], "nested-" + "1" * 32)
        with patch.object(host_stack, "_submit", side_effect=AssertionError("must refuse first")), \
                self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._up(self.args("up", confirm=True))
        self.assertEqual(caught.exception.code, "stack_apply_in_progress")

    def test_an_unknown_whose_admitted_job_finished_lets_up_and_down_proceed(self):
        def lose_receipt(argv):
            self._accept_job(argv, "failed")
            raise host_stack.StackCommandError("stack_submission_unknown", "receipt lost")

        with patch.object(host_stack, "_submit", side_effect=lose_receipt), \
                self.assertRaises(host_stack.StackCommandError):
            host_stack._up(self.args("up", confirm=True))
        first = stack_registry.read()["stacks"]["r/demo"]["last_apply"]["job_request_id"]
        with patch.object(host_stack, "_submit", return_value="b" * 32):
            host_stack._up(self.args("up", confirm=True))
        self.assertEqual(stack_registry.read()["stacks"]["r/demo"]["last_apply"]["job_id"], "b" * 32)
        # Point the record back at the first request, whose admitted job failed.
        with stack_registry.locked() as registry:
            record = registry.get("r", "demo")
            record["last_apply"].update(job_id=None, status="acceptance_unknown", job_request_id=first)
            registry.put(record)
        with patch.object(host_stack, "_job_running_from", side_effect=AssertionError("judged by its row")):
            host_stack._refuse_if_active(stack_registry.read()["stacks"]["r/demo"])  # what `down` checks

    def test_a_fresh_submitting_record_stays_fenced_until_job_start_could_have_admitted(self):
        # A killed `up` may leave its job-start child running, not yet admitted.
        record = {"slug": "demo", "worktrees": [], "last_apply": {
            "request_id": "r1", "job_id": None, "status": "submitting", "submitted_at": int(time.time())}}
        with self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._refuse_if_active(record)
        self.assertEqual(caught.exception.code, "stack_submission_unknown")
        record["last_apply"]["submitted_at"] -= 301
        host_stack._refuse_if_active(record)

    def test_an_unreadable_job_registry_says_retry_not_inspect(self):
        with patch.object(host_stack, "_submit", return_value="c" * 32):
            host_stack._up(self.args("up", confirm=True))
        path = self.runtime.runtime / "jobs" / "registry.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"not a database" * 100)
        with self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._refuse_if_active(stack_registry.read()["stacks"]["r/demo"])
        self.assertEqual(caught.exception.code, "stack_submission_unknown")
        self.assertIn("retry", str(caught.exception))

    def test_an_unknown_without_a_request_row_still_refuses_while_a_job_runs_from_its_worktree(self):
        # A pre-fix record of a nested server-cli submission has no
        # job_request_id; its job ran under a derived request id.
        def lose_receipt(argv):
            renamed = list(argv)
            renamed[renamed.index("--request-id") + 1] = "nested-" + "0" * 32
            self._accept_job(renamed, "running")
            raise host_stack.StackCommandError("stack_submission_unknown", "receipt lost")

        with patch.object(host_stack, "_submit", side_effect=lose_receipt), \
                self.assertRaises(host_stack.StackCommandError):
            host_stack._up(self.args("up", confirm=True))
        with stack_registry.locked() as registry:
            record = registry.get("r", "demo")
            record["last_apply"].pop("job_request_id", None)
            registry.put(record)
        with self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._up(self.args("up", confirm=True))
        self.assertEqual(caught.exception.code, "stack_submission_unknown")

    def test_hostname_owned_by_other_project_refuses_before_any_change(self):
        state = {"version": 1, "hosts": {"r/other/production": {"hostnames": ["admin-demo.example.test"]}}}
        with patch.object(host_stack.hosting, "load_host_state", return_value=state), \
                patch.object(host_stack, "_submit") as submit, \
                self.assertRaises(hostname_ownership.HostnameOwnedError):
            host_stack._up(self.args("up", confirm=True))
        submit.assert_not_called()
        self.assertFalse((self.runtime.runtime / "stacks" / "demo" / "source").exists())

    def test_secrets_apply_cannot_redact_refuse_before_any_change(self):
        from sandbox.hosting.secret_resolution import HostingSecretRefusal
        refusal = HostingSecretRefusal("hosting_secret_values_too_large", "synthetic")
        with patch("sandbox.hosting.secret_resolution.require_redactable_environment",
                   side_effect=refusal), \
                patch.object(hosting_cmd.personal_secrets, "write_secret") as write, \
                patch.object(host_stack, "_submit") as submit, \
                self.assertRaises(HostingSecretRefusal):
            host_stack._up(self.args("up", confirm=True, generate_secrets=True))
        submit.assert_not_called()
        write.assert_not_called()
        self.assertFalse(self.remote_records())
        self.assertFalse((self.runtime.runtime / "stacks" / "demo" / "source").exists())

    def test_missing_generated_secret_needs_generate(self):
        with patch.object(hosting_cmd, "_secret_status",
                          return_value=({}, ["XSPEED_HUB_SBX_DEMO_PG_PASSWORD"])), \
                self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._up(self.args("up", confirm=True))
        self.assertEqual(caught.exception.code, "stack_secrets_missing")
        with patch.object(hosting_cmd, "_secret_status",
                          return_value=({}, ["XSPEED_HUB_SBX_DEMO_PG_PASSWORD"])), \
                patch.object(hosting_cmd.personal_secrets, "write_secret") as write, \
                patch.object(hosting_cmd.personal_secrets, "generate_secret", return_value="generated"), \
                patch.object(host_stack, "_submit", return_value="job-1"):
            host_stack._up(self.args("up", confirm=True, generate_secrets=True))
        write.assert_called_once_with("XSPEED_HUB_SBX_DEMO_PG_PASSWORD", "generated")

    @staticmethod
    def destroyed(result):
        """A ``destroy.execute`` stand-in that runs ``after_removal`` as the real one does."""
        def execute(*_args, after_removal=None, **_kwargs):
            out = dict(result)
            if after_removal is not None:
                out["forgotten"] = after_removal(out)
            return out
        return execute

    def test_host_destroy_releases_the_lifetime_record_and_forgets_the_stack(self):
        self.enterContext(patch.object(host_stack, "job_view", return_value={"lifecycle": "succeeded"}))
        with patch.object(host_stack, "_submit", return_value="job-1"):
            created = host_stack._up(self.args("up", confirm=True))
        self.assertIn("sandbox-host-xspeed-hub-demo-sandbox", self.remote_records())
        # Another owner's record is released too: host destroy already removed the target.
        self.owner = dict(OWNER_B)
        from sandbox.hosting import destroy
        from sandbox.hosting.tailnet_names import stack_mail
        args = SimpleNamespace(remote="r", target="xspeed-hub-demo/sandbox", confirm=True, json=True,
                               clear_fenced=False, lock_wait=600)
        with patch.object(hosting_cmd, "host_target", return_value=self.entry), \
                patch.object(destroy, "execute",
                             side_effect=self.destroyed({"state": "destroyed", "target": "r/x"})), \
                patch.object(stack_mail, "release", return_value=[]) as release, \
                patch("builtins.print") as printed:
            hosting_cmd._cmd_host_destroy(args)
        payload = json.loads(printed.call_args.args[0])
        self.assertEqual(payload["forgotten"]["lifetime_record"], "released")
        self.assertEqual(payload["forgotten"]["stacks"], [{"slug": "demo", "status": "removed"}])
        release.assert_called_once_with("r", "demo")
        self.assertEqual(self.remote_records(), {})
        self.assertNotIn("r/demo", stack_registry.read()["stacks"])
        self.assertFalse(stack_registry.stack_dir("demo").exists())
        self.assertFalse(Path(created["source_root"]).exists())
        audit = (self.remote_home / "runtime" / "target-lifetimes" / "audit.jsonl").read_text()
        self.assertIn('"op": "release"', audit)
        self.assertIn('"action": "down"', audit)  # the forced release is recorded as an override

    def test_forgetting_a_destroyed_target_never_raises(self):
        from sandbox.hosting.lifetime.client import LifetimeRefusal
        failing = SimpleNamespace(call=lambda *a, **k: (_ for _ in ()).throw(
            LifetimeRefusal("stack_record_unavailable", "unreachable")))
        with patch.object(host_stack, "_store", return_value=failing):
            out = host_stack.forget_destroyed_target(self.entry, "r", "nothing", "sandbox")
        # The store cannot even be listed: nothing is released or forgotten.
        self.assertEqual(out, {"lifetime_record": "kept:lifetime_lookup_failed", "stacks": []})

    def test_forget_stack_keeps_a_slug_directory_another_remote_uses(self):
        directory = stack_registry.stack_dir("demo")
        (directory / "source").mkdir(parents=True)
        with stack_registry.locked() as registry:
            for remote in ("r", "other"):
                registry.put({"remote": remote, "slug": "demo", "project": "p",
                              "environment": "sandbox", "worktrees": []})
            first = host_stack.forget_stack(registry, dict(registry.data["stacks"]["r/demo"]))
        self.assertEqual(first, {"stack_dir": "kept_shared"})
        self.assertTrue(directory.exists())
        self.assertEqual(sorted(stack_registry.read()["stacks"]), ["other/demo"])
        with stack_registry.locked() as registry:
            last = host_stack.forget_stack(registry, dict(registry.data["stacks"]["other/demo"]))
        self.assertEqual(last, {"stack_dir": "removed"})
        self.assertFalse(directory.exists())

    def test_forgetting_a_destroyed_target_keeps_another_copy(self):
        compose_project = hoststore.compose_project_for("xspeed-hub-demo", "sandbox")
        store = SimpleNamespace(
            list=lambda: {"records": [{"compose_project": compose_project, "copy_id": "0000000a"}],
                          "invalid": []},
            call=lambda *a, **k: {"released": True})
        with stack_registry.locked() as registry:
            for slug, copy in (("demo", "0000000a"), ("demo2", "0000000b")):
                registry.put({"remote": "r", "slug": slug, "project": "xspeed-hub-demo",
                              "environment": "sandbox", "worktrees": [], "copy_id": copy})
        from sandbox.hosting.tailnet_names import stack_mail
        with patch.object(host_stack, "_store", return_value=store), \
                patch.object(stack_mail, "release", return_value=[]):
            out = host_stack.forget_destroyed_target(self.entry, "r", "xspeed-hub-demo", "sandbox")
        self.assertEqual(out["lifetime_record"], "released")
        self.assertEqual(sorted(out["stacks"], key=lambda row: row["slug"]),
                         [{"slug": "demo", "status": "removed"},
                          {"slug": "demo2", "status": "kept", "reason": "other_copy"}])
        self.assertEqual(sorted(stack_registry.read()["stacks"]), ["r/demo2"])

    def test_a_failed_lifetime_lookup_forgets_no_copy(self):
        # Round-2 finding 6: an unreadable remote record never widens the
        # forget to every local record of the target.
        released = []
        failing = SimpleNamespace(
            list=lambda: (_ for _ in ()).throw(lifetime_client.LifetimeRefusal(
                "stack_record_unavailable", "unreachable")),
            call=lambda *a, **k: released.append(k) or {"released": True})
        with stack_registry.locked() as registry:
            for slug, copy in (("demo", "0000000a"), ("demo2", "0000000b")):
                registry.put({"remote": "r", "slug": slug, "project": "xspeed-hub-demo",
                              "environment": "sandbox", "worktrees": [], "copy_id": copy})
        with patch.object(host_stack, "_store", return_value=failing):
            out = host_stack.forget_destroyed_target(self.entry, "r", "xspeed-hub-demo", "sandbox")
        self.assertEqual(out["lifetime_record"], "kept:stack_record_unavailable")
        self.assertEqual(sorted(out["stacks"], key=lambda row: row["slug"]),
                         [{"slug": "demo", "status": "kept", "reason": "lifetime_unverified"},
                          {"slug": "demo2", "status": "kept", "reason": "lifetime_unverified"}])
        self.assertEqual(released, [])
        self.assertEqual(sorted(stack_registry.read()["stacks"]), ["r/demo", "r/demo2"])

    def test_an_invalid_lifetime_record_keeps_every_local_copy(self):
        # Round-3 finding 5: a target listed under "invalid" is not absent;
        # its copy cannot be checked, so nothing is released or forgotten.
        compose_project = hoststore.compose_project_for("xspeed-hub-demo", "sandbox")
        released = []
        with stack_registry.locked() as registry:
            for slug, copy in (("demo", "0000000a"), ("demo2", "0000000b")):
                registry.put({"remote": "r", "slug": slug, "project": "xspeed-hub-demo",
                              "environment": "sandbox", "worktrees": [], "copy_id": copy})
        for invalid in ([{"compose_project": compose_project, "reason": "unreadable"}],
                        [{"reason": "no key"}], "not-a-list", {}, False, None):
            with self.subTest(invalid=invalid):
                store = SimpleNamespace(
                    list=lambda invalid=invalid: {"records": [], "invalid": invalid},
                    call=lambda *a, **k: released.append(k) or {"released": True})
                with patch.object(host_stack, "_store", return_value=store):
                    out = host_stack.forget_destroyed_target(self.entry, "r", "xspeed-hub-demo",
                                                             "sandbox")
                self.assertEqual(out["lifetime_record"], "kept:lifetime_invalid")
                self.assertEqual(sorted(out["stacks"], key=lambda row: row["slug"]),
                                 [{"slug": "demo", "status": "kept", "reason": "lifetime_invalid"},
                                  {"slug": "demo2", "status": "kept", "reason": "lifetime_invalid"}])
        self.assertEqual(released, [])
        self.assertEqual(sorted(stack_registry.read()["stacks"]), ["r/demo", "r/demo2"])
        store = SimpleNamespace(
            list=lambda: {"records": [], "invalid": [], "truncated": True},
            call=lambda *a, **k: released.append(k) or {"released": True})
        with patch.object(host_stack, "_store", return_value=store):
            out = host_stack.forget_destroyed_target(self.entry, "r", "xspeed-hub-demo", "sandbox")
        self.assertEqual(out["lifetime_record"], "kept:lifetime_invalid")
        self.assertEqual(released, [])
        # Another target's invalid record does not block this one.
        store = SimpleNamespace(
            list=lambda: {"records": [], "invalid": [{"compose_project": "sandbox-host-other-x",
                                                      "reason": "unreadable"}]},
            call=lambda *a, **k: released.append(k) or {"released": False})
        from sandbox.hosting.tailnet_names import stack_mail
        with patch.object(host_stack, "_store", return_value=store), \
                patch.object(stack_mail, "release", return_value=[]):
            out = host_stack.forget_destroyed_target(self.entry, "r", "xspeed-hub-demo", "sandbox")
        self.assertEqual(out["lifetime_record"], "absent")
        self.assertEqual(len(released), 1)

    def test_the_release_names_the_copy_it_read_and_a_changed_copy_keeps_everything(self):
        compose_project = hoststore.compose_project_for("xspeed-hub-demo", "sandbox")
        calls = []

        def call(op, **fields):
            calls.append((op, fields))
            raise lifetime_client.LifetimeRefusal(hoststore.COPY_CHANGED, "another copy")

        store = SimpleNamespace(
            list=lambda: {"records": [{"compose_project": compose_project, "copy_id": "0000000a"}],
                          "invalid": []},
            call=call)
        with stack_registry.locked() as registry:
            registry.put({"remote": "r", "slug": "demo", "project": "xspeed-hub-demo",
                          "environment": "sandbox", "worktrees": [], "copy_id": "0000000a"})
        with patch.object(host_stack, "_store", return_value=store):
            out = host_stack.forget_destroyed_target(self.entry, "r", "xspeed-hub-demo", "sandbox")
        self.assertEqual(calls, [("release", {"compose_project": compose_project, "force_owner": True,
                                              "expect_copy_id": "0000000a"})])
        self.assertEqual(out["lifetime_record"], "kept:" + hoststore.COPY_CHANGED)
        self.assertEqual(out["stacks"], [{"slug": "demo", "status": "kept", "reason": "lifetime_unverified"}])
        self.assertEqual(sorted(stack_registry.read()["stacks"]), ["r/demo"])

    def test_list_and_down(self):
        self.enterContext(patch.object(host_stack, "job_view", return_value={"lifecycle": "succeeded"}))
        with patch.object(host_stack, "_submit", return_value="job-1"):
            created = host_stack._up(self.args("up", confirm=True))
        listed = host_stack._list(self.args("list", name=None))
        self.assertEqual([item["slug"] for item in listed["stacks"]], ["demo"])
        self.assertEqual(listed["stacks"][0]["ports"], created["ports"])
        with self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._down(self.args("down"))
        self.assertEqual(caught.exception.code, "stack_confirmation_required")
        from sandbox.hosting import destroy
        with patch.object(destroy, "execute", side_effect=destroy.DestroyError("boom", "remote_probe_failed")), \
                self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._down(self.args("down", confirm=True))
        self.assertEqual(caught.exception.code, "stack_destroy_failed")
        self.assertIn("r/demo", stack_registry.read()["stacks"])
        from sandbox.hosting.tailnet_names import stack_mail
        removed = [{"fqdn": "mail-demo.example.test", "status": "removed"}]
        with patch.object(destroy, "execute", side_effect=self.destroyed({"state": "destroyed"})) as execute, \
                patch.object(stack_mail, "release", return_value=removed) as release:
            down = host_stack._down(self.args("down", confirm=True))
        release.assert_called_once_with("r", "demo")
        self.assertEqual(down["mail_names"], removed)
        execute.assert_called_once()
        self.assertEqual(execute.call_args.args[2:4], ("xspeed-hub-demo", "sandbox"))
        self.assertEqual(down["released_ports"], created["ports"])
        self.assertNotIn("r/demo", stack_registry.read()["stacks"])
        self.assertFalse(Path(created["source_root"]).exists())
        with self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._down(self.args("down", confirm=True))
        self.assertEqual(caught.exception.code, "stack_not_found")

    def test_plan_checks_the_remote_without_claiming(self):
        result = host_stack._up(self.args("up", plan=True))
        self.assertEqual(result["lifetime"], "temporary")
        self.assertEqual(result["ttl_seconds"], 3 * 86400)
        self.assertEqual(result["owner"]["label"], "alice")
        self.assertEqual(self.remote_records(), {})

    def test_confirm_claims_the_remote_record_and_mirrors_it(self):
        with patch.object(host_stack, "_submit", return_value="job-1"):
            result = host_stack._up(self.args("up", confirm=True))
        self.assertRegex(result["copy_id"], r"^[0-9a-f]{8}$")
        record = self.remote_records()["sandbox-host-xspeed-hub-demo-sandbox"]
        self.assertEqual((record.stack.slug, record.stack.copy_id), ("demo", result["copy_id"]))
        self.assertEqual(record.stack.ports, result["ports"])
        self.assertEqual(sorted(record.hostnames), sorted(result["hostnames"]))
        local = stack_registry.read()["stacks"]["r/demo"]
        self.assertEqual((local["copy_id"], local["lifetime"]), (result["copy_id"], "temporary"))
        with patch.object(host_stack, "_submit", return_value="job-2"), \
                patch.object(host_stack, "job_view", return_value={"lifecycle": "succeeded"}):
            again = host_stack._up(self.args("up", confirm=True))
        self.assertEqual(again["copy_id"], result["copy_id"])
        self.assertEqual(again["expires_at"], result["expires_at"])

    def test_another_owner_cannot_take_the_name_over(self):
        with patch.object(host_stack, "_submit", return_value="job-1"):
            host_stack._up(self.args("up", confirm=True))
        before = self.remote_records()
        other_runtime = self.second_controller()
        with patch.object(host_stack, "_submit") as submit, \
                self.assertRaises(host_stack.hosting.HostingRefusal) as caught:
            host_stack._up(self.args("up", confirm=True))
        self.assertEqual(caught.exception.code, "stack_slug_taken")
        self.assertIn("alice", caught.exception.detail)
        submit.assert_not_called()
        self.assertFalse((other_runtime / "stacks" / "demo").exists())
        self.assertEqual(self.remote_records(), before)

    def test_unnamed_copies_get_distinct_names_and_ports(self):
        with patch.object(host_stack, "_submit", return_value="job-1"):
            first = host_stack._up(self.args("up", confirm=True, name=None))
            second = host_stack._up(self.args("up", confirm=True, name=None))
        self.assertEqual((first["slug"], second["slug"]), ("demo-alice-1", "demo-alice-2"))
        self.assertTrue(first["generated_name"])
        self.assertNotEqual(first["ports"], second["ports"])
        self.assertNotEqual(first["project"], second["project"])
        self.assertFalse(set(first["hostnames"]) & set(second["hostnames"]))

    def test_hosted_needs_the_dev_branch(self):
        with self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._up(self.args("up", plan=True, lifetime="hosted"))
        self.assertEqual(caught.exception.code, "stack_lifetime_invalid")
        _git(self.hub, "branch", "dev")
        result = host_stack._up(self.args("up", plan=True, lifetime="hosted", ref="dev", name="dev"))
        self.assertTrue(result["canonical"])
        self.assertIsNone(result["expires_at"])
        with self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._up(self.args("up", plan=True, lifetime="permanent", ttl="3d"))
        self.assertEqual(caught.exception.code, "stack_ttl_invalid")

    def _overlay_on_dev(self) -> tuple[str, str]:
        """``dev`` at the initial commit and ``sandbox-env/dev`` one commit on top."""
        _git(self.hub, "branch", "dev")
        _git(self.hub, "checkout", "--quiet", "-b", "sandbox-env/dev")
        (self.hub / "overlay.txt").write_text("overlay\n")
        _git(self.hub, "add", "overlay.txt")
        _git(self.hub, "commit", "--quiet", "-m", "overlay")
        return self.head, _git(self.hub, "rev-parse", "HEAD")

    def test_a_follow_overlay_descending_from_dev_may_be_the_hosted_dev_stack(self):
        """Spec 089: the lifetime follows the template repository's tracked branch."""
        dev_head, overlay = self._overlay_on_dev()
        args = self.args("up", confirm=True, lifetime="hosted", ref="sandbox-env/dev", name="dev")
        with self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._up(args)  # a person's overlay ref is not the dev branch
        self.assertEqual(caught.exception.code, "stack_lifetime_invalid")
        args.follow_source = {"branch": "dev", "commit": dev_head}
        with patch.object(host_stack, "_submit", return_value="job-follow"):
            result = host_stack._up(args)
        self.assertEqual((result["lifetime"], result["canonical"]), ("hosted", True))
        self.assertEqual((result["ref"], result["ref_branch"], result["commit"]),
                         ("sandbox-env/dev", "sandbox-env/dev", overlay))
        self.assertEqual((result["source_branch"], result["source_commit"]), ("dev", dev_head))
        local = stack_registry.read()["stacks"][stack_registry.record_key("r", "dev")]
        self.assertEqual((local["ref_branch"], local["source_branch"], local["source_commit"]),
                         ("sandbox-env/dev", "dev", dev_head))
        [remote] = [record for record in self.remote_records().values() if record.stack.slug == "dev"]
        self.assertEqual((remote.stack.ref, remote.stack.ref_branch, remote.stack.commit),
                         ("sandbox-env/dev", "dev", overlay))
        self.assertTrue(remote.stack.canonical)

    def test_hosted_up_does_not_sweep_another_owners_copy(self):
        with patch.object(host_stack, "_submit", return_value="job-follow"):
            self.owner = dict(OWNER_B)
            host_stack._up(self.args("up", confirm=True, name="other"))
            self.owner = dict(OWNER_A)
            host_stack._up(self.args("up", confirm=True, name="mine"))
            dev_head, _overlay = self._overlay_on_dev()
            with patch("sandbox.hosting.lifetime.merge.sweep", return_value={}) as sweep:
                host_stack._up(self.args("up", confirm=True, lifetime="hosted", ref="sandbox-env/dev",
                                         name="dev", follow_source={"branch": "dev", "commit": dev_head}))
        considered = {item["slug"] for item in sweep.call_args.kwargs["remote_records"]}
        self.assertIn("mine", considered)
        self.assertNotIn("other", considered)

    def test_a_follow_ref_that_does_not_descend_from_the_tracked_head_is_refused(self):
        _dev_head, overlay = self._overlay_on_dev()
        _git(self.hub, "checkout", "--quiet", "--orphan", "unrelated")
        _git(self.hub, "commit", "--quiet", "-m", "unrelated")
        args = self.args("up", confirm=True, ref="dev", name="dev",
                         follow_source={"branch": "dev", "commit": overlay})
        with patch.object(host_stack, "_submit") as submit, \
                self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._up(args)
        self.assertEqual(caught.exception.code, host_stack.SOURCE_UNRELATED)
        submit.assert_not_called()
        self.assertEqual(self.remote_records(), {})
        args.ref, args.follow_source = "unrelated", {"branch": "dev", "commit": self.head}
        with self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._up(args)
        self.assertEqual(caught.exception.code, host_stack.SOURCE_UNRELATED)
        args.follow_source = {"branch": "dev", "commit": "not-a-commit"}
        with self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._up(args)
        self.assertEqual(caught.exception.code, host_stack.REF_UNRESOLVED)

    def test_ttl_and_owner_checks(self):
        with patch.object(host_stack, "_submit", return_value="job-1"):
            host_stack._up(self.args("up", confirm=True))
        changed = host_stack._ttl(self.args("ttl", ttl="1h", confirm=True))
        self.assertEqual(changed["ttl_seconds"], 3600)
        self.assertEqual(stack_registry.read()["stacks"]["r/demo"]["ttl_seconds"], 3600)
        self.second_controller()
        with self.assertRaises(host_stack.hosting.HostingRefusal) as caught:
            host_stack._ttl(self.args("ttl", ttl="2d", confirm=True))
        self.assertEqual(caught.exception.code, "stack_not_owner")
        forced = host_stack._ttl(self.args("ttl", ttl="2d", confirm=True, force_owner=True))
        self.assertEqual(forced["ttl_seconds"], 2 * 86400)
        record = self.remote_records()["sandbox-host-xspeed-hub-demo-sandbox"]
        self.assertEqual(record.overrides[-1]["by"]["label"], "bob")
        self.assertEqual(record.extended_count, 2)
        from sandbox.hosting import destroy
        with patch.object(destroy, "execute", return_value={"state": "destroyed"}) as execute, \
                self.assertRaises(host_stack.hosting.HostingRefusal) as caught:
            host_stack._down(self.args("down", confirm=True))
        self.assertEqual(caught.exception.code, "stack_not_owner")
        execute.assert_not_called()
        with patch.object(destroy, "execute", side_effect=self.destroyed({"state": "destroyed"})) as execute:
            down = host_stack._down(self.args("down", confirm=True, force_owner=True))
        execute.assert_called_once()
        self.assertTrue(down["forced_owner"])
        self.assertEqual(self.remote_records(), {})

    def server_job(self):
        """Run what follows as a server CLI job, whose registry holds everyone's stacks."""
        return patch.object(host_stack, "_in_server_job", return_value=True)

    def created_stack(self):
        self.enterContext(patch.object(host_stack, "job_view", return_value={"lifecycle": "succeeded"}))
        with patch.object(host_stack, "_submit", return_value="job-1"):
            host_stack._up(self.args("up", confirm=True))

    def test_down_in_a_server_job_compares_only_the_owner(self):
        from sandbox.hosting import destroy
        self.created_stack()
        self.owner = dict(OWNER_B)
        # The server's registry has this very copy, which says nothing about who asked.
        with self.server_job(), patch.object(destroy, "execute") as execute, \
                self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._down(self.args("down", confirm=True))
        self.assertEqual(caught.exception.code, "stack_not_owner")
        execute.assert_not_called()
        self.assertIn("r/demo", stack_registry.read()["stacks"])
        self.assertEqual(len(self.remote_records()), 1)
        self.owner = dict(OWNER_A)
        with self.server_job(), patch.object(
                destroy, "execute", side_effect=self.destroyed({"state": "destroyed"})) as execute:
            host_stack._down(self.args("down", confirm=True))
        execute.assert_called_once()
        self.assertEqual(self.remote_records(), {})

    def test_down_and_ttl_without_a_name_say_whose_stack_it_is(self):
        from sandbox.hosting import destroy
        self.created_stack()
        unknown = host_stack.naming.HostingRefusal(host_stack.naming.OWNER_UNKNOWN, "no owner")
        for action, values in ((host_stack._down, {}), (host_stack._ttl, {"ttl": "2d"})):
            with self.subTest(action=action.__name__), self.server_job(), \
                    patch.object(host_stack, "_caller", side_effect=unknown), \
                    patch.object(destroy, "execute") as execute, \
                    self.assertRaises(host_stack.StackCommandError) as caught:
                action(self.args("x", confirm=True, **values))
            self.assertEqual(caught.exception.code, "stack_owner_unknown")
            self.assertIn("--owner alice", str(caught.exception))
            execute.assert_not_called()

    def test_down_refuses_a_stack_that_cleanup_is_removing(self):
        from sandbox.hosting import destroy
        self.created_stack()
        store = hoststore.Store(self.remote_home)
        with store.lock():
            store.write(dataclasses.replace(
                store.load()[0]["sandbox-host-xspeed-hub-demo-sandbox"], state="reaping",
                reap_run=hoststore.ReapInfo("run1", "2026-12-20T00:00:00Z", "expired"),
                extra={hoststore.REAP_ERROR: "network n1 has active endpoints"}))
        for in_server_job in (False, True):
            for force in (False, True):
                with self.subTest(in_server_job=in_server_job, force=force), \
                        patch.object(host_stack, "_in_server_job", return_value=in_server_job), \
                        patch.object(destroy, "execute") as execute, \
                        self.assertRaises(host_stack.StackCommandError) as caught:
                    host_stack._down(self.args("down", confirm=True, force_owner=force))
                self.assertEqual(caught.exception.code, "stack_reaping")
                self.assertIn("nightly cleanup retries it", str(caught.exception))
                self.assertIn("network n1 has active endpoints", str(caught.exception))
                execute.assert_not_called()
        self.assertEqual(len(self.remote_records()), 1)

    def test_a_stack_without_a_lifetime_record_still_has_its_owner(self):
        from sandbox.hosting import destroy
        self.created_stack()
        store = hoststore.Store(self.remote_home)
        with store.lock():
            store.delete("sandbox-host-xspeed-hub-demo-sandbox")
        self.assertEqual(self.remote_records(), {})
        self.owner = dict(OWNER_B)
        with self.server_job(), patch.object(destroy, "execute") as execute, \
                self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._down(self.args("down", confirm=True))
        self.assertEqual(caught.exception.code, "stack_not_owner")
        execute.assert_not_called()
        self.owner = dict(OWNER_A)
        with self.server_job(), patch.object(
                destroy, "execute", side_effect=self.destroyed({"state": "destroyed"})) as execute:
            host_stack._down(self.args("down", confirm=True))
        execute.assert_called_once()

    def test_list_shows_every_controllers_stacks(self):
        with patch.object(host_stack, "_submit", return_value="job-1"):
            host_stack._up(self.args("up", confirm=True))
        self.second_controller()
        with patch.object(host_stack, "_submit", return_value="job-1"):
            host_stack._up(self.args("up", confirm=True, name="other"))
        listed = host_stack._list(self.args("list", name=None))
        rows = {row["slug"]: row for row in listed["stacks"]}
        self.assertEqual(set(rows), {"demo", "other"})
        self.assertEqual(rows["demo"]["owner"]["label"], "alice")
        self.assertEqual(rows["demo"]["schema_version"], 1)
        self.assertFalse(rows["demo"]["mine"])
        self.assertTrue(rows["other"]["mine"])
        self.assertEqual(rows["demo"]["remote_record"], "present")

    def test_failed_worktree_releases_a_fresh_claim(self):
        with patch.object(host_stack, "_add_worktree", side_effect=RuntimeError("git worktree add failed")), \
                self.assertRaises(RuntimeError):
            host_stack._up(self.args("up", confirm=True))
        self.assertEqual(self.remote_records(), {})

    def test_slug_on_another_remote_is_refused(self):
        with patch.object(host_stack, "_submit", return_value="job-1"):
            host_stack._up(self.args("up", confirm=True))
        with self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._up(self.args("up", plan=True, remote="r2"))
        self.assertEqual(caught.exception.code, "stack_slug_in_use")


class HostDispatchTests(unittest.TestCase):
    def test_stack_actions_dispatch_and_image_mixups_are_refused(self):
        with patch("sandbox.commands.host_stack.cmd_host_stack") as handler:
            hosting_cmd.cmd_host({}, SimpleNamespace(action="stack", image_action="list", remote="r", json=True))
        self.assertEqual(handler.call_args.args[0].stack_action, "list")
        for action, sub in (("image", "up"), ("stack", "status"), ("stack", None)):
            with self.subTest(action=action, sub=sub), self.assertRaises(SystemExit):
                hosting_cmd.cmd_host({}, SimpleNamespace(action=action, image_action=sub, remote="r", json=True))

    def test_cli_parses_stack_up(self):
        import json
        import sys
        from contextlib import redirect_stdout
        from io import StringIO
        import sandbox.cli as cli
        argv = ["sb", "host", "stack", "up", "--template", "/t/sandbox.hosting.yml", "--name", "demo",
                "--ref", "stack/demo", "--port", "mailpit=8025", "--remote", "r", "--plan", "--json"]
        seen = []
        forbidden = AssertionError("compatibility writer reached host stack")
        with patch.object(sys, "argv", argv), redirect_stdout(StringIO()), \
                patch.object(cli, "load_config", return_value={}), \
                patch.object(cli, "resolve_instances", return_value={}), \
                patch.object(cli, "_cwd_instance", return_value=None), \
                patch.object(cli, "_core", return_value=SimpleNamespace(registry_all=lambda: {})), \
                patch("sandbox.commands.migrate.maybe_auto_migrate", side_effect=forbidden), \
                patch("sandbox.commands.migrate.finalize_auto_migration", side_effect=forbidden), \
                patch.object(cli, "write_compose_files", side_effect=forbidden), \
                patch.object(cli, "write_env_for_compose", side_effect=forbidden), \
                patch("sandbox.commands.host_stack.cmd_host_stack", side_effect=seen.append):
            try:
                cli.main()
            except SystemExit as exc:
                self.assertIn(exc.code, (0, None))
        self.assertEqual(len(seen), 1)
        args = seen[0]
        self.assertEqual((args.action, args.stack_action, args.port, args.plan, args.name, args.ref),
                         ("stack", "up", ["mailpit=8025"], True, "demo", "stack/demo"))


class PersonalStackCredentialScopeCompatibilityTests(unittest.TestCase):
    """Exercise legacy callers with intended state/store boundaries mocked."""

    def test_default_and_explicit_scope_keep_remote_stack_listing_contract(self):
        from unittest.mock import Mock
        results = []
        for scope in (None, "personal-local"):
            args = SimpleNamespace(remote="fixture-personal-remote")
            if scope is not None:
                args.credential_scope = scope
            entry = {"fixture": "remote-entry"}
            store = Mock()
            store.list.return_value = {"records": [], "policy": {"total": 3}}
            with patch.object(host_stack, "_entry", return_value=entry) as lookup, \
                    patch.object(stack_registry, "read", return_value={"stacks": {}}) as read, \
                    patch.object(host_stack, "_store", return_value=store) as make_store:
                result = host_stack._list(args)
            lookup.assert_called_once_with("fixture-personal-remote")
            read.assert_called_once_with()
            make_store.assert_called_once_with(entry, None)
            store.list.assert_called_once_with()
            self.assertEqual(result, {"ok": True, "action": "stack-list", "remote": "fixture-personal-remote",
                                      "stacks": [], "targets": [], "unclassified": [], "invalid": [],
                                      "policy": {"total": 3}})
            results.append(result)
        self.assertEqual(results[0], results[1])

    def test_personal_missing_provider_and_generated_keys_keep_different_outcomes(self):
        validated = {"secrets": {"required": {"TOKEN": "PROVIDER_TOKEN"},
                                 "generated": {"PASSWORD": "GENERATED_PASSWORD"}}}
        # The real secret-status boundary is synthetic. No provider or native store is read.
        for missing, generate, message in ((["PROVIDER_TOKEN", "GENERATED_PASSWORD"], True, "required hosting secrets"),
                                           (["GENERATED_PASSWORD"], False, "generated hosting secrets")):
            with self.subTest(missing=missing, generate=generate), \
                    patch.object(hosting_cmd, "_secret_status", return_value=({}, missing)) as status, \
                    patch.object(hosting_cmd.personal_secrets, "generate_secret") as generator, \
                    patch.object(hosting_cmd.personal_secrets, "write_secret") as writer:
                with self.assertRaisesRegex(host_stack.StackCommandError, message):
                    host_stack._secrets_gate(validated, generate=generate, confirm=True)
                status.assert_called_once_with(validated)
                generator.assert_not_called()
                writer.assert_not_called()
        with patch.object(hosting_cmd, "_secret_status", return_value=({}, ["GENERATED_PASSWORD"])) as status, \
                patch.object(hosting_cmd.personal_secrets, "generate_secret", return_value="synthetic-generated-value") as generator, \
                patch.object(hosting_cmd.personal_secrets, "write_secret") as writer:
            self.assertEqual(host_stack._secrets_gate(validated, generate=True, confirm=True), [])
            status.assert_called_once_with(validated)
            generator.assert_called_once_with()
            writer.assert_called_once_with("GENERATED_PASSWORD", "synthetic-generated-value")
        # Planning still reports missing names without generation, even when requested.
        with patch.object(hosting_cmd, "_secret_status", return_value=({}, ["GENERATED_PASSWORD"])), \
                patch.object(hosting_cmd.personal_secrets, "generate_secret") as generator:
            self.assertEqual(host_stack._secrets_gate(validated, generate=True, confirm=False), ["GENERATED_PASSWORD"])
            generator.assert_not_called()

if __name__ == "__main__":
    unittest.main()
