"""A runtime migrate must not strand a running panel on a pruned release.

Feedback 0e705abc: `sb remote service migrate` flipped `current`, pruned the
release `sandbox-web.service` still ran from (its argv named `sb-src/sb`, so
the old /proc scan resolved it to the new release), and the panel's sign-in
then failed with only the generic refusal.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import sandbox.core._remote as sr
from sandbox.commands import ui_dash
from sandbox.core import _paths
from sandbox.remote_runtime import releases
from tests.subprocess_support import run_test_process
from tests.test_remote import _completed, _staged_source
from tests.test_remote_runtime_releases import _complete

BOOT = 1_000_000.0
TICK = os.sysconf("SC_CLK_TCK")
FAKE_SYSTEMCTL = """#!/bin/sh
echo "$*" >> "$FAKE_LOG"
shift  # --user
case "$1" in
  show)
    case "$3" in
      LoadState) echo "$FAKE_LOAD";;
      MainPID) echo "$FAKE_PID";;
    esac;;
  is-active) test -f "$FAKE_STATE/active";;
  restart)
    if test "$FAKE_RESTART_RC" = 0; then touch "$FAKE_STATE/active"; else rm -f "$FAKE_STATE/active"; fi
    exit "$FAKE_RESTART_RC";;
esac
"""


class ReleaseProgramHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path.home())
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / "sandbox"
        (self.home / "runtime").mkdir(parents=True)
        self.home.chmod(0o700)
        self.proc = self.base / "proc"
        self.proc.mkdir()
        (self.proc / "stat").write_text(f"cpu 0 0 0\nbtime {int(BOOT)}\n")
        self.bin = self.base / "bin"
        self.bin.mkdir()
        tool = self.bin / "systemctl"
        tool.write_text(FAKE_SYSTEMCTL)
        tool.chmod(0o755)
        self.state = self.base / "state"
        self.state.mkdir()
        self.log = self.base / "systemctl.log"
        self.unit = self.base / "unit"
        self.unit.write_text("")
        self.program = releases.PROGRAM.replace('PROC = "/proc"', f'PROC = {str(self.proc)!r}', 1)
        self.assertNotEqual(self.program, releases.PROGRAM)

    def run_program(self, *args, **fake):
        env = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.base),
               "FAKE_LOG": str(self.log), "FAKE_STATE": str(self.state),
               "FAKE_LOAD": fake.get("load", "loaded"), "FAKE_PID": fake.get("pid", "0"),
               "FAKE_RESTART_RC": str(fake.get("restart_rc", 0))}
        result = run_test_process([sys.executable, "-c", self.program, str(self.home), *args],
                                  capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def activate_all(self, count=6):
        """Activate ``count`` releases with distinct, known activation times."""
        names = [format(i, "x") * 24 for i in range(1, count + 1)]
        for name in names:
            _complete(self.home, name)
            self.run_program("activate", name, str(self.unit), str(self.base / "origin"))
        log = [[BOOT + 1000 * (index + 1), name] for index, name in enumerate(names)]
        (self.home / "releases" / ".activations.json").write_text(json.dumps(log))
        for index, name in enumerate(names):
            stamp = BOOT + 1000 * (index + 1)
            os.utime(self.home / "releases" / name / ".release.json", (stamp, stamp))
        return names

    def process(self, pid, *, argv=(), cwd=None, started=None):
        root = self.proc / str(pid)
        root.mkdir()
        (root / "cmdline").write_bytes(b"\0".join(part.encode() for part in argv) + b"\0")
        if cwd is not None:
            os.symlink(cwd, root / "cwd")
        ticks = int(((started or BOOT + 1) - BOOT) * TICK)
        fields = ["S"] + ["0"] * 18 + [str(ticks)] + ["0"] * 10
        (root / "stat").write_text(f"{pid} (python3) " + " ".join(fields) + "\n")

    def left(self):
        return sorted(p.name for p in (self.home / "releases").iterdir() if not p.name.startswith("."))


class ReleasePruningTest(ReleaseProgramHarness):
    def test_release_a_live_process_runs_from_is_kept_past_retention(self):
        names = self.activate_all()
        self.process(4242, argv=["python3", "sb", "web"], cwd=str(self.home / "releases" / names[0]))
        self.run_program("gc")
        self.assertEqual(self.left(), sorted([names[0], *names[-3:]]))

    def test_panel_started_through_sb_src_keeps_the_release_active_at_its_start(self):
        names = self.activate_all()
        # Started after names[0] became current and before names[1] did; its
        # argv names sb-src, which now resolves to the newest release.
        self.process(4242, argv=["python3", str(self.home / "sb-src" / "sb"), "web"],
                     cwd=str(self.base), started=BOOT + 1500)
        self.run_program("gc")
        self.assertEqual(self.left(), sorted([names[0], *names[-3:]]))

    def test_alias_process_started_after_the_last_activation_protects_nothing_old(self):
        names = self.activate_all()
        self.process(4242, argv=["python3", str(self.home / "current" / "sb"), "web"],
                     cwd=str(self.base), started=BOOT + 9000)
        self.run_program("gc")
        self.assertEqual(self.left(), sorted(names[-3:]))

    def test_alias_process_of_unknown_start_keeps_every_release(self):
        names = self.activate_all()
        self.process(4242, argv=["python3", str(self.home / "sb-src" / "sb"), "web"],
                     cwd=str(self.base), started=BOOT + 1)
        self.run_program("gc")
        self.assertEqual(self.left(), sorted(names))

    def test_without_proc_pruning_is_unchanged(self):
        names = self.activate_all()
        self.program = releases.PROGRAM.replace(
            'PROC = "/proc"', f'PROC = {str(self.base / "absent")!r}', 1)
        self.run_program("gc")
        self.assertEqual(self.left(), sorted(names[-3:]))


class PanelRestartTest(ReleaseProgramHarness):
    def panels(self, stdout):
        return releases.parse_panels(stdout)

    def test_active_panel_is_restarted(self):
        self.activate_all(2)
        (self.state / "active").touch()
        report = self.panels(self.run_program("panels", pid="0"))
        self.assertEqual(report, [{"unit": "sandbox-web.service", "state": "restarted"}])
        self.assertIn("--user restart sandbox-web.service", self.log.read_text())

    def test_inactive_or_absent_panel_is_skipped_without_restart(self):
        self.activate_all(2)
        self.assertEqual(self.panels(self.run_program("panels")),
                         [{"unit": "sandbox-web.service", "state": "inactive"}])
        self.assertEqual(self.panels(self.run_program("panels", load="not-found")),
                         [{"unit": "sandbox-web.service", "state": "absent"}])
        self.assertNotIn("restart", self.log.read_text())

    def test_failed_restart_keeps_the_old_release_until_a_later_restart(self):
        names = self.activate_all()
        self.process(4242, argv=["python3", str(self.home / "sb-src" / "sb"), "web"],
                     cwd=str(self.base), started=BOOT + 1500)
        (self.state / "active").touch()
        report = self.panels(self.run_program("panels", pid="4242", restart_rc=1))
        self.assertEqual(report, [{"unit": "sandbox-web.service", "state": "restart_failed",
                                   "held": [names[0]]}])
        self.assertIn("systemctl --user restart sandbox-web.service",
                      releases.panel_warnings(report)[0])
        # The process is gone (the restart stopped it), yet the hold keeps it.
        for entry in (self.proc / "4242").iterdir():
            entry.unlink()
        (self.proc / "4242").rmdir()
        self.run_program("gc")
        self.assertEqual(self.left(), sorted([names[0], *names[-3:]]))
        # A later successful restart drops the hold; the next gc prunes it.
        (self.state / "active").touch()
        self.assertEqual(self.panels(self.run_program("panels"))[0]["state"], "restarted")
        self.run_program("gc")
        self.assertEqual(self.left(), sorted(names[-3:]))


class MigrateRestartsPanelTest(unittest.TestCase):
    PANELS_LINE = "sandbox-panels: " + json.dumps({"panels": [
        {"unit": "sandbox-web.service", "state": "restart_failed", "held": ["a" * 24]}]})

    @mock.patch("sandbox.core._remote.ssh_run")
    def test_migrate_restarts_panels_before_gc_and_reports_them(self, ssh_run):
        ssh_run.return_value = _completed(returncode=0, stdout=self.PANELS_LINE + "\n")
        result = sr.migrate_remote_mcp_service(
            {"ssh": "host"}, "127.0.0.1", 9174, "d" * 64, confirm=True,
            source_revision="f" * 40, staged_source=_staged_source())
        command = ssh_run.call_args.args[1]
        start = command.index("systemctl --user start sandbox-mcp-remote.service")
        panels = command.index(releases.call("panels"))
        self.assertLess(start, panels)
        self.assertLess(panels, command.index(releases.call("gc")))
        self.assertEqual(result["panels"][0]["state"], "restart_failed")
        self.assertTrue(any("sandbox-web.service" in w for w in result["warnings"]))
        self.assertTrue(any("sandbox-web.service" in step for step in result["steps"]))

    @mock.patch("sandbox.core._remote.ssh_run")
    def test_migrate_without_panel_output_reports_no_warning(self, ssh_run):
        ssh_run.return_value = _completed(returncode=0)
        result = sr.migrate_remote_mcp_service(
            {"ssh": "host"}, "127.0.0.1", 9174, "d" * 64, confirm=True,
            source_revision="f" * 40, staged_source=_staged_source())
        self.assertEqual(result["panels"], [])
        self.assertNotIn("warnings", result)

    @mock.patch("sandbox.core._remote.ssh_run")
    @mock.patch("sandbox.core._remote.remote_runtime_releases")
    def test_rollback_restarts_panels_after_the_service(self, listing, ssh_run):
        target = sr._remote_mcp_runtime_revision()
        listing.return_value = {"layout": "releases", "current": "b" * 24, "previous": "a" * 24,
                                "releases": [{"name": "a" * 24, "complete": True,
                                              "runtime_revision": target}]}
        ssh_run.return_value = _completed(
            returncode=0, stdout="sandbox-panels: " + json.dumps(
                {"panels": [{"unit": "sandbox-web.service", "state": "restarted"}]}) + "\n")
        result = sr.rollback_remote_mcp_service({"ssh": "host"}, confirm=True)
        command = ssh_run.call_args.args[1]
        self.assertLess(command.index("systemctl --user is-active --quiet sandbox-mcp-remote.service"),
                        command.index(releases.call("panels")))
        self.assertEqual(result["panels"], [{"unit": "sandbox-web.service", "state": "restarted"}])
        self.assertNotIn("warnings", result)

    def test_parse_panels_ignores_unknown_states_and_other_lines(self):
        stdout = "noise\nsandbox-panels: {\"panels\": [{\"unit\": \"x\", \"state\": \"bogus\"}]}\n"
        self.assertEqual(releases.parse_panels(stdout), [])
        self.assertEqual(releases.parse_panels(b"sandbox-panels: not json\n"), [])


class PanelReleaseMissingTest(unittest.TestCase):
    def missing(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        gone = Path(tmp.name) / "releases" / ("a" * 24)
        return mock.patch.multiple(_paths, ROOT=gone, CONFIG=gone / "sandbox.yml")

    def test_sign_in_names_the_pruned_release_and_the_restart(self):
        from sandbox.hosting import panel_access
        with self.missing(), mock.patch.object(panel_access, "sign_in") as mint, \
                mock.patch("sandbox.hosting.share.append_audit") as audit:
            status, body = ui_dash._web_sign_in({"remote": "r", "stack": "demo"})
        self.assertEqual(status, 409)
        self.assertEqual((body["code"], body["reason"]), ("sign_in_unavailable", "panel_release_missing"))
        self.assertIn("systemctl --user restart sandbox-web.service", body["message"])
        self.assertNotIn("could not be confirmed", body["message"])
        mint.assert_not_called()
        audit.assert_not_called()

    def test_release_pruned_mid_request_still_gets_specific_guidance(self):
        from sandbox.hosting import panel_access

        def prune_then_fail(*_args):
            patcher.start()
            raise SystemExit("error: missing /home/u/sandbox/releases/x/sandbox.yml token=planted")
        patcher = self.missing()
        try:
            with mock.patch.object(panel_access, "sign_in", side_effect=prune_then_fail), \
                    mock.patch("sandbox.hosting.share.append_audit"):
                status, body = ui_dash._web_sign_in({"remote": "r", "stack": "demo"})
        finally:
            patcher.stop()
        self.assertEqual((status, body["reason"]), (409, "panel_release_missing"))
        self.assertNotIn("planted", json.dumps(body))

    def test_installed_release_keeps_the_existing_generic_refusal(self):
        from sandbox.hosting import panel_access
        with mock.patch.object(panel_access, "sign_in", side_effect=RuntimeError("x")), \
                mock.patch("sandbox.hosting.share.append_audit"):
            status, body = ui_dash._web_sign_in({"remote": "r", "stack": "demo"})
        self.assertEqual(status, 409)
        self.assertNotIn("reason", body)


if __name__ == "__main__":
    unittest.main()
