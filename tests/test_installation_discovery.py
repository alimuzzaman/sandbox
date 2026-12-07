"""Tokenless discovery accepts only a full schema1 envelope from a tailnet endpoint."""
import json
import unittest

from sandbox.installation import discovery
from sandbox.installation.binding import InstallationBindingError


def binding():
    return {'schema_version': 1, 'installation_id': 'a' * 32, 'incarnation': 'b' * 32,
            'machine_identity': 'c' * 24, 'ownership_marker': 'd' * 24, 'layout_kind': 'owner',
            'runtime_revision': 'e' * 24, 'policy_revision': 'admitted-owner-v1',
            'policy_digest': 'f' * 64, 'execution_capabilities': {}}


class FakeResponse:
    def __init__(self, status, body):
        self.status, self.body = status, body

    def read(self, limit):
        return self.body[:limit]


class FakeConnection:
    def __init__(self, status=200, body=None):
        self.status = status
        self.body = body if body is not None else json.dumps(
            {'ok': True, 'installation_schema': 1, 'binding': binding(), 'error': None}).encode()
        self.calls, self.closed = [], False

    def __call__(self, host, port, *, timeout):
        self.calls.append((host, port, timeout))
        return self

    def request(self, method, path, headers):
        self.calls.append((method, path, headers))

    def getresponse(self):
        return FakeResponse(self.status, self.body)

    def close(self):
        self.closed = True


class DiscoveryTest(unittest.TestCase):
    def test_valid_binding_round_trips(self):
        self.assertEqual(discovery.validate_binding(binding()), binding())
        value = {**binding(), 'execution_capabilities': {'fixture.ready': 2}}
        self.assertEqual(discovery.validate_binding(value), value)

    def test_extra_missing_or_mistyped_fields_refuse(self):
        changes = ({'schema_version': True}, {'layout_kind': 'personal'}, {'policy_digest': 'F' * 64},
                   {'policy_revision': 'bad revision'}, {'execution_capabilities': {'fixture': True}},
                   {'execution_capabilities': {'Bad': 1}}, {'executable': '/home/operator/sb'})
        for change in changes:
            with self.subTest(change=change), self.assertRaises(InstallationBindingError):
                discovery.validate_binding({**binding(), **change})
        partial = binding()
        del partial['ownership_marker']
        with self.assertRaises(InstallationBindingError):
            discovery.validate_binding(partial)

    def test_non_tailnet_endpoint_refuses_before_connecting(self):
        connection = FakeConnection()
        for bind, port in (('127.0.0.1', 9174), ('example.test', 9174), ('100.64.0.1', 80),
                           ('100.64.0.1', True)):
            with self.subTest(bind=bind, port=port), self.assertRaises(InstallationBindingError):
                discovery.discover(bind, port, connection_factory=connection)
        self.assertEqual(connection.calls, [])

    def test_success_reads_fixed_route_without_credentials(self):
        connection = FakeConnection()
        self.assertEqual(discovery.discover('100.64.0.1', 9174, connection_factory=connection), binding())
        self.assertEqual(connection.calls[1], ('GET', '/hosting/installation', {'Accept': 'application/json'}))
        self.assertTrue(connection.closed)

    def test_refused_oversized_or_failed_envelope_refuses(self):
        failed = json.dumps({'ok': False, 'installation_schema': 1, 'binding': None,
                             'error': {'code': 'x', 'message': 'x'}}).encode()
        for connection in (FakeConnection(status=401), FakeConnection(body=b'x' * 65537),
                           FakeConnection(body=failed), FakeConnection(body=b'not json')):
            with self.subTest(status=connection.status), self.assertRaises(InstallationBindingError):
                discovery.discover('100.64.0.1', 9174, connection_factory=connection)
            self.assertTrue(connection.closed)


if __name__ == '__main__':
    unittest.main()
