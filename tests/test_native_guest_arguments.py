"""Commands the native helper runs in a guest keep every "$" in their arguments.

`systemd-run --machine=` starts a transient service, and the guest's service
manager expands $VAR and ${VAR} in its arguments. That dropped caller text and
rewrote the isolation probe's own script, so its descriptor check saw nothing.
"""

import importlib.util
import io
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from sandbox.hosting.follow.tick import user_manager_environment
from tests.subprocess_support import run_test_process

HELPER = Path(__file__).resolve().parents[1] / "tools" / "native-helper" / "native-helper.py"
MACHINE = "sb-0123456789ab"
ARGS = ["$x = 5; echo $x;", "$HOME", "${HOME}", "a${b}c", "a$$b", "$", "", "$$$", "plain"]


def load_helper():
    spec = importlib.util.spec_from_file_location("native_helper_guest_arguments", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helper = load_helper()


def manager_expands(argv, env=()):
    """What systemd's replace_env_argv (src/basic/env-util.c) does to these arguments."""
    env, out = dict(env), []
    for word in argv:
        if word[:1] == "$" and word[1:2] not in ("{", "$"):
            out += env.get(word[1:], "").split()
            continue
        out.append(re.sub(r"\$\$|\$\{([^}:]*)\}",
                          lambda m: "$" if m[0] == "$$" else env.get(m[1], ""), word))
    return out


def payload(command):
    """What the guest process receives from one helper command."""
    start = command.index("--collect") + 1
    return manager_expands(command[start:])


class GuestArgumentTests(unittest.TestCase):
    def test_bootstrap_prompt_output_is_private_even_on_failure(self):
        lines = re.findall(r'  cat "\$credential" \| /usr/local/bin/wp .*?--prompt=.*?\n  }',
                           HELPER.read_text(), re.S)
        self.assertEqual(len(lines), 2)
        for line in lines:
            script = line.replace('cat "$credential"', "printf fixture").replace("/usr/local/bin/wp", "fake_wp")
            for status in (0, 1):
                result = run_test_process(["/bin/sh", "-c",
                    'fake_wp() { cat; echo fixture >&2; return ' + str(status) + '; }\n' + script],
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, status)
                self.assertNotIn("fixture", result.stdout + result.stderr)
                if status:
                    self.assertIn("failed", result.stderr)

    def test_a_caller_command_reaches_the_guest_unchanged(self):
        argv = ("/bin/sh", "-c", 'exec "$@"\n', "name", *ARGS)
        with mock.patch.object(helper.subprocess, "Popen", side_effect=InterruptedError) as start, \
                self.assertRaises(InterruptedError):
            helper.bounded_guest_execution(MACHINE, argv, 5)
        self.assertEqual(payload(start.call_args.args[0]), list(argv))

    def probe(self, leak=False, listing=None):
        """Run the real probe script as the guest would receive it.

        ``listing`` is a folder to read in place of the shell's own descriptors.
        """
        shell = shutil.which("dash") or "/bin/sh"

        def guest(command, _message, **_options):
            script = payload(command)[-1]
            self.assertIn("/proc/$$/fd/", script)
            if listing is not None:
                script = script.replace("/proc/$$/fd/", f"{listing}/")
            elif not Path("/proc/self/fd").is_dir():
                # macOS: the same list, but its entries are not symlinks.
                script = script.replace("/proc/$$/fd/", "/dev/fd/").replace("test -h", "test -e")
            opened = "exec 9</dev/null; " if leak else ""
            return subprocess.CompletedProcess(command, 0, run_test_process(
                [shell, "-c", opened + script], stdin=subprocess.DEVNULL, capture_output=True,
                text=True, timeout=30).stdout, "")

        refused = subprocess.CompletedProcess((), 1, "", "")
        with mock.patch.object(helper, "fixed_probe_bwrap", side_effect=lambda _p, argv: argv), \
                mock.patch.object(helper, "machine"), \
                mock.patch.object(helper, "run_fixed", side_effect=guest), \
                mock.patch.object(helper, "parse_status_fields", return_value={}), \
                mock.patch.object(helper, "run_optional", return_value=refused):
            return helper.probe_payload_state(MACHINE, {})

    def test_the_isolation_probe_reports_a_leaked_descriptor(self):
        self.assertEqual(self.probe(leak=True)["leaked_fds"], [9])

    def listing(self, *names):
        """A folder like /proc/PID/fd whose entries all have an unreachable target."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for name in names:
            Path(directory.name, name).symlink_to("/nothing-here/target")
        return directory.name

    def test_a_leaked_descriptor_with_an_unreachable_target_is_reported(self):
        self.assertEqual(self.probe(listing=self.listing("0", "1", "2", "9"))["leaked_fds"], [9])

    def test_the_isolation_probe_fails_without_the_whole_of_stdio(self):
        for names in ((), ("1", "2"), ("0", "2", "9"), ("0", "1")):
            with self.subTest(names=names):
                self.refused(self.listing(*names))

    def refused(self, listing):
        with self.assertRaises(SystemExit), \
                mock.patch.object(helper.sys, "stderr", new_callable=io.StringIO) as stderr:
            self.probe(listing=listing)
        self.assertIn("no complete fds section", stderr.getvalue())

    def test_the_isolation_probe_ignores_the_handle_the_shell_lists_with(self):
        self.assertEqual(self.probe(leak=False)["leaked_fds"], [])

    def test_a_real_service_manager_returns_the_original_arguments(self):
        """guest_command through the user's manager in place of a guest's."""
        environment = user_manager_environment()

        def run(*argv):
            command = ["--user" if item.startswith("--machine=") else item
                       for item in helper.guest_command(MACHINE, argv)]
            return run_test_process(command, env=environment, capture_output=True, text=True)

        if shutil.which("systemd-run") is None or run("/bin/true").returncode != 0:
            self.skipTest("no systemd user manager")
        done = run(sys.executable, "-c", "import sys; print(sys.argv[1:])", *ARGS)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, repr(ARGS)), done.stderr)


if __name__ == "__main__":
    unittest.main()
