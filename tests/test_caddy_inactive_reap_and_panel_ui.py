"""Caddy route cleanup on a host without a Caddy unit, and the pruned-panel sign-in guidance."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.subprocess_support import run_test_process

ROOT = Path(__file__).resolve().parents[1]


def _shims(directory: str) -> Path:
    """sudo, install, flock, timeout, systemctl and caddy stand-ins that log their calls.

    ``systemctl is-active`` exits ``$ACTIVE``; ``systemctl show`` prints
    ``$SHOW`` (``|`` becomes a newline) and exits ``$SHOW_RC``.
    """
    shims = Path(directory)
    for name, body in (
            ("sudo", 'exec "$@"'),
            ("install", 'echo "install $*" >> "$LOG"'),
            ("flock", 'echo "flock $1 $2 $3" >> "$LOG"; shift 3; exec "$@"'),
            ("timeout", 'shift; exec "$@"'),
            ("systemctl", 'echo "systemctl $*" >> "$LOG"; '
                          'if [ "$*" = "is-active --quiet caddy" ]; then exit "$ACTIVE"; fi; '
                          'if [ "$1" = show ]; then printf "%s\\n" "$SHOW" | tr "|" "\\n"; '
                          'exit "$SHOW_RC"; fi'),
            ("caddy", 'echo "caddy $*" >> "$LOG"')):
        (shims / name).write_text(f"#!/bin/sh\n{body}\n")
        (shims / name).chmod(0o755)
    return shims


class CaddyRouteCleanupWithoutUnitTest(unittest.TestCase):
    def run_cleanup(self, *, active: str, show: str, show_rc: str = "0"):
        from sandbox.hosting import destroy
        command = destroy.caddy_route_cleanup_command("sandbox-host-hub-demo-sandbox")
        with tempfile.TemporaryDirectory() as directory:
            shims = _shims(directory)
            log = shims / "log"
            log.write_text("")
            done = run_test_process(["bash", "-c", command], capture_output=True, text=True,
                                    env={"PATH": f"{shims}:/usr/bin:/bin", "LOG": str(log),
                                         "ACTIVE": active, "SHOW": show, "SHOW_RC": show_rc})
            return done, log.read_text()

    def test_missing_unit_counts_as_absent(self):
        # systemd 255 on xspeed-dev: is-active exits 4 for a unit that is not installed.
        done, log = self.run_cleanup(active="4", show="not-found|inactive")
        self.assertEqual(done.returncode, 0, (done.stdout, done.stderr))
        self.assertIn("caddy=not_installed", done.stdout.split())
        self.assertIn("route=absent", done.stdout.split())
        self.assertNotIn("reload", log)
        self.assertIn("systemctl show --property=LoadState --property=ActiveState --value caddy", log)
        self.assertIn("flock -w 30 /run/lock/sandbox-hosting-caddy.lock", log)

    def test_exit_4_without_a_proven_missing_unit_fails_closed(self):
        for show, show_rc in (("loaded|inactive", "0"), ("not-found|active", "0"),
                              ("not-found|inactive", "1"), ("", "0"), ("not-found", "0")):
            with self.subTest(show=show, show_rc=show_rc):
                done, log = self.run_cleanup(active="4", show=show, show_rc=show_rc)
                self.assertEqual(done.returncode, 72, (done.stdout, done.stderr))
                self.assertIn("caddy=observe_failed", done.stdout)
                self.assertNotIn("route=absent", done.stdout)
                self.assertNotIn("reload", log)

    def test_only_exit_4_consults_the_unit_load_state(self):
        for active in ("1", "124"):
            with self.subTest(active=active):
                done, log = self.run_cleanup(active=active, show="not-found|inactive")
                self.assertEqual(done.returncode, 72, (done.stdout, done.stderr))
                self.assertNotIn("route=absent", done.stdout)
                self.assertNotIn("systemctl show", log)


class PanelReleaseMissingGuidanceTest(unittest.TestCase):
    def test_client_maps_the_refusal_to_fixed_text(self):
        source = (ROOT / "src" / "web" / "src" / "api.ts").read_text()
        start = source.index("const panelReleaseMissingGuidance")
        end = source.index("async function signInJSON")
        block = source[start:end]
        self.assertIn('value.code === "sign_in_unavailable"', block)
        self.assertIn('value.reason === "panel_release_missing"', block)
        self.assertIn("systemctl --user restart sandbox-web.service", block)
        # The server's message is never reflected.
        self.assertNotIn("value.message", block)
        self.assertNotIn("value.reason }", block)

    def test_server_still_sends_the_code_and_reason_the_client_matches(self):
        from sandbox.commands import ui_dash
        self.assertEqual((ui_dash.PANEL_RELEASE_MISSING["code"], ui_dash.PANEL_RELEASE_MISSING["reason"]),
                         ("sign_in_unavailable", "panel_release_missing"))


if __name__ == "__main__":
    unittest.main()
