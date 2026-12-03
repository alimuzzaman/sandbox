"""`sb resources pin|unpin|pins` and the spec 090 routine flags."""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from sandbox.commands import resources as command
from sandbox.resources.keepset import evidence as ev
from sandbox.resources.keepset.routine import HostEnv


def parse(*argv):
    parser = argparse.ArgumentParser()
    command.configure_parser(parser)
    return parser.parse_args(list(argv))


class Pins(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        patcher = patch.object(HostEnv, "from_host", return_value=HostEnv(sandbox_home=self.home))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = HostEnv(sandbox_home=self.home).store_root

    def code(self, payload):
        return (payload.get("error") or {}).get("code")

    def test_pin_list_unpin(self):
        self.assertTrue(command._run_pins(parse("pin", "lenzora-base"))["ok"])
        self.assertIn("lenzora-base", ev.read_pins(self.root)[0])
        self.assertEqual(list(command._run_pins(parse("pins"))["data"]["pins"]), ["lenzora-base"])
        self.assertTrue(command._run_pins(parse("unpin", "lenzora-base"))["ok"])
        self.assertEqual(self.code(command._run_pins(parse("unpin", "lenzora-base"))), "pin_not_found")

    def test_refusals(self):
        self.assertEqual(self.code(command._run_pins(parse("pin", "../etc"))), "invalid_pin_name")
        self.assertEqual(self.code(command._run_pins(parse("pin"))), "invalid_pin_name")
        self.assertEqual(self.code(command._run_pins(parse("pins", "x"))), "invalid_mode")
        self.assertEqual(self.code(command._run_pins(parse("pin", "x", "--remote", "r1"))), "invalid_mode")
        self.root.mkdir(parents=True)
        (self.root / "pins.json").write_text("[")
        self.assertEqual(self.code(command._run_pins(parse("pins"))), "pins_unreadable")


class RoutineFlags(unittest.TestCase):
    def refusal(self, *argv):
        with patch.object(command, "_routine_keepset_operation",
                          side_effect=AssertionError("must refuse first")):
            payload = command._run_routine(parse("routine", *argv))
        self.assertFalse(payload["ok"])
        return payload["error"]["code"]

    def test_flag_combinations_refuse_before_any_work(self):
        self.assertEqual(self.refusal("--routine-preview", "--select-file", "x"), "invalid_mode")
        self.assertEqual(self.refusal("--routine-preview", "--remote", "r1"), "invalid_mode")
        self.assertEqual(self.refusal("--routine-apply-preview", "p", "--remote", "r1"), "invalid_mode")
        self.assertEqual(self.refusal("--routine-preview", "--routine-run"), "invalid_mode")
        self.assertEqual(self.refusal("--status", "name"), "invalid_mode")

    def test_apply_needs_confirm_and_selection(self):
        env = HostEnv(sandbox_home=Path(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, env.sandbox_home, ignore_errors=True)
        with patch.object(HostEnv, "from_host", return_value=env), \
                patch("sandbox.core._config.load_config", return_value={}), \
                patch("sandbox.resources.context.reclaim_service", return_value=None):
            payload = command._run_routine(parse("routine", "--routine-apply-preview", "p"))
            self.assertEqual(payload["error"]["code"], "confirmation_required")
            payload = command._run_routine(parse("routine", "--routine-apply-preview", "p", "--confirm"))
            self.assertEqual(payload["error"]["code"], "invalid_mode")
            payload = command._run_routine(parse("routine", "--routine-preview"))
            self.assertEqual(payload["error"]["code"], "cleanup_policy_absent")


if __name__ == "__main__":
    unittest.main()
