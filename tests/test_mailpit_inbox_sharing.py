"""Isolated CLI, panel and gate fixtures for read-only Mailpit inbox links."""
from __future__ import annotations

import io
import json
import shlex
import sys
import tempfile
import time
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from http.client import HTTPResponse
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sandbox import cli
from sandbox.commands import host_share, ui_dash
from sandbox.hosting import login_service as login, owner_panel_gate, owner_panel_share, server_share, share
from sandbox.hosting.login_service import runtime
from sandbox.hosting.owner_share_record import target_digest
from sandbox.hosting.share import controller
from tests.test_host_share import _environment, _share, _validate


class MemorySocket:
    def __init__(self, raw):
        self.incoming = io.BytesIO(raw)
        self.outgoing = io.BytesIO()

    def makefile(self, *_args):
        return self.incoming

    def sendall(self, data):
        self.outgoing.write(data)


class InboxShareTests(unittest.TestCase):
    def setUp(self):
        env = _environment(_share())
        env["compose"]["background_services"] = ["mailpit"]
        self.validated = _validate(env)
        self.declaration = self.validated["login_service"]
        self.config = login.runtime_config(self.declaration, target_digest=target_digest(self.validated))
        self.host = self.config["entries"]["share"]["hostname"]
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = scratch.name
        self.now = time.time()
        self.gate = runtime.Gate(self.config, None, self.home, clock=lambda: self.now, log=Mock())

    def manage(self, *argv, record=None):
        out = io.StringIO()
        runtime.manage(self.config, argv, self.home, stdin=io.StringIO(json.dumps(record)),
                       stdout=out, clock=lambda: self.now)
        return json.loads(out.getvalue())

    def mint(self, request=None):
        request = request or share.mail_request()
        minted = share.mint(request, now=self.now, ends_at=self.config["enabled_until_epoch"])
        payload = {"link": share.link_record(request, minted), "stack": None}
        if request.kind == "mail":
            payload["config_digest"] = login.applied_config_digest(self.validated)
        with patch.object(runtime, "_mail_list_available", return_value=True):
            reply = self.manage("mint", request.entry, record=payload)
        self.assertTrue(reply["ok"], reply)
        return minted

    def request(self, method, path, *, cookie=None, form=None, extra=None):
        headers = {"Host": self.host, "Connection": "close", **(extra or {})}
        if cookie:
            headers["Cookie"] = cookie
        if form:
            headers.update({"Origin": f"https://{self.host}", "Content-Type": "application/x-www-form-urlencoded",
                            "Content-Length": str(len(form))})
        head = "".join(f"{key}: {value}\r\n" for key, value in headers.items())
        request = MemorySocket(f"{method} {path} HTTP/1.1\r\n{head}\r\n".encode() + (form or b""))
        runtime._PublicHandler(request, None, SimpleNamespace(gate=self.gate))
        response = HTTPResponse(MemorySocket(request.outgoing.getvalue()), method=method)
        response.begin()
        return response, response.read()

    def redeem(self, minted, cookie=None):
        response, _ = self.request("POST", "/s/", cookie=cookie, form=f"token={minted.token}".encode())
        self.assertEqual(response.status, 303)
        return response.getheader("Set-Cookie").split(";", 1)[0], response.getheader("Location")

    def test_mail_mint_requires_a_bounded_list_from_the_configured_upstream(self):
        request = share.mail_request()
        minted = share.mint(request, now=self.now, ends_at=self.config["enabled_until_epoch"])
        payload = {"link": share.link_record(request, minted), "stack": None,
                   "config_digest": login.applied_config_digest(self.validated)}
        cap = 128
        marker = b"synthetic mail subject"
        with (patch.object(runtime, "MAIL_MAX_BYTES", cap),
              patch.object(runtime.http.client, "HTTPConnection") as connect,
              redirect_stderr(io.StringIO()) as errors):
            skewed = self.manage("mint", "share", record={**payload, "config_digest": "0" * 64})
            self.assertEqual(skewed["code"], "share_applied_policy_changed")
            connect.assert_not_called()
            connection = connect.return_value
            for status, raw, read_body in (
                    (404, marker, False), (302, marker, False), (200, marker, True),
                    (200, b'{"messages":null}', True), (200, marker.ljust(cap + 1), True)):
                with self.subTest(status=status, size=len(raw)):
                    connection.reset_mock()
                    response = SimpleNamespace(status=status, read=Mock(return_value=raw))
                    connection.getresponse.return_value = nullcontext(response)
                    self.assertEqual(self.manage("mint", "share", record=payload),
                                     {"ok": False, "code": "mailpit_list_unavailable"})
                    connection.request.assert_called_once_with("GET", "/mail/api/v1/messages?start=0&limit=1")
                    if read_body:
                        response.read.assert_called_once_with(cap + 1)
                    else:
                        response.read.assert_not_called()
                    self.assertEqual(self.manage("list", "share", "mail")["links"], [])
            connect.reset_mock()
            connection.getresponse.return_value = nullcontext(SimpleNamespace(
                status=200, read=Mock(return_value=b'{"messages":[]}')))
            self.assertEqual(self.manage("mint", "share", record=payload)["id"], minted.link_id)
            connect.assert_called_once_with("mailpit", 8025, timeout=runtime.MAIL_LIST_PROBE_SECONDS)
        self.assertEqual(errors.getvalue(), "")

    def test_viewer_reads_only_fixed_routes_and_escapes_email(self):
        cookie, landing = self.redeem(self.mint())
        self.assertEqual(landing, "/mail/readonly/")
        index = b'{"messages":[{"ID":"Test123","Subject":"<title> <script>"}]}'
        source = (b"From: sender@example.test\r\nSubject: <script>\r\n"
                  b"Content-Type: text/html\r\n\r\n<img src=https://elsewhere.test/pixel>")
        with patch.object(runtime.http.client, "HTTPConnection") as connect:
            upstream = connect.return_value
            upstream.getresponse.side_effect = [
                SimpleNamespace(status=200, read=Mock(return_value=raw)) for raw in (index, source, source)]
            response, body = self.request("GET", f"{landing}?query=a%26b&start=25", cookie=cookie,
                                          extra={"Authorization": "fixture", "X-HTTP-Method-Override": "DELETE"})
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertIn(b"&lt;script&gt;", body)
            upstream.request.assert_called_once_with("GET", "/mail/api/v1/search?start=25&limit=25&query=a%26b")
            response, body = self.request("GET", f"{landing}message/Test123", cookie=cookie)
            self.assertEqual(response.status, 200)
            self.assertIn("default-src 'none'", response.getheader("Content-Security-Policy"))
            self.assertIn(b"&lt;img src=", body)
            self.assertNotIn(b"<img", body)
            upstream.request.assert_called_with("GET", "/mail/api/v1/message/Test123/raw")
            response, body = self.request("GET", f"{landing}message/Test123/raw", cookie=cookie)
            self.assertEqual(response.getheader("Content-Disposition"), 'attachment; filename="Test123.eml"')
            self.assertEqual(body, source)
            for method, path in (
                    ("POST", landing), ("DELETE", landing), ("GET", "/"), ("GET", "/__sandbox/stack"),
                    ("GET", "/mail/api/events"), ("GET", "/mail/api/v1/messages"),
                    ("GET", "/mail/api/v1/message/Test123/link-check"), ("GET", "/mail/proxy?url=https://elsewhere.test"),
                    ("GET", f"{landing}message/Test123%2Fraw"), ("GET", f"{landing}message/Test123/link-check")):
                with self.subTest(method=method, path=path):
                    self.assertIn(self.request(method, path, cookie=cookie)[0].status, (404, 405))
            self.assertEqual(self.request("GET", landing, cookie=cookie,
                                          extra={"Upgrade": "websocket"})[0].status, 400)
            self.assertEqual(connect.call_count, 3)

    def test_scoped_inventory_and_revoke_preserve_other_grants(self):
        site = self.mint(share.LinkRequest("share", "site", "/", 900, None))
        mail = self.mint(share.mail_request(uses=1))
        cookie, _ = self.redeem(site)
        both, landing = self.redeem(mail, cookie)
        listing = self.manage("list", "share", "mail")
        self.assertEqual([row["id"] for row in listing["links"]], [mail.link_id])
        self.assertEqual([row["link"] for row in listing["sessions"]], [mail.link_id])
        self.assertEqual(self.manage("revoke", "share", site.link_id, "mail")["code"], "site_link_unknown")
        self.assertEqual(self.manage("revoke", "share", "all", "mail"),
                         {"ok": True, "revoked_links": 1, "revoked_sessions": 1})
        self.assertEqual(self.request("GET", landing, cookie=both)[0].status, 404)
        self.assertEqual(self.request("POST", "/s/", form=f"token={mail.token}".encode())[0].status, 404)
        ordinary = self.manage("list", "share")
        self.assertEqual([row["id"] for row in ordinary["links"]], [site.link_id])
        self.assertEqual([row["link"] for row in ordinary["sessions"]], [site.link_id])

    def test_revoke_wins_during_upstream_read(self):
        mail = self.mint()
        cookie, landing = self.redeem(mail)

        def read(_limit):
            self.manage("revoke", "share", mail.link_id, "mail")
            return b"Secret fixture message"

        with patch.object(runtime.http.client, "HTTPConnection") as connect:
            connect.return_value.getresponse.return_value = SimpleNamespace(status=200, read=read)
            response, body = self.request("GET", f"{landing}message/Test123/raw", cookie=cookie)
        self.assertEqual(response.status, 404)
        self.assertNotIn(b"Secret fixture message", body)

    def test_general_inventory_can_revoke_mail_without_touching_wordpress(self):
        mail = self.mint()
        cookie, landing = self.redeem(mail)
        located = Mock()
        located.manage.side_effect = self.manage
        result = host_share.revoke_on_gate(None, "share", mail.link_id, runtime=located)
        self.assertEqual((result["revoked_links"], result["revoked_keys"]), (1, 0))
        located.remove_legacy_wordpress.assert_not_called()
        self.assertEqual(self.request("GET", landing, cookie=cookie)[0].status, 404)

    def test_joined_share_cli_dispatches_scoped_verbs_to_gate(self):
        owner = SimpleNamespace(target_identity="fixture", ownership_marker="fixture")
        found = SimpleNamespace(label="mockups/dev", project_dir=self.home, validated=self.validated)
        registration = {"mcp_service": {"ownership_marker": owner.ownership_marker},
                        "control_identity": {"target_identity": owner.target_identity}}

        def remote_call(_registration, _ssh, command, *_args, **_kwargs):
            argv = shlex.split(command.split(" ", 1)[1])
            with patch.object(sys, "argv", ["sb", *argv]), redirect_stdout(io.StringIO()) as out:
                try:
                    cli.main()
                except SystemExit:
                    pass
            return SimpleNamespace(stdout=out.getvalue(), stderr="")

        def gate_call(_validated, _owner, verb, entry, *extra, input_data=None):
            return login.parse_site_reply(json.dumps(
                self.manage(verb, entry, *extra, record=json.loads(input_data) if input_data else None)))

        with (patch.object(server_share, "joined_entry", return_value=registration),
              patch.object(server_share.slu, "_require_capability") as capability,
              patch.object(server_share.slu, "_call", side_effect=remote_call),
              patch.object(server_share, "_resolve_here", return_value=(owner, found, self.declaration, "share")),
              patch.object(server_share, "_site_here", side_effect=gate_call) as gate,
              patch.object(server_share, "_locked", side_effect=lambda _found, callback: callback()),
              patch.object(share, "append_audit"), patch.object(share, "owner_label", return_value="fixture"),
              patch.object(runtime, "_mail_list_available", return_value=True),
              patch.object(host_share, "_operator_terminal", return_value=None)):
            result = host_share.create_share("fixture", stack="demo", inbox=True, uses=1)
            listing = host_share.list_shares("fixture", stack="demo", inbox=True)
            revoked = host_share.revoke_share("fixture", result["link_id"], stack="demo", inbox=True)
        self.assertEqual(result["kind"], "mail")
        self.assertEqual([row["id"] for row in listing["links"]], [result["link_id"]])
        self.assertEqual(revoked["revoked_links"], 1)
        self.assertEqual(revoked["revoked_keys"], 0)
        self.assertEqual([call.kwargs["contract"] for call in capability.call_args_list],
                         [server_share.MAIL_CONTRACT] * 3)
        self.assertEqual([call.args[2:] for call in gate.call_args_list],
                         [("mint", "share"), ("list", "share", "mail"),
                          ("revoke", "share", result["link_id"], "mail")])
        self.assertNotIn(result["link"].split("#", 1)[1], gate.call_args_list[0].kwargs["input_data"])

    def test_controller_mint_uses_the_verified_gate_and_refuses_runtime_skew(self):
        found = host_share.ShareTarget("fixture", self.validated, {}, "mockups/dev", self.home)
        gate = SimpleNamespace(gate="a" * 64, gate_source="old")

        def remote_checked(_entry, command, *, timeout, input_data):
            self.assertEqual(shlex.split(command)[:4], ["docker", "exec", "-i", gate.gate])
            return json.dumps(self.manage("mint", "share", record=json.loads(input_data)))

        with (patch.object(server_share, "joined_entry", return_value=None),
              patch.object(host_share, "resolve_target", return_value=found),
              patch.object(host_share, "_audit"),
              patch.object(controller, "locate", return_value=gate),
              patch.object(runtime, "_mail_list_available", return_value=True),
              patch("sandbox.commands.hosting._with_host_writer_lock",
                    side_effect=lambda _v, _r, callback: callback(None, None)),
              patch("sandbox.commands.hosting._remote_checked", side_effect=remote_checked) as effect):
            with self.assertRaises(share.ShareRefusal) as refused:
                host_share.create_share("fixture", stack="demo", inbox=True)
            self.assertEqual(refused.exception.code, "share_protocol_unsupported")
            effect.assert_not_called()
            gate.gate_source = login._runtime_source()
            with patch.dict(self.config["panel_share"], {"agent_mint": False}):
                with self.assertRaises(share.ShareRefusal) as refused:
                    host_share.create_share("fixture", stack="demo", inbox=True)
            self.assertEqual(refused.exception.code, "share_applied_policy_changed")
            self.assertEqual(self.manage("list", "share", "mail")["links"], [])
            result = host_share.create_share("fixture", stack="demo", inbox=True)
        self.assertEqual(effect.call_count, 2)
        self.assertEqual(result["kind"], "mail")
        self.assertEqual(self.manage("list", "share", "mail")["links"][0]["id"], result["link_id"])

    def test_panel_create_uses_admitted_kind_and_journals_only_the_mail_grant(self):
        body = {"action": "create", "remote": "fixture", "stack": "demo", "entry": "mail"}
        with patch.object(ui_dash, "_share_request_allowed", return_value=True):
            request = owner_panel_gate.admit(None, None, {}, (), body)
        digest = login.applied_config_digest(self.validated)
        parent = SimpleNamespace(validated=self.validated, snapshot={"project": "mockups", "environment": "dev"},
                                 summary={"owner_share": {"gate_config_digest": digest}}, require_current=Mock())
        store = Mock()
        store.save.side_effect = lambda row: json.dumps(row)
        with (patch.object(owner_panel_share, "_held", return_value=nullcontext()),
              patch.object(owner_panel_share, "_binding", return_value={"gate_id": "a" * 64}),
              patch.object(owner_panel_share, "_audit"),
              patch.object(owner_panel_gate, "_execute") as execute):
            created = owner_panel_share._create_mail(store, request, parent)
        self.assertEqual(execute.call_count, 1)
        _, verb, row, _ = execute.call_args.args
        self.assertEqual(verb, "mint")
        self.assertEqual(row["kind"], "mail")
        self.assertFalse(row["grants"][0]["wordpress"])
        payload = execute.call_args.kwargs["payload"]
        self.assertIsNone(payload["stack"])
        self.assertEqual(payload["link"]["scope"], "/mail/")
        self.assertEqual(payload["config_digest"], digest)
        self.assertNotIn(created["link"], json.dumps(row))
        with patch.object(owner_panel_share, "execute", return_value=created) as action:
            status, reply = ui_dash._web_share(body, owner_request=request)
            self.assertEqual((status, reply["kind"]), (200, "mail"))
            self.assertEqual(ui_dash._web_share({key: value for key, value in body.items() if key != "entry"},
                                                owner_request=request)[0], 500)
        action.assert_called_once_with(request)

    def test_panel_reports_a_proven_mail_probe_refusal_without_pending_cleanup(self):
        body = {"action": "create", "remote": "fixture", "stack": "demo", "entry": "mail"}
        with patch.object(ui_dash, "_share_request_allowed", return_value=True):
            request = owner_panel_gate.admit(None, None, {}, (), body)
        grant = object.__new__(owner_panel_gate.GateGrant)
        for key, value in {
                "request": request, "_seal": owner_panel_gate._SEAL, "gate_id": "a" * 64,
                "owner": SimpleNamespace(home=self.home)}.items():
            object.__setattr__(grant, key, value)
        link_id = "l-" + "b" * 32
        row = {"phase": "minting", "kind": "mail", "grants": [{"id": link_id, "status": "unknown"}]}
        child = Mock(pid=4242, returncode=0)
        child.communicate.return_value = (b'{"ok": false, "code": "mailpit_list_unavailable"}', b"")
        store = Mock()
        with (patch.object(owner_panel_gate.GateGrant, "require_current"),
              patch.object(owner_panel_gate, "_environment", return_value={}),
              patch.object(owner_panel_gate._process, "capture_process_identity", return_value=None),
              patch.object(owner_panel_gate.subprocess, "Popen", return_value=child)):
            with self.assertRaises(share.ShareRefusal) as refused:
                owner_panel_gate._execute(grant, "mint", row, store, grant_id=link_id,
                                          payload={"link": {"id": link_id}})
        self.assertEqual(row["operation"]["state"], "completed")
        self.assertEqual(row["phase"], "revoked")
        self.assertTrue(row["grants"][0]["gate_revoked"])
        self.assertNotIn(row["operation"]["id"], owner_panel_gate._LIVE)
        with patch.object(owner_panel_share, "execute", side_effect=refused.exception):
            status, reply = ui_dash._web_share(body, owner_request=request)
        self.assertEqual((status, reply["code"]), (409, "mailpit_list_unavailable"))
        self.assertIn("MP_WEBROOT=/mail/", reply["message"])
        self.assertNotIn("link", reply)

    def test_owner_panel_revokes_a_cli_mail_link_using_the_mail_filter(self):
        mail = self.mint()
        site = self.mint(share.LinkRequest("share", "site", "/", 900, None))
        cookie, landing = self.redeem(mail)
        store = Mock()
        current = Mock(gate_id="a" * 64)

        def effect(_grant, verb, _row, _store, *, grant_id=None, mail_only=False):
            extra = (grant_id, "mail") if mail_only else ()
            return self.manage(verb, "share", *extra)

        with (patch.object(owner_panel_share, "_settle_journal", return_value=[]),
              patch.object(owner_panel_share, "_audit"),
              patch.object(owner_panel_gate, "locate", return_value=current),
              patch.object(owner_panel_gate, "_execute", side_effect=effect) as execute):
            request = SimpleNamespace(remote="fixture", stack="demo", link_id=site.link_id)
            with self.assertRaises(share.ShareRefusal):
                owner_panel_share._revoke_session(store, request, [], {}, external_mail_link=True)
            self.assertEqual([call.args[1] for call in execute.call_args_list], ["list"])
            request.link_id = mail.link_id
            result = owner_panel_share._revoke_session(store, request, [], {}, external_mail_link=True)
        self.assertTrue(execute.call_args.kwargs["mail_only"])
        self.assertEqual(result["revoked_sessions"], 1)
        self.assertEqual(self.request("GET", landing, cookie=cookie)[0].status, 404)
        self.assertEqual([row["id"] for row in self.manage("list", "share")["links"]], [site.link_id])
