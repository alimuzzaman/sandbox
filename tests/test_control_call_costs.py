"""Work that remote host calls no longer repeat or send in full (work item 1224)."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sandbox.hosting.follow import git
from sandbox.hosting.lifetime import client


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class FingerprintTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        key = Path(directory.name) / "key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "a b", "-f", str(key)],
                       check=True, capture_output=True)
        self.public = key.with_name("key.pub")

    def test_it_equals_what_ssh_keygen_prints_without_running_it(self):
        printed = subprocess.run(["ssh-keygen", "-l", "-E", "sha256", "-f", str(self.public)],
                                 check=True, capture_output=True, text=True).stdout.split()[1]
        with mock.patch.object(git, "_run") as run:
            self.assertEqual(git.fingerprint(self.public), printed)
        run.assert_not_called()

    def test_a_damaged_or_missing_key_has_none(self):
        kind, blob = self.public.read_text().split()[:2]
        for text in ("", kind, f"{kind} not-base64", f"ssh-rsa {blob}", f"{kind} AAAA",
                     f"{kind} {blob[:-4]}", f"{kind} {blob[:40]}"):
            with self.subTest(text[:30]):
                self.public.write_text(text + "\n")
                self.assertIsNone(git.fingerprint(self.public))
        self.public.unlink()
        self.assertIsNone(git.fingerprint(self.public))


    def test_any_other_file_goes_to_ssh_keygen(self):
        line = self.public.read_text().strip()
        certificate = self.public.with_name("key-cert.pub")
        subprocess.run(["ssh-keygen", "-q", "-s", str(self.public.with_name("key")), "-I", "id", "-n", "x",
                        str(self.public)], check=True, capture_output=True)
        rsa = self.public.with_name("rsa.pub")
        subprocess.run(["ssh-keygen", "-q", "-t", "rsa", "-b", "2048", "-N", "", "-f",
                        str(rsa.with_name("rsa"))], check=True, capture_output=True)
        texts = {"a certificate": certificate.read_text(), "rsa": rsa.read_text(),
                 "a truncated key": line.split()[0] + " " + line.split()[1][:-4] + "\n",
                 "two keys": f"{line}\n{line}\n"}
        for label, text in texts.items():
            with self.subTest(label):
                self.public.write_text(text)
                direct = subprocess.run(["ssh-keygen", "-l", "-E", "sha256", "-f", str(self.public)],
                                        capture_output=True, text=True)
                expected = direct.stdout.split()[1] if direct.returncode == 0 else None
                with mock.patch.object(git, "_run", wraps=git._run) as run:
                    self.assertEqual(git.fingerprint(self.public), expected)
                self.assertEqual(run.call_args.args[0][0], "ssh-keygen")
                self.assertEqual(expected is None, label == "a truncated key")


class PackedProgramTest(unittest.TestCase):
    def test_the_packed_store_program_answers_as_the_plain_one(self):
        def run(program):
            done = subprocess.run([sys.executable, "-c", program], input=json.dumps({"op": "no-such"}),
                                  capture_output=True, text=True)
            return done.returncode, json.loads(done.stdout), done.stderr
        packed = client._packed_program()
        self.assertEqual(run(packed), run(client.program()))
        self.assertLess(len(packed), len(client.program()) / 2)


if __name__ == "__main__":
    unittest.main()
