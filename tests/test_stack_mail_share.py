"""Whole-stack share unlocking Mailpit inbox and vouched site access like tailnet users."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sandbox.hosting import login_service as login  # noqa: E402
from sandbox.hosting import share  # noqa: E402
from sandbox.hosting.login_service import runtime  # noqa: E402
from sandbox.hosting.share import stack_page  # noqa: E402
from tests.test_host_share import _environment, _share, _validate  # noqa: E402
from tests.test_login_service_runtime import _Fake, _serve, _Upstream  # noqa: E402

GATE = "share-demo.dev.example.test"
HUB = "hub-demo.dev.example.test"
VOUCH_KEY = "vouch-secret-for-full-stack-share-tests-0123456789"


class MailpitCoverageAndDeclarationTests(unittest.TestCase):
    def test_mailpit_background_service_wires_mail_upstream_and_clears_inbox_uncovered(self):
        env = _environment(_share(private=False))
        env["compose"]["background_services"] = ["db", "mailpit"]
        validated = _validate(env)
        declaration = validated["login_service"]
        share_entry = declaration["entries"]["share"]
        self.assertEqual(share_entry.get("mail_upstream"), "http://mailpit:8025")
        self.assertEqual(share_entry.get("mail_path"), "/mail/")
        self.assertIn("mailpit", login.site_upstream_services(declaration))
        self.assertIn("mailpit", login.preflight_upstreams(declaration, validated["compose"]["service"]))
        # Coverage accepts mailpit on the share gate without requiring share.inbox_sign_in.
        ctx = stack_page.TargetContext(
            remote="xspeed-dev", slug="store-notice", validated=validated, declaration=declaration,
            record={"slug": "store-notice", "hostnames": ["site.dev.example.test"], "ports": {"mailpit": 18163}},
            commit="a" * 40, state="serving",
        )
        result = stack_page.coverage(ctx)
        self.assertEqual(result.gaps, ())
        prepared = stack_page.build_v2(ctx)
        self.assertIsNone(prepared["inbox"])
        record = stack_page.gate_record(prepared, "share", "l-" + "a" * 12)
        self.assertTrue(stack_page.valid_stack_v2(record))

    def test_ports_mailpit_without_mail_upstream_or_inbox_sign_in_still_reports_inbox_uncovered(self):
        env = _environment(_share())
        validated = _validate(env)
        declaration = validated["login_service"]
        self.assertNotIn("mail_upstream", declaration["entries"]["share"])
        ctx = stack_page.TargetContext(
            remote="xspeed-dev", slug="legacy", validated=validated, declaration=declaration,
            record={"slug": "legacy", "hostnames": ["site.dev.example.test"], "ports": {"mailpit": 18163}},
        )
        self.assertIn("inbox_uncovered", {gap.code for gap in stack_page.coverage(ctx).gaps})

    def test_native_target_does_not_add_compose_mailpit_upstream(self):
        declaration = login.parse_declaration(
            None,
            routes=[{"hostname": "site.dev.example.test", "mode": "serve", "primary": True},
                    {"hostname": GATE, "mode": "serve", "primary": False}],
            compose={"service": "edge", "container_port": 8080, "background_services": ["mailpit"]},
            secrets={"required": {}, "generated": {}},
            share=_share(hostname=GATE),
            runtime_kind=login.RUNTIME_NATIVE,
        )
        self.assertNotIn("mail_upstream", declaration["entries"]["share"])


class FullStackShareRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.state_dir = Path(self.directory.name)

        self.site_store = {"requests": []}
        self.site_upstream = _Fake(("127.0.0.1", 0), _Upstream)
        self.site_upstream.store = self.site_store
        _serve(self.site_upstream)
        self.addCleanup(self.site_upstream.server_close)
        self.addCleanup(self.site_upstream.shutdown)

        self.mail_store = {"requests": []}
        self.mail_upstream = _Fake(("127.0.0.1", 0), _Upstream)
        self.mail_upstream.store = self.mail_store
        _serve(self.mail_upstream)
        self.addCleanup(self.mail_upstream.server_close)
        self.addCleanup(self.mail_upstream.shutdown)

        self.logs = []
        self.now = time.time()
        self.config = {
            "enabled_until_epoch": int(self.now) + 40 * 86400,
            "session_ttl_seconds": 43200,
            "capture": None,
            "vouch": True,
            "panel_share": {"agent_mint": True},
            "allowed_host_suffixes": ["dev.example.test"],
            "entries": {
                "share": {
                    "mode": "site_gate", "requires_email": False, "hostname": GATE,
                    "path": "/__sandbox/share/share", "ttl_seconds": 900,
                    "upstream": f"http://127.0.0.1:{self.site_upstream.server_address[1]}",
                    "mail_upstream": f"http://127.0.0.1:{self.mail_upstream.server_address[1]}",
                    "mail_path": "/mail/",
                    "landing_path": "/",
                },
            },
        }
        self.public, self.health = runtime.create_servers(
            self.config, "", self.state_dir, clock=lambda: self.now, log=self.logs.append,
            public_address=("127.0.0.1", 0), health_address=("127.0.0.1", 0), vouch_key=VOUCH_KEY,
        )
        _serve(self.public)
        self.addCleanup(self.public.server_close)
        self.addCleanup(self.public.shutdown)
        self.addCleanup(self.health.server_close)

    def manage(self, *argv, stdin=""):
        out = io.StringIO()
        code = runtime.manage(self.config, list(argv), self.state_dir, stdin=io.StringIO(stdin),
                              stdout=out, clock=lambda: self.now)
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def request(self, method, path, body=b"", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.public.server_address[1], timeout=10)
        try:
            hdrs = {"Host": GATE, **(headers or {})}
            conn.request(method, path, body=body, headers=hdrs)
            response = conn.getresponse()
            return response, response.read()
        finally:
            conn.close()

    def mint_and_open(self, *, kind="stack", scope=share.STACK_PAGE_PATH, ttl=3600):
        req = share.LinkRequest("share", kind, scope, ttl, None)
        minted = share.mint(req, now=self.now, ends_at=self.config["enabled_until_epoch"])
        stack = None
        if kind == "stack":
            stack = {
                "schema": stack_page.STACK_SCHEMA_V2, "entry": "share", "link": minted.link_id,
                "title": "store-notice",
                "hosts": [{"hostname": HUB, "role": "hub", "probe": "internal",
                           "commit": "a" * 40, "state": "serving", "access": "open"}],
                "notes": [], "wordpress": None, "sign_in": [], "inbox": None, "companions": [],
            }
        reply = self.manage("mint", "share", stdin=json.dumps(
            {"link": share.link_record(req, minted), "stack": stack}))
        self.assertTrue(reply["ok"], reply)
        form = f"token={minted.token}".encode()
        resp, _ = self.request("POST", "/s/", body=form,
                               headers={"Content-Type": "application/x-www-form-urlencoded",
                                        "Origin": f"https://{GATE}"})
        self.assertEqual(resp.status, 303)
        cookie = resp.getheader("Set-Cookie").split(";", 1)[0]
        return cookie, minted.link_id, resp.getheader("Location")

    def test_whole_stack_link_unlocks_stack_page_mailpit_and_vouched_site_until_revoked(self):
        # Anonymous requests to all routes answer 404.
        for path in ("/", "/mail", "/mail/", "/mail/api/v1/messages", share.STACK_PAGE_PATH):
            self.assertEqual(self.request("GET", path)[0].status, 404, path)

        cookie, link_id, location = self.mint_and_open(kind="stack", scope=share.STACK_PAGE_PATH)
        self.assertEqual(location, share.STACK_PAGE_PATH)

        # Stack page links to both the vouched site and Mailpit inbox (no read-only label).
        with patch.object(runtime, "_probe", return_value="up"):
            resp, body = self.request("GET", share.STACK_PAGE_PATH, headers={"Cookie": cookie})
        self.assertEqual(resp.status, 200)
        text = body.decode()
        self.assertIn('href="/"', text)
        self.assertIn("Open shared site", text)
        self.assertIn('href="/mail/"', text)
        self.assertIn("Open inbox", text)
        self.assertNotIn("read-only", text.lower())

        # /mail redirects to /mail/.
        resp, _ = self.request("GET", "/mail", headers={"Cookie": cookie})
        self.assertEqual((resp.status, resp.getheader("Location")), (303, "/mail/"))

        # Mailpit receives regular GET, POST, and DELETE without vouch header or gate cookie.
        for method, path, body_bytes in (
            ("GET", "/mail/", b""),
            ("GET", "/mail/api/v1/messages?limit=50", b""),
            ("POST", "/mail/api/v1/send", b'{"to":"a@b.test"}'),
            ("DELETE", "/mail/api/v1/messages", b'{"ids":["1"]}'),
        ):
            resp, _ = self.request(method, path, body=body_bytes, headers={
                "Cookie": f"{cookie}; mp_pref=dark",
                runtime.VOUCH_HEADER: "forged",
            })
            self.assertEqual(resp.status, 200, (method, path))
        self.assertEqual(
            [(r["method"], r["path"]) for r in self.mail_store["requests"]],
            [("GET", "/mail/"), ("GET", "/mail/api/v1/messages?limit=50"),
             ("POST", "/mail/api/v1/send"), ("DELETE", "/mail/api/v1/messages")],
        )
        for req in self.mail_store["requests"]:
            lowered = {k.lower(): v for k, v in req["headers"]}
            self.assertNotIn(runtime.VOUCH_HEADER.lower(), lowered)
            self.assertNotIn(runtime.SHARE_COOKIE, lowered.get("cookie", ""))
            self.assertIn("mp_pref=dark", lowered.get("cookie", ""))

        # Vouched upstream site (staff console) unlocks with scope "/" HMAC stamp.
        resp, _ = self.request("GET", "/api/staff", headers={"Cookie": cookie})
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(self.site_store["requests"]), 1)
        vouch = {k.lower(): v for k, v in self.site_store["requests"][0]["headers"]}[runtime.VOUCH_HEADER.lower()]
        fields = vouch.split(" ")
        self.assertEqual(len(fields), 9)
        self.assertEqual((fields[0], fields[1], fields[2], fields[4], fields[5]), ("v1", GATE, "share", link_id, "/"))
        expected_mac = hmac.new(VOUCH_KEY.encode(), vouch.rsplit(" ", 1)[0].encode(), hashlib.sha256).hexdigest()
        self.assertEqual(fields[8], expected_mac)

        # Reserved /__sandbox/* paths are never forwarded to upstream.
        self.assertEqual(self.request("GET", "/__sandbox/stackx", headers={"Cookie": cookie})[0].status, 404)

        # Revoking the stack link immediately ends access to stack page, Mailpit, and vouched site.
        revoked = self.manage("revoke", "share", link_id)
        self.assertTrue(revoked["ok"])
        for path in (share.STACK_PAGE_PATH, "/mail", "/mail/", "/mail/api/v1/messages", "/", "/api/staff"):
            self.assertEqual(self.request("GET", path, headers={"Cookie": cookie})[0].status, 404, path)

    def test_whole_stack_link_expiry_ends_mailpit_and_vouched_site_access(self):
        cookie, _link_id, _ = self.mint_and_open(kind="stack", scope=share.STACK_PAGE_PATH, ttl=120)
        self.assertEqual(self.request("GET", "/mail/", headers={"Cookie": cookie})[0].status, 200)
        self.assertEqual(self.request("GET", "/", headers={"Cookie": cookie})[0].status, 200)
        self.now += 121
        for path in (share.STACK_PAGE_PATH, "/mail/", "/"):
            self.assertEqual(self.request("GET", path, headers={"Cookie": cookie})[0].status, 404, path)

    def test_site_share_scope_rules_for_mailpit(self):
        # Whole-site share unlocks both / and /mail/.
        whole_cookie, _, _ = self.mint_and_open(kind="site", scope="/")
        self.assertEqual(self.request("GET", "/mail/", headers={"Cookie": whole_cookie})[0].status, 200)
        self.assertEqual(self.request("GET", "/", headers={"Cookie": whole_cookie})[0].status, 200)

        # /mail/ scoped share redirects to /mail/, unlocks /mail/, and refuses /.
        mail_cookie, _, loc = self.mint_and_open(kind="site", scope="/mail/")
        self.assertEqual(loc, "/mail/")
        self.assertEqual(self.request("GET", "/mail/", headers={"Cookie": mail_cookie})[0].status, 200)
        self.assertEqual(self.request("GET", "/", headers={"Cookie": mail_cookie})[0].status, 404)

        # Narrow path share cannot reach /mail/.
        narrow_cookie, _, _ = self.mint_and_open(kind="site", scope="/designs/")
        self.assertEqual(self.request("GET", "/mail/", headers={"Cookie": narrow_cookie})[0].status, 404)
        self.assertEqual(self.request("GET", "/mail", headers={"Cookie": narrow_cookie})[0].status, 404)


if __name__ == "__main__":
    unittest.main()
