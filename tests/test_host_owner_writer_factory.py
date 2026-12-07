"""Root-run composition boundaries; no real installation or host is used."""
import unittest
from unittest.mock import Mock, patch

from sandbox.hosting.baselines import BaselineError
from sandbox.hosting.baselines.factory import (
    CurrentInstallationPort, CurrentOwnerWriter, compose_original_owner_writer,
)
from sandbox.hosting.baselines.models import OwnerWriterRequest


class OwnerWriterFactoryBoundaryTests(unittest.TestCase):
    def test_context_or_descriptor_fields_cannot_select_production_authority(self):
        with patch('sandbox.hosting.baselines.factory.owner_local') as owner:
            with self.assertRaises(BaselineError):
                with compose_original_owner_writer({'request_id': 'original'}, gate={}, descriptors={}):
                    self.fail('unissued context reached installed composition')
            owner.assert_not_called()

    def test_absent_real_installation_provider_is_a_precise_refusal(self):
        import builtins
        original = builtins.__import__
        def without_provider(name, *args, **kwargs):
            if name == 'sandbox.installation.binding':
                raise ImportError('fixture missing provider')
            return original(name, *args, **kwargs)
        with patch('builtins.__import__', side_effect=without_provider):
            with self.assertRaises(BaselineError) as failure:
                CurrentInstallationPort().read_binding()
        self.assertEqual(failure.exception.code, 'host_installation_binding_unavailable')

    def test_success_request_cannot_publish_before_outer_scope_finishes(self):
        from sandbox.hosting.owner_writer import RegisteredOwnerWriter
        writer = object.__new__(RegisteredOwnerWriter)
        writer.require_current = Mock()
        writer.operation = Mock()
        writer.operation.request.action = 'exec'
        writer.gate = Mock()
        writer._scopes, writer._success_requested = 1, False
        writer.request_success()
        self.assertTrue(writer._success_requested)
        writer.gate.finish.assert_not_called()
        with self.assertRaises(BaselineError):
            writer._publish_success()
        writer.gate.finish.assert_not_called()

    def test_ordinary_writer_kind_is_closed_and_not_a_baseline_request(self):
        for action in ('snapshot', 'reset', {}, None):
            with self.subTest(action=action), self.assertRaises(BaselineError):
                OwnerWriterRequest('site', 'project', 'fixture', 'i-' + 'a' * 32,
                                   'a' * 8, action, 'original-request')
