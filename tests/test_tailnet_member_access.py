import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mcp" / "wp-server"))
import tailnet_access as access  # noqa: E402

try:
    import starlette  # noqa: F401
    import httpx  # noqa: F401
    HAS_STARLETTE = True
except ImportError:
    HAS_STARLETTE = False

MEMBER = "100.64.0.5"
TOKEN = "control-token-sentinel"
WHOIS = json.dumps({"UserProfile": {"LoginName": "teammate@example.test"},
                    "Node": {"ComputedName": "laptop"}})


class FakeRun:
    def __init__(self, stdout=WHOIS, returncode=0):
        self.stdout, self.returncode, self.calls = stdout, returncode, 0

    def __call__(self, argv, **kwargs):
        self.calls += 1
        return SimpleNamespace(stdout=self.stdout, returncode=self.returncode)


class Home(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.file = self.home / "runtime" / "control-access.json"

    def switch(self, value=True, mode=0o600, content=None):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text(content if content is not None else json.dumps({"tailnet_members": value}))
        os.chmod(self.file, mode)


class MemberAccessTest(Home):
    def test_on_unless_the_owner_turned_it_off(self):
        members = access.MemberAccess(self.home)
        self.assertTrue(members.enabled())
        self.switch(False)
        self.assertFalse(members.enabled())

    def test_a_change_takes_effect_without_a_restart(self):
        members = access.MemberAccess(self.home)
        self.switch(False)
        self.assertFalse(members.enabled())
        self.switch(True)
        self.assertTrue(members.enabled())

    def test_anything_unexpected_means_off(self):
        cases = {"writable by others": dict(mode=0o666), "not JSON": dict(content="yes"),
                 "not an object": dict(content="[true]"), "a truthy string": dict(content='{"tailnet_members": "true"}')}
        for label, kwargs in cases.items():
            with self.subTest(label):
                self.switch(**kwargs)
                self.assertFalse(access.MemberAccess(self.home).enabled())

    def test_a_symlink_is_not_followed(self):
        target = self.home / "elsewhere.json"
        target.write_text(json.dumps({"tailnet_members": True}))
        os.chmod(target, 0o600)
        self.file.parent.mkdir(parents=True)
        self.file.symlink_to(target)
        self.assertFalse(access.MemberAccess(self.home).enabled())


class ControlGateTest(Home):
    def gate(self, run=None, members=True):
        return access.ControlGate(TOKEN, access.MemberAccess(self.home) if members else None,
                                  access.Whois(run=run or FakeRun()))

    def admit(self, gate, authorization=None, peer=MEMBER):
        import asyncio
        return asyncio.run(gate.admit(authorization, peer))

    def test_the_token_always_works_and_never_needs_a_lookup(self):
        run = FakeRun()
        self.assertEqual(self.admit(self.gate(run), f"Bearer {TOKEN}"), {"via": "token"})
        self.assertEqual(run.calls, 0)

    def test_a_tailnet_member_is_admitted_unless_the_owner_turned_it_off(self):
        gate = self.gate()
        self.assertEqual(self.admit(gate), {"via": "tailnet", "login": "teammate@example.test",
                                            "node": "laptop"})
        self.switch(False)
        self.assertIsNone(self.admit(gate))

    def test_a_wrong_token_from_a_member_still_gets_member_access(self):
        self.switch(True)
        self.assertEqual(self.admit(self.gate(), "Bearer wrong")["via"], "tailnet")

    def test_an_address_tailscale_cannot_resolve_is_refused(self):
        self.switch(True)
        for run in (FakeRun(returncode=1), FakeRun(stdout="{}"), FakeRun(stdout="not json")):
            with self.subTest(run=run.stdout):
                self.assertIsNone(self.admit(self.gate(run)))

    def test_peers_outside_the_tailnet_are_refused_without_a_lookup(self):
        self.switch(True)
        run = FakeRun()
        gate = self.gate(run)
        for peer in ("203.0.113.7", "127.0.0.1", None, "nonsense"):
            with self.subTest(peer=peer):
                self.assertIsNone(self.admit(gate, peer=peer))
        self.assertEqual(run.calls, 0)

    def test_without_member_access_only_the_token_works(self):
        self.switch(True)
        gate = self.gate(members=False)
        self.assertIsNone(self.admit(gate))
        self.assertEqual(self.admit(gate, f"Bearer {TOKEN}"), {"via": "token"})


class BrowserRefusalTest(unittest.TestCase):
    """A tailnet member needs no token, so a web page on a member's machine
    could post to the control service. The Host, Origin and Content-Type
    rules FastMCP keeps for /mcp now cover every route."""

    HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*", "100.64.0.9:*"]
    ORIGINS = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*", "http://100.64.0.9:*"]

    def refusal(self, method="POST", extra=(), **headers):
        headers = {"host": "100.64.0.9:9174", "content-type": "application/json", **headers}
        items = [(k, v) for k, v in headers.items() if v is not None] + list(extra)
        return access.browser_refusal(method, items, self.HOSTS, self.ORIGINS)

    def test_what_the_cli_and_mcp_clients_send_is_accepted(self):
        self.assertIsNone(self.refusal())
        self.assertIsNone(self.refusal(**{"content-type": "application/json; charset=utf-8"}))
        self.assertIsNone(self.refusal("GET", **{"content-type": None}))
        self.assertIsNone(self.refusal(origin="http://100.64.0.9:9174"))
        self.assertIsNone(self.refusal(host="127.0.0.1:9174"))

    def test_a_cross_site_form_or_text_post_is_refused(self):
        for content_type in ("text/plain", "application/x-www-form-urlencoded",
                             "multipart/form-data; boundary=x", "application/jsonx",
                             "application/json-patch+json", "text/plain; application/json", None):
            with self.subTest(content_type=content_type):
                self.assertEqual(self.refusal(**{"content-type": content_type})[0], 400)

    def test_another_origin_is_refused(self):
        for origin in ("http://evil.example", "http://100.64.0.9.evil.example:9174", "null", ""):
            with self.subTest(origin=origin):
                self.assertEqual(self.refusal(origin=origin)[0], 403)

    def test_a_repeated_host_origin_or_content_type_is_refused(self):
        for name, value in (("Host", "evil.example:9174"), ("host", "100.64.0.9:9174"),
                            ("Content-Type", "text/plain"), ("Origin", "http://100.64.0.9:9174")):
            with self.subTest(name=name):
                extra = [(name, value)] + ([("origin", "http://100.64.0.9:9174")]
                                           if name == "Origin" else [])
                self.assertEqual(self.refusal(extra=extra)[0], 400)

    def test_a_rebound_or_missing_host_is_refused(self):
        for host in ("evil.example:9174", "evil.example", "100.64.0.9.evil.example:9174", "", None):
            with self.subTest(host=host):
                self.assertEqual(self.refusal("GET", host=host)[0], 421)


@unittest.skipUnless(HAS_STARLETTE, "needs starlette and httpx")
class ServerWiringTest(Home):
    def app(self, bind="100.64.0.9"):
        import server
        with mock.patch.dict(os.environ, {"SANDBOX_HOME": str(self.home)}), \
                mock.patch("uvicorn.run") as run:
            server._run_streamable_http(bind, 9174, TOKEN)
        return run.call_args.args[0]

    def get(self, app, *, peer=MEMBER, token=None):
        from starlette.testclient import TestClient
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        with mock.patch.object(access.Whois, "_resolve",
                               return_value={"login": "teammate@example.test", "node": "laptop",
                                             "reason": None}), \
                mock.patch("server._hosted_inventory_snapshot",
                           return_value={"ok": True, "inventory_schema": 1, "transport": "control"}):
            return TestClient(app, client=(peer, 50000)).get(
                "/inventory", headers={**headers, "Host": "100.64.0.9:9174"})

    def test_a_member_reaches_the_control_service_unless_turned_off(self):
        app = self.app()
        self.assertEqual(self.get(app).status_code, 200)
        self.switch(False)
        self.assertEqual(self.get(app).status_code, 401)

    def test_the_owner_token_still_works(self):
        self.assertEqual(self.get(self.app(), token=TOKEN).status_code, 200)

    def request(self, app, method, path, *, peer=MEMBER, headers=None, body=b"{}"):
        from starlette.testclient import TestClient
        self.calls = []
        with mock.patch.object(access.Whois, "_resolve",
                               return_value={"login": "teammate@example.test", "node": "laptop",
                                             "reason": None}), \
                mock.patch("server._resource_contract",
                           side_effect=lambda payload: self.calls.append(payload)
                           or {"resource_schema": 1, "transport": "control", "result": {}}), \
                mock.patch("server._remote_wp_contract",
                           side_effect=lambda payload: self.calls.append(payload) or {"ok": True}), \
                mock.patch("sandbox.services.host_identity.machine_identity", return_value="c" * 24), \
                mock.patch("sandbox.remote_runtime.job_read.serve",
                           side_effect=self.job_read), \
                mock.patch("server._hosted_inventory_snapshot",
                           return_value={"ok": True, "inventory_schema": 1, "transport": "control"}):
            client = TestClient(app, client=(peer, 50000))
            if method == "GET":
                return client.get(path, headers=headers or {})
            return client.post(path, content=body, headers=headers or {})

    async def job_read(self, payload, **identity):
        self.calls.append(payload)
        return {"ok": True, **{name: str(value) for name, value in identity.items()}}

    def test_a_job_read_needs_the_same_admission_as_the_job_tools(self):
        app = self.app()
        headers = {"Host": "100.64.0.9:9174", "Content-Type": "application/json"}
        read = self.request(app, "POST", "/job-read", headers=headers, body=b'{"argv":[]}')
        self.assertEqual((read.status_code, self.calls), (200, [{"argv": []}]))
        self.assertEqual(read.json()["target_identity"], "c" * 24)
        self.assertEqual(read.json()["home"], str(self.home))
        self.assertEqual(self.request(app, "POST", "/job-read", headers=headers,
                                      body=b"{").status_code, 400)
        self.assertEqual(self.request(app, "POST", "/job-read", headers=headers,
                                      body=b" " * 70000).status_code, 413)
        self.switch(False)
        self.assertEqual(self.request(app, "POST", "/job-read", headers=headers).status_code, 401)
        self.assertEqual(self.calls, [])

    def test_a_web_page_cannot_post_to_resources_without_a_token(self):
        app = self.app()
        own = {"Host": "100.64.0.9:9174"}
        attacks = {
            "text/plain, no preflight": {**own, "Content-Type": "text/plain"},
            "form post": {**own, "Content-Type": "application/x-www-form-urlencoded"},
            "foreign origin": {**own, "Content-Type": "application/json",
                               "Origin": "http://evil.example"},
            "DNS rebinding": {"Host": "evil.example:9174", "Content-Type": "application/json"},
        }
        attacks["repeated Content-Type"] = [("Host", "100.64.0.9:9174"),
                                            ("Content-Type", "application/json"),
                                            ("Content-Type", "text/plain")]
        for label, headers in attacks.items():
            for path in ("/resources", "/wp-cli", "/job-read"):
                with self.subTest(label, path=path):
                    response = self.request(app, "POST", path, headers=headers,
                                            body=b'{"action":"remove","kind":"worktree","locator":"/x"}')
                    self.assertIn(response.status_code, {400, 403, 421})
                    self.assertEqual(self.calls, [])
        for path in ("/diagnostics", "/inventory"):
            with self.subTest(path=path):
                response = self.request(app, "GET", path, headers={"Host": "evil.example:9174"})
                self.assertEqual(response.status_code, 421)

    def test_the_cli_still_reaches_every_route(self):
        app = self.app()
        json_headers = {"Host": "100.64.0.9:9174", "Content-Type": "application/json"}
        member = self.request(app, "POST", "/resources", headers=json_headers,
                              body=b'{"action":"observe"}')
        self.assertEqual(member.status_code, 200)
        self.assertEqual(self.calls, [{"action": "observe"}])
        owner = self.request(app, "POST", "/resources", peer="203.0.113.7",
                             headers={**json_headers, "Authorization": f"Bearer {TOKEN}"},
                             body=b'{"action":"observe"}')
        self.assertEqual(owner.status_code, 200)
        self.assertEqual(self.request(app, "GET", "/inventory",
                                      headers={"Host": "100.64.0.9:9174"}).status_code, 200)
        wp_cli = self.request(app, "POST", "/wp-cli", headers=json_headers, body=b'{"argv":[]}')
        self.assertEqual(wp_cli.status_code, 200)
        self.assertEqual(self.calls, [{"argv": []}])

    def test_a_public_https_service_accepts_its_public_host(self):
        import server
        with mock.patch.dict(os.environ, {"SANDBOX_HOME": str(self.home)}), \
                mock.patch("uvicorn.run") as run:
            server._run_streamable_http("127.0.0.1", 9174, TOKEN, "https://control.example.test")
        app = run.call_args.args[0]
        headers = {"Host": "control.example.test", "Content-Type": "application/json",
                   "Authorization": f"Bearer {TOKEN}"}
        self.assertEqual(self.request(app, "POST", "/resources", peer="127.0.0.1",
                                      headers=headers, body=b'{"action":"observe"}').status_code, 200)
        self.assertEqual(self.request(app, "POST", "/resources", peer="127.0.0.1",
                                      headers={**headers, "Host": "evil.example"}).status_code, 421)

    def test_a_public_https_service_never_admits_without_the_token(self):
        self.switch(True)
        app = self.app(bind="127.0.0.1")
        self.assertEqual(self.get(app, peer="127.0.0.1").status_code, 401)


if __name__ == "__main__":
    unittest.main()
