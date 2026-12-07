"""wordpress-plugin-rules-v1: an operator-granted nginx authority for plugin rules.

The fixture is the unified block generated for Phase 5's separate-tablet
Cloudflare cell, including the static cache, hit log and image negotiation.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sandbox.server_config.policy import (
    PLUGIN_RULES_AUTHORITY,
    access_log_paths,
    validate_authority,
    validate_fragment_bytes,
    validate_plugin_rules_authority,
)


XSPEED_UNIFIED = (Path(__file__).parent / "fixtures/server_config/nginx/xspeed-phase5.conf").read_text()


GRANTED = frozenset({"wordpress-cache-v1", PLUGIN_RULES_AUTHORITY})


def _check(text: str) -> dict:
    return validate_authority(
        text, authority=PLUGIN_RULES_AUTHORITY, server_type="nginx", enabled_authorities=GRANTED,
    )


class PluginRulesAuthorityTests(unittest.TestCase):
    def test_exact_xspeed_unified_block_is_accepted(self):
        validate_fragment_bytes(XSPEED_UNIFIED.encode("utf-8"))
        result = _check(XSPEED_UNIFIED)
        self.assertEqual(result["authority"], PLUGIN_RULES_AUTHORITY)
        self.assertTrue(result["checks_digest"].startswith("sha256:"))

    def test_the_cache_authority_still_refuses_the_same_block(self):
        with self.assertRaises(ValueError):
            validate_authority(
                XSPEED_UNIFIED, authority="wordpress-cache-v1", server_type="nginx",
                cache_status_header="X-XSpeed-Cache", enabled_authorities=GRANTED,
            )

    def test_condition_spacing_variants(self):
        for text in (
            "if ($args) { set $a b; }",
            "if ( $args ) { set $a b; }",
            "if ( $request_method != GET ) { set $a b; }",
            "if (!-f $document_root/wp-content/cache/x/$uri/index.html) { set $a b; }",
        ):
            with self.subTest(text=text):
                _check(text)
        for text in ("if $args { set $a b; }", "if () { set $a b; }", "if (-x /tmp) { set $a b; }"):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    _check(text)

    def test_refused_until_the_machine_grants_it(self):
        for enabled in (None, frozenset(), frozenset({"wordpress-cache-v1"})):
            with self.subTest(enabled=enabled):
                with self.assertRaisesRegex(ValueError, "authority_not_enabled"):
                    validate_authority(
                        XSPEED_UNIFIED, authority=PLUGIN_RULES_AUTHORITY, server_type="nginx",
                        enabled_authorities=enabled,
                    )
        with self.assertRaisesRegex(ValueError, "authority_unsupported"):
            validate_authority("set $a b;", authority="anything-v9", server_type="nginx",
                               enabled_authorities=GRANTED)

    def test_nginx_only(self):
        with self.assertRaisesRegex(ValueError, "server_unsupported"):
            validate_plugin_rules_authority("set $a b;", server_type="litespeed")

    def test_unsafe_rules_are_refused(self):
        cases = {
            "proxy": "location ^~ /wp-content/cache/x/ { proxy_pass http://example.test; }",
            "include": "include /etc/nginx/other.conf;",
            "redirect flag": "rewrite ^ /wp-content/cache/x/index.html redirect;",
            "return": "if ($args) { return 403; }",
            "root": "location ^~ /wp-content/cache/x/ { root /; }",
            "fastcgi": "location ~ \\.php$ { fastcgi_pass wp:9000; }",
            "php location": "location ~* \\.(php|html)$ { expires 1d; }",
            "admin location": "location ^~ /wp-admin/ { internal; }",
            "login rewrite": "rewrite ^ /wp-login.php last;",
            "rewrite outside wp-content": "rewrite ^ /index.php last;",
            "rewrite parent": "rewrite ^ /wp-content/cache/../../wp-config.php last;",
            "image rewrite changes path": r"rewrite ^(.*)$ $1.webp last;",
            "file test outside docroot": "if (!-f \"/etc/passwd\") { set $a b; }",
            "file test outside wp-content": "if (-f \"$document_root/wp-config.php\") { set $a b; }",
            "cookie header": "location ^~ /wp-content/cache/x/ { add_header Set-Cookie \"a=b\"; }",
            "variable header": "location ^~ /wp-content/cache/x/ { add_header X-Echo \"$http_cookie\"; }",
            "sandbox header": "location ^~ /wp-content/cache/x/ { add_header X-Sandbox-Share-Session \"1\"; }",
            "log outside uploads": "location ^~ /wp-content/cache/x/ { access_log /var/www/html/wp-config.php; }",
            "log not .log": "location ^~ /wp-content/cache/x/ { access_log /var/www/html/wp-content/uploads/a.php; }",
            "log variable": "location ^~ /wp-content/cache/x/ { access_log /var/www/html/wp-content/uploads/$host.log; }",
            "public cache directory": "location ^~ /wp-content/cache/x/ { expires 1d; }",
            "nested": "location ^~ /wp-content/cache/x/ { if ($args) { set $a b; } }",
            "if in location": "location ^~ /wp-content/cache/x/ { if ($args) { internal; } }",
            "server-level header": "add_header X-Example \"1\";",
            "listen": "listen 8080;",
            "url": "set $a \"https://example.test\";",
            "unbalanced": "if ($args) { set $a b;",
        }
        for label, text in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    _check(text)

    def test_access_log_paths_are_reported_for_the_validation_mount(self):
        self.assertEqual(
            access_log_paths(XSPEED_UNIFIED),
            ("/var/www/html/wp-content/uploads/xspeed/hits.log",),
        )
        self.assertEqual(access_log_paths("location ^~ /x/ { access_log off; }"), ())


class PluginRulesMachineGrantTests(unittest.TestCase):
    def test_grant_defaults_to_cache_only_and_rejects_unknown_names(self):
        from sandbox.config.manifest import apply_machine_config
        from sandbox.config.server_config import ServerConfigPolicyError, machine_enabled_authorities

        self.assertEqual(machine_enabled_authorities({}), frozenset({"wordpress-cache-v1"}))
        granted = {"server_config": {"authorities": [PLUGIN_RULES_AUTHORITY]}}
        self.assertEqual(machine_enabled_authorities(granted), GRANTED)
        self.assertEqual(
            apply_machine_config(granted)["server_config"]["authorities"], sorted(GRANTED),
        )
        for bad in ("wordpress-plugin-rules-v1", ["root-v1"], [1]):
            with self.subTest(bad=bad):
                with self.assertRaises(ServerConfigPolicyError):
                    machine_enabled_authorities({"server_config": {"authorities": bad}})

    def test_grant_reaches_the_nginx_adapter_and_fragment_authority_selects_the_policy(self):
        from sandbox.application.context import get_server_config_service
        from sandbox.server_config.models import ServerType
        from tests.server_config_fixtures import FIXED_INCARNATION, fragment

        candidate = fragment(
            server_type=ServerType.NGINX, content=XSPEED_UNIFIED.encode("utf-8"),
            authority=PLUGIN_RULES_AUTHORITY,
        )
        record = {"instance": "example", "server": "nginx", "instance_incarnation_id": FIXED_INCARNATION}
        with tempfile.TemporaryDirectory() as directory, patch(
            "sandbox_core.registry_find_instance", return_value=record,
        ):
            plain = get_server_config_service({}, "example", server_config_root=directory)
            with self.assertRaisesRegex(ValueError, "authority_not_enabled"):
                plain.adapter.policy(candidate, plain.instance_authority)
            granted = get_server_config_service(
                {"server_config": {"authorities": [PLUGIN_RULES_AUTHORITY]}},
                "example", server_config_root=directory,
            )
            result = granted.adapter.policy(candidate, granted.instance_authority)
            self.assertEqual(result.code, "authority_accepted")

    def test_litespeed_refuses_the_nginx_only_authority(self):
        from sandbox.server_config.adapters.openlitespeed import OpenLiteSpeedAdapter
        from sandbox.server_config.models import ServerType
        from tests.server_config_fixtures import fragment

        adapter = OpenLiteSpeedAdapter(enabled_authorities=GRANTED)
        candidate = fragment(
            server_type=ServerType.LITESPEED, content=b"rewrite {\n enable 1\n}\n",
            authority=PLUGIN_RULES_AUTHORITY,
        )
        with self.assertRaisesRegex(ValueError, "server_unsupported"):
            adapter.policy(candidate, None)


if __name__ == "__main__":
    unittest.main()
