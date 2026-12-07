"""The immutable release is measured from its actual source, not trusted from its descriptor."""
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

from sandbox.installation import lifecycle
from sandbox.installation.binding import InstallationBindingError

REVISION = 'a' * 24


class ReleaseDescriptorTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.releases = Path(temporary.name) / 'releases'
        self.root = self.releases / REVISION
        for relative in ('sb', '.cli-venv/bin/python', 'mcp/wp-server/.venv/bin/python'):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('#!/bin/sh\n')
            path.chmod(0o755)
        for directory in [self.root, *(p for p in self.root.rglob('*') if p.is_dir())]:
            directory.chmod(0o755)
        self.paths = SimpleNamespace(releases=self.releases)
        self.descriptor = {'schema_version': 1, 'runtime_revision': REVISION,
                           'source_revision': '0' * 40, 'bundle_digest': 'f' * 64}

    def measure(self, descriptor=None, measured=REVISION):
        # Fixture files are not root-owned; ownership is checked by protected().
        with mock.patch.object(lifecycle, 'protected', side_effect=lambda path, **_: path.lstat()), \
                mock.patch.object(lifecycle, '_read', return_value=descriptor or self.descriptor), \
                mock.patch.object(lifecycle, 'runtime_revision', return_value=measured) as revision:
            value = lifecycle.release_descriptor(REVISION, self.paths)
            revision.assert_called_once_with(self.root)
            return value

    def test_measured_release_returns_its_descriptor(self):
        self.assertEqual(self.measure(), self.descriptor)

    def test_invalid_revision_refuses_before_filesystem_access(self):
        with mock.patch.object(lifecycle, 'protected', side_effect=AssertionError('filesystem')):
            for revision in ('A' * 24, 'a' * 23, '../' + 'a' * 21, None):
                with self.subTest(revision=revision), self.assertRaises(InstallationBindingError):
                    lifecycle.release_descriptor(revision, self.paths)

    def test_descriptor_cannot_override_actual_source(self):
        with self.assertRaises(InstallationBindingError) as failure:
            self.measure(measured='b' * 24)
        self.assertEqual(failure.exception.code, 'managed_release_invalid')

    def test_invalid_descriptor_fields_refuse(self):
        for change in ({'runtime_revision': 'b' * 24}, {'schema_version': True},
                       {'bundle_digest': 'x' * 64}, {'executable': '/home/operator/sb'}):
            with self.subTest(change=change), self.assertRaises(InstallationBindingError):
                self.measure({**self.descriptor, **change})

    def test_unprepared_or_non_executable_release_refuses(self):
        (self.root / 'sb').chmod(0o644)
        with self.assertRaises(InstallationBindingError) as failure:
            self.measure()
        self.assertEqual(failure.exception.code, 'managed_release_unprepared')
        (self.root / 'sb').chmod(0o755)
        os.unlink(self.root / 'mcp/wp-server/.venv/bin/python')
        with self.assertRaises(InstallationBindingError):
            self.measure()


if __name__ == '__main__':
    unittest.main()
