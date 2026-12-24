"""A new hostname this machine wrongly remembers as unknown (feedback e1e675bd)."""
import contextlib
import io
import json
import socket
import unittest
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch

import sandbox.commands.hosting as hosting_cmd

ROUTES = [{"hostname": "new.example.test", "mode": "serve"}]


def _unknown(errno=socket.EAI_NONAME):
    return urllib.error.URLError(socket.gaierror(errno, "no such name"))


def _ready():
    response = MagicMock(status=200)
    response.__enter__.return_value = response
    return response


class EdgeProbeTests(unittest.TestCase):
    """What an apply sees: ``_verify_edge`` with a local resolver that says no."""

    def probe(self, local_error, *, answers=None, open_at=None, proxies=None):
        from sandbox.hosting import edge_dns
        self.asked, self.opened = [], []

        def ask(resolver, hostname):
            self.asked.append((resolver, hostname))
            answer = (answers or {}).get(resolver, {"Status": 3})
            if isinstance(answer, Exception):
                raise answer
            return answer

        def connect(address, _handlers, request, _timeout):
            self.opened.append((address, request.full_url))
            result = (open_at or {}).get(address) or _ready()
            if isinstance(result, Exception):
                raise result
            return result

        local = MagicMock()
        local.open.side_effect = local_error
        self.errors = io.StringIO()
        with patch.object(hosting_cmd.urllib.request, "build_opener", return_value=local), \
                patch.object(edge_dns, "_ask", side_effect=ask), \
                patch.object(edge_dns, "_open_at", side_effect=connect), \
                patch.object(urllib.request, "getproxies", return_value=proxies or {}), \
                patch.object(hosting_cmd.time, "sleep"), \
                contextlib.redirect_stderr(self.errors):
            hosting_cmd._verify_edge(ROUTES)
        return local

    @staticmethod
    def answer(*addresses):
        return {"Status": 0, "Answer": [{"type": 5, "data": "alias.example.test."},
                                        *({"type": 1, "data": item} for item in addresses)]}

    def test_an_outside_answer_reaches_the_new_site(self):
        self.probe(_unknown(), answers={"https://1.1.1.1/dns-query": self.answer("104.16.0.1")})
        self.assertEqual(self.opened, [("104.16.0.1", "https://new.example.test/")])
        self.assertEqual(self.errors.getvalue().count("no DNS answer for new.example.test"), 1)

    def test_the_second_resolver_answers_when_the_first_fails(self):
        self.probe(_unknown(), answers={
            "https://1.1.1.1/dns-query": urllib.error.URLError("blocked"),
            "https://8.8.8.8/resolve": self.answer("104.16.0.1")})
        self.assertEqual(self.opened[0][0], "104.16.0.1")

    def test_the_second_address_is_tried_when_the_first_does_not_connect(self):
        self.probe(_unknown(), answers={
            "https://1.1.1.1/dns-query": self.answer("104.16.0.1", "104.16.0.2")},
            open_at={"104.16.0.1": urllib.error.URLError(ConnectionRefusedError())})
        self.assertEqual([address for address, _ in self.opened], ["104.16.0.1", "104.16.0.2"])

    def test_a_name_nobody_knows_still_fails_as_dns(self):
        with self.assertRaisesRegex(RuntimeError, "new.example.test: DNS resolution failed"):
            self.probe(_unknown())
        self.assertEqual(self.opened, [])

    def test_a_private_address_from_outside_is_not_used(self):
        with self.assertRaisesRegex(RuntimeError, "DNS resolution failed"):
            self.probe(_unknown(), answers={
                "https://1.1.1.1/dns-query": self.answer("10.0.0.5"),
                "https://8.8.8.8/resolve": self.answer("127.0.0.1")})
        self.assertEqual(self.opened, [])

    def test_a_temporary_dns_error_other_errors_and_a_proxy_do_not_ask_outside(self):
        for error, proxies in ((_unknown(socket.EAI_AGAIN), None),
                               (urllib.error.URLError(ConnectionRefusedError()), None),
                               (_unknown(), {"https": "http://proxy.test:3128"})):
            with self.subTest(error=error, proxies=proxies), self.assertRaises(RuntimeError):
                self.probe(error, proxies=proxies)
            self.assertEqual(self.asked, [])


class PinnedAddressTests(unittest.TestCase):
    def test_the_connection_goes_to_the_address_and_verifies_the_hostname(self):
        from sandbox.hosting import edge_dns
        with patch("sandbox.hosting.zone_coverage.targets.socket.create_connection",
                   side_effect=OSError("stop here")) as connect, \
                self.assertRaises(urllib.error.URLError):
            edge_dns._open_at("104.16.0.1", (), urllib.request.Request(
                "https://new.example.test/"), 5)
        self.assertEqual(connect.call_args.args[0], ("104.16.0.1", 443))

    def test_a_malformed_answer_is_no_answer(self):
        from sandbox.hosting import edge_dns
        for body in ([], {"Answer": [{"type": 1, "data": "not-an-address"}]}, {"Answer": 5}):
            with self.subTest(body=body), patch.object(
                    edge_dns, "_ask", return_value=json.loads(json.dumps(body))):
                self.assertEqual(edge_dns.outside_addresses("new.example.test"), [])


if __name__ == "__main__":
    unittest.main()
