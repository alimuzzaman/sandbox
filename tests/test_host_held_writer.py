"""Private issuance boundary; no installed dispatcher or runtime is implied."""
import pickle
import unittest

from sandbox.hosting.baselines import BaselineError
from sandbox.hosting.baselines.held_writer import (
    HeldWriterBinding, HeldWriterProof, WriterSupervisor, require_held_writer,
)


class HeldWriterRefusalTests(unittest.TestCase):
    def binding(self):
        return HeldWriterBinding('a' * 32, 'b' * 32, 'c' * 24, 'd' * 64,
                                 'e' * 64, 'i-' + 'f' * 32, 'original-request',
                                 'credential-operation', '0' * 64)

    def test_client_fields_and_unissued_exact_type_cannot_authorize(self):
        for proof in ({}, self.binding(), object.__new__(HeldWriterProof)):
            with self.subTest(proof=type(proof).__name__), self.assertRaises(BaselineError):
                require_held_writer(proof, expected=self.binding())

    def test_proofs_have_no_public_constructor_or_serialization(self):
        with self.assertRaises(TypeError):
            HeldWriterProof()
        with self.assertRaises(TypeError):
            WriterSupervisor()
        with self.assertRaises(TypeError):
            pickle.dumps(object.__new__(HeldWriterProof))

    def test_expected_scope_is_comparison_data_and_does_not_issue_authority(self):
        expected = self.binding()
        with self.assertRaises(BaselineError):
            require_held_writer(expected, expected=expected)
